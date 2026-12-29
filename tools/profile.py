#!/usr/bin/env python3
"""Create isolated release-test profiles and seed portable production configs.

The release workflow keeps its data out of the production checkout:

* ``test`` writes a fully isolated supervisor profile (config, state, tokens,
  logs, ports, and project root) for the installed release.
* ``seed-production`` converts the live JSON configuration and its SSH
  provider document into portable TOML files. It never writes to the source
  files and never starts or stops a service.

Both commands import the regular deployment modules from ``deploy/`` so the
generated files use the same private-file and validation rules as the runtime.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import posixpath
import secrets
import shlex
import sys
import tempfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_ROOT = REPO_ROOT / 'deploy'
if str(DEPLOY_ROOT) not in sys.path:
    sys.path.insert(0, str(DEPLOY_ROOT))

from config_io import read_config, write_config  # noqa: E402
from remote_provider import ProviderError  # noqa: E402
from supervision import config as supervision_config  # noqa: E402
from supervision import runtime_paths  # noqa: E402


TEST_NAME = 'release-test'
TEST_REMOTE_HOST = 'deltarelay-vps'
TEST_REMOTE_DIRECTORY = '/root/.local/share/deltarelay/release-test'
TEST_REMOTE_PORT = 18787
TEST_RELAY_PORT = 19787
TEST_GATEWAY_PORT = 19788
TEST_DASHBOARD_PORT = 19790
TEST_GATE_PORT = 19799
PRODUCTION_NAME = 'production'


class ProfileToolError(RuntimeError):
    """An operator-facing failure; the message is safe to print."""


def _absolute(value):
    return Path(os.path.abspath(os.path.expanduser(str(value))))


def _ensure_private_directories(path):
    """Create missing directories with mode 0700, leaving existing ones alone."""
    path = Path(path)
    missing = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    if current.is_symlink() or not current.is_dir():
        raise ProfileToolError(f'not a directory: {current}')
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        os.chmod(directory, 0o700)
    return path


def _require_leaf_directory(path):
    path = Path(path)
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise ProfileToolError(f'not a directory: {path}')
    if not path.exists():
        _ensure_private_directories(path)
    return path


def _discard_existing(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        raise ProfileToolError(f'refusing to replace a directory: {path}')


def _atomic_private_file(path, data):
    path = Path(path)
    _ensure_private_directories(path.parent)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, 'wb') as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _read_upstreams(source):
    try:
        data = json.loads(Path(source).read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError) as error:
        raise ProfileToolError(f'cannot read upstream catalog {source}: {error}') from None
    if not isinstance(data, list):
        raise ProfileToolError(f'upstream catalog must be a JSON array: {source}')
    return data


def _validate_supervisor(config, config_file):
    """Validate a placeholder-carrying config without requiring the engine."""
    try:
        resolved = runtime_paths.resolve_config(config, config_file)
        supervision_config.validate(resolved)
    except Exception as error:
        raise ProfileToolError(f'generated configuration is invalid: {error}') from None


def _render(command):
    return ' '.join(shlex.quote(str(part)) for part in command)


def create_test_profile(*, root=None, workspace=None, opencode_service_file=None,
                        release_root=None, force=False, repo_root=REPO_ROOT, report=print):
    """Create the isolated release-test supervisor profile.

    Existing config, token, and upstream files are only replaced with
    ``force=True``; state from an earlier run is deliberately left untouched.
    """
    repo_root = _absolute(repo_root)
    root = _absolute(root or repo_root / '.runtime/profiles/release-test')
    workspace = _absolute(workspace) if workspace else None
    release_root = _absolute(release_root or repo_root / '.release')
    service_file = _absolute(opencode_service_file) if opencode_service_file else None

    config_file = root / 'config/supervisor.toml'
    state = root / 'state'
    local_token = root / 'config/local.token'
    relay_token = root / 'config/relay.token'
    upstreams = root / 'config/upstreams.json'
    source_upstreams = repo_root / 'configs/upstreams.json'
    managed = (config_file, local_token, relay_token, upstreams)

    existing = [str(path) for path in managed if path.exists() or path.is_symlink()]
    if existing and not force:
        raise ProfileToolError(
            'refusing to overwrite existing profile files (use --force): ' + ', '.join(existing))

    if not source_upstreams.is_file():
        raise ProfileToolError(f'upstream catalog not found: {source_upstreams}')
    catalog = _read_upstreams(source_upstreams)

    relay_url = f'http://127.0.0.1:{TEST_RELAY_PORT}'
    gateway_url = f'http://127.0.0.1:{TEST_GATEWAY_PORT}'
    gate_url = f'http://127.0.0.1:{TEST_GATE_PORT}'

    dashboard = [
        '@engine', 'dashboard', '--listen', f'127.0.0.1:{TEST_DASHBOARD_PORT}',
        '--gateway', gateway_url, '--local-token-file', str(local_token),
        '--assets', '@assets', '--control-socket', str(state / 'control/supervisor.sock'),
    ]
    gateway = [
        '@engine', 'gateway', '--listen', f'127.0.0.1:{TEST_GATEWAY_PORT}',
        '--server', relay_url, '--token-file', str(relay_token),
        '--local-token-file', str(local_token),
    ]
    if service_file is not None:
        dashboard.extend(('--opencode-service-file', str(service_file)))
        gateway.extend(('--opencode-service-file', str(service_file)))
    gateway.extend((
        '--upstreams', str(upstreams), '--state-dir', str(state),
        '--stats-file', str(state / 'dashboard-stats.json'),
        '--capture-dir', str(state / 'captures'), '--history-host', TEST_NAME,
    ))

    components = {
        'dashboard': {
            'command': dashboard,
            'pid_file': str(state / 'dashboard.pid'),
            'port': TEST_DASHBOARD_PORT,
        },
        'gateway': {
            'command': gateway,
            'pid_file': str(state / 'gateway.pid'),
            'port': TEST_GATEWAY_PORT,
        },
    }
    if service_file is not None:
        gate_command = [
            '@engine', 'gate', '--listen', f'127.0.0.1:{TEST_GATE_PORT}',
            '--service-file', str(service_file), '--gateway', gateway_url,
            '--local-token-file', str(local_token),
        ]
        if workspace is not None:
            gate_command.extend(('--workspace-directory', str(workspace)))
        gate_command.extend(('--health-cache', '2s'))
        components['gate'] = {
            'command': gate_command,
            'pid_file': str(state / 'gate.pid'),
            'port': TEST_GATE_PORT,
        }

    config = {
        'version': 1,
        'name': TEST_NAME,
        'project_root': str(root),
        'profile': str(state),
        'relay_url': relay_url,
        'gateway_url': gateway_url,
        'gate_url': gate_url,
        'gate_default': False,
        'relay_token_file': str(relay_token),
        'local_token_file': str(local_token),
        'relay_state_file': str(state / 'relay-state.json'),
        'usage_sample_interval': 0,
        'setup': {'config_file': str(config_file)},
        'components': components,
    }
    if workspace is not None:
        config['opencode_directory'] = str(workspace)
    if service_file is not None:
        config['opencode_service_file'] = str(service_file)

    _validate_supervisor(config, config_file)

    for path in managed:
        if force:
            _discard_existing(path)
    _require_leaf_directory(root)
    _require_leaf_directory(root / 'config')
    _require_leaf_directory(state)

    local_secret = secrets.token_hex(32)
    relay_secret = secrets.token_hex(32)
    if local_secret == relay_secret:  # pragma: no cover - astronomically unlikely
        raise ProfileToolError('token generation collision')
    _atomic_private_file(local_token, (local_secret + '\n').encode())
    _atomic_private_file(relay_token, (relay_secret + '\n').encode())
    write_config(upstreams, catalog)
    write_config(config_file, config)

    release_binary = release_root / 'current/bin/deltarelay'
    start_command = [
        str(release_binary), 'start', '--config', str(config_file), '--no-frontend',
    ]
    setup_command = [
        str(release_binary), 'setup', TEST_REMOTE_HOST, TEST_REMOTE_DIRECTORY,
        '--ssh-port', '22', '--remote-port', str(TEST_REMOTE_PORT), '--wait',
        '--config', str(config_file),
    ]
    summary = {
        'root': str(root),
        'config': str(config_file),
        'profile': str(state),
        'local_token': str(local_token),
        'relay_token': str(relay_token),
        'upstreams': str(upstreams),
        'workspace': str(workspace) if workspace is not None else None,
        'opencode_service_file': str(service_file) if service_file else None,
        'release_root': str(release_root),
        'release_binary': str(release_binary),
        'start_command': start_command,
        'setup_command': setup_command,
        'remote_host': TEST_REMOTE_HOST,
        'remote_directory': TEST_REMOTE_DIRECTORY,
        'remote_port': TEST_REMOTE_PORT,
    }

    report('Release test profile ready.')
    report(f'  config:     {config_file}')
    report(f'  profile:    {state}')
    if workspace is not None:
        report(f'  workspace:  {workspace}')
    report(f'  ports:      relay {TEST_RELAY_PORT}, gateway {TEST_GATEWAY_PORT}, '
           f'dashboard {TEST_DASHBOARD_PORT}, gate {TEST_GATE_PORT}')
    report(f'  remote:     {TEST_REMOTE_HOST}:{TEST_REMOTE_DIRECTORY} '
           f'(relay port {TEST_REMOTE_PORT})')
    if service_file is not None:
        report(f'  service:    {service_file} (read-only)')
    report('Next commands:')
    report(f'  {_render(start_command)}')
    report(f'  {_render(setup_command)}')
    return summary


def _replace_flag_value(command, flag, value):
    result = list(command)
    index = 0
    while index < len(result):
        item = result[index]
        if item == flag:
            if index + 1 < len(result):
                result[index + 1] = value
            else:
                result.append(value)
            return result
        if item.startswith(flag + '='):
            result[index] = f'{flag}={value}'
            return result
        index += 1
    return result


def _command_basename(command):
    return posixpath.basename(command[0]) if command else ''


def _recover_arguments(command):
    """Parse the recovery flags used by the historical Python helper."""
    values, flags, index = {}, set(), 1
    while index < len(command):
        item = command[index]
        if item == '--auto-port':
            flags.add(item)
            index += 1
        elif item in ('--root', '--expected-state-id', '--port'):
            if index + 1 >= len(command):
                raise ProfileToolError(f'{item} is missing its value in the recovery command')
            values[item] = command[index + 1]
            index += 2
        else:
            index += 1
    missing = [name for name in ('--root', '--expected-state-id', '--port') if not values.get(name)]
    if missing:
        raise ProfileToolError(
            'cannot derive the remote recovery command; missing ' + ', '.join(missing))
    return values, flags


def _convert_provider(provider):
    """Return a provider document that uses the Go recovery helper."""
    converted = copy.deepcopy(provider)
    start = provider.get('start_command')
    if not isinstance(start, list) or not start or any(not isinstance(item, str) for item in start):
        raise ProfileToolError('provider configuration has no usable start_command')
    if _command_basename(start) == 'deltarelay-recover':
        return converted, posixpath.dirname(start[0])
    if not any(posixpath.basename(item) == 'recover_relay.py' for item in start):
        raise ProfileToolError(
            'provider start_command is neither recover_relay.py nor deltarelay-recover')

    values, flags = _recover_arguments(start)
    root = values['--root']
    if not root.startswith('/'):
        raise ProfileToolError(f'remote recovery root must be absolute: {root}')
    root = posixpath.normpath(root)
    if root == '/':
        raise ProfileToolError('remote recovery root must not be /')
    helper = posixpath.join(root, 'deltarelay-recover')
    arguments = [
        helper, '--root', root,
        '--expected-state-id', values['--expected-state-id'],
        '--port', str(values['--port']),
    ]
    if '--auto-port' in flags:
        arguments.append('--auto-port')
    converted['start_command'] = arguments
    converted['restart_command'] = [*arguments, '--restart']
    return converted, root


def _same_file(first, second):
    first, second = Path(first), Path(second)
    try:
        return os.path.samefile(first, second)
    except OSError:
        return _absolute(first) == _absolute(second)


def seed_production(*, source=None, out, provider_out, project_root=None,
                    force=False, repo_root=REPO_ROOT, report=print):
    """Write portable TOML copies of the production supervisor and provider."""
    repo_root = _absolute(repo_root)
    project_root = _absolute(project_root or repo_root)
    source = _absolute(source or Path.home() / '.config/deltarelay/supervisor.json')
    out = _absolute(out)
    provider_out = _absolute(provider_out)

    try:
        raw = read_config(source)
    except (OSError, ValueError, TypeError, ProviderError) as error:
        raise ProfileToolError(f'cannot read supervisor configuration {source}: {error}') from None
    if not isinstance(raw, dict) or not isinstance(raw.get('remote'), dict):
        raise ProfileToolError('source configuration has no remote provider block')
    provider_value = raw['remote'].get('config_file')
    if not isinstance(provider_value, str) or not provider_value:
        raise ProfileToolError('source configuration has no remote config_file')
    provider_source = Path(provider_value).expanduser()
    if not provider_source.is_absolute():
        provider_source = source.parent / provider_source
    provider_source = _absolute(provider_source)
    try:
        provider_raw = read_config(provider_source)
    except (OSError, ValueError, TypeError, ProviderError) as error:
        raise ProfileToolError(
            f'cannot read provider configuration {provider_source}: {error}') from None
    if not isinstance(provider_raw, dict):
        raise ProfileToolError('source provider configuration is not a table')

    if _same_file(out, source) or _same_file(provider_out, provider_source):
        raise ProfileToolError('refusing to overwrite the source configuration')
    if _same_file(out, provider_source) or _same_file(provider_out, source) or _same_file(out, provider_out):
        raise ProfileToolError('outputs must not overwrite an input or each other')
    for path, label in ((out, '--out'), (provider_out, '--provider-out')):
        if path.suffix.lower() != '.toml':
            raise ProfileToolError(f'{label} must name a .toml file: {path}')

    existing = [str(path) for path in (out, provider_out) if path.exists() or path.is_symlink()]
    if existing and not force:
        raise ProfileToolError(
            'refusing to overwrite existing outputs (use --force): ' + ', '.join(existing))

    supervisor = copy.deepcopy(raw)
    supervisor['name'] = PRODUCTION_NAME
    supervisor['project_root'] = str(project_root)
    remote = supervisor['remote']
    remote['command'] = ['@provider-ssh']
    remote['config_file'] = str(provider_out)
    supervisor['setup'] = {'config_file': str(out)}

    components = supervisor.get('components')
    if not isinstance(components, dict):
        raise ProfileToolError('source configuration has no components table')
    for name in ('dashboard', 'gate', 'gateway'):
        component = components.get(name)
        if not isinstance(component, dict):
            continue
        command = component.get('command')
        if not isinstance(command, list) or not command:
            continue
        command = list(command)
        command[0] = '@engine'
        if name == 'dashboard':
            command = _replace_flag_value(command, '--assets', '@assets')
        component['command'] = command
    openchamber = components.get('openchamber')
    if isinstance(openchamber, dict):
        environment = openchamber.get('env')
        if not isinstance(environment, dict):
            raise ProfileToolError('openchamber component has no env table')
        config_dir = environment.get('DELTARELAY_OPENCODE_CONFIG_DIR')
        if not isinstance(config_dir, str) or not posixpath.isabs(config_dir):
            raise ProfileToolError(
                'openchamber env requires an absolute DELTARELAY_OPENCODE_CONFIG_DIR')
        openchamber['command'] = ['@openchamber']

    provider, remote_root = _convert_provider(provider_raw)
    helper = posixpath.join(remote_root, 'deltarelay-recover')

    _validate_supervisor(supervisor, out)

    for path in (out, provider_out):
        if force:
            _discard_existing(path)
    _ensure_private_directories(out.parent)
    _ensure_private_directories(provider_out.parent)
    write_config(provider_out, provider)
    write_config(out, supervisor)

    summary = {
        'source': str(source),
        'provider_source': str(provider_source),
        'config': str(out),
        'provider': str(provider_out),
        'project_root': str(project_root),
        'components': sorted(components),
        'remote_root': remote_root,
        'recover_helper': helper,
    }

    report('Production configuration seeded (services untouched).')
    report(f'  supervisor: {out}')
    report(f'  provider:   {provider_out}')
    report(f'  project:    {project_root}')
    report(f'  components: {", ".join(sorted(components))}')
    report(f'  remote:     @provider-ssh -> {provider_out}')
    report(f'  recovery:   {helper}')
    report('  readiness:  ok (placeholders resolved; engine not required)')
    report('Warning: production services were not restarted. '
           'Only portable configuration files were written.')
    report(f'Warning: the Go recovery helper must be installed at {helper} '
           'on the remote host at cutover.')
    return summary


def _parser():
    parser = argparse.ArgumentParser(
        prog='profile.py', description='Create release-test profiles and portable production configs.')
    commands = parser.add_subparsers(dest='command', required=True)

    test = commands.add_parser(
        'test', help='create the isolated release-test supervisor profile',
        description='Write an isolated config, state directory, tokens, and upstream catalog.')
    test.add_argument('--root', type=Path,
                      help='profile root (default: <repo>/.runtime/profiles/release-test)')
    test.add_argument('--workspace', type=Path,
                      help='explicit OpenCode workspace for plugin checks')
    test.add_argument('--opencode-service-file', type=Path,
                      help='existing OpenCode service registration used read-only by gate/dashboard')
    test.add_argument('--release-root', type=Path,
                      help='release bundle root for the printed commands (default: <repo>/.release)')
    test.add_argument('--force', action='store_true',
                      help='replace an existing config, tokens, and upstream catalog')

    seed = commands.add_parser(
        'seed-production', help='convert the production config and provider to portable TOML',
        description='Write portable TOML copies without touching the live files or services.')
    seed.add_argument('--source', type=Path,
                      default=Path.home() / '.config/deltarelay/supervisor.json',
                      help='current supervisor JSON/TOML config')
    seed.add_argument('--out', type=Path, required=True, help='destination supervisor .toml')
    seed.add_argument('--provider-out', type=Path, required=True, help='destination provider .toml')
    seed.add_argument('--project-root', type=Path,
                      help='project root stored in the seeded config (default: repository root)')
    seed.add_argument('--force', action='store_true', help='replace existing output files')
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        if args.command == 'test':
            create_test_profile(root=args.root, workspace=args.workspace,
                                opencode_service_file=args.opencode_service_file,
                                release_root=args.release_root, force=args.force)
        else:
            seed_production(source=args.source, out=args.out, provider_out=args.provider_out,
                            project_root=args.project_root, force=args.force)
    except ProfileToolError as error:
        print(f'error: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
