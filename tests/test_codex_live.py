import contextlib
import io
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/agent-bridge/scripts'))
import codex_live
import codex_preview
import codex_queue


class FakeDesktop:
    """An isolated versioned IPC owner; never uses a model or real app socket."""
    def __init__(self, behavior='active', fragmented=False):
        self.behavior, self.fragmented = behavior, fragmented
        self.owner = str(uuid.uuid4())
        self.calls = []
        self.stop = threading.Event()
        self.errors = []

    def __enter__(self):
        self.temp = tempfile.TemporaryDirectory(prefix='ab-ipc-', dir='/tmp')
        self.path = str(Path(self.temp.name) / 'ipc.sock')
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen()
        self.server.settimeout(.05)
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.server.close()
        self.thread.join(2)
        self.temp.cleanup()
        if self.errors:
            raise AssertionError(self.errors)

    def exact(self, sock, count):
        raw = bytearray()
        while len(raw) < count:
            chunk = sock.recv(count - len(raw))
            if not chunk:
                return None
            raw.extend(chunk)
        return raw

    def write(self, sock, value):
        raw = json.dumps(value).encode()
        frame = struct.pack('<I', len(raw)) + raw
        if self.fragmented:
            for start in range(0, len(frame), 3):
                sock.sendall(frame[start:start + 3])
        else:
            sock.sendall(frame)

    def handle(self, sock, request):
        self.calls.append(request)
        method = request['method']
        result = dict(type='response', requestId=request['requestId'], resultType='success',
                      method=method, handledByClientId=self.owner)
        if method == 'initialize':
            result['result'] = {'clientId': str(uuid.uuid4())}
        elif method == 'thread-owner-discovery':
            if self.behavior in ('no-owner', 'no-owner-conflicting-owner'):
                result.update(resultType='error', error='no-client-found')
                if self.behavior == 'no-owner':
                    result.pop('handledByClientId')
            elif self.behavior == 'owner-timeout':
                self.stop.wait(.3)
                return False
            elif self.behavior == 'owner-disconnect':
                return False
            else:
                result['result'] = {'supportsUntrustedAppInput': self.behavior != 'no-capability'}
        elif method == 'thread-follower-steer-turn':
            if self.behavior in ('idle', 'idle-disconnect', 'wrong-owner-inactive',
                                 'wrong-method-inactive'):
                thread = request['params']['conversationId']
                result.update(resultType='error', error=f'Cannot steer conversation {thread} because its active turn already ended')
                if self.behavior == 'wrong-owner-inactive':
                    result['handledByClientId'] = 'different-owner'
                elif self.behavior == 'wrong-method-inactive':
                    result['method'] = 'different-method'
                else:
                    # The installed owner catch emits no identity fields; the
                    # client correlates the response by its pinned request ID.
                    result.pop('handledByClientId')
                    result.pop('method')
            elif self.behavior == 'unknown-error':
                result.update(resultType='error', error='owner echoed SECRET_PEER_BODY')
            elif self.behavior == 'different-inactive':
                result.update(resultType='error', error='Cannot steer another conversation because its active turn already ended')
            elif self.behavior == 'disconnect':
                return False
            elif self.behavior == 'timeout':
                self.stop.wait(.3)
                return False
            elif self.behavior == 'malformed':
                sock.sendall(struct.pack('<I', 3) + b'bad')
                return False
            elif self.behavior == 'oversized':
                sock.sendall(struct.pack('<I', codex_live.MAX_FRAME + 1))
                return False
            elif self.behavior == 'wrong-owner':
                result['handledByClientId'] = 'different-owner'
                result['result'] = {'result': {'turnId': 'active-turn'}}
            elif self.behavior == 'no-turn-id':
                result['result'] = {'result': {}}
            else:
                # Discovery from other clients must never make us an owner.
                self.write(sock, {'type': 'client-discovery-request', 'requestId': 'discovery'})
                result['result'] = {'result': {'turnId': 'active-turn'}}
        elif method == 'thread-follower-start-turn':
            if self.behavior == 'idle-disconnect':
                return False
            result['result'] = {'result': {'turn': {'id': 'idle-turn'}}}
        elif request['type'] == 'client-discovery-response':
            return True
        else:
            raise AssertionError(method)
        self.write(sock, result)
        return True

    def run(self):
        try:
            while not self.stop.is_set():
                try:
                    sock, _ = self.server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with sock:
                    sock.settimeout(1)
                    while not self.stop.is_set():
                        header = self.exact(sock, 4)
                        if header is None:
                            break
                        raw = self.exact(sock, struct.unpack('<I', header)[0])
                        if raw is None:
                            break
                        request = json.loads(raw)
                        if request.get('type') == 'client-discovery-response':
                            self.calls.append(request)
                            continue
                        if not self.handle(sock, request):
                            break
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as error:
            self.errors.append(repr(error))


class CodexLiveTests(unittest.TestCase):
    def setUp(self):
        self.route = {'session': str(uuid.uuid4()), 'cwd': '/tmp'}
        self.message_id = str(uuid.uuid4())
        metadata = patch.object(codex_preview, 'saved_thread', side_effect=ValueError('metadata unavailable'))
        metadata.start()
        self.addCleanup(metadata.stop)

    def deliver(self, desktop, **kwargs):
        return codex_live.deliver(self.route, self.message_id, 'PEER_BODY',
                                  path=desktop.path, timeout=.15, **kwargs)

    def test_default_missing_socket_is_a_fixed_prewrite_error(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            with patch.object(Path, 'home', return_value=Path(temp)):
                with self.assertRaises(codex_live.EndpointUnavailable) as raised:
                    codex_live.deliver(self.route, self.message_id, 'PEER_BODY', allow_queue=False)
        self.assertFalse(raised.exception.uncertain)
        self.assertEqual(str(raised.exception),
                         'Codex Desktop IPC (~/.codex/ipc/ipc.sock) is missing. Message was not delivered.')

    def test_only_default_missing_or_refused_socket_uses_queue(self):
        for name, reason, expected in (
            (codex_live.EndpointUnavailable.DEFAULT, codex_live.EndpointUnavailable.MISSING, True),
            (codex_live.EndpointUnavailable.DEFAULT, codex_live.EndpointUnavailable.REFUSED, True),
            (codex_live.EndpointUnavailable.CONFIGURED, codex_live.EndpointUnavailable.MISSING, False),
            (codex_live.EndpointUnavailable.DEFAULT, codex_live.EndpointUnavailable.TIMEOUT, False),
            (codex_live.EndpointUnavailable.DEFAULT, codex_live.EndpointUnavailable.UNSAFE, False),
            (codex_live.EndpointUnavailable.DEFAULT, codex_live.EndpointUnavailable.INITIALIZE, False),
        ):
            with self.subTest(name=name, reason=reason), patch.object(codex_live.Client, 'connect',
                    side_effect=codex_live.EndpointUnavailable(name, reason)), patch.object(
                    codex_queue, 'deliver', return_value={'delivery_mode': 'queue'}) as queue:
                if expected:
                    result = codex_live.deliver(self.route, self.message_id, 'PEER_BODY')
                    self.assertEqual(result['delivery_mode'], 'queue')
                    queue.assert_called_once_with(self.route, self.route['session'], self.message_id, False,
                                                  close_handoff=False)
                else:
                    with self.assertRaises(codex_live.EndpointUnavailable):
                        codex_live.deliver(self.route, self.message_id, 'PEER_BODY')
                    queue.assert_not_called()

    def test_attempted_queue_preserves_its_own_prewrite_refusal(self):
        refusal = codex_queue.QueueUnavailable('Codex Desktop queue CLI signature check failed.')
        for reason in (codex_live.EndpointUnavailable.MISSING, codex_live.EndpointUnavailable.REFUSED):
            error = codex_live.EndpointUnavailable(codex_live.EndpointUnavailable.DEFAULT, reason)
            with self.subTest(reason=reason), patch.object(codex_live.Client, 'connect',
                    side_effect=error), patch.object(codex_queue, 'deliver',
                    side_effect=refusal):
                with self.assertRaises(codex_queue.QueueUnavailable) as raised:
                    codex_live.deliver(self.route, self.message_id, 'PEER_BODY')
                self.assertIs(raised.exception, refusal)
                self.assertFalse(raised.exception.uncertain)

    def test_queue_submits_only_pointer_and_requires_exact_receipt(self):
        thread, item = self.route['session'], str(uuid.uuid4())
        process = Mock(returncode=0)
        process.communicate.return_value = (f'Queued message {item} for thread {thread}.\n', None)
        with patch.object(codex_queue, 'check_route'), patch.object(
                codex_queue.subprocess, 'Popen', return_value=process) as launch:
            receipt = codex_queue.deliver(self.route, thread, self.message_id, False)
            self.assertEqual(receipt['queued_id'], item)
            self.assertEqual(receipt['delivery_path'], 'codex-desktop-queue')
            self.assertEqual(launch.call_args.args[0], [
                str(codex_queue.CLI), 'queue', '--disable', 'daemon_auto_start', '--thread', thread,
                '--message', codex_queue.notice(self.message_id)])
            process.communicate.return_value = ('PROVIDER PRIVATE ERROR', None)
            with self.assertRaises(codex_live.DeliveryError) as raised:
                codex_queue.deliver(self.route, thread, self.message_id, False)
            self.assertTrue(raised.exception.uncertain)
            self.assertEqual(str(raised.exception), codex_queue.UNKNOWN)

    def test_slow_queue_cli_runs_to_completion_and_reports_progress(self):
        # The CLI is our own process: waiting for it, not killing it on time, decides acceptance (#383).
        thread, item = self.route['session'], str(uuid.uuid4())
        with tempfile.TemporaryDirectory() as temp:
            cli = Path(temp) / 'fake-queue'
            cli.write_text('#!/bin/sh\nsleep 0.4\n'
                           f'printf "Queued message {item} for thread %s.\\n" "$5"\n')
            cli.chmod(0o700)
            stderr = io.StringIO()
            with patch.object(codex_queue, 'check_route'), patch.object(codex_queue, 'CLI', cli), \
                    patch.object(codex_preview, 'PROGRESS_SECONDS', .05), \
                    contextlib.redirect_stderr(stderr):
                receipt = codex_queue.deliver(self.route, thread, self.message_id, False)
        self.assertEqual(receipt['queued_id'], item)
        lines = stderr.getvalue().splitlines()
        self.assertGreaterEqual(len(lines), 2)
        self.assertTrue(all(line.startswith('agent-bridge: codex queue submit still running (') for line in lines))
        self.assertNotIn(thread, stderr.getvalue())

    def test_queue_cli_never_cut_on_time_and_checks_receipt_after_exit(self):
        process = Mock(returncode=0)
        process.poll.return_value = 0
        thread = self.route['session']
        process.communicate.side_effect = [subprocess.TimeoutExpired('PRIVATE', 1)] * 3 + [('PRIVATE OUTPUT', None)]
        with patch.object(codex_queue, 'check_route'), patch.object(
                codex_queue.subprocess, 'Popen', return_value=process), \
                patch.object(codex_preview, 'progress') as progress:
            with self.assertRaises(codex_live.DeliveryError) as raised:
                codex_queue.deliver(self.route, thread, self.message_id, False)
        self.assertTrue(raised.exception.uncertain)
        self.assertEqual(str(raised.exception), codex_queue.UNKNOWN)
        self.assertEqual(progress.call_count, 3)
        self.assertEqual(process.communicate.call_count, 4)
        process.kill.assert_not_called()

    def test_cancelled_queue_cli_is_reaped_and_left_uncertain(self):
        process = Mock()
        process.poll.return_value = None
        process.communicate.side_effect = KeyboardInterrupt
        with patch.object(codex_queue, 'check_route'), patch.object(
                codex_queue.subprocess, 'Popen', return_value=process):
            with self.assertRaises(KeyboardInterrupt):
                codex_queue.deliver(self.route, self.route['session'], self.message_id, False)
        process.kill.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=1)

    def test_queue_route_preflight_is_required_before_launch(self):
        with patch.object(codex_queue, 'check_route', side_effect=ValueError('PRIVATE PATH')), patch.object(
                codex_queue.subprocess, 'Popen') as launch:
            with self.assertRaises(codex_live.DeliveryError) as raised:
                codex_queue.deliver(self.route, self.route['session'], self.message_id, False)
            self.assertFalse(raised.exception.uncertain)
            self.assertEqual(str(raised.exception), codex_queue.UNAVAILABLE)
            launch.assert_not_called()

    def test_connect_timeout_is_a_fixed_prewrite_error(self):
        client_socket = Mock()
        client_socket.connect.side_effect = TimeoutError('PRIVATE')
        with patch.object(codex_live, 'validate_endpoint'), \
                patch.object(codex_live.socket, 'socket', return_value=client_socket):
            with self.assertRaises(codex_live.EndpointUnavailable) as raised:
                codex_live.deliver(self.route, self.message_id, 'PEER_BODY', path='/tmp/PRIVATE.sock')
        self.assertFalse(raised.exception.uncertain)
        self.assertEqual(str(raised.exception),
                         'Codex Desktop IPC (configured IPC endpoint) timed out during connection. Message was not delivered.')
        client_socket.sendall.assert_not_called()
        client_socket.close.assert_called_once()

    def test_active_owner_receives_standalone_output_with_split_frames(self):
        with FakeDesktop(fragmented=True) as desktop:
            result = self.deliver(desktop)
            self.assertEqual(result['turn_id'], 'active-turn')
            self.assertEqual(result['delivery_mode'], 'active')
            requests = [c for c in desktop.calls if c.get('method')]
            self.assertEqual([c['method'] for c in requests], ['initialize', 'thread-owner-discovery', 'thread-follower-steer-turn'])
            mutation = requests[-1]
            self.assertEqual(mutation['version'], 1)
            self.assertEqual(mutation['targetClientId'], desktop.owner)
            self.assertNotIn('hostId', mutation)
            params = mutation['params']
            self.assertEqual(params['conversationId'], self.route['session'])
            self.assertEqual(params['input'], [])
            self.assertEqual(params['toolOutput'], {'name': 'agent_bridge', 'namespace': None, 'output': 'PEER_BODY'})
            self.assertNotIn('call_id', json.dumps(params))
            self.assertNotIn('callId', json.dumps(params))

    def test_exact_inactive_result_starts_same_owner_with_inherited_settings(self):
        with FakeDesktop('idle') as desktop:
            result = self.deliver(desktop)
            self.assertEqual(result['turn_id'], 'idle-turn')
            start = desktop.calls[-1]
            self.assertEqual(start['version'], 2)
            self.assertEqual(start['targetClientId'], desktop.owner)
            request = start['params']['turnStart']['request']
            self.assertEqual(request['threadId'], self.route['session'])
            self.assertEqual(request['clientUserMessageId'], self.message_id)
            self.assertEqual(request['input'], [])
            self.assertEqual(set(request), {'threadId', 'clientUserMessageId', 'input', 'toolOutput'})
            self.assertTrue(start['params']['turnStart']['context']['inheritThreadSettings'])

    def test_preflight_failure_never_mutates(self):
        for behavior in ('no-owner', 'no-capability'):
            with self.subTest(behavior=behavior), FakeDesktop(behavior) as desktop:
                with self.assertRaises(codex_live.DeliveryError) as raised:
                    self.deliver(desktop)
                self.assertFalse(raised.exception.uncertain)
                self.assertEqual(len(desktop.calls), 2)

    def test_owner_lookup_timeout_and_disconnect_are_prewrite_and_never_retried(self):
        expected = {'owner-timeout': codex_live.OwnerUnavailable.TIMEOUT,
                    'owner-disconnect': codex_live.OwnerUnavailable.UNAVAILABLE}
        for behavior, message in expected.items():
            with self.subTest(behavior=behavior), FakeDesktop(behavior) as desktop:
                with self.assertRaises(codex_live.OwnerUnavailable) as raised:
                    self.deliver(desktop)
                self.assertEqual(str(raised.exception), message)
                self.assertFalse(raised.exception.uncertain)
                self.assertEqual([call['method'] for call in desktop.calls],
                                 ['initialize', 'thread-owner-discovery'])
                self.assertEqual(desktop.calls[-1]['params']['conversationId'], self.route['session'])

    def test_exact_missing_saved_workspace_adds_context_to_owner_lookup_failure(self):
        expected = {'no-owner': codex_live.OwnerUnavailable.NO_OWNER,
                    'no-capability': codex_live.OwnerUnavailable.NO_OWNER,
                    'owner-timeout': codex_live.OwnerUnavailable.TIMEOUT,
                    'no-owner-conflicting-owner': codex_live.OwnerUnavailable.UNAVAILABLE}
        with tempfile.TemporaryDirectory() as temp:
            self.route['cwd'] = str(Path(temp) / 'missing')
            with patch.object(codex_preview, 'saved_thread', return_value=(self.route['cwd'], False)):
                for behavior, message in expected.items():
                    with self.subTest(behavior=behavior), FakeDesktop(behavior) as desktop:
                        with self.assertRaises(codex_live.OwnerUnavailable) as raised:
                            self.deliver(desktop)
                        self.assertEqual(str(raised.exception),
                                         message + codex_live.OwnerUnavailable.WORKSPACE_MISSING)
                        self.assertFalse(raised.exception.uncertain)
                        self.assertEqual(len(desktop.calls), 2)
                with FakeDesktop() as desktop:
                    self.assertEqual(self.deliver(desktop)['turn_id'], 'active-turn')

    def test_missing_workspace_for_different_saved_route_does_not_fail_definitively(self):
        with tempfile.TemporaryDirectory() as temp:
            self.route['cwd'] = str(Path(temp) / 'missing')
            with patch.object(codex_preview, 'saved_thread', return_value=(str(Path(temp) / 'other'), False)):
                with FakeDesktop('no-owner') as desktop:
                    with self.assertRaises(codex_live.OwnerUnavailable):
                        self.deliver(desktop)
                    self.assertEqual(len(desktop.calls), 2)

    def test_unknown_postwrite_results_are_uncertain_without_fallback(self):
        for behavior in ('unknown-error', 'different-inactive', 'disconnect', 'timeout',
                         'malformed', 'oversized', 'wrong-owner', 'no-turn-id',
                         'wrong-owner-inactive', 'wrong-method-inactive'):
            with self.subTest(behavior=behavior), FakeDesktop(behavior) as desktop:
                with self.assertRaises(codex_live.DeliveryError) as raised:
                    self.deliver(desktop)
                self.assertTrue(raised.exception.uncertain)
                self.assertNotIn('SECRET_PEER_BODY', str(raised.exception))
                self.assertEqual(len(desktop.calls), 3)

    def test_idle_disconnect_does_not_retry(self):
        with FakeDesktop('idle-disconnect') as desktop:
            with self.assertRaises(codex_live.DeliveryError) as raised:
                self.deliver(desktop)
            self.assertTrue(raised.exception.uncertain)
            self.assertEqual(len(desktop.calls), 4)

    def test_dry_run_only_discovers_owner(self):
        with FakeDesktop() as desktop:
            result = self.deliver(desktop, dry_run=True)
            self.assertFalse(result['sent'])
            self.assertEqual(len(desktop.calls), 2)

    def test_missing_and_unowned_socket_fail_before_submission(self):
        with tempfile.TemporaryDirectory(prefix='ab-noipc-', dir='/tmp') as temp:
            with self.assertRaises(codex_live.DeliveryError) as raised:
                codex_live.deliver(self.route, self.message_id, 'PEER', path=Path(temp) / 'absent')
            self.assertFalse(raised.exception.uncertain)
        with FakeDesktop() as desktop:
            with patch.object(codex_live.os, 'getuid', return_value=os.getuid() + 1):
                with self.assertRaises(codex_live.EndpointUnavailable) as raised:
                    self.deliver(desktop)
            self.assertFalse(raised.exception.uncertain)
            self.assertEqual(str(raised.exception), 'Codex Desktop IPC (configured IPC endpoint) '
                             'is inaccessible or is not an owned private socket. Message was not delivered.')
            self.assertEqual(desktop.calls, [])

    def test_cancel_after_write_leaves_no_replay_path(self):
        with FakeDesktop() as desktop:
            original = codex_live.Client.call
            def cancelled(client, method, *args, **kwargs):
                if method == 'thread-follower-steer-turn':
                    client.mutation_sent = True
                    raise KeyboardInterrupt
                return original(client, method, *args, **kwargs)
            with patch.object(codex_live.Client, 'call', cancelled):
                with self.assertRaises(KeyboardInterrupt):
                    self.deliver(desktop)


class SnapshotDesktop(FakeDesktop):
    def __init__(self, behavior='snapshot', fragmented=False):
        super().__init__('active', fragmented)
        self.snapshot_behavior = behavior
        self.unsubscribed = threading.Event()

    def handle(self, sock, request):
        if request.get('method') != 'thread-stream-following-changed':
            return super().handle(sock, request)
        self.calls.append(request)
        if not request['params']['following']:
            self.unsubscribed.set()
            return True
        sid = request['params']['conversationId']
        response = {'type':'broadcast','method':'thread-stream-state-changed','version':11,
                    'sourceClientId':self.owner,'targetClientIds':[request['sourceClientId']],
                    'params':{'hostId':'local','conversationId':sid,'change':{'type':'snapshot',
                        'revision':1,'conversationState':{'id':sid,'latestThreadSettings':{'approvalPolicy':'never'}}}}}
        mode = self.snapshot_behavior
        if mode == 'recorded-v13':
            response = json.loads((Path(__file__).parent / 'fixtures/codex_snapshot_v13.json').read_text())
            response.update(sourceClientId=self.owner, targetClientIds=[request['sourceClientId']])
            response['params']['conversationId'] = sid
            response['params']['change']['conversationState']['id'] = sid
        elif mode == 'wrong-owner':response['sourceClientId']='different-owner'
        elif mode == 'wrong-version':response['version']=12
        elif mode == 'wrong-destination':response['targetClientIds']=['other-client']
        elif mode == 'wrong-host':response['params']['hostId']='other-host'
        elif mode == 'wrong-state-id':response['params']['change']['conversationState']['id']=str(uuid.uuid4())
        elif mode == 'oversized':
            sock.sendall(struct.pack('<I',codex_live.MAX_FRAME+1));return True
        elif mode == 'malformed':
            sock.sendall(struct.pack('<I',3)+b'bad');return True
        elif mode == 'unrelated-only':
            response['params']['conversationId']=str(uuid.uuid4())
        elif mode == 'patches-only':response['params']['change']={'type':'patches','patches':[]}
        elif mode == 'unrelated-then-snapshot':
            unrelated=json.loads(json.dumps(response));unrelated['params']['conversationId']=str(uuid.uuid4())
            self.write(sock,unrelated)
        self.write(sock,response)
        return True


class CodexSnapshotTests(unittest.TestCase):
    def test_issue137_recorded_v13_snapshot_permission_shape(self):
        # Captured 2026-11-15 from Desktop; identities, roots and unrelated state removed.
        sid = str(uuid.uuid4())
        with SnapshotDesktop('recorded-v13', fragmented=True) as desktop:
            with codex_live.Client(desktop.path, timeout=1) as client:
                state = client.snapshot(sid, client.owner(sid))
                settings = state['latestThreadSettings']
                self.assertEqual(settings['approvalPolicy'], 'on-request')
                self.assertEqual(settings['sandboxPolicy']['type'], 'workspaceWrite')
                self.assertEqual(settings['activePermissionProfile']['id'], ':workspace')
                self.assertFalse(client.mutation_sent)
                self.assertTrue(desktop.unsubscribed.wait(.2))

    def test_exact_snapshot_and_unsubscribe_use_assigned_client_identity(self):
        sid=str(uuid.uuid4())
        with SnapshotDesktop('unrelated-then-snapshot',fragmented=True) as desktop:
            with codex_live.Client(desktop.path,timeout=.2) as client:
                owner=client.owner(sid)
                state=client.snapshot(sid,owner)
                self.assertEqual(state['id'],sid)
                self.assertFalse(client.mutation_sent)
                self.assertTrue(desktop.unsubscribed.wait(.2))
                frames=[q for q in desktop.calls if q.get('method')=='thread-stream-following-changed']
                self.assertEqual([q['params']['following'] for q in frames],[True,False])
                self.assertTrue(all(q['sourceClientId']==client.client_id and q['targetClientIds']==[owner]
                                    and q['params']['conversationId']==sid for q in frames))

    def test_wrong_identity_version_or_invalid_frames_are_refused_and_unsubscribed(self):
        sid=str(uuid.uuid4())
        for behavior in ('wrong-owner','wrong-version','wrong-destination','wrong-host','wrong-state-id',
                         'oversized','malformed','unrelated-only','patches-only'):
            with self.subTest(behavior=behavior), SnapshotDesktop(behavior) as desktop:
                with codex_live.Client(desktop.path,timeout=.04) as client:
                    owner=client.owner(sid)
                    with self.assertRaises(codex_live.DeliveryError):client.snapshot(sid,owner)
                    self.assertTrue(desktop.unsubscribed.wait(.2))
                    self.assertFalse(client.mutation_sent)

    def test_cleanup_error_does_not_replace_primary_snapshot_failure(self):
        sid=str(uuid.uuid4())
        with SnapshotDesktop() as desktop, codex_live.Client(desktop.path,timeout=.2) as client:
            owner=client.owner(sid)
            original=client.write
            def write(value,mutation=False):
                if value.get('method')=='thread-stream-following-changed' and not value['params']['following']:
                    raise OSError('secondary cleanup error')
                return original(value,mutation)
            with patch.object(client,'write',side_effect=write), \
                    patch.object(client,'exact',side_effect=codex_live.DeliveryError('primary snapshot failure')):
                with self.assertRaisesRegex(codex_live.DeliveryError,'primary snapshot failure'):
                    client.snapshot(sid,owner)


if __name__ == '__main__':
    unittest.main()
