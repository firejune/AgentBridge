"""Verify and read exactly bound Codex rollout files."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid

try:
    from compression import zstd
except ImportError:
    zstd = None

ZSTD_MAGIC = b'\x28\xb5\x2f\xfd'
ZSTD_READ_CHUNK = 32 * 1024
ZSTD_PREFIX_LIMIT = 1024 * 1024
ZSTD_WINDOW_LOG_MAX = 26
TURN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,255}')


class RolloutRefusal(ValueError):
    """A fixed readback reason, safe to report without native diagnostics."""


class RolloutStillInSessions(RolloutRefusal):
    """The saved archive binding still points into the active sessions directory."""


def valid_turn_id(value):
    return isinstance(value, str) and TURN_ID.fullmatch(value) is not None


def file_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def rollout_path(value, *, archived):
    path = Path(value)
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').expanduser().resolve()
    directory = home / ('archived_sessions' if archived else 'sessions')
    if not path.is_absolute() or path.name in ('', '.', '..'):
        raise RolloutRefusal('rollout_location_differs')
    # Compare resolved directories: CODEX_HOME may sit under a symlinked parent (macOS /var).
    # The file itself is still opened with O_NOFOLLOW and must not resolve elsewhere.
    path = path.parent.resolve() / path.name
    if not path.is_relative_to(directory) or (archived and path.parent != directory):
        if archived and path.is_relative_to(home / 'sessions'):
            raise RolloutStillInSessions('rollout_location_differs')
        raise RolloutRefusal('rollout_location_differs')
    return path


def lstat_if_present(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def require_protected_rollout(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022):
        raise RolloutRefusal('rollout_unprotected')


@contextmanager
def protected_rollout(path, initial):
    require_protected_rollout(initial)
    if path.resolve() != path:
        raise RolloutRefusal('rollout_location_differs')
    stamp = file_stamp(initial)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        require_protected_rollout(info)
        if file_stamp(info) != stamp:
            raise RolloutRefusal('rollout_changed')
        yield source, stamp
        current = lstat_if_present(path)
        if (file_stamp(os.fstat(source.fileno())) != stamp or current is None
                or file_stamp(current) != stamp or path.resolve() != path):
            raise RolloutRefusal('rollout_changed')


def require_session_meta(line, sid):
    try:
        meta = record(line)
    except (ValueError, RecursionError):
        raise RolloutRefusal('rollout_record_invalid') from None
    payload = meta.get('payload')
    if meta['type'] != 'session_meta' or not isinstance(payload, dict) or payload.get('id') != sid:
        raise RolloutRefusal('rollout_identity_differs')


def plain_meta(source, sid):
    line = source.readline(ZSTD_PREFIX_LIMIT + 1)
    if len(line) > ZSTD_PREFIX_LIMIT:
        raise RolloutRefusal('rollout_record_too_large')
    require_session_meta(line, sid)


@contextmanager
def bound_rollout(value, sid, *, archived=False):
    path = rollout_path(value, archived=archived)
    with protected_rollout(path, path.lstat()) as (source, stamp):
        plain_meta(source, sid)
        yield source, stamp


def record(line):
    if not line.endswith(b'\n'):
        raise ValueError('Incomplete rollout record')
    row = json.loads(line)
    if not isinstance(row, dict) or not isinstance(row.get('type'), str):
        raise ValueError('Invalid rollout record')
    return row


def turn_state(value, sid, deadline):
    try:
        with bound_rollout(value, sid) as (source, stamp):
            latest, active_turn = 'unknown', None
            for line in source:
                if deadline is not None and time.monotonic() >= deadline:
                    return 'unknown', None
                row = record(line)
                if row['type'] != 'event_msg':
                    continue
                event = row['payload']
                kind = event.get('type')
                if kind not in ('task_started', 'task_complete', 'turn_aborted'):
                    continue
                turn = event.get('turn_id')
                if not isinstance(turn, str) or not turn:
                    return 'unknown', None
                if kind == 'task_started':
                    active_turn = turn
                    latest = 'open'
                elif active_turn is None or active_turn == turn:
                    active_turn = None
                    latest = 'terminal'
        return latest, stamp
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return 'unknown', None


def zstd_first_record(source):
    """Decode only the first record, with bounded compressed input, output and window."""
    decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: ZSTD_WINDOW_LOG_MAX})
    line = bytearray()
    remaining = ZSTD_PREFIX_LIMIT
    size = os.fstat(source.fileno()).st_size
    at_end = source.tell() >= size
    data = ZSTD_MAGIC  # Magic was already read from this descriptor.
    while True:
        chunk = decoder.decompress(data, ZSTD_PREFIX_LIMIT - len(line))
        # If we consumed the available input and still need bytes to finish
        # the frame, don't accept a record produced from a truncated prefix.
        if at_end and not decoder.eof and decoder.needs_input:
            raise RolloutRefusal('rollout_zstd_invalid')
        newline = chunk.find(b'\n')
        if newline != -1:
            line.extend(chunk[:newline + 1])
            return line
        line.extend(chunk)
        if len(line) == ZSTD_PREFIX_LIMIT:
            raise RolloutRefusal('rollout_record_too_large')
        if decoder.eof:
            raise RolloutRefusal('rollout_record_invalid')
        data = b''
        if decoder.needs_input:
            if not remaining:
                raise RolloutRefusal('rollout_record_too_large')
            amount = min(ZSTD_READ_CHUNK, remaining)
            data = source.read(amount)
            remaining -= len(data)
            at_end = len(data) < amount or source.tell() >= size


@contextmanager
def archive_source(value, sid, proof):
    if not value:
        raise RolloutRefusal('rollout_missing')
    canonical = rollout_path(value, archived=True)
    if canonical.suffix != '.jsonl':
        raise RolloutRefusal('rollout_location_differs')
    initial = lstat_if_present(canonical)
    if initial is not None:
        proof['rollout_format'] = 'jsonl'
        with protected_rollout(canonical, initial) as (source, _):
            yield source, canonical
        return

    path = canonical.with_name(canonical.name + '.zst')
    initial = lstat_if_present(path)
    if initial is None:
        raise RolloutRefusal('rollout_missing')
    proof['rollout_format'] = 'zstd'
    try:
        exact_sid = str(uuid.UUID(sid)) == sid
    except (AttributeError, TypeError, ValueError):
        exact_sid = False
    if not exact_sid or not re.fullmatch(r'rollout-.+-' + re.escape(sid) + r'\.jsonl', canonical.name):
        raise RolloutRefusal('rollout_identity_differs')
    with protected_rollout(path, initial) as (source, _):
        if source.read(len(ZSTD_MAGIC)) != ZSTD_MAGIC:
            raise RolloutRefusal('rollout_zstd_bad_magic')
        yield source, path
    if lstat_if_present(canonical) is not None:
        raise RolloutRefusal('rollout_changed')


def archive_meta(source, rollout_format, sid):
    if rollout_format == 'jsonl':
        plain_meta(source, sid)
        return
    else:
        if zstd is None:
            raise RolloutRefusal('rollout_zstd_decoder_unavailable')
        try:
            line = zstd_first_record(source)
        except (zstd.ZstdError, EOFError):
            raise RolloutRefusal('rollout_zstd_invalid') from None
    require_session_meta(line, sid)


@contextmanager
def open_archived_rollout(value, sid):
    """Yield a verified binary content stream and its path, never a filename-only proof."""
    proof = {}
    with archive_source(value, sid, proof) as (source, path):
        archive_meta(source, proof['rollout_format'], sid)
        source.seek(0)
        if proof['rollout_format'] == 'jsonl':
            yield source, path
        else:
            options = {zstd.DecompressionParameter.window_log_max: ZSTD_WINDOW_LOG_MAX}
            try:
                with zstd.ZstdFile(source, 'rb', options=options) as decoded:
                    yield decoded, path
            except (zstd.ZstdError, EOFError):
                raise RolloutRefusal('rollout_zstd_invalid') from None


@contextmanager
def open_bound_rollout(value, sid, *, archived=False):
    """Open exact saved content, including an archive with a compressed suffix."""
    if archived:
        path = Path(value)
        canonical = path.with_suffix('') if path.suffix == '.zst' else path
        with open_archived_rollout(canonical, sid) as (source, opened):
            if path.suffix == '.zst' and opened != rollout_path(path, archived=True):
                raise RolloutRefusal('rollout_location_differs')
            yield source
    else:
        with bound_rollout(value, sid) as (source, _):
            yield source


def bound_signature(value, sid, *, archived=False):
    """Identify unchanged protected content before reusing a decoded observation."""
    if archived:
        path = Path(value)
        canonical = path.with_suffix('') if path.suffix == '.zst' else path
        with archive_source(canonical, sid, {}) as (source, opened):
            if path.suffix == '.zst' and opened != rollout_path(path, archived=True):
                raise RolloutRefusal('rollout_location_differs')
            return opened, file_stamp(os.fstat(source.fileno()))
    path = rollout_path(value, archived=False)
    with protected_rollout(path, path.lstat()) as (_, stamp):
        return path, stamp


def archive_proof(value, sid, *, report_active_location=False):
    """Check one saved archive path. Never substitute for an existing plain entry."""
    result = {'verified': False}
    try:
        with archive_source(value, sid, result) as (source, _):
            if result['rollout_format'] == 'zstd' and zstd is None:
                identity = 'filename'
            else:
                archive_meta(source, result['rollout_format'], sid)
                identity = 'session_meta'
        return dict(result, verified=True, identity=identity)
    except RolloutRefusal as error:
        if report_active_location and isinstance(error, RolloutStillInSessions):
            raise
        return dict(result, reason=str(error))
    except (OSError, RuntimeError, TypeError, ValueError):
        return dict(result, reason='rollout_unavailable')


def verify_archived(value, sid):
    return archive_proof(value, sid)['verified']
