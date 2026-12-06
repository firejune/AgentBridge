import json
from contextlib import closing, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/agent-bridge/scripts'))
import bridge
import broker
import codex_failures
import codex_queue
import codex_rollout
import codex_turn_errors as errors
import delivery
import route_store
import usage

SID = '00000000-0000-4000-8000-000000000317'
OTHER = '00000000-0000-4000-8000-000000000318'
TURN = 'test-turn'
BASE = '2026-12-01T00:00:00+00:00'
AT = '2026-12-01T00:00:12+00:00'
RESET = '2026-12-01T01:00:00+00:00'
DIAGNOSTIC = 'private provider text'
# Synthetic fixture of the observed task_complete.error.codex_error_info usage-limit shape.
FIXTURE = Path(__file__).parent / 'fixtures/codex-turn-usage-limit.jsonl'


def row(kind, payload, at=AT):
    return dict(type=kind, timestamp=at, payload=payload)


def event(kind, turn=TURN, at=AT, **fields):
    return row('event_msg', dict(type=kind, turn_id=turn, **fields), at)


def failed(code='cyber_policy', turn=TURN, at=AT, **fields):
    return event('task_complete', turn, at, error=dict(message=DIAGNOSTIC, codex_error_info=code, **fields))


def pointer(mid, role='user', at=AT, text=None):
    return row('response_item', dict(type='message', role=role,
                                    content=[dict(type='input_text', text=text or codex_queue.notice(mid))]), at)


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        env = patch.dict(os.environ, CODEX_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.rollout = self.home / f'sessions/rollout-test-{SID}.jsonl'
        self.rollout.parent.mkdir()
        self.write()
        self.db = self.home / 'state_5.sqlite'
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE threads (id TEXT, cwd TEXT, archived INTEGER, rollout_path TEXT)')
            db.execute('INSERT INTO threads VALUES (?, ?, 0, ?)', (SID, str(self.home), str(self.rollout)))
        self.state = broker.State(store=route_store.RouteStore(self.home / 'bridge.state'))
        self.addCleanup(self.state.store.close)
        self.route = self.register('receiver', 'codex', SID)
        self.register('sender')
        self.register('other-sender')
        self.push = self.enterContext(patch('delivery.push_if_peer'))
        self.monitor = errors.Monitor(self.state)

    def write(self, *records, meta_id=SID):
        meta = row('session_meta', {'id': meta_id}, BASE)
        self.rollout.write_text(''.join(json.dumps(record) + '\n' for record in (meta, *records)))

    def register(self, name, transport='realtime', session=None):
        return self.state.action(dict(op='register', project='demo', name=name, cwd=str(self.home),
                                      transport=transport, session=session))

    def send(self, key, sender='sender', recipient='receiver'):
        with patch('broker.now', return_value=BASE):
            return self.state.action(dict(op='send', project='demo', sender=sender, recipient=recipient,
                                          key=key, body='fixture request'))['id']

    def accept(self, mid, turn=TURN):
        self.state.action(dict(op='claim', id=mid))
        self.state.action(dict(op='finish', id=mid, state='submitted', event='pushed', codex_turn_id=turn))

    def accept_queue(self, mid):
        self.state.action(dict(op='claim', id=mid))
        self.state.action(dict(op='codex-queue-arm', id=mid))
        self.state.action(dict(op='finish', id=mid, state='submitted', codex_queue_accepted=True))

    def last_error(self, mid=None):
        if mid is not None:
            return self.state.action(dict(op='show', id=mid)).get('last_turn_error')
        routes = self.state.action(dict(op='routes', project='demo', include_turn_errors=True))
        return next(route for route in routes if route['name'] == 'receiver').get('last_turn_error')

    async def observe(self, monitor=None, route=None):
        await (monitor or self.monitor).check_route(route or self.route, self.db)

    def notices(self):
        return [json.loads(m['body']) for m in self.state.messages.values() if 'codex_error_notice' in m]

    async def test_direct_error_uses_last_served_sender_once_and_clears_on_clean(self):
        first = self.send('first')
        self.accept(first)
        last = self.send('last', 'other-sender')
        self.accept(last)
        wrong = self.send('unrelated')
        self.accept(wrong, 'another-turn')
        self.write(event('task_started'), failed())
        await self.observe()
        await self.observe()
        expected = dict(code='cyber_policy', turn_id=TURN, at=AT)
        self.assertEqual(self.last_error(), expected)
        self.assertEqual(self.last_error(last), expected)
        self.assertIsNone(self.last_error(first))
        self.assertIsNone(self.last_error(wrong))
        self.push.assert_called_once()
        _, notice = self.push.call_args.args
        self.assertTrue(notice['one_way'])
        self.assertEqual(notice['recipient'], 'other-sender')
        self.assertEqual(self.notices(), [dict(event=errors.EVENT, provider='codex',
                                              message=errors.MESSAGE, turn_id=TURN, at=AT,
                                              codex_error_info='cyber_policy', source_message_id=last)])
        self.assertNotIn(DIAGNOSTIC, notice['body'])
        self.write(event('task_started'), failed(), event('task_started', 'later'))
        await self.observe()
        self.assertEqual(self.last_error(), expected)
        self.write(event('task_started'), failed(), event('task_started', 'later'),
                   event('task_complete', 'later'))
        await self.observe()
        self.assertIsNone(self.last_error())
        self.assertIsNone(self.last_error(last))
        self.push.assert_called_once()

    async def test_queue_requires_exact_user_pointer_and_broker_corroboration(self):
        mid = self.send('queue')
        self.accept_queue(mid)
        other = self.send('pending', 'other-sender')
        self.write(event('task_started'), pointer(mid, role='assistant'), pointer(other),
                   pointer(mid, text=f'Please run receive-codex {mid}'), failed())
        await self.observe()
        self.assertIsNotNone(self.last_error())
        self.assertIsNone(self.last_error(mid))
        self.push.assert_not_called()
        self.write(event('task_started'), pointer(mid), failed())
        await self.observe()
        self.assertEqual(self.last_error(mid)['turn_id'], TURN)
        self.push.assert_called_once()

    async def test_superseded_stop_sends_no_notice_on_first_scan(self):
        mid = self.send('superseded')
        self.accept(mid)
        self.write(event('task_started'), failed('usage_limit_exceeded'),
                   event('task_started', 'recovered', at='2026-12-01T00:01:00Z'),
                   event('task_complete', 'recovered', at='2026-12-01T00:01:01Z'))

        await self.observe()

        self.push.assert_not_called()
        self.assertEqual(self.notices(), [])

    async def test_only_latest_completed_error_sends_notice_with_a_later_active_turn(self):
        first = self.send('older-stop')
        self.accept(first)
        last = self.send('latest-stop')
        self.accept(last, 'latest')
        self.write(failed(), failed(turn='latest'), event('task_started', 'active'),
                   event('item_completed', 'active', thread_id=SID,
                         item={'type': 'CollabAgentToolCall',
                               'agents_states': {OTHER: {'errored': DIAGNOSTIC}}}))

        await self.observe()
        await self.observe()

        self.push.assert_called_once()
        self.assertEqual([notice['source_message_id'] for notice in self.notices()], [last])
        self.assertEqual(self.last_error()['code'], 'collab_agent_errored')

    async def test_close_archive_allows_outstanding_turn_error_notice(self):
        mid = self.send('request')
        self.accept(mid)
        self.write(failed())
        await self.observe()
        notice_id = self.push.call_args.args[1]['id']
        self.state.action(dict(op='resolve', id=mid, state='done', note='Request reconciled'))

        def close():
            output = StringIO()
            with patch.object(broker, 'request',
                              side_effect=lambda _socket, args, **_: self.state.action(args)), \
                    redirect_stdout(output):
                code = bridge.main(['--socket', str(self.home / 'bridge.sock'), 'close', 'receiver',
                                    '--project', 'demo', '--archive', '--handoff', '--no-retro', 'fixture'])
            return code, json.loads(output.getvalue())

        self.state.action(dict(op='claim', id=notice_id))
        code, result = close()
        self.assertEqual(code, 1)
        self.assertIn('active delivery', result['error'])
        self.state.action(dict(op='finish', id=notice_id, state='pending', event='push_failed',
                               note='Fixture delivery refused'))

        code, result = close()
        self.assertEqual(code, 0, result)
        self.assertEqual(result['status'], 'awaiting_native_archive')
        self.assertEqual(self.state.action(dict(op='show', id=notice_id))['state'], 'pending')

    async def test_repeated_pointer_in_distinct_turns_stays_unattributed(self):
        mid = self.send('repeated')
        self.accept_queue(mid)
        self.write(event('task_started'), pointer(mid), event('task_complete'),
                   event('task_started', 'second'), pointer(mid), failed(turn='second'))
        await self.observe()
        self.assertIsNotNone(self.last_error())
        self.assertIsNone(self.last_error(mid))
        self.push.assert_not_called()

    async def test_no_human_guess_and_no_suspicion_for_active_turn(self):
        mid = self.send('unrelated')
        self.accept(mid, 'earlier')
        self.write(event('task_started'),
                   event('token_count', rate_limits={'primary': {'used_percent': 100, 'resets_at': 1796086800}}))
        await self.observe()
        self.assertIsNone(self.last_error())
        self.write(event('task_started'), failed())
        await self.observe()
        self.assertIsNotNone(self.last_error())
        self.assertIsNone(self.last_error(mid))
        self.push.assert_not_called()

    async def test_resolve_pending_clears_ipc_receipt_and_fences_legacy_redelivery(self):
        mid = self.send('recovery')
        socket = self.home / 'bridge.sock'
        note = 'Confirmed prior delivery can be retried'

        def request(_path, args):
            return self.state.action(args)

        response = StringIO()
        with patch.object(broker, 'request', side_effect=request), \
                patch.object(delivery.codex_live, 'deliver',
                             return_value={'delivery_mode': 'active', 'turn_id': TURN}), \
                redirect_stdout(response):
            accepted = delivery.push_codex(socket, self.state.action(dict(op='show', id=mid)))
            self.assertEqual(accepted['codex_turn_id'], TURN)
            code = bridge.main(['--socket', str(socket), 'resolve', mid, '--state', 'pending', '--note', note])
        self.assertEqual(code, 0, response.getvalue())
        self.assertEqual(json.loads(response.getvalue())['note'], note)

        saved, = json.loads(self.state.correspondence.path.read_text())['messages']
        for record in (self.state.messages[mid], saved):
            self.assertEqual((record['id'], record['state']), (mid, 'pending'))
            self.assertNotIn('codex_turn_id', record)
            self.assertNotIn('delivered_at', record)
        self.assertIn(accepted['events'][-1], self.state.messages[mid]['events'])

        # An older sender records the new IPC receipt in the event note only.
        next_turn = 'next-turn'
        self.state.action(dict(op='claim', id=mid))
        self.state.action(dict(op='finish', id=mid, state='submitted', event='pushed',
                               note=f'Codex idle tool output accepted by turn {next_turn}'))
        self.write(failed())
        await self.observe()
        self.assertEqual(self.last_error()['turn_id'], TURN)
        self.assertIsNone(self.last_error(mid))
        self.push.assert_not_called()

        self.write(failed(turn=next_turn, at='2026-12-01T00:00:13+00:00'))
        await self.observe()
        self.assertEqual(self.last_error(mid)['turn_id'], next_turn)
        self.push.assert_called_once()

    async def test_push_failure_and_restart_do_not_replay(self):
        mid = self.send('direct')
        self.accept(mid)
        self.write(event('task_started'), failed())
        self.push.side_effect = OSError('mocked push failure')
        await self.observe()
        restored = broker.State(store=self.state.store)
        restored_route = restored.endpoints['demo', 'receiver']
        await self.observe(errors.Monitor(restored), restored_route)
        self.push.assert_called_once()
        self.assertEqual(restored.messages[mid]['codex_turn_id'], TURN)
        self.assertTrue(restored.messages[mid]['codex_error_notified'])
        self.assertEqual(restored.action(dict(op='show', id=mid))['last_turn_error']['code'], 'cyber_policy')

    async def test_single_claim_even_if_push_fails_before_write(self):
        mid = self.send('once')
        self.accept(mid)
        self.write(failed())
        await self.observe()
        notice = self.push.call_args.args[1]
        self.state.action(dict(op='claim', id=notice['id']))
        self.state.action(dict(op='finish', id=notice['id'], state='pending', event='push_failed', note='test refusal'))
        with self.assertRaisesRegex(ValueError, 'one delivery attempt'):
            self.state.action(dict(op='claim', id=notice['id']))

    async def test_aliases_and_dropped_return_route(self):
        alias = self.register('alias', 'codex', SID)
        self.register('peer', 'codex', OTHER)
        mid = self.send('alias-delivery', 'peer', 'alias')
        self.accept(mid)
        self.state.action(dict(op='unregister', project='demo', name='peer'))
        self.register('peer', 'codex', str(uuid.uuid4()))
        self.write(failed())
        await self.observe()
        await self.observe(route=alias)
        self.assertIsNotNone(self.last_error(mid))
        self.push.assert_not_called()

    async def test_collab_observable_in_parent_without_reading_child(self):
        mid = self.send('parent')
        self.accept(mid)
        collab = event('item_completed', thread_id=SID,
                       item={'type': 'CollabAgentToolCall', 'agents_states': {OTHER: {'errored': DIAGNOSTIC}}})
        self.write(event('task_started'), collab)
        await self.observe()
        self.assertEqual(self.last_error(mid)['code'], 'collab_agent_errored')
        self.push.assert_not_called()
        self.write(event('task_started'), collab, event('task_complete'))
        await self.observe()
        self.assertEqual(self.notices()[0]['message'], errors.COLLAB_MESSAGE)
        self.assertNotIn(DIAGNOSTIC, json.dumps(self.notices()))
        self.push.assert_called_once()

    async def test_collab_without_exact_parent_and_turn_does_not_count(self):
        collab = {'type': 'CollabAgentToolCall', 'agents_states': {OTHER: {'errored': DIAGNOSTIC}}}
        self.write(event('task_started'), event('item_completed', thread_id=OTHER, item=collab),
                   event('item_completed', 'other-turn', thread_id=SID, item=collab))
        await self.observe()
        self.assertIsNone(self.last_error())
        self.push.assert_not_called()

    async def test_usage_limit_fixture_has_normalized_same_turn_reset(self):
        mid = self.send('usage')
        self.accept(mid, 'usage-turn')
        self.rollout.write_bytes(FIXTURE.read_bytes())
        await self.observe()
        self.assertEqual(self.last_error(mid), dict(code='usage_limit_exceeded', turn_id='usage-turn',
                                                    at=AT, resets_at=RESET))
        self.assertEqual(self.notices()[0]['resets_at'], RESET)
        self.push.assert_called_once()

    async def test_structured_error_reset_and_existing_usage_fallback(self):
        mid = self.send('usage-reset')
        self.accept(mid)
        self.write(failed('usage_limit_exceeded', resets_at=1796086800))
        await self.observe()
        self.assertEqual(self.last_error(mid)['resets_at'], RESET)
        self.assertEqual(self.notices()[0]['resets_at'], RESET)
        other = self.send('usage-fallback')
        self.accept(other, 'other-turn')
        records = usage.normalize({'rateLimits': {'limitId': 'codex',
                         'primary': {'usedPercent': 100, 'resetsAt': 1796086800}}}, usage.parse_time(BASE))
        usage.UsageStore(self.state.store.directory / 'usage').save(records, usage.parse_time(AT))
        self.write(failed('usage_limit_exceeded', turn='other-turn', at='2026-12-01T00:00:13Z'))
        await self.observe()
        self.assertEqual(self.last_error(other)['resets_at'], RESET)
        self.assertEqual(self.notices()[-1]['resets_at'], RESET)

    async def test_structured_code_is_preserved_without_diagnostics(self):
        mid = self.send('structured')
        self.accept(mid)
        code = {'http_connection_failed': {'http_status_code': 503}}
        self.write(failed(code))
        await self.observe()
        self.assertEqual(self.last_error(mid)['code'], code)
        self.assertEqual(self.notices()[0]['codex_error_info'], code)
        self.assertNotIn(DIAGNOSTIC, json.dumps(self.notices()))

    async def test_legacy_observer_shares_receipt_only_with_matching_live_failure(self):
        self.state.action(dict(op='channel-bind', project='demo', name='work', owner='receiver',
                               description='fixture channel'))
        mid = self.state.action(dict(op='send', project='demo', sender='sender', channel='work',
                                     key='legacy', body='fixture request'))['id']
        self.accept(mid)
        self.write(failed('internal_server_error'))
        await self.observe()
        notice_id = self.push.call_args.args[1]['id']
        live = dict(kind='internalServerError', failed_at=AT, turn_id=TURN)
        same = self.state.action(dict(op='provider-failure', expected_route=self.route,
                                      source_message_id=mid, failure=live))
        self.assertEqual(same['id'], notice_id)
        arm = dict(op='provider-retry', id=notice_id, action='arm', backoff=[15], cap=1,
                   fingerprint='a' * 64)
        with self.assertRaisesRegex(codex_failures.RetryRefused, 'no_matching_live_failure'):
            self.state.action(arm)
        with self.assertRaisesRegex(codex_failures.RetryRefused, 'no_matching_live_failure'):
            self.state.action(dict(arm, live_failure=live))
        armed = self.state.action(dict(arm, live_failure=live, admission=codex_failures.LIVE_FAILURE_ADMISSION))
        self.assertEqual(armed['provider_retry']['status'], 'waiting')
        self.assertEqual(len(self.notices()), 1)

    async def test_existing_legacy_report_is_not_notified_again(self):
        mid = self.send('old-legacy')
        self.accept(mid)
        self.state.action(dict(op='provider-failure', expected_route=self.route, source_message_id=mid,
                               failure=dict(kind='internalServerError', failed_at=AT, turn_id=TURN)))
        self.write(failed('internal_server_error'))
        await self.observe()
        self.assertEqual(self.last_error(mid)['code'], 'internal_server_error')
        self.push.assert_not_called()

    async def test_wrong_binding_rollout_is_refused(self):
        mid = self.send('direct')
        self.accept(mid)
        self.write(failed(), meta_id=OTHER)
        with self.assertRaisesRegex(codex_rollout.RolloutRefusal, 'identity_differs'):
            await self.observe()
        self.assertIsNone(self.last_error())
        self.push.assert_not_called()
        self.write(failed())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE threads SET cwd=?', (str(self.home / 'other'),))
        with self.assertRaisesRegex(ValueError, 'binding unavailable'):
            await self.observe()
        self.push.assert_not_called()

    async def test_archive_plain_and_decoder_unavailable(self):
        self.write(failed())
        archived = self.home / 'archived_sessions' / self.rollout.name
        archived.parent.mkdir()
        self.rollout.rename(archived)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE threads SET archived=1, rollout_path=?', (str(archived),))
        await self.observe()
        self.assertEqual(self.last_error()['code'], 'cyber_policy')
        compressed = archived.with_suffix('.jsonl.zst')
        archived.unlink()
        compressed.write_bytes(codex_rollout.ZSTD_MAGIC)
        with patch.object(codex_rollout, 'zstd', None):
            with self.assertRaisesRegex(codex_rollout.RolloutRefusal, 'decoder_unavailable'):
                await self.observe()
        self.push.assert_not_called()

    @unittest.skipUnless(codex_rollout.zstd is not None, 'compression.zstd unavailable')
    async def test_archive_native_zstd_and_bound_compressed_suffix(self):
        self.write(failed())
        archived = self.home / 'archived_sessions' / (self.rollout.name + '.zst')
        archived.parent.mkdir()
        archived.write_bytes(codex_rollout.zstd.compress(self.rollout.read_bytes()))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE threads SET archived=1, rollout_path=?', (str(archived),))
        await self.observe()
        self.assertEqual(self.last_error()['code'], 'cyber_policy')
        archived.write_bytes(codex_rollout.zstd.compress(
            self.rollout.read_bytes().replace(SID.encode(), OTHER.encode())))
        with self.assertRaisesRegex(codex_rollout.RolloutRefusal, 'identity_differs'):
            await self.observe()
        self.push.assert_not_called()
