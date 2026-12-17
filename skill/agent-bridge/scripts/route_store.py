"""Owner-private, atomic routing snapshots. Never stores message/delivery data."""
from contextlib import nullcontext
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import uuid

import sessions

ROUTE_FIELDS = ('project', 'name', 'transport', 'cwd', 'session', 'executable')
CHANNEL_FIELDS = ('project', 'name', 'owner', 'description', 'generation', 'active', 'route')
MAX_SNAPSHOT = 4 * 1024 * 1024
CASCADE_FIELDS = ('closing_reviewed_descendants', 'closing_cascade_deferred')


def descendant_ids(values, root):
    if (not isinstance(values, list)
            or any(not isinstance(sid, str) or sid == root or str(uuid.UUID(sid)) != sid for sid in values)
            or values != sorted(set(values))):
        raise ValueError('Invalid reviewed Codex descendant IDs')
    return list(values)


def sync_descriptor(fd, measure=nullcontext):
    with measure('fsync'):
        os.fsync(fd)
    if hasattr(fcntl, 'F_FULLFSYNC'):
        try:
            with measure('fullfsync'):
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
        except OSError as error:
            # macOS filesystems may support a full flush on regular files but
            # only fsync on directories. Other I/O failures remain failures.
            if error.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOTTY, errno.ENOSYS):
                raise


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        sync_descriptor(fd)
    finally:
        os.close(fd)


def atomic_write(path, data, prefix='.correspondence-', *, measure=nullcontext, mode=None):
    name = None
    try:
        with measure('write'):
            fd, name = tempfile.mkstemp(prefix=prefix, dir=path.parent)
        with os.fdopen(fd, 'wb') as output:
            with measure('write'):
                if mode is not None:
                    os.fchmod(output.fileno(), mode)
                output.write(data)
                output.flush()
            sync_descriptor(output.fileno(), measure)
        with measure('rename'):
            os.replace(name, path)
        name = None
        with measure('directory_sync'):
            sync_directory(path.parent)
    finally:
        if name is not None:
            Path(name).unlink(missing_ok=True)


class RouteCheckError(ValueError):
    """A locally diagnosed check failure, safe to include in restore diagnostics."""


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z][a-z0-9_-]*', value):
        raise ValueError('Invalid routing identifier')
    return value


def route_record(item, pinned=False):
    if not isinstance(item, dict):
        raise ValueError('Invalid route')
    if 'session' not in item:
        raise RouteCheckError('stored session field missing')
    result = {field: item[field] for field in ROUTE_FIELDS}
    for field in ('project', 'name'):
        identifier(result[field])
    if result['transport'] not in ('realtime', 'claude', 'claude-peer', 'codex', 'agy'):
        raise ValueError('Invalid transport')
    if not isinstance(result['cwd'], str) or not Path(result['cwd']).is_absolute():
        raise ValueError('Invalid workspace')
    if result['transport'] != 'realtime' or result['session'] is not None:
        try:
            if not isinstance(result['session'], str) or str(uuid.UUID(result['session'])) != result['session']:
                raise ValueError('Invalid session')
        except ValueError:
            raise RouteCheckError('stored session UUID invalid') from None
    if result['executable'] is not None and not isinstance(result['executable'], str):
        raise ValueError('Invalid executable')
    if pinned:
        result['channel'] = identifier(item['channel'])
        if type(item['generation']) is not int or item['generation'] < 1:
            raise ValueError('Invalid generation')
        result['generation'] = item['generation']
    return result


def channel_record(item):
    if not isinstance(item, dict):
        raise ValueError('Invalid channel')
    result = {field: item[field] for field in CHANNEL_FIELDS}
    for field in ('project', 'name', 'owner'):
        identifier(result[field])
    if (not isinstance(result['description'], str) or not result['description'].strip()
            or type(result['generation']) is not int or result['generation'] < 1
            or type(result['active']) is not bool):
        raise ValueError('Invalid channel fields')
    route = result['route'] = route_record(result['route'], pinned=True)
    if (route['project'] != result['project'] or route['name'] != result['owner']
            or route['channel'] != result['name']
            or route['generation'] > result['generation']
            or (result['active'] and route['generation'] != result['generation'])):
        raise ValueError('Inconsistent channel route')
    return result


def endpoint_record(item):
    result = route_record(item)
    if 'closing' in item:
        close_id = item['closing']
        if (result['transport'] != 'codex' or not isinstance(close_id, str)
                or str(uuid.UUID(close_id)) != close_id):
            raise ValueError('Invalid Codex close generation')
        result['closing'] = close_id
    if 'closing_native_scope' in item:
        scope = item['closing_native_scope']
        if 'closing' not in result or not isinstance(scope, str) or not re.fullmatch(r'[0-9a-f]{64}', scope):
            raise ValueError('Invalid Codex native close guard')
        result['closing_native_scope'] = scope
    if 'closing_self_archive' in item:
        if item['closing_self_archive'] is not True or 'closing_native_scope' not in result:
            raise ValueError('Invalid Codex self-archive guard')
        result['closing_self_archive'] = True
    if 'closing_self_archive_enqueued' in item:
        if item['closing_self_archive_enqueued'] is not True or 'closing_self_archive' not in result:
            raise ValueError('Invalid Codex self-archive enqueue confirmation')
        result['closing_self_archive_enqueued'] = True
    if 'closing_self_archive_requeued' in item:
        if item['closing_self_archive_requeued'] is not True or 'closing_self_archive' not in result:
            raise ValueError('Invalid Codex self-archive requeue attempt')
        result['closing_self_archive_requeued'] = True
    if any(field in item for field in CASCADE_FIELDS):
        if 'closing_native_scope' not in result or not all(field in item for field in CASCADE_FIELDS):
            raise ValueError('Invalid Codex archive subtree guard')
        reviewed, deferred = (descendant_ids(item[field], result['session']) for field in CASCADE_FIELDS)
        if not set(deferred) <= set(reviewed):
            raise ValueError('Codex deferred IDs must be reviewed descendants')
        if not deferred and 'closing_self_archive' not in result:
            raise ValueError('A Codex operator cascade requires deferred descendants')
        result.update(zip(CASCADE_FIELDS, (reviewed, deferred)))
    return result


CLAUDE_NOT_LIVE_RETAINED = 'Claude session not live; saved Desktop session retained for wake'


def saved_claude_desktop_session(route, cwd):
    """Keep a route to an idle-closed Claude Desktop session so a push can wake it (#115, #120).

    Claude Desktop closes hidden sessions after an idle timeout and under memory pressure; the CLI
    exits but the Desktop session metadata stays. Drop the route only when that session is gone
    (no metadata for this exact session id, archived, or another workspace). Never wakes anything.
    """
    sid = route['session']
    if any(record['sessionId'] == sid for record in sessions.claude_live_records(sessions.claude_sessions_dir())):
        # Running but unreachable (no inbox, other protocol): a wake cannot restart it.
        raise ValueError('Peer socket unavailable')
    desktop = sessions.find_claude_desktop_session(sid)
    if desktop is None:
        raise RouteCheckError('Claude session not live and no saved Desktop session')
    if desktop['archived']:
        raise RouteCheckError('Claude Desktop session archived')
    try:
        desktop_cwd = Path(desktop['cwd']).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        raise RouteCheckError('session workspace differs') from None
    if desktop_cwd != cwd:
        raise RouteCheckError('session workspace differs')
    return CLAUDE_NOT_LIVE_RETAINED


def resolve_workspace_with_missing_suffix(path):
    """Resolve an absent directory without accepting a broken link as a missing component."""
    if '..' in path.parts:
        raise ValueError('Parent traversal in unavailable workspace')
    for prefix in (path, *path.parents):
        try:
            prefix.lstat()
        except FileNotFoundError:
            continue
        resolved = prefix.resolve(strict=True)
        if not resolved.is_dir():
            raise NotADirectoryError()
        return resolved / path.relative_to(prefix)
    raise FileNotFoundError()


def verify_route(route):
    """Verify identity, not Codex liveness; return a reason for an unverified retain."""
    transport = route['transport']
    saved_cwd = Path(route['cwd'])
    workspace_missing = False
    try:
        try:
            cwd = saved_cwd.resolve(strict=True)
        except FileNotFoundError:
            if transport != 'codex':
                raise
            cwd = resolve_workspace_with_missing_suffix(saved_cwd)
            # Registration stores a canonical path. Do not follow a replacement
            # symlink to a different workspace when the original path is gone.
            if cwd != saved_cwd:
                raise ValueError('Saved workspace path is no longer canonical')
            workspace_missing = True
    except (OSError, RuntimeError, ValueError):
        raise RouteCheckError('workspace unavailable') from None
    if not workspace_missing and not cwd.is_dir():
        raise RouteCheckError('workspace is not a directory')
    if transport in ('realtime', 'claude'):
        # Dedicated CLI routes have no live peer contract. Never launch a CLI
        # to restore them; their UUID/workspace are validated, not liveness.
        return
    if transport == 'codex':
        def unverified(reason):
            if workspace_missing:
                raise RouteCheckError(f'workspace unavailable ({reason})') from None
            return f'{reason}; saved identity retained unverified'

        # A saved route is not a promise of a currently attached Desktop owner.
        # Never discover/wake an owner, read account limits or send during load.
        try:
            observation = sessions.inspect_session(
                'codex', route['session'], route['executable'], codex_mode='auto')
        except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
            # DiscoveryError does not distinguish a missing thread from a
            # transport/provider failure. Do not guess deletion from its text.
            return unverified('Codex metadata unavailable')
        target = observation.get('session') if isinstance(observation, dict) else None
        if (not isinstance(target, dict) or not isinstance(target.get('id'), str)
                or not isinstance(target.get('cwd'), str) or not Path(target['cwd']).is_absolute()):
            return unverified('Codex metadata incomplete')
        try:
            if str(uuid.UUID(target['id'])) != target['id']:
                raise ValueError('Invalid metadata UUID')
        except ValueError:
            return unverified('Codex metadata incomplete')
        if target['id'] != route['session']:
            raise RouteCheckError('session UUID differs')
        try:
            target_path = Path(target['cwd'])
            target_cwd = (resolve_workspace_with_missing_suffix(target_path) if workspace_missing
                          else target_path.resolve())
        except (OSError, RuntimeError, ValueError):
            return unverified('Codex metadata workspace unavailable')
        if target_cwd != cwd:
            raise RouteCheckError('session workspace differs')
        return
    if transport == 'claude-peer':
        try:
            target = sessions.resolve_claude_peer(route['session'])
        except sessions.DiscoveryError:
            return saved_claude_desktop_session(route, cwd)
        info = Path(target['socket']).stat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError('Peer socket unavailable')
    else:
        # Antigravity raises the same error for an unreachable or slow language
        # server as for a missing conversation, so a failed lookup is not
        # evidence of deletion. Archived routes leave through close/sweep (#262).
        try:
            observation = sessions.inspect_session(
                transport, route['session'], route['executable'], codex_mode='auto')
            target = observation['session']
        except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
            return 'Antigravity metadata unavailable; saved identity retained unverified'
    if (target['id'] != route['session']
            or Path(target['cwd']).resolve(strict=True) != cwd):
        raise ValueError('Session or workspace differs')


def read_snapshot(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'r', encoding='utf-8') as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > MAX_SNAPSHOT):
            raise ValueError('Routing snapshot must be an owner-private regular file within size limit')
        try:
            data = json.load(source)
        except (ValueError, UnicodeError):
            raise ValueError('Invalid routing snapshot; refusing to overwrite it') from None
    if (not isinstance(data, dict) or data.get('version') not in (1, 2, 3, 4, 5, 6, 7, 8)
            or not isinstance(data.get('endpoints'), list) or not isinstance(data.get('channels'), list)):
        raise ValueError('Unsupported routing snapshot; refusing to overwrite it')
    return data


class RouteStore:
    def __init__(self, directory):
        self.directory = Path(directory).expanduser().absolute()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise ValueError('Routing state directory must be owner-private (0700)')
        self.path = self.directory / 'routes.json'
        fd = os.open(self.directory / 'routes.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(fd, 'a')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.close()
            raise ValueError('Routing state directory is already in use') from error

    def close(self):
        self.lock.close()

    def save(self, endpoints, channels):
        # An older broker must refuse a snapshot containing delivery guards.
        version = 2 if any('closing' in item for item in endpoints.values()) else 1
        if any('closing_native_scope' in item for item in endpoints.values()):
            version = 3
        if any('closing_self_archive' in item for item in endpoints.values()):
            version = 4
        if any('closing_self_archive_enqueued' in item for item in endpoints.values()):
            version = 5
        if any(any(field in item for field in CASCADE_FIELDS) for item in endpoints.values()):
            version = 6
        if any('closing_self_archive_requeued' in item for item in endpoints.values()):
            version = 7
        if any(CASCADE_FIELDS[0] in item and 'closing_self_archive' not in item for item in endpoints.values()):
            version = 8
        snapshot = dict(version=version,
                        endpoints=[endpoint_record(item) for item in endpoints.values()],
                        channels=[channel_record(item) for item in channels.values()])
        data = (json.dumps(snapshot, ensure_ascii=False) + '\n').encode()
        if len(data) > MAX_SNAPSHOT:
            raise ValueError('Routing snapshot exceeds size limit')
        atomic_write(self.path, data, prefix='.routes-')

    def load(self):
        data = read_snapshot(self.path)
        if data is None:
            return {}, {}
        endpoints, channels = {}, {}
        dropped = False
        verified = set()
        for kind, items, output, normalize in (
                ('endpoint', data['endpoints'], endpoints, endpoint_record),
                ('channel', data['channels'], channels, channel_record)):
            for index, raw in enumerate(items):
                item = None
                failed_check = 'invalid routing record'
                closing = (kind == 'endpoint' and isinstance(raw, dict)
                           and any(field in raw for field in ('closing', 'closing_native_scope',
                                                              'closing_self_archive', 'closing_self_archive_enqueued',
                                                              'closing_self_archive_requeued',
                                                              *CASCADE_FIELDS)))
                try:
                    item = normalize(raw)
                    if ((closing and data['version'] < 2)
                            or ('closing_native_scope' in item and data['version'] < 3)
                            or ('closing_self_archive' in item and data['version'] < 4)
                            or ('closing_self_archive_enqueued' in item and data['version'] < 5)
                            or ('closing_self_archive_requeued' in item and data['version'] < 7)
                            or (CASCADE_FIELDS[0] in item and
                                data['version'] < (6 if 'closing_self_archive' in item else 8))):
                        raise ValueError('Unsupported Codex close snapshot')
                    route = item['route'] if kind == 'channel' else item
                    identity = tuple(route.get(field) for field in ROUTE_FIELDS)
                    # Preserve the guard until finish even if the workspace or
                    # native archive is temporarily unavailable after restart.
                    if not closing and identity not in verified:
                        failed_check = 'route verification failed'
                        retained = verify_route(route)
                        if isinstance(retained, str):
                            print(json.dumps(dict(routing_retain=kind, index=index,
                                                  project=item['project'], name=item['name'], reason=retained)),
                                  file=sys.stderr, flush=True)
                        verified.add(identity)
                    key = (item['project'], item['name'])
                    if key in output:
                        failed_check = 'duplicate routing key'
                        raise ValueError('Duplicate routing key')
                    output[key] = item
                except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as error:
                    if closing:
                        raise ValueError('Invalid closing endpoint; refusing to discard its guard') from None
                    # Exceptions from discovery can contain peer tokens/socket
                    # paths or provider payloads. Log only validated aliases and index.
                    diagnostic = dict(routing_drop=kind, index=index,
                                      reason=str(error) if isinstance(error, RouteCheckError) else failed_check)
                    if item is not None:
                        diagnostic.update(project=item['project'], name=item['name'])
                    print(json.dumps(diagnostic),
                          file=sys.stderr, flush=True)
                    dropped = True
        if dropped:
            self.save(endpoints, channels)
        return endpoints, channels
