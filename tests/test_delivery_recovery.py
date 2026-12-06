import asyncio
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/agent-bridge/scripts'))
import bridge
import broker
import delivery
import message_store


class DeliveryRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = broker.State(socket_path='/unused.sock')
        for name, transport in (('sender', 'realtime'), ('peer', 'claude-peer'),
                                ('reader', 'realtime'), ('other', 'realtime')):
            self.state.action({'op': 'register', 'project': 'demo', 'name': name,
                               'transport': transport, 'cwd': str(Path.cwd()),
                               'session': str(uuid.uuid4()) if transport != 'realtime' else None})

    def post(self, key, recipient='peer', sender='sender', age=0):
        result = self.state.action({'op': 'send', 'project': 'demo', 'sender': sender,
                                    'recipient': recipient, 'body': key, 'key': key})
        self.state.messages[result['id']]['created'] = datetime.fromtimestamp(
            time.time() - age, timezone.utc).isoformat()
        return self.state.messages[result['id']]

    def test_sender_next_send_reports_only_its_stale_pushes(self):
        old = broker.PENDING_ATTENTION_SECONDS + 30
        pending = self.post('pending', age=old)
        uncertain = self.post('uncertain', age=old)
        self.state.status(uncertain, 'uncertain')
        self.post('fresh')
        self.post('other-sender', sender='other', age=old)
        self.post('pull', recipient='reader', age=old)
        stdout = io.StringIO()
        with patch.object(broker, 'request', side_effect=lambda path, fields, **kw: self.state.action(fields)) as rpc:
            with patch('sys.stdin', io.StringIO('new')), patch('sys.stdout', stdout):
                code = bridge.main(['send', '--project', 'demo', '--from', 'sender',
                                    '--to', 'reader', '--key', 'new', '--file', '-'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())['stale_deliveries'],
                         [{'id': uncertain['id'], 'state': 'uncertain'}, {'id': pending['id'], 'state': 'pending'}])
        self.assertEqual([call.args[1]['op'] for call in rpc.call_args_list], ['send'])

    def test_reply_timeout_reports_id_and_committed_state(self):
        parent = self.post('parent')
        argv = ['reply', parent['id'], '--key', 'reply', '--file', '-']
        # A post receipt can be lost even on a same-key replay. In both cases
        # the timeout must return the committed original ID.
        ids = []
        def rpc(path, fields, **kw):
            result = self.state.action(fields)
            if fields['op'] == 'reply':
                ids.append(result['id'])
                raise TimeoutError('timed out')
            return result
        with patch.object(broker, 'request', side_effect=rpc):
            for _ in range(2):
                stdout = io.StringIO()
                with patch('sys.stdin', io.StringIO('reply')), patch('sys.stdout', stdout):
                    self.assertEqual(bridge.main(argv), 1)
                self.assertEqual(json.loads(stdout.getvalue()),
                                 {'id': ids[0], 'state': 'pending', 'error': 'timed out', 'timed_out': True})
        self.assertEqual(ids, [ids[0], ids[0]])

    async def test_lost_claim_response_then_broker_delivers_exactly_once(self):
        message = self.post('lost claim', age=broker.AUTO_DELIVERY_GRACE + 1)
        loop = asyncio.get_running_loop()
        drop = True
        claims = []
        def request(path, fields, **kw):
            nonlocal drop
            result = asyncio.run_coroutine_threadsafe(self.state.action_async(fields), loop).result(2)
            if fields['op'] == 'claim-guarded':
                claims.append(fields)
                if drop:
                    drop = False
                    raise TimeoutError('planted lost claim receipt')
            return result

        with patch.object(broker, 'request', side_effect=request), patch.object(delivery, 'PEER_BROKER_TIMEOUT', 0.1):
            with self.assertRaises(delivery.PushFailed):
                await asyncio.to_thread(delivery.push_if_peer, '/unused.sock', broker.public_message(message))
            self.assertEqual(message['events'][-1]['note'], broker.CLAIM_RELEASE_NOTE)
            checkpoint_row = message_store.message_record(message)
            # The proof survives a checkpoint round trip without keeping the note.
            self.assertEqual(checkpoint_row['events'], [])
            self.state.messages[message['id']] = checkpoint_row
            target = {'id': message['route']['session'], 'pid': 1}
            with patch.object(delivery.sessions, 'resolve_claude_peer', return_value=target), \
                 patch.object(delivery, 'peer_frame', return_value={'msg_id': 'fixture'}), \
                 patch.object(delivery, 'fresh_session', return_value=False), \
                 patch.object(delivery, 'label_claude', return_value={'state': 'unchanged'}), \
                 patch.object(delivery, 'push_frame', return_value=None) as write:
                scheduler = asyncio.create_task(broker.auto_delivery_loop(self.state, interval=0.01))
                async def wait_submitted():
                    while checkpoint_row['state'] != 'submitted':
                        await asyncio.sleep(0.01)
                try:
                    await asyncio.wait_for(wait_submitted(), 1)
                    await asyncio.sleep(0.03)
                finally:
                    scheduler.cancel()
                    await asyncio.gather(scheduler, return_exceptions=True)
                write.assert_called_once()
        self.assertEqual(len(claims), 2)
        self.assertEqual(claims[1]['auto_delivery_instance'], self.state.instance)

    async def test_tick_does_not_attempt_uncertain_delivery(self):
        message = self.post('uncertain', age=broker.AUTO_DELIVERY_GRACE + 1)
        self.state.action({'op': 'claim', 'id': message['id']})
        self.state.action({'op': 'finish', 'id': message['id'], 'state': 'uncertain'})
        with patch.object(broker, 'auto_delivery') as attempt:
            task = asyncio.create_task(broker.auto_delivery_loop(self.state, interval=0.01))
            try:
                await asyncio.sleep(0.04)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        attempt.assert_not_called()
        self.assertEqual(message['state'], 'uncertain')

    def test_untouched_message_claim_consumes_durable_budget(self):
        age = broker.AUTO_DELIVERY_GRACE + 1
        legacy = self.post('legacy', age=age)
        legacy.pop('auto_delivery')
        untouched = self.post('untouched', age=age)
        mid = untouched['id']
        self.assertEqual(self.state.next_auto_delivery()['id'], mid)
        token = str(uuid.uuid4())
        until = time.monotonic() + 0.05
        claim = {'id': mid, 'claim_token': token, 'admit_until': until}
        self.state.action({'op': 'claim-guarded', 'auto_delivery_instance': self.state.instance, **claim})
        with patch.object(broker.time, 'monotonic', return_value=until + 0.001):
            self.state.action({'op': 'release-claim', **claim})
        self.assertEqual(untouched['state'], 'pending')
        self.assertNotIn('auto_delivery', message_store.message_record(untouched))
        self.assertIsNone(self.state.next_auto_delivery())

    def test_closing_codex_alias_does_not_starve_unrelated_delivery(self):
        shared = str(uuid.uuid4())
        for name, session in (('closing', shared), ('alias', shared), ('unrelated', str(uuid.uuid4()))):
            self.state.action({'op': 'register', 'project': 'demo', 'name': name,
                               'transport': 'codex', 'session': session, 'cwd': str(Path.cwd())})
        age = broker.AUTO_DELIVERY_GRACE + 1
        blocked_recipient = self.post('blocked-recipient', recipient='alias', age=age)
        blocked_sender = self.post('blocked-sender', sender='alias', age=age)
        eligible = self.post('eligible', recipient='unrelated', age=age)
        self.state.endpoints['demo', 'closing']['closing'] = True
        self.assertEqual(self.state.next_auto_delivery()['id'], eligible['id'])
        for blocked in (blocked_recipient, blocked_sender):
            with self.assertRaisesRegex(ValueError, 'no longer eligible'):
                self.state.action({'op': 'claim', 'id': blocked['id'], 'auto_delivery_instance': self.state.instance})
            self.assertEqual(blocked['state'], 'pending')

    async def test_first_auto_tick_delivers_past_refused_candidates(self):
        shared = str(uuid.uuid4())
        for name, transport, session in (('closing', 'codex', shared), ('alias', 'codex', shared),
                                         ('notice-sender', 'codex', str(uuid.uuid4())),
                                         ('unrelated', 'agy', str(uuid.uuid4()))):
            self.state.action({'op': 'register', 'project': 'demo', 'name': name,
                               'transport': transport, 'session': session, 'cwd': str(Path.cwd())})
        age = broker.AUTO_DELIVERY_GRACE + 1
        alias = self.post('closing recipient', recipient='alias', age=age)
        refused = self.post('attempted notice', sender='notice-sender', recipient='unrelated', age=age)
        refused.update(codex_error_notice='attempted', one_way=True)
        eligible = self.post('eligible', recipient='unrelated', age=age)
        self.state.endpoints['demo', 'closing']['closing'] = True

        loop = asyncio.get_running_loop()
        completed = asyncio.Event()
        chosen = []
        select = self.state.next_auto_delivery

        def observe_selection():
            message = select()
            chosen.append(message['id'] if message is not None else None)
            return message

        def request(path, fields, **kwargs):
            result = asyncio.run_coroutine_threadsafe(self.state.action_async(fields), loop).result(2)
            if fields['op'] == 'finish' and fields['id'] == eligible['id']:
                loop.call_soon_threadsafe(completed.set)
            return result

        provider_receipt = {'pid': 1, 'session': eligible['route']['session']}
        with patch.object(self.state, 'next_auto_delivery', side_effect=observe_selection), \
             patch.object(broker, 'request', side_effect=request), \
             patch.object(delivery.agy_live, 'deliver', return_value=provider_receipt) as write:
            scheduler = asyncio.create_task(broker.auto_delivery_loop(self.state, interval=0.05))
            try:
                await asyncio.wait_for(completed.wait(), 1)
                self.assertEqual(chosen, [eligible['id']])
                self.assertEqual(eligible['state'], 'submitted')
                self.assertEqual((alias['state'], refused['state']), ('pending', 'pending'))
                write.assert_called_once()
            finally:
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)

    async def test_slow_auto_delivery_does_not_hold_expiry_tick(self):
        self.state.action({'op': 'register', 'project': 'demo', 'name': 'other-peer',
                           'transport': 'agy', 'session': str(uuid.uuid4()), 'cwd': str(Path.cwd())})
        candidate = self.post('slow wake', age=broker.AUTO_DELIVERY_GRACE + 1)
        other = self.post('must expire', recipient='other-peer')
        self.state.action({'op': 'claim', 'id': other['id']})
        started, expiry = asyncio.Event(), asyncio.Event()
        attempts = []
        action_async = self.state.action_async

        async def blocked_push(state, message):
            attempts.append(message['id'])
            started.set()
            await asyncio.Future()

        async def observe(args):
            result = await action_async(args)
            if other['state'] == 'uncertain':
                expiry.set()
            return result

        with patch.object(broker, 'auto_delivery', side_effect=blocked_push), \
             patch.object(self.state, 'action_async', side_effect=observe):
            tasks = [asyncio.create_task(loop(self.state, interval=0.01))
                     for loop in (broker.dispatch_loop, broker.auto_delivery_loop)]
            try:
                await asyncio.wait_for(started.wait(), 1)
                # Make the independent delivery come due after the slow push starts.
                other['dispatch_started_at'] = datetime.fromtimestamp(
                    time.time() - broker.DISPATCH_LIMIT - 1, timezone.utc).isoformat()
                await asyncio.wait_for(expiry.wait(), 1)
                self.assertEqual(attempts, [candidate['id']])
                self.assertFalse(tasks[1].done())
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_cancelling_auto_delivery_loop_drains_inflight_worker(self):
        self.post('slow wake', age=broker.AUTO_DELIVERY_GRACE + 1)
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), threading.Event()

        def blocked_push(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            release.wait(2)

        with patch.object(delivery, 'push_if_peer', side_effect=blocked_push):
            task = asyncio.create_task(broker.auto_delivery_loop(self.state, interval=0.01))
            cancelled = False
            try:
                await asyncio.wait_for(started.wait(), 1)
                task.cancel()
                cancelled = True
                await asyncio.sleep(0)
                self.assertFalse(task.done())
            finally:
                if not cancelled:
                    task.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
