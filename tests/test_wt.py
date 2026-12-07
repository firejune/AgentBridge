import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import bridge
import wt
from support import RunningBroker
from test_agy_live import CSRF, FakeAgyServer
from test_close import run as close_cli

GIT_ENV = {'GIT_AUTHOR_NAME':'t','GIT_AUTHOR_EMAIL':'t@example.invalid','GIT_COMMITTER_NAME':'t',
           'GIT_COMMITTER_EMAIL':'t@example.invalid','GIT_CONFIG_GLOBAL':os.devnull,'GIT_CONFIG_NOSYSTEM':'1'}


def run(cwd, *args):
    return subprocess.run(['git','-C',str(cwd),*args],check=True,stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE,text=True).stdout.strip()


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ,GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        for name in ('CLAUDE_CODE_SESSION_ID','CODEX_THREAD_ID',wt.ROOT_ENV,wt.WORKSPACE_ENV):
            os.environ.pop(name,None)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name).resolve()
        self.origin = base/'origin.git'
        self.ws = base/'ws'
        self.root = self.ws/'.worktrees'
        self.repo = self.ws/'proj'
        self.ws.mkdir()
        run(base,'init','-q','--bare','-b','main',str(self.origin))
        run(base,'clone','-q',str(self.origin),str(self.repo))
        (self.repo/'a.txt').write_text('one\n')
        run(self.repo,'add','a.txt');run(self.repo,'commit','-qm','init');run(self.repo,'push','-q','origin','main')
        run(self.repo,'remote','set-head','origin','main')
        self.pulls = {}

    def new(self, agent='claude', issue='7', session=None, **kwargs):
        return wt.new('proj',agent,issue,slug='x',session=session or str(uuid.uuid4()),provider='claude',
                      workspace=self.ws,root=self.root,**kwargs)

    def commit(self, path, name='b.txt', text='two\n'):
        (Path(path)/name).write_text(text)
        run(path,'add',name);run(path,'commit','-qm',f'change {name}')

    def land_squash(self, path, name='b.txt', text='two\n'):
        """Put the same content on main as a separate commit, the way a squash merge does."""
        run(self.repo,'checkout','-q','main')
        (self.repo/name).parent.mkdir(parents=True,exist_ok=True)
        (self.repo/name).write_text(text)
        run(self.repo,'add',name);run(self.repo,'commit','-qm','squash');run(self.repo,'push','-q','origin','main')
        run(self.repo,'fetch','-q','origin')

    def sweep(self, apply=False, live=(), holders=(), **kwargs):
        return wt.sweep(apply,workspace=self.ws,root=self.root,live=list(live),
                        holders=None if holders is None else list(holders),
                        pulls_for=lambda repo: self.pulls,**kwargs)

    def row(self, report, path):
        return next(r for r in report['worktrees'] if r['path'] == str(path))

    def close_runner(self, repo_cwd, *flags, sid=None, transport='codex'):
        with RunningBroker() as server:
            server.call('register', project='demo', name='worker', cwd=str(repo_cwd),
                        transport=transport, session=sid or str(uuid.uuid4()))
            return close_cli(['--socket', server.path, 'close', 'worker', '--project', 'demo',
                              '--no-retro', 'fixture', '--remove-worktree', *flags])

    def mock_worktree_probes(self, live=(), pulls=None):
        for name, value in [('live_sessions', (live, {})), ('open_files', []), ('gh_pulls', pulls or {})]:
            patch = mock.patch.object(wt, name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)

    def assert_worktree_kept(self, created):
        self.assertTrue(Path(created['path']).is_dir())
        self.assertEqual(run(self.repo, 'branch', '--list', created['branch']).strip(), '+ ' + created['branch'])

    def retained_refs(self):
        return run(self.repo, 'for-each-ref', '--format=%(refname) %(objectname)', wt.CLOSED_REFS).splitlines()

    def assert_retained(self, result, created, tip):
        retained_ref = wt.CLOSED_REFS + tip
        self.assertEqual(result['retained_ref'], retained_ref)
        self.assertEqual(result['retained_tip'], tip)
        self.assertIn(f'{retained_ref} {tip}', self.retained_refs())
        self.assertFalse(Path(created['path']).exists())
        self.assertEqual(run(self.repo, 'branch', '--list', created['branch']), '')

    def test_close_removes_landed_tree_from_nested_route_cwd(self):
        sid = str(uuid.uuid4())
        created = self.new(session=sid)
        path = Path(created['path'])
        nested = path / 'subdir'
        nested.mkdir()
        self.commit(path, 'subdir/b.txt')
        self.land_squash(path, 'subdir/b.txt')
        self.mock_worktree_probes([{'id': sid, 'provider': 'claude', 'cwd': str(nested), 'state': 'alive'}])
        with mock.patch.object(bridge.sessions, 'close_claude', return_value={'closed': True, 'session': sid}):
            code, result = self.close_runner(nested, sid=sid, transport='claude-peer')
        self.assertEqual((code, result['closed'], result['route_removed']), (0, True, True))
        self.assertEqual(result['worktree'], {'removed': True, 'path': str(path), 'branch': created['branch']})
        self.assertFalse(path.exists())
        self.assertNotIn(str(path), run(self.repo, 'worktree', 'list', '--porcelain'))
        self.assertEqual(run(self.repo, 'branch', '--list', created['branch']), '')
        self.assertEqual(self.retained_refs(), [])

    def test_close_retains_unproven_tip_and_its_ancestors(self):
        sid = str(uuid.uuid4())
        created = self.new(session=sid)
        path = created['path']
        self.commit(path)
        parent = run(path, 'rev-parse', 'HEAD')
        self.commit(path, 'c.txt')
        tip = run(path, 'rev-parse', 'HEAD')
        self.mock_worktree_probes()
        with mock.patch.object(bridge.sessions, 'close_claude', return_value={'closed': True, 'session': sid}):
            code, result = self.close_runner(path, sid=sid, transport='claude-peer')
        self.assertEqual((code, result['closed'], result['route_removed'], result['worktree']['removed']),
                         (0, True, True, True))
        self.assertEqual(result['worktree']['retention_reason'], 'changed paths differ from origin/main')
        self.assert_retained(result['worktree'], created, tip)
        run(self.repo, 'merge-base', '--is-ancestor', parent, result['worktree']['retained_ref'])

    def test_close_keeps_dirty_and_unowned_trees_and_main(self):
        self.mock_worktree_probes()
        dirty = self.new(issue='dirty')
        self.commit(dirty['path'])
        (Path(dirty['path']) / 'dirty.txt').touch()
        unowned = self.new(issue='unowned')
        wt.owner_path(unowned['path']).unlink()
        cases = [(dirty['path'], 'dirty', dirty),
                 (unowned['path'], 'no OWNER.json', unowned), (self.repo, 'main checkout', None)]
        for cwd, reason, created in cases:
            with self.subTest(reason=reason):
                code, result = self.close_runner(cwd)
                self.assertEqual((code, result['closed'], result['route_removed']), (1, True, True))
                self.assertFalse(result['worktree']['removed'])
                self.assertIn(reason, result['worktree']['reason'])
                if created:
                    self.assert_worktree_kept(created)
        self.assertEqual(self.retained_refs(), [])

    def test_close_exempts_live_owner_when_it_is_the_calling_session(self):
        caller, runner = str(uuid.uuid4()), str(uuid.uuid4())
        created = self.new(session=caller)
        cwd = created['path']
        self.mock_worktree_probes([
            {'id': caller, 'provider': 'claude', 'cwd': str(self.repo), 'state': 'alive'},
            {'id': runner, 'provider': 'codex', 'cwd': cwd, 'state': 'alive'},
        ])
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': caller}):
            code, result = self.close_runner(cwd, sid=runner)
        self.assertEqual((code, result['closed'], result['route_removed'], result['worktree']['removed']),
                         (0, True, True, True))
        self.assertFalse(Path(cwd).exists())
        self.assertEqual(run(self.repo, 'branch', '--list', created['branch']), '')

    def test_close_keeps_worktree_owned_by_another_live_session(self):
        owner, runner = str(uuid.uuid4()), str(uuid.uuid4())
        created = self.new(session=owner)
        cwd = created['path']
        self.mock_worktree_probes([
            {'id': owner, 'provider': 'claude', 'cwd': str(self.repo), 'state': 'alive'},
            {'id': runner, 'provider': 'codex', 'cwd': cwd, 'state': 'alive'},
        ])
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': str(uuid.uuid4())}):
            code, result = self.close_runner(cwd, sid=runner)
        self.assertEqual((code, result['closed'], result['route_removed'], result['worktree']['removed']),
                         (1, True, True, False))
        self.assertEqual(result['worktree']['reason'], f'owner session claude:{owner} is alive')
        self.assert_worktree_kept(created)

    def test_close_checks_calling_owners_session_cwd(self):
        caller = str(uuid.uuid4())
        created = self.new(session=caller)
        cwd = created['path']
        self.mock_worktree_probes([{'id': caller, 'provider': 'claude', 'cwd': cwd, 'state': 'alive'}])
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': caller}):
            code, result = self.close_runner(cwd)
        self.assertEqual((code, result['worktree']['reason']), (1, '1 live session cwd inside'))
        self.assert_worktree_kept(created)

    def test_close_does_not_exempt_other_live_sessions_or_open_files(self):
        sid = str(uuid.uuid4())
        created = self.new(session=sid)
        cwd = created['path']
        self.mock_worktree_probes([{'id': sid, 'provider': 'claude', 'cwd': cwd, 'state': 'alive'}])
        wt.open_files.return_value = [(42, 'worker', cwd)]
        code, result = self.close_runner(cwd, sid=sid)
        self.assertEqual(code, 1)
        self.assertIn('live session cwd inside', result['worktree']['reason'])
        self.assertIn('processes have files or cwd inside', result['worktree']['reason'])
        self.assert_worktree_kept(created)

    def test_agy_archive_waits_only_for_busy_turn_and_then_removes(self):
        created = self.new()
        sid = str(uuid.uuid4())
        self.mock_worktree_probes()
        with FakeAgyServer(created['path'], sid) as fake, mock.patch.dict(os.environ, {
                'AGENT_BRIDGE_AGY_URL': fake.url, 'AGENT_BRIDGE_AGY_CSRF': CSRF}), \
                mock.patch.object(bridge, 'time', wraps=bridge.time) as clock:
            clock.sleep.side_effect = lambda _: fake.trajectories[sid].update(status='CASCADE_RUN_STATUS_IDLE')
            code, result = self.close_runner(created['path'], '--archive', sid=sid, transport='agy')
        self.assertEqual((code, result['archived'], result['route_removed'], result['worktree']['removed']),
                         (0, True, True, True))
        clock.sleep.assert_called_once()
        self.assertEqual(sum(method.endswith('/UpdateConversationAnnotations') for method, _, _ in fake.requests), 1)
        self.assertFalse(Path(created['path']).exists())

    def test_agy_busy_timeout_preserves_route_worktree_and_branch(self):
        created = self.new()
        sid = str(uuid.uuid4())
        with RunningBroker() as server, FakeAgyServer(created['path'], sid) as fake, \
                mock.patch.dict(os.environ, {'AGENT_BRIDGE_AGY_URL': fake.url, 'AGENT_BRIDGE_AGY_CSRF': CSRF}), \
                mock.patch.object(bridge, 'time', wraps=bridge.time) as clock:
            clock.monotonic.side_effect = [10, 10.1, 11]
            server.call('register', project='demo', name='worker', cwd=created['path'], transport='agy', session=sid)
            code, result = close_cli(['--socket', server.path, 'close', 'worker', '--project', 'demo',
                                      '--no-retro', 'fixture', '--archive', '--remove-worktree', '--timeout', '1'])
            self.assertEqual(len(server.call('routes', project='demo')), 1)
        self.assertEqual(code, 1)
        self.assertIn('is running; archive it after the turn ends', result['error'])
        self.assertNotIn('worktree', result)
        self.assertFalse(any(method.endswith('/UpdateConversationAnnotations') for method, _, _ in fake.requests))
        self.assert_worktree_kept(created)

    def test_close_pending_archive_keeps_worktree_then_finish_removes_it(self):
        created = self.new()
        sid, close_id = str(uuid.uuid4()), str(uuid.uuid4())
        route = {'name': 'worker', 'project': 'demo', 'transport': 'codex',
                 'session': sid, 'cwd': created['path'], 'closing': close_id}
        pending = {'closed': False, 'route_removed': False, 'status': 'awaiting_native_archive', 'close_id': close_id}
        flags = ['close', 'worker', '--project', 'demo', '--remove-worktree']
        self.mock_worktree_probes()
        with mock.patch.object(bridge, 'registered_route', return_value={**route, 'closing_native_scope': 'fixture'}), \
                mock.patch.object(bridge, 'prepare_archive_handoff', return_value=pending):
            code, result = close_cli([*flags, '--archive'])
        self.assertEqual((code, result), (1, {**pending, 'archive_incomplete': True}))
        self.assert_worktree_kept(created)
        with mock.patch.object(bridge.broker, 'request', return_value={**route, 'route_removed': True}) as request:
            code, result = close_cli([*flags, '--finish', close_id, '--expect-session', sid])
        self.assertEqual(request.call_args.args[1]['op'], 'close-finish')
        self.assertEqual((code, result['closed'], result['archived'], result['route_removed'],
                          result['worktree']['removed']), (0, True, True, True, True))
        self.assertFalse(Path(created['path']).exists())
        self.assertEqual(run(self.repo, 'branch', '--list', created['branch']), '')

    def test_close_leaves_incomplete_results_unchanged(self):
        results = [
            {'closed': False, 'route_removed': True},
            {'closed': True, 'route_removed': False},
            {'closed': True, 'route_removed': True, 'archived': False},
            {'closed': True, 'route_removed': True, 'archived': True, 'cleanup_error': 'incomplete'},
        ]
        created = self.new()
        route = {'transport': 'codex', 'cwd': created['path']}
        command = ['close', 'worker', '--project', 'demo', '--archive', '--remove-worktree']
        with mock.patch.object(bridge, 'registered_route', return_value=route), \
                mock.patch.object(wt, 'remove_closed') as remove:
            for result in results:
                with self.subTest(result=result), mock.patch.object(
                        bridge, 'close_registered_participant', return_value=result.copy()):
                    self.assertEqual(close_cli(command), (1, result))
        remove.assert_not_called()
        self.assert_worktree_kept(created)

    def test_close_rejects_incompatible_remove_worktree_flags_before_broker_calls(self):
        with mock.patch.object(bridge.broker, 'request') as request:
            for flags in [
                ['worker', '--project', 'demo', '--keep-route'],
                ['worker', '--project', 'demo', '--handoff'],
                ['--archive', '--provider', 'agy', '--session', str(uuid.uuid4())],
            ]:
                with self.subTest(flags=flags):
                    code, result = close_cli(['close', '--remove-worktree', *flags])
                    self.assertEqual(code, 1)
                    self.assertIn('--remove-worktree', result['error'])
            for bad in [
                ['close', 'worker', '--project', 'demo', '--landed-in', '25'],
                ['close', 'worker', '--project', 'demo', '--remove-worktree', '--landed-in', ''],
                ['close', 'worker', '--project', 'demo', '--remove-worktree', '--landed-in', 'not-a-pr-or-sha'],
            ]:
                with self.subTest(bad=bad):
                    code, result = close_cli(bad)
                    self.assertEqual(code, 1)
                    self.assertIn('--landed-in', result['error'])
        request.assert_not_called()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            bridge.main(['close', 'worker', '--project', 'demo', '--remove-worktree', '--force'])
        self.assertNotEqual(cm.exception.code, 0)

    def test_new_writes_owner_outside_the_tree_and_refuses_existing_path(self):
        created = self.new(session='s-1')
        path = Path(created['path'])
        self.assertEqual(path,self.root/'proj'/'claude-7')
        self.assertEqual(created['branch'],'claude/7-x')
        self.assertEqual(run(path,'branch','--show-current'),'claude/7-x')
        owner = json.loads(wt.owner_path(path).read_text())
        self.assertEqual({k:owner[k] for k in ('agent','session','issue','repo','purpose')},
                         {'agent':'claude','session':'s-1','issue':'7','repo':'proj','purpose':'work'})
        self.assertIn('created',owner)
        self.assertFalse((path/wt.OWNER_FILE).exists())
        self.assertEqual(run(path,'status','--porcelain','--untracked-files=all'),'')
        with self.assertRaisesRegex(wt.WorktreeError,'already exists'):
            self.new()

    def test_new_detached_pin_has_no_branch(self):
        created = self.new(issue='pin',detach='origin/main')
        self.assertIsNone(created['branch'])
        self.assertEqual(created['owner']['purpose'],'pin')
        self.assertEqual(run(created['path'],'rev-parse','--abbrev-ref','HEAD'),'HEAD')

    def test_new_takes_the_calling_session_from_the_environment(self):
        with mock.patch.dict(os.environ,{'CLAUDE_CODE_SESSION_ID':'env-session'}):
            created = wt.new('proj','claude','9',slug='',workspace=self.ws,root=self.root)
        self.assertEqual((created['owner']['provider'],created['owner']['session']),('claude','env-session'))
        self.assertEqual(created['branch'],'claude/9')

    def test_squash_merged_clean_dead_owner_is_removed_with_its_branch(self):
        path = Path(self.new()['path'])
        self.commit(path)
        self.land_squash(path)
        self.assertNotEqual(subprocess.run(['git','-C',str(path),'merge-base','--is-ancestor','HEAD','origin/main']).returncode,0)
        dry = self.sweep()
        self.assertEqual(self.row(dry,path)['action'],'remove',self.row(dry,path)['reasons'])
        self.assertTrue(path.exists())
        applied = self.sweep(apply=True)
        self.assertTrue(self.row(applied,path)['result']['removed'])
        self.assertFalse(path.exists())
        self.assertEqual(run(self.repo,'branch','--list','claude/7-x'),'')

    def test_merged_pr_is_landed_even_when_main_moved_on(self):
        path = Path(self.new()['path'])
        self.commit(path)
        self.land_squash(path,text='rewritten later\n')
        self.pulls = {'claude/7-x':[{'number':3,'state':'MERGED','url':'u','headRefName':'claude/7-x',
                                     'headRefOid':run(path,'rev-parse','HEAD')}]}
        row = self.row(self.sweep(),path)
        self.assertEqual((row['action'],row['landed_by']),('remove','PR #3 merged at this HEAD'))

    def rebased_twin_setup(self, pr_number=12):
        path = Path(self.new()['path'])
        self.commit(path, 'b.txt', 'feature\n')
        self.commit(path, 'shared.md', 'shared edit\n')
        run(path, 'push', '-q', 'origin', 'claude/7-x')
        self.land_squash(path, 'main-advance.txt', 'advance base\n')
        outside = Path(self.temp.name).resolve() / 'outside'
        run(self.ws, 'clone', '-q', str(self.origin), str(outside))
        run(outside, 'checkout', '-q', '-b', 'rebased', 'origin/claude/7-x')
        run(outside, 'rebase', '-q', 'origin/main')
        rebased_head = run(outside, 'rev-parse', 'HEAD')
        run(outside, 'push', '-q', 'origin', f'{rebased_head}:refs/pull/{pr_number}/head')
        self.land_squash(path, 'b.txt', 'feature\n')
        self.land_squash(path, 'shared.md', 'edited later on main\n')
        self.pulls = {'claude/7-x': [{'number': pr_number, 'state': 'MERGED', 'url': 'u',
                                      'headRefName': 'claude/7-x', 'headRefOid': rebased_head}]}
        return path, rebased_head

    def test_merged_pr_rebase_twin_is_landed_even_when_main_edited_shared_path(self):
        path, rebased_head = self.rebased_twin_setup(pr_number=12)
        self.assertNotEqual(rebased_head, run(path, 'rev-parse', 'HEAD'))
        self.assertNotEqual(wt.git(path, 'cat-file', '-e', f'{rebased_head}^{{commit}}', check=False).returncode, 0)
        self.assertEqual(wt.content_landed(path, 'origin/main'), (False, 'changed paths differ from origin/main'))
        row = self.row(self.sweep(), path)
        self.assertEqual((row['landed'], row['action'], row['landed_by']),
                         (True, 'remove', 'PR #12 merged a rebase of this HEAD (same patch-id)'))
        applied = self.sweep(apply=True)
        self.assertTrue(self.row(applied, path)['result']['removed'])
        self.assertFalse(path.exists())
        self.assertEqual(run(self.repo, 'branch', '--list', 'claude/7-x'), '')

    def test_merged_pr_rebase_twin_keeps_worktree_with_extra_local_commit(self):
        path, _ = self.rebased_twin_setup(pr_number=13)
        self.commit(path, 'extra.txt', 'unmerged follow-up\n')
        row = self.row(self.sweep(apply=True), path)
        self.assertEqual((row['landed'], row['action']), (False, 'keep'))
        self.assertIn('not landed: changed paths differ from origin/main', row['reasons'])
        self.assertTrue(path.exists())

    def test_merged_pr_rebase_twin_keeps_worktree_with_whitespace_only_follow_up(self):
        path, _ = self.rebased_twin_setup(pr_number=14)
        self.commit(path, 'b.txt', 'feat ure\n')
        row = self.row(self.sweep(apply=True), path)
        self.assertEqual((row['landed'], row['action']), (False, 'keep'))
        self.assertTrue(path.exists())

    def test_merged_pr_missing_head_object_and_failed_fetch_falls_back_to_content_test(self):
        path = Path(self.new()['path'])
        self.commit(path, 'b.txt', 'feature\n')
        missing_oid = 'deadbeef' * 5
        self.pulls = {'claude/7-x': [{'number': 15, 'state': 'MERGED', 'url': 'u',
                                      'headRefName': 'claude/7-x', 'headRefOid': missing_oid}]}
        row = self.row(self.sweep(apply=True), path)
        self.assertEqual((row['landed'], row['action'], row['landed_by']),
                         (False, 'keep', 'changed paths differ from origin/main'))
        self.assertTrue(path.exists())

        self.land_squash(path, 'b.txt', 'feature\n')
        row = self.row(self.sweep(), path)
        self.assertEqual((row['landed'], row['action'], row['landed_by']),
                         (True, 'remove', '1 changed paths equal origin/main'))

        empty = Path(self.new(issue='empty')['path'])
        init_oid = run(self.repo, 'rev-parse', 'HEAD~1')
        self.assertFalse(wt.rebase_twin_landed(empty, 'origin/main', {'number': 16, 'head': init_oid}))

    def test_keeps_commits_made_after_the_pr_merged(self):
        path = Path(self.new()['path'])
        self.commit(path)
        merged_head = run(path,'rev-parse','HEAD')
        self.land_squash(path)
        self.commit(path,'later.txt','follow-up\n')
        self.pulls = {'claude/7-x':[{'number':3,'state':'MERGED','url':'u','headRefName':'claude/7-x',
                                     'headRefOid':merged_head}]}
        row = self.row(self.sweep(apply=True),path)
        self.assertEqual(row['action'],'keep')
        self.assertIn('not landed: changed paths differ from origin/main',row['reasons'])
        self.assertTrue(path.exists())

    def test_keeps_unlanded_files_with_unusual_names(self):
        for i,name in enumerate(('café.txt','with space.txt','quo"te.txt','star*.txt')):
            with self.subTest(name=name):
                path = Path(self.new(issue=f'n{i}')['path'])
                self.commit(path,name,'unlanded\n')
                row = self.row(self.sweep(apply=True),path)
                self.assertEqual(row['action'],'keep')
                self.assertIn('not landed: changed paths differ from origin/main',row['reasons'])
                self.assertTrue(path.exists())

    def test_landed_files_with_unusual_names_are_removable(self):
        path = Path(self.new()['path'])
        self.commit(path,'café q"*.txt','same\n')
        self.land_squash(path,'café q"*.txt','same\n')
        self.assertEqual(self.row(self.sweep(),path)['action'],'remove')

    def test_keeps_dirty(self):
        path = Path(self.new()['path'])
        (path/'scratch.log').write_text('x')
        row = self.row(self.sweep(apply=True),path)
        self.assertEqual(row['action'],'keep')
        self.assertTrue(any(r.startswith('dirty') for r in row['reasons']))
        self.assertTrue(path.exists())

    def test_keeps_unmerged(self):
        path = Path(self.new()['path'])
        self.commit(path)
        row = self.row(self.sweep(apply=True),path)
        self.assertEqual(row['action'],'keep')
        self.assertIn('not landed: changed paths differ from origin/main',row['reasons'])
        self.assertTrue(path.exists())
        self.assertEqual(self.retained_refs(), [])

    def test_sweep_expires_only_exact_origin_ancestors_without_linked_worktrees(self):
        self.mock_worktree_probes()
        created = self.new()
        self.commit(created['path'])
        _, removed, _ = self.wt_remove_cli(created['path'])
        ref, tip = removed['retained_ref'], removed['retained_tip']
        self.land_squash(created['path'])
        run(self.repo, 'merge', '--no-ff', '-qm', 'merge retained history', ref)
        local_main = run(self.repo, 'rev-parse', 'main')
        self.assertEqual([e['path'] for e in wt.worktrees(self.repo)], [str(self.repo)])
        row, = self.sweep(apply=True)['retained_refs']
        self.assertEqual((row['action'], row['reason']), ('keep', 'tip is not reachable from the origin base'))
        run(self.repo, 'push', '-q', 'origin', 'main')
        row, = self.sweep(apply=True, base='missing')['retained_refs']
        self.assertEqual((row['action'], row['reason']), ('keep', 'no configured origin base'))
        report = self.sweep()
        row, = report['retained_refs']
        self.assertEqual((row['action'], row['base'], row['base_tip'], row['result']),
                         ('expire', 'refs/remotes/origin/main', local_main, {'expired': False, 'reason': 'dry run'}))
        self.assertEqual(self.retained_refs(), [f'{ref} {tip}'])
        self.assertIn(ref, wt.text(report, sweep_mode=True))

        report = self.sweep(apply=True, base='main')
        self.assertEqual(report['summary']['retention_expired'], 1)
        self.assertEqual(report['retained_refs'][0]['result'], {'expired': True})
        self.assertEqual(self.retained_refs(), [])
        run(self.repo, 'merge-base', '--is-ancestor', tip, 'origin/main')

    def test_sweep_keeps_foreign_and_symbolic_refs(self):
        tip = run(self.repo, 'rev-parse', 'origin/main')
        foreign = wt.CLOSED_REFS + 'external'
        symbolic = wt.CLOSED_REFS + tip
        run(self.repo, 'update-ref', foreign, tip)
        run(self.repo, 'symbolic-ref', symbolic, 'refs/remotes/origin/main')
        report = self.sweep(apply=True)
        self.assertEqual({row['ref']: row['action'] for row in report['retained_refs']},
                         {foreign: 'keep', symbolic: 'keep'})
        self.assertEqual(run(self.repo, 'symbolic-ref', symbolic), 'refs/remotes/origin/main')
        self.assertEqual(run(self.repo, 'rev-parse', foreign), tip)

    def test_sweep_ignores_replacement_history_and_non_origin_base(self):
        self.mock_worktree_probes()
        created = self.new()
        self.commit(created['path'])
        _, removed, _ = self.wt_remove_cli(created['path'])
        ref, tip = removed['retained_ref'], removed['retained_tip']
        base = run(self.repo, 'rev-parse', 'origin/main')
        replacement = run(self.repo, 'commit-tree', 'main^{tree}', '-p', tip, '-m', 'fake ancestry')
        run(self.repo, 'replace', base, replacement)
        run(self.repo, 'merge-base', '--is-ancestor', tip, base)
        row, = self.sweep(apply=True)['retained_refs']
        self.assertEqual(row['action'], 'keep')
        run(self.repo, 'update-ref', 'refs/heads/other', tip)
        run(self.repo, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/heads/other')
        row, = self.sweep(apply=True)['retained_refs']
        self.assertEqual((row['action'], row['base']), ('keep', 'refs/remotes/origin/main'))
        self.assertEqual(self.retained_refs(), [f'{ref} {tip}'])

    def test_sweep_expiry_cas_refuses_base_rewind_or_retained_tip_change(self):
        self.mock_worktree_probes()
        created = self.new()
        old_base = run(self.repo, 'rev-parse', 'origin/main')
        self.commit(created['path'])
        _, removed, _ = self.wt_remove_cli(created['path'])
        ref, tip = removed['retained_ref'], removed['retained_tip']
        origin_main = 'refs/remotes/origin/main'
        run(self.repo, 'update-ref', origin_main, tip, old_base)
        real_expire = wt.expire_retention

        def sweep_with_race(moved_ref):
            def move_ref(row):
                run(self.repo, 'update-ref', moved_ref, old_base, tip)
                return real_expire(row)

            buffer = io.StringIO()
            with mock.patch.object(wt, 'expire_retention', side_effect=move_ref), contextlib.redirect_stdout(buffer):
                code = bridge.main(['wt', 'sweep', '--workspace', str(self.ws), '--apply'])
            report = json.loads(buffer.getvalue())
            row, = report['retained_refs']
            self.assertEqual((code, row['action'], row['result']['expired']), (1, 'expire', False))
            self.assertIn(moved_ref, row['result']['reason'])

        sweep_with_race(origin_main)
        self.assertEqual(self.retained_refs(), [f'{ref} {tip}'])
        run(self.repo, 'update-ref', origin_main, tip, old_base)
        sweep_with_race(ref)
        self.assertEqual(self.retained_refs(), [f'{ref} {old_base}'])

    def test_keeps_open_and_closed_unmerged_prs(self):
        path = Path(self.new()['path'])
        for state,reason in (('OPEN','PR #4 is open'),('CLOSED','PR #4 was closed without merging')):
            self.pulls = {'claude/7-x':[{'number':4,'state':state,'url':'u','headRefName':'claude/7-x'}]}
            row = self.row(self.sweep(apply=True),path)
            self.assertEqual(row['action'],'keep')
            self.assertIn(reason,row['reasons'])

    def test_keeps_when_owner_alive(self):
        sid = str(uuid.uuid4())
        path = Path(self.new(session=sid)['path'])
        live = [{'provider':'claude','id':sid,'cwd':'/elsewhere','state':'alive'}]
        row = self.row(self.sweep(apply=True,live=live),path)
        self.assertEqual(row['action'],'keep')
        self.assertIn(f'owner session claude:{sid} is alive',row['reasons'])
        self.assertTrue(path.exists())

    def test_keeps_when_a_live_session_cwd_is_inside(self):
        path = Path(self.new()['path'])
        (path/'sub').mkdir()
        live = [{'provider':'codex','id':'other','cwd':str(path/'sub'),'state':'unknown'}]
        row = self.row(self.sweep(apply=True,live=live),path)
        self.assertEqual(row['action'],'keep')
        self.assertEqual(row['in_use_by'][0]['id'],'other')
        self.assertTrue(path.exists())

    @unittest.skipUnless(shutil.which('lsof'),'lsof is not installed')
    def test_keeps_when_a_process_holds_a_file_below_it(self):
        path = Path(self.new()['path'])
        (path/'deep').mkdir()
        (path/'deep'/'held.txt').write_text('x')
        run(path,'add','deep');run(path,'commit','-qm','held')
        self.land_squash(path,'deep/held.txt','x')
        self.assertEqual(self.row(self.sweep(),path)['action'],'remove')
        holder = subprocess.Popen([sys.executable,'-c','import sys,time;f=open(sys.argv[1]);print("ready",flush=True);time.sleep(60)',
                                   str(path/'deep'/'held.txt')],stdout=subprocess.PIPE,text=True,cwd='/')
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(),'ready')
        row = self.row(self.sweep(apply=True,holders=None),path)
        self.assertEqual(row['action'],'keep')
        self.assertIn(holder.pid,[h['pid'] for h in row['open_by']])
        self.assertTrue(path.exists())

    def test_keeps_unowned_until_adopted(self):
        path = self.root/'proj'/'legacy'
        run(self.repo,'worktree','add','-q','--detach',str(path),'origin/main')
        row = self.row(self.sweep(),path)
        self.assertEqual(row['action'],'keep')
        self.assertIn('no OWNER.json; adopt it to make it sweepable',row['reasons'])
        wt.adopt(path,'codex','12',session='dead-session')
        self.assertEqual(self.row(self.sweep(),path)['action'],'remove')
        with self.assertRaisesRegex(wt.WorktreeError,'already has an owner'):
            wt.adopt(path,'codex','12')
        with self.assertRaisesRegex(wt.WorktreeError,'main checkout'):
            wt.adopt(self.repo,'codex','12')

    def test_harness_location_is_read_but_never_removed(self):
        path = self.repo/'.claude'/'worktrees'/'h1'
        run(self.repo,'worktree','add','-q','--detach',str(path),'origin/main')
        wt.adopt(path,'claude','1',session='dead')
        row = self.row(self.sweep(apply=True),path)
        self.assertEqual((row['location'],row['action']),('harness','keep'))
        self.assertTrue(path.exists())

    def test_clones_are_reported_never_removed(self):
        clone = self.ws/'proj-copy'
        run(self.ws,'clone','-q',str(self.origin),str(clone))
        report = self.sweep(apply=True)
        self.assertEqual(report['clones'],[{'path':str(clone),'of':str(self.repo),'origin':str(self.origin).lower().rstrip('/').removesuffix('.git')}])
        self.assertTrue(clone.exists())
        self.assertNotIn(str(clone),[r['path'] for r in report['worktrees']])

    def test_discovery_failure_blocks_removal(self):
        path = Path(self.new()['path'])
        with mock.patch.object(wt,'live_sessions',return_value=([],{'codex':'app-server down'})):
            report = wt.sweep(True,workspace=self.ws,root=self.root,holders=[],pulls_for=lambda repo: {})
        row = self.row(report,path)
        self.assertEqual(row['action'],'keep')
        self.assertIn('codex session discovery failed',row['reasons'])
        self.assertEqual(report['errors'],{'codex':'app-server down'})

    def test_list_flags_a_main_checkout_off_the_base_branch(self):
        main = lambda: self.row(wt.survey(workspace=self.ws,root=self.root,live=[],holders=[],
                                          pulls_for=lambda repo: {}),self.repo)
        self.assertEqual(main()['reasons'],['main checkout'])
        run(self.repo,'checkout','-qb','feature')
        self.assertEqual(main()['reasons'],['main checkout','main checkout is on feature, not main'])
        self.assertEqual(main()['action'],'keep')

    def test_remove_rechecks_cleanliness(self):
        path = Path(self.new()['path'])
        row = self.row(self.sweep(),path)
        self.assertEqual(row['action'],'remove')
        entry = next(e for e in wt.worktrees(self.repo) if e['path'] == str(path))
        (path/'late.txt').write_text('x')
        self.assertEqual(wt.remove(row, expected_entry=entry), {'removed': False, 'reason': 'became dirty'})
        self.assertTrue(path.exists())

    def test_bridge_cli_routes_wt(self):
        self.new()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), \
                mock.patch.object(wt,'live_sessions',return_value=([],{})), \
                mock.patch.object(wt,'open_files',return_value=[]), \
                mock.patch.object(wt,'gh_pulls',return_value={}):
            code = bridge.main(['wt','sweep','--workspace',str(self.ws),'--root',str(self.root)])
        report = json.loads(buffer.getvalue())
        self.assertEqual(code,0)
        self.assertFalse(report['applied'])
        self.assertEqual(report['summary']['removable'],1)
        self.assertEqual(report['summary']['removed'],0)
        self.assertEqual(report['summary']['keep'],0)

    def wt_remove_cli(self, target, *extra):
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code = bridge.main(['wt', 'remove', str(target), *extra])
        return code, json.loads(out_buf.getvalue()), err_buf.getvalue()

    def test_wt_remove_landed_clean_caller_owned_exits_zero(self):
        caller = str(uuid.uuid4())
        created = self.new(session=caller)
        path = Path(created['path'])
        self.commit(path)
        self.land_squash(path)
        self.mock_worktree_probes([{'id': caller, 'provider': 'claude', 'cwd': str(self.repo), 'state': 'alive'}])
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': caller}):
            code, result, err = self.wt_remove_cli(path)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(result, {'path': str(path), 'branch': created['branch'], 'removed': True})
        self.assertFalse(path.exists())
        self.assertEqual(run(self.repo, 'branch', '--list', created['branch']), '')
        self.assertEqual(self.retained_refs(), [])

    def test_wt_remove_reuses_exact_retention_ref(self):
        self.mock_worktree_probes()
        first = self.new()
        self.commit(first['path'])
        tip = run(first['path'], 'rev-parse', 'HEAD')
        second = self.new(issue='same-tip')
        run(second['path'], 'reset', '--hard', tip)
        for created in (first, second):
            code, result, err = self.wt_remove_cli(created['path'])
            self.assertEqual((code, result['removed'], err), (0, True, ''))
            self.assert_retained(result, created, tip)
        self.assertEqual(self.retained_refs(), [f'{wt.CLOSED_REFS}{tip} {tip}'])

    def test_unproven_removal_keeps_closed_pr_live_discovery_and_held_trees(self):
        self.mock_worktree_probes()
        created = self.new()
        self.commit(created['path'])
        branch = created['branch']
        path = created['path']
        closed = {'number': 19, 'state': 'CLOSED', 'url': 'u', 'headRefName': branch}
        for probe, value, reason in (
            (wt.gh_pulls, {branch: [closed]}, 'closed without merging'),
            (wt.gh_pulls, 'lookup failed', 'PR lookup failed'),
            (wt.live_sessions, ([], {'codex': 'probe unavailable'}), 'codex session discovery failed'),
            (wt.open_files, [(42, 'worker', path)], 'processes have files or cwd inside'),
        ):
            with self.subTest(reason=reason):
                previous = probe.return_value
                probe.return_value = value
                code, result, _ = self.wt_remove_cli(path)
                probe.return_value = previous
                self.assertEqual((code, result['removed']), (1, False))
                self.assertIn(reason, result['reason'])
                self.assert_worktree_kept(created)
                self.assertEqual(self.retained_refs(), [])

    def test_detached_pin_with_unique_history_is_kept_even_with_equal_content(self):
        self.mock_worktree_probes()
        created = self.new(issue='pin', detach='origin/main')
        path = created['path']
        run(path, 'commit', '--allow-empty', '-qm', 'detached checkpoint')
        code, result, _ = self.wt_remove_cli(path)
        self.assertEqual((code, result['removed']), (1, False))
        self.assertIn('detached HEAD is not reachable', result['reason'])
        self.assertTrue(Path(path).is_dir())
        self.assertEqual(self.retained_refs(), [])

    def test_retention_ref_collision_never_overwrites_ref_or_removes_worktree(self):
        self.mock_worktree_probes()
        created = self.new()
        self.commit(created['path'])
        tip = run(created['path'], 'rev-parse', 'HEAD')
        ref = wt.CLOSED_REFS + tip
        base = run(self.repo, 'rev-parse', 'origin/main')
        run(self.repo, 'update-ref', ref, base)
        code, result, _ = self.wt_remove_cli(created['path'])
        self.assertEqual((code, result['removed']), (1, False))
        self.assertIn('retention ref collision', result['reason'])
        self.assertEqual(self.retained_refs(), [f'{ref} {base}'])
        self.assert_worktree_kept(created)

    def test_retention_survives_late_dirty_worktree_refusal(self):
        self.mock_worktree_probes()
        created = self.new()
        path = Path(created['path'])
        self.commit(path)
        tip = run(path, 'rev-parse', 'HEAD')
        real_git = wt.git

        def dirty_at_remove(cwd, *args, **kwargs):
            if args[:2] == ('worktree', 'remove'):
                (path / 'late.txt').touch()
            return real_git(cwd, *args, **kwargs)

        with mock.patch.object(wt, 'git', side_effect=dirty_at_remove):
            code, result, _ = self.wt_remove_cli(path)
        self.assertEqual((code, result['removed'], result['retained_tip']), (1, False, tip))
        self.assertIn(f'{result["retained_ref"]} {tip}', self.retained_refs())
        self.assert_worktree_kept(created)
        self.assertTrue((path / 'late.txt').exists())

    def test_branch_tip_move_at_deletion_leaves_branch_and_retention(self):
        self.mock_worktree_probes()
        created = self.new()
        path = created['path']
        self.commit(path)
        tip = run(path, 'rev-parse', 'HEAD')
        late = run(path, 'commit-tree', 'HEAD^{tree}', '-p', tip, '-m', 'late commit')
        branch_ref = f'refs/heads/{created["branch"]}'
        real_transaction = wt.ref_transaction

        def advance_at_delete(repo, *operations):
            if f'delete {branch_ref} {tip}' in operations:
                run(repo, 'update-ref', branch_ref, late, tip)
            return real_transaction(repo, *operations)

        with mock.patch.object(wt, 'ref_transaction', side_effect=advance_at_delete):
            code, result, _ = self.wt_remove_cli(path)
        self.assertEqual((code, result['removed'], result['worktree_removed']), (1, False, True))
        self.assertIn('branch deletion failed', result['reason'])
        self.assertFalse(Path(path).exists())
        self.assertEqual(run(self.repo, 'rev-parse', branch_ref), late)
        self.assertEqual(self.retained_refs(), [f'{result["retained_ref"]} {tip}'])

    def test_symbolic_retention_swap_at_deletion_keeps_branch(self):
        self.mock_worktree_probes()
        created = self.new()
        self.commit(created['path'])
        tip = run(created['path'], 'rev-parse', 'HEAD')
        retained_ref = wt.CLOSED_REFS + tip
        branch_ref = f'refs/heads/{created["branch"]}'
        real_transaction = wt.ref_transaction

        def replace_at_delete(repo, *operations):
            if f'delete {branch_ref} {tip}' in operations:
                run(repo, 'symbolic-ref', retained_ref, branch_ref)
            return real_transaction(repo, *operations)

        with mock.patch.object(wt, 'ref_transaction', side_effect=replace_at_delete):
            code, result, _ = self.wt_remove_cli(created['path'])
        self.assertEqual((code, result['removed'], result['worktree_removed']), (1, False, True))
        self.assertIn(f'expected a direct ref: {retained_ref}', result['reason'])
        self.assertEqual(run(self.repo, 'rev-parse', branch_ref), tip)

    def test_wt_remove_refuses_open_pr_dirty_and_unowned_with_stderr_line(self):
        pr_wt = self.new(issue='pr')
        self.mock_worktree_probes(pulls={
            pr_wt['branch']: [{'number': 19, 'state': 'OPEN', 'url': 'u', 'headRefName': pr_wt['branch']}]
        })
        code, result, err = self.wt_remove_cli(pr_wt['path'])
        self.assertEqual(code, 1)
        self.assertEqual(result, {'path': pr_wt['path'], 'branch': pr_wt['branch'],
                                  'removed': False, 'reason': 'PR #19 is open'})
        self.assertEqual(err, f"refused: {pr_wt['path']}: PR #19 is open\n")
        self.assertEqual(len(err.splitlines()), 1)
        self.assert_worktree_kept(pr_wt)

        self.mock_worktree_probes()
        dirty = self.new(issue='dirty-rm')
        (Path(dirty['path']) / 'untracked.txt').write_text('x\n')
        code, result, err = self.wt_remove_cli(dirty['path'])
        self.assertEqual(code, 1)
        self.assertFalse(result['removed'])
        self.assertIn('dirty: 1 modified or untracked files', result['reason'])
        self.assertEqual(err, f"refused: {dirty['path']}: {result['reason']}\n")
        self.assert_worktree_kept(dirty)

        unowned = self.new(issue='unowned-rm')
        wt.owner_path(unowned['path']).unlink()
        code, result, err = self.wt_remove_cli(unowned['path'])
        self.assertEqual(code, 1)
        self.assertEqual(result, {'path': unowned['path'], 'branch': unowned['branch'], 'removed': False,
                                  'reason': 'no OWNER.json; adopt it to make it removable'})
        self.assertEqual(err, f"refused: {unowned['path']}: no OWNER.json; adopt it to make it removable\n")
        self.assert_worktree_kept(unowned)

    def test_wt_remove_refuses_main_checkout_and_paths_outside_root(self):
        self.mock_worktree_probes()
        code, result, err = self.wt_remove_cli(self.repo)
        self.assertEqual(code, 1)
        self.assertEqual((result['path'], result['removed'], result['reason']),
                         (str(self.repo), False, 'main checkout'))
        self.assertEqual(err, f'refused: {self.repo}: main checkout\n')
        self.assertTrue(self.repo.is_dir())

        outside = self.ws / 'outside-wt'
        run(self.repo, 'worktree', 'add', '-q', '-b', 'outside/1', str(outside), 'origin/main')
        wt.adopt(outside, 'codex', '1', session='dead-session')
        code, result, err = self.wt_remove_cli(outside)
        self.assertEqual(code, 1)
        self.assertEqual((result['path'], result['removed'], result['reason']),
                         (str(outside), False, 'outside the managed .worktrees root'))
        self.assertEqual(err, f'refused: {outside}: outside the managed .worktrees root\n')
        self.assertTrue(outside.is_dir())

        plain = self.ws / 'plain-dir'
        plain.mkdir()
        code, result, err = self.wt_remove_cli(plain)
        self.assertEqual((code, result['path'], result['removed'], result['reason']),
                         (1, str(plain), False, 'path is not a worktree'))
        self.assertEqual(err, f'refused: {plain}: path is not a worktree\n')

    def test_wt_remove_name_form_resolves_same_worktree_as_path_form(self):
        created = self.new(agent='claude', issue='42')
        self.commit(created['path'])
        dirty = Path(created['path']) / 'dirty.txt'
        dirty.touch()
        self.mock_worktree_probes()
        by_path = self.wt_remove_cli(created['path'])
        by_flags = self.wt_remove_cli('proj/claude-42', '--workspace', str(self.ws), '--root', str(self.root))
        with mock.patch.dict(os.environ, {wt.WORKSPACE_ENV: str(self.ws)}):
            by_env = self.wt_remove_cli('proj/claude-42')
        self.assertEqual(by_path[0], 1)
        self.assertEqual(by_path, by_flags)
        self.assertEqual(by_path, by_env)
        self.assertEqual(by_flags[1]['path'], created['path'])

        dirty.unlink()
        self.land_squash(created['path'])
        with mock.patch.dict(os.environ, {wt.WORKSPACE_ENV: str(self.ws)}):
            code, result, err = self.wt_remove_cli('proj/claude-42')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(result, {'path': created['path'], 'branch': created['branch'], 'removed': True})
        self.assertFalse(Path(created['path']).exists())
        self.assertEqual(run(self.repo, 'branch', '--list', created['branch']), '')

    def test_wt_remove_keeps_other_live_owner_and_has_no_force_flag(self):
        other = str(uuid.uuid4())
        created = self.new(session=other)
        self.mock_worktree_probes([{'id': other, 'provider': 'claude', 'cwd': str(self.repo), 'state': 'alive'}])
        with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': str(uuid.uuid4())}):
            code, result, err = self.wt_remove_cli(created['path'])
        self.assertEqual(code, 1)
        self.assertEqual(result['reason'], f'owner session claude:{other} is alive')
        self.assertEqual(err, f"refused: {created['path']}: owner session claude:{other} is alive\n")
        self.assert_worktree_kept(created)

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            wt.main(['remove', created['path'], '--force'])
        self.assertNotEqual(cm.exception.code, 0)

        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf), \
                mock.patch.object(wt, 'remove_closed', return_value={
                    'path': created['path'], 'branch': created['branch'],
                    'removed': False, 'reason': 'first line\nsecond line'}):
            code = bridge.main(['--socket', '/tmp/unused.sock', 'wt', 'remove', created['path']])
        self.assertEqual(code, 1)
        self.assertEqual(err_buf.getvalue(), f"refused: {created['path']}: first line second line\n")

    def squashed_train_setup(self, pr_number=25, remote_only=False, state='MERGED', base_branch='main'):
        """Build a runner merged into a train where a later train commit edits the same file, then squash to main."""
        created = self.new(agent='codex', issue=f'r{pr_number}')
        path = Path(created['path'])
        runner_text = f'step = {pr_number}\n'
        train_text = f'step = {pr_number}\nlater_in_train = {pr_number}\n'
        self.commit(path, 'shared.py', runner_text)
        runner_head = run(path, 'rev-parse', 'HEAD')
        if remote_only:
            run(path, 'push', '-q', 'origin', created['branch'])
            outside = Path(self.temp.name).resolve() / f'train-{pr_number}'
            run(self.ws, 'clone', '-q', str(self.origin), str(outside))
            run(outside, 'checkout', '-q', '-b', f'train/batch-{pr_number}', f'origin/{created["branch"]}')
            (outside / 'shared.py').write_text(train_text)
            run(outside, 'add', 'shared.py')
            run(outside, 'commit', '-qm', f'train second member edits shared.py ({pr_number})')
            train_head = run(outside, 'rev-parse', 'HEAD')
            run(outside, 'push', '-q', 'origin', f'{train_head}:refs/pull/{pr_number}/head')
        else:
            train_dir = self.ws / f'train-local-{pr_number}'
            run(self.repo, 'worktree', 'add', '-q', '-b', f'train/local-{pr_number}', str(train_dir), created['branch'])
            (train_dir / 'shared.py').write_text(train_text)
            run(train_dir, 'add', 'shared.py')
            run(train_dir, 'commit', '-qm', f'train second member edits shared.py ({pr_number})')
            train_head = run(train_dir, 'rev-parse', 'HEAD')
            run(self.repo, 'worktree', 'remove', str(train_dir))
            run(self.repo, 'branch', '-D', f'train/local-{pr_number}')
        squash_sha = None
        if state == 'MERGED' and base_branch == 'main':
            self.land_squash(path, 'shared.py', train_text)
            squash_sha = run(self.repo, 'rev-parse', 'origin/main')
        pr_row = {'number': pr_number, 'state': state,
                  'url': f'https://example.invalid/owner/proj/pull/{pr_number}',
                  'headRefName': 'train/batch', 'headRefOid': train_head,
                  'baseRefName': base_branch, 'mergedAt': '2026-12-04T12:00:00Z'}
        if squash_sha:
            pr_row['mergeCommit'] = {'oid': squash_sha}
        return created, runner_head, train_head, squash_sha, pr_row

    def test_squashed_train_member_with_later_edits_to_same_file_is_removed_by_auto_detect(self):
        # Local train object in shared .git/objects: close --remove-worktree removes without --landed-in.
        local_runner, _, local_train_head, _, local_pr = self.squashed_train_setup(pr_number=25, remote_only=False)
        self.assertEqual(wt.content_landed(local_runner['path'], 'origin/main'),
                         (False, 'changed paths differ from origin/main'))
        self.mock_worktree_probes(pulls={'train/batch': [local_pr]})
        code, result = self.close_runner(local_runner['path'])
        self.assertEqual((code, result['closed'], result['route_removed'], result['worktree']['removed']),
                         (0, True, True, True))
        self.assertFalse(Path(local_runner['path']).exists())
        self.assertEqual(run(self.repo, 'branch', '--list', local_runner['branch']), '')

        # Remote-only train head on refs/pull/N/head: fetched and detected automatically by sweep and wt remove.
        remote_runner, _, remote_train_head, _, remote_pr = self.squashed_train_setup(pr_number=26, remote_only=True)
        self.assertNotEqual(wt.git(remote_runner['path'], 'cat-file', '-e',
                                   f'{remote_train_head}^{{commit}}', check=False).returncode, 0)
        self.pulls = {'train/batch': [remote_pr]}
        row = self.row(self.sweep(), remote_runner['path'])
        self.assertEqual((row['landed'], row['action'], row['landed_by']),
                         (True, 'remove', f'PR #26 merged containing this HEAD ({remote_train_head[:12]})'))
        self.mock_worktree_probes(pulls=self.pulls)
        code, rm_result, err = self.wt_remove_cli(remote_runner['path'])
        self.assertEqual((code, err, rm_result['removed']), (0, '', True))
        self.assertFalse(Path(remote_runner['path']).exists())

    def test_squashed_train_member_is_removed_with_explicit_landed_in_pr_or_sha(self):
        cases = [
            (31, False, lambda pr, squash, train: '#31'),
            (32, True, lambda pr, squash, train: pr['url']),
            (33, False, lambda pr, squash, train: squash[:12]),
            (34, True, lambda pr, squash, train: train),
        ]
        for number, remote_only, make_spec in cases:
            with self.subTest(number=number):
                created, _, train_head, squash_sha, pr_row = self.squashed_train_setup(
                    pr_number=number, remote_only=remote_only)
                spec = make_spec(pr_row, squash_sha, train_head)
                self.mock_worktree_probes(pulls={'train/batch': [pr_row]})
                code, result = self.close_runner(created['path'], '--landed-in', spec)
                self.assertEqual((code, result['worktree']['removed']), (0, True), result)
                self.assertFalse(Path(created['path']).exists())
                self.assertEqual(run(self.repo, 'branch', '--list', created['branch']), '')

    def test_unmerged_runner_stays_refused(self):
        _, _, _, _, merged_train_pr = self.squashed_train_setup(pr_number=40)
        unmerged = self.new(agent='codex', issue='unmerged-41')
        self.commit(unmerged['path'], 'shared.py', 'unmerged work\n')
        pulls = {'train/batch': [merged_train_pr]}
        self.mock_worktree_probes(pulls=pulls)

        code, result = self.close_runner(unmerged['path'], '--landed-in', '40')
        self.assertEqual((code, result['closed'], result['route_removed'], result['worktree']['removed']),
                         (1, True, True, False))
        self.assertIn('is not an ancestor of PR #40 head', result['worktree']['reason'])
        self.assert_worktree_kept(unmerged)
        self.assertEqual(self.retained_refs(), [])

        # A train PR that is still OPEN, CLOSED without merging, or merged into a non-base branch never lands a runner.
        for number, state, base_branch, expected in [
            (42, 'OPEN', 'main', 'PR #42 is open, not merged'),
            (43, 'CLOSED', 'main', 'PR #43 is closed, not merged'),
            (44, 'MERGED', 'staging', 'PR #44 merged into staging, not main'),
        ]:
            with self.subTest(number=number, state=state, base=base_branch):
                created, runner_head, train_head, _, pr_row = self.squashed_train_setup(
                    pr_number=number, state=state, base_branch=base_branch)
                self.mock_worktree_probes(pulls={'train/batch': [pr_row]})
                named_code, named_res = self.close_runner(created['path'], '--landed-in', str(number))
                self.assertEqual((named_code, named_res['worktree']['removed']), (1, False))
                self.assertIn(expected, named_res['worktree']['reason'])
                self.assertIn(runner_head, named_res['worktree']['reason'])
                self.assertIn(train_head, named_res['worktree']['reason'])
                self.assert_worktree_kept(created)
                self.assertEqual(self.retained_refs(), [])

    def test_runner_head_not_in_named_pr_is_refused_naming_both_shas(self):
        _, _, train_head, squash_sha, train_pr = self.squashed_train_setup(pr_number=50)
        other_runner = self.new(agent='codex', issue='other-51')
        self.commit(other_runner['path'], 'other.py', 'not in train 50\n')
        other_head = run(other_runner['path'], 'rev-parse', 'HEAD')
        self.mock_worktree_probes(pulls={'train/batch': [train_pr]})

        for spec in ('50', squash_sha[:12]):
            with self.subTest(spec=spec):
                code, result = self.close_runner(other_runner['path'], '--landed-in', spec)
                self.assertEqual((code, result['closed'], result['route_removed'], result['worktree']['removed']),
                                 (1, True, True, False))
                reason = result['worktree']['reason']
                self.assertIn(other_head, reason)
                self.assertIn(train_head, reason)
                if spec != '50':
                    self.assertIn(squash_sha, reason)
                self.assert_worktree_kept(other_runner)

        # Even if a runner landed in PR #52, naming the wrong PR #50 must still refuse naming both SHAs.
        landed_elsewhere, elsewhere_head, _, _, other_merged_pr = self.squashed_train_setup(pr_number=52)
        self.mock_worktree_probes(pulls={'train/batch': [train_pr], 'train/other': [other_merged_pr]})
        code, rm_result, err = self.wt_remove_cli(landed_elsewhere['path'], '--landed-in', '50')
        self.assertEqual((code, rm_result['removed']), (1, False))
        self.assertIn(elsewhere_head, rm_result['reason'])
        self.assertIn(train_head, rm_result['reason'])
        self.assertIn(elsewhere_head, err)
        self.assertIn(train_head, err)
        self.assert_worktree_kept(landed_elsewhere)

        # Extra commit made in the runner worktree after the train merged is also refused naming both SHAs.
        extra_runner, _, extra_train_head, _, extra_pr = self.squashed_train_setup(pr_number=53)
        self.commit(extra_runner['path'], 'shared.py', 'post-train unmerged commit\n')
        post_head = run(extra_runner['path'], 'rev-parse', 'HEAD')
        self.mock_worktree_probes(pulls={'train/batch': [extra_pr]})
        code, result = self.close_runner(extra_runner['path'], '--landed-in', '53')
        self.assertEqual((code, result['worktree']['removed']), (1, False))
        self.assertIn(post_head, result['worktree']['reason'])
        self.assertIn(extra_train_head, result['worktree']['reason'])
        self.assert_worktree_kept(extra_runner)

    def test_live_sessions_skips_archived_agy_and_archived_parent_subagent_children(self):
        archived_sid = str(uuid.uuid4())
        active_sid = str(uuid.uuid4())
        discovered = {
            'providers': {
                'agy': {
                    'sessions': [
                        {'id': archived_sid, 'cwd': str(self.repo), 'status': 'idle',
                         'runtime_observed': True, 'archived': True},
                        {'id': active_sid, 'cwd': str(self.repo), 'status': 'idle',
                         'runtime_observed': True, 'archived': False},
                    ]
                }
            },
            'errors': {},
        }
        with mock.patch.object(wt.sessions, 'discover', return_value=discovered):
            rows, errors = wt.live_sessions(providers=('agy',))
        self.assertEqual(errors, {})
        self.assertEqual([r['id'] for r in rows], [active_sid])

        # End-to-end with FakeAgyServer: an archived parent and its idle subagent child inside
        # a nested folder do not block worktree removal, while a running child still blocks it.
        created = self.new(agent='codex', issue='334')
        tree_path = Path(created['path'])
        nested = tree_path / 'scratch' / 'sub'
        nested.mkdir(parents=True)
        parent_sid = str(uuid.uuid4())
        child_sid = str(uuid.uuid4())

        with FakeAgyServer(nested, parent_sid) as fake:
            ws = [{'workspaceFolderAbsoluteUri': nested.as_uri()}]
            fake.trajectories[parent_sid]['status'] = 'CASCADE_RUN_STATUS_IDLE'
            fake.trajectories[parent_sid]['annotations'] = {
                'archived': True,
                'archivalStatusTimestamp': '2026-12-07T00:00:00Z',
            }
            fake.trajectories[child_sid] = {
                'summary': '',
                'stepCount': 6,
                'status': 'CASCADE_RUN_STATUS_IDLE',
                'workspaces': ws,
                'lastModifiedTime': '2026-12-07T00:00:01Z',
                'trajectoryMetadata': {
                    'parentConversationId': parent_sid,
                    'rootConversationId': parent_sid,
                },
            }
            env = {
                'AGENT_BRIDGE_AGY_URL': fake.url,
                'AGENT_BRIDGE_AGY_CSRF': CSRF,
            }
            with mock.patch.dict(os.environ, env):
                live, live_errors = wt.live_sessions(providers=('agy',))
                self.assertEqual(live_errors, {})
                live_ids = {r['id'] for r in live}
                self.assertNotIn(parent_sid, live_ids)
                self.assertNotIn(child_sid, live_ids)
                report = wt.sweep(False, workspace=self.ws, root=self.root,
                                  live=live, holders=[], pulls_for=lambda repo: {})
                self.assertEqual(self.row(report, tree_path)['action'], 'remove')

                fake.trajectories[child_sid]['status'] = 'CASCADE_RUN_STATUS_RUNNING'
                live_running, live_running_errors = wt.live_sessions(providers=('agy',))
                self.assertEqual(live_running_errors, {})
                running_by_id = {r['id']: r['state'] for r in live_running}
                self.assertNotIn(parent_sid, running_by_id)
                self.assertEqual(running_by_id.get(child_sid), 'alive')
                report_running = wt.sweep(False, workspace=self.ws, root=self.root,
                                          live=live_running, holders=[], pulls_for=lambda repo: {})
                self.assertEqual(self.row(report_running, tree_path)['action'], 'keep')


if __name__ == '__main__':
    unittest.main()
