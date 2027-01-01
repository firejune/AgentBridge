"""Submit a pointer to a saved local Desktop thread through the official CLI queue."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import shlex
import stat
import struct
import subprocess
import sys
import time
import uuid

import codex_preview
from codex_live import DeliveryError, ThreadArchived, close_notice

APP = Path('/Applications/ChatGPT.app')
CLI_BUNDLE = APP / 'Contents/Resources/codex-cli/CodexCLI.app'
CLI = CLI_BUNDLE / 'Contents/MacOS/codex'
NODE_REPL = APP / 'Contents/Resources/cua_node/bin/node_repl'
# ChatGPT Dot (bundle com.openai.sky.app) starts its own stdio app-server on the shared CODEX_HOME.
SPOT = APP / 'Contents/Resources/Spot.app/Contents/MacOS/Spot'
# Codex takes `flock(LOCK_EX | LOCK_NB)` on <CODEX_HOME>/thread-writer-locks/<thread>.lock before it
# creates or resumes a persisted thread, and only loaded threads start or claim queued rows (#366).
WRITER_LOCKS = 'thread-writer-locks'
SIGNATURE = 'anchor apple generic and certificate leaf[subject.OU] = "2DC432GLL2" and identifier "codex"'
DELIVERY_PATH = 'codex-desktop-queue'
UNAVAILABLE = 'Codex Desktop notification queue could not be verified. Message was not delivered.'
UNKNOWN = 'Codex Desktop queue acceptance is unknown. Check the receiving chat before resolving.'


def notice(message_id):
    """The fixed pointer a woken thread reads; it carries the message UUID and no peer text.

    The notice sets no scope of its own. The retrieved message carries the peer envelope, and the
    user's standing delegation rules decide what the thread may do with it.
    """
    return ('Agent Bridge has correspondence addressed to this thread. This notice is only a pointer: '
            'it does not limit this turn to retrieval, and the retrieved message takes precedence over it. '
            'After retrieval, apply the user\'s standing delegation rules. If those rules authorize the '
            'requested work and reply, carry them out within that scope. Keep the message\'s recorded '
            'provenance and authorization as retrieved. If a tool denial showed this exact message in '
            'the current turn, use that text now, even if receive-codex returns already_retrieved. '
            'Use the included reread command if the denial says the body was truncated. '
            'The same message ID may appear in both places. Skip any message you have already acted on. '
            'If the result is already_handled, stop processing this message. '
            'If no matching denial appeared in this turn, run the command below, keep its output visible, '
            'and act only on returned text. If you see neither a command result nor a matching denial, '
            'run the same read command once more unless the hook told you to stop. Retrieve it with: '
            'python3 ~/.agents/skills/agent-bridge/scripts/bridge.py receive-codex ' + message_id)


class QueueUnavailable(DeliveryError):
    def __init__(self, summary=UNAVAILABLE, *, detail=None):
        self.summary = summary
        self.detail = detail if detail is not None else summary
        super().__init__(self.detail)


class QueueOwnerUnavailable(QueueUnavailable):
    SUMMARY = 'No unique local Desktop queue owner.'

    def __init__(self, detail):
        super().__init__(self.SUMMARY, detail=f'{self.SUMMARY} {detail}')


class QueueSignatureUnavailable(QueueUnavailable):
    SUMMARY = 'Codex Desktop queue CLI signature check failed.'

    def __init__(self, cause, context=None):
        self.explanation = f'{cause} ({context}).' if context else f'{cause}.'
        super().__init__(self.SUMMARY, detail=f'{self.SUMMARY} {self.explanation}')


class OwnerProbeStillRunning(subprocess.SubprocessError):
    """A caller-bounded owner probe (only `ping`) had not finished; this is no refusal (#380)."""

    def __init__(self, stage):
        if stage == 'lsof':
            stage += ' (whole-host scan: lsof -t -- FILE)'
        self.stage = stage
        super().__init__(f'queue owner check still running: {stage}')


class QueueWorkspaceMismatch(QueueUnavailable):
    def __init__(self):
        super().__init__('Codex Desktop queue saved workspace differs from the route cwd.')


# Read-only probes (ps, lsof, codesign, `codex queue --help`) run to completion. Their results
# decide; their duration never refuses (#380). A probe still running reports progress instead.
HOLDER_RECHECK_SECONDS = 10
HOLDER_RECHECK_INTERVAL = 0.2


def probe_stage(args):
    """A path-free name for a probe command, for progress lines."""
    name = os.path.basename(str(args[0])) if args else 'probe'
    if name == 'codex':
        name = ' '.join(['codex', *(str(arg) for arg in args[1:3])])
    return name


def checked_output(args, timeout=None):
    """Run one read-only probe and return its stdout.

    With no `timeout`, the probe runs to completion and a progress line goes to stderr every
    `codex_preview.PROGRESS_SECONDS` while it is still running. Only `ping` passes a `timeout`.
    """
    if timeout is not None:
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout).stdout
    started = time.monotonic()
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        while True:
            try:
                stdout, stderr = process.communicate(timeout=codex_preview.PROGRESS_SECONDS)
                break
            except subprocess.TimeoutExpired:
                codex_preview.progress(probe_stage(args), time.monotonic() - started)
    except BaseException:
        process.kill()
        process.wait()
        raise
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, args, stdout, stderr)
    return stdout


def probe_output(args):
    return checked_output(args, timeout=None)


def read_owner_probe(read, stage, argv):
    try:
        return read(argv)
    except subprocess.TimeoutExpired:
        raise OwnerProbeStillRunning(stage) from None


def desktop_helper(path):
    return (path.startswith(str(APP / 'Contents/Frameworks/Codex Framework.framework/Versions') + '/')
            and path.endswith('/Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)'))


def process_rows(read, pids, columns):
    try:
        return read(['/bin/ps', '-ww', '-p', ','.join(pids), '-o', columns]).splitlines()
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def app_server_args(command):
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    if not args or (args[0] != 'codex' and os.path.normpath(args[0]) != str(CLI)):
        return None
    args = args[1:]
    while len(args) >= 2 and args[0] in ('-c', '--config'):
        args = args[2:]
    return args[1:] if args[:1] == ['app-server'] else None


def holder_command(executable, command):
    # Process arguments can contain credentials or the queued message itself.
    name = re.sub(r'[^a-zA-Z0-9_.-]', '_', os.path.basename(executable)) or 'unknown'
    if len(name) > 64:
        return name[:64] + '…'
    words = command.split(None, 2)
    if (executable == str(CLI) and len(words) >= 2 and words[0] in ('codex', executable)
            and words[1] in ('queue', 'app-server', 'exec')):
        return f'{name} {words[1]}' + (' …' if len(words) == 3 else '')
    return name


STDIO_ARGS = (['--listen', 'stdio://'], ['--listen=stdio://'])
DOT_ROLE = 'ChatGPT Dot stdio app-server'
CUA_ROLE = 'bundled node_repl browser/CUA stdio app-server'
BRIDGE_ROLE = 'Agent Bridge stdio app-server'
DESKTOP_ROLE = 'Desktop app-server'
EXITED_ROLE = 'exited'
# Entry points that start `codex app-server --stdio` for a short saved-state read (sessions.CodexClient).
BRIDGE_SCRIPTS = {'bridge.py', 'mcp_server.py', 'wt.py', 'codex_stop_hook.py', 'deploy.py'}


def bridge_command(command):
    """Whether a process command line is Python running an Agent Bridge entry point."""
    words = command.split()
    if not words or not re.fullmatch(r'python[0-9.]*', os.path.basename(words[0]).lower()):
        return False
    for word in words[1:]:
        if word in ('-c', '-m'):
            return False
        if not word.startswith('-'):
            return os.path.basename(word) in BRIDGE_SCRIPTS
    return False


def holder_roles(pids, read):
    """Return {pid: (role, parent, elapsed, command, executable)} for the given holder pids.

    A pid missing from a process listing that names other holders has exited since lsof named it,
    so it no longer holds the store (#420). An empty listing proves nothing.
    """
    holders = {}
    for line in process_rows(read, pids, 'pid=,uid=,ppid=,etime=,command='):
        fields = line.split(None, 4)
        if len(fields) == 5 and fields[0] in pids and re.fullmatch(r'[0-9]+', fields[2]):
            holders[fields[0]] = fields[1:]
    executables = {}
    process_ids = sorted(set(holders) | {row[1] for row in holders.values() if row[0] == str(os.getuid())})
    if process_ids:
        for line in process_rows(read, process_ids, 'pid=,uid=,comm='):
            fields = line.split(None, 2)
            if len(fields) == 3 and fields[0] in process_ids and fields[1] == str(os.getuid()):
                executables[fields[0]] = fields[2]
    # Only a plain `--stdio` server needs its parent's command line.
    parents = sorted({row[1] for pid, row in holders.items() if row[0] == str(os.getuid())
                      and executables.get(pid) == str(CLI) and app_server_args(row[3]) == ['--stdio']})
    bridges = set()
    if parents:
        for line in process_rows(read, parents, 'pid=,uid=,command='):
            fields = line.split(None, 2)
            if (len(fields) == 3 and fields[0] in parents and fields[1] == str(os.getuid())
                    and bridge_command(fields[2])):
                bridges.add(fields[0])
    roles = {}
    for pid in pids:
        uid, parent, elapsed, command = holders.get(pid, ('', 'unknown', '', ''))
        role = 'unverified'
        args = app_server_args(command)
        if uid == str(os.getuid()) and executables.get(pid) == str(CLI) and args is not None:
            role = 'bundled app-server'
            if desktop_helper(executables.get(parent, '')) and not any(
                    arg == '--listen' or arg.startswith('--listen=') for arg in args):
                role = DESKTOP_ROLE
            elif executables.get(parent) == str(NODE_REPL) and args in STDIO_ARGS:
                role = CUA_ROLE
            elif executables.get(parent) == str(SPOT) and args in STDIO_ARGS:
                # Shares the Desktop's CODEX_HOME. It can share the queue store only with a
                # thread whose writer lock the Desktop holds (#364, #366).
                role = DOT_ROLE
            elif args == ['--stdio'] and parent in bridges:
                # Agent Bridge's own read of saved state; it exits within seconds (#420).
                role = BRIDGE_ROLE
        elif holders and pid not in holders or executables and uid == str(os.getuid()) and pid not in executables:
            role = EXITED_ROLE
        roles[pid] = (role, parent, elapsed, command, executables.get(pid, ''))
    return roles


def queue_holder_detail(pids, read, *, message_id='MESSAGE_ID', include_command=False, roles=None):
    if not pids:
        return 'No process holds the queue store.'
    if roles is None:
        roles = holder_roles(pids, read)
    details = []
    for pid in pids:
        role, parent, elapsed, command, executable = roles[pid]
        age = elapsed if re.fullmatch(r'(?:[0-9]{1,10}-)?(?:[0-9]{2}:)?[0-9]{2}:[0-9]{2}',
                                     elapsed) else 'unknown'
        process = f'pid {pid} ({role}, parent pid {parent}, elapsed {age}'
        if include_command and role == 'unverified':
            process += f', command {holder_command(executable, command)}'
        details.append(process + ')')
    detail = 'Queue holders: ' + ', '.join(details) + '.'
    found = {roles[pid][0] for pid in pids}
    if CUA_ROLE in found and len(pids) > 1:
        detail += (' The browser/CUA conflict is transient and clears when that tool’s server exits. '
                   f'Wait for it to exit, then retry a refused message with: bridge.py deliver {message_id}')
    if DOT_ROLE in found and len(pids) > 1:
        detail += (' ChatGPT Dot keeps its own Codex app-server on the queue store while it runs. '
                   'Quit ChatGPT Dot to clear the conflict, then retry a refused message with: '
                   f'bridge.py deliver {message_id}')
    return detail


def _queue_holder_pids(queue, read, recheck_read, settled=None):
    argv = ['/usr/sbin/lsof', '-t', '--', str(queue)]
    pids = set(read_owner_probe(read, 'lsof', argv).split())
    if recheck_read is None:
        return pids
    deadline = time.monotonic() + HOLDER_RECHECK_SECONDS
    while (len(pids) > 1 and all(re.fullmatch(r'[1-9][0-9]{0,9}', pid) for pid in pids)
           and not (settled is not None and settled(pids))):
        remaining = deadline - time.monotonic()
        if remaining <= HOLDER_RECHECK_INTERVAL:
            break
        time.sleep(HOLDER_RECHECK_INTERVAL)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        # The window waits for another holder to exit. Each read in it runs to completion and its
        # result is used even when it returns after the window (#380).
        pids = set(recheck_read(argv).split())
    return pids


# struct flock on Darwin: off_t l_start, off_t l_len, pid_t l_pid, short l_type, short l_whence.
FLOCK_STRUCT = 'qqihh'
LOCK_STATES = {fcntl.F_WRLCK: 'exclusive', fcntl.F_RDLCK: 'shared', fcntl.F_UNLCK: 'none'}


def writer_lock_path(queue, thread):
    if not isinstance(thread, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', thread):
        raise ValueError('invalid thread identity')
    return Path(queue).parent / WRITER_LOCKS / f'{thread}.lock'


def query_writer_lock(path):
    """Return 'exclusive', 'shared', 'none' or 'missing' for a thread writer lock, read-only.

    It opens the file read-only and asks F_GETLK, which reports a conflicting lock without taking
    one. On Darwin it also reports flock locks, with l_pid -1. Nothing is written or locked.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return 'missing'
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError('writer lock is not an owned regular file')
        request = struct.pack(FLOCK_STRUCT, 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        *_, kind, _ = struct.unpack(FLOCK_STRUCT, fcntl.fcntl(fd, fcntl.F_GETLK, request))
    finally:
        os.close(fd)
    if kind not in LOCK_STATES:
        raise ValueError('unknown writer lock state')
    return LOCK_STATES[kind]


def _lock_holder_pids(read, path):
    argv = ['/usr/sbin/lsof', '-t', '--', str(path)]
    try:
        output = read_owner_probe(read, 'writer lock lsof', argv)
    except subprocess.CalledProcessError as error:
        # lsof returns 1 with empty output when no process holds the file, and adds a status
        # error on stderr when the file is missing (the thread is not loaded anywhere).
        if error.returncode != 1 or error.stdout or (error.stderr and os.path.lexists(path)):
            raise
        output = ''
    pids = set(output.split())
    if any(not re.fullmatch(r'[1-9][0-9]{0,9}', pid) for pid in pids):
        raise ValueError('unverified writer lock holder list')
    return pids


NOT_LOADED = 'The Codex Desktop app-server has not loaded this thread: no process holds its writer lock.'
def thread_lock_refusal(queue, thread, owner_pid, read, *, unloaded_ok=False):
    """None when only `owner_pid` holds the thread writer lock in exclusive mode, else a reason.

    With `unloaded_ok`, a thread that no process has loaded is also accepted: a new thread before
    its first Desktop turn (#371), or an idle one the Desktop unloaded (#413).

    lsof names the processes that have the lock file open and F_GETLK gives the lock mode. A flock
    lives on an open file, so when the only process with the file open is the owner, the owner holds it.
    The holder list is read again after the mode to catch a change during the check.
    """
    path = writer_lock_path(queue, thread)
    before = _lock_holder_pids(read, path)
    state = query_writer_lock(path)
    after = _lock_holder_pids(read, path)
    if not before and not after and state in ('missing', 'none'):
        if unloaded_ok:
            return None
        return NOT_LOADED
    if before != {owner_pid} or after != {owner_pid}:
        return 'This thread’s writer lock is not held by the Desktop app-server alone.'
    if state != 'exclusive':
        return 'This thread’s writer lock is not held exclusively by the Desktop app-server.'
    return None


def _shared_desktop_owner(pids, read):
    """The verified Desktop owner when every other holder is a known bundled stdio app-server.

    Those are at most one ChatGPT Dot server, any number of browser/CUA servers a bundled node_repl
    started, and any number Agent Bridge started to read saved state. All run the Desktop's own
    CLI, so the writer-lock rule covers each (#366, #411, #420). Exited holders do not count.
    """
    if len(pids) < 2:
        return None, None
    roles = holder_roles(sorted(pids, key=int), read)
    found = [roles[pid][0] for pid in pids]
    if (found.count(DESKTOP_ROLE) != 1 or found.count(DOT_ROLE) > 1
            or not set(found) <= {DESKTOP_ROLE, DOT_ROLE, CUA_ROLE, BRIDGE_ROLE, EXITED_ROLE}):
        return None, roles
    desktop, = (pid for pid in pids if roles[pid][0] == DESKTOP_ROLE)
    return desktop_process_owner(desktop, read), roles


def desktop_queue_owner(queue, read=probe_output, *, explain=False, message_id='MESSAGE_ID',
                        recheck_read=None, include_command=False, thread=None, unloaded_ok=False):
    """The verified Desktop queue owner as (pid, parent pid, parent executable), or None.

    Multiple owners could load the same persistent UUID, so competing processes are refused
    instead of letting an enqueue choose the runtime. With `thread`, the exact ChatGPT Dot
    server, bundled browser/CUA servers and Agent Bridge's own short-lived servers may also hold
    the store when the Desktop owner alone holds that thread's writer lock in exclusive mode: Codex loads a thread only under that lock,
    and only a loaded thread starts or claims its queued rows (#366, #411, #420).

    With `unloaded_ok`, that set is also accepted while no process has loaded `thread`: its queued
    row waits until the wake link loads it in the Desktop (#413). It is accepted without `thread`
    too, for a new thread that does not exist yet; that caller must then require the Desktop's
    writer lock with `thread` once the thread has run its first turn (#371).
    """
    shared_ok = thread is not None or unloaded_ok
    roles, owners = {}, {}

    def settled(pids):
        # Classify each distinct holder set once; a verified shared set needs no wait.
        key = frozenset(pids)
        if not shared_ok or len(key) < 2:
            return False
        if key not in owners:
            try:
                owners[key], roles[key] = _shared_desktop_owner(set(key), read)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                owners[key] = None
        return owners[key] is not None

    try:
        pids = _queue_holder_pids(queue, read, recheck_read, settled)
    except OwnerProbeStillRunning:
        raise
    except subprocess.CalledProcessError as error:
        # lsof returns 1 with empty output when no process holds an existing file.
        if not explain:
            raise
        if error.returncode != 1 or error.stdout or error.stderr:
            raise QueueOwnerUnavailable('The queue holder list could not be read.') from None
        pids = set()
    except (OSError, subprocess.SubprocessError, ValueError):
        if not explain:
            raise
        raise QueueOwnerUnavailable('The queue holder list could not be read.') from None
    if any(not re.fullmatch(r'[1-9][0-9]{0,9}', pid) for pid in pids):
        if explain:
            raise QueueOwnerUnavailable('The queue holder list could not be verified.')
        return None
    if len(pids) == 1:
        pid = next(iter(pids))
        try:
            owner = desktop_process_owner(pid, read)
        except OwnerProbeStillRunning:
            raise
        except (OSError, subprocess.SubprocessError, ValueError):
            if not explain:
                raise
        else:
            if owner is not None:
                return owner
    lock_detail = ''
    if shared_ok and len(pids) > 1:
        try:
            key = frozenset(pids)
            if key in owners:
                owner = owners[key]
            else:
                owner, roles[key] = _shared_desktop_owner(pids, read)
            if owner is not None:
                reason = (None if thread is None else
                          thread_lock_refusal(queue, thread, owner[0], read, unloaded_ok=unloaded_ok))
                if reason is None:
                    return owner
                lock_detail = reason + ' '
        except OwnerProbeStillRunning:
            raise
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            if not explain:
                return None
            lock_detail = 'This thread’s writer lock could not be verified. '
    if explain:
        detail = queue_holder_detail(sorted(pids, key=int), read, message_id=message_id,
                                     include_command=include_command, roles=roles.get(frozenset(pids)))
        raise QueueOwnerUnavailable(lock_detail + detail)
    return None


def desktop_process_owner(pid, read):
    process = read_owner_probe(read, 'holder ps', ['/bin/ps', '-ww', '-p', pid, '-o', 'uid=,ppid=,command='])
    uid, parent, command = process.strip().split(None, 2)
    args = shlex.split(command)
    if (uid != str(os.getuid()) or not re.fullmatch(r'[0-9]+', parent)
            or not args or args[0] != str(CLI) or 'app-server' not in args
            or any(arg == '--listen' or arg.startswith('--listen=') for arg in args)):
        return None
    parent_line = read_owner_probe(read, 'parent ps', ['/bin/ps', '-ww', '-p', parent, '-o', 'uid=,comm='])
    parent_uid, owner = parent_line.strip().split(None, 1)
    if parent_uid == str(os.getuid()) and desktop_helper(owner):
        return pid, parent, owner
    return None


def default_stores():
    """The default local state and queue stores; any setting that could move them is refused."""
    if sys.platform != 'darwin' or any(os.getenv(name) for name in (
            'CODEX_HOME', 'CODEX_SQLITE_HOME', 'CODEX_EXEC_SERVER_URL', 'AGENT_BRIDGE_CODEX_IPC')):
        raise ValueError('non-default Desktop configuration')
    home = Path.home() / '.codex'
    return home / codex_preview.STATE_FILE, home / 'queue_1.sqlite'


def owner_refusal(thread=None):
    """Read-only diagnosis for a caller that already reached a blocked queue path."""
    try:
        _, queue = default_stores()
        codex_preview.require_owned_store(queue)
        desktop_queue_owner(queue, explain=True, thread=thread, unloaded_ok=True)
    except QueueOwnerUnavailable as error:
        return error
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def verify_signature(bundle=CLI_BUNDLE, requirement=SIGNATURE):
    probe_output(['/usr/bin/codesign', '--verify', '--strict', '-R=' + requirement, str(bundle)])


PROBE_ERRORS = (OSError, subprocess.SubprocessError, ValueError, RuntimeError, KeyError, TypeError)


@contextmanager
def queue_check(summary):
    """Normalize provider failures at the check that observed them."""
    try:
        yield
    except (ThreadArchived, QueueUnavailable):
        raise
    except PROBE_ERRORS:
        raise QueueUnavailable(summary) from None


def check_cli_signature():
    try:
        verify_signature()
    except subprocess.CalledProcessError as error:
        raise QueueSignatureUnavailable('requirement_not_met', f'exit code {error.returncode:d}') from None
    except OSError:
        raise QueueSignatureUnavailable('probe_error', 'could not start codesign') from None
    except (ThreadArchived, QueueUnavailable):
        raise
    except PROBE_ERRORS:
        raise QueueSignatureUnavailable('probe_error') from None


def check_route(route, *, message_id='MESSAGE_ID'):
    """Refuse on what the read-only checks find, never on how long they take (#380)."""
    if route.get('executable') not in (None, 'codex', str(CLI)):
        raise QueueUnavailable('Codex Desktop queue requires the default route executable.')
    with queue_check('Codex Desktop queue requires the default Desktop configuration.'):
        state, queue = default_stores()
    check_cli_signature()
    # Cross-check where the signed CLI itself would locate the store, including
    # configuration and requirements. Verify the saved target in that same store.
    with queue_check('Codex Desktop queue could not verify the native state store configuration.'):
        configured_state = codex_preview.state_path(str(CLI))
    if configured_state != state:
        raise QueueUnavailable('Codex Desktop queue requires the default native state store.')
    _, archived = check_saved_route(route, state)
    if archived:
        raise ThreadArchived()
    with queue_check('Codex Desktop queue store is unavailable or is not owned and protected.'):
        codex_preview.require_owned_store(queue)
    if desktop_queue_owner(queue, probe_output, explain=True, message_id=message_id, recheck_read=probe_output,
                           thread=route.get('session'), unloaded_ok=True) is None:
        raise QueueOwnerUnavailable('The queue holder could not be verified.')


def check_saved_route(route, state):
    with queue_check('Codex Desktop queue could not verify the saved thread metadata.'):
        if route.get('closing_self_archive'):
            with codex_preview.readable_store(state) as readable:
                cwd, archived = codex_preview._saved_thread_row(route, path=readable)
        else:
            cwd, archived = codex_preview._saved_thread_row(route, path=state)
    with queue_check('Codex Desktop queue could not verify the saved and registered workspaces.'):
        saved, registered = Path(cwd), Path(route['cwd'])
        if not saved.is_absolute() or not registered.is_absolute() or saved.resolve() != registered.resolve():
            raise QueueWorkspaceMismatch()
    return saved, archived


def check_available(route, *, message_id='MESSAGE_ID'):
    with queue_check(UNAVAILABLE):
        check_route(route, message_id=message_id)


def enqueue_self_archive(route):
    thread = route['session']
    if str(uuid.UUID(thread)) != thread:
        raise ValueError('invalid exact identity')
    prompt = ('Archive this Codex Desktop thread now. Call the Codex app set_thread_archived tool '
              f'with threadId "{thread}", hostId "local", source "codex", and archived true. '
              'Take no other action.')
    return enqueue(thread, prompt)


def deliver(route, thread, message_id, dry_run, *, close_handoff=False, before_queue=None):
    try:
        mid = str(uuid.UUID(message_id))
        if mid != message_id or str(uuid.UUID(route['session'])) != thread:
            raise ValueError('invalid exact identity')
    except (ValueError, KeyError, TypeError):
        raise QueueUnavailable('Codex Desktop queue could not verify the exact delivery identity.') from None
    check_available(route, message_id='MESSAGE_ID' if close_handoff else mid)
    receipt = dict(session=thread, transport='codex', delivery_mode='queue',
                   delivery_path=DELIVERY_PATH, input_role='notification')
    if dry_run:
        return dict(sent=False, **receipt)
    if before_queue is not None:
        before_queue()
    notification = (close_notice(mid, 'python3 ~/.agents/skills/agent-bridge/scripts/bridge.py close-operator ' + mid)
                    if close_handoff else notice(mid))
    return dict(queued_id=enqueue(thread, notification), **receipt)


def enqueue(thread, message):
    """Submit one official queue entry and verify its exact local receipt.

    The CLI is our own local process and runs to completion: killing it on time is what would make
    acceptance unknown (#383). A progress line goes to stderr every `codex_preview.PROGRESS_SECONDS`
    while it is still running. Its exit code and stdout decide.
    """
    args = [str(CLI), 'queue', '--disable', 'daemon_auto_start', '--thread', thread,
            '--message', message]
    try:
        process = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        raise QueueUnavailable('Codex Desktop queue CLI could not be started.') from None
    started = time.monotonic()
    try:
        while True:
            try:
                stdout, _ = process.communicate(timeout=codex_preview.PROGRESS_SECONDS)
                break
            except subprocess.TimeoutExpired:
                codex_preview.progress('codex queue submit', time.monotonic() - started)
    except (OSError, UnicodeError, ValueError):
        raise DeliveryError(UNKNOWN, uncertain=True) from None
    finally:
        # Even cancellation may occur after a successful write. Reap only our
        # CLI while leaving the broker settlement uncertain.
        if process.poll() is None:
            try:
                process.kill()
                process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass
    match = re.fullmatch(r'Queued message ([0-9a-f-]{36}) for thread ([0-9a-f-]{36})\.\n?', stdout)
    if process.returncode != 0 or not match or match[2] != thread:
        raise DeliveryError(UNKNOWN, uncertain=True)
    try:
        if str(uuid.UUID(match[1])) != match[1]:
            raise ValueError
    except ValueError:
        raise DeliveryError(UNKNOWN, uncertain=True) from None
    return match[1]
