"""Install a stable ``deltarelay`` command without a package index.

The installed file is a tiny POSIX shell launcher, not a copy of the checkout.
It pins the checkout and Python interpreter used for installation, so service
management and configuration stay exactly where the repository put them.
"""

import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from remote_provider import ProviderError


MARKER = '# Managed by DeltaRelay install-cli; reinstall with: deltarelay install-cli'
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z')
MESSAGES = {
    'cli_source_missing': 'The checkout does not contain an executable ./deltarelay launcher.',
    'cli_name_invalid': 'The command name must be one filename using letters, digits, dots, dashes, or underscores.',
    'cli_bin_dir_invalid': 'The install location exists but is not a directory.',
    'cli_python_invalid': 'The selected Python interpreter is not an executable file.',
    'cli_path_invalid': 'The checkout or interpreter path contains characters that cannot be written safely.',
    'cli_target_not_managed': 'That file is not a DeltaRelay-managed launcher; it was not removed.',
}


def default_bin_dir():
    return Path(os.environ.get('XDG_BIN_HOME') or Path.home() / '.local/bin')


def current_python():
    """Prefer the real interpreter, not a disposable project virtualenv."""
    base = getattr(sys, '_base_executable', '')
    if base and Path(base).is_file() and os.access(base, os.X_OK):
        return Path(base)
    if sys.executable:
        return Path(sys.executable)
    raise ProviderError('cli_python_invalid')


def resolve_python(value):
    if value is None:
        path = current_python()
    else:
        path = Path(value).expanduser()
        if not path.is_absolute():
            found = shutil.which(str(value))
            if found is not None:
                path = Path(found)
        path = path.resolve()
    if not path.is_file() or not os.access(path, os.X_OK) or not safe_path(path):
        raise ProviderError('cli_python_invalid')
    try:
        result = subprocess.run([str(path), '-c',
                                 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")'],
                                capture_output=True, text=True, timeout=5)
        version = tuple(int(part) for part in result.stdout.strip().split('.', 1))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ProviderError('cli_python_invalid') from None
    if result.returncode != 0 or version < (3, 10):
        raise ProviderError('cli_python_invalid')
    return path


def target_path(bin_dir=None, name='deltarelay'):
    directory = Path(bin_dir).expanduser() if bin_dir is not None else default_bin_dir()
    return directory.resolve() / name


def safe_path(path):
    value = str(path)
    return bool(value) and '\0' not in value and '\n' not in value and '\r' not in value


def wrapper(project, python):
    launcher = project / 'deltarelay'
    return (
        '#!/bin/sh\n'
        f'{MARKER}\n'
        f'# Checkout: {project}\n'
        f'exec {shlex.quote(str(python))} -B {shlex.quote(str(launcher))} "$@"\n'
    )


def managed(path):
    """Read only enough of an existing file to prove this installer owns it."""
    try:
        with path.open('rb') as file:
            return MARKER.encode() in file.read(8192)
    except OSError:
        return False


def install(project, *, bin_dir=None, name='deltarelay', python=None, force=False):
    project = Path(project).resolve(strict=True)
    launcher = project / 'deltarelay'
    if not launcher.is_file() or not os.access(launcher, os.X_OK) or not safe_path(launcher):
        raise ProviderError('cli_source_missing')
    if not NAME.fullmatch(name):
        raise ProviderError('cli_name_invalid')
    if not safe_path(project) or not safe_path(launcher):
        raise ProviderError('cli_path_invalid')
    directory = target_path(bin_dir, name).parent
    if directory.exists() and not directory.is_dir():
        raise ProviderError('cli_bin_dir_invalid')
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    target = directory / name
    if target.is_symlink():
        # Never follow a link while deciding whether a file belongs to us.
        if not force:
            raise ProviderError('cli_target_exists')
    elif target.exists():
        if not target.is_file() or not managed(target) and not force:
            raise ProviderError('cli_target_exists')
    python = resolve_python(python)
    contents = wrapper(project, python)
    fd, temporary = tempfile.mkstemp(prefix=f'.{name}.', dir=directory)
    temporary = Path(temporary)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as file:
            file.write(contents)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, 0o755)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def uninstall(*, bin_dir=None, name='deltarelay'):
    if not NAME.fullmatch(name):
        raise ProviderError('cli_name_invalid')
    target = target_path(bin_dir, name)
    if not target.exists() and not target.is_symlink():
        return None
    if target.is_symlink() or not target.is_file() or not managed(target):
        raise ProviderError('cli_target_not_managed')
    target.unlink()
    return target


def run(project, args, console, errors):
    try:
        if args.uninstall:
            target = uninstall(bin_dir=args.bin_dir, name=args.name)
        else:
            target = install(project, bin_dir=args.bin_dir, name=args.name, python=args.python, force=args.force)
    except ProviderError as error:
        code = str(error)
        destination = target_path(args.bin_dir, args.name)
        if code == 'cli_target_exists':
            errors.write(f'Refusing to replace {destination}: it is not managed by DeltaRelay. '
                         'Use --force, --name, or --bin-dir.', '1;31')
        elif code == 'cli_target_not_managed':
            errors.write(f'{destination} is not a DeltaRelay-managed launcher; it was not removed.', '1;31')
        else:
            errors.write(MESSAGES.get(code, 'The CLI command could not be changed. Check the paths and permissions.'), '1;31')
        return 1
    except OSError:
        errors.write('The CLI command could not be written. Check the install directory permissions.', '1;31')
        return 1
    if target is None:
        console.write('No managed DeltaRelay launcher was found; nothing was removed.', '33')
        return 0
    if args.uninstall:
        console.write(f'Removed {target}', '1;32')
        return 0
    console.write(f'Installed {target}', '1;32')
    found = shutil.which(target.name)
    if found is None:
        console.write(f'Add {target.parent} to PATH, for example:', '33')
        console.write(f'  export PATH="{target.parent}:$PATH"', '33')
    elif Path(found).resolve() != target.resolve():
        console.write(f'{target.name} currently resolves to {found}; put {target.parent} earlier in PATH.', '33')
    console.write('Both forms use this checkout and the same private configuration:', '2')
    console.write(f'  {target.name} start --no-dashboard')
    console.write(f'  uv run {project / "deltarelay"} start --no-dashboard', '2')
    return 0
