"""Restore one exact Codex thread through the native CLI, then bind its route."""
from contextlib import contextmanager
import fcntl
import math
import os
from pathlib import Path
import shlex
import stat
import subprocess
import tempfile
import time
import uuid

import broker
import codex_archive
import codex_preview
import codex_queue
import codex_rollout
import retros
import session_usage
import sessions


class Refusal(ValueError):
    """A fixed, caller-facing precondition or readback failure."""


def session_id(explicit, state_dir, project, name):
    if explicit is not None:
        return str(uuid.UUID(explicit))
    # Use the broker's canonical project ledger, not a caller's retro override.
    ledger = state_dir / 'retros' / f'{project}.jsonl'
    candidates = list(dict.fromkeys(str(uuid.UUID(row['session']))
                                   for row in reversed(retros.rows(ledger, project))
                                   if row['runner'] == name and row.get('session')))
    if len(candidates) > 1:
        raise Refusal('Select a --session from the matching retro sessions ' + ', '.join(candidates))
    if not candidates:
        raise Refusal('Provide --session because no retro session matches this route')
    return candidates[0]


def workspace(value, *, inherited):
    path = Path(value)
    if not path.is_absolute() or not path.is_dir():
        if inherited:
            raise Refusal('Saved workspace is missing. Pass --cwd with an existing absolute directory')
        raise Refusal('--cwd must be an existing absolute directory')
    return path.resolve(strict=True)


def require_codex(snapshot, sid):
    if snapshot is not None and sid in snapshot.rows:
        return
    if next(sessions.claude_projects_dir().glob(f'*/{sid}.jsonl'), None) is not None:
        raise Refusal('Claude session reopen is tracked in #345')
    # Reuse offline identity lookup, without making a live provider call.
    try:
        session_usage._agy_record_path(sid)
    except ValueError:
        pass
    else:
        raise Refusal('Antigravity session reopen is tracked in #344')
    raise Refusal('No saved Codex thread matches this exact session')


def preflight_routes(routes, project, name, sid, descendants):
    holder = next((row for row in routes if (row['project'], row['name']) == (project, name)), None)
    aliases = [row for row in routes if row['transport'] == 'codex'
               and row['session'] in descendants | {sid}]
    if (holder is not None and 'closing' in holder) or any('closing' in row for row in aliases):
        raise Refusal(broker.CLOSING_ROUTE_ERROR)
    if holder is not None:
        return {key: holder.get(key) for key in ('transport', 'session', 'cwd')}, aliases
    return None, aliases


@contextmanager
def native_lock():
    # One nonblocking lock for CLI and MCP on this host. Never unlink it while in use.
    path = Path(tempfile.gettempdir()) / f'agent-bridge-reopen-{os.getuid()}.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise Refusal('The Codex reopen lock is not owner-private')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refusal('Another Agent Bridge reopen is in progress') from None
        yield
    finally:
        os.close(fd)


def native_change(executable, sid, folder, moved, title, remaining):
    with sessions.CodexClient(executable, mode='saved', timeout=remaining()) as client:
        if moved:
            client.timeout = remaining()
            response = client.call('thread/resume', {'threadId': sid, 'cwd': str(folder)})
            thread = response.get('thread') or {}
            if thread.get('id') != sid or response.get('cwd') != str(folder) or thread.get('cwd') != str(folder):
                raise Refusal('Codex did not confirm the exact thread and requested workspace')
        if title is not None:
            client.timeout = remaining()
            client.call('thread/name/set', {'threadId': sid, 'name': title})


def native_title(executable, sid, folder, title, remaining):
    # Codex stores its displayed thread name separately from the SQLite
    # preview title. Read it from a fresh provider client after any writes.
    with sessions.CodexClient(executable, mode='saved', timeout=remaining()) as client:
        thread = client.call('thread/read', {'threadId': sid, 'includeTurns': False})['thread']
    if thread['id'] != sid or Path(thread['cwd']).resolve() != folder:
        raise Refusal('Codex did not return the exact thread and workspace when reading the title')
    name = thread.get('name')
    if title is not None and name != title:
        raise Refusal('Codex name readback differs from the requested title')
    return name


def reopen(socket, state_dir, name, project, *, session=None, cwd=None, title=None, timeout=60,
           authorize=None):
    result = {'stage': 'input', 'restored': False, 'registered': False,
              'uncertain': False, 'restored_descendants': []}
    deadline = time.monotonic() + timeout

    def remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise TimeoutError('Reopen timed out')
        return budget

    def request(fields):
        return broker.request(socket, fields, deadline=deadline)

    def readback(state, sid, descendants):
        after = codex_archive.preview_snapshot(state, include_rollouts=True)
        thread = after.rows.get(sid)
        if not thread or thread['archived']:
            raise Refusal('Codex did not confirm the restored archive bit')
        with codex_rollout.bound_rollout(after.rollouts[sid], sid):
            pass
        if not descendants <= after.rows.keys():
            raise Refusal('Codex descendant archive status could not be read back')
        return after

    try:
        if not math.isfinite(timeout) or not 0 < timeout <= 180:
            raise Refusal('--timeout must be greater than zero and at most 180 seconds')
        if title is not None and (not title.strip() or '\x00' in title):
            raise Refusal('--title must be nonblank')
        broker.identifier(name)
        broker.identifier(project)
        result['stage'] = 'session'
        sid = result['session'] = session_id(session, state_dir, project, name)
        with native_lock():
            state = codex_archive.sweep_store()
            before = (codex_archive.preview_snapshot(state, include_rollouts=True)
                      if state.exists() else None)
            require_codex(before, sid)
            original = before.rows[sid]
            descendants = before.descendants(sid)
            if not descendants <= before.rows.keys():
                raise Refusal('Codex spawn tree has a missing descendant record')
            result['stage'] = 'routes'
            routes = request({'op': 'reopen-routes', 'project': project, 'sessions': sorted(descendants | {sid})})
            # Route occupation wins over missing/invalid workspace.
            saved = Path(original['cwd']).resolve()
            conflict, aliases = preflight_routes(routes, project, name, sid, descendants)
            if conflict is not None:
                result['route_conflict'] = conflict
                raise Refusal(broker.REGISTER_CONFLICT_ERROR)
            result['stage'] = 'workspace'
            folder = workspace(original['cwd'] if cwd is None else cwd, inherited=cwd is None)
            if folder != saved and any(row['session'] == sid for row in aliases):
                raise Refusal('Changing cwd would invalidate another registered route for this thread')
            if authorize:
                authorize(original, folder, [before.rows[descendant] for descendant in descendants])
            if not original['archived']:
                raise Refusal('The Codex thread is already unarchived. Use register --discover if needed')
            result['stage'] = 'preflight'
            default_state, _ = codex_queue.default_stores()
            executable = str(codex_queue.CLI)
            codex_queue.check_cli_signature()
            if state != default_state or codex_preview.state_path(executable, timeout=remaining()) != state:
                raise Refusal('Reopen requires the bundled CLI and its default local Desktop state store')
            if not codex_rollout.archive_proof(before.rollouts[sid], sid)['verified']:
                raise Refusal('The exact archived Codex rollout could not be verified')
            result['stage'] = 'unarchive'
            budget = remaining()
            result['uncertain'] = True
            result['readback'] = shlex.join(['session-usage', '--provider', 'codex', '--id', sid, '--json'])
            # Use the same working directory/configuration as the saved-config
            # preflight. The requested workspace is applied by thread/resume.
            completed = subprocess.run([executable, 'unarchive', sid],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=budget, check=False)
            if completed.returncode:
                raise Refusal(f'Codex unarchive exited {completed.returncode}. Inspect readback before any further action')
            result['stage'] = 'readback'
            after = readback(state, sid, descendants)
            result.update(restored=True, uncertain=False,
                          restored_descendants=sorted(child for child in descendants
                                                      if before.rows[child]['archived']
                                                      and not after.rows[child]['archived']))
            result.pop('readback')
            result['stage'] = 'settings'
            if folder != saved or title is not None:
                native_change(executable, sid, folder, folder != saved, title, remaining)
                readback(state, sid, descendants)
            name_readback = native_title(executable, sid, folder, title, remaining)
            route = {'project': project, 'name': name, 'transport': 'codex', 'session': sid, 'cwd': str(folder)}
            result['stage'] = 'delivery_check'
            _, archived = codex_queue.check_saved_route(route, state)
            if archived:
                raise Refusal('Codex archived the thread again before registration')
            result['stage'] = 'registration'
            remaining()
            try:
                registered = request({'op': 'register', 'require_unused': True, **route})
                if any(registered.get(key) != value for key, value in route.items()):
                    raise broker.BrokerResponseError('Unexpected register result')
            except (ValueError, OSError, TypeError, AttributeError, KeyboardInterrupt) as error:
                if isinstance(error, broker.BrokerConnectError):
                    raise Refusal('Broker unavailable before registration') from None
                if str(error) in (broker.REGISTER_CONFLICT_ERROR, broker.CLOSING_ROUTE_ERROR):
                    raise Refusal(str(error)) from None
                result['uncertain'] = True
                raise Refusal('Registration could not be confirmed. Inspect routes before binding') from None
            result.update(stage='complete', registered=True, cwd=str(folder), title=name_readback)
    except Refusal as error:
        result['error'] = str(error)
    except codex_queue.QueueUnavailable as error:
        result['error'] = error.summary
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError,
            RuntimeError, KeyboardInterrupt):
        result['error'] = {
            'input': 'Invalid reopen arguments',
            'session': 'The saved session or project retro could not be verified',
            'routes': 'The broker routes could not be verified',
            'workspace': 'The requested workspace could not be verified',
            'preflight': 'The default Codex Desktop state could not be verified',
            'unarchive': 'Codex unarchive could not be confirmed. Inspect readback before any further action',
            'readback': 'The restored Codex thread or active rollout could not be verified',
            'settings': 'Codex workspace or title update could not be confirmed',
            'delivery_check': 'The restored Codex route did not pass the delivery workspace check',
        }.get(result['stage'], 'Reopen could not be confirmed')
    if result['restored'] and result['stage'] == 'registration':
        result['recovery'] = shlex.join(['register', name, '--project', project, '--transport',
                                        'codex', '--session', sid, '--discover'])
    return result
