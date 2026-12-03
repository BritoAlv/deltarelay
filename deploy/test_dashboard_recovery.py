"""Exercise dashboard power controls through the real HTTP and provider stack, offline."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from remote_provider import CAPABILITIES
from supervision.control import Handler, Server
from supervision.supervisor import Supervisor
from test_support import EXTERNAL_PROVIDER


FAKE_TUNNEL = '''import asyncio, sys, time
from pathlib import Path
state, log, remote, local = sys.argv[1:]
assert Path(state).read_text() == 'running', 'forwarding must not implicitly wake the host'
with open(log, 'a') as file:
    file.write('tunnel\\n')
time.sleep(0.2)

async def pump(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()

async def accept(reader, writer):
    try:
        source, destination = await asyncio.open_connection('127.0.0.1', int(remote))
    except OSError:
        writer.close()
        return
    tasks = [asyncio.create_task(pump(reader, destination)), asyncio.create_task(pump(source, writer))]
    _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()

async def main():
    server = await asyncio.start_server(accept, '127.0.0.1', int(local))
    async with server:
        await server.serve_forever()

asyncio.run(main())
'''


@unittest.skipUnless(os.environ.get('DELTARELAY_RECOVERY_TEST_BINARY'),
                     'set DELTARELAY_RECOVERY_TEST_BINARY for the dashboard-to-provider lifecycle test')
class DashboardRecoveryTest(unittest.TestCase):
    def test_dashboard_stop_wake_and_recover_complete_the_connection_with_background_recovery_off(self):
        binary = str(Path(os.environ['DELTARELAY_RECOVERY_TEST_BINARY']).resolve())
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)

        def private(name, value):
            path = root / name
            path.write_text(value)
            path.chmod(0o600)
            return path

        def free_port():
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                return listener.getsockname()[1]

        def stop_child(child):
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
            child.wait(timeout=5)

        relay_port, tunnel_port, gateway_port, dashboard_port = [free_port() for _ in range(4)]
        relay_token = private('relay.token', 'fixture-relay-token')
        local_token = private('local.token', 'fixture-local-token')
        upstreams = private('upstreams.json', '[{"name":"mock","origin":"https://example.invalid","path_prefix":"/v1/"}]')
        log = (root / 'relay.log').open('ab')
        self.addCleanup(log.close)
        relay = subprocess.Popen([binary, 'serve', '--listen', f'127.0.0.1:{relay_port}',
                                  '--data', str(root / 'cache'), '--token-file', str(relay_token),
                                  '--upstreams', str(upstreams)], stdout=log, stderr=log)
        self.addCleanup(stop_child, relay)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + 10
        while True:
            try:
                request = urllib.request.Request(f'http://127.0.0.1:{relay_port}/info',
                                                 headers={'Authorization': 'Bearer fixture-relay-token'})
                with opener.open(request, timeout=1) as response:
                    identity = json.load(response)['state_id']
                break
            except OSError:
                if relay.poll() is not None or time.monotonic() >= deadline:
                    self.fail('fixture relay did not start')
                time.sleep(0.05)
        pin = private('relay-state.json', json.dumps(identity))
        state = private('host.state', 'stopped')
        commands = root / 'operations'
        plugin = private('provider.py', EXTERNAL_PROVIDER)
        tunnel = private('tunnel.py', FAKE_TUNNEL)
        relay_url = f'http://127.0.0.1:{tunnel_port}'
        provider = private('provider.json', json.dumps({
            'relay_url': relay_url, 'state_file': str(state), 'log': str(commands),
            'capabilities': list(CAPABILITIES),
            'connection': {'relay_url': relay_url, 'tunnel': {
                'command': [sys.executable, '-B', str(tunnel), str(state), str(commands),
                            str(relay_port), str(tunnel_port)],
                'port': tunnel_port,
            }},
        }))
        origin = f'http://127.0.0.1:{dashboard_port}'
        gateway_url = f'http://127.0.0.1:{gateway_port}'
        control_socket = root / 'control/supervisor.sock'
        expiry = int(time.time() * 1000) + 3_600_000
        meter = {'percent': 12.5, 'limited': False, 'resetsAt': expiry}

        class OpenCodeHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/api/credential':
                    value = {'data': [{'active': True, 'id': 'fixture-credential', 'integrationID': 'openai',
                                       'value': {'type': 'oauth', 'expires': expiry, 'access': 'fixture-oauth-secret'}}]}
                elif self.path == '/api/integration/openai':
                    value = {'data': {'connections': []}}
                elif self.path == '/api/experimental/usage/limits':
                    value = {'data': {'go': {key: meter for key in ('rolling', 'weekly', 'monthly')}}}
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())

            def log_message(self, *_):
                pass

        opencode = ThreadingHTTPServer(('127.0.0.1', 0), OpenCodeHandler)
        threading.Thread(target=opencode.serve_forever, daemon=True).start()
        self.addCleanup(opencode.server_close)
        self.addCleanup(opencode.shutdown)
        service = private('opencode.json', json.dumps({'url': f'http://127.0.0.1:{opencode.server_port}',
                                                     'password': 'fixture-opencode-password'}))
        config = {
            'version': 1, 'profile': str(root), 'relay_url': relay_url,
            'gateway_url': gateway_url, 'relay_token_file': str(relay_token),
            'local_token_file': str(local_token), 'relay_state_file': str(pin),
            'opencode_service_file': str(service), 'gate_default': False,
            'remote': {'command': [sys.executable, '-B', str(plugin)], 'config_file': str(provider)},
            'components': {
                'gateway': {'command': [binary, 'gateway', '--listen', f'127.0.0.1:{gateway_port}',
                                         '--server', relay_url, '--token-file', str(relay_token),
                                        '--local-token-file', str(local_token), '--upstreams', str(upstreams),
                                        '--state-dir', str(root)],
                            'pid_file': str(root / 'gateway.pid'), 'port': gateway_port},
                'dashboard': {'command': [binary, 'dashboard', '--listen', f'127.0.0.1:{dashboard_port}',
                                          '--gateway', gateway_url, '--local-token-file', str(local_token),
                                          '--control-socket', str(control_socket), '--assets='],
                              'pid_file': str(root / 'dashboard.pid'), 'port': dashboard_port},
            },
        }
        config_file = private('supervisor.json', json.dumps(config))
        subject = Supervisor(config)

        def cleanup():
            subject.stop.set()
            if subject.operation.acquire(timeout=5):
                subject.operation.release()
            for child in subject.processes.children.values():
                stop_child(child)
            subject.close()

        self.addCleanup(cleanup)

        def get(path, *, versioned=False):
            headers = {'X-DeltaRelay-System-Version': '1'} if versioned else {}
            with opener.open(urllib.request.Request(origin + path, headers=headers), timeout=5) as response:
                return json.load(response)

        def cli(*args, json_output=True):
            entry = Path(__file__).resolve().parents[1] / 'deltarelay'
            command = [sys.executable, '-B', str(entry), *args, '--config', str(config_file)]
            if json_output:
                command.append('--json')
            result = subprocess.run(command,
                                    capture_output=True, check=False, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            return json.loads(result.stdout) if json_output else result.stdout.decode()

        def wait_status(predicate):
            deadline = time.monotonic() + 15
            status = None
            while time.monotonic() < deadline:
                try:
                    status = get('/api/system')
                    if predicate(status):
                        return status
                except OSError:
                    pass
                time.sleep(0.05)
            self.fail(f'dashboard did not reach expected state: {status}')

        def action(name, action, confirmed=True):
            status = get('/api/system')
            request = urllib.request.Request(origin + '/api/system/action', method='POST',
                                             data=json.dumps({'component': name, 'action': action, 'confirmed': confirmed}).encode(),
                                             headers={'Origin': origin, 'Content-Type': 'application/json',
                                                      'X-DeltaRelay-Control': status['csrf_token']})
            try:
                response = opener.open(request, timeout=5)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                return response.status, json.load(response)

        with Server(str(control_socket), Handler) as server, patch.object(subject.probes, 'internet', return_value='connected'):
            server.supervisor = subject
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            saved_settings = {'auto_reconnect': False, 'auto_wake': False}
            subject.update_settings(saved_settings)
            saved = {path: path.read_bytes() for path in (pin, relay_token, local_token, subject.directory / 'settings.json')}
            subject.state.set_dashboard_enabled(False)
            subject.start_component('gateway')
            subject.tick()
            self.assertFalse(cli('status')['dashboard_enabled'])
            self.assertNotIn('dashboard', subject.processes.children)
            headless = cli('health')
            self.assertEqual(headless['contract_version'], 1)
            self.assertEqual(headless['diagnostics']['state'], 'ready')
            self.assertEqual(headless['network']['remote']['host_state'], 'stopped')
            diagnostics = headless['diagnostics']['snapshot']
            self.assertGreater(diagnostics['gateway']['concurrency'], 0)
            self.assertNotIn('sessions', diagnostics['history'])
            self.assertEqual(headless['auth']['state'], 'valid')
            self.assertEqual(headless['go_usage']['allowance']['rolling']['percent'], 12.5)
            for secret in ('fixture-local-token', 'fixture-oauth-secret', 'fixture-opencode-password', 'fixture-credential'):
                self.assertNotIn(secret, json.dumps(headless))
            operation = cli('component', 'restart', 'gateway', '--yes', '--wait')
            self.assertEqual(operation['status'], 'completed')
            self.assertNotIn('dashboard', subject.processes.children)

            subject.start_component('dashboard')
            initial = wait_status(lambda status: status['remote']['host_state'] == 'stopped')
            self.assertEqual(initial['relay_state'], 'unreachable')
            current = get('/api/system', versioned=True)
            self.assertEqual(current['last_operation']['id'], operation['id'])
            self.assertEqual(current['last_operation']['status'], 'completed')
            self.assertEqual(get('/api/system/operations/' + operation['id'])['status'], 'completed')
            web_health = get('/api/system/health')
            self.assertEqual(web_health['diagnostics']['snapshot']['providers'], diagnostics['providers'])
            self.assertEqual(web_health['auth'], headless['auth'])
            self.assertEqual(web_health['go_usage'], headless['go_usage'])
            settings = urllib.request.Request(origin + '/api/system/settings', method='POST',
                                              data=b'{"auto_reconnect":true}',
                                              headers={'Origin': origin, 'Content-Type': 'application/json',
                                                       'X-DeltaRelay-Control': current['csrf_token'],
                                                       'X-DeltaRelay-System-Version': '1'})
            with opener.open(settings, timeout=5) as response:
                self.assertEqual(json.load(response)['settings'], {'auto_reconnect': True, 'auto_wake': False})
            self.assertEqual(cli('settings')['settings'], {'auto_reconnect': True, 'auto_wake': False})
            cli('settings', '--auto-reconnect', 'off')
            self.assertEqual(get('/api/system', versioned=True)['settings'], saved_settings)
            self.assertEqual(action('remote', 'wake', confirmed=False)[0], 409)
            self.assertEqual(state.read_text(), 'stopped')
            gateway_pid = subject.processes.children['gateway'].pid
            for cycle in range(2):
                self.assertEqual(action('remote', 'wake'), (202, {'accepted': True}))
                status = wait_status(lambda status: status['recovery']['busy'] and status['remote']['host_state'] == 'running')
                self.assertNotEqual(status['relay_state'], 'connected', 'provider availability must not substitute for relay health')
                status = wait_status(lambda status: not status['recovery']['busy'])
                self.assertEqual(status['recovery']['last_error'], '')
                self.assertEqual(status['relay_state'], 'connected')
                self.assertIsNotNone(status['recovery']['last_connected_at'])
                self.assertTrue(get('/api/dashboard')['relay']['reachable'])
                self.assertEqual(status['settings'], saved_settings)
                self.assertEqual(action('all', 'recover', confirmed=False), (202, {'accepted': True}))
                status = wait_status(lambda status: not status['recovery']['busy'])
                self.assertEqual(status['recovery']['last_error'], '')
                self.assertEqual(status['relay_state'], 'connected')
                self.assertEqual(subject.processes.children['gateway'].pid, gateway_pid)
                if cycle == 0:
                    self.assertEqual(action('remote', 'stop'), (202, {'accepted': True}))
                    status = wait_status(lambda status: not status['recovery']['busy'])
                    self.assertEqual(status['remote']['host_state'], 'stopped')
                    self.assertEqual(status['relay_state'], 'unreachable')
                    self.assertIsNotNone(subject.processes.children['tunnel'].poll())
                    self.assertIsNone(subject.processes.children['gateway'].poll())
                    self.assertIsNone(subject.processes.children['dashboard'].poll())
            for path, value in saved.items():
                self.assertEqual(path.read_bytes(), value)
            calls = commands.read_text().splitlines()
            self.assertEqual(calls.count('host.wake'), 2)
            self.assertEqual(calls.count('tunnel'), 2)
            self.assertNotIn('relay.ensure', calls)
            self.assertNotIn('relay.restart', calls)

            # The supervisor remains the only required control process.
            subject.state.set_dashboard_enabled(False)
            subject.stop_component('dashboard')
            self.assertIn('Remote shutdown confirmed', cli('stop', '--yes', json_output=False))
            self.assertEqual(cli('resume', '--yes', '--wait')['status'], 'completed')
            self.assertIsNotNone(subject.processes.children['dashboard'].poll())
            self.assertEqual(cli('status')['connection'], 'connected')
            server.shutdown()
