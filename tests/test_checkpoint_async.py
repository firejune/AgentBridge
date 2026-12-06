"""Issue #133 acceptance through a disposable Unix socket and state directory."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
import fcntl
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

import broker
import message_store
import route_store


class ClaimStagingTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix='ab-claim-stage-', dir='/tmp')
        self.addCleanup(root.cleanup)
        store = route_store.RouteStore(Path(root.name) / 'state')
        self.addCleanup(store.close)
        self.state = broker.State(store=store)
        for name, transport in (('sender', 'realtime'), ('recipient', 'claude-peer')):
            self.state.action(dict(op='register', project='demo', name=name, transport=transport,
                                   session=str(uuid.uuid4()) if transport == 'claude-peer' else None,
                                   cwd=root.name))
        self.target = self.post('target')
        self.other = self.post('other')
        # Seed the tables that claim staging shares. These sentinels stay in
        # memory: the guard exercises stage_action before any durable save.
        self.state.compact_messages['compact'] = {'body_expired': True, 'route': {'name': 'recipient'}}
        self.state.inbox_receipts[('fixture',)] = {'result': {'state': 'received'}}
        self.state.inbox_snapshots['snapshot'] = {'items': [{'id': self.other}]}
        self.state.waiters[self.other] = 1

    def post(self, key):
        return self.state.action(dict(op='send', project='demo', sender='sender', recipient='recipient',
                                      key=key, body=key))['id']

    @staticmethod
    def claim_footprint(state, *, omit=None):
        result = {}
        fields = (*broker.CHECKPOINT_FIELDS, 'endpoints', 'channels', 'waiters',
                  'codex_stops', 'codex_mail_claims', 'codex_turn_errors')
        for field in fields:
            records = getattr(state, field)
            result[field] = {key: (id(record), deepcopy(record)) for key, record in records.items()
                             if field != 'messages' or key != omit}
        result['answers'] = {key: (id(event), event.is_set()) for key, event in state.answers.items()}
        result['events'] = deepcopy(state.events)
        result['sequence'] = state.sequence
        return result

    def stage_target_only(self, base, op, **fields):
        live = self.claim_footprint(self.state)
        before = self.claim_footprint(base)
        off_target = self.claim_footprint(base, omit=self.target)
        prior_publications = deepcopy(base.pending_publications)
        result, staged = base.stage_action(dict(op=op, id=self.target, **fields))
        self.assertEqual(self.claim_footprint(self.state), live, f'{op} changed live state')
        self.assertEqual(self.claim_footprint(base), before, f'{op} changed its base')
        self.assertEqual(base.pending_publications, prior_publications, f'{op} published through its base')
        self.assertIsNotNone(staged)
        self.assertEqual(self.claim_footprint(staged, omit=self.target), off_target,
                         f'{op} changed records outside its staged target')
        original, target = base.messages[self.target], staged.messages[self.target]
        self.assertIsNot(target, original)
        self.assertIsNot(target['events'], original['events'])
        self.assertIsNot(target['route'], original['route'])
        self.assertEqual(len(staged.pending_publications), 1)
        publication, kind = staged.pending_publications[0]
        self.assertEqual((publication['id'], publication['state'], kind), (self.target, target['state'], 'status'))
        return result, staged

    def test_claim_stages_only_its_target(self):
        result, staged = self.stage_target_only(self.state, 'claim')
        self.assertEqual(result['state'], 'dispatching')
        self.assertNotIn('auto_delivery', staged.messages[self.target])

    def test_automatic_claim_stages_only_its_target(self):
        eligible_at = time.time() + broker.AUTO_DELIVERY_GRACE + 1
        with patch.object(broker.time, 'time', return_value=eligible_at):
            result, staged = self.stage_target_only(self.state, 'claim', auto_delivery_instance=self.state.instance)
        self.assertEqual(result['state'], 'dispatching')
        self.assertNotIn('auto_delivery', staged.messages[self.target])

    def test_guarded_claim_and_release_stage_only_their_target(self):
        token, deadline = str(uuid.uuid4()), time.monotonic() + 1
        fields = dict(claim_token=token, admit_until=deadline)
        result, claimed = self.stage_target_only(self.state, 'claim-guarded', **fields)
        self.assertEqual(result, {'dispatch_claim': token})
        self.assertEqual(claimed.messages[self.target]['auto_delivery'], 'claiming')
        # A grouped release may stage over an earlier staged claim.
        with patch.object(broker.time, 'monotonic', return_value=deadline + 0.001):
            result, released = self.stage_target_only(claimed, 'release-claim', **fields)
        self.assertEqual(result, {'released': True})
        self.assertEqual(released.messages[self.target]['auto_delivery'], 'ready')
        self.assertEqual(released.messages[self.target]['state'], 'pending')
        self.assertNotIn('dispatch_claim', released.messages[self.target])


class CheckpointSocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory(prefix='ab133-', dir='/tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'broker.sock'
        self.state_dir = self.root / 'state'
        self.checkpoint = self.state_dir / 'correspondence.json'
        self.clients = set()

    async def start(self):
        serving = asyncio.create_task(broker.serve(
            self.path, state_dir=self.state_dir, max_messages=3, usage_interval=0,
            codex_failure_interval=0, agy_failure_interval=0))
        self.addAsyncCleanup(self.stop, serving)
        deadline = time.monotonic() + 5
        while True:
            if serving.done():
                serving.result()
            try:
                await self.call('ping')
                return serving
            except (FileNotFoundError, ConnectionRefusedError):
                pass
            self.assertLess(time.monotonic(), deadline, 'Broker did not create its socket')
            await asyncio.sleep(.01)

    async def stop(self, serving):
        if not serving.done():
            serving.cancel()
        await asyncio.wait_for(asyncio.gather(serving, return_exceptions=True), 10)

    @asynccontextmanager
    async def open_request(self, op, **fields):
        reader, writer = await asyncio.open_unix_connection(str(self.path))
        try:
            writer.write(broker.wire(dict(op=op, **fields)))
            await writer.drain()
            yield reader
        finally:
            writer.close()
            await writer.wait_closed()

    async def result(self, reader):
        return broker.broker_response(await asyncio.wait_for(reader.readline(), 10))['result']

    async def call(self, op, **fields):
        async with self.open_request(op, **fields) as reader:
            return await self.result(reader)

    def queue(self, op, **fields):
        task = asyncio.create_task(self.call(op, **fields))
        self.clients.add(task)
        return task

    async def asyncTearDown(self):
        for task in self.clients:
            task.cancel()
        await asyncio.gather(*self.clients, return_exceptions=True)

    async def register(self):
        return {name: await self.call('register', project='demo', name=name,
                                      cwd=str(self.root), transport='realtime')
                for name in ('alpha', 'beta', 'gamma')}

    @staticmethod
    def send_fields(key, recipient='beta'):
        return dict(project='demo', sender='alpha', recipient=recipient, key=key, body=key)

    def saved_messages(self):
        return json.loads(self.checkpoint.read_bytes())['messages']

    async def wait_for_queued_mutations(self, count):
        async def queued():
            while (await self.call('ping'))['queued_mutations'] < count:
                await asyncio.sleep(.01)

        await asyncio.wait_for(queued(), 5)

    @contextmanager
    def pause_next_write(self, *, delay=0, fail=False):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        write = message_store.atomic_write
        paused = False

        def pause(path, data, *, measure=None):
            nonlocal paused
            if path == self.checkpoint and not paused:
                paused = True
                loop.call_soon_threadsafe(started.set)
                time.sleep(delay)
                if not release.wait(8):
                    raise AssertionError('Test did not release the checkpoint worker')
                if fail:
                    raise OSError('fixture checkpoint write failed')
            write(path, data, measure=measure)

        with patch.object(message_store, 'atomic_write', side_effect=pause):
            try:
                yield started, release
            finally:
                release.set()

    async def test_ping_watch_order_and_timed_out_send_replay(self):
        serving = await self.start()
        await self.register()
        before = await self.call('ping')
        first = self.send_fields('first')
        second = self.send_fields('second', recipient='gamma')
        async with self.open_request('watch', project='demo', name='beta') as watcher:
            subscription = json.loads(await asyncio.wait_for(watcher.readline(), 5))
            self.assertEqual(subscription['type'], 'subscribed')
            with self.pause_next_write(delay=1.5) as (started, release):
                async with self.open_request('send', **first) as timed_out:
                    await asyncio.wait_for(started.wait(), 5)
                    now = time.monotonic()
                    during = await self.call('ping')
                    self.assertLess(time.monotonic() - now, .1)
                    self.assertEqual(during['checkpoint_bytes'], before['checkpoint_bytes'])
                    self.assertEqual(during['checkpoint_last_save_seconds'], before['checkpoint_last_save_seconds'])
                    self.assertEqual(during['messages'], 0)
                    queued = self.queue('send', **second)
                    route_write = self.queue('register', project='demo', name='delta', cwd=str(self.root))
                    with self.assertRaises(asyncio.TimeoutError):
                        await asyncio.wait_for(timed_out.readline(), .05)
                    with self.assertRaises(asyncio.TimeoutError):
                        await asyncio.wait_for(watcher.readline(), .05)
                    self.assertFalse(queued.done())
                    self.assertFalse(route_write.done())
                    self.assertNotIn('delta', [route['name'] for route in await self.call('routes', project='demo')])
                    self.assertEqual(self.saved_messages(), [])
                    lookup = self.queue('lookup-message-key', key=first['key'])
                    with self.assertRaises(asyncio.TimeoutError):
                        await asyncio.wait_for(asyncio.shield(lookup), .05)
                replay = self.queue('send', **first)
                release.set()
                accepted, duplicate, registered = await asyncio.gather(queued, replay, route_write)
                self.assertEqual((await lookup)['message']['id'], duplicate['id'])
            self.assertEqual(registered['name'], 'delta')
            event = json.loads(await asyncio.wait_for(watcher.readline(), 5))
            self.assertEqual(event['message']['id'], duplicate['id'])
            self.assertEqual([m['id'] for m in self.saved_messages()], [duplicate['id'], accepted['id']])
            after = await self.call('ping')
            self.assertEqual(after['messages'], 2)
            self.assertGreaterEqual(after['checkpoint_max_save_seconds'], 1.5)
        await self.call('shutdown')
        await asyncio.wait_for(serving, 5)
        await self.start()
        self.assertEqual((await self.call('send', **first))['id'], duplicate['id'])
        self.assertEqual((await self.call('send', **second))['id'], accepted['id'])

    async def test_checkpoint_commits_while_default_executor_is_occupied(self):
        await self.start()
        await self.register()
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        started = asyncio.Event()
        release = threading.Event()

        def occupy_default_worker():
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise AssertionError('Test did not release the default worker')

        worker = loop.run_in_executor(None, occupy_default_worker)
        try:
            await asyncio.wait_for(started.wait(), 5)
            sent = await asyncio.wait_for(self.call('send', **self.send_fields('isolated')), 2)
            self.assertFalse(worker.done())
            self.assertEqual([message['id'] for message in self.saved_messages()], [sent['id']])
        finally:
            release.set()
            await worker

    async def test_coalesced_replies_wait_for_their_own_durable_save(self):
        loop = asyncio.get_running_loop()
        first_started = asyncio.Event()
        group_started = asyncio.Event()
        release_first = threading.Event()
        release_group = threading.Event()
        write = message_store.atomic_write
        ping = broker.State.ping_result
        payloads = []

        def ping_with_queue(state):
            return dict(ping(state), queued_mutations=len(state.mutation_queue))

        def pause(target, data, *, measure=None):
            if target == self.checkpoint:
                bodies = [item['body'] for item in json.loads(data)['messages']]
                payloads.append(bodies)
                gates = {('first',): (first_started, release_first),
                         ('first', 'second', 'third'): (group_started, release_group)}
                if tuple(bodies) in gates:
                    started, release = gates[tuple(bodies)]
                    loop.call_soon_threadsafe(started.set)
                    if not release.wait(8):
                        raise AssertionError('Test did not release checkpoint')
            write(target, data, measure=measure)

        with (patch.object(broker.State, 'ping_result', ping_with_queue),
              patch.object(message_store, 'atomic_write', pause)):
            await self.start()
            await self.register()
            try:
                first = self.queue('send', **self.send_fields('first'))
                await asyncio.wait_for(first_started.wait(), 5)
                second = self.queue('send', **self.send_fields('second'))
                await self.wait_for_queued_mutations(1)
                refused = self.queue('send', **dict(self.send_fields('refused'), body=''))
                await self.wait_for_queued_mutations(2)
                third = self.queue('send', **self.send_fields('third'))
                await self.wait_for_queued_mutations(3)
                release_first.set()
                accepted = await first
                await asyncio.wait_for(group_started.wait(), 5)
                done, _ = await asyncio.wait((second, third), timeout=.05)
                self.assertFalse(done, 'coalesced RPC acknowledged before its durable save')
                self.assertEqual([m['id'] for m in self.saved_messages()], [accepted['id']])
                self.assertEqual((await self.call('ping'))['messages'], 1)
                release_group.set()
                accepted_group = await asyncio.gather(second, third)
                with self.assertRaisesRegex(ValueError, 'Message must contain'):
                    await refused
                self.assertEqual([m['id'] for m in self.saved_messages()],
                                 [accepted['id'], *(m['id'] for m in accepted_group)])
                self.assertEqual(payloads, [[], ['first'], ['first', 'second', 'third']])
            finally:
                release_first.set()
                release_group.set()

    async def test_failed_checkpoint_has_no_ack_event_or_memory_publication(self):
        await self.start()
        await self.register()
        before = await self.call('ping')
        async with self.open_request('watch', project='demo', name='beta') as watcher:
            await asyncio.wait_for(watcher.readline(), 5)
            with self.pause_next_write(fail=True) as (started, release):
                sending = self.queue('send', **self.send_fields('write-error'))
                await asyncio.wait_for(started.wait(), 5)
                self.assertFalse(sending.done())
                release.set()
                with self.assertRaisesRegex(ValueError, 'fixture checkpoint write failed'):
                    await sending
            after = await self.call('ping')
            self.assertEqual(after['messages'], 0)
            self.assertEqual(after['checkpoint_bytes'], before['checkpoint_bytes'])
            self.assertEqual(self.saved_messages(), [])
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(watcher.readline(), .05)
            sent = await self.call('send', **self.send_fields('write-error'))
            event = json.loads(await asyncio.wait_for(watcher.readline(), 5))
            self.assertEqual(event['message']['id'], sent['id'])

    async def test_shutdown_drains_admitted_commit_before_unlocking(self):
        serving = await self.start()
        await self.register()
        first = self.send_fields('admitted')
        queued = self.send_fields('not-admitted', recipient='gamma')
        with self.pause_next_write() as (started, release):
            async with self.open_request('send', **first) as reader:
                await asyncio.wait_for(started.wait(), 5)
                async with self.open_request('send', **queued) as next_reader:
                    self.assertEqual(await self.call('shutdown'), {'stopping': True})
                    self.assertEqual(await asyncio.wait_for(reader.readline(), 5), b'')
                    self.assertEqual(await asyncio.wait_for(next_reader.readline(), 5), b'')
                self.assertFalse(serving.done())
                with self.path.with_suffix('.lock').open('a') as lock:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(ValueError, 'already in use'):
                    route_store.RouteStore(self.state_dir)
                self.assertEqual(self.saved_messages(), [])
                release.set()
                await asyncio.wait_for(serving, 5)
        original, = self.saved_messages()
        self.assertEqual(original['body'], first['body'])
        await self.start()
        self.assertEqual((await self.call('send', **first))['id'], original['id'])
        self.assertEqual((await self.call('ping'))['messages'], 1)

    async def test_wait_and_inbox_registration_see_the_published_checkpoint(self):
        await self.start()
        routes = await self.register()
        evicted = await self.call('send', **self.send_fields('evicted'))
        await self.call('resolve', id=evicted['id'], state='done', note='Retirable fixture')
        first = await self.call('send', **self.send_fields('first'))
        second = await self.call('send', **self.send_fields('second'))
        inbox = dict(owner='a' * 64, context='b' * 64,
                     routes=[{'slot': 'test-slot', 'route': routes['beta']}])
        with self.pause_next_write() as (started, release):
            sending = self.queue('send', **self.send_fields('third'))
            await asyncio.wait_for(started.wait(), 5)
            waiting = self.queue('wait', id=evicted['id'], timeout=5)
            listing = self.queue('inbox_list', limit=1, **inbox)
            getting = self.queue('inbox_get', id=first['id'], **inbox)
            await asyncio.wait((waiting, listing, getting), timeout=.05)
            self.assertTrue(all(not task.done() for task in (waiting, listing, getting)))
            self.assertEqual((await self.call('retention-plan'))['active_waits'], 0)
            release.set()
            third = await sending
            with self.assertRaisesRegex(ValueError, 'Unknown message'):
                await waiting
            page, payload = await asyncio.gather(listing, getting)
        self.assertEqual(payload['body'], first['body'])
        self.assertTrue(page['has_more'])
        next_page = await self.call('inbox_list', snapshot=page['snapshot'], offset=page['offset'], **inbox)
        self.assertEqual([m['id'] for m in page['messages'] + next_page['messages']],
                         [first['id'], second['id'], third['id']])

    async def test_crash_before_payload_commit_keeps_previously_acknowledged_message(self):
        # Stop just before the payload write, after the index write. This is a
        # real process crash, so no graceful-shutdown drain can finish the send.
        script = """
import asyncio, json, pathlib, sys, threading
import broker, message_store

path, state = map(pathlib.Path, sys.argv[1:])
write = message_store.atomic_write

def pause(target, data, *, measure=None):
    if target.name == 'correspondence.json' and any(
            item['body'] == 'interrupted' for item in json.loads(data)['messages']):
        print('paused', flush=True)
        if not threading.Event().wait(15):
            raise OSError('test checkpoint was never interrupted')
    write(target, data, measure=measure)

message_store.atomic_write = pause
asyncio.run(broker.serve(path, state_dir=state, usage_interval=0,
                         codex_failure_interval=0, agy_failure_interval=0))
"""
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-c', script, str(self.path), str(self.state_dir),
            cwd=str(Path(broker.__file__).parent), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            ready = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
            self.assertTrue(ready['ready'])
            await self.register()
            accepted = await self.call('send', **self.send_fields('accepted'))
            async with self.open_request('send', **self.send_fields('interrupted')) as reader:
                self.assertEqual(await asyncio.wait_for(process.stdout.readline(), 5), b'paused\n')
                self.assertEqual([m['id'] for m in self.saved_messages()], [accepted['id']])
                process.kill()
                self.assertEqual(await asyncio.wait_for(reader.readline(), 5), b'')
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await asyncio.wait_for(process.communicate(), 5)
        await self.start()
        self.assertEqual((await self.call('send', **self.send_fields('accepted')))['id'], accepted['id'])
        self.assertEqual((await self.call('ping'))['messages'], 1)
        interrupted = await self.call('send', **self.send_fields('interrupted'))
        self.assertEqual([m['id'] for m in self.saved_messages()], [accepted['id'], interrupted['id']])

    async def test_crash_during_coalesced_save_preserves_acknowledged_mutations(self):
        script = """
import asyncio, json, pathlib, sys, threading
import broker, message_store

path, state = map(pathlib.Path, sys.argv[1:])
write = message_store.atomic_write
action = broker.State.action_async
release = threading.Event()

async def control(self, args, **kwargs):
    if args['op'] == 'ping':
        result = await action(self, args, **kwargs)
        return dict(result, queued_mutations=len(self.mutation_queue))
    if args['op'] == 'release-test-write':
        release.set()
        return {}
    return await action(self, args, **kwargs)

def pause(target, data, *, measure=None):
    if target.name == 'correspondence.json':
        bodies = {item['body'] for item in json.loads(data)['messages']}
        if {'interrupted-a', 'interrupted-b'} <= bodies:
            print('coalesced payload paused', flush=True)
            if not threading.Event().wait(15):
                raise OSError('test checkpoint was never interrupted')
        elif 'gate' in bodies and not release.is_set():
            print('first payload paused', flush=True)
            if not release.wait(15):
                raise OSError('test checkpoint was never released')
    write(target, data, measure=measure)

broker.State.action_async = control
message_store.atomic_write = pause
asyncio.run(broker.serve(path, state_dir=state, usage_interval=0,
                         codex_failure_interval=0, agy_failure_interval=0))
"""
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-c', script, str(self.path), str(self.state_dir),
            cwd=str(Path(broker.__file__).parent), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            ready = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
            self.assertTrue(ready['ready'])
            await self.register()
            accepted = await self.call('send', **self.send_fields('accepted'))
            gate = self.queue('send', **self.send_fields('gate'))
            self.assertEqual(await asyncio.wait_for(process.stdout.readline(), 5), b'first payload paused\n')
            async with self.open_request('send', **self.send_fields('interrupted-a')) as left:
                await self.wait_for_queued_mutations(1)
                async with self.open_request('send', **self.send_fields('interrupted-b')) as right:
                    await self.wait_for_queued_mutations(2)
                    await self.call('release-test-write')
                    committed = [accepted['id'], (await gate)['id']]
                    self.assertEqual(await asyncio.wait_for(process.stdout.readline(), 5),
                                     b'coalesced payload paused\n')
                    self.assertEqual([m['id'] for m in self.saved_messages()], committed)
                    process.kill()
                    self.assertEqual(await asyncio.wait_for(left.readline(), 5), b'')
                    self.assertEqual(await asyncio.wait_for(right.readline(), 5), b'')
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await asyncio.wait_for(process.communicate(), 5)
        await self.start()
        self.assertEqual([m['id'] for m in self.saved_messages()], committed)
        for key in ('interrupted-a', 'interrupted-b'):
            self.assertIsNone((await self.call('lookup-message-key', key=key))['message'])
