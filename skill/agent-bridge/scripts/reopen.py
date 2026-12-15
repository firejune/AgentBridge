"""Restore one exact archived Codex thread, Claude Desktop session or Antigravity conversation and verify its state."""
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

import agy_live
import broker
import codex_archive
import codex_preview
import codex_queue
import codex_rollout
import retros
import session_usage
import sessions


# Claude Desktop saves a session 1 s after it goes idle (3 s while running), so a restore
# is accepted only after isArchived=false still reads back over a longer window.
CLAUDE_SETTLE = sessions.ARCHIVE_SETTLE_SECONDS
CLAUDE_POLL = sessions.ARCHIVE_SETTLE_POLL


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


def claude_transcript(sid):
    return next(sessions.claude_projects_dir().glob(f'*/{sid}.jsonl'), None) is not None


def detect_provider(snapshot, sid):
    if snapshot is not None and sid in snapshot.rows:
        return 'codex'
    if claude_transcript(sid):
        return 'claude'
    # Reuse offline identity lookup before making any live Antigravity RPC.
    try:
        session_usage._agy_record_path(sid)
    except ValueError:
        if os.environ.get('AGENT_BRIDGE_AGY_URL'):
            return 'agy'
    else:
        return 'agy'
    raise Refusal('No saved Codex, Claude or Antigravity session matches this exact session')


def preflight_routes(routes, project, name, sid, descendants=frozenset(), *, transport='codex'):
    holder = next((row for row in routes if (row['project'], row['name']) == (project, name)), None)
    aliases = [row for row in routes if row['transport'] == transport
               and row['session'] in set(descendants) | {sid}]
    if (holder is not None and 'closing' in holder) or any('closing' in row for row in aliases):
        raise Refusal(broker.CLOSING_ROUTE_ERROR)
    if holder is not None:
        return {key: holder.get(key) for key in ('transport', 'session', 'cwd')}
    if aliases:
        if transport == 'claude-peer':
            raise Refusal('A registered route already binds this Claude session')
        if transport == 'agy':
            raise Refusal('A registered route already binds this Antigravity session')
        raise Refusal('A registered route already binds this Codex thread or one of its descendants')
    return None


@contextmanager
def native_lock():
    # One nonblocking lock for CLI and MCP on this host. Never unlink it while in use.
    path = Path(tempfile.gettempdir()) / f'agent-bridge-reopen-{os.getuid()}.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise Refusal('The reopen lock is not owner-private')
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


def claude_readback(sid, host, left):
    """Wait for Desktop's own save of isArchived=false, then require it across the settle window.

    A missing or unreadable read is retried (Desktop may be mid-save); a flip back to archived or a
    different Desktop session is a refusal. Never opens the link again."""
    restored_at = None
    while True:
        found = sessions.find_claude_desktop_session(sid, require_unique_cwd=True)
        now = time.monotonic()
        if found is not None:
            if found['host_session_id'] != host:
                raise Refusal('A different Claude Desktop session now claims this CLI session. '
                              'Inspect it in Claude Desktop before any further action')
            if found['archived'] and restored_at is not None:
                raise Refusal('Claude Desktop archived the session again during the settle window. '
                              'Inspect it in Claude Desktop before any further action')
            if not found['archived'] and restored_at is None:
                restored_at = now
            if restored_at is not None and now - restored_at >= CLAUDE_SETTLE:
                return found
        if left() <= CLAUDE_POLL:
            raise Refusal('Claude Desktop did not read back isArchived=false before the timeout. '
                          'Inspect the session in Claude Desktop before any further action')
        time.sleep(CLAUDE_POLL)


def reopen_claude(result, request, left, sid, name, project, cwd, title, authorize):
    """Restore through Desktop's own resume link: Desktop unarchives the session it holds and saves it."""
    result['transport'] = 'claude-peer'
    if any(row['sessionId'] == sid for row in sessions.claude_live_records(sessions.claude_sessions_dir())):
        raise Refusal('The Claude session is running, so it is not archived. Use register --discover if needed')
    desktop = sessions.find_claude_desktop_session(sid, require_unique_cwd=True)
    if desktop is None:
        raise Refusal('No Claude Desktop session maps to this CLI session. Only Claude Desktop archives can be reopened')
    if desktop['scheduled_task']:
        raise Refusal('The Claude session belongs to a scheduled task. Claude Desktop starts those with '
                      'the cross-session inbox off')
    result['stage'] = 'routes'
    routes = request({'op': 'reopen-routes', 'project': project, 'sessions': [sid]})
    conflict = preflight_routes(routes, project, name, sid, set(), transport='claude-peer')
    if conflict is not None:
        result['route_conflict'] = conflict
        raise Refusal(broker.REGISTER_CONFLICT_ERROR)
    result['stage'] = 'workspace'
    if not isinstance(desktop['cwd'], str):
        raise Refusal('Claude Desktop metadata does not name one saved workspace')
    saved = Path(desktop['cwd'])
    if not saved.is_absolute() or not saved.is_dir():
        raise Refusal('Saved workspace is missing. Claude Desktop cannot move the session, so restore that directory first')
    saved = saved.resolve(strict=True)
    folder = saved if cwd is None else workspace(cwd, inherited=False)
    if folder != saved:
        raise Refusal('Claude Desktop cannot move a session to another workspace. Omit --cwd or pass the saved workspace')
    if authorize:
        authorize({'cwd': str(saved)}, folder, [])
    if not desktop['archived']:
        raise Refusal('The Claude Desktop session is already unarchived. Use register to bind it if needed')
    result['stage'] = 'unarchive'
    result['uncertain'] = True
    try:
        # Desktop's resume link adopts the CLI session it already holds and unarchives it in the
        # app (LocalSessionManager.unarchiveSession), which saves isArchived=false itself. An
        # outside write of the flag would be overwritten by the app's next save.
        sessions.open_url_background(f'claude://resume?session={sid}',
                                     timeout=max(sessions.WAKE_OPEN_FLOOR, min(sessions.WAKE_OPEN_TIMEOUT, left())))
    except sessions.DiscoveryError as error:
        result['uncertain'] = False
        raise Refusal(f'The Claude Desktop resume link was not opened: {error}') from None
    result['stage'] = 'readback'
    found = claude_readback(sid, desktop['host_session_id'], left)
    result.update(restored=True, uncertain=False)
    result['stage'] = 'settings'
    if title is not None:
        written = sessions.claude_title(sid, title, force=True)
        if written['state'] not in ('written', 'kept'):
            raise Refusal(f'The Claude session title was not written: {written.get("reason")}')
    recovery = shlex.join(['register', name, '--project', project, '--transport', 'claude-peer',
                           '--session', sid, '--cwd', str(folder)])
    result.update(stage='restored', cwd=str(folder),
                  title=title.strip() if title is not None else found.get('title'), recovery=recovery)


CLAUDE_ERRORS = {
    'routes': 'The broker routes could not be verified',
    'workspace': 'The requested workspace could not be verified',
    'unarchive': 'The Claude Desktop resume link could not be confirmed. Inspect the session in Claude Desktop '
                 'before any further action',
    'readback': 'The restored Claude Desktop session could not be read back. Inspect it in Claude Desktop '
                'before any further action',
    'settings': 'The Claude session title could not be confirmed',
}


def agy_descendants(sid, summaries):
    """Every conversation whose parent or root chain reaches `sid`."""
    if not isinstance(summaries, dict):
        return set()
    found = set()
    for other, item in summaries.items():
        if other == sid:
            continue
        seen, stack = {other}, list(agy_live._parent_ids(item))
        while stack:
            parent = stack.pop()
            if parent in seen:
                continue
            if parent == sid:
                found.add(other)
                break
            seen.add(parent)
            stack.extend(agy_live._parent_ids(summaries.get(parent)))
    return found


def _reopen_agy(request, result, name, project, sid, cwd, title, remaining, authorize):
    result['stage'] = 'preflight'
    server, row = agy_live.resolve_agy(sid, timeout=remaining(), require_cwd=True)
    if row['status'] == 'running':
        raise Refusal('The Antigravity session is running; reopen it after the turn ends')
    # Restoring a parent also brings back its idle descendants, so their bindings count too.
    descendants = agy_descendants(sid, server.get('summaries'))
    result['stage'] = 'routes'
    routes = request({'op': 'reopen-routes', 'project': project, 'sessions': [sid, *sorted(descendants)],
                      'transport': 'agy'})
    conflict = preflight_routes(routes, project, name, sid, descendants, transport='agy')
    if conflict is not None:
        result['route_conflict'] = conflict
        raise Refusal(broker.REGISTER_CONFLICT_ERROR)
    result['stage'] = 'workspace'
    saved = workspace(row['cwd'], inherited=True)
    folder = workspace(row['cwd'] if cwd is None else cwd, inherited=cwd is None)
    if folder != saved:
        raise Refusal('Antigravity conversations cannot move to a different workspace; '
                      'omit --cwd or pass the saved workspace')
    if authorize:
        authorize({'cwd': str(saved)}, folder, [])
    if not row.get('archived'):
        raise Refusal('The Antigravity session is already unarchived. Use register --discover if needed')
    summary = (server.get('summaries') or {}).get(sid) or {}
    before_annotations = summary.get('annotations') if isinstance(summary.get('annotations'), dict) else {}
    if before_annotations.get('archived') is not True:
        raise Refusal('This Antigravity session is hidden by an archived parent conversation; '
                      'reopen the parent instead')
    result['stage'] = 'unarchive'
    annotations = {'archived': False}
    clean_title = title.strip() if title is not None else None
    if clean_title is not None:
        annotations['title'] = clean_title
    budget = remaining()
    result['uncertain'] = True
    result['readback'] = shlex.join(['session', 'agy', sid])
    try:
        agy_live.rpc_call(
            server['url'], server['csrf'], 'UpdateConversationAnnotations',
            {'cascadeId': sid, 'annotations': annotations, 'mergeAnnotations': True},
            timeout=budget,
        )
    except agy_live.DeliveryError:
        raise Refusal('Antigravity restore failed after it was sent; inspect readback before any '
                      'further action') from None
    result['stage'] = 'readback'
    try:
        data = agy_live.rpc_call(server['url'], server['csrf'], 'GetAllCascadeTrajectories', {},
                                 timeout=remaining())
    except agy_live.DeliveryError:
        raise Refusal('Antigravity restore was sent but could not be read back; inspect readback '
                      'before any further action') from None
    summaries = agy_live.trajectory_summaries(data)
    after_item = (summaries or {}).get(sid)
    if not isinstance(after_item, dict):
        raise Refusal('Antigravity did not return the restored conversation on readback')
    after_annotations = after_item.get('annotations') if isinstance(after_item.get('annotations'), dict) else {}
    if (after_annotations.get('archived') is True
            or agy_live._is_effectively_archived(sid, after_item, summaries)):
        raise Refusal('Antigravity did not confirm the restored archive bit')
    result.update(restored=True, uncertain=False)
    result.pop('readback', None)
    if clean_title is not None and after_annotations.get('title') != clean_title:
        raise Refusal('Antigravity title readback differs from the requested title')
    name_readback = after_annotations.get('title') or after_item.get('summary') or row.get('name')
    route = {'project': project, 'name': name, 'transport': 'agy', 'session': sid, 'cwd': str(folder)}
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


def reopen(socket, state_dir, name, project, *, session=None, cwd=None, title=None, timeout=60,
           authorize=None):
    result = {'stage': 'input', 'restored': False, 'registered': False,
              'uncertain': False, 'restored_descendants': []}
    deadline = time.monotonic() + timeout
    provider = None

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
            provider = detect_provider(before, sid)
            if provider == 'claude':
                reopen_claude(result, request, lambda: deadline - time.monotonic(),
                              sid, name, project, cwd, title, authorize)
                return result
            if provider == 'agy':
                _reopen_agy(request, result, name, project, sid, cwd, title, remaining, authorize)
                return result
            original = before.rows[sid]
            descendants = before.descendants(sid)
            if not descendants <= before.rows.keys():
                raise Refusal('Codex spawn tree has a missing descendant record')
            result['stage'] = 'routes'
            routes = request({'op': 'reopen-routes', 'project': project, 'sessions': sorted(descendants | {sid})})
            # Route occupation wins over missing/invalid workspace.
            saved = Path(original['cwd']).resolve()
            conflict = preflight_routes(routes, project, name, sid, descendants)
            if conflict is not None:
                result['route_conflict'] = conflict
                raise Refusal(broker.REGISTER_CONFLICT_ERROR)
            result['stage'] = 'workspace'
            folder = workspace(original['cwd'] if cwd is None else cwd, inherited=cwd is None)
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
            # The CLI restored the files. A saved-workspace check cannot tell
            # whether the running Desktop has loaded the restored thread (#347).
            recovery = shlex.join(['register', name, '--project', project, '--transport',
                                   'codex', '--session', sid, '--discover'])
            result.update(stage='desktop_resume_required', cwd=str(folder), title=name_readback,
                          recovery=recovery, error='Reload Codex Desktop if the exact restored thread '
                          'is not visible. Run recovery to register the route. If the first message '
                          'stays queued under "Queue paused because the turn was interrupted", '
                          'press Resume once in that thread.')
    except Refusal as error:
        result['error'] = str(error)
    except agy_live.DeliveryError:
        result['error'] = 'The Antigravity language server could not be reached or verified'
    except codex_queue.QueueUnavailable as error:
        result['error'] = error.summary
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError,
            RuntimeError, KeyboardInterrupt):
        claude = result.get('transport') == 'claude-peer' and result['stage'] in CLAUDE_ERRORS
        result['error'] = CLAUDE_ERRORS[result['stage']] if claude else {
            'input': 'Invalid reopen arguments',
            'session': 'The saved session or project retro could not be verified',
            'routes': 'The broker routes could not be verified',
            'workspace': 'The requested workspace could not be verified',
            'preflight': ('The Antigravity session could not be verified' if provider == 'agy'
                          else 'The default Codex Desktop state could not be verified'),
            'unarchive': ('Antigravity restore could not be confirmed. Inspect readback before any further action'
                          if provider == 'agy' else
                          'Codex unarchive could not be confirmed. Inspect readback before any further action'),
            'readback': ('The restored Antigravity conversation could not be verified' if provider == 'agy'
                         else 'The restored Codex thread or active rollout could not be verified'),
            'settings': 'Codex workspace or title update could not be confirmed',
            'delivery_check': 'The restored Codex route did not pass the delivery workspace check',
            'registration': 'Registration could not be confirmed. Inspect routes before binding',
        }.get(result['stage'], 'Reopen could not be confirmed')
    if provider == 'agy' and result['restored'] and result['stage'] == 'registration':
        result['recovery'] = shlex.join(['register', name, '--project', project, '--transport',
                                        'agy', '--session', result['session'], '--discover'])
    return result
