"""TOML/JSON user configuration round-trips and private-file rules."""

import json
from pathlib import Path
import tempfile
import unittest

from config_io import dumps_toml, read_config, write_config
from remote_provider import ProviderError


SUPERVISOR = {
    'version': 1,
    'profile': '/home/alice/.local/state/deltarelay',
    'relay_url': 'http://127.0.0.1:8787',
    'gateway_url': 'http://127.0.0.1:8788',
    'gate_url': 'http://127.0.0.1:18789',
    'relay_token_file': '/home/alice/.config/deltarelay/relay.token',
    'local_token_file': '/home/alice/.config/deltarelay/local.token',
    'relay_state_file': '/home/alice/.local/state/deltarelay/relay-state.json',
    'usage_sample_interval': 3600,
    'gate_default': True,
    'gateway_timeout': 12.5,
    'remote': {
        'command': ['/usr/bin/python3', '-B', '/srv/deltarelay/deploy/providers/ssh.py'],
        'config_file': '/home/alice/.config/deltarelay/ssh.toml',
        'timeout_seconds': 180,
        'pass_env': ['SSH_AUTH_SOCK'],
        'env': {'DELTARELAY_REMOTE_LABEL': 'private "vps" \\ host'},
    },
    'components': {
        'dashboard': {
            'command': ['/srv/deltarelay/bin/deltarelay', 'dashboard', '--assets', '/srv/deltarelay/web/dist'],
            'pid_file': '/home/alice/.local/state/deltarelay/dashboard.pid',
            'port': 8790,
        },
        'gateway': {
            'command': ['/srv/deltarelay/bin/deltarelay', 'gateway', '--history-host', 'local'],
            'pid_file': '/home/alice/.local/state/deltarelay/gateway.pid',
            'port': 8788,
        },
        'openchamber': {
            'command': ['/srv/deltarelay/deploy/openchamber/start-openchamber.sh'],
            'env': {'DELTARELAY_GATE_URL': 'http://127.0.0.1:18789',
                    'MULTILINE': 'line one\nline two\twith tab'},
        },
    },
}

PROVIDER = {
    'host': 'alice@vps.example',
    'relay_url': 'http://127.0.0.1:18787',
    'remote_port': 18787,
    'relay_state_file': '/home/alice/.local/share/deltarelay/data/mailbox/identity.json',
    'ssh_options': ['-p', '2222'],
    'start_command': ['systemctl', '--user', 'start', 'deltarelay-server.service'],
    'restart_command': ['systemctl', '--user', 'restart', 'deltarelay-server.service'],
}


class ConfigIOTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_toml_supervisor_config_round_trips(self):
        path = self.root / 'supervisor.toml'
        write_config(path, SUPERVISOR)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(read_config(path), SUPERVISOR)
        text = path.read_text()
        self.assertLess(text.index('gate_default'), text.index('[components'))
        self.assertIn('[components.dashboard]', text)
        self.assertIn('command = ["/srv/deltarelay/bin/deltarelay", "dashboard"', text)

    def test_toml_provider_config_round_trips(self):
        path = self.root / 'provider.toml'
        write_config(path, PROVIDER)
        self.assertEqual(read_config(path), PROVIDER)

    def test_existing_json_config_stays_supported(self):
        path = self.root / 'supervisor.json'
        path.write_text(json.dumps(SUPERVISOR))
        path.chmod(0o600)
        self.assertEqual(read_config(path), SUPERVISOR)
        write_config(path, PROVIDER)
        self.assertEqual(json.loads(path.read_text()), PROVIDER)
        self.assertEqual(read_config(path), PROVIDER)

    def test_toml_duplicate_keys_are_rejected(self):
        path = self.root / 'duplicate.toml'
        path.write_text('version = 1\nversion = 2\n')
        path.chmod(0o600)
        with self.assertRaises(ValueError):
            read_config(path)

    def test_unsafe_private_files_are_rejected(self):
        path = self.root / 'public.toml'
        path.write_text('version = 1\n')
        path.chmod(0o644)
        with self.assertRaisesRegex(ProviderError, '^unsafe_private_file$'):
            read_config(path)

    def test_string_keys_and_scalars_are_serialized_deterministically(self):
        value = {'z': 2, 'a.b': 'quote " slash \\ newline\n', 'enabled': False, 'items': ['one', 2, True]}
        text = dumps_toml(value)
        self.assertEqual(text, dumps_toml(dict(reversed(list(value.items())))))
        self.assertTrue(text.startswith('"a.b" = '))
        path = self.root / 'escaped.toml'
        write_config(path, value)
        self.assertEqual(read_config(path), value)

    def test_exclusive_write_does_not_replace_existing_configuration(self):
        path = self.root / 'supervisor.toml'
        write_config(path, {'version': 1}, exclusive=True)
        with self.assertRaises(FileExistsError):
            write_config(path, {'version': 2}, exclusive=True)
        self.assertEqual(read_config(path), {'version': 1})


if __name__ == '__main__':
    unittest.main()
