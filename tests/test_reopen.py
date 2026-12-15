"""Reopen uses disposable routing, provider state, and subprocess fixtures."""
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

import bridge
import broker
import mcp_phase1
import mcp_server
import reopen
from support import RunningBroker


class ReopenTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.broker = self.stack.enter_context(RunningBroker())
        self.root = Path(self.broker.temp.name).resolve()
        self.cwd = self.root / 'workspace'
        self.cwd.mkdir()
        self.retros = Path(self.broker.state_dir) / 'retros'
        self.retros.mkdir()
        self.db = self.root / 'state_5.sqlite'
        self.archived = self.root / 'archived_sessions'
        self.archived.mkdir()
        self.active = self.root / 'sessions'
        self.active.mkdir()
        self.patch(reopen.tempfile, 'gettempdir', return_value=str(self.root))
        self.stack.enter_context(patch.dict(os.environ, {'CODEX_HOME': str(self.root),
                                                        'CODEX_SQLITE_HOME': str(self.root)}))
        self.patch(reopen.codex_queue, 'default_stores', return_value=(self.db, self.root / 'queue_1.sqlite'))
        self.patch(reopen.codex_queue, 'check_cli_signature')
        self.patch(reopen.codex_preview, 'state_path', return_value=self.db)
        self.execute('CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, cwd TEXT, '
                     'updated_at INTEGER, archived INTEGER, archived_at INTEGER, rollout_path TEXT)')
        self.execute('CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)')
        self.sid = self.add()
        self.unarchive = self.patch(reopen.subprocess, 'run', side_effect=self.restore)
        self.native = self.patch(reopen, 'native_change', side_effect=self.change)
        self.patch(reopen, 'native_title', side_effect=lambda cli, sid, cwd, title, budget: title or 'Saved title')

    def patch(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    def execute(self, sql, params=()):
        db = sqlite3.connect(self.db)
        try:
            with db:
                return db.execute(sql, params).fetchall()
        finally:
            db.close()

    def append_turn_events(self, *event_types):
        path, = self.execute('SELECT rollout_path FROM threads WHERE id=?', (self.sid,))[0]
        with Path(path).open('a') as rollout:
            for kind, reason in event_types:
                if kind == 'task_started':
                    turn = str(uuid.uuid4())
                payload = {'type': kind, 'turn_id': turn}
                if reason is not None:
                    payload['reason'] = reason
                rollout.write(json.dumps({'type': 'event_msg', 'payload': payload}) + '\n')

    def add(self, cwd=None, parent=None, archived=True):
        sid = str(uuid.uuid4())
        path = (self.archived if archived else self.active) / f'rollout-2026-01-01T00-00-00-{sid}.jsonl'
        path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': sid}}) + '\n')
        self.execute('INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?)',
                     (sid, 'Saved title', str(cwd or self.cwd), 1, int(archived), 2, str(path)))
        if parent:
            self.execute('INSERT INTO thread_spawn_edges VALUES (?, ?)', (parent, sid))
        return sid

    def restore(self, argv, **_):
        root = argv[-1]
        self.assertEqual(argv, [str(reopen.codex_queue.CLI), 'unarchive', root])
        rows = self.execute('WITH RECURSIVE subtree(id) AS (VALUES (?) UNION '
                            'SELECT child_thread_id FROM thread_spawn_edges JOIN subtree '
                            'ON parent_thread_id=id) '
                            'SELECT threads.id, rollout_path FROM threads JOIN subtree '
                            'ON threads.id=subtree.id WHERE archived=1', (root,))
        for sid, path in rows:
            target = self.active / Path(path).name
            Path(path).rename(target)
            self.execute('UPDATE threads SET archived=0, rollout_path=? WHERE id=?', (str(target), sid))
        return subprocess.CompletedProcess(argv, 0)

    def change(self, executable, sid, folder, moved, title, remaining):
        if moved:
            self.execute('UPDATE threads SET cwd=? WHERE id=?', (str(folder), sid))

    def ledger(self, *sessions):
        rows = [{'project': 'demo', 'runner': 'worker', 'session': sid} for sid in sessions]
        (self.retros / 'demo.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))

    def run_reopen(self, *args, explicit=True):
        argv = ['--socket', self.broker.path, 'reopen', 'worker', '--project', 'demo',
                '--state-dir', self.broker.state_dir]
        if explicit:
            argv.extend(['--session', self.sid])
        out = io.StringIO()
        with redirect_stdout(out):
            status = bridge.main([*argv, *args])
        return status, json.loads(out.getvalue())

    def routes(self):
        return self.broker.call('routes', project='demo')

    def test_retro_restores_subtree_and_preserves_title(self):
        self.ledger(self.sid, None, self.sid)
        child = self.add(parent=self.sid)
        grandchild = self.add(parent=child)
        prior_active = self.add(parent=self.sid, archived=False)
        control = self.add()
        status, result = self.run_reopen(explicit=False)
        self.assertEqual(status, 1, result)
        self.assertEqual(result['stage'], 'desktop_resume_required')
        self.assertTrue(result['restored'])
        self.assertFalse(result['registered'])
        self.assertEqual(result['restored_descendants'], sorted([child, grandchild]))
        self.assertEqual(result['title'], 'Saved title')
        self.native.assert_not_called()
        self.unarchive.assert_called_once()
        self.assertEqual(self.routes(), [])
        self.assertFalse(result['uncertain'])
        self.assertEqual(result['recovery'],
                         f'register worker --project demo --transport codex --session {self.sid} --discover')
        self.assertEqual(self.execute('SELECT archived FROM threads WHERE id IN (?, ?) ORDER BY archived',
                                      (prior_active, control)), [(0,), (1,)])

    def test_ambiguous_retro_requires_selection_and_explicit_wins(self):
        other = self.add()
        self.ledger(other, self.sid)
        status, result = self.run_reopen(explicit=False)
        self.assertEqual(status, 1)
        self.assertIn(self.sid, result['error'])
        self.assertIn(other, result['error'])
        self.unarchive.assert_not_called()
        self.assertEqual(self.run_reopen()[1]['stage'], 'desktop_resume_required')

    def test_last_interrupted_turn_identifies_paused_queue_without_registering(self):
        self.append_turn_events(('task_started', None), ('turn_aborted', 'interrupted'))
        status, result = self.run_reopen()
        self.assertEqual(status, 1, result)
        self.assertEqual(result['stage'], 'desktop_resume_required')
        self.assertTrue(result['restored'])
        self.assertFalse(result['registered'])
        guidance = result['error'].lower()
        self.assertLess(guidance.index('reload'), guidance.index('run recovery'))
        self.assertLess(guidance.index('run recovery'), guidance.index('press resume'))
        self.assertIn('Queue paused because the turn was interrupted', result['error'])
        self.assertIn('press Resume once', result['error'])
        self.assertIn('--discover', result['recovery'])
        self.assertEqual(self.routes(), [])
        self.unarchive.assert_called_once()

    def test_occupied_route_precedes_invalid_workspace(self):
        self.broker.call('register', project='demo', name='worker', transport='realtime', cwd=str(self.cwd))
        status, result = self.run_reopen('--cwd', 'relative')
        self.assertEqual(status, 1)
        self.assertEqual(result['route_conflict'], {'transport': 'realtime', 'session': None, 'cwd': str(self.cwd)})
        self.unarchive.assert_not_called()

    def test_closing_alias_refused(self):
        self.patch(reopen.broker, 'request', return_value=[
            {'project': 'other', 'name': 'alias', 'session': self.sid, 'transport': 'codex',
             'closing': 'handoff', 'cwd': str(self.cwd)}])
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertEqual(result['error'], broker.CLOSING_ROUTE_ERROR)
        self.unarchive.assert_not_called()

    def test_missing_saved_workspace_and_native_override(self):
        self.execute('UPDATE threads SET cwd=?', (str(self.root / 'missing'),))
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertIn('Saved workspace is missing', result['error'])
        self.unarchive.assert_not_called()
        status, result = self.run_reopen('--cwd', str(self.cwd), '--title', 'Changed title')
        self.assertEqual(status, 1, result)
        self.assertEqual(result['stage'], 'desktop_resume_required')
        self.native.assert_called_once()
        self.assertEqual(self.native.call_args.args[1:5], (self.sid, self.cwd, True, 'Changed title'))
        self.assertEqual(result['title'], 'Changed title')
        self.assertEqual(result['cwd'], str(self.cwd))
        self.assertEqual(self.routes(), [])

    def test_queue_workspace_check_rejects_restored_thread_without_registering(self):
        def restore_with_wrong_cwd(*args, **kwargs):
            result = self.restore(*args, **kwargs)
            self.execute('UPDATE threads SET cwd=?', (str(self.root / 'wrong'),))
            return result

        self.unarchive.side_effect = restore_with_wrong_cwd
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertTrue(result['restored'])
        self.assertFalse(result['registered'])
        self.assertEqual(result['stage'], 'delivery_check')
        self.assertIn('saved workspace differs', result['error'])
        self.assertNotIn('recovery', result)
        self.assertEqual(self.routes(), [])

    def test_unarchive_timeout_is_uncertain_and_never_retried(self):
        self.unarchive.side_effect = subprocess.TimeoutExpired('codex', 1)
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertTrue(result['uncertain'])
        self.assertFalse(result['restored'])
        self.assertEqual(result['readback'], f'session-usage --provider codex --id {self.sid} --json')
        self.assertEqual(self.routes(), [])
        self.unarchive.assert_called_once()

    def test_thread_archived_again_during_queue_check_is_not_registered(self):
        self.patch(reopen.codex_queue, 'check_saved_route', return_value=(self.cwd, True))
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertEqual(result['stage'], 'delivery_check')
        self.assertIn('archived the thread again', result['error'])
        self.assertEqual(self.routes(), [])

    def test_exit_zero_without_active_rollout_is_not_success(self):
        # The archive bit alone does not prove that Codex restored the exact rollout.
        def set_bit_only(argv, **kwargs):
            self.execute('UPDATE threads SET archived=0')
            return subprocess.CompletedProcess(argv, 0)

        self.unarchive.side_effect = set_bit_only
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertEqual(result['stage'], 'readback')
        self.assertTrue(result['uncertain'])
        self.assertEqual(self.routes(), [])

    def test_registered_descendant_blocks_restore(self):
        child = self.add(parent=self.sid)
        self.broker.call('register', project='other', name='worker', transport='codex',
                         cwd=str(self.cwd), session=child)
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertEqual(result['stage'], 'routes')
        self.assertIn('registered route already binds', result['error'])
        self.assertFalse(result['restored'])
        self.assertFalse(result['registered'])
        self.unarchive.assert_not_called()

    def test_claude_refusal_uses_local_records(self):
        self.execute('DELETE FROM threads')
        project = self.root / 'projects' / 'example'
        project.mkdir(parents=True)
        (project / f'{self.sid}.jsonl').touch()
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(self.root),
                                     'CLAUDE_DESKTOP_SESSIONS_DIR': str(self.root / 'no-desktop')}):
            self.assertIn('No Claude Desktop session maps', self.run_reopen()[1]['error'])
        self.unarchive.assert_not_called()

    def save_metadata(self, data=None, **fields):
        """Replace the Desktop metadata file atomically, as the app's own save does."""
        data = {**(json.loads(self.metadata.read_text()) if data is None else data), **fields}
        tmp = self.metadata.with_suffix('.tmp')
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.metadata)

    def claude_session(self, archived=True, cwd=None, **extra):
        """A Claude Desktop session fixture: transcript, Desktop metadata and a fake Desktop opener."""
        config = self.root / 'claude'
        desktop = self.root / 'desktop' / 'account' / 'org'
        desktop.mkdir(parents=True, exist_ok=True)
        self.stack.enter_context(patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(config),
                                                        'CLAUDE_DESKTOP_SESSIONS_DIR': str(self.root / 'desktop')}))
        self.patch(reopen, 'CLAUDE_SETTLE', new=0.05)
        self.patch(reopen, 'CLAUDE_POLL', new=0.01)
        sid = str(uuid.uuid4())
        transcript = config / 'projects' / 'example' / f'{sid}.jsonl'
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(json.dumps({'type': 'user', 'sessionId': sid, 'entrypoint': 'claude-desktop'}) + '\n')
        host = f'local_{uuid.uuid4()}'
        self.metadata = desktop / f'{host}.json'
        self.save_metadata({'sessionId': host, 'cliSessionId': sid, 'cwd': str(cwd or self.cwd),
                            'title': 'Desktop title', 'isArchived': archived, **extra})
        self.desktop_restore = lambda: self.save_metadata(isArchived=False)
        self.opened = self.patch(reopen.sessions, 'open_url_background',
                                 side_effect=lambda url, timeout: self.desktop_restore())
        self.openers = [*getattr(self, 'openers', []), self.opened]
        self.sid, self.transcript, self.host = sid, transcript, host
        return sid

    def test_claude_restore_reads_back_desktop_unarchive_and_prints_recovery(self):
        self.claude_session()
        self.assertEqual(reopen.sessions.claude_wake_target(self.sid, 'closed')['code'], 'archived')
        status, result = self.run_reopen('--title', 'Restored title')
        self.assertEqual(status, 0, result)
        self.assertNotIn('error', result)
        self.assertEqual(result['stage'], 'restored')
        self.assertTrue(result['restored'])
        self.assertFalse(result['uncertain'])
        self.assertFalse(result['registered'])
        self.assertEqual(result['cwd'], str(self.cwd))
        self.assertEqual(result['title'], 'Restored title')
        self.opened.assert_called_once()
        self.assertEqual(self.opened.call_args.args[0], f'claude://resume?session={self.sid}')
        self.assertEqual(result['recovery'], f'register worker --project demo --transport claude-peer '
                                             f'--session {self.sid} --cwd {self.cwd}')
        self.assertEqual(self.routes(), [])
        self.unarchive.assert_not_called()
        titles = [json.loads(line) for line in self.transcript.read_text().splitlines()
                  if 'custom-title' in line]
        self.assertEqual(titles, [{'type': 'custom-title', 'customTitle': 'Restored title', 'sessionId': self.sid}])
        # Wake no longer refuses the restored session as archived.
        self.assertNotEqual(reopen.sessions.claude_wake_target(self.sid, 'closed').get('code'), 'archived')
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(bridge.main(['--socket', self.broker.path, *shlex.split(result['recovery'])]), 0)
        self.assertEqual([(route['transport'], route['session'], route['cwd']) for route in self.routes()],
                         [('claude-peer', self.sid, str(self.cwd))])

    def test_claude_readback_failure_is_uncertain_and_never_retried(self):
        self.claude_session()
        self.desktop_restore = lambda: None  # The link reached nothing that restored the session.
        status, result = self.run_reopen('--timeout', '0.3', '--title', 'Restored title')
        self.assertEqual(status, 1, result)
        self.assertEqual(result['stage'], 'readback')
        self.assertIn('did not read back', result['error'])
        self.assertFalse(result['restored'])
        self.assertTrue(result['uncertain'])
        self.opened.assert_called_once()
        self.assertNotIn('recovery', result)
        self.assertNotIn('custom-title', self.transcript.read_text())
        self.assertEqual(self.routes(), [])

    def test_claude_rearchive_during_settle_window_is_not_restored(self):
        self.claude_session()
        writes = []

        def flap():
            writes.append(1)
            self.save_metadata(isArchived=False)
            threading.Timer(0.02, lambda: self.save_metadata(isArchived=True)).start()
        self.desktop_restore = flap
        self.patch(reopen, 'CLAUDE_SETTLE', new=0.2)
        status, result = self.run_reopen()
        self.assertEqual(status, 1, result)
        self.assertIn('archived the session again', result['error'])
        self.assertFalse(result['restored'])
        self.assertTrue(result['uncertain'])
        self.assertEqual(writes, [1])

    def test_claude_refusals_before_restore_never_open_desktop(self):
        self.claude_session(archived=False)
        self.assertIn('already unarchived', self.run_reopen()[1]['error'])
        self.claude_session()
        other = self.root / 'other'
        other.mkdir()
        self.assertIn('cannot move', self.run_reopen('--cwd', str(other))[1]['error'])
        self.assertIn('--title must be nonblank', self.run_reopen('--title', ' ')[1]['error'])
        self.broker.call('register', project='elsewhere', name='holder', transport='claude-peer',
                         session=self.sid, cwd=str(self.cwd))
        status, result = self.run_reopen()
        self.assertEqual(status, 1, result)
        self.assertIn('already binds this Claude session', result['error'])
        self.claude_session(scheduledTaskId='task')
        self.assertIn('scheduled task', self.run_reopen()[1]['error'])
        self.claude_session(cwd=self.root / 'gone')
        self.assertIn('Saved workspace is missing', self.run_reopen()[1]['error'])
        self.claude_session()
        self.broker.call('register', project='demo', name='worker', cwd=str(self.cwd))
        status, result = self.run_reopen()
        self.assertEqual(result['error'], broker.REGISTER_CONFLICT_ERROR)
        self.assertEqual(json.loads(self.metadata.read_text())['isArchived'], True)
        self.assertEqual(len(self.openers), 5)
        for opener in self.openers:
            opener.assert_not_called()
        self.unarchive.assert_not_called()

    def test_claude_live_session_is_refused_before_restore(self):
        self.claude_session()
        registry = self.root / 'claude' / 'sessions'
        registry.mkdir(parents=True)
        (registry / f'{os.getpid()}.json').write_text(json.dumps({'sessionId': self.sid, 'pid': os.getpid()}))
        status, result = self.run_reopen()
        self.assertEqual(status, 1, result)
        self.assertIn('is running', result['error'])
        self.opened.assert_not_called()

    def test_mcp_reports_queue_pause_for_exact_owned_session_and_hides_native_ids(self):
        self.append_turn_events(('task_started', None), ('turn_aborted', 'interrupted'))
        config = {'principal': 'owner', 'tunnel_id': 'test-tunnel', 'writes_enabled': True,
                  'scopes': list(set(mcp_phase1.SCOPES.values())), 'state_dir': str(self.root / 'mcp'),
                  'workspaces': {'demo': {'root': str(self.root), 'cwd': str(self.cwd),
                                          'project': 'demo', 'agent_type': 'codex'}}}
        backend = mcp_phase1.Backend(self.broker.path)
        handle = 'as_' + 'a' * 32
        session = {'id': handle, 'uuid': self.sid, 'alias': 'demo', 'workspace': config['workspaces']['demo'],
                   'transport': 'codex', 'agent_type': 'codex', 'route': 'worker', 'sender': 'worker-replies',
                   'registered': True}
        self.broker.call('register', project='demo', name=session['sender'], cwd=str(self.cwd))
        engine = mcp_phase1.Engine(config, backend, start=False)
        self.addCleanup(engine.close)
        with engine.transaction():
            engine.db.execute('INSERT INTO owned_sessions VALUES (?,?,?)', (handle, 'owner', json.dumps(session)))
        args = {'agent_session_id': handle, 'idempotency_key': 'reopen_key_00000001', 'title': 'Restored title'}

        def tool(name, arguments):
            request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                       'params': {'name': name, 'arguments': arguments}}
            return mcp_server.handle(request, self.broker.path, engine)['result']['structuredContent']

        self.assertEqual(engine.call('bridge_session_reopen', args, principal='other')['error']['code'],
                         'NOT_AUTHORIZED')
        self.assertEqual(engine.call('bridge_session_reopen', {**args, 'cwd': '/'})['error']['code'],
                         'INVALID_ARGUMENT')
        accepted = tool('bridge_session_reopen', args)
        self.assertTrue(accepted['ok'], accepted)
        engine.tick()
        outcome = tool('bridge_operation_get', {'operation_id': accepted['data']['operation_id']})
        self.assertEqual(outcome['data']['status'], 'failed', outcome)
        self.assertIsNone(outcome['data']['result'])
        self.assertEqual(outcome['data']['failure']['code'], 'BACKEND_UNAVAILABLE')
        message = outcome['data']['failure']['message']
        self.assertLess(message.lower().index('reload'), message.lower().index('register'))
        self.assertLess(message.lower().index('register'), message.lower().index('press resume'))
        self.assertIn('Queue paused because the turn was interrupted', message)
        self.assertIn('press Resume once', message)
        self.assertNotIn(self.sid, json.dumps(outcome))
        self.assertTrue(engine.call('bridge_session_reopen', args)['data']['replayed'])
        self.assertEqual(engine.call('bridge_session_reopen', {**args, 'title': 'Other'})['error']['code'],
                         'IDEMPOTENCY_CONFLICT')
        self.unarchive.assert_called_once()
        self.assertEqual({route['name'] for route in self.routes()}, {'worker-replies'})

    def test_mcp_refuses_descendant_outside_workspace_before_unarchive(self):
        allowed = self.root / 'allowed'
        allowed.mkdir()
        self.execute('UPDATE threads SET cwd=?', (str(allowed),))
        self.add(parent=self.sid)
        self.broker.call('register', project='demo', name='worker-replies', cwd=str(allowed))
        session = {'uuid': self.sid, 'route': 'worker', 'sender': 'worker-replies',
                   'workspace': {'root': str(allowed), 'cwd': str(allowed), 'project': 'demo'}}
        result = mcp_phase1.Backend(self.broker.path).reopen(session)
        self.assertIn('outside the authorized workspace', result['error'])
        self.unarchive.assert_not_called()


class NativeSettingsTests(unittest.TestCase):
    def test_resume_checks_exact_thread_before_applying_title(self):
        root = Path('/fixture/workspace')
        sid = str(uuid.uuid4())
        client = Mock()
        client.call.side_effect = [{'cwd': str(root), 'thread': {'id': sid, 'cwd': str(root)}}, {}]
        with patch.object(reopen.sessions, 'CodexClient') as factory:
            factory.return_value.__enter__.return_value = client
            reopen.native_change('/fixture/codex', sid, root, True, 'New title', lambda: 5)
        self.assertEqual([call.args for call in client.call.call_args_list], [
            ('thread/resume', {'threadId': sid, 'cwd': str(root)}),
            ('thread/name/set', {'threadId': sid, 'name': 'New title'}),
        ])

    def test_displayed_name_is_read_from_native_thread(self):
        root = Path('/fixture/workspace')
        sid = str(uuid.uuid4())
        with patch.object(reopen.sessions, 'CodexClient') as factory:
            client = factory.return_value.__enter__.return_value
            client.call.return_value = {'thread': {'id': sid, 'cwd': str(root), 'name': 'Native title',
                                                   'preview': 'Unrelated preview'}}
            self.assertEqual(reopen.native_title('/fixture/codex', sid, root, 'Native title', lambda: 5),
                             'Native title')
            client.call.assert_called_once_with('thread/read', {'threadId': sid, 'includeTurns': False})


class AntigravityReopenTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.broker = self.stack.enter_context(RunningBroker())
        self.root = Path(self.broker.temp.name).resolve()
        self.cwd = self.root / 'workspace'
        self.cwd.mkdir()
        self.other_cwd = self.root / 'other-workspace'
        self.other_cwd.mkdir()
        self.retros = Path(self.broker.state_dir) / 'retros'
        self.retros.mkdir()
        self.agy_home = self.root / 'agy-home'
        (self.agy_home / 'conversations').mkdir(parents=True)
        self.sid = str(uuid.uuid4())
        (self.agy_home / 'conversations' / f'{self.sid}.db').touch()
        self.patch(reopen.tempfile, 'gettempdir', return_value=str(self.root))
        self.stack.enter_context(patch.dict(os.environ, {
            'CODEX_HOME': str(self.root / 'no-codex'),
            'CODEX_SQLITE_HOME': str(self.root / 'no-codex'),
            'CLAUDE_CONFIG_DIR': str(self.root / 'no-claude'),
            'AGY_HOME': str(self.agy_home),
        }))
        self.summaries = {
            self.sid: {
                'status': 'CASCADE_RUN_STATUS_IDLE',
                'summary': 'Saved agy title',
                'workspaces': [{'workspaceFolderAbsoluteUri': self.cwd.as_uri()}],
                'annotations': {
                    'archived': True,
                    'archivalStatusTimestamp': '2026-12-14T20:03:11Z',
                    'title': 'Saved agy title',
                },
            }
        }
        self.updates = []
        self.ignore_unarchive = False
        self.ignore_title = False
        self.drop_on_readback = False
        self.update_error = None
        self.readback_error = None
        self.patch(reopen.agy_live, 'discover_servers', side_effect=self.fake_discover)
        self.rpc_mock = self.patch(reopen.agy_live, 'rpc_call', side_effect=self.fake_rpc)

    def patch(self, obj, name, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, **kwargs))

    def fake_discover(self, timeout=5):
        return [{
            'pid': 4242,
            'ppid': 100,
            'orphaned': False,
            'app_dir': 'antigravity',
            'host': 'desktop',
            'add_dirs': (),
            'url': 'http://127.0.0.1:59999',
            'csrf': 'fixture-csrf',
            'summaries': json.loads(json.dumps(self.summaries)),
        }]

    def fake_rpc(self, url, csrf, method, payload, timeout=5):
        if method == 'UpdateConversationAnnotations':
            self.updates.append(payload)
            if self.update_error is not None:
                raise self.update_error
            cid = payload['cascadeId']
            ann = payload.get('annotations') or {}
            item = self.summaries.get(cid)
            if item is not None:
                current = dict(item.get('annotations') or {})
                if 'archived' in ann and not self.ignore_unarchive:
                    current['archived'] = ann['archived']
                    current['archivalStatusTimestamp'] = '2026-12-14T20:03:16Z'
                if 'title' in ann and not self.ignore_title:
                    current['title'] = ann['title']
                    item['summary'] = ann['title']
                item['annotations'] = current
            return {}
        if method == 'GetAllCascadeTrajectories':
            if self.readback_error is not None:
                raise self.readback_error
            data = json.loads(json.dumps(self.summaries))
            if self.drop_on_readback:
                data.pop(self.sid, None)
            return {'trajectorySummaries': data}
        raise AssertionError(f'Unexpected RPC method: {method}')

    def ledger(self, *sessions):
        rows = [{'project': 'demo', 'runner': 'worker', 'session': sid} for sid in sessions]
        (self.retros / 'demo.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))

    def run_reopen(self, *args, explicit=True):
        argv = ['--socket', self.broker.path, 'reopen', 'worker', '--project', 'demo',
                '--state-dir', self.broker.state_dir]
        if explicit:
            argv.extend(['--session', self.sid])
        out = io.StringIO()
        with redirect_stdout(out):
            status = bridge.main([*argv, *args])
        return status, json.loads(out.getvalue())

    def routes(self):
        return self.broker.call('routes', project='demo')

    def test_restore_success_via_retro_binds_route_and_preserves_title(self):
        self.ledger(self.sid)
        status, result = self.run_reopen(explicit=False)
        self.assertEqual(status, 0, result)
        self.assertEqual(result['stage'], 'complete')
        self.assertTrue(result['restored'])
        self.assertTrue(result['registered'])
        self.assertFalse(result['uncertain'])
        self.assertEqual(result['title'], 'Saved agy title')
        self.assertEqual(result['cwd'], str(self.cwd))
        self.assertEqual(self.updates, [{
            'cascadeId': self.sid,
            'annotations': {'archived': False},
            'mergeAnnotations': True,
        }])
        self.assertEqual(len(self.routes()), 1)
        self.assertEqual(self.routes()[0]['transport'], 'agy')
        self.assertEqual(self.routes()[0]['session'], self.sid)

    def test_title_override_merges_and_reads_back(self):
        status, result = self.run_reopen('--title', 'Renamed agy title')
        self.assertEqual(status, 0, result)
        self.assertEqual(result['stage'], 'complete')
        self.assertEqual(result['title'], 'Renamed agy title')
        self.assertEqual(self.updates, [{
            'cascadeId': self.sid,
            'annotations': {'archived': False, 'title': 'Renamed agy title'},
            'mergeAnnotations': True,
        }])

    def test_differing_cwd_refused_and_same_cwd_allowed(self):
        status, result = self.run_reopen('--cwd', str(self.other_cwd))
        self.assertEqual(status, 1)
        self.assertIn('cannot move to a different workspace', result['error'])
        self.assertEqual(self.updates, [])
        self.assertEqual(self.routes(), [])
        status, result = self.run_reopen('--cwd', str(self.cwd))
        self.assertEqual(status, 0, result)
        self.assertEqual(result['stage'], 'complete')

    def test_running_conversation_refused_without_update(self):
        self.summaries[self.sid]['status'] = 'CASCADE_RUN_STATUS_RUNNING'
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertIn('is running', result['error'])
        self.assertFalse(result['restored'])
        self.assertFalse(result['uncertain'])
        self.assertEqual(self.updates, [])

    def test_already_unarchived_and_archived_parent_refused(self):
        self.summaries[self.sid]['annotations']['archived'] = False
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertIn('already unarchived', result['error'])
        self.assertEqual(self.updates, [])
        parent = str(uuid.uuid4())
        self.summaries[parent] = {
            'status': 'CASCADE_RUN_STATUS_IDLE',
            'summary': 'Parent',
            'workspaces': [{'workspaceFolderAbsoluteUri': self.cwd.as_uri()}],
            'annotations': {'archived': True},
        }
        self.summaries[self.sid]['trajectoryMetadata'] = {'parentConversationId': parent}
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertIn('archived parent', result['error'])
        self.assertEqual(self.updates, [])

    def test_occupied_route_and_bound_alias_refused_before_update(self):
        self.broker.call('register', project='other', name='alias', transport='agy',
                         cwd=str(self.cwd), session=self.sid)
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertEqual(result['stage'], 'routes')
        self.assertIn('already binds this Antigravity session', result['error'])
        self.assertEqual(self.updates, [])

    def test_bound_descendant_refused_before_update(self):
        child = str(uuid.uuid4())
        self.summaries[child] = {
            'status': 'CASCADE_RUN_STATUS_IDLE',
            'summary': 'Child',
            'workspaces': [{'workspaceFolderAbsoluteUri': self.cwd.as_uri()}],
            'annotations': {},
            'trajectoryMetadata': {'parentConversationId': self.sid},
        }
        self.broker.call('register', project='other', name='child', transport='agy',
                         cwd=str(self.cwd), session=child)
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertEqual(result['stage'], 'routes')
        self.assertIn('already binds this Antigravity session', result['error'])
        self.assertEqual(self.updates, [])

    def test_refusals_keep_native_ids_and_provider_errors_local(self):
        self.summaries[self.sid]['status'] = 'CASCADE_RUN_STATUS_RUNNING'
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertNotIn(self.sid, result['error'])
        self.summaries[self.sid]['status'] = 'CASCADE_RUN_STATUS_IDLE'
        self.update_error = reopen.agy_live.DeliveryError('POST http://127.0.0.1:59999 pid 4242 timed out')
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertNotIn('127.0.0.1', result['error'])
        self.assertNotIn('4242', result['error'])

    def test_readback_failure_is_uncertain_and_never_retried(self):
        self.ignore_unarchive = True
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertEqual(result['stage'], 'readback')
        self.assertTrue(result['uncertain'])
        self.assertFalse(result['restored'])
        self.assertFalse(result['registered'])
        self.assertEqual(result['readback'], f'session agy {self.sid}')
        self.assertEqual(len(self.updates), 1)
        self.assertEqual(self.routes(), [])

    def test_uncertain_update_never_retried(self):
        self.update_error = reopen.agy_live.DeliveryError('timed out')
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertEqual(result['stage'], 'unarchive')
        self.assertTrue(result['uncertain'])
        self.assertFalse(result['restored'])
        self.assertFalse(result['registered'])
        self.assertEqual(result['readback'], f'session agy {self.sid}')
        self.assertEqual(len(self.updates), 1)
        self.assertEqual(self.routes(), [])

    def test_title_readback_mismatch_leaves_route_unregistered(self):
        self.ignore_title = True
        status, result = self.run_reopen('--title', 'Renamed agy title')
        self.assertEqual(status, 1)
        self.assertEqual(result['stage'], 'readback')
        self.assertTrue(result['restored'])
        self.assertFalse(result['uncertain'])
        self.assertFalse(result['registered'])
        self.assertIn('title readback differs', result['error'])
        self.assertEqual(self.routes(), [])

    def test_registration_failure_returns_recovery_command(self):
        real_request = reopen.broker.request

        def flaky_request(path, payload, **kwargs):
            if payload.get('op') == 'register':
                raise reopen.broker.BrokerConnectError('broker offline')
            return real_request(path, payload, **kwargs)

        self.patch(reopen.broker, 'request', side_effect=flaky_request)
        status, result = self.run_reopen()
        self.assertEqual(status, 1)
        self.assertEqual(result['stage'], 'registration')
        self.assertTrue(result['restored'])
        self.assertFalse(result['registered'])
        self.assertEqual(result['recovery'],
                         f'register worker --project demo --transport agy --session {self.sid} --discover')

    def test_archive_agy_drops_restore_confirmed_and_old_note(self):
        self.summaries[self.sid]['annotations']['archived'] = False
        closed = reopen.agy_live.archive_agy(self.sid)
        self.assertEqual(closed['method'], 'archive')
        self.assertTrue(closed['archived'])
        self.assertNotIn('restore_confirmed', closed)
        self.assertIn('reopen', closed['note'])

    def test_mcp_reopen_agy_succeeds_and_hides_native_ids(self):
        config = {'principal': 'owner', 'tunnel_id': 'test-tunnel', 'writes_enabled': True,
                  'scopes': list(set(mcp_phase1.SCOPES.values())), 'state_dir': str(self.root / 'mcp'),
                  'workspaces': {'demo': {'root': str(self.root), 'cwd': str(self.cwd),
                                          'project': 'demo', 'agent_type': 'agy'}}}
        backend = mcp_phase1.Backend(self.broker.path)
        handle = 'as_' + 'b' * 32
        session = {'id': handle, 'uuid': self.sid, 'alias': 'demo', 'workspace': config['workspaces']['demo'],
                   'transport': 'agy', 'agent_type': 'agy', 'route': 'worker', 'sender': 'worker-replies',
                   'registered': False}
        self.broker.call('register', project='demo', name=session['sender'], cwd=str(self.cwd))
        engine = mcp_phase1.Engine(config, backend, start=False)
        self.addCleanup(engine.close)
        with engine.transaction():
            engine.db.execute('INSERT INTO owned_sessions VALUES (?,?,?)', (handle, 'owner', json.dumps(session)))
        args = {'agent_session_id': handle, 'idempotency_key': 'reopen_agy_0000001', 'title': 'MCP restored'}

        def tool(name, arguments):
            request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                       'params': {'name': name, 'arguments': arguments}}
            return mcp_server.handle(request, self.broker.path, engine)['result']['structuredContent']

        accepted = tool('bridge_session_reopen', args)
        self.assertTrue(accepted['ok'], accepted)
        engine.tick()
        outcome = tool('bridge_operation_get', {'operation_id': accepted['data']['operation_id']})
        self.assertEqual(outcome['data']['status'], 'succeeded', outcome)
        self.assertEqual(outcome['data']['result'], {'type': 'session_reopened', 'agent_session_id': handle})
        self.assertNotIn(self.sid, json.dumps(outcome))
        self.assertEqual({route['name'] for route in self.routes()}, {'worker', 'worker-replies'})
