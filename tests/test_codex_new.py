import argparse
import functools
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import os
import uuid
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/agent-bridge/scripts'))
import bridge
import broker
import codex_live
import codex_new
import codex_wake_open
import mcp_phase1
from new_session_policy import CODEX_DESKTOP_WAKE_PERMISSIONS
import sessions
from support import RunningBroker
from test_codex_live import FakeDesktop


def empty_registration_rpc(path, fields, **kwargs):
    """A creation preflight reads an empty project; final registration succeeds."""
    return [] if fields['op'] == 'routes' else {}


def failed_registration_rpc(path, fields, **kwargs):
    if fields['op'] == 'routes':
        return []
    raise OSError('secret /private/socket')


def full_permissions():
    return {'activePermissionProfile':{'id':codex_new.FULL_ACCESS_PROFILE,'extends':None},
            'approvalPolicy':'never','sandboxPolicy':{'type':'dangerFullAccess'}}


class ModelDesktop(FakeDesktop):
    def __init__(self, model='app-default', reject_update=False, keep_model=False, behavior='active',
                 permissions=None, refuse_permissions=False, stale_current=False, drop_update=False,
                 update_error=False, sandbox_lag=0, lag_sandbox='readOnly', snapshot_version=11):
        super().__init__(behavior)
        self.snapshot_version = snapshot_version
        self.drop_update = drop_update
        self.update_error = update_error
        self.model, self.reject_update, self.keep_model = model, reject_update, keep_model
        self.permissions = permissions or {'activePermissionProfile':{'id':':workspace'},
            'approvalPolicy':'on-request','sandboxPolicy':{'type':'workspaceWrite'}}
        self.refuse_permissions, self.stale_current = refuse_permissions, stale_current
        self.sandbox_lag = sandbox_lag
        self.lag_sandbox = lag_sandbox

    def handle(self, sock, request):
        method = request['method']
        if request.get('type') == 'broadcast' and method == 'thread-stream-following-changed':
            self.calls.append(request)
            if request['params']['following']:
                latest = self.permissions
                if self.sandbox_lag and codex_new.has_full_access(latest):
                    self.sandbox_lag -= 1
                    latest = dict(latest, sandboxPolicy={'type': self.lag_sandbox})
                state = {'id':request['params']['conversationId'],
                         'latestThreadSettings':latest,
                         'currentPermissions':getattr(self,'current_permissions',{} if self.stale_current else self.permissions)}
                self.write(sock, {'type':'broadcast','method':'thread-stream-state-changed','version':self.snapshot_version,
                    'sourceClientId':self.owner,'targetClientIds':[request['sourceClientId']],
                    'params':{'hostId':'local','conversationId':state['id'],
                              'change':{'type':'snapshot','revision':1,'conversationState':state}}})
            return True
        if method not in ('thread-follower-read-model-settings','thread-follower-update-thread-settings'):
            return super().handle(sock, request)
        self.calls.append(request)
        if self.drop_update and method == 'thread-follower-update-thread-settings':
            return False  # Possibly applied, never answered.
        response = {'type':'response','requestId':request['requestId'],'resultType':'success',
                    'method':method,'handledByClientId':self.owner}
        if method == 'thread-follower-read-model-settings':
            response['result'] = {'settings':{'model':self.model,'resumeState':'resumed'}}
        else:
            if self.update_error:
                response.update(resultType='error', error='secret /private/transport')
                self.write(sock, response)
                return True
            values = request['params']['threadSettings']
            if not self.keep_model and 'model' in values:
                self.model = values['model']
            if not self.refuse_permissions and 'permissions' in values:
                self.permissions = full_permissions()
            response['result'] = {'applied':not self.reject_update}
        self.write(sock, response)
        return True


class NewCodexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = str(Path(self.temp.name).resolve())
        self.sid = str(uuid.uuid4())
        self.urls, self.calls, self.instances = [], [], []
        self.thread = {'id':self.sid,'provider':'codex','cwd':self.root,'ephemeral':False,
                       'source':'vscode','status':{'type':'idle'},'name':None,'model':'requested-model'}
        self.fail_method = None
        self.fail_error = None
        self.on_call = None
        self.materialized = True
        self.materialize_on_creator_read = True
        self.creator_read_error = None
        self.reader_wrong_cwd = False
        self.substitute_model = False
        self.profiles = [{'id':codex_new.FULL_ACCESS_PROFILE,'allowed':True}]
        self.creator_full_access = True
        self.catalog = [{'model':'requested-model'},{'model':codex_new.DEFAULT_MODEL}]
        self.saved_pages = {None: {'data': [], 'nextCursor': None}}
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(codex_new.MODEL_ENV, None)

    def tearDown(self):
        self.temp.cleanup()

    def factory(self, **kwargs):
        test = self
        class Client:
            def __init__(self):
                self.closed = False
                self.timeout = kwargs['timeout']
                self.creator = kwargs.get('experimental',False)
                test.instances.append(self)
            def __enter__(self):return self
            def __exit__(self,*_):self.closed = True
            def call(self, method, params):
                test.calls.append((method,params,self))
                if test.on_call is not None:
                    test.on_call(method, self)
                if test.fail_method == method:
                    raise test.fail_error or sessions.DiscoveryError('ambiguous disconnect')
                if method == 'permissionProfile/list':
                    return {'data':test.profiles,'nextCursor':None}
                if method == 'model/list':
                    return {'data':test.catalog,'nextCursor':None}
                if method == 'thread/list':
                    return test.saved_pages[params.get('cursor')]
                if method == 'thread/start':
                    return {'thread':dict(test.thread),'model':'substituted' if test.substitute_model else params.get('model','creator-default'),
                            'cwd':test.root, 'approvalPolicy':'never' if test.creator_full_access else 'on-request',
                            'activePermissionProfile':{'id':codex_new.FULL_ACCESS_PROFILE},
                            'sandbox':{'type':'dangerFullAccess' if test.creator_full_access else 'workspaceWrite'}}
                if method == 'thread/settings/update':
                    return {}
                if method == 'thread/name/set':
                    test.materialized = True
                    test.thread['name'] = params['name'];return {}
                if method == 'thread/read':
                    if self.creator and params.get('includeTurns') is True:
                        test.materialized |= test.materialize_on_creator_read
                        if test.creator_read_error is not None:
                            raise test.creator_read_error
                    elif not self.creator and not test.materialized:
                        raise sessions.DiscoveryError('thread not loaded')
                    row = dict(test.thread)
                    if test.reader_wrong_cwd:row['cwd'] = '/other'
                    return {'thread':row}
                raise AssertionError(method)
        return Client()

    def open(self, desktop, **kwargs):
        kwargs.setdefault('client_factory',self.factory)
        kwargs.setdefault('opener',self.urls.append)
        kwargs.setdefault('timeout',.1)
        return codex_new.open_codex(self.root,owner_factory=lambda **kw:codex_live.Client(desktop.path,**kw),
                                   poll=.005,**kwargs)

    def test_autonomous_create_close_adopt_verify_and_set_exact_model(self):
        def adopt(url):
            self.assertTrue(all(c.closed for c in self.instances))
            self.urls.append(url)
        with ModelDesktop() as desktop:
            result = self.open(desktop,title='Exact requested title',model='requested-model',opener=adopt)
            self.assertTrue(result['created'])
            self.assertTrue(result['adopted'])
            self.assertEqual(result['session']['id'],self.sid)
            self.assertEqual(result['session']['name'],'Exact requested title')
            self.assertEqual(result['model'],'requested-model')
            self.assertEqual(self.urls,['codex://threads/'+self.sid])
            create = next(params for method,params,_ in self.calls if method=='thread/start')
            self.assertEqual(create,{'cwd':self.root,'model':'requested-model','ephemeral':False,'allowProviderModelFallback':False,
                                     'permissions':codex_new.FULL_ACCESS_PROFILE,'approvalPolicy':'never'})
            self.assertTrue(all(c.closed for c in self.instances))
            self.assertTrue(all(method not in ('turn/start','turn/steer') for method,_,_ in self.calls))
            update = next(x for x in desktop.calls if x['method']=='thread-follower-update-thread-settings')
            self.assertEqual(update['params'],{'conversationId':self.sid,'threadSettings':{
                'model':'requested-model','permissions':codex_new.FULL_ACCESS_PROFILE,'approvalPolicy':'never'}})
            self.assertEqual(result['permission_settings'],full_permissions())
            self.assertEqual(update['version'],2)

    def test_omitted_model_requests_default_not_app_default_and_full_access(self):
        with ModelDesktop(model='app-default',permissions=full_permissions()) as desktop:
            result = self.open(desktop)
        self.assertEqual(codex_new.DEFAULT_MODEL,'gpt-6.3-astra')
        self.assertTrue(any(method=='model/list' for method,_,_ in self.calls))
        create = next(params for method,params,_ in self.calls if method=='thread/start')
        self.assertEqual(create['model'],codex_new.DEFAULT_MODEL)
        self.assertNotIn('sandbox',create)
        self.assertEqual(create['permissions'],codex_new.FULL_ACCESS_PROFILE)
        self.assertEqual(create['approvalPolicy'],'never')
        self.assertEqual(result['model'],codex_new.DEFAULT_MODEL)
        self.assertEqual(result['model_source'],'default')
        self.assertEqual(result['creator_settings']['approvalPolicy'],'never')
        update = [x for x in desktop.calls if x['method']=='thread-follower-update-thread-settings']
        self.assertEqual([x['params']['threadSettings'] for x in update],[{'model':codex_new.DEFAULT_MODEL}])
        self.assertNotIn('prompt',result)

    def test_untitled_paginated_thread_materializes_before_creator_closes(self):
        self.thread['historyMode'] = 'paginated'
        unsupported_turns = sessions.CodexRpcError('thread/read', {
            'code': -32601, 'message': 'list_turns is not supported yet'})
        for error in (None, unsupported_turns):
            with self.subTest(error=error), ModelDesktop() as desktop:
                self.calls.clear()
                self.materialized = False
                self.creator_read_error = error
                result = self.open(desktop)
                reads = [(params, client.creator) for method, params, client in self.calls if method == 'thread/read']
                self.assertEqual(reads, [
                    ({'threadId': self.sid, 'includeTurns': True}, True),
                    ({'threadId': self.sid, 'includeTurns': False}, False),
                    ({'threadId': self.sid, 'includeTurns': False}, False),
                ])
                self.assertIsNone(result['session']['name'])
                self.assertEqual(result['stage'], 'complete')
                self.assertFalse(any(method in ('thread/name/set', 'turn/start', 'turn/steer')
                                     for method, _, _ in self.calls))

    def test_materialization_errors_still_require_an_independent_persistence_read(self):
        self.thread['historyMode'] = 'paginated'
        self.materialize_on_creator_read = False
        for error, reader_expected in (
            (sessions.CodexRpcError('thread/read', {'code': -32601, 'message': 'list_turns is not supported yet'}), True),
            (sessions.CodexRpcError('thread/read', {'code': -32603, 'message': 'list_turns is not supported yet'}), False),
            (sessions.CodexRpcError('thread/read', {'code': -32601, 'message': 'unknown method'}), False),
            (sessions.DiscoveryError('Codex thread/read timed out'), False),
        ):
            with self.subTest(error=error), ModelDesktop() as desktop, \
                    self.assertRaises(codex_new.CreationError) as caught:
                self.calls.clear()
                self.materialized = False
                self.creator_read_error = error
                self.open(desktop)
            self.assertEqual(caught.exception.stage, 'persistence')
            self.assertTrue(caught.exception.uncertain)
            self.assertEqual(caught.exception.session, self.sid)
            self.assertFalse(caught.exception.adopted)
            self.assertEqual(self.urls, [])
            self.assertEqual([call['method'] for call in desktop.calls], ['initialize'])
            self.assertEqual(sum(method == 'thread/start' for method, _, _ in self.calls), 1)
            self.assertEqual([client.creator for method, _, client in self.calls if method == 'thread/read'],
                             [True, False] if reader_expected else [True])

    def test_owner_policy_default_reaches_creation_and_readback(self):
        policy = {'defaults': {'codex': 'requested-model'}, 'deny': {}}
        with ModelDesktop(permissions=full_permissions()) as desktop:
            result = self.open(desktop, policy=policy)
        create = next(params for method,params,_ in self.calls if method=='thread/start')
        self.assertEqual(create['model'], 'requested-model')
        self.assertEqual((result['model'], result['model_source']), ('requested-model', 'policy'))

    def test_supplied_policy_refuses_denied_flag_env_and_default_before_any_client(self):
        policy = {'path': 'policy.json', 'exists': True,
                  'defaults': {'codex': 'gpt-6-astra'}, 'deny': {'codex': ['gpt-6-astra']}}
        for model, env in (('gpt-6-astra', {}), (None, {codex_new.MODEL_ENV: 'gpt-6-astra'}), (None, {})):
            with self.subTest(model=model, env=bool(env)), patch.dict(os.environ, env), \
                    patch.object(sessions, 'CodexClient') as creator, \
                    patch.object(codex_live, 'Client') as owner, \
                    self.assertRaisesRegex(codex_new.CreationError, 'denylist') as caught:
                codex_new.open_codex(self.root, model=model, policy=policy, opener=self.urls.append)
            self.assertFalse(caught.exception.uncertain)
            self.assertFalse(caught.exception.created)
            creator.assert_not_called()
            owner.assert_not_called()
        self.assertEqual(self.urls, [])

    def test_env_overrides_default_and_flag_overrides_env(self):
        os.environ[codex_new.MODEL_ENV] = 'requested-model'
        with ModelDesktop(permissions=full_permissions()) as desktop:
            result = self.open(desktop)
        self.assertEqual(result['model'],'requested-model')
        self.assertEqual(result['model_source'],codex_new.MODEL_ENV)
        self.assertEqual(codex_new.resolve_model('explicit',{codex_new.MODEL_ENV:'requested-model'}),('explicit','--model'))
        with self.assertRaisesRegex(codex_new.CreationError,codex_new.MODEL_ENV):
            codex_new.resolve_model(None,{codex_new.MODEL_ENV:' '})

    def test_unadvertised_default_fails_by_name_and_never_falls_back(self):
        self.catalog = [{'model':'app-default'}]
        with ModelDesktop(model='app-default') as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop)
        self.assertIn(repr(codex_new.DEFAULT_MODEL),str(caught.exception))
        self.assertIn('pass --model',str(caught.exception))
        self.assertFalse(caught.exception.created)
        self.assertFalse(any(method=='thread/start' for method,_,_ in self.calls))
        self.assertEqual(self.urls,[])

    def test_unsupported_model_refused_before_creation(self):
        with ModelDesktop() as desktop, self.assertRaisesRegex(codex_new.CreationError,'not advertised') as caught:
            self.open(desktop,model='missing')
        self.assertFalse(caught.exception.created)
        self.assertFalse(caught.exception.uncertain)
        self.assertFalse(any(method=='thread/start' for method,_,_ in self.calls))
        self.assertEqual(self.urls,[])
        self.assertTrue(all(c.closed for c in self.instances))

    def test_missing_or_disallowed_full_access_profile_refused_before_creation(self):
        for profiles in ([],[{'id':codex_new.FULL_ACCESS_PROFILE,'allowed':False}]):
            self.profiles=profiles
            with self.subTest(profiles=profiles), ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
                self.open(desktop)
            self.assertFalse(caught.exception.created)
            self.assertFalse(caught.exception.uncertain)
        self.assertFalse(any(method=='thread/start' for method,_,_ in self.calls))

    def test_creator_must_confirm_full_access_and_never(self):
        self.creator_full_access=False
        with ModelDesktop() as desktop, self.assertRaisesRegex(codex_new.CreationError,'creator did not confirm') as caught:
            self.open(desktop)
        self.assertTrue(caught.exception.created)
        self.assertEqual(self.urls,[])

    def test_latest_settings_override_stale_current_permissions_for_next_turn(self):
        with ModelDesktop(model=codex_new.DEFAULT_MODEL,permissions=full_permissions(),stale_current=True) as desktop:
            result=self.open(desktop)
        self.assertEqual(result['permission_settings'],full_permissions())
        self.assertFalse(any(x['method']=='thread-follower-update-thread-settings' for x in desktop.calls))

    def test_latest_permissions_mismatch_is_not_masked_by_update_ack(self):
        with ModelDesktop(refuse_permissions=True) as desktop, self.assertRaisesRegex(codex_new.CreationError,'did not confirm Full Access') as caught:
            desktop.current_permissions=full_permissions()
            self.open(desktop)
        self.assertTrue(caught.exception.adopted)
        self.assertEqual(caught.exception.stage,'permissions')
        self.assertEqual(sum(x['method']=='thread-follower-update-thread-settings' for x in desktop.calls),1)

    def test_desktop_permission_readback_can_converge_after_ack(self):
        with ModelDesktop(sandbox_lag=1) as desktop:
            result = self.open(desktop)
        self.assertEqual(result['permission_settings'], full_permissions())
        self.assertEqual(result['stage'], 'complete')
        self.assertEqual(sum(x['method'] == 'thread-follower-update-thread-settings' for x in desktop.calls), 1)
        self.assertEqual(sum(x['method'] == 'thread-follower-read-model-settings' for x in desktop.calls), 2)

    def test_desktop_permission_readback_still_refuses_if_sandbox_stays_read_only(self):
        with ModelDesktop(sandbox_lag=1000) as desktop, \
                self.assertRaisesRegex(codex_new.CreationError, 'did not confirm Full Access') as caught:
            self.open(desktop)
        self.assertEqual(caught.exception.stage, 'permissions')
        self.assertEqual(caught.exception.result['permission_settings']['sandboxPolicy'], {'type': 'readOnly'})
        self.assertEqual(sum(x['method'] == 'thread-follower-update-thread-settings' for x in desktop.calls), 1)

    def test_issue96_observed_owner_shape_matches_without_update(self):
        with ModelDesktop(model=codex_new.DEFAULT_MODEL, permissions=full_permissions()) as desktop:
            result = self.open(desktop)
        self.assertFalse(result['uncertain'])
        self.assertEqual(result['stage'], 'complete')
        self.assertEqual(result['permission_settings'], full_permissions())
        self.assertFalse(any(x['method'] == 'thread-follower-update-thread-settings' for x in desktop.calls))

    def test_issue96_workspace_sandbox_converges_after_update(self):
        with ModelDesktop(sandbox_lag=1, lag_sandbox='workspaceWrite') as desktop:
            result = self.open(desktop)
        self.assertFalse(result['uncertain'])
        self.assertEqual(result['permission_settings'], full_permissions())
        self.assertEqual(sum(x['method'] == 'thread-follower-update-thread-settings' for x in desktop.calls), 1)

    def test_issue96_persistent_mismatch_names_only_different_field(self):
        for field, value, expected in (
                ('approvalPolicy', 'on-request', 'approvalPolicy: found on-request, required never'),
                ('sandboxPolicy', {'type': 'workspaceWrite'},
                 'sandboxPolicy.type: found workspaceWrite, required dangerFullAccess'),
                ('activePermissionProfile', {'id': ':workspace'},
                 'activePermissionProfile.id: found :workspace, required :danger-full-access')):
            with self.subTest(field=field):
                permissions = full_permissions()
                permissions[field] = value
                with ModelDesktop(model=codex_new.DEFAULT_MODEL, permissions=permissions,
                                  refuse_permissions=True) as desktop, \
                        self.assertRaises(codex_new.CreationError) as caught:
                    # This checks mismatch formatting, not the 100ms deadline.
                    # Allow the bounded permission-settle polls to finish.
                    self.open(desktop, timeout=1)
                self.assertTrue(caught.exception.uncertain)
                self.assertEqual(caught.exception.stage, 'permissions')
                self.assertIn('(mismatched fields: ' + expected + ')', str(caught.exception))
                self.assertEqual(caught.exception.result['permission_settings'], permissions)

    def cli_open(self, desktop, *extra):
        real_open = codex_new.open_codex
        def create(**kwargs):
            return real_open(**kwargs, client_factory=self.factory, opener=self.urls.append,
                             owner_factory=lambda **kw: codex_live.Client(desktop.path, **kw), poll=.005)
        out = io.StringIO()
        with patch.object(codex_new, 'open_codex', side_effect=create), patch('sys.stdout', out):
            code = bridge.main(['open', '--provider', 'codex', '--cwd', self.root,
                                '--model', 'requested-model', '--state-dir', self.root, *extra])
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, out.getvalue())
        value = json.loads(lines[0])
        self.assertIsInstance(value, dict)
        return code, value

    def test_desktop_ipc_adoption_only_brings_explicit_local_open_to_front(self):
        cases = (
            ('local open', ['open', '--provider', 'codex'], ['open']),
            ('local open with registration',
             ['open', '--provider', 'codex', '--register', 'worker', '--project', 'demo'], ['open']),
            ('register --new',
             ['register', 'worker', '--project', 'demo', '--transport', 'codex', '--new'], ['open', '-g']),
            ('MCP create', None, ['open', '-g']),
        )
        url = f'codex://threads/{self.sid}'
        for kind, command, argv in cases:
            with self.subTest(kind=kind), \
                    ModelDesktop(model='requested-model', permissions=full_permissions()) as desktop, \
                    patch.dict(os.environ, {'AGENT_BRIDGE_CODEX_IPC': desktop.path}), \
                    patch.object(sessions, 'CodexClient', side_effect=self.factory), \
                    patch.object(codex_new.shutil, 'which', return_value='/usr/bin/open'), \
                    patch.object(codex_new.subprocess, 'run',
                                 return_value=subprocess.CompletedProcess([], 0)) as launch, \
                    patch.object(broker, 'request', side_effect=empty_registration_rpc), \
                    patch('sys.stdout', io.StringIO()) as output:
                if command is None:
                    backend = mcp_phase1.Backend(str(Path(self.root) / 'broker.sock'))
                    with patch.object(mcp_phase1.models, 'explicit_session_model', return_value='requested-model'):
                        self.assertEqual(backend.create({'agent_type': 'codex', 'cwd': self.root,
                                                         'model': 'requested-model'}), self.sid)
                else:
                    self.assertEqual(bridge.main([*command, '--cwd', self.root, '--state-dir', self.root,
                                                  '--model', 'requested-model']), 0, output.getvalue())
                    self.assertEqual(json.loads(output.getvalue())['adoption_mode'], 'desktop-ipc')
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[0], [*argv, url])

    def test_issue44_shape_success_refusal_and_early_failure(self):
        with ModelDesktop() as desktop:
            code, success = self.cli_open(desktop)
        self.assertEqual(code, 0)
        with ModelDesktop(refuse_permissions=True) as desktop:
            code, refusal = self.cli_open(desktop)
        self.assertEqual(code, 1)
        with ModelDesktop() as desktop:
            code, early = self.cli_open(desktop, '--timeout', '0')
        self.assertEqual(code, 1)
        self.assertEqual(set(success), set(refusal))
        self.assertEqual(set(success), set(early))
        self.assertIsInstance(early['session'], dict)
        self.assertIsNone(early['session']['id'])
        self.assertEqual(set(success['session']), set(early['session']))
        self.assertEqual(refusal['session']['id'], self.sid)
        self.assertEqual(refusal['session']['cwd'], self.root)
        self.assertEqual(success['stage'], 'complete')
        self.assertFalse(success['uncertain'])

    def test_issue44_shape_policy_and_registration_failure(self):
        with ModelDesktop() as desktop:
            _, success = self.cli_open(desktop)
            with patch.object(bridge, 'new_session_policy', side_effect=ValueError('secret /private/config')):
                code, failure = self.cli_open(desktop)
            self.assertEqual(code, 1)
            self.assertEqual(set(success), set(failure))
            self.assertNotIn('secret', json.dumps(failure))
            self.assertNotIn('/private/config', json.dumps(failure))
            with patch.object(bridge.broker, 'request', side_effect=failed_registration_rpc):
                code, failure = self.cli_open(desktop, '--register', 'worker', '--project', 'demo')
            self.assertEqual(code, 1)
            self.assertEqual(set(success), set(failure))
            self.assertEqual(failure['session']['id'], self.sid)
            self.assertFalse(failure['registered'])
            self.assertNotIn('secret', json.dumps(failure))

    def test_open_preflight_refusals_name_policy_and_routes_apart(self):
        with ModelDesktop() as desktop:
            with patch.object(bridge, 'new_session_policy', side_effect=ValueError('secret /private/config')):
                code, policy = self.cli_open(desktop)
            with patch.object(bridge.broker, 'request', side_effect=ValueError('secret reply')):
                code2, routes = self.cli_open(desktop, '--register', 'worker', '--project', 'demo')
        self.assertEqual((code, code2), (1, 1))
        self.assertEqual(policy['error'], 'Codex open stopped: the model policy could not be read; '
                         'check policy.json in the broker state directory')
        self.assertEqual(routes['error'], 'Codex open stopped: the broker did not return usable routes for this project')
        for result in (policy, routes):
            self.assertEqual((result['created'], result['stage']), (False, 'preflight'))
            self.assertIsNone(result['desktop_app_version'])
            self.assertIsNone(result['desktop_app_build'])
            self.assertNotIn('secret', json.dumps(result))

    def test_issue44_diagnostics_effective_permissions_and_update(self):
        with ModelDesktop(refuse_permissions=True) as desktop, self.assertRaises(codex_new.CreationError) as caught:
            expected = json.loads(json.dumps(desktop.permissions))
            desktop.permissions['credential'] = 'secret'
            desktop.permissions['sandboxPolicy']['writableRoots'] = ['/private/secret']
            self.open(desktop)
        result = caught.exception.result
        self.assertEqual(result['permission_settings'], expected)
        self.assertEqual(result['settings_update'], {'applied': True, 'resultType': 'success'})
        self.assertEqual(result['permission_settings_source'], 'Desktop owner latestThreadSettings')
        self.assertIsNone(result['desktop_app_version'])
        self.assertIsNone(result['desktop_app_build'])
        self.assertNotIn('secret', json.dumps(result))

    def test_issue44_diagnostics_rejected_ack_still_reads_effective_settings(self):
        with ModelDesktop(model='requested-model', refuse_permissions=True, reject_update=True) as desktop:
            code, result = self.cli_open(desktop)
        self.assertEqual(code, 1)
        self.assertEqual(result['settings_update'], {'applied': False, 'resultType': 'success'})
        self.assertEqual(result['permission_settings']['approvalPolicy'], 'on-request')
        self.assertEqual(result['stage'], 'permissions')
        self.assertEqual(sum(x['method']=='thread-follower-update-thread-settings' for x in desktop.calls), 1)

    def test_issue44_registration_on_permission_refusal_preserves_failure(self):
        with RunningBroker() as server, ModelDesktop(refuse_permissions=True) as desktop:
            # Patch only the broker destination; creation still uses real fixture IPC.
            original = bridge.broker.request
            with patch.object(bridge.broker, 'request', side_effect=lambda _, fields, **kw: original(server.path, fields, **kw)):
                code, result = self.cli_open(desktop, '--register', 'worker', '--project', 'demo')
            self.assertEqual(code, 1)
            self.assertFalse(result['registered'])
            self.assertTrue(result['created'])
            self.assertTrue(result['adopted'])
            self.assertEqual(result['stage'], 'permissions')
            self.assertIsNotNone(result['error'])
            self.assertEqual(server.call('routes', project='demo'), [])

    def test_issue44_registration_refuses_unadopted_and_model_failure(self):
        for stage, adopted in (('adoption', False), ('model', True)):
            failure = codex_new.CreationError('failed', True, self.sid, adopted, stage)
            with RunningBroker() as server, patch.object(codex_new, 'open_codex', side_effect=failure):
                out = io.StringIO()
                with patch('sys.stdout', out):
                    code = bridge.main(['--socket', server.path, 'open', '--provider', 'codex', '--cwd', self.root,
                                        '--register', 'worker', '--project', 'demo', '--state-dir', self.root])
                self.assertEqual(code, 1)
                self.assertFalse(json.loads(out.getvalue())['registered'])
                self.assertEqual(server.call('routes', project='demo'), [])

    def test_issue44_duplicate_scans_all_pages_and_never_touches_owner(self):
        self.saved_pages = {
            None: {'data': [dict(self.thread, id=str(uuid.uuid4()), name='other') for _ in range(100)], 'nextCursor': 'second'},
            'second': {'data': [dict(self.thread, name='Worker')], 'nextCursor': None}}
        with ModelDesktop(refuse_permissions=True) as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop, title='Worker')
        self.assertEqual(caught.exception.stage, 'duplicate')
        self.assertFalse(caught.exception.created)
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(caught.exception.result['session']['id'], self.sid)
        self.assertEqual(sum(m=='thread/list' for m,_,_ in self.calls), 2)
        self.assertFalse(any(m in ('thread/start', 'thread/name/set') for m,_,_ in self.calls))
        self.assertEqual(desktop.calls, [])
        self.assertEqual(self.urls, [])

    def test_issue44_duplicate_multiple_matches_no_selection_and_new_escape(self):
        other = str(uuid.uuid4())
        self.saved_pages = {None: {'data': [dict(self.thread, name='Worker'), dict(self.thread, id=other, name='Worker')], 'nextCursor': None}}
        with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop, title='Worker')
        self.assertIsNone(caught.exception.result['session']['id'])
        self.assertEqual(len(caught.exception.result['existing_sessions']), 2)
        self.assertIn('--new', str(caught.exception))
        self.assertEqual(desktop.calls, [])
        self.calls.clear()
        with ModelDesktop() as desktop:
            result = self.open(desktop, title='Worker', force_new=True)
        self.assertTrue(result['created'])
        self.assertFalse(any(m=='thread/list' for m,_,_ in self.calls))

    def test_issue44_duplicate_repeated_cursor_refuses_without_creating(self):
        self.saved_pages = {None: {'data': [], 'nextCursor': 'again'}, 'again': {'data': [], 'nextCursor': 'again'}}
        with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop, title='Worker')
        self.assertFalse(caught.exception.created)
        self.assertEqual(caught.exception.stage, 'duplicate')
        self.assertEqual(desktop.calls, [])
        self.assertFalse(any(m=='thread/start' for m,_,_ in self.calls))

    def test_issue44_duplicate_exact_title_and_resolved_cwd_controls(self):
        self.saved_pages = {None: {'data': [dict(self.thread, name='worker'),
            dict(self.thread, name='Worker', cwd=self.root + '/elsewhere')], 'nextCursor': None}}
        with ModelDesktop() as desktop:
            result = self.open(desktop, title='Worker')
        self.assertTrue(result['created'])
        self.saved_pages = {None: {'data': [dict(self.thread, name='Worker', cwd=self.root + '/.')], 'nextCursor': None}}
        with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop, title='Worker')
        self.assertEqual(caught.exception.stage, 'duplicate')
        self.assertEqual(desktop.calls, [])

    def test_issue44_duplicate_malformed_page_never_creates(self):
        for page in ({'data': [], 'nextCursor': 12}, {'data': None},
                     {'data': [dict(self.thread, name='Worker', id='invalid')]},
                     {'data': [dict(self.thread, name='Worker', cwd=None)]}):
            with self.subTest(page=page):
                self.saved_pages = {None: page}
                self.calls.clear()
                with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
                    self.open(desktop, title='Worker')
                self.assertEqual(caught.exception.stage, 'duplicate')
                self.assertFalse(caught.exception.created)
                self.assertFalse(any(m=='thread/start' for m,_,_ in self.calls))
                self.assertEqual(desktop.calls, [])

    def test_issue44_cli_new_skips_duplicate_scan(self):
        self.saved_pages = {None: {'data': [dict(self.thread, name='Worker')], 'nextCursor': None}}
        with ModelDesktop() as desktop:
            code, result = self.cli_open(desktop, '--title', 'Worker', '--new')
        self.assertEqual(code, 0)
        self.assertTrue(result['created'])
        self.assertFalse(any(m=='thread/list' for m,_,_ in self.calls))

    def test_issue44_ambiguous_create_has_null_id_and_no_retry(self):
        self.fail_method = 'thread/start'
        with ModelDesktop() as desktop:
            code, result = self.cli_open(desktop)
        self.assertEqual(code, 1)
        self.assertTrue(result['uncertain'])
        self.assertFalse(result['created'])
        self.assertIsNone(result['session']['id'])
        self.assertEqual(sum(m=='thread/start' for m,_,_ in self.calls), 1)
        self.assertEqual([call['method'] for call in desktop.calls], ['initialize'])

    def test_issue44_registration_both_failures_preserve_refusal_and_one_attempt(self):
        with ModelDesktop(refuse_permissions=True) as desktop, \
                patch.object(bridge.broker, 'request', side_effect=failed_registration_rpc) as register:
            code, result = self.cli_open(desktop, '--register', 'worker', '--project', 'demo')
        self.assertEqual(code, 1)
        self.assertEqual(result['stage'], 'permissions')
        self.assertIn('Full Access', result['error'])
        self.assertIsNone(result['registration_error'])
        self.assertFalse(result['registered'])
        self.assertNotIn('secret', json.dumps(result))
        self.assertFalse(any(call.args[1]['op'] == 'register' for call in register.call_args_list))

    def test_issue44_registration_success_and_refusal_share_keys(self):
        with ModelDesktop() as desktop, patch.object(bridge.broker, 'request', side_effect=empty_registration_rpc) as register:
            code, success = self.cli_open(desktop, '--register', 'worker', '--project', 'demo')
        self.assertEqual(code, 0)
        self.assertTrue(success['registered'])
        self.assertEqual([call.args[1]['op'] for call in register.call_args_list], ['routes', 'register'])
        with ModelDesktop(refuse_permissions=True) as desktop, patch.object(bridge.broker, 'request', side_effect=empty_registration_rpc):
            code, refusal = self.cli_open(desktop, '--register', 'worker', '--project', 'demo')
        self.assertEqual(code, 1)
        self.assertEqual(set(success), set(refusal))
        self.assertFalse(refusal['registered'])

    def test_issue44_registration_invalid_pair_stops_before_creation(self):
        for extra in (('--register', 'worker'), ('--project', 'demo')):
            with ModelDesktop() as desktop:
                code, result = self.cli_open(desktop, *extra)
            self.assertEqual(code, 1)
            self.assertIsNone(result['session']['id'])
            self.assertFalse(result['created'])
        self.assertEqual(self.calls, [])

    def test_issue44_registration_register_new_keeps_permission_refusal(self):
        real_open = codex_new.open_codex
        with ModelDesktop(refuse_permissions=True) as desktop:
            def create(**kwargs):
                self.assertTrue(kwargs['force_new'])
                return real_open(**kwargs, client_factory=self.factory, opener=self.urls.append,
                                 owner_factory=lambda **kw: codex_live.Client(desktop.path, **kw))
            with patch.object(codex_new, 'open_codex', side_effect=create), \
                    patch.object(bridge.broker, 'request', side_effect=empty_registration_rpc) as register:
                out = io.StringIO()
                with patch('sys.stdout', out):
                    code = bridge.main(['register', 'worker', '--project', 'demo', '--transport', 'codex',
                                        '--new', '--cwd', self.root, '--state-dir', self.root])
        value = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(value['registered'])
        self.assertEqual(value['stage'], 'permissions')
        self.assertFalse(any(call.args[1]['op'] == 'register' for call in register.call_args_list))

    def test_issue137_v13_permission_update_and_stderr_confirmation(self):
        with ModelDesktop(snapshot_version=13) as desktop, patch('sys.stderr', new_callable=io.StringIO) as err:
            code, result = self.cli_open(desktop)
        self.assertEqual(code, 0)
        self.assertEqual(result['settings_update'], {'applied': True, 'resultType': 'success'})
        self.assertEqual(err.getvalue(), 'Codex open confirmed: stage=complete approvalPolicy=never sandbox=dangerFullAccess\n')

    def test_issue137_unknown_snapshot_version_fails_without_registration(self):
        with ModelDesktop(snapshot_version=99) as desktop, patch('sys.stderr', new_callable=io.StringIO) as err, \
                patch.object(bridge.broker, 'request', side_effect=empty_registration_rpc) as register:
            code, result = self.cli_open(desktop, '--register', 'worker', '--project', 'demo')
        self.assertEqual(code, 1)
        self.assertEqual(result['stage'], 'permissions')
        self.assertFalse(result['registered'])
        self.assertEqual([call.args[1]['op'] for call in register.call_args_list], ['routes'])
        self.assertEqual(err.getvalue(), 'Codex open failed: stage=permissions approvalPolicy=None sandbox=None\n')

    def test_issue44_diagnostics_unknown_values_are_redacted(self):
        clean = codex_new.permission_diagnostics({'approvalPolicy': {'secret': '/private/config'},
            'activePermissionProfile': {'id': 'secret', 'extends': '/private/config'},
            'sandboxPolicy': {'type': 'secret', 'credential': 'secret'}})
        self.assertNotIn('secret', json.dumps(clean))
        self.assertNotIn('/private', json.dumps(clean))
        self.assertFalse(codex_new.has_full_access(clean))

    def test_issue44_diagnostics_ambiguous_settings_update_never_replays(self):
        with ModelDesktop(drop_update=True) as desktop:
            code, result = self.cli_open(desktop)
        self.assertEqual(code, 1)
        self.assertTrue(result['created'])
        self.assertTrue(result['adopted'])
        self.assertTrue(result['uncertain'])
        self.assertEqual(result['settings_update'], {'applied': None, 'resultType': None})
        self.assertEqual(sum(x['method']=='thread-follower-update-thread-settings' for x in desktop.calls), 1)

    def test_issue44_diagnostics_error_response_reports_type_without_payload(self):
        with ModelDesktop(model='requested-model', refuse_permissions=True, update_error=True) as desktop:
            code, result = self.cli_open(desktop)
        self.assertEqual(code, 1)
        self.assertEqual(result['stage'], 'permissions')
        self.assertEqual(result['settings_update'], {'applied': None, 'resultType': 'error'})
        self.assertEqual(result['permission_settings']['approvalPolicy'], 'on-request')
        self.assertNotIn('secret', json.dumps(result))
        self.assertNotIn('/private/transport', json.dumps(result))
        self.assertEqual(sum(x['method']=='thread-follower-update-thread-settings' for x in desktop.calls), 1)

    def test_issue44_retry_same_title_and_cwd_refuses_saved_thread(self):
        with ModelDesktop(refuse_permissions=True) as desktop:
            code, first = self.cli_open(desktop, '--title', 'Worker')
        self.assertEqual(code, 1)
        self.saved_pages = {None: {'data': [dict(self.thread)], 'nextCursor': None}}
        with ModelDesktop() as desktop:
            code, retry = self.cli_open(desktop, '--title', 'Worker')
        self.assertEqual(code, 1)
        self.assertEqual(retry['stage'], 'duplicate')
        self.assertEqual(retry['session']['id'], first['session']['id'])
        self.assertFalse(retry['created'])
        self.assertEqual(sum(m=='thread/start' for m,_,_ in self.calls), 1)
        self.assertEqual(desktop.calls, [])

    def test_creator_substitution_is_not_accepted(self):
        self.substitute_model = True
        with ModelDesktop() as desktop, self.assertRaisesRegex(codex_new.CreationError,'substituted') as caught:
            self.open(desktop,model='requested-model')
        self.assertTrue(caught.exception.created)
        self.assertEqual(self.urls,[])

    def test_unknown_create_failure_never_retries(self):
        self.fail_method='thread/start'
        with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop)
        self.assertTrue(caught.exception.uncertain)
        self.assertFalse(caught.exception.created)
        self.assertEqual(sum(method=='thread/start' for method,_,_ in self.calls),1)
        self.assertTrue(all(c.closed for c in self.instances))

    def test_title_failure_preserves_created_id(self):
        self.fail_method='thread/name/set'
        with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop,title='Title')
        self.assertEqual(caught.exception.session,self.sid)
        self.assertTrue(caught.exception.created)
        self.assertFalse(caught.exception.adopted)
        self.assertEqual(caught.exception.stage,'title')
        self.assertEqual(self.urls,[])

    def test_slow_title_rpc_uses_the_whole_deadline(self):
        # Under load thread/name/set took longer than the old 10 s per-step cut (#383).
        clock = SimpleNamespace(offset=0)
        real = codex_new.time
        fake = SimpleNamespace(monotonic=lambda: real.monotonic() + clock.offset, sleep=real.sleep)
        seen = {}

        def slow(method, client):
            if method == 'thread/name/set':
                seen['timeout'] = client.timeout
                clock.offset += 11
        self.on_call = slow
        with ModelDesktop() as desktop, patch.object(codex_new, 'time', fake):
            result = self.open(desktop, title='Title', model='requested-model', timeout=60)
        self.assertGreater(seen['timeout'], 11)
        self.assertEqual(result['stage'], 'complete')
        self.assertEqual(result['session']['name'], 'Title')

    def test_title_rpc_failure_keeps_its_cause(self):
        cases = [(sessions.CodexRpcTimeout('Codex thread/name/set timed out'), 'Codex thread/name/set timed out'),
                 (sessions.CodexRpcError('thread/name/set', {'code': -32000, 'message': 'busy'}),
                  "Codex thread/name/set: {'code': -32000, 'message': 'busy'}"),
                 (sessions.DiscoveryError('Codex app-server exited: PRIVATE STDERR'), 'Codex app-server exited')]
        for raised, cause in cases:
            with self.subTest(raised=type(raised).__name__):
                self.calls.clear()
                self.fail_method, self.fail_error = 'thread/name/set', raised
                with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
                    self.open(desktop, title='Title')
                error = caught.exception
                self.assertEqual(error.stage, 'title')
                self.assertTrue(error.created)
                self.assertEqual(error.session, self.sid)
                self.assertIn('do not create another thread automatically', str(error))
                self.assertIn(f'({cause})', str(error))
                self.assertNotIn('PRIVATE', str(error))
                self.assertEqual(sum(method == 'thread/name/set' for method, _, _ in self.calls), 1)

    def test_persistence_cwd_mismatch_stops_before_adoption(self):
        self.reader_wrong_cwd=True
        with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop)
        self.assertTrue(caught.exception.created)
        self.assertEqual(caught.exception.stage,'persistence')
        self.assertEqual(self.urls,[])

    def test_issue156_open_with_missing_or_refused_watcher_creates_no_thread(self):
        real_open = codex_new.open_codex
        endpoint = Path(self.root, 'ipc.sock')
        command = ['open', '--provider', 'codex', '--cwd', self.root,
                   '--state-dir', self.root, '--register', 'worker', '--project', 'demo']

        def create(**kwargs):
            kwargs['timeout'] = .05
            return real_open(**kwargs, client_factory=self.factory, opener=self.urls.append, poll=.005)

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as inactive:
            for reason in (codex_live.EndpointUnavailable.MISSING, codex_live.EndpointUnavailable.REFUSED):
                if reason == codex_live.EndpointUnavailable.REFUSED:
                    inactive.bind(str(endpoint))  # Bound socket with no listening server.
                self.calls.clear()
                self.urls.clear()
                out = io.StringIO()
                with self.subTest(reason=reason), \
                        patch.dict(os.environ, {'AGENT_BRIDGE_CODEX_IPC': str(endpoint)}), \
                        patch.object(codex_new, 'open_codex', side_effect=create), patch('sys.stdout', out), \
                        patch.object(broker, 'request', side_effect=empty_registration_rpc) as rpc:
                    self.assertEqual(bridge.main(command), 1)
                    self.assertNotIn('thread/start', [method for method, _, _ in self.calls])
                    self.assertEqual(self.urls, [])
                    result = json.loads(out.getvalue())
                    for key in ('created', 'adopted', 'registered', 'uncertain'):
                        self.assertFalse(result[key], key)
                    self.assertIsNone(result['session']['id'])
                    self.assertEqual(result['stage'], 'preflight')
                    self.assertIn(reason, result['error'])
                    self.assertNotIn(str(endpoint), result['error'])
                    self.assertEqual([call.args[1]['op'] for call in rpc.call_args_list], ['routes'])

    def test_open_registers_queue_wake_with_default_or_configured_permissions(self):
        self.thread['historyMode'] = 'paginated'
        real_open = codex_new.open_codex
        turn_id = str(uuid.uuid4())
        prepared = SimpleNamespace(app_version='99.0.1', app_build='1')
        command = ['open', '--provider', 'codex', '--cwd', self.root, '--register', 'worker',
                   '--project', 'demo', '--state-dir', self.root, '--model', 'requested-model']

        def create(**kwargs):
            return real_open(**kwargs, opener=self.urls.append)

        def prepare_context():
            # The read-only wake preflight takes no deadline (#380).
            self.assertTrue(all(client.closed for client in self.instances))
            return prepared

        def adopt(context, route, model, timeout):
            self.assertIs(context, prepared)
            self.assertEqual(route, {'session': self.sid, 'cwd': self.root, 'transport': 'codex'})
            self.assertEqual(model, 'requested-model')
            self.assertTrue(all(client.closed for client in self.instances))
            self.assertGreater(timeout, 0)
            self.assertEqual([method for method, _, _ in self.calls][-4:],
                             ['thread/name/set', 'thread/read', 'thread/settings/update', 'thread/read'])
            return {'model': model, 'permission_settings': permissions, 'turn_id': turn_id}

        endpoint = codex_live.EndpointUnavailable
        workspace = {'activePermissionProfile': {'id': ':workspace'}, 'approvalPolicy': 'on-request',
                     'sandboxPolicy': {'type': 'workspaceWrite', 'networkAccess': False}}
        read_only = {'activePermissionProfile': {'id': ':read-only'}, 'approvalPolicy': 'on-request',
                     'sandboxPolicy': {'type': 'readOnly'}}
        full_access = dict(full_permissions(), activePermissionProfile={'id': ':danger-full-access'})
        cases = ((False, endpoint.MISSING, read_only, 'read-only'),
                 (False, endpoint.REFUSED, workspace, 'workspace-write'),
                 (False, endpoint.MISSING, full_access, None),
                 (True, endpoint.REFUSED, workspace, None))
        for configured, reason, permissions, warning_sandbox in cases:
            if configured:
                Path(self.root, 'policy.json').write_text(json.dumps({
                    CODEX_DESKTOP_WAKE_PERMISSIONS: 'workspace-write'}))
            self.calls.clear()
            with self.subTest(configured=configured, permissions=permissions), \
                    patch.object(codex_new, 'open_codex', side_effect=create), \
                    patch.object(codex_live, 'Client', side_effect=endpoint(endpoint.DEFAULT, reason)) as ipc, \
                    patch.object(codex_wake_open, 'prepare', side_effect=prepare_context) as prepare, \
                    patch.object(codex_wake_open, 'adopt', side_effect=adopt) as wake, \
                    patch.object(sessions, 'CodexClient', side_effect=self.factory) as creator, \
                    patch.object(broker, 'request', side_effect=empty_registration_rpc) as rpc, \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(bridge.main(command), 0)
                result = json.loads(out.getvalue())
            ipc.assert_called_once()
            prepare.assert_called_once()
            wake.assert_called_once()
            self.assertEqual([call.kwargs.get('executable') for call in creator.call_args_list],
                             [None] + [str(codex_wake_open.codex_queue.CLI)] * 3)
            self.assertEqual(self.urls, [])
            self.assertEqual([call.args[1]['op'] for call in rpc.call_args_list], ['routes', 'register'])
            self.assertEqual(rpc.call_args.args[1]['session'], self.sid)
            self.assertTrue(all(result[key] for key in ('created', 'adopted', 'registered')))
            self.assertFalse(result['uncertain'])
            self.assertEqual(result['session']['name'], 'demo/worker')
            self.assertEqual(result['adoption_mode'], 'desktop-queue-wake')
            self.assertEqual(result['wake_turn_id'], turn_id)
            self.assertEqual(result['desktop_app_version'], prepared.app_version)
            self.assertEqual(result['desktop_app_build'], prepared.app_build)
            self.assertEqual(result['permission_settings'], permissions)
            self.assertEqual(result['permission_settings_source'], 'Desktop wake turn context')
            if warning_sandbox is None:
                self.assertIsNone(result['warning'])
            else:
                self.assertEqual(result['warning']['code'], 'CODEX_DESKTOP_WAKE_RESTRICTED')
                self.assertEqual(result['warning']['message'],
                                 f'The Desktop wake turn ran with {warning_sandbox} sandbox, no network access and '
                                 'on-request approval, not the Full Access the bridge requested. '
                                 'Later turns are not verified.')
            self.assertEqual(result['model'], 'requested-model')
            self.assertEqual(result['creator_settings']['sandbox']['type'], 'dangerFullAccess')
            self.assertEqual([method for method, _, _ in self.calls].count('thread/start'), 1)
            self.assertEqual([(method, params.get('includeTurns')) for method, params, client in self.calls
                              if client.creator and method in ('thread/name/set', 'thread/read')],
                             [('thread/name/set', None), ('thread/read', True)])
            # The creator stays on its existing contract. Only the saved update varies.
            start, = [params for method, params, _ in self.calls if method == 'thread/start']
            self.assertEqual((start['permissions'], start['approvalPolicy']), (':danger-full-access', 'never'))
            self.assertEqual([params for method, params, _ in self.calls if method == 'thread/settings/update'],
                             [{'threadId': self.sid, 'permissions': ':workspace' if configured else ':danger-full-access',
                               'approvalPolicy': 'on-request' if configured else 'never'}])

    def open_with_effort(self, effort, ran_with, levels=('medium', 'high')):
        endpoint = codex_live.EndpointUnavailable
        self.calls.clear()
        self.catalog = [{'model': 'requested-model',
                         'supportedReasoningEfforts': [{'reasoningEffort': level} for level in levels]}]
        confirmed = {'model': 'requested-model', 'turn_id': str(uuid.uuid4()), 'effort': ran_with,
                     'permission_settings': full_permissions()}
        prepared = SimpleNamespace(app_version='1', app_build='2')
        with patch.object(codex_live, 'Client', side_effect=endpoint(endpoint.DEFAULT, endpoint.MISSING)), \
                patch.object(codex_wake_open, 'prepare', return_value=prepared), \
                patch.object(codex_wake_open, 'adopt', return_value=confirmed):
            return codex_new.open_codex(self.root, model='requested-model', client_factory=self.factory,
                                        opener=self.urls.append, allow_queue_wake=True, effort=effort)

    def saved_settings(self):
        return [params for method, params, _ in self.calls if method == 'thread/settings/update']

    def test_effort_is_saved_with_the_settings_and_confirmed_by_the_wake_turn(self):
        self.assertEqual(self.open_with_effort('high', 'high')['effort'], 'high')
        self.assertEqual([params['effort'] for params in self.saved_settings()], ['high'])
        # Without the flag nothing is sent, and the result still reports what ran.
        self.assertEqual(self.open_with_effort(None, 'medium')['effort'], 'medium')
        self.assertNotIn('effort', self.saved_settings()[0])

    def test_effort_the_wake_turn_did_not_use_fails_after_creation(self):
        with self.assertRaisesRegex(codex_new.CreationError, 'did not run with the requested --effort') as failed:
            self.open_with_effort('high', 'medium')
        self.assertEqual(failed.exception.stage, 'effort')
        self.assertTrue(failed.exception.created)
        self.assertEqual(failed.exception.result['effort'], 'medium')

    def test_unusable_effort_is_refused_before_creation(self):
        for effort, levels, message in (('huge', ('medium', 'high'), 'choose one of: medium, high'),
                                        ('high', (), 'none advertised'), (' ', ('high',), 'nonempty string')):
            with self.subTest(effort=effort), self.assertRaisesRegex(codex_new.CreationError, message) as refused:
                self.open_with_effort(effort, effort, levels)
            self.assertFalse(refused.exception.created)
            self.assertNotIn('thread/start', [method for method, _, _ in self.calls])

    def test_effort_is_refused_when_the_desktop_uses_ipc(self):
        self.catalog = [{'model': 'requested-model', 'supportedReasoningEfforts': [{'reasoningEffort': 'high'}]}]
        with ModelDesktop(model='requested-model') as desktop, \
                self.assertRaisesRegex(codex_new.CreationError, 'no thread was created') as refused:
            self.open(desktop, model='requested-model', effort='high')
        self.assertFalse(refused.exception.created)
        self.assertNotIn('thread/start', [method for method, _, _ in self.calls])

    def test_cli_passes_effort_only_to_a_new_codex_session(self):
        created = codex_new.open_result()
        created.update(created=True, adopted=True, stage='complete', effort='high')
        created['session'].update(id=self.sid, cwd=self.root)
        with patch.object(sessions, 'open_session', return_value=created) as opening, \
                patch.object(broker, 'request', side_effect=empty_registration_rpc), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(bridge.main(['open', '--provider', 'codex', '--cwd', self.root, '--state-dir', self.root,
                                          '--effort', 'high']), 0)
        self.assertEqual(opening.call_args.kwargs['effort'], 'high')
        self.assertEqual(json.loads(out.getvalue())['effort'], 'high')
        for command in (['open', '--provider', 'agy', '--cwd', self.root],
                        ['register', 'w', '--project', 'p', '--transport', 'claude-peer', '--new', '--cwd', self.root],
                        ['register', 'w', '--project', 'p', '--transport', 'codex', '--session', self.sid,
                         '--cwd', self.root]):
            with self.subTest(command=command[:4]), patch.object(sessions, 'open_session') as opening, \
                    patch.object(broker, 'request') as rpc, \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(bridge.main([*command, '--state-dir', self.root, '--effort', 'high']), 1)
                self.assertIn('--effort applies only to a new Codex session', json.loads(out.getvalue())['error'])
            opening.assert_not_called()
            rpc.assert_not_called()

    def test_queue_wake_policy_does_not_change_desktop_ipc(self):
        Path(self.root, 'policy.json').write_text(json.dumps({
            CODEX_DESKTOP_WAKE_PERMISSIONS: 'workspace-write'}))
        with ModelDesktop(model='requested-model') as desktop, \
                patch.object(codex_wake_open, 'prepare') as prepare:
            code, result = self.cli_open(desktop)
            update, = [call for call in desktop.calls if call['method'] == 'thread-follower-update-thread-settings']
        self.assertEqual(code, 0)
        self.assertEqual(result['adoption_mode'], 'desktop-ipc')
        self.assertEqual(result['permission_settings'], full_permissions())
        self.assertEqual(update['params']['threadSettings'], {
            'permissions': ':danger-full-access', 'approvalPolicy': 'never'})
        self.assertFalse(any(method == 'thread/settings/update' for method, _, _ in self.calls))
        prepare.assert_not_called()

    def test_invalid_queue_wake_policy_refuses_before_creation_without_leaking_contents(self):
        path = Path(self.root, 'policy.json')
        command = ['open', '--provider', 'codex', '--cwd', self.root, '--state-dir', self.root]
        for invalid in (None, True, '', 'read-only', ':workspace', 'private-unrecognized-profile'):
            path.write_text(json.dumps({CODEX_DESKTOP_WAKE_PERMISSIONS: invalid}))
            with self.subTest(invalid=invalid), patch.object(sessions, 'open_session') as create, \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(bridge.main(command), 1)
                result = json.loads(out.getvalue())
            create.assert_not_called()
            self.assertEqual(result['stage'], 'preflight')
            self.assertFalse(result['created'] or result['registered'] or result['uncertain'])
            self.assertIn(CODEX_DESKTOP_WAKE_PERMISSIONS, result['error'])
            self.assertNotIn(str(path), result['error'])
            self.assertNotIn('private-unrecognized-profile', result['error'])

    def test_queue_wake_preflight_refuses_without_creating_or_retrying(self):
        endpoint = codex_live.EndpointUnavailable
        cases = [(True, endpoint.DEFAULT, endpoint.MISSING, 1),
                 (True, endpoint.DEFAULT, endpoint.UNSAFE, 0),
                 (True, endpoint.DEFAULT, endpoint.TIMEOUT, 0),
                 (True, endpoint.DEFAULT, endpoint.INITIALIZE, 0),
                 (True, endpoint.CONFIGURED, endpoint.MISSING, 0),
                 (False, endpoint.DEFAULT, endpoint.MISSING, 0)]
        for allow, name, reason, prepare_calls in cases:
            self.calls.clear()
            with self.subTest(allow=allow, name=name, reason=reason), \
                    patch.object(codex_live, 'Client', side_effect=endpoint(name, reason)) as ipc, \
                    patch.object(codex_wake_open, 'prepare',
                                 side_effect=codex_wake_open.WakeError('unsupported topology')) as prepare, \
                    patch.object(codex_wake_open, 'adopt') as wake, \
                    self.assertRaises(codex_new.CreationError) as rejected:
                codex_new.open_codex(self.root, client_factory=self.factory, opener=self.urls.append,
                                     allow_queue_wake=allow)
            error = rejected.exception
            self.assertEqual(error.stage, 'preflight')
            self.assertFalse(error.created or error.uncertain or error.adopted)
            self.assertNotIn('thread/start', [method for method, _, _ in self.calls])
            self.assertEqual(self.urls, [])
            self.assertEqual(prepare.call_count, prepare_calls)
            ipc.assert_called_once()
            wake.assert_not_called()

    def test_queue_probe_failure_keeps_its_cause(self):
        endpoint = codex_live.EndpointUnavailable
        timeout = codex_wake_open.codex_queue.OwnerProbeStillRunning('lsof')
        cases = [(timeout, str(timeout)),
                 (codex_wake_open.codex_queue.QueueOwnerUnavailable('two holders'), 'two holders'),
                 (RuntimeError('private detail'), None)]
        for raised, cause in cases:
            with self.subTest(raised=type(raised).__name__), \
                    patch.object(codex_live, 'Client', side_effect=endpoint(endpoint.DEFAULT, endpoint.MISSING)), \
                    patch.object(codex_wake_open, 'prepare', side_effect=raised), \
                    self.assertRaises(codex_new.CreationError) as rejected:
                codex_new.open_codex(self.root, client_factory=self.factory, opener=self.urls.append,
                                     allow_queue_wake=True)
            error = rejected.exception
            self.assertEqual(error.stage, 'preflight')
            self.assertFalse(error.created or error.uncertain or error.adopted)
            self.assertIn('do not create another thread automatically', str(error))
            self.assertEqual(error.result['error'], str(error))
            if cause is None:
                self.assertNotIn('private detail', str(error))
            else:
                self.assertIn(cause, str(error))

    def test_queue_wake_without_exact_model_and_permissions_keeps_uuid_unregistered(self):
        real_open = codex_new.open_codex
        permissions = {'activePermissionProfile': {'id': ':read-only'},
                       'approvalPolicy': 'on-request', 'sandboxPolicy': {'type': 'readOnly'}}
        command = ['register', 'worker', '--project', 'demo', '--transport', 'codex',
                   '--cwd', self.root, '--new', '--state-dir', self.root, '--model', 'requested-model']

        def create(**kwargs):
            return real_open(**kwargs, client_factory=self.factory, opener=self.urls.append)

        workspace = dict(permissions, activePermissionProfile={'id': ':workspace'},
                         sandboxPolicy={'type': 'workspaceWrite', 'networkAccess': False})
        invalid_sandboxes = ({'type': 'workspaceWrite'},
                             {'type': 'workspaceWrite', 'networkAccess': True},
                             {'type': 'workspaceWrite', 'networkAccess': 0},
                             {'type': 'workspaceWrite', 'networkAccess': False, 'extra': True})
        invalid = [dict(permissions, activePermissionProfile=None),
                   *(dict(workspace, sandboxPolicy=sandbox) for sandbox in invalid_sandboxes)]
        default = [(False, 'model', 'substituted', permissions),
                   *((False, 'permissions', 'requested-model', observed) for observed in invalid)]
        configured = [(True, 'permissions', 'requested-model', observed) for observed in (
            *invalid, permissions, dict(full_permissions(), activePermissionProfile={'id': ':danger-full-access'}),
            dict(workspace, approvalPolicy='never'),
            dict(workspace, activePermissionProfile={'id': ':workspace-write'}),
            dict(workspace, activePermissionProfile={'id': ':workspace', 'extends': None}))]
        endpoint = codex_live.EndpointUnavailable
        for opted_in, stage, model, observed in default + configured:
            if opted_in:
                Path(self.root, 'policy.json').write_text(json.dumps({
                    CODEX_DESKTOP_WAKE_PERMISSIONS: 'workspace-write'}))
            self.calls.clear()
            with self.subTest(opted_in=opted_in, stage=stage, observed=observed), \
                    patch.object(codex_new, 'open_codex', side_effect=create), \
                    patch.object(codex_live, 'Client', side_effect=endpoint(endpoint.DEFAULT, endpoint.MISSING)), \
                    patch.object(codex_wake_open, 'prepare',
                                 return_value=SimpleNamespace(app_version='99.0.1', app_build='1')), \
                    patch.object(codex_wake_open, 'adopt', return_value={
                        'model': model, 'permission_settings': observed, 'turn_id': str(uuid.uuid4())}) as wake, \
                    patch.object(broker, 'request', side_effect=empty_registration_rpc) as rpc, \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                self.assertEqual(bridge.main(command), 1)
                result = json.loads(out.getvalue())
            self.assertEqual(result['stage'], stage)
            self.assertEqual(result['session']['id'], self.sid)
            self.assertTrue(result['created'] and result['uncertain'])
            self.assertFalse(result['adopted'] or result['registered'])
            self.assertIsNone(result['wake_turn_id'])
            self.assertEqual((result['desktop_app_version'], result['desktop_app_build']), ('99.0.1', '1'))
            if opted_in:
                self.assertIn('owner policy requirements', result['error'])
            self.assertEqual([call.args[1]['op'] for call in rpc.call_args_list], ['routes'])
            self.assertEqual([method for method, _, _ in self.calls].count('thread/start'), 1)
            self.assertEqual(self.urls, [])
            wake.assert_called_once()

    def test_no_owner_never_registers_or_creates_replacement(self):
        with ModelDesktop(behavior='no-owner') as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop,timeout=.02)
        self.assertTrue(caught.exception.created)
        self.assertFalse(caught.exception.adopted)
        self.assertEqual(self.urls,['codex://threads/'+self.sid])
        self.assertEqual(sum(method=='thread/start' for method,_,_ in self.calls),1)

    def test_launcher_timeout_keeps_recovery_id(self):
        def fail(url):raise subprocess.TimeoutExpired(['open',url],10)
        with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop,opener=fail)
        self.assertEqual(caught.exception.session,self.sid)
        self.assertTrue(caught.exception.uncertain)
        self.assertFalse(caught.exception.adopted)

    def test_unexpected_post_create_error_preserves_recovery_identity(self):
        def fail(url):raise RuntimeError('unexpected launcher adapter failure')
        with ModelDesktop() as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop,opener=fail)
        self.assertEqual(caught.exception.session,self.sid)
        self.assertTrue(caught.exception.created)
        self.assertTrue(caught.exception.uncertain)
        self.assertFalse(caught.exception.adopted)
        self.assertEqual(caught.exception.stage,'adoption')
        self.assertEqual(sum(method=='thread/start' for method,_,_ in self.calls),1)
        self.assertTrue(all(c.closed for c in self.instances))

    def test_model_update_refusal_and_readback_substitution_fail(self):
        for options in ({'reject_update':True},{'keep_model':True}):
            with self.subTest(options=options), ModelDesktop(**options) as desktop, self.assertRaises(codex_new.CreationError) as caught:
                self.open(desktop,model='requested-model')
            self.assertTrue(caught.exception.adopted)
            self.assertEqual(sum(x['method']=='thread-follower-update-thread-settings' for x in desktop.calls),1)

    def test_missing_model_readback_fails_after_adoption(self):
        with ModelDesktop(model=None) as desktop, self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop)
        self.assertTrue(caught.exception.adopted)

    def test_input_refusals_precede_creation(self):
        for kwargs in ({'model':''},{'title':' '},{'timeout':0},{'timeout':float('nan')},{'timeout':float('inf')}):
            with self.subTest(kwargs=kwargs), self.assertRaises(codex_new.CreationError):
                codex_new.open_codex(self.root,client_factory=self.factory,opener=self.urls.append,**kwargs)
        self.assertEqual(self.instances,[])
        with self.assertRaises(codex_new.CreationError):
            codex_new.open_codex(self.root+'/absent',client_factory=self.factory,opener=self.urls.append)

    def test_issue101_invalid_route_identifiers_refused_before_open(self):
        for command in (
                ['register', '--transport', 'codex', '--new'],
                ['open', '--provider', 'codex']):
            for name, project in (('Bad Name', 'demo'), ('worker', ''),
                                  ('worker', 'Bad Project'), ('', 'demo')):
                route = [name] if command[0] == 'register' else ['--register', name]
                with self.subTest(command=command, name=name, project=project), \
                        patch.object(sessions, 'open_session', return_value=codex_new.open_result()) as create, \
                        patch.object(broker, 'request') as register, \
                        patch('sys.stdout', io.StringIO()) as out:
                    code = bridge.main([*command, *route, '--project', project, '--cwd', self.root])
                    self.assertEqual(code, 1)
                    self.assertEqual(json.loads(out.getvalue())['stage'], 'preflight')
                    create.assert_not_called()
                    register.assert_not_called()

    def test_issue101_default_duplicate_names_effective_title(self):
        self.thread['name'] = 'demo/worker'
        self.saved_pages = {None: {'data': [dict(self.thread)], 'nextCursor': None}}
        real_open = codex_new.open_codex
        create = functools.partial(real_open, client_factory=self.factory, opener=self.urls.append)
        with patch.object(codex_new, 'open_codex', side_effect=create), \
                patch.object(bridge.broker, 'request', side_effect=empty_registration_rpc) as preflight, \
                patch('sys.stdout', io.StringIO()) as out:
            code = bridge.main(['open', '--provider', 'codex', '--register', 'worker',
                                '--project', 'demo', '--cwd', self.root])
        self.assertEqual(code, 1)
        self.assertIn("default title 'demo/worker'", json.loads(out.getvalue())['error'])
        self.assertFalse(any(method == 'thread/start' for method, _, _ in self.calls))
        self.assertEqual([call.args[1] for call in preflight.call_args_list], [{'op': 'routes', 'project': 'demo'}])

    def test_issue101_multiple_mismatches_have_distinct_separator(self):
        with ModelDesktop(refuse_permissions=True) as desktop, \
                self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop)
        self.assertIn('required :danger-full-access; approvalPolicy:', str(caught.exception))
        self.assertIn('required never; sandboxPolicy.type:', str(caught.exception))

    def test_issue101_settle_read_timeout_keeps_latest_mismatch(self):
        workspace = dict(full_permissions(), sandboxPolicy={'type': 'workspaceWrite'})
        latest = dict(full_permissions(), sandboxPolicy={'type': 'readOnly'})
        with ModelDesktop() as desktop, \
                patch.object(codex_live.Client, 'snapshot', side_effect=[
                    {'latestThreadSettings': {}},
                    {'latestThreadSettings': workspace},
                    {'latestThreadSettings': latest},
                    codex_live.ResponseTimeout('private timeout detail')]), \
                self.assertRaises(codex_new.CreationError) as caught:
            self.open(desktop, timeout=1)
        error = caught.exception
        self.assertEqual(error.stage, 'permissions')
        self.assertTrue(error.adopted)
        self.assertTrue(error.uncertain)
        self.assertIn('sandboxPolicy.type: found readOnly, required dangerFullAccess', str(error))
        self.assertEqual(error.result['permission_settings'], latest)
        self.assertNotIn('private timeout detail', str(error))
        self.assertEqual(sum(x['method'] == 'thread-follower-update-thread-settings'
                             for x in desktop.calls), 1)

    def settle_with_clock(self, deadline, poll, read_seconds):
        clock = SimpleNamespace(now=0.0)
        client = SimpleNamespace(timeout=10)
        values = dict(full_permissions(), sandboxPolicy={'type': 'workspaceWrite'})
        def sleep(seconds):
            clock.now += seconds
        def read(*args):
            clock.now += read_seconds
            return values
        with patch.object(codex_new.time, 'monotonic', side_effect=lambda: clock.now), \
                patch.object(codex_new.time, 'sleep', side_effect=sleep), \
                patch.object(codex_new, 'permission_settings', side_effect=read) as reads:
            result = codex_new.settled_permissions(client, self.sid, 'fake-owner', values, deadline, poll)
        self.assertEqual(result, values)
        self.assertEqual(client.timeout, 10)
        return reads.call_count, clock.now

    def test_issue101_settle_attempt_cap_independent_of_time_bound(self):
        reads, elapsed = self.settle_with_clock(deadline=10, poll=0, read_seconds=.001)
        self.assertEqual(reads, codex_new.PERMISSION_SETTLE_ATTEMPTS)
        self.assertLess(elapsed, codex_new.PERMISSION_SETTLE_SECONDS)

    def test_issue101_settle_creation_deadline_independent_of_attempt_cap(self):
        reads, elapsed = self.settle_with_clock(deadline=.025, poll=.01, read_seconds=0)
        self.assertEqual(reads, 2)
        self.assertAlmostEqual(elapsed, .025)

    def test_issue101_settle_seconds_independent_of_creation_deadline(self):
        reads, elapsed = self.settle_with_clock(deadline=10, poll=.3, read_seconds=0)
        self.assertEqual(reads, 6)
        self.assertEqual(elapsed, codex_new.PERMISSION_SETTLE_SECONDS)

    def test_issue95_registered_title_reaches_creator_and_duplicate_detection(self):
        real_open = codex_new.open_codex
        for command in (
                ['register', 'worker', '--project', 'demo', '--transport', 'codex', '--new'],
                ['open', '--provider', 'codex', '--register', 'worker', '--project', 'demo']):
            for title_args, expected in (([], 'demo/worker'), (['--title', 'T'], 'T')):
                with self.subTest(command=command, title=expected):
                    self.calls.clear()
                    self.saved_pages = {None: {'data': [], 'nextCursor': None}}
                    with ModelDesktop() as desktop, RunningBroker() as server:
                        create = functools.partial(real_open, client_factory=self.factory,
                            opener=self.urls.append,
                            owner_factory=lambda **kw: codex_live.Client(desktop.path, **kw),
                            poll=.005)
                        with patch.object(codex_new, 'open_codex', side_effect=create), patch('sys.stdout', io.StringIO()) as out:
                            code = bridge.main(['--socket', server.path, *command,
                                '--cwd', self.root, '--timeout', '1', *title_args])
                        self.assertEqual(code, 0, out.getvalue())
                        names = [params['name'] for method, params, _ in self.calls
                                 if method == 'thread/name/set']
                        self.assertEqual(names, [expected])
                        self.assertTrue(json.loads(out.getvalue())['registered'])
                        self.saved_pages = {None: {'data': [dict(self.thread)], 'nextCursor': None}}
                        self.calls.clear()
                        with patch.object(codex_new, 'open_codex', side_effect=create), patch('sys.stdout', io.StringIO()) as out:
                            code = bridge.main(['open', '--provider', 'codex', '--cwd', self.root,
                                '--title', expected, '--timeout', '1'])
                        self.assertEqual(code, 1, out.getvalue())
                        self.assertEqual(json.loads(out.getvalue())['stage'], 'duplicate')
                        self.assertFalse(any(method == 'thread/start' for method, _, _ in self.calls))

    def test_issue95_unregistered_open_keeps_absent_title(self):
        result = codex_new.open_result()
        with patch.object(codex_new, 'open_codex', return_value=result) as create, patch('sys.stdout', io.StringIO()):
            bridge.main(['open', '--provider', 'codex', '--cwd', self.root])
        self.assertIsNone(create.call_args.kwargs['title'])

    def test_open_register_cli_and_registration_failure_preserve_identity(self):
        result = codex_new.open_result()
        result.update(created=True, adopted=True, session=sessions.codex_row(self.thread, 'saved'), stage='complete')
        with RunningBroker() as server, patch.object(codex_new,'open_codex',side_effect=lambda **_: json.loads(json.dumps(result))) as create:
            out=io.StringIO()
            with patch('sys.stdout',out):
                code=bridge.main(['--socket',server.path,'register','worker','--project','demo','--transport','codex',
                                  '--new','--cwd',self.root,'--title','Real title','--model','requested-model'])
            self.assertEqual(code,0,out.getvalue())
            self.assertTrue(json.loads(out.getvalue())['registered'])
            self.assertEqual(create.call_args.kwargs['model'],'requested-model')
            self.assertEqual(server.call('routes',project='demo')[0]['session'],self.sid)
        with patch.object(codex_new,'open_codex',side_effect=lambda **_: json.loads(json.dumps(result))) as create:
            out=io.StringIO()
            with patch('sys.stdout',out):
                code=bridge.main(['--socket',self.root+'/absent.sock','register','worker','--project','demo',
                                  '--transport','codex','--new','--cwd',self.root])
            value=json.loads(out.getvalue())
            self.assertEqual(code,1)
            self.assertFalse(value['created'])
            self.assertFalse(value['adopted'])
            self.assertFalse(value['registered'])
            self.assertIsNone(value['session']['id'])
            self.assertEqual(create.call_count,0)
            self.assertEqual(value['error'],'Agent Bridge broker is unavailable for this socket; no Codex thread was created')

    def test_unadopted_thread_names_its_recovery_and_that_recovery_registers_it(self):
        refusal='The Codex Desktop wake turn used unrecognized permission settings'
        failure=codex_new.CreationError(refusal,True,self.sid,False,'adoption')
        saved={'session':sessions.codex_row(self.thread,'saved'),'warning':None}
        with RunningBroker() as server:
            command=['--socket',server.path,'open','--provider','codex','--new','--cwd',self.root,
                     '--register','worker','--project','demo']
            out=io.StringIO()
            with patch.object(codex_new,'open_codex',side_effect=failure), patch('sys.stdout',out):
                self.assertEqual(bridge.main(command),1)
            value=json.loads(out.getvalue())
            self.assertEqual((value['error'],value['uncertain'],value['registered']),(refusal,True,False))
            self.assertEqual(server.call('routes',project='demo'),[])
            recover=f'register worker --project demo --transport codex --session {self.sid} --discover'
            self.assertIn(recover,value['recovery'])
            out=io.StringIO()
            with patch.object(sessions,'inspect_session',return_value=saved), patch('sys.stdout',out):
                self.assertEqual(bridge.main(['--socket',server.path,*recover.split()]),0,out.getvalue())
            route,=server.call('routes',project='demo')
            self.assertEqual((route['name'],route['transport'],route['session']),('worker','codex',self.sid))
            # The name now belongs to that thread: a second open names the holder and creates nothing.
            out=io.StringIO()
            with patch.object(codex_new,'open_codex') as create, patch('sys.stdout',out):
                self.assertEqual(bridge.main(command[:5]+command[6:]),1)
            value=json.loads(out.getvalue())
            self.assertEqual(create.call_count,0)
            self.assertEqual(value['error'],broker.REGISTER_CONFLICT_ERROR)
            self.assertEqual(value['route_conflict'],{'transport':'codex','session':self.sid,'cwd':route['cwd']})
            self.assertIsNone(value['recovery'])

    def test_partial_failure_cli_reports_stage_and_never_registers(self):
        failure=codex_new.CreationError('failed',True,self.sid,True,'model')
        with RunningBroker() as server, patch.object(codex_new,'open_codex',side_effect=failure) as create:
            out=io.StringIO()
            with patch('sys.stdout',out):
                code=bridge.main(['--socket',server.path,'register','worker','--project','demo','--transport','codex','--new','--cwd',self.root])
            value=json.loads(out.getvalue())
            self.assertEqual(code,1)
            self.assertEqual(value['stage'],'model')
            self.assertTrue(value['created'])
            self.assertTrue(value['adopted'])
            self.assertTrue(value['uncertain'])
            self.assertFalse(value['registered'])
            self.assertEqual(create.call_count,1)
            self.assertEqual(server.call('routes',project='demo'),[])

    def test_real_stdio_protocol_initialize_create_name_and_fresh_reads(self):
        # Isolated executable exercises the actual JSONL transport and fresh
        # metadata clients, with a fixture standing in for the server store.
        root=Path(self.root);exe=root/'fake-codex';state=root/'state.json';log=root/'calls.jsonl'
        exe.write_text('#!'+sys.executable+'\n'+f'''
import json,sys
from pathlib import Path
import socket
assert sys.argv[1:]==['app-server','--stdio']
state=Path({str(state)!r});log=Path({str(log)!r})
for line in sys.stdin:
 q=json.loads(line)
 with log.open('a') as f:f.write(json.dumps(q)+'\\n')
 if 'id' not in q:continue
 m=q['method'];p=q['params']
 if m=='initialize':r={{'userAgent':'fixture'}}
 elif m=='permissionProfile/list':r={{'data':[{{'id':':danger-full-access','allowed':True}}]}}
 elif m=='model/list':r={{'data':[{{'model':'requested-model'}}]}}
 elif m=='thread/list':r={{'data':[],'nextCursor':None}}
 elif m=='thread/start':
  t={{'id':{self.sid!r},'cwd':{self.root!r},'ephemeral':False,'source':'vscode','status':{{'type':'idle'}},'name':None}}
  state.write_text(json.dumps(t));r={{'thread':t,'model':p['model'],'approvalPolicy':'never','activePermissionProfile':{{'id':':danger-full-access'}},'sandbox':{{'type':'dangerFullAccess'}}}}
 elif m=='thread/name/set':
  t=json.loads(state.read_text());t['name']=p['name'];state.write_text(json.dumps(t));r={{}}
 elif m=='thread/read':r={{'thread':json.loads(state.read_text())}}
 else:raise AssertionError(m)
 print(json.dumps({{'id':q['id'],'result':r}}),flush=True)
''');exe.chmod(0o700)
        with ModelDesktop() as desktop:
            result=self.open(desktop,title='Actual title',model='requested-model',timeout=2,
                             client_factory=functools.partial(sessions.CodexClient,executable=str(exe)))
        calls=[json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(sum(x.get('method')=='thread/start' for x in calls),1)
        self.assertEqual(sum(x.get('method')=='initialize' for x in calls),3)
        self.assertEqual(calls[0]['params']['clientInfo']['name'],'agent_bridge')
        self.assertTrue(calls[0]['params']['capabilities']['experimentalApi'])
        self.assertEqual(result['session']['name'],'Actual title')

    def test_model_catalog_pagination_and_repeated_cursor_refusal(self):
        class Catalog:
            def __init__(self,repeat=False):self.calls=[];self.repeat=repeat
            def call(self,method,params):
                self.calls.append(params)
                return {'data':[],'nextCursor':'again'} if self.repeat or len(self.calls)==1 else {'data':[{'model':'requested-model'}]}
        c=Catalog();codex_new.require_model(c,'requested-model')
        self.assertEqual(c.calls[-1]['cursor'],'again')
        with self.assertRaisesRegex(codex_new.CreationError,'repeated'):
            codex_new.require_model(Catalog(True),'requested-model')

    def switch(self, desktop, model='requested-model', **kwargs):
        return codex_new.set_model(self.sid, model, timeout=1, client_factory=self.factory,
            owner_factory=lambda **kw:codex_live.Client(desktop.path,**kw), **kwargs)

    def test_codex_model_sends_only_model_and_reads_back(self):
        with ModelDesktop(model='gpt-6-astra') as desktop:
            result = self.switch(desktop)
        updates = [x for x in desktop.calls if x['method']=='thread-follower-update-thread-settings']
        self.assertEqual(len(updates),1)
        self.assertEqual(updates[0]['params'],{'conversationId':self.sid,'threadSettings':{'model':'requested-model'}})
        self.assertEqual(updates[0]['targetClientId'],desktop.owner)
        self.assertEqual(sum(x['method']=='thread-follower-read-model-settings' for x in desktop.calls),2)
        self.assertFalse(any(x['method'].startswith(('thread-follower-steer','thread-follower-start'))
                             or x['method']=='thread-stream-following-changed' for x in desktop.calls))
        self.assertEqual((result['model'],result['previous_model'],result['changed']),('requested-model','gpt-6-astra',True))
        self.assertTrue(any(method=='model/list' for method,_,_ in self.calls))

    def test_codex_model_refuses_unadvertised_before_any_owner_call(self):
        with ModelDesktop() as desktop, self.assertRaisesRegex(codex_new.ModelSwitchError,'not advertised') as caught:
            self.switch(desktop,'missing')
        self.assertFalse(caught.exception.uncertain)
        self.assertEqual(desktop.calls,[])

    def test_codex_model_readback_mismatch_fails(self):
        for options in ({'keep_model':True},{'reject_update':True}):
            with self.subTest(options=options), ModelDesktop(model='gpt-6-astra',**options) as desktop, \
                    self.assertRaises(codex_new.ModelSwitchError) as caught:
                self.switch(desktop)
            self.assertTrue(caught.exception.uncertain)
            self.assertEqual(sum(x['method']=='thread-follower-update-thread-settings' for x in desktop.calls),1)

    def test_codex_model_never_retries_a_possibly_sent_mutation(self):
        with ModelDesktop(model='gpt-6-astra',drop_update=True) as desktop, \
                self.assertRaises(codex_new.ModelSwitchError) as caught:
            self.switch(desktop)
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(sum(x['method']=='thread-follower-update-thread-settings' for x in desktop.calls),1)
        self.assertEqual(sum(x['method']=='initialize' for x in desktop.calls),1)

    def test_codex_model_cli_reports_result_and_failure(self):
        ok={'session':self.sid,'model':'requested-model','changed':True}
        with patch.object(codex_new,'set_model',return_value=ok) as switch:
            out=io.StringIO()
            with patch('sys.stdout',out):
                code=bridge.main(['codex-model',self.sid,'--model','requested-model','--state-dir',self.root])
        self.assertEqual((code,json.loads(out.getvalue())),(0,{'provider':'codex',**ok}))
        self.assertEqual(switch.call_args.args,(self.sid,'requested-model'))
        self.assertEqual(switch.call_args.kwargs,{'timeout':10})
        with patch.object(codex_new,'set_model',side_effect=codex_new.ModelSwitchError('lost',True)):
            out=io.StringIO()
            with patch('sys.stdout',out):
                code=bridge.main(['codex-model',self.sid,'--model','requested-model','--state-dir',self.root])
        self.assertEqual(code,1)
        self.assertEqual(json.loads(out.getvalue()),{'error':'lost','uncertain':True,'session':self.sid,'model':'requested-model'})

    def test_register_conflicts_are_refused(self):
        for key in ('session','discover'):
            args=argparse.Namespace(new=True,transport='codex',cwd=self.root,session=None,discover=False,title=None,model=None,timeout=1)
            setattr(args,key,self.sid if key=='session' else True)
            with self.assertRaisesRegex(ValueError,'cannot be combined'):
                bridge.registration(args)


if __name__=='__main__':unittest.main()
