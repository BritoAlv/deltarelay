import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import cli
import install_cli
from config_io import read_config, write_config
from remote_provider import ProviderError
from supervision import onboarding, runtime_paths
from supervision.config import validate


PROJECT = Path(__file__).resolve().parents[1]


class RuntimePathsTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('DELTARELAY_RELEASE_ROOT', None)

    def binary(self, directory):
        """Create a release bin directory with launcher, Python bundle, and engine."""
        directory.mkdir(parents=True, exist_ok=True)
        executable = directory / 'deltarelay'
        executable.write_text('')
        (directory / 'deltarelay-python').write_text('')
        (directory / 'deltarelay-engine').write_text('')
        return executable

    def frozen_root(self, executable):
        with patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, 'executable', str(executable)):
            return runtime_paths.release_root()

    def test_release_root_flat_layout_works_before_configuration_exists(self):
        release = self.root / 'release'
        executable = self.binary(release / 'bin')
        self.assertFalse((release / 'config').exists())
        with patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, 'executable', str(executable)):
            self.assertEqual(runtime_paths.release_root(), release)
            self.assertEqual(runtime_paths.code_root(), release)
            self.assertEqual(runtime_paths.engine_path(), release / 'bin/deltarelay-engine')

    def test_release_root_current_layout_uses_the_unresolved_invocation_path(self):
        release = self.root / 'release'
        executable = self.binary(release / 'current/bin')
        self.assertEqual(self.frozen_root(executable), release)

    def test_release_root_versions_layout_skips_the_version_level(self):
        release = self.root / 'release'
        executable = self.binary(release / 'versions/build-1/bin')
        self.assertEqual(self.frozen_root(executable), release)

    def test_release_root_current_symlink_resolves_to_the_release_root(self):
        release = self.root / 'release'
        target = self.binary(release / 'versions/build-2/bin')
        (release / 'current').symlink_to(target.parent.parent, target_is_directory=True)
        executable = release / 'current/bin/deltarelay'
        self.assertEqual(self.frozen_root(executable), release)

    def test_release_root_layout_fallbacks_work_without_an_engine_marker(self):
        release = self.root / 'release'
        for relative in ('bin', 'current/bin', 'versions/build-3/bin'):
            with self.subTest(relative=relative):
                executable = release / relative / 'deltarelay'
                executable.parent.mkdir(parents=True, exist_ok=True)
                executable.write_text('')
                self.assertEqual(self.frozen_root(executable), release)

    def test_release_root_symlinked_launcher_from_path_finds_its_bundle(self):
        release = self.root / 'release'
        target = self.binary(release / 'bin')
        launcher = self.root / 'home/.local/bin/deltarelay'
        launcher.parent.mkdir(parents=True)
        launcher.symlink_to(target)
        self.assertEqual(self.frozen_root(launcher), release)

    def test_release_root_env_override_and_source_fallback(self):
        release = self.root / 'release'
        with patch.object(runtime_paths, 'frozen', return_value=False), \
                patch.dict(os.environ, {'DELTARELAY_RELEASE_ROOT': str(release)}):
            self.assertEqual(runtime_paths.release_root(), release)
        executable = self.binary(release / 'bin')
        with patch.object(runtime_paths, 'frozen', return_value=False), \
                patch.object(sys, 'executable', str(executable)), \
                patch.dict(os.environ):
            os.environ.pop('DELTARELAY_RELEASE_ROOT', None)
            self.assertIsNone(runtime_paths.release_root())

    def test_source_placeholders_expand_from_the_checkout(self):
        config_file = self.root / 'config/supervisor.toml'
        config_file.parent.mkdir()
        write_config(config_file, {
            'version': 1,
            'profile': str(self.root / 'profile'),
            'relay_token_file': str(self.root / 'relay.token'),
            'local_token_file': str(self.root / 'local.token'),
            'relay_state_file': str(self.root / 'relay-state.json'),
            'remote': {'command': ['@provider-ssh'], 'config_file': str(self.root / 'provider.json')},
            'components': {
                'dashboard': {'command': ['@engine', 'dashboard', '--assets', '@assets'],
                              'pid_file': str(self.root / 'dashboard.pid')},
                'openchamber': {'command': ['@openchamber'], 'pid_file': str(self.root / 'openchamber.pid')},
            },
        })
        with patch.object(runtime_paths, 'frozen', return_value=False):
            config = runtime_paths.load_runtime_config(config_file)
            self.assertEqual(runtime_paths.engine_path(), PROJECT / 'bin/deltarelay')
        self.assertEqual(config['components']['dashboard']['command'],
                         [str(PROJECT / 'bin/deltarelay'), 'dashboard', '--assets',
                          str(PROJECT / 'web/dist')])
        self.assertEqual(config['remote']['command'],
                         [sys.executable, '-B', str(PROJECT / 'deploy/providers/ssh.py')])
        self.assertEqual(config['components']['openchamber']['command'],
                         [str(PROJECT / 'deploy/openchamber/start-openchamber.sh')])

    def test_frozen_placeholders_use_the_release_python_bundle(self):
        release = self.root / 'release'
        executable = release / 'bin/deltarelay-python'
        config_file = release / 'config/deltarelay/supervisor.toml'
        config_file.parent.mkdir(parents=True)
        write_config(config_file, {
            'version': 1, 'project_root': str(release),
            'relay_url': 'http://127.0.0.1:8787', 'gateway_url': 'http://127.0.0.1:8788',
            'profile': str(release / 'state/default'),
            'relay_token_file': str(release / 'config/deltarelay/relay.token'),
            'local_token_file': str(release / 'config/deltarelay/local.token'),
            'relay_state_file': str(release / 'state/default/relay-state.json'),
            'remote': {'command': ['@provider-ssh'],
                       'config_file': str(release / 'config/deltarelay/provider.json')},
            'components': {
                'dashboard': {'command': ['@engine', 'dashboard', '--assets', '@assets'],
                              'pid_file': str(release / 'state/default/dashboard.pid')},
                'openchamber': {'command': ['@openchamber'],
                                'pid_file': str(release / 'state/default/openchamber.pid')},
            },
        })
        with patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, 'executable', str(executable)), \
                patch.dict(os.environ):
            os.environ.pop('DELTARELAY_RELEASE_ROOT', None)
            self.assertTrue(runtime_paths.frozen())
            self.assertEqual(runtime_paths.release_root(), release)
            self.assertEqual(runtime_paths.code_root(), release)
            self.assertEqual(runtime_paths.engine_path(), release / 'bin/deltarelay-engine')
            config = runtime_paths.load_runtime_config(config_file)
        command = config['components']['dashboard']['command']
        self.assertEqual(command[:2], [str(release / 'bin/deltarelay-engine'), 'dashboard'])
        self.assertEqual(command[command.index('--assets') + 1], '')
        self.assertEqual(config['remote']['command'], [str(executable), '--internal-provider-ssh'])
        self.assertEqual(config['components']['openchamber']['command'],
                         [str(executable), '--internal-openchamber'])
        validate(config)

    def test_relative_paths_and_command_flags_resolve_against_the_config_parent(self):
        config_file = self.root / 'config/supervisor.json'
        home = self.root / 'home'
        config_file.parent.mkdir()
        original = {
            'version': 1, 'name': 'alpha', 'project_root': 'checkout',
            'profile': 'state/profile',
            'relay_token_file': 'secrets/relay.token',
            'local_token_file': '~/local.token',
            'relay_state_file': 'state/relay-state.json',
            'opencode_service_file': 'state/opencode/service.json',
            'opencode_directory': 'workspace',
            'remote': {'command': ['/bin/true'], 'config_file': 'provider.json'},
            'setup': {'project': 'checkout', 'config_file': 'supervisor.json'},
            'components': {
                'dashboard': {
                    'command': ['@engine', 'dashboard', '--local-token-file', 'secrets/local.token',
                                '--data=relative/data'],
                    'pid_file': 'pids/dashboard.pid',
                },
                'gateway': {
                    'command': ['bin/engine', 'gateway', '--state-dir', 'relative/state',
                                '--match', 'relative/marker'],
                    'match': ['--state-dir', 'relative/marker'],
                    'pid_file': 'pids/gateway.pid',
                },
            },
            'vscode': {'open_command': ['/usr/bin/code', '--pid-file', 'open.pid']},
        }
        write_config(config_file, original)
        with patch.dict(os.environ, {'HOME': str(home)}), \
                patch.object(runtime_paths, 'frozen', return_value=False):
            config = runtime_paths.load_runtime_config(config_file)
            project = runtime_paths.data_project_root(config, config_file)
        base = config_file.parent
        self.assertEqual(config['project_root'], str(base / 'checkout'))
        self.assertEqual(config['profile'], str(base / 'state/profile'))
        self.assertEqual(Path(config['relay_token_file']), base / 'secrets/relay.token')
        self.assertEqual(Path(config['local_token_file']), home / 'local.token')
        self.assertEqual(Path(config['relay_state_file']), base / 'state/relay-state.json')
        self.assertEqual(Path(config['opencode_service_file']), base / 'state/opencode/service.json')
        self.assertEqual(Path(config['opencode_directory']), base / 'workspace')
        self.assertEqual(Path(config['setup']['project']), base / 'checkout')
        self.assertEqual(Path(config['setup']['config_file']), base / 'supervisor.json')
        self.assertEqual(Path(config['remote']['config_file']), base / 'provider.json')
        self.assertEqual(Path(config['components']['dashboard']['pid_file']), base / 'pids/dashboard.pid')
        command = config['components']['dashboard']['command']
        self.assertEqual(Path(command[command.index('--local-token-file') + 1]), base / 'secrets/local.token')
        self.assertIn(f'--data={base / "relative/data"}', command)
        gateway = config['components']['gateway']
        self.assertEqual(Path(gateway['command'][gateway['command'].index('--state-dir') + 1]),
                         base / 'relative/state')
        self.assertEqual(gateway['match'], ['--state-dir', 'relative/marker'])
        self.assertEqual(Path(config['vscode']['open_command'][2]), base / 'open.pid')
        self.assertEqual(project, base / 'checkout')
        self.assertEqual(original['profile'], 'state/profile')

    def test_project_root_isolates_data_and_defaults_to_the_source_checkout(self):
        with patch.object(runtime_paths, 'frozen', return_value=False):
            self.assertEqual(runtime_paths.data_project_root({}, self.root / 'supervisor.toml'), PROJECT)
            config = {'project_root': str(self.root / 'isolated')}
            self.assertEqual(runtime_paths.data_project_root(config, self.root / 'supervisor.toml'),
                             self.root / 'isolated')
            relative = {'project_root': 'isolated'}
            self.assertEqual(runtime_paths.data_project_root(relative, self.root / 'supervisor.toml'),
                             self.root / 'isolated')

    def test_resolve_path_rejects_empty_and_keeps_absolute_paths(self):
        with self.assertRaises(ValueError):
            runtime_paths.resolve_path('', self.root)
        self.assertEqual(runtime_paths.resolve_path('/absolute/path', self.root), Path('/absolute/path'))
        self.assertEqual(runtime_paths.resolve_path('relative', self.root), self.root / 'relative')

    def test_default_config_prefers_toml_then_a_legacy_json_file(self):
        settings = self.root / 'settings'
        directory = settings / 'deltarelay'
        with patch.dict(os.environ, {'XDG_CONFIG_HOME': str(settings)}), \
                patch.object(runtime_paths, 'frozen', return_value=False):
            self.assertEqual(cli.default_config(), directory / 'supervisor.toml')
            directory.mkdir(parents=True)
            (directory / 'supervisor.json').write_text('{}')
            self.assertEqual(cli.default_config(), directory / 'supervisor.json')
            (directory / 'supervisor.toml').write_text('version = 1\n')
            self.assertEqual(cli.default_config(), directory / 'supervisor.toml')

    def test_default_config_in_a_release_stays_inside_the_bundle(self):
        release = self.root / 'release'
        with patch.object(runtime_paths, 'frozen', return_value=True), \
                patch.dict(os.environ, {'DELTARELAY_RELEASE_ROOT': str(release)}):
            self.assertEqual(cli.default_config(), release / 'config/deltarelay/supervisor.toml')

    def test_source_create_config_writes_portable_placeholders(self):
        path = self.root / 'config/supervisor.toml'
        with patch.dict(os.environ, {'XDG_STATE_HOME': str(self.root / 'state')}), \
                patch.object(runtime_paths, 'frozen', return_value=False):
            onboarding.create_config(PROJECT, path)
        text = path.read_text()
        self.assertIn('"@engine"', text)
        self.assertIn('"@assets"', text)
        self.assertNotIn(str(PROJECT / 'bin/deltarelay'), text)
        config = read_config(path)
        self.assertEqual(config['name'], 'default')
        self.assertEqual(Path(config['project_root']), PROJECT)
        self.assertEqual(Path(config['setup']['project']), PROJECT)
        self.assertEqual(Path(config['profile']), self.root / 'state/deltarelay')
        self.assertNotIn('opencode_directory', config)
        self.assertNotIn('--workspace-directory', config['components']['gate']['command'])
        self.assertEqual(config['components']['dashboard']['command'][0], '@engine')
        command = config['components']['dashboard']['command']
        self.assertEqual(command[command.index('--assets') + 1], '@assets')
        resolved = runtime_paths.resolve_config(config, path)
        self.assertEqual(resolved['components']['dashboard']['command'][0], str(PROJECT / 'bin/deltarelay'))
        validate(resolved)

    def test_create_config_uses_only_an_explicit_workspace(self):
        path = self.root / 'config/supervisor.toml'
        workspace = self.root / 'workspace'
        workspace.mkdir()
        with patch.dict(os.environ, {'XDG_STATE_HOME': str(self.root / 'state')}), \
                patch.object(runtime_paths, 'frozen', return_value=False):
            onboarding.create_config(PROJECT, path, workspace=workspace)
        config = read_config(path)
        self.assertEqual(Path(config['opencode_directory']), workspace)
        gate = config['components']['gate']['command']
        self.assertEqual(gate[gate.index('--workspace-directory') + 1], str(workspace))
        with self.assertRaisesRegex(ProviderError, '^absolute_private_paths_required$'):
            onboarding.create_config(PROJECT, self.root / 'relative.toml', workspace='relative/workspace')
        self.assertFalse((self.root / 'relative.toml').exists())

    def test_frozen_create_config_uses_release_state_and_config_directory_tokens(self):
        release = self.root / 'release'
        executable = release / 'bin/deltarelay'
        bundled = executable.parent / 'configs/upstreams.json'
        bundled.parent.mkdir(parents=True)
        bundled.write_bytes(b'[]')
        bundled.chmod(0o600)
        path = release / 'config/deltarelay/supervisor.toml'
        work = self.root / 'work'
        work.mkdir()
        with patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, 'executable', str(executable)), \
                patch.object(Path, 'cwd', return_value=work), \
                patch.dict(os.environ, {'DELTARELAY_RELEASE_ROOT': str(release),
                                        'XDG_STATE_HOME': str(self.root / 'state')}):
            onboarding.create_config(release, path)
        config = read_config(path)
        self.assertEqual(config['name'], 'default')
        self.assertEqual(Path(config['project_root']), release)
        self.assertEqual(config['setup'], {'config_file': str(path)})
        self.assertEqual(Path(config['profile']), release / 'state/default')
        self.assertEqual(Path(config['relay_token_file']), path.parent / 'relay.token')
        self.assertEqual(Path(config['local_token_file']), path.parent / 'local.token')
        self.assertNotIn('opencode_directory', config)
        self.assertNotIn('--workspace-directory', config['components']['gate']['command'])
        self.assertTrue((path.parent / 'upstreams.json').is_file())
        self.assertEqual(config['components']['dashboard']['command'][0], '@engine')
        validate(config)

    def test_frozen_install_cli_manages_only_its_own_symlink(self):
        bin_dir = self.root / 'bin'
        with patch.object(runtime_paths, 'frozen', return_value=True):
            target = install_cli.install(PROJECT, bin_dir=bin_dir)
            self.assertTrue(target.is_symlink())
            self.assertEqual(target.resolve(), Path(sys.executable).resolve())
            target.unlink()
            target.write_text('not managed')
            with self.assertRaisesRegex(ProviderError, '^cli_target_not_managed$'):
                install_cli.uninstall(bin_dir=bin_dir)
            with self.assertRaisesRegex(ProviderError, '^cli_target_exists$'):
                install_cli.install(PROJECT, bin_dir=bin_dir)
            target.unlink()
            target.symlink_to('/bin/true')
            with self.assertRaisesRegex(ProviderError, '^cli_target_not_managed$'):
                install_cli.uninstall(bin_dir=bin_dir)
            target.unlink()
            target = install_cli.install(PROJECT, bin_dir=bin_dir)
            self.assertEqual(install_cli.uninstall(bin_dir=bin_dir), target)
            self.assertFalse(target.exists() or target.is_symlink())

    def test_frozen_create_config_reads_embedded_release_data_upstreams(self):
        release = self.root / 'release'
        executable = release / 'bin/deltarelay'
        bundle = self.root / 'bundle'
        bundled = bundle / 'release_data/configs/upstreams.json'
        bundled.parent.mkdir(parents=True)
        bundled.write_bytes(b'[]')
        bundled.chmod(0o600)
        path = release / 'config/deltarelay/supervisor.toml'
        with patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, 'executable', str(executable)), \
                patch.object(sys, '_MEIPASS', str(bundle), create=True), \
                patch.object(Path, 'cwd', return_value=self.root), \
                patch.dict(os.environ, {'DELTARELAY_RELEASE_ROOT': str(release)}):
            onboarding.create_config(release, path)
        self.assertEqual((path.parent / 'upstreams.json').read_bytes(), b'[]')

    def test_missing_frozen_upstreams_raise_a_clear_error(self):
        release = self.root / 'release'
        executable = release / 'bin/deltarelay'
        path = release / 'config/deltarelay/supervisor.toml'
        with patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, 'executable', str(executable)), \
                patch.object(Path, 'cwd', return_value=self.root), \
                patch.dict(os.environ, {'DELTARELAY_RELEASE_ROOT': str(release)}):
            with self.assertRaisesRegex(ProviderError, '^upstreams_missing$'):
                onboarding.create_config(release, path)


if __name__ == '__main__':
    unittest.main()
