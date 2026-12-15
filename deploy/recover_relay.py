#!/usr/bin/env python3
"""Recover an existing relay over SSH; never creates a new relay store."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


# The relay verifies persisted chunks, request records, and response frames
# before binding its listener. Large stores can take minutes on slow disks.
STARTUP_READY_SECONDS = 120
STARTUP_PROBE_SECONDS = 1


class RecoveryError(Exception):
    pass


class LinkError(RecoveryError):
    pass


def relay_binary(root):
    binary = root / 'deltarelay'
    return binary if binary.exists() else root / 'deltarelay-linux-amd64'


def private_text(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > 4096:
        raise RecoveryError(f"Expected a small private regular file: {path}")
    return path.read_text().strip()


def owns_process(pid, expected):
    try:
        proc = Path('/proc') / str(pid)
        if pid <= 1 or proc.stat().st_uid != os.getuid():
            return False
        args = os.fsdecode((proc / 'cmdline').read_bytes()).split('\0')
        return all(part in args for part in expected)
    except OSError:
        return False


def owned_pid(path, expected):
    try:
        pid = int(path.read_text().strip())
        return pid if owns_process(pid, expected) else None
    except (OSError, ValueError):
        return None


def write_pid(path, pid):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(f'{pid}\n')
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        return None


def relay_info(port, token, expected, timeout=5):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    request = urllib.request.Request(
        f'http://127.0.0.1:{port}/info',
        headers={'Authorization': f'Bearer {token}'},
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            info = json.loads(response.read(65537))
    except urllib.error.HTTPError as error:
        code = error.code
        error.close()
        raise RecoveryError(f'Relay authentication/health failed (HTTP {code})') from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            return None
        raise LinkError('Relay health connection failed; no process replaced') from None
    except OSError:
        raise LinkError('Relay health connection timed out or dropped; no process replaced') from None
    except ValueError:
        raise RecoveryError('Invalid relay health response; no process replaced') from None
    if not isinstance(info, dict):
        raise RecoveryError('Invalid relay health response; no process replaced')
    if info.get('version') != 2 or info.get('state_id') != expected:
        raise RecoveryError('Relay protocol or identity mismatch; no state was reset')
    if not info.get('forwarding'):
        raise RecoveryError('Relay forwarding is disabled; check the upstream allowlist')
    return info


def saved_store(root, expected, auto_port=False):
    if auto_port:
        data = root / 'cache'
        mailbox = data / 'mailbox'
        for path in (root, data, mailbox):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise RecoveryError('Expected an owned private relay directory')
        if json.loads(private_text(mailbox / 'identity.json')) != expected:
            raise RecoveryError('Relay identity mismatch; no state was reset')
        return data
    matches = []
    for identity in root.glob('*/mailbox/identity.json'):
        if json.loads(private_text(identity)) == expected:
            matches.append(identity.parent.parent)
    if len(matches) != 1:
        raise RecoveryError('Expected exactly one existing store matching the local relay identity; refusing to initialize or reset state')
    return matches[0]


def listener_record(data):
    try:
        value = json.loads(private_text(data / '.listener.json'))
    except FileNotFoundError:
        return None
    if (not isinstance(value, dict) or set(value) != {'port', 'pid'} or
            type(value['port']) is not int or not 1024 <= value['port'] <= 65535 or
            type(value['pid']) is not int or value['pid'] <= 1):
        raise RecoveryError('Invalid saved relay listener')
    return value


def active_listener(data, expected_args):
    record = listener_record(data)
    return record if record and owns_process(record['pid'], expected_args) else None


def ensure_relay(root, expected, port=18787, *, auto_port=False):
    if not re.fullmatch(r'[0-9a-f]{64}', expected):
        raise RecoveryError('Invalid pinned relay identity')
    if not root.is_dir():
        raise RecoveryError('Remote deployment is missing; recovery does not redeploy it')
    data = saved_store(root, expected, auto_port)
    token = private_text(root / 'relay.token')
    if not token or '\n' in token or '\r' in token:
        raise RecoveryError('Invalid relay token file')
    binary = relay_binary(root)
    expected_args = [str(binary), 'serve']
    if auto_port:
        expected_args.extend(('--data', str(data), '--auto-port'))
        # Do not send credentials to the requested port. It may belong to a
        # different relay; the child reports the port it actually bound.
        listener = active_listener(data, expected_args)
    else:
        if relay_info(port, token, expected) is not None:
            return {'started': False, 'state_id': expected, 'data_directory': str(data)}
        listener = None
    pid = listener['pid'] if listener else owned_pid(root / 'server.pid', expected_args)
    child = None
    launch = pid is None
    if launch:
        # The server also takes this lock. Do not launch a second owner if PID
        # metadata was lost while the original server is still starting.
        with (data / '.server.lock').open('r+') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not auto_port:
                    raise RecoveryError('Existing store is owned by a live server; no duplicate launched') from None
                launch = False  # Wait for the live owner to publish its listener.
    if launch:
        if not binary.is_file() or not os.access(binary, os.X_OK) or not (root / 'upstreams.json').is_file():
            raise RecoveryError('Remote binary or allowlist is missing; no files were replaced')
        command = [
            str(binary), 'serve', '--listen', f'127.0.0.1:{port}',
            '--data', str(data), '--token-file', str(root / 'relay.token'),
            '--upstreams', str(root / 'upstreams.json'),
            # Match serve's normal cache limit and journal capacity; recovery
            # must not impose smaller limits. Existing claims are never erased.
            '--max-cache-bytes', str(10 << 30), '--max-journal-records', '100000',
        ]
        if auto_port:
            command.append('--auto-port')
        fd = os.open(root / 'recovery-server.log', os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'ab') as log:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=root, start_new_session=True)
        write_pid(root / 'server.pid', child.pid)
    # Startup includes a full integrity pass over persisted state before the
    # listener exists. Probe quickly, but allow a cold store enough time to
    # finish instead of reporting a false recovery failure.
    deadline = time.monotonic() + STARTUP_READY_SECONDS
    bound_port = port
    while time.monotonic() < deadline:
        if child is not None and child.poll() is not None:
            raise RecoveryError('Remote relay exited; inspect the private recovery-server.log')
        if auto_port:
            listener = active_listener(data, expected_args)
            bound_port = listener['port'] if listener else None
        try:
            info = relay_info(bound_port, token, expected, timeout=STARTUP_PROBE_SECONDS) if bound_port else None
        except LinkError:
            # A dropped or timed-out probe while the listener is starting is
            # not a terminal failure; the next probe decides.
            info = None
        if info is not None:
            result = {'started': child is not None, 'state_id': expected, 'data_directory': str(data)}
            if auto_port:
                result['port'] = bound_port
            return result
        time.sleep(max(0, min(1, deadline - time.monotonic())))
    raise LinkError('Existing relay did not become ready; no process was killed')


def restart_relay(root, expected, port=18787, *, auto_port=False):
    """Explicit dashboard restart only; preserve the store and require its owner."""
    data = saved_store(root, expected, auto_port)
    binary = relay_binary(root)
    expected_args = [str(binary), 'serve', '--data', str(data)]
    listener = active_listener(data, [*expected_args, '--auto-port']) if auto_port else None
    if auto_port and listener is None:
        return ensure_relay(root, expected, port, auto_port=True)
    if listener:
        port = listener['port']
    # Validate authentication and identity before signaling any process.
    info = relay_info(port, private_text(root / 'relay.token'), expected)
    if info is None:
        return ensure_relay(root, expected, port, auto_port=auto_port)
    pid = listener['pid'] if listener else owned_pid(root / 'server.pid', expected_args)
    if pid is None:
        raise RecoveryError('Cannot verify the relay process owner; no process stopped')
    proc = Path('/proc') / str(pid)
    birth = (proc / 'stat').read_text().rsplit(')', 1)[1].split()[19]
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        try:
            fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
            if fields[19] != birth or fields[0] == 'Z':
                break
        except FileNotFoundError:
            break
        time.sleep(0.1)
    else:
        # An explicit dashboard restart may recover a confirmed hung relay.
        # Recheck its birth so a recycled PID is never signaled.
        try:
            fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
            if fields[19] == birth and fields[0] != 'Z':
                os.kill(pid, signal.SIGKILL)
                for _ in range(30):
                    try:
                        fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
                        if fields[19] != birth or fields[0] == 'Z':
                            break
                    except FileNotFoundError:
                        break
                    time.sleep(0.1)
                else:
                    raise RecoveryError('Relay did not stop after a verified forced kill')
        except FileNotFoundError:
            pass
    return ensure_relay(root, expected, port, auto_port=auto_port)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--expected-state-id', required=True)
    parser.add_argument('--port', type=int, default=18787)
    parser.add_argument('--auto-port', action='store_true', help='use the port recorded by SSH setup')
    parser.add_argument('--restart', action='store_true', help='explicit disruptive restart; never reset the existing store')
    args = parser.parse_args()
    if not 0 < args.port < 65536:
        parser.error('port must be between 1 and 65535')
    try:
        root = args.root.expanduser().resolve(strict=True)
        fd = os.open(root / '.recovery.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'r+') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.auto_port:
                record = listener_record(saved_store(root, args.expected_state_id, auto_port=True))
                if record is None or record['port'] != args.port:
                    raise RecoveryError('Assigned relay port missing or changed; no listener was replaced')
            operation = restart_relay if args.restart else ensure_relay
            print(json.dumps(operation(root, args.expected_state_id, args.port, auto_port=args.auto_port)))
    except LinkError as error:
        print(json.dumps({'error': str(error)}))
        return 74
    except (RecoveryError, OSError, ValueError) as error:
        print(json.dumps({'error': str(error)}))
        return 73
    return 0


if __name__ == '__main__':
    sys.exit(main())
