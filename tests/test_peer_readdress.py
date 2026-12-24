"""Issue #257: pending mail to an unreachable Claude session follows its route name to a new session."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import broker
import route_store
import sessions
from support import RunningBroker

UNREACHABLE = {'state': 'unsupported', 'code': 'no_desktop_session', 'reason': 'gone'}


class ReaddressTests(unittest.TestCase):
    def setUp(self):
        self.old, self.new = str(uuid.uuid4()), str(uuid.uuid4())
        self.keys = 0

    def start(self, server):
        self.cwd = server.temp.name
        server.call('register', project='demo', name='codex-worker', cwd=self.cwd)
        server.call('register', project='demo', name='claude-tower', cwd=self.cwd,
                    transport='claude-peer', session=self.old)

    def send(self, server, channel=None):
        self.keys += 1
        fields = {'channel': channel} if channel else {'recipient': 'claude-tower'}
        return server.call('send', project='demo', sender='codex-worker', body='DONE',
                           key=f'k{self.keys}', **fields)['id']

    def fail_push(self, server, mid, wake=UNREACHABLE):
        server.call('claim', id=mid)
        return server.call('finish', id=mid, state='pending', event='push_failed',
                           note='push_failed: session not running', wake=wake)

    def reregister(self, server, cwd=None):
        server.call('unregister', project='demo', name='claude-tower')
        return server.call('register', project='demo', name='claude-tower', cwd=cwd or self.cwd,
                           transport='claude-peer', session=self.new)

    def inbox(self, server):
        return {row['id']: row for row in server.call('inbox', project='demo', name='claude-tower')}

    def test_pending_reply_to_an_unreachable_session_moves_and_stays_moved_after_restart(self):
        with RunningBroker() as server:
            self.start(server)
            mid = self.send(server)
            self.fail_push(server, mid)
            self.assertTrue(server.call('show', id=mid)['wakes'])
            self.assertFalse(self.inbox(server)[mid]['route_dropped'])
            server.call('unregister', project='demo', name='claude-tower')
            self.assertTrue(self.inbox(server)[mid]['route_dropped'])
            result = server.call('register', project='demo', name='claude-tower', cwd=self.cwd,
                                 transport='claude-peer', session=self.new)
            self.assertEqual((result['readdressed'], result['readdressed_ids']), (1, [mid]))
            self.assertNotIn('readdressed', server.call('routes', project='demo')[-1])
            moved = server.call('show', id=mid)
            self.assertEqual((moved['state'], moved['route']['session']), ('pending', self.new))
            self.assertNotIn('wakes', moved)
            self.assertIn('readdressed from Claude session', moved['note'])
            self.assertFalse(self.inbox(server)[mid]['route_dropped'])
            # Retrying the same registration moves nothing more.
            again = server.call('register', project='demo', name='claude-tower', cwd=self.cwd,
                                transport='claude-peer', session=self.new)
            self.assertEqual(again['readdressed'], 0)
            server.restart()
            kept = server.call('show', id=mid)
            self.assertEqual((kept['state'], kept['route']['session']), ('pending', self.new))

    def test_nothing_moves_without_wake_evidence_when_submitted_on_a_channel_or_in_another_directory(self):
        with RunningBroker() as server:
            self.start(server)
            silent = self.send(server)  # never pushed: no wake record
            reached = self.send(server)
            server.call('claim', id=reached)
            server.call('finish', id=reached, state='submitted', event='pushed', note='pushed', wake=UNREACHABLE)
            server.call('channel-bind', project='demo', name='handoff', owner='claude-tower', description='handoff')
            on_channel = self.send(server, channel='handoff')
            self.fail_push(server, on_channel)
            server.call('channel-close', project='demo', name='handoff', expect_generation=1)
            elsewhere = self.send(server)
            self.fail_push(server, elsewhere)
            other = tempfile.TemporaryDirectory(prefix='abr-', dir='/tmp')
            self.addCleanup(other.cleanup)
            result = self.reregister(server, cwd=other.name)
            self.assertEqual((result['readdressed'], result['readdressed_ids']), (0, []))
            for mid, state in ((silent, 'pending'), (reached, 'submitted'),
                               (on_channel, 'pending'), (elsewhere, 'pending')):
                stored = server.call('show', id=mid)
                self.assertEqual((stored['state'], stored['route']['session']), (state, self.old))
            rows = self.inbox(server)
            self.assertTrue(rows[silent]['route_dropped'])
            self.assertTrue(rows[elsewhere]['route_dropped'])

    def test_the_same_directory_moves_only_the_message_with_wake_evidence(self):
        with RunningBroker() as server:
            self.start(server)
            silent = self.send(server)
            failed = self.send(server)
            self.fail_push(server, failed, wake={'state': 'failed', 'code': 'live_unreachable'})
            result = self.reregister(server)
            self.assertEqual(result['readdressed_ids'], [failed])
            self.assertEqual(server.call('show', id=silent)['route']['session'], self.old)
            self.assertTrue(self.inbox(server)[silent]['route_dropped'])

    def test_register_cli_prints_the_moved_ids_and_pushes_nothing(self):
        with RunningBroker() as server:
            self.start(server)
            mid = self.send(server)
            self.fail_push(server, mid)
            server.call('unregister', project='demo', name='claude-tower')
            out = io.StringIO()
            env = {'CLAUDE_CONFIG_DIR': server.temp.name}
            with mock.patch.dict(os.environ, env), mock.patch('sys.stdout', out):
                code = bridge.main(['--socket', server.path, 'register', 'claude-tower', '--project', 'demo',
                                    '--cwd', self.cwd,
                                    '--transport', 'claude-peer', '--session', self.new])
            self.assertEqual(code, 0)
            printed = json.loads(out.getvalue())
            self.assertEqual((printed['readdressed'], printed['readdressed_ids']), (1, [mid]))
            stored = server.call('show', id=mid)
            self.assertEqual([(e['state'], e.get('event')) for e in stored['events']][-1], ('pending', None))
            self.assertEqual(stored['state'], 'pending')


class DesktopFixture(unittest.TestCase):
    """Synthetic Desktop metadata and an empty CLI registry; no real file is read."""
    HOST = 'local_11111111-2222-3333-4444-555555555555'

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='abs-', dir='/tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.registry = self.root / 'config' / 'sessions'
        self.registry.mkdir(parents=True)
        self.desktop = self.root / 'desktop'
        self.desktop.mkdir()
        self.old, self.middle, self.new = (str(uuid.uuid4()) for _ in range(3))
        env = mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.root / 'config'),
                                           'CLAUDE_DESKTOP_SESSIONS_DIR': str(self.desktop)})
        env.start()
        self.addCleanup(env.stop)

    def copy(self, folder, current=None, prior=None, host=HOST):
        path = self.desktop / folder / f'{host}.json'
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({'sessionId': host, 'cliSessionId': current or self.new, 'isArchived': False,
                                    'priorCliSessionIds': [self.old] if prior is None else prior}))
        return path

    def cleared(self, prior=None):
        for folder in ('a', 'b'):
            self.copy(folder, prior=prior)


class ClaudeSuccessorProofTests(DesktopFixture):
    def refused(self, reason):
        with self.assertRaisesRegex(sessions.DiscoveryError, reason):
            sessions.claude_desktop_successor(self.old)

    def test_a_cleared_session_and_a_twice_cleared_one_name_the_current_session(self):
        for prior in ([self.old], [self.old, self.middle], [self.middle, self.old]):
            with self.subTest(prior=prior):
                self.cleared(prior)
                self.assertEqual(sessions.claude_desktop_successor(self.old),
                                 {'session': self.new, 'host_session_id': self.HOST})

    def test_a_paused_or_unrelated_session_is_not_proof(self):
        self.refused('no Claude Desktop metadata names')
        self.copy('a', prior=[self.middle])
        self.refused('no Claude Desktop metadata names')
        self.copy('a', current=self.old, prior=[])
        self.refused('may only be paused')
        self.copy('a', current=self.old)  # Went back to the old session.
        self.refused('may only be paused')

    def test_copies_that_disagree_or_cannot_be_read_are_not_proof(self):
        self.cleared()
        self.copy('b', current=self.middle)
        self.refused('disagree')
        self.copy('b', prior=[self.middle])
        self.refused('disagree')
        self.copy('b', current=self.old, prior=[])
        self.refused('may only be paused')
        for text in ('{', '[]', '{"priorCliSessionIds": ["%s"' % self.old):
            with self.subTest(text=text):
                self.copy('b').write_text(text)
                self.refused('unreadable')
        self.copy('b').write_text(json.dumps({'sessionId': self.HOST, 'priorCliSessionIds': [self.old]}))
        self.refused('disagree')
        self.copy('b')
        self.copy('a', current='not-a-session')
        self.copy('b', current='not-a-session')
        self.refused('names no current session')

    @unittest.skipIf(os.geteuid() == 0, 'root reads every folder')
    def test_a_folder_that_cannot_be_listed_is_not_proof(self):
        self.cleared()
        (self.desktop / 'b').chmod(0)
        self.addCleanup((self.desktop / 'b').chmod, 0o700)
        self.refused('unreadable')

    def test_two_host_sessions_that_name_the_session_are_not_proof(self):
        other = 'local_99999999-2222-3333-4444-555555555555'
        for current, prior in ((self.new, [self.old]), (self.old, [])):
            with self.subTest(current=current):
                self.cleared()
                self.copy('c', current=current, prior=prior, host=other)
                self.refused('2 Claude Desktop sessions name')

    def test_a_live_or_unreadable_process_record_is_not_proof(self):
        self.cleared()
        record = self.registry / f'{os.getpid()}.json'
        # Alive without an inbox: unreachable for a push, but still running.
        for text in (json.dumps({'pid': os.getpid(), 'sessionId': self.old}), '{'):
            with self.subTest(text=text):
                record.write_text(text)
                self.refused('a live process may still run')
        record.write_text(json.dumps({'pid': os.getpid(), 'sessionId': self.new}))
        self.assertEqual(sessions.claude_desktop_successor(self.old)['session'], self.new)
        record.unlink()
        self.registry.rmdir()
        self.refused('a live process may still run')


class ClearedRouteRegisterTests(DesktopFixture):
    def start(self, server):
        self.cwd = str(Path(server.temp.name).resolve())
        server.call('register', project='demo', name='asker', cwd=self.cwd)
        server.call('register', project='demo', name='worker', cwd=self.cwd, transport='claude-peer', session=self.old)
        self.route = server.call('routes', project='demo')[-1]

    def register(self, server, session=None, cwd=None, *extra):
        out = io.StringIO()
        with mock.patch('sys.stdout', out):
            code = bridge.main(['--socket', server.path, 'register', 'worker', '--project', 'demo', '--transport',
                                'claude-peer', '--session', session or self.new, '--cwd', cwd or self.cwd, *extra])
        return code, json.loads(out.getvalue())

    def send(self, server, key, **fields):
        return server.call('send', project='demo', sender='asker', body='hi', key=key,
                           **(fields or {'recipient': 'worker'}))['id']

    def finish(self, server, mid, state, event):
        server.call('claim', id=mid)
        server.call('finish', id=mid, state=state, event=event, note=event, wake=UNREACHABLE)

    def worker(self, server):
        return next(r for r in server.call('routes', project='demo') if r['name'] == 'worker')

    def test_the_route_moves_with_eligible_pending_mail_only(self):
        # One delivery per recipient may be open, so each open state needs its own broker.
        for blocked in ('uncertain', 'dispatching'):
            with self.subTest(blocked=blocked), RunningBroker() as server:
                self.start(server)
                self.cleared([self.old, self.middle])
                ids = {name: self.send(server, name) for name in ('pending', 'silent', 'submitted', blocked)}
                self.finish(server, ids['pending'], 'pending', 'push_failed')
                self.finish(server, ids['submitted'], 'submitted', 'pushed')
                if blocked == 'uncertain':
                    self.finish(server, ids[blocked], 'uncertain', 'push_failed')
                else:
                    server.call('claim', id=ids[blocked])
                code, result = self.register(server)
                self.assertEqual(code, 0, result)
                self.assertEqual((result['session'], result['previous_session'], result['moved_channels'],
                                  result['readdressed_ids']), (self.new, self.old, [], [ids['pending']]))
                self.assertEqual(self.worker(server), {**self.route, 'session': self.new})
                for name, state, session in (('pending', 'pending', self.new), ('silent', 'pending', self.old),
                                             ('submitted', 'submitted', self.old), (blocked, blocked, self.old)):
                    row = server.call('show', id=ids[name])
                    self.assertEqual((name, row['state'], row['route']['session']), (name, state, session))
                # Repeating the command is an ordinary exact registration.
                code, again = self.register(server)
                self.assertEqual((code, again['readdressed']), (0, 0))
                self.assertNotIn('previous_session', again)
                saved = json.loads((Path(server.state_dir) / 'routes.json').read_text())
                self.assertEqual([r['session'] for r in saved['endpoints'] if r['name'] == 'worker'], [self.new])

    def test_an_owned_channel_moves_in_the_same_write(self):
        with RunningBroker() as server:
            self.start(server)
            self.cleared()
            for name, owner in (('desk', 'worker'), ('closed', 'worker'), ('other', 'asker')):
                server.call('channel-bind', project='demo', name=name, owner=owner, description='d')
            server.call('channel-close', project='demo', name='closed', expect_generation=1)
            before = {c['name']: c for c in server.call('channels', project='demo')}
            waiting = self.send(server, 'k', channel='desk')
            code, result = self.register(server)
            self.assertEqual(code, 0, result)
            self.assertEqual(result['moved_channels'], [{'name': 'desk', 'generation': 2}])
            after = {c['name']: c for c in server.call('channels', project='demo')}
            self.assertEqual((after['closed'], after['other']), (before['closed'], before['other']))
            self.assertEqual((after['desk']['generation'], after['desk']['route']['generation'],
                              after['desk']['route']['session']), (2, 2, self.new))
            # Channel mail stays pinned, as for any other new binding; new mail reaches the new session.
            self.assertEqual(server.call('show', id=waiting)['route']['session'], self.old)
            fresh = self.send(server, 'k2', channel='desk')
            self.assertEqual(server.call('show', id=fresh)['route']['session'], self.new)

    def test_a_failed_save_moves_neither_the_route_nor_its_channel(self):
        store = route_store.RouteStore(self.root / 'state')
        self.addCleanup(store.close)
        state = broker.State(store=store)
        state.action(dict(op='register', project='demo', name='worker', cwd=str(self.root),
                          transport='claude-peer', session=self.old))
        route = dict(state.endpoints['demo', 'worker'])
        channel = state.action(dict(op='channel-bind', project='demo', name='desk', owner='worker', description='d'))
        request = dict(op='register-successor', project='demo', name='worker', session=self.new, expected_route=route)
        saved = store.path.read_bytes()
        with mock.patch.object(store, 'save', side_effect=OSError('disk')), self.assertRaises(OSError):
            state.action(request)
        self.assertEqual((state.endpoints['demo', 'worker'], state.channels['demo', 'desk'], store.path.read_bytes()),
                         (route, channel, saved))
        with mock.patch.object(store, 'save', wraps=store.save) as save:
            state.action(request)
        save.assert_called_once()
        data = route_store.read_snapshot(store.path)
        self.assertEqual({data['endpoints'][0]['session'], data['channels'][0]['route']['session']}, {self.new})

    def test_without_proof_the_conflict_names_the_reason_and_the_way_out(self):
        with RunningBroker() as server:
            self.start(server)
            other = self.root / 'elsewhere'
            other.mkdir()
            cases = ((lambda: self.copy('a', current=self.old, prior=[]), {}, 'may only be paused'),
                     (self.cleared, {'session': self.middle}, f'with {self.new}, not {self.middle}'),
                     (self.cleared, {'cwd': str(other)}, 'another transport, workspace or executable'))
            for prepare, options, reason in cases:
                with self.subTest(reason=reason):
                    prepare()
                    code, result = self.register(server, **options)
                    self.assertEqual(code, 1)
                    self.assertTrue(result['error'].startswith(broker.REGISTER_CONFLICT_ERROR))
                    self.assertIn(reason, result['error'])
                    self.assertIn('close worker --project demo', result['error'])
                    self.assertEqual(self.worker(server), self.route)
            code, result = self.register(server, None, None, '--executable', '/synthetic/tool')
            self.assertEqual(code, 1)
            self.assertEqual(self.worker(server), self.route)

    def test_a_route_changed_after_the_proof_is_kept(self):
        with RunningBroker() as server:
            self.start(server)
            self.cleared()
            real = sessions.claude_desktop_successor

            def replaced(*args):
                found = real(*args)
                server.call('unregister', project='demo', name='worker')
                server.call('register', project='demo', name='worker', cwd=self.cwd,
                            transport='claude-peer', session=self.middle)
                return found
            with mock.patch.object(sessions, 'claude_desktop_successor', side_effect=replaced):
                code, result = self.register(server)
            self.assertEqual(code, 1)
            self.assertIn('Endpoint changed during register', result['error'])
            self.assertEqual(self.worker(server)['session'], self.middle)

    def test_an_older_broker_is_named_and_not_asked_twice(self):
        self.cleared()
        route = dict(project='demo', name='worker', cwd=str(self.root), transport='claude-peer',
                     session=self.old, executable=None)
        calls = []

        def request(path, args, **_):
            calls.append(args['op'])
            if args['op'] == 'routes':
                return [route]
            raise ValueError(broker.REGISTER_CONFLICT_ERROR if args['op'] == 'register' else 'Unknown operation')
        with mock.patch.object(bridge.broker, 'request', side_effect=request):
            code, result = self.register(mock.Mock(path='/unused'), cwd=str(self.root))
        self.assertEqual((code, calls), (1, ['register', 'routes', 'register-successor']))
        self.assertIn('upgrade it', result['error'])


class ChannelHandoffDroppedTests(unittest.TestCase):
    def test_channel_handed_to_another_realtime_owner_flags_old_mail(self):
        state = broker.State()
        for name in ('first', 'second', 'asker'):
            state.action({'op': 'register', 'project': 'demo', 'name': name, 'cwd': '/tmp', 'transport': 'realtime'})
        state.action({'op': 'channel-bind', 'project': 'demo', 'name': 'desk', 'owner': 'first', 'description': 'd'})
        mid = state.action({'op': 'send', 'project': 'demo', 'sender': 'asker', 'channel': 'desk',
                            'body': 'Q', 'key': 'k'})['id']
        rows = lambda: {r['id']: r for r in state.action({'op': 'inbox', 'project': 'demo', 'channel': 'desk'})}
        self.assertFalse(rows()[mid]['route_dropped'])
        state.action({'op': 'channel-bind', 'project': 'demo', 'name': 'desk', 'owner': 'second',
                      'description': 'd', 'expect_generation': 1})
        self.assertTrue(rows()[mid]['route_dropped'])


if __name__ == '__main__':
    unittest.main()
