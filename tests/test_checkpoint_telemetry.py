"""Checkpoint telemetry never changes delivery or persistence semantics."""
import asyncio
from contextlib import redirect_stderr
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import broker
import message_store
import retention
import route_store
from support import RunningBroker


class CheckpointTelemetryTests(unittest.TestCase):
    def test_private_broker_ping_reports_updated_save_metrics(self):
        with RunningBroker() as running:
            running.register_pair()
            before = running.call('ping')
            self.assertGreaterEqual(before['checkpoint_last_save_seconds'], 0)
            self.assertGreaterEqual(before['checkpoint_max_save_seconds'],
                                    before['checkpoint_last_save_seconds'])
            self.assertEqual(before['checkpoint_bytes'],
                             (Path(running.state_dir) / 'correspondence.json').stat().st_size)
            sent = running.call('send', project='demo', sender='alpha', recipient='beta',
                                key='telemetry', body='Question')
            after = running.call('ping')
            self.assertGreater(after['checkpoint_bytes'], before['checkpoint_bytes'])
            self.assertGreaterEqual(after['checkpoint_max_save_seconds'],
                                    before['checkpoint_max_save_seconds'])
            self.assertEqual(running.call('show', id=sent['id'])['state'], 'pending')

    def test_slow_save_logs_once_and_max_survives_a_faster_save(self):
        with tempfile.TemporaryDirectory(prefix='ab-telemetry-', dir='/tmp') as root:
            store = route_store.RouteStore(Path(root) / 'state')
            self.addCleanup(store.close)
            state = broker.State(store=store)
            output = io.StringIO()
            write = message_store.atomic_write
            delayed = False

            def slow_write(*args, **kwargs):
                nonlocal delayed
                if not delayed:
                    delayed = True
                    time.sleep(1.05)
                return write(*args, **kwargs)

            with redirect_stderr(output), patch.object(message_store, 'atomic_write', slow_write):
                state.correspondence.save(state)
            slow = state.action({'op': 'ping'})
            self.assertGreaterEqual(slow['checkpoint_last_save_seconds'], 1)
            log, = output.getvalue().splitlines()
            record = json.loads(log)
            self.assertEqual(record['event'], 'checkpoint_save_slow')
            self.assertEqual(record['duration_seconds'], slow['checkpoint_last_save_seconds'])
            self.assertEqual(record['bytes'], slow['checkpoint_bytes'])
            self.assertEqual(record['retained_count'], 0)
            self.assertEqual(set(record), {'event', 'timestamp', 'duration_seconds',
                                           'thread_cpu_seconds', 'bytes', 'retained_count',
                                           'outcome', 'stages_seconds'})
            self.assertEqual(datetime.fromisoformat(record['timestamp']).utcoffset(), timedelta(0))
            self.assertEqual(record['outcome'], 'saved')
            self.assertIsInstance(record['thread_cpu_seconds'], float)
            self.assertGreaterEqual(record['thread_cpu_seconds'], 0)
            stages = record['stages_seconds']
            self.assertEqual(set(stages), {'validation_serialize', 'manifest', 'payload'})
            timings = [stages['validation_serialize']]
            for file_stage in ('manifest', 'payload'):
                self.assertEqual(set(stages[file_stage]),
                                 {'write', 'fsync', 'fullfsync', 'rename', 'directory_sync'})
                timings.extend(stages[file_stage].values())
            for seconds in timings:
                self.assertIsInstance(seconds, float)
                self.assertGreaterEqual(seconds, 0)
                self.assertLessEqual(seconds, record['duration_seconds'])
            with redirect_stderr(io.StringIO()):
                state.correspondence.save(state)
            fast = state.action({'op': 'ping'})
            self.assertLess(fast['checkpoint_last_save_seconds'], slow['checkpoint_last_save_seconds'])
            self.assertEqual(fast['checkpoint_max_save_seconds'], slow['checkpoint_max_save_seconds'])

    def test_failed_save_keeps_size_and_records_duration_without_acknowledging(self):
        with tempfile.TemporaryDirectory(prefix='ab-telemetry-', dir='/tmp') as root:
            store = route_store.RouteStore(Path(root) / 'state')
            self.addCleanup(store.close)
            state = broker.State(store=store)
            for name in ('alpha', 'beta'):
                state.action(dict(op='register', project='demo', name=name,
                                  cwd=root, transport='realtime'))
            before = state.action({'op': 'ping'})
            with patch.object(message_store, 'atomic_write', side_effect=OSError('fixture failure')):
                with self.assertRaisesRegex(OSError, 'fixture failure'):
                    state.action(dict(op='send', project='demo', sender='alpha',
                                      recipient='beta', key='failed', body='Question'))
            after = state.action({'op': 'ping'})
            self.assertEqual(after['messages'], 0)
            self.assertEqual(after['checkpoint_bytes'], before['checkpoint_bytes'])
            self.assertGreaterEqual(after['checkpoint_last_save_seconds'], 0)


class ChangedRecordValidationTests(unittest.TestCase):
    """A save validates only new or changed records and writes the same bytes (#407)."""

    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix='ab-incremental-', dir='/tmp')
        self.addCleanup(root.cleanup)
        store = route_store.RouteStore(Path(root.name) / 'state')
        self.addCleanup(store.close)
        self.state = broker.State(store=store)
        for name in ('alpha', 'beta'):
            self.state.action(dict(op='register', project='demo', name=name, transport='realtime', cwd='/tmp'))
        self.sent = [self.state.action(dict(op='send', project='demo', sender='alpha', recipient='beta',
                                            key=f'k{i}', body=f'Question {i} \u2014 \uc9c8\ubb38', one_way=i == 2))
                     for i in range(3)]
        self.store = self.state.correspondence
        self.first = self.state.messages[self.sent[0]['id']]

    def assert_full_bytes(self):
        data, index, count = self.store._encode_checkpoint(self.state)
        fresh = message_store.MessageStore(self.store.path.parent, 2048)
        self.assertEqual((data, index, count), fresh._encode_checkpoint(self.state))
        self.assertEqual(data, message_store.encoded(json.loads(data)))
        return data

    def compact(self, message):
        since = time.time() - 2 * retention.BODY_TTL
        message.update(state='done', completed_at=since)
        mid = message['id']
        self.state.compact_messages[mid] = retention.compact_message(
            self.state.messages.pop(mid), time.time(), since)

    def test_only_the_changed_message_is_validated_again(self):
        self.assert_full_bytes()
        self.first['acknowledged_at'] = '2026-12-28T00:00:00+00:00'
        with (patch.object(message_store, 'message_record', wraps=message_store.message_record) as messages,
              patch.object(message_store, 'intent_record', wraps=message_store.intent_record) as intents):
            self.store._encode_checkpoint(self.state)
        self.assertEqual([call.args[0]['id'] for call in messages.call_args_list], [self.first['id']])
        intents.assert_not_called()
        self.assertIn(b'2026-12-28T00:00:00', self.assert_full_bytes())

    def test_bytes_match_a_full_save_after_edits_compaction_and_removal(self):
        self.assert_full_bytes()
        self.compact(self.first)
        self.assertEqual(json.loads(self.assert_full_bytes())['version'], 2)
        mid = self.sent[1]['id']
        del self.state.messages[mid]
        data = json.loads(self.assert_full_bytes())
        self.assertEqual((len(data['messages']), len(data['compact']), len(data['keys'])), (1, 1, 2))
        self.assertNotIn(mid, self.store.validated['messages'])
        self.assertNotIn('k1', self.store.validated['keys'])

    def test_invalid_change_is_refused_after_a_valid_save(self):
        self.compact(self.state.messages[self.sent[1]['id']])
        self.assert_full_bytes()
        intent = self.state.keys['k0'][0]
        compact = self.state.compact_messages[self.sent[1]['id']]
        for record, field, value in ((self.first, 'state', 'invented'), (self.first, 'body', ''),
                                     (self.first['route'], 'cwd', 'relative'), (intent, 'body', 7),
                                     (compact, 'body_chars', 0)):
            with self.subTest(field=field):
                valid = record[field]
                record[field] = value
                for _ in range(2):  # A refused record is never remembered.
                    with self.assertRaises(ValueError):
                        self.store._encode_checkpoint(self.state)
                record[field] = valid
                self.assert_full_bytes()

    def test_type_only_change_is_validated_again(self):
        # Equal under ==, but only the boolean is a valid flag.
        self.first['one_way'] = False
        self.assert_full_bytes()
        self.first['one_way'] = 0
        with self.assertRaises(ValueError):
            self.store._encode_checkpoint(self.state)

    def test_failed_write_does_not_hide_the_next_change(self):
        with patch.object(message_store, 'atomic_write', side_effect=OSError('disk')):
            with self.assertRaises(OSError):
                self.state.action(dict(op='ack', id=self.first['id'], state='received'))
        self.assertEqual(self.state.messages[self.first['id']]['state'], 'pending')
        self.assert_full_bytes()
        self.store.save(self.state)
        saved = json.loads(self.store.path.read_bytes())
        self.assertEqual(saved['messages'][0]['state'], 'pending')

    def test_worker_thread_saves_share_the_validated_records(self):
        async def send(key):
            await self.state.action_async(dict(op='send', project='demo', sender='alpha', recipient='beta',
                                               key=key, body='Question'))

        asyncio.run(send('warm'))
        with patch.object(message_store, 'message_record', wraps=message_store.message_record) as messages:
            asyncio.run(send('last'))
        self.assertEqual(messages.call_count, 1)
        self.assertEqual(self.store.path.read_bytes(), self.assert_full_bytes())


if __name__ == '__main__':
    unittest.main()
