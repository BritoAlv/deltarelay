#!/usr/bin/env python3
"""Register the materialized OpenChamber bridge plugin in OpenCode config."""

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
from urllib.parse import urlparse
from urllib.request import url2pathname


CONFIG_FILENAMES = ('opencode.json', 'opencode.jsonc')
PLUGIN_SECTION_V1 = 'plugin'
PLUGIN_SECTION_V2 = 'plugins'
BRIDGE_PLUGIN_SUBPATH = Path('data/plugins/openchamber')
COMPAT_PLUGIN_SUBPATH = Path('compat/openchamber-cards')
BRIDGE_FILE_SUBPATH = Path('data/runtime-bridge.json')
PLUGIN_REQUIRED_FILES = ('package.json', 'index.js')
COMPAT_PACKAGE_JSON = (
    '{"name":"deltarelay-openchamber-cards","version":"0.0.0","private":true,'
    '"type":"module","exports":{".":"./index.js"}}\n'
)
COMPAT_INDEX_JS = (
    'globalThis[Symbol.for("openchamber.codemode.cards")] = true\n'
    '\n'
    'export default {\n'
    '  id: "deltarelay-openchamber-cards",\n'
    '  setup: () => {},\n'
    '}\n'
)
DEFAULT_TIMEOUT_SECONDS = 60.0
POLL_INTERVAL_SECONDS = 0.2
NUMBER_PATTERN = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')


class BridgeRegistrationError(RuntimeError):
    pass


class ConfigurationError(BridgeRegistrationError):
    pass


class ConfigurationFormatError(BridgeRegistrationError):
    pass


class ConfigurationWriteError(BridgeRegistrationError):
    pass


class MaterializationTimeout(BridgeRegistrationError):
    pass


class JsoncNode:
    __slots__ = ('kind', 'start', 'end', 'value', 'items', 'members')

    def __init__(self, kind, start, end, value=None, items=None, members=None):
        self.kind = kind
        self.start = start
        self.end = end
        self.value = value
        self.items = items
        self.members = members


class JsoncParser:
    def __init__(self, text):
        self.text = text
        self.pos = 0

    def parse_document(self):
        if self.text.startswith('\ufeff'):
            self.pos = 1
        self._skip_trivia()
        if self.pos >= len(self.text):
            raise ConfigurationFormatError('configuration document is empty')
        node = self._parse_value()
        self._skip_trivia()
        if self.pos != len(self.text):
            raise ConfigurationFormatError(f'unexpected content at offset {self.pos}')
        return node

    def _skip_trivia(self):
        text = self.text
        length = len(text)
        while self.pos < length:
            char = text[self.pos]
            if char in ' \t\r\n':
                self.pos += 1
            elif text.startswith('//', self.pos):
                newline = text.find('\n', self.pos + 2)
                self.pos = length if newline < 0 else newline + 1
            elif text.startswith('/*', self.pos):
                end = text.find('*/', self.pos + 2)
                if end < 0:
                    raise ConfigurationFormatError(f'unterminated block comment at offset {self.pos}')
                self.pos = end + 2
            else:
                break

    def _parse_value(self):
        if self.pos >= len(self.text):
            raise ConfigurationFormatError('unexpected end of configuration document')
        char = self.text[self.pos]
        if char == '{':
            return self._parse_object()
        if char == '[':
            return self._parse_array()
        if char == '"':
            return self._parse_string()
        if self.text.startswith('true', self.pos):
            start = self.pos
            self.pos += 4
            return JsoncNode('literal', start, self.pos, value=True)
        if self.text.startswith('false', self.pos):
            start = self.pos
            self.pos += 5
            return JsoncNode('literal', start, self.pos, value=False)
        if self.text.startswith('null', self.pos):
            start = self.pos
            self.pos += 4
            return JsoncNode('literal', start, self.pos, value=None)
        match = NUMBER_PATTERN.match(self.text, self.pos)
        if match:
            start = self.pos
            self.pos = match.end()
            return JsoncNode('number', start, self.pos, value=match.group(0))
        raise ConfigurationFormatError(f'unexpected character {char!r} at offset {self.pos}')

    def _parse_string(self):
        text = self.text
        start = self.pos
        self.pos += 1
        length = len(text)
        while self.pos < length:
            char = text[self.pos]
            if char == '"':
                self.pos += 1
                raw = text[start:self.pos]
                try:
                    value = json.loads(raw)
                except json.JSONDecodeError as error:
                    raise ConfigurationFormatError(
                        f'invalid string at offset {start}: {error.msg}') from error
                return JsoncNode('string', start, self.pos, value=value)
            if char == '\\':
                self.pos += 1
                if self.pos >= length:
                    raise ConfigurationFormatError(f'unterminated escape at offset {start}')
                if text[self.pos] == 'u':
                    digits = text[self.pos + 1:self.pos + 5]
                    if len(digits) != 4 or any(digit not in '0123456789abcdefABCDEF' for digit in digits):
                        raise ConfigurationFormatError(f'invalid unicode escape at offset {self.pos}')
                    self.pos += 5
                else:
                    self.pos += 1
            else:
                if ord(char) < 0x20:
                    raise ConfigurationFormatError(f'unescaped control character at offset {self.pos}')
                self.pos += 1
        raise ConfigurationFormatError(f'unterminated string at offset {start}')

    def _parse_object(self):
        start = self.pos
        self.pos += 1
        self._skip_trivia()
        members = []
        if self._peek() == '}':
            self.pos += 1
            return JsoncNode('object', start, self.pos, members=members)
        while True:
            if self._peek() != '"':
                raise ConfigurationFormatError(f'expected object key at offset {self.pos}')
            key_node = self._parse_string()
            self._skip_trivia()
            if self._peek() != ':':
                raise ConfigurationFormatError(f'expected ":" at offset {self.pos}')
            self.pos += 1
            self._skip_trivia()
            value_node = self._parse_value()
            members.append((key_node.value, value_node))
            self._skip_trivia()
            char = self._peek()
            if char == ',':
                self.pos += 1
                self._skip_trivia()
                if self._peek() == '}':
                    self.pos += 1
                    break
                continue
            if char == '}':
                self.pos += 1
                break
            raise ConfigurationFormatError(f'expected "," or "}}" at offset {self.pos}')
        return JsoncNode('object', start, self.pos, members=members)

    def _parse_array(self):
        start = self.pos
        self.pos += 1
        self._skip_trivia()
        items = []
        if self._peek() == ']':
            self.pos += 1
            return JsoncNode('array', start, self.pos, items=items)
        while True:
            items.append(self._parse_value())
            self._skip_trivia()
            char = self._peek()
            if char == ',':
                self.pos += 1
                self._skip_trivia()
                if self._peek() == ']':
                    self.pos += 1
                    break
                continue
            if char == ']':
                self.pos += 1
                break
            raise ConfigurationFormatError(f'expected "," or "]" at offset {self.pos}')
        return JsoncNode('array', start, self.pos, items=items)

    def _peek(self):
        if self.pos >= len(self.text):
            raise ConfigurationFormatError('unexpected end of configuration document')
        return self.text[self.pos]


@dataclass(frozen=True)
class ConfigDocument:
    path: Path
    text: str
    newline: str
    root: JsoncNode
    stat: os.stat_result


@dataclass(frozen=True)
class RegistrationResult:
    path: Path
    added: bool


def _canonical(path):
    return os.path.realpath(os.path.abspath(str(path)))


def _read_config_document(path):
    try:
        with path.open('rb') as handle:
            metadata = os.fstat(handle.fileno())
            data = handle.read()
    except OSError as error:
        raise ConfigurationError(f'cannot read OpenCode config {path}: {error}') from error
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as error:
        raise ConfigurationFormatError(f'{path} is not valid UTF-8: {error}') from error
    try:
        root = JsoncParser(text).parse_document()
    except ConfigurationFormatError as error:
        raise ConfigurationFormatError(f'{path}: {error}') from error
    if root.kind != 'object':
        raise ConfigurationFormatError(f'{path} must contain a JSON object')
    newline = '\r\n' if '\r\n' in text else '\n'
    return ConfigDocument(path, text, newline, root, metadata)


def _plugin_specs(root, section, path):
    values = [value for name, value in root.members if name == section]
    if len(values) > 1:
        raise ConfigurationFormatError(f'{path} has duplicate top-level {section!r} members')
    if not values:
        return None, []
    node = values[0]
    if node.kind != 'array':
        raise ConfigurationFormatError(f'{path}: top-level {section!r} must be an array')
    specs = []
    for item in node.items:
        spec = _plugin_spec(item)
        if spec is not None:
            specs.append(spec)
    return node, specs


def _plugin_spec(node):
    if node.kind == 'string':
        spec = node.value.strip()
        return spec or None
    if node.kind == 'array':
        if not node.items or node.items[0].kind != 'string':
            return None
        spec = node.items[0].value.strip()
        return spec or None
    if node.kind == 'object':
        for name, value in node.members:
            if name in ('package', 'spec') and value.kind == 'string':
                spec = value.value.strip()
                if spec:
                    return spec
        return None
    return None


def _local_plugin_target(spec, config_file):
    if spec.startswith('file://'):
        parsed = urlparse(spec)
        if parsed.scheme != 'file' or parsed.netloc not in ('', 'localhost'):
            return None
        try:
            return _canonical(url2pathname(parsed.path))
        except ValueError:
            return None
    if spec.startswith('./') or spec.startswith('../'):
        return _canonical(config_file.parent / spec)
    if Path(spec).is_absolute():
        return _canonical(spec)
    return None


def _resolve_config_target(config_dir):
    directory = Path(config_dir)
    if not directory.is_absolute():
        raise ConfigurationError(f'OpenCode config directory must be absolute: {config_dir}')
    if directory.is_symlink() and not directory.is_dir():
        raise ConfigurationError(f'OpenCode config directory is not a directory: {config_dir}')
    if not directory.is_dir():
        raise ConfigurationError(f'OpenCode config directory does not exist: {config_dir}')
    candidates = [directory / name for name in CONFIG_FILENAMES if (directory / name).is_file()]
    if not candidates:
        raise ConfigurationError(
            f'OpenCode config directory has no opencode.json or opencode.jsonc: {config_dir}')
    target = candidates[0]
    if len(candidates) > 1:
        primary = _read_config_document(candidates[0])
        override = _read_config_document(candidates[1])
        _, primary_v2 = _plugin_specs(primary.root, PLUGIN_SECTION_V2, primary.path)
        _, primary_v1 = _plugin_specs(primary.root, PLUGIN_SECTION_V1, primary.path)
        _, override_v2 = _plugin_specs(override.root, PLUGIN_SECTION_V2, override.path)
        _, override_v1 = _plugin_specs(override.root, PLUGIN_SECTION_V1, override.path)
        if not primary_v1 and not primary_v2 and (override_v1 or override_v2):
            target = candidates[1]
    resolved = target.resolve(strict=True)
    if not resolved.is_file():
        raise ConfigurationError(f'OpenCode config is not a regular file: {target}')
    if not os.access(resolved, os.R_OK):
        raise ConfigurationError(f'OpenCode config is not readable: {target}')
    if not os.access(resolved.parent, os.W_OK | os.X_OK):
        raise ConfigurationError(f'OpenCode config directory is not writable: {resolved.parent}')
    return target


def _skip_trivia_at(text, position, limit):
    while position < limit:
        char = text[position]
        if char in ' \t\r\n':
            position += 1
        elif text.startswith('//', position):
            newline = text.find('\n', position + 2, limit)
            position = limit if newline < 0 else newline + 1
        elif text.startswith('/*', position):
            end = text.find('*/', position + 2, limit)
            if end < 0:
                raise ConfigurationFormatError(f'unterminated block comment at offset {position}')
            position = end + 2
        else:
            break
    return position


def _line_indent(text, position):
    line_start = text.rfind('\n', 0, position) + 1
    prefix = text[line_start:position]
    return ''.join(char for char in prefix if char in ' \t')


def _append_array_entry(text, node, entry, newline):
    close = node.end - 1
    if not node.items:
        return text[:close] + entry + text[close:]
    last = node.items[-1]
    after_last = _skip_trivia_at(text, last.end, close)
    indent = _line_indent(text, node.start) + '  '
    if text[after_last] == ',':
        position = after_last + 1
        insertion = newline + indent + entry
        return text[:position] + insertion + text[position:]
    position = last.end
    insertion = ',' + newline + indent + entry
    return text[:position] + insertion + text[position:]


def _append_plugins_member(text, root, entry, newline):
    close = root.end - 1
    member = f'"{PLUGIN_SECTION_V2}": [{entry}]'
    if not root.members:
        return text[:close] + member + text[close:]
    last_value = root.members[-1][1]
    after_last = _skip_trivia_at(text, last_value.end, close)
    indent = _line_indent(text, root.start) + '  '
    if text[after_last] == ',':
        position = after_last + 1
        insertion = newline + indent + member
        return text[:position] + insertion + text[position:]
    position = last_value.end
    insertion = ',' + newline + indent + member
    return text[:position] + insertion + text[position:]


def _insert_plugin_entry(document, plugins_node, entry):
    if plugins_node is None:
        return _append_plugins_member(document.text, document.root, entry, document.newline)
    return _append_array_entry(document.text, plugins_node, entry, document.newline)


def _write_config_atomic(document, content):
    target = document.path.resolve(strict=True)
    directory = target.parent
    data = content.encode('utf-8')
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f'.{target.name}.', dir=directory)
    except OSError as error:
        raise ConfigurationWriteError(f'cannot create a temporary config file in {directory}: {error}') from error
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            os.fchmod(handle.fileno(), stat.S_IMODE(document.stat.st_mode))
            try:
                os.fchown(handle.fileno(), document.stat.st_uid, document.stat.st_gid)
            except OSError as error:
                raise ConfigurationWriteError(
                    f'cannot preserve OpenCode config ownership for {target}: {error}') from error
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        current = target.stat()
        previous = document.stat
        if (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size) != (
                previous.st_dev, previous.st_ino, previous.st_mtime_ns, previous.st_size):
            raise ConfigurationWriteError(
                f'OpenCode config changed while registering the bridge plugin: {target}')
        os.replace(temporary, target)
        directory_descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except OSError as error:
        raise ConfigurationWriteError(f'cannot write OpenCode config {target}: {error}') from error
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _write_private_file(path, content):
    data = content.encode('utf-8')
    try:
        existing = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        existing = None
    except UnicodeDecodeError:
        existing = None
    except OSError as error:
        raise ConfigurationWriteError(f'cannot read {path}: {error}') from error
    if existing == content:
        return
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    except OSError as error:
        raise ConfigurationWriteError(f'cannot create {path}: {error}') from error
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except OSError as error:
        raise ConfigurationWriteError(f'cannot write {path}: {error}') from error
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def materialize_cards_compat(state):
    state_path = Path(state)
    if not state_path.is_absolute():
        raise ConfigurationError(f'OpenChamber state directory must be absolute: {state}')
    directory = state_path / COMPAT_PLUGIN_SUBPATH
    parent = directory.parent
    try:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        directory.mkdir(mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)
    except OSError as error:
        raise ConfigurationWriteError(f'cannot create OpenChamber compatibility plugin in {directory}: {error}') from error
    _write_private_file(directory / 'package.json', COMPAT_PACKAGE_JSON)
    _write_private_file(directory / 'index.js', COMPAT_INDEX_JS)
    return directory


def _validate_plugin_directory(plugin_dir):
    plugin_path = Path(plugin_dir)
    if not plugin_path.is_absolute():
        raise ConfigurationError(f'bridge plugin directory must be absolute: {plugin_dir}')
    if not plugin_path.is_dir():
        raise ConfigurationError(f'bridge plugin directory does not exist: {plugin_dir}')
    for name in PLUGIN_REQUIRED_FILES:
        if not (plugin_path / name).is_file():
            raise ConfigurationError(f'bridge plugin file is missing: {plugin_path / name}')
    return plugin_path


def register_bridge_plugin(config_dir, plugin_dir, compat_dir=None):
    plugin_path = _validate_plugin_directory(plugin_dir)
    compat_path = _validate_plugin_directory(compat_dir) if compat_dir is not None else None
    target_path = _resolve_config_target(config_dir)
    document = _read_config_document(target_path)
    plugins_node, plugins_specs = _plugin_specs(document.root, PLUGIN_SECTION_V2, document.path)
    _, legacy_specs = _plugin_specs(document.root, PLUGIN_SECTION_V1, document.path)
    existing_targets = {
        target
        for spec in [*plugins_specs, *legacy_specs]
        if (target := _local_plugin_target(spec, document.path)) is not None
    }
    desired_paths = [path for path in (compat_path, plugin_path) if path is not None]
    current_document = document
    changed = False
    for desired_path in desired_paths:
        canonical_plugin = _canonical(desired_path)
        if canonical_plugin in existing_targets:
            continue
        entry = json.dumps(canonical_plugin, ensure_ascii=False)
        updated = _insert_plugin_entry(current_document, plugins_node, entry)
        try:
            root = JsoncParser(updated).parse_document()
        except ConfigurationFormatError as error:
            raise ConfigurationFormatError(
                f'{document.path}: generated registration is invalid: {error}') from error
        current_document = ConfigDocument(
            document.path, updated, document.newline, root, document.stat)
        plugins_node, _ = _plugin_specs(
            current_document.root, PLUGIN_SECTION_V2, document.path)
        existing_targets.add(canonical_plugin)
        changed = True
    if changed:
        _write_config_atomic(document, current_document.text)
    return RegistrationResult(target_path, changed)


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _bridge_ready(state, plugin_dir):
    if any(not (plugin_dir / name).is_file() for name in PLUGIN_REQUIRED_FILES):
        return False
    bridge_file = state / BRIDGE_FILE_SUBPATH
    try:
        contents = bridge_file.read_text(encoding='utf-8')
    except FileNotFoundError:
        return False
    except UnicodeDecodeError:
        return False
    except OSError as error:
        raise ConfigurationError(f'cannot read bridge state {bridge_file}: {error}') from error
    try:
        payload = json.loads(contents)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False
    pid = payload.get('pid')
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    return _pid_alive(pid)


def wait_for_materialization(state, timeout=DEFAULT_TIMEOUT_SECONDS):
    state_path = Path(state)
    if not state_path.is_absolute():
        raise ConfigurationError(f'OpenChamber state directory must be absolute: {state}')
    if not math.isfinite(timeout) or timeout <= 0:
        raise ConfigurationError('--timeout must be a positive finite number')
    plugin_dir = state_path / BRIDGE_PLUGIN_SUBPATH
    deadline = time.monotonic() + timeout
    while True:
        if _bridge_ready(state_path, plugin_dir):
            return plugin_dir
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MaterializationTimeout(
                f'OpenChamber bridge plugin was not materialized within {timeout:g}s: {plugin_dir}')
        time.sleep(min(POLL_INTERVAL_SECONDS, remaining))


def _parser():
    parser = argparse.ArgumentParser(prog='register_bridge.py')
    parser.add_argument('--state', required=True)
    parser.add_argument('--config-dir', required=True)
    parser.add_argument('--timeout', type=float, default=DEFAULT_TIMEOUT_SECONDS)
    return parser


def main(argv=None):
    arguments = _parser().parse_args(argv)
    try:
        _resolve_config_target(arguments.config_dir)
        plugin_dir = wait_for_materialization(arguments.state, arguments.timeout)
        compat_dir = materialize_cards_compat(arguments.state)
        result = register_bridge_plugin(arguments.config_dir, plugin_dir, compat_dir)
        action = 'registered' if result.added else 'already registered'
        print(
            f'OpenChamber bridge plugin {action}: plugin={plugin_dir} '
            f'compat={compat_dir} config={result.path}',
            flush=True)
        return 0
    except BridgeRegistrationError as error:
        print(f'OpenChamber bridge registration failed: {error}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
