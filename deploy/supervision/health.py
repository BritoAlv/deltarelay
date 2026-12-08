"""Read-only system diagnostics shared by both local frontends."""

import copy
from pathlib import Path
import re
import threading
import time

from remote_provider import ProviderError, run_command, strict_json

from . import runtime_paths
from .config import local_cli
from .state import stamp
from .system_api import SYSTEM_VERSION, connection_state
from .usage_history import ACCOUNT_ID, MAX_LABEL_POINTS, clean_label, new_scope, valid_scope


class SystemHealth:
    intervals = {'gateway': 5, 'auth': 10, 'usage': 30}

    def __init__(self, config, stop, *, usage_history=None, scope=None):
        if scope is not None and not valid_scope(scope):
            raise ValueError('invalid account scope')
        if usage_history is not None and scope is None:
            raise ValueError('usage history requires a persisted account scope')
        binary = local_cli(config) or str(runtime_paths.engine_path() if runtime_paths.frozen()
                                          else Path(__file__).resolve().parents[2] / 'bin/deltarelay')
        prefix = [binary, 'system-health', '--source']
        self.commands = {
            'gateway': [*prefix, 'gateway', '--gateway', config['gateway_url'], '--local-token-file', config['local_token_file']],
        }
        dashboard = config['components'].get('dashboard', {}).get('command', [])
        service = dashboard_option(dashboard, 'opencode-service-file', config.get('opencode_service_file', ''))
        self.background_command = None
        if service:
            integration = dashboard_option(dashboard, 'auth-integration', 'openai')
            options = ['--opencode-service-file', service, '--auth-integration', integration,
                       '--account-scope', scope if scope is not None else new_scope()]
            self.commands.update({source: [*prefix, source, *options] for source in ('auth', 'usage')})
            self.background_command = [*self.commands['usage'], '--keys-only']
        self.usage_history = usage_history
        self.stop = stop
        self.lock = threading.Lock()
        self.pending = {}
        self.next_check = {}
        self.cache_keys = {}
        self.usage_last_ok = None
        self.sampler = None
        self.cache = {source: {'state': 'sampling' if source in self.commands else 'not_configured',
                               'checked_at': None, 'error': '', 'value': None}
                      for source in self.intervals}

    def observations(self):
        with self.lock:
            now = time.monotonic()
            for source in self.commands:
                if source not in self.pending and self.next_check.get(source, 0) <= now and not self.stop.is_set():
                    self._start_locked(source)
            fast = [self.pending[source] for source in ('gateway', 'auth') if source in self.pending]
        # Give a first, fast local read time to settle. Slow diagnostics never
        # hold up controls, or block this response on a provider usage endpoint.
        deadline = time.monotonic() + 1.5
        for finished in fast:
            finished.wait(max(0, deadline - time.monotonic()))
        with self.lock:
            return copy.deepcopy(self.cache)

    def _start_locked(self, source, *, keys_only=False):
        """Start one refresh while the caller already owns ``self.lock``."""
        pending = self.pending.get(source)
        if pending is not None:
            return pending
        if source not in self.commands or self.stop.is_set():
            return None
        finished = self.pending[source] = threading.Event()
        threading.Thread(target=self.refresh, args=(source, finished, keys_only), daemon=True).start()
        return finished

    def sample_usage(self):
        """Start a background Go-key-only usage sample, or join one in flight."""
        with self.lock:
            if self.background_command is None:
                return None
            return self._start_locked('usage', keys_only=True)

    def usage_sample_ok(self):
        with self.lock:
            return self.usage_last_ok is True

    def start_sampling(self, interval):
        """Run the Go-key-only usage producer without waiting for a health read."""
        if self.sampler is not None or self.background_command is None or interval <= 0:
            return
        from .usage_sampler import UsageSampler
        self.sampler = UsageSampler(self, interval)
        self.sampler.start()

    def close(self):
        sampler, self.sampler = self.sampler, None
        if sampler is not None:
            sampler.close()

    def refresh(self, source, finished, keys_only=False):
        result = None
        error = 'diagnostics_unavailable'
        benign_no_keys = False
        command = self.background_command if keys_only else self.commands[source]
        try:
            value = strict_json(run_command(command, timeout=12 if source == 'usage' else 6,
                                             cancel=self.stop, limit=131072))
            if isinstance(value, dict):
                if value.get('error') == 'go_keys_not_configured' and keys_only:
                    benign_no_keys = True
                    error = 'go_keys_not_configured'
                elif 'error' in value:
                    if isinstance(value['error'], str) and re.fullmatch('[a-z_]{1,64}', value['error']):
                        error = value['error']
                elif valid_observation(source, value):
                    result = value
        except (OSError, ValueError, ProviderError, RecursionError):
            pass
        finally:
            with self.lock:
                try:
                    previous = self.cache[source]['value']
                    if result is not None:
                        if source == 'usage':
                            if self.usage_history is not None:
                                self.usage_history.observe(result)
                            keys = result.pop('cache_keys', {})
                            old = {account['id']: account for account in ((previous or {}).get('accounts') or [])}
                            for account in result.get('accounts') or []:
                                identifier = account['id']
                                saved = old.get(identifier)
                                if (account['state'] == 'unavailable' and saved and 'allowance' in saved
                                        and keys.get(identifier) and keys[identifier] == self.cache_keys.get(identifier)):
                                    account['allowance'] = dict(saved['allowance'], stale=True)
                            self.cache_keys = keys
                        self.cache[source] = {'state': 'ready', 'value': result, 'checked_at': stamp(), 'error': ''}
                        if source == 'usage':
                            self.usage_last_ok = True
                    elif benign_no_keys:
                        # No saved Go key is a normal background state. Keep the
                        # health cache untouched so a Console fallback observation
                        # remains available, and let the next health read run.
                        self.next_check[source] = 0
                        self.usage_last_ok = True
                    else:
                        self.cache[source].update(state='stale' if previous is not None else 'unavailable', error=error)
                        if source == 'usage':
                            self.usage_last_ok = False
                    if not benign_no_keys:
                        self.next_check[source] = time.monotonic() + self.intervals[source]
                finally:
                    self.pending.pop(source, None)
                    finished.set()

    def snapshot(self, status):
        cache = self.observations()
        gateway = cache['gateway']
        diagnostics = gateway.pop('value')
        auth = cache['auth']
        auth_value = auth['value'] or {'state': auth['state'], 'stale': auth['state'] == 'unavailable'}
        if auth['state'] == 'stale':
            auth_value.update(state='unavailable', stale=True)
        usage = cache['usage']
        usage_value = usage.pop('value') or {}
        allowance = usage_value.get('allowance')
        accounts = usage_value.get('accounts') or []
        if usage['state'] == 'stale':
            for item in (allowance, *(account.get('allowance') for account in accounts)):
                if item is not None:
                    item['stale'] = True
        connection = connection_state(status)
        near_capacity = False
        if gateway['state'] != 'ready':
            summary = gateway['state']
        elif connection == 'not_ready':
            summary = 'not_ready'
        elif not diagnostics['relay']['reachable']:
            summary = connection if connection in ('remote_stopped', 'no_internet') else 'unreachable'
        else:
            relay = diagnostics['relay']['health']
            near_capacity = any(relay[limit] > 0 and relay[used] / relay[limit] >= .85 for used, limit in
                                (('cache_bytes', 'max_cache_bytes'), ('response_storage_bytes', 'max_response_storage_bytes')))
            local = diagnostics['gateway']
            summary = ('forwarding_disabled' if not relay['forwarding'] else
                       'attention' if near_capacity or local['pending_cancellations'] or local.get('control_error') else 'ok')
        network = {key: status[key] for key in ('collected_at', 'internet_state', 'internet_checked_at',
                                                'relay_state', 'remote', 'recovery', 'settings')}
        return {
            'contract_version': SYSTEM_VERSION, 'collected_at': stamp(), 'connection': connection,
            'system_connected': status.get('system_connected'), 'network': network,
            'summary': summary, 'storage_near_capacity': near_capacity,
            'diagnostics': dict(gateway, snapshot=diagnostics), 'auth': auth_value,
            'go_usage': dict(usage, allowance=allowance, accounts=accounts),
        }

    def active_account_identity(self):
        with self.lock:
            value = self.cache['usage']['value']
            accounts = value.get('accounts') if isinstance(value, dict) else None
            if not isinstance(accounts, list):
                return None
            for account in accounts:
                if not isinstance(account, dict) or account.get('active') is not True:
                    continue
                identifier = account.get('id')
                label = clean_label(account.get('label'))
                if (isinstance(identifier, str) and ACCOUNT_ID.fullmatch(identifier) is not None
                        and 1 <= len(label) <= MAX_LABEL_POINTS):
                    return {'id': identifier, 'label': label, 'active': True, 'state': 'unavailable'}
                return None
        return None

    @property
    def usage_configured(self):
        """Whether the existing managed usage collector is available."""
        return 'usage' in self.commands


def dashboard_option(command, name, default):
    """Honor existing Go dashboard flags when moving their readers behind the API."""
    flag = '--' + name
    for index in range(len(command) - 1, -1, -1):
        value = command[index]
        if value.startswith(flag + '='):
            return value[len(flag) + 1:]
        if value == flag and index + 1 < len(command):
            return command[index + 1]
    return default


def valid_observation(source, value):
    # The collector validates nested fields against the Go diagnostics types.
    # Reject missing envelopes so a different local build can't poison the cache.
    if source == 'gateway':
        return value.get('version') == 1 and all(isinstance(value.get(key), dict) for key in ('gateway', 'history', 'relay'))
    if source == 'auth':
        return isinstance(value.get('state'), str) and type(value.get('stale')) is bool
    accounts = value.get('accounts')
    return ('allowance' in value and 'accounts' in value and isinstance(value.get('cache_keys'), dict)
            and (accounts is None or isinstance(accounts, list) and all(isinstance(item, dict) and
                 isinstance(item.get('id'), str) and isinstance(item.get('state'), str) for item in accounts)))
