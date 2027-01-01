#!/usr/bin/env python3
"""Live agent correspondence over a local Unix socket. No database."""
import argparse
import asyncio
import errno
import hashlib
import json
import math
from pathlib import Path
import shlex
import signal
import subprocess
import threading
import time
import sys
import os
import uuid

# Also resolve sibling modules when this entrypoint is imported via its root link.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_live
import broker
import codex_archive
import codex_hook
import codex_live
import codex_preview  # Read-only Codex state helpers.
import codex_new
import codex_queue
from codex_wake_open import QUEUED_WAKE_TIMEOUT
# Keep the existing CLI imports of the shared delivery helpers available.
from delivery import (
    ARCHIVED_REASON, BEHIND_GRACE, BUSY_CLAIM, DELIVERED, FRESH_SESSION,
    PEER_BROKER_TIMEOUT, PEER_CLAIM_RELEASE_TIMEOUT, PEER_CLOSE_TAG,
    PEER_FROM_CHARS, PEER_IO_TIMEOUT, PEER_MAX_LINE, PEER_PUSH_TIMEOUT,
    PEER_TAG, REPLY_CLI, TITLE_WAIT, ClaimBusy, ClaudeDispatchUnknown, PushFailed,
    claim_behind, claim_peer, envelope, fresh_session, label_claude,
    legacy_claim_confirmed, peer_frame, peer_text, peer_token, public_wake, push,
    push_agy, push_codex, push_frame, push_if_peer, reply_command,
)
import models
from new_session_policy import CODEX_SELF_ARCHIVE, CodexDesktopWakePolicyError, load_policy
import sessions
import service
import usage
import session_usage
import wt
import retros
import receipts
import reopen
import route_store


def registered_route(args, *, timeout=10):
    route = next((r for r in broker.request(args.socket, {'op':'routes','project':args.project}, timeout=timeout)
                  if r['name'] == args.name), None)
    if route is None:
        raise ValueError(f'No participant {args.name!r} is registered in project {args.project!r}')
    return route


def build_skew(path, ping=None):
    """Name a CLI and broker running different builds; None when equal or unanswered."""
    try:
        if ping is None:
            ping = broker.request(path, {'op': 'ping'}, deadline=time.monotonic() + 1)
        mine, theirs = broker.build_id(), ping.get('build')
    except (ValueError, OSError, AttributeError):
        return None
    if theirs == mine:
        return None
    found = f'is build {theirs}' if isinstance(theirs, str) else 'predates build reporting'
    return (f'BROKER_BUILD_SKEW: the running broker {found} and this CLI is build {mine}. '
            'Bring both to the same build before trusting a failure.')


def with_skew(args, result, error):
    """An operation the broker does not know is the mismatch itself: say so beside it.

    Only that definite refusal earns the extra read; no other failure touches the broker again.
    """
    warning = build_skew(args.socket) if str(error) == 'Unknown operation' else None
    return result if warning is None else {**result, 'warning': warning}


def receive_codex(args):
    """Read one retained peer message in the Codex thread it targets."""
    invalid = 'Run receive-codex from the addressed Codex thread with an exact message UUID'
    caller = os.environ.get('CODEX_THREAD_ID')
    try:
        if not caller or str(uuid.UUID(args.id)) != args.id:
            raise ValueError(invalid)
        thread_id = str(uuid.UUID(caller))
    except ValueError:
        raise ValueError(invalid) from None

    unmatched = broker.CODEX_READ_NO_MATCH
    bad_response = 'Agent Bridge broker did not return a usable message response.'
    legacy = args.reread
    marked = False
    try:
        if not legacy:
            deadline = time.monotonic() + broker.CODEX_RECEIVE_SECONDS
            try:
                result = broker.request(args.socket, {'op': 'codex-queue-read', 'id': args.id,
                    'session': thread_id, 'deadline': deadline}, deadline=deadline)
            except ValueError as error:
                if str(error) != 'Unknown operation':
                    raise
                result = {'legacy': True}  # A definite older broker refusal never consumed the read.
            if not isinstance(result, dict):
                raise broker.BrokerResponseError(bad_response)
            if result.keys() == {'already_handled'} and result['already_handled'] is True:
                return {'id': args.id, 'already_handled': True, 'marked_received': False}
            if result.keys() == {'already_retrieved'} and result['already_retrieved'] is True:
                return {'id': args.id, 'already_retrieved': True, 'marked_received': False}
            legacy = result.keys() == {'legacy'} and result['legacy'] is True
            if not legacy:
                marked = result.get('marked_received')
                if type(marked) is not bool:
                    raise broker.BrokerResponseError(bad_response)
                message = result.get('message')
        if legacy:
            message = broker.request(args.socket, {'op': 'show', 'id': args.id})
    except (broker.BrokerConnectError, OSError) as error:
        if error.errno in (errno.EACCES, errno.EPERM):
            raise ValueError('Agent Bridge broker socket access was denied. '
                             'Check shell sandbox and socket permissions.') from None
        if isinstance(error, broker.BrokerConnectError):
            raise ValueError('Agent Bridge broker is unavailable for this socket.') from None
        raise ValueError(bad_response) from None
    except (broker.BrokerResponseError, KeyError, TypeError):
        raise ValueError(bad_response) from None
    except ValueError as error:
        # The existing wire response has no machine-readable error code.
        if str(error) == broker.UNKNOWN_MESSAGE_ERROR:
            raise ValueError(unmatched) from None
        if str(error) in (unmatched, broker.CLOSING_ROUTE_ERROR, 'Codex queued read expired before admission'):
            raise ValueError(str(error)) from None
        raise ValueError(bad_response) from None
    if not isinstance(message, dict) or not isinstance(message.get('route'), dict):
        raise ValueError(bad_response)
    route = message['route']
    if message.get('id') != args.id or route.get('transport') != 'codex' or route.get('session') != thread_id:
        raise ValueError(unmatched)
    if 'close_request' in message:
        raise ValueError('The addressed message is a close handoff; claim it with close-operator.')
    if message.get('reason') == ARCHIVED_REASON:
        raise ValueError('The addressed correspondence failed because this thread is archived.')
    if message.get('body_expired'):
        raise ValueError('The addressed correspondence body has expired; only its record remains.')
    state = message.get('state')
    if state == 'pending':
        raise ValueError('The addressed correspondence has not been dispatched yet.')
    settled_reread = (args.reread and message.get('codex_queue_read') in ('ready', 'retrieved')
                      and state in broker.RECIPIENT_SETTLED_STATES)
    if state in broker.TERMINAL_STATES and not settled_reread:
        raise ValueError(f'The addressed correspondence is already {state}; nothing is left to receive.')
    if state not in broker.CODEX_QUEUE_READABLE_STATES and not settled_reread:
        raise ValueError(bad_response)  # Not a state this CLI knows; never echo it.
    if not isinstance(message.get('body'), str) or not isinstance(message.get('sender'), str):
        raise ValueError(bad_response)
    try:
        # The same text direct delivery hands the thread: envelope, body and reply contract.
        text = peer_text(message, args.socket, escape_peer=False)
    except (KeyError, TypeError):
        raise ValueError(bad_response) from None
    if legacy:
        # Avoid extra ACK events and preserve progress or settlement on an explicit reread.
        marked = not settled_reread and state not in ('received', 'in_progress') and mark_received(args.socket, args.id)
    return {'id': args.id, 'sender': message['sender'], 'text': text,
            'provenance': 'agent_bridge_peer', 'authorization': 'none', 'marked_received': marked}


def mark_received(path, mid):
    """Record that the addressed Codex thread retrieved the message: `submitted` becomes `received`.

    Best-effort and bounded. The broker refuses while delivery is unresolved (`dispatching`,
    `uncertain`), once the message is complete, or while the route is closing; any refusal or
    broker error leaves the read exactly as it was and reports False.
    """
    try:
        marked = broker.request(path, {'op': 'ack', 'id': mid}, deadline=time.monotonic() + 5)
    except Exception:  # The read already succeeded; nothing about the marker may fail it.
        return False
    return isinstance(marked, dict) and marked.get('state') == 'received'


def wake_participant(args):
    """bridge.py wake NAME --project P: bring an idle-closed claude-peer session back (issue #115)."""
    route = registered_route(args)
    base = {'name':args.name, 'project':args.project, 'transport':route['transport'], 'session':route['session']}
    if route['transport'] != 'claude-peer':
        return {**base, 'state':'unsupported', 'host':None,
                'reason':f"{route['transport']}: wake covers claude-peer routes only"}
    return {**base, **public_wake(sessions.wake_claude(route['session'], timeout=args.timeout))}


class ModelRelay:
    """The message path models.claude_desktop_switch asks a command post through."""
    def __init__(self, path):
        self.path = path

    def routes(self, project):
        return broker.request(self.path, {'op':'routes','project':project})

    def ask(self, project, recipient, cwd, body, key, timeout):
        # The sender is a realtime route so the command post's reply is held for
        # this wait and never pushed into the session being switched.
        mine = next((r for r in self.routes(project) if r['name'] == models.RELAY_NAME), None)
        if mine is not None and mine['transport'] != 'realtime':
            raise ValueError(f'Participant {models.RELAY_NAME!r} in project {project!r} is a '
                             f"{mine['transport']} route; the model relay needs that name for a realtime sender")
        if mine is None:
            broker.request(self.path, {'op':'register','project':project,'name':models.RELAY_NAME,
                                       'transport':'realtime','cwd':cwd})
        sent = push_if_peer(self.path, broker.request(self.path, {'op':'send','project':project,
                            'sender':models.RELAY_NAME,'recipient':recipient,'body':body,'key':key}))
        waited = broker.request(self.path, {'op':'wait','id':sent['id'],'timeout':timeout}, timeout=timeout+5)
        return sent, waited


def command(m):
    route = m['route']
    payload = envelope(m)
    if route['transport'] == 'codex':
        raise ValueError('Codex uses the existing desktop IPC owner, not a queued CLI process')
    if route['transport'] == 'agy':
        raise ValueError('Antigravity uses the live desktop server, not a queued CLI process')
    if route['transport'] == 'claude':
        return [*sessions.cli_prefix(route['executable'] or 'claude'), '--resume', route['session'], '--model', 'opus',
                '--strict-mcp-config', '--output-format', 'json', '--permission-prompts', 'none',
                '--permission-mode', 'plan', '--tools', 'Read,Grep,Glob', '-p', payload]
    raise ValueError('Realtime route: subscribe with watch; no external CLI dispatch needed')



def deliver(path, mid, timeout=180, dry_run=False):
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Timeout must be a finite positive number')
    deadline = time.monotonic() + timeout

    def rpc(op, **fields):
        return broker.request(path, {"op":op, "id":mid, **fields})

    def finish(state, note=None):
        return rpc("finish", state=state, note=note)
    m = broker.request(path, {'op':'show','id':mid}, deadline=min(deadline, time.monotonic() + 10))
    if m['route']['transport'] == 'codex':
        return push_codex(path, m, timeout, dry_run)
    if m['route']['transport'] == 'claude-peer':
        if m['state'] != 'pending' and not dry_run:
            raise ValueError('Only pending messages may be delivered')
        return push(path, m, dry_run, deadline=deadline)
    if m['route']['transport'] == 'agy':
        if m['state'] != 'pending' and not dry_run:
            raise ValueError('Only pending messages may be delivered')
        return push_agy(path, m, timeout, dry_run)
    cmd = command(m)
    route = m['route']
    if dry_run:
        return {'sent': False, 'state': m['state'], 'cwd': route['cwd'], 'argv': cmd}
    if not Path(route['cwd']).is_dir():
        raise ValueError('Registered working directory is missing')
    rpc("claim")
    process = None
    try:
        process = subprocess.Popen(cmd, cwd=route['cwd'], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, start_new_session=True)
        stdout, stderr = process.communicate(timeout=timeout)
        if process.returncode != 0:
            finish('uncertain', stderr[-4000:] or stdout[-4000:])
        elif route['transport'] == 'claude':
            result = sessions.cli_json(stdout)
            if not isinstance(result, dict) or result.get('is_error') or result.get('permission_denials') or not isinstance(result.get('result'), str) or not result['result'].strip():
                raise ValueError('Claude reported an error, permission denial, or no text result')
            # Store the response atomically with the parent's answered state.
            rpc('reply', body=result['result'], key='cli-response:' + mid)
        else:
            finish('submitted', stdout[-4000:])
    except OSError as error:
        finish('failed' if process is None else 'uncertain', str(error))
    except (subprocess.TimeoutExpired, KeyboardInterrupt, ValueError) as error:
        if process is not None and (process.poll() is None or isinstance(error, subprocess.TimeoutExpired)):
            # The leader may exit while a child still holds stdout/stderr open.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()
        finish('uncertain', str(error))
    return rpc("show")



def output(value):
    print(json.dumps(value,ensure_ascii=False),flush=True)


class RegistrationConflict(ValueError):
    """A known occupied name, before any external creation."""

    def __init__(self, route):
        super().__init__(broker.REGISTER_CONFLICT_ERROR)
        self.route = {key: route.get(key) for key in ('transport', 'session', 'cwd')}


def require_free_registration_name(path, project, name):
    broker.identifier(project)
    broker.identifier(name)
    rows = broker.request(path, {'op': 'routes', 'project': project})
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('Registration preflight returned invalid routes')
    holder = next((row for row in rows if row.get('name') == name), None)
    if holder is not None:
        raise RegistrationConflict(holder)


def validate_new_registration(args):
    if args.discover or args.session:
        raise ValueError('--new cannot be combined with --session or --discover')
    if args.transport not in ('agy','claude-peer','codex'):
        raise ValueError('--new is supported only with --transport agy (Antigravity desktop or IDE), claude-peer (Claude Code desktop or IDE), or codex (Codex desktop)')
    if not args.cwd:
        raise ValueError('--new requires --cwd')


def registration(args):
    observation = None
    if getattr(args, 'new', False):
        validate_new_registration(args)
        provider = 'claude' if args.transport == 'claude-peer' else args.transport
        title = args.title
        if args.transport == 'agy' and (not isinstance(title, str) or not title.strip()):
            title = getattr(args, 'name', None)
        timeout = 180 if args.timeout is None else args.timeout
        observation = sessions.open_session(provider, cwd=args.cwd, title=title, model=args.model, timeout=timeout,
                                            host=getattr(args, 'host', 'desktop'), ide=getattr(args, 'ide', None))
        args.session = observation['session']['id']
        args.cwd = observation['session']['cwd']
        return observation
    if args.discover:
        if args.transport == 'realtime' or not args.session:
            raise ValueError('--discover requires a CLI transport and exact --session UUID')
        if args.transport == 'claude-peer':
            observation = {'session':sessions.resolve_claude_peer(args.session),'warning':None}
        else:
            observation = sessions.inspect_session(args.transport,args.session,args.executable,args.codex_mode)
        cwd = observation['session']['cwd']
        if args.cwd and Path(args.cwd).expanduser().resolve() != Path(cwd).resolve():
            raise ValueError('Requested cwd differs from the discovered session cwd')
        args.cwd = cwd
    if not args.cwd:
        raise ValueError('Provide --cwd or use --discover to infer it')
    return observation


def register_route(args):
    """Register, or move a claude-peer route whose session Claude Desktop replaced after /clear (#385)."""
    try:
        return broker.request(args.socket, request_fields(args))
    except ValueError as error:
        if args.transport != 'claude-peer' or str(error) != broker.REGISTER_CONFLICT_ERROR:
            raise
    session = str(uuid.UUID(args.session))
    current = registered_route(args)
    if (current['transport'] != 'claude-peer'
            or Path(current['cwd']) != Path(args.cwd).expanduser().resolve()
            or args.executable is not None and args.executable != current['executable']):
        reason = 'It is registered with another transport, workspace or executable'
    else:
        try:
            successor = sessions.claude_desktop_successor(current['session'])['session']
        except sessions.DiscoveryError as error:
            reason = f'It is bound to Claude session {current["session"]}, not proven replaced by /clear: {error}'
        else:
            if successor == session:
                return move_to_successor(args, current, session)
            reason = f'Claude Desktop replaced its session {current["session"]} with {successor}, not {session}'
    raise ValueError(f'{broker.REGISTER_CONFLICT_ERROR}. {reason}. To release the name, run close {args.name} '
                     f'--project {args.project}; that also ends its session if it is '
                     'still running. If the session is paused, archive it in Claude Desktop first')


def move_to_successor(args, current, session):
    try:
        return broker.request(args.socket, {'op': 'register-successor', 'project': args.project, 'name': args.name,
                                            'session': session, 'expected_route': current})
    except ValueError as error:
        if str(error) != 'Unknown operation':
            raise
        raise ValueError(f'{broker.REGISTER_CONFLICT_ERROR}. The running broker cannot move a cleared Claude '
                         'route; upgrade it and register again') from None


def require_no_owned_channel(args):
    """Refuse before the retro is written; the broker checks again when it removes the route."""
    owned = sorted(item['name'] for item in broker.request(args.socket, {'op': 'channels', 'project': args.project})
                   if item['active'] and item['owner'] == args.name)
    if owned:
        raise ValueError(f'{args.name!r} owns active channel(s) {", ".join(owned)}; close or hand them off first')


def broker_state_dir(args):
    return Path(getattr(args, 'state_dir', None) or Path(args.socket).expanduser().absolute().with_suffix('.state'))


def new_session_policy(args, provider):
    return models.new_session_policy(args, provider, broker_state_dir(args))


EFFORT_SCOPE = '--effort applies only to a new Codex session: open --provider codex, or register --new --transport codex'


def open_codex_result(args):
    """Keep Codex creation, refusal and route recovery in one result envelope."""
    result = codex_new.open_result()
    source, cancelled = None, False
    default_title = None
    step = 'input'
    try:
        if args.cmd == 'open':
            if (args.register is None) != (args.project is None):
                raise codex_new.CreationError('--register NAME and --project P must be supplied together')
        elif args.session or args.discover:
            raise codex_new.CreationError('--new cannot be combined with --session or --discover')
        name = args.register if args.cmd == 'open' else args.name
        if name is not None:
            for label, value in (('name', name), ('project', args.project)):
                try:
                    broker.identifier(value)
                except ValueError:
                    raise codex_new.CreationError(f'Codex route {label} must be a lowercase identifier') from None
        step = 'policy'
        source = new_session_policy(args, 'codex')
        step = 'routes'
        if name is not None:
            require_free_registration_name(args.socket, args.project, name)
        step = 'open'
        title = args.title
        if title is None and name:
            title = default_title = f'{args.project}/{name}'
        timeout = 300 if args.timeout is None else args.timeout
        result = sessions.open_session('codex', cwd=args.cwd, title=title, model=args.model,
            timeout=timeout, host=args.host, ide=args.ide, force_new=args.new, allow_queue_wake=True,
            queue_wake_workspace_write=getattr(args, 'queue_wake_workspace_write', False),
            codex_foreground=args.cmd == 'open', effort=args.effort)
    except RegistrationConflict as error:
        result.update(error=str(error), route_conflict=error.route)
    except broker.BrokerConnectError:
        result['error'] = 'Agent Bridge broker is unavailable for this socket; no Codex thread was created'
    except codex_new.CreationError as error:
        result = error.result
        if default_title is not None and result['stage'] == 'duplicate':
            result['error'] = result['error'].replace('match title ', 'match default title ', 1)
        cancelled = error.cancelled
    except KeyboardInterrupt:
        result['error'] = 'Codex open interrupted before a result was available'
        cancelled = True
    except sessions.DiscoveryError as error:
        result['error'] = str(error)  # A fixed --host/--ide refusal, before any provider call.
    except CodexDesktopWakePolicyError as error:
        result['error'] = str(error)  # Fixed text, with no policy path or contents.
    except (ValueError, OSError, subprocess.TimeoutExpired, KeyError, TypeError):
        # Policy files and transport exceptions can contain local paths or secrets: name the step, not the text.
        result['error'] = {
            'policy': 'Codex open stopped: the model policy could not be read; '
                      'check policy.json in the broker state directory',
            'routes': 'Codex open stopped: the broker did not return usable routes for this project',
        }.get(step, 'Codex open preflight failed; check provider, host and model policy')
    if source is not None:
        result['model_source'] = source
    name = args.register if args.cmd == 'open' else args.name
    can_register = (not cancelled and result['created'] and result['adopted']
                    and result['error'] is None and result['stage'] == 'complete'
                    and result['session']['id'] and result['session']['cwd'])
    if name and can_register:
        try:
            broker.request(args.socket, {'op': 'register', 'name': name, 'project': args.project,
                'transport': 'codex', 'session': result['session']['id'], 'cwd': result['session']['cwd']})
            result['registered'] = True
        except (ValueError, OSError, subprocess.TimeoutExpired, KeyError, TypeError) as error:
            # Exact authoritative refusal is definite; other broker write errors
            # remain uncertain and are never retried automatically.
            conflict = isinstance(error, ValueError) and str(error) == broker.REGISTER_CONFLICT_ERROR
            result['registration_error'] = (broker.REGISTER_CONFLICT_ERROR if conflict else
                'Codex route registration could not be confirmed; inspect routes before retrying')
            result['uncertain'] = not conflict
            if result['error'] is None:
                result.update(error=result['registration_error'], stage='registration')
        except KeyboardInterrupt:
            result['registration_error'] = 'Codex route registration interrupted; inspect routes before retrying'
            result['uncertain'] = True
            cancelled = True
            if result['error'] is None:
                result.update(error=result['registration_error'], stage='registration')
    if result['error'] and result['created'] and result['session']['id'] and not result['registered']:
        # A thread exists that no route points at. Name the one way back to it.
        sid = result['session']['id']
        result['recovery'] = (
            f'Codex thread {sid} exists and is not registered. Never repeat open or register --new for it. '
            'Inspect that thread in Codex Desktop, then bind it with: '
            f"register {name or 'NAME'} --project {args.project or 'PROJECT'} "
            f'--transport codex --session {sid} --discover')
    permissions = result.get('permission_settings') or {}
    approval = permissions.get('approvalPolicy')
    sandbox = (permissions.get('sandboxPolicy') or {}).get('type')
    status = 'failed' if result['error'] else 'confirmed'
    print(f"Codex open {status}: stage={result['stage']} approvalPolicy={approval} sandbox={sandbox}",
          file=sys.stderr, flush=True)
    output(result)
    return 130 if cancelled else (1 if result['error'] else 0)


def close_session(route, timeout, archive=False, *, directory=None, prefer_native=None):
    """Stop or detach one route's session; optionally archive it out of the sidebar."""
    transport, sid = route['transport'], route.get('session')
    if transport == 'claude-peer':
        try:
            return sessions.close_claude(
                sid,
                own_session=os.environ.get('CLAUDE_CODE_SESSION_ID'),
                timeout=timeout,
                archive=archive,
            )
        except sessions.DiscoveryError as error:
            if str(error).startswith('unsupported host '):
                host = str(error).removeprefix('unsupported host ')
                raise models.Unsupported(f'claude ({host}): closing is measured only on the IDE extension '
                                         'and desktop; close this session in its app') from None
            raise
    if transport == 'agy':
        if archive:
            return agy_live.archive_agy(sid, timeout=timeout)
        return agy_live.close_agy(sid, timeout=timeout)
    if transport == 'codex':
        if archive:
            return codex_archive.close(route, directory, timeout, prefer_native=prefer_native)
        return {
            'closed': True,
            'method': 'detach',
            'archived': False,
            'session': sid,
            'host': 'codex',
            'resumable': True,
            'note': 'The transcript is kept in the Codex sidebar; sending a message in that thread resumes the same session.',
        }
    return {'closed': False, 'method': 'none', 'archived': False, 'session': sid,
            'note': f'{transport} routes have no provider session to close'}


def prepare_retro(args, route=None):
    """Read and validate a retrospective; nothing is written or sent until record_retro."""
    state = broker_state_dir(args)
    path = retros.store_path(state, args.project, args.store)
    text_file = args.retro_file if route is not None else args.from_file
    text = None
    if text_file:
        with Path(text_file).open(encoding='utf-8', newline='') as source:
            text = source.read()
    reason = args.no_retro if route is not None else None
    # Validate the requirement before any provider read, write or notification.
    row = retros.record(args.project, args.card, route['name'] if route else args.runner,
                        None if route else args.model, route.get('session') if route else args.session,
                        text=text, reason=reason, tower=args.tower, urgency=args.urgency, tags=args.tags)
    target = retros.notify_route(state, args.project, args.notify)
    if target and row['urgency'] in ('stop', 'repeat'):
        routes = broker.request(args.socket, {'op':'routes', 'project':args.project})
        names = {r['name'] for r in routes}
        if target not in names or row['runner'] not in names:
            raise ValueError('RETRO_NOTIFY_ROUTE_MISSING: notification needs registered runner and target routes')
    if route is not None and text is not None:
        reading = models.read(route, min(args.timeout, 10))
        row['model'] = reading.get('model')
        # Provider diagnostics never belong in the retro ledger.
    return path, row, target


def record_retro(args, prepared):
    path, row, target = prepared
    retros.append(path, row)
    result = {'retro_id':row['id'], 'store':str(path), 'notification':None}
    body = retros.notification_body(row, target)
    if body is not None:
        try:
            sent = broker.request(args.socket, {'op':'send', 'project':args.project,
                       'sender':row['runner'], 'recipient':target, 'body':body, 'key':'retro-'+row['id']})
            push_retro_notification(args, result, sent)
        except (ValueError, OSError) as error:
            # Saved already: expose the receipt and never retry a possibly dispatched message.
            result['notification'] = {**(result['notification'] or {}), 'error':str(error), 'retry':False}
    return result


def push_retro_notification(args, result, sent):
    result['notification'] = {'id': sent['id'], 'state': sent['state']}
    try:
        pushed = push_if_peer(args.socket, sent)
        result['notification']['state'] = pushed['state']
    except (ValueError, OSError) as error:
        result['notification'].update(error=str(error), retry=False)


def record_closing_retro(args, prepared, result):
    """Write a close's retrospective once the close is confirmed; a failed close writes none (issue #144)."""
    if prepared is None:
        return
    try:
        result.update(record_retro(args, prepared))
    except (ValueError, OSError) as error:
        # The session is already closed. Name the gap; `retro add` can still record it.
        result.update(retro_recorded=False, retro_error=str(error))


def retro_command(args):
    if args.retro_cmd == 'add':
        return record_retro(args, prepare_retro(args))
    found = retros.rows(retros.store_path(broker_state_dir(args), args.project, args.store),
                        args.project, args.since, getattr(args, 'tag', None), getattr(args, 'urgency', None))
    return retros.tally(found) if args.retro_cmd == 'tally' else found


def require_unrouted_agy_session(args, sid):
    """Refuse route-less archive when the broker or routing snapshot cannot confirm the session has no route."""
    try:
        ping = broker.request(args.socket, {'op': 'ping'}, timeout=args.timeout)
    except (broker.BrokerConnectError, broker.BrokerResponseError, OSError, ValueError, KeyError, TypeError) as error:
        raise ValueError(
            f'Agent Bridge broker is unavailable; cannot confirm session {sid} has no registered route: {error}'
        ) from None
    if not isinstance(ping, dict) or not ping.get('instance'):
        raise ValueError(f'Agent Bridge broker did not return a valid ping response for session {sid}')
    directory = broker_state_dir(args).expanduser().resolve()
    try:
        endpoints, channels = codex_archive.snapshot_routes(directory, require_store=True)
    except (OSError, ValueError) as error:
        raise ValueError(f'Routing snapshot could not be read: {error}') from None
    projects = sorted({item['project'] for item in (*endpoints, *channels)})
    bound = None
    for project in projects:
        try:
            routes = broker.request(args.socket, {'op': 'routes', 'project': project}, timeout=args.timeout)
        except (broker.BrokerConnectError, broker.BrokerResponseError, OSError, ValueError, KeyError, TypeError) as error:
            raise ValueError(f'Could not verify routes in project {project!r}: {error}') from None
        if not isinstance(routes, list) or any(not isinstance(row, dict) for row in routes):
            raise ValueError(f'Broker returned invalid routes for project {project!r}')
        bound = next((row for row in routes if row.get('transport') == 'agy' and row.get('session') == sid), None)
        if bound is not None:
            break
    if bound is None:
        bound = next(
            (route for route in endpoints + [channel['route'] for channel in channels if channel['active']]
             if route['transport'] == 'agy' and route['session'] == sid),
            None,
        )
    if bound is not None:
        raise ValueError(
            f"Antigravity session {sid} is registered as route {bound['name']!r} in project {bound['project']!r}; "
            f"use close {bound['name']} --project {bound['project']} --archive"
        )


def close_participant(args):
    self_archive_timeout = broker.SELF_ARCHIVE_TIMEOUT if args.timeout is None else args.timeout
    if args.requeue_self_archive and not args.finish:
        raise ValueError('--requeue-self-archive requires --finish')
    if args.timeout is None:
        args.timeout = self_archive_timeout if args.requeue_self_archive else 10
    if not 0 < args.timeout <= 600:
        raise ValueError('Timeout must be between 0 and 600 seconds')
    if args.saved_state:
        raise ValueError(broker.SAVED_STATE_REMOVED)
    if args.landed_in is not None:
        if not args.remove_worktree:
            raise ValueError('--landed-in requires --remove-worktree')
        wt.parse_landed_in(args.landed_in)
    if args.remove_worktree and (args.keep_route or args.handoff):
        raise ValueError('--remove-worktree cannot be combined with --keep-route or --handoff')
    if args.name is None:
        if args.remove_worktree:
            raise ValueError('--remove-worktree requires a registered route NAME --project P')
        if args.project or not args.provider or not args.session:
            raise ValueError('Use close NAME --project P or close --archive --provider agy --session UUID')
        if args.finish or args.handoff or args.keep_route or args.expect_session:
            raise ValueError('--finish, --handoff, --keep-route and --expect-session require a registered route NAME --project P')
        if args.retro_file:
            raise ValueError('--retro-file requires a registered route NAME --project P; use retro add for standalone records')
        if args.no_retro is not None and not args.no_retro.strip():
            raise ValueError('RETRO_REASON_EMPTY: --no-retro requires a non-empty reason')
        if not args.archive:
            raise ValueError('Route-less close --provider and --session requires --archive')
        if args.provider != 'agy':
            raise ValueError(f'Route-less close --session is supported only for --provider agy, not {args.provider!r}')
        sid = str(uuid.UUID(args.session))
        require_unrouted_agy_session(args, sid)
        return {'provider': 'agy', 'transport': 'agy', **agy_live.archive_agy(sid, timeout=args.timeout),
                'route_removed': False}
    if args.provider or args.session:
        raise ValueError('Use close NAME --project P or close --archive --provider agy --session UUID, not both')
    if not args.project:
        raise ValueError('close NAME requires --project P')
    address = {'name': args.name, 'project': args.project}
    if args.finish:
        if not args.expect_session:
            raise ValueError('--finish requires --expect-session')
        if args.keep_route:
            raise ValueError('--finish removes the verified route and cannot be combined with --keep-route')
        if args.handoff:
            raise ValueError('--finish completes a prepared handoff and cannot be combined with --handoff')
        if args.retro_file or args.no_retro:
            raise ValueError('Record the retrospective when preparing the archive handoff')
        op = 'close-requeue-self-archive' if args.requeue_self_archive else 'close-finish'
        request = {'op': op, **address, 'close_id': str(uuid.UUID(args.finish)),
                   'session': str(uuid.UUID(args.expect_session)), 'timeout': args.timeout}
        closed = broker.request(args.socket, request, timeout=args.timeout + QUEUED_WAKE_TIMEOUT + 5)
        if 'archive_path' in closed:
            return close_worktree(args, self_archive_result(args, address, closed), closed)
        result = {**address, 'transport': 'codex', 'method': 'archive', 'archived': True, 'resumable': True,
                  'status': 'closed' if closed['route_removed'] else 'archive_verified',
                  'closed': True, 'session': closed['session'], 'close_id': closed['closing']}
        result.update({key: closed[key] for key in ('route_removed', 'correspondence_cleanup',
                       'cleanup_error', 'route_error', 'operator_receipt', 'operator_error',
                       'rollout_format', 'identity', 'already_finished', 'root_archived', 'count', 'results') if key in closed})
        return close_worktree(args, result, closed)
    route = registered_route(args)
    if args.expect_session and str(uuid.UUID(args.expect_session)) != route['session']:
        raise ValueError('Endpoint does not match --expect-session')
    result = close_registered_participant(args, address, route, self_archive_timeout=self_archive_timeout)
    return close_worktree(args, result, route)


def find_self_archive_reservation(args, expected):
    """Reconcile a race with one read of the same route; never repeat the close."""
    try:
        current = registered_route(args, timeout=min(args.timeout, 10))
        if (current.get('closing_self_archive') and current.get('closing')
                and route_store.route_record(current) == route_store.route_record(expected)):
            return current
    except (ValueError, OSError, KeyError, TypeError):
        pass  # No positively identified reservation; preserve the original failure.
    return None


def close_worktree(args, result, route):
    if args.remove_worktree and result.get('status') == 'superseded':
        result['worktree'] = {'path': route['cwd'], 'branch': None, 'removed': False,
                              'reason': f'session {result["successor_session"]} continues this conversation here'}
        return result
    if (args.remove_worktree and result.get('closed') is True and result.get('route_removed') is True
            and (not (args.archive or args.finish) or result.get('archived') is True)
            and not close_incomplete(result)):
        provider = {'claude-peer': 'claude'}.get(route['transport'], route['transport'])
        result['worktree'] = wt.remove_closed(route['cwd'], provider, route.get('session'), landed_in=args.landed_in)
    return result


def close_with_idle_wait(args, route, **options):
    timeout = args.timeout
    deadline = time.monotonic() + timeout
    while True:
        try:
            return close_session(route, timeout, **options)
        except agy_live.CloseBusy:
            remaining = deadline - time.monotonic()
            if not args.remove_worktree or remaining <= 0:
                raise
            time.sleep(min(0.25, remaining))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            if registered_route(args, timeout=remaining) != route:
                raise ValueError('Endpoint changed while waiting for the turn to end')
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise


def close_registered_participant(args, address, route, *, self_archive_timeout):
    archive = args.archive
    if route.get('closing_self_archive'):
        if archive and not (args.handoff or args.keep_route):
            return reserved_self_archive_result(args, address, route)
        raise ValueError('Codex self-archive is already reserved; inspect the route and use --finish')
    if args.handoff:
        if not archive:
            raise ValueError('--handoff requires --archive')
        if args.keep_route:
            raise ValueError('--handoff removes the verified route and cannot be combined with --keep-route')
        if route['transport'] != 'codex':
            raise ValueError('--handoff requires a Codex route')
    if 'closing' in route and not args.handoff:
        if archive and not args.keep_route and 'closing_native_scope' in route:
            pending = prepare_archive_handoff(args, address, route)
            return {**pending, 'archive_incomplete': not pending['closed']}
        raise ValueError('Codex route is closing; finish the native archive handoff')
    if archive and 'closing' not in route:
        try:
            broker.request(args.socket, {'op':'archive-correspondence', 'expected_route':route, 'check_only':True})
        except ValueError as error:
            if str(error) == 'Unknown operation':
                raise ValueError('Archive cleanup is unsupported by the running broker; upgrade it before archiving') from None
            raise
    # Validated and read while the session is still open; written only after the close is confirmed.
    retro = None if 'closing' in route else prepare_retro(args, route)
    if args.handoff:
        # The handoff marks the route closing, and a closing route cannot send the stop/repeat
        # notification. So this one path records first; the native archive is confirmed later by --finish.
        if 'closing' not in route:
            # Check the operator before the route is reserved; a dead operator strands it (#196).
            preflight_native_close_operator(args, route, explicit=True)
        receipt = {} if retro is None else record_retro(args, retro)
        return {**receipt, **prepare_archive_handoff(args, address, route)}
    directory = broker_state_dir(args).expanduser().resolve()
    operator = None
    self_archive = False

    def prefer_native():
        nonlocal operator, self_archive
        operator = preflight_native_close_operator(args, route)
        if operator is not None:
            return True
        self_archive = load_policy(directory).get(CODEX_SELF_ARCHIVE, True)
        return 'self_archive' if self_archive else False

    preflight = prefer_native if archive and not args.keep_route else None
    try:
        result = {**address, 'transport': route['transport'],
                  **close_with_idle_wait(args, route, archive=archive, directory=directory, prefer_native=preflight)}
    except codex_queue.QueueOwnerUnavailable as error:
        return queue_archive_refusal({**address, 'transport': 'codex', 'session': route['session']}, error)
    if preflight and route['transport'] == 'codex' and any(
            refusal['reason'] == 'running_process_cwd'
            for row in result.get('results', ()) for refusal in row.get('refusals', ())):
        if load_policy(directory).get(CODEX_SELF_ARCHIVE, True):
            error = codex_queue.owner_refusal(route['session'])
            if error is not None:
                return queue_archive_refusal(result, busy_folder_refusal(error))
    if result.get('status') == 'awaiting_native_archive':
        scope = result.pop('native_scope')
        cascade = result.pop('cascade', None)
        if self_archive:
            # The process scan exempts the calling CLI's PID.
            try:
                codex_archive.check_native_operator_processes(route, scope, cascade=cascade)
            except ValueError:
                error = codex_queue.owner_refusal(route['session'])
                if error is not None:
                    return queue_archive_refusal(result, busy_folder_refusal(error))
                raise
            path, row, target = retro
            request = {'op': 'close-self-archive', **address, 'expected_route': route,
                       'native_scope': scope, 'cascade': cascade, 'timeout': self_archive_timeout,
                       'retro': {'store': str(path.absolute()), 'row': row, 'target': target}}
            try:
                closed = broker.request(args.socket, request, timeout=self_archive_timeout + QUEUED_WAKE_TIMEOUT + 10)
            except (ValueError, OSError):
                reserved = find_self_archive_reservation(args, route)
                if reserved is None:
                    raise
                return reserved_self_archive_result(args, address, reserved, reconciled=True)
            finished = self_archive_result(args, address, closed)
            if 'count' in finished:
                observed = {row['id']: row for row in finished['results']}
                for row in result['results']:
                    readback = observed.pop(row['id'], None)
                    if readback is not None:
                        # Replace proof from the saved pass, including when it can no longer be verified.
                        for key in ('reason', 'rollout_format', 'identity', 'verified'):
                            row.pop(key, None)
                        if readback['method'] == 'saved_or_previously_archived':
                            saved_status = row['status']
                            row.update(readback)
                            if readback['archived']:
                                row['status'] = saved_status
                            else:
                                row['saved_status'] = saved_status
                            row['method'] = 'previously_archived' if saved_status == 'already_archived' else 'saved_archive'
                        else:
                            row.update(readback)
                finished['results'] = [*result['results'][:-1], *observed.values(), result['results'][-1]]
                return {**result, **finished}
            if finished['archive_path'] == 'pending_self_archive':
                # The preparation rows describe the saved pass, not current native readback.
                result.pop('results', None)
                result.pop('count', None)
                return {**result, **finished}
            result['results'][-1].update(status='archived' if finished['archived'] else finished['status'],
                                         archived=finished['archived'], method=finished['archive_path'])
            return {**result, **finished,
                    'count': result['count'] + int(finished['archived'])}
        try:
            prepare_archive_handoff(args, address, route, expected_operator=operator, native_scope=scope,
                                    cascade=cascade, check_only=True)
            if retro is not None:
                result.update(record_retro(args, retro))
            result.update(prepare_archive_handoff(args, address, route, expected_operator=operator,
                                                  native_scope=scope, cascade=cascade))
        except (broker.BrokerResponseError, OSError):
            result.update(status='native_archive_preparation_unconfirmed', route_removed=False,
                          operator_error='Native archive handoff could not be confirmed; inspect the route')
        except ValueError as error:
            result.update(status='native_archive_preparation_refused', route_removed=False, operator_error=str(error))
        result['archive_incomplete'] = not result['closed']
        return result
    if archive and (result.get('archived') is not True or result.get('session') != route['session']):
        result.update(correspondence_removed=False, cleanup_error='Provider archival was not confirmed', route_removed=False)
        if retro is not None:
            result['retro_recorded'] = False
        return result
    superseded = result.get('status') == 'superseded'
    if superseded and not args.keep_route:
        require_no_owned_channel(args)
    # Before the route is removed: a stop/repeat retro is sent from the runner's route.
    record_closing_retro(args, retro, result)
    if archive:
        try:
            cleanup = broker.request(args.socket, {'op':'archive-correspondence', 'expected_route':route,
                                                   'archived':True})
            result['correspondence_cleanup'] = cleanup
            if not cleanup['complete'] and cleanup.get('active_retained') != 0:
                result['cleanup_error'] = 'Archive confirmed; protected correspondence remains (active or uncertain delivery/wait)'
        except (ValueError, OSError, subprocess.TimeoutExpired) as error:
            # Provider archival already succeeded. Do not turn partial success into
            # a generic error or retry an ambiguously accepted purge.
            uncertain = isinstance(error, (OSError, subprocess.TimeoutExpired, broker.BrokerResponseError))
            result.update(cleanup_error=str(error), cleanup_uncertain=uncertain, route_removed=False)
            result['correspondence_cleanup'] = {'confirmed':False, 'state':'unknown' if uncertain else 'rejected'}
            return result
    if args.keep_route:
        result['route_removed'] = False
        return result
    try:
        request = {'op': 'unregister', **address}
        if archive:
            request.update(op='unregister-archived', expected_route=route, archived=True)
        elif route['transport'] == 'codex' or args.remove_worktree or superseded:
            request.update(op='unregister-if-current', expected_route=route)
        broker.request(args.socket, request)
        result['route_removed'] = True
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        if superseded or not archive and not isinstance(error, ValueError):
            raise  # Ordinary close preserves its I/O error behavior; for a cleared session the route was all there was.
        result['route_removed'] = False
        if archive:
            result['route_error'] = str(error)
            result.setdefault('cleanup_error', 'Archive confirmed; route removal was not confirmed')
        result['route_note'] = (('The running broker lacks guarded archive route removal; upgrade it before removing the route'
                                 if archive else 'The running broker predates route removal; restart it to pick up this version')
                                if str(error) == 'Unknown operation' else str(error))
    return result


def busy_folder_refusal(error):
    """The running-process refusal first; the owner detail says why Desktop helpers were not exempt (#373)."""
    return (f'A running process uses this Codex thread’s folder, so it was not archived. '
            f'Desktop helpers there could not be exempted: {error}')


def queue_archive_refusal(result, error):
    reason = f'{error} No Desktop queue entry was submitted.'
    return {**result, 'status': 'not_archived', 'archive_path': 'not_archived',
            'archived': False, 'closed': False, 'archive_incomplete': True, 'route_removed': False,
            'retro_recorded': False, 'reason': reason, 'note': reason,
            **broker.wake_not_requested('No queue entry was accepted')}


def reserved_self_archive_result(args, address, route, *, reconciled=False):
    reason = 'self_archive_reply_unconfirmed' if reconciled else 'self_archive_already_reserved'
    note = ('Codex self-archive reply was unconfirmed; found the matching reservation' if reconciled
            else 'Codex self-archive is already reserved')
    return self_archive_result(args, address, {
        **route, 'archive_path': 'pending_self_archive', 'route_removed': False,
        'note': note, 'reason': reason, **broker.self_archive_fields(None),
        **broker.wake_not_requested('Self-archive is already reserved'),
    })


def self_archive_result(args, address, closed):
    path = closed['archive_path']
    archived = path in ('self_archive', 'root_cascade')
    status = ('closed' if closed['route_removed'] else 'archive_verified') if archived else path
    result = {**address, 'transport': 'codex', 'host': 'codex', 'method': 'archive',
              'archive_path': path, 'archived': archived, 'closed': archived, 'resumable': True,
              'archive_incomplete': not archived, 'status': status, 'note': closed['note'],
              'session': closed['session'], 'close_id': closed['closing']}
    result.update({key: closed[key] for key in ('route_removed', 'correspondence_cleanup',
                   'cleanup_error', 'route_error', 'retro_id', 'store', 'retro_recorded',
                   'retro_error', 'notification', 'reason', 'wake_requested', 'wake_reason',
                   'descendant', 'descendant_state', 'readback', 'root_archived', 'count', 'results') if key in closed})
    if path == 'pending_self_archive':
        if not result.get('reason'):
            # A CLI may still be talking to an older broker.
            result['reason'] = 'archive_unverified' if 'results' in result else 'archive_readback_unavailable'
        if 'results' not in result:
            result.update(broker.self_archive_fields(None))
        command = [sys.executable, str(Path(__file__).absolute()), '--socket',
                   str(Path(args.socket).expanduser().absolute()), 'close', address['name'],
                   '--project', address['project'], '--finish', result['close_id'],
                   '--expect-session', result['session']]
        if args.remove_worktree:
            command.append('--remove-worktree')
            if args.landed_in is not None:
                command.extend(('--landed-in', args.landed_in))
        result['finish_command'] = shlex.join(command)
    if 'retro_message' in closed:
        push_retro_notification(args, result, closed['retro_message'])
    return result


def preflight_native_close_operator(args, target, *, explicit=False):
    request = {'op': 'close-operator-status', 'expected_route': target}
    if explicit:
        request['explicit'] = True  # Any enrollment dispatches an explicit handoff.
    try:
        status = broker.request(args.socket, request)
    except ValueError as error:
        if str(error) == 'Unknown operation':
            raise ValueError('The running broker cannot verify the Codex close operator preference; upgrade it') from None
        raise
    if not isinstance(status, dict) or 'operator' not in status:
        raise ValueError('Could not verify the Codex close operator preference')
    operator = status['operator']
    if operator is not None:
        # Explicit handoffs dispatch over IPC only; direct ones may use the verified queue.
        allow_queue = not explicit and Path(args.socket).expanduser() == broker.DEFAULT_SOCKET

        try:
            codex_live.deliver(operator['route'], str(uuid.uuid4()), '', args.timeout, dry_run=True,
                               allow_queue=allow_queue, close_handoff=True)
        except codex_live.EndpointUnavailable as error:
            detail = ' The local Desktop queue could not be verified.' if allow_queue and error.default_absent else ''
            raise ValueError(f'Enrolled Codex close operator is unavailable. {error}{detail}') from None
        except codex_queue.QueueOwnerUnavailable as error:
            # "This thread" in the detail is the operator chat (#397).
            name = f"{operator['route']['project']}/{operator['route']['name']}"
            detail = str(error).removeprefix(error.SUMMARY).strip()
            raise codex_queue.QueueOwnerUnavailable(
                f'This is the enrolled close operator chat {name}, not the session being closed. {detail}') from None
        except codex_live.DeliveryError as error:
            raise ValueError(f'Enrolled Codex close operator is unavailable. {error}') from None
    return operator


HANDOFF_TURN_WAIT = 60.0  # seconds one close waits for other closes to reach the shared operator chat


def push_close_handoff(args, message, *, guarded_close, poll=0.25):
    """Push a close request, waiting while another delivery to the operator chat is in progress (#401).

    The broker refuses such a claim before anything is sent, so claiming again cannot send twice.
    An uncertain delivery is not waited for: only its receiver can settle it.
    """
    deadline = time.monotonic() + HANDOFF_TURN_WAIT
    while True:
        try:
            return push_codex(args.socket, message, args.timeout, close_dispatch=True, guarded_close=guarded_close)
        except ValueError as error:
            if isinstance(error, PushFailed) or not str(error).startswith(BUSY_CLAIM):
                raise
            message = broker.request(args.socket, {'op': 'show', 'id': message['id']})
            blocker = message.get('blocked_by')
            if (message['state'] != 'pending' or blocker and blocker['state'] != 'dispatching'
                    or time.monotonic() >= deadline):
                raise
        time.sleep(poll)


def prepare_archive_handoff(args, address, route, *, expected_operator=None, native_scope=None, cascade=None,
                            check_only=False):
    expected = route_store.route_record(route)
    request = {'op': 'close-prepare', **address, 'expected_route': expected}
    if native_scope is not None:
        request.update(native_scope=native_scope, expected_operator=expected_operator)
    if cascade is not None:
        request['cascade'] = cascade
    if check_only:
        request['check_only'] = True
    prepared = broker.request(args.socket, request)
    if check_only:
        if prepared != {'ready': True}:
            raise broker.BrokerResponseError('Broker did not confirm native archive preparation checks')
        return None
    target = prepared['route']
    result = {**address, 'status': 'awaiting_native_archive', 'closed': False, 'route_removed': False,
              'transport': 'codex', 'close_id': target['closing'],
              'session': target['session'], 'cwd': target['cwd']}
    message = prepared.get('message')
    if prepared.get('operator') is not None:
        try:
            dispatch = broker.request(args.socket, {'op': 'close-dispatch', **address,
                'session': result['session'], 'close_id': result['close_id'],
                'operator': prepared['operator']})
            message = dispatch['message']
            # A handoff the operator released without acting is pending again (#377).
            if dispatch['created'] or message['state'] == 'pending':
                message = push_close_handoff(args, message, guarded_close='closing_native_scope' in target)
                if 'delivery_path' in message:
                    result['operator_delivery_path'] = message['delivery_path']
                result.update({key: message[key] for key in ('wake_requested', 'wake_reason') if key in message})
        except PushFailed as error:
            message = error.message
            result['operator_error'] = f'Codex close handoff delivery could not be confirmed. {error}'
        except (ValueError, OSError, KeyError, TypeError) as error:
            detail = str(error) if isinstance(error, (ValueError, OSError)) else type(error).__name__
            if detail.startswith(broker.CLOSE_TURN_WAIT) and message is not None:
                # Not an error: the broker sends it when its turn comes (#424).
                result.update(operator_message_id=message['id'], operator_delivery='waiting',
                              note=f'{detail}. Agent Bridge sends it by itself; do not run this close again.')
                return result
            result['operator_error'] = f'Codex close handoff could not be dispatched. {detail}'
            if message is not None:
                try:
                    message = broker.request(args.socket, {'op': 'show', 'id': message['id']})
                except (ValueError, OSError):
                    pass  # Keep the last known state; the reason above stands.
                else:
                    if message['state'] == 'pending':
                        result['operator_error'] += ('. Nothing was sent. Run this close command again to send it; '
                                                     '--finish only verifies the archive.')
    if message is not None:
        result.update(operator_message_id=message['id'], operator_delivery=message['state'])
        if message['state'] in ('pending', 'uncertain', 'failed'):
            result.setdefault('operator_error', 'Codex close handoff has no confirmed delivery')
        elif message['state'] == 'done':
            result.update(status='closed', closed=True, archived=True, route_removed=True)
            result.pop('operator_error', None)
    elif 'closing_native_scope' in target:
        result.setdefault('operator_error', 'No dispatcher was confirmed for the native archive handoff')
    return result


USAGE_STATE_HELP = ('Broker state directory holding usage samples, when the broker runs with its own '
                    '--state-dir (default: socket path with .state suffix)')
COLLECTED_USAGE = {'codex': 'codex', 'agy': 'agy', 'claude-peer': 'claude'}  # transport -> provider the broker collects limits for


def message_usage(args, message):
    """Usage lines for a message that involves a collected provider (#32); None otherwise."""
    transports = {(message.get(k) or {}).get('transport') for k in ('route', 'return_route')}
    providers = sorted({COLLECTED_USAGE[t] for t in transports if t in COLLECTED_USAGE})
    if len(providers) > 1 and 'claude' in providers:
        providers.remove('claude')  # Claude lines only between Claude sessions (#83); others keep their shape.
    if not providers:
        return None
    briefs = [usage.brief(broker_state_dir(args), p) for p in providers]
    return briefs[0] if len(briefs) == 1 else briefs


def with_usage(args, message):
    found = message_usage(args, message)
    return message if found is None else {**message, 'usage': found}


def with_models(rows, policy, timeout, key='session'):
    """Annotate live rows with a fresh model reading; never cached as truth."""
    for row in rows:
        route = row if 'transport' in row else {'transport':{'claude':'claude-peer'}.get(row['provider'],row['provider']),
                                                 'session':row['id']}
        row['model'] = models.flag(policy, models.read(route, timeout))
    return rows


def add_broker_commands(sub):
    """The broker itself: serve, its retention and usage reads, ping, stop and the launchd service."""
    p = sub.add_parser('serve',help='Run the local broker in the foreground')
    p.add_argument('--max-messages',type=int,default=2048,help='Active-message cap; TTL mode refuses admission when no safely expired body exists')
    retention_mode = p.add_mutually_exclusive_group()
    retention_mode.add_argument('--retention-prepare',action='store_true',help='Warm up legacy timestamps without TTL deletion; current admission policy remains')
    retention_mode.add_argument('--retention-ttl',action='store_true',help='Opt in: remove submitted/received after 24h from creation; compact completed bodies with 7d lookup (preflight first)')
    p.add_argument('--state-dir',help='Private routing snapshot directory (default: socket path with .state suffix)')
    p.add_argument('--usage-interval',type=int,default=usage.DEFAULT_INTERVAL_MINUTES,
                   help=f'Minutes between limit reads (0 = off, minimum {usage.MIN_INTERVAL_MINUTES})')
    p.add_argument('--codex-executable',default='codex')
    p.add_argument('--codex-failure-interval',type=int,default=broker.codex_failures.DEFAULT_INTERVAL,
                   help='Seconds between read-only checks of registered Codex threads (0 = off)')
    p.add_argument('--agy-failure-interval',type=int,default=agy_live.DEFAULT_FAILURE_INTERVAL,
                   help='Seconds between read-only checks of registered Antigravity sessions (0 = off)')
    p.add_argument('--provider-retry-backoff',default=','.join(map(str,broker.provider_failures.DEFAULT_BACKOFF)),
                   help='Comma-separated positive delays before continuation attempts, in seconds')
    p.add_argument('--provider-retry-cap',type=int,default=broker.provider_failures.DEFAULT_CAP,
                   help='Maximum accepted continuation attempts in a failure episode')
    p.add_argument('--no-claude-live',dest='claude_live',action='store_false',
                   help='Read the Claude Code login from its ~/.claude.json cache only; never read its Keychain token')
    p = sub.add_parser('retention',help='Read-only counts-only retention preflight; never deletes or changes routing')
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--dry-run',action='store_true',help='Read checkpoint only; live waiters are invisible, counts are upper bounds')
    g.add_argument('--live',action='store_true',help='Use running broker planner including active waits')
    p.add_argument('--state-dir')
    p.add_argument('--max-messages',type=int,default=2048)
    p = sub.add_parser('session-usage', help='Read one local session record; starts no turn')
    p.add_argument('name', nargs='?')
    p.add_argument('--project')
    p.add_argument('--provider', choices=['codex', 'claude', 'agy'])
    p.add_argument('--id')
    p.add_argument('--prices', metavar='FILE')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('usage',help='Recorded subscription limits; reads the history file, starts nothing')
    p.add_argument('--provider',choices=['all', *usage.PROVIDERS],default='all')
    p.add_argument('--state-dir',help='Broker state directory (default: socket path with .state suffix)')
    p.add_argument('--since',default='6h',help='Burn-rate and reset window, e.g. 90m, 6h, 2d')
    p.add_argument('--json',action='store_true',help='Full records and summary')
    p.add_argument('--events',action='store_true',help='Reset events, early-reset intervals, the next-reset estimate and the spend/stop-risk horizons')
    p.add_argument('--refresh',action='store_true',help='Force a fresh Antigravity quota read before querying')
    p.add_argument('--seed-announcements',metavar='FILE',help='Merge promo-reset announcements (JSONL: at with UTC offset, note) into the state dir, then exit')
    p.add_argument('--report-claude',metavar='FILE',help="Record this Claude session's get_usage plan (JSON file, or - for stdin) as the current Claude login, then exit")
    sub.add_parser('ping')
    p = sub.add_parser('stop', help='Request a cooperative Codex stop, or stop the broker when no target is given')
    p.add_argument('name', nargs='?')
    p.add_argument('--project')
    p.add_argument('--reason')
    p.add_argument('--channel', action='store_true', help='Treat NAME as an active channel pinned to a Codex route')
    p = sub.add_parser('codex-hook', help='Plan or apply an opt-in Codex cooperative stop hook')
    p.add_argument('action', choices=('install', 'status', 'uninstall'))
    p.add_argument('--apply', action='store_true', help='Write the shown change to hooks.json')
    for cmd in ('install-service','uninstall-service'):
        p = sub.add_parser(cmd,help='Opt-in per-user launchd service management')
        p.add_argument('--state-dir')
        p.add_argument('--plist',help='Plist path (default: ~/Library/LaunchAgents/com.agent-bridge.broker.SOCKET_HASH.plist)')
        p.add_argument('--generate-only',action='store_true',help='Write/remove the plist only; never call launchctl')
        if cmd == 'install-service':
            p.add_argument('--max-messages',type=int,default=2048)
            mode = p.add_mutually_exclusive_group()
            mode.add_argument('--retention-prepare',action='store_true',help='Generate service arguments for non-deleting timestamp warm-up')
            mode.add_argument('--retention-ttl',action='store_true',help='Generate service arguments for opt-in TTL cleanup')


def add_session_commands(sub):
    """Routes and the sessions behind them: register, open, model, close."""
    p = sub.add_parser('register',help='Bind an unused project/name, retry its exact identity, or follow a Claude Desktop session after /clear')
    p.add_argument('name')
    p.add_argument('--project',required=True)
    p.add_argument('--transport',choices=['realtime','codex','claude','claude-peer','agy'],default='realtime')
    p.add_argument('--session')
    p.add_argument('--cwd')
    p.add_argument('--executable')
    p.add_argument('--discover',action='store_true')
    p.add_argument('--new',action='store_true',help='Open a new Antigravity, Claude Code, or Codex session and register it')
    p.add_argument('--title')
    p.add_argument('--model', help=f'New-session model (Codex: flag > AGENT_BRIDGE_CODEX_MODEL > policy defaults.codex > {codex_new.DEFAULT_MODEL})')
    p.add_argument('--effort', metavar='LEVEL', help='Codex: reasoning effort for the new session, one the chosen model advertises (default: Codex config)')
    p.add_argument('--timeout',type=float,help='Seconds to wait for desktop session creation (Codex: 300, others: 180)')
    p.add_argument('--host',choices=['desktop','ide'],default='desktop',help='Host for --new (claude-peer, agy): desktop app or IDE. Claude desktop needs Enter; Claude IDE, agy desktop and agy IDE do not')
    p.add_argument('--ide',choices=sorted(sessions.CLAUDE_IDES),help=f'IDE for --host ide (default {sessions.DEFAULT_IDE})')
    p.add_argument('--codex-mode',choices=['auto','shared','saved'],default='auto')
    p.add_argument('--state-dir',help='Broker state directory holding policy.json (default: socket path with .state suffix)')
    p = sub.add_parser('open',help='Open a new live session (Claude Code, Codex, Antigravity; desktop or IDE)')
    p.add_argument('--provider',choices=['agy','claude','codex'],default='agy')
    p.add_argument('--cwd',required=True)
    p.add_argument('--title')
    p.add_argument('--model', help=f'New-session model (Codex: flag > AGENT_BRIDGE_CODEX_MODEL > policy defaults.codex > {codex_new.DEFAULT_MODEL})')
    p.add_argument('--effort', metavar='LEVEL', help='Codex: reasoning effort for the new session, one the chosen model advertises (default: Codex config)')
    p.add_argument('--timeout',type=float,help='Seconds to wait for desktop session creation (Codex: 300, others: 180)')
    p.add_argument('--host',choices=['desktop','ide'],default='desktop',help='Host (claude, agy): desktop app or IDE. Claude desktop needs Enter; Claude IDE, agy desktop and agy IDE do not')
    p.add_argument('--ide',choices=sorted(sessions.CLAUDE_IDES),help=f'IDE for --host ide (default {sessions.DEFAULT_IDE})')
    p.add_argument('--state-dir')
    p.add_argument('--register', metavar='NAME', help='Codex: bind a verified new thread to an unused project/name')
    p.add_argument('--project', help='Project for --register')
    p.add_argument('--new', action='store_true', help='Codex: explicitly create despite a saved title/cwd match')
    p = sub.add_parser('reopen', help='Restore an archived Codex thread, Claude Desktop session or Antigravity conversation')
    p.add_argument('name')
    p.add_argument('--project', required=True)
    p.add_argument('--session', help='Exact UUID (defaults to the project retro session)')
    p.add_argument('--cwd', help='Existing absolute directory (defaults to the saved workspace)')
    p.add_argument('--title', help='Title override (defaults to the saved title)')
    p.add_argument('--timeout', type=float, default=60)
    p.add_argument('--state-dir', help='Broker state directory containing the project retro ledger')
    p = sub.add_parser('model',help="Read a participant's model, or switch it with --set (provider-neutral)")
    p.add_argument('name')
    p.add_argument('--project',required=True)
    p.add_argument('--set',dest='target')
    p.add_argument('--timeout',type=float,default=30)
    p.add_argument('--state-dir')
    p = sub.add_parser('archive-sweep', help='Review or apply a guarded Codex archive manifest')
    p.add_argument('--cwd-prefix', help='Absolute workspace prefix, matched by path components')
    p.add_argument('--apply', action='store_true', help='Apply a reviewed manifest')
    p.add_argument('--manifest', type=Path, help='Reviewed JSON manifest (required with --apply)')
    p.add_argument('--state-dir', help='Broker routing directory (defaults to the socket .state directory)')
    p.add_argument('--timeout', type=float, default=10, help='Seconds per Codex RPC')
    p = sub.add_parser('close',help="Close a participant's session without deleting it, then remove its route")
    p.add_argument('name',nargs='?')
    p.add_argument('--project')
    p.add_argument('--provider',choices=['agy','claude','codex'],
                   help='Archive an unregistered Antigravity session with --archive --provider agy --session UUID')
    p.add_argument('--session',metavar='UUID',
                   help='Session UUID for route-less close --archive --provider agy --session UUID')
    archive = p.add_mutually_exclusive_group()
    archive.add_argument('--archive',action='store_true',
                         help='Archive the session and clean its unprotected broker correspondence')
    archive.add_argument('--no-archive',dest='archive',action='store_false',default=False,
                         help='Close the session without archiving (the default)')
    archive.add_argument('--finish',metavar='CLOSE_ID',help='Verify the native Codex archive and remove the prepared route')
    p.add_argument('--handoff',action='store_true',help='Prepare a native Codex archive handoff with --archive')
    p.add_argument('--expect-session',metavar='UUID',help='Match the exact session (required with --finish)')
    p.add_argument('--requeue-self-archive', action='store_true',
                   help='With --finish, use the one operator-authorized requeue for an unconfirmed self-archive')
    p.add_argument('--saved-state',action='store_true',
                   help='Removed (#212): Agent Bridge never writes Codex state; the flag only reports that')
    p.add_argument('--keep-route',action='store_true',help='Close the session but keep the route registered')
    p.add_argument('--remove-worktree', action='store_true',
                   help='After verified close, remove the eligible linked worktree and retain unproven commits locally')
    p.add_argument('--landed-in', metavar='PR_OR_SHA',
                   help='With --remove-worktree, verify HEAD is an ancestor of this merged PR (#N, N, URL, or squash/head SHA)')
    p.add_argument('--timeout', type=float,
                   help=f'Seconds to wait (default: {broker.SELF_ARCHIVE_TIMEOUT} for queued Codex self-archive, '
                        '10 for other close paths)')
    g = p.add_mutually_exclusive_group()
    g.add_argument('--retro-file')
    g.add_argument('--no-retro',metavar='REASON')
    p.add_argument('--card',default=None)
    p.add_argument('--tower')
    p.add_argument('--urgency',choices=['stop','repeat','note'],default='note')
    p.add_argument('--tags',default='')
    p.add_argument('--notify')
    p.add_argument('--store')
    p.add_argument('--state-dir')
    p = sub.add_parser('close-operator', help='Claim an authorized Codex native archive handoff from its enrolled chat')
    p.add_argument('id', metavar='MESSAGE_ID')


def add_record_commands(sub):
    """Owner-private records: retrospectives, run receipts and verified handovers."""
    p = sub.add_parser('retro',help='Append and inspect project retrospectives')
    retro_sub = p.add_subparsers(dest='retro_cmd',required=True)
    for action in ('add','list','tally'):
        r = retro_sub.add_parser(action)
        r.add_argument('--project',required=True)
        r.add_argument('--store')
        r.add_argument('--state-dir')
        r.add_argument('--json',action='store_true')
        if action == 'add':
            for field in ('card','runner','model','from-file','urgency','tags'):
                r.add_argument('--'+field,required=True,**({'choices':['stop','repeat','note']} if field=='urgency' else {}))
            r.add_argument('--tower')
            r.add_argument('--session',default=os.environ.get('CODEX_THREAD_ID') or os.environ.get('CLAUDE_CODE_SESSION_ID'))
            r.add_argument('--notify')
        else:
            r.add_argument('--since')
            if action == 'list':
                r.add_argument('--tag')
                r.add_argument('--urgency',choices=['stop','repeat','note'])
    p = sub.add_parser('run',help='Capture a local command in an owner-private run receipt')
    p.add_argument('--label',required=True)
    p.add_argument('--cwd')
    p.add_argument('--state-dir')
    p.add_argument('command',nargs=argparse.REMAINDER)
    p = sub.add_parser('handover',help='Verify receipt-backed rows before one peer message')
    p.add_argument('action',nargs='?',choices=['check'])
    p.add_argument('--rows',required=True)
    p.add_argument('--head',required=True)
    p.add_argument('--state-dir')
    p.add_argument('--project')
    p.add_argument('--from',dest='sender')
    p.add_argument('--to',dest='recipient')
    p.add_argument('--card')
    p.add_argument('--note-file')


def add_lookup_commands(sub):
    """Reads of sessions, policy, routes and channels, and the two channel writes."""
    p = sub.add_parser('wake',help="Bring an idle-closed claude-peer session back in its own host; prints woken, already-live, unsupported, failed or uncertain")
    p.add_argument('name')
    p.add_argument('--project',required=True)
    p.add_argument('--timeout',type=float,default=sessions.WAKE_TIMEOUT,help='Seconds to wait for the woken session inbox')
    p = sub.add_parser('title',help="Label a claude-peer route's session with PROJECT/NAME in the resume picker (works on dead sessions)")
    p.add_argument('name')
    p.add_argument('--project',required=True)
    p.add_argument('--force',action='store_true',help='Replace a title the session already has')
    p = sub.add_parser('policy',help='Show the owner policy (defaults, denylist, open locks) the bridge enforces; read-only')
    p.add_argument('--state-dir')
    p = sub.add_parser('codex-model',help="Deprecated UUID alias for model NAME --set; changes next-turn settings")
    p.add_argument('id',metavar='SESSION_ID')
    p.add_argument('--model',required=True)
    p.add_argument('--timeout',type=float,default=10)
    p.add_argument('--state-dir')
    p = sub.add_parser('sessions',help='Discover real CLI sessions without starting a turn')
    p.add_argument('--provider',choices=['all','codex','claude','agy'],default='all')
    p.add_argument('--cwd')
    p.add_argument('--search')
    p.add_argument('--limit',type=int,default=100)
    p.add_argument('--codex-executable',default='codex')
    p.add_argument('--claude-executable',default='claude')
    p.add_argument('--codex-mode',choices=['auto','shared','saved'],default='auto')
    model_options = p.add_mutually_exclusive_group()
    model_options.add_argument('--with-model',action='store_true',help='Read the live model for each discovered session')
    model_options.add_argument('--no-model',action='store_false',dest='with_model',help='Skip live model reads (default)')
    p.set_defaults(with_model=False)
    p.add_argument('--state-dir')
    p = sub.add_parser('session')
    p.add_argument('provider',choices=['codex','claude','agy'])
    p.add_argument('id')
    p.add_argument('--executable')
    p.add_argument('--codex-mode',choices=['auto','shared','saved'],default='auto')
    for cmd in ('routes','channels'):
        p = sub.add_parser(cmd)
        p.add_argument('--project',required=True)
        if cmd == 'routes':
            p.add_argument('--no-model',action='store_true',help='Skip the live model reading')
            p.add_argument('--state-dir')
    p = sub.add_parser('channel-bind')
    p.add_argument('name')
    p.add_argument('--project',required=True)
    p.add_argument('--owner',required=True)
    p.add_argument('--description',required=True)
    p.add_argument('--expect-generation',type=int,default=0)
    p = sub.add_parser('channel-close')
    p.add_argument('name')
    p.add_argument('--project',required=True)
    p.add_argument('--expect-generation',type=int,required=True)


def add_message_commands(sub):
    """Correspondence: send, ask, reply, the reads and the delivery outcomes."""
    for cmd in ('send','ask'):
        p = sub.add_parser(cmd)
        p.add_argument('--project',required=True)
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument('--from',dest='sender')
        g.add_argument('--from-channel',dest='sender_channel')
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument('--to',dest='recipient')
        g.add_argument('--channel')
        p.add_argument('--file',required=True)
        p.add_argument('--key',required=True)
        g = p.add_mutually_exclusive_group()
        if cmd == 'send':
            g.add_argument('--one-way',action='store_true',help='Explicitly no answer requested')
        g.add_argument('--reply-deadline',dest='reply_deadline_seconds',type=float,help='Explicit reply lifetime in seconds (max 604800); local wait timeout is separate')
        p.add_argument('--state-dir',help=USAGE_STATE_HELP)
        if cmd=='ask':
            p.add_argument('--timeout',type=float,default=60)
    p = sub.add_parser('reply')
    p.add_argument('id')
    p.add_argument('--file',required=True)
    p.add_argument('--key',required=True)
    p.add_argument('--state-dir',help=USAGE_STATE_HELP)
    for cmd in ('watch','inbox'):
        p = sub.add_parser(cmd)
        p.add_argument('name',nargs='?')
        p.add_argument('--project',required=True)
        p.add_argument('--channel')
        if cmd=='watch':
            p.add_argument('--after',type=int)
            p.add_argument('--instance')
        else:
            p.add_argument('--session')
            p.add_argument('--all',action='store_true')
    p = sub.add_parser('wait')
    p.add_argument('id')
    p.add_argument('--timeout',type=float,default=60)
    for cmd in ('show','conversation','ack'):
        p = sub.add_parser(cmd)
        p.add_argument('id')
    p = sub.add_parser('receive-codex', help='Read one dispatched peer message from its addressed Codex thread')
    p.add_argument('id', metavar='MESSAGE_ID')
    p.add_argument('--reread', action='store_true', help='Explicitly recover the full retained text after a prior read')
    p = sub.add_parser('progress')
    p.add_argument('id')
    p.add_argument('--note',required=True)
    p = sub.add_parser('deliver')
    p.add_argument('id')
    p.add_argument('--dry-run',action='store_true')
    p.add_argument('--timeout',type=float,default=180)
    p = sub.add_parser('resolve')
    p.add_argument('id')
    p.add_argument('--state',choices=['pending','submitted','done'],required=True)
    p.add_argument('--note',required=True)
    p = sub.add_parser('wt',add_help=False,help='Agent worktrees: new, list, remove, sweep, adopt (bridge.py wt --help)')
    p.add_argument('wt_args',nargs=argparse.REMAINDER)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--socket',default=str(broker.DEFAULT_SOCKET))
    sub = parser.add_subparsers(dest='cmd',required=True)
    add_broker_commands(sub)
    add_session_commands(sub)
    add_record_commands(sub)
    add_lookup_commands(sub)
    add_message_commands(sub)
    return parser


def run_command(args):
    return receipts.run(broker_state_dir(args), args.label, args.cwd, args.command)


def handover_command(args):
    checked = receipts.check(broker_state_dir(args), args.rows, args.head)
    if args.action == 'check':
        output({'verified': True, 'head': args.head, 'rows': checked})
        return 0
    if not all(getattr(args, name) and getattr(args, name).strip()
               for name in ('project', 'sender', 'recipient', 'card')):
        raise ValueError('HANDOVER_UNVERIFIED: send requires --project, --from, --to and --card')
    note = None
    if args.note_file:
        with Path(args.note_file).expanduser().open(encoding='utf-8', newline='') as source:
            note = source.read()
    body = receipts.message(args.card, args.head, checked, note)
    # Identical verified content has one durable broker idempotency key. No retry on uncertainty.
    key_data = json.dumps([args.project, args.sender, args.recipient, body], ensure_ascii=False).encode('utf-8')
    sent = broker.request(args.socket, {'op': 'send', 'project': args.project,
        'sender': args.sender, 'recipient': args.recipient, 'body': body,
        'key': 'handover-' + hashlib.sha256(key_data).hexdigest()})
    output(push_if_peer(args.socket, refuse_uncertain_replay(sent)))
    return 0


def serve_command(args):
    if args.max_messages<1:
        raise ValueError('Message limit must be positive')
    if args.usage_interval and args.usage_interval<usage.MIN_INTERVAL_MINUTES:
        raise ValueError(f'Usage interval must be 0 (off) or at least {usage.MIN_INTERVAL_MINUTES} minutes')
    asyncio.run(broker.serve(args.socket,args.max_messages,args.state_dir,
                             args.usage_interval,args.codex_executable,args.claude_live,
                             args.codex_failure_interval,
                             tuple(int(value) for value in args.provider_retry_backoff.split(',')),
                             args.provider_retry_cap,
                             args.agy_failure_interval, args.retention_ttl, args.retention_prepare))
    return 0


def retention_command(args):
    if args.live:
        output(broker.request(args.socket, {'op': 'retention-plan'}))
    else:
        if not 1 <= args.max_messages <= 2048:
            raise ValueError('TTL active-message limit must be 1..2048')
        store = broker.message_store.MessageStore(broker_state_dir(args), args.max_messages)
        output(store.retention_dry_run())
    return 0


def session_usage_command(args):
    if args.name:
        if not args.project or args.provider or args.id:
            raise ValueError('Use NAME --project P or --provider PROVIDER --id ID')
        route = registered_route(args)
        provider = {'claude-peer': 'claude', 'claude': 'claude', 'codex': 'codex', 'agy': 'agy'}.get(route['transport'])
        if provider is None:
            raise ValueError('Registered transport has no session usage reader')
        sid = route['session']
    else:
        if not args.provider or not args.id or args.project:
            raise ValueError('Use NAME --project P or --provider PROVIDER --id ID')
        provider, sid = args.provider, args.id
    result = session_usage.query(provider, sid, args.prices)
    if args.json:
        output(result)
    else:
        print(session_usage.format_line(result), flush=True)
    return 0


def usage_command(args):
    state_dir = args.state_dir or Path(args.socket).expanduser().absolute().with_suffix('.state')
    if args.seed_announcements:
        output(usage.seed_announcements(state_dir, args.seed_announcements))
        return 0
    if args.report_claude:
        text = sys.stdin.read() if args.report_claude == '-' else Path(args.report_claude).read_text()
        try:
            payload = json.loads(text)
        except ValueError:
            raise ValueError('--report-claude takes a JSON get_usage plan') from None  # never echo the input
        output(usage.report_claude(state_dir, payload))
        return 0
    if args.refresh and args.provider in ('all', 'agy'):
        usage.refresh_agy(state_dir)
    records, summary, moment = usage.query(state_dir, args.since, args.provider)
    recommendation = usage.recommend(summary, moment) if args.provider == 'all' and not args.events else None
    if recommendation is not None and not args.json:
        print(usage.format_recommendation(recommendation), flush=True)
    warning = usage.claude_caller_warning(summary, args.provider)
    if warning and not args.json:
        print(warning, flush=True)  # Before any Claude bucket (#125).
    extra = {} if warning is None else {'warning': warning}
    if args.events:
        if args.json:
            output(dict(**extra, announcements=summary['announcements'],
                        buckets=[{key: row[key] for key in ('limit_id','slot','resets_at','events','early_reset',
                                                            'spend_horizon','spend_basis','stop_risk_horizon')}
                                 for row in summary['buckets']]))
        else:
            print(usage.format_events(summary, summary['announcements']), flush=True)
    elif args.json:
        cutoff = moment-usage.parse_since(args.since)
        payload = {k: v for k, v in summary.items() if k not in ('summaries', 'claude_ide')}
        if recommendation is not None:
            payload['recommend'] = recommendation
        hidden = {('claude', h['limit_id'], h['slot']) for h in (summary.get('claude_report') or {}).get('hidden', [])}
        output(dict(**extra, records=[r for r in records if usage.parse_time(r['observed_at'])>=cutoff
                                      and (r.get('provider'), r['limit_id'], r['slot']) not in hidden],
                    **payload))
    else:
        print(usage.format_summary(summary, moment), flush=True)
    return 0


def service_command(args):
    fields = dict(socket=args.socket, state_dir=args.state_dir, plist=args.plist,
                  generate_only=args.generate_only)
    if args.cmd == 'install-service':
        fields.update(max_messages=args.max_messages, retention_prepare=args.retention_prepare, retention_ttl=args.retention_ttl)
    output((service.install if args.cmd == 'install-service' else service.uninstall)(**fields))
    return 0


def open_command(args):
    if args.provider == 'codex':
        return open_codex_result(args)
    if args.register or args.project or args.new:
        raise ValueError('--register, --project and --new on open apply only to --provider codex')
    if args.effort is not None:
        raise ValueError(EFFORT_SCOPE)
    new_session_policy(args, args.provider)
    timeout = 180 if args.timeout is None else args.timeout
    result = sessions.open_session(args.provider,args.cwd,args.title,args.model,timeout,host=args.host,ide=args.ide)
    output(result)
    return 0


def retro_output_command(args):
    result = retro_command(args)
    if args.json or args.retro_cmd == 'add':
        output(result)
    elif args.retro_cmd == 'tally':
        for row in result:
            print(f"{row['tag']}\t{row['count']}\t{row['first']}\t{row['last']}\t{', '.join(str(c) for c in row['cards'])}")
    else:
        for row in result:
            print(f"{row['time']} {row['urgency']} {row['card']} {row['runner']} [{','.join(row['tags'])}]\n{row['text'] if row['text'] is not None else row['no_retro']}")
    return 0


def archive_sweep_command(args):
    if args.apply != (args.manifest is not None):
        raise ValueError('--apply and --manifest FILE must be supplied together')
    if not 0 < args.timeout <= 600:
        raise ValueError('Timeout must be between 0 and 600 seconds')
    path = codex_archive.sweep_store()
    directory = broker_state_dir(args).expanduser().resolve()
    prefix = codex_archive.absolute_path(args.cwd_prefix) if args.cwd_prefix is not None else None
    if not args.apply:
        output(codex_archive.plan(path, directory, prefix))
        return 0
    with args.manifest.expanduser().open(encoding='utf-8') as source:
        manifest = json.load(source)
    result = codex_archive.apply(path, directory, prefix, manifest, args.timeout)
    output(result)
    return int(not result['complete'])


def close_incomplete(result):
    return any(result.get(key) for key in ('cleanup_error', 'operator_error', 'archive_incomplete'))


def close_command(args):
    result = close_participant(args)
    output(result)
    return int(close_incomplete(result) or
               (args.remove_worktree and not result.get('worktree', {}).get('removed')))


def close_operator_command(args):
    caller = os.environ.get('CODEX_THREAD_ID')
    if not caller:
        raise ValueError('Run close-operator from the enrolled Codex Desktop chat')
    request = broker.request(args.socket, {'op':'close-operator', 'id':str(uuid.UUID(args.id)),
                              'operator_session':str(uuid.UUID(caller)),
                              'native_guard_version':broker.CLOSE_OPERATOR_GUARD_VERSION,
                              'cascade_guard_version':broker.CLOSE_OPERATOR_CASCADE_GUARD_VERSION})
    if request.get('released'):
        raise ValueError(f"{request['reason']} The claim was released and nothing was archived. Agent Bridge "
                         'tries the request again later; do not archive this thread from here.')
    target = request['target']
    cascade = request.get('cascade')
    try:
        if 'native_scope' in request:
            codex_archive.check_native_operator_processes(target, request['native_scope'], cascade=cascade)
        if cascade is not None:
            scoped_target = {**target, 'closing_native_scope': request['native_scope'],
                             'closing_reviewed_descendants': cascade['reviewed'],
                             'closing_cascade_deferred': cascade['deferred']}
            try:
                codex_archive.check_cascade_quiescence(scoped_target, time.monotonic() + broker.SELF_ARCHIVE_TIMEOUT)
            except codex_archive.DescendantRefusal as error:
                raise ValueError(f"{error.fields['reason']}. Closing route kept.") from None
    except ValueError as error:
        # Nothing was archived: give the claim back so a later handoff can be claimed (#377).
        try:
            broker.request(args.socket, {'op': 'close-operator-release', 'id': str(uuid.UUID(args.id)),
                                         'operator_session': str(uuid.UUID(caller)),
                                         'reason': str(error)[:300]})
        except (ValueError, OSError) as release_error:
            raise ValueError(f'{error} The claim could not be released: {release_error}') from None
        raise ValueError(f'{error} The claim was released; the next close --archive for this route '
                         'sends the handoff again.') from None
    output({key: target[key] for key in ('project', 'name', 'session', 'cwd')}
           | {'close_id': request['close_id']})
    return 0


def receive_codex_command(args):
    output(receive_codex(args))
    return 0


def wake_command(args):
    result = wake_participant(args)
    output(result)
    return 0 if result['state'] in ('woken','already-live') else 1


def title_command(args):
    route = registered_route(args)
    if route['transport'] != 'claude-peer':
        raise models.Unsupported(f"{route['transport']}: titles are set at creation; only claude-peer routes are labelled")
    found = label_claude(route, force=args.force)
    output({'name':args.name,'project':args.project,'session':route['session'],**found})
    return 0 if found['state'] != 'skipped' else 1


def policy_command(args):
    output(models.load_policy(broker_state_dir(args)))
    return 0


def model_command(args):
    if not 0 < args.timeout <= 3600:
        raise ValueError('Timeout must be between 0 and 3600 seconds')
    policy = models.load_policy(broker_state_dir(args))
    route = registered_route(args)
    if args.target is None:
        output({'name':args.name,**models.flag(policy, models.read(route, min(args.timeout, 30)))})
        return 0
    output({'name':args.name,**models.switch(route, args.target, policy, args.timeout, ModelRelay(args.socket))})
    return 0


def codex_model_command(args):
    policy = models.load_policy(broker_state_dir(args))
    route = {'transport':'codex','session':args.id}
    output(models.switch(route, args.model, policy, args.timeout))
    return 0


def sessions_command(args):
    result = sessions.discover(args.provider,args.cwd,args.search,args.limit,args.codex_executable,args.claude_executable,args.codex_mode)
    if args.with_model:
        policy = models.load_policy(broker_state_dir(args))
        for name in ('codex','agy','claude'):
            if name in result['providers']:
                with_models(result['providers'][name]['sessions'], policy, 10)
    output(result)
    return 1 if result['errors'] else 0


def session_command(args):
    output(sessions.inspect_session(args.provider,args.id,args.executable,args.codex_mode))
    return 0


REQUEST_OPS = {'ask': 'send'}
NOT_REQUEST_FIELDS = ('cmd', 'socket', 'file', 'discover', 'new', 'title', 'model', 'codex_mode', 'state_dir', 'no_model')


def request_fields(args):
    """The broker request a plain command sends: its own options under its operation name."""
    fields = {key: value for key, value in vars(args).items()
              if key not in NOT_REQUEST_FIELDS and not (key == 'timeout' and args.cmd == 'register')}
    fields['op'] = REQUEST_OPS.get(args.cmd, args.cmd)
    return fields


def message_fields(args):
    """request_fields for send, ask and reply, with the body read from --file."""
    fields = request_fields(args)
    if args.cmd in ('send', 'ask') and (fields.get('one_way') or fields.get('reply_deadline_seconds') is not None):
        # A distinct operation is rejected before mutation by older brokers,
        # including when the broker restarts between separate CLI calls.
        fields['op'] = 'send-with-retention'
    fields['body'] = sys.stdin.read() if args.file == '-' else Path(args.file).read_text(encoding='utf-8')
    return fields


def require_wait_timeout(args):
    if not 0 < args.timeout <= 3600:
        raise ValueError('Timeout must be between 0 and 3600 seconds')


def request_command(args):
    output(broker.request(args.socket, request_fields(args)))
    return 0


def stop_command(args):
    if args.name is None:
        if args.project is not None or args.reason is not None or args.channel:
            raise ValueError('A targeted stop needs NAME and --project')
        request = {'op': 'shutdown'}
    else:
        if args.project is None:
            raise ValueError('A targeted stop needs NAME and --project')
        request = {'op': 'codex-stop', 'name': args.name, 'project': args.project,
                   'reason': args.reason, 'channel': args.channel}
    output(broker.request(args.socket, request))
    return 0


def codex_hook_command(args):
    if args.action == 'status' and args.apply:
        raise ValueError('--apply is only available for install and uninstall')
    output(codex_hook.configure(args.action, args.apply, args.socket, sys.argv[0]))
    return 0


READ_STATES = frozenset(('received', 'in_progress', 'answered', 'done'))


def show_command(args):
    """`show ID`, plus whether a Codex recipient's thread has retrieved the message (issue #153).

    For a Codex route `submitted` only means the queue accepted the notice; `receive-codex`
    moves it to `received`. Derived here at print time; the broker payload is unchanged.
    """
    result = broker.request(args.socket, request_fields(args))
    route = result.get('route') if isinstance(result, dict) else None
    if isinstance(route, dict) and route.get('transport') == 'codex':
        if result.get('state') == 'submitted':
            result['read_by_recipient'] = False
        elif result.get('state') in READ_STATES:
            result['read_by_recipient'] = True
    output(result)
    return 0


CODEX_HEALTH_SECONDS = 2
# The operator dry run makes the full read-only queue checks, which have no limit of their own (#380).
CLOSE_OPERATOR_HEALTH_SECONDS = 10


def codex_delivery_health(budget=CODEX_HEALTH_SECONDS):
    """Which path a Codex delivery would take now, checked client-side within `budget` seconds.

    Read-only: connects to the legacy IPC socket and closes it without sending, then checks the
    Desktop queue store and its single owner. No codesign. The reason is a fixed string; paths,
    pids and ids never appear. Never raises. An owner check that has not finished within `budget`
    reports path `checking`: a slow read is no refusal, and deliveries make their own checks (#380).
    The verified Desktop and ChatGPT Dot pair is a usable path too, with a reason: a delivery also
    checks the writer lock of its own thread, and there is no thread here (#409).
    """
    started = time.monotonic()
    deadline = started + budget
    late = []
    try:
        client = codex_live.Client(timeout=budget / 4)
        try:
            client.connect()
            return {'path': 'ipc', 'reason': None}
        except codex_live.EndpointUnavailable as error:
            # Only a missing or unserved default socket falls back to the queue; delivery fails otherwise.
            if error.endpoint_name != error.DEFAULT:
                return {'path': 'unavailable', 'reason': 'non-default Codex configuration'}
            if not error.default_absent:
                return {'path': 'unavailable', 'reason': 'Codex IPC socket unusable'}
        finally:
            client.close()
        try:
            _, queue = codex_queue.default_stores()
        except ValueError:
            return {'path': 'unavailable', 'reason': 'non-default Codex configuration'}
        try:
            codex_preview.require_owned_store(queue)
        except (OSError, ValueError):
            return {'path': 'unavailable', 'reason': 'queue store missing or not owned'}

        def read(argv):
            remaining = deadline - time.monotonic()
            try:
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, 0)
                return codex_queue.checked_output(argv, timeout=remaining)
            except subprocess.TimeoutExpired:
                late.append(codex_queue.probe_stage(argv))  # Naming two holders swallows a timeout.
                raise

        try:
            owner = codex_queue.desktop_queue_owner(queue, read, unloaded_ok=True)
            if owner is None and late:
                raise codex_queue.OwnerProbeStillRunning(late[0])
        except codex_queue.OwnerProbeStillRunning as error:
            elapsed = time.monotonic() - started
            return {'path': 'checking',
                    'reason': f'queue owner check still running ({error.stage}, {elapsed:.1f} s)'}
        except (OSError, subprocess.SubprocessError, ValueError):
            owner = None
        if owner is None:  # Also a second app-server (another tool's `codex app-server`) holding the store.
            return {'path': 'unavailable', 'reason': 'no single Desktop queue owner'}
        return {'path': 'desktop-queue', 'reason': None}
    except Exception:
        return {'path': 'unavailable', 'reason': 'health check failed'}


def close_operator_health(args, budget=CODEX_HEALTH_SECONDS, wait=CLOSE_OPERATOR_HEALTH_SECONDS):
    """Whether an enrolled Codex close operator could take a handoff now (#196). Never raises.

    `none` when nobody is enrolled. A dry-run delivery checks the operator chat exists, is not
    archived and has a delivery path; the reason is a fixed string, never an id or path. A dry run
    still running after `wait` seconds reports state `checking` and is left to finish (#380).
    """
    try:
        status = broker.request(args.socket, {'op': 'close-operator-status', 'explicit': True})
    except ValueError as error:
        reason = 'broker cannot report it' if str(error) == 'Unknown operation' else 'enrollment invalid'
        return {'state': 'unavailable', 'reason': reason}
    except Exception:
        return {'state': 'unavailable', 'reason': 'health check failed'}
    operator = status.get('operator') if isinstance(status, dict) else None
    if operator is None:
        return {'state': 'none', 'reason': None}
    outcome = {}

    def dry_run():
        try:
            codex_live.deliver(operator['route'], str(uuid.uuid4()), '', budget, dry_run=True,
                               allow_queue=Path(args.socket).expanduser() == broker.DEFAULT_SOCKET,
                               close_handoff=True)
        except codex_live.ThreadArchived:
            outcome['result'] = {'state': 'unavailable', 'reason': 'operator chat is archived'}
        except codex_live.EndpointUnavailable:
            outcome['result'] = {'state': 'unavailable', 'reason': 'no Codex delivery path'}
        except Exception:
            outcome['result'] = {'state': 'unavailable', 'reason': 'operator chat cannot be reached'}
        else:
            outcome['result'] = {'state': 'ok', 'reason': None}

    started = time.monotonic()
    worker = threading.Thread(target=dry_run, daemon=True, name='close-operator-health')
    worker.start()
    worker.join(wait)
    if worker.is_alive():
        return {'state': 'checking',
                'reason': f'operator check still running ({time.monotonic() - started:.1f} s)'}
    return outcome.get('result', {'state': 'unavailable', 'reason': 'health check failed'})


def ping_command(args):
    result = broker.request(args.socket, request_fields(args))
    result['cli_build'] = broker.build_id()
    warning = build_skew(args.socket, result)
    if warning is not None:
        result['warning'] = warning
    if sys.platform == 'darwin':
        result['codex_delivery'] = codex_delivery_health()
        result['close_operator'] = close_operator_health(args)
    output(result)
    return 0


def routes_command(args):
    result = broker.request(args.socket, {**request_fields(args), 'include_turn_errors': True})
    for route in result:
        if route.get('transport') == 'codex' and route.get('cwd'):
            try:
                if not Path(route['cwd']).is_dir():
                    route['cwd_warning'] = f"Route cwd {route['cwd']} no longer exists."
            except OSError:
                pass  # An unreadable path does not establish that it is gone.
    if not args.no_model:
        with_models(result, models.load_policy(broker_state_dir(args)), 5)
    output(result)
    return 0


def register_command(args):
    if args.transport == 'codex' and args.new:
        return open_codex_result(args)
    if args.effort is not None:
        raise ValueError(EFFORT_SCOPE)
    if args.new and args.transport in ('agy', 'claude-peer'):
        validate_new_registration(args)
        require_free_registration_name(args.socket, args.project, args.name)
        new_session_policy(args, 'claude' if args.transport == 'claude-peer' else args.transport)
    observation = registration(args)  # Fills args.session and args.cwd before the request is built.
    result = register_route(args)
    if observation:
        result['discovery'] = observation
    if args.transport == 'claude-peer' and result.get('session'):
        result['title'] = label_claude(result)
    output(result)
    return 0


def reopen_command(args):
    result = reopen.reopen(args.socket, broker_state_dir(args), args.name, args.project,
                           session=args.session, cwd=args.cwd, title=args.title, timeout=args.timeout)
    output(result)
    return int('error' in result)


def deliver_command(args):
    try:
        result = deliver(args.socket, args.id, args.timeout, args.dry_run)
    except (TimeoutError, subprocess.TimeoutExpired) as error:
        return delivery_timeout(args.socket, args.id, error)
    output(result)
    return int(result['state'] in ('failed', 'uncertain') or result.get('reason') == ARCHIVED_REASON)


def watch_command(args):
    for event in broker.stream(args.socket, request_fields(args)):
        output(event)
    return 0


def refuse_uncertain_replay(sent):
    """A new message is always pending, so an uncertain claude-peer one is a same-key replay (#200).

    Answer like the first call did (exit 1, uncertain), so a caller retrying after a lost response
    never reads success. Nothing is pushed and nothing waits.
    """
    if sent['state'] == 'uncertain' and sent['route']['transport'] == 'claude-peer':
        raise ClaudeDispatchUnknown('replay', sent['id'])
    return sent


def delivery_state(path, mid, *, post=None):
    # An independent committed read with a short budget. Never infer that a
    # timed-out operation left the message in its previously observed state.
    try:
        fields = {'op': 'delivery-state', 'id': mid}
        if post is not None:
            fields['post'] = post
        result = broker.request(path, fields, timeout=0.25)
        return {'id': result['id'], 'state': result['state']}
    except (OSError, ValueError, KeyError, TypeError):
        return {'id': mid, 'state': 'unknown'}


def delivery_timeout(path, mid, error, *, stale=(), post=None):
    result = {'error': str(error), **delivery_state(path, mid, post=post), 'timed_out': True}
    if stale:
        result['stale_deliveries'] = stale
    output(result)
    return 1


def post_and_push(args, fields):
    # Supply the proposed ID before the only mutating call. A broker that
    # matches an idempotency key still returns the original ID on success.
    mid = str(uuid.uuid4())
    stale = ()
    pending_post = fields
    try:
        sent = broker.request(args.socket, {**fields, 'message_id': mid})
        mid = sent['id']
        pending_post = None
        stale = sent.get('stale_deliveries', ())
        result = push_if_peer(args.socket, refuse_uncertain_replay(sent))
    except (PushFailed, ClaudeDispatchUnknown) as error:
        error.stale_deliveries = stale
        raise
    except (TimeoutError, subprocess.TimeoutExpired) as error:
        delivery_timeout(args.socket, mid, error, stale=stale, post=pending_post)
        return None
    return {**result, 'stale_deliveries': stale} if stale else result


def send_command(args):
    sent = post_and_push(args, {**message_fields(args), 'warn_unwatched': True})
    if sent is None:
        return 1
    output(with_usage(args, sent))
    return 0


def wait_result(args, fields):
    result = broker.request(args.socket, fields, timeout=args.timeout + 5)
    output(result)
    return 2 if result['timed_out'] else 0


def ask_command(args):
    fields = message_fields(args)
    require_wait_timeout(args)
    sent = post_and_push(args, fields)
    if sent is None:
        return 1
    found = message_usage(args, sent)
    output({'type': 'sent', 'message': sent} | ({} if found is None else {'usage': found}))
    return wait_result(args, {'op': 'wait', 'id': sent['id'], 'timeout': args.timeout})


def wait_command(args):
    require_wait_timeout(args)
    return wait_result(args, request_fields(args))


COMMANDS = {
    'stop': stop_command, 'codex-hook': codex_hook_command,
    'run': run_command, 'handover': handover_command, 'serve': serve_command,
    'retention': retention_command, 'session-usage': session_usage_command, 'usage': usage_command,
    'install-service': service_command, 'uninstall-service': service_command,
    'open': open_command, 'register': register_command, 'reopen': reopen_command,
    'retro': retro_output_command, 'archive-sweep': archive_sweep_command, 'close': close_command, 'close-operator': close_operator_command,
    'receive-codex': receive_codex_command, 'wake': wake_command, 'title': title_command,
    'policy': policy_command, 'model': model_command, 'codex-model': codex_model_command,
    'sessions': sessions_command, 'session': session_command,
    'deliver': deliver_command, 'watch': watch_command,
    'send': send_command, 'reply': send_command, 'ask': ask_command, 'wait': wait_command,
    'ping': ping_command, 'routes': routes_command, 'show': show_command,
    # Plain requests: the parsed options are the broker operation.
    **{name: request_command for name in ('channels', 'channel-bind', 'channel-close', 'inbox',
                                          'conversation', 'ack', 'progress', 'resolve')},
}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['wt']:  # Own parser, so `wt --help` and leading options reach it.
        return wt.main(argv[1:],prog='bridge.py wt')
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd=='wt':
        return wt.main(args.wt_args,prog='bridge.py wt')
    try:
        return COMMANDS[args.cmd](args)
    except KeyboardInterrupt:
        return 130
    except ClaudeDispatchUnknown as error:
        result = {'error':str(error), 'stage':error.stage, 'uncertain':True,
                  **delivery_state(args.socket, error.mid)}
        if getattr(error, 'stale_deliveries', None):
            result['stale_deliveries'] = error.stale_deliveries
        output(result)
        return 1
    except PushFailed as error:
        message = error.message
        if message['route']['transport'] == 'codex':
            message = {k:message[k] for k in ('id','state','route')}
        result = {'error':str(error),'push_failed':True,'message':message}
        if getattr(error, 'stale_deliveries', None):
            result['stale_deliveries'] = error.stale_deliveries
        if error.message.get('reason') == ARCHIVED_REASON:
            message['reason'] = result['reason'] = ARCHIVED_REASON
        found = message_usage(args, error.message)
        output(result if found is None else {**result, 'usage': found})
        return 1
    except models.Unsupported as error:
        output({'error':str(error),'unsupported':True})
        return 1
    except agy_live.ArchiveUncertain as error:
        target = ({'name': args.name} if getattr(args, 'name', None)
                  else {'provider': getattr(args, 'provider', None), 'session': getattr(args, 'session', None)})
        output({'error':str(error),'uncertain':True,**target})
        return 1
    except models.SwitchError as error:
        if args.cmd == 'codex-model':
            output({'error':str(error),'uncertain':error.uncertain,'session':args.id,'model':args.model})
            return 1
        output({'error':str(error),'uncertain':error.uncertain,'name':args.name,'model':args.target})
        return 1
    except codex_new.ModelSwitchError as error:
        output({'error':str(error),'uncertain':error.uncertain,'session':args.id,'model':args.model})
        return 1
    except codex_new.CreationError as error:
        output({'error':str(error),'uncertain':error.uncertain,'session':error.session,
                'created':error.created,'adopted':error.adopted,'registered':False,'stage':error.stage})
        return 130 if error.cancelled else 1
    except (ValueError,OSError,subprocess.TimeoutExpired,KeyError,TypeError) as error:
        output(with_skew(args, {'error':str(error)}, error))
        return 1


if __name__=='__main__':
    raise SystemExit(main())
