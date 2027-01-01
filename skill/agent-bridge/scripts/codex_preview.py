"""Read-only access to Codex's native state_5 store.

Agent Bridge never writes Codex state (#212): every connection here opens the
store read-only, and archive status is verified as Codex itself records it.
"""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
from subprocess import TimeoutExpired
import tempfile
import time
import uuid

import codex_rollout
import sessions

# Read-only probes run to completion (#380). While one is still running, a progress line goes to
# stderr every PROGRESS_SECONDS; its duration never refuses.
PROGRESS_SECONDS = 15
LOCK_TIMEOUT = .1
STATE_FILE = 'state_5.sqlite'


def progress(stage, elapsed):
    """Report a read-only probe that is still running. Never raises."""
    try:
        print(f'agent-bridge: {stage} still running ({elapsed:.0f} s); waiting for its result',
              file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


class SavedConfigTimeout(ValueError):
    def __init__(self, elapsed, budget):
        super().__init__(f'saved-config app-server read timed out (budget {budget:.2f} s, elapsed {elapsed:.2f} s)')


def state_path(executable=None, timeout=None):
    """Use the same installed CLI/config/environment as saved session discovery.

    With no `timeout` (the default), the read runs to completion and reports progress (#380).
    A caller with its own whole-command budget may still pass one.
    """
    started = time.monotonic()
    if timeout is None:
        with sessions.CodexClient(executable=executable or 'codex', mode='saved', timeout=None,
                                  experimental=True, wait_interval=PROGRESS_SECONDS,
                                  on_wait=lambda: progress('saved-config read', time.monotonic() - started)) as client:
            config = client.call('config/read', {'includeLayers': False}).get('config')
            requirements = client.call('configRequirements/read', {}).get('requirements')
    else:
        deadline = started + timeout
        try:
            with sessions.CodexClient(executable=executable or 'codex', mode='saved',
                                      timeout=timeout, experimental=True) as client:
                def read(method, params):
                    client.timeout = max(.001, deadline - time.monotonic())
                    now = time.monotonic()
                    if now >= deadline:
                        raise SavedConfigTimeout(now - started, timeout)
                    return client.call(method, params)
                config = read('config/read', {'includeLayers': False}).get('config')
                requirements = read('configRequirements/read', {}).get('requirements')
        except (sessions.CodexRpcTimeout, TimeoutExpired):
            raise SavedConfigTimeout(time.monotonic() - started, timeout) from None
    if not isinstance(config, dict) or (requirements is not None and not isinstance(requirements, dict)):
        raise ValueError('unsupported configuration response')
    required = (requirements or {}).get('sqliteHome')
    root = (required if required is not None else
            os.environ.get('CODEX_SQLITE_HOME') or config.get('sqlite_home') or
            os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    if not isinstance(root, (str, Path)) or not str(root).strip():
        raise ValueError('invalid state directory')
    root = Path(root).expanduser()
    # Codex resolves configured paths. Refuse an unresolved relative directory
    # rather than silently reading relative to the bridge's working directory.
    if not root.is_absolute():
        raise ValueError('unresolved state directory')
    versions = {p.name for p in root.glob('state_*.sqlite')}
    if versions != {STATE_FILE}:
        raise ValueError('unsupported or missing native state version')
    return root / STATE_FILE


def require_owned_store(path):
    info, parent = path.lstat(), path.parent.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
            not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or
            info.st_mode & 0o022 or parent.st_mode & 0o022):
        raise ValueError('Codex native store is not owned and protected')


COPY_ATTEMPTS = 3


@contextmanager
def readable_store(path):
    """A path to open read-only for one consistent read transaction.

    While Codex has the store open, its WAL and shared-memory files exist, and SQLite reads a stable
    snapshot beside the writer. Copying that store instead loses every race with a write (#424).
    Without both files a read-only connection could create them, so the private copy is used.
    """
    require_owned_store(path)
    try:
        for suffix in ('-wal', '-shm'):
            require_owned_store(path.with_name(path.name + suffix))
    except FileNotFoundError:
        with private_store_copy(path) as copy:
            yield copy
        return
    yield path


@contextmanager
def private_store_copy(path):
    """Read a stable DB/WAL pair without opening SQLite under the native home."""
    require_owned_store(path)
    wal = path.with_name(path.name + '-wal')
    journal = path.with_name(path.name + '-journal')

    def stamp(file):
        try:
            info = file.lstat()
        except FileNotFoundError:
            return None
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022):
            raise ValueError('Codex preview source is not owned and protected')
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    # Desktop writes this store constantly while sessions run. A copy that
    # raced one write is retried; only a store that never holds still refuses.
    for _ in range(COPY_ATTEMPTS):
        before = (stamp(path), stamp(wal), stamp(journal))
        if before[0] is None or before[2] is not None:
            raise ValueError('Codex preview source missing or rollback journal present')
        with tempfile.TemporaryDirectory(prefix='agent-bridge-archive-', dir='/tmp') as directory:
            copy = Path(directory) / path.name
            copy.touch(mode=0o600)
            shutil.copyfile(path, copy)
            if before[1] is not None:
                wal_copy = copy.with_name(wal.name)
                wal_copy.touch(mode=0o600)
                shutil.copyfile(wal, wal_copy)
            if before == (stamp(path), stamp(wal), stamp(journal)):
                yield copy
                return
    raise ValueError('Codex state changed during preview; manifest not generated')


def _saved_thread_row(route, include_rollout=False, *, path=None):
    path = path if path is not None else state_path(route.get('executable'))
    require_owned_store(path)
    sid = str(uuid.UUID(route['session']))
    fields = 'cwd, archived, rollout_path' if include_rollout else 'cwd, archived'
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=LOCK_TIMEOUT)) as connection:
            row = connection.execute(f'SELECT {fields} FROM threads WHERE id=?', (sid,)).fetchone()
    except sqlite3.Error as error:
        raise ValueError('Codex native thread metadata unavailable') from error
    if row is None or not isinstance(row[0], str) or row[1] not in (0, 1):
        raise ValueError('Codex native thread identity or archive status unavailable')
    return row


def saved_thread(route):
    """Read exact workspace and archive status without changing the native store."""
    cwd, archived = _saved_thread_row(route)
    return cwd, bool(archived)


def saved_rollout(route, *, path=None):
    """Use the native thread's exact rollout binding and registered workspace."""
    cwd, archived, value = _saved_thread_row(route, include_rollout=True, path=path)
    if (not Path(cwd).is_absolute() or Path(cwd).resolve() != Path(route['cwd']).resolve()
            or not isinstance(value, str) or not value):
        raise ValueError('Codex rollout binding unavailable')
    return value, bool(archived)


class NativeArchivePending(ValueError):
    """A known incomplete archive with a safe diagnostic for handoff finish."""

    def __init__(self, *, archive_bit_set):
        super().__init__('Native Codex archive could not be verified; closing route kept')
        self.archive_bit_set = archive_bit_set


def verify_archive(route, *, path=None):
    """Require the native archive bit and the exact owned rollout in the archive."""
    try:
        cwd, archived, rollout_path = _saved_thread_row(route, include_rollout=True, path=path)
        if not Path(cwd).is_absolute() or Path(cwd).resolve() != Path(route['cwd']).resolve():
            raise ValueError('workspace differs')
        if not archived:
            raise NativeArchivePending(archive_bit_set=False)
        if not isinstance(rollout_path, str):
            raise ValueError('archive rollout unavailable')
        proof = codex_rollout.archive_proof(rollout_path, str(uuid.UUID(route['session'])),
                                            report_active_location=True)
        if not proof['verified']:
            raise ValueError('archive rollout unavailable')
        return proof
    except NativeArchivePending:
        raise
    except codex_rollout.RolloutStillInSessions:
        raise NativeArchivePending(archive_bit_set=True) from None
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, TimeoutExpired):
        # Native errors may contain local paths or app-server diagnostics.
        raise ValueError('Native Codex archive could not be verified; closing route kept') from None
