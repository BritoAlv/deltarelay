"""Tests for the release profile generator and production config seeder."""

import importlib.util
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from config_io import read_config, write_config
from supervision import config as supervision_config
from supervision import runtime_paths


REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_TMP = REPO_ROOT / '.runtime/test-tmp'


def load_profile_tool():
    spec = importlib.util.spec_from_file_location(
        'deltarelay_profile_tool', REPO_ROOT / 'tools/profile.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


profile_tool = load_profile_tool()
IDENTITY = 'a' * 64
REMOTE_ROOT = '/root/.local/share/deltarelay/release-test'


class ProfileToolTestCase(unittest.TestCase):
    def setUp(self):
        TEST_TMP.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.temporary = tempfile.TemporaryDirectory(dir=TEST_TMP)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / 'repo'
        (self.repo / 'configs').mkdir(parents=True)
        (self.repo / 'configs/upstreams.json').write_text(json.dumps([
            {'name': 'openai', 'origin': 'https://api.openai.com', 'path_prefix': '/v1/'},
        ]))

    def assert_private_file(self, path):
        self.assertEqual(path.stat().st_mode & 0o777, 0o600, str(path))

    def assert_private_directory(self, path):
        self.assertEqual(path.stat().st_mode & 0o777, 0o700, str(path))


class TestProfileTest(ProfileToolTestCase):
    def test_creates_isolated_profile_without_frontends(self):
        outputs, summary = [], []
        created = profile_tool.create_test_profile(
            root=self.root / 'profile', repo_root=self.repo, report=outputs.append)
        summary.append(created)

        config_file = Path(created['config'])
        config = read_config(config_file)
        self.assertEqual(config['name'], 'release-test')
        self.assertEqual(config['project_root'], str(self.root / 'profile'))
        self.assertEqual(config['profile'], str(self.root / 'profile/state'))
        self.assertEqual(config['relay_url'], 'http://127.0.0.1:19787')
        self.assertEqual(config['gateway_url'], 'http://127.0.0.1:19788')
        self.assertEqual(config['gate_url'], 'http://127.0.0.1:19799')
        self.assertEqual(config['usage_sample_interval'], 0)
        self.assertEqual(config['setup'], {'config_file': str(config_file)})
        self.assertNotIn('opencode_directory', config)
        self.assertEqual(set(config['components']), {'dashboard', 'gateway'})
        self.assertNotIn('opencode_service_file', config)

        dashboard = config['components']['dashboard']
        gateway = config['components']['gateway']
        self.assertEqual(dashboard['command'][0], '@engine')
        self.assertEqual(dashboard['port'], 19790)
        self.assertEqual(dashboard['pid_file'], str(self.root / 'profile/state/dashboard.pid'))
        self.assertIn('@assets', dashboard['command'])
        self.assertNotIn('--opencode-service-file', dashboard['command'])
        self.assertEqual(gateway['port'], 19788)
        self.assertEqual(gateway['command'][1], 'gateway')
        self.assertEqual(gateway['command'][gateway['command'].index('--history-host') + 1],
                         'release-test')
        self.assertEqual(gateway['command'][gateway['command'].index('--state-dir') + 1],
                         str(self.root / 'profile/state'))
        self.assertNotIn('--opencode-service-file', gateway['command'])

        local = Path(created['local_token'])
        relay = Path(created['relay_token'])
        upstreams = Path(created['upstreams'])
        for path in (config_file, local, relay, upstreams):
            self.assert_private_file(path)
        for path in (self.root / 'profile', self.root / 'profile/config',
                     self.root / 'profile/state'):
            self.assert_private_directory(path)
        local_secret = local.read_text().strip()
        relay_secret = relay.read_text().strip()
        self.assertRegex(local_secret, re.compile(r'^[0-9a-f]{64}$'))
        self.assertRegex(relay_secret, re.compile(r'^[0-9a-f]{64}$'))
        self.assertNotEqual(local_secret, relay_secret)
        self.assertEqual(read_config(upstreams), [
            {'name': 'openai', 'origin': 'https://api.openai.com', 'path_prefix': '/v1/'},
        ])

        validation = runtime_paths.resolve_config(config, config_file)
        supervision_config.validate(validation)
        self.assertEqual(Path(validation['components']['dashboard']['command'][0]),
                         REPO_ROOT / 'bin/deltarelay')

        rendered = '\n'.join(outputs)
        self.assertIn(str(self.repo / '.release/current/bin/deltarelay'), rendered)
        self.assertIn(f'start --config {config_file} --no-frontend', rendered)
        self.assertIn('setup deltarelay-vps /root/.local/share/deltarelay/release-test', rendered)
        self.assertIn('--ssh-port 22 --remote-port 18787 --wait', rendered)

    def test_release_root_override_changes_printed_commands(self):
        bundle = self.root / 'bundle'
        created = profile_tool.create_test_profile(
            root=self.root / 'profile', repo_root=self.repo, release_root=bundle,
            report=lambda _: None)
        self.assertEqual(created['release_root'], str(bundle))
        self.assertEqual(created['start_command'][0], str(bundle / 'current/bin/deltarelay'))
        self.assertEqual(created['setup_command'][0], str(bundle / 'current/bin/deltarelay'))

    def test_service_file_adds_gate_and_read_only_flags(self):
        service = self.root / 'service.json'
        write_config(service, {'version': 1, 'port': 9000})
        outputs = []
        created = profile_tool.create_test_profile(
            root=self.root / 'profile', repo_root=self.repo,
            opencode_service_file=service, report=outputs.append)
        config = read_config(created['config'])

        self.assertEqual(config['opencode_service_file'], str(service))
        self.assertNotIn('opencode_directory', config)
        gate = config['components']['gate']
        self.assertEqual(gate['port'], 19799)
        self.assertEqual(gate['command'][gate['command'].index('--service-file') + 1], str(service))
        self.assertNotIn('--workspace-directory', gate['command'])
        for name in ('dashboard', 'gateway'):
            command = config['components'][name]['command']
            self.assertEqual(command[command.index('--opencode-service-file') + 1], str(service))
        self.assertEqual(service.read_text(), '{"version": 1, "port": 9000}\n')
        self.assert_private_file(service)

    def test_explicit_workspace_is_used_for_plugin_checks(self):
        service = self.root / 'service.json'
        write_config(service, {'version': 1, 'port': 9000})
        workspace = self.root / 'workspace'
        workspace.mkdir()
        created = profile_tool.create_test_profile(
            root=self.root / 'profile', repo_root=self.repo, workspace=workspace,
            opencode_service_file=service, report=lambda _: None)
        config = read_config(created['config'])

        self.assertEqual(config['opencode_directory'], str(workspace))
        gate = config['components']['gate']
        self.assertEqual(gate['command'][gate['command'].index('--workspace-directory') + 1],
                         str(workspace))

    def test_refuses_overwrite_until_forced_and_regenerates_tokens(self):
        args = dict(root=self.root / 'profile', repo_root=self.repo, report=lambda _: None)
        created = profile_tool.create_test_profile(**args)
        local = Path(created['local_token'])
        relay = Path(created['relay_token'])
        before = (local.read_bytes(), relay.read_bytes())

        with self.assertRaisesRegex(profile_tool.ProfileToolError, 'use --force'):
            profile_tool.create_test_profile(**args)
        self.assertEqual((local.read_bytes(), relay.read_bytes()), before)

        profile_tool.create_test_profile(**args, force=True)
        self.assertNotEqual(local.read_bytes(), before[0])
        self.assertNotEqual(relay.read_bytes(), before[1])
        self.assert_private_file(local)
        self.assert_private_file(relay)
        self.assertEqual(read_config(created['config'])['name'], 'release-test')


class ProductionSeedTest(ProfileToolTestCase):
    def setUp(self):
        super().setUp()
        self.source = self.root / 'live/supervisor.json'
        self.provider_source = self.root / 'live/provider.json'
        self.out = self.root / 'staging/supervisor.toml'
        self.provider_out = self.root / 'staging/provider.toml'
        (self.root / 'live').mkdir()
        self.supervisor = {
            'version': 1,
            'profile': '/live/state',
            'relay_url': 'http://127.0.0.1:18787',
            'gateway_url': 'http://127.0.0.1:18788',
            'gate_url': 'http://127.0.0.1:18789',
            'gate_default': True,
            'relay_token_file': '/live/relay.token',
            'local_token_file': '/live/local.token',
            'relay_state_file': '/live/state/relay-state.json',
            'opencode_service_file': '/live/state/opencode/service.json',
            'opencode_directory': '/live',
            'usage_sample_interval': 3600,
            'internet_check_url': 'https://example.com/',
            'vscode': {'open_command': ['/usr/bin/code', '--new-window']},
            'setup': {'project': '/live', 'config_file': str(self.source)},
            'remote': {
                'command': ['/usr/bin/python3', '-B', '/live/deploy/providers/ssh.py'],
                'config_file': str(self.provider_source),
                'timeout_seconds': 180,
            },
            'components': {
                'dashboard': {
                    'command': ['/live/bin/deltarelay', 'dashboard', '--listen', '127.0.0.1:8790',
                                '--gateway', 'http://127.0.0.1:18788',
                                '--local-token-file', '/live/local.token',
                                '--assets', '/live/web/dist',
                                '--opencode-service-file', '/live/state/opencode/service.json'],
                    'pid_file': '/live/state/dashboard.pid',
                    'port': 8790,
                },
                'gate': {
                    'command': ['/live/bin/deltarelay', 'gate', '--listen', '127.0.0.1:18789',
                                '--service-file', '/live/state/opencode/service.json',
                                '--gateway', 'http://127.0.0.1:18788'],
                    'pid_file': '/live/state/gate.pid',
                    'port': 18789,
                },
                'gateway': {
                    'command': ['/live/bin/deltarelay', 'gateway', '--listen', '127.0.0.1:18788',
                                '--server', 'http://127.0.0.1:18787',
                                '--history-host', 'deltarelay-vps'],
                    'pid_file': '/live/state/gateway.pid',
                    'port': 18788,
                },
                'opencode': {
                    'start_command': ['/live/profile-opencode.sh', 'service', 'start'],
                    'restart_command': ['/live/profile-opencode.sh', 'service', 'restart'],
                    'stop_command': ['/live/profile-opencode.sh', 'service', 'stop'],
                },
                'desktop': {
                    'command': ['/live/launch-desktop.sh'],
                    'match': ['/opt/OpenCode/ai.opencode', '--user-data-dir=/live/desktop'],
                    'pid_file': '/live/state/desktop.pid',
                },
                'openchamber': {
                    'command': ['/live/deploy/openchamber/start-openchamber.sh'],
                    'match': ['/opt/OpenChamber/openchamber', '--user-data-dir=/live/combined'],
                    'pid_file': '/live/state/openchamber.pid',
                    'env': {
                        'DELTARELAY_OPENCHAMBER_STATE': '/live/combined',
                        'DELTARELAY_GATE_URL': 'http://127.0.0.1:18789',
                        'DELTARELAY_OPENCODE_CONFIG_DIR': '/live/config/opencode',
                    },
                },
            },
        }
        start = ['/usr/bin/python3', '-B', '/live/deploy/recover_relay.py',
                 '--root', REMOTE_ROOT, '--expected-state-id', IDENTITY,
                 '--port', '18787', '--auto-port']
        self.provider = {
            'relay_url': 'http://127.0.0.1:18787',
            'remote_port': 18787,
            'host': 'deltarelay-vps',
            'ssh_options': ['-p', '22'],
            'relay_state_file': REMOTE_ROOT + '/cache/mailbox/identity.json',
            'start_command': start,
            'restart_command': [*start, '--restart'],
        }
        write_config(self.source, self.supervisor)
        write_config(self.provider_source, self.provider)

    def seed(self, **overrides):
        arguments = dict(source=self.source, out=self.out, provider_out=self.provider_out,
                         project_root=self.repo, report=lambda _: None)
        arguments.update(overrides)
        return profile_tool.seed_production(**arguments)

    def test_converts_supervisor_and_provider_without_touching_sources(self):
        source_before = self.source.read_bytes()
        provider_before = self.provider_source.read_bytes()
        summary = self.seed()

        self.assertEqual(self.source.read_bytes(), source_before)
        self.assertEqual(self.provider_source.read_bytes(), provider_before)
        self.assert_private_file(self.out)
        self.assert_private_file(self.provider_out)

        config = read_config(self.out)
        self.assertEqual(config['name'], 'production')
        self.assertEqual(config['project_root'], str(self.repo))
        self.assertEqual(config['profile'], '/live/state')
        self.assertEqual(config['relay_token_file'], '/live/relay.token')
        self.assertEqual(config['local_token_file'], '/live/local.token')
        self.assertEqual(config['relay_state_file'], '/live/state/relay-state.json')
        self.assertEqual(config['opencode_service_file'], '/live/state/opencode/service.json')
        self.assertEqual(config['opencode_directory'], '/live')
        self.assertEqual(config['usage_sample_interval'], 3600)
        self.assertEqual(config['vscode'], self.supervisor['vscode'])
        self.assertEqual(config['setup'], {'config_file': str(self.out)})
        self.assertEqual(config['remote'], {
            'command': ['@provider-ssh'],
            'config_file': str(self.provider_out),
            'timeout_seconds': 180,
        })

        for name in ('dashboard', 'gate', 'gateway'):
            self.assertEqual(config['components'][name]['command'][0], '@engine')
            original = self.supervisor['components'][name]['command']
            self.assertEqual(config['components'][name]['command'][1],
                             original[1])
            self.assertEqual(config['components'][name]['pid_file'],
                             self.supervisor['components'][name]['pid_file'])
            self.assertEqual(config['components'][name]['port'],
                             self.supervisor['components'][name]['port'])
        dashboard_command = config['components']['dashboard']['command']
        self.assertEqual(dashboard_command[dashboard_command.index('--assets') + 1], '@assets')
        self.assertEqual(config['components']['gateway']['command'][-1], 'deltarelay-vps')
        self.assertEqual(config['components']['opencode'],
                         self.supervisor['components']['opencode'])
        self.assertEqual(config['components']['desktop'],
                         self.supervisor['components']['desktop'])
        openchamber = config['components']['openchamber']
        self.assertEqual(openchamber['command'], ['@openchamber'])
        self.assertEqual(openchamber['env'],
                         self.supervisor['components']['openchamber']['env'])
        self.assertEqual(openchamber['match'],
                         self.supervisor['components']['openchamber']['match'])
        self.assertEqual(openchamber['pid_file'], '/live/state/openchamber.pid')

        expected_start = [
            REMOTE_ROOT + '/deltarelay-recover', '--root', REMOTE_ROOT,
            '--expected-state-id', IDENTITY, '--port', '18787', '--auto-port',
        ]
        provider = read_config(self.provider_out)
        self.assertEqual(provider['start_command'], expected_start)
        self.assertEqual(provider['restart_command'], [*expected_start, '--restart'])
        for key in ('relay_url', 'remote_port', 'host', 'ssh_options', 'relay_state_file'):
            self.assertEqual(provider[key], self.provider[key])
        self.assertEqual(summary['recover_helper'], REMOTE_ROOT + '/deltarelay-recover')

        resolved = runtime_paths.resolve_config(config, self.out)
        supervision_config.validate(resolved)
        self.assertEqual(resolved['remote']['command'][-1],
                         str(REPO_ROOT / 'deploy/providers/ssh.py'))

    def test_prints_readiness_and_cutover_warnings(self):
        outputs = []
        self.seed(report=outputs.append)
        rendered = '\n'.join(outputs)
        self.assertIn('readiness:  ok', rendered)
        self.assertIn('production services were not restarted', rendered)
        self.assertIn('must be installed at ' + REMOTE_ROOT + '/deltarelay-recover',
                      rendered)

    def test_preserves_an_existing_go_recovery_command(self):
        start = [REMOTE_ROOT + '/deltarelay-recover', '--root', REMOTE_ROOT,
                 '--expected-state-id', IDENTITY, '--port', '18787']
        self.provider['start_command'] = start
        self.provider['restart_command'] = [*start, '--restart']
        write_config(self.provider_source, self.provider)
        provider_before = self.provider_source.read_bytes()

        summary = self.seed()
        self.assertEqual(self.provider_source.read_bytes(), provider_before)
        self.assertEqual(read_config(self.provider_out), self.provider)
        self.assertEqual(summary['remote_root'], REMOTE_ROOT)

    def test_refuses_existing_outputs_and_source_paths(self):
        self.seed()
        config_before = self.out.read_bytes()
        provider_before = self.provider_out.read_bytes()
        with self.assertRaisesRegex(profile_tool.ProfileToolError, 'use --force'):
            self.seed()
        self.assertEqual(self.out.read_bytes(), config_before)
        self.assertEqual(self.provider_out.read_bytes(), provider_before)

        with self.assertRaisesRegex(profile_tool.ProfileToolError, 'source'):
            self.seed(out=self.source, force=True)
        with self.assertRaisesRegex(profile_tool.ProfileToolError, 'source'):
            self.seed(provider_out=self.provider_source, force=True)
        self.assertEqual(self.source.read_bytes(), json.dumps(
            self.supervisor).encode() + b'\n')
        self.assertEqual(self.provider_source.read_bytes(), json.dumps(
            self.provider).encode() + b'\n')

        self.seed(force=True)
        self.assertTrue(self.out.is_file())
        self.assertTrue(self.provider_out.is_file())

    def test_rejects_openchamber_without_absolute_opencode_config_dir(self):
        del self.supervisor['components']['openchamber']['env']['DELTARELAY_OPENCODE_CONFIG_DIR']
        write_config(self.source, self.supervisor)
        with self.assertRaisesRegex(profile_tool.ProfileToolError, 'DELTARELAY_OPENCODE_CONFIG_DIR'):
            self.seed()
        self.supervisor['components']['openchamber']['env']['DELTARELAY_OPENCODE_CONFIG_DIR'] = 'relative/opencode'
        write_config(self.source, self.supervisor)
        with self.assertRaisesRegex(profile_tool.ProfileToolError, 'DELTARELAY_OPENCODE_CONFIG_DIR'):
            self.seed()
        self.assertFalse(self.out.exists())

    def test_rejects_outputs_that_are_not_toml(self):
        with self.assertRaisesRegex(profile_tool.ProfileToolError, 'toml'):
            self.seed(out=self.root / 'supervisor.json')
        self.assertFalse((self.root / 'supervisor.json').exists())

    def test_cli_writes_files_and_reports_refusals(self):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = profile_tool.main([
                'seed-production', '--source', str(self.source), '--out', str(self.out),
                '--provider-out', str(self.provider_out), '--project-root', str(self.repo),
            ])
        self.assertEqual(code, 0)
        self.assertTrue(self.out.is_file())
        self.assertIn('readiness:  ok', output.getvalue())
        self.assertIn('not restarted', output.getvalue())

        errors = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(errors):
            code = profile_tool.main([
                'seed-production', '--source', str(self.source), '--out', str(self.out),
                '--provider-out', str(self.provider_out), '--project-root', str(self.repo),
            ])
        self.assertEqual(code, 1)
        self.assertIn('use --force', errors.getvalue())


if __name__ == '__main__':
    unittest.main()
