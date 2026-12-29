"""Explicit first-run setup, separate from the recovery-only provider contract."""

import contextlib
import copy
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import shutil
import stat
import sys
import tarfile
import tempfile

from config_io import read_config, write_config
from remote_provider import ProviderError, private_json, run_command
from providers.ssh import SSHProvider
from . import runtime_paths
from .history import CAPTURES_NAME, STATS_NAME


NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
REMOTE_BINARIES = ('deltarelay', 'deltarelay-install', 'deltarelay-recover')
REMOTE_BUILD_ENV = {'GOOS': 'linux', 'CGO_ENABLED': '0', 'GOPROXY': 'off',
                    'GOSUMDB': 'off', 'GOTOOLCHAIN': 'local'}


def remote_architecture(machine):
    return {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(machine)


def embedded_remote_binaries(arch):
    """The Linux tools embedded beside a frozen release executable, if present."""
    root = getattr(sys, '_MEIPASS', None)
    if not root:
        return None
    directory = Path(root) / 'release_data/remote'
    binaries = {name: directory / f'{name}-linux-{arch}' for name in REMOTE_BINARIES}
    return binaries if all(path.is_file() for path in binaries.values()) else None


def gateway_upstreams(config):
    """The gateway's catalog path, or the config-relative fallback."""
    gateway = config.get('components', {}).get('gateway', {})
    command = gateway.get('command', []) if isinstance(gateway, dict) else []
    for index, argument in enumerate(command):
        if argument == '--upstreams' and index + 1 < len(command):
            return Path(command[index + 1])
        if isinstance(argument, str) and argument.startswith('--upstreams='):
            return Path(argument.partition('=')[2])
    return Path(config['setup']['config_file']).parent / 'upstreams.json'


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProviderError('unsafe_private_file')


def create_file(path, data, mode=0o600):
    """Publish a complete private file without replacing any existing entry."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            os.chmod(temporary, mode)
            os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def token_file(path):
    if not path.exists() and not path.is_symlink():
        try:
            create_file(path, (secrets.token_hex(32) + '\n').encode())
        except FileExistsError:
            pass
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as file:
        info = os.fstat(file.fileno())
        value = file.read(4097).strip()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or
                not value or len(value) > 4096 or any(c.isspace() for c in value)):
            raise ProviderError('unsafe_private_file')
        return value


def config_name(path):
    """A stable profile name from the config stem, defaulting safely."""
    name = Path(path).stem
    return name if name != 'supervisor' and NAME.fullmatch(name) else 'default'


def upstreams_source(project):
    """Find the bundled upstream catalog without contacting anything."""
    candidates = [Path(project) / 'configs/upstreams.json']
    if runtime_paths.frozen():
        executable = Path(sys.executable).resolve()
        candidates.extend((executable.parent / 'configs/upstreams.json',
                           executable.parent / 'upstreams.json'))
        embedded = getattr(sys, '_MEIPASS', None)
        if embedded:
            candidates.extend((Path(embedded) / 'release_data/configs/upstreams.json',
                               Path(embedded) / 'configs/upstreams.json'))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ProviderError('upstreams_missing')


def create_config(project, path, *, workspace=None):
    """Create only local onboarding files; never contact or discover a remote."""
    path = Path(path).absolute()
    if path.exists() or path.is_symlink():
        return
    workspace_directory = None
    if workspace is not None:
        workspace_directory = Path(workspace)
        if '\0' in str(workspace_directory) or not workspace_directory.is_absolute():
            raise ProviderError('absolute_private_paths_required')
    private_directory(path.parent)
    name = config_name(path)
    if runtime_paths.frozen():
        root = runtime_paths.release_root()
        if root is None:
            raise ProviderError('release_root_unavailable')
        profile = root / 'state' / name
        config_project = root
    else:
        profile = Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'deltarelay'
        profile = profile.absolute()
        config_project = runtime_paths.code_root()
    private_directory(profile)
    if (profile / 'relay-state.json').exists() or (profile / 'relay-state.json').is_symlink():
        raise ProviderError('identity_already_configured')
    local = path.parent / 'local.token'
    token_file(local)
    upstreams = path.parent / 'upstreams.json'
    if not upstreams.exists() and not upstreams.is_symlink():
        create_file(upstreams, upstreams_source(project).read_bytes())
    private_json(upstreams)
    service_file = (Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) /
                    'opencode/service.json').absolute()
    gate_command = [
        '@engine', 'gate', '--listen', '127.0.0.1:18789',
        '--service-file', str(service_file), '--gateway', 'http://127.0.0.1:8788',
        '--local-token-file', str(local),
    ]
    if workspace_directory is not None:
        gate_command.extend(('--workspace-directory', str(workspace_directory)))
    gate_command.extend(('--health-cache', '2s'))
    setup = {'config_file': str(path)}
    if not runtime_paths.frozen():
        setup['project'] = str(config_project)
    config = {
        'version': 1, 'name': name, 'project_root': str(config_project), 'profile': str(profile),
        'relay_url': 'http://127.0.0.1:8787', 'gateway_url': 'http://127.0.0.1:8788',
        'gate_url': 'http://127.0.0.1:18789',
        'relay_token_file': str(path.parent / 'relay.token'), 'local_token_file': str(local),
        'relay_state_file': str(profile / 'relay-state.json'),
        'opencode_service_file': str(service_file),
        'usage_sample_interval': 3600,
        'setup': setup,
        'components': {
            'dashboard': {
                'command': ['@engine', 'dashboard', '--gateway', 'http://127.0.0.1:8788',
                            '--local-token-file', str(local), '--assets', '@assets',
                            '--control-socket', str(profile / 'control/supervisor.sock')],
                'pid_file': str(profile / 'dashboard.pid'), 'port': 8790,
            },
            'gate': {
                'command': gate_command,
                'pid_file': str(profile / 'gate.pid'), 'port': 18789,
            },
            'gateway': {
                'command': ['@engine', 'gateway', '--server', 'http://127.0.0.1:8787',
                            '--token-file', str(path.parent / 'relay.token'), '--local-token-file', str(local),
                            '--opencode-service-file', str(service_file),
                            '--upstreams', str(upstreams), '--state-dir', str(profile),
                            '--stats-file', str(profile / STATS_NAME),
                            '--capture-dir', str(profile / CAPTURES_NAME),
                            '--history-host', 'local'],
                'pid_file': str(profile / 'gateway.pid'), 'port': 8788,
            },
        },
    }
    if workspace_directory is not None:
        config['opencode_directory'] = str(workspace_directory)
    write_config(path, config, exclusive=True)


def validate_request(value):
    fields = {'provider', 'target', 'remote_directory', 'ssh_port', 'remote_port', 'confirmed'}
    if not isinstance(value, dict) or set(value) != fields:
        raise ProviderError('invalid_setup_request')
    if value['confirmed'] is not True:
        raise ProviderError('confirmation_required')
    provider, target, directory = value['provider'], value['target'], value['remote_directory']
    if provider != 'ssh' or not isinstance(target, str) or len(target) > 255:
        raise ProviderError('invalid_setup_request')
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@:\[\]-]*', target):
        raise ProviderError('invalid_setup_request')
    if (not isinstance(directory, str) or not 1 <= len(directory) <= 512 or
            any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in directory) or
            not (directory.startswith('/') or directory.startswith('~/')) or
            '..' in PurePosixPath(directory).parts or directory in ('/', '~/')):
        raise ProviderError('invalid_setup_request')
    if type(value['remote_port']) is not int or not 1024 <= value['remote_port'] <= 65535 or \
            type(value['ssh_port']) is not int or not 1 <= value['ssh_port'] <= 65535:
        raise ProviderError('invalid_setup_request')
    return {key: value[key] for key in fields - {'confirmed'}}


class RemoteSetup:
    def __init__(self, config, directory, journal, cancel):
        self.config, self.directory, self.journal, self.cancel = config, directory, journal, cancel
        self.pending = directory / 'setup-pending.json'
        self.last_error = ''
        # Keep the exact portable document that was loaded. The in-memory
        # config may already have placeholders and relative paths resolved.
        self.original = None
        setup = config.get('setup')
        if isinstance(setup, dict):
            try:
                self.original = read_config(Path(setup['config_file']))
            except (KeyError, OSError, ValueError, TypeError, ProviderError):
                self.original = None

    def status(self, busy=False):
        enabled = 'setup' in self.config and 'remote' not in self.config
        target = None
        last_error = self.last_error
        if enabled and (self.pending.exists() or self.pending.is_symlink()):
            target = private_json(self.pending)['request']
            if not isinstance(target, dict) or target.get('provider') != 'ssh':
                # Keep the original reservation and identity. Retrying under a
                # different transport could target a different deployment.
                enabled, target, last_error = False, None, 'setup_provider_unsupported'
        return {'version': 1, 'available': enabled, 'required': 'remote' not in self.config,
                'busy': enabled and busy, 'last_error': last_error, 'target': target}

    def request(self, value):
        if 'setup' not in self.config or 'remote' in self.config:
            raise ProviderError('setup_not_available')
        request = validate_request(value)
        if self.pending.exists() or self.pending.is_symlink():
            if private_json(self.pending)['request'] != request:
                raise ProviderError('setup_target_locked')
        elif Path(self.config['relay_state_file']).exists() or Path(self.config['relay_state_file']).is_symlink():
            raise ProviderError('identity_already_configured')
        return request

    def install(self, request):
        pending = private_json(self.pending) if self.pending.exists() else {
            'request': request, 'state_id': secrets.token_hex(32), 'auto_port': True,
        }
        if pending['request'] != request:
            raise ProviderError('setup_target_locked')
        expected = pending['state_id']
        auto_port = pending.get('auto_port', False)
        token = token_file(Path(self.config['relay_token_file']))
        # Register a newly generated secret before any subprocess can emit it.
        self.journal.redact.add(token)

        def run(command, **kwargs):
            return run_command(command, cancel=self.cancel, trace=self.journal.sink('setup'), **kwargs)

        provider_config = {'relay_url': self.config['relay_url'], 'remote_port': request['remote_port'],
                           'host': request['target'], 'ssh_options': ['-p', str(request['ssh_port'])]}
        provider = SSHProvider(provider_config, run=run)
        prefix = [*provider.ssh, request['target']]
        self.journal.write('event', 'Checking remote Linux and CPU architecture', component='setup')
        try:
            platform = run([*prefix, 'uname -s -m'], timeout=30).decode('utf-8', 'strict').split()
        except UnicodeError:
            raise ProviderError('unsupported_remote_platform') from None
        if len(platform) != 2 or platform[0] != 'Linux' or not remote_architecture(platform[1]):
            raise ProviderError('unsupported_remote_platform')
        arch = remote_architecture(platform[1])
        with contextlib.ExitStack() as resources:
            if runtime_paths.frozen():
                binaries = embedded_remote_binaries(arch)
                if binaries is None:
                    raise ProviderError('embedded_tools_missing')
            else:
                project_value = self.config['setup'].get('project')
                if not isinstance(project_value, str) or not project_value:
                    raise ProviderError('setup_project_required')
                project = Path(project_value)
                go = shutil.which('go')
                if not go:
                    raise ProviderError('setup_go_required')
                temporary = resources.enter_context(
                    tempfile.TemporaryDirectory(prefix='relay-setup-', dir=self.directory))
                self.journal.write('event', f'Building the Linux {arch} relay and recovery binaries offline', component='setup')
                binaries = {}
                for name in REMOTE_BINARIES:
                    binary = Path(temporary) / name
                    run([go, '-C', str(project), 'build', '-trimpath', '-o', str(binary), f'./cmd/{name}'],
                        timeout=180, env={**REMOTE_BUILD_ENV, 'GOARCH': arch})
                    binaries[name] = binary
            files = (('deltarelay', binaries['deltarelay'].read_bytes(), 0o700),
                     ('deltarelay-recover', binaries['deltarelay-recover'].read_bytes(), 0o700),
                     ('relay.token', (token + '\n').encode(), 0o600),
                     ('upstreams.json', gateway_upstreams(self.config).read_bytes(), 0o600))
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode='w') as tar:
                for name, data, mode in files:
                    entry = tarfile.TarInfo(name)
                    entry.size, entry.mode = len(data), mode
                    tar.addfile(entry, io.BytesIO(data))
            # Lock the destination/identity only once a remote mutation may occur.
            # Authentication, preflight, and build failures can still be corrected
            # in the form without leaving an unusable destination reservation.
            if not self.pending.exists():
                create_file(self.pending, json.dumps(pending).encode())
            remote_installer = f'/tmp/.deltarelay-install-{secrets.token_hex(8)}'
            quoted = shlex.quote(remote_installer)
            try:
                self.journal.write('event', f'Uploading the Linux {arch} setup helper over SSH', component='setup')
                run([*prefix, f'cat > {quoted} && chmod 700 {quoted}'],
                    input=binaries['deltarelay-install'].read_bytes(), timeout=60)
                command = [remote_installer, '--root', request['remote_directory'],
                           '--expected-state-id', expected, '--port', str(request['remote_port'])]
                if auto_port:
                    command.append('--auto-port')
                self.journal.write('event', 'Transferring private deployment over SSH and starting the loopback relay', component='setup')
                result = json.loads(run([*prefix, shlex.join(command)], input=archive.getvalue(), timeout=120))
            except (ValueError, TypeError, UnicodeError):
                raise ProviderError('invalid_setup_response') from None
            finally:
                try:
                    run([*prefix, f'rm -f -- {quoted}'], timeout=30)
                except Exception:
                    pass  # A best-effort cleanup must not obscure the setup error.
        if (not isinstance(result, dict) or result.get('state_id') != expected or
                not isinstance(result.get('root'), str) or not result['root'].startswith('/')):
            raise ProviderError('invalid_setup_response')
        root = result['root']
        port = request['remote_port']
        if auto_port:
            port = result.get('remote_port')
            if type(port) is not int or not 1024 <= port <= 65535:
                raise ProviderError('invalid_setup_response')
            provider_config['remote_port'] = port
            self.journal.write('event', f'Assigned remote relay port: {port}', component='setup')
        arguments = [root + '/deltarelay-recover', '--root', root,
                     '--expected-state-id', expected, '--port', str(port)]
        if auto_port:
            arguments.append('--auto-port')
        provider_config.update(relay_state_file=root + '/cache/mailbox/identity.json',
                               start_command=arguments, restart_command=[*arguments, '--restart'])
        provider_file = self.directory / 'setup-provider.toml'
        if provider_file.exists() or provider_file.is_symlink():
            if read_config(provider_file) != provider_config:
                raise ProviderError('setup_configuration_changed')
        else:
            write_config(provider_file, provider_config)
        pin = Path(self.config['relay_state_file'])
        if pin.exists() or pin.is_symlink():
            if private_json(pin) != expected:
                raise ProviderError('identity_mismatch')
        else:
            create_file(pin, json.dumps(expected).encode())
        portable = {'command': ['@provider-ssh'], 'config_file': str(provider_file)}
        config_file = Path(self.config['setup']['config_file'])
        raw = read_config(config_file)
        if self.original is not None and raw != self.original and raw.get('remote') != portable:
            raise ProviderError('setup_configuration_changed')
        # Update the portable raw document so placeholders and relative paths
        # survive; never persist the resolved runtime copy.
        updated = copy.deepcopy(raw)
        updated['remote'] = portable
        write_config(config_file, updated)
        self.journal.write('event', 'Remote installation verified; credentials, identity pin, and provider configuration saved', component='setup')
        return portable
