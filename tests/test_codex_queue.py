"""The Desktop queue's checks, run without accessing a live Desktop app or store."""
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skill/agent-bridge/scripts'))
import bridge
import codex_archive
import codex_live
import codex_preview
import codex_queue
import codex_wake_open
import delivery
from codex_live import ThreadArchived
from support import RunningBroker

UID = str(os.getuid())
HELPER = (str(codex_queue.APP) + '/Contents/Frameworks/Codex Framework.framework/Versions/158.0/'
          'Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)')
SERVER = f'{codex_queue.CLI} app-server --analytics-default-enabled'
CUA_SERVER = f'{codex_queue.CLI} app-server --listen stdio://'
OVERRIDES = ('CODEX_HOME', 'CODEX_SQLITE_HOME', 'CODEX_EXEC_SERVER_URL', 'AGENT_BRIDGE_CODEX_IPC')


def processes(pids='4242\n', server=None, parent=None):
    """A fake `read` for lsof and the two ps calls desktop_queue_owner makes."""
    def read(argv):
        if argv[0].endswith('lsof'):
            return pids
        if argv[3] == '4242':
            return server if server is not None else f'  {UID}  77 {SERVER}\n'
        return parent if parent is not None else f'  {UID} {HELPER}\n'
    return read


class QueueOwnerTests(unittest.TestCase):
    def test_one_bundled_app_server_under_the_desktop_helper_is_the_owner(self):
        self.assertEqual(codex_queue.desktop_queue_owner('queue', processes()), ('4242', '77', HELPER))
        # lsof repeats a pid once per open descriptor.
        self.assertEqual(codex_queue.desktop_queue_owner('queue', processes('4242\n4242\n')),
                         ('4242', '77', HELPER))

    def test_anything_else_holding_or_shaping_the_queue_is_refused(self):
        other = str(os.getuid() + 1)
        cases = {
            'two holders': processes('4242\n4243\n'),
            'no holder': processes(''),
            'another user': processes(server=f'{other} 77 {SERVER}\n'),
            'another binary': processes(server=f'{UID} 77 /usr/local/bin/codex app-server\n'),
            'not an app-server': processes(server=f'{UID} 77 {codex_queue.CLI} exec\n'),
            'listening server': processes(server=f'{UID} 77 {SERVER} --listen stdio://\n'),
            'listening server, joined flag': processes(server=f'{UID} 77 {SERVER} --listen=ws://x\n'),
            'parent of another user': processes(parent=f'{other} {HELPER}\n'),
            'parent outside the app': processes(parent=f'{UID} /tmp/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)\n'),
            'parent is not the helper': processes(parent=f'{UID} {codex_queue.APP}/Contents/Frameworks/Codex Framework.framework/Versions/1/Helpers/Other\n'),
        }
        for name, read in cases.items():
            with self.subTest(case=name):
                self.assertIsNone(codex_queue.desktop_queue_owner('queue', read))

    def test_conflict_lists_unique_holders_with_verified_roles_and_elapsed_time(self):
        def read(argv):
            if argv[0].endswith('lsof'):
                return '4244\n4243\n4242\n4243\n'
            if argv[-1].endswith('command='):
                self.assertEqual(argv[3], '4242,4243,4244')
                wrapper_exec = codex_queue.CLI_BUNDLE.parent / 'bin/..' / codex_queue.CLI.relative_to(
                    codex_queue.CLI_BUNDLE.parent)
                return (f'4242 {UID} 77 02:03:04 {codex_queue.CLI} -c key=value app-server\n'
                        f'4243 {UID} 78 01:05 {wrapper_exec} app-server --listen stdio://\n'
                        f'4244 {UID} 79 01:06 {CUA_SERVER} PRIVATE_ARGUMENT\n')
            return (f'77 {UID} {HELPER}\n78 {UID} {codex_queue.NODE_REPL}\n'
                    f'79 {UID} /tmp/node_repl\n4242 {UID} {codex_queue.CLI}\n'
                    f'4243 {UID} {codex_queue.CLI}\n4244 {UID} /tmp/codex\n')
        with self.assertRaises(codex_queue.QueueOwnerUnavailable) as raised:
            codex_queue.desktop_queue_owner('queue', read, explain=True)
        detail = str(raised.exception)
        self.assertIn('pid 4242 (Desktop app-server, parent pid 77, elapsed 02:03:04)', detail)
        self.assertIn('pid 4243 (bundled node_repl browser/CUA stdio app-server, parent pid 78, elapsed 01:05)',
                      detail)
        self.assertIn('pid 4244 (unverified, parent pid 79, elapsed 01:06)', detail)
        self.assertEqual(detail.count('pid 4243'), 1)
        self.assertIn('The browser/CUA conflict is transient and clears when that tool’s server exits.', detail)
        self.assertTrue(detail.endswith('Wait for it to exit, then retry a refused message with: '
                                        'bridge.py deliver MESSAGE_ID'))
        self.assertNotIn('Stop', detail)
        for private in (str(codex_queue.CLI), str(codex_queue.NODE_REPL), 'PRIVATE_ARGUMENT'):
            self.assertNotIn(private, detail)

        message_id = str(uuid.uuid4())
        with self.assertRaises(codex_queue.QueueOwnerUnavailable) as delivery:
            codex_queue.desktop_queue_owner('queue', read, explain=True, message_id=message_id)
        self.assertEqual(str(delivery.exception), detail.replace('MESSAGE_ID', message_id))

    def test_two_non_browser_holders_keep_the_original_refusal(self):
        def read(argv):
            if argv[0].endswith('lsof'):
                return '4243\n4242\n'
            if argv[-1].endswith('command='):
                return (f'4242 {UID} 77 02:04 {SERVER}\n'
                        f'4243 {UID} 78 01:05 {CUA_SERVER}\n')
            return (f'77 {UID} {HELPER}\n78 {UID} /tmp/node_repl\n'
                    f'4242 {UID} {codex_queue.CLI}\n4243 {UID} {codex_queue.CLI}\n')

        with self.assertRaises(codex_queue.QueueOwnerUnavailable) as raised:
            codex_queue.desktop_queue_owner('queue', read, explain=True)
        self.assertEqual(str(raised.exception), 'No unique local Desktop queue owner. Queue holders: '
                         'pid 4242 (Desktop app-server, parent pid 77, elapsed 02:04), '
                         'pid 4243 (bundled app-server, parent pid 78, elapsed 01:05).')

    def chatgpt_dot_read(self, spot, *, args='--listen stdio://', pids='4243\n4242\n'):
        def read(argv):
            if argv[0].endswith('lsof'):
                return pids
            if argv[-1] == 'uid=,ppid=,command=':
                if argv[3] == '4242':
                    return f'  {UID}  77 {SERVER}\n'
                return f'  {UID}  78 {codex_queue.CLI} app-server {args}\n'
            if argv[-1].endswith('command='):
                rows = (f'4242 {UID} 77 02:04 {SERVER}\n'
                        f'4243 {UID} 78 01:05 {codex_queue.CLI} app-server {args}\n')
                return ''.join(row for row in rows.splitlines(True) if row.split()[0] in argv[3].split(','))
            if argv[3] == '77':
                return f'  {UID} {HELPER}\n'
            if argv[3] == '78':
                return f'  {UID} {spot}\n'
            return (f'77 {UID} {HELPER}\n78 {UID} {spot}\n'
                    f'4242 {UID} {codex_queue.CLI}\n4243 {UID} {codex_queue.CLI}\n')
        return read

    def test_chatgpt_dot_app_server_is_named_and_still_refused(self):
        # Rows in queue_1.sqlite carry only a thread ID, and ChatGPT Dot's own app-server shares
        # the Desktop's CODEX_HOME, so it is not exempt from the single-owner check (#364).
        message_id = str(uuid.uuid4())
        with self.assertRaises(codex_queue.QueueOwnerUnavailable) as raised:
            codex_queue.desktop_queue_owner('queue', self.chatgpt_dot_read(codex_queue.SPOT), explain=True,
                                            message_id=message_id)
        self.assertEqual(str(raised.exception), 'No unique local Desktop queue owner. Queue holders: '
                         'pid 4242 (Desktop app-server, parent pid 77, elapsed 02:04), '
                         'pid 4243 (ChatGPT Dot stdio app-server, parent pid 78, elapsed 01:05). '
                         'ChatGPT Dot keeps its own Codex app-server on the queue store while it runs. '
                         'Quit ChatGPT Dot to clear the conflict, then retry a refused message with: '
                         f'bridge.py deliver {message_id}')
        self.assertIsNone(codex_queue.desktop_queue_owner('queue', self.chatgpt_dot_read(codex_queue.SPOT)))
        joined = self.chatgpt_dot_read(codex_queue.SPOT, args='--listen=stdio://')
        with self.assertRaisesRegex(codex_queue.QueueOwnerUnavailable, r'pid 4243 \(ChatGPT Dot stdio'):
            codex_queue.desktop_queue_owner('queue', joined, explain=True)

    def test_chatgpt_dot_look_alikes_are_not_named(self):
        cases = {
            'unknown stdio parent': self.chatgpt_dot_read('/tmp/other-tool'),
            'Spot outside the app': self.chatgpt_dot_read('/tmp/Spot.app/Contents/MacOS/Spot'),
            'Spot in another app': self.chatgpt_dot_read(
                '/Applications/Other.app/Contents/Resources/Spot.app/Contents/MacOS/Spot'),
            'Spot with another listener': self.chatgpt_dot_read(codex_queue.SPOT, args='--listen ws://x'),
            'Spot with extra arguments': self.chatgpt_dot_read(codex_queue.SPOT, args='--listen stdio:// --x'),
        }
        for name, read in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(codex_queue.QueueOwnerUnavailable) as raised:
                    codex_queue.desktop_queue_owner('queue', read, explain=True)
                detail = str(raised.exception)
                self.assertIn('pid 4242 (Desktop app-server', detail)
                self.assertIn('pid 4243 (bundled app-server, parent pid 78', detail)
                self.assertNotIn('ChatGPT Dot', detail)
                self.assertIsNone(codex_queue.desktop_queue_owner('queue', read))

    def test_chatgpt_dot_alone_is_not_a_desktop_owner(self):
        read = self.chatgpt_dot_read(codex_queue.SPOT, pids='4243\n')
        self.assertIsNone(codex_queue.desktop_queue_owner('queue', read))
        with self.assertRaises(codex_queue.QueueOwnerUnavailable) as raised:
            codex_queue.desktop_queue_owner('queue', read, explain=True)
        self.assertEqual(str(raised.exception), 'No unique local Desktop queue owner. Queue holders: '
                         'pid 4243 (ChatGPT Dot stdio app-server, parent pid 78, elapsed 01:05).')

    THREAD = '7f3c2a10-4b5d-4e6f-8a9b-0c1d2e3f4a5b'

    def lock_read(self, base, lock_holders='4242\n', *, lock_after=None):
        """`base` for the queue and ps; `lock_holders` for lsof on the thread's writer lock."""
        lock = str(Path('queue').parent / codex_queue.WRITER_LOCKS / f'{self.THREAD}.lock')
        scans = iter((lock_holders, lock_after if lock_after is not None else lock_holders))

        def read(argv):
            if argv[0].endswith('lsof') and argv[-1] == lock:
                holders = next(scans)
                if holders == '':
                    raise subprocess.CalledProcessError(1, argv, output='', stderr='')
                return holders
            self.assertFalse(argv[-1].endswith('.lock'))
            return base(argv)
        return read

    def owner_with_lock(self, read, state='exclusive', **kwargs):
        with patch.object(codex_queue, 'query_writer_lock', return_value=state) as query:
            return codex_queue.desktop_queue_owner('queue', read, thread=self.THREAD, **kwargs), query

    def test_chatgpt_dot_is_allowed_when_the_desktop_holds_the_thread_writer_lock(self):
        # Codex takes `flock(LOCK_EX | LOCK_NB)` on the thread lock before it loads a thread, and
        # only loaded threads claim queued rows, so ChatGPT Dot cannot take this message (#366).
        read = self.lock_read(self.chatgpt_dot_read(codex_queue.SPOT))
        owner, query = self.owner_with_lock(read)
        self.assertEqual(owner, ('4242', '77', HELPER))
        query.assert_called_once_with(Path('queue').parent / codex_queue.WRITER_LOCKS / f'{self.THREAD}.lock')
        owner, _ = self.owner_with_lock(self.lock_read(self.chatgpt_dot_read(codex_queue.SPOT)), explain=True)
        self.assertEqual(owner, ('4242', '77', HELPER))

    def shared_read(self, *parents, args='--listen stdio://'):
        """The Desktop plus one stdio app-server under each executable in `parents`."""
        servers = {'4242': ('77', HELPER, SERVER)}
        for index, parent in enumerate(parents):
            servers[str(4243 + index)] = (str(78 + index), parent, f'{codex_queue.CLI} app-server {args}')

        def read(argv):
            if argv[0].endswith('lsof'):
                return ''.join(f'{pid}\n' for pid in servers)
            wanted, columns, rows = argv[argv.index('-p') + 1].split(','), argv[-1].split(','), []
            for pid, (parent, executable, command) in servers.items():
                rows += [row for row in (
                    {'pid': pid, 'uid': UID, 'ppid': parent, 'etime': '01:05', 'command': command,
                     'comm': codex_queue.CLI},
                    {'pid': parent, 'uid': UID, 'ppid': '1', 'etime': '01:06', 'command': executable,
                     'comm': executable}) if row['pid'] in wanted]
            return ''.join(' '.join(str(row[name.rstrip('=')]) for name in columns) + '\n' for row in rows)
        return read

    def test_browser_tool_servers_follow_the_writer_lock_rule_with_and_without_chatgpt_dot(self):
        # #411: they run the same CLI as ChatGPT Dot's server, so the same lock rule covers them.
        repl, spot = codex_queue.NODE_REPL, codex_queue.SPOT
        recheck = Mock(side_effect=AssertionError('no recheck'))
        for parents in ((repl,), (spot, repl), (repl, spot, repl)):
            with self.subTest(parents=len(parents)):
                owner, _ = self.owner_with_lock(self.lock_read(self.shared_read(*parents)), explain=True,
                                                recheck_read=recheck)
                self.assertEqual(owner, ('4242', '77', HELPER))
                owner, _ = self.owner_with_lock(self.lock_read(self.shared_read(*parents), ''), 'missing',
                                                unloaded_ok=True)
                self.assertEqual(owner, ('4242', '77', HELPER))
                # Without the target thread there is no lock to prove the owner.
                self.assertIsNone(codex_queue.desktop_queue_owner('queue', self.shared_read(*parents)))
                for holders, state in (('4243\n', 'exclusive'), ('4242\n4243\n', 'exclusive'),
                                       ('4242\n', 'shared'), ('', 'missing')):
                    read = self.lock_read(self.shared_read(*parents), holders)
                    self.assertIsNone(self.owner_with_lock(read, state)[0])
        recheck.assert_not_called()

    BRIDGE = '/opt/python/Python /x/agent-bridge/scripts/bridge.py close codex-worker --retro-file it\'s.txt'

    def bridge_read(self, *commands, args='--stdio'):
        """The Desktop, ChatGPT Dot, and one app-server under each parent command line."""
        base = self.shared_read(codex_queue.SPOT, *commands, args=args)
        dot = self.shared_read(codex_queue.SPOT)

        def read(argv):
            output = base(argv)
            if argv[-1].endswith('command='):  # ChatGPT Dot keeps its own arguments.
                fixed = {row.split()[0]: row for row in dot(argv).splitlines()}
                output = ''.join(fixed.get(row.split()[0], row) + '\n' for row in output.splitlines())
            return output
        return read

    def test_bridge_started_servers_follow_the_writer_lock_rule(self):
        # #420: the bridge's own saved-state reads open the same queue store for a moment.
        recheck = Mock(side_effect=AssertionError('no recheck'))
        mcp = '/usr/bin/python3 -u mcp_server.py'
        for parents in ((self.BRIDGE,), (self.BRIDGE, mcp, self.BRIDGE)):
            with self.subTest(parents=len(parents)):
                base = self.bridge_read(*parents)
                owner, _ = self.owner_with_lock(self.lock_read(base), explain=True, recheck_read=recheck)
                self.assertEqual(owner, ('4242', '77', HELPER))
                owner, _ = self.owner_with_lock(self.lock_read(base, ''), 'missing', unloaded_ok=True)
                self.assertEqual(owner, ('4242', '77', HELPER))
                self.assertIsNone(codex_queue.desktop_queue_owner('queue', base))
                for holders in ('4244\n', '4242\n4244\n'):
                    self.assertIsNone(self.owner_with_lock(self.lock_read(base, holders))[0])

    def test_bridge_look_alike_servers_are_refused(self):
        cases = {
            'another script': self.bridge_read('/usr/bin/python3 /x/other.py bridge.py'),
            'inline code': self.bridge_read('/usr/bin/python3 -c bridge.py'),
            'module': self.bridge_read('/usr/bin/python3 -m bridge.py'),
            'not Python': self.bridge_read('/bin/cat bridge.py'),
            'another listener': self.bridge_read(self.BRIDGE, args='--listen ws://x'),
            'one unknown beside a bridge server': self.bridge_read(self.BRIDGE, '/tmp/other-tool'),
        }
        for name, base in cases.items():
            with self.subTest(case=name):
                owner, query = self.owner_with_lock(self.lock_read(base))
                self.assertIsNone(owner)
                query.assert_not_called()

    def test_a_holder_that_exited_before_the_process_listing_is_left_out(self):
        base = self.bridge_read(self.BRIDGE)

        def gone(columns):
            def read(argv):
                output = base(argv)
                if argv[0].endswith('ps') and argv[-1] in columns:
                    output = ''.join(row + '\n' for row in output.splitlines() if row.split()[0] != '4244')
                return output
            return read
        listing, names = 'pid=,uid=,ppid=,etime=,command=', 'pid=,uid=,comm='
        for columns in ((listing, names), (names,)):
            with self.subTest(columns=columns):
                owner, _ = self.owner_with_lock(self.lock_read(gone(columns)))
                self.assertEqual(owner, ('4242', '77', HELPER))
                self.assertIsNone(self.owner_with_lock(self.lock_read(gone(columns), '4244\n'))[0])

    def test_an_empty_process_listing_does_not_prove_an_exit(self):
        def read(argv):
            return '4242\n4244\n' if argv[0].endswith('lsof') else ''
        owner, query = self.owner_with_lock(read)
        self.assertIsNone(owner)
        query.assert_not_called()
        self.assertEqual({row[0] for row in codex_queue.holder_roles(['4242', '4244'], read).values()},
                         {'unverified'})

    def test_one_unverified_or_repeated_holder_refuses_the_whole_shared_set(self):
        repl, spot = codex_queue.NODE_REPL, codex_queue.SPOT
        cases = {
            'unknown third holder': self.shared_read(spot, repl, '/tmp/other-tool'),
            'node_repl outside the app': self.shared_read(spot, '/tmp/node_repl'),
            'two ChatGPT Dot servers': self.shared_read(spot, spot),
            'another listener': self.shared_read(repl, args='--listen ws://x'),
        }
        for name, base in cases.items():
            with self.subTest(case=name):
                owner, query = self.owner_with_lock(self.lock_read(base))
                self.assertIsNone(owner)
                query.assert_not_called()

    def test_chatgpt_dot_pair_does_not_wait_for_the_holder_recheck(self):
        recheck = Mock(side_effect=AssertionError('no recheck'))
        owner, _ = self.owner_with_lock(self.lock_read(self.chatgpt_dot_read(codex_queue.SPOT)),
                                        explain=True, recheck_read=recheck)
        self.assertEqual(owner, ('4242', '77', HELPER))
        recheck.assert_not_called()

    def test_chatgpt_dot_is_refused_unless_only_the_desktop_holds_the_lock_exclusively(self):
        cases = {
            'lock held by ChatGPT Dot': ('4243\n', None, 'exclusive', 'not held by the Desktop app-server alone'),
            'lock held by nobody': ('', None, 'missing', 'has not loaded this thread'),
            'lock file left behind': ('', None, 'none', 'has not loaded this thread'),
            'lock shared with ChatGPT Dot': ('4242\n4243\n', None, 'exclusive',
                                             'not held by the Desktop app-server alone'),
            'shared lock mode': ('4242\n', None, 'shared', 'not held exclusively'),
            'lock open but not locked': ('4242\n', None, 'none', 'not held exclusively'),
            'holder changed during the check': ('4242\n', '4243\n', 'exclusive',
                                                'not held by the Desktop app-server alone'),
        }
        for name, (holders, after, state, reason) in cases.items():
            def read():
                return self.lock_read(self.chatgpt_dot_read(codex_queue.SPOT), holders, lock_after=after)
            with self.subTest(case=name):
                with self.assertRaises(codex_queue.QueueOwnerUnavailable) as raised:
                    self.owner_with_lock(read(), state, explain=True, message_id='MID')
                detail = str(raised.exception)
                self.assertIn(reason, detail)
                self.assertIn('pid 4243 (ChatGPT Dot stdio app-server', detail)
                self.assertIn('bridge.py deliver MID', detail)
                self.assertNotIn(self.THREAD, detail)
                self.assertIsNone(self.owner_with_lock(read(), state)[0])

    def test_close_preflight_names_the_operator_chat_in_a_refusal(self):
        operator = {'route': {'project': 'ops', 'name': 'archiver', 'transport': 'codex', 'cwd': '/tmp',
                              'session': self.THREAD}}
        target = {'project': 'p', 'name': 'target', 'session': str(uuid.uuid4())}
        args = Mock(socket=str(bridge.broker.DEFAULT_SOCKET), timeout=1)
        conflict = codex_queue.QueueOwnerUnavailable('Queue holders: pid 42, pid 43.')
        with (patch.object(bridge.broker, 'request', return_value={'operator': operator}),
              patch.object(codex_live, 'deliver', side_effect=[None, conflict]) as deliver):
            self.assertEqual(bridge.preflight_native_close_operator(args, target), operator)
            with self.assertRaises(codex_queue.QueueOwnerUnavailable) as raised:
                bridge.preflight_native_close_operator(args, target)
        text = str(raised.exception)
        self.assertIn('close operator chat ops/archiver, not the session being closed. ', text)
        self.assertIn('pid 42, pid 43', text)
        self.assertEqual(text.count(codex_queue.QueueOwnerUnavailable.SUMMARY), 1)
        self.assertTrue(all(call.kwargs['dry_run'] for call in deliver.call_args_list))

    def test_missing_lock_file_reads_as_not_loaded(self):
        # lsof exits 1 with a status error on stderr for a missing file.
        lock = str(Path('queue').parent / codex_queue.WRITER_LOCKS / f'{self.THREAD}.lock')
        base = self.chatgpt_dot_read(codex_queue.SPOT)

        def read(argv):
            if argv[-1] == lock:
                raise subprocess.CalledProcessError(1, argv, output='', stderr='lsof: status error')
            return base(argv)
        with (patch.object(codex_queue, 'query_writer_lock', return_value='missing'),
              self.assertRaisesRegex(codex_queue.QueueOwnerUnavailable, 'has not loaded this thread')):
            codex_queue.desktop_queue_owner('queue', read, thread=self.THREAD, explain=True)
        with (patch.object(codex_queue.os.path, 'lexists', return_value=True),
              patch.object(codex_queue, 'query_writer_lock', return_value='exclusive'),
              self.assertRaisesRegex(codex_queue.QueueOwnerUnavailable, 'writer lock could not be verified')):
            codex_queue.desktop_queue_owner('queue', read, thread=self.THREAD, explain=True)

    def test_lock_check_errors_and_bad_thread_ids_are_refused(self):
        read = self.lock_read(self.chatgpt_dot_read(codex_queue.SPOT))
        with (patch.object(codex_queue, 'query_writer_lock', side_effect=ValueError('private')),
              self.assertRaises(codex_queue.QueueOwnerUnavailable) as raised):
            codex_queue.desktop_queue_owner('queue', read, thread=self.THREAD, explain=True)
        self.assertIn('writer lock could not be verified', str(raised.exception))
        self.assertNotIn('private', str(raised.exception))
        for thread in ('../x', self.THREAD.upper(), ''):
            with self.subTest(thread=thread), patch.object(codex_queue, 'query_writer_lock') as query:
                self.assertIsNone(codex_queue.desktop_queue_owner('queue', self.chatgpt_dot_read(codex_queue.SPOT),
                                                                  thread=thread))
                query.assert_not_called()

    def test_desktop_with_any_other_second_holder_stays_refused_with_a_locked_thread(self):
        cases = {
            'unknown stdio parent': self.chatgpt_dot_read('/tmp/other-tool'),
            'Spot outside the app': self.chatgpt_dot_read('/tmp/Spot.app/Contents/MacOS/Spot'),
            'Spot with another listener': self.chatgpt_dot_read(codex_queue.SPOT, args='--listen ws://x'),
            'Spot with extra arguments': self.chatgpt_dot_read(codex_queue.SPOT, args='--listen stdio:// --x'),
            'Dot plus a third holder': self.shared_read(codex_queue.SPOT, '/tmp/other-tool'),
            'Dot without the Desktop': self.chatgpt_dot_read(codex_queue.SPOT, pids='4243\n'),
        }
        for name, base in cases.items():
            with self.subTest(case=name):
                with patch.object(codex_queue, 'query_writer_lock', return_value='exclusive') as query:
                    self.assertIsNone(codex_queue.desktop_queue_owner('queue', self.lock_read(base), thread=self.THREAD))
                    with self.assertRaises(codex_queue.QueueOwnerUnavailable):
                        codex_queue.desktop_queue_owner('queue', self.lock_read(base), thread=self.THREAD,
                                                        explain=True)
                query.assert_not_called()

    def wake_owner(self, base, **kwargs):
        with (patch.object(codex_preview, 'require_owned_store'),
              patch.object(codex_queue, 'HOLDER_RECHECK_SECONDS', 0),
              patch.object(codex_queue, 'probe_output', lambda argv, timeout=None: base(argv))):
            return codex_wake_open._owner('queue', **kwargs)

    def test_new_thread_wake_preflight_accepts_chatgpt_dot_before_the_thread_exists(self):
        # A new thread has no writer lock until the wake link loads it, after the enqueue (#371).
        base = self.lock_read(self.chatgpt_dot_read(codex_queue.SPOT))
        with patch.object(codex_queue, 'query_writer_lock') as query:
            self.assertEqual(self.wake_owner(base, unloaded_ok=True), ('4242', '77', HELPER))
        query.assert_not_called()
        with self.assertRaisesRegex(codex_wake_open.WakeError, 'ChatGPT Dot stdio app-server'):
            self.wake_owner(base)

    def test_unloaded_new_thread_is_accepted_but_one_another_server_loaded_is_not(self):
        cases = {
            'lock held by nobody': ('', 'missing', True),
            'lock file left behind': ('', 'none', True),
            'Desktop holds it': ('4242\n', 'exclusive', True),
            'ChatGPT Dot holds it': ('4243\n', 'exclusive', False),
            'shared with ChatGPT Dot': ('4242\n4243\n', 'exclusive', False),
            'Desktop holds it shared': ('4242\n', 'shared', False),
        }
        for name, (holders, state, accepted) in cases.items():
            with self.subTest(case=name):
                read = self.lock_read(self.chatgpt_dot_read(codex_queue.SPOT), holders)
                owner, _ = self.owner_with_lock(read, state, unloaded_ok=True)
                self.assertEqual(owner, ('4242', '77', HELPER) if accepted else None)

    def test_after_the_wake_turn_only_the_desktop_writer_lock_proves_the_owner(self):
        for holders, state in (('', 'missing'), ('4243\n', 'exclusive')):
            with self.subTest(holders=holders), patch.object(codex_queue, 'query_writer_lock', return_value=state):
                base = self.lock_read(self.chatgpt_dot_read(codex_queue.SPOT), holders)
                with self.assertRaisesRegex(codex_wake_open.WakeError, 'ChatGPT Dot stdio app-server'):
                    self.wake_owner(base, thread=self.THREAD)
        with patch.object(codex_queue, 'query_writer_lock', return_value='exclusive'):
            base = self.lock_read(self.chatgpt_dot_read(codex_queue.SPOT))
            self.assertEqual(self.wake_owner(base, thread=self.THREAD), ('4242', '77', HELPER))

    @unittest.skipUnless(sys.platform == 'darwin', 'F_GETLK reports flock locks on Darwin')
    def test_writer_lock_query_reads_the_flock_mode_without_taking_a_lock(self):
        holder = ('import fcntl, sys\nf = open(sys.argv[1], "r+")\n'
                  'fcntl.flock(f, getattr(fcntl, sys.argv[2]))\nprint("held", flush=True)\nsys.stdin.read()\n')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'thread.lock'
            self.assertEqual(codex_queue.query_writer_lock(path), 'missing')
            path.write_text('')
            self.assertEqual(codex_queue.query_writer_lock(path), 'none')
            for mode, expected in (('LOCK_EX', 'exclusive'), ('LOCK_SH', 'shared')):
                with self.subTest(mode=mode):
                    process = subprocess.Popen([sys.executable, '-c', holder, str(path), mode],
                                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                    try:
                        self.assertEqual(process.stdout.readline(), 'held\n')
                        self.assertEqual(codex_queue.query_writer_lock(path), expected)
                    finally:
                        process.communicate('')
            # The query took nothing: an exclusive flock is still free afterwards.
            import fcntl
            with path.open('r') as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            link = Path(directory) / 'link.lock'
            link.symlink_to(path)
            with self.assertRaises(OSError):
                codex_queue.query_writer_lock(link)
            os.mkfifo(Path(directory) / 'fifo.lock')
            with self.assertRaises(ValueError):
                codex_queue.query_writer_lock(Path(directory) / 'fifo.lock')

    def test_refusal_retains_pids_when_processes_exit_and_handles_zero_holders(self):
        def disappeared(argv):
            if argv[0].endswith('lsof'):
                return '4242\n4243\n'
            raise subprocess.CalledProcessError(1, argv)
        with self.assertRaisesRegex(codex_queue.QueueOwnerUnavailable,
                                    r'pid 4243 \(unverified, parent pid unknown, elapsed unknown\)'):
            codex_queue.desktop_queue_owner('queue', disappeared, explain=True)
        with self.assertRaisesRegex(codex_queue.QueueOwnerUnavailable, 'No process holds the queue store'):
            codex_queue.desktop_queue_owner('queue', processes(''), explain=True)

    def test_a_rescan_slower_than_the_window_is_not_cut_off_and_its_result_decides(self):
        # #380: the recheck window waits for a holder to exit; one slow read in it is no refusal.
        now = 0

        def slow(holders):
            def read(argv):
                nonlocal now
                self.assertEqual(argv, ['/usr/sbin/lsof', '-t', '--', 'queue'])
                now += 3 * codex_queue.HOLDER_RECHECK_SECONDS
                return holders
            return read

        with (patch.object(codex_queue.time, 'sleep'),
              patch.object(codex_queue.time, 'monotonic', lambda: now)):
            self.assertEqual(codex_queue.desktop_queue_owner('queue', processes('4242\n4243\n'), explain=True,
                                                            recheck_read=slow('4242\n')),
                             ('4242', '77', HELPER))
            # A conflict the slow read still observes refuses on that result.
            with self.assertRaisesRegex(codex_queue.QueueOwnerUnavailable, r'Queue holders: pid 4242 .*pid 4243 '):
                codex_queue.desktop_queue_owner('queue', processes('4242\n4243\n'), explain=True,
                                               recheck_read=slow('4242\n4243\n'))


class QueueNoticeTests(unittest.TestCase):
    def test_the_notice_is_a_pointer_that_defers_to_the_retrieved_message(self):
        message = {'id': str(uuid.uuid4()), 'sender': 'a', 'recipient': 'b', 'project': 'p', 'body': 'PEER BODY',
                   'reply_to': None, 'sender_channel': None, 'channel': None}
        notice = codex_queue.notice(message['id'])
        self.assertTrue(notice.endswith('bridge.py receive-codex ' + message['id']))
        self.assertNotIn(message['body'], notice)
        # The notice must not outrank the message: a woken thread read "notification only", and
        # later a scope sentence in the notice, as a limit to retrieval and left the request undone.
        self.assertIn('only a pointer', notice)
        self.assertIn('the retrieved message takes precedence over it', notice)
        self.assertIn('does not limit this turn to retrieval', notice)
        self.assertNotIn('notification only', notice)
        self.assertNotIn(delivery.PEER_SCOPE, notice)
        # It grants nothing itself: what may be done comes from the user's standing rules.
        self.assertIn("apply the user's standing delegation rules", notice)
        self.assertIn('provenance and authorization as retrieved', notice)
        self.assertNotIn('authorized by', notice)
        self.assertIn('showed this exact message in the current turn, use that text now, '
                      'even if receive-codex returns already_retrieved', notice)
        self.assertIn('Use the included reread command if the denial says the body was truncated.', notice)
        self.assertIn('The same message ID may appear in both places.', notice)
        self.assertIn('Skip any message you have already acted on.', notice)
        self.assertIn('If the result is already_handled, stop processing this message.', notice)
        self.assertIn('run the command below, keep its output visible, and act only on returned text', notice)
        self.assertIn('If you see neither a command result nor a matching denial, '
                      'run the same read command once more unless the hook told you to stop.', notice)
        self.assertEqual(notice.count('bridge.py receive-codex'), 1)
        # The scope sentence still reaches the thread, in the envelope receive-codex returns.
        self.assertIn(delivery.PEER_SCOPE, delivery.envelope(message))


class CloseHandoffQueueTests(unittest.TestCase):
    def setUp(self):
        profile = tempfile.TemporaryDirectory()
        self.addCleanup(profile.cleanup)
        self.profile = Path(profile.name).resolve()
        env = patch.dict(os.environ, {'CODEX_HOME': str(self.profile), 'CODEX_SQLITE_HOME': str(self.profile)})
        env.start()
        self.addCleanup(env.stop)
        self.server = RunningBroker()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        self.operator, self.target = str(uuid.uuid4()), str(uuid.uuid4())
        self.cwd = str(Path(self.server.temp.name).resolve())
        rollout = self.profile / 'sessions' / f'rollout-2026-01-01T00-00-00-{self.target}.jsonl'
        rollout.parent.mkdir()
        rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': self.target}}) + '\n',
                           encoding='utf-8')
        db_path = self.profile / codex_preview.STATE_FILE
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute('CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, updated_at INTEGER, '
                       'archived INTEGER, archived_at INTEGER, rollout_path TEXT)')
            db.execute("INSERT INTO threads VALUES (?, 'fixture', ?, 1, 0, NULL, ?)",
                       (self.target, self.cwd, str(rollout)))
            db.execute('CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)')
        self.server.call('register', project='work', name='worker', cwd=self.cwd,
                         transport='codex', session=self.target)
        self.server.call('register', project='ops', name='operator', cwd=self.cwd,
                         transport='codex', session=self.operator)
        self.server.call('register', project='ops', name='requester', cwd=self.cwd, transport='realtime')
        wake = patch.object(codex_wake_open, 'request_queued_wake')
        self.wake = wake.start()
        self.addCleanup(wake.stop)
        config = Path(self.server.state_dir) / 'close-operator.json'
        config.write_text(json.dumps({'project': 'ops', 'name': 'operator', 'session': self.operator,
                                      'sender': 'requester', 'prefer_native_for_direct': True}), encoding='utf-8')
        config.chmod(0o600)
        endpoint = codex_live.EndpointUnavailable
        for patcher in (
            patch.object(bridge.broker, 'DEFAULT_SOCKET', Path(self.server.path)),
            patch.object(codex_archive, 'executable', return_value='/fixture/codex'),
            patch.object(codex_archive.wt, 'open_files', return_value=[]),
            patch.object(codex_preview, 'state_path', return_value=db_path),
            patch.object(codex_live, 'exact_saved_workspace', return_value=(None, None)),
            patch.object(codex_live.Client, 'connect', side_effect=endpoint(endpoint.DEFAULT, endpoint.MISSING)),
            patch.object(codex_queue, 'check_route'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self, *args):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            result = bridge.main(list(args))
        return result, json.loads(stdout.getvalue())

    def handoff(self, *flags):
        return self.cli('--socket', self.server.path, 'close', 'worker', '--project', 'work',
                        '--archive', '--state-dir', self.server.state_dir, '--no-retro', 'fake queue fixture', *flags)

    def claim_during_enqueue(self, thread, notification):
        self.assertEqual(thread, self.operator)
        command = shlex.split(notification.splitlines()[1])
        self.assertEqual(command[:-1],
                         ['python3', '~/.agents/skills/agent-bridge/scripts/bridge.py', 'close-operator'])
        mid = command[-1]
        message = self.server.call('show', id=mid)
        self.assertEqual(message['state'], 'dispatching')
        self.assertNotIn(self.target, notification)
        self.assertNotIn(self.cwd, notification)
        self.assertNotIn(message['body'], notification)
        self.assertNotIn('receive-codex', notification)
        self.assertIn('confirm the thread is local with no active turn (idle or notLoaded)', notification)
        self.assertIn('Call set_thread_archived once with the exact threadId, hostId local', notification)
        self.assertIn('--finish CLOSE_ID --expect-session UUID', notification)
        with patch.dict(os.environ, {'CODEX_THREAD_ID': self.target}):
            self.assertEqual(self.cli(*command[2:])[0], 1)
        with patch.dict(os.environ, {'CODEX_THREAD_ID': self.operator}):
            self.assertEqual(self.cli('receive-codex', mid), (1, {
                'error': 'The addressed message is a close handoff; claim it with close-operator.'}))
            self.assertEqual(self.cli(*command[2:]), (0, {
                'project': 'work', 'name': 'worker', 'session': self.target, 'cwd': self.cwd,
                'close_id': message['close_request']['close_id'],
            }))
            self.assertEqual(self.cli(*command[2:])[0], 1)

    def test_queue_receipt_preserves_an_early_close_operator_claim(self):
        def enqueue(thread, notification):
            self.claim_during_enqueue(thread, notification)
            return str(uuid.uuid4())

        with patch.object(codex_queue, 'enqueue', side_effect=enqueue) as submit:
            code, receipt = self.handoff()
            self.assertEqual((code, receipt['operator_delivery']), (1, 'in_progress'))
            self.assertIs(receipt['wake_requested'], True)
            self.assertEqual(self.handoff()[1]['operator_message_id'], receipt['operator_message_id'])
        submit.assert_called_once()
        self.wake.assert_called_once()
        self.assertEqual(self.wake.call_args.args[0], self.operator)
        self.assertEqual(self.server.call('show', id=receipt['operator_message_id'])['state'], 'in_progress')

    def test_early_claim_confirms_handoff_when_queue_receipt_is_lost(self):
        def enqueue(thread, notification):
            self.claim_during_enqueue(thread, notification)
            raise codex_live.DeliveryError(codex_queue.UNKNOWN, uncertain=True)

        with patch.object(codex_queue, 'enqueue', side_effect=enqueue) as submit:
            code, receipt = self.handoff()
        submit.assert_called_once()
        self.wake.assert_not_called()
        self.assertEqual((code, receipt['operator_delivery']), (1, 'in_progress'))
        self.assertNotIn('operator_error', receipt)

    def test_ambiguous_queue_without_operator_claim_is_never_replayed(self):
        error = codex_live.DeliveryError(codex_queue.UNKNOWN, uncertain=True)
        with patch.object(codex_queue, 'enqueue', side_effect=error) as submit:
            code, receipt = self.handoff()
            self.assertEqual((code, receipt['operator_delivery']), (1, 'uncertain'))
            self.assertEqual(self.handoff()[1]['operator_message_id'], receipt['operator_message_id'])
        submit.assert_called_once()
        message = self.server.call('show', id=receipt['operator_message_id'])
        with self.assertRaisesRegex(ValueError, 'cannot be delivered manually'):
            delivery.push_codex(self.server.path, message)

    def test_custom_broker_socket_does_not_use_desktop_queue(self):
        with patch.object(bridge.broker, 'DEFAULT_SOCKET', Path(self.cwd) / 'other.sock'), \
                patch.object(codex_queue, 'enqueue') as submit:
            code, receipt = self.handoff()
        self.assertEqual(code, 1)
        self.assertIn('Enrolled Codex close operator is unavailable', receipt['error'])
        route, = self.server.call('routes', project='work')
        self.assertNotIn('closing', route)
        submit.assert_not_called()

    def test_explicit_handoff_does_not_gain_desktop_queue_dispatch(self):
        with patch.object(codex_queue, 'enqueue') as submit:
            code, receipt = self.handoff('--handoff')
        # Without IPC an explicit handoff cannot reach the operator, so it is refused before the
        # route is reserved instead of stranding it (#196).
        self.assertEqual(code, 1)
        self.assertIn('Enrolled Codex close operator is unavailable', receipt['error'])
        route, = self.server.call('routes', project='work')
        self.assertNotIn('closing', route)
        submit.assert_not_called()

    def test_late_process_keeps_guarded_close_and_withholds_target_from_operator(self):
        with patch.object(codex_queue, 'enqueue', return_value=str(uuid.uuid4())):
            _, receipt = self.handoff()
        mid = receipt['operator_message_id']
        holder = (12345, 'shell', str(Path(self.cwd) / 'nested'))
        with patch.dict(os.environ, {'CODEX_THREAD_ID': self.operator}), \
                patch.object(codex_archive, 'outside_codex', return_value=set()), \
                patch.object(codex_archive.wt, 'open_files', return_value=[holder]) as scan:
            self.assertEqual(self.cli('close-operator', mid), (1, {
                'error': 'A running Codex process uses the Codex native close workspace. Closing route kept.'
                         ' The claim was released; the next close --archive for this route sends the handoff again.'}))
        scan.assert_called_once()
        route, = self.server.call('routes', project='work')
        self.assertEqual(route['closing'], receipt['close_id'])
        # Nothing was archived, so the claim is released instead of stranded in_progress (#377).
        shown = self.server.call('show', id=mid)
        self.assertEqual(shown['state'], 'pending')
        self.assertNotIn('codex_queue_accepted', shown)
        with patch.object(codex_queue, 'enqueue', return_value=str(uuid.uuid4())) as enqueue:
            _, again = self.handoff()
        self.assertEqual((again['operator_message_id'], again['operator_delivery']), (mid, 'submitted'))
        enqueue.assert_called_once()
        with patch.dict(os.environ, {'CODEX_THREAD_ID': self.operator}), \
                patch.object(codex_archive.wt, 'open_files', return_value=[]):
            code, target = self.cli('close-operator', mid)
        self.assertEqual((code, target['close_id']), (0, receipt['close_id']))

    def test_guarded_claim_requires_updated_operator_cli(self):
        with patch.object(codex_queue, 'enqueue', return_value=str(uuid.uuid4())):
            _, receipt = self.handoff()
        mid = receipt['operator_message_id']
        for guard in ({}, {'native_guard_version': True}, {'native_guard_version': 2}):
            with self.subTest(guard=guard):
                with self.assertRaisesRegex(ValueError, 'requires an updated close-operator CLI'):
                    self.server.call('close-operator', id=mid, operator_session=self.operator, **guard)
                self.assertEqual(self.server.call('show', id=mid)['state'], 'submitted')
        with patch.dict(os.environ, {'CODEX_THREAD_ID': self.operator}):
            code, target = self.cli('close-operator', mid)
        self.assertEqual((code, target['session']), (0, self.target))
        self.assertEqual(self.server.call('show', id=mid)['state'], 'in_progress')

    def test_process_scan_error_withholds_guarded_target(self):
        with patch.object(codex_queue, 'enqueue', return_value=str(uuid.uuid4())):
            _, receipt = self.handoff()
        with patch.dict(os.environ, {'CODEX_THREAD_ID': self.operator}), \
                patch.object(codex_archive.wt, 'open_files', side_effect=OSError('private diagnostics')):
            self.assertEqual(self.cli('close-operator', receipt['operator_message_id']), (1, {
                'error': 'Codex native close could not verify process working directories. Closing route kept.'
                         ' The claim was released; the next close --archive for this route sends the handoff again.'}))


class DefaultDesktopFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cwd = Path(self.temp.name).resolve()
        self.state = Path.home() / '.codex' / codex_preview.STATE_FILE
        self.queue = Path.home() / '.codex' / 'queue_1.sqlite'
        self.signed, self.owned = [], []
        self.real_checked_output = codex_queue.checked_output
        self.real_state_path = codex_preview.state_path
        self.real_owner = codex_queue.desktop_queue_owner
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in OVERRIDES:
            os.environ.pop(name, None)

        def checked(argv, timeout=2):
            self.assertEqual(argv[:3], ['/usr/bin/codesign', '--verify', '--strict'])
            self.signed.append((argv[3], argv[4]))
            return ''

        for target, name, value in (
                (sys, 'platform', 'darwin'),
                (codex_queue, 'checked_output', checked),
                (codex_preview, 'state_path', lambda executable, timeout=None: self.state),
                (codex_preview, 'require_owned_store', self.owned.append),
                (codex_queue, 'desktop_queue_owner', lambda queue, read=None, **kwargs: ('4242', '77', HELPER))):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class QueueRouteTests(DefaultDesktopFixture):
    def test_a_slow_probe_runs_to_completion_and_reports_progress(self):
        # #380: no per-probe limit. A probe still running prints one stage line per interval.
        stderr = io.StringIO()
        script = 'import time; time.sleep(0.35); print("done")'
        with (patch.object(codex_queue, 'checked_output', self.real_checked_output),
              patch.object(codex_preview, 'PROGRESS_SECONDS', 0.1),
              patch.object(codex_preview.sys, 'stderr', stderr)):
            self.assertEqual(codex_queue.checked_output([sys.executable, '-c', script]), 'done\n')
            with self.assertRaises(subprocess.CalledProcessError) as failed:
                codex_queue.probe_output([sys.executable, '-c', 'import sys; sys.exit(3)'])
        self.assertEqual(failed.exception.returncode, 3)
        lines = stderr.getvalue().splitlines()
        self.assertGreaterEqual(len(lines), 2)
        name = Path(sys.executable).name
        for line in lines:
            self.assertRegex(line, rf'^agent-bridge: {name} still running \(\d+ s\); waiting for its result$')
        self.assertEqual(codex_queue.probe_stage([str(codex_queue.CLI), 'queue', '--help', 'x']),
                         'codex queue --help')

    def test_slow_read_only_checks_still_accept_a_verified_owner(self):
        # Every probe takes longer than any former limit; none is given a limit, and the result decides.
        now = 100
        timeouts = []

        def slow_read(argv, timeout=None):
            nonlocal now
            timeouts.append(timeout)
            now += 300
            if argv[0] == '/usr/bin/codesign':
                return ''
            return processes()(argv)

        with (patch.object(codex_queue.time, 'monotonic', lambda: now),
              patch.object(codex_queue, 'checked_output', slow_read),
              patch.object(codex_queue, 'desktop_queue_owner', self.real_owner)):
            codex_queue.check_available(self.route)
        self.assertEqual(timeouts, [None] * 4)

    def test_signature_refusal_detail_includes_cause_data_without_raw_probe_output(self):
        private = 'private diagnostic'
        cases = (
            (subprocess.CalledProcessError(23, [private], stderr=private), 'requirement_not_met (exit code 23)'),
            (OSError(private), 'probe_error (could not start codesign)'),
        )
        for failure, cause in cases:
            with self.subTest(cause=cause):
                with (patch.object(codex_queue, 'verify_signature', side_effect=failure) as probe,
                      self.assertRaises(codex_queue.QueueSignatureUnavailable) as raised):
                    codex_queue.check_cli_signature()
                probe.assert_called_once_with()
                self.assertEqual(raised.exception.summary, 'Codex Desktop queue CLI signature check failed.')
                self.assertIn(cause, raised.exception.detail)
                self.assertNotIn(private, str(raised.exception))

    def setUp(self):
        super().setUp()
        self.route = {'transport': 'codex', 'session': str(uuid.uuid4()), 'cwd': str(self.cwd)}
        self.saved = (str(self.cwd), 0)
        patcher = patch.object(codex_preview, '_saved_thread_row', lambda route, path=None: self.saved)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_signed_store_with_the_saved_workspace_and_one_owner_passes(self):
        codex_queue.check_route(self.route)
        self.assertEqual(self.signed, [('-R=' + codex_queue.SIGNATURE, str(codex_queue.CLI_BUNDLE))])
        self.assertEqual(self.owned, [self.queue])

    def test_matching_saved_workspace_passes_after_directory_is_removed(self):
        workspace = self.cwd / 'removed'
        workspace.mkdir()
        self.route['cwd'] = str(workspace)
        self.saved = (str(workspace), 0)
        workspace.rmdir()

        with patch.object(codex_queue, 'desktop_queue_owner', wraps=codex_queue.desktop_queue_owner) as owner:
            codex_queue.check_route(self.route)
        self.assertEqual(self.signed, [('-R=' + codex_queue.SIGNATURE, str(codex_queue.CLI_BUNDLE))])
        self.assertEqual(self.owned, [self.queue])
        owner.assert_called_once()
        self.assertFalse(workspace.exists())

    def test_route_check_names_the_target_thread_for_the_writer_lock_check(self):
        with patch.object(codex_queue, 'desktop_queue_owner', return_value=('4242', '77', HELPER)) as owner:
            codex_queue.check_route(self.route)
        self.assertEqual(owner.call_args.kwargs['thread'], self.route['session'])
        # The Desktop unloads idle threads; the wake after queueing loads this one (#413).
        self.assertIs(owner.call_args.kwargs['unloaded_ok'], True)

    def test_an_idle_unloaded_thread_is_queued_beside_chatgpt_dot(self):
        base = QueueOwnerTests.shared_read(None, codex_queue.SPOT, codex_queue.NODE_REPL)
        lock = str(codex_queue.writer_lock_path(self.queue, self.route['session']))

        def probe(holders):
            def read(argv, timeout=None):
                if argv[0] == '/usr/bin/codesign':
                    return ''
                if argv[-1] == lock:
                    if not holders:
                        raise subprocess.CalledProcessError(1, argv, output='', stderr='')
                    return holders
                return base(argv)
            return read

        for holders, state, accepted in (('', 'missing', True), ('4242\n', 'exclusive', True),
                                         ('4243\n', 'exclusive', False)):
            with (self.subTest(holders=holders), patch.object(codex_queue, 'checked_output', probe(holders)),
                  patch.object(codex_queue, 'desktop_queue_owner', self.real_owner),
                  patch.object(codex_queue, 'query_writer_lock', return_value=state),
                  patch.object(codex_queue, 'enqueue', return_value='row') as enqueue):
                if accepted:
                    receipt = codex_queue.deliver(self.route, self.route['session'], str(uuid.uuid4()), False)
                    self.assertEqual(receipt['queued_id'], 'row')
                else:
                    with self.assertRaisesRegex(codex_queue.QueueOwnerUnavailable, 'not held by the Desktop'):
                        codex_queue.deliver(self.route, self.route['session'], str(uuid.uuid4()), False)
                    enqueue.assert_not_called()

    def test_different_missing_saved_workspace_refuses_queue_delivery(self):
        self.route['cwd'] = str(self.cwd / 'removed-route')
        self.saved = (str(self.cwd / 'removed-saved'), 0)
        thread = self.route['session']

        with patch.object(codex_queue, 'enqueue') as enqueue:
            with self.assertRaises(codex_queue.QueueWorkspaceMismatch):
                codex_queue.deliver(self.route, thread, str(uuid.uuid4()), False)
        enqueue.assert_not_called()

    def test_any_store_override_is_refused_before_a_process_runs(self):
        for name in OVERRIDES:
            with self.subTest(override=name), patch.dict(os.environ, {name: 'x'}):
                with self.assertRaisesRegex(codex_queue.QueueUnavailable, 'default Desktop configuration'):
                    codex_queue.check_route(self.route)
        self.assertEqual((self.signed, self.owned), ([], []))

    def test_archived_route_is_still_terminal(self):
        self.saved = (str(self.cwd), 1)
        with self.assertRaises(ThreadArchived):
            codex_queue.check_available(self.route)

    def test_delivery_waits_for_the_extra_holder_to_release_the_queue(self):
        snapshots = iter(('4242\n4243\n', '4242\n4243\n', '4242\n'))
        verified = []
        armed = Mock()
        signature_check = codex_queue.checked_output

        def read(argv, timeout=None):
            if argv[0] == '/usr/bin/codesign':
                return signature_check(argv, timeout)
            enqueue.assert_not_called()
            armed.assert_not_called()
            if argv[0] == '/usr/sbin/lsof':
                return next(snapshots)
            verified.append(argv[3])
            return processes()(argv)

        thread = self.route['session']
        message = str(uuid.uuid4())
        with (patch.object(codex_queue, 'desktop_queue_owner', self.real_owner),
              patch.object(codex_queue, 'checked_output', read),
              patch.object(codex_queue.time, 'sleep') as pause,
              patch.object(codex_queue, 'enqueue', return_value='receipt') as enqueue):
            receipt = codex_queue.deliver(self.route, thread, message, False, before_queue=armed)
        self.assertEqual(receipt['queued_id'], 'receipt')
        # One role read for the two-holder set (not a Desktop + ChatGPT Dot pair), then the owner.
        self.assertEqual(verified, ['4242,4243', '4242', '77'])
        self.assertEqual(pause.call_count, 2)
        armed.assert_called_once_with()
        enqueue.assert_called_once_with(thread, codex_queue.notice(message))

    def cli(self, server, *args):
        with redirect_stdout(io.StringIO()) as stdout, patch('sys.stdin', io.StringIO('private body')):
            code = bridge.main(['--socket', server.path, *args])
        return code, json.loads(stdout.getvalue())

    def test_signature_failure_causes_reach_send_deliver_and_pending_note(self):
        summary = 'Codex Desktop queue CLI signature check failed.'
        endpoint = codex_live.EndpointUnavailable
        private = 'private diagnostic'
        cases = (
            (subprocess.CalledProcessError(1, [private], stderr=private), 'requirement_not_met (exit code 1).'),
            (OSError(private), 'probe_error (could not start codesign).'),
        )
        with (RunningBroker() as server,
              patch.object(bridge.broker, 'DEFAULT_SOCKET', Path(server.path)),
              patch.object(codex_live, 'exact_saved_workspace', return_value=(None, None)),
              patch.object(codex_live.Client, 'connect', side_effect=endpoint(endpoint.DEFAULT, endpoint.REFUSED)),
              patch.object(codex_queue, 'enqueue') as enqueue):
            server.call('register', project='p', name='sender', transport='realtime', cwd=str(self.cwd))
            server.call('register', project='p', name='desktop', **self.route)
            for key, (failure, suffix) in enumerate(cases):
                with (self.subTest(cause=suffix),
                      patch.object(codex_queue, 'checked_output', side_effect=failure) as probe):
                    code, result = self.cli(server, 'send', '--project', 'p', '--from', 'sender',
                                            '--to', 'desktop', '--key', str(key), '--file', '-')
                    mid = result['message']['id']
                    expected = f'{summary} {suffix}'
                    self.assertEqual((code, result['error']), (1, expected))
                    stored = server.call('show', id=mid)
                    self.assertEqual((stored['state'], stored['note']), ('pending', expected))
                    code, result = self.cli(server, 'deliver', mid)
                    self.assertEqual((code, result['error']), (1, expected))
                    self.assertEqual(probe.call_count, 2)
                    self.assertEqual(probe.call_args.args[0][0], '/usr/bin/codesign')
            enqueue.assert_not_called()

    def test_queue_causes_reach_send_deliver_and_the_stored_note(self):
        endpoint = codex_live.EndpointUnavailable
        removed = self.cwd / 'removed'
        removed.mkdir()
        cases = (
            ('executable', patch.dict(os.environ), 'requires the default route executable'),
            ('configuration', patch.dict(os.environ, {'CODEX_SQLITE_HOME': 'fixture'}),
             'requires the default Desktop configuration'),
            ('signature', patch.object(codex_queue, 'checked_output',
                                       side_effect=subprocess.CalledProcessError(1, 'private diagnostic')),
             'CLI signature check failed'),
            ('state-config', patch.object(codex_preview, 'state_path', side_effect=ValueError('private diagnostic')),
             'could not verify the native state store configuration'),
            ('state-store', patch.object(codex_preview, 'state_path', return_value=self.cwd / 'elsewhere.sqlite'),
             'requires the default native state store'),
            ('saved-thread', patch.object(codex_preview, '_saved_thread_row', side_effect=OSError('private diagnostic')),
             'could not verify the saved thread metadata'),
            ('workspace', patch.object(codex_preview, '_saved_thread_row', return_value=(str(removed), 0)),
             'saved workspace differs from the route cwd'),
            ('store-owner', patch.object(codex_preview, 'require_owned_store', side_effect=OSError('private diagnostic')),
             'store is unavailable or is not owned and protected'),
            ('desktop-owner', patch.object(codex_queue, 'desktop_queue_owner', return_value=None),
             'No unique local Desktop queue owner. The queue holder could not be verified.'),
            ('cli-start', patch.object(codex_queue.subprocess, 'Popen', side_effect=OSError('private diagnostic')),
             'CLI could not be started'),
        )
        with (RunningBroker() as server,
              patch.object(bridge.broker, 'DEFAULT_SOCKET', Path(server.path)),
              patch.object(codex_live, 'exact_saved_workspace', return_value=(None, None)),
              patch.object(codex_live.Client, 'connect', side_effect=endpoint(endpoint.DEFAULT, endpoint.REFUSED))):
            server.call('register', project='p', name='sender', transport='realtime', cwd=str(self.cwd))
            for name, check, detail in cases:
                with self.subTest(cause=name), check:
                    route = dict(self.route)
                    if name == 'executable':
                        route['executable'] = '/opt/other/codex'
                    server.call('register', project='p', name=name, **route)
                    code, failure = self.cli(server, 'send', '--project', 'p', '--from', 'sender',
                                             '--to', name, '--key', name, '--file', '-')
                    self.assertEqual(code, 1)
                    self.assertIn(detail, failure['error'])
                    self.assertNotIn('IPC', failure['error'])
                    self.assertNotIn('private diagnostic', failure['error'])
                    mid = failure['message']['id']
                    stored = server.call('show', id=mid)
                    self.assertEqual((stored['state'], stored['note']), ('pending', failure['error']))
                    code, result = self.cli(server, 'deliver', mid)
                    self.assertEqual((code, result['error']), (1, failure['error']))

    def test_slow_queue_probes_still_deliver(self):
        # #380: a slow lsof or ps no longer refuses a send.
        endpoint = codex_live.EndpointUnavailable
        now = 0

        def checked(argv, timeout=None):
            nonlocal now
            self.assertIsNone(timeout)
            now += 120
            return processes()(argv)

        with (RunningBroker() as server,
              patch.object(bridge.broker, 'DEFAULT_SOCKET', Path(server.path)),
              patch.object(codex_live, 'exact_saved_workspace', return_value=(None, None)),
              patch.object(codex_live.Client, 'connect', side_effect=endpoint(endpoint.DEFAULT, endpoint.REFUSED)),
              patch.object(codex_queue, 'desktop_queue_owner', self.real_owner),
              patch.object(codex_queue, 'verify_signature'),
              patch.object(codex_queue, 'checked_output', side_effect=checked),
              patch.object(codex_queue.time, 'monotonic', lambda: now),
              patch.object(codex_wake_open, 'request_queued_wake'),
              patch.object(codex_queue, 'enqueue', return_value=str(uuid.uuid4())) as enqueue):
            server.call('register', project='p', name='sender', transport='realtime', cwd=str(self.cwd))
            server.call('register', project='p', name='desktop', **self.route)
            code, result = self.cli(server, 'send', '--project', 'p', '--from', 'sender',
                                    '--to', 'desktop', '--key', 'slow', '--file', '-')
        self.assertEqual((code, result['state']), (0, 'submitted'), result)
        enqueue.assert_called_once()

    def test_existing_workspace_submits_the_same_notice_bytes(self):
        endpoint = codex_live.EndpointUnavailable
        with (RunningBroker() as server,
              patch.object(bridge.broker, 'DEFAULT_SOCKET', Path(server.path)),
              patch.object(codex_live, 'exact_saved_workspace', return_value=(None, None)),
              patch.object(codex_live.Client, 'connect', side_effect=endpoint(endpoint.DEFAULT, endpoint.REFUSED)),
              patch.object(codex_queue, 'enqueue', return_value=str(uuid.uuid4())) as enqueue,
              patch.object(codex_wake_open, 'request_queued_wake') as wake):
            server.call('register', project='p', name='sender', transport='realtime', cwd=str(self.cwd))
            server.call('register', project='p', name='desktop', **self.route)
            code, result = self.cli(server, 'send', '--project', 'p', '--from', 'sender',
                                    '--to', 'desktop', '--key', 'ok', '--file', '-')
            self.assertEqual((code, result['state'], result['delivery_path']), (0, 'submitted', codex_queue.DELIVERY_PATH))
            self.assertEqual(server.call('show', id=result['id'])['body'].encode(), b'private body')
            enqueue.assert_called_once()
            thread, notice = enqueue.call_args.args
            self.assertEqual(thread, self.route['session'])
            self.assertEqual(notice.encode(), codex_queue.notice(result['id']).encode())
            wake.assert_called_once()


class WakePreflightTests(DefaultDesktopFixture):
    HELP = ('Usage: codex queue [OPTIONS] --thread <THREAD> --message <MESSAGE>\n\n'
            'Options:\n'
            '      --thread <THREAD>    Thread UUID\n'
            '  -m, --message <MESSAGE>  Message text\n'
            '      --disable <FEATURE>  Disable a feature\n')

    def setUp(self):
        super().setUp()
        self.app = self.cwd / 'Fake.app'
        (self.app / 'Contents').mkdir(parents=True)
        self.plist = self.app / 'Contents/Info.plist'
        self.metadata = {'CFBundleShortVersionString': '99.0.1', 'CFBundleVersion': '1',
                         'CFBundleURLTypes': [{'CFBundleURLSchemes': ['other', 'codex']}]}
        self.write_plist(self.metadata)
        self.help_output = self.HELP
        self.help_calls = []
        signature_check = codex_queue.checked_output

        def checked(argv, timeout):
            if argv[0] == '/usr/bin/codesign':
                return signature_check(argv, timeout)
            self.assertEqual(argv, [str(codex_queue.CLI), 'queue', '--help'])
            self.assertEqual(self.signed[-2:], [('-R=' + codex_wake_open.APP_SIGNATURE, str(self.app)),
                                                ('-R=' + codex_queue.SIGNATURE, str(codex_queue.CLI_BUNDLE))])
            self.help_calls.append(timeout)
            return self.help_output

        for name, value in (('APP', self.app), ('checked_output', checked)):
            patcher = patch.object(codex_queue, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_plist(self, metadata):
        self.plist.write_bytes(plistlib.dumps(metadata))

    def test_signed_capable_app_returns_owner_with_informational_version_and_build(self):
        self.assertEqual(codex_wake_open.prepare(),
                         codex_wake_open.Desktop(self.state, self.queue, ('4242', '77', HELPER), '99.0.1', '1'))
        self.assertEqual(len(self.help_calls), 1)
        self.assertEqual(self.owned, [self.state, self.queue])

    def test_unverified_queue_holder_reports_parent_and_bounded_command(self):
        checked = codex_queue.checked_output
        other_executable = 'demo-' + 'x' * 100
        executable = str(codex_queue.CLI)
        tail = 'queue --message PRIVATE_ARGUMENT'

        def conflicting(argv, timeout=10):
            if argv[0] == '/usr/sbin/lsof':
                return '4242\n'
            if argv[-1] == 'uid=,ppid=,command=':
                return f'{UID} 77 {executable} {tail}\n'
            if argv[-1] == 'pid=,uid=,ppid=,etime=,command=':
                return f'4242 {UID} 77 00:01 {executable} {tail}\n'
            if argv[-1] == 'pid=,uid=,comm=':
                return f'4242 {UID} {executable}\n'
            return checked(argv, timeout)

        with (patch.object(codex_queue, 'checked_output', conflicting),
              patch.object(codex_queue, 'desktop_queue_owner', self.real_owner)):
            refusal = self.refusal()
            with self.assertRaises(codex_queue.QueueOwnerUnavailable) as delivery:
                codex_queue.desktop_queue_owner(self.queue, conflicting, explain=True)
            executable, tail = f'/demo/{other_executable}', 'PRIVATE_ARGUMENT'
            long_refusal = self.refusal()
        self.assertIn('pid 4242 (unverified, parent pid 77, elapsed 00:01, command codex queue …)', refusal)
        self.assertIn(f'command {other_executable[:64]}…)', long_refusal)
        self.assertNotIn(other_executable, long_refusal)
        self.assertNotIn('PRIVATE_ARGUMENT', refusal + long_refusal)
        self.assertNotIn(str(codex_queue.CLI), refusal)
        self.assertNotIn('command', str(delivery.exception))

    def test_unusable_bundle_fields_cannot_disclose_paths(self):
        self.write_plist(dict(self.metadata, CFBundleShortVersionString=str(self.app),
                              CFBundleVersion={'value': str(self.cwd)}))
        desktop = codex_wake_open.prepare()
        self.assertEqual((desktop.app_version, desktop.app_build), ('unknown', 'unknown'))

    def test_plist_must_declare_the_exact_scheme_in_a_url_type(self):
        for metadata in ({}, ['codex'], {'CFBundleURLTypes': {'CFBundleURLSchemes': ['codex']}},
                         {'CFBundleURLTypes': [{'CFBundleURLSchemes': 'codex'}]},
                         {'CFBundleURLTypes': [False, {'CFBundleURLName': 'codex'},
                                               {'CFBundleURLSchemes': ['Codex', 'codex-preview']}]}):
            with self.subTest(metadata=metadata):
                self.write_plist(metadata)
                self.signed.clear()
                self.assertIn('does not declare the codex URL scheme', self.refusal())
                self.assertEqual(self.signed, [('-R=' + codex_wake_open.APP_SIGNATURE, str(self.app))])
                self.assertEqual((self.help_calls, self.owned), ([], []))

    def test_malformed_plist_is_refused_without_a_help_probe(self):
        self.plist.write_bytes(b'<?xml version="1.0"?><plist><dict>')
        self.assertEqual(self.refusal(), 'The signed Codex Desktop Info.plist could not be read')
        self.assertEqual((self.help_calls, self.owned), ([], []))

    def test_help_must_advertise_each_exact_queue_option(self):
        usage, options = self.HELP.split('Options:')
        for flag in ('--thread', '--message', '--disable'):
            for substitute in (flag + '-extra', 'Other text mentioning ' + flag, '\n          ' + flag):
                with self.subTest(flag=flag, substitute=substitute):
                    self.help_output = usage + 'Options:' + options.replace(flag, substitute)
                    self.assertEqual(self.refusal(), f'The signed Codex Desktop queue help does not advertise {flag}')
        self.help_output = self.HELP.replace('--thread', '--thread-extra').replace('--disable', '--disable-extra')
        self.assertEqual(self.refusal(), 'The signed Codex Desktop queue help does not advertise --thread, --disable')
        self.assertEqual(len(self.help_calls), 10)
        self.assertEqual(self.owned, [])

    def test_cli_signature_failure_prevents_the_help_probe(self):
        checked = codex_queue.checked_output

        def unsigned(argv, timeout):
            if argv[-1] == str(codex_queue.CLI_BUNDLE):
                raise subprocess.CalledProcessError(1, argv)
            self.assertEqual(argv[-1], str(self.app))
            return checked(argv, timeout)

        with patch.object(codex_queue, 'checked_output', unsigned):
            self.assertEqual(self.refusal(), codex_wake_open.CONTEXT_ERROR)
        self.assertEqual((self.help_calls, self.owned), ([], []))

    def test_nonzero_help_exit_cannot_supply_option_evidence(self):
        checked = codex_queue.checked_output

        def failed_help(argv, timeout):
            if argv[-1] == '--help':
                raise subprocess.CalledProcessError(1, argv, output=self.HELP)
            return checked(argv, timeout)

        with patch.object(codex_queue, 'checked_output', failed_help):
            self.assertEqual(self.refusal(), codex_wake_open.CONTEXT_ERROR)
        self.assertEqual(self.owned, [])

    def test_queued_wake_uses_the_same_capability_gate_and_bounds_only_the_open_request(self):
        thread = str(uuid.uuid4())
        now = 0
        checked = codex_queue.checked_output

        def read(argv, timeout):
            nonlocal now
            now += 100
            return checked(argv, timeout)

        with (patch.object(codex_wake_open.time, 'monotonic', lambda: now),
              patch.object(codex_queue, 'checked_output', read),
              patch.object(codex_wake_open, '_open_wake_url') as opener):
            codex_wake_open.request_queued_wake(thread)
            opener.assert_called_once_with(thread, codex_wake_open.OPEN_WAKE_TIMEOUT)
            self.help_output = self.HELP.replace('--disable', '--disable-extra')
            with self.assertRaisesRegex(codex_wake_open.WakeError, r'queue help does not advertise --disable$'):
                codex_wake_open.request_queued_wake(thread)
            opener.assert_called_once()
        self.assertEqual(self.help_calls, [None, None])
        self.assertEqual(self.owned, [])

    def test_slow_preflight_probes_run_to_completion_and_return_the_owner(self):
        # #380: the signatures, queue help, config read and owner reads have no limit.
        now = 0
        timeouts = []
        checked = codex_queue.checked_output
        helper = str(self.app) + HELPER[HELPER.index('/Contents/Frameworks/'):]
        read_processes = processes(parent=f'  {UID} {helper}\n')

        def slow_read(argv, timeout):
            nonlocal now
            timeouts.append(timeout)
            now += 300
            if argv[0] == '/usr/bin/codesign' or argv[-1] == '--help':
                return checked(argv, timeout)
            return read_processes(argv)

        with (patch.object(codex_wake_open.time, 'monotonic', lambda: now),
              patch.object(codex_queue.time, 'monotonic', lambda: now),
              patch.object(codex_queue, 'checked_output', slow_read),
              patch.object(codex_queue, 'desktop_queue_owner', side_effect=self.real_owner)):
            self.assertEqual(codex_wake_open.prepare().owner, ('4242', '77', helper))
        self.assertEqual(timeouts, [None] * 6)

    def test_overrides_bad_signatures_other_stores_and_missing_owners_share_the_context_refusal(self):
        refusals = []
        for name in OVERRIDES:
            with patch.dict(os.environ, {name: 'x'}):
                refusals.append(self.refusal())
        self.assertEqual((self.signed, self.owned), ([], []))
        with patch.object(codex_queue, 'checked_output', side_effect=subprocess.CalledProcessError(1, 'codesign')):
            refusals.append(self.refusal())
        with patch.object(codex_preview, 'state_path', lambda executable, timeout=None: self.cwd / 'elsewhere.sqlite'):
            refusals.append(self.refusal())
        with patch.object(codex_queue, 'desktop_queue_owner', return_value=None):
            refusals.append(self.refusal())
        self.assertEqual(set(refusals), {codex_wake_open.CONTEXT_ERROR})

    def test_open_preflight_refuses_a_persistent_conflict_with_both_holders(self):
        now = 0
        signature_check = codex_queue.checked_output
        scans = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def read(argv, timeout):
            if argv[0] == '/usr/bin/codesign' or argv[-1] == '--help':
                return signature_check(argv, timeout)
            if argv[0] == '/usr/sbin/lsof':
                scans.append(now)
                return '4242\n4243\n'
            return ''

        with (patch.object(codex_queue, 'checked_output', read),
              patch.object(codex_queue, 'desktop_queue_owner', self.real_owner),
              patch.object(codex_queue.time, 'monotonic', lambda: now),
              patch.object(codex_queue.time, 'sleep', sleep),
              patch.object(codex_queue, 'enqueue') as enqueue):
            error = self.refusal()
        self.assertIn(codex_wake_open.CONTEXT_ERROR, error)
        self.assertIn('Queue holders: pid 4242 ', error)
        self.assertIn('pid 4243 ', error)
        self.assertGreater(scans[-1], scans[0])
        self.assertLessEqual(now, codex_queue.HOLDER_RECHECK_SECONDS)
        enqueue.assert_not_called()

    def test_config_read_has_no_limit_of_its_own(self):
        budgets = []

        def state_path(executable, timeout=None):
            budgets.append(timeout)
            return self.state

        with patch.object(codex_preview, 'state_path', state_path):
            codex_wake_open.prepare()
        self.assertEqual(budgets, [None])

    def refusal(self):
        with self.assertRaises(codex_wake_open.WakeError) as raised:
            codex_wake_open.prepare()
        return str(raised.exception)


if __name__ == '__main__':
    unittest.main()
