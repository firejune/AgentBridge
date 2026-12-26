"""Opt-in single-principal stdio facade. Broker persistence policy is unchanged.

SQLite owns the durable queue; a single process holds its lock. Once a dispatch
intent is committed it is never replayed. Restart only observes known messages.
"""
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import sys
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
import threading
import time
import uuid

import broker
import codex_live
import codex_queue
import delivery
import models
import reopen
import sessions
import usage

TOOLS = json.loads(Path(__file__).with_name('mcp_phase1_tools.json').read_text())['tools']
SCOPES = {'bridge_status':'bridge:read', 'bridge_sessions_list':'bridge:read',
          'bridge_operation_get':'bridge:read', 'bridge_session_create':'bridge:session:create',
          'bridge_session_reopen':'bridge:session:create',
          'bridge_models_list':'bridge:read',
          'bridge_usage_get':'bridge:read',
          'bridge_message_send':'bridge:message:send',
          'bridge_inbox_list':'bridge:read', 'bridge_message_get':'bridge:read',
          'bridge_message_ack':'bridge:message:send', 'bridge_message_reply':'bridge:message:send'}
INBOX_TOOLS = frozenset(('bridge_inbox_list', 'bridge_message_get', 'bridge_message_ack',
                         'bridge_message_reply'))
AGENT_TYPES = ('claude', 'agy', 'codex')
AGENT_TRANSPORTS = {'claude': 'claude-peer', 'agy': 'agy', 'codex': 'codex'}
TRANSPORT_AGENTS = {'claude-peer': 'claude', 'agy': 'agy', 'codex': 'codex'}
ACTIVE = ('accepted', 'running', 'unknown')
MAX_ADOPTED_PROJECTS = 8   # inbox_route_prefixes keys (issue #186).
POST_TIMEOUT = 15  # Give broker send time to complete under host scheduling delays.
# Let an admitted queue delivery finish its checks, wake, and broker I/O at shutdown. The read-only
# queue checks have no limit (#380); a worker still in one after this keeps the ledger locked.
WORKER_SHUTDOWN_TIMEOUT = 425
MAX_ADOPTED_PREFIXES = 8   # Prefixes per inbox_route_prefixes project.
# Exact broker wire refusals only. The production E31 embedded broker predates
# TTL mode, so the facade must not depend on newer broker module constants.
MESSAGE_CAPACITY_ERRORS = frozenset((
    'In-memory message limit reached: no evictable terminal messages; pending or protected work is retained',
    'Active-message limit reached: TTL or protected work prevents safe cleanup; inspect retention --live; no messages evicted before TTL',
))
# Kept local for compatibility with embedded broker versions lacking this guard.
REGISTER_CONFLICT_ERROR = 'Route name is already in use; use a different name'
CLOSING_ROUTE_ERROR = 'Codex route is closing'
CAPACITY_FAILURE_MESSAGE = 'Broker message capacity is full; the message was not posted or delivered.'
REPLY_NOT_RETAINED_MESSAGE = 'The reply is no longer retained.'
MESSAGE_NOT_RETAINED_MESSAGE = 'The message is no longer retained.'
ROUTE_CHANGED_MESSAGE = 'ROUTE_CHANGED: The registered route does not match this session; no message was sent.'
STATES = {'pending','dispatching','submitted','received','in_progress','answered','done','failed','uncertain'}
RETENTION = 720 * 3600  # Detailed records >=168h, full keys >=720h; tombstones never deleted.
MAX_RESULT = 1024 * 1024
OBSERVE_RETRY_LIMIT = 6    # Consecutive read errors before a known message becomes unknown (issue #134).
OBSERVE_RETRY_BASE = 1.0   # Seconds before the next read; doubles per consecutive error.
OBSERVE_INTERVAL = 0.5    # Successful reads back off independently of read errors.
OBSERVE_INTERVAL_MAX = 5.0
REPLY_WATCH_FAST = 5.0     # Seconds between reads of a closed operation's known message.
REPLY_WATCH_SLOW = 60.0    # The same once the operation closed more than REPLY_WATCH_WINDOW ago.
REPLY_WATCH_WINDOW = 600.0
UNKNOWN_MESSAGE = 'Unknown message; broker may have restarted'


def stamp():
    return datetime.now(timezone.utc).isoformat()


def optional_iso_timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        if value > 1e12:
            value = value / 1000.0
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace('Z', '+00:00')).astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    return None


def iso_timestamp(value):
    return optional_iso_timestamp(value) or stamp()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def describe(error, message=True):
    """Ledger-only cause of a failure; never part of a tool result."""
    record = {'type': type(error).__qualname__, 'at': stamp()}
    if message:
        record['message'] = str(error)[:300]
    return record


def opaque(prefix):
    return prefix + secrets.token_urlsafe(24)


class Fault(Exception):
    def __init__(self, code, message=None):
        self.payload = {'code':code, 'message':message or code.replace('_', ' ').capitalize(), 'retryable':False}
        super().__init__(self.payload['message'])


class SendUnavailable(ValueError):
    """A confirmed pre-post refusal with a client-safe reason."""


class RouteBindingRefusal(ValueError):
    """Observed identity conflict before the broker send call."""


class ModelSelectionRefusal(ValueError):
    """An explicit creation model was refused before the provider opener."""


def private_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    s = os.fstat(fd)
    if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o600:
        os.close(fd)
        raise ValueError('Private regular file owned by current user required')
    return fd


def load_config(path):
    s = os.lstat(path)
    if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o600:
        raise ValueError('Phase 1 configuration must be owner-only (0600)')
    config = json.loads(Path(path).read_text())
    if set(config) - {'pinned_sessions', 'inbox_enabled', 'events_enabled', 'mcp_2026_enabled',
                      'inbox_route_prefixes'} != {'principal','scopes','workspaces','state_dir','tunnel_id','writes_enabled'}:
        raise ValueError('Unexpected Phase 1 configuration fields')
    if config['writes_enabled'] is not True or not config['principal'] or not config['tunnel_id']:
        raise ValueError('An approved private tunnel owner mapping is required')
    if set(config['scopes']) != set(SCOPES.values()):
        raise ValueError('Phase 1 requires exactly the three bridge scopes')
    if type(config.get('inbox_enabled', False)) is not bool:
        raise ValueError('inbox_enabled must be a boolean')
    if type(config.get('mcp_2026_enabled', False)) is not bool:
        raise ValueError('mcp_2026_enabled must be a boolean')
    if type(config.get('events_enabled', False)) is not bool or (config.get('events_enabled') and not config.get('inbox_enabled')):
        raise ValueError('events_enabled requires inbox_enabled')
    validate_workspaces(config['workspaces'])
    pinned_sessions(config)
    inbox_route_prefixes(config)
    return config


def inbox_route_prefixes(config):
    """Owner-configured realtime route-name prefixes per approved workspace project."""
    prefixes = config.get('inbox_route_prefixes', {})
    if not isinstance(prefixes, dict) or len(prefixes) > MAX_ADOPTED_PROJECTS:
        raise ValueError('inbox_route_prefixes must map at most 8 approved workspace projects')
    projects = {w['project'] for w in config['workspaces'].values()}
    result = {}
    for project, names in prefixes.items():
        if project not in projects:
            raise ValueError('inbox_route_prefixes project must be an approved workspace project')
        if (not isinstance(names, list) or not names or len(names) > MAX_ADOPTED_PREFIXES
                or any(not isinstance(n, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', n) for n in names)):
            raise ValueError('inbox_route_prefixes needs 1 to 8 lowercase prefixes per project')
        if any(n.startswith('mcp-') or 'mcp-'.startswith(n) for n in names):
            # The facade's own sender routes are named mcp-…; a prefix must not reach them.
            raise ValueError('inbox_route_prefixes must not overlap the reserved mcp- names')
        result[project] = tuple(names)
    return result


def validate_workspaces(workspaces):
    if not isinstance(workspaces, dict) or not workspaces:
        raise ValueError('At least one approved workspace alias is required')
    for alias, w in workspaces.items():
        if (not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', alias) or not isinstance(w, dict)
                or not {'cwd', 'root', 'project'}.issubset(w)
                or set(w) - {'cwd', 'root', 'project', 'ide', 'agent_type', 'host'}):
            raise ValueError('Invalid workspace configuration')
        broker.identifier(w['project'])
        agent_type = w.get('agent_type', 'claude')
        if agent_type not in AGENT_TYPES:
            raise ValueError('Unsupported workspace agent_type')
        if 'host' in w and w['host'] not in ('desktop', 'ide'):
            raise ValueError('Unsupported workspace host')
        if agent_type == 'claude' or 'ide' in w:
            if w.get('ide') not in sessions.CLAUDE_IDES:
                raise ValueError('Unsupported IDE')
        for key in ('cwd','root'):
            p = Path(w[key])
            if not p.is_absolute() or not p.is_dir() or str(p.resolve()) != str(p):
                raise ValueError('Workspace paths must be existing canonical absolute directories')
        if not Path(w['cwd']).is_relative_to(w['root']):
            raise ValueError('Workspace is outside its allowed root')


def creation_host(workspace, agent_type):
    if agent_type == 'codex':
        return 'desktop'
    return workspace.get('host', 'ide' if agent_type == 'claude' else 'desktop')


def match_workspace(cwd, workspaces, preferred_project=None):
    if not cwd:
        return None, None
    try:
        target = Path(cwd).expanduser().resolve()
    except (OSError, TypeError, ValueError):
        return None, None
    main_repo = sessions.agy_live._git_main_worktree(target)
    best = None
    for alias, w in sorted(workspaces.items()):
        root = Path(w['root']).resolve()
        ws_cwd = Path(w['cwd']).resolve()
        exact = (target == ws_cwd) or (main_repo is not None and main_repo == ws_cwd)
        in_root = target.is_relative_to(root) or (main_repo is not None and main_repo.is_relative_to(root))
        if not exact and not in_root:
            continue
        proj_match = 1 if (preferred_project and w['project'] == preferred_project) else 0
        rank = (1 if exact else 0, proj_match, len(str(ws_cwd)) if exact else len(str(root)))
        if best is None or rank > best[0]:
            best = (rank, alias, w)
    return (best[1], best[2]) if best else (None, None)


def pinned_sessions(config):
    """Explicit grants, never inferred ownership or arbitrary route adoption."""
    grants = config.get('pinned_sessions', {})
    if not isinstance(grants, dict):
        raise ValueError('Pinned sessions must be a mapping')
    result = {}
    for alias, g in grants.items():
        if (not re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', alias)
                or alias in config['workspaces']
                or not isinstance(g, dict)
                or set(g) - {'agent_type', 'transport'} != {'uuid','cwd','project','route','authorized_at'}):
            raise ValueError('Invalid pinned session grant')
        if 'agent_type' in g and g['agent_type'] not in AGENT_TYPES:
            raise ValueError('Invalid pinned session agent_type')
        if 'transport' in g and g['transport'] not in TRANSPORT_AGENTS:
            raise ValueError('Invalid pinned session transport')
        if 'agent_type' in g and 'transport' in g and AGENT_TRANSPORTS[g['agent_type']] != g['transport']:
            raise ValueError('Conflicting pinned session agent_type and transport')
        explicit_type = 'agent_type' in g or 'transport' in g
        agent_type = g.get('agent_type') or TRANSPORT_AGENTS.get(g.get('transport'), 'claude')
        transport = AGENT_TRANSPORTS[agent_type]
        if str(uuid.UUID(g['uuid'])) != g['uuid']:
            raise ValueError('Canonical session UUID required')
        cwd = Path(g['cwd'])
        if not cwd.is_absolute() or not cwd.is_dir() or str(cwd.resolve()) != str(cwd):
            raise ValueError('Canonical existing pinned cwd required')
        broker.identifier(g['project'])
        broker.identifier(g['route'])
        datetime.fromisoformat(g['authorized_at'])
        identity = digest([config['principal'], config['tunnel_id'], alias, g])
        sid = 'as_' + identity[:32]
        result[sid] = {'id':sid, 'uuid':g['uuid'], 'alias':alias,
            'agent_type':agent_type, 'transport':transport, 'explicit_type':explicit_type,
            'workspace':{'cwd':g['cwd'], 'root':g['cwd'], 'project':g['project'], 'ide':'antigravity-ide'},
            'route':g['route'], 'sender':'mcp-' + identity[32:],
            'created_at':g['authorized_at'], 'last_activity_at':g['authorized_at'],
            'principal':config['principal'], 'registered':True, 'pinned':True}
    return result


class Backend:
    def __init__(self, path):
        self.path = path

    def rpc(self, op, **args):
        timeout = POST_TIMEOUT if op == 'send' else 3
        return broker.request(self.path, {'op':op, **args}, timeout=timeout)

    def instance(self):
        value = self.rpc('ping')['instance']
        if not isinstance(value, str) or not value:
            raise ValueError('Invalid instance')
        return value

    def session_transport(self, session):
        if session.get('pinned') and not session.get('explicit_type'):
            try:
                rows = self.rpc('routes', project=session['workspace']['project'])
                route = next((r for r in rows if r['name'] == session['route']), None)
                if route and route.get('transport') in TRANSPORT_AGENTS:
                    return route['transport']
            except Exception:
                pass
        if session.get('transport') in TRANSPORT_AGENTS:
            return session['transport']
        return AGENT_TRANSPORTS.get(session.get('agent_type', 'claude'), 'claude-peer')

    def session_agent_type(self, session):
        return TRANSPORT_AGENTS.get(self.session_transport(session), session.get('agent_type', 'claude'))

    def model_state_dir(self):
        return Path(self.path).expanduser().absolute().with_suffix('.state')

    def models_list(self, workspace, agent_type):
        return models.session_model_options(workspace, agent_type, self.model_state_dir())

    def usage(self, provider):
        return usage.snapshot(self.model_state_dir(), provider)

    def reopen(self, session, *, title=None, timeout=60):
        workspace = session['workspace']
        cwd = Path(session.get('cwd') or workspace['cwd']).resolve()
        root = Path(workspace['root'])
        rows = self.rpc('routes', project=workspace['project'])
        if not any(row['name'] == session['sender'] and row['transport'] == 'realtime'
                   and row['cwd'] == str(cwd) and row.get('session') is None for row in rows):
            raise Fault('BACKEND_UNAVAILABLE', 'The dedicated reply route is missing or no longer matches')

        def authorize(original, folder, descendants):
            if (folder != cwd or not folder.is_relative_to(root)
                    or not all(Path(row['cwd']).resolve().is_relative_to(root)
                               for row in [original, *descendants])):
                raise reopen.Refusal('The thread or its restore subtree is outside the authorized workspace')

        return reopen.reopen(self.path, self.model_state_dir(), session['route'], workspace['project'],
                             session=session['uuid'], title=title, timeout=timeout, authorize=authorize)

    def create(self, workspace):
        # Same policy and supported opening path as bridge register --new.
        from types import SimpleNamespace
        agent_type = workspace.get('agent_type', 'claude')
        if agent_type not in AGENT_TYPES:
            raise ValueError('Unsupported agent type')
        host = creation_host(workspace, agent_type)
        cwd = workspace['cwd']
        state_dir = self.model_state_dir()
        if 'model' in workspace:
            try:
                model = models.explicit_session_model(
                    dict(workspace, host=host), agent_type, state_dir, workspace['model'])
            except models.ModelSelectionError:
                raise ModelSelectionRefusal from None
        else:
            args = SimpleNamespace(model=None, host=workspace.get('host', host), cwd=cwd)
            models.new_session_policy(args, agent_type, state_dir)
            model = args.model
        if agent_type == 'claude':
            row = sessions.open_session('claude', cwd=cwd, host=host,
                                        ide=workspace.get('ide') or sessions.DEFAULT_IDE, timeout=180)['session']
        else:
            row = sessions.open_session(agent_type, cwd=cwd, model=model, host=host, timeout=180)['session']
        sid = str(uuid.UUID(row['id']))
        # Return the acquired UUID immediately; registration rechecks exact cwd after it is durable.
        return sid

    def check(self, session, *, offline=False, preflight=True):
        expected_cwd = Path(session.get('cwd') or session['workspace']['cwd']).resolve()
        transport = self.session_transport(session)
        resolve = {
            'claude-peer': sessions.resolve_claude_peer,
            'agy': sessions.resolve_agy_peer,
            'codex': sessions.resolve_codex_peer,
        }[transport]
        try:
            row = resolve(session['uuid'])
        except (ValueError, OSError) as error:
            if not offline or transport == 'agy' or not (session.get('registered') or session.get('pinned')):
                raise
            route = self.bound_target(session, transport, expected_cwd)
            return self.check_offline(route, expected_cwd, error, preflight)
        if row['id'] != session['uuid'] or Path(row['cwd']).resolve() != expected_cwd:
            raise RouteBindingRefusal('Session identity changed')
        if session.get('pinned'):
            self.bound_target(session, transport, expected_cwd)
        return row

    def bound_target(self, session, transport, expected_cwd):
        rows = self.rpc('routes', project=session['workspace']['project'])
        route = next((r for r in rows if r['name'] == session['route']), {})
        route_cwd = Path(route['cwd']).resolve() if route.get('cwd') else None
        if (route.get('transport'), route.get('session'), route_cwd) != (
                transport, session['uuid'], expected_cwd):
            raise RouteBindingRefusal('Route changed')
        return route

    def check_offline(self, route, expected_cwd, live_error, preflight):
        sid = route['session']
        if route['transport'] == 'claude-peer':
            try:
                target = sessions.claude_wake_target(sid, str(live_error))
            except sessions.DiscoveryError:
                raise SendUnavailable('Multiple Claude Desktop sessions claim this CLI session; not choosing one') from None
            cwd = target.get('cwd')
            if isinstance(cwd, str) and Path(cwd).is_absolute():
                if Path(cwd).resolve() != expected_cwd:
                    raise RouteBindingRefusal('Saved Claude session workspace changed')
            elif not preflight or target.get('state') != 'unsupported':
                raise live_error
            if preflight and target.get('state') == 'unsupported':
                if target['code'] == 'live_unreachable':
                    raise SendUnavailable('The running Claude session inbox is unreachable.')
                if target['code'] == 'no_desktop_session':
                    raise SendUnavailable('No Claude Desktop session maps to this CLI session.')
                raise SendUnavailable(target['reason'])
        else:
            self.check_offline_codex(route, live_error, preflight)
        return {'id': sid, 'cwd': str(expected_cwd), 'status': 'idle'}

    def check_offline_codex(self, route, live_error, preflight):
        try:
            if preflight:
                self.check_queue_endpoint(live_error)
                codex_queue.check_available(route)
            else:
                # Delivery owns queue readiness and archive outcomes after a post.
                if Path(self.path).expanduser() != broker.DEFAULT_SOCKET or os.getenv('AGENT_BRIDGE_CODEX_URL'):
                    raise live_error
                state, _ = codex_queue.default_stores()
                codex_queue.check_saved_route(route, state)
        except codex_queue.QueueWorkspaceMismatch:
            raise RouteBindingRefusal('Saved Codex thread workspace changed') from None
        except codex_live.ThreadArchived as error:
            raise SendUnavailable(str(error)) from None

    def check_queue_endpoint(self, live_error):
        client = codex_live.Client(timeout=0.5)
        try:
            client.connect()
        except codex_live.EndpointUnavailable as error:
            if (not error.default_absent or Path(self.path).expanduser() != broker.DEFAULT_SOCKET
                    or os.getenv('AGENT_BRIDGE_CODEX_URL')):
                raise SendUnavailable(str(error)) from None
        else:
            raise live_error  # A reachable IPC endpoint cannot fall back to the queue.
        finally:
            client.close()

    def availability(self, session):
        try:
            # Discovery may need to create absent bindings, never replace a
            # conflicting one. Existing owned bindings must still match exactly.
            status = self.verify_routes(session, allow_missing=bool(
                session.get('pinned') or session.get('discovered'))).get('status')
            return self.live_availability(status)
        except RouteBindingRefusal:
            raise
        except (ValueError, OSError):
            return 'unavailable'

    @staticmethod
    def live_availability(status):
        return 'ready' if status in ('idle', 'ready') else 'busy' if status in ('running', 'busy') else 'unavailable'

    def require_send_availability(self, session):
        row = self.verify_routes(
            session, allow_missing=bool(session.get('pinned') or session.get('discovered')), offline=True)
        if self.live_availability(row.get('status')) == 'unavailable':
            raise SendUnavailable('Backend unavailable')

    def discover(self, config):
        workspaces = config['workspaces']
        candidates = {}
        route_latest = {}
        route_names = {}
        observed = stamp()
        for project in sorted({w['project'] for w in workspaces.values()}):
            try:
                routes = self.rpc('routes', project=project)
            except Exception:
                continue
            for r in routes:
                transport = r.get('transport')
                route_name = r.get('name') if isinstance(r.get('name'), str) and r.get('name').strip() else None
                if (transport not in TRANSPORT_AGENTS or not r.get('session') or not r.get('cwd')
                        or not route_name or route_name.startswith('mcp-')):
                    continue
                try:
                    sid_uuid = str(uuid.UUID(r['session']))
                except (ValueError, TypeError):
                    continue
                alias, w = match_workspace(r['cwd'], workspaces, preferred_project=project)
                if alias is not None:
                    agent_type = TRANSPORT_AGENTS[transport]
                    route_names[(agent_type, sid_uuid)] = route_name
                    route_latest[(alias, agent_type)] = (sid_uuid, {
                        'uuid': sid_uuid,
                        'agent_type': agent_type,
                        'transport': transport,
                        'cwd': str(Path(r['cwd']).resolve()),
                        'alias': alias,
                        'workspace': dict(w),
                        'title': None,
                        'route_name': route_name,
                        'created_at': None,
                        'last_activity_at': None,
                        'observed_at': observed,
                    })
        for (_, agent_type), (sid_uuid, item) in route_latest.items():
            candidates[(agent_type, sid_uuid)] = item
        live_rows = []
        for provider_name, getter in (
            ('agy', sessions.list_agy_peers),
            ('claude', sessions.list_claude_peers),
            ('codex', sessions.list_codex_peers),
        ):
            try:
                for row in getter():
                    live_rows.append(dict(row, provider=row.get('provider') or provider_name))
            except Exception:
                continue
        idle_counts = {}
        for row in live_rows:
            agent_type = row.get('provider')
            if agent_type not in AGENT_TYPES or not row.get('id') or not row.get('cwd'):
                continue
            try:
                sid_uuid = str(uuid.UUID(row['id']))
            except (ValueError, TypeError):
                continue
            alias, w = match_workspace(row['cwd'], workspaces)
            if alias is None:
                continue
            is_busy = row.get('status') in ('running', 'busy')
            if not is_busy and idle_counts.get((alias, agent_type), 0) >= 3 and (agent_type, sid_uuid) not in candidates:
                continue
            if not is_busy:
                idle_counts[(alias, agent_type)] = idle_counts.get((alias, agent_type), 0) + 1
            raw_title = row.get('name')
            title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
            candidates[(agent_type, sid_uuid)] = {
                'uuid': sid_uuid,
                'agent_type': agent_type,
                'transport': AGENT_TRANSPORTS[agent_type],
                'cwd': str(Path(row['cwd']).resolve()),
                'alias': alias,
                'workspace': dict(w),
                'title': title,
                'route_name': route_names.get((agent_type, sid_uuid)),
                'created_at': optional_iso_timestamp(row.get('created_at')),
                'last_activity_at': optional_iso_timestamp(row.get('updated_at')),
                'observed_at': optional_iso_timestamp(row.get('observed_at')) or observed,
            }
        result = {}
        for (agent_type, sid_uuid), item in candidates.items():
            identity = digest([config['principal'], config['tunnel_id'], 'discovered',
                               item['alias'], agent_type, sid_uuid])
            sid = 'as_' + identity[:32]
            result[sid] = {
                'id': sid,
                'uuid': sid_uuid,
                'alias': item['alias'],
                'agent_type': agent_type,
                'transport': item['transport'],
                'cwd': item['cwd'],
                'workspace': item['workspace'],
                'title': item.get('title'),
                'route_name': item.get('route_name'),
                'route': 'mcp-' + identity[32:48],
                'sender': 'mcp-' + identity[48:64],
                'created_at': item.get('created_at'),
                'last_activity_at': item.get('last_activity_at'),
                'observed_at': item.get('observed_at') or observed,
                'principal': config['principal'],
                'registered': False,
                'discovered': True,
            }
        return result

    def register(self, session, *, offline=False):
        self.check(session, offline=offline)
        w = session['workspace']
        cwd = str(Path(session.get('cwd') or w['cwd']).resolve())
        transport = self.session_transport(session)
        expected = {'project':w['project'], 'name':session['route'], 'cwd':cwd,
                    'transport':transport,'session':session['uuid']}
        sender = dict(project=w['project'], name=session['sender'], cwd=cwd, transport='realtime',session=None)
        rows = self.rpc('routes', project=w['project'])
        for fields in (expected, sender):
            existing = next((r for r in rows if r['name'] == fields['name']), None)
            if existing is not None:
                if any(existing.get(k) != v for k,v in fields.items()):
                    raise RouteBindingRefusal('Route collision')
            else:
                if session.get('pinned') and fields is expected:
                    raise RouteBindingRefusal('Pinned target route missing')
        for fields in (expected, sender):
            if not any(r['name'] == fields['name'] for r in rows):
                try:
                    self.rpc('register', **fields)
                except ValueError as error:
                    if str(error) != REGISTER_CONFLICT_ERROR:
                        raise
                    raise RouteBindingRefusal(REGISTER_CONFLICT_ERROR) from None
        self.verify_routes(session, offline=offline)

    def verify_routes(self, session, allow_missing=False, *, offline=False):
        live = self.check(session, offline=offline)
        cwd = str(Path(session.get('cwd') or session['workspace']['cwd']).resolve())
        transport = self.session_transport(session)
        rows = self.rpc('routes', project=session['workspace']['project'])
        for name, expected_transport, sid in ((session['route'],transport,session['uuid']),
                                              (session['sender'],'realtime',None)):
            row = next((r for r in rows if r['name'] == name), None)
            if row is None and allow_missing and (not session.get('pinned') or name != session['route']):
                continue
            row = row or {}
            if (row.get('transport'),row.get('session'),row.get('cwd')) != (expected_transport,sid,cwd):
                raise RouteBindingRefusal('Route changed')
        return live

    def post(self, op, session):
        if session.get('pinned') or session.get('discovered'):
            self.register(session, offline=True)  # Ensure routes exist before sending.
        else:
            self.verify_routes(session, offline=True)
        transport = self.session_transport(session)
        cwd = str(Path(session.get('cwd') or session['workspace']['cwd']).resolve())
        m = self.rpc('send', project=session['workspace']['project'],sender=session['sender'],
                     recipient=session['route'],body=op['message'],key=op.get('downstream_key',op['key_hash']),
                     mcp_operation_send=True)
        # Validate the frozen broker snapshot before handing it to delivery.
        if (m['route'].get('session'), m['route'].get('transport'), m['route'].get('cwd')) != (
                session['uuid'], transport, cwd):
            raise ValueError('Unexpected message route')
        return m

    def push(self, message, session):
        route = message.get('route', {})
        cwd = str(Path(session.get('cwd') or session['workspace']['cwd']).resolve())
        if (route.get('session'), route.get('transport'), route.get('cwd')) != (
                session['uuid'], self.session_transport(session), cwd):
            raise ValueError('Unexpected message route')
        self.check(session, offline=True, preflight=False)
        return delivery.push_if_peer(self.path, message)

    def push_inbox_reply(self, message):
        # The broker has already authorized the parent and frozen the return route.
        return delivery.push_if_peer(self.path, message)

    def observe(self, mid):
        m = self.rpc('show', id=mid)
        if m.get('id') != mid:
            raise ValueError('Unexpected message identifier')
        replies = self.rpc('wait', id=mid, timeout=0.01)['replies']
        return m, [r for r in replies if r.get('reply_to') == mid and isinstance(r.get('body'),str) and r['body'].strip()]

    def lookup_message_key(self, key):
        return self.rpc('lookup-message-key', key=key)

    def retire_reply(self, mid, parent):
        try:
            reply = self.rpc('show', id=mid)
        except ValueError as error:
            if str(error) == UNKNOWN_MESSAGE:
                return
            raise
        if reply.get('reply_to') != parent:
            raise ValueError('Reply correlation changed')
        if reply.get('state') in ('done','answered','failed'):
            return
        if reply.get('state') not in ('pending','received','in_progress'):
            raise ValueError('Reply delivery remains uncertain')
        self.rpc('resolve', id=mid, state='done', note='MCP result durably captured')


class Engine:
    def __init__(self, config, backend, start=True, *, resume=True):
        validate_workspaces(config['workspaces'])
        pinned_sessions(config)
        if type(config.get('events_enabled', False)) is not bool or (config.get('events_enabled') and not config.get('inbox_enabled')):
            raise ValueError('events_enabled requires inbox_enabled')
        if type(config.get('inbox_enabled', False)) is not bool:
            raise ValueError('inbox_enabled must be a boolean')
        if type(config.get('mcp_2026_enabled', False)) is not bool:
            raise ValueError('mcp_2026_enabled must be a boolean')
        self.config, self.backend = config, backend
        self.principal = config['principal']
        self.scopes = frozenset(config['scopes'])
        if config.get('writes_enabled') is not True or not config.get('principal') or not config.get('tunnel_id'):
            raise ValueError('Explicit owner and write approval configuration required')
        self.root = Path(config['state_dir'])
        if not self.root.is_absolute() or self.root.resolve() != self.root:
            raise ValueError('State directory must be canonical and absolute')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        s = self.root.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o700:
            raise ValueError('Private owner-only state directory required')
        self.lock_fd = private_file(self.root/'worker.lock')
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.lock_fd)
            raise ValueError('A worker already owns this ledger. Stop the corresponding facade before recovery.') from None
        except OSError:
            os.close(self.lock_fd)
            raise
        os.close(private_file(self.root/'ledger.sqlite3'))
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.root/'ledger.sqlite3', check_same_thread=False, isolation_level=None)
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, principal TEXT NOT NULL,
            tool TEXT NOT NULL, key_hash TEXT NOT NULL, payload_hash TEXT NOT NULL, doc TEXT NOT NULL,
            UNIQUE(principal,tool,key_hash));
          CREATE TABLE IF NOT EXISTS owned_sessions (id TEXT PRIMARY KEY, principal TEXT NOT NULL, doc TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        ''')
        try:
            self.db.execute("SELECT json_extract('{}', '$.status')").fetchone()
            self.sqlite_json = True
        except sqlite3.OperationalError as error:
            if str(error) != 'no such function: json_extract':
                raise
            self.sqlite_json = False  # JSON support was optional in SQLite before 3.38.
        binding = digest([config['principal'],config['tunnel_id']])
        self.db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)',('owner_binding',binding))
        if self.db.execute('SELECT value FROM metadata WHERE key=?',('owner_binding',)).fetchone()[0] != binding:
            self.db.close()
            os.close(self.lock_fd)
            raise ValueError('Ledger belongs to a different private tunnel owner')
        self.db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)',('cursor_key',secrets.token_hex(32)))
        self.cursor_key = bytes.fromhex(self.db.execute('SELECT value FROM metadata WHERE key=?',('cursor_key',)).fetchone()[0])
        self.db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)',('ledger_namespace',secrets.token_hex(32)))
        self.ledger_namespace = self.db.execute('SELECT value FROM metadata WHERE key=?',('ledger_namespace',)).fetchone()[0]
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = None
        self.observe_retry_limit, self.observe_retry_base = OBSERVE_RETRY_LIMIT, OBSERVE_RETRY_BASE
        self.reply_watch_fast, self.reply_watch_slow = REPLY_WATCH_FAST, REPLY_WATCH_SLOW
        self.observe_at, self.watch_at = {}, {}  # Volatile schedules; a restart only reads sooner.
        self.observe_intervals = {}
        self.queue_refusals = {}  # Volatile queue diagnostics for operation responses.
        self.events = None
        if resume:
            self.recover()
        if resume and config.get('events_enabled', False):
            if not config.get('inbox_enabled', False):
                raise ValueError('events_enabled requires inbox_enabled')
            from mcp_events import EventService
            try:
                self.events = EventService(self, start=start)
            except BaseException:
                self.db.close()
                os.close(self.lock_fd)
                raise
        if start:
            self.thread = threading.Thread(target=self.run, daemon=True, name='bridge-mcp-worker')
            self.thread.start()

    def close(self):
        worker = getattr(self, '_mcp_stdio_worker', None)
        if worker is not None and worker.is_alive():
            raise RuntimeError('MCP handler is still active; ledger remains owned')
        if self.events is not None:
            self.events.close()
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=WORKER_SHUTDOWN_TIMEOUT)
            if self.thread.is_alive():
                raise RuntimeError('Worker still active; ledger remains locked')
        self.db.close()
        os.close(self.lock_fd)

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK')
                raise

    def rows(self):
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute('SELECT doc FROM operations ORDER BY rowid')]

    def tick_rows(self, cutoff):
        if not self.sqlite_json:
            return self.rows()
        # Keep filtering in SQLite so retained results never reach Python's
        # decoder unless they need cleanup or expiration. No ledger migration.
        with self.lock:
            return [json.loads(doc) for doc, in self.db.execute("""
                SELECT doc FROM operations WHERE
                    json_extract(doc, '$.status') IN ('accepted', 'running')
                    OR (json_extract(doc, '$.status') = 'succeeded'
                        AND json_array_length(doc, '$.pending_reply_cleanup') > 0)
                    OR (json_extract(doc, '$.status') IN ('succeeded', 'failed')
                        AND NOT COALESCE(json_extract(doc, '$.expired'), 0)
                        AND json_extract(doc, '$.finished_epoch') <= ?)
                    OR (json_extract(doc, '$.status') IN ('unknown', 'failed')
                        AND json_extract(doc, '$.kind') = 'message_send'
                        AND COALESCE(json_extract(doc, '$.backend_id'), '') <> ''
                        AND COALESCE(json_extract(doc, '$.instance'), '') <> ''
                        AND NOT COALESCE(json_extract(doc, '$.expired'), 0)
                        AND COALESCE(json_extract(doc, '$.reply_watch_closed'), '') = '')
                ORDER BY rowid
            """, (cutoff,))]

    def destination(self, session):
        transport = (self.backend.session_transport(session) if hasattr(self.backend, 'session_transport')
                     else session.get('transport', AGENT_TRANSPORTS.get(session.get('agent_type', 'claude'))))
        return {'uuid': session['uuid'], 'transport': transport}

    def operation_destination(self, op):
        if op.get('destination'):
            return op['destination']
        if op['status'] != 'accepted':
            # A current implicit grant cannot prove a legacy write's original
            # transport. Its route may have changed since that write began.
            return None
        try:
            # Queued legacy work has not attempted any external effect yet.
            return self.destination(self.session(op['agent_session_id'], op['principal']))
        except Exception:
            return None  # An unidentifiable legacy intent cannot safely be bypassed.

    def blocked(self, ops, destination, queued=False):
        for other in ops:
            if other['kind'] != 'message_send':
                continue
            delivered = (other.get('stage') == 'observing' and other.get('backend_id')
                         and other.get('backend_message_state') in ('submitted','received','in_progress','answered','done'))
            # Unknown *results* after confirmed submission do not reserve a write slot.
            # Incomplete/uncertain writes and unidentifiable legacy records still do.
            unsafe = (other['status'] == 'unknown' and not delivered) or (queued and (
                other['status'] == 'accepted' or (other['status'] == 'running' and not delivered)))
            if unsafe and self.operation_destination(other) in (None, destination):
                return True
        return False

    def save(self, op):
        op['updated_at'] = max(op['updated_at'], stamp())
        if op['status'] in ('succeeded','failed'):
            op.setdefault('finished_epoch',time.time())
        self.db.execute('UPDATE operations SET doc=? WHERE id=?',(json.dumps(op),op['operation_id']))

    def update(self, op, **fields):
        with self.transaction():
            op.update(fields)
            self.save(op)

    def session(self, sid, principal):
        if principal == self.principal and sid in pinned_sessions(self.config):
            return pinned_sessions(self.config)[sid]
        with self.lock:
            row = self.db.execute('SELECT doc FROM owned_sessions WHERE id=? AND principal=?',(sid,principal)).fetchone()
        if row is not None:
            return json.loads(row[0])
        if principal == self.principal and hasattr(self.backend, 'discover'):
            discovered = self.backend.discover(self.config).get(sid)
            if discovered is not None:
                discovered = dict(discovered, principal=principal)
                return discovered
        raise Fault('NOT_FOUND')

    def operation(self, oid, principal):
        with self.lock:
            row = self.db.execute('SELECT doc FROM operations WHERE id=? AND principal=?',(oid,principal)).fetchone()
        if row is None:
            raise Fault('NOT_FOUND')
        op = json.loads(row[0])
        if op.get('expired'):
            raise Fault('OPERATION_EXPIRED')
        return op

    def authorized(self, name, principal):
        if (principal != self.principal or SCOPES.get(name) not in self.scopes
                or (name in INBOX_TOOLS and not self.config.get('inbox_enabled', False))):
            raise Fault('NOT_AUTHORIZED')

    def tools(self):
        return [t for t in TOOLS if SCOPES[t['name']] in self.scopes
                and (t['name'] not in INBOX_TOOLS or self.config.get('inbox_enabled', False))]

    def validate(self, name, args):
        if not isinstance(args, dict):
            raise Fault('INVALID_ARGUMENT')
        schema = next(t['inputSchema'] for t in TOOLS if t['name']==name)
        if set(args)-set(schema['properties']) or set(schema.get('required',[]))-set(args):
            raise Fault('INVALID_ARGUMENT')
        for k,v in args.items():
            p = schema['properties'][k]
            if p['type'] == 'integer':
                valid = type(v) is int and p['minimum'] <= v <= p['maximum']
            else:
                valid = isinstance(v,str) and p.get('minLength',0) <= len(v) <= p.get('maxLength',100000)
                if valid and 'pattern' in p:
                    valid = re.fullmatch(p['pattern'],v) is not None
                if valid and 'enum' in p:
                    valid = v in p['enum']
            if valid and k == 'model':
                try:
                    v.encode('utf-8')
                except UnicodeEncodeError:
                    valid = False
            if not valid:
                raise Fault('INVALID_ARGUMENT')
        if 'message' in args:
            try:
                valid = args['message'].strip() and len(args['message'].encode('utf-8')) <= 32768
            except UnicodeEncodeError:
                valid = False
            if not valid:
                raise Fault('INVALID_ARGUMENT')

    def call(self, name, args, principal=None):
        principal = self.principal if principal is None else principal
        try:
            self.authorized(name,principal)
            self.validate(name,args)
            if name in ('bridge_session_create','bridge_session_reopen','bridge_message_send'):
                data = self.accept(name,args,principal)
            elif name == 'bridge_sessions_list':
                data = self.list_sessions(args,principal)
            elif name == 'bridge_models_list':
                data = self.models_list(args)
            elif name == 'bridge_usage_get':
                data = self.usage(args)
            elif name == 'bridge_operation_get':
                data = self.get(args,principal)
            elif name in INBOX_TOOLS:
                data = self.inbox(name, args, principal)
            else:
                raise Fault('INVALID_ARGUMENT')
            return {'ok':True,'data':data}
        except Fault as e:
            return {'ok':False,'error':e.payload}
        except (sqlite3.Error, OSError):
            return {'ok':False,'error':Fault('CAPACITY_EXCEEDED').payload}
        except Exception:
            return {'ok':False,'error':Fault('INTERNAL_ERROR').payload}

    def accepted(self, op, replayed):
        result = {k:op[k] for k in ('operation_id','kind','accepted_at')}
        result['replayed'] = replayed
        if op['message_request_id']:
            result['message_request_id'] = op['message_request_id']
        return result

    def creation_workspace(self, args):
        workspace = self.config['workspaces'].get(args['workspace_alias'])
        if workspace is None:
            raise Fault('WORKSPACE_NOT_ALLOWED')
        agent_type = args.get('agent_type') or workspace.get('agent_type', 'claude')
        if agent_type not in AGENT_TYPES:
            raise Fault('INVALID_ARGUMENT')
        return workspace, agent_type

    def models_list(self, args):
        workspace, agent_type = self.creation_workspace(args)
        self.allowed({'alias':args['workspace_alias'], 'workspace':workspace})
        effective_workspace = dict(workspace, agent_type=agent_type,
                                   host=creation_host(workspace, agent_type))
        try:
            options = self.backend.models_list(effective_workspace, agent_type)
        except models.ModelSelectionError:
            raise Fault('MODEL_UNAVAILABLE') from None
        return {'workspace_alias':args['workspace_alias'], 'agent_type':agent_type,
                'supports_model_selection':options['supports_model_selection'],
                'default_model':options['default_model'], 'models':options['models']}

    def usage(self, args):
        try:
            return self.backend.usage(args.get('provider', 'all'))
        except Exception:  # Never a path or stored content in a tool result.
            raise Fault('BACKEND_UNAVAILABLE', 'The stored usage samples could not be read') from None

    def accept(self, tool, args, principal):
        creating = tool == 'bridge_session_create'
        reopening = tool == 'bridge_session_reopen'
        if creating:
            workspace, agent_type = self.creation_workspace(args)
            payload = {'contract_version':'0.1.0','workspace_alias':args['workspace_alias'],'agent_type':agent_type}
            if 'model' in args:
                if agent_type == 'claude':
                    raise Fault('UNSUPPORTED_MODEL_SELECTION')
                payload['model'] = args['model']
        else:
            session = (self.reopen_target(args['agent_session_id'], principal) if reopening
                       else self.session(args['agent_session_id'], principal))
            self.allowed(session)
            payload = {'contract_version':'0.1.0','agent_session_id':args['agent_session_id']}
            if reopening:
                payload.update({field: args[field] for field in ('title', 'timeout') if field in args})
            else:
                payload['message'] = args['message']
        key_hash = digest([principal,tool,args['idempotency_key']])
        payload_hash = digest(payload)
        with self.transaction():
            row = self.db.execute('SELECT doc,payload_hash FROM operations WHERE principal=? AND tool=? AND key_hash=?',
                                   (principal,tool,key_hash)).fetchone()
            if row:
                if row[1] != payload_hash:
                    raise Fault('IDEMPOTENCY_CONFLICT')
                op = json.loads(row[0])
                if op.get('expired'):
                    raise Fault('IDEMPOTENCY_EXPIRED')
                return self.accepted(op, True)
            if self.stop.is_set():
                raise Fault('BACKEND_UNAVAILABLE')
            ops = self.rows()
            destination = self.destination(session) if not creating else None
            if not creating and self.blocked(ops, destination, queued=reopening):
                raise Fault('SESSION_BUSY')
            if sum(o['status'] in ACTIVE for o in ops) >= 64 or (self.root/'ledger.sqlite3').stat().st_size >= 64*1024*1024:
                raise Fault('CAPACITY_EXCEEDED')
            try:
                self.backend.instance()
                if not creating and not reopening:
                    target = dict(session, transport=destination['transport'],
                                  agent_type=TRANSPORT_AGENTS[destination['transport']], explicit_type=True)
                    if not (session.get('registered') or session.get('discovered')):
                        raise ValueError('Unavailable dedicated session')
                    self.require_send_availability(target)
            except RouteBindingRefusal:
                raise Fault('BACKEND_UNAVAILABLE', ROUTE_CHANGED_MESSAGE) from None
            except (codex_queue.QueueUnavailable, SendUnavailable) as error:
                raise Fault('BACKEND_UNAVAILABLE', str(error)) from None
            except Exception:
                raise Fault('BACKEND_UNAVAILABLE') from None
            if not creating and not reopening and session.get('discovered'):
                self.db.execute('INSERT OR IGNORE INTO owned_sessions VALUES (?,?,?)',
                                (session['id'], principal, json.dumps(session)))
            when = stamp()
            op = {'operation_id':opaque('op_'),'kind':tool.removeprefix('bridge_'),
                  'status':'accepted','accepted_at':when,'updated_at':when,'accepted_epoch':time.time(),
                  'agent_session_id':None if creating else args['agent_session_id'],
                  'message_request_id':None if creating or reopening else opaque('msg_'),'backend_message_state':None,
                  'result':None,'failure':None,'stage':'queued','principal':principal,'key_hash':key_hash,
                  'instance':None,'backend_id':None,
                  'downstream_key':digest([self.ledger_namespace,key_hash])}
            if creating:
                op.update(alias=args['workspace_alias'],workspace=dict(workspace),agent_type=agent_type)
                if 'model' in payload:
                    op['model'] = payload['model']
            elif reopening:
                op.update(destination=destination, reopen_options={
                    field: payload[field] for field in ('title', 'timeout') if field in payload})
            else:
                op['message'] = args['message']
                op['destination'] = destination
            self.db.execute('INSERT INTO operations VALUES (?,?,?,?,?,?)',
                            (op['operation_id'],principal,tool,key_hash,payload_hash,json.dumps(op)))
        self.wake.set()
        return self.accepted(op,False)

    def reopen_target(self, sid, principal):
        with self.lock:
            row = self.db.execute('SELECT doc FROM owned_sessions WHERE id=? AND principal=?',
                                  (sid, principal)).fetchone()
        if row is None:
            raise Fault('NOT_FOUND', 'Reopen requires a dedicated session owned by this connection')
        session = json.loads(row[0])
        if session.get('pinned') or session.get('discovered'):
            raise Fault('NOT_AUTHORIZED', 'Reopen requires a dedicated session owned by this connection')
        agent_type = session.get('agent_type', 'claude')
        transport = session.get('transport', agent_type)
        if agent_type not in ('codex', 'agy') or transport != agent_type:
            raise Fault('INVALID_ARGUMENT', 'Reopen Claude sessions with the local bridge CLI')
        return session

    def allowed(self, session):
        if session.get('pinned'):
            if pinned_sessions(self.config).get(session['id']) != session:
                raise Fault('NOT_AUTHORIZED')
            return
        # An alias bound to a different route cannot retarget a previously accepted operation.
        if self.config['workspaces'].get(session['alias']) != session['workspace']:
            raise Fault('WORKSPACE_NOT_ALLOWED')
        validate_workspaces({session['alias']:session['workspace']})
        if session.get('cwd'):
            alias, _ = match_workspace(session['cwd'], {session['alias']: session['workspace']})
            if alias != session['alias']:
                raise Fault('WORKSPACE_NOT_ALLOWED')

    def fail(self, op, code='DELIVERY_UNKNOWN', unknown=True, error=None, message=None, **fields):
        failure = Fault(code, message).payload
        failure['operation_id'] = op['operation_id']
        if error is not None:
            fields['error'] = error
        self.update(op,status='unknown' if unknown else 'failed',failure=failure,result=None,
                    closed_epoch=time.time(),**fields)

    def require_send_availability(self, session):
        check = getattr(self.backend, 'require_send_availability', None)
        if check is not None:
            check(session)
        elif self.backend.availability(session) not in ('ready', 'busy'):
            raise Fault('BACKEND_UNAVAILABLE')

    def fail_queue(self, op, error):
        with self.lock:
            self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False, message=error.summary)
            if str(error) != error.summary:
                if len(self.queue_refusals) >= 64:
                    del self.queue_refusals[next(iter(self.queue_refusals))]
                self.queue_refusals[op['operation_id']] = str(error)

    def recover(self):
        for op in self.rows():
            if op['status'] == 'running':
                # Known IDs may be observed; no create/post/push call is replayed.
                if op['kind'] == 'message_send' and op['backend_id']:
                    # Durable, so a read retried on a later tick keeps the recovery rule.
                    self.update(op, recovered=True)
                    self.observe(op,notify_events=False)
                else:
                    self.fail(op)

    def run(self):
        while not self.stop.is_set():
            self.tick()
            self.wake.wait(.2)
            self.wake.clear()

    def tick(self):
        cutoff = time.time() - RETENTION
        for op in self.tick_rows(cutoff):
            if self.stop.is_set():
                return
            try:
                if op['status']=='accepted':
                    self.dispatch(op)
                elif op['status']=='running' and op['kind']=='message_send':
                    if time.monotonic() >= self.observe_at.get(op['operation_id'],0):
                        self.observe(op)
                elif op['status']=='succeeded' and op.get('pending_reply_cleanup'):
                    self.cleanup_replies(op)
                elif op['status'] in ('succeeded','failed') and not op.get('expired') and op.get('finished_epoch',float('inf')) <= cutoff:
                    self.update(op,expired=True,message=None,result=None,text=None)
                elif op['status'] in ('unknown','failed') and self.reply_watch_due(op):
                    self.watch_reply(op)
            except Exception as error:
                # Persist conservatively; if disk fails, stop the worker without further effects.
                # Dispatch can raise provider diagnostics, so only the class is recorded here.
                try:
                    self.fail(op,error=describe(error,message=False))
                except Exception:
                    self.stop.set()
                    return

    def dispatch(self, op):
        if op['kind'] == 'session_reopen':
            self.dispatch_reopen(op)
            return
        try:
            instance = self.backend.instance()
            if op['kind']=='session_create':
                self.allowed({'alias':op['alias'],'workspace':op['workspace']})
            else:
                session = self.session(op['agent_session_id'],op['principal'])
                self.allowed(session)
                destination = self.destination(session)
                if op.get('destination', destination) != destination:
                    raise RouteBindingRefusal('Effective destination changed')
                # Keep the accepted effective provider fixed through availability,
                # route checks, broker post, returned-route validation and push.
                session = dict(session, transport=destination['transport'],
                               agent_type=TRANSPORT_AGENTS[destination['transport']], explicit_type=True)
                earlier = []
                for other in self.rows():
                    if other['operation_id'] == op['operation_id']:
                        break
                    earlier.append(other)
                if self.blocked(earlier, destination, queued=True):
                    return  # Still unattempted: never write past an ambiguous intent.
                self.require_send_availability(session)
        except RouteBindingRefusal:
            self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False, message=ROUTE_CHANGED_MESSAGE)
            return
        except codex_queue.QueueUnavailable as error:
            self.fail_queue(op, error)
            return
        except SendUnavailable as error:
            self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False, message=str(error))
            return
        except Exception:
            self.fail(op,'BACKEND_UNAVAILABLE',unknown=False)
            return
        if op['kind']=='session_create':
            # All facade ledgers on this host share one creation lock. Nonblocking: leave queued.
            fd = private_file(Path(tempfile.gettempdir())/f'agent-bridge-mcp-create-{os.getuid()}.lock')
            try:
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                self.update(op,status='running',stage='create_intent',instance=instance)
                agent_type = op.get('agent_type') or op['workspace'].get('agent_type', 'claude')
                create_ws = dict(op['workspace'], agent_type=agent_type) if agent_type != op['workspace'].get('agent_type', 'claude') else op['workspace']
                if 'model' in op:
                    create_ws = dict(create_ws, model=op['model'])
                try:
                    sid = self.backend.create(create_ws)
                except ModelSelectionRefusal:
                    self.fail(op, 'MODEL_UNAVAILABLE', unknown=False)
                    return
                except models.OpenLocked as error:
                    self.fail(op, 'NOT_AUTHORIZED', unknown=False, message=error.summary)
                    return
                self.update(op,stage='created',backend_session=sid)
                session = {'id':opaque('as_'),'uuid':sid,'alias':op['alias'],'workspace':op['workspace'],
                           'agent_type':agent_type,'transport':AGENT_TRANSPORTS[agent_type],
                           'route':'mcp-'+secrets.token_hex(16),'sender':'mcp-'+secrets.token_hex(16),
                           'created_at':stamp(),'last_activity_at':stamp(),'principal':op['principal'],'registered':False}
                with self.transaction():
                    self.db.execute('INSERT INTO owned_sessions VALUES (?,?,?)',(session['id'],op['principal'],json.dumps(session)))
                    op.update(agent_session_id=session['id'],stage='register_intent')
                    self.save(op)
                self.backend.register(session)
                self.registered(op,session)
            finally:
                os.close(fd)
        else:
            cwd = str(Path(session.get('cwd') or session['workspace']['cwd']).resolve())
            self.update(op,status='running',stage='post_intent',instance=instance,destination=destination,
                        post_cwd=cwd)
            try:
                message = self.backend.post(op,session)
            except RouteBindingRefusal:
                self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False, message=ROUTE_CHANGED_MESSAGE)
                return
            except codex_queue.QueueUnavailable as error:
                self.fail_queue(op, error)
                return
            except SendUnavailable as error:
                self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False, message=str(error))
                return
            except ValueError as error:
                # Only these exact broker admission refusals prove no post took
                # place. Disconnects, timeouts and other errors remain ambiguous.
                if str(error) == CLOSING_ROUTE_ERROR:
                    detail = CLOSING_ROUTE_ERROR
                elif str(error) in MESSAGE_CAPACITY_ERRORS:
                    detail = CAPACITY_FAILURE_MESSAGE
                else:
                    raise
                self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False, message=detail)
                return
            self.update(op,stage='posted',backend_id=message['id'],backend_message_state=message['state'])
            if self.backend.instance() != instance:
                self.fail(op)
                return
            self.update(op,stage='push_intent')
            try:
                message = self.backend.push(message,session)
            except delivery.PushFailed as e:
                # A recorded pre-send failure is definite; uncertain stays blocked.
                m = e.message
                self.update(op,backend_message_state=m['state'])
                if isinstance(e, delivery.QueuePushFailed) and m['state'] == 'pending':
                    self.fail_queue(op, e)
                    return
                detail = delivery.codex_prewrite_detail(m)
                wake = m.get('wake', {}).get('state')
                if m['state'] == 'pending' and wake in ('failed', 'uncertain', 'unsupported'):
                    detail = f'Claude Desktop wake {wake}. Message was not delivered.'
                if detail is not None or m['state'] == 'pending':
                    self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False, message=detail)
                else:
                    self.fail(op)
                return
            self.update(op,stage='observing',backend_message_state=message['state'])
            with self.transaction():
                session['last_activity_at'] = stamp()
                session['registered'] = True
                self.db.execute('UPDATE owned_sessions SET doc=? WHERE id=?',(json.dumps(session),session['id']))
            self.observe(op)

    def dispatch_reopen(self, op):
        try:
            session = self.reopen_target(op['agent_session_id'], op['principal'])
            self.allowed(session)
            if self.destination(session) != op['destination']:
                raise Fault('NOT_AUTHORIZED')
            if self.blocked(self.rows(), op['destination'], queued=True):
                raise Fault('SESSION_BUSY')
            instance = self.backend.instance()
            self.update(op, status='running', stage='reopen_intent', instance=instance)
            result = self.backend.reopen(session, **op['reopen_options'])
        except Fault as error:
            self.fail(op, error.payload['code'], unknown=False, message=error.payload['message'])
            return
        if result.get('registered'):
            self.registered(op, session, result_type='session_reopened')
            return
        if result['stage'] == 'desktop_resume_required':
            message = ('Codex saved state was restored. Ask the local operator to reload Desktop '
                       'if the exact restored thread is not visible, then register the route. '
                       'If the first message stays queued under "Queue paused because the turn '
                       'was interrupted", press Resume once in that thread.')
        elif result['restored']:
            message = result['error'] + ' The session was restored. Ask the local operator to verify and register the route.'
        elif result['uncertain']:
            message = result['error'] + ' Ask the local operator to inspect the native archive status before retrying.'
        else:
            message = result['error']
        self.fail(op, 'BACKEND_UNAVAILABLE', unknown=result['uncertain'], message=message)

    def registered(self, op, session, *, result_type='session_created'):
        with self.transaction():
            session['registered'] = True
            self.db.execute('UPDATE owned_sessions SET doc=? WHERE id=?',(json.dumps(session),session['id']))
            op.update(stage='registered',status='succeeded',failure=None,
                      result={'type':result_type,'agent_session_id':session['id']})
            self.save(op)

    def recover_registration(self, oid):
        # Explicit operator action, never remote or automatic. Only rebind a known exact UUID.
        op = self.operation(oid,self.principal)
        if op['kind']!='session_create' or op['status']!='unknown' or not op.get('backend_session'):
            raise Fault('INVALID_ARGUMENT')
        if not op['agent_session_id']:
            self.allowed({'alias':op['alias'],'workspace':op['workspace']})
            agent_type = op.get('agent_type') or op['workspace'].get('agent_type', 'claude')
            session = {'id':opaque('as_'),'uuid':op['backend_session'],'alias':op['alias'],'workspace':op['workspace'],
                       'agent_type':agent_type,'transport':AGENT_TRANSPORTS[agent_type],
                       'route':'mcp-'+secrets.token_hex(16),'sender':'mcp-'+secrets.token_hex(16),
                       'created_at':stamp(),'last_activity_at':stamp(),'principal':op['principal'],'registered':False}
            with self.transaction():
                self.db.execute('INSERT INTO owned_sessions VALUES (?,?,?)',(session['id'],op['principal'],json.dumps(session)))
                op['agent_session_id'] = session['id']
                self.save(op)
        session = self.session(op['agent_session_id'],self.principal)
        self.allowed(session)
        if session['uuid'] != op['backend_session']:
            raise Fault('INVALID_ARGUMENT')
        self.backend.register(session)
        self.registered(op,session)
        return self.get({'operation_id':oid},self.principal)

    def recover_message_send(self, oid):
        op = self.operation(oid, self.principal)
        if (op['kind'] != 'message_send' or op['status'] != 'unknown'
                or op['stage'] != 'post_intent' or op.get('backend_id') is not None):
            raise Fault('INVALID_ARGUMENT', 'Expected an unknown message send at post_intent without a broker ID.')
        try:
            lookup = self.backend.lookup_message_key(op.get('downstream_key', op['key_hash']))
            instance, message = lookup['instance'], lookup['message']
            if (not isinstance(instance, str) or not instance
                    or (message is not None and not isinstance(message, dict))):
                raise ValueError('Invalid broker lookup result')
        except (OSError, ValueError, TypeError, KeyError):
            raise Fault('BACKEND_UNAVAILABLE', 'Could not look up the message on the local broker.') from None
        if message is None:
            self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False,
                      message='No retained broker message for this send key.')
        else:
            destination = op.get('destination') or {}
            cwd = op.get('post_cwd')
            if cwd is None:  # Older intents store the destination identity but not the path.
                session = self.session(op['agent_session_id'], self.principal)
                self.allowed(session)
                if session['uuid'] != destination.get('uuid'):
                    raise Fault('INVALID_ARGUMENT', 'The original destination cannot be verified.')
                cwd = str(Path(session.get('cwd') or session['workspace']['cwd']).resolve())
            route = message.get('route')
            mid, state = message.get('id'), message.get('state')
            if (not isinstance(route, dict) or not destination.get('uuid') or not destination.get('transport')
                    or (route.get('session'), route.get('transport'), route.get('cwd'))
                    != (destination['uuid'], destination['transport'], cwd)
                    or message.get('body') != op['message'] or not isinstance(mid, str) or not mid
                    or not isinstance(state, str) or state not in STATES):
                raise Fault('INVALID_ARGUMENT', 'The broker message does not match the recorded destination and body.')
            # Resume through startup observation after the operator restarts the facade.
            self.update(op, status='running', stage='observing', instance=instance, backend_id=mid,
                        backend_message_state=state, failure=None, recovered=True, observe_errors=0)
        return self.get({'operation_id': oid}, self.principal)

    def observe(self, op, notify_events=True):
        oid = op['operation_id']
        try:
            same = False
            try:
                # Read-only broker calls. A failure here says nothing about the message.
                same = self.backend.instance()==op['instance']
                if same:
                    message,replies = self.backend.observe(op['backend_id'])
                    if not isinstance(message, dict) or message.get('id') != op['backend_id']:
                        raise ValueError('Unexpected message identifier')
                    state = message['state']
                    if state not in STATES:
                        raise ValueError('Unknown message state')
            except Exception as error:
                if (same and isinstance(error, ValueError) and str(error) == UNKNOWN_MESSAGE
                        and op.get('stage') == 'observing'
                        and op.get('backend_message_state') in ('submitted', 'received', 'in_progress', 'answered', 'done')):
                    # A restart between the initial epoch check and missing
                    # read is still ambiguous, including an unreadable recheck.
                    try:
                        still_same = self.backend.instance() == op['instance']
                    except Exception:
                        still_same = False
                    if still_same:
                        self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False, message=MESSAGE_NOT_RETAINED_MESSAGE)
                    else:
                        self.fail(op)
                    return
                self.observe_error(op,error)
                return
            if not same:
                self.fail(op)
                return
            changed = op.get('backend_message_state') != state or op.get('observe_errors', 0) != 0
            if changed:
                self.update(op,backend_message_state=state,observe_errors=0)
            if self.settle(op,replies,parent=message,notify_events=notify_events):
                return
            if state == 'answered':
                # Answered proves that a correlated reply once existed. Losing
                # that result must release the target; the late watch may still
                # settle another retained reply without any resend.
                self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False, message=REPLY_NOT_RETAINED_MESSAGE)
            elif state == 'failed':
                self.fail(op, 'BACKEND_UNAVAILABLE', unknown=False,
                          message=delivery.codex_prewrite_detail(message))
            elif state=='uncertain' or (op.get('recovered') and state in ('pending','dispatching')):
                self.fail(op)
            else:
                interval = OBSERVE_INTERVAL if changed else min(
                    OBSERVE_INTERVAL_MAX, 2 * self.observe_intervals.get(oid, OBSERVE_INTERVAL / 2))
                self.observe_intervals[oid] = interval
                self.observe_at[oid] = time.monotonic() + interval
        except Exception as error:
            self.fail(op,error=describe(error))
        finally:
            if op['status'] != 'running':
                self.observe_at.pop(oid, None)
                self.observe_intervals.pop(oid, None)

    def observe_error(self, op, error):
        # The message is known and nothing is re-sent, so reading again is safe. Bounded:
        # after the limit the operation closes as unknown and the reply watch takes over.
        count = op.get('observe_errors',0)+1
        if count >= self.observe_retry_limit:
            self.fail(op,error=describe(error),observe_errors=count)
            return
        self.update(op,observe_errors=count,error=describe(error))
        self.observe_at[op['operation_id']] = time.monotonic()+self.observe_retry_base*2**(count-1)

    def settle(self, op, replies, late=False, parent=None, notify_events=True):
        replies = [r for r in replies if r.get('reply_to') == op['backend_id'] and isinstance(r.get('body'),str) and r['body'].strip()]
        if not replies:
            return False
        text = '\n\n'.join(r['body'] for r in sorted(replies,key=lambda r:(r['created'],r['id'])))
        if len(text.encode()) > MAX_RESULT:
            if late:
                self.update(op,reply_watch_closed='result_too_large')
            else:
                self.fail(op,'CAPACITY_EXCEEDED',False)
            return True
        fields = {}
        if late:
            # Retention runs from the success, not from the earlier failure.
            fields = {'settled_after':{'status':op['status'],'code':op['failure']['code']},'failure':None,
                      'finished_epoch':time.time()}
        self.update(op,status='succeeded',stage='complete',text=text,result={'type':'message_result'},
                    pending_reply_cleanup=[r['id'] for r in replies],**fields)
        # The result is committed before notifying Events. Only a live watch can
        # supply the other half of this volatile rendezvous; recovery and cleanup
        # never synthesize notifications. Notification failure cannot undo success.
        if notify_events:
            try:
                if self.events is not None:
                    self.events.result_ready(op,parent,replies)
            except Exception:
                pass
        self.cleanup_replies(op)
        return True

    def reply_watch_due(self, op):
        return (op['kind']=='message_send' and op.get('backend_id') and op.get('instance')
                and not op.get('expired') and not op.get('reply_watch_closed')
                and time.monotonic() >= self.watch_at.get(op['operation_id'],0))

    def watch_reply(self, op):
        # A correlated reply proves the known message was delivered, whatever closed the
        # operation (issue #134). Read-only: no post, push or resend, and never a new state
        # other than succeeded.
        closed = op.get('closed_epoch')
        recent = closed is not None and time.time()-closed < REPLY_WATCH_WINDOW
        self.watch_at[op['operation_id']] = time.monotonic()+(self.reply_watch_fast if recent else self.reply_watch_slow)
        try:
            if self.backend.instance()!=op['instance']:
                self.update(op,reply_watch_closed='instance_changed')
                return
            parent,replies = self.backend.observe(op['backend_id'])
            self.settle(op,replies,late=True,parent=parent)
        except ValueError as error:
            if str(error)==UNKNOWN_MESSAGE:
                self.update(op,reply_watch_closed='message_unknown')
        except Exception:
            # Leave the closed operation exactly as it was and read again later.
            return

    def cleanup_replies(self, op):
        # Only after the result commit. Cleanup retries never replay message effects.
        try:
            if self.backend.instance() != op['instance']:
                self.update(op,pending_reply_cleanup=[])
                return
            remaining = list(op.get('pending_reply_cleanup',[]))
            for mid in list(remaining):
                self.backend.retire_reply(mid,op['backend_id'])
                remaining.remove(mid)
                self.update(op,pending_reply_cleanup=list(remaining))
        except Exception:
            # Keep durable success and remaining IDs through outages or lost resolve replies.
            return

    def cursor(self, principal, kind, obj, offset):
        payload = json.dumps([principal,kind,obj,offset,int(time.time())+3600],separators=(',',':')).encode()
        return base64.urlsafe_b64encode(payload+hmac.digest(self.cursor_key,payload,'sha256')).decode().rstrip('=')

    def offset(self, token, principal, kind, obj):
        try:
            data = base64.urlsafe_b64decode(token+'='*(-len(token)%4))
            raw,signature = data[:-32],data[-32:]
            if not hmac.compare_digest(signature,hmac.digest(self.cursor_key,raw,'sha256')):
                raise ValueError()
            p,k,o,offset,expiry = json.loads(raw)
            if (p,k,o)!=(principal,kind,obj) or expiry < time.time():
                raise ValueError()
            return offset
        except Exception:
            raise Fault('INVALID_ARGUMENT') from None

    def list_sessions(self, args, principal):
        last = self.offset(args['cursor'],principal,'sessions','') if 'cursor' in args else ''
        limit = args.get('limit', 20)
        with self.lock:
            rows = self.db.execute('SELECT doc FROM owned_sessions WHERE principal=? ORDER BY id',
                                    (principal,)).fetchall()
        all_sessions = [json.loads(r[0]) for r in rows]
        seen_ids = {s['id'] for s in all_sessions}
        seen_uuids = {s['uuid'] for s in all_sessions}
        pinned_by_uuid = {}
        discovered_by_uuid = {}
        if principal == self.principal:
            pinned = pinned_sessions(self.config)
            pinned_by_uuid = {p['uuid']: p for p in pinned.values()}
            for s in pinned.values():
                if s['id'] not in seen_ids and s['uuid'] not in seen_uuids:
                    all_sessions.append(s)
                    seen_ids.add(s['id'])
                    seen_uuids.add(s['uuid'])
            if hasattr(self.backend, 'discover'):
                discovered = self.backend.discover(self.config)
                discovered_by_uuid = {d['uuid']: d for d in discovered.values()}
                for s in discovered.values():
                    if s['id'] not in seen_ids and s['uuid'] not in seen_uuids:
                        all_sessions.append(s)
                        seen_ids.add(s['id'])
                        seen_uuids.add(s['uuid'])
        owned = [s for s in all_sessions if s['id'] > last]
        owned.sort(key=lambda s:s['id'])
        more = len(owned)>limit
        owned = owned[:limit]
        result = []
        ops = self.rows()
        observed_now = stamp()
        for s in owned:
            try:
                self.allowed(s)
                if not (s.get('registered') or s.get('discovered')):
                    raise Fault('BACKEND_UNAVAILABLE')
                state = 'busy' if any(o['agent_session_id']==s['id'] and o['status'] in ACTIVE for o in ops) else self.backend.availability(s)
            except Exception:
                state = 'unavailable'
            agent_type = self.backend.session_agent_type(s) if hasattr(self.backend, 'session_agent_type') else s.get('agent_type', 'claude')
            if agent_type not in AGENT_TYPES:
                agent_type = 'claude'
            disc = discovered_by_uuid.get(s.get('uuid'))
            pin = pinned_by_uuid.get(s.get('uuid'))
            title = s.get('title') or (disc.get('title') if disc else None)
            if not title and hasattr(self.backend, 'check'):
                try:
                    peer_name = self.backend.check(s).get('name')
                    if isinstance(peer_name, str) and peer_name.strip():
                        title = peer_name.strip()
                except Exception:
                    pass
            route_name = (
                s.get('route_name')
                or (s.get('route') if s.get('pinned') else None)
                or (pin.get('route') if pin else None)
                or (disc.get('route_name') if disc else None)
            )
            if not route_name and isinstance(s.get('route'), str) and s['route'].strip() and not s['route'].startswith('mcp-'):
                route_name = s['route'].strip()
            created_at = s.get('created_at') if s.get('created_at') is not None else (disc.get('created_at') if disc else None)
            last_activity_at = s.get('last_activity_at') if s.get('last_activity_at') is not None else (disc.get('last_activity_at') if disc else None)
            observed_at = (disc.get('observed_at') if disc else None) or s.get('observed_at') or observed_now
            result.append({'agent_session_id':s['id'],'agent_type':agent_type,'workspace_alias':s['alias'],
                           'title':title,'route_name':route_name,
                           'state':state,'created_at':created_at,'last_activity_at':last_activity_at,
                           'observed_at':observed_at})
        return {'sessions':result,'has_more':more,'next_cursor':self.cursor(principal,'sessions','',owned[-1]['id']) if more else None}

    def get(self, args, principal):
        deadline = time.monotonic()+args.get('wait_ms',0)/1000
        while True:
            op = self.operation(args['operation_id'],principal)
            if 'cursor' in args or op['status'] not in ('accepted','running') or time.monotonic()>=deadline:
                break
            time.sleep(min(.02,max(0,deadline-time.monotonic())))
        output = {k:op[k] for k in ('operation_id','kind','status','accepted_at','updated_at','agent_session_id',
                                   'message_request_id','backend_message_state','result','failure')}
        with self.lock:
            detail = self.queue_refusals.get(op['operation_id'])
        if detail and output['failure']:
            output['failure']['message'] = detail
        if 'cursor' in args and not (op['status']=='succeeded' and op['kind']=='message_send'):
            raise Fault('INVALID_ARGUMENT')
        if op['status']=='succeeded' and op['kind']=='message_send':
            offset = self.offset(args['cursor'],principal,'result',op['operation_id']) if 'cursor' in args else 0
            end = offset+args.get('max_chars',8000)
            text = op['text']
            more = end<len(text)
            output['result'] = {'type':'message_result','text':text[offset:end],'has_more':more,
                                'next_cursor':self.cursor(principal,'result',op['operation_id'],end) if more else None}
        return output


    def inbox_binding(self, principal):
        return digest([principal, self.config['tunnel_id'], self.ledger_namespace])

    def inbox_policy(self):
        return digest([self.config['workspaces'], self.config.get('pinned_sessions', {})])

    def inbox_sign(self, principal, kind, **fields):
        doc = dict(fields, p=self.inbox_binding(principal), g=self.inbox_policy(), k=kind)
        raw = json.dumps(doc, sort_keys=True, separators=(',', ':')).encode()
        return base64.urlsafe_b64encode(raw + hmac.digest(self.cursor_key, raw, 'sha256')).decode().rstrip('=')

    def inbox_token(self, token, principal, kind):
        try:
            decoded = base64.b64decode(token + '=' * (-len(token) % 4), altchars=b'-_', validate=True)
            raw, signature = decoded[:-32], decoded[-32:]
            if not hmac.compare_digest(signature, hmac.digest(self.cursor_key, raw, 'sha256')):
                raise ValueError()
            doc = json.loads(raw)
            if (doc['p'], doc['g'], doc['k']) != (self.inbox_binding(principal), self.inbox_policy(), kind):
                raise ValueError()
            if doc.get('x', float('inf')) <= time.time():
                raise Fault('CURSOR_EXPIRED')
            return doc
        except Fault:
            raise
        except Exception:
            raise Fault('INVALID_ARGUMENT') from None

    def owned_inbox_sessions(self, principal):
        with self.lock:
            owned = [json.loads(r[0]) for r in self.db.execute(
                'SELECT doc FROM owned_sessions WHERE principal=? ORDER BY id', (principal,))]
        return owned + list(pinned_sessions(self.config).values())

    def adopted_inbox_routes(self, principal, owned):
        """Live realtime, session-less routes the owner configured by project and name prefix.

        Nothing a caller supplies selects a route. One broker routes read per
        configured project; an unreachable broker is BACKEND_UNAVAILABLE."""
        prefixes = inbox_route_prefixes(self.config)
        if principal != self.principal or not prefixes:
            return []
        senders = {(s['workspace']['project'], s['sender']) for s in owned}
        adopted = []
        for project in sorted(prefixes):
            try:
                rows = self.backend.rpc('routes', project=project)
            except Exception:
                raise Fault('BACKEND_UNAVAILABLE') from None
            if not isinstance(rows, list):
                raise Fault('BACKEND_UNAVAILABLE')
            for r in rows:
                if not isinstance(r, dict):
                    continue
                name, cwd = r.get('name'), r.get('cwd')
                if (r.get('project') != project or not isinstance(name, str)
                        or not name.startswith(prefixes[project]) or r.get('transport') != 'realtime'
                        or r.get('session') is not None or not isinstance(cwd, str) or not cwd
                        or (project, name) in senders):
                    continue
                slot = 'ar_' + digest([self.config['principal'], self.config['tunnel_id'],
                                       'adopted', project, name])[:32]
                adopted.append({'slot': slot, 'route': {
                    'project': project, 'name': name, 'cwd': cwd,
                    'transport': 'realtime', 'session': None}})
        return adopted

    def inbox_routes(self, principal, selector=None):
        adopted = None
        if selector is not None and selector.startswith('ar_'):
            # Adopted slots are never ledger sessions; never resolve them as one.
            adopted = [e for e in self.adopted_inbox_routes(principal, self.owned_inbox_sessions(principal))
                       if e['slot'] == selector]
            if not adopted:
                raise Fault('NOT_FOUND')
            owned = []
        elif selector is not None:
            owned = [self.session(selector, principal)]
        else:
            owned = self.owned_inbox_sessions(principal)
        if len(owned) > 64:
            raise Fault('CAPACITY_EXCEEDED')
        if adopted is None:
            adopted = self.adopted_inbox_routes(principal, owned) if selector is None else []
        if len(owned) + len(adopted) > 64:
            raise Fault('CAPACITY_EXCEEDED')
        routes = []
        for session in sorted(owned, key=lambda s: s['id']):
            self.allowed(session)
            if not session.get('registered'):
                continue
            w = session['workspace']
            cwd = str(Path(session.get('cwd') or w['cwd']).resolve())
            routes.append({'slot': session['id'], 'route': {
                'project': w['project'], 'name': session['sender'], 'cwd': cwd,
                'transport': 'realtime', 'session': None}})
        if adopted:
            routes = sorted(routes + adopted, key=lambda entry: entry['slot'])
        if selector is not None and not routes:
            raise Fault('NOT_FOUND')
        return routes

    def inbox_rpc(self, op, principal, routes, instance, **fields):
        try:
            if op == 'inbox_list':
                # Keep existing route/token digests unchanged. Only configured
                # pins may lack a return route before their first send.
                fields['uninitialized_pins'] = list(pinned_sessions(self.config))
            return self.backend.rpc(op, owner=self.inbox_binding(principal),
                context=digest([self.inbox_policy(), routes]), routes=routes, instance=instance, **fields)
        except ValueError as error:
            code = str(error)
            known = {'BROKER_RESTARTED', 'ROUTE_CHANGED', 'CURSOR_EXPIRED', 'NOT_FOUND',
                     'MESSAGE_UNAVAILABLE', 'ACK_EXPIRED', 'DELIVERY_UNKNOWN',
                     'CAPACITY_EXCEEDED', 'INVALID_ARGUMENT', 'INBOX_ITEM_TOO_LARGE'}
            if op == 'inbox_reply':
                known.update(('IDEMPOTENCY_CONFLICT', 'UNSUPPORTED_TRANSPORT', 'MESSAGE_BODY_EXPIRED'))
                if code in ('Unknown operation', 'Broker unavailable; start bridge.py serve for this socket'):
                    code = 'BACKEND_UNAVAILABLE'
                    known.add(code)
            fallback = 'DELIVERY_UNKNOWN' if op == 'inbox_reply' else 'BACKEND_UNAVAILABLE'
            fault = Fault(code if code in known else fallback)
            if code == 'BROKER_RESTARTED':
                try:
                    fault.payload['correspondence_lost'] = self.backend.rpc('ping').get('correspondence_lost', True)
                except (ValueError, OSError):
                    fault.payload['correspondence_lost'] = True
            raise fault from None
        except Exception as error:
            if op == 'inbox_reply':
                raise Fault('DELIVERY_UNKNOWN') from None
            if isinstance(error, OSError):
                raise Fault('BACKEND_UNAVAILABLE') from None
            raise

    def inbox_message(self, result, principal, epoch, routes):
        result = dict(result)
        mid = result.pop('id')
        sid = result['agent_session_id']
        own_route = [entry for entry in routes if entry['slot'] == sid]
        result['message_id'] = self.inbox_sign(principal, 'message', e=epoch, o=mid, s=sid, r=digest(own_route))
        return result

    def inbox_reply(self, args, principal, routes, handle):
        result = self.inbox_rpc('inbox_reply', principal, routes, handle['e'], id=handle['o'],
            body=args['message'], key=args['idempotency_key'])
        detail = None
        try:
            message, replayed = result['message'], result['replayed']
            if (type(replayed) is not bool or message['state'] not in STATES
                    or message['reply_to'] != handle['o']):
                raise ValueError()
            # A replay pushes too while the reply is still pending (#198): a pending message was
            # never written (a possible write settles as dispatching or uncertain), and the broker
            # claim admits one writer. Without this, a first call that failed before its push
            # leaves the reply stranded, since the caller's retry comes back replayed.
            if not replayed or message['state'] == 'pending':
                try:
                    message = self.backend.push_inbox_reply(message)
                except delivery.PushFailed as error:
                    message = error.message
                    if isinstance(error, delivery.QueuePushFailed) and message['state'] == 'pending':
                        detail = str(error)
                    elif message['state'] == 'pending':
                        detail = 'Delivery stopped before submission'
                except Exception:
                    # Fixed text only: never ids, routes or bodies (the facade's stderr is its log).
                    print(json.dumps({'event': 'inbox_reply_push_failed'}), file=sys.stderr, flush=True)
                    raise
            state = message['state']
            if state not in STATES:
                raise ValueError()
        except Exception:
            raise Fault('DELIVERY_UNKNOWN') from None
        receipt = {'message_id': args['message_id'], 'delivery_state': state, 'replayed': replayed}
        if detail:
            receipt['reason'] = detail
        return receipt

    def inbox(self, name, args, principal):
        if name == 'bridge_inbox_list':
            cursor = self.inbox_token(args['cursor'], principal, 'inbox') if 'cursor' in args else None
            selector = args.get('agent_session_id', cursor['s'] if cursor else None)
            routes = self.inbox_routes(principal, selector)
            count = args.get('limit', cursor['n'] if cursor else 20)
            if cursor and (selector != cursor['s'] or digest(routes) != cursor['r'] or count != cursor['n']):
                raise Fault('INVALID_ARGUMENT')
            epoch = cursor['e'] if cursor else args.get('expected_broker_instance')
            if cursor and 'expected_broker_instance' in args and args['expected_broker_instance'] != epoch:
                raise Fault('INVALID_ARGUMENT')
            if epoch is None:
                try:
                    epoch = self.backend.instance()
                except Exception:
                    raise Fault('BACKEND_UNAVAILABLE') from None
            result = self.inbox_rpc('inbox_list', principal, routes, epoch, limit=count,
                snapshot=cursor['o'] if cursor else None, offset=cursor['i'] if cursor else 0)
            token = self.inbox_sign(principal, 'inbox', e=epoch, o=result['snapshot'], s=selector,
                r=digest(routes), n=count, i=result['offset'], x=result['expires']) if result['has_more'] else None
            return {'messages': [self.inbox_message(m, principal, epoch, routes) for m in result['messages']],
                    'uninitialized_agent_session_ids': result['uninitialized_agent_session_ids'],
                    'has_more': result['has_more'], 'next_cursor': token, 'broker_instance': epoch,
                    'restart_policy': 'durable correspondence; restart requires a fresh list and re-issued handles'}
        handle = self.inbox_token(args['message_id'], principal, 'message')
        routes = self.inbox_routes(principal, handle['s'])
        if digest(routes) != handle['r']:
            raise Fault('NOT_FOUND')
        if name == 'bridge_message_reply':
            return self.inbox_reply(args, principal, routes, handle)
        if name == 'bridge_message_ack':
            result = self.inbox_rpc('inbox_ack', principal, routes, handle['e'], id=handle['o'])
            result.pop('id')
            result['message_id'] = args['message_id']
            return result
        cursor = self.inbox_token(args['cursor'], principal, 'body') if 'cursor' in args else None
        count = args.get('max_chars', cursor['n'] if cursor else 8000)
        if cursor and (cursor['h'] != digest(args['message_id']) or cursor['n'] != count
                       or cursor['r'] != digest(routes) or cursor['e'] != handle['e']):
            raise Fault('INVALID_ARGUMENT')
        result = self.inbox_rpc('inbox_get', principal, routes, handle['e'], id=handle['o'],
            offset=cursor['i'] if cursor else 0, max_chars=count)
        result = self.inbox_message(result, principal, handle['e'], routes)
        result['next_cursor'] = self.inbox_sign(principal, 'body', e=handle['e'], r=digest(routes),
            h=digest(args['message_id']), n=count, i=result['end'],
            x=cursor['x'] if cursor else time.time() + broker.INBOX_TTL) if result['has_more'] else None
        return result
