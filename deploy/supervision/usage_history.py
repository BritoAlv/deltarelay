"""Private, append-only timeline of successful OpenCode allowance observations.

The supervisor records usage whenever its ``SystemHealth`` usage collector
succeeds: a background Go-key-only sample every configured interval, and the
existing 30-second usage refresh while a System/Health view is open. Failed
reads add nothing, so missing periods stay uncovered instead of being filled
with a guessed value.

Each line is a compact JSON array::

    [1760000000, [["<id>", "Build key", true,
                   [40.0, false, 1760011800000],   rolling
                   [3.0, false, 1760054400000],    weekly
                   [1.0, false, 1760137200000]]]]  monthly

Only the observation time, opaque account ID, display label, selection flag,
and each window's percent/limited/reset time are stored. API keys, credential or
workspace identifiers, response bodies, and provider error text never reach this
file. The account scope itself lives in a separate private ``usage-scope`` file
so opaque IDs stay stable across supervisor restarts. One observation covers at
most ``SAMPLE_SECONDS`` forward; a single sample never paints a long fabricated
timeline.
"""

import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
import unicodedata

from .state_history import MAX_QUERY_VALUE, parse_query, stamp


SAMPLE_SECONDS = 120
MAX_SAMPLE_INTERVAL_SECONDS = 86400
MAX_ACCOUNTS = 100
MAX_LABEL_POINTS = 80
MAX_RESET_MILLIS = MAX_QUERY_VALUE * 1000 + 999
SCOPE_NAME = 'usage-scope'

WINDOWS = ('rolling', 'weekly', 'monthly')

ACCOUNT_ID = re.compile(r'^[a-f0-9]{32}$')
SCOPE_PATTERN = re.compile(r'^[a-f0-9]{32}$')
CLOCK = re.compile(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$')


def new_scope():
    """Return a new opaque per-install account scope."""
    return secrets.token_hex(16)


def valid_scope(value):
    """Whether ``value`` is a persisted 32-lowercase-hex account scope."""
    return isinstance(value, str) and SCOPE_PATTERN.fullmatch(value) is not None


def clean_label(value):
    """Return a bounded label with Cc control characters removed."""
    if not isinstance(value, str):
        return ''
    return ''.join(character for character in value
                   if unicodedata.category(character) != 'Cc')[:MAX_LABEL_POINTS]


def epoch_millis(value):
    """Parse an RFC3339 timestamp to integer milliseconds, or return ``None``."""
    if not isinstance(value, str):
        return None
    match = CLOCK.fullmatch(value)
    if match is None:
        return None
    fraction = (match.group(2) or '').ljust(3, '0')[:3]
    try:
        moment = time.strptime(match.group(1), '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return None
    days = _days_from_civil(moment.tm_year, moment.tm_mon, moment.tm_mday)
    seconds = days * 86400 + moment.tm_hour * 3600 + moment.tm_min * 60 + moment.tm_sec
    offset = match.group(3)
    if offset != 'Z':
        sign = 1 if offset[0] == '+' else -1
        seconds -= sign * (int(offset[1:3]) * 3600 + int(offset[4:6]) * 60)
    return seconds * 1000 + int(fraction)


def _days_from_civil(year, month, day):
    """Howard Hinnant's civil-date conversion; avoids host timezone data."""
    year -= month <= 2
    era = (year if year >= 0 else year - 399) // 400
    year_of_era = year - era * 400
    day_of_year = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + day - 1
    day_of_era = year_of_era * 365 + year_of_era // 4 - year_of_era // 100 + day_of_year
    return era * 146097 + day_of_era - 719468


def _percent(value):
    try:
        return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100
    except OverflowError:
        return False


def account_entries(value):
    """Extract only the minimum private fields from one usage observation.

    Accounts without a fresh, complete allowance are skipped rather than
    carrying a previous value forward: an unavailable read is not a new sample.
    """
    if not isinstance(value, dict):
        raise TypeError('invalid usage observation')
    accounts = value.get('accounts')
    if accounts is None:
        return []
    if not isinstance(accounts, list):
        raise TypeError('invalid usage observation')
    result = []
    seen = set()
    for account in accounts:
        if len(result) >= MAX_ACCOUNTS:
            break
        if not isinstance(account, dict):
            continue
        identifier = account.get('id')
        active = account.get('active')
        if not isinstance(identifier, str) or ACCOUNT_ID.fullmatch(identifier) is None:
            continue
        if type(active) is not bool or identifier in seen or account.get('state') != 'ready':
            continue
        label = clean_label(account.get('label'))
        if not label:
            continue
        allowance = account.get('allowance')
        if not isinstance(allowance, dict) or allowance.get('stale') is True:
            continue
        meters = []
        for name in WINDOWS:
            meter = allowance.get(name)
            if not isinstance(meter, dict):
                break
            percent = meter.get('percent')
            limited = meter.get('limited')
            resets = epoch_millis(meter.get('resets_at'))
            if (not _percent(percent) or type(limited) is not bool or resets is None or
                    not 0 <= resets <= MAX_RESET_MILLIS):
                break
            meters.append([percent, limited, resets])
        if len(meters) != len(WINDOWS):
            continue
        seen.add(identifier)
        result.append([identifier, label, active, *meters])
    return result


def _record(value):
    """Validate one loaded line, returning ``(timestamp, accounts)``."""
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError('invalid record')
    moment, items = value
    if type(moment) is not int or not 0 <= moment <= MAX_QUERY_VALUE or not isinstance(items, list):
        raise ValueError('invalid record')
    accounts = []
    seen = set()
    for item in items:
        if len(accounts) >= MAX_ACCOUNTS:
            raise ValueError('too many accounts')
        if not isinstance(item, list) or len(item) != 3 + len(WINDOWS):
            raise ValueError('invalid account')
        identifier, label, active = item[:3]
        if not isinstance(identifier, str) or ACCOUNT_ID.fullmatch(identifier) is None or identifier in seen:
            raise ValueError('invalid account')
        if (not isinstance(label, str) or not 1 <= len(label) <= MAX_LABEL_POINTS or
                any(unicodedata.category(character) == 'Cc' for character in label)):
            raise ValueError('invalid label')
        if type(active) is not bool:
            raise ValueError('invalid active flag')
        meters = []
        for meter in item[3:]:
            if not isinstance(meter, list) or len(meter) != 3:
                raise ValueError('invalid meter')
            percent, limited, resets = meter
            if not _percent(percent) or type(limited) is not bool:
                raise ValueError('invalid meter')
            if type(resets) is not int or not 0 <= resets <= MAX_RESET_MILLIS:
                raise ValueError('invalid reset time')
            meters.append([percent, limited, resets])
        seen.add(identifier)
        accounts.append([identifier, label, active, *meters])
    return moment, accounts


def _publish_scope(directory, value):
    target = Path(directory) / SCOPE_NAME
    for _ in range(4):
        temporary = Path(directory) / f'.{SCOPE_NAME}-{secrets.token_hex(8)}'
        data = value.encode('ascii')
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        except OSError:
            raise ValueError('usage scope unavailable') from None
        try:
            try:
                while data:
                    data = data[os.write(fd, data):]
            finally:
                os.close(fd)
            os.link(temporary, target)
        except FileExistsError:
            pass
        except OSError:
            raise ValueError('usage scope unavailable') from None
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        return
    raise ValueError('usage scope unavailable')


def load_scope(directory, *, create=True):
    """Load or create the private per-install account scope.

    The scope is the HMAC key the Go collector uses to derive opaque account
    IDs. Persisting it keeps the health surface and the usage-history store in
    agreement after a restart; regenerating it would silently detach old
    history from the current accounts, so creation can be refused when history
    already holds account observations.
    """
    path = Path(directory) / SCOPE_NAME
    for _ in range(4):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if not create:
                raise ValueError('usage scope unavailable') from None
            _publish_scope(directory, new_scope())
            continue
        except OSError:
            raise ValueError('unsafe usage scope') from None
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    info.st_mode & 0o077):
                raise ValueError('unsafe usage scope')
            with os.fdopen(fd, 'rb') as file:
                fd = -1
                raw = file.read(64)
        except OSError:
            raise ValueError('unsafe usage scope') from None
        finally:
            if fd >= 0:
                os.close(fd)
        try:
            value = raw.decode('ascii')
        except UnicodeDecodeError:
            raise ValueError('invalid usage scope') from None
        if not valid_scope(value):
            raise ValueError('invalid usage scope')
        return value
    raise ValueError('usage scope unavailable')


def _delta_x100(previous, current):
    """Reset-aware cumulative delta for one window, in fixed-point percent."""
    reset = current[2] > previous[2]
    percent = current[0] if reset else max(0.0, current[0] - previous[0])
    return math.floor(percent * 100 + 0.5)


def _level_x100(percent):
    return min(10000, max(0, math.floor(percent * 100 + 0.5)))


def _delta_bucket(start, bucket, previous, current, end):
    """Attribute an interval delta to the bucket containing its closing edge."""
    if current <= start or previous >= end:
        return None
    target = previous if current > end else current
    if target < start or target >= end:
        return None
    return (target - start) // bucket


def _coverage(end, observations, index):
    """End of the coverage interval started by one in-range observation."""
    moment = observations[index][0]
    finish = min(moment + SAMPLE_SECONDS, end)
    if index + 1 < len(observations):
        finish = min(finish, observations[index + 1][0])
    return finish


class UsageHistory:
    """Append-only observation log with bounded per-bucket aggregation."""

    def __init__(self, path, *, clock=None, journal=None, sample_interval_seconds=0):
        if (type(sample_interval_seconds) is not int or
                not 0 <= sample_interval_seconds <= MAX_SAMPLE_INTERVAL_SECONDS):
            raise ValueError('invalid sample interval')
        self.path = Path(path)
        self.clock = clock or time.time
        self.journal = journal
        self.sample_interval_seconds = sample_interval_seconds
        self.lock = threading.RLock()
        self.storage_error = False
        self.closed = False
        self.unreadable = False
        self._load_error = False
        records = self._read()
        if self._load_error:
            self._mark_storage_error()
        ordered = {}
        for moment, accounts in records:
            ordered[moment] = accounts
        self.samples = sorted(ordered.items())

    def _log(self, stream, text):
        if self.journal:
            self.journal.write(stream, text, component='usage')

    def _mark_storage_error(self):
        if not self.storage_error:
            self.storage_error = True
            self._log('error', 'Usage history is not being saved; samples remain available in memory.')

    def _read(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return []
        except OSError as error:
            self.unreadable = True
            self._load_error = True
            self._log('error', f'Usage history could not be opened: {type(error).__name__}')
            return []
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    info.st_mode & 0o077):
                self.unreadable = True
                self._load_error = True
                self._log('error', 'Usage history file failed the private-file checks; it was not imported.')
                return []
            with os.fdopen(fd, 'rb') as file:
                fd = -1
                records = []
                try:
                    for line in file:
                        try:
                            text = line.decode('utf-8')
                        except UnicodeDecodeError:
                            self._load_error = True
                            continue
                        try:
                            records.append(_record(json.loads(text)))
                        except (ValueError, TypeError, RecursionError):
                            self._load_error = True
                except OSError:
                    self.unreadable = True
                    self._load_error = True
                return records
        except OSError as error:
            self.unreadable = True
            self._load_error = True
            self._log('error', f'Usage history could not be read: {type(error).__name__}')
            return []
        finally:
            if fd >= 0:
                os.close(fd)

    def _append(self, value):
        data = (json.dumps(value, separators=(',', ':')) + '\n').encode('utf-8')
        try:
            info = self.path.lstat() if self.path.exists() or self.path.is_symlink() else None
            if info is not None and (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                                     info.st_mode & 0o077):
                raise OSError('unsafe usage history file')
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise OSError('unsafe usage history file')
                if info.st_size and os.pread(fd, 1, info.st_size - 1) != b'\n':
                    data = b'\n' + data
                while data:
                    data = data[os.write(fd, data):]
            finally:
                os.close(fd)
        except OSError:
            self._mark_storage_error()

    def observe(self, value):
        """Record one successful usage observation, at most once per timestamp."""
        accounts = account_entries(value)
        with self.lock:
            if self.closed:
                return
            now = int(self.clock())
            if not 0 <= now <= MAX_QUERY_VALUE:
                return
            if self.samples and now <= self.samples[-1][0]:
                return
            self.samples.append((now, accounts))
            self._append([now, accounts])

    def close(self):
        with self.lock:
            self.closed = True

    def query(self, start, end, bucket, *, configured=True):
        """Return the bounded version 1 aggregate for one shared-grammar query."""
        start, end, bucket = parse_query(f'start={start}&end={end}&bucket={bucket}')
        with self.lock:
            samples = list(self.samples)
            storage_error = self.storage_error
            now = int(self.clock())
        generated = max(now, samples[-1][0] if samples else 0)
        generated = min(max(generated, 0), MAX_QUERY_VALUE)
        tracking = samples[0][0] if samples else generated
        if not configured:
            return self._response('not_configured', tracking, generated, start, end, bucket,
                                  [], storage_error)
        accounts = self._accounts(samples, start, end, bucket)
        return self._response('ready', tracking, generated, start, end, bucket,
                              accounts, storage_error)

    def _response(self, state, tracking, generated, start, end, bucket, accounts, storage_error):
        return {
            'version': 1,
            'state': state,
            'tracking_since': stamp(tracking),
            'generated_at': stamp(generated),
            'start': stamp(start),
            'end': stamp(end),
            'bucket_seconds': bucket,
            'sample_seconds': SAMPLE_SECONDS,
            'sample_interval_seconds': self.sample_interval_seconds,
            'accounts': accounts,
            'persistent': not storage_error,
            'storage_error': storage_error,
        }

    def _accounts(self, samples, start, end, bucket):
        count = (end - start + bucket - 1) // bucket
        table = {}
        for moment, entries in samples:
            for entry in entries:
                account = table.get(entry[0])
                if account is None:
                    account = table[entry[0]] = {'observations': []}
                account['observations'].append((moment, entry))
        result = []
        for identifier, account in table.items():
            observations = account['observations']
            visible = [item for item in observations if start <= item[0] < end]
            if not visible:
                continue
            latest = visible[-1][1]
            coverage = [0] * count
            samples_in_bucket = [0] * count
            consumed = [[0] * len(WINDOWS) for _ in range(count)]
            live = [None] * count
            for index, (moment, _) in enumerate(observations):
                if not start <= moment < end:
                    continue
                samples_in_bucket[(moment - start) // bucket] += 1
                finish = _coverage(end, observations, index)
                first = (moment - start) // bucket
                last = (finish - 1 - start) // bucket
                for position in range(first, last + 1):
                    left = max(moment, start + position * bucket)
                    right = min(finish, min(start + (position + 1) * bucket, end))
                    if right > left:
                        coverage[position] += right - left
            for index in range(1, len(observations)):
                previous_moment, previous = observations[index - 1]
                current_moment, current = observations[index]
                position = _delta_bucket(start, bucket, previous_moment, current_moment, end)
                if position is None:
                    continue
                for window_index in range(len(WINDOWS)):
                    consumed[position][window_index] += _delta_x100(
                        previous[3 + window_index], current[3 + window_index])
            for moment, entry in visible:
                position = (moment - start) // bucket
                live[position] = [entry[3 + window_index] for window_index in range(len(WINDOWS))]
            buckets = []
            totals = {name: {'consumed_percent_x100': 0} for name in WINDOWS}
            observed_seconds = 0
            sample_count = 0
            for position in range(count):
                moment = start + position * bucket
                samples_here = samples_in_bucket[position]
                windows = {}
                for window_index, name in enumerate(WINDOWS):
                    if samples_here == 0:
                        windows[name] = {
                            'consumed_percent_x100': 0,
                            'level_percent_x100': None,
                            'limited': None,
                            'resets_at': None,
                        }
                    else:
                        meter = live[position][window_index]
                        windows[name] = {
                            'consumed_percent_x100': consumed[position][window_index],
                            'level_percent_x100': _level_x100(meter[0]),
                            'limited': meter[1],
                            'resets_at': stamp(meter[2] // 1000),
                        }
                    totals[name]['consumed_percent_x100'] += windows[name]['consumed_percent_x100']
                observed_seconds += coverage[position]
                sample_count += samples_here
                buckets.append({
                    'start': stamp(moment),
                    'seconds': coverage[position],
                    'samples': samples_here,
                    **{name: windows[name] for name in WINDOWS},
                })
            result.append({
                'id': identifier,
                'label': latest[1],
                'active': latest[2],
                'buckets': buckets,
                'totals': {
                    **totals,
                    'observed_seconds': observed_seconds,
                    'samples': sample_count,
                },
            })
        result.sort(key=lambda account: (not account['active'], account['label'], account['id']))
        return result[:MAX_ACCOUNTS]
