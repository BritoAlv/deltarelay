import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout
import io


PROJECT = Path(__file__).resolve().parents[1]
TEST_TMP = PROJECT / '.runtime/test-tmp'
LAUNCHER = PROJECT / 'deploy/openchamber/start-openchamber.sh'
HELPER_PATH = PROJECT / 'deploy/openchamber/register_bridge.py'


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bridge = load_module('deltarelay_openchamber_bridge', HELPER_PATH)


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        TEST_TMP.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.temporary = tempfile.TemporaryDirectory(dir=TEST_TMP)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config_dir = self.root / 'config/opencode'
        self.config_dir.mkdir(parents=True)
        self.plugin_dir = self.root / 'state/data/plugins/openchamber'
        self.plugin_dir.mkdir(parents=True)
        (self.plugin_dir / 'package.json').write_text('{"name":"openchamber"}')
        (self.plugin_dir / 'index.js').write_text('export default {}\n')

    def write_config(self, content, name='opencode.json', mode=0o600):
        path = self.config_dir / name
        path.write_text(content)
        path.chmod(mode)
        return path

    def top_level_plugins(self, path):
        document = bridge._read_config_document(path)
        _, specs = bridge._plugin_specs(document.root, bridge.PLUGIN_SECTION_V2, path)
        _, legacy = bridge._plugin_specs(document.root, bridge.PLUGIN_SECTION_V1, path)
        return specs, legacy


class RegistrationTest(BridgeTestCase):
    def test_registers_plugin_preserving_jsonc_and_unrelated_entries(self):
        config = self.write_config(
            '{\n'
            '  // shared OpenCode configuration\n'
            '  "theme": "dark",\n'
            '  "plugins": [\n'
            '    {\n'
            '      "package": "../integration/opencode",\n'
            '      "options": {"gateway": "http://127.0.0.1:18788"},\n'
            '    },\n'
            '  ],\n'
            '  "mcp": {"servers": {}},\n'
            '}\n')
        result = bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)
        self.assertTrue(result.added)
        self.assertEqual(result.path, config)
        content = config.read_text()
        self.assertIn('// shared OpenCode configuration', content)
        self.assertIn('"theme": "dark"', content)
        self.assertIn('"../integration/opencode"', content)
        self.assertIn('"gateway": "http://127.0.0.1:18788"', content)
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        specs, legacy = self.top_level_plugins(config)
        self.assertEqual(len(specs), 2)
        self.assertIn(str(self.plugin_dir.resolve()), specs)
        self.assertEqual(legacy, [])

        unchanged = config.read_text()
        second = bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)
        self.assertFalse(second.added)
        self.assertEqual(config.read_text(), unchanged)

    def test_deduplicates_legacy_and_relative_entries(self):
        relative_plugin = self.config_dir / 'plugins/openchamber'
        relative_plugin.mkdir(parents=True)
        (relative_plugin / 'package.json').write_text('{}')
        (relative_plugin / 'index.js').write_text('export default {}\n')
        config = self.write_config(json.dumps({
            'plugin': ['./plugins/openchamber'],
        }))
        before = config.read_text()
        result = bridge.register_bridge_plugin(self.config_dir, relative_plugin)
        self.assertFalse(result.added)
        self.assertEqual(config.read_text(), before)

    def test_registers_bridge_and_cards_compat_plugin(self):
        self.plugin_dir = self.root / 'state/data/plugins/openchamber'
        self.plugin_dir.mkdir(parents=True, exist_ok=True)
        (self.plugin_dir / 'package.json').write_text('{"name":"openchamber"}')
        (self.plugin_dir / 'index.js').write_text('export default {}\n')
        config = self.write_config('{"theme": "light"}\n')
        compat = bridge.materialize_cards_compat(self.root / 'state')
        self.assertEqual(stat.S_IMODE(compat.stat().st_mode), 0o700)
        for name in ('package.json', 'index.js'):
            self.assertEqual(stat.S_IMODE((compat / name).stat().st_mode), 0o600)
        self.assertIn('Symbol.for("openchamber.codemode.cards")', (compat / 'index.js').read_text())
        self.assertIn('= true', (compat / 'index.js').read_text())
        result = bridge.register_bridge_plugin(self.config_dir, self.plugin_dir, compat)
        self.assertTrue(result.added)
        specs, _ = self.top_level_plugins(config)
        self.assertEqual(specs, [
            str(compat.resolve()),
            str(self.plugin_dir.resolve()),
        ])
        second = bridge.register_bridge_plugin(self.config_dir, self.plugin_dir, compat)
        self.assertFalse(second.added)
        self.assertEqual(len(self.top_level_plugins(config)[0]), 2)

    def test_adds_compat_when_bridge_is_already_registered(self):
        config = self.write_config(json.dumps({'plugins': [str(self.plugin_dir)]}))
        compat = bridge.materialize_cards_compat(self.root / 'state')
        result = bridge.register_bridge_plugin(self.config_dir, self.plugin_dir, compat)
        self.assertTrue(result.added)
        specs, _ = self.top_level_plugins(config)
        self.assertIn(str(self.plugin_dir.resolve()), specs)
        self.assertIn(str(compat.resolve()), specs)

    def test_deduplicates_object_entry_by_absolute_path(self):
        config = self.write_config(json.dumps({
            'plugins': [{'package': str(self.plugin_dir), 'options': {'x': 1}}],
        }))
        before = config.read_text()
        result = bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)
        self.assertFalse(result.added)
        self.assertEqual(config.read_text(), before)

    def test_adds_plugins_member_when_absent(self):
        config = self.write_config('{\n  "model": "example/model"\n}\n')
        result = bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)
        self.assertTrue(result.added)
        content = config.read_text()
        self.assertIn('"model": "example/model"', content)
        specs, _ = self.top_level_plugins(config)
        self.assertEqual(specs, [str(self.plugin_dir.resolve())])

    def test_uses_jsonc_target_when_primary_has_no_plugins(self):
        primary = self.write_config('{"theme": "light"}\n')
        jsonc = self.write_config(
            '{\n  // override\n  "plugins": ["../other/plugin"],\n}\n', name='opencode.jsonc')
        result = bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)
        self.assertTrue(result.added)
        self.assertEqual(result.path, jsonc)
        self.assertEqual(primary.read_text(), '{"theme": "light"}\n')
        specs, _ = self.top_level_plugins(jsonc)
        self.assertIn('../other/plugin', specs)
        self.assertIn(str(self.plugin_dir.resolve()), specs)

    def test_preserves_symlinked_configuration_file(self):
        target = self.root / 'shared-opencode.json'
        target.write_text('{"plugins": []}\n')
        target.chmod(0o640)
        link = self.config_dir / 'opencode.json'
        link.symlink_to(target)
        result = bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)
        self.assertTrue(result.added)
        self.assertTrue(link.is_symlink())
        self.assertEqual(result.path, link)
        specs, _ = self.top_level_plugins(target)
        self.assertEqual(specs, [str(self.plugin_dir.resolve())])
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)

    def test_rejects_missing_or_invalid_configuration(self):
        with self.assertRaises(bridge.ConfigurationError):
            bridge.register_bridge_plugin(self.root / 'missing', self.plugin_dir)
        relative = os.path.relpath(self.config_dir, os.getcwd())
        with self.assertRaises(bridge.ConfigurationError):
            bridge.register_bridge_plugin(relative, self.plugin_dir)
        invalid = self.write_config('{"plugins": [}\n')
        with self.assertRaises(bridge.ConfigurationFormatError):
            bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)
        self.assertEqual(invalid.read_text(), '{"plugins": [}\n')
        invalid.unlink()
        self.write_config('[]\n')
        with self.assertRaises(bridge.ConfigurationFormatError):
            bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)
        self.write_config('{"plugins": "not-an-array"}\n')
        with self.assertRaises(bridge.ConfigurationFormatError):
            bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)

    def test_rejects_incomplete_plugin_directory(self):
        (self.plugin_dir / 'index.js').unlink()
        with self.assertRaises(bridge.ConfigurationError):
            bridge.register_bridge_plugin(self.config_dir, self.plugin_dir)

    def test_main_reports_expected_failures(self):
        output = io.StringIO()
        with redirect_stderr(output):
            status = bridge.main([
                '--state', str(self.root / 'state'),
                '--config-dir', str(self.root / 'missing'),
            ])
        self.assertEqual(status, 1)
        self.assertIn('OpenChamber bridge registration failed', output.getvalue())


class MaterializationTest(BridgeTestCase):
    def bridge_file(self):
        return self.root / 'state/data/runtime-bridge.json'

    def write_bridge(self, pid, mtime_ns):
        path = self.bridge_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'version': 1, 'pid': pid, 'instance': 'test'}))
        os.utime(path, ns=(mtime_ns, mtime_ns))

    def test_requires_materialized_plugin_and_live_bridge_owner(self):
        with self.assertRaises(bridge.MaterializationTimeout):
            bridge.wait_for_materialization(self.root / 'state', timeout=0.02)
        self.write_bridge(os.getpid(), time.time_ns() - 10_000_000_000)
        with patch.object(bridge, '_pid_alive', return_value=True):
            plugin_dir = bridge.wait_for_materialization(self.root / 'state', timeout=0.5)
        self.assertEqual(plugin_dir, self.root / 'state/data/plugins/openchamber')

    def test_rejects_dead_bridge_owner_and_missing_plugin_files(self):
        self.write_bridge(12345, time.time_ns())
        with patch.object(bridge, '_pid_alive', return_value=False):
            with self.assertRaises(bridge.MaterializationTimeout):
                bridge.wait_for_materialization(self.root / 'state', timeout=0.02)
        (self.plugin_dir / 'package.json').unlink()
        with patch.object(bridge, '_pid_alive', return_value=True):
            with self.assertRaises(bridge.MaterializationTimeout):
                bridge.wait_for_materialization(self.root / 'state', timeout=0.02)

    def test_rejects_relative_state_and_invalid_timeout(self):
        with self.assertRaises(bridge.ConfigurationError):
            bridge.wait_for_materialization('relative/state', timeout=0.1)
        with self.assertRaises(bridge.ConfigurationError):
            bridge.wait_for_materialization(self.root / 'state', timeout=0)
        with self.assertRaises(bridge.ConfigurationError):
            bridge.wait_for_materialization(self.root / 'state', timeout=float('nan'))


class LauncherTest(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.state = self.root / 'state'
        self.runtime = self.root / 'runtime'
        self.runtime.mkdir()
        self.bin_dir = self.root / 'bin'
        self.bin_dir.mkdir()
        self.auth_file = self.root / 'local.token'
        self.auth_file.write_text('local-secret\n')
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.config_file = self.config_dir / 'opencode.json'
        self.config_file.write_text('{}')
        self.app_output = self.root / 'app.env'
        self.app_args = self.root / 'app.args'
        self.helper_output = self.root / 'helper.args'
        self.app = self.root / 'fake-openchamber'
        self.app.write_text(
            '#!/usr/bin/env bash\n'
            f'printf "%s\\n" "$@" > "{self.app_args}"\n'
            f'env > "{self.app_output}"\n')
        self.app.chmod(0o700)
        self.helper = self.root / 'fake-helper'
        self.helper.write_text(
            '#!/usr/bin/env bash\n'
            f'printf "%s\\n" "$@" > "{self.helper_output}"\n'
            'printf "helper-ran\\n"\n')
        self.helper.chmod(0o700)
        self.curl = self.bin_dir / 'curl'
        self.curl.write_text('#!/usr/bin/env bash\ncat >/dev/null\nexit 0\n')
        self.curl.chmod(0o700)

    def environment(self, **overrides):
        environment = {
            'PATH': f'{self.bin_dir}:/usr/bin:/bin',
            'HOME': str(self.root / 'home'),
            'XDG_RUNTIME_DIR': str(self.runtime),
            'DELTARELAY_OPENCHAMBER_STATE': str(self.state),
            'DELTARELAY_GATE_URL': 'http://127.0.0.1:18789',
            'DELTARELAY_LOCAL_AUTH_FILE': str(self.auth_file),
            'DELTARELAY_OPENCHAMBER_BINARY': str(self.app),
            'DELTARELAY_OPENCODE_CONFIG_DIR': str(self.config_dir),
            'DELTARELAY_OPENCHAMBER_PYTHON': str(self.helper),
            'OPENCODE_CONFIG_DIR': str(self.root / 'wrong-config'),
            'OPENCODE_INHERITED': 'must-disappear',
            'OPENCHAMBER_DATA_DIR': '/wrong/data',
            'MY_TOKEN': 'must-disappear',
        }
        environment.update(overrides)
        return environment

    def run_launcher(self, **overrides):
        environment = self.environment(**overrides)
        environment = {key: value for key, value in environment.items() if value is not None}
        return subprocess.run(
            ['bash', str(LAUNCHER)],
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False)

    def wait_for_file(self, path, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.is_file() and path.read_text().strip():
                return path.read_text()
            time.sleep(0.01)
        self.fail(f'file was not written: {path}')

    def test_forwards_shared_config_and_sanitizes_environment(self):
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        environment = dict(
            line.split('=', 1) for line in self.app_output.read_text().splitlines() if '=' in line)
        self.assertEqual(environment['OPENCODE_CONFIG_DIR'], str(self.config_dir))
        self.assertEqual(environment['OPENCODE_HOST'], 'http://127.0.0.1:18789')
        self.assertEqual(environment['OPENCODE_SKIP_START'], 'true')
        self.assertEqual(environment['XDG_CONFIG_HOME'], str(self.state / 'xdg/config'))
        self.assertEqual(environment['OPENCHAMBER_DATA_DIR'], str(self.state / 'data'))
        self.assertNotIn('OPENCODE_INHERITED', environment)
        self.assertNotIn('MY_TOKEN', environment)
        self.assertEqual(self.app_args.read_text().splitlines(),
                         [f'--user-data-dir={self.state}/desktop'])
        helper_arguments = self.wait_for_file(self.helper_output).splitlines()
        self.assertEqual(helper_arguments[0], '--internal-openchamber-register')
        self.assertIn('--state', helper_arguments)
        self.assertIn(str(self.state), helper_arguments)
        self.assertIn('--config-dir', helper_arguments)
        self.assertIn(str(self.config_dir), helper_arguments)
        log = (self.state / 'logs/bridge-registration.log').read_text()
        self.assertIn('helper-ran', log)

    def test_helper_runs_detached_without_holding_component_pipes(self):
        self.helper.write_text(
            '#!/usr/bin/env bash\n'
            'sleep 1\n'
            f'printf "%s\\n" "$@" > "{self.helper_output}"\n')
        self.helper.chmod(0o700)
        started = time.monotonic()
        result = self.run_launcher()
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 0.8)
        self.wait_for_file(self.helper_output, timeout=2.5)

    def test_rejects_invalid_config_directory_before_launch(self):
        cases = [
            {'DELTARELAY_OPENCODE_CONFIG_DIR': None},
            {'DELTARELAY_OPENCODE_CONFIG_DIR': 'relative/opencode'},
            {'DELTARELAY_OPENCODE_CONFIG_DIR': str(self.root / 'missing')},
        ]
        empty = self.root / 'empty-config'
        empty.mkdir()
        cases.append({'DELTARELAY_OPENCODE_CONFIG_DIR': str(empty)})
        for overrides in cases:
            with self.subTest(overrides=overrides):
                result = self.run_launcher(**overrides)
                self.assertEqual(result.returncode, 76)
                self.assertIn('DELTARELAY_OPENCODE_CONFIG_DIR', result.stderr)
                self.assertFalse(self.app_output.exists())

    def test_real_helper_registers_materialized_bridge(self):
        self.app.write_text(
            '#!/usr/bin/env bash\n'
            f'state="{self.state}"\n'
            'plugin="$state/data/plugins/openchamber"\n'
            'mkdir -p "$plugin"\n'
            'printf "{\\"name\\":\\"openchamber\\"}\\n" > "$plugin/package.json"\n'
            'printf "export default {}\\n" > "$plugin/index.js"\n'
            'printf "{\\"version\\":1,\\"pid\\":%s,\\"instance\\":\\"test\\"}\\n" "$$" > "$state/data/runtime-bridge.json"\n'
            'sleep 1\n')
        self.app.chmod(0o700)
        result = self.run_launcher(DELTARELAY_OPENCHAMBER_PYTHON=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        helper_log = (self.state / 'logs/bridge-registration.log').read_text()
        self.assertIn('registered', helper_log)
        specs, _ = self.top_level_plugins(self.config_file)
        expected = [
            str((self.state / 'compat/openchamber-cards').resolve()),
            str((self.state / 'data/plugins/openchamber').resolve()),
        ]
        self.assertEqual(specs, expected)
        self.assertTrue((self.state / 'compat/openchamber-cards/index.js').is_file())
        mode = stat.S_IMODE(self.config_file.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_rejects_unwritable_configuration_before_launch(self):
        if os.geteuid() == 0:
            self.skipTest('root ignores permission bits')
        self.config_file.chmod(0o400)
        self.addCleanup(self.config_file.chmod, 0o600)
        result = self.run_launcher()
        self.assertEqual(result.returncode, 76)
        self.assertIn('not writable', result.stderr)
        self.assertFalse(self.app_output.exists())


class BundleDispatchTest(unittest.TestCase):
    def test_registration_helper_is_dispatched(self):
        result = subprocess.run(
            [sys.executable, '-B', str(PROJECT / 'deploy/bundle.py'),
             '--internal-openchamber-register', '--help'],
            capture_output=True,
            text=True,
            timeout=10,
            check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--config-dir', result.stdout)

    def test_openchamber_wrapper_exports_frozen_python_selector(self):
        bundle = load_module('deltarelay_bundle_test', PROJECT / 'deploy/bundle.py')
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        with patch.object(bundle.os, 'execvp') as execvp, \
                patch.object(sys, 'frozen', False, create=True):
            status = bundle.openchamber(['--background'])
        self.assertIsNone(status)
        self.assertIn('DELTARELAY_OPENCHAMBER_PYTHON', os.environ)
        self.assertEqual(os.environ['DELTARELAY_OPENCHAMBER_PYTHON'], sys.executable)
        execvp.assert_called_once_with(
            'bash', ['bash', str(PROJECT / 'deploy/openchamber/start-openchamber.sh'), '--background'])


if __name__ == '__main__':
    unittest.main()
