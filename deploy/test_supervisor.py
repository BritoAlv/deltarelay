import copy
import http.client
import http.server
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from unittest.mock import Mock, patch

from supervision.control import Handler, Server, control_request, controller_status, startup_components
from test_support import configure_provider
import supervision.supervisor as control
import supervision.supervisor as supervisor_impl


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            relay_url = f'http://127.0.0.1:{listener.getsockname()[1]}'
        for name, value in [('relay.token', 'relay-secret'), ('local.token', 'local-secret'), ('identity.json', json.dumps('a' * 64))]:
            path = self.root / name
            path.write_text(value)
            path.chmod(0o600)
        self.config = {'version': 1, 'profile': str(self.root), 'relay_url': relay_url,
                       'gateway_url': 'http://127.0.0.1:18788', 'relay_token_file': str(self.root / 'relay.token'),
                       'local_token_file': str(self.root / 'local.token'), 'relay_state_file': str(self.root / 'identity.json'),
                       'components': {}}
        self.provider_config = configure_provider(self.config)

    def supervisor(self):
        result = control.Supervisor(self.config)
        self.addCleanup(result.close)
        result.prepare_provider()
        return result

    def component(self, name, command=None):
        command = command or [sys.executable, '-c', 'import time; time.sleep(120)', name]
        if name == 'tunnel':
            provider = json.loads(self.provider_config.read_text())
            provider['connection']['tunnel'] = {'command': command, 'port': int(self.config['relay_url'].rsplit(':', 1)[1])}
            self.provider_config.write_text(json.dumps(provider))
        else:
            self.config['components'][name] = {'command': command, 'pid_file': str(self.root / (name + '.pid'))}

    def wait_job(self, subject):
        self.assertTrue(subject.operation.acquire(timeout=5), 'background operation did not complete')
        subject.operation.release()

    def test_settings_persist_and_do_not_silently_enable_billing(self):
        subject = self.supervisor()
        self.assertEqual(subject.state.settings_copy(), {'auto_reconnect': True, 'auto_wake': False})
        subject.update_settings({'auto_reconnect': False, 'auto_wake': True})
        self.assertEqual(self.supervisor().state.settings_copy(), {'auto_reconnect': False, 'auto_wake': True})
        self.assertEqual((subject.directory / 'settings.json').stat().st_mode & 0o777, 0o600)
        for value in ({'auto_wake': True}, {'auto_reconnect': 'false', 'auto_wake': False}, {'auto_reconnect': True, 'auto_wake': False, 'command': 'evil'}):
            with self.assertRaises(control.ControlError):
                subject.update_settings(value)
        self.assertNotIn('relay-secret', json.dumps(subject.snapshot()))

    def test_corrupt_settings_and_symlink_fail_closed(self):
        subject = self.supervisor()
        (subject.directory / 'settings.json').write_text('{broken')
        (subject.directory / 'settings.json').chmod(0o600)
        with self.assertRaises(ValueError):
            self.supervisor()
        with self.assertRaises(OSError):
            path = self.root / 'alias.json'
            path.symlink_to(self.root / 'identity.json')
            control.private_json(path)

    def test_health_probe_checks_auth_identity_protocol_and_tls(self):
        subject = self.supervisor()

        class Response:
            def __init__(self, data): self.data = data
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, _): return json.dumps(self.data).encode()

        for data, want in [({'version': 2, 'state_id': 'a' * 64, 'forwarding': True}, 'connected'),
                           ({'version': 2, 'state_id': 'b' * 64, 'forwarding': True}, 'identity_mismatch'),
                           ({'version': 1}, 'protocol_mismatch'),
                           ({'version': 2, 'state_id': 'a' * 64, 'forwarding': False}, 'forwarding_disabled')]:
            with patch.object(subject.opener, 'open', return_value=Response(data)) as request:
                self.assertEqual(subject.probe(), want)
                self.assertEqual(request.call_args.args[0].get_header('Authorization'), 'Bearer relay-secret')
        for error, want in [(urllib.error.URLError(ConnectionRefusedError()), 'unreachable'),
                            (urllib.error.URLError(ssl.SSLCertVerificationError()), 'tls_verification_failed'),
                            (urllib.error.HTTPError('http://localhost', 401, '', {}, None), 'authentication_failed')]:
            with patch.object(subject.opener, 'open', side_effect=error):
                self.assertEqual(subject.probe(), want)

    def test_transient_transport_failures_are_not_permanent_configuration_errors(self):
        subject = self.supervisor()
        failures = (ConnectionResetError(104, 'Connection reset by peer'),
                    ConnectionAbortedError(103, 'Software caused connection abort'),
                    BrokenPipeError(32, 'Broken pipe'),
                    http.client.IncompleteRead(b'{"version": 2'),
                    ssl.SSLError(1, 'TLS read failed'))
        for error in failures:
            with self.subTest(error=type(error).__name__), patch.object(subject.opener, 'open', side_effect=error):
                self.assertEqual(subject.probe(), 'unreachable')

        class Truncated:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, _): return b'{"version": 2'
        with patch.object(subject.opener, 'open', return_value=Truncated()):
            self.assertEqual(subject.probe(), 'unreachable')

        missing = self.root / 'missing-token'
        with patch.dict(subject.probes.config, {'relay_token_file': str(missing)}):
            self.assertEqual(subject.probe(), 'configuration_error')

    def test_connection_reset_does_not_block_automatic_recovery(self):
        subject = self.supervisor()
        subject.state.internet_state = 'connected'
        subject.state.internet_next = time.monotonic() + 60
        with patch.object(subject.opener, 'open', side_effect=ConnectionResetError(104, 'Connection reset by peer')), \
                patch.object(subject, 'recover') as recover:
            for _ in range(4):
                subject.tick()
        recover.assert_called_once_with(wake=False)
        self.assertEqual(subject.policy.provider_blocked_value(), '')
        self.assertEqual(subject.state.recovery_copy()['last_error'], 'unreachable')

    def test_internet_check_distinguishes_offline_computer_from_down_vps(self):
        subject = self.supervisor()

        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, _): return b''

        def internet_error(kind):
            if kind == 'offline':
                return urllib.error.URLError(socket.gaierror(-3, 'Temporary failure in name resolution'))
            return None

        for kind, want in [('online', 'connected'), ('offline', 'unreachable'), ('slow', 'unknown')]:
            error = internet_error(kind)
            def open_(request, timeout=0, error=error):
                if kind == 'slow':
                    raise TimeoutError('probe endpoint slow')
                if error:
                    raise error
                return Response()
            subject.state.internet_state = 'unknown'
            subject.state.internet_next = 0
            with patch.object(subject.opener, 'open', side_effect=open_):
                subject.update_internet('unreachable')
            self.assertEqual(subject.state.internet_state, want)
            self.assertIsNotNone(subject.state.internet_checked_at)

        # Repeated checks are cached, and a reachable relay confirms internet
        # without generating extra external traffic.
        subject.state.internet_state = 'connected'
        subject.state.internet_next = time.monotonic() + 60
        with patch.object(subject.opener, 'open') as opened:
            subject.update_internet('unreachable')
            opened.assert_not_called()
        subject.state.internet_state = 'unreachable'
        with patch.object(subject.opener, 'open') as opened:
            subject.update_internet('connected')
            opened.assert_not_called()
        self.assertEqual(subject.state.internet_state, 'connected')
        self.assertIn('internet_state', subject.snapshot())

    def test_tunnel_start_does_not_trust_cached_running_state_during_a_provider_outage(self):
        self.component('tunnel')
        subject = self.supervisor()
        subject.state.set_host_state('running')
        with patch.object(subject, 'provider_call', side_effect=control.ControlError('command_failed')):
            with self.assertRaisesRegex(control.ControlError, '^command_failed$'):
                subject.start_component('tunnel')
        self.assertFalse(subject.processes.children)
        self.assertEqual(subject.state.host_value(), 'unknown')

    def test_tunnel_start_fails_closed_when_power_state_cannot_be_checked(self):
        self.component('tunnel')
        subject = self.supervisor()
        subject.state.set_host_state('stopped')
        with patch.object(subject, 'provider_call', side_effect=control.ControlError('command_failed')):
            with self.assertRaisesRegex(control.ControlError, '^command_failed$'):
                subject.start_component('tunnel')
        self.assertFalse(subject.processes.children)

    def test_transport_recovery_fails_closed_when_power_state_cannot_be_checked(self):
        self.component('tunnel')
        subject = self.supervisor()
        subject.state.set_host_state('running')
        with patch.object(subject, 'provider_call', side_effect=control.ControlError('command_failed')), \
                patch.object(subject, 'probe', side_effect=['unreachable', 'connected']), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject.stop, 'wait', return_value=False):
            with self.assertRaisesRegex(control.ControlError, '^command_failed$'):
                subject.recover()
        self.assertFalse(subject.processes.children)
        self.assertEqual(subject.state.host_value(), 'unknown')

    def test_hung_live_tunnel_is_rebuilt_without_restarting_gateway_or_relay(self):
        self.component('tunnel')
        self.component('gateway')
        subject = self.supervisor()
        with patch.object(subject, 'probe', side_effect=['unreachable', 'connected']), \
                patch.object(subject, 'restart_component') as restart, \
                patch.object(subject, 'start_component') as start, \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'remote') as remote, patch.object(subject.stop, 'wait', return_value=False):
            subject.recover()
        restart.assert_called_once_with('tunnel')
        remote.assert_not_called()
        start.assert_called_once_with('gateway')
        self.assertEqual(subject.state.relay_value(), 'connected')
        self.assertIsNotNone(subject.state.recovery_copy()['last_connected_at'])

    def test_slow_tunnel_gets_time_to_connect_before_remote_recovery(self):
        self.component('tunnel')
        subject = self.supervisor()
        with patch.object(subject, 'probe', side_effect=['unreachable'] * 3 + ['connected']), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'restart_component') as restart, \
                patch.object(subject, 'remote') as remote, patch.object(subject.stop, 'wait', return_value=False):
            subject.recover()
        restart.assert_called_once_with('tunnel')
        remote.assert_not_called()
        self.assertEqual(subject.state.relay_value(), 'connected')

    def test_cold_tunnel_is_not_abandoned_after_five_fast_connection_refusals(self):
        self.component('tunnel')
        subject = self.supervisor()
        with patch.object(subject, 'probe', side_effect=['unreachable'] * 8 + ['connected']), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'restart_component') as restart, \
                patch.object(subject, 'remote', side_effect=control.ControlError('relay_recovery_failed')) as remote, \
                patch.object(subject.stop, 'wait', return_value=False):
            subject.recover()
        restart.assert_called_once_with('tunnel')
        remote.assert_not_called()
        self.assertEqual(subject.state.relay_value(), 'connected')

    def test_dashboard_wake_connects_the_tunnel_before_attempting_ssh_recovery(self):
        self.component('tunnel')
        self.component('gateway')
        subject = self.supervisor()
        subject.update_settings({'auto_reconnect': False, 'auto_wake': False})
        saved_settings = (subject.directory / 'settings.json').read_bytes()
        saved_pin = Path(self.config['relay_state_file']).read_bytes()
        host = ['stopped']

        def provider(method, params=None):
            self.assertTrue(subject.state.recovery_value('busy'))
            if method == 'host.wake':
                host[0] = 'running'
            else:
                self.assertEqual(method, 'status')
            return {'host_state': host[0]}

        with patch.object(subject, 'provider_call', side_effect=provider) as provider_call, \
                patch.object(subject, 'probe', side_effect=['unreachable', 'connected']), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'restart_component') as restart, \
                patch.object(subject, 'start_component') as start, \
                patch.object(subject, 'remote', side_effect=control.ControlError('relay_recovery_failed')) as remote, \
                patch.object(subject.stop, 'wait', return_value=False):
            subject.submit({'component': 'remote', 'action': 'wake', 'confirmed': True})
            self.wait_job(subject)
        status = subject.snapshot()
        self.assertEqual(status['recovery']['last_error'], '')
        self.assertEqual(status['relay_state'], 'connected')
        self.assertEqual(status['remote']['host_state'], 'running')
        self.assertFalse(status['recovery']['busy'])
        self.assertIsNotNone(status['recovery']['last_connected_at'])
        self.assertEqual([call.args[0] for call in provider_call.call_args_list], ['status', 'host.wake'])
        restart.assert_called_once_with('tunnel')
        start.assert_called_once_with('gateway')
        remote.assert_not_called()
        self.assertEqual((subject.directory / 'settings.json').read_bytes(), saved_settings)
        self.assertEqual(Path(self.config['relay_state_file']).read_bytes(), saved_pin)

    def test_transient_ssh_failure_still_verifies_the_tunnel_before_failing_wake(self):
        self.component('tunnel')
        subject = self.supervisor()
        for error in ('relay_recovery_failed', 'relay_ssh_timeout', 'provider_timeout'):
            with self.subTest(error=error), \
                    patch.object(subject, 'probe', side_effect=['unreachable'] * 17 + ['connected']), \
                    patch.object(subject, 'internet_probe', return_value='connected'), \
                    patch.object(subject, 'restart_component') as restart, \
                    patch.object(subject, 'remote', side_effect=control.ControlError(error)) as remote, \
                    patch.object(subject.stop, 'wait', return_value=False):
                subject.recover()
                self.assertEqual([call.args[0] for call in restart.call_args_list], ['tunnel', 'tunnel'])
                remote.assert_called_once_with(wake=False)
                self.assertEqual(subject.state.relay_value(), 'connected')

    def test_dashboard_wake_starts_a_missing_relay_only_after_waking_and_trying_the_tunnel(self):
        self.component('tunnel')
        subject = self.supervisor()
        subject.update_settings({'auto_reconnect': False, 'auto_wake': False})
        steps = []

        def provider(method, params=None):
            steps.append(method)
            if method == 'relay.ensure':
                self.assertEqual(params, {'expected_state_id': 'a' * 64})
                return {'state_id': 'a' * 64}
            return {'host_state': 'stopped' if method == 'status' else 'running'}

        with patch.object(subject, 'provider_call', side_effect=provider), \
                patch.object(subject, 'probe', side_effect=['unreachable'] * 18 + ['connected']), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'restart_component', side_effect=lambda name: steps.append('restart_' + name)), \
                patch.object(subject.stop, 'wait', return_value=False):
            subject.submit({'component': 'remote', 'action': 'wake', 'confirmed': True})
            self.wait_job(subject)
        self.assertEqual(steps, ['status', 'host.wake', 'restart_tunnel', 'relay.ensure', 'restart_tunnel'])
        self.assertEqual(subject.state.relay_value(), 'connected')
        self.assertEqual(subject.state.recovery_value('last_error'), '')
        self.assertEqual(subject.state.settings_copy(), {'auto_reconnect': False, 'auto_wake': False})

    def test_dashboard_wake_cannot_report_success_from_provider_availability_alone(self):
        self.component('tunnel')
        subject = self.supervisor()
        with patch.object(subject, 'probe', return_value='unreachable'), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'restart_component'), \
                patch.object(subject.stop, 'wait', return_value=False):
            subject.submit({'component': 'remote', 'action': 'wake', 'confirmed': True})
            self.wait_job(subject)
        self.assertEqual(subject.state.host_value(), 'running')
        self.assertEqual(subject.state.relay_value(), 'unreachable')
        self.assertEqual(subject.state.recovery_value('last_error'), 'unreachable')
        self.assertIsNone(subject.state.recovery_value('last_connected_at'))
        self.assertFalse(subject.state.recovery_value('busy'))

    def test_dashboard_wake_requires_the_saved_identity_before_waking_or_starting_services(self):
        self.component('tunnel')
        subject = self.supervisor()
        Path(self.config['relay_state_file']).unlink()
        with patch.object(subject, 'provider_call', return_value={'host_state': 'stopped'}) as provider, \
                patch.object(subject, 'probe', return_value='unreachable'), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'restart_component') as restart:
            subject.submit({'component': 'remote', 'action': 'wake', 'confirmed': True})
            self.wait_job(subject)
        provider.assert_called_once_with('status')
        restart.assert_not_called()
        self.assertEqual(subject.state.recovery_value('last_error'), 'identity_unavailable')
        self.assertEqual(subject.policy.provider_blocked_value(), 'identity_unavailable')

    def test_failed_post_ssh_verification_preserves_the_real_recovery_error(self):
        self.component('tunnel')
        subject = self.supervisor()
        with patch.object(subject, 'probe', return_value='unreachable'), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'restart_component') as restart, \
                patch.object(subject, 'remote', side_effect=control.ControlError('relay_ssh_timeout')) as remote, \
                patch.object(subject.stop, 'wait', return_value=False):
            with self.assertRaisesRegex(control.ControlError, '^relay_ssh_timeout$'):
                subject.recover()
        self.assertEqual([call.args[0] for call in restart.call_args_list], ['tunnel', 'tunnel'])
        remote.assert_called_once_with(wake=False)
        self.assertIsNone(subject.state.recovery_value('last_connected_at'))

    def test_permanent_remote_failure_does_not_rebuild_or_retry_the_tunnel(self):
        self.component('tunnel')
        subject = self.supervisor()
        for error in ('identity_mismatch', 'authentication_failed', 'protocol_mismatch', 'tls_verification_failed'):
            with self.subTest(error=error), patch.object(subject, 'probe', return_value='unreachable'), \
                    patch.object(subject, 'internet_probe', return_value='connected'), \
                    patch.object(subject, 'restart_component') as restart, \
                    patch.object(subject, 'remote', side_effect=control.ControlError(error)) as remote, \
                    patch.object(subject.stop, 'wait', return_value=False):
                with self.assertRaisesRegex(control.ControlError, '^' + error + '$'):
                    subject.recover()
                restart.assert_called_once_with('tunnel')
                remote.assert_called_once_with(wake=False)

    def test_relay_readiness_is_bounded_and_cancellable(self):
        subject = self.supervisor()
        now = [0.0]

        def wait(seconds):
            now[0] += seconds
            return False

        with patch.object(subject, 'clock', side_effect=lambda: now[0]), \
                patch.object(subject, 'probe', return_value='unreachable') as probe, \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject.stop, 'wait', side_effect=wait):
            self.assertFalse(subject.wait_for_relay())
            self.assertEqual(now[0], 30)
            self.assertEqual(probe.call_count, 16)
        with patch.object(subject, 'probe', return_value='unreachable'), \
                patch.object(subject.stop, 'wait', return_value=True):
            with self.assertRaisesRegex(control.ControlError, '^operation_cancelled$'):
                subject.wait_for_relay()

    def test_remote_recovery_reopens_tunnel_that_died_while_relay_was_down(self):
        self.component('tunnel')
        subject = self.supervisor()
        remote_ready = False
        restarts = []

        def restart(name):
            restarts.append((name, remote_ready))

        def remote(wake=False):
            nonlocal remote_ready
            remote_ready = True

        def probe():
            return 'connected' if restarts and restarts[-1][1] else 'unreachable'

        with patch.object(subject, 'probe', side_effect=probe), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'restart_component', side_effect=restart), \
                patch.object(subject, 'remote', side_effect=remote), patch.object(subject.stop, 'wait', return_value=False):
            subject.recover()
        self.assertEqual(restarts, [('tunnel', False), ('tunnel', True)])
        self.assertEqual(subject.state.relay_value(), 'connected')

    def test_remote_command_success_does_not_mean_connection_recovered(self):
        subject = self.supervisor()
        with patch.object(subject, 'probe', return_value='unreachable'), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'remote') as remote, patch.object(subject.stop, 'wait', return_value=False):
            with self.assertRaisesRegex(control.ControlError, '^unreachable$'):
                subject.recover()
        remote.assert_called_once_with(wake=False)
        self.assertIsNone(subject.state.recovery_copy()['last_connected_at'])

    def test_permanent_failure_after_tunnel_reconnect_blocks_remote_changes(self):
        self.component('tunnel')
        subject = self.supervisor()
        for error in ('identity_mismatch', 'authentication_failed', 'protocol_mismatch', 'tls_verification_failed'):
            subject.policy.set_provider_blocked('')
            with self.subTest(error=error), \
                    patch.object(subject, 'probe', side_effect=['unreachable', error]), \
                    patch.object(subject, 'internet_probe', return_value='connected'), \
                    patch.object(subject, 'restart_component') as restart, \
                    patch.object(subject, 'remote') as remote, patch.object(subject.stop, 'wait', return_value=False):
                with self.assertRaisesRegex(control.ControlError, error):
                    subject.recover()
                restart.assert_called_once_with('tunnel')
                remote.assert_not_called()

    def test_permanent_failures_never_trigger_automatic_restarts(self):
        subject = self.supervisor()
        for error in ('identity_mismatch', 'authentication_failed', 'protocol_mismatch', 'tls_verification_failed'):
            with patch.object(subject, 'probe', return_value=error), patch.object(subject, 'recover') as recover:
                for _ in range(4): subject.tick()
                recover.assert_not_called()
                self.assertEqual(subject.state.recovery_copy()['last_error'], error)

    def test_transient_provider_failure_does_not_defer_local_transport_recovery(self):
        subject = self.supervisor()
        with patch.object(subject, 'provider_call', side_effect=control.ControlError('command_failed')), \
                patch.object(subject, 'probe', return_value='unreachable'), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'recover') as recover:
            for _ in range(3):
                subject.tick()
        recover.assert_called_once_with(wake=False)

    def test_automatic_recovery_debounces_and_respects_disabled_setting(self):
        subject = self.supervisor()
        with patch.object(subject, 'probe', return_value='unreachable'), patch.object(subject, 'internet_probe', return_value='connected'), patch.object(subject, 'recover') as recover:
            subject.tick()
            subject.tick()
            recover.assert_not_called()
            subject.tick()
            recover.assert_called_once_with(wake=False)
            subject.tick()
            self.assertEqual(recover.call_count, 1, 'backoff was ignored')
            subject.update_settings({'auto_reconnect': False, 'auto_wake': True})
            subject.tick()
            self.assertEqual(recover.call_count, 1)

    def test_recovery_error_survives_generic_probes_until_connection_returns(self):
        subject = self.supervisor()
        with patch.object(subject, 'probe', return_value='unreachable'), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, 'recover', side_effect=control.ControlError('relay_ssh_timeout')):
            for _ in range(3): subject.tick()
            self.assertEqual(subject.state.recovery_copy()['last_error'], 'relay_ssh_timeout')
            self.assertEqual(subject.state.recovery_copy()['phase'], 'monitoring')
            subject.policy.set_next_attempt(float('inf'))
            for _ in range(3): subject.tick()
            self.assertEqual(subject.state.recovery_copy()['last_error'], 'relay_ssh_timeout')
        with patch.object(subject, 'probe', return_value='connected'):
            subject.tick()
        self.assertEqual(subject.state.recovery_copy()['last_error'], '')
        self.assertIsNone(subject.state.recovery_copy()['next_retry_at'])

    def test_successful_automatic_recovery_updates_status_without_backoff(self):
        self.component('tunnel')
        subject = self.supervisor()
        with patch.object(subject, 'probe', side_effect=['unreachable'] * 4 + ['connected']), \
                patch.object(subject, 'internet_probe', return_value='connected'), \
                patch.object(subject, '_identity', return_value={'pid': 123}), \
                patch.object(subject, 'restart_component'), patch.object(subject.stop, 'wait', return_value=False):
            for _ in range(3): subject.tick()
        status = subject.snapshot()
        self.assertEqual(status['relay_state'], 'connected')
        self.assertEqual(status['recovery']['attempts'], 1)
        self.assertFalse(status['recovery']['busy'])
        self.assertEqual(status['recovery']['phase'], 'monitoring')
        self.assertIsNone(status['recovery']['next_retry_at'])
        self.assertIsNotNone(status['recovery']['last_connected_at'])

    def test_stop_pauses_recovery_before_failure_without_stopping_local_services(self):
        self.component('tunnel')
        self.component('gateway')
        subject = self.supervisor()
        subject.update_settings({'auto_reconnect': True, 'auto_wake': True})
        for name in ('tunnel', 'gateway'):
            subject.start_component(name)
            self.addCleanup(self.cleanup_child, subject.processes.children[name])

        def stop_host(method, params=None):
            self.assertEqual(method, 'host.stop')
            self.assertEqual(control.private_json(subject.directory / 'settings.json'),
                             {'auto_reconnect': False, 'auto_wake': False})
            self.assertIsNotNone(subject.processes.children['tunnel'].poll())
            raise control.ControlError('authentication_failed')

        with patch.object(subject.provider, 'call', side_effect=stop_host):
            with self.assertRaisesRegex(control.ControlError, '^authentication_failed$'):
                subject.stop_host()
        self.assertIsNone(subject.processes.children['gateway'].poll())
        self.assertNotEqual(subject.state.host_value(), 'stopped')
        self.assertEqual(self.supervisor().state.settings_copy(), {'auto_reconnect': False, 'auto_wake': False})

    def test_tunnel_loses_ready_as_soon_as_authenticated_path_fails(self):
        self.component('tunnel')
        subject = self.supervisor()
        subject.state.observe('tunnel', control.Observation('running', 'ready', 'Previous authenticated path.'))
        subject.state.record_relay('connected')
        def tunnel():
            return next(node for node in subject.snapshot()['topology']['nodes'] if node['id'] == 'tunnel')
        self.assertEqual(tunnel()['readiness'], 'ready')
        subject.state.record_relay('unreachable')
        self.assertEqual((tunnel()['lifecycle'], tunnel()['readiness']), ('running', 'unknown'))
        subject.state.observe('tunnel', control.Observation('stopped', 'ready', 'Stale observation.'))
        self.assertEqual(tunnel()['readiness'], 'not_ready')

    def test_stopping_tunnel_invalidates_relay_verification(self):
        self.component('tunnel')
        subject = self.supervisor()
        subject.start_component('tunnel')
        self.addCleanup(self.cleanup_child, subject.processes.children['tunnel'])
        subject.state.observe('tunnel', control.Observation('running', 'ready', 'Old path.'))
        subject.state.record_relay('connected')
        subject.stop_component('tunnel')
        self.assertEqual(subject.state.relay_value(), 'unknown')
        nodes = {node['id']: node for node in subject.snapshot()['topology']['nodes']}
        self.assertNotEqual(nodes['relay']['readiness'], 'ready')
        self.assertNotEqual(nodes['tunnel']['readiness'], 'ready')

    def test_stopped_system_refreshes_host_state_without_recovery(self):
        subject = self.supervisor()
        intent = subject.state.intent_copy()
        intent['system'] = 'stopped'
        subject.persist_intent(intent)
        subject.state.set_host_state('running')
        subject.state.record_relay('connected')
        with patch.object(subject, 'provider_call', return_value={'host_state': 'stopped'}) as provider, \
                patch.object(subject, 'recover') as recover:
            subject.tick()
        provider.assert_called_once_with('status')
        recover.assert_not_called()
        self.assertEqual(subject.snapshot()['remote']['host_state'], 'stopped')
        self.assertNotEqual(subject.snapshot()['relay_state'], 'connected')
        with patch.object(subject, 'provider_call', side_effect=control.ControlError('provider_timeout')), \
                patch.object(subject.policy, 'host_status_due', return_value=True):
            subject.tick()
        self.assertEqual(subject.snapshot()['remote']['host_state'], 'unknown')

    def test_remote_stop_wait_is_bounded_and_cancellable(self):
        for cancelled, wanted in ((False, 'host_stop_timeout'), (True, 'operation_cancelled')):
            subject = self.supervisor()
            with patch.object(subject.provider, 'call', return_value={'host_state': 'stopping'}), \
                    patch.object(subject.stop, 'wait', return_value=cancelled), \
                    patch.object(subject, 'clock', side_effect=[0, control.HOST_STOP_TIMEOUT + 1]):
                with self.assertRaisesRegex(control.ControlError, '^' + wanted + '$'):
                    subject.stop_host()
            self.assertNotEqual(subject.state.host_value(), 'stopped')
            self.assertEqual(subject.state.settings_copy(), {'auto_reconnect': False, 'auto_wake': False})

    def test_action_schema_confirmation_and_serialization(self):
        subject = self.supervisor()
        for value in ({'component': 'all', 'action': 'restart'}, {'component': 'tunnel', 'action': 'recover', 'request_id': 'bad'},
                      {'component': 'all', 'action': 'wake'}, {'component': 'machine', 'action': 'start'},
                      {'component': 'machine', 'action': 'stop', 'confirmed': True},
                      {'component': 'machine', 'action': 'wake', 'confirmed': True},
                      {'component': 'vscode', 'action': 'start'}, {'component': 'vscode', 'action': 'stop', 'confirmed': True},
                      {'component': 'gateway', 'action': 'start', 'command': ['evil']}, []):
            with self.assertRaises(control.ControlError): subject.submit(value)
        subject.operation.acquire()
        try:
            with self.assertRaisesRegex(control.ControlError, 'operation_in_progress'):
                subject.submit({'component': 'all', 'action': 'recover'})
        finally:
            subject.operation.release()

    def test_manual_recover_all_starts_local_services_even_when_remote_is_down(self):
        for name in ('dashboard', 'gateway', 'opencode', 'desktop', 'openchamber'): self.component(name)
        subject = self.supervisor()
        with patch.object(subject, 'start_component') as start, \
                patch.object(subject.coordinator, 'connection', side_effect=control.ControlError('host_stopped')):
            subject.submit({'component': 'all', 'action': 'recover'})
            self.wait_job(subject)
        self.assertEqual([call.args[0] for call in start.call_args_list], ['dashboard', 'gateway', 'opencode'])
        self.assertEqual(subject.state.recovery_copy()['last_error'], 'host_stopped')

    def test_frontends_are_manual_only_and_never_auto_started(self):
        self.component('desktop')
        self.component('openchamber')
        subject = self.supervisor()
        self.assertFalse(subject.state.wanted('desktop'))
        self.assertFalse(subject.state.wanted('openchamber'))
        self.assertEqual(startup_components(subject), [])
        # An explicit dashboard Start persists desired state, but still does not
        # add either frontend to the automatic startup lane.
        intent = subject.state.intent_copy()
        intent['components'].update({'desktop': True, 'openchamber': True})
        subject.persist_intent(intent)
        self.assertTrue(subject.state.wanted('desktop'))
        self.assertTrue(subject.state.wanted('openchamber'))
        self.assertEqual(startup_components(subject), [])

    def test_openchamber_without_desktop_is_not_auto_started(self):
        self.component('openchamber')
        subject = self.supervisor()
        self.assertFalse(subject.state.wanted('openchamber'))
        self.assertEqual(startup_components(subject), [])

    def test_desktop_without_openchamber_is_not_auto_started(self):
        self.component('desktop')
        subject = self.supervisor()
        self.assertFalse(subject.state.wanted('desktop'))
        self.assertEqual(startup_components(subject), [])

    def test_openchamber_start_launches_once_without_restarting_or_recovering_other_services(self):
        self.component('openchamber')
        subject = self.supervisor()
        with patch.dict(os.environ, {'DISPLAY': ':test'}), \
                patch.object(subject, 'restart_component') as restart, patch.object(subject, 'recover') as recover, \
                patch.object(subject, 'remote') as remote:
            subject.submit({'component': 'openchamber', 'action': 'start'})
            self.wait_job(subject)
            self.assertEqual(subject.state.recovery_copy()['last_error'], '')
            first = subject.processes.children['openchamber']
            self.addCleanup(self.cleanup_child, first)
            subject.submit({'component': 'openchamber', 'action': 'start'})
            self.wait_job(subject)
            self.assertIs(subject.processes.children['openchamber'], first)
            self.assertIsNone(first.poll())
            self.assertEqual(subject.state.states_copy()['openchamber'], 'running')
            self.assertEqual(list(subject.processes.children), ['openchamber'])
            restart.assert_not_called()
            recover.assert_not_called()
            remote.assert_not_called()

    def test_openchamber_start_without_a_graphical_session_reports_a_safe_error(self):
        self.component('openchamber')
        subject = self.supervisor()
        with patch.dict(os.environ, {'DISPLAY': '', 'WAYLAND_DISPLAY': ''}):
            subject.submit({'component': 'openchamber', 'action': 'start'})
            self.wait_job(subject)
        self.assertEqual(subject.state.recovery_copy()['last_error'], 'graphical_session_required')
        self.assertFalse(subject.processes.children)

    def test_openchamber_stop_is_a_confirmed_supported_action(self):
        self.component('openchamber')
        subject = self.supervisor()
        with patch.object(subject, 'stop_component') as stop:
            with self.assertRaisesRegex(control.ControlError, '^confirmation_required$'):
                subject.submit({'component': 'openchamber', 'action': 'stop'})
            subject.submit({'component': 'openchamber', 'action': 'stop', 'confirmed': True})
            self.wait_job(subject)
        stop.assert_called_once_with('openchamber')

    def test_openchamber_is_readopted_by_profile_match_after_an_update_relaunch(self):
        command = [sys.executable, '-c', 'import time; time.sleep(120)', 'openchamber-update-test']
        self.config['components']['openchamber'] = {
            'command': command,
            'match': [sys.executable, 'openchamber-update-test'],
            'pid_file': str(self.root / 'openchamber.pid'),
        }
        subject = self.supervisor()
        with patch.dict(os.environ, {'DISPLAY': ':test'}):
            subject.start_component('openchamber')
        child = subject.processes.children['openchamber']
        self.addCleanup(self.cleanup_child, child)
        self.assertEqual(subject._identity('openchamber')['pid'], child.pid)
        # An in-app update relaunches outside the wrapper and leaves the old PID
        # file stale. The profile-specific match must adopt the new process.
        (self.root / 'openchamber.pid').write_text('999999\n')
        self.assertEqual(subject._identity('openchamber')['pid'], child.pid)

    def test_desktop_start_launches_once_without_restarting_or_recovering_other_services(self):
        self.component('desktop')
        subject = self.supervisor()
        with patch.dict(os.environ, {'DISPLAY': ':test'}), \
                patch.object(subject, 'restart_component') as restart, patch.object(subject, 'recover') as recover, \
                patch.object(subject, 'remote') as remote:
            subject.submit({'component': 'desktop', 'action': 'start'})
            self.wait_job(subject)
            self.assertEqual(subject.state.recovery_copy()['last_error'], '')
            first = subject.processes.children['desktop']
            self.addCleanup(self.cleanup_child, first)
            subject.submit({'component': 'desktop', 'action': 'start'})
            self.wait_job(subject)
            self.assertIs(subject.processes.children['desktop'], first)
            self.assertIsNone(first.poll())
            self.assertEqual(subject.state.states_copy()['desktop'], 'running')
            self.assertEqual(list(subject.processes.children), ['desktop'])
            restart.assert_not_called()
            recover.assert_not_called()
            remote.assert_not_called()

    def test_desktop_start_without_a_graphical_session_reports_a_safe_error(self):
        self.component('desktop')
        subject = self.supervisor()
        with patch.dict(os.environ, {'DISPLAY': '', 'WAYLAND_DISPLAY': ''}):
            subject.submit({'component': 'desktop', 'action': 'start'})
            self.wait_job(subject)
        self.assertEqual(subject.state.recovery_copy()['last_error'], 'graphical_session_required')
        self.assertFalse(subject.processes.children)

    def test_vscode_open_runs_only_the_configured_editor_once_outside_service_operations(self):
        self.config['vscode'] = {'open_command': ['/usr/bin/code', '--profile', 'DeltaRelay', str(self.root)],
                                 'env': {'XDG_CONFIG_HOME': str(self.root / 'config')}}
        subject = self.supervisor()
        child = Mock(pid=4242)
        child.wait.return_value = 0
        with patch.dict(os.environ, {'DISPLAY': ':test', 'OPENCODE_SERVER_PASSWORD': 'secret',
                                     'VSCODE_IPC_HOOK_CLI': '/run/user/1000/other-editor.sock'}), \
                patch.object(subject.processes, 'popen', return_value=child) as popen, \
                patch.object(subject, 'start_component') as start, patch.object(subject, 'restart_component') as restart, \
                patch.object(subject, 'recover') as recover:
            subject.submit({'component': 'vscode', 'action': 'open'})
        self.assertEqual(popen.call_args.args[0], ['/usr/bin/code', '--profile', 'DeltaRelay', str(self.root)])
        env = popen.call_args.kwargs['env']
        self.assertTrue(popen.call_args.kwargs['start_new_session'])
        self.assertEqual(env['XDG_CONFIG_HOME'], str(self.root / 'config'))
        self.assertEqual(env['DISPLAY'], ':test')
        self.assertNotIn('OPENCODE_SERVER_PASSWORD', env)
        self.assertNotIn('VSCODE_IPC_HOOK_CLI', env)
        start.assert_not_called()
        restart.assert_not_called()
        recover.assert_not_called()
        self.assertEqual(subject.processes.children, {})
        self.assertTrue(subject.operation.acquire(blocking=False), 'opening the editor must not hold the service operation lane')
        subject.operation.release()

    def test_vscode_open_is_offered_and_accepted_only_when_configured(self):
        subject = self.supervisor()
        self.assertEqual(next(node for node in subject.snapshot()['topology']['nodes'] if node['id'] == 'vscode')['actions'], [])
        with self.assertRaisesRegex(control.ControlError, 'invalid_action'):
            subject.submit({'component': 'vscode', 'action': 'open'})
        self.config['vscode'] = {'open_command': ['/usr/bin/code', str(self.root)]}
        configured = self.supervisor()
        self.assertEqual(next(node for node in configured.snapshot()['topology']['nodes'] if node['id'] == 'vscode')['actions'], ['open'])
        for value in ({'component': 'vscode', 'action': 'start'}, {'component': 'vscode', 'action': 'stop', 'confirmed': True},
                      {'component': 'desktop', 'action': 'open'}, {'component': 'all', 'action': 'open'}):
            with self.assertRaisesRegex(control.ControlError, 'invalid_action'):
                configured.submit(value)

    def test_versioned_editor_launch_stays_available_during_service_recovery(self):
        self.config['vscode'] = {'open_command': ['/usr/bin/code', str(self.root)]}
        subject = self.supervisor()
        subject.state.update_recovery(busy=True, phase='connecting_tunnel')
        request = {'component': 'vscode', 'action': 'open', 'request_id': 'a' * 32}
        with patch.object(subject.processes, 'open_editor') as open_editor:
            rules = subject.system_status()['action_availability']
            self.assertTrue(rules['vscode']['open']['available'])
            self.assertFalse(rules['all']['start']['available'])
            operation = subject.submit_system_action(request)
            self.assertEqual(subject.submit_system_action(request), operation)
            open_editor.assert_called_once_with(subject.config['vscode'])
            subject.pending_stop = ('b' * 16, 'all', 'c' * 32)
            self.assertFalse(subject.system_status()['action_availability']['vscode']['open']['available'])
            with self.assertRaisesRegex(control.ControlError, 'operation_in_progress'):
                subject.submit_system_action({**request, 'request_id': 'd' * 32})

    def test_vscode_is_never_a_lifecycle_or_system_start_target_even_when_configured(self):
        self.config['vscode'] = {'open_command': ['/usr/bin/code', str(self.root)]}
        subject = self.supervisor()
        self.assertNotIn('vscode', startup_components(subject))
        self.assertNotIn('vscode', subject.coordinator.adapters)
        self.assertNotIn('vscode', subject.state.configured_components)

    def test_vscode_configuration_requires_an_absolute_command_and_plain_environment(self):
        for value in ({'open_command': ['code']}, {'open_command': []}, {'open_command': ['/usr/bin/code', '']},
                      {'open_command': ['/usr/bin/code', 'bad\0arg']}, {'open_command': ['/usr/bin/code'], 'shell': True},
                      {'open_command': ['/usr/bin/code'], 'env': {'DISPLAY': 1}}, {'env': {}}, 'code'):
            self.config['vscode'] = value
            with self.assertRaises(control.ControlError):
                control.validate(self.config)

    def test_real_owned_process_is_adopted_and_restarted_without_signaling_unrelated_process(self):
        self.component('tunnel')
        subject = self.supervisor()
        unrelated = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
        self.addCleanup(lambda: self.cleanup_child(unrelated))
        subject.start_component('tunnel')
        first = subject.processes.children['tunnel']
        self.addCleanup(lambda: self.cleanup_child(subject.processes.children['tunnel']))
        self.assertEqual(subject._identity('tunnel')['pid'], first.pid)
        adopted = self.supervisor()
        self.assertEqual(adopted._identity('tunnel')['pid'], first.pid)
        subject.restart_component('tunnel')
        self.assertNotEqual(subject.processes.children['tunnel'].pid, first.pid)
        first.wait(timeout=3)
        self.assertIsNone(unrelated.poll())
        Path(subject.config['components']['tunnel']['pid_file']).write_text(str(unrelated.pid))
        self.assertIsNone(subject._identity('tunnel'), 'unrelated PID was accepted')
        self.assertEqual((subject.directory / 'tunnel.log').stat().st_mode & 0o777, 0o600)

    @staticmethod
    def cleanup_child(child):
        if child.poll() is None: child.terminate()
        child.wait(timeout=5)

    def test_unknown_port_owner_is_never_replaced(self):
        self.component('tunnel')
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            subject = self.supervisor()
            subject.config['components']['tunnel']['port'] = listener.getsockname()[1]
            with self.assertRaisesRegex(control.ControlError, 'unrecognized_port_owner'):
                subject.start_component('tunnel')
            self.assertFalse(subject.processes.children)

    def test_unix_socket_snapshot_and_settings_api(self):
        subject = self.supervisor()
        path = subject.directory / 'test.sock'
        with Server(str(path), Handler) as server:
            server.supervisor = subject
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            self.addCleanup(server.shutdown)
            status = controller_status(path)
            self.assertTrue(status['managed'])
            now = int(time.time())
            history_status, history = control_request(path, 'GET', f'/history?start={now - 60}&end={now}&bucket=60')
            self.assertEqual(history_status, 200)
            self.assertEqual(history['version'], 1)
            self.assertIn(history['current']['state'], ('unknown', 'recovering', 'unreachable', 'host_stopped', 'no_internet', 'stopped', 'connected', 'off'))
            self.assertEqual(len(history['buckets']), 1)
            bad_status, bad = control_request(path, 'GET', '/history?start=10&end=20')
            self.assertEqual((bad_status, bad), (400, {'error': 'invalid_request'}))
            connection = http.client.HTTPConnection('localhost')
            connection.sock = socket.socket(socket.AF_UNIX)
            connection.sock.connect(str(path))
            connection.request('POST', '/settings', json.dumps({'auto_reconnect': False, 'auto_wake': True}), {'Content-Type': 'application/json'})
            response = connection.getresponse()
            self.assertEqual(response.status, 202)
            response.read()
            connection.close()
            self.assertEqual(subject.state.settings_copy(), {'auto_reconnect': False, 'auto_wake': True})
            server.shutdown()

    def test_gate_configuration_requires_a_loopback_gate_url_and_boolean_opt_out(self):
        config = copy.deepcopy(self.config)
        config['gate_url'] = 'http://127.0.0.1:18889'
        config['components']['gate'] = {'command': ['/opt/bin/deltarelay', 'gate'],
                                        'pid_file': str(self.root / 'gate.pid')}
        control.validate(config)
        for url in ('http://example.com:18889', 'https://127.0.0.1:18889', 'http://127.0.0.1:18889/path',
                    'http://user@127.0.0.1:18889', 'http://127.0.0.1:18889?query=1', 'http://127.0.0.1'):
            with self.subTest(url=url), self.assertRaises(control.ControlError):
                control.validate({**config, 'gate_url': url})
        missing = copy.deepcopy(config)
        missing.pop('gate_url')
        with self.assertRaises(control.ControlError):
            control.validate(missing)
        with self.assertRaises(control.ControlError):
            control.validate({**config, 'gate_default': 'false'})
        control.validate({**config, 'gate_default': False})

    def test_default_gate_is_synthesized_in_memory_without_guessing(self):
        config = copy.deepcopy(self.config)
        config['opencode_service_file'] = str(self.root / 'service.json')
        config['opencode_directory'] = str(self.root / 'workspace')
        config['gate_url'] = 'http://127.0.0.1:18889'
        config['components']['dashboard'] = {
            'command': ['/opt/deltarelay/bin/deltarelay', 'dashboard'],
            'pid_file': str(self.root / 'dashboard.pid'),
        }
        path = self.root / 'private-supervisor.json'
        path.write_text(json.dumps(config))
        path.chmod(0o600)
        subject = control.Supervisor(config, config_file=path)
        self.addCleanup(subject.close)
        gate = subject.config['components']['gate']
        self.assertEqual(gate['command'], [
            '/opt/deltarelay/bin/deltarelay', 'gate', '--listen', '127.0.0.1:18889',
            '--service-file', config['opencode_service_file'], '--gateway', config['gateway_url'],
            '--local-token-file', config['local_token_file'],
            '--workspace-directory', config['opencode_directory'], '--health-cache', '2s',
        ])
        self.assertEqual(gate['pid_file'], str(self.root / 'gate.pid'))
        self.assertEqual(gate['port'], 18889)
        self.assertNotIn('gate', config['components'], 'the caller configuration was mutated')
        self.assertEqual(json.loads(path.read_text()), config, 'the private config file was rewritten')
        self.assertTrue(any('Gate enabled by default; add components.gate to persist custom settings.' == entry['text']
                            for entry in subject.journal.entries))
        self.assertIn('gate', subject.state.configured_components)
        # Omitting the synthesized component from a reload keeps existing ownership.
        subject.apply_managed({'dashboard': config['components']['dashboard']})
        self.assertIn('gate', subject.config['components'])

    def test_default_gate_opt_out_explicit_override_and_unsafe_synthesis_skips(self):
        base = copy.deepcopy(self.config)
        base['opencode_service_file'] = str(self.root / 'service.json')
        base['gate_url'] = 'http://127.0.0.1:18889'
        base['components']['dashboard'] = {'command': ['/opt/bin/deltarelay', 'dashboard'],
                                           'pid_file': str(self.root / 'dashboard.pid')}
        disabled = control.Supervisor({**base, 'gate_default': False})
        self.addCleanup(disabled.close)
        self.assertNotIn('gate', disabled.config['components'])
        explicit = control.Supervisor({
            **base, 'gate_default': False,
            'components': {**base['components'], 'gate': {
                'command': ['/opt/bin/deltarelay', 'gate', '--listen', '127.0.0.1:18889'],
                'pid_file': str(self.root / 'explicit-gate.pid'), 'port': 18889}},
        })
        self.addCleanup(explicit.close)
        self.assertEqual(explicit.config['components']['gate']['pid_file'], str(self.root / 'explicit-gate.pid'))
        no_registration = copy.deepcopy(base)
        del no_registration['opencode_service_file']
        skipped = control.Supervisor(no_registration)
        self.addCleanup(skipped.close)
        self.assertNotIn('gate', skipped.config['components'])
        self.assertTrue(any('gate not activated; configure opencode_service_file and components.gate.' == entry['text']
                            for entry in skipped.journal.entries))
        unsafe_binary = copy.deepcopy(base)
        unsafe_binary['components']['dashboard']['command'] = ['deltarelay', 'dashboard']
        skipped = control.Supervisor(unsafe_binary)
        self.addCleanup(skipped.close)
        self.assertNotIn('gate', skipped.config['components'])
        no_workspace = control.Supervisor({
            **base, 'components': {'dashboard': base['components']['dashboard']}})
        self.addCleanup(no_workspace.close)
        self.assertNotIn('--workspace-directory', no_workspace.config['components']['gate']['command'])
        defaulted = copy.deepcopy(base)
        del defaulted['gate_url']
        defaulted['components'] = {'dashboard': base['components']['dashboard']}
        defaulted = control.Supervisor(defaulted)
        self.addCleanup(defaulted.close)
        self.assertEqual(defaulted.config['gate_url'], 'http://127.0.0.1:18789')
        command = defaulted.config['components']['gate']['command']
        self.assertEqual(command[command.index('--listen') + 1], '127.0.0.1:18789')
        self.assertEqual(defaulted.config['components']['gate']['port'], 18789)

    def test_startup_lane_keeps_gate_independent_of_provider_and_frontend_flags(self):
        self.config['gate_url'] = 'http://127.0.0.1:18889'
        for name in ('dashboard', 'gate', 'gateway', 'opencode', 'desktop', 'openchamber'):
            self.component(name)
        subject = self.supervisor()
        self.assertEqual(startup_components(subject),
                         ['dashboard', 'gate', 'gateway', 'opencode'])
        subject.provider = None
        self.assertEqual(startup_components(subject), ['dashboard', 'gate', 'opencode'])
        self.assertEqual(startup_components(subject, no_desktop=True), ['dashboard', 'gate'])
        self.assertEqual(startup_components(subject, no_dashboard=True), ['gate', 'opencode'])

    def test_gate_starts_without_a_provider_and_only_restarts_on_liveness_failure(self):
        self.config['gate_url'] = 'http://127.0.0.1:18889'
        self.component('gate')
        subject = self.supervisor()
        subject.provider = None
        with patch.object(subject.processes, 'start') as start:
            subject.start_component('gate')
            start.assert_called_once_with('gate')
        adapter = subject.coordinator.adapters['gate']
        subject.state.set_component('gate', 'running')
        with patch.object(adapter, 'observe', return_value=control.Observation('running', 'ready', '')), \
                patch.object(subject, 'restart_component') as restart:
            adapter.recover()
            restart.assert_not_called()
        with patch.object(adapter, 'observe', return_value=control.Observation('running', 'not_ready', '')), \
                patch.object(subject, 'restart_component') as restart:
            adapter.recover()
            restart.assert_called_once_with('gate')
        subject.state.set_component('gate', 'stopped')
        with patch.object(subject, 'start_component') as start, patch.object(subject, 'restart_component') as restart:
            adapter.recover()
            start.assert_called_once_with('gate')
            restart.assert_not_called()

    def test_scheduled_repair_starts_a_stopped_gate_without_a_provider(self):
        self.config['gate_url'] = 'http://127.0.0.1:18889'
        self.component('gate')
        subject = self.supervisor()
        subject.provider = None
        subject.state.set_component('gate', 'stopped')
        with patch.object(subject.coordinator, 'local') as local:
            subject._tick()
        local.assert_called_once_with('gate', 'recover')

    def test_scheduled_repair_restarts_a_running_gate_with_a_dead_listener(self):
        self.config['gate_url'] = 'http://127.0.0.1:18889'
        self.component('gate')
        subject = self.supervisor()
        subject.provider = None
        subject.state.set_component('gate', 'running')
        subject.state.observe('gate', control.Observation('running', 'not_ready', 'listener failed'))
        with patch.object(subject.coordinator, 'local') as local:
            subject._tick()
        local.assert_called_once_with('gate', 'recover')

    def test_start_system_gate_failure_is_reported_without_aborting_other_locals(self):
        self.config['gate_url'] = 'http://127.0.0.1:18889'
        for name in ('dashboard', 'gate'):
            self.component(name)
        subject = self.supervisor()
        started = []

        def start(name):
            started.append(name)
            if name == 'gate':
                raise control.ControlError('unreachable')

        with patch.object(subject, 'start_component', side_effect=start):
            self.assertIsNone(subject.coordinator.start_locals())
        self.assertEqual(started, ['dashboard', 'gate'])
        self.assertEqual(subject.state.component_value('gate'), 'unreachable')

    def test_system_shutdown_stops_gate_before_backend_components(self):
        self.config['gate_url'] = 'http://127.0.0.1:18889'
        for name in ('gate', 'desktop', 'openchamber', 'opencode', 'gateway', 'tunnel'):
            self.component(name)
        subject = self.supervisor()
        calls = []
        with patch.object(subject.coordinator, 'execute',
                          side_effect=lambda step, callback=None: calls.append((step.component, step.action)) or
                          control.Observation('stopped', 'not_ready', '')):
            subject.coordinator.stop_system()
        stops = [name for name, action in calls if action == 'stop']
        self.assertEqual(stops[:6], ['gate', 'openchamber', 'desktop', 'opencode', 'gateway', 'tunnel'])

    def test_gate_stop_is_a_confirmed_supported_action(self):
        self.config['gate_url'] = 'http://127.0.0.1:18889'
        self.component('gate')
        subject = self.supervisor()
        with patch.object(subject.probes, 'gate', return_value='not_ready'), \
                patch.object(subject, 'stop_component') as stop:
            with self.assertRaisesRegex(control.ControlError, '^confirmation_required$'):
                subject.submit({'component': 'gate', 'action': 'stop'})
            subject.submit({'component': 'gate', 'action': 'stop', 'confirmed': True})
            self.wait_job(subject)
        stop.assert_called_once_with('gate')

    def test_topology_dependency_points_to_the_network_prerequisite(self):
        self.component('tunnel')
        subject = self.supervisor()
        subject.state.observe('tunnel', control.Observation('running', 'unknown', ''))
        for internet, readiness in (('connected', 'ready'), ('unreachable', 'not_ready'), ('unknown', 'unknown')):
            with self.subTest(internet=internet):
                subject.state.internet_state = internet
                edges = {edge['id']: edge for edge in subject.snapshot()['topology']['edges']}
                self.assertNotIn('network_tunnel', edges)
                self.assertEqual(edges['tunnel_network'], {
                    'id': 'tunnel_network', 'source': 'tunnel', 'target': 'network',
                    'relation': 'requires', 'protocol': 'Usable route', 'state': readiness,
                })

    def test_system_connected_requires_a_ready_local_backend_not_just_the_relay(self):
        for name in ('gateway', 'opencode'):
            self.config['components'][name] = {'start_command': [sys.executable, '-c', 'pass'],
                                               'stop_command': [sys.executable, '-c', 'pass']}
        subject = self.supervisor()
        for name in ('gateway', 'opencode'):
            subject.state.observe(name, control.Observation('running', 'ready', ''))
        subject.state.record_relay('connected')
        status = subject.system_status()
        self.assertTrue(status['system_connected'])
        self.assertEqual(status['connection'], 'connected')
        for name, lifecycle, readiness, connection in (
                ('opencode', 'stopped', 'not_ready', 'not_ready'),
                ('gateway', 'stopped', 'not_ready', 'not_ready')):
            with self.subTest(component=name):
                subject.state.observe(name, control.Observation(lifecycle, readiness, ''))
                status = subject.system_status()
                self.assertFalse(status['system_connected'])
                self.assertEqual(status['connection'], connection)
                subject.state.observe(name, control.Observation('running', 'ready', ''))
        subject.state.record_relay('unreachable')
        self.assertFalse(subject.system_status()['system_connected'])
        self.assertNotEqual(subject.system_status()['connection'], 'connected')

    def test_topology_reports_ssh_reachability_without_assuming_power_state(self):
        subject = self.supervisor()
        subject.state.set_metadata({'id': 'ssh', 'label': 'SSH remote host', 'capabilities': ['relay.ensure']})
        subject.state.set_host_state('unknown')
        for relay_state, readiness in (('unknown', 'unknown'), ('connected', 'ready'),
                                       ('unreachable', 'unknown'), ('identity_mismatch', 'unknown')):
            with self.subTest(relay_state=relay_state):
                subject.state.record_relay(relay_state)
                status = subject.system_status()
                remote = next(node for node in status['topology']['nodes'] if node['id'] == 'remote')
                self.assertEqual(status['remote']['host_state'], 'unknown')
                self.assertEqual(remote['lifecycle'], 'unknown')
                self.assertEqual(remote['readiness'], readiness)
                self.assertEqual(remote['actions'], [])
                if readiness == 'ready':
                    self.assertIsNotNone(remote['checked_at'])
                    self.assertEqual(remote['checked_at'], status['recovery']['last_connected_at'])
                    self.assertIn('Reachable through the SSH tunnel', remote['detail'])
                else:
                    self.assertIsNone(remote['checked_at'])

    def test_topology_diagnostics_do_not_infer_readiness_from_running_services(self):
        subject = self.supervisor()
        for name in ('dashboard', 'gateway', 'opencode'):
            subject.state.observe(name, control.Observation('running', 'ready', ''))
        edges = {edge['id']: edge for edge in subject.snapshot()['topology']['edges']}
        for target in ('gateway', 'opencode'):
            with self.subTest(target=target):
                edge = edges['dashboard_' + target]
                self.assertEqual((edge['source'], edge['target'], edge['relation'], edge['state']),
                                 ('dashboard', target, 'traffic', 'unknown'))
                self.assertIn('read-only', edge['protocol'].lower())
        self.assertIn('Optional', edges['dashboard_opencode']['protocol'])
        storage = edges['relay_storage']
        self.assertEqual((storage['source'], storage['target'], storage['relation']),
                         ('relay', 'storage', 'contains'))
        self.assertIn('request chunk cache (read / write)', storage['protocol'])

    def test_topology_mailbox_is_relay_owned_durable_files_not_another_service(self):
        subject = self.supervisor()
        for relay_state in ('connected', 'unreachable'):
            with self.subTest(relay_state=relay_state):
                subject.state.record_relay(relay_state)
                graph = subject.snapshot()['topology']
                mailbox = next(node for node in graph['nodes'] if node['id'] == 'mailbox')
                self.assertEqual((mailbox['label'], mailbox['kind'], mailbox['group'], mailbox['owner']),
                                 ('Response mailbox', 'storage', 'remote', 'relay'))
                self.assertFalse(mailbox['managed'])
                self.assertEqual(mailbox['actions'], [])
                self.assertEqual((mailbox['lifecycle'], mailbox['readiness'], mailbox['checked_at']),
                                 ('unknown', 'unknown', None))
                self.assertIn('persisted before delivery', mailbox['detail'])
                self.assertIn('PC fetches through the relay by byte offset', mailbox['detail'])
                self.assertIn('streaming alone does not delete payloads', mailbox['detail'])
                self.assertIn('ACK or retention expiry', mailbox['detail'])
                self.assertIn('tombstones remain', mailbox['detail'])
                related = [edge for edge in graph['edges']
                           if 'mailbox' in (edge['source'], edge['target'])]
                self.assertEqual(related, [{
                    'id': 'relay_mailbox', 'source': 'relay', 'target': 'mailbox',
                    'relation': 'contains',
                    'protocol': 'Persist checksummed frames; read by offset; release on ACK / expiry',
                    'state': 'unknown',
                }])

    def test_gate_topology_separates_listener_from_backend_readiness(self):
        self.config['gate_url'] = 'http://127.0.0.1:18889'
        self.config['opencode_directory'] = str(self.root / 'workspace')
        self.component('gate')
        subject = self.supervisor()
        gate = lambda: next(node for node in subject.snapshot()['topology']['nodes'] if node['id'] == 'gate')
        edge = lambda name: next(edge for edge in subject.snapshot()['topology']['edges'] if edge['id'] == name)
        subject.state.observe('gate', control.Observation('running', 'ready', ''))
        subject.state.observe('gateway', control.Observation('running', 'ready', ''))
        subject.state.observe('opencode', control.Observation('running', 'ready', ''))
        subject.state.observe('plugin', control.Observation('unknown', 'ready', ''))
        subject.state.record_relay('connected')
        self.assertEqual(gate()['detail'], 'Listener ready. Backend ready: gateway forwarding, OpenCode service, and plugin verified.')
        self.assertEqual((edge('vscode_gate')['state'], edge('gate_opencode')['state'],
                          edge('gate_gateway')['state'], edge('supervisor_gate')['state']),
                         ('ready', 'ready', 'ready', 'ready'))
        for node, state, reason in (('gateway', 'not_ready', 'gateway_down'),
                                    ('opencode', 'not_ready', 'service_down'),
                                    ('plugin', 'not_ready', 'plugin_unavailable')):
            with self.subTest(reason=reason):
                subject.state.observe('gateway', control.Observation('running', 'ready', ''))
                subject.state.observe('opencode', control.Observation('running', 'ready', ''))
                subject.state.observe('plugin', control.Observation('unknown', 'ready', ''))
                subject.state.record_relay('connected')
                subject.state.observe(node, control.Observation('running', state, ''))
                if reason == 'gateway_down':
                    self.assertIn('Relay unavailable: gateway_down.', gate()['detail'])
                    self.assertIn('Attached frontends can open sessions', gate()['detail'])
                else:
                    self.assertIn(f'Local backend unavailable: {reason}.', gate()['detail'])
                self.assertEqual(gate()['readiness'], 'ready')
                self.assertEqual(edge('gate_opencode')['state'],
                                 'ready' if reason == 'gateway_down' else 'not_ready')
                self.assertEqual(edge('vscode_gate')['state'], 'ready')
                self.assertEqual(edge('supervisor_gate')['state'], 'ready')
                self.assertEqual(edge('gate_gateway')['state'],
                                 'not_ready' if reason == 'gateway_down' else 'ready')
        subject.state.observations = {}
        subject.state.observe('gate', control.Observation('running', 'ready', ''))
        self.assertEqual(gate()['detail'], 'Listener ready. Backend readiness not yet verified by independent probes.')
        self.assertEqual(edge('gate_opencode')['state'], 'unknown')
        subject.state.observe('gate', control.Observation('stopped', 'not_ready', ''))
        self.assertIn('Stopped. Varro and OpenChamber cannot connect.', gate()['detail'])
        self.assertEqual(edge('vscode_gate')['state'], 'not_ready')
        unconfigured = control.Supervisor(self.config | {'components': {}})
        self.addCleanup(unconfigured.close)
        node = next(node for node in unconfigured.snapshot()['topology']['nodes'] if node['id'] == 'gate')
        self.assertEqual(node['detail'], 'Not configured. Add components.gate to run Varro or OpenChamber attach-only through the supervisor.')

    def test_managed_reload_can_add_gate_without_replacing_a_running_owner(self):
        self.config['gate_url'] = 'http://127.0.0.1:18889'
        subject = self.supervisor()
        spec = {'command': ['/opt/bin/deltarelay', 'gate', '--listen', '127.0.0.1:18889'],
                'pid_file': str(self.root / 'gate.pid'), 'port': 18889}
        self.assertTrue(subject.apply_managed({**subject.config['components'], 'gate': spec}))
        self.assertEqual(subject.config['components']['gate'], spec)
        self.assertTrue(subject.state._can_start['gate'])
        with self.assertRaisesRegex(control.ControlError, '^configuration_error$'):
            subject.apply_managed({**subject.config['components'],
                                   'gate': {**spec, 'command': [*spec['command'], '--health-cache', '1s']}})

    def test_private_config_validates_origins_and_browser_cannot_configure_commands(self):
        for url in ('http://evil.example', 'http://user@127.0.0.1:8787', 'http://127.0.0.1:8787/path'):
            self.config['relay_url'] = url
            with self.assertRaises(control.ControlError): control.validate(self.config)
        self.config['relay_url'] = 'http://127.0.0.1:18787'
        for url in ('http://evil.example', 'ftp://example.com/', 'https://user@example.com/', 'https://example.com/?query=1'):
            self.config['internet_check_url'] = url
            with self.assertRaises(control.ControlError): control.validate(self.config)
        for url in ('https://example.net/', 'http://127.0.0.1:9/'):
            self.config['internet_check_url'] = url
            control.validate(self.config)


class StateOwnershipTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = {'version': 1, 'profile': str(self.root), 'relay_url': 'http://127.0.0.1:18787',
                       'gateway_url': 'http://127.0.0.1:18788',
                       'relay_token_file': str(self.root / 'relay.token'),
                       'local_token_file': str(self.root / 'local.token'),
                       'relay_state_file': str(self.root / 'identity.json'),
                       'components': {}}
        configure_provider(self.config)

    def supervisor(self, **kwargs):
        result = control.Supervisor(self.config, **kwargs)
        self.addCleanup(result.close)
        result.prepare_provider()
        return result

    def test_state_history_tracks_connection_and_recovery_without_exposing_private_data(self):
        subject = self.supervisor()
        path = subject.directory / 'state-history.jsonl'
        self.assertTrue(path.exists())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        subject.state.record_relay('connected')
        subject.state.begin_operation('restart_gateway')
        now = int(time.time())
        history = subject.history.query(now - 60, now + 1, 61)
        self.assertEqual(history['version'], 1)
        self.assertEqual(history['current']['state'], 'recovering')
        self.assertGreaterEqual(history['totals']['connected'], 0)
        self.assertNotIn('relay-secret', json.dumps(history))
        self.assertNotIn(str(self.root), json.dumps(history))

    def test_snapshot_returns_copies_of_all_observable_state(self):
        subject = self.supervisor()
        snapshot = subject.snapshot()
        snapshot['settings']['auto_wake'] = True
        snapshot['recovery']['busy'] = True
        snapshot['components'][0]['state'] = 'tampered'
        snapshot['remote']['id'] = 'tampered'
        self.assertFalse(subject.state.settings_copy()['auto_wake'])
        self.assertFalse(subject.state.recovery_copy()['busy'])
        self.assertNotEqual(subject.state.states_copy()[control.COMPONENTS[0]], 'tampered')
        self.assertNotEqual(subject.snapshot()['remote']['id'], 'tampered')

    def test_snapshots_stay_consistent_while_operations_transition(self):
        subject = self.supervisor()
        state = subject.state
        stop = threading.Event()
        errors = []

        def writer():
            try:
                for _ in range(1000):
                    state.begin_operation('restart_gateway')
                    state.set_component('gateway', 'starting')
                    state.set_component('gateway', 'running')
                    state.begin_attempt('recovering_connection')
                    state.update_recovery(last_error='bounded_failure')
                    state.finish_operation()
            except BaseException as error:  # Surface thread assertions to the test.
                errors.append(error)
            finally:
                stop.set()

        def reader():
            attempts = 0
            try:
                while not stop.is_set():
                    snapshot = state.snapshot()
                    recovery = snapshot['recovery']
                    self.assertEqual(set(snapshot), {'version', 'managed', 'collected_at', 'settings', 'recovery',
                                                     'relay_state', 'system_connected', 'internet_state',
                                                     'internet_checked_at', 'remote', 'components', 'topology'})
                    if not recovery['busy']:
                        self.assertIn(recovery['phase'], ('starting', 'monitoring'))
                    self.assertGreaterEqual(recovery['attempts'], attempts)
                    self.assertEqual(len(snapshot['components']), len(control.COMPONENTS))
                    self.assertEqual(set(snapshot['settings']), {'auto_reconnect', 'auto_wake'})
                    attempts = recovery['attempts']
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=10)
        self.assertEqual(errors, [])

    def test_slow_settings_persistence_does_not_block_snapshots(self):
        subject = self.supervisor()
        entered, release = threading.Event(), threading.Event()
        value = {'auto_reconnect': False, 'auto_wake': True}

        def persist(settings):
            entered.set()
            self.assertTrue(release.wait(2))

        writer = threading.Thread(target=subject.state.apply_settings, args=(value, persist))
        writer.start()
        self.assertTrue(entered.wait(1))
        reader_done = threading.Event()
        threading.Thread(target=lambda: (subject.snapshot(), reader_done.set()), daemon=True).start()
        self.assertTrue(reader_done.wait(0.5), 'snapshot waited for settings disk I/O')
        release.set()
        writer.join(timeout=2)
        self.assertEqual(subject.state.settings_copy(), value)

    def test_failed_settings_persistence_keeps_the_previous_snapshot(self):
        subject = self.supervisor()
        before = subject.state.settings_copy()
        with patch.object(supervisor_impl, 'save_json', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                subject.update_settings({'auto_reconnect': False, 'auto_wake': True})
        self.assertEqual(subject.state.settings_copy(), before)

    def test_collaborators_are_injectable_at_real_boundaries(self):
        class Probe:
            def relay(self): return 'connected'
            def internet(self): return 'connected'
            def expected_identity(self): return 'a' * 64

        class Processes:
            def __init__(self):
                self.children, self.identities, self.started = {}, {}, []

            def identity(self, _): return None

            def start(self, name): self.started.append(name)

            def stop(self, name): self.started.append('stop:' + name)

        processes = Processes()
        self.config['components']['gateway'] = {'command': ['/bin/true'], 'pid_file': str(self.root / 'gateway.pid')}
        subject = self.supervisor(probes=Probe(), processes=processes)
        self.assertEqual(subject.probe(), 'connected')
        self.assertEqual(subject.expected_identity(), 'a' * 64)
        subject.start_component('gateway')
        self.assertEqual(processes.started, ['gateway'])

    def test_executable_entry_point_imports_away_from_the_repository(self):
        scripts = [Path(__file__).resolve().parents[1] / 'deploy/supervisor.py',
                   Path(__file__).resolve().parents[1] / 'deploy/start_supervisor.py']
        with tempfile.TemporaryDirectory() as directory:
            for script in scripts:
                with self.subTest(script=script.name):
                    result = subprocess.run([sys.executable, '-B', str(script), '--help'], cwd=directory,
                                            text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('--config', result.stdout)


class RecoveryPolicyTest(unittest.TestCase):
    def test_backoff_and_provider_retry_use_injected_clock(self):
        now = [0.0]
        wall = [1000.0]
        policy = control.RecoveryPolicy(clock=lambda: now[0], wall_clock=lambda: wall[0])
        for _ in range(2):
            policy.note_failure()
        self.assertFalse(policy.recovery_due())
        policy.note_failure()
        self.assertTrue(policy.recovery_due())
        retry_at = policy.schedule_retry()
        self.assertEqual(retry_at, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(1002)))
        self.assertEqual(policy.delay_value(), 4)
        self.assertEqual(policy.next_attempt_value(), 2)
        policy.record_connected()
        self.assertEqual((policy.failures, policy.delay_value(), policy.next_attempt_value()), (0, 2, 0))

        policy.provider_failed('unreachable', False)
        self.assertFalse(policy.provider_due())
        now[0] = 2
        self.assertTrue(policy.provider_due())
        policy.provider_ok(host_status_next=20)
        self.assertFalse(policy.host_status_due())
        now[0] = 20
        self.assertTrue(policy.host_status_due())
        policy.provider_failed('identity_mismatch', True)
        self.assertEqual(policy.provider_blocked_value(), 'identity_mismatch')
        self.assertFalse(policy.provider_due())
        self.assertEqual(policy.provider_status(), ('identity_mismatch', 'identity_mismatch', None))


@unittest.skipUnless(os.environ.get('DELTARELAY_RECOVERY_TEST_BINARY'),
                     'set DELTARELAY_RECOVERY_TEST_BINARY for supervised real transport recovery')
class RealTransportTest(unittest.TestCase):
    def test_two_network_switches_resume_one_provider_generation(self):
        binary = os.environ['DELTARELAY_RECOVERY_TEST_BINARY']
        frames = [b'data: first\n\n', b'data: middle\n\n', b'data: finished\n\n']
        releases = [threading.Event(), threading.Event()]
        calls = []

        class Provider(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                calls.append(1)
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.write(frames[0])
                self.wfile.flush()
                for event, frame in zip(releases, frames[1:]):
                    if not event.wait(25): return
                    self.wfile.write(frame)
                    self.wfile.flush()

        def free_port():
            with socket.socket() as listener:
                listener.bind(('127.0.0.1', 0))
                return listener.getsockname()[1]

        forwarder = '''import asyncio, sys
async def pump(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()
async def accept(reader, writer):
    try:
        remote, destination = await asyncio.open_connection('127.0.0.1', int(sys.argv[2]))
    except OSError:
        writer.close()
        return
    tasks = [asyncio.create_task(pump(reader, destination)), asyncio.create_task(pump(remote, writer))]
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in tasks: task.cancel()
async def main():
    server = await asyncio.start_server(accept, '127.0.0.1', int(sys.argv[1]))
    async with server: await server.serve_forever()
asyncio.run(main())
'''
        with tempfile.TemporaryDirectory() as directory, http.server.ThreadingHTTPServer(('127.0.0.1', 0), Provider) as provider:
            root = Path(directory)
            provider_thread = threading.Thread(target=provider.serve_forever, daemon=True)
            provider_thread.start()
            server_port, tunnel_port, gateway_port = free_port(), free_port(), free_port()
            origin = f'http://127.0.0.1:{provider.server_port}'
            for name, value in [('relay.token', 'relay-secret'), ('local.token', 'local-secret'),
                                ('upstreams.json', json.dumps([{'name': 'mock', 'origin': origin, 'path_prefix': '/v1/'}]))]:
                path = root / name
                path.write_text(value)
                path.chmod(0o600)
            log = (root / 'relay.log').open('ab')
            relay = subprocess.Popen([binary, 'serve', '--listen', f'127.0.0.1:{server_port}', '--data', str(root / 'store'),
                                      '--token-file', str(root / 'relay.token'), '--upstreams', str(root / 'upstreams.json'),
                                      '--allow-private-upstreams'], stdout=log, stderr=log)
            subject = None
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                info_request = urllib.request.Request(f'http://127.0.0.1:{server_port}/info', headers={'Authorization': 'Bearer relay-secret'})
                deadline = time.monotonic() + 10
                while True:
                    try:
                        with opener.open(info_request, timeout=1) as response: identity = json.load(response)['state_id']
                        break
                    except OSError:
                        if time.monotonic() >= deadline: raise
                        time.sleep(0.05)
                state = root / 'identity.json'
                state.write_text(json.dumps(identity))
                state.chmod(0o600)
                plugin = root / 'custom-provider.py'
                plugin.write_text('''import json, sys
request = json.load(sys.stdin)
config = json.load(open(request['config_file']))
method = request['method']
if method == 'describe': result = {'id': 'local_fault_test', 'label': 'Custom remote host', 'capabilities': []}
elif method == 'connection': result = config
else: result = {'host_state': 'unknown'}
print(json.dumps({'protocol_version': 1, 'id': request['id'], 'result': result}))
''')
                plugin_config = root / 'custom-provider.json'
                plugin_config.write_text(json.dumps({'relay_url': f'http://127.0.0.1:{tunnel_port}', 'tunnel': {
                    'command': [sys.executable, '-c', forwarder, str(tunnel_port), str(server_port)], 'port': tunnel_port}}))
                plugin_config.chmod(0o600)
                subject = control.Supervisor({
                    'version': 1, 'profile': str(root), 'relay_url': f'http://127.0.0.1:{tunnel_port}',
                    'gateway_url': f'http://127.0.0.1:{gateway_port}', 'relay_token_file': str(root / 'relay.token'),
                    'local_token_file': str(root / 'local.token'), 'relay_state_file': str(state),
                    'remote': {'command': [sys.executable, '-B', str(plugin)], 'config_file': str(plugin_config)},
                    'components': {
                        'gateway': {'command': [binary, 'gateway', '--listen', f'127.0.0.1:{gateway_port}',
                                                '--server', f'http://127.0.0.1:{tunnel_port}', '--token-file', str(root / 'relay.token'),
                                                '--local-token-file', str(root / 'local.token'), '--upstreams', str(root / 'upstreams.json'),
                                                '--allow-private-upstreams', '--state-dir', str(root / 'state'), '--stats-file', str(root / 'stats.json')],
                                     'pid_file': str(root / 'gateway.pid'), 'port': gateway_port},
                    }})
                subject.prepare_provider()
                subject.start_component('tunnel')
                subject.start_component('gateway')
                deadline = time.monotonic() + 10
                while subject.probe() != 'connected':
                    if time.monotonic() >= deadline: self.fail('tunnel did not become ready')
                    time.sleep(0.05)
                time.sleep(0.1)
                gateway_pid = subject.processes.children['gateway'].pid
                request = urllib.request.Request(f'http://127.0.0.1:{gateway_port}/proxy', data=b'{"model":"mock","input":"reconnect test"}', headers={
                    'Content-Type': 'application/json', 'X-DeltaRelay-Local-Token': 'local-secret',
                    'X-DeltaRelay-Target': origin + '/v1/responses', 'X-DeltaRelay-Request-ID': str(uuid.uuid4())})
                with opener.open(request, timeout=20) as response:
                    self.assertEqual(response.read(len(frames[0])), frames[0])
                    for index in range(2):
                        subject.tick()
                        tunnel = subject.processes.children['tunnel']
                        tunnel.terminate()
                        tunnel.wait(timeout=3)
                        for _ in range(3): subject.tick()
                        self.assertNotEqual(subject.processes.children['tunnel'].pid, tunnel.pid)
                        self.assertEqual(subject.processes.children['gateway'].pid, gateway_pid)
                        releases[index].set()
                        self.assertEqual(response.read(len(frames[index + 1])), frames[index + 1])
                    self.assertEqual(response.read(), b'')
                self.assertEqual(len(calls), 1, 'network repair duplicated provider generation')
                self.assertEqual(json.loads(state.read_text()), identity)
                self.assertEqual(subject.probe(), 'connected')
                self.assertEqual(subject.snapshot()['remote']['id'], 'local_fault_test')
            finally:
                for release in releases: release.set()
                if subject:
                    for child in subject.processes.children.values(): SupervisorTest.cleanup_child(child)
                    subject.close()
                SupervisorTest.cleanup_child(relay)
                log.close()
                provider.shutdown()


if __name__ == '__main__':
    unittest.main()
