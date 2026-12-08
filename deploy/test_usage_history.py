import json
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from supervision.control import Handler, Server, control_request
from supervision.health import SystemHealth
from supervision.state_history import stamp
from supervision.usage_history import (
    MAX_ACCOUNTS, SAMPLE_SECONDS, UsageHistory, account_entries, clean_label,
    epoch_millis, load_scope, new_scope, valid_scope,
)
from supervision.usage_sampler import UsageSampler, sampler_delay
import supervision.supervisor as control
from test_contracts import usage_history_valid


BASE = 1793527200
ROLLING_RESET = BASE + 5 * 3600
WEEKLY_RESET = BASE + 7 * 86400
MONTHLY_RESET = BASE + 28 * 86400


def identifier(number):
    return f'{number:032x}'


def account(number=1, label='Build key', active=True, percent=(10.0, 5.0, 2.0),
            limited=False, resets=(ROLLING_RESET, WEEKLY_RESET, MONTHLY_RESET), state='ready'):
    return {
        'id': identifier(number),
        'label': label,
        'active': active,
        'state': state,
        'allowance': {
            'rolling': {'percent': percent[0], 'limited': limited, 'resets_at': stamp(resets[0])},
            'weekly': {'percent': percent[1], 'limited': limited, 'resets_at': stamp(resets[1])},
            'monthly': {'percent': percent[2], 'limited': limited, 'resets_at': stamp(resets[2])},
        },
    }


def observation(*accounts):
    return {'allowance': None, 'accounts': list(accounts), 'cache_keys': {}}


def stored_record(moment, number=1, percent=10.0):
    return [moment, [[identifier(number), 'Build key', True,
                      [percent, False, ROLLING_RESET * 1000],
                      [percent, False, WEEKLY_RESET * 1000],
                      [percent, False, MONTHLY_RESET * 1000]]]]


def write_lines(path, lines):
    with open(path, 'wb') as file:
        for line in lines:
            file.write(line)
    path.chmod(0o600)


class UsageHistoryTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.now = BASE
        self.history = None

    def subject(self, name='usage-history.jsonl', *, sample_interval_seconds=0):
        self.history = UsageHistory(self.root / name, clock=lambda: self.now,
                                    sample_interval_seconds=sample_interval_seconds)
        self.addCleanup(self.history.close)
        return self.history

    def restart(self, name='usage-history.jsonl'):
        restarted = UsageHistory(self.root / name, clock=lambda: self.now)
        self.addCleanup(restarted.close)
        return restarted

    def health_subject(self, history):
        config = {
            'profile': str(self.root),
            'gateway_url': 'http://127.0.0.1:8788',
            'local_token_file': str(self.root / 'local-token'),
            'components': {'dashboard': {'command': [
                '/opt/deltarelay/bin/deltarelay', '--opencode-service-file',
                str(self.root / 'opencode-service.json')]}},
        }
        health = SystemHealth(config, threading.Event(), usage_history=history, scope='a' * 32)
        self.addCleanup(health.close)
        return health

    def test_observation_file_is_private_and_survives_restart(self):
        history = self.subject()
        history.observe(observation(account()))
        path = self.root / 'usage-history.jsonl'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(path.read_text().splitlines()), 1)
        self.now += 60
        history.observe(observation(account(percent=(20.0, 5.0, 2.0))))
        restarted = self.restart()
        self.assertFalse(restarted.storage_error)
        result = restarted.query(BASE - 30, BASE + 300, 60)
        self.assertEqual(result['tracking_since'], stamp(BASE))
        self.assertEqual(len(result['accounts']), 1)
        self.assertEqual(result['accounts'][0]['totals']['samples'], 2)
        self.assertEqual(result['accounts'][0]['buckets'][0]['samples'], 1)
        self.assertEqual(result['accounts'][0]['buckets'][1]['samples'], 1)
        self.assertFalse(result['storage_error'])
        self.assertTrue(result['persistent'])

    def test_corruption_is_tolerated_and_flagged(self):
        history = self.subject()
        history.observe(observation(account()))
        path = self.root / 'usage-history.jsonl'
        with open(path, 'a', encoding='utf-8') as file:
            file.write('not json\n[1,2,3]\n[123')
        path.chmod(0o600)
        restarted = self.restart()
        self.assertTrue(restarted.storage_error)
        self.assertEqual(len(restarted.samples), 1)
        result = restarted.query(BASE, BASE + 60, 60)
        self.assertFalse(result['persistent'])
        self.assertTrue(result['storage_error'])
        self.assertEqual(len(result['accounts']), 1)

    def test_deeply_nested_json_is_skipped_and_valid_records_survive(self):
        path = self.root / 'usage-history.jsonl'
        write_lines(path, [
            (json.dumps(stored_record(BASE)) + '\n').encode(),
            b'[' * 100000 + b'0' + b']' * 100000 + b'\n',
            (json.dumps(stored_record(BASE + 60, percent=20.0)) + '\n').encode(),
        ])
        restarted = self.restart()
        self.assertTrue(restarted.storage_error)
        self.assertEqual([moment for moment, _ in restarted.samples], [BASE, BASE + 60])
        again = self.restart()
        self.assertTrue(again.storage_error)
        self.assertEqual([moment for moment, _ in again.samples], [BASE, BASE + 60])

    def test_unbounded_percent_json_is_skipped_and_valid_records_survive(self):
        path = self.root / 'usage-history.jsonl'
        write_lines(path, [
            (json.dumps(stored_record(BASE)) + '\n').encode(),
            (json.dumps(stored_record(BASE + 60, percent=10 ** 400)) + '\n').encode(),
            (json.dumps(stored_record(BASE + 120)) + '\n').encode(),
        ])
        restarted = self.restart()
        self.assertTrue(restarted.storage_error)
        self.assertEqual([moment for moment, _ in restarted.samples], [BASE, BASE + 120])
        again = self.restart()
        self.assertTrue(again.storage_error)
        self.assertEqual([moment for moment, _ in again.samples], [BASE, BASE + 120])

    def test_invalid_utf8_does_not_discard_valid_records(self):
        path = self.root / 'usage-history.jsonl'
        write_lines(path, [
            (json.dumps(stored_record(BASE)) + '\n').encode(),
            b'\xff\n',
            (json.dumps(stored_record(BASE + 60, percent=20.0)) + '\n').encode(),
        ])
        restarted = self.restart()
        self.assertTrue(restarted.storage_error)
        self.assertEqual([moment for moment, _ in restarted.samples], [BASE, BASE + 60])
        result = restarted.query(BASE, BASE + 120, 60)
        self.assertEqual(len(result['accounts']), 1)
        self.assertEqual(result['accounts'][0]['totals']['samples'], 2)
        self.assertTrue(result['storage_error'])
        self.assertFalse(result['persistent'])
        again = self.restart()
        self.assertTrue(again.storage_error)
        self.assertEqual([moment for moment, _ in again.samples], [BASE, BASE + 60])

    def test_unsafe_file_is_not_imported(self):
        history = self.subject()
        history.observe(observation(account()))
        path = self.root / 'usage-history.jsonl'
        path.chmod(0o644)
        restarted = self.restart()
        self.assertTrue(restarted.storage_error)
        self.assertEqual(restarted.samples, [])

    def test_torn_tail_does_not_corrupt_the_next_record(self):
        history = self.subject()
        history.observe(observation(account()))
        path = self.root / 'usage-history.jsonl'
        with open(path, 'a', encoding='utf-8') as file:
            file.write('[')
        restarted = self.restart()
        self.assertTrue(restarted.storage_error)
        self.now += 60
        restarted.observe(observation(account(percent=(20.0, 5.0, 2.0))))
        self.assertEqual(len(restarted.samples), 2)
        again = self.restart()
        self.assertTrue(again.storage_error)
        self.assertEqual(len(again.samples), 2)
        self.assertEqual(again.query(BASE, BASE + 120, 60)['accounts'][0]['totals']['samples'], 2)

    def test_non_regular_store_is_flagged_instead_of_crashing(self):
        path = self.root / 'usage-history.jsonl'
        path.mkdir()
        history = self.restart()
        self.assertTrue(history.storage_error)
        self.assertEqual(history.samples, [])
        history.observe(observation(account()))
        result = history.query(BASE, BASE + 60, 60)
        self.assertEqual(len(result['accounts']), 1)
        self.assertTrue(result['storage_error'])
        self.assertFalse(result['persistent'])

    def test_storage_failure_keeps_samples_in_memory(self):
        history = self.subject()
        history.observe(observation(account()))
        path = self.root / 'usage-history.jsonl'
        path.unlink()
        path.symlink_to(self.root / 'elsewhere')
        self.now += 60
        history.observe(observation(account(percent=(20.0, 5.0, 2.0))))
        self.assertTrue(history.storage_error)
        result = history.query(BASE - 30, BASE + 120, 60)
        self.assertEqual(result['persistent'], False)
        self.assertEqual(result['accounts'][0]['totals']['samples'], 2)

    def test_reset_accounting_live_values_and_rounding(self):
        history = self.subject()
        first = (ROLLING_RESET, WEEKLY_RESET, MONTHLY_RESET)
        advanced = (ROLLING_RESET + 5 * 3600, WEEKLY_RESET, MONTHLY_RESET)
        history.observe(observation(account(percent=(10.0, 10.0, 10.0), resets=first)))
        self.now += 60
        history.observe(observation(account(percent=(15.0, 10.0, 10.0), resets=first)))
        self.now += 60
        history.observe(observation(account(percent=(20.0, 10.0, 10.0), limited=True,
                                            resets=advanced)))
        self.now += 60
        history.observe(observation(account(percent=(12.0, 10.0, 10.0), resets=advanced)))
        self.now += 60
        history.observe(observation(account(percent=(18.0, 10.0, 10.0), resets=advanced)))
        self.now += 60
        history.observe(observation(account(percent=(7.0, 10.0, 10.0),
                                            resets=(advanced[0] + 5 * 3600, WEEKLY_RESET, MONTHLY_RESET))))
        result = history.query(BASE, BASE + 360, 60)
        build = result['accounts'][0]
        rolling = [bucket['rolling'] for bucket in build['buckets']]
        self.assertEqual([point['consumed_percent_x100'] for point in rolling],
                         [0, 500, 2000, 0, 600, 700])
        self.assertEqual(build['totals']['rolling']['consumed_percent_x100'], 3800)
        self.assertEqual([point['level_percent_x100'] for point in rolling],
                         [1000, 1500, 2000, 1200, 1800, 700])
        self.assertTrue(rolling[2]['limited'])
        self.assertFalse(rolling[1]['limited'])
        self.assertEqual(rolling[0]['resets_at'], stamp(first[0]))
        self.assertEqual(rolling[2]['resets_at'], stamp(advanced[0]))
        self.assertEqual(rolling[5]['resets_at'], stamp(advanced[0] + 5 * 3600))
        for point in rolling:
            self.assertIsNotNone(point['resets_at'])
        weekly = [bucket['weekly']['consumed_percent_x100'] for bucket in build['buckets']]
        self.assertEqual(weekly, [0, 0, 0, 0, 0, 0])
        self.assertEqual(build['totals']['weekly']['consumed_percent_x100'], 0)

    def test_delta_rounding_matches_reference(self):
        history = self.subject()
        history.observe(observation(account(percent=(0.0, 0.0, 0.0))))
        self.now += 60
        history.observe(observation(account(percent=(0.125, 0.0, 0.0))))
        result = history.query(BASE, BASE + 120, 60)
        self.assertEqual(result['accounts'][0]['buckets'][1]['rolling']['consumed_percent_x100'], 13)
        self.assertEqual(result['accounts'][0]['buckets'][1]['rolling']['level_percent_x100'], 13)

    def test_timestamp_and_label_helpers(self):
        self.assertEqual(epoch_millis('2026-11-01T10:00:00Z'), BASE * 1000)
        self.assertEqual(epoch_millis('2026-11-01T10:00:00.5Z'), BASE * 1000 + 500)
        self.assertEqual(epoch_millis('2026-11-01T12:00:00+02:00'), BASE * 1000)
        self.assertEqual(epoch_millis('2026-11-01T10:00:00-05:30'), (BASE + 19800) * 1000)
        for value in ('2026-11-01T10:00:00', 'not a time', '', None, 1):
            self.assertIsNone(epoch_millis(value))
        self.assertEqual(clean_label('a\x00b' + 'x' * 100), 'ab' + 'x' * 78)
        self.assertEqual(clean_label('😀' * 100), '😀' * 80)
        self.assertEqual(clean_label(None), '')

    def test_coverage_is_observation_capped_and_clipped_to_the_range(self):
        history = self.subject()
        percent = 0.0
        for offset in (90, 100, 130, 400, 500):
            self.now = BASE + offset
            history.observe(observation(account(percent=(percent, percent, percent))))
            percent += 10.0
        self.now = BASE + 600
        result = history.query(BASE + 100, BASE + 500, 60)
        build = result['accounts'][0]
        self.assertEqual(SAMPLE_SECONDS, 120)
        self.assertEqual([bucket['seconds'] for bucket in build['buckets']],
                         [60, 60, 30, 0, 0, 60, 40])
        self.assertEqual([bucket['samples'] for bucket in build['buckets']],
                         [2, 0, 0, 0, 0, 1, 0])
        self.assertEqual(build['totals']['observed_seconds'], 250)
        self.assertEqual(build['totals']['samples'], 3)
        self.assertEqual([bucket['rolling']['consumed_percent_x100'] for bucket in build['buckets']],
                         [1000, 0, 0, 0, 0, 1000, 0])
        self.assertEqual(build['totals']['rolling']['consumed_percent_x100'], 2000)
        self.assertEqual(build['buckets'][0]['rolling']['level_percent_x100'], 2000)
        self.assertTrue(usage_history_valid(result))

    def test_gaps_are_uncovered_not_zero(self):
        history = self.subject()
        history.observe(observation(account()))
        self.now = BASE + 600
        history.observe(observation(account(percent=(20.0, 5.0, 2.0))))
        result = history.query(BASE, BASE + 720, 60)
        build = result['accounts'][0]
        self.assertEqual([bucket['seconds'] for bucket in build['buckets']], [60, 60] + [0] * 8 + [60, 60])
        self.assertEqual([bucket['samples'] for bucket in build['buckets']], [1] + [0] * 9 + [1, 0])
        self.assertEqual(build['totals']['observed_seconds'], 240)
        self.assertEqual(build['buckets'][5]['rolling']['level_percent_x100'], None)
        self.assertEqual(build['buckets'][5]['rolling']['consumed_percent_x100'], 0)
        self.assertTrue(usage_history_valid(result))

    def test_only_in_range_accounts_are_returned_and_ordered(self):
        history = self.subject()
        self.now = BASE - 120
        history.observe(observation(account(7, 'Gone', True)))
        self.now = BASE
        history.observe(observation(
            account(3, 'Alpha', False),
            account(2, 'Zulu', True),
            account(1, 'Alpha', True),
            account(9, 'Alpha', True),
        ))
        self.now = BASE + 60
        self.assertEqual(len(history.samples), 2)
        result = history.query(BASE, BASE + 120, 60)
        self.assertEqual([(item['label'], item['id'], item['active']) for item in result['accounts']], [
            ('Alpha', identifier(1), True),
            ('Alpha', identifier(9), True),
            ('Zulu', identifier(2), True),
            ('Alpha', identifier(3), False),
        ])
        self.assertTrue(usage_history_valid(result))

    def test_account_cap_and_duplicate_observation_ids(self):
        history = self.subject()
        accounts = [account(1, 'Build key'), account(1, 'Replacement')]
        accounts.extend(account(number, f'Key {number:03d}') for number in range(2, 102))
        history.observe(observation(*accounts))
        result = history.query(BASE, BASE + 60, 60)
        self.assertEqual(len(result['accounts']), MAX_ACCOUNTS)
        self.assertEqual(len(history.samples[0][1]), MAX_ACCOUNTS)
        self.assertNotIn('Replacement', [item['label'] for item in result['accounts']])
        self.assertNotIn(identifier(101), [item['id'] for item in result['accounts']])

    def test_bucket_alignment_final_bucket_and_totals(self):
        history = self.subject()
        for offset in (10, 69, 130, 249):
            self.now = BASE + offset
            history.observe(observation(account(percent=(offset / 10, 5.0, 2.0))))
        self.now = BASE + 300
        result = history.query(BASE + 10, BASE + 250, 60)
        build = result['accounts'][0]
        self.assertEqual([bucket['start'] for bucket in build['buckets']],
                         [stamp(BASE + 10 + index * 60) for index in range(4)])
        self.assertEqual(len(build['buckets']), 4)
        for window in ('rolling', 'weekly', 'monthly'):
            self.assertEqual(build['totals'][window]['consumed_percent_x100'],
                             sum(bucket[window]['consumed_percent_x100'] for bucket in build['buckets']))
        self.assertEqual(build['totals']['observed_seconds'],
                         sum(bucket['seconds'] for bucket in build['buckets']))
        self.assertEqual(build['totals']['samples'], sum(bucket['samples'] for bucket in build['buckets']))
        self.assertEqual(build['totals']['observed_seconds'], 240)
        self.assertTrue(usage_history_valid(result))

    def test_empty_and_not_configured_ranges_are_valid(self):
        history = self.subject()
        history.observe(observation(account()))
        empty = history.query(BASE + 3600, BASE + 7200, 60)
        self.assertEqual(empty['state'], 'ready')
        self.assertEqual(empty['accounts'], [])
        self.assertTrue(usage_history_valid(empty))
        missing = history.query(BASE, BASE + 60, 60, configured=False)
        self.assertEqual(missing['state'], 'not_configured')
        self.assertEqual(missing['accounts'], [])
        self.assertTrue(usage_history_valid(missing))

    def test_query_validation_is_strict_and_bounded(self):
        history = self.subject()
        for arguments in ((10, 20, 0), (20, 10, 10), (0, 3661, 1),
                          (0, 3660 * 86400 + 1, 10 ** 8), (0, 2001, 1)):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                history.query(*arguments)

    def test_at_most_one_sample_per_timestamp_and_backward_clock(self):
        history = self.subject()
        history.observe(observation(account(percent=(10.0, 5.0, 2.0))))
        history.observe(observation(account(percent=(90.0, 50.0, 20.0))))
        self.assertEqual(len(history.samples), 1)
        self.now = BASE - 60
        history.observe(observation(account(percent=(99.0, 99.0, 99.0))))
        self.assertEqual(len(history.samples), 1)
        result = history.query(BASE, BASE + 60, 60)
        self.assertEqual(result['accounts'][0]['buckets'][0]['rolling']['level_percent_x100'], 1000)

    def test_concurrent_observations_are_serialized(self):
        history = self.subject()
        barrier = threading.Barrier(8)

        def record():
            barrier.wait()
            history.observe(observation(account()))

        threads = [threading.Thread(target=record) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(history.samples), 1)
        path = self.root / 'usage-history.jsonl'
        self.assertEqual(len(path.read_text().splitlines()), 1)
        self.assertTrue(usage_history_valid(history.query(BASE, BASE + 60, 60)))

    def test_partial_and_stale_allowances_are_not_new_samples(self):
        stale = account(2, 'Stale key')
        stale['allowance'] = dict(stale['allowance'], stale=True)
        unavailable = account(3, 'Unavailable key', state='unavailable')
        del unavailable['allowance']
        cached = account(5, 'Cached key', state='unavailable')
        incomplete = account(4, 'Incomplete key')
        del incomplete['allowance']['weekly']
        entries = account_entries(observation(account(1), stale, unavailable, cached, incomplete))
        self.assertEqual([item[0] for item in entries], [identifier(1)])
        history = self.subject()
        history.observe(observation(stale, unavailable, cached, incomplete))
        result = history.query(BASE, BASE + 60, 60)
        self.assertEqual(result['accounts'], [])
        self.assertTrue(usage_history_valid(result))

    def test_malformed_outer_observation_is_rejected(self):
        for value in (None, [], 'observation', {'accounts': {}}, {'accounts': 'x'}):
            with self.assertRaises(TypeError):
                account_entries(value)
        self.assertEqual(account_entries({'accounts': None}), [])
        self.assertEqual(account_entries({'accounts': []}), [])

    def test_invalid_explicit_scope_is_rejected(self):
        config = {'profile': str(self.root), 'gateway_url': '',
                  'local_token_file': '', 'components': {}}
        for scope in ('', 'Z' * 32, 'a' * 31):
            with self.assertRaises(ValueError):
                SystemHealth(config, threading.Event(), scope=scope)
        SystemHealth(config, threading.Event(), scope='a' * 32)
        history = UsageHistory(self.root / 'unused-history.jsonl')
        with self.assertRaises(ValueError):
            SystemHealth(config, threading.Event(), usage_history=history)

    def test_scope_helpers_are_consistent(self):
        value = new_scope()
        self.assertTrue(valid_scope(value))
        for invalid in ('', 'Z' * 32, 'a' * 31, None, 1):
            self.assertFalse(valid_scope(invalid))

    def test_reset_beyond_the_storable_bound_is_not_ingested(self):
        boundary = account(resets=(253402300799, WEEKLY_RESET, MONTHLY_RESET))
        self.assertEqual(len(account_entries(observation(boundary))), 1)
        oversized = account()
        oversized['allowance']['rolling']['resets_at'] = '9999-12-31T23:59:59-23:59'
        self.assertEqual(account_entries(observation(oversized)), [])
        history = self.subject()
        history.observe(observation(oversized))
        self.assertEqual(history.samples, [(BASE, [])])
        result = history.query(BASE, BASE + 60, 60)
        self.assertEqual(result['accounts'], [])
        self.assertTrue(usage_history_valid(result))
        restarted = self.restart()
        self.assertFalse(restarted.storage_error)
        self.assertEqual(restarted.samples, [(BASE, [])])

    def test_output_matches_the_shared_contract_fixture_shape(self):
        fixture = json.loads((Path(__file__).resolve().parents[1] /
                              'testdata/contracts/usage-history-v1.json').read_text())
        self.assertTrue(usage_history_valid(fixture))
        keys = lambda value: set(value)
        history = self.subject(sample_interval_seconds=fixture['sample_interval_seconds'])
        for offset in range(0, 3600, 120):
            self.now = BASE + offset
            history.observe(observation(
                account(1, 'Build key', True, percent=(40.0, 3.0, 1.0), limited=True,
                        resets=(BASE + 5400, WEEKLY_RESET, MONTHLY_RESET)),
                account(2, 'Archive key', False, percent=(12.0, 0.5, 0.0),
                        resets=(BASE + 5400, WEEKLY_RESET, MONTHLY_RESET)),
            ))
        self.now = BASE + 3900
        result = history.query(BASE, BASE + 9000, 3600)
        self.assertTrue(usage_history_valid(result))
        self.assertEqual(keys(result), keys(fixture))
        self.assertEqual(keys(result['accounts'][0]), keys(fixture['accounts'][0]))
        self.assertEqual(keys(result['accounts'][0]['buckets'][0]), keys(fixture['accounts'][0]['buckets'][0]))
        self.assertEqual(keys(result['accounts'][0]['buckets'][0]['rolling']),
                         keys(fixture['accounts'][0]['buckets'][0]['rolling']))
        self.assertEqual(keys(result['accounts'][0]['totals']), keys(fixture['accounts'][0]['totals']))
        self.assertEqual(result['sample_seconds'], fixture['sample_seconds'])

    def test_sample_interval_is_exposed_and_validated(self):
        history = self.subject(sample_interval_seconds=3600)
        result = history.query(BASE, BASE + 60, 60)
        self.assertEqual(result['sample_interval_seconds'], 3600)
        self.assertTrue(usage_history_valid(result))
        for interval in (-1, 86401, 1.5, True):
            with self.subTest(interval=interval):
                with self.assertRaises(ValueError):
                    UsageHistory(self.root / 'invalid-interval.jsonl', sample_interval_seconds=interval)

    def test_recorder_is_attached_to_the_existing_usage_refresh(self):
        service = str(self.root / 'opencode-service.json')
        config = {
            'profile': str(self.root),
            'gateway_url': 'http://127.0.0.1:8788',
            'local_token_file': str(self.root / 'local-token'),
            'components': {'dashboard': {'command': [
                '/opt/deltarelay/bin/deltarelay', '--opencode-service-file', service]}},
        }
        history = self.subject()
        health = SystemHealth(config, threading.Event(), usage_history=history,
                              scope='a' * 32)
        self.assertTrue(health.usage_configured)
        self.assertIn('--account-scope', health.commands['usage'])
        self.assertEqual(health.commands['usage'][health.commands['usage'].index('--account-scope') + 1],
                         'a' * 32)
        value = observation(account())
        health.pending['usage'] = finished = threading.Event()
        with patch('supervision.health.run_command',
                   return_value=json.dumps(value).encode()):
            health.refresh('usage', finished)
        self.assertTrue(finished.is_set())
        self.assertEqual(len(history.samples), 1)
        self.assertEqual(history.samples[0][1][0][0], identifier(1))
        self.assertNotIn('cache_keys', json.dumps(history.samples))

    def test_background_sample_uses_the_keys_only_command_and_records_history(self):
        history = self.subject()
        health = self.health_subject(history)
        self.assertIn('--keys-only', health.background_command)
        self.assertNotIn('--keys-only', health.commands['usage'])
        value = observation(account())
        with patch('supervision.health.run_command',
                   return_value=json.dumps(value).encode()) as run:
            finished = health.sample_usage()
            self.assertTrue(finished.wait(2))
        command = run.call_args.args[0]
        self.assertEqual(command, health.background_command)
        self.assertTrue(health.usage_sample_ok())
        self.assertEqual(health.cache['usage']['state'], 'ready')
        self.assertEqual(len(history.samples), 1)
        self.assertEqual(history.samples[0][1][0][0], identifier(1))

    def test_background_sample_joins_an_in_flight_usage_refresh(self):
        history = self.subject()
        health = self.health_subject(history)
        finished = health.pending['usage'] = threading.Event()
        self.addCleanup(finished.set)
        self.assertIs(health.sample_usage(), finished)
        self.assertEqual(history.samples, [])

    def test_background_no_go_keys_is_benign_and_keeps_the_health_cache(self):
        history = self.subject()
        health = self.health_subject(history)
        health.cache['usage'].update(state='ready', value=observation(account()))
        with patch('supervision.health.run_command',
                   return_value=json.dumps({'error': 'go_keys_not_configured'}).encode()):
            finished = health.sample_usage()
            self.assertTrue(finished.wait(2))
        self.assertTrue(health.usage_sample_ok())
        self.assertEqual(health.cache['usage']['state'], 'ready')
        self.assertEqual(health.cache['usage']['value'], observation(account()))
        self.assertEqual(health.next_check['usage'], 0)
        self.assertEqual(history.samples, [])

    def test_background_refresh_failure_marks_the_cache_stale_without_a_sample(self):
        history = self.subject()
        health = self.health_subject(history)
        health.cache['usage'].update(state='ready', value=observation(account()))
        with patch('supervision.health.run_command',
                   return_value=json.dumps({'error': 'usage_unavailable'}).encode()):
            finished = health.sample_usage()
            self.assertTrue(finished.wait(2))
        self.assertFalse(health.usage_sample_ok())
        self.assertEqual(health.cache['usage']['state'], 'stale')
        self.assertEqual(health.cache['usage']['error'], 'usage_unavailable')
        self.assertEqual(history.samples, [])

    def test_sampler_delay_uses_bounded_exponential_backoff(self):
        self.assertEqual(sampler_delay(3600, 0), 3600)
        self.assertEqual(sampler_delay(3600, 1), 60)
        self.assertEqual(sampler_delay(3600, 2), 120)
        self.assertEqual(sampler_delay(3600, 7), 3600)
        self.assertEqual(sampler_delay(120, 1), 60)
        self.assertEqual(sampler_delay(120, 2), 120)

    def test_sampler_runs_on_the_interval_after_success(self):
        class StubHealth:
            def __init__(self):
                self.ok = [False, True]
                self.calls = 0

            def sample_usage(self):
                self.calls += 1
                return None

            def usage_sample_ok(self):
                return self.ok.pop(0)

        delays = []

        def wait(seconds):
            delays.append(seconds)
            return len(delays) == 2

        health = StubHealth()
        sampler = UsageSampler(health, 3600, wait=wait)
        sampler.run()
        self.assertEqual(health.calls, 2)
        self.assertEqual(delays, [60, 3600])

    def test_sampler_close_wakes_the_interval_wait(self):
        class StubHealth:
            def sample_usage(self):
                return None

            def usage_sample_ok(self):
                return True

        sampler = UsageSampler(StubHealth(), 3600)
        sampler.start()
        sampler.close()
        self.assertFalse(sampler.thread)

    def test_active_account_identity_is_a_read_only_projection_of_the_cache(self):
        config = {
            'profile': str(self.root),
            'gateway_url': 'http://127.0.0.1:8788',
            'local_token_file': str(self.root / 'local-token'),
            'components': {'dashboard': {'command': [
                '/opt/deltarelay/bin/deltarelay', '--opencode-service-file',
                str(self.root / 'opencode-service.json')]}},
        }
        health = SystemHealth(config, threading.Event(), scope='a' * 32)
        health.cache['usage']['value'] = observation(
            account(1, 'Build key', True), account(2, 'Saved key', False))
        self.assertEqual(health.active_account_identity(), {
            'id': identifier(1), 'label': 'Build key', 'active': True, 'state': 'unavailable'})
        health.cache['usage']['value'] = observation(account(2, 'Saved key', False))
        self.assertIsNone(health.active_account_identity())
        health.cache['usage']['value'] = observation()
        self.assertIsNone(health.active_account_identity())
        health.cache['usage']['value'] = None
        self.assertIsNone(health.active_account_identity())
        invalid_id = account(3, 'Active key')
        invalid_id['id'] = 'Z' * 32
        health.cache['usage']['value'] = observation(invalid_id)
        self.assertIsNone(health.active_account_identity())
        health.cache['usage']['value'] = observation(account(3, '\x07'))
        self.assertIsNone(health.active_account_identity())
        health.cache['usage']['value'] = observation(account(3, '\x07Build\x00 key'))
        self.assertEqual(health.active_account_identity()['label'], 'Build key')

    def test_huge_percent_does_not_wedge_the_usage_refresh(self):
        service = str(self.root / 'opencode-service.json')
        config = {
            'profile': str(self.root),
            'gateway_url': 'http://127.0.0.1:8788',
            'local_token_file': str(self.root / 'local-token'),
            'components': {'dashboard': {'command': [
                '/opt/deltarelay/bin/deltarelay', '--opencode-service-file', service]}},
        }
        history = self.subject()
        health = SystemHealth(config, threading.Event(), usage_history=history,
                              scope='a' * 32)
        value = observation(account(percent=(10 ** 400, 5.0, 2.0)))
        health.pending['usage'] = finished = threading.Event()
        with patch('supervision.health.run_command',
                   return_value=json.dumps(value).encode()):
            health.refresh('usage', finished)
        self.assertTrue(finished.is_set())
        self.assertNotIn('usage', health.pending)
        self.assertEqual(history.samples, [(BASE, [])])
        self.assertFalse(history.storage_error)
        self.assertEqual(history.query(BASE, BASE + 60, 60)['accounts'], [])

    def test_unconfigured_health_reports_no_usage_collector(self):
        health = SystemHealth({'profile': str(self.root), 'gateway_url': '',
                               'local_token_file': '', 'components': {}}, threading.Event())
        self.assertFalse(health.usage_configured)


class UsageScopeTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_scope_is_private_and_stable_across_restarts(self):
        first = load_scope(self.root)
        second = load_scope(self.root)
        self.assertEqual(first, second)
        self.assertRegex(first, re.compile(r'^[a-f0-9]{32}$'))
        path = self.root / 'usage-scope'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_text(), first)

    def test_missing_scope_with_existing_history_is_rejected(self):
        write_lines(self.root / 'usage-history.jsonl',
                    [(json.dumps(stored_record(BASE)) + '\n').encode()])
        history = UsageHistory(self.root / 'usage-history.jsonl', clock=lambda: BASE)
        create = not any(accounts for _, accounts in history.samples)
        self.assertFalse(create)
        with self.assertRaises(ValueError):
            load_scope(self.root, create=create)
        self.assertFalse((self.root / 'usage-scope').exists())

    def test_missing_scope_is_created_for_console_only_history(self):
        path = self.root / 'usage-history.jsonl'
        write_lines(path, [(json.dumps([BASE, []]) + '\n').encode()])
        history = UsageHistory(path, clock=lambda: BASE)
        create = not any(accounts for _, accounts in history.samples)
        self.assertTrue(create)
        self.assertRegex(load_scope(self.root, create=create), re.compile(r'^[a-f0-9]{32}$'))

    def test_concurrent_scope_creation_produces_one_private_file(self):
        workers = 8
        barrier = threading.Barrier(workers)
        results = []
        errors = []
        lock = threading.Lock()

        def load():
            barrier.wait()
            try:
                value = load_scope(self.root)
            except Exception as error:
                with lock:
                    errors.append(error)
            else:
                with lock:
                    results.append(value)

        threads = [threading.Thread(target=load) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), workers)
        self.assertEqual(len(set(results)), 1)
        self.assertRegex(results[0], re.compile(r'^[a-f0-9]{32}$'))
        self.assertEqual(sorted(item.name for item in self.root.iterdir()), ['usage-scope'])
        path = self.root / 'usage-scope'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_text(), results[0])

    def test_corrupt_scope_fails_instead_of_changing_account_ids(self):
        path = self.root / 'usage-scope'
        path.write_text('Z' * 32)
        path.chmod(0o600)
        with self.assertRaises(ValueError):
            load_scope(self.root)

    def test_empty_scope_fails_closed_without_regenerating(self):
        path = self.root / 'usage-scope'
        path.write_text('')
        path.chmod(0o600)
        with self.assertRaises(ValueError):
            load_scope(self.root)
        self.assertEqual(path.read_text(), '')
        self.assertEqual(sorted(item.name for item in self.root.iterdir()), ['usage-scope'])

    def test_scope_symlink_and_loose_mode_are_rejected(self):
        target = self.root / 'elsewhere'
        target.write_text('a' * 32)
        path = self.root / 'usage-scope'
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            load_scope(self.root)
        path.unlink()
        path.write_text('a' * 32)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            load_scope(self.root)

    def test_non_regular_scope_is_rejected(self):
        (self.root / 'usage-scope').mkdir()
        with self.assertRaises(ValueError):
            load_scope(self.root)


def supervisor_config(root):
    config = {
        'version': 1,
        'profile': str(root),
        'relay_url': 'http://127.0.0.1:8787',
        'gateway_url': 'http://127.0.0.1:8788',
        'components': {},
        **{key: str(root / key) for key in
           ('relay_token_file', 'local_token_file', 'relay_state_file')},
    }
    config['remote'] = {'command': ['/sanitized/provider'],
                        'config_file': str(root / 'provider.json')}
    config['opencode_service_file'] = str(root / 'opencode-service.json')
    return config


class SupervisorScopeTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.control = self.root / 'control'
        self.control.mkdir(mode=0o700)

    def test_supervisor_wires_the_usage_interval_into_history_and_sampler(self):
        config = supervisor_config(self.root)
        config['usage_sample_interval'] = 120
        subject = control.Supervisor(config)
        self.addCleanup(subject.close)
        self.assertEqual(subject.usage_history.sample_interval_seconds, 120)
        with patch.object(subject.system_health, 'start_sampling') as start:
            subject.start_usage_sampling()
        start.assert_called_once_with(120)

    def test_supervisor_disables_background_sampling_at_zero(self):
        config = supervisor_config(self.root)
        config['usage_sample_interval'] = 0
        subject = control.Supervisor(config)
        self.addCleanup(subject.close)
        with patch.object(subject.system_health, 'start_sampling') as start:
            subject.start_usage_sampling()
        start.assert_not_called()

    def test_supervisor_background_sampler_records_without_a_health_read(self):
        config = supervisor_config(self.root)
        config['usage_sample_interval'] = 60
        subject = control.Supervisor(config)
        self.addCleanup(subject.close)
        with patch('supervision.health.run_command',
                   return_value=json.dumps(observation(account())).encode()):
            subject.start_usage_sampling()
            deadline = time.monotonic() + 2
            while not subject.usage_history.samples and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(len(subject.usage_history.samples), 1)
        self.assertEqual(subject.usage_history.samples[0][1][0][0], identifier(1))

    def test_supervisor_refuses_to_rekey_existing_history_without_scope(self):
        write_lines(self.control / 'usage-history.jsonl',
                    [(json.dumps(stored_record(BASE)) + '\n').encode()])
        with self.assertRaises(control.ControlError) as caught:
            control.Supervisor(supervisor_config(self.root))
        self.assertEqual(str(caught.exception), 'invalid_usage_scope')
        self.assertFalse((self.control / 'usage-scope').exists())
        self.assertIn('refusing to re-key stored accounts',
                      (self.control / 'activity.jsonl').read_text())

    def test_supervisor_refuses_to_create_a_scope_for_unreadable_history(self):
        path = self.control / 'usage-history.jsonl'
        write_lines(path, [(json.dumps(stored_record(BASE)) + '\n').encode()])
        path.chmod(0o644)
        with self.assertRaises(control.ControlError) as caught:
            control.Supervisor(supervisor_config(self.root))
        self.assertEqual(str(caught.exception), 'invalid_usage_scope')
        self.assertFalse((self.control / 'usage-scope').exists())
        self.assertIn('could not be inspected',
                      (self.control / 'activity.jsonl').read_text())

    def test_supervisor_logs_a_corrupt_scope_without_history(self):
        path = self.control / 'usage-scope'
        path.write_text('Z' * 32)
        path.chmod(0o600)
        with self.assertRaises(control.ControlError) as caught:
            control.Supervisor(supervisor_config(self.root))
        self.assertEqual(str(caught.exception), 'invalid_usage_scope')
        self.assertIn('scope is unavailable or invalid',
                      (self.control / 'activity.jsonl').read_text())

    def test_supervisor_reuses_the_persisted_scope_after_a_restart(self):
        write_lines(self.control / 'usage-history.jsonl',
                    [(json.dumps([BASE, []]) + '\n').encode()])
        first = control.Supervisor(supervisor_config(self.root))
        try:
            scope = first.usage_scope
        finally:
            first.close()
        self.assertRegex(scope, re.compile(r'^[a-f0-9]{32}$'))
        second = control.Supervisor(supervisor_config(self.root))
        try:
            self.assertEqual(second.usage_scope, scope)
            command = second.system_health.commands['usage']
            self.assertEqual(command[command.index('--account-scope') + 1], scope)
            self.assertIs(second.system_health.usage_history, second.usage_history)
        finally:
            second.close()

    def test_system_status_projects_the_cached_active_account_without_a_fetch(self):
        subject = control.Supervisor(supervisor_config(self.root))
        self.addCleanup(subject.close)
        with patch('supervision.health.run_command') as run:
            self.assertNotIn('go_accounts', subject.system_status())
            subject.system_health.cache['usage']['value'] = observation(
                account(1, 'Build key', True), account(2, 'Saved key', False))
            status = subject.system_status()
            invalid_id = account(3, 'Active key')
            invalid_id['id'] = 'Z' * 32
            subject.system_health.cache['usage']['value'] = observation(invalid_id)
            self.assertNotIn('go_accounts', subject.system_status())
        run.assert_not_called()
        self.assertEqual(status['go_accounts'], [{
            'id': identifier(1), 'label': 'Build key', 'active': True, 'state': 'unavailable'}])


class UsageHistoryRouteTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.now = BASE
        self.history = UsageHistory(self.root / 'usage-history.jsonl', clock=lambda: self.now)
        self.addCleanup(self.history.close)
        self.history.observe(observation(account()))

    def serve(self, configured=True):
        subject = type('Subject', (), {})()
        subject.usage_history = self.history
        subject.system_health = type('Health', (), {'usage_configured': configured})()
        path = self.root / 's'
        if len(str(path)) >= 104:
            self.skipTest('temporary directory exceeds Unix socket path limit')
        server = Server(str(path), Handler)
        server.supervisor = subject
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return path

    def test_route_returns_the_bounded_aggregate(self):
        path = self.serve()
        status, value = control_request(path, 'GET', f'/usage-history?start={BASE}&end={BASE + 120}&bucket=60')
        self.assertEqual(status, 200)
        self.assertTrue(usage_history_valid(value))
        self.assertEqual(len(value['accounts']), 1)

    def test_route_rejects_non_canonical_queries(self):
        path = self.serve()
        for query in ('', 'start=1&end=2', 'start=2&end=1&bucket=1',
                      'start=1&end=2&bucket=0', 'start=1&end=2&bucket=1&extra=1',
                      'start=1&end=2&bucket=1&bucket=1', 'start=-1&end=2&bucket=1',
                      'start=0&end=3661&bucket=1'):
            with self.subTest(query=query):
                status, value = control_request(path, 'GET', '/usage-history?' + query)
                self.assertEqual((status, value), (400, {'error': 'invalid_request'}))

    def test_not_configured_is_still_a_valid_response(self):
        path = self.serve(configured=False)
        status, value = control_request(path, 'GET', f'/usage-history?start={BASE}&end={BASE + 60}&bucket=60')
        self.assertEqual(status, 200)
        self.assertEqual(value['state'], 'not_configured')
        self.assertEqual(value['accounts'], [])
        self.assertTrue(usage_history_valid(value))


if __name__ == '__main__':
    unittest.main()
