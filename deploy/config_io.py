"""Private user configuration files in TOML (preferred) or legacy JSON.

Internal state stays JSON and keeps using ``remote_provider.private_json`` and
``supervision.state.save_json``. Only user-facing supervisor and provider
configuration files go through this module, selected by file suffix.
"""

import json
import os
from pathlib import Path
import re
import stat
import tempfile
import tomllib

from remote_provider import ProviderError, strict_json


DEFAULT_LIMIT = 262144
_BARE_KEY = re.compile(r'[A-Za-z0-9_-]+')
_ESCAPES = {
    '\\': '\\\\',
    '"': '\\"',
    '\b': '\\b',
    '\t': '\\t',
    '\n': '\\n',
    '\f': '\\f',
    '\r': '\\r',
}


def _private_bytes(path, limit=DEFAULT_LIMIT):
    """Read one regular, private, owner-owned file without following symlinks."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as file:
        info = os.fstat(file.fileno())
        oversized = limit is not None and info.st_size > limit
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or oversized:
            raise ProviderError('unsafe_private_file')
        data = file.read() if limit is None else file.read(limit + 1)
        if limit is not None and len(data) > limit:
            raise ProviderError('unsafe_private_file')
        return data


def read_config(path, limit=DEFAULT_LIMIT):
    """Read a private ``.toml`` configuration, or strict JSON for other suffixes."""
    path = Path(path)
    if path.suffix.lower() != '.toml':
        return strict_json(_private_bytes(path, limit))
    data = _private_bytes(path, limit)
    return tomllib.loads(data.decode('utf-8'))


def _toml_string(value):
    output = ['"']
    for character in value:
        escaped = _ESCAPES.get(character)
        if escaped is not None:
            output.append(escaped)
        elif ord(character) < 0x20 or ord(character) == 0x7f or 0xd800 <= ord(character) <= 0xdfff:
            output.append(f'\\u{ord(character):04X}')
        else:
            output.append(character)
    output.append('"')
    return ''.join(output)


def _toml_key(value):
    if not isinstance(value, str):
        raise TypeError('TOML keys must be strings')
    return value if _BARE_KEY.fullmatch(value) and value else _toml_string(value)


def _toml_scalar(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    raise TypeError(f'unsupported TOML value: {type(value).__name__}')


def _toml_value(value):
    if isinstance(value, list):
        return '[' + ', '.join(_toml_scalar(item) for item in value) + ']'
    return _toml_scalar(value)


def _emit_table(mapping, prefix, output):
    scalars, sections = [], []
    for key, value in mapping.items():
        (sections if isinstance(value, dict) else scalars).append((key, value))
    for key, value in sorted(scalars, key=lambda item: item[0]):
        output.append(f'{_toml_key(key)} = {_toml_value(value)}')
    for key, value in sorted(sections, key=lambda item: item[0]):
        if output:
            output.append('')
        output.append('[' + '.'.join(_toml_key(part) for part in (*prefix, key)) + ']')
        _emit_table(value, (*prefix, key), output)


def dumps_toml(data):
    """Serialize supervisor/provider configuration shapes without a dependency."""
    if not isinstance(data, dict):
        raise TypeError('TOML configuration must be a table')
    output = []
    _emit_table(data, (), output)
    return '\n'.join(output) + ('\n' if output else '')


def write_config(path, data, mode=0o600, *, exclusive=False):
    """Atomically publish a private configuration file, choosing TOML by suffix."""
    path = Path(path)
    if path.exists() or path.is_symlink():
        if exclusive:
            raise FileExistsError(path)
        read_config(path)
    text = dumps_toml(data) if path.suffix.lower() == '.toml' else json.dumps(data) + '\n'
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            os.fchmod(file.fileno(), mode)
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
            if exclusive:
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


load_config = read_config
save_config = write_config
