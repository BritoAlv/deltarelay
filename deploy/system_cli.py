"""Terminal client for the local system API."""

import json
from datetime import datetime
from pathlib import Path
import re
import secrets
import sys
import time
import unicodedata

from remote_provider import ProviderError, private_json
from supervision.config import validate
from supervision.control import control_request
from supervision.runtime_paths import load_runtime_config
from supervision.system_api import SYSTEM_VERSION


MUTATIONS = ('resume', 'component', 'remote', 'setup')
COMMANDS = ('status', 'settings', 'health', 'operation', *MUTATIONS)
ERRORS = {
    'configuration_error': 'The private supervisor configuration is missing or invalid.',
    'supervisor_unavailable': 'The local supervisor is unavailable. Run ./deltarelay start --no-dashboard to start it.',
    'unsupported_system_version': 'Restart the supervisor with the current DeltaRelay version.',
    'confirmation_required': 'Confirmation required. Pass --yes for noninteractive use.',
    'system_stopped': 'The system is intentionally stopped. Use ./deltarelay resume.',
    'host_stopped': 'The host is intentionally stopped. Wake it or resume the system first.',
    'operation_in_progress': 'A service operation is in progress.',
    'operation_not_found': 'That operation is no longer available. Check current status before retrying.',
    'operation_unconfirmed': 'No outcome was confirmed. The operation may still be running; check status before retrying.',
    'unsupported_operation': 'The configured provider or component does not currently offer this action.',
    'shutdown_not_configured': 'One or more managed components need an explicit stop command.',
    'setup_not_available': 'First-time SSH setup is not available for this deployment.',
}


def add_commands(commands, bounded_timeout):
    labels = {
        'status': 'show components, connection state and recovery',
        'settings': 'read or edit automatic recovery and wake settings',
        'health': 'show gateway, relay, storage and provider diagnostics',
        'resume': 'start or recover the managed system',
        'component': 'start, stop, recover, restart or open a component',
        'remote': 'wake the remote host when supported',
        'setup': 'check or perform first-time remote SSH setup',
        'operation': 'check the outcome of a submitted operation by ID',
    }
    for name in COMMANDS:
        parser = commands.add_parser(name, help=labels[name])
        parser.add_argument('--config', type=Path, help='private supervisor configuration, TOML or JSON (defaults to XDG configuration)')
        parser.add_argument('--color', choices=('auto', 'always', 'never'), default='auto')
        parser.add_argument('--json', action='store_true', help='write the API response as JSON')
        if name in ('status', 'health'):
            parser.add_argument('--watch', action='store_true', help='refresh every five seconds until interrupted')
        if name == 'status':
            parser.add_argument('target', nargs='?', help='inspect one component and its connections')
        if name == 'settings':
            parser.add_argument('--auto-reconnect', choices=('on', 'off'))
            parser.add_argument('--auto-wake', choices=('on', 'off'))
        if name in (*MUTATIONS, 'settings'):
            parser.add_argument('--yes', action='store_true', help='confirm without prompting')
        if name in MUTATIONS:
            parser.add_argument('--wait', action='store_true', help='wait for the operation result')
            parser.add_argument('--timeout', type=bounded_timeout, default=300, metavar='SECONDS')
        if name == 'component':
            parser.add_argument('action', choices=('start', 'stop', 'restart', 'recover', 'open'))
            parser.add_argument('target')
        if name == 'remote':
            parser.add_argument('action', choices=('wake',))
        if name == 'setup':
            parser.add_argument('target', nargs='?', help='SSH address')
            parser.add_argument('directory', nargs='?', help='new private directory on the remote computer')
            parser.add_argument('--ssh-port', type=int, default=22)
            parser.add_argument('--remote-port', type=int, default=8787)
            parser.add_argument('--resume', action='store_true', help='resume the saved setup destination')
        if name == 'operation':
            parser.add_argument('identifier')


class SystemClient:
    def __init__(self, path):
        try:
            config = load_runtime_config(path)
            validate(config)
        except (OSError, ValueError, ProviderError) as error:
            raise ProviderError('configuration_error') from error
        self.socket = Path(config['profile']) / 'control' / 'supervisor.sock'

    def request(self, method, endpoint, body=None):
        code, result = control_request(self.socket, method, endpoint, body, version=SYSTEM_VERSION)
        if code is None:
            raise ProviderError('supervisor_unavailable' if method == 'GET' else 'operation_unconfirmed')
        if code == 404 and endpoint in ('/health', '/settings'):
            raise ProviderError('unsupported_system_version')
        if code not in (200, 202):
            raise ProviderError(result.get('error', 'invalid_supervisor_response') if isinstance(result, dict)
                                else 'invalid_supervisor_response')
        expected = 'version' if endpoint == '/setup' and method == 'GET' else 'contract_version'
        if not isinstance(result, dict) or type(result.get(expected)) is not int or result[expected] != SYSTEM_VERSION:
            raise ProviderError('unsupported_system_version')
        return result


def confirm(message, args, errors):
    if args.yes:
        return True
    if not sys.stdin.isatty():
        raise ProviderError('confirmation_required')
    errors.write(f'{message} [y/N]')
    return sys.stdin.readline().strip().lower() in ('y', 'yes')


def text(value):
    return ''.join(c for c in str(value) if unicodedata.category(c) not in ('Cc', 'Cf'))


def words(value):
    return text(value).replace('_', ' ')


def error_message(code):
    return ERRORS.get(code, words(code).capitalize() + '.')


def print_settings(result, console):
    for key, value in result['settings'].items():
        rule = result['settings_availability'][key]
        label = 'Automatic recovery' if key == 'auto_reconnect' else 'Automatic remote wake'
        suffix = '' if rule['available'] else f" · {error_message(rule['reason'])}"
        console.write(f"{label}: {'on' if value else 'off'}{suffix}")


def print_operation(result, console):
    suffix = f" · {error_message(result['error'])}" if result.get('error') else ''
    console.write(f"{words(result['action']).capitalize()} {text(result['target'])}: {words(result['status'])} ({result['id']}){suffix}")


def print_status(result, console, target=None):
    topology = result['topology']
    nodes = {node['id']: node for node in topology['nodes']}
    if target is not None and target not in nodes:
        raise ProviderError('unknown_component')
    recovery = result['recovery']
    connection = {'connected': 'system connected', 'not_ready': 'system not connected'}.get(result['connection'], words(result['connection']))
    console.write(f"System: {words(topology['intent']['system'])} · {connection} · {words(recovery['phase'])}")
    if recovery['last_error']:
        console.write(f"Last recovery issue: {error_message(recovery['last_error'])}")
    console.write(f"Recovery attempts: {recovery['attempts']} · Last connected: {recovery['last_connected_at'] or 'never'}"
                  f" · Next retry: {recovery['next_retry_at'] or 'not scheduled'}")
    if result.get('last_operation'):
        print_operation(result['last_operation'], console)
    actions = result['action_availability']
    for node in nodes.values() if target is None else (nodes[target],):
        identifier = node['id']
        allowed = ', '.join(action for action, rule in actions.get(identifier, {}).items() if rule['available'])
        suffix = f' · actions: {allowed}' if allowed else ''
        lifecycle, readiness = words(node['lifecycle']), words(node['readiness'])
        if identifier == 'remote':
            if lifecycle == 'unknown' and readiness == 'ready':
                readiness = 'reachable'
            lifecycle = f'power {lifecycle}'
        console.write(f"  {identifier:<15} {lifecycle} · {readiness}{suffix}")
        if target:
            console.write(f"  {text(node['label'])} · Desired: {words(node['desired'])} · Checked: {node['checked_at'] or 'unavailable'}")
            console.write(f"  {text(node['detail'])}")
            for edge in topology['edges']:
                if target in (edge['source'], edge['target']):
                    console.write(f"  {edge['source']} → {edge['target']}: {words(edge['state'])} · {text(edge['protocol'])}")
            for action, rule in actions.get(target, {}).items():
                if not rule['available']:
                    console.write(f"  {action}: {error_message(rule['reason'])}")
    print_settings(result, console)


def reading(value, unit=''):
    return 'unavailable' if value is None else f'{value:g}{unit}'


def byte_size(value):
    if value is None:
        return 'unavailable'
    amount = float(value)
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'):
        if amount < 1024 or unit == 'PiB':
            return f'{amount:.4g} {unit}'
        amount /= 1024


def print_health(result, console):
    diagnostic = result['diagnostics']
    network = result['network']
    console.write(f"System health: {words(result['summary'])} · Connection: {words(result['connection'])}")
    console.write(f"  Internet: {words(network['internet_state'])} · Relay: {words(network['relay_state'])}"
                  f" · Host power: {words(network['remote']['host_state'])}")
    snapshot = diagnostic['snapshot']
    if snapshot is None:
        console.write(f"Gateway diagnostics: {words(diagnostic['state'])}"
                      + (f" · {error_message(diagnostic['error'])}" if diagnostic['error'] else ''))
    else:
        gateway, relay, history = snapshot['gateway'], snapshot['relay'], snapshot['history']
        console.write(f"Gateway ({words(diagnostic['state'])}, checked {diagnostic['checked_at']}):"
                      f" {gateway['active']}/{gateway['concurrency']} request slots · {gateway['pending_cancellations']} pending cancellations")
        uptime = max(0, duration_seconds(snapshot['collected_at']) - duration_seconds(gateway['started_at']))
        console.write(f"  Uptime: {uptime:g}s"
                      + (f" · {error_message(gateway['control_error'])}" if gateway.get('control_error') else ''))
        if relay['reachable']:
            print_relay(relay, history.get('host') or network['remote']['label'], diagnostic['state'], result['storage_near_capacity'], console)
        else:
            console.write('Remote host readings, storage and forwarding: unavailable')
        persistence = 'save failed' if history['persistence_error'] else 'on disk' if history['persistent'] else 'in memory'
        console.write(f"History: {persistence}")
        for provider in snapshot['providers']:
            endpoint = f" · {text(provider['origin'])}{text(provider.get('path_prefix', ''))}" if provider.get('origin') else ''
            last = (provider.get('last_error') or f"HTTP {provider['last_status']}") if provider.get('last_seen') else 'unobserved'
            console.write(f"  {text(provider['name'])}{endpoint}: {provider['active']} running · {words(last)}"
                          + (f" ({provider['last_seen']})" if provider.get('last_seen') else ''))
    auth = result['auth']
    console.write(f"OAuth: {words(auth['state'])}" + (' · stale' if auth['stale'] else '')
                  + (f" · Expires {auth['expires_at']}" if auth.get('expires_at') else '')
                  + (f" · Checked {auth['checked_at']}" if auth.get('checked_at') else ''))
    usage = result['go_usage']
    usage_state = 'unavailable' if usage['state'] == 'ready' and not (usage['allowance'] or usage['accounts']) else usage['state']
    console.write(f"OpenCode Go usage: {words(usage_state)}")
    if usage['allowance']:
        print_allowance(usage['allowance'], console)
    for account in usage['accounts']:
        console.write(f"  {text(account['label'])} · {'active' if account['active'] else 'saved'} · {words(account['state'])}")
        if account.get('allowance'):
            print_allowance(account['allowance'], console)


def duration_seconds(timestamp):
    # Gateway diagnostics timestamps are UTC RFC 3339; uptime is based on the
    # recorded observation, so it does not drift for stale samples.
    return int(datetime.fromisoformat(timestamp).timestamp())


def print_relay(relay, label, state, near_capacity, console):
    health = relay['health']
    host = health.get('host_usage') or {}
    cpu = host.get('cpu') or {}
    memory = host.get('memory')
    process = health.get('process') or {}
    memory_text = 'unavailable' if memory is None else (
        f"{byte_size(memory['total_bytes'] - memory['available_bytes'])} of {byte_size(memory['total_bytes'])} used"
        f" · {byte_size(memory['available_bytes'])} available")
    host_cpu = reading(cpu.get('percent'), '%') if cpu or not host.get('logical_cpus') else 'sampling'
    cpu_window = f" · {cpu['window_ms'] / 1000:g}s average" if cpu else ''
    console.write(f"Remote host: {text(label)} · {relay['latency_ms']} ms · Relay state ID: {text(health['state_id'][:14])}")
    console.write(f"  Host CPU: {host_cpu} · vCPUs: {host.get('logical_cpus', 'unavailable')}{cpu_window} · RAM: {memory_text}")
    if host:
        stale = ' · stale' if host.get('stale') or state == 'stale' else ''
        console.write(f"  Host sample: {host['sampled_at']}{stale}")
    console.write(f"  Relay CPU (one vCPU, 15s avg): {reading(process.get('cpu_percent'), '%')}"
                  f" · RAM (RSS): {byte_size(process.get('rss_bytes'))}")
    console.write(f"  Cache: {byte_size(health['cache_bytes'])} / {byte_size(health['max_cache_bytes'])}"
                  f" · Mailbox: {byte_size(health['response_storage_bytes'])} / {byte_size(health['max_response_storage_bytes'])}"
                  + (' · near capacity' if near_capacity else ''))
    console.write(f"  Forwarding: {'enabled' if health['forwarding'] else 'disabled'}")


def print_allowance(allowance, console):
    suffix = ' · stale' if allowance['stale'] else ''
    console.write(f"    Checked {allowance['checked_at']}{suffix}")
    for key, label in (('rolling', '5-hour'), ('weekly', 'Weekly'), ('monthly', 'Monthly')):
        meter = allowance[key]
        limit = ' · limited' if meter['limited'] else ''
        console.write(f"    {label}: {meter['percent']:g}% used{limit} · Resets {meter['resets_at']}")


def print_setup(result, console):
    state = 'in progress' if result['busy'] else 'required' if result['required'] else 'complete'
    console.write(f'Remote setup: {state}')
    if result['target']:
        target = result['target']
        console.write(f"  {text(target['target'])}:{target['ssh_port']} · {text(target['remote_directory'])} · Relay port {target['remote_port']}")
    if result['last_error']:
        console.write(error_message(result['last_error']))


def output(result, args, console, presenter):
    if args.json:
        print(json.dumps(result, ensure_ascii=True), flush=True)
    else:
        presenter(result, console)


def display(client, args, console):
    endpoint = '/' + args.command
    presenter = print_health
    if args.command == 'status':
        presenter = lambda value, stream: print_status(value, stream, args.target)
    while True:
        result = client.request('GET', endpoint)
        if args.command == 'health' and not args.watch:
            deadline = time.monotonic() + 12
            while any(source == 'sampling' for source in (result['diagnostics']['state'], result['auth']['state'],
                                                           result['go_usage']['state'])) and time.monotonic() < deadline:
                time.sleep(.3)
                result = client.request('GET', endpoint)
        output(result, args, console, presenter)
        if not args.watch:
            return 0
        time.sleep(5)


def settings(client, args, console, errors):
    result = client.request('GET', '/settings')
    changes = {key: getattr(args, key) == 'on' for key in ('auto_reconnect', 'auto_wake') if getattr(args, key) is not None}
    if changes:
        for key in changes:
            rule = result['settings_availability'][key]
            if not rule['available']:
                raise ProviderError(rule['reason'])
        needs_confirmation = any(value and not result['settings'][key] and result['settings_availability'][key]['confirmation_required']
                                 for key, value in changes.items())
        if needs_confirmation and not confirm('Allow automatic remote wake? Compute charges may resume.', args, errors):
            return 0
        result = client.request('POST', '/settings', {**changes, 'confirmed': args.yes or needs_confirmation})
    output(result, args, console, print_settings)
    return 0


def wait_operation(client, identifier, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = client.request('GET', f'/operations/{identifier}')
            if result['status'] in ('completed', 'failed', 'interrupted'):
                return result
        except ProviderError as error:
            if str(error) != 'supervisor_unavailable':
                raise
        time.sleep(.25)
    raise ProviderError('operation_unconfirmed')


def submit(client, endpoint, body, args, console, errors):
    result = client.request('POST', endpoint, body)
    identifier = result['operation_id']
    if args.wait:
        if not args.json:
            errors.write(f'Operation accepted ({identifier}); waiting for the result.')
        result = wait_operation(client, identifier, args.timeout)
        output(result, args, console, print_operation)
        return 0 if result['status'] == 'completed' else 1
    output(result, args, console, lambda value, stream: stream.write(f"Operation accepted: {value['operation_id']}"))
    return 0


def action(client, args, console, errors):
    status = client.request('GET', '/status')
    if args.command == 'resume':
        target, verb = 'all', 'start'
    elif args.command == 'remote':
        target, verb = 'remote', 'wake'
    else:
        target, verb = args.target, args.action
    rule = status['action_availability'].get(target, {}).get(verb)
    if rule is None:
        raise ProviderError('unsupported_operation')
    if not rule['available']:
        raise ProviderError(rule['reason'])
    if rule['confirmation_required']:
        detail = ' Remote compute may be started and incur charges.' if target in ('all', 'remote') and verb in ('start', 'wake') else ' Active work may be interrupted.'
        if not confirm(f'{verb.capitalize()} {text(target)}?{detail}', args, errors):
            return 0
    return submit(client, '/action', {'component': target, 'action': verb, 'request_id': secrets.token_hex(16),
                                      'confirmed': rule['confirmation_required']}, args, console, errors)


def setup(client, args, console, errors):
    client.request('GET', '/status')
    result = client.request('GET', '/setup')
    if not (args.target or args.directory or args.resume):
        output(result, args, console, print_setup)
        return 0
    if not result['available']:
        raise ProviderError('setup_not_available')
    if result['busy']:
        raise ProviderError('operation_in_progress')
    if args.resume:
        if args.target or args.directory or not result['target']:
            raise ProviderError('invalid_setup_request')
        target = result['target']
    else:
        if not args.target or not 1 <= args.ssh_port <= 65535 or not 1024 <= args.remote_port <= 65535:
            raise ProviderError('invalid_setup_request')
        target = {'provider': 'ssh', 'target': args.target, 'remote_directory': args.directory or '~/.local/share/deltarelay',
                  'ssh_port': args.ssh_port, 'remote_port': args.remote_port}
    if not confirm(f"Install DeltaRelay on {text(target['target'])} in {text(target['remote_directory'])}?", args, errors):
        return 0
    return submit(client, '/setup', {**target, 'confirmed': True}, args, console, errors)


def run(args, path, console, errors):
    try:
        client = SystemClient(path)
        if args.command in ('status', 'health'):
            return display(client, args, console)
        if args.command == 'settings':
            return settings(client, args, console, errors)
        if args.command == 'setup':
            return setup(client, args, console, errors)
        if args.command == 'operation':
            if not re.fullmatch('[a-f0-9]{16}', args.identifier):
                raise ProviderError('operation_not_found')
            result = client.request('GET', '/operations/' + args.identifier)
            output(result, args, console, print_operation)
            return 0
        return action(client, args, console, errors)
    except KeyboardInterrupt:
        if getattr(args, 'wait', False):
            errors.write('Stopped waiting. Check current status for the operation result.')
        return 130
    except ProviderError as error:
        errors.write(error_message(str(error)), '1;31')
        return 2 if str(error) == 'confirmation_required' else 1
