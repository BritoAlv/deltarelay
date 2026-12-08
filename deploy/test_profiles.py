import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from remote_provider import ProviderError
import supervision.profiles as profiles


class ProfileLayoutTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name)
        self.root = profiles.profiles_root(self.project)
        self.root.mkdir(parents=True, mode=0o700)
        os.chmod(self.root, 0o700)

    def profile(self, name, mode=0o700, token='a' * 64):
        path = self.root / name
        path.mkdir(mode=mode)
        os.chmod(path, mode)
        state = path / 'state'
        state.mkdir(mode=0o700)
        (path / 'provider.json').write_text(json.dumps({'host': 'user@remote.example', 'relay_url': 'http://127.0.0.1:18787'}))
        (path / 'relay.token').write_text(token + '\n')
        (state / 'relay-state.json').write_text(json.dumps('b' * 64))
        for item in (path / 'provider.json', path / 'relay.token', state / 'relay-state.json'):
            os.chmod(item, 0o600)
        return path

    def test_resolve_and_list_only_complete_private_profiles(self):
        self.profile('alpha')
        self.profile('beta')
        self.profile('broken', token='')
        self.assertEqual(profiles.list_profiles(self.project), ['alpha', 'beta'])
        resolved = profiles.resolve_profile(self.project, 'alpha')
        self.assertEqual(resolved['name'], 'alpha')
        self.assertEqual(resolved['state_id'], 'b' * 64)
        self.assertEqual(resolved['provider']['host'], 'user@remote.example')

    def test_names_reject_paths_and_traversal(self):
        for name in ('', '.', '..', 'a/b', '../alpha', 'alpha\n', 'a' * 65):
            with self.subTest(name=name), self.assertRaisesRegex(ProviderError, '^invalid_profile_name$'):
                profiles.resolve_profile(self.project, name)

    def test_unsafe_or_incomplete_profile_is_rejected(self):
        self.profile('alpha', mode=0o755)
        with self.assertRaisesRegex(ProviderError, '^unsafe_profile_directory$'):
            profiles.resolve_profile(self.project, 'alpha')

    def test_profile_root_must_be_private_before_pointing_to_it(self):
        self.profile('alpha')
        self.root.chmod(0o755)
        with self.assertRaisesRegex(ProviderError, '^unsafe_profile_directory$'):
            profiles.point_current(self.project, 'alpha')
        self.assertIsNone(profiles.active_profile(self.project))

    def test_current_pointer_is_relative_and_atomically_replaced(self):
        self.profile('alpha')
        self.profile('beta')
        profiles.point_current(self.project, 'alpha')
        self.assertEqual(profiles.active_profile(self.project), 'alpha')
        self.assertEqual(os.readlink(profiles.current_link(self.project)), 'remote-hosts/alpha')
        profiles.point_current(self.project, 'beta')
        self.assertEqual(profiles.active_profile(self.project), 'beta')
        self.assertEqual(os.readlink(profiles.current_link(self.project)), 'remote-hosts/beta')

    def test_existing_private_profile_pointer_keeps_its_root_and_name(self):
        self.profile('alpha')
        self.profile('beta')
        previous = self.root.with_name('previous-profile-root')
        self.root.rename(previous)
        current = profiles.current_link(self.project)
        current.symlink_to('previous-profile-root/alpha')
        self.assertEqual(profiles.profiles_root(self.project), previous)
        self.assertEqual(profiles.active_profile(self.project), 'alpha')
        self.assertEqual(profiles.list_profiles(self.project), ['alpha', 'beta'])
        profiles.point_current(self.project, 'beta')
        self.assertEqual(os.readlink(current), 'previous-profile-root/beta')

    def config(self, name='alpha'):
        current = profiles.current_link(self.project)
        local = self.project / 'local'
        local.mkdir(mode=0o700, exist_ok=True)
        value = {
            'version': 1,
            'profile': str(local),
            'relay_url': 'http://127.0.0.1:18787',
            'gateway_url': 'http://127.0.0.1:18788',
            'relay_token_file': str(current / 'relay.token'),
            'local_token_file': str(local / 'local.token'),
            'relay_state_file': str(current / 'state/relay-state.json'),
            'remote': {'command': ['/bin/true'], 'config_file': str(current / 'provider.json')},
            'components': {},
        }
        path = self.project / 'supervisor.json'
        path.write_text(json.dumps(value))
        os.chmod(path, 0o600)
        return path

    def test_switch_stops_points_and_restarts_in_order(self):
        self.profile('alpha')
        config = self.config()
        events = []
        with patch.object(profiles, 'stop_local', side_effect=lambda *args: events.append('stop')), \
                patch.object(profiles, 'point_current', side_effect=lambda *args: events.append('point')), \
                patch.object(profiles, 'start_local', side_effect=lambda *args, **kwargs: events.append('start')):
            result = profiles.switch_profile(self.project, 'alpha', config, report=lambda _: None)
        self.assertEqual(events, ['stop', 'point', 'start'])
        self.assertEqual(result['name'], 'alpha')

    def test_pointer_only_switch_does_not_touch_services(self):
        self.profile('alpha')
        config = self.config()
        with patch.object(profiles, 'stop_local') as stop, \
                patch.object(profiles, 'point_current') as point, \
                patch.object(profiles, 'start_local') as start:
            profiles.switch_profile(self.project, 'alpha', config, restart=False, report=lambda _: None)
        stop.assert_not_called()
        point.assert_called_once()
        start.assert_not_called()

    def test_switch_requires_paths_through_the_current_pointer(self):
        self.profile('alpha')
        config = self.config()
        value = json.loads(config.read_text())
        value['relay_token_file'] = str(self.project / 'elsewhere.token')
        config.write_text(json.dumps(value))
        with patch.object(profiles, 'stop_local') as stop, patch.object(profiles, 'point_current') as point:
            with self.assertRaisesRegex(ProviderError, '^profiles_not_configured$'):
                profiles.switch_profile(self.project, 'alpha', config, report=lambda _: None)
        stop.assert_not_called()
        point.assert_not_called()

    def test_orphaned_tunnel_stop_matches_the_provider_connection_command(self):
        path = self.config()
        config = json.loads(path.read_text())
        pid_file = Path(config['profile']) / 'control/provider-tunnel.pid'
        pid_file.parent.mkdir()
        pid_file.touch()
        command = ['/usr/bin/ssh', '-NT', '-L', '127.0.0.1:18787:127.0.0.1:8787', 'example']
        with patch.object(profiles, 'ExecutableProvider') as provider, \
                patch.object(profiles, '_stop_pid_file') as stop:
            provider.return_value.prepare.return_value = {'tunnel': {'command': command}}
            profiles._stop_tunnel(config, report=lambda _: None)
            stop.assert_called_once_with(pid_file, command)


class StartRelayTest(unittest.TestCase):
    def test_start_relay_components_starts_only_local_relay_stack(self):
        config = {'profile': '/tmp/profile', 'components': {
            'dashboard': {}, 'gate': {}, 'gateway': {}, 'opencode': {},
        }}
        with patch.object(profiles, '_action') as action:
            profiles.start_relay_components(config, report=lambda _: None)
        self.assertEqual([call.args[1] for call in action.call_args_list],
                         ['tunnel', 'gate', 'gateway'])
        self.assertTrue(all(call.args[2] == 'start' for call in action.call_args_list))


class StopLocalTest(unittest.TestCase):
    def test_stop_local_stops_managed_components_but_not_opencode(self):
        config = {
            'profile': '/tmp/profile',
            'remote': {'command': ['/bin/true'], 'config_file': '/tmp/provider.toml'},
            'components': {
                'dashboard': {}, 'gate': {}, 'gateway': {},
                'openchamber': {}, 'desktop': {}, 'opencode': {},
            },
        }
        with patch.object(profiles, '_control', return_value=(200, {})), \
                patch.object(profiles, 'find_supervisor', return_value=None), \
                patch.object(profiles, '_action') as action, \
                patch.object(profiles, '_wait_components_stopped'), \
                patch.object(profiles, '_stop_component') as stop_component, \
                patch.object(profiles, '_stop_tunnel') as stop_tunnel:
            profiles.stop_local(config, '/tmp/supervisor.toml')
        self.assertEqual([call.args[1] for call in action.call_args_list],
                         ['tunnel', 'openchamber', 'desktop', 'gate', 'gateway', 'dashboard'])
        self.assertEqual([call.args[1] for call in stop_component.call_args_list],
                         ['gateway', 'gate', 'dashboard', 'openchamber', 'desktop'])
        stop_tunnel.assert_called_once()

    def test_stop_component_matches_stable_profile_token_not_release_path(self):
        config = {
            'local_token_file': '/profile/local.token',
            'components': {'dashboard': {
                'pid_file': '/profile/dashboard.pid',
                'command': ['/release/new/bin/deltarelay-engine', 'dashboard'],
            }},
        }
        with patch.object(profiles, '_stop_pid_file', return_value=True) as stop:
            profiles._stop_component(config, 'dashboard', report=lambda _: None)
        stop.assert_called_once_with('/profile/dashboard.pid', ['/profile/local.token'])
