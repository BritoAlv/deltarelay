"""Frontend-independent rules for the versioned local system API."""

SYSTEM_VERSION = 1
SYSTEM_VERSION_HEADER = 'X-DeltaRelay-System-Version'


def connection_state(snapshot):
    if snapshot.get('system_connected') is True:
        return 'connected'
    if snapshot.get('system_connected') is False and snapshot['relay_state'] == 'connected':
        return 'not_ready'
    if snapshot['relay_state'] == 'connected':
        return 'connected'
    if snapshot['remote']['host_state'] == 'stopped':
        return 'remote_stopped'
    if snapshot['relay_state'] == 'unreachable':
        if snapshot['internet_state'] == 'unreachable':
            return 'no_internet'
        if snapshot['internet_state'] == 'connected':
            return 'vps_unreachable'
    return 'unknown'


def availability(snapshot, *, pending_stop, dashboard_enabled):
    topology = snapshot['topology']
    intent = topology['intent']
    run = topology['run'] or {}
    busy = snapshot['recovery']['busy'] or run.get('status') == 'running'
    stopping = pending_stop or (busy and run.get('action') == 'stop' and run.get('target') in ('all', 'remote'))
    system_stopped = intent['system'] == 'stopped'
    remote_stopped = intent['remote'] == 'stopped'
    busy_reason = 'operation_in_progress' if busy or stopping else ''
    settings_reason = busy_reason or ('system_stopped' if system_stopped else 'host_stopped' if remote_stopped else '')
    can_change_wake = 'host.wake' in snapshot['remote']['capabilities'] or snapshot['settings']['auto_wake']
    settings = {
        'auto_reconnect': rule(settings_reason),
        'auto_wake': rule(settings_reason if can_change_wake else 'unsupported_operation', confirm=True),
    }
    actions = {'all': {
        'start': rule(busy_reason, confirm=True),
        'stop': rule('operation_in_progress' if stopping else
                     'shutdown_not_configured' if topology['shutdown_blockers'] else '', confirm=True),
    }}
    for node in topology['nodes']:
        target = node['id']
        for action in node['actions']:
            if target == 'vscode' and action == 'open':
                # The configured editor is launched independently of service recovery.
                reason = 'operation_in_progress' if stopping else ''
            elif action == 'stop' and target == 'remote':
                reason = 'operation_in_progress' if stopping else ''
            elif target == 'dashboard' and not dashboard_enabled:
                reason = 'dashboard_disabled'
            elif action != 'open' and system_stopped:
                reason = 'system_stopped'
            elif remote_stopped and target in ('relay', 'tunnel') and action != 'stop':
                reason = 'host_stopped'
            else:
                reason = busy_reason
            actions.setdefault(target, {})[action] = rule(reason, confirm=action in ('restart', 'stop', 'wake'))
    return actions, settings


def rule(reason='', *, confirm=False):
    return {'available': not reason, 'reason': reason, 'confirmation_required': confirm}
