"""Unix-socket control API and executable entry point."""

import argparse
import fcntl
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import stat
import sys
import threading
import urllib.parse

from activity import operation_id

from remote_provider import ProviderError as ControlError, strict_json

from .config import FRONTENDS
from .contracts import Observation
from .runtime_paths import load_runtime_config
from .state_history import parse_query
from .supervisor import Supervisor
from .system_api import SYSTEM_VERSION, SYSTEM_VERSION_HEADER


def control_request(path, method, endpoint, body=None, *, version=None):
    """Call the private Unix socket without exposing it through a TCP listener."""
    connection = http.client.HTTPConnection('localhost', timeout=2)
    try:
        connection.sock = socket.socket(socket.AF_UNIX)
        connection.sock.settimeout(2)
        connection.sock.connect(str(path))
        data = json.dumps(body) if body is not None else None
        headers = {'Content-Type': 'application/json'} if data is not None else {}
        if version is not None:
            headers[SYSTEM_VERSION_HEADER] = str(version)
        connection.request(method, endpoint, data, headers)
        response = connection.getresponse()
        limit = 262144 if version is not None and endpoint == '/health' else 65536
        payload = response.read(limit + 1)
        if len(payload) > limit:
            return None, None
        value = strict_json(payload)
        return response.status, value
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return None, None
    finally:
        connection.close()


def controller_status(path, *, version=None):
    status, value = control_request(path, 'GET', '/status', version=version)
    return value if status == 200 and isinstance(value, dict) and type(value.get('version')) is int and value['version'] == 2 else None


def startup_components(supervisor, no_dashboard=False, no_desktop=False):
    """Select the independent startup lane; gate never depends on the provider."""
    selected = []
    order = ('dashboard', 'gate', 'gateway', 'opencode')
    for name in order:
        if name not in supervisor.config['components']:
            continue
        if name == 'dashboard' and no_dashboard or (name in (*FRONTENDS, 'opencode') and no_desktop):
            continue
        if name != 'dashboard' and not supervisor.state.wanted(name):
            continue
        if name == 'gateway' and supervisor.provider is None:
            continue
        selected.append(name)
    return selected


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass  # Never log bodies, credentials, commands, or private paths.

    def reply(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def system_version(self):
        requested = self.headers.get(SYSTEM_VERSION_HEADER)
        if requested is not None and requested != str(SYSTEM_VERSION):
            raise ControlError('unsupported_system_version')
        return requested is not None

    def do_GET(self):
        try:
            versioned = self.system_version()
        except ControlError as error:
            self.reply(400, {'error': str(error)})
            return
        supervisor = self.server.supervisor
        if self.path == '/status':
            if self.headers.get('X-DeltaRelay-Frontend') == 'dashboard' or (
                    not versioned and supervisor.state.dashboard_is_enabled()):
                supervisor.state.observe('dashboard_supervisor', Observation(
                    'running', 'ready', 'The dashboard reached the private supervisor socket.'))
            self.reply(200, supervisor.system_status() if versioned else supervisor.snapshot())
        elif versioned and self.path == '/settings':
            self.reply(200, supervisor.system_settings())
        elif versioned and self.path == '/health':
            self.reply(200, supervisor.system_health.snapshot(supervisor.snapshot()))
        elif versioned and self.path.startswith('/operations/'):
            identifier = self.path.removeprefix('/operations/')
            result = supervisor.state.operation_copy(identifier) if re.fullmatch('[a-f0-9]{16}', identifier) else None
            if result is None:
                self.reply(404, {'error': 'operation_not_found'})
            else:
                self.reply(200, {'contract_version': SYSTEM_VERSION, **result})
        elif self.path == '/setup':
            self.reply(200, supervisor.setup_status())
        elif self.path.split('?', 1)[0] == '/history':
            try:
                parsed = urllib.parse.urlsplit(self.path)
                start, end, bucket = parse_query(parsed.query)
                self.reply(200, self.server.supervisor.history.query(start, end, bucket))
            except ValueError:
                self.reply(400, {'error': 'invalid_request'})
        elif self.path.split('?', 1)[0] == '/usage-history':
            try:
                parsed = urllib.parse.urlsplit(self.path)
                start, end, bucket = parse_query(parsed.query)
                self.reply(200, self.server.supervisor.usage_history.query(
                    start, end, bucket,
                    configured=self.server.supervisor.system_health.usage_configured))
            except ValueError:
                self.reply(400, {'error': 'invalid_request'})
        elif self.path.split('?', 1)[0] == '/journal':
            try:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True, strict_parsing=True)
                if set(query) - {'after', 'before', 'limit'} or 'after' in query and 'before' in query:
                    raise ValueError('invalid cursor')
                values = {}
                for key, items in query.items():
                    if len(items) != 1 or not items[0].isascii() or not items[0].isdigit() or len(items[0]) > 16:
                        raise ValueError('invalid cursor')
                    value = int(items[0])
                    if value > 9007199254740991 or key == 'limit' and not 1 <= value <= 100:
                        raise ValueError('invalid cursor')
                    values[key] = value
                self.reply(200, self.server.supervisor.journal.read(**values))
            except ValueError:
                self.reply(400, {'error': 'invalid_request'})
        else:
            self.reply(404, {'error': 'not_found'})

    def do_POST(self):
        supervisor = self.server.supervisor
        try:
            versioned = self.system_version()
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 4096 or self.headers.get('Content-Type') != 'application/json':
                raise ControlError('invalid_request')
            value = strict_json(self.rfile.read(length))
            identifier = None
            if self.path == '/settings':
                with supervisor.journal.context(trigger='manual', operation=operation_id()):
                    if versioned:
                        result = supervisor.patch_system_settings(value)
                    else:
                        supervisor.update_settings(value)
            elif self.path == '/action':
                if versioned:
                    identifier = supervisor.submit_system_action(value)
                else:
                    supervisor.submit(value)
            elif self.path == '/setup':
                identifier = supervisor.submit_setup(value, track=versioned)
            else:
                self.reply(404, {'error': 'not_found'})
                return
        except ControlError as error:
            with supervisor.journal.context(trigger='manual'):
                supervisor.journal.write('error', f'Control request rejected: {error}')
            self.reply(409, {'error': str(error)})
        except (OSError, ValueError, RecursionError):
            self.reply(400, {'error': 'invalid_request'})
        else:
            if versioned and self.path == '/settings':
                self.reply(200, result)
            elif versioned:
                self.reply(202, {'contract_version': SYSTEM_VERSION, 'accepted': True, 'operation_id': identifier})
            else:
                self.reply(202, {'accepted': True})


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Private, single-user service supervisor. No inference, shell API, or public listener.')
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--no-dashboard', action='store_true')
    parser.add_argument('--no-desktop', '--no-frontend', dest='no_desktop', action='store_true',
                        help='skip the initial OpenCode and managed frontend launch')
    args = parser.parse_args(argv)
    os.umask(0o077)
    supervisor = Supervisor(load_runtime_config(args.config), config_file=args.config)
    if 'setup' in supervisor.config and Path(supervisor.config['setup']['config_file']) != args.config.resolve():
        raise ControlError('invalid_configuration')
    lock = os.open(supervisor.directory / 'supervisor.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    path = supervisor.directory / 'supervisor.sock'
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise ControlError('unsafe_socket')
        path.unlink()  # The exclusive lock proves no existing controller owns it.
    with Server(str(path), Handler) as server:
        os.chmod(path, 0o600)
        server.supervisor = supervisor
        server.timeout = 0.5
        signal.signal(signal.SIGTERM, lambda *_: supervisor.stop.set())
        signal.signal(signal.SIGINT, lambda *_: supervisor.stop.set())
        supervisor.state.set_dashboard_enabled(not args.no_dashboard)
        # The independent dashboard comes first, even with no remote network.
        # The gate follows independently of provider discovery.
        for name in startup_components(supervisor, no_dashboard=args.no_dashboard, no_desktop=args.no_desktop):
            try:
                supervisor.start_component(name)
            except Exception as error:
                supervisor.journal.write('error', f'Startup {name} failed: {type(error).__name__}: {error}')
                supervisor.state.set_component(name, 'start_failed')
        # --no-desktop/--no-frontend means leave runtime components advisory,
        # including during future automatic checks. It never stops an existing
        # instance.
        if args.no_desktop:
            intent = supervisor.state.intent_copy()
            intent['components'].update({name: False for name in ('opencode', *FRONTENDS)})
            supervisor.persist_intent(intent)
        supervisor.start_usage_sampling()
        worker = threading.Thread(target=supervisor.monitor, daemon=True)
        worker.start()
        while not supervisor.stop.is_set():
            server.handle_request()
        supervisor.journal.write('event', 'Supervisor shutting down; cancelling pending commands and leaving managed services running')
        # Do not let Python tear down daemon threads while a provider process
        # group is still being cancelled. Managed long-lived services stay up.
        worker.join(timeout=15)
        if supervisor.operation.acquire(timeout=15):
            supervisor.operation.release()
        supervisor.close()
    path.unlink(missing_ok=True)
    # Adopted services remain running when the controller itself stops.
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        print('Supervisor failed; check the private configuration, permissions, and exclusive control lock.', file=sys.stderr)
        sys.exit(1)
