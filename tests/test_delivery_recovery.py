import asyncio
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys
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
                scheduler = asyncio.create_task(broker.dispatch_loop(self.state, interval=0.01))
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
            task = asyncio.create_task(broker.dispatch_loop(self.state, interval=0.01))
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
