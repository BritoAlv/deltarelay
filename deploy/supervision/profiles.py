"""Private per-host profiles and the active-profile pointer.

New connection profiles live under ``.runtime/remote-hosts``. The
``.runtime/current`` symlink selects the active profile.
"""

import os
from pathlib import Path
import re
import signal
import stat
from threading import Event
import time

from config_io import read_config
from remote_provider import ExecutableProvider, ProviderError, private_json

from . import runtime_paths
from .process import matches, process


NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
SKIP_STOP = frozenset(('component_unmanaged', 'invalid_action', 'shutdown_not_configured',
                       'system_stopped', 'unsupported_operation'))


def runtime_root(project):
    return Path(project) / '.runtime'


def profiles_root(project):
    current = _current_profile_path(project)
    return current.parent if current is not None else runtime_root(project) / 'remote-hosts'


def current_link(project):
    return runtime_root(project) / 'current'


def valid_name(name):
    return isinstance(name, str) and NAME.fullmatch(name) is not None


def private_text(path, limit=4096):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                info.st_mode & 0o077 or info.st_size > limit):
            raise ProviderError('unsafe_private_file')
        value = file.read(limit + 1).strip()
        if not value:
            raise ProviderError('unsafe_private_file')
        return value


def private_directory(path):
    try:
        info = path.lstat()
    except OSError:
        raise ProviderError('profile_not_found') from None
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ProviderError('unsafe_profile_directory')


def resolve_profile(project, name):
    """Validate one profile and return its private paths and identity."""
    if not valid_name(name):
        raise ProviderError('invalid_profile_name')
    root = profiles_root(project)
    private_directory(root)
    path = root / name
    private_directory(path)
    try:
        provider = read_config(path / 'provider.json')
    except ProviderError:
        raise
    except (OSError, ValueError):
        raise ProviderError('invalid_profile') from None
    if not isinstance(provider, dict):
        raise ProviderError('invalid_profile')
    try:
        token = private_text(path / 'relay.token')
    except OSError:
        raise ProviderError('invalid_profile') from None
    if len(token) > 4096 or any(character.isspace() for character in token):
        raise ProviderError('invalid_profile')
    private_directory(path / 'state')
    try:
        identity = private_json(path / 'state/relay-state.json', 4096)
    except ProviderError:
        raise
    except (OSError, ValueError):
        raise ProviderError('invalid_profile') from None
    if not isinstance(identity, str) or not re.fullmatch(r'[0-9a-f]{64}', identity):
        raise ProviderError('invalid_profile')
    return {'name': name, 'path': path, 'provider': provider, 'state_id': identity}


def list_profiles(project):
    root = profiles_root(project)
    if not root.is_dir():
        return []
    result = []
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if not valid_name(entry.name):
            continue
        try:
            resolve_profile(project, entry.name)
        except ProviderError:
            continue
        result.append(entry.name)
    return result


def _current_profile_path(project):
    try:
        parts = Path(os.readlink(current_link(project))).parts
    except OSError:
        return None
    if len(parts) != 2 or not all(valid_name(part) for part in parts):
        return None
    path = runtime_root(project).joinpath(*parts)
    # An existing pointer can keep using its original private profile directory.
    # Only accept a direct child of .runtime; never follow a directory symlink.
    try:
        private_directory(path.parent)
    except ProviderError:
        return None
    return path


def active_profile(project):
    path = _current_profile_path(project)
    return path.name if path is not None else None


def point_current(project, name):
    """Atomically point ``.runtime/current`` at one validated profile."""
    profile = resolve_profile(project, name)
    root = runtime_root(project)
    link = current_link(project)
    if (link.exists() or link.is_symlink()) and not link.is_symlink():
        raise ProviderError('unsafe_current_pointer')
    temporary = root / f'.current.{os.getpid()}.{time.time_ns()}'
    try:
        os.symlink(str(profile['path'].relative_to(root)), temporary, target_is_directory=True)
        os.replace(temporary, link)
    finally:
        if temporary.is_symlink() or temporary.exists():
            temporary.unlink(missing_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return link


def find_supervisor(config_path):
    target = str(Path(config_path).resolve())
    for entry in Path('/proc').glob('[0-9]*'):
        info = process(entry.name)
        if info and target in info['args'] and any(
                arg.endswith('supervisor.py') or arg == '--internal-supervisor' for arg in info['args']):
            return info
    return None


def _control(socket_path, method, endpoint, body=None):
    from .control import control_request
    return control_request(socket_path, method, endpoint, body)


def _action(socket_path, component, action, *, confirmed=False, timeout=30):
    body = {'component': component, 'action': action}
    if confirmed:
        body['confirmed'] = True
    deadline = time.monotonic() + timeout
    while True:
        status, value = _control(socket_path, 'POST', '/action', body)
        if status == 202:
            return
        if status == 409 and isinstance(value, dict) and value.get('error') == 'operation_in_progress':
            pass
        elif status is None:
            pass
        else:
            error = value.get('error') if isinstance(value, dict) else None
            raise ProviderError(error if isinstance(error, str) and error else 'control_failed')
        if time.monotonic() >= deadline:
            raise ProviderError('operation_in_progress' if status == 409 else 'supervisor_unavailable')
        time.sleep(0.5)


def _component_states(snapshot):
    if not isinstance(snapshot, dict):
        return {}
    return {item.get('id'): item.get('state') for item in snapshot.get('components', [])
            if isinstance(item, dict)}


def _wait_components_stopped(socket_path, names, timeout=20):
    deadline = time.monotonic() + timeout
    while True:
        status, snapshot = _control(socket_path, 'GET', '/status')
        if status != 200:
            return
        states = _component_states(snapshot)
        if all(states.get(name) in ('stopped', 'unknown', 'unmanaged') for name in names):
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.25)


def _terminate(info, timeout=20):
    pid, birth = info['pid'], info['birth']
    current = process(pid)
    if not current or current['birth'] != birth:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = process(pid)
        if not current or current['birth'] != birth:
            return
        time.sleep(0.25)
    current = process(pid)
    if current and current['birth'] == birth:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _stop_pid_file(path, expected=None, timeout=8):
    try:
        pid = int(Path(path).read_text().strip())
    except (OSError, ValueError):
        return False
    info = process(pid)
    if not info or expected and not matches(info, list(expected)):
        return False
    birth = info['birth']
    current = process(pid)
    if not current or current['birth'] != birth:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = process(pid)
        if not current or current['birth'] != birth:
            return True
        time.sleep(0.25)
    current = process(pid)
    if current and current['birth'] == birth:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return True


def _stop_component(config, name, report):
    spec = config.get('components', {}).get(name)
    if not isinstance(spec, dict) or not spec.get('pid_file'):
        return
    # The engine path changes between releases. Use a profile-stable argument
    # for the relay components so a stop command from the new release can still
    # identify children launched by the previous one.
    if name in ('dashboard', 'gate', 'gateway') and config.get('local_token_file'):
        expected = [config['local_token_file']]
    else:
        expected = spec.get('match') or spec.get('command') or spec.get('start_command')
    if _stop_pid_file(spec['pid_file'], expected):
        report(f'Stopped local {name}')


def _stop_tunnel(config, report):
    path = Path(config['profile']) / 'control/provider-tunnel.pid'
    if not path.is_file() or not config.get('remote'):
        return
    try:
        provider = ExecutableProvider(config['remote'], config['relay_url'], Event())
        tunnel = provider.prepare().get('tunnel')
    except (ProviderError, OSError, ValueError):
        return
    if tunnel and _stop_pid_file(path, tunnel['command']):
        report('Stopped local remote connection')


def start_relay_components(config, report=print, timeout=30):
    """Start only the local relay components; leave OpenCode/frontends alone."""
    socket_path = Path(config['profile']) / 'control/supervisor.sock'
    components = config.get('components', {})
    for name in ('tunnel', 'gate', 'gateway'):
        if name != 'tunnel' and name not in components:
            continue
        try:
            _action(socket_path, name, 'start', confirmed=True, timeout=timeout)
            report(f'Started local {name}')
        except ProviderError as error:
            if str(error) not in SKIP_STOP:
                raise


def stop_local(config, config_path, report=print):
    """Stop the supervisor and its local services, never the remote host or OpenCode."""
    socket_path = Path(config['profile']) / 'control/supervisor.sock'
    status, _ = _control(socket_path, 'GET', '/status')
    supervisor = find_supervisor(config_path)
    components = config.get('components', {})
    names = ['tunnel'] + [name for name in ('openchamber', 'desktop', 'gate', 'gateway', 'dashboard')
                          if name in components]
    if status == 200:
        for name in names:
            try:
                _action(socket_path, name, 'stop', confirmed=True)
            except ProviderError as error:
                if str(error) not in SKIP_STOP:
                    raise
        _wait_components_stopped(socket_path, tuple(names))
    if supervisor:
        _terminate(supervisor)
        report('Stopped local supervisor')
    for name in ('gateway', 'gate', 'dashboard', 'openchamber', 'desktop'):
        _stop_component(config, name, report)
    _stop_tunnel(config, report)


def _wait_connected(socket_path, timeout=300):
    deadline = time.monotonic() + timeout
    last = None
    while True:
        status, snapshot = _control(socket_path, 'GET', '/status')
        if status == 200 and isinstance(snapshot, dict):
            last = snapshot
            states = _component_states(snapshot)
            recovery = snapshot.get('recovery', {})
            if (not recovery.get('busy') and snapshot.get('relay_state') == 'connected' and
                    states.get('gateway') == 'running'):
                return snapshot
        if time.monotonic() >= deadline:
            error = last.get('recovery', {}).get('last_error') if isinstance(last, dict) else ''
            raise ProviderError(error if isinstance(error, str) and error else 'connection_not_ready')
        time.sleep(1)


def start_local(project, config_path, config, report=print, *, no_dashboard=False):
    """Start the supervisor and make the active profile reachable."""
    from .launcher import start as launch
    launch(project, Path(config_path), no_dashboard=no_dashboard, no_desktop=False, report=report)
    socket_path = Path(config['profile']) / 'control/supervisor.sock'
    _action(socket_path, 'all', 'start', confirmed=True)
    snapshot = _wait_connected(socket_path)
    try:
        # `all/start` starts the transport but does not flip its per-component
        # intent. Keep later automatic recovery enabled for this profile.
        _action(socket_path, 'tunnel', 'start')
    except ProviderError as error:
        if str(error) not in SKIP_STOP:
            raise
    return snapshot


def switch_profile(project, name, config_path, *, restart=True, no_dashboard=False, report=print):
    """Select one profile, optionally restarting local services on it."""
    config_path = Path(config_path)
    try:
        config = runtime_paths.load_runtime_config(config_path)
        from .config import validate
        validate(config)
    except ProviderError:
        raise
    except (OSError, ValueError):
        raise ProviderError('configuration_error') from None
    # A portable configuration can relocate the checkout/bundle. Keep the
    # existing profile layout, but anchor it at the configured data root.
    if 'project_root' in config or runtime_paths.frozen():
        project = runtime_paths.data_project_root(config, config_path)
    info = resolve_profile(project, name)
    current = current_link(project)
    if (Path(config.get('remote', {}).get('config_file', '')) != current / 'provider.json' or
            Path(config.get('relay_token_file', '')) != current / 'relay.token' or
            Path(config.get('relay_state_file', '')) != current / 'state/relay-state.json'):
        raise ProviderError('profiles_not_configured')
    report(f'Selecting profile {name}')
    if restart:
        from .control import controller_status
        from .system_api import SYSTEM_VERSION
        if not no_dashboard:
            status = controller_status(Path(config['profile']) / 'control/supervisor.sock', version=SYSTEM_VERSION)
            no_dashboard = (status or {}).get('dashboard_enabled') is False
        report('Profile switching stops local services only; the previous remote host is not stopped.')
        stop_local(config, config_path, report)
    point_current(project, name)
    report(f'Active profile is now {name}')
    if restart:
        report('Starting the local supervisor')
        start_local(project, config_path, config, report, no_dashboard=no_dashboard)
    return info
