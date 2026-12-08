"""Shared Go/Python/browser contract fixtures; no processes or private profiles."""

import copy
from datetime import datetime, timedelta, timezone
import io
import json
import math
from pathlib import Path
import re
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import config_io
import remote_provider as contract
from supervision.supervisor import Supervisor
import supervision.state as supervision_state
from providers import common


ROOT = Path(__file__).resolve().parents[1] / 'testdata/contracts'


def read(name):
    return json.loads((ROOT / name).read_text())


def payload(case, fallback):
    value = read(case.get('fixture', fallback))
    for change in case.get('changes', []):
        parts = change['path'].split('.')
        parent = value
        for part in parts[:-1]:
            parent = parent[int(part)] if isinstance(parent, list) else parent[part]
        key = parts[-1]
        if change.get('remove'):
            del parent[key]
        elif 'copies' in change:
            parent[key] = [copy.deepcopy(parent[key][0]) for _ in range(change['copies'])]
        else:
            parent[key] = change['value']
    return value


class SharedContractTest(unittest.TestCase):
    def test_supervisor_produces_shared_current_snapshot_without_side_effects(self):
        with tempfile.TemporaryDirectory() as root:
            config = {'version': 1, 'profile': root, 'relay_url': 'http://127.0.0.1:8787',
                      'gateway_url': 'http://127.0.0.1:8788', 'components': {},
                      **{key: str(Path(root) / key) for key in
                          ('relay_token_file', 'local_token_file', 'relay_state_file')}}
            config['remote'] = {'command': ['/sanitized/provider'], 'config_file': str(Path(root) / 'provider.json')}
            subject = Supervisor(config)
            try:
                with patch.object(supervision_state, 'stamp', return_value='2026-11-01T12:00:00Z'):
                    observed = subject.snapshot()
                    self.assertEqual(observed, read('supervisor-v2.json'))
                    self.assertEqual(observed['topology']['version'], 1)
                    self.assertEqual(len(observed['topology']['nodes']), 18)
                    self.assertFalse(any(node['actions'] for node in observed['topology']['nodes']))
                self.assertEqual(subject.processes.children, {})
            finally:
                subject.close()

    def test_provider_metadata_and_browser_remote_constraints_agree(self):
        for case in read('system-cases.json'):
            changes = case.get('changes', [])
            if not changes or not all(c['path'].startswith('remote.') for c in changes):
                continue
            with self.subTest(case=case['name']):
                remote = payload(case, 'system-v2.json')['remote']
                metadata = {key: value for key, value in remote.items() if key != 'host_state'}
                if case['valid']:
                    self.assertEqual(contract.validate_result('describe', metadata), metadata)
                    contract.validate_result('status', {'host_state': remote['host_state']})
                else:
                    with self.assertRaises(contract.ProviderError):
                        contract.validate_result('describe', metadata)
                        contract.validate_result('status', {'host_state': remote['host_state']})

    def test_executable_provider_consumes_response_fixtures(self):
        spec = {'command': ['/sanitized/provider'], 'config_file': '/sanitized/provider.json'}
        for case in read('provider-cases.json'):
            if case['boundary'] != 'response':
                continue
            with self.subTest(case=case['name']):
                value = payload(case, 'provider-describe-v1.json')
                client = contract.ExecutableProvider(spec, 'http://127.0.0.1:8787', threading.Event())
                client.metadata['capabilities'] = list(contract.CAPABILITIES)
                method = case['method']
                params = {'expected_state_id': 'a' * 64} if method in ('relay.ensure', 'relay.restart') else {}
                with patch.object(config_io, 'read_config', return_value={}), \
                        patch.object(contract.secrets, 'token_hex', return_value='contract-provider-0001'), \
                        patch.object(contract, 'run_command', return_value=json.dumps(value).encode()):
                    if case['valid'] and 'error' not in case:
                        self.assertEqual(client.call(method, params), value['result'])
                    else:
                        expected = case.get('error', 'invalid_provider_response')
                        with self.assertRaisesRegex(contract.ProviderError, '^' + expected + '$'):
                            client.call(method, params)

    def test_bundled_provider_consumes_request_fixtures_before_execution(self):
        results = {'describe': read('provider-describe-v1.json')['result'],
                   'relay.ensure': read('provider-relay-v1.json')['result']}
        for case in read('provider-cases.json'):
            if case['boundary'] != 'request':
                continue
            with self.subTest(case=case['name']):
                value = payload(case, 'provider-request-v1.json')
                provider = Mock()
                provider.call.side_effect = lambda method, params: results[method]
                factory = Mock(return_value=provider)
                output = io.StringIO()
                with patch.object(common.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(value).encode()))), \
                        patch.object(common.sys, 'stdout', output), patch.object(common, 'read_config', return_value={}) as loaded:
                    common.main(factory)
                response = json.loads(output.getvalue())
                self.assertEqual(response['protocol_version'], 1)
                if case['valid']:
                    self.assertEqual(response['id'], value['id'])
                    self.assertEqual(response['result'], results[value['method']])
                    factory.assert_called_once_with({})
                else:
                    self.assertEqual(response['error'], {'code': case.get('error', 'invalid_request'), 'retryable': False})
                    factory.assert_not_called()
                    loaded.assert_not_called()

    def test_published_schema_fields_versions_and_limits_match_runtime_boundaries(self):
        # Extend the existing enum-parity approach, not a partial schema engine or
        # a mandatory third-party runtime dependency. Runtime also checks URL/port
        # agreement and private files, as the published schema explicitly states.
        definitions = json.loads((ROOT.parents[1] / 'docs/remote-provider-v1.schema.json').read_text())['$defs']
        self.assertEqual(definitions['request']['properties']['method']['enum'], list(contract.REQUIRED + contract.CAPABILITIES))
        for direction in ('request', 'response'):
            self.assertEqual(definitions[direction]['properties']['protocol_version'], {'const': contract.VERSION, 'type': 'integer'})
            self.assertFalse(definitions[direction]['additionalProperties'])
        self.assertEqual(set(definitions['request']['required']), set(read('provider-request-v1.json')))
        self.assertEqual(set(definitions['describe']['required']), set(read('provider-describe-v1.json')['result']))
        self.assertEqual(definitions['describe']['properties']['label']['maxLength'], 80)
        self.assertEqual(definitions['describe']['properties']['capabilities']['maxItems'], len(contract.CAPABILITIES))
        self.assertTrue(definitions['describe']['properties']['capabilities']['uniqueItems'])
        self.assertEqual(definitions['argv']['maxItems'], 128)
        port = definitions['connection']['properties']['tunnel']['oneOf'][1]['properties']['port']
        self.assertEqual((port['minimum'], port['maximum']), (1, 65535))
        for count in (80, 81):
            value = {'id': 'example', 'label': '🌍' * count, 'capabilities': []}
            if count == 80:
                contract.validate_result('describe', value)
            else:
                with self.assertRaises(contract.ProviderError):
                    contract.validate_result('describe', value)


USAGE_WINDOWS = ('rolling', 'weekly', 'monthly')
USAGE_WINDOW_SECONDS = {'rolling': 5 * 3600, 'weekly': 7 * 86400, 'monthly': 28 * 86400}
USAGE_STATES = ('ready', 'not_configured')
USAGE_ROOT_KEYS = ('version', 'state', 'tracking_since', 'generated_at', 'start', 'end',
                   'bucket_seconds', 'sample_seconds', 'accounts', 'persistent', 'storage_error')
USAGE_TIME = re.compile(r'^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):[0-5]\d:[0-5]\d'
                        r'(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)$')
USAGE_FRACTION = re.compile(r'\.(\d+)')
USAGE_ACCOUNT_ID = re.compile(r'^[a-f0-9]{32}$')
USAGE_MAX_ACCOUNTS = 100
USAGE_MAX_BUCKETS = 2000
USAGE_MAX_QUERY = 253402300799
USAGE_MAX_SPAN = 3660 * 86400
USAGE_MIN_SAMPLE = 30
USAGE_MAX_SAMPLE = 300
USAGE_MAX_SAMPLE_INTERVAL = 86400
USAGE_MAX_LEVEL = 10000
USAGE_MAX_SAFE_INTEGER = 2 ** 53 - 1
USAGE_MAX_SAMPLES = 1_000_000_000
USAGE_MAX_LABEL = 80


def usage_time(value):
    if not isinstance(value, str) or not USAGE_TIME.match(value):
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None


def usage_whole_second(value):
    fraction = USAGE_FRACTION.search(value)
    return fraction is None or not fraction.group(1).strip('0')


def usage_integer(value, minimum=0, maximum=USAGE_MAX_SAFE_INTEGER):
    return type(value) is int and minimum <= value <= maximum


def usage_keys(value, keys):
    return isinstance(value, dict) and set(value) == set(keys)


def usage_consumed_limit(length, window_length):
    return (length + 2 * window_length) * USAGE_MAX_LEVEL // window_length


def usage_label(value):
    return (isinstance(value, str) and 1 <= len(value) <= USAGE_MAX_LABEL and
            all(not (ord(character) < 32 or 127 <= ord(character) <= 159) for character in value))


def usage_window_point(value, samples, length, window_length):
    if not usage_keys(value, ('consumed_percent_x100', 'level_percent_x100', 'limited', 'resets_at')):
        return False
    consumed = value['consumed_percent_x100']
    level = value['level_percent_x100']
    limited = value['limited']
    resets_at = value['resets_at']
    if not usage_integer(consumed, 0, usage_consumed_limit(length, window_length)):
        return False
    if level is not None and not usage_integer(level, 0, USAGE_MAX_LEVEL):
        return False
    if limited is not None and type(limited) is not bool:
        return False
    if resets_at is not None and usage_time(resets_at) is None:
        return False
    if samples == 0:
        return consumed == 0 and level is None and limited is None and resets_at is None
    return level is not None and limited is not None and resets_at is not None


def usage_window_total(value, span, window_length):
    if not usage_keys(value, ('consumed_percent_x100',)):
        return None
    consumed = value['consumed_percent_x100']
    return consumed if usage_integer(consumed, 0, usage_consumed_limit(span, window_length)) else None


def usage_totals(value, span, observed_seconds, samples, consumed):
    if not usage_keys(value, ('rolling', 'weekly', 'monthly', 'observed_seconds', 'samples')):
        return False
    for window in USAGE_WINDOWS:
        total = usage_window_total(value[window], span, USAGE_WINDOW_SECONDS[window])
        if total is None or total != consumed[window]:
            return False
    if not usage_integer(value['observed_seconds'], 0, span) or value['observed_seconds'] != observed_seconds:
        return False
    return usage_integer(value['samples'], 0, USAGE_MAX_SAMPLES) and value['samples'] == samples


def usage_bucket(value, index, start, span, bucket_seconds):
    if not usage_keys(value, ('start', 'seconds', 'samples', 'rolling', 'weekly', 'monthly')):
        return None
    moment = usage_time(value['start'])
    if moment is None or moment != start + timedelta(seconds=index * bucket_seconds):
        return None
    limit = min(bucket_seconds, span - index * bucket_seconds)
    seconds = value['seconds']
    samples = value['samples']
    if not usage_integer(seconds, 0, limit) or not usage_integer(samples, 0, USAGE_MAX_SAMPLES):
        return None
    consumed = {}
    for window in USAGE_WINDOWS:
        if not usage_window_point(value[window], samples, limit, USAGE_WINDOW_SECONDS[window]):
            return None
        consumed[window] = value[window]['consumed_percent_x100']
    return consumed, seconds, samples


def usage_account(value, start, span, bucket_seconds, bucket_count, sample_seconds):
    if not usage_keys(value, ('id', 'label', 'active', 'buckets', 'totals')):
        return None
    if not isinstance(value['id'], str) or not USAGE_ACCOUNT_ID.match(value['id']):
        return None
    if not usage_label(value['label']) or type(value['active']) is not bool:
        return None
    buckets = value['buckets']
    if not isinstance(buckets, list) or len(buckets) != bucket_count or len(buckets) > USAGE_MAX_BUCKETS:
        return None
    consumed = {window: 0 for window in USAGE_WINDOWS}
    observed_seconds = 0
    samples = 0
    for index, bucket_value in enumerate(buckets):
        bucket = usage_bucket(bucket_value, index, start, span, bucket_seconds)
        if bucket is None:
            return None
        bucket_consumed, seconds, count = bucket
        for window in USAGE_WINDOWS:
            consumed[window] += bucket_consumed[window]
        observed_seconds += seconds
        samples += count
        if not usage_integer(observed_seconds) or not usage_integer(samples):
            return None
    if observed_seconds > span or samples == 0:
        return None
    if not usage_totals(value['totals'], span, observed_seconds, samples, consumed):
        return None
    return value if value['totals']['observed_seconds'] <= value['totals']['samples'] * sample_seconds else None


def usage_history_valid(value):
    if not isinstance(value, dict) or any(value.get(key) is None for key in USAGE_ROOT_KEYS):
        return False
    if type(value['version']) is not int or value['version'] != 1 or value['state'] not in USAGE_STATES:
        return False
    if type(value['persistent']) is not bool or type(value['storage_error']) is not bool:
        return False
    bucket_seconds = value['bucket_seconds']
    sample_seconds = value['sample_seconds']
    if (not usage_integer(bucket_seconds, 1, USAGE_MAX_QUERY) or
            not usage_integer(sample_seconds, USAGE_MIN_SAMPLE, USAGE_MAX_SAMPLE)):
        return False
    if 'sample_interval_seconds' in value and not usage_integer(
            value['sample_interval_seconds'], 0, USAGE_MAX_SAMPLE_INTERVAL):
        return False
    start = usage_time(value['start'])
    end = usage_time(value['end'])
    tracking = usage_time(value['tracking_since'])
    generated = usage_time(value['generated_at'])
    if start is None or end is None or tracking is None or generated is None:
        return False
    if not usage_whole_second(value['start']) or not usage_whole_second(value['end']):
        return False
    if not start < end or tracking > generated:
        return False
    span = int((end - start).total_seconds())
    if span < 1 or span > USAGE_MAX_SPAN:
        return False
    bucket_count = (span + bucket_seconds - 1) // bucket_seconds
    if bucket_count < 1 or bucket_count > USAGE_MAX_BUCKETS:
        return False
    accounts = value['accounts']
    if not isinstance(accounts, list) or len(accounts) > USAGE_MAX_ACCOUNTS:
        return False
    if value['state'] == 'not_configured' and accounts:
        return False
    parsed = []
    for account_value in accounts:
        account = usage_account(account_value, start, span, bucket_seconds, bucket_count, sample_seconds)
        if account is None or any(account['id'] == item['id'] for item in parsed):
            return False
        parsed.append(account)
    for previous, current in zip(parsed, parsed[1:]):
        if previous['active'] != current['active']:
            if not previous['active']:
                return False
            continue
        if previous['label'] == current['label']:
            if previous['id'] >= current['id']:
                return False
        elif previous['label'] > current['label']:
            return False
    return True


def usage_single_bucket(bucket_seconds, start=None, end=None):
    start = start or datetime(2026, 11, 1, 10, tzinfo=timezone.utc)
    end = end or start + timedelta(seconds=1)

    def stamp(moment):
        return moment.isoformat().replace('+00:00', 'Z')

    point = {'consumed_percent_x100': 1, 'level_percent_x100': 0,
             'limited': False, 'resets_at': stamp(end)}
    total = {'consumed_percent_x100': 1}
    return {
        'version': 1,
        'state': 'ready',
        'tracking_since': stamp(start),
        'generated_at': stamp(end),
        'start': stamp(start),
        'end': stamp(end),
        'bucket_seconds': bucket_seconds,
        'sample_seconds': 120,
        'sample_interval_seconds': 3600,
        'accounts': [{
            'id': '0' * 31 + '1',
            'label': 'Key 001',
            'active': False,
            'buckets': [{
                'start': stamp(start),
                'seconds': 1,
                'samples': 1,
                'rolling': dict(point),
                'weekly': dict(point),
                'monthly': dict(point),
            }],
            'totals': {
                'rolling': dict(total),
                'weekly': dict(total),
                'monthly': dict(total),
                'observed_seconds': 1,
                'samples': 1,
            },
        }],
        'persistent': True,
        'storage_error': False,
    }


def usage_delta_x100(previous, current):
    reset = (previous['resets_at'] is not None and current['resets_at'] is not None and
             current['resets_at'] > previous['resets_at'])
    percent = current['percent'] if reset else max(0, current['percent'] - previous['percent'])
    return math.floor(percent * 100 + 0.5)


def usage_coverage_intervals(start, end, observations, sample_seconds):
    ordered = sorted(set(observations))
    intervals = []
    for index, moment in enumerate(ordered):
        if moment < start or moment >= end:
            continue
        following = ordered[index + 1] if index + 1 < len(ordered) else end
        finish = min(moment + sample_seconds, following, end)
        if finish > moment:
            intervals.append((moment, finish))
    return intervals


def usage_inside_fraction(previous, current, start, end):
    if current <= previous:
        return 0
    return max(0, min(current, end) - max(previous, start)) / (current - previous)


def usage_delta_bucket(start, bucket_seconds, previous, current, range_start, range_end):
    if current <= range_start or previous >= range_end:
        return None
    target = previous if current > range_end else current
    if target < range_start or target >= range_end:
        return None
    return (target - start) // bucket_seconds


class UsageHistoryContractTest(unittest.TestCase):
    def test_usage_history_cases_match_producer_semantics(self):
        for case in read('usage-history-cases.json'):
            with self.subTest(case=case['name']):
                self.assertEqual(usage_history_valid(payload(case, 'usage-history-v1.json')), case['valid'])

    def test_usage_history_fixture_demonstrates_resets_gaps_and_cumulative_usage(self):
        fixture = read('usage-history-v1.json')
        self.assertTrue(usage_history_valid(fixture))
        self.assertTrue(usage_history_valid({**fixture, 'private': 'ignored'}))
        self.assertEqual(fixture['start'], '2026-11-01T10:00:00Z')
        self.assertEqual(fixture['end'], '2026-11-01T12:30:00Z')
        self.assertEqual(fixture['generated_at'], '2026-11-01T13:05:00Z')
        self.assertEqual([account['active'] for account in fixture['accounts']], [True, False])
        self.assertEqual([account['label'] for account in fixture['accounts']], ['Build key', 'Archive key'])
        for account in fixture['accounts']:
            self.assertRegex(account['id'], USAGE_ACCOUNT_ID)
            self.assertEqual(account['totals']['observed_seconds'], sum(bucket['seconds'] for bucket in account['buckets']))
            self.assertEqual(account['totals']['samples'], sum(bucket['samples'] for bucket in account['buckets']))
            for window in USAGE_WINDOWS:
                self.assertEqual(account['totals'][window]['consumed_percent_x100'],
                                 sum(bucket[window]['consumed_percent_x100'] for bucket in account['buckets']))
        build = fixture['accounts'][0]
        self.assertGreater(build['totals']['rolling']['consumed_percent_x100'], USAGE_MAX_LEVEL)
        levels = [bucket['rolling']['level_percent_x100'] for bucket in build['buckets']]
        self.assertEqual(levels, [10000, 6500, None])
        resets = [usage_time(bucket['rolling']['resets_at']) for bucket in build['buckets'][:2]]
        self.assertLess(resets[0], resets[1])
        self.assertEqual(build['buckets'][2]['samples'], 0)
        self.assertEqual(build['buckets'][2]['seconds'], 0)
        self.assertEqual(build['buckets'][2]['rolling']['consumed_percent_x100'], 0)
        self.assertIsNone(build['buckets'][2]['rolling']['level_percent_x100'])
        self.assertIsNone(build['buckets'][2]['rolling']['limited'])
        self.assertIsNone(build['buckets'][2]['rolling']['resets_at'])

    def test_usage_history_bucket_seconds_share_query_cap(self):
        self.assertTrue(usage_history_valid(usage_single_bucket(USAGE_MAX_QUERY)))
        self.assertFalse(usage_history_valid(usage_single_bucket(USAGE_MAX_QUERY + 1)))

    def test_usage_history_account_cap_and_same_label_ids(self):
        base = read('usage-history-v1.json')

        def account(index):
            item = copy.deepcopy(base['accounts'][0])
            item['id'] = f'{index + 1:032x}'
            item['label'] = f'Key {index:03d}'
            item['active'] = False
            return item

        capped = read('usage-history-v1.json')
        capped['accounts'] = [account(index) for index in range(USAGE_MAX_ACCOUNTS)]
        self.assertTrue(usage_history_valid(capped))
        capped['accounts'].append(account(USAGE_MAX_ACCOUNTS))
        self.assertFalse(usage_history_valid(capped))

        ordered = read('usage-history-v1.json')
        ordered['accounts'][0]['active'] = True
        ordered['accounts'][1]['active'] = True
        ordered['accounts'][1]['label'] = ordered['accounts'][0]['label']
        self.assertTrue(usage_history_valid(ordered))
        ordered['accounts'][0]['id'], ordered['accounts'][1]['id'] = (
            ordered['accounts'][1]['id'], ordered['accounts'][0]['id'])
        self.assertFalse(usage_history_valid(ordered))

    def test_usage_history_range_requires_whole_seconds(self):
        start = datetime(2026, 11, 1, 10, tzinfo=timezone.utc)
        self.assertTrue(usage_history_valid(usage_single_bucket(3600)))
        self.assertFalse(usage_history_valid(usage_single_bucket(
            3600, start + timedelta(milliseconds=500), start + timedelta(milliseconds=1500))))
        self.assertFalse(usage_history_valid(usage_single_bucket(
            3600, start, start + timedelta(milliseconds=1500))))
        zero_fraction = usage_single_bucket(3600)
        zero_fraction['start'] = '2026-11-01T10:00:00.000Z'
        self.assertTrue(usage_history_valid(zero_fraction))
        sub_millisecond = usage_single_bucket(3600)
        sub_millisecond['start'] = '2026-11-01T10:00:00.0001Z'
        sub_millisecond['accounts'] = []
        self.assertFalse(usage_history_valid(sub_millisecond))
        sub_microsecond = usage_single_bucket(3600)
        sub_microsecond['end'] = '2026-11-01T10:00:01.0000001Z'
        sub_microsecond['accounts'] = []
        self.assertFalse(usage_history_valid(sub_microsecond))
        fractional = usage_single_bucket(3600)
        fractional['tracking_since'] = '2026-11-01T09:00:00.500Z'
        fractional['generated_at'] = '2026-11-01T10:30:00.500Z'
        self.assertTrue(usage_history_valid(fractional))

    def test_reference_reset_delta_rule(self):
        current = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
        reset = datetime(2026, 11, 1, 18, tzinfo=timezone.utc)

        def delta(previous_percent, previous_reset, current_percent, current_reset):
            return usage_delta_x100({'percent': previous_percent, 'resets_at': previous_reset},
                                    {'percent': current_percent, 'resets_at': current_reset})

        self.assertEqual(delta(12.5, current, 15.0, current), 250)
        self.assertEqual(delta(90.0, current, 10.0, reset), 1000)
        self.assertEqual(delta(50.0, current, 40.0, current), 0)
        self.assertEqual(delta(50.0, current, 50.0, current), 0)
        self.assertEqual(delta(80.0, reset, 20.0, current), 0)
        self.assertEqual(delta(10.0, current, 20.0, reset), 2000)
        self.assertEqual(delta(0.0, current, 0.125, current), 13)

    def test_reference_coverage_and_boundary_apportionment(self):
        self.assertEqual(usage_coverage_intervals(100, 500, [90, 100, 130, 400, 500], 60),
                         [(100, 130), (130, 190), (400, 460)])
        self.assertEqual(usage_coverage_intervals(100, 500, [100], 60), [(100, 160)])
        self.assertEqual(usage_inside_fraction(120, 130, 100, 200), 1)
        self.assertEqual(usage_inside_fraction(90, 110, 100, 200), 0.5)
        self.assertEqual(usage_inside_fraction(190, 210, 100, 200), 0.5)
        self.assertEqual(usage_inside_fraction(50, 90, 100, 200), 0)
        self.assertEqual(usage_delta_bucket(100, 60, 130, 160, 100, 200), 1)
        self.assertEqual(usage_delta_bucket(100, 60, 90, 110, 100, 200), 0)
        self.assertEqual(usage_delta_bucket(100, 60, 190, 210, 100, 200), 1)
        self.assertIsNone(usage_delta_bucket(100, 60, 50, 90, 100, 200))
        self.assertIsNone(usage_delta_bucket(100, 60, 210, 220, 100, 200))
        self.assertIsNone(usage_delta_bucket(100, 60, 90, 210, 100, 200))


if __name__ == '__main__':
    unittest.main()
