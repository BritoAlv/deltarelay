"""Portable configuration paths for source checkouts and release bundles.

A configuration may use placeholders (``@engine``, ``@assets``,
``@provider-ssh``, ``@openchamber``) and paths relative to the configuration
file. Resolution happens at load time so the same file works from a checkout
and from a frozen ``.release`` bundle.

Inside a frozen release ``sys.executable`` is the internal
``bin/deltarelay-python`` bundle. The user-facing command is its sibling
``bin/deltarelay`` launcher, which clears inherited PyInstaller state before
executing the bundle.
"""

import copy
import os
from pathlib import Path
import sys

from config_io import read_config


CONFIG_SUFFIXES = ('supervisor.toml', 'supervisor.json')
COMMAND_KEYS = ('command', 'start_command', 'restart_command', 'stop_command', 'status_command')
PATH_FLAGS = frozenset((
    '--local-token-file', '--token-file', '--upstreams', '--state-dir', '--stats-file',
    '--capture-dir', '--control-socket', '--service-file', '--opencode-service-file',
    '--workspace-directory', '--assets', '--data', '--pid-file',
))
CONFIG_PATH_FIELDS = (
    'profile', 'relay_token_file', 'local_token_file', 'relay_state_file',
    'opencode_service_file', 'opencode_directory', 'project_root',
)


def frozen():
    """Whether this interpreter is a packaged release executable."""
    return bool(getattr(sys, 'frozen', False))


def _executable():
    path = Path(sys.executable)
    return path if path.is_absolute() else (Path.cwd() / path).resolve()


def _absolute_executable():
    """The invocation path with symlinks intact."""
    path = Path(sys.executable)
    if not path.is_absolute():
        path = Path.cwd() / path
    return Path(os.path.abspath(path))


def _bundle_root(bundle):
    """Map a flat/current/versions bundle directory to its release root."""
    if bundle.name == 'current':
        return bundle.parent
    if bundle.parent.name == 'versions':
        return bundle.parent.parent
    return bundle


def _explicit_layout_root(executable):
    """Return a root only when the path shows a current/versions level."""
    if executable.parent.name != 'bin':
        return None
    bundle = executable.parent.parent
    if bundle.name == 'current' or bundle.parent.name == 'versions':
        return _bundle_root(bundle)
    return None


def _layout_root(executable):
    """Derive a root from the executable path when no engine marker exists."""
    if executable.parent.name == 'bin':
        return _bundle_root(executable.parent.parent)
    return executable.parent


def _engine_root(executable):
    """Find the nearest directory that ships ``bin/deltarelay-engine``."""
    for parent in executable.parents:
        if (parent / 'bin/deltarelay-engine').is_file():
            return _bundle_root(parent)
    return None


def release_root():
    """Locate the bundle root, or ``None`` for a source checkout."""
    override = os.environ.get('DELTARELAY_RELEASE_ROOT')
    if override:
        return Path(override).expanduser().resolve()
    absolute = _absolute_executable()
    try:
        resolved = absolute.resolve()
    except (OSError, RuntimeError):
        resolved = absolute
    # Configuration remains the strongest evidence once first-run setup ran.
    for executable in (absolute, resolved):
        for parent in executable.parents:
            if any((parent / 'config/deltarelay' / name).is_file() for name in CONFIG_SUFFIXES):
                return parent
    if not frozen():
        return None
    for executable in (absolute, resolved):
        root = _engine_root(executable)
        if root is not None:
            return root
    # First run without an engine marker: current/versions layouts still carry
    # enough structure to locate the release, even on the unresolved invocation
    # path. A flat symlink from PATH falls through to the resolved bundle.
    for executable in (absolute, resolved):
        root = _explicit_layout_root(executable)
        if root is not None:
            return root
    return _layout_root(resolved)


def code_root():
    """The checkout root, or the bundle root in a frozen release."""
    return release_root() if frozen() else Path(__file__).resolve().parents[2]


def engine_path():
    """The DeltaRelay engine binary for this source checkout or bundle."""
    if frozen():
        return _executable().resolve().parent / 'deltarelay-engine'
    return code_root() / 'bin' / 'deltarelay'


def resolve_path(value, base):
    """Expand ``~`` and anchor a relative path at ``base``; empty paths fail."""
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError('path_required')
    text = str(value)
    if not text:
        raise ValueError('path_required')
    path = Path(text).expanduser()
    return path if path.is_absolute() else Path(base) / path


def data_project_root(config, config_file):
    """Where private runtime data (profiles, history, builds) lives."""
    if config.get('project_root'):
        return resolve_path(config['project_root'], Path(config_file).resolve().parent)
    if frozen():
        return release_root().parent
    return code_root()


def expand_command(command):
    """Expand runtime placeholders in one command argument list."""
    return _expand_placeholders(command)


def _expand_placeholders(command):
    result = []
    for item in command:
        if not isinstance(item, str):
            result.append(item)
        elif item == '@engine':
            result.append(str(engine_path()))
        elif item == '@assets':
            result.append('' if frozen() else str(code_root() / 'web/dist'))
        elif item == '@provider-ssh':
            result.extend([sys.executable, '-B', str(code_root() / 'deploy/providers/ssh.py')]
                          if not frozen() else [sys.executable, '--internal-provider-ssh'])
        elif item == '@openchamber':
            result.extend([str(code_root() / 'deploy/openchamber/start-openchamber.sh')]
                          if not frozen() else [sys.executable, '--internal-openchamber'])
        else:
            result.append(item)
    return result


def _resolve_command_paths(command, base):
    result = []
    index = 0
    while index < len(command):
        item = command[index]
        if not isinstance(item, str):
            result.append(item)
            index += 1
            continue
        if item in PATH_FLAGS:
            result.append(item)
            if index + 1 < len(command):
                value = command[index + 1]
                result.append(str(resolve_path(value, base)) if isinstance(value, str) and value else value)
                index += 2
            else:
                index += 1
            continue
        flag, separator, value = item.partition('=')
        if separator and flag in PATH_FLAGS:
            result.append(f'{flag}={resolve_path(value, base)}' if value else item)
        else:
            result.append(item)
        index += 1
    return result


def _resolve_field(mapping, key, base):
    value = mapping.get(key)
    if isinstance(value, str):
        mapping[key] = str(resolve_path(value, base))


def resolve_config(config, config_file):
    """Return a deep copy with portable paths made absolute for this host."""
    result = copy.deepcopy(config)
    base = Path(config_file).resolve().parent
    for key in CONFIG_PATH_FIELDS:
        _resolve_field(result, key, base)
    setup = result.get('setup')
    if isinstance(setup, dict):
        for key in ('project', 'config_file'):
            _resolve_field(setup, key, base)
    remote = result.get('remote')
    if isinstance(remote, dict):
        _resolve_field(remote, 'config_file', base)
        if isinstance(remote.get('command'), list):
            remote['command'] = _expand_placeholders(remote['command'])
    components = result.get('components')
    if isinstance(components, dict):
        for spec in components.values():
            if not isinstance(spec, dict):
                continue
            _resolve_field(spec, 'pid_file', base)
            for key in COMMAND_KEYS:
                command = spec.get(key)
                if isinstance(command, list):
                    spec[key] = _resolve_command_paths(_expand_placeholders(command), base)
    vscode = result.get('vscode')
    if isinstance(vscode, dict) and isinstance(vscode.get('open_command'), list):
        vscode['open_command'] = _resolve_command_paths(_expand_placeholders(vscode['open_command']), base)
    return result


def load_runtime_config(config_file):
    """Read a private configuration and resolve it for this installation."""
    return resolve_config(read_config(config_file), config_file)
