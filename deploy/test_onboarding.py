from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import socket
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

import install_relay
import recover_relay
from config_io import read_config, write_config
from providers.ssh import SSHProvider
from remote_provider import ProviderError, private_json
from supervision import onboarding
from supervision.control import Handler, Server, control_request
from supervision.supervisor import Supervisor


PROJECT = Path(__file__).resolve().parents[1]
REQUEST = {'provider': 'ssh', 'target': 'test-user@test-host',
           'remote_directory': '~/.local/share/new-relay', 'ssh_port': 22, 'remote_port': 18787,
           'confirmed': True}
IDENTITY = 'a' * 64
ASSIGNED_PORT = 18788


def archive(files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w') as tar:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    output.seek(0)
    return output


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / 'config/supervisor.toml'
        environment = patch.dict(os.environ, {'XDG_STATE_HOME': str(self.root / 'state')})
        environment.start()
        self.addCleanup(environment.stop)
        onboarding.create_config(PROJECT, self.path)
        self.config = read_config(self.path)

    def supervisor(self):
        subject = Supervisor(self.config)
        self.addCleanup(subject.close)
        return subject

    def test_first_run_is_local_only_and_preserves_existing_configuration(self):
        self.assertNotIn('remote', self.config)
        self.assertEqual(self.config['gate_url'], 'http://127.0.0.1:18789')
        self.assertIn('gate', self.config['components'])
        self.assertNotIn('opencode_directory', self.config)
        self.assertNotIn('--workspace-directory', self.config['components']['gate']['command'])
        self.assertEqual(self.config['name'], 'default')
        self.assertEqual(Path(self.config['project_root']), PROJECT)
        self.assertEqual(self.config['components']['dashboard']['command'][0], '@engine')
        assets = self.config['components']['dashboard']['command']
        self.assertEqual(assets[assets.index('--assets') + 1], '@assets')
        self.assertFalse(Path(self.config['relay_state_file']).exists())
        self.assertFalse(Path(self.config['relay_token_file']).exists())
        token = Path(self.config['local_token_file']).read_bytes()
        self.assertEqual(Path(self.config['local_token_file']).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        original = self.path.read_bytes()
        onboarding.create_config(Path('/another/checkout'), self.path)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(Path(self.config['local_token_file']).read_bytes(), token)

    def test_onboarding_never_probes_or_recovers_before_confirmation(self):
        subject = self.supervisor()
        subject.state.set_dashboard_enabled(False)
        with patch.object(subject, 'observe_relay') as probe, patch.object(subject, 'recover') as recover, \
                patch.object(subject, 'start_component') as start, \
                patch.object(subject.probes, 'gate', return_value='unknown'):
            subject.tick()
        probe.assert_not_called()
        recover.assert_not_called()
        start.assert_called_once_with('gate')
        self.assertEqual(subject.snapshot()['recovery']['last_error'], 'setup_required')
        self.assertTrue(subject.setup_status()['available'])
        with self.assertRaisesRegex(ProviderError, '^setup_required$'):
            subject.start_component('gateway')
        self.assertFalse(Path(self.config['relay_state_file']).exists())

    def test_setup_rejects_unconfirmed_shell_inputs_and_invalid_ports(self):
        subject = self.supervisor()
        for update in ({'confirmed': False}, {'target': '-oProxyCommand=bad'}, {'target': 'host; bad'},
                       {'provider': 'custom'}, {'remote_directory': '../existing'},
                       {'remote_directory': '/'}, {'remote_directory': '~/../existing'},
                       {'remote_port': True}, {'remote_port': 80}, {'ssh_port': 65536}, {'command': 'bad'}):
            with self.subTest(update=update), self.assertRaises(ProviderError):
                subject.submit_setup({**REQUEST, **update})
        self.assertFalse(subject.setup.pending.exists())
        self.assertTrue(subject.operation.acquire(blocking=False))
        subject.operation.release()

    def fake_runner(self, calls, fail=None, assigned_port=ASSIGNED_PORT, machine='aarch64'):
        def run(command, **kwargs):
            calls.append((command, kwargs))
            remote = command[-1]
            if shlex.split(remote) == ['uname', '-s', '-m']:
                if fail == 'preflight':
                    raise ProviderError('command_failed')
                return f'Linux {machine}\n'.encode()
            if '-C' in command:
                Path(command[command.index('-o') + 1]).write_bytes(b'fixture-linux-binary')
                return b''
            if remote.startswith('cat > '):
                if fail == 'upload':
                    raise ProviderError('command_timeout')
                return b''
            if remote.startswith('rm -f '):
                return b''
            if fail == 'transfer':
                raise ProviderError('command_timeout')
            pending = private_json(self.subject.setup.pending)
            result = {'state_id': pending['state_id'], 'root': '/remote/private/relay'}
            if '--auto-port' in shlex.split(remote):
                result['remote_port'] = assigned_port
            return json.dumps(result).encode()
        return run

    def test_setup_transfers_secrets_only_on_stdin_and_saves_recovery_configuration(self):
        self.subject = self.supervisor()
        calls = []
        with patch.object(onboarding, 'run_command', side_effect=self.fake_runner(calls)), \
                patch.object(onboarding.shutil, 'which', return_value='/usr/bin/go'):
            remote = self.subject.setup.install(onboarding.validate_request(REQUEST))
        self.assertEqual(len(calls), 7)
        preflight, *rest = calls
        builds, upload, transfer, cleanup = rest[:3], rest[3], rest[4], rest[5]
        self.assertEqual(shlex.split(preflight[0][-1]), ['uname', '-s', '-m'])
        self.assertIn('StrictHostKeyChecking=yes', preflight[0])
        self.assertIn('BatchMode=yes', preflight[0])
        self.assertEqual([Path(call[0][call[0].index('-o') + 1]).name for call in builds],
                         ['deltarelay', 'deltarelay-install', 'deltarelay-recover'])
        for build in builds:
            self.assertEqual(build[1]['env']['GOOS'], 'linux')
            self.assertEqual(build[1]['env']['GOARCH'], 'arm64')
            self.assertEqual(build[1]['env']['GOPROXY'], 'off')
        self.assertTrue(upload[0][-1].startswith('cat > /tmp/.deltarelay-install-'))
        self.assertIn('chmod 700', upload[0][-1])
        self.assertEqual(upload[1]['input'], b'fixture-linux-binary')
        installer = shlex.split(upload[0][-1].split(' && ', 1)[0])[-1]
        self.assertEqual(shlex.split(transfer[0][-1])[0], installer)
        self.assertIn(installer, cleanup[0][-1])
        self.assertTrue(cleanup[0][-1].startswith('rm -f -- '))
        token = Path(self.config['relay_token_file']).read_text().strip()
        self.assertNotIn(token, json.dumps([call[0] for call in calls]))
        self.assertTrue(token in self.subject.journal.redact.secrets)
        gateway = self.config['components']['gateway']['command']
        upstreams = Path(gateway[gateway.index('--upstreams') + 1]).read_bytes()
        with tarfile.open(fileobj=io.BytesIO(transfer[1]['input'])) as payload:
            members = {entry.name: entry for entry in payload.getmembers()}
            self.assertEqual(list(members), ['deltarelay', 'deltarelay-recover', 'relay.token', 'upstreams.json'])
            self.assertEqual(members['deltarelay'].mode, 0o700)
            self.assertEqual(members['deltarelay-recover'].mode, 0o700)
            self.assertEqual(members['relay.token'].mode, 0o600)
            self.assertEqual(members['upstreams.json'].mode, 0o600)
            self.assertEqual(payload.extractfile('relay.token').read().decode().strip(), token)
            self.assertEqual(payload.extractfile('upstreams.json').read(), upstreams)
            self.assertEqual(payload.extractfile('deltarelay').read(), b'fixture-linux-binary')
            self.assertEqual(payload.extractfile('deltarelay-recover').read(), b'fixture-linux-binary')
        configured = read_config(self.path)
        expected = private_json(self.subject.setup.pending)['state_id']
        self.assertEqual(private_json(Path(self.config['relay_state_file'])), expected)
        self.assertEqual(configured['remote'], remote)
        self.assertEqual(Path(remote['config_file']).name, 'setup-provider.toml')
        provider = read_config(Path(remote['config_file']))
        self.assertEqual(provider['relay_state_file'], '/remote/private/relay/cache/mailbox/identity.json')
        self.assertEqual(provider['remote_port'], ASSIGNED_PORT)
        start = ['/remote/private/relay/deltarelay-recover', '--root', '/remote/private/relay',
                 '--expected-state-id', expected, '--port', str(ASSIGNED_PORT), '--auto-port']
        self.assertEqual(provider['start_command'], start)
        self.assertEqual(provider['restart_command'], [*start, '--restart'])
        for command in (provider['start_command'], provider['restart_command']):
            self.assertNotIn('python3', command)
            self.assertFalse(any('recover_relay.py' in argument for argument in command))
        tunnel = SSHProvider(provider).call('connection')['tunnel']
        self.assertIn(f'127.0.0.1:8787:127.0.0.1:{ASSIGNED_PORT}', tunnel['command'])
        self.assertEqual(remote['command'], ['@provider-ssh'])
        self.assertTrue(Path(remote['config_file']).is_file())
        self.assertNotIn(token, json.dumps(self.subject.setup_status()))

    def test_frozen_setup_uses_embedded_linux_tools_without_go(self):
        self.subject = self.supervisor()
        bundle = self.root / 'bundle'
        embedded = bundle / 'release_data/remote'
        embedded.mkdir(parents=True)
        binaries = {name: f'embedded-{name}'.encode()
                    for name in ('deltarelay', 'deltarelay-install', 'deltarelay-recover')}
        for name, data in binaries.items():
            (embedded / f'{name}-linux-amd64').write_bytes(data)
        calls = []
        with patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, '_MEIPASS', str(bundle), create=True), \
                patch.object(onboarding.shutil, 'which', return_value=None), \
                patch.object(onboarding, 'run_command',
                             side_effect=self.fake_runner(calls, machine='x86_64')):
            remote = self.subject.setup.install(onboarding.validate_request(REQUEST))
        self.assertEqual(len(calls), 4)
        preflight, upload, transfer, cleanup = calls
        self.assertIn('uname -s -m', preflight[0][-1])
        self.assertEqual(upload[1]['input'], binaries['deltarelay-install'])
        self.assertEqual(shlex.split(transfer[0][-1])[0], shlex.split(upload[0][-1].split(' && ')[0])[-1])
        self.assertTrue(cleanup[0][-1].startswith('rm -f -- '))
        provider = read_config(Path(remote['config_file']))
        self.assertEqual(provider['start_command'][0], '/remote/private/relay/deltarelay-recover')

    def test_source_setup_requires_go_when_binaries_are_not_embedded(self):
        self.subject = self.supervisor()
        calls = []
        with patch.object(onboarding.shutil, 'which', return_value=None), \
                patch.object(onboarding, 'run_command', side_effect=self.fake_runner(calls)), \
                self.assertRaisesRegex(ProviderError, '^setup_go_required$'):
            self.subject.setup.install(onboarding.validate_request(REQUEST))
        self.assertEqual([call[0][-1] for call in calls], ['uname -s -m'])
        self.assertFalse(self.subject.setup.pending.exists())

    def test_source_setup_requires_an_explicit_project_without_embedded_tools(self):
        config = json.loads(json.dumps(self.config))
        config['setup'].pop('project')
        subject = Supervisor(config)
        self.addCleanup(subject.close)
        calls = []
        with patch.object(onboarding.shutil, 'which', return_value='/usr/bin/go'), \
                patch.object(onboarding, 'run_command', side_effect=self.fake_runner(calls)), \
                self.assertRaisesRegex(ProviderError, '^setup_project_required$'):
            subject.setup.install(onboarding.validate_request(REQUEST))
        self.assertEqual([call[0][-1] for call in calls], ['uname -s -m'])
        self.assertFalse(subject.setup.pending.exists())

    def test_frozen_setup_requires_embedded_tools_without_falling_back_to_source(self):
        self.subject = self.supervisor()
        calls = []
        with patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, '_MEIPASS', str(self.root / 'missing-bundle'), create=True), \
                patch.object(onboarding.shutil, 'which', return_value='/usr/bin/go'), \
                patch.object(onboarding, 'run_command', side_effect=self.fake_runner(calls)), \
                self.assertRaisesRegex(ProviderError, '^embedded_tools_missing$'):
            self.subject.setup.install(onboarding.validate_request(REQUEST))
        self.assertEqual([call[0][-1] for call in calls], ['uname -s -m'])
        self.assertFalse(self.subject.setup.pending.exists())

    def test_upstreams_path_prefers_the_gateway_flag_and_falls_back_to_config_directory(self):
        config = {'setup': {'config_file': '/config/supervisor.toml'},
                  'components': {'gateway': {'command': ['@engine', 'gateway', '--upstreams', '/catalog.json']}}}
        self.assertEqual(onboarding.gateway_upstreams(config), Path('/catalog.json'))
        config['components'] = {}
        self.assertEqual(onboarding.gateway_upstreams(config), Path('/config/upstreams.json'))

    def test_setup_keeps_the_portable_file_and_resolves_the_running_provider(self):
        self.subject = self.supervisor()
        with patch.object(onboarding.shutil, 'which', return_value='/usr/bin/go'), \
                patch.object(onboarding, 'run_command', side_effect=self.fake_runner([])), \
                patch.object(self.subject, 'recover'):
            self.subject.submit_setup(REQUEST)
            self.assertTrue(self.subject.operation.acquire(timeout=10))
            self.subject.operation.release()
        self.assertEqual(read_config(self.path)['remote']['command'], ['@provider-ssh'])
        self.assertTrue(self.subject.config['remote']['command'][-1].endswith('/ssh.py'))
        # A portable file must still survive the supervisor's config reloads.
        self.assertIn(self.subject.reload_managed(), (False, True))

    def test_setup_rejects_invalid_assigned_port_before_saving_connection(self):
        self.subject = self.supervisor()
        with patch.object(onboarding, 'run_command', side_effect=self.fake_runner([], assigned_port=True)), \
                patch.object(onboarding.shutil, 'which', return_value='/usr/bin/go'), \
                self.assertRaisesRegex(ProviderError, '^invalid_setup_response$'):
            self.subject.setup.install(onboarding.validate_request(REQUEST))
        self.assertFalse(Path(self.config['relay_state_file']).exists())
        self.assertNotIn('remote', read_config(self.path))

    def test_setup_uses_configured_ssh_port_without_provider_credentials(self):
        self.subject = self.supervisor()
        calls = []
        def which(binary):
            return {'ssh': '/usr/bin/ssh', 'go': '/usr/bin/go'}.get(binary)
        with patch.dict(os.environ, {'PATH': '/usr/bin'}, clear=True), \
                patch.object(onboarding.shutil, 'which', side_effect=which), \
                patch.object(onboarding, 'run_command', side_effect=self.fake_runner(calls)):
            remote = self.subject.setup.install(onboarding.validate_request({**REQUEST, 'ssh_port': 2222}))
        self.assertEqual([command[0] for command, _ in calls],
                         ['/usr/bin/ssh', '/usr/bin/go', '/usr/bin/go', '/usr/bin/go',
                          '/usr/bin/ssh', '/usr/bin/ssh', '/usr/bin/ssh'])
        self.assertNotIn('pass_env', remote)
        self.assertEqual(remote['command'], ['@provider-ssh'])
        provider = read_config(Path(remote['config_file']))
        self.assertEqual(provider['host'], REQUEST['target'])
        self.assertEqual(provider['ssh_options'], ['-p', '2222'])
        self.assertEqual(read_config(self.path)['remote'], remote)

    def test_preflight_failures_allow_correction_but_uncertain_transfer_locks_destination(self):
        self.subject = self.supervisor()
        request = onboarding.validate_request(REQUEST)
        for fail, locked in [('preflight', False), ('upload', True), ('transfer', True)]:
            with self.subTest(fail=fail), patch.object(onboarding.shutil, 'which', return_value='/usr/bin/go'), \
                    patch.object(onboarding, 'run_command', side_effect=self.fake_runner([], fail)), self.assertRaises(ProviderError):
                self.subject.setup.install(request)
            self.assertEqual(self.subject.setup.pending.exists(), locked)
        token = Path(self.config['relay_token_file']).read_bytes()
        pending = self.subject.setup.pending.read_bytes()
        with self.assertRaisesRegex(ProviderError, '^setup_target_locked$'):
            self.subject.setup.request({**REQUEST, 'target': 'another-host'})
        with patch.object(onboarding.shutil, 'which', return_value='/usr/bin/go'), \
                patch.object(onboarding, 'run_command', side_effect=self.fake_runner([])):
            self.subject.setup.install(request)
        self.assertEqual(self.subject.setup.pending.read_bytes(), pending)
        self.assertEqual(Path(self.config['relay_token_file']).read_bytes(), token)

    def test_setup_with_a_retired_adapter_keeps_the_original_reservation(self):
        self.subject = self.supervisor()
        saved = {key: value for key, value in REQUEST.items() if key != 'confirmed'}
        saved['provider'] = 'previous_adapter'
        pending = json.dumps({'request': saved, 'state_id': IDENTITY}).encode()
        onboarding.create_file(self.subject.setup.pending, pending)
        self.assertEqual(self.subject.setup_status(), {
            'version': 1, 'available': False, 'required': True, 'busy': False,
            'last_error': 'setup_provider_unsupported', 'target': None,
        })
        with self.assertRaisesRegex(ProviderError, '^setup_target_locked$'):
            self.subject.submit_setup(REQUEST)
        self.assertEqual(self.subject.setup.pending.read_bytes(), pending)

    def test_user_configuration_edits_during_setup_are_preserved(self):
        self.subject = self.supervisor()
        edited = {**self.config, 'internet_check_url': 'https://example.org/'}
        write_config(self.path, edited)
        with patch.object(onboarding.shutil, 'which', return_value='/usr/bin/go'), \
                patch.object(onboarding, 'run_command', side_effect=self.fake_runner([])), \
                self.assertRaisesRegex(ProviderError, '^setup_configuration_changed$'):
            self.subject.setup.install(onboarding.validate_request(REQUEST))
        self.assertEqual(read_config(self.path), edited)

    def test_existing_pins_and_unsafe_token_files_are_not_replaced(self):
        subject = self.supervisor()
        pin = Path(self.config['relay_state_file'])
        pin.write_text(json.dumps(IDENTITY))
        pin.chmod(0o600)
        with self.assertRaisesRegex(ProviderError, '^identity_already_configured$'):
            subject.submit_setup(REQUEST)
        self.assertEqual(private_json(pin), IDENTITY)
        token = Path(self.config['relay_token_file'])
        token.symlink_to(pin)
        with self.assertRaises(OSError):
            onboarding.token_file(token)
        self.assertTrue(token.is_symlink())

    def test_private_control_api_accepts_setup_as_background_work_and_serializes_operations(self):
        subject = self.supervisor()
        # Keep the Unix socket path short on machines with long TMPDIR paths.
        with tempfile.TemporaryDirectory(prefix='drsetup-') as temporary:
            path = Path(temporary) / 's'
            with Server(str(path), Handler) as server:
                server.supervisor = subject
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self.addCleanup(server.shutdown)
                self.assertTrue(control_request(path, 'GET', '/setup')[1]['required'])
                started, finish = threading.Event(), threading.Event()

                def install(_):
                    started.set()
                    finish.wait(5)
                    raise ProviderError('command_failed')

                with patch.object(subject.setup, 'install', side_effect=install):
                    code, reply = control_request(path, 'POST', '/setup', REQUEST)
                    self.assertEqual((code, reply), (202, {'accepted': True}))
                    self.assertTrue(started.wait(2))
                    self.assertTrue(control_request(path, 'GET', '/setup')[1]['busy'])
                    self.assertEqual(control_request(path, 'POST', '/setup', REQUEST)[0], 409)
                    self.assertEqual(control_request(path, 'POST', '/action', {'component': 'all', 'action': 'recover'})[0], 409)
                    finish.set()
                    self.assertTrue(subject.operation.acquire(timeout=5))
                    subject.operation.release()
                self.assertEqual(subject.setup_status()['last_error'], 'command_failed')
                self.assertFalse(subject.setup_status()['busy'])


class RemoteInstallerTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name)
        self.root = self.parent / 'new-deployment'
        self.files = {'deltarelay': b'fixture-binary', 'relay.token': b'private-test-token\n',
                      'upstreams.json': b'[]', 'recover_relay.py': b'def ensure_relay(root, expected, port):\n return {"state_id": expected}\n'}

    def install(self, files=None):
        return install_relay.install(self.root, IDENTITY, 18787, archive(files or self.files))

    def test_new_install_and_resume_keep_credentials_identity_and_data(self):
        install_relay.inspect_root(self.root, IDENTITY, 18787)
        self.assertFalse(self.root.exists(), 'preflight must be read-only')
        self.assertEqual(self.install(), {'state_id': IDENTITY, 'root': str(self.root)})
        self.assertEqual((self.root / 'relay.token').stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.root / 'deltarelay').stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        saved = self.root / 'cache/saved-response'
        saved.write_text('must survive')
        self.install()
        self.assertEqual(saved.read_text(), 'must survive')
        self.assertEqual(json.loads((self.root / 'cache/mailbox/identity.json').read_text()), IDENTITY)

    def test_existing_directory_or_different_setup_is_never_adopted(self):
        self.root.mkdir(mode=0o700)
        saved = self.root / 'relay.token'
        saved.write_text('existing-secret')
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.install()
        self.assertEqual(saved.read_text(), 'existing-secret')
        self.assertFalse((self.root / '.setup.json').exists())

    def test_mismatched_files_and_identity_are_never_reset(self):
        self.install()
        with self.assertRaises(ValueError):
            install_relay.install(self.root, 'b' * 64, 18787, archive(self.files))
        with self.assertRaises(ValueError):
            self.install({**self.files, 'relay.token': b'replacement-token'})
        self.assertEqual((self.root / 'relay.token').read_bytes(), self.files['relay.token'])

    def test_archive_traversal_symlinks_and_extra_files_are_refused(self):
        with self.assertRaises(ValueError):
            self.install({**self.files, '../escaped': b'bad'})
        self.assertFalse((self.parent / 'escaped').exists())
        self.assertFalse((self.root / 'relay.token').exists())
        # A rejected archive can be resumed with the complete valid payload.
        self.install()
        other = self.parent / 'alias'
        other.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            install_relay.inspect_root(other, IDENTITY, 18787)


@unittest.skipUnless(os.environ.get('DELTARELAY_RECOVERY_TEST_BINARY'), 'set DELTARELAY_RECOVERY_TEST_BINARY for the real installer test')
class RealInstallerTest(RemoteInstallerTest):
    def real_files(self):
        return {**self.files, 'deltarelay': Path(os.environ['DELTARELAY_RECOVERY_TEST_BINARY']).read_bytes(),
                'recover_relay.py': (PROJECT / 'deploy/recover_relay.py').read_bytes(),
                'upstreams.json': (PROJECT / 'configs/upstreams.json').read_bytes()}

    def track_children(self):
        popen = subprocess.Popen

        def track(*args, **kwargs):
            child = popen(*args, **kwargs)

            def stop_relay():
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()

            self.addCleanup(stop_relay)
            return child

        return patch.object(subprocess, 'Popen', track)

    def test_real_relay_starts_and_resume_preserves_identity(self):
        files = self.real_files()
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        with self.track_children():
            result = install_relay.install(self.root, IDENTITY, port, archive(files))
            pid = (self.root / 'server.pid').read_bytes()
            self.assertEqual(result['state_id'], IDENTITY)
            install_relay.install(self.root, IDENTITY, port, archive(files))
            self.assertEqual((self.root / 'server.pid').read_bytes(), pid)

    def test_concurrent_ssh_installs_bind_distinct_ports_and_keep_separate_data(self):
        first = self.real_files()
        second = {**first, 'relay.token': b'second-private-token\n'}
        other_root, other_identity = self.parent / 'second-deployment', 'b' * 64
        body = self.parent / 'test-body.json'
        body.write_text('{"test":"same body sent to two different relays"}')

        def sync(root, port):
            command = [str(root / 'deltarelay'), 'sync', '--input', str(body),
                       '--server', f'http://127.0.0.1:{port}', '--token-file', str(root / 'relay.token'),
                       '--state-dir', str(root / 'client-state')]
            result = subprocess.run(command, capture_output=True, check=True, timeout=10)
            return json.loads(result.stdout)['uploaded_chunks']

        with socket.socket() as occupied, self.track_children():
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            preferred = occupied.getsockname()[1]
            with ThreadPoolExecutor(max_workers=2) as pool:
                one = pool.submit(install_relay.install, self.root, IDENTITY, preferred, archive(first), auto_port=True)
                two = pool.submit(install_relay.install, other_root, other_identity, preferred, archive(second), auto_port=True)
                first_result, second_result = one.result(timeout=15), two.result(timeout=15)
            port, other_port = first_result['remote_port'], second_result['remote_port']
            self.assertEqual(len({preferred, port, other_port}), 3)
            self.assertLessEqual(abs(port - preferred), 8)
            self.assertLessEqual(abs(other_port - preferred), 8)
            for root, identity in ((self.root, IDENTITY), (other_root, other_identity)):
                self.assertEqual(root.stat().st_mode & 0o777, 0o700)
                self.assertEqual((root / 'relay.token').stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads((root / 'cache/mailbox/identity.json').read_text()), identity)
            self.assertGreater(sync(self.root, port), 0)
            self.assertEqual(sync(self.root, port), 0)
            self.assertGreater(sync(other_root, other_port), 0, 'the other relay must have a cold cache')
            with self.assertRaisesRegex(ValueError, 'already exists'):
                install_relay.install(self.root, other_identity, preferred, archive(second), auto_port=True)
            first_pid = (self.root / 'server.pid').read_bytes()
            second_pid = (other_root / 'server.pid').read_bytes()
            self.assertEqual(install_relay.install(self.root, IDENTITY, preferred, archive(first), auto_port=True), first_result)
            self.assertEqual((self.root / 'server.pid').read_bytes(), first_pid)
            restarted = recover_relay.restart_relay(self.root, IDENTITY, port, auto_port=True)
            self.assertTrue(restarted['started'])
            self.assertEqual(restarted['port'], port)
            self.assertEqual((other_root / 'server.pid').read_bytes(), second_pid)
            self.assertEqual(sync(self.root, port), 0)
            self.assertEqual(sync(other_root, other_port), 0)

    def test_ssh_install_uses_kernel_port_when_adjacent_ports_are_busy(self):
        with ExitStack() as resources:
            resources.enter_context(self.track_children())
            occupied = resources.enter_context(socket.socket())
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            preferred = occupied.getsockname()[1]
            step = -1 if preferred + 8 > 65535 else 1
            blocked = range(preferred, preferred + 9 * step, step)
            for port in list(blocked)[1:]:
                listener = resources.enter_context(socket.socket())
                try:
                    listener.bind(('127.0.0.1', port))
                except OSError as error:
                    self.skipTest(f'Could not reserve adjacent fixture ports: {error}')
                listener.listen()
            result = install_relay.install(self.root, IDENTITY, preferred, archive(self.real_files()), auto_port=True)
            self.assertNotIn(result['remote_port'], blocked)
            record = self.root / 'cache/.listener.json'
            self.assertEqual(record.stat().st_mode & 0o777, 0o600)
            self.assertEqual(private_json(record)['port'], result['remote_port'])
