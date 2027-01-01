import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock
import uuid

import bridge
import broker
import codex_archive
import codex_preview
import codex_queue
import codex_wake_open
import retros
import route_store
from support import RunningBroker
from test_close import run


class QueuedSelfArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.cwd = root / 'workspace'
        self.cwd.mkdir()
        self.sid = str(uuid.uuid4())
        env = mock.patch.dict(os.environ, {'CODEX_HOME': str(root), 'CODEX_SQLITE_HOME': str(root)})
        env.start()
        self.addCleanup(env.stop)
        self.rollout = root / 'sessions' / f'rollout-{self.sid}.jsonl'
        self.archived_rollout = root / 'archived_sessions' / self.rollout.name
        self.rollout.parent.mkdir()
        self.archived_rollout.parent.mkdir()
        self.write_rollout(self.rollout, self.sid)
        self.db = root / 'state_5.sqlite'
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, archived INTEGER, archived_at INTEGER, '
                       'title TEXT, updated_at INTEGER, rollout_path TEXT)')
            db.execute("INSERT INTO threads VALUES (?, ?, 0, NULL, 'fixture', 1, ?)",
                       (self.sid, str(self.cwd), str(self.rollout)))
            db.execute('CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)')
        self.db.chmod(0o600)
        self.store = route_store.RouteStore(root / 'routing')
        self.addCleanup(self.store.close)
        self.patch(route_store.sessions, 'inspect_session',
                   return_value={'session': {'id': self.sid, 'cwd': str(self.cwd)}})
        self.state = broker.State(store=self.store)
        self.address = {'project': 'p', 'name': 'target'}
        self.route = self.state.action({'op': 'register', **self.address, 'transport': 'codex',
                                        'cwd': str(self.cwd), 'session': self.sid})
        self.patch(codex_archive, 'sweep_store', return_value=self.db)
        self.patch(codex_preview, 'state_path', return_value=self.db)
        self.real_check_available = codex_queue.check_available
        self.real_enqueue = codex_queue.enqueue
        self.available = self.patch(codex_queue, 'check_available')
        self.queue_id = str(uuid.uuid4())
        self.enqueue = self.patch(codex_queue, 'enqueue', return_value=self.queue_id)
        self.app = root / 'Test.app'
        plist = self.app / 'Contents' / 'Info.plist'
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps({
            'CFBundleShortVersionString': '99.0.1', 'CFBundleVersion': '1',
            'CFBundleURLTypes': [{'CFBundleURLSchemes': ['codex']}],
        }))
        cli_bundle = self.app / 'Contents/Resources/codex-cli/CodexCLI.app'
        self.patch(codex_queue, 'APP', new=self.app)
        self.patch(codex_queue, 'CLI_BUNDLE', new=cli_bundle)
        self.patch(codex_queue, 'CLI', new=cli_bundle / 'Contents/MacOS/codex')
        self.signatures = self.patch(codex_queue, 'verify_signature')
        self.queue_help = ('Options:\n'
                           '      --thread <THREAD>\n'
                           '      --message <MESSAGE>\n'
                           '      --disable <FEATURE>\n')
        self.patch(codex_queue, 'checked_output', side_effect=self.read_bundled_queue_help)
        self.opener = self.patch(codex_wake_open, '_open_wake_url')
        self.args = {**self.address, 'expected_route': self.route, 'timeout': 1,
                     'native_scope': codex_archive.native_handoff_scope(self.route)[1]}
        self.state.action({'op': 'register', 'project': 'p', 'name': 'caller', 'cwd': str(self.cwd)})
        self.mid = self.state.action({'op': 'send', 'project': 'p', 'sender': 'caller',
                                      'recipient': 'target', 'body': 'fixture', 'key': 'fixture'})['id']
        self.state.action({'op': 'resolve', 'id': self.mid, 'state': 'done', 'note': 'fixture complete'})

    def patch(self, target, field, **kwargs):
        patcher = mock.patch.object(target, field, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def write_rollout(self, path, sid, *events):
        rows = [{'type': 'session_meta', 'payload': {'id': sid}}]
        rows.extend({'type': 'event_msg', 'payload': {'type': event, 'turn_id': turn}} for event, turn in events)
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

    def configure_cascade(self):
        self.queue = self.cwd.parent / 'queue_1.sqlite'
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute('CREATE TABLE queued_items (thread_id TEXT NOT NULL, message TEXT)')
        self.patch(codex_queue, 'default_stores', return_value=(self.db, self.queue))
        self.patch(codex_archive, 'executable', return_value='/fixture/codex')
        self.patch(codex_archive.wt, 'open_files', return_value=[])
        self.sleep = mock.Mock()
        original = codex_archive.check_cascade_quiescence
        self.patch(codex_archive, 'check_cascade_quiescence',
                   side_effect=lambda *args, **kwargs: original(*args, **kwargs, sleep=self.sleep))
        self.saved = self.patch(codex_archive.sessions, 'CodexClient').return_value.__enter__.return_value.call

        def held(method, params):
            sid = params['threadId']
            raise codex_archive.sessions.CodexRpcError(
                method, {'code': -32600, 'message': f'thread {sid} already has an active writer'})

        self.held = held
        self.saved.side_effect = held
        loop = asyncio.get_running_loop()

        def request(path, args, timeout=10):
            async def dispatch():
                if args['op'] == 'close-self-archive':
                    return await broker.start_self_archive(self.state, args)
                if args['op'] in ('close-finish', 'close-requeue-self-archive'):
                    return await broker.finish_close(self.state, args,
                                                     requeue=args['op'] == 'close-requeue-self-archive')
                return await self.state.action_async(args)
            return asyncio.run_coroutine_threadsafe(dispatch(), loop).result(timeout)

        self.request = self.patch(bridge.broker, 'request', side_effect=request)

    def add_cascade_child(self, *, parent=None, archived=False, events=None):
        sid = str(uuid.uuid4())
        path = (self.archived_rollout if archived else self.rollout).with_name(f'rollout-{sid}.jsonl')
        if events is None:
            events = [('task_started', '1'), ('task_complete', '1')]
        self.write_rollout(path, sid, *events)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO threads VALUES (?, ?, ?, NULL, 'fixture', 1, ?)",
                       (sid, str(self.cwd), int(archived), str(path)))
            db.execute('INSERT INTO thread_spawn_edges VALUES (?, ?)', (parent or self.sid, sid))
        return sid, path

    def configure_operator_cascade(self):
        self.configure_cascade()
        self.operator_sid = str(uuid.uuid4())
        self.patch(route_store.sessions, 'inspect_session',
                   side_effect=lambda provider, sid, *args, **kwargs: {'session': {'id': sid, 'cwd': str(self.cwd)}})
        self.state.action({'op': 'register', 'project': 'p', 'name': 'operator', 'transport': 'codex',
                           'cwd': str(self.cwd), 'session': self.operator_sid})
        config = self.store.directory / broker.CLOSE_OPERATOR_FILE
        config.write_text(json.dumps({'project': 'p', 'name': 'operator', 'session': self.operator_sid,
                                      'sender': 'caller', 'prefer_native_for_direct': True}), encoding='utf-8')
        config.chmod(0o600)
        self.patch(bridge.codex_live, 'deliver', return_value={'delivery_mode': 'idle', 'turn_id': 'fixture'})

    async def claim_operator_cascade(self, prepared):
        with mock.patch.dict(os.environ, {'CODEX_THREAD_ID': self.operator_sid}):
            return await asyncio.to_thread(run, ['--socket', str(self.cwd.parent / 'fixture.sock'),
                                                 'close-operator', prepared['operator_message_id']])

    async def queue_operator_close(self, name):
        """Reserve a close for `name` and leave its request pending in the operator line."""
        sid = str(uuid.uuid4())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO threads VALUES (?, ?, 0, NULL, 'fixture', 1, ?)",
                       (sid, str(self.cwd), str(self.rollout.with_name(f'rollout-{sid}.jsonl'))))
        route = self.state.action({'op': 'register', 'project': 'p', 'name': name, 'transport': 'codex',
                                   'cwd': str(self.cwd), 'session': sid})
        expected = route_store.route_record(route)
        operator = self.state.close_operator(prefer_native_for_direct=True)
        prepared = await self.state.action_async({
            'op': 'close-prepare', 'project': 'p', 'name': name, 'expected_route': expected,
            'native_scope': codex_archive.native_handoff_scope(expected)[1], 'expected_operator': operator})
        sent = await self.state.action_async({
            'op': 'close-dispatch', 'project': 'p', 'name': name, 'session': sid,
            'close_id': prepared['route']['closing'], 'operator': prepared['operator']})
        return sent['message'], sid

    async def claim_turn(self, message):
        return await self.state.action_async({'op': 'claim', 'id': message['id'],
                                              'close_id': message['close_request']['close_id']})

    async def test_close_requests_reach_the_operator_one_at_a_time(self):
        self.configure_operator_cascade()
        (first, _), (second, _), (third, gone) = [await self.queue_operator_close(name) for name in ('a', 'b', 'c')]
        self.assertEqual(self.state.next_close_handoff()['id'], first['id'])
        await self.claim_turn(first)
        self.assertIsNone(self.state.next_close_handoff())  # Still being delivered.
        await self.state.action_async({'op': 'finish', 'id': first['id'], 'state': 'submitted', 'event': 'pushed'})
        self.assertIsNone(self.state.next_close_handoff())  # Waiting in the operator chat.
        with self.assertRaisesRegex(ValueError, f"{broker.CLOSE_TURN_WAIT} behind {first['id']}"):
            await self.claim_turn(second)
        route = self.state.endpoints['p', 'b']
        self.assertIn('Agent Bridge sends it by itself', broker.unsent_handoff(self.state, route))

        # An operator that stopped making progress does not hold the line for ever.
        late = broker.time.time() + broker.CLOSE_TURN_STALL_SECONDS + 1
        with mock.patch.object(broker.time, 'time', return_value=late):
            self.assertEqual(self.state.next_close_handoff()['id'], second['id'])

        # The next request is sent when the first one ends, and one that cannot be sent goes last.
        await self.state.action_async({'op': 'close-operator', 'id': first['id'], 'operator_session': self.operator_sid,
                                       'native_guard_version': broker.CLOSE_OPERATOR_GUARD_VERSION})
        self.assertIsNone(self.state.next_close_handoff())
        self.state.routing_remove('endpoints', ('p', 'a'))
        await self.state.action_async({'op': 'resolve', 'id': first['id'], 'state': 'done', 'note': 'fixture'})
        self.add_cascade_child(parent=self.state.endpoints['p', 'b']['session'])
        held = self.state.next_close_handoff()
        self.assertEqual(held['held'], second['id'])
        await self.state.action_async({'op': 'close-hold', 'id': held['held'], 'reason': held['reason']})
        self.assertEqual(self.state.next_close_handoff()['id'], third['id'])

        # Never dispatched: held three times, two minutes apart, then it waits for a new close.
        for attempt in (2, 3):
            self.assertEqual(broker.close_turn_history(self.state.get(second['id'])), (False, attempt - 1))
            await self.state.action_async({'op': 'close-hold', 'id': second['id'], 'reason': 'x'})
        self.assertFalse(self.state.close_turn_eligible(self.state.get(second['id'])))
        self.assertIn('was not delivered', broker.unsent_handoff(self.state, self.state.endpoints['p', 'b']))
        target = self.state.endpoints['p', 'b']
        again = await self.state.action_async({
            'op': 'close-dispatch', 'project': 'p', 'name': 'b', 'session': target['session'],
            'close_id': target['closing'], 'operator': self.state.close_operator(prefer_native_for_direct=True)})
        self.assertFalse(again['created'])
        self.assertTrue(self.state.close_turn_eligible(self.state.get(second['id'])))

    async def test_refused_operator_claim_is_sent_again_only_when_asked(self):
        self.configure_operator_cascade()
        message, sid = await self.queue_operator_close('a')
        await self.claim_turn(message)
        await self.state.action_async({'op': 'finish', 'id': message['id'], 'state': 'submitted', 'event': 'pushed'})
        self.add_cascade_child(parent=sid)
        code, result = await self.claim_operator_cascade({'operator_message_id': message['id']})
        self.assertEqual(code, 1)
        self.assertIn('unarchived descendant', result['error'])
        self.assertIn('The claim was released', result['error'])
        current = self.state.get(message['id'])
        self.assertEqual(current['state'], 'pending')
        self.assertTrue(current['note'].startswith(broker.CLOSE_RELEASE_NOTE))
        # The notice was delivered once, so the broker never sends it again by itself.
        late = broker.time.time() + 3600
        with mock.patch.object(broker.time, 'time', return_value=late):
            self.assertIsNone(self.state.next_close_handoff())
        target = self.state.endpoints['p', 'a']
        await self.state.action_async({
            'op': 'close-dispatch', 'project': 'p', 'name': 'a', 'session': target['session'],
            'close_id': target['closing'], 'operator': self.state.close_operator(prefer_native_for_direct=True)})
        self.assertTrue(self.state.close_turn_eligible(self.state.get(message['id'])))

    async def test_close_turn_loop_sends_the_waiting_request(self):
        self.configure_operator_cascade()
        message, _ = await self.queue_operator_close('a')
        self.state.socket_path = broker.DEFAULT_SOCKET
        task = asyncio.create_task(broker.close_turn_loop(self.state, interval=.01))
        try:
            for _ in range(500):
                if self.state.get(message['id'])['state'] == 'submitted':
                    break
                await asyncio.sleep(.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.state.get(message['id'])['state'], 'submitted')
        self.assertEqual(bridge.codex_live.deliver.call_args.kwargs['close_handoff'], True)

    def test_only_the_default_broker_manages_the_close_line(self):
        self.assertTrue(self.state.sends_close_turns)
        self.assertFalse(broker.State(socket_path=self.cwd / 'other.sock').sends_close_turns)

    def test_open_native_store_is_read_beside_its_writer_without_copying(self):
        with closing(sqlite3.connect(self.db)) as writer:
            with mock.patch.object(codex_preview, 'private_store_copy', wraps=codex_preview.private_store_copy) as copy:
                with codex_preview.readable_store(self.db) as readable:
                    self.assertNotEqual(readable, self.db)  # No WAL yet: a reader could create its files.
                copy.assert_called_once()
                writer.execute('PRAGMA journal_mode=WAL')
                with writer:
                    writer.execute("UPDATE threads SET title='changed'")
                copy.reset_mock()
                stop = threading.Event()

                def churn():
                    with closing(sqlite3.connect(self.db, timeout=5)) as other:
                        while not stop.is_set():
                            with other:
                                other.execute('UPDATE threads SET updated_at=updated_at+1')
                thread = threading.Thread(target=churn)
                thread.start()
                try:
                    for _ in range(50):
                        self.assertIn(self.sid, codex_archive.preview_snapshot(self.db).rows)
                finally:
                    stop.set()
                    thread.join()
                copy.assert_not_called()

    def test_unreadable_state_is_not_reported_as_a_changed_subtree(self):
        for error, detail in ((ValueError('Codex state changed during preview'), 'changed during preview'),
                              (OSError('/private/path'), 'OSError')):
            with self.subTest(detail), mock.patch.object(codex_archive, 'preview_snapshot', side_effect=error):
                with self.assertRaisesRegex(ValueError, 'could not read the saved Codex state: .*' + detail) as caught:
                    codex_archive.self_archive_snapshot(self.route, [], [], 'x')
                self.assertNotIn('/private', str(caught.exception))

    async def test_operator_cascade_verifies_whole_subtree_after_restart(self):
        self.configure_operator_cascade()
        child = self.add_cascade_child()
        _, prepared = await self.cascade_close()
        self.assertEqual(prepared.get('status'), 'awaiting_native_archive', prepared)
        self.assertEqual(prepared['results'][0]['status'], 'deferred_active_writer')
        self.saved.assert_called_once_with('thread/archive', {'threadId': child[0]})
        self.assertEqual(json.loads(self.store.path.read_text())['version'], 8)
        # Repeating the close returns the reserved handoff instead of a changed-endpoint refusal.
        code, repeated = await self.cascade_close()
        self.assertEqual((code, repeated.get('status'), repeated.get('operator_message_id')),
                         (1, 'awaiting_native_archive', prepared['operator_message_id']), repeated)
        self.state = broker.State(store=self.store)
        mid = prepared['operator_message_id']
        with self.assertRaisesRegex(ValueError, 'updated close-operator'):
            self.state.claim_close({'id': mid, 'operator_session': self.operator_sid, 'native_guard_version': 1})
        code, claim = await self.claim_operator_cascade(prepared)
        self.assertEqual((code, claim.get('session')), (0, self.sid), claim)
        self.record_native_archive()
        self.archive_cascade_child(child)
        code, finished = await self.cascade_finish(prepared)
        self.assertEqual((code, finished.get('route_removed'), finished.get('operator_receipt')), (0, True, 'done'))
        self.assertEqual(finished['count'], 2)
        self.assertEqual({row['method'] for row in finished['results']}, {'root_cascade'})
        self.enqueue.assert_not_called()

    async def test_operator_cascade_refuses_nonterminal_child(self):
        self.configure_operator_cascade()
        self.add_cascade_child(events=[('task_started', '1')])
        code, refused = await self.cascade_close()
        self.assertEqual((code, refused.get('reason')), (1, 'descendant_turn_open'), refused)
        self.assertNotIn('operator_message_id', refused)
        self.assertNotIn('closing', self.state.endpoints[('p', 'target')])

    async def test_operator_cascade_claim_refuses_changed_child(self):
        self.configure_operator_cascade()
        sid, path = self.add_cascade_child()
        _, prepared = await self.cascade_close()
        self.assertEqual(prepared.get('status'), 'awaiting_native_archive', prepared)
        self.sleep.side_effect = lambda _: self.write_rollout(path, sid, ('task_started', '2'), ('task_complete', '2'))
        code, refused = await self.claim_operator_cascade(prepared)
        self.assertEqual(code, 1, refused)
        self.assertIn('descendant_turn_unknown', refused['error'])
        self.assertIn('closing', self.state.endpoints[('p', 'target')])

    async def test_operator_cascade_finish_keeps_route_when_child_is_unarchived(self):
        self.configure_operator_cascade()
        self.add_cascade_child()
        _, prepared = await self.cascade_close()
        self.assertEqual(prepared.get('status'), 'awaiting_native_archive', prepared)
        self.assertEqual((await self.claim_operator_cascade(prepared))[0], 0)
        self.record_native_archive()
        code, pending = await self.cascade_finish(prepared)
        self.assertEqual(code, 1, pending)
        self.assertIn('subtree archive is incomplete', pending['error'])
        self.assertIn('closing', self.state.endpoints[('p', 'target')])
        self.assertEqual(self.state.get(prepared['operator_message_id'])['state'], 'in_progress')

    def archive_cascade_child(self, child, *, move=True):
        sid, path = child
        if move:
            target = self.archived_rollout.with_name(path.name)
            path.rename(target)
            path = target
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE threads SET archived=1, archived_at=2, rollout_path=? WHERE id=?', (str(path), sid))

    async def cascade_cli(self, *flags, timeout=2, socket=None):
        socket = socket or self.cwd.parent / 'fixture.sock'
        timeout_flags = [] if timeout is None else ['--timeout', str(timeout)]
        return await asyncio.to_thread(run, ['--socket', str(socket), 'close', 'target',
                                             '--project', 'p', '--state-dir', str(self.store.directory),
                                             *timeout_flags, *flags])

    async def cascade_close(self, *flags, **kwargs):
        return await self.cascade_cli('--archive', '--no-retro', 'fixture', *flags, **kwargs)

    async def cascade_finish(self, result, **kwargs):
        return await self.cascade_cli('--finish', result['close_id'], '--expect-session', self.sid, **kwargs)

    async def restore_reviewed_reservation(self, reviewed=(), deferred=(), *, enqueued=True):
        reviewed, deferred = sorted(reviewed), sorted(deferred)
        snapshot = codex_archive.preview_snapshot(self.db)
        scope = codex_archive.cascade_digest(self.db, self.route, snapshot, reviewed, deferred)
        held = [sid for sid in deferred if not snapshot.descendants(sid).intersection(deferred)]
        route = self.state.prepare_close({**self.args, 'native_scope': scope,
                                          'cascade': {'reviewed': reviewed, 'deferred': deferred, 'held': held}},
                                         self_archive=True)['route']
        if enqueued:
            route = await broker.confirm_self_archive_enqueue(self.state, self.finish_args(route), route)
        self.state = broker.State(store=self.store)
        self.assertEqual(self.state.endpoints[('p', 'target')], route)
        return {'close_id': route['closing']}

    def assert_finish_command(self, result, *, socket=None, remove_worktree=False, landed_in=None):
        socket = socket or self.cwd.parent / 'fixture.sock'
        argv = [sys.executable, str(Path(bridge.__file__).absolute()), '--socket', str(socket),
                'close', 'target', '--project', 'p', '--finish', result['close_id'],
                '--expect-session', self.sid]
        if remove_worktree:
            argv.append('--remove-worktree')
        if landed_in is not None:
            argv.extend(('--landed-in', landed_in))
        self.assertEqual(result['finish_command'], shlex.join(argv))
        self.assertEqual(shlex.split(result['finish_command']), argv)
        return argv[2:]

    def wake_archiving(self, *children):
        def archive(thread, _timeout):
            self.assertEqual(thread, self.sid)
            self.record_native_archive()
            for child in children:
                self.archive_cascade_child(child)
        self.opener.side_effect = archive

    def assert_only_root_entry(self):
        self.enqueue.assert_called_once()
        self.opener.assert_called_once()
        self.assertEqual(self.enqueue.call_args.args,
                         (self.sid, 'Archive this Codex Desktop thread now. Call the Codex app '
                          f'set_thread_archived tool with threadId "{self.sid}", hostId "local", '
                          'source "codex", and archived true. Take no other action.'))
        self.assertEqual(self.opener.call_args.args[0], self.sid)

    async def test_cascade_terminal_child_and_dispatch_removed_queue_row(self):
        self.configure_cascade()
        child = self.add_cascade_child()
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.execute('INSERT INTO queued_items VALUES (?, ?)', (child[0], 'fixture'))
            db.execute('DELETE FROM queued_items WHERE thread_id=?', (child[0],))
        self.wake_archiving(child)
        reads = []
        self.available.side_effect = lambda route: reads.append('availability')
        self.sleep.side_effect = lambda _: reads.append('settle')
        with mock.patch.object(codex_archive, 'check_descendant_queue',
                               wraps=codex_archive.check_descendant_queue) as queue_check:
            code, result = await self.cascade_close()
        self.assertEqual((code, result['archive_path'], result['count'], result['route_removed']),
                         (0, 'root_cascade', 2, True))
        self.assertEqual(result['results'][0]['method'], 'root_cascade')
        self.assertEqual(reads, ['availability', 'settle'])
        self.assertEqual(queue_check.call_args_list, [mock.call(self.queue, [child[0]])] * 2)
        self.saved.assert_called_once_with('thread/archive', {'threadId': child[0]})
        self.sleep.assert_called_once_with(1)
        self.assert_only_root_entry()

    async def test_cli_default_enqueues_after_slow_preflight(self):
        self.configure_cascade()
        self.wake_archiving()
        with mock.patch.object(broker, 'time', wraps=broker.time) as clock:
            clock.monotonic.return_value = 100

            def slow_queue_check(_route):
                # The read-only checks get no deadline (#380); the close --timeout still bounds submission.
                clock.monotonic.return_value = 230

            self.available.side_effect = slow_queue_check
            code, result = await self.cascade_close(timeout=None)
        self.assertEqual(code, 0, result.get('reason'))
        self.assertEqual(result['archive_path'], 'self_archive')
        self.assertTrue(result['route_removed'])
        self.assert_only_root_entry()
        # The submit runs to completion; the deadline only refused before it (#383).
        self.assertEqual(len(self.enqueue.call_args.args), 2)

    async def test_cascade_mixed_saved_previous_and_multiple_nested_workers(self):
        self.configure_cascade()
        intermediate = self.add_cascade_child()
        worker = self.add_cascade_child(parent=intermediate[0])
        previous = self.add_cascade_child(archived=True)
        second = self.add_cascade_child(events=[('task_started', '1'), ('turn_aborted', '1')])
        saved = self.add_cascade_child()

        def rpc(method, params):
            if params['threadId'] == saved[0]:
                self.archive_cascade_child(saved)
                return {}
            self.held(method, params)

        self.saved.side_effect = rpc
        self.wake_archiving(worker, intermediate, second)
        code, result = await self.cascade_close()
        self.assertEqual((code, result['count']), (0, 6))
        rows = {row['id']: row for row in result['results']}
        self.assertEqual(rows[previous[0]]['status'], 'already_archived')
        self.assertEqual(rows[saved[0]]['status'], 'archived')
        self.assertEqual([rows[child[0]]['method'] for child in (intermediate, worker, second)], ['root_cascade'] * 3)
        self.assertEqual({call.args[1]['threadId'] for call in self.saved.call_args_list},
                         {worker[0], second[0], saved[0]})
        self.sleep.assert_called_once_with(1)
        self.assert_only_root_entry()

    async def test_cascade_nonwriter_failure_anywhere_blocks_the_root(self):
        self.configure_cascade()
        child = self.add_cascade_child()
        rejected = self.add_cascade_child()

        def rpc(method, params):
            if params['threadId'] == rejected[0]:
                raise codex_archive.sessions.CodexRpcError(
                    method, {'code': -32600, 'message': f'thread {child[0]} already has an active writer'})
            self.held(method, params)

        self.saved.side_effect = rpc
        code, result = await self.cascade_close()
        self.assertEqual((code, result['route_removed'], result['count']), (1, False, 0))
        self.assertEqual(self.state.route('p', 'target'), self.route)
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_cascade_partial_root_archive_persists_exact_review_and_finishes_after_restart(self):
        self.configure_cascade()
        child = self.add_cascade_child()
        previous = self.add_cascade_child(archived=True)
        self.wake_archiving()
        code, pending = await self.cascade_close(timeout=1.2)
        self.assertEqual((code, pending['archive_path'], pending['root_archived'], pending['count']),
                         (1, 'pending_self_archive', True, 2))
        self.assertFalse(pending['route_removed'])
        self.assertEqual(pending['reason'], 'archive_bit_unset')
        data = json.loads(self.store.path.read_text())
        reservation = next(row for row in data['endpoints'] if row['name'] == 'target')
        self.assertEqual(data['version'], 6)
        self.assertEqual(reservation['closing_reviewed_descendants'], sorted([child[0], previous[0]]))
        self.assertEqual(reservation['closing_cascade_deferred'], [child[0]])
        self.state = broker.State(store=self.store)
        self.archive_cascade_child(child, move=False)
        code, pending = await self.cascade_finish(pending, timeout=.15)
        self.assertEqual((code, pending['count'], pending['route_removed']), (1, 2, False))
        self.assertEqual(pending['reason'], 'rollout_location_differs')
        self.assertFalse(pending['wake_requested'])
        self.assert_finish_command(pending)
        self.archive_cascade_child(child)
        self.write_rollout(previous[1], child[0])  # An archived sibling with the wrong session_meta.
        code, pending = await self.cascade_finish(pending, timeout=.15)
        self.assertEqual((code, pending['count'], pending['route_removed']), (1, 2, False))
        self.write_rollout(previous[1], previous[0])
        code, closed = await self.cascade_finish(pending)
        self.assertEqual((code, closed['archive_path'], closed['count'], closed['route_removed']),
                         (0, 'root_cascade', 3, True))
        methods = {row['id']: row['method'] for row in closed['results']}
        self.assertEqual((methods[child[0]], methods[previous[0]]), ('root_cascade', 'saved_or_previously_archived'))
        self.assert_only_root_entry()

    async def test_reviewed_reservation_finishes_with_verified_late_nested_child(self):
        self.configure_cascade()
        reviewed = self.add_cascade_child()
        reservation = await self.restore_reviewed_reservation([reviewed[0]], [reviewed[0]])
        late, _ = self.add_cascade_child(parent=reviewed[0], archived=True)
        self.archive_cascade_child(reviewed)
        self.record_native_archive()

        code, result = await self.cascade_finish(reservation)

        self.assertEqual((code, result['archive_path'], result['route_removed'], result['count']),
                         (0, 'root_cascade', True, 3))
        rows = {row['id']: row for row in result['results']}
        self.assertEqual(rows[reviewed[0]]['method'], 'root_cascade')
        self.assertEqual({key: rows[late][key] for key in ('id', 'archived', 'method', 'status', 'rollout_format', 'identity')},
                         {'id': late, 'archived': True, 'method': 'late_native_readback',
                          'status': 'archived', 'rollout_format': 'jsonl', 'identity': 'session_meta'})
        self.opener.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_reviewed_reservation_names_unarchived_late_child_without_waking(self):
        self.configure_cascade()
        reservation = await self.restore_reviewed_reservation()
        late = self.add_cascade_child()
        routing = self.store.path.read_bytes()

        code, result = await self.cascade_finish(reservation)

        self.assertEqual((code, result['archive_path'], result['route_removed'], result['root_archived']),
                         (1, 'pending_self_archive', False, False))
        self.assertEqual((result['reason'], result['descendant'], result['descendant_state']),
                         ('late_descendant_not_archived', late[0], 'not_archived'))
        self.assertIn(f'Archive Codex thread {late[0]} natively in Codex Desktop first', result['note'])
        self.assertEqual(result['close_id'], reservation['close_id'])
        argv = self.assert_finish_command(result)
        self.assertEqual(self.store.path.read_bytes(), routing)
        self.assertIn(self.mid, self.state.messages)
        self.assertFalse(result['wake_requested'])

        self.archive_cascade_child(late)
        self.record_native_archive()
        code, result = await asyncio.to_thread(run, argv)
        self.assertEqual((code, result['archive_path'], result['route_removed'], result['count']),
                         (0, 'self_archive', True, 2))
        self.opener.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_reviewed_reservation_late_archive_bit_needs_exact_rollout_proof(self):
        self.configure_cascade()
        reservation = await self.restore_reviewed_reservation(enqueued=False)
        self.record_native_archive()
        late = self.add_cascade_child()
        self.archive_cascade_child(late, move=False)
        routing = self.store.path.read_bytes()
        for unproved in ('active_path', 'wrong_identity'):
            with self.subTest(unproved=unproved):
                if unproved == 'wrong_identity':
                    self.archive_cascade_child(late)
                    self.write_rollout(self.archived_rollout.with_name(late[1].name), self.sid)
                code, result = await self.cascade_finish(reservation, timeout=.15)
                self.assertEqual((code, result['route_removed'], result['root_archived'], result['count']),
                                 (1, False, True, 1))
                row = result['results'][0]
                self.assertEqual((row['id'], row['archived'], row['method'], row['status']),
                                 (late[0], False, 'late_native_readback', 'archive_unverified'))
                self.assertEqual(result['reason'], row['reason'])
                self.assertNotEqual(row['reason'], 'archive_bit_unset')
                self.assertNotIn('descendant', result)
                self.assert_finish_command(result)
                self.assertEqual(self.store.path.read_bytes(), routing)
        self.opener.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_reviewed_reservation_does_not_accept_changed_original_membership_or_digest(self):
        self.configure_cascade()
        reviewed, _ = self.add_cascade_child(archived=True)
        reservation = await self.restore_reviewed_reservation([reviewed], enqueued=False)
        self.record_native_archive()
        late, _ = self.add_cascade_child(archived=True)
        routing = self.store.path.read_bytes()
        for parent in (None, late):
            with self.subTest(parent=parent):
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute('DELETE FROM thread_spawn_edges WHERE child_thread_id=?', (reviewed,))
                    if parent is not None:
                        db.execute('INSERT INTO thread_spawn_edges VALUES (?, ?)', (parent, reviewed))
                code, result = await self.cascade_finish(reservation, timeout=.15)
                self.assertEqual((code, result['route_removed'], result['readback']), (1, False, 'unavailable'))
                self.assertEqual(result['reason'], 'archive_readback_unavailable')
                self.assertIsNone(result['root_archived'])
                self.assert_finish_command(result)
                self.assertEqual(self.store.path.read_bytes(), routing)
        self.opener.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_reviewed_reservation_rechecks_late_child_in_serialized_commit(self):
        self.configure_cascade()
        reservation = await self.restore_reviewed_reservation()
        self.record_native_archive()
        readback = broker.verify_self_archive_readback
        late = []

        def after_first_read(route):
            report = readback(route)
            if not late:
                self.assertTrue(report['complete'])
                late.append(self.add_cascade_child())
            return report

        with mock.patch.object(broker, 'verify_self_archive_readback', side_effect=after_first_read):
            code, result = await self.cascade_finish(reservation)

        self.assertEqual((code, result['reason'], result['descendant'], result['route_removed']),
                         (1, 'late_descendant_not_archived', late[0][0], False))
        self.assert_finish_command(result)
        self.assertIn(self.mid, self.state.messages)
        self.opener.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_reviewed_reservation_protects_late_route_and_active_channel(self):
        self.configure_cascade()
        reservation = await self.restore_reviewed_reservation()
        self.record_native_archive()
        late = self.add_cascade_child()
        self.state.action({'op': 'register', 'project': 'p', 'name': 'worker', 'transport': 'codex',
                           'cwd': str(self.cwd), 'session': late[0]})

        code, result = await self.cascade_finish(reservation)
        self.assertEqual((code, result['reason'], result['route_removed']),
                         (1, 'native_close_subtree_protected', False))
        self.assertNotIn('descendant', result)
        self.assertNotIn('natively', result['note'])
        self.assert_finish_command(result)

        channel = self.state.action({'op': 'channel-bind', 'project': 'p', 'name': 'work',
                                     'owner': 'worker', 'description': 'fixture'})
        self.state.routing_remove('endpoints', ('p', 'worker'))  # Isolate the pinned channel guard.
        self.archive_cascade_child(late)
        code, result = await self.cascade_finish(reservation)
        self.assertEqual((code, result['reason'], result['route_removed'], result['count']),
                         (1, 'native_close_subtree_protected', False, 2))
        self.assertIn(self.mid, self.state.messages)

        self.state.action({'op': 'channel-close', 'project': 'p', 'name': 'work',
                           'expect_generation': channel['generation']})
        code, result = await self.cascade_finish(reservation)
        self.assertEqual((code, result['route_removed']), (0, True))
        self.opener.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_initial_close_includes_verified_late_child_in_results(self):
        self.configure_cascade()
        child = self.add_cascade_child()
        late = []

        def archive(*_):
            self.record_native_archive()
            self.archive_cascade_child(child)
            late.append(self.add_cascade_child(parent=child[0], archived=True)[0])

        self.opener.side_effect = archive
        code, result = await self.cascade_close()

        self.assertEqual((code, result['route_removed'], result['count']), (0, True, 3))
        self.assertEqual([row['id'] for row in result['results']], [child[0], late[0], self.sid])
        self.assertEqual(result['results'][1]['method'], 'late_native_readback')
        self.assert_only_root_entry()

    async def test_initial_close_keeps_mixed_proof_fields_from_worker_report(self):
        self.configure_cascade()
        previous, _ = self.add_cascade_child(archived=True)
        rows = [
            {'id': previous, 'archived': True, 'method': 'saved_or_previously_archived',
             'status': 'archived', 'rollout_format': 'jsonl', 'identity': 'session_meta'},
            {'id': self.sid, 'archived': True, 'method': 'self_archive',
             'status': 'archived', 'rollout_format': 'zstd', 'identity': 'filename'},
        ]
        self.wake_archiving()
        with mock.patch.object(codex_archive, 'self_archive_readback',
                               return_value={'root_archived': True, 'count': 2, 'results': rows}):
            code, result = await self.cascade_close()
        self.assertEqual((code, result['archive_path'], result['count'], result['route_removed']),
                         (0, 'self_archive', 2, True))
        self.assertEqual([(row['id'], row['method'], row['archived'], row['rollout_format'], row['identity'])
                          for row in result['results']],
                         [(previous, 'previously_archived', True, 'jsonl', 'session_meta'),
                          (self.sid, 'self_archive', True, 'zstd', 'filename')])
        self.assert_only_root_entry()

    async def test_initial_pending_without_proof_is_redacted_and_does_not_count_preparation_rows(self):
        self.configure_cascade()
        self.add_cascade_child(archived=True)
        private = '/private/fixture/rollout.jsonl'
        with mock.patch.object(codex_archive, 'self_archive_readback', side_effect=OSError(private)):
            code, result = await self.cascade_close(timeout=.15)
        self.assertEqual((code, result['archive_path'], result['reason'], result['readback'],
                          result['root_archived'], result['route_removed']),
                         (1, 'pending_self_archive', 'archive_readback_unavailable', 'unavailable', None, False))
        self.assertNotIn(private, json.dumps(result))
        self.assertNotIn('results', result)
        self.assertNotIn('count', result)
        self.assert_finish_command(result)
        event = [event for event in self.state.events if event['type'] == 'close_archive'][-1]
        self.assertEqual(event['reason'], result['reason'])
        self.assertNotIn(private, json.dumps(event))
        self.assertIn(self.mid, self.state.messages)
        self.assert_only_root_entry()

    async def test_finish_readback_timeout_has_exact_pending_diagnostics_without_wake(self):
        self.configure_cascade()
        reservation = await self.restore_reviewed_reservation()
        with mock.patch.object(codex_archive, 'self_archive_readback',
                               side_effect=asyncio.TimeoutError('/private/fixture/rollout.jsonl')):
            code, result = await self.cascade_finish(reservation, timeout=.15)
        self.assertEqual((code, result['archive_path'], result['reason'], result['readback'],
                          result['root_archived'], result['route_removed'], result['wake_requested']),
                         (1, 'pending_self_archive', 'archive_readback_timeout', 'unavailable', None, False, False))
        self.assertNotIn('/private/fixture', json.dumps(result))
        self.assertNotIn('results', result)
        self.assert_finish_command(result)
        self.opener.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_cli_unresponsive_close_and_existing_reservation_share_exact_finish_command(self):
        self.configure_cascade()
        socket = self.cwd.parent / "owner's broker; fixture.sock"
        read_self_archive = broker.read_self_archive

        with mock.patch.object(bridge.wt, 'remove_closed', return_value={'removed': True}) as remove:
            with mock.patch.object(broker, 'time', wraps=broker.time) as clock:
                clock.monotonic.return_value = 0

                async def read_then_expire(route, timeout=None):
                    # Observe the real fixture first. This test covers close/finish ordering;
                    # separate tests cover deadlines during submission and readback.
                    observation = await read_self_archive(route)
                    if timeout is not None:
                        clock.monotonic.return_value += timeout
                    return observation

                with mock.patch.object(broker, 'read_self_archive', side_effect=read_then_expire):
                    code, pending = await self.cascade_close('--remove-worktree', '--landed-in', '#308', socket=socket)
            self.assertEqual((code, pending['status'], pending['archive_path']),
                             (1, 'pending_self_archive', 'pending_self_archive'))
            self.assertFalse(pending['archived'])
            self.assertFalse(pending['closed'])
            self.assertFalse(pending['route_removed'])
            self.assertEqual(pending['reason'], 'archive_bit_unset')
            argv = self.assert_finish_command(pending, socket=socket, remove_worktree=True, landed_in='#308')
            self.state = broker.State(store=self.store)
            self.request.reset_mock()
            code, already = await self.cascade_close('--remove-worktree', '--landed-in', '#308', socket=socket)
            self.assertEqual((code, already['status'], already['close_id']),
                             (1, 'pending_self_archive', pending['close_id']))
            self.assertEqual(already['note'], 'Codex self-archive is already reserved')
            self.assertEqual(already['reason'], 'self_archive_already_reserved')
            self.assertEqual((already['readback'], already['root_archived']), ('unavailable', None))
            self.assertEqual(already['finish_command'], pending['finish_command'])
            self.assertEqual([call.args[1]['op'] for call in self.request.call_args_list], ['routes'])
            remove.assert_not_called()
            self.assert_only_root_entry()
            self.record_native_archive()
            code, result = await asyncio.to_thread(run, argv)
            self.assertEqual((code, result['archived'], result['route_removed']), (0, True, True))
            self.assertNotIn('finish_command', result)
            self.assertEqual(self.request.call_args.args[0], str(socket))
            remove.assert_called_once_with(str(self.cwd), 'codex', self.sid, landed_in='#308')
        self.assert_only_root_entry()

    async def test_cli_reservation_race_reads_matching_route_without_resubmitting(self):
        self.configure_cascade()
        dispatch = self.request.side_effect
        competing = []

        def request(socket, args, timeout=10):
            if args['op'] == 'close-self-archive':
                # The other caller reserves first, then the original attempt reaches the broker.
                competing.append(dispatch(socket, {**args, 'timeout': .15}, timeout))
            return dispatch(socket, args, timeout)

        self.request.side_effect = request
        code, result = await self.cascade_close()
        self.assertEqual((code, result['status'], result['close_id']),
                         (1, 'pending_self_archive', competing[0]['closing']))
        self.assertEqual(result['reason'], 'self_archive_reply_unconfirmed')
        self.assert_finish_command(result)
        self.assertFalse(result['wake_requested'])  # This invocation did not wake the thread.
        self.assertEqual([call.args[1]['op'] for call in self.request.call_args_list],
                         ['routes', 'archive-correspondence', 'close-operator-status', 'close-self-archive', 'routes'])
        self.assert_only_root_entry()

    async def test_cli_race_does_not_offer_finish_for_changed_binding(self):
        self.configure_cascade()
        dispatch = self.request.side_effect
        failed = False

        def request(socket, args, timeout=10):
            nonlocal failed
            if args['op'] == 'close-self-archive':
                failed = True
                raise broker.BrokerResponseError('fixture lost reply')
            if args['op'] == 'routes' and failed:
                return [{**self.route, 'cwd': str(self.cwd.parent),
                         'closing_self_archive': True, 'closing': str(uuid.uuid4())}]
            return dispatch(socket, args, timeout)

        self.request.side_effect = request
        self.assertEqual(await self.cascade_close(), (1, {'error': 'fixture lost reply'}))
        self.assertEqual([call.args[1]['op'] for call in self.request.call_args_list][-2:],
                         ['close-self-archive', 'routes'])
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_cli_lost_self_archive_reply_reads_matching_reservation_without_resubmitting(self):
        self.configure_cascade()
        dispatch = self.request.side_effect

        def request(socket, args, timeout=10):
            result = dispatch(socket, args, timeout)
            if args['op'] == 'close-self-archive':
                self.assertEqual(result['archive_path'], 'pending_self_archive')
                raise broker.BrokerResponseError('fixture lost reply')
            return result

        self.request.side_effect = request
        code, result = await self.cascade_close(timeout=.15)
        reservation = self.state.endpoints[('p', 'target')]
        self.assertEqual((code, result['status'], result['close_id']),
                         (1, 'pending_self_archive', reservation['closing']))
        self.assertEqual(result['reason'], 'self_archive_reply_unconfirmed')
        self.assert_finish_command(result)
        self.assertFalse(result['wake_requested'])
        self.assertEqual([call.args[1]['op'] for call in self.request.call_args_list],
                         ['routes', 'archive-correspondence', 'close-operator-status', 'close-self-archive', 'routes'])
        self.enqueue.assert_called_once()
        self.opener.assert_called_once()

    async def test_cascade_already_archived_root_keeps_pending_when_child_is_unmet(self):
        self.configure_cascade()
        child = self.add_cascade_child()
        self.record_native_archive()
        self.available.side_effect = broker.ThreadArchived()
        code, pending = await self.cascade_close()
        self.assertEqual((code, pending['archive_path'], pending['root_archived'], pending['count']),
                         (1, 'pending_self_archive', True, 1))
        self.archive_cascade_child(child)
        code, result = await self.cascade_finish(pending)
        self.assertEqual((code, result['archive_path'], result['count']), (0, 'self_archive', 2))
        self.assertEqual(result['results'][0]['method'], 'deferred_native_readback')
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_cascade_enqueue_checkpoint_failure_keeps_reservation_without_retry(self):
        self.configure_cascade()
        child = self.add_cascade_child()
        save = self.store.save

        def fail_confirmation(endpoints, channels):
            if endpoints[('p', 'target')].get('closing_self_archive_enqueued'):
                raise OSError('fixture checkpoint failure')
            return save(endpoints, channels)

        with mock.patch.object(self.store, 'save', side_effect=fail_confirmation):
            code, pending = await self.cascade_close()
        self.assertEqual((code, pending['archive_path']), (1, 'pending_self_archive'))
        self.assertEqual(pending['reason'], 'queue_acceptance_uncertain')
        self.assertEqual((pending['readback'], pending['root_archived']), ('unavailable', None))
        self.assert_finish_command(pending)
        self.state = broker.State(store=self.store)
        self.assertEqual(self.state.endpoints[('p', 'target')]['closing'], pending['close_id'])
        self.record_native_archive()
        self.archive_cascade_child(child)
        code, result = await self.cascade_finish(pending)
        self.assertEqual((code, result['count'], result['route_removed']), (0, 2, True))
        self.enqueue.assert_called_once()
        self.opener.assert_not_called()

    async def test_cascade_held_open_unreadable_unbound_or_without_lifecycle(self):
        self.configure_cascade()
        child, path = self.add_cascade_child()
        for state in ('open', 'unreadable', 'unbound', 'no_lifecycle'):
            with self.subTest(state=state):
                if state == 'open':
                    self.write_rollout(path, child, ('task_started', '1'), ('task_complete', 'another-turn'))
                elif state == 'unreadable':
                    path.unlink()
                elif state == 'unbound':
                    self.write_rollout(path, self.sid, ('task_complete', '1'))
                else:
                    self.write_rollout(path, child)
                code, result = await self.cascade_close()
                expected = 'open' if state == 'open' else 'unknown'
                self.assertEqual((code, result['reason'], result['descendant'], result['descendant_state']),
                                 (1, 'descendant_turn_' + expected, child, expected))
                self.assertEqual(self.state.route('p', 'target'), self.route)
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_cascade_nested_open_ancestor_refuses_without_saved_ancestor_archive(self):
        self.configure_cascade()
        ancestor, _ = self.add_cascade_child(events=[('task_started', '1')])
        worker, _ = self.add_cascade_child(parent=ancestor)
        code, result = await self.cascade_close()
        self.assertEqual((code, result['reason'], result['descendant']), (1, 'descendant_turn_open', ancestor))
        self.saved.assert_called_once_with('thread/archive', {'threadId': worker})
        self.enqueue.assert_not_called()

    async def test_cascade_pending_wal_queue_row_and_unreadable_store_refuse(self):
        self.configure_cascade()
        child, _ = self.add_cascade_child()
        wal_queue = self.queue.with_name('queue-writer')
        with closing(sqlite3.connect(wal_queue)) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE queued_items (thread_id TEXT, message TEXT)')
            db.execute('INSERT INTO queued_items VALUES (?, ?)', (child, 'sensitive fixture payload'))
            db.commit()
            shutil.copyfile(wal_queue, self.queue)
            shutil.copyfile(str(wal_queue) + '-wal', str(self.queue) + '-wal')
            before = {p.name: p.read_bytes() for p in (self.queue, Path(str(self.queue) + '-wal'))}
            code, result = await self.cascade_close()
            self.assertEqual((code, result['reason'], result['descendant'], result['descendant_state']),
                             (1, 'descendant_queue_pending', child, 'pending'))
            self.assertNotIn('sensitive fixture payload', json.dumps(result))
            self.assertFalse(Path(str(self.queue) + '-shm').exists())
            self.assertEqual({name: self.queue.with_name(name).read_bytes() for name in before}, before)
        self.queue.unlink()
        code, result = await self.cascade_close()
        self.assertEqual((code, result['reason'], result['descendant'], result['descendant_state']),
                         (1, 'descendant_queue_unknown', child, 'unknown'))
        self.assertNotIn(str(self.queue), json.dumps(result))
        self.sleep.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_cascade_settle_refuses_rollover_and_late_queue_entry(self):
        self.configure_cascade()
        child, path = self.add_cascade_child()
        self.sleep.side_effect = lambda _: self.write_rollout(
            path, child, ('task_started', '2'), ('task_complete', '2'))
        code, result = await self.cascade_close()
        self.assertEqual((code, result['reason'], result['descendant'], result['descendant_state']),
                         (1, 'descendant_turn_unknown', child, 'changed'))

        def populate(_):
            with closing(sqlite3.connect(self.queue)) as db, db:
                db.execute('INSERT INTO queued_items VALUES (?, ?)', (child, 'arrived during settle'))

        self.sleep.side_effect = populate
        code, result = await self.cascade_close()
        self.assertEqual((code, result['reason'], result['descendant']), (1, 'descendant_queue_pending', child))
        self.assertEqual(self.sleep.call_args_list, [mock.call(1)] * 2)
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_cascade_does_not_wait_or_enqueue_past_deadline(self):
        self.configure_cascade()
        self.add_cascade_child()
        code, result = await self.cascade_close(timeout=.9)
        self.assertEqual((code, result['archive_path']), (1, 'not_archived'))
        self.assertIn('deadline', result['reason'])
        self.assertNotIn('finish_command', result)
        self.assertEqual(self.state.route('p', 'target'), self.route)
        self.sleep.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_cascade_rejects_unbound_review_and_requested_held_ids(self):
        self.configure_cascade()
        held, _ = self.add_cascade_child()
        archived, _ = self.add_cascade_child(archived=True)
        snapshot = codex_archive.preview_snapshot(self.db)
        reviewed = sorted([held, archived])
        scope = codex_archive.cascade_digest(self.db, self.route, snapshot, reviewed, [held])
        for review in ({'reviewed': [held], 'deferred': [held], 'held': [held]},
                       {'reviewed': reviewed, 'deferred': [held], 'held': [archived]},
                       {'reviewed': reviewed, 'deferred': [archived], 'held': [archived]}):
            with self.subTest(review=review), self.assertRaises(ValueError):
                await broker.start_self_archive(self.state, {**self.args, 'native_scope': scope, 'cascade': review})
        self.assertEqual(self.state.route('p', 'target'), self.route)
        self.available.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_cascade_rechecks_topology_after_queue_availability(self):
        self.configure_cascade()
        parent, _ = self.add_cascade_child(archived=True)
        child, _ = self.add_cascade_child()

        def reparent(_):
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute('UPDATE thread_spawn_edges SET parent_thread_id=? WHERE child_thread_id=?', (parent, child))

        self.available.side_effect = reparent
        code, result = await self.cascade_close()
        self.assertEqual((code, result['archive_path']), (1, 'not_archived'))
        self.assertIn('subtree or saved profile changed', result['reason'])
        self.sleep.assert_not_called()
        self.enqueue.assert_not_called()

    async def test_cascade_reservation_requires_exact_membership_even_if_late_child_is_archived(self):
        self.configure_cascade()
        self.add_cascade_child(archived=True)
        snapshot = codex_archive.preview_snapshot(self.db)
        scope = codex_archive.cascade_digest(self.db, self.route, snapshot, [], [])
        with self.assertRaisesRegex(ValueError, 'subtree or saved profile changed'):
            await broker.start_self_archive(self.state, {**self.args, 'native_scope': scope,
                                                         'cascade': {'reviewed': [], 'deferred': [], 'held': []}})
        self.assertEqual(self.state.route('p', 'target'), self.route)
        self.available.assert_not_called()
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_cascade_queue_requires_exact_membership_even_if_late_child_is_archived(self):
        self.configure_cascade()
        self.available.side_effect = lambda _: self.add_cascade_child(archived=True)

        code, result = await self.cascade_close()

        self.assertEqual((code, result['archive_path'], result['route_removed']), (1, 'not_archived', False))
        self.assertIn('subtree or saved profile changed', result['reason'])
        self.assertEqual(self.state.route('p', 'target'), self.route)
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_legacy_reservation_refuses_even_verified_late_child_after_restart(self):
        child, _ = self.add_cascade_child(archived=True)
        _, scope = codex_archive.native_handoff_scope(self.route)
        reservation = self.state.prepare_close({**self.args, 'native_scope': scope}, self_archive=True)['route']
        self.assertEqual(json.loads(self.store.path.read_text())['version'], 4)
        self.state = broker.State(store=self.store)
        self.add_cascade_child(parent=child, archived=True)
        self.record_native_archive()

        result = await broker.finish_close(self.state, {**self.finish_args(reservation), 'timeout': .15})

        self.assertEqual((result['archive_path'], result['route_removed']), ('pending_self_archive', False))
        self.assertEqual(result['reason'], 'archive_readback_unavailable')
        self.assertEqual((result['readback'], result['root_archived']), ('unavailable', None))
        self.assertEqual(self.state.endpoints[('p', 'target')], reservation)
        self.assertIn(self.mid, self.state.messages)
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_legacy_pending_descendant_must_match_exact_archive_after_restart(self):
        child, path = self.add_cascade_child(archived=True)
        self.wake_archiving()
        self.write_rollout(path, self.sid)
        _, scope = codex_archive.native_handoff_scope(self.route)
        pending = await broker.start_self_archive(
            self.state, {**self.args, 'native_scope': scope, 'timeout': .15})
        self.assertEqual(pending['archive_path'], 'pending_self_archive')
        self.assertEqual((pending['root_archived'], pending['count']), (True, 1))
        child_row, root_row = pending['results']
        self.assertEqual((child_row['id'], child_row['archived'], child_row['reason']),
                         (child, False, pending['reason']))
        self.assertIsInstance(pending['reason'], str)
        self.assertTrue(pending['reason'])
        self.assertEqual((root_row['rollout_format'], root_row['identity']), ('jsonl', 'session_meta'))
        self.assertEqual(json.loads(self.store.path.read_text())['version'], 5)
        self.state = broker.State(store=self.store)
        self.write_rollout(path, child)
        closed = await broker.finish_close(self.state, self.finish_args(pending))
        self.assertEqual((closed['archive_path'], closed['route_removed']), ('self_archive', True))
        self.assert_only_root_entry()

    async def test_legacy_commit_rechecks_route_protection_under_reservation(self):
        child, _ = self.add_cascade_child(archived=True)
        _, scope = codex_archive.native_handoff_scope(self.route)
        reservation = self.state.prepare_close({**self.args, 'native_scope': scope}, self_archive=True)['route']
        self.record_native_archive()
        self.state.action({'op': 'register', 'project': 'p', 'name': 'worker', 'transport': 'codex',
                           'cwd': str(self.cwd), 'session': child})
        check = self.state.check_native_close
        with mock.patch.object(self.state, 'check_native_close', wraps=check) as commit_check:
            result = await broker.finish_close(self.state, self.finish_args(reservation))
        commit_check.assert_called_once_with(reservation, scope)
        self.assertEqual((result['archive_path'], result['reason'], result['count'], result['route_removed']),
                         ('pending_self_archive', 'native_close_subtree_protected', 2, False))
        self.assertEqual(self.state.endpoints[('p', 'target')], reservation)
        self.assertIn(self.mid, self.state.messages)
        self.opener.assert_not_called()
        self.enqueue.assert_not_called()

    def read_bundled_queue_help(self, argv, timeout):
        self.assertEqual(argv, [str(codex_queue.CLI), 'queue', '--help'])
        self.assertEqual(self.signatures.call_args_list[-2:], [
            mock.call(self.app, codex_wake_open.APP_SIGNATURE),
            mock.call(codex_queue.CLI_BUNDLE, codex_queue.SIGNATURE),
        ])
        return self.queue_help

    def record_archive_bit(self, rollout):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE threads SET archived=1, rollout_path=? WHERE id=?', (str(rollout), self.sid))

    def record_native_archive(self):
        self.rollout.rename(self.archived_rollout)
        self.record_archive_bit(self.archived_rollout)

    def archive_events(self):
        return [(event['archive_path'], event['note']) for event in self.state.events
                if event['type'] == 'close_archive']

    def finish_args(self, result):
        return {**self.address, 'close_id': result['closing'], 'session': self.sid, 'timeout': 1}

    def prepare_stop_retro(self):
        row = retros.record('p', None, 'target', None, self.sid, reason='fixture', urgency='stop')
        store = self.cwd.parent / 'retros.jsonl'
        return {'store': str(store), 'row': row, 'target': 'caller'}

    def assert_closed(self, result, path, note):
        self.assertTrue(result['route_removed'])
        self.assertEqual(result['archive_path'], path)
        self.assertEqual(result['note'], note)
        self.assertEqual(self.archive_events()[-1], (path, note))
        self.assertNotIn(('p', 'target'), self.state.endpoints)
        self.assertNotIn(self.mid, self.state.messages)
        self.assertEqual(result['correspondence_cleanup']['removed'], 1)
        codex_preview.verify_archive(self.route)

    def assert_refused_keeps_open_route(self, result, reason):
        self.assertEqual(result['archive_path'], 'not_archived')
        self.assertFalse(result['route_removed'])
        self.assertEqual(result['reason'], reason)
        self.assertEqual(result['note'], reason)
        self.assertEqual(self.archive_events(), [('not_archived', reason)])
        self.assertEqual(self.state.route('p', 'target'), self.route)
        self.assertEqual(broker.State(store=self.store).route('p', 'target'), self.route)
        self.assertEqual(self.state.messages[self.mid]['state'], 'done')

    def assert_retro_discarded(self, retro):
        self.assertFalse(Path(retro['store']).exists())
        self.assertEqual(list((self.store.directory / 'pending-close-retros').iterdir()), [])

    async def test_exact_entry_archives_and_releases_only_after_readback(self):
        calls = []

        def submit(thread, prompt):
            self.assertEqual(thread, self.sid)
            self.assertEqual(prompt, 'Archive this Codex Desktop thread now. Call the Codex app '
                             f'set_thread_archived tool with threadId "{self.sid}", hostId "local", '
                             'source "codex", and archived true. Take no other action.')
            self.assertTrue(self.state.endpoints[('p', 'target')]['closing_self_archive'])
            self.assertEqual(self.state.messages[self.mid]['state'], 'done')
            calls.append(('enqueue', thread))
            return self.queue_id

        def open_wake(thread, timeout):
            calls.append(('wake', thread))
            self.record_native_archive()

        self.enqueue.side_effect = submit
        self.opener.side_effect = open_wake
        result = await broker.start_self_archive(self.state, self.args)
        self.assert_closed(result, 'self_archive', 'Queued self-archive verified')
        self.assertEqual(calls, [('enqueue', self.sid), ('wake', self.sid)])
        self.assertIs(result['wake_requested'], True)
        self.assertNotIn('wake_reason', result)

    async def test_queue_preflight_archives_exact_folderless_thread_without_recreating_workspace(self):
        self.cwd.rmdir()
        self.available.side_effect = self.real_check_available

        def archive_after_wake(thread, _timeout):
            self.assertEqual(thread, self.sid)
            self.assertFalse(self.cwd.exists())
            self.assertTrue(self.state.endpoints[('p', 'target')]['closing_self_archive'])
            self.record_native_archive()

        self.opener.side_effect = archive_after_wake
        with (mock.patch.object(codex_queue, 'default_stores', return_value=(self.db, self.db)),
              mock.patch.object(codex_queue, 'desktop_queue_owner', return_value=123) as owner):
            result = await broker.start_self_archive(self.state, self.args)
        self.assert_closed(result, 'self_archive', 'Queued self-archive verified')
        self.assertFalse(self.cwd.exists())
        owner.assert_called_once()
        self.enqueue.assert_called_once()
        self.assertEqual(self.enqueue.call_args.args[0], self.sid)
        self.opener.assert_called_once()
        self.assertIs(result['wake_requested'], True)

    async def test_queue_launch_refusal_reopens_route_without_touching_codex(self):
        self.enqueue.side_effect = self.real_enqueue
        retro = self.prepare_stop_retro()
        before = self.db.read_bytes()
        with mock.patch.object(codex_queue.subprocess, 'Popen',
                               side_effect=OSError('fixture launch failure at /private/codex')) as launch:
            result = await broker.start_self_archive(self.state, {**self.args, 'retro': retro})
        reason = 'Codex Desktop queue CLI could not be started. No self-archive entry was submitted.'
        self.assert_refused_keeps_open_route(result, reason)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertTrue(self.rollout.exists())
        self.assert_retro_discarded(retro)
        launch.assert_called_once()
        self.enqueue.assert_called_once()
        self.opener.assert_not_called()
        self.assertIs(result['wake_requested'], False)
        self.assertEqual(result['wake_reason'], 'No queue entry was accepted')

    async def test_queue_holder_conflict_is_returned_as_the_not_archived_reason(self):
        conflict = codex_queue.QueueOwnerUnavailable('Queue holders: pid 42, pid 43.')
        self.available.side_effect = conflict
        result = await broker.start_self_archive(self.state, self.args)
        self.assert_refused_keeps_open_route(result, f'{conflict} No self-archive entry was submitted.')
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_cli_close_signature_failure_keeps_reason_and_cause_in_note(self):
        # Codesign has no limit (#380); a failed requirement still refuses on its result.
        self.configure_cascade()
        self.available.side_effect = self.real_check_available
        self.signatures.side_effect = codex_queue.subprocess.CalledProcessError(1, ['private diagnostic'])

        code, result = await self.cascade_close()

        reason = 'Codex Desktop queue CLI signature check failed. No self-archive entry was submitted.'
        self.assertEqual((code, result['archive_path'], result['reason']), (1, 'not_archived', reason))
        self.assertEqual(result['note'], f'{reason} requirement_not_met (exit code 1).')
        self.assertEqual(self.state.route('p', 'target'), self.route)
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_subtree_recheck_error_releases_route_and_staged_retro(self):
        retro = self.prepare_stop_retro()
        reason = 'Codex native close has an unarchived descendant'
        with mock.patch.object(codex_archive, 'native_handoff_scope',
                               side_effect=[(set(), self.args['native_scope']), ValueError(reason)]):
            result = await broker.start_self_archive(self.state, {**self.args, 'retro': retro})
        self.assert_refused_keeps_open_route(result, reason)
        self.assert_retro_discarded(retro)
        self.enqueue.assert_not_called()

    async def test_deadline_before_submission_releases_route_and_staged_retro(self):
        retro = self.prepare_stop_retro()
        with mock.patch.object(broker, 'time', wraps=broker.time) as clock:
            clock.monotonic.return_value = 10

            def expire_after_preflight(route):
                self.assertTrue(route['closing_self_archive'])
                clock.monotonic.return_value = 12

            self.available.side_effect = expire_after_preflight
            result = await broker.start_self_archive(self.state, {**self.args, 'retro': retro})
        self.assert_refused_keeps_open_route(
            result, 'Codex self-archive deadline expired before queue submission; retry with --timeout 180')
        self.assert_retro_discarded(retro)
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_broker_default_enqueues_after_slow_preflight(self):
        args = {key: value for key, value in self.args.items() if key != 'timeout'}
        self.wake_archiving()
        with mock.patch.object(broker, 'time', wraps=broker.time) as clock:
            clock.monotonic.return_value = 100

            def slow_queue_check(_route):
                # The read-only checks get no deadline (#380); the close --timeout still bounds submission.
                clock.monotonic.return_value = 230

            self.available.side_effect = slow_queue_check
            result = await broker.start_self_archive(self.state, args)
        self.assert_closed(result, 'self_archive', 'Queued self-archive verified')
        self.assert_only_root_entry()
        # The submit runs to completion; the deadline only refused before it (#383).
        self.assertEqual(len(self.enqueue.call_args.args), 2)

    async def test_confirmed_enqueue_that_consumes_close_deadline_still_wakes(self):
        with mock.patch.object(broker, 'time', wraps=broker.time) as clock:
            clock.monotonic.return_value = 10

            def submit(*_):
                clock.monotonic.return_value = 11
                return self.queue_id

            self.enqueue.side_effect = submit
            result = await broker.start_self_archive(self.state, self.args)
        self.assertEqual(result['archive_path'], 'pending_self_archive')
        self.assertEqual(result['reason'], 'archive_readback_timeout')
        self.assertIs(result['wake_requested'], True)
        self.opener.assert_called_once()
        self.assertEqual(self.opener.call_args.args[0], self.sid)
        # Codesign has no limit on a loaded machine (#380); only the open request is bounded.
        self.assertNotIn('timeout', codex_queue.verify_signature.call_args.kwargs)
        self.assertEqual(self.opener.call_args.args[1], codex_wake_open.OPEN_WAKE_TIMEOUT)

    async def test_existing_archive_bit_without_native_rollout_is_refused(self):
        self.record_archive_bit(self.rollout)
        self.available.side_effect = broker.ThreadArchived()
        before = self.db.read_bytes()
        result = await broker.start_self_archive(self.state, self.args)
        self.assert_refused_keeps_open_route(result, 'Existing archive bit has no verified native archive')
        self.assertEqual(self.db.read_bytes(), before)
        self.enqueue.assert_not_called()

    async def test_existing_native_archive_is_verified_without_queue(self):
        self.record_native_archive()
        self.available.side_effect = broker.ThreadArchived()
        result = await broker.start_self_archive(self.state, self.args)
        self.assert_closed(result, 'self_archive', 'Thread already natively archived; archive verified')
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()
        self.assertIs(result['wake_requested'], False)

    async def test_missing_wake_capability_keeps_accepted_entry_and_archive_readback(self):
        self.queue_help = self.queue_help.replace('      --disable <FEATURE>\n', '')

        def submit(*_):
            self.record_native_archive()
            return self.queue_id

        self.enqueue.side_effect = submit
        result = await broker.start_self_archive(self.state, self.args)
        self.assert_closed(result, 'self_archive', 'Queued self-archive verified')
        self.enqueue.assert_called_once()
        self.opener.assert_not_called()
        self.assertIs(result['closing_self_archive_enqueued'], True)
        self.assertIs(result['wake_requested'], False)
        self.assertEqual(result['wake_reason'], 'The signed Codex Desktop queue help does not advertise --disable')

    async def test_opener_failure_keeps_close_pending_without_a_second_open(self):
        self.opener.side_effect = OSError('fixture opener failure')
        result = await broker.start_self_archive(self.state, {**self.args, 'timeout': 0.15})
        self.assertEqual(result['archive_path'], 'pending_self_archive')
        self.assertIs(result['wake_requested'], False)
        self.assertIn('could not be confirmed', result['wake_reason'])
        self.record_native_archive()
        finished = await broker.finish_close(self.state, self.finish_args(result))
        self.assert_closed(finished, 'self_archive', 'Queued self-archive verified')
        self.assertIs(finished['wake_requested'], False)
        self.enqueue.assert_called_once()
        self.opener.assert_called_once()

    async def test_timeout_keeps_durable_guard_and_finish_wakes_once_before_verification(self):
        retro = self.prepare_stop_retro()
        result = await broker.start_self_archive(self.state, {**self.args, 'timeout': 0.15, 'retro': retro})
        self.assertEqual(result['archive_path'], 'pending_self_archive')
        self.assertIs(result['wake_requested'], True)
        self.assertFalse(result['route_removed'])
        self.assertEqual(self.archive_events(), [
            ('pending_self_archive', 'Codex self-archive is not yet verified; verify with --finish')])
        self.assertEqual(result['reason'], 'archive_bit_unset')
        self.assertEqual(self.state.messages[self.mid]['state'], 'done')
        self.assertFalse(Path(retro['store']).exists())
        self.assertEqual(set(self.state.messages), {self.mid})
        restored = broker.State(store=self.store)
        self.assertTrue(restored.endpoints[('p', 'target')]['closing_self_archive'])
        self.assertIs(restored.endpoints[('p', 'target')]['closing_self_archive_enqueued'], True)
        self.assertEqual(json.loads(self.store.path.read_text())['version'], 5)
        self.assertEqual(restored.messages[self.mid]['state'], 'done')
        with self.assertRaisesRegex(ValueError, 'already reserved'):
            await broker.start_self_archive(restored, self.args)
        with self.assertRaisesRegex(ValueError, 'does not use a close operator'):
            restored.dispatch_close(self.finish_args(result))
        with self.assertRaisesRegex(ValueError, 'route is closing'):
            restored.route('p', 'target')
        self.state = restored
        self.record_archive_bit(self.rollout)
        calls = mock.Mock()
        calls.attach_mock(self.opener, 'wake')
        with mock.patch.object(broker, 'verify_self_archive_readback',
                               wraps=broker.verify_self_archive_readback) as readback:
            calls.attach_mock(readback, 'verify')
            unverified = await broker.finish_close(restored, {**self.finish_args(result), 'timeout': 0.1})
        self.assertEqual(unverified['archive_path'], 'pending_self_archive')
        self.assertEqual(unverified['reason'], 'rollout_location_differs')
        self.assertIs(unverified['wake_requested'], True)
        self.assertEqual([call[0] for call in calls.mock_calls[:3]], ['verify', 'wake', 'verify'])
        self.assertFalse(Path(retro['store']).exists())
        self.record_native_archive()
        with mock.patch.object(restored, 'routing_remove', side_effect=OSError('fixture route save failure')):
            incomplete = await broker.finish_close(restored, self.finish_args(result))
        self.assertFalse(incomplete['route_removed'])
        self.assertEqual(retros.rows(Path(retro['store']), 'p'), [retro['row']])
        finished = await broker.finish_close(restored, self.finish_args(result))
        self.assertTrue(finished['route_removed'])
        self.assertNotIn(self.mid, restored.messages)
        self.assertEqual(retros.rows(Path(retro['store']), 'p'), [retro['row']])
        self.assertEqual(set(restored.messages), {finished['notification']['id']})
        self.assertEqual(finished['notification'], incomplete['notification'])
        self.enqueue.assert_called_once()
        self.assertEqual([call.args[0] for call in self.opener.call_args_list], [self.sid, self.sid])
        self.assertIs(finished['wake_requested'], False)
        self.assertEqual(finished['wake_reason'], 'Thread was already natively archived')

    async def test_uncertain_acceptance_keeps_guard_without_fallback(self):
        self.enqueue.side_effect = broker.DeliveryError('ambiguous queue receipt', uncertain=True)
        result = await broker.start_self_archive(self.state, self.args)
        self.assertEqual(result['archive_path'], 'pending_self_archive')
        self.assertEqual(self.archive_events(), [
            ('pending_self_archive', 'Queue acceptance is uncertain; verify with --finish')])
        self.assertEqual(result['reason'], 'queue_acceptance_uncertain')
        self.assertEqual(self.state.endpoints[('p', 'target')]['closing'], result['closing'])
        self.assertEqual(self.state.messages[self.mid]['state'], 'done')
        self.enqueue.assert_called_once()
        self.opener.assert_not_called()
        self.assertIs(result['wake_requested'], False)
        self.assertEqual(result['wake_reason'], 'Queue acceptance is uncertain')
        restored = broker.State(store=self.store)
        self.assertEqual(json.loads(self.store.path.read_text())['version'], 4)
        finished = await broker.finish_close(restored, {**self.finish_args(result), 'timeout': 0.1})
        self.assertEqual(finished['archive_path'], 'pending_self_archive')
        self.assertIs(finished['wake_requested'], False)
        self.assertEqual(finished['wake_reason'], 'Self-archive queue acceptance was not confirmed')
        self.enqueue.assert_called_once()
        self.opener.assert_not_called()

    async def test_explicit_requeue_confirms_once_and_verifies(self):
        self.configure_cascade()
        pending = await self.restore_reviewed_reservation(enqueued=False)
        route = self.state.endpoints[('p', 'target')]
        ordinary = await broker.finish_close(self.state, {**self.finish_args(route), 'timeout': 0.1})
        self.assertEqual(ordinary['archive_path'], 'pending_self_archive')
        self.enqueue.assert_not_called()

        def archive_after_confirm(thread, _timeout):
            restored = broker.State(store=self.store)
            self.assertIs(restored.endpoints[('p', 'target')]['closing_self_archive_enqueued'], True)
            self.record_native_archive()

        self.opener.side_effect = archive_after_confirm
        code, result = await self.cascade_cli('--finish', pending['close_id'], '--expect-session', self.sid,
                                              '--requeue-self-archive')
        self.assertEqual((code, result.get('archived')), (0, True), result)
        self.assertTrue(result['route_removed'])
        self.assert_only_root_entry()

    async def test_explicit_requeue_refuses_confirmed_archived_or_wrong_session(self):
        self.configure_cascade()
        pending = await self.restore_reviewed_reservation()
        flags = ('--finish', pending['close_id'], '--requeue-self-archive', '--expect-session')
        code, result = await self.cascade_cli(*flags, self.sid)
        self.assertEqual((code, result),
                         (1, {'error': 'Self-archive queue acceptance is already confirmed; use ordinary --finish'}))
        code, result = await self.cascade_cli(*flags, str(uuid.uuid4()))
        self.assertEqual(code, 1)
        self.assertIn('generation or session does not match', result['error'])
        self.state.routing_change('endpoints', ('p', 'target'), self.route)
        pending = await self.restore_reviewed_reservation(enqueued=False)
        self.record_native_archive()
        code, result = await self.cascade_cli('--finish', pending['close_id'], '--expect-session', self.sid,
                                              '--requeue-self-archive')
        self.assertEqual(code, 1)
        self.assertIn('archive bit is already set', result['error'])
        self.enqueue.assert_not_called()
        self.opener.assert_not_called()

    async def test_explicit_requeue_lost_receipt_spends_override_across_restart(self):
        route = self.state.prepare_close(self.args, self_archive=True)['route']
        self.enqueue.side_effect = broker.DeliveryError('ambiguous queue receipt', uncertain=True)
        args = {**self.finish_args(route), 'timeout': 2}
        outcomes = await asyncio.gather(
            broker.finish_close(self.state, args, requeue=True),
            broker.finish_close(self.state, args, requeue=True),
            return_exceptions=True,
        )
        attempts = [outcome for outcome in outcomes if isinstance(outcome, dict)]
        refusals = [outcome for outcome in outcomes if isinstance(outcome, ValueError)]
        self.assertEqual((len(attempts), len(refusals)), (1, 1), outcomes)
        attempted, = attempts
        refused, = refusals
        self.assertEqual(attempted['reason'], 'queue_acceptance_uncertain')
        self.assertFalse(attempted['wake_requested'])
        self.assertIn('already attempted', str(refused))
        restored = broker.State(store=self.store)
        with self.assertRaisesRegex(ValueError, 'already attempted'):
            await broker.finish_close(restored, args, requeue=True)
        self.enqueue.assert_called_once()
        self.opener.assert_not_called()

    async def assert_mail_progress_during_self_archive_submit(self, *, requeue):
        self.state.action({'op': 'register', 'project': 'p', 'name': 'other', 'cwd': str(self.cwd)})
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def blocked_enqueue(*_args):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(15):
                raise AssertionError('Test did not release the queue submission')
            return self.queue_id

        self.enqueue.side_effect = blocked_enqueue
        self.opener.side_effect = lambda *_args: self.record_native_archive()
        if requeue:
            route = self.state.prepare_close(self.args, self_archive=True)['route']
            close = broker.finish_close(self.state, {**self.finish_args(route), 'timeout': 15}, requeue=True)
        else:
            close = broker.start_self_archive(self.state, {**self.args, 'timeout': 15})
        task = asyncio.create_task(close)
        try:
            await asyncio.wait_for(entered.wait(), 5)
            mail = await asyncio.wait_for(self.state.action_async({
                'op': 'send', 'project': 'p', 'sender': 'caller', 'recipient': 'other',
                'body': 'independent mail', 'key': 'while-queue-blocked',
            }), 3)
            self.assertEqual((mail['state'], task.done()), ('pending', False))
            route = self.state.endpoints[('p', 'target')]
            self.assertIs(route.get('closing_self_archive_requeued'), True if requeue else None)
            if not requeue:
                with self.assertRaisesRegex(ValueError, 'initial self-archive submission is in progress'):
                    await broker.finish_close(self.state, self.finish_args(route), requeue=True)
        finally:
            release.set()
            result = await task
        self.assertTrue(result['route_removed'])
        self.enqueue.assert_called_once()

    async def test_initial_self_archive_submit_does_not_block_unrelated_mail(self):
        await self.assert_mail_progress_during_self_archive_submit(requeue=False)

    async def test_explicit_requeue_submit_does_not_block_unrelated_mail(self):
        await self.assert_mail_progress_during_self_archive_submit(requeue=True)

    async def test_unfinished_correspondence_still_blocks_reservation(self):
        notice = self.state.action({'op': 'send', 'project': 'p', 'sender': 'target',
                                    'recipient': 'caller', 'body': 'Ordinary unfinished work', 'key': 'ordinary'})
        with self.assertRaisesRegex(ValueError, 'unfinished correspondence'):
            await broker.start_self_archive(self.state, self.args)
        self.assertEqual(self.state.messages[notice['id']]['state'], 'pending')
        self.assertEqual(self.state.endpoints[('p', 'target')], self.route)
        self.assertEqual(self.archive_events(), [])
        self.enqueue.assert_not_called()

    async def test_close_from_target_workspace_records_stop_retro_once_after_verification(self):
        store = self.cwd.parent / 'retros.jsonl'
        loop = asyncio.get_running_loop()
        caller_cwd = self.cwd / 'nested'
        caller_cwd.mkdir()

        def request(path, args, timeout=10):
            async def dispatch():
                if args['op'] == 'close-self-archive':
                    return await broker.start_self_archive(self.state, args)
                if args['op'] == 'close-finish':
                    return await broker.finish_close(self.state, args)
                return await self.state.action_async(args)

            return asyncio.run_coroutine_threadsafe(dispatch(), loop).result(timeout)

        def close_session(route, timeout, **options):
            self.assertTrue(options['prefer_native']())
            snapshot = codex_archive.preview_snapshot(self.db)
            return {'status': 'awaiting_native_archive',
                    'native_scope': codex_archive.cascade_digest(self.db, route, snapshot, [], []),
                    'cascade': {'reviewed': [], 'deferred': [], 'held': []},
                    'results': [{'id': self.sid, 'status': 'awaiting_native_archive'}], 'count': 0}

        def enqueue(*_):
            self.assertFalse(store.exists())
            self.assertEqual(set(self.state.messages), {self.mid})
            self.record_native_archive()

        def scan_cwds(*, skip, cwd_only):
            self.assertTrue(cwd_only)
            self.assertEqual(Path.cwd(), caller_cwd)
            self.assertEqual(skip, (os.getpid(),))
            self.assertEqual(self.state.endpoints[('p', 'target')], self.route)
            rows = [(os.getpid(), 'bridge', str(caller_cwd))]
            return [row for row in rows if row[0] not in skip]

        self.enqueue.side_effect = enqueue
        with mock.patch.object(bridge.broker, 'request', side_effect=request), \
                mock.patch.object(bridge, 'close_session', side_effect=close_session), \
                mock.patch.object(codex_archive.wt, 'open_files', side_effect=scan_cwds) as scan:
            previous_cwd = Path.cwd()
            try:
                os.chdir(caller_cwd)
                code, result = await asyncio.to_thread(
                    run, ['--socket', str(self.cwd.parent / 'fixture.sock'), 'close', 'target', '--project', 'p',
                          '--state-dir', str(self.store.directory), '--archive', '--no-retro', 'fixture',
                          '--urgency', 'stop', '--notify', 'caller', '--store', str(store)])
            finally:
                os.chdir(previous_cwd)
            scan.assert_called_once()
            self.assertEqual((code, result['archive_path'], result['route_removed']), (0, 'self_archive', True))
            self.assertIs(result['wake_requested'], True)
            retry_code, _ = await asyncio.to_thread(
                run, ['--socket', str(self.cwd.parent / 'fixture.sock'), 'close', 'target', '--project', 'p',
                      '--finish', result['close_id'], '--expect-session', self.sid])
        self.assertEqual(retry_code, 1)
        self.opener.assert_called_once()
        row, = retros.rows(store, 'p')
        self.assertEqual((row['id'], row['urgency']), (result['retro_id'], 'stop'))
        notice, = self.state.messages.values()
        self.assertEqual((notice['id'], notice['sender'], notice['state']),
                         (result['notification']['id'], 'target', 'pending'))
        self.assertEqual(self.archive_events(), [('self_archive', 'Queued self-archive verified')])
        self.enqueue.assert_called_once()

    async def test_busy_thread_accepts_entry_and_archives_after_active_turn(self):
        turn_finished = asyncio.Event()
        loop = asyncio.get_running_loop()

        async def complete_turn():
            await turn_finished.wait()
            self.assertIn('closing', self.state.endpoints[('p', 'target')])
            self.assertEqual(self.state.messages[self.mid]['state'], 'done')
            self.assertEqual(self.archive_events(), [])
            self.record_native_archive()

        def submit(thread, prompt):
            self.assertFalse(turn_finished.is_set())
            loop.call_soon_threadsafe(turn_finished.set)

        self.enqueue.side_effect = submit
        result, _ = await asyncio.gather(broker.start_self_archive(self.state, self.args), complete_turn())
        self.assert_closed(result, 'self_archive', 'Queued self-archive verified')
        self.enqueue.assert_called_once()


class SelfArchiveSelectionTests(unittest.TestCase):
    def test_cli_close_reports_queue_conflict_when_workspace_scan_refuses_first(self):
        conflict = codex_queue.QueueOwnerUnavailable('Queue holders: pid 42, pid 43.')
        with RunningBroker() as server:
            sid = str(uuid.uuid4())
            server.call('register', name='target', project='p', transport='codex',
                        session=sid, cwd=server.temp.name)
            refused = {'session': sid, 'archived': False, 'closed': False, 'count': 0,
                       'results': [{'id': sid, 'status': 'refused',
                                    'refusals': [{'id': sid, 'reason': 'running_process_cwd'}]}]}
            with (mock.patch.object(bridge, 'close_session', return_value=refused),
                  mock.patch.object(codex_queue, 'owner_refusal', return_value=conflict)):
                code, result = run(['--socket', server.path, 'close', 'target', '--project', 'p',
                                    '--state-dir', server.state_dir, '--archive', '--no-retro', 'fixture'])
            self.assertEqual((code, result['status'], result['route_removed']), (1, 'not_archived', False))
            # The busy folder is the reason; the owner detail says why its helpers were not exempt (#373).
            self.assertEqual(result['reason'], 'A running process uses this Codex thread’s folder, so it was '
                             f'not archived. Desktop helpers there could not be exempted: {conflict} '
                             'No Desktop queue entry was submitted.')
            self.assertEqual(result['results'], refused['results'])
            self.assertEqual(len(server.call('routes', project='p')), 1)

    def test_policy_off_skips_queue_and_uses_direct_native_archive(self):
        with RunningBroker() as server:
            sid = str(uuid.uuid4())
            route = server.call('register', name='target', project='p', transport='codex',
                                session=sid, cwd=server.temp.name)
            Path(server.state_dir, 'policy.json').write_text(json.dumps({'codex_self_archive': False}))

            def close_session(target, timeout, **options):
                self.assertEqual(target, route)
                self.assertFalse(options['prefer_native']())
                return {'closed': True, 'archived': True, 'method': 'archive', 'session': sid}

            with mock.patch.object(bridge, 'close_session', side_effect=close_session), \
                    mock.patch.object(codex_queue, 'check_available', side_effect=codex_queue.QueueUnavailable()) as queue:
                code, result = run(['--socket', server.path, 'close', 'target', '--project', 'p',
                                    '--state-dir', server.state_dir, '--archive', '--no-retro', 'fixture'])
            queue.assert_not_called()
            self.assertEqual((code, result['archived'], result['route_removed']), (0, True, True))
            self.assertEqual(server.call('routes', project='p'), [])
