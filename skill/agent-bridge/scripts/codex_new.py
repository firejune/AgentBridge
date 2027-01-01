"""Create a persistent thread with the public app-server API, then adopt it in Desktop.

The creator is an ordinary, short-lived app-server client. Only exact Desktop
ownership and model readback or verified local Desktop wake admit a session to
the bridge. Neither path replays creation.
"""
from contextlib import ExitStack
from functools import partial
import math
from pathlib import Path
import shutil
import subprocess
import time
import uuid

import codex_live
import codex_queue
import codex_wake_open
import new_session_policy

FULL_ACCESS_PROFILE = ':danger-full-access'
WORKSPACE_PROFILE = ':workspace'
QUEUE_ADOPTION = 'desktop-queue-wake'
PERMISSION_SETTLE_SECONDS = 2
PERMISSION_SETTLE_ATTEMPTS = 20
# New threads request this model when --model is omitted, so they never
# inherit the Desktop's own default. Override per machine with MODEL_ENV.
DEFAULT_MODEL = new_session_policy.DEFAULT_MODELS['codex']
MODEL_ENV = new_session_policy.env_name('codex')


class CreationError(ValueError):
    def __init__(self, reason, uncertain=False, session=None, adopted=False, stage=None, result=None):
        super().__init__(reason)
        self.uncertain = uncertain
        self.session = session
        self.created = session is not None
        self.adopted = adopted
        self.stage = stage
        self.cancelled = False
        self.result = result if result is not None else open_result()
        self.result.update(error=str(reason), uncertain=uncertain, created=self.created,
                           adopted=adopted, stage=stage or 'preflight')
        if session is not None and self.result['session']['id'] is None:
            self.result['session']['id'] = session


class PermissionSnapshotUnavailable(CreationError):
    """The exact Desktop owner's permission snapshot could not be read."""


def adoption_url(sid):
    return 'codex://threads/' + str(uuid.UUID(sid))


def open_link(url, timeout=10, *, foreground=False):
    if not shutil.which('open'):
        raise CreationError('Adopting a Codex thread in Desktop needs the macOS `open` command')
    argv = ['open', url] if foreground else ['open', '-g', url]
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, timeout=timeout)
    if result.returncode:
        raise CreationError('The exact Codex thread link was not opened')


def require_thread(value, sid, cwd, title=None):
    if not isinstance(value, dict) or value.get('id') != sid or value.get('ephemeral') is not False:
        raise CreationError('Codex returned a different, missing, or ephemeral thread')
    actual = value.get('cwd')
    if not isinstance(actual, str) or Path(actual).resolve() != cwd:
        raise CreationError('Codex thread cwd differs from the requested workspace')
    if title is not None and value.get('name') != title:
        raise CreationError('Codex thread title differs from the requested --title')
    return value


def resolve_model(model=None, environ=None, policy=None):
    """Shared flag/env/policy/Sol chain; optionally enforce the supplied policy.

    Callers with a broker state directory pass its loaded policy explicitly;
    this helper never guesses a state directory or changes owner policy.
    """
    try:
        chosen, source = new_session_policy.default_model('codex', model, policy, environ)
        if policy is not None and new_session_policy.denied(policy, 'codex', chosen):
            raise CreationError('Requested Codex model is on the owner denylist; only a person edits that list')
        return chosen, source
    except ValueError as error:
        raise CreationError(str(error)) from None


def model_catalog(client, remaining=None):
    cursor, seen = None, set()
    while True:
        if remaining is not None:
            client.timeout = remaining()
        params = {'limit':100,'includeHidden':True}
        if cursor is not None:
            params['cursor'] = cursor
        page = client.call('model/list', params)
        rows = page.get('data')
        if not isinstance(rows, list):
            raise CreationError('Codex model/list returned no model catalog')
        yield from (row for row in rows if isinstance(row, dict))
        cursor = page.get('nextCursor')
        if not cursor:
            return
        if not isinstance(cursor, str) or cursor in seen or len(seen) >= 100:
            raise CreationError('Codex model/list returned an invalid or repeated cursor')
        seen.add(cursor)


def require_model(client, model, remaining=None, missing=None, effort=None):
    row = next((row for row in model_catalog(client, remaining) if row.get('model') == model), None)
    if row is None:
        raise CreationError(missing or 'Requested --model is not advertised by the installed Codex provider')
    if effort is None:
        return
    levels = row.get('supportedReasoningEfforts')
    levels = [item['reasoningEffort'] for item in (levels if isinstance(levels, list) else ())
              if isinstance(item, dict) and isinstance(item.get('reasoningEffort'), str)]
    if effort not in levels:
        raise CreationError(f'Requested --effort is not advertised for {model}; '
                            f'choose one of: {", ".join(levels) or "none advertised"}')


def require_full_access_profile(client, cwd, remaining):
    cursor, seen = None, set()
    while True:
        client.timeout = remaining()
        params = {'cwd':str(cwd),'limit':100}
        if cursor is not None:
            params['cursor'] = cursor
        page = client.call('permissionProfile/list', params)
        rows = page.get('data')
        if not isinstance(rows, list):
            raise CreationError('Codex permissionProfile/list returned no profile catalog')
        for row in rows:
            if isinstance(row, dict) and row.get('id') == FULL_ACCESS_PROFILE:
                if row.get('allowed') is True:
                    return
                raise CreationError('Installed Codex requirements refuse the Full Access profile')
        cursor = page.get('nextCursor')
        if not cursor:
            raise CreationError('Installed Codex does not advertise the Full Access profile')
        if not isinstance(cursor, str) or cursor in seen or len(seen) >= 100:
            raise CreationError('Codex permissionProfile/list returned an invalid or repeated cursor')
        seen.add(cursor)


def has_full_access(settings, sandbox_key='sandboxPolicy'):
    if not isinstance(settings, dict):
        return False
    profile, sandbox = settings.get('activePermissionProfile'), settings.get(sandbox_key)
    return (isinstance(profile, dict) and profile.get('id') == FULL_ACCESS_PROFILE
            and settings.get('approvalPolicy') == 'never'
            and isinstance(sandbox, dict) and sandbox.get('type') == 'dangerFullAccess')


def permission_diagnostics(values, sandbox_key='sandboxPolicy'):
    """Keep only permission identifiers, never roots, messages or transport data."""
    values = values if isinstance(values, dict) else {}
    profile, sandbox = values.get('activePermissionProfile'), values.get(sandbox_key)
    profile_id = profile.get('id') if isinstance(profile, dict) else None
    if profile_id not in (None, ':danger-full-access', ':workspace', ':workspace-write', ':read-only'):
        profile_id = '<unrecognized>'
    approval = values.get('approvalPolicy')
    if approval not in (None, 'never', 'on-request', 'on-failure', 'untrusted'):
        approval = '<unrecognized>'
    sandbox_type = sandbox.get('type') if isinstance(sandbox, dict) else None
    if sandbox_type not in (None, 'dangerFullAccess', 'workspaceWrite', 'readOnly', 'externalSandbox'):
        sandbox_type = '<unrecognized>'
    clean_profile = None if not isinstance(profile, dict) else {'id': profile_id}
    if clean_profile is not None and profile.get('extends', False) is None:
        clean_profile['extends'] = None
    return {'activePermissionProfile': clean_profile, 'approvalPolicy': approval,
            sandbox_key: None if not isinstance(sandbox, dict) else {'type': sandbox_type}}


def open_result():
    """One public shape, including refusals before a thread UUID exists."""
    return {'created': False, 'adopted': False, 'registered': False, 'uncertain': False,
            'stage': 'preflight', 'error': None, 'registration_error': None,
            'session': {'provider': 'codex', 'id': None, 'name': None, 'cwd': None,
                        'status': 'unknown', 'reported_status': 'unknown', 'runtime_observed': False,
                        'source': None, 'updated_at': None, 'observed_at': None, 'scope': 'saved-metadata'},
            'owner': None, 'url': None, 'model': None, 'model_source': None, 'effort': None,
            'adoption_mode': None, 'wake_turn_id': None,
            'desktop_app_version': None, 'desktop_app_build': None,
            'creator_settings': None, 'permission_settings': None, 'permission_settings_source': None,
            'settings_update': {'applied': None, 'resultType': None},
            'existing_sessions': [], 'route_conflict': None, 'recovery': None, 'warning': None}


def permission_settings(client, sid, owner):
    # latestThreadSettings are the app's confirmed subsequent-turn inputs;
    # currentPermissions may still describe the last completed turn.
    try:
        state = client.snapshot(sid, owner)
    except codex_live.DeliveryError:
        raise PermissionSnapshotUnavailable(
            'Exact Codex Desktop owner permission snapshot unavailable or unsupported') from None
    values = state.get('latestThreadSettings')
    if not isinstance(values, dict):
        raise CreationError('Exact Codex Desktop owner returned no next-turn permission settings')
    return permission_diagnostics(values)


def settled_permissions(client, sid, owner, values, deadline, poll):
    # After a successful update, Desktop can publish the new profile and
    # approval setting before the derived sandbox policy reaches the snapshot.
    settle_deadline = min(deadline, time.monotonic() + PERMISSION_SETTLE_SECONDS)
    timeout = client.timeout
    attempts = 0
    while (attempts < PERMISSION_SETTLE_ATTEMPTS
           and (values['activePermissionProfile'] or {}).get('id') == FULL_ACCESS_PROFILE
           and values['approvalPolicy'] == 'never'
           and values['sandboxPolicy'] in ({'type': 'readOnly'}, {'type': 'workspaceWrite'})):
        time.sleep(min(poll, max(0, settle_deadline - time.monotonic())))
        left = settle_deadline - time.monotonic()
        if left <= 0:
            break
        client.timeout = min(timeout, left)
        attempts += 1
        try:
            values = permission_settings(client, sid, owner)
        except (PermissionSnapshotUnavailable, OSError):
            # Retain the last observed mismatch without replaying the update.
            break
        finally:
            client.timeout = timeout
    return values


def matching_threads(client, folder, title, remaining):
    """Scan all saved pages; any incomplete scan refuses creation."""
    import sessions
    cursor, seen, matches = None, set(), {}
    while True:
        client.timeout = remaining()
        params = {'limit': 100, 'sortKey': 'updated_at', 'useStateDbOnly': True, 'cwd': str(folder)}
        if cursor is not None:
            params['cursor'] = cursor
        page = client.call('thread/list', params)
        rows = page.get('data')
        if not isinstance(rows, list):
            raise CreationError('Codex duplicate check returned no saved thread list; use --new only intentionally')
        for row in rows:
            if not isinstance(row, dict):
                raise CreationError('Codex duplicate check returned invalid saved metadata')
            if row.get('name') == title:
                cwd = row.get('cwd')
                if not isinstance(cwd, str) or not cwd:
                    raise CreationError('Codex duplicate check returned no workspace for a matching title')
                if Path(cwd).expanduser().resolve() == folder:
                    try:
                        saved = sessions.codex_row(row, 'saved')
                    except (ValueError, KeyError, TypeError, AttributeError):
                        raise CreationError('Codex duplicate check returned invalid matching thread identity') from None
                    matches[saved['id']] = saved
        cursor = page.get('nextCursor')
        if cursor is None:
            return list(matches.values())
        if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 10000:
            raise CreationError('Codex duplicate check returned an invalid or repeated cursor')
        seen.add(cursor)


def owner_settings(client, sid, owner):
    response = client.call('thread-follower-read-model-settings', {'conversationId':sid}, 1, owner)
    result = response.get('result')
    settings = result.get('settings') if isinstance(result, dict) else None
    if (response.get('resultType') != 'success' or not isinstance(settings, dict)
            or not isinstance(settings.get('model'), str) or not settings['model']
            or settings.get('resumeState') != 'resumed'):
        raise CreationError('Exact Codex Desktop owner did not confirm resumed model settings')
    return settings


class _Attempt:
    """How far one open has got; the failure result is read from here."""

    def __init__(self):
        self.stage, self.sid, self.adopted, self.attempted = 'preflight', None, False, False


def create_thread(attempt, result, creator, folder, title, model, queue_wake, remaining,
                  *, queue_wake_workspace_write=False, effort=None):
    """Start one persistent thread and require what the creator itself reports; returns its UUID."""
    import sessions
    params = {'cwd': str(folder), 'ephemeral': False, 'allowProviderModelFallback': False,
              'permissions': FULL_ACCESS_PROFILE, 'approvalPolicy': 'never', 'model': model}
    attempt.stage, attempt.attempted = 'create', True
    creator.timeout = remaining()
    created = creator.call('thread/start', params)
    thread = created.get('thread')
    if not isinstance(thread, dict):
        raise CreationError('Codex thread/start returned no thread')
    attempt.sid = sid = str(uuid.UUID(thread['id']))
    result.update(created=True, url=adoption_url(sid))
    result['session']['id'] = sid
    require_thread(thread, sid, folder)
    result['session'] = sessions.codex_row(thread, 'saved')
    result['creator_settings'] = permission_diagnostics(created, 'sandbox')
    if created.get('model') != model:
        raise CreationError('Codex creator substituted the requested --model')
    if not has_full_access(created, 'sandbox'):
        raise CreationError('Codex creator did not confirm Full Access with approvalPolicy never')
    if title is not None:
        attempt.stage = 'title'
        creator.timeout = remaining()
        creator.call('thread/name/set', {'threadId': sid, 'name': title})
    if thread.get('historyMode') == 'paginated' and (title is None or queue_wake):
        attempt.stage = 'persistence'
        creator.timeout = remaining()
        # Reading history materializes a loaded paginated thread. Some
        # app-server builds then fail to list turns on a fresh rollout.
        try:
            creator.call('thread/read', {'threadId': sid, 'includeTurns': True})
        except sessions.CodexRpcError as error:
            if (error.code, error.message) != (-32601, 'list_turns is not supported yet'):
                raise
    if queue_wake:
        # Desktop queue turns inherit settings saved in the rollout. The
        # creator's loaded settings alone are insufficient (issue #172).
        # Update after materialization so the settings can be persisted.
        profile, approval = ((WORKSPACE_PROFILE, 'on-request') if queue_wake_workspace_write
                             else (FULL_ACCESS_PROFILE, 'never'))
        attempt.stage = 'settings'
        creator.timeout = remaining()
        creator.call('thread/settings/update', {
            'threadId': sid, 'permissions': profile, 'approvalPolicy': approval,
            **({} if effort is None else {'effort': effort})})
    return sid


def adopt_by_wake(attempt, result, wake, sid, folder, model, timeout, *, queue_wake_workspace_write=False, effort=None):
    """Wake the exact thread through the Desktop queue and record what that one turn showed."""
    route = {'session': sid, 'cwd': str(folder), 'transport': 'codex'}
    confirmed = codex_wake_open.adopt(wake, route, model, timeout)
    attempt.stage = 'model'
    if confirmed.get('model') != model:
        raise CreationError('Codex Desktop wake did not confirm the requested model')
    attempt.stage = 'effort'
    result['effort'] = confirmed.get('effort')
    if effort is not None and result['effort'] != effort:
        raise CreationError('Codex Desktop wake did not run with the requested --effort')
    attempt.stage = 'permissions'
    raw_permissions = confirmed.get('permission_settings')
    if not isinstance(raw_permissions, dict) or ('activePermissionProfile' not in raw_permissions
            or (raw_permissions['activePermissionProfile'] is not None
                and not isinstance(raw_permissions['activePermissionProfile'], dict))):
        raise CreationError('Codex Desktop wake returned malformed permission settings')
    permissions = permission_diagnostics(raw_permissions)
    result.update(permission_settings=permissions,
                  permission_settings_source='Desktop wake turn context')
    profile = raw_permissions['activePermissionProfile']
    sandbox = raw_permissions.get('sandboxPolicy')
    workspace_write = (profile == {'id': WORKSPACE_PROFILE}
                       and permissions['approvalPolicy'] == 'on-request'
                       and sandbox == {'type': 'workspaceWrite', 'networkAccess': False}
                       and sandbox['networkAccess'] is False)
    if workspace_write:
        permissions['sandboxPolicy']['networkAccess'] = False
    if queue_wake_workspace_write:
        if not workspace_write:
            raise CreationError('Codex Desktop wake did not confirm the owner policy requirements '
                                '(:workspace, workspaceWrite with networkAccess false, on-request)')
    elif not has_full_access(permissions):
        if permissions['approvalPolicy'] != 'on-request':
            raise CreationError('Codex Desktop wake returned unconfirmed permission settings')
        if profile == {'id': ':read-only'} and sandbox == {'type': 'readOnly'}:
            sandbox_name = 'read-only'
        elif workspace_write:
            sandbox_name = 'workspace-write'
        else:
            raise CreationError('Codex Desktop wake returned unconfirmed permission settings')
        result['warning'] = {
            'code': 'CODEX_DESKTOP_WAKE_RESTRICTED',
            'message': f'The Desktop wake turn ran with {sandbox_name} sandbox, no network access and '
                       'on-request approval, not the Full Access the bridge requested. '
                       'Later turns are not verified.',
        }
    attempt.stage = 'adoption'
    turn_id = confirmed.get('turn_id')
    if not isinstance(turn_id, str) or str(uuid.UUID(turn_id)) != turn_id:
        raise CreationError('Codex Desktop wake did not confirm the exact turn ID')
    attempt.adopted = True
    result.update(adopted=True, wake_turn_id=turn_id)


def adopt_by_owner(attempt, result, client, sid, model, deadline, poll):
    """Read the exact Desktop owner over IPC and bring a new thread's settings to what was requested."""
    owner = client.owner(sid)
    attempt.adopted = True
    result.update(adopted=True, owner=owner, adoption_mode='desktop-ipc')
    attempt.stage = 'model'
    settings = owner_settings(client, sid, owner)
    attempt.stage = 'permissions'
    permissions = permission_settings(client, sid, owner)
    result.update(permission_settings=permissions,
                  permission_settings_source='Desktop owner latestThreadSettings')
    updates = {}
    if not has_full_access(permissions):
        updates.update(permissions=FULL_ACCESS_PROFILE, approvalPolicy='never')
    if settings['model'] != model:
        updates['model'] = model
    if updates:
        # Only a thread created by this call can reach this mutation.
        if 'model' in updates:
            attempt.stage = 'model'
        response = client.call('thread-follower-update-thread-settings',
            {'conversationId': sid, 'threadSettings': updates}, 2, owner, mutation=True)
        applied = response.get('result')
        applied = applied.get('applied') if isinstance(applied, dict) else None
        response_type = response.get('resultType')
        result['settings_update'] = {
            'applied': applied if isinstance(applied, bool) else None,
            'resultType': response_type if response_type in ('success', 'error') else '<unrecognized>'}
        # Read effective permissions even when the ack refuses the update.
        result['permission_settings'] = permissions = permission_settings(client, sid, owner)
        if response_type != 'success' or applied is not True:
            raise CreationError('Exact Codex Desktop owner did not confirm new-thread settings update')
        settings = owner_settings(client, sid, owner)
    if settings['model'] != model:
        attempt.stage = 'model'
        raise CreationError('Exact Codex Desktop owner substituted the requested --model')
    attempt.stage = 'permissions'
    if 'permissions' in updates:
        result['permission_settings'] = permissions = settled_permissions(
            client, sid, owner, permissions, deadline, poll)
    if not has_full_access(permissions):
        mismatches = []
        if (permissions['activePermissionProfile'] or {}).get('id') != FULL_ACCESS_PROFILE:
            mismatches.append('activePermissionProfile.id: found '
                              + str((permissions['activePermissionProfile'] or {}).get('id'))
                              + ', required ' + FULL_ACCESS_PROFILE)
        if permissions['approvalPolicy'] != 'never':
            mismatches.append('approvalPolicy: found ' + str(permissions['approvalPolicy'])
                              + ', required never')
        if permissions['sandboxPolicy'] != {'type': 'dangerFullAccess'}:
            mismatches.append('sandboxPolicy.type: found '
                              + str((permissions['sandboxPolicy'] or {}).get('type'))
                              + ', required dangerFullAccess')
        raise CreationError('Exact Codex Desktop owner did not confirm Full Access with approvalPolicy never'
                            + ' (mismatched fields: ' + '; '.join(mismatches) + ')')


def open_codex(cwd, title=None, model=None, timeout=180, opener=None, client_factory=None,
               owner_factory=None, poll=0.5, policy=None, force_new=False, *,
               allow_queue_wake=False, queue_wake_workspace_write=False, foreground=False,
               effort=None):
    import sessions
    result = open_result()
    attempt = _Attempt()
    try:
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
            raise CreationError('Timeout must be between 0 and 3600 seconds')
        if not cwd or not str(cwd).strip():
            raise CreationError('Workspace --cwd is required to create a Codex desktop session')
        folder = Path(cwd).expanduser().resolve()
        if not folder.is_dir():
            raise CreationError('Workspace directory does not exist')
        for label, value in (('--title', title), ('--model', model), ('--effort', effort)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise CreationError(f'{label} must be a nonempty string')
        model, source = resolve_model(model, policy=policy)
        result.update(model=model, model_source=source)
        result['session'].update(cwd=str(folder), name=title)
        missing = None if source == '--model' else (
            f'Default Codex model {model!r} (from {source}) is not advertised by the installed '
            'Codex provider; pass --model with an advertised model')
        if opener is None and not shutil.which('open'):
            raise CreationError('Adopting a Codex thread in Desktop needs the macOS `open` command')
        factory = client_factory or sessions.CodexClient
        owners = owner_factory or codex_live.Client
        deadline = time.monotonic() + timeout

        wake = None

        def remaining():
            # Each step uses what is left of the whole --timeout; no step has its own cut (#383).
            left = deadline - time.monotonic()
            if left <= 0:
                raise CreationError('Codex session creation/adoption timed out; use the returned UUID to recover')
            return left

        def validate_creator(creator):
            if title is not None and not force_new:
                attempt.stage = 'duplicate'
                matches = matching_threads(creator, folder, title, remaining)
                if matches:
                    result['existing_sessions'] = matches
                    if len(matches) == 1:
                        result['session'] = matches[0]
                        result['url'] = adoption_url(matches[0]['id'])
                    raise CreationError(f'Saved Codex thread(s) already match title {title!r} and --cwd; '
                                        'inspect their exact IDs or pass --new intentionally')
            attempt.stage = 'preflight'
            require_full_access_profile(creator, folder, remaining)
            require_model(creator, model, remaining, missing, effort)

        with ExitStack() as scope:
            creator = scope.enter_context(factory(mode='saved', timeout=remaining(), experimental=True))
            validate_creator(creator)
            try:
                # Probe before thread/start, which may persist a thread.
                with owners(timeout=min(remaining(), 2)):
                    if effort is not None:
                        raise CreationError('--effort needs the Codex Desktop queue path, which this Desktop '
                                            'does not use; no thread was created')
            except codex_live.EndpointUnavailable as error:
                if not allow_queue_wake or not error.default_absent:
                    raise
                # The saved app-server can hold the same queue database open.
                scope.close()
                result['adoption_mode'] = QUEUE_ADOPTION
                # Read-only and unbounded by its own limits (#380); --timeout still bounds the command.
                wake = codex_wake_open.prepare()
                if wake is None:
                    raise CreationError('Codex Desktop wake preflight returned no verified owner')
                result.update(desktop_app_version=wake.app_version, desktop_app_build=wake.app_build)
                if client_factory is None:
                    factory = partial(sessions.CodexClient, executable=str(codex_queue.CLI))
                creator = scope.enter_context(factory(mode='saved', timeout=remaining(), experimental=True))
                validate_creator(creator)
            sid = create_thread(attempt, result, creator, folder, title, model, wake is not None, remaining,
                                queue_wake_workspace_write=queue_wake_workspace_write, effort=effort)
        # Close the creator before proving persistence and exact Desktop adoption.
        attempt.stage = 'persistence'
        with factory(mode='saved', timeout=remaining()) as reader:
            stored = require_thread(reader.call('thread/read', {'threadId': sid, 'includeTurns': False}).get('thread'),
                                    sid, folder, title)
            result['session'] = sessions.codex_row(stored, 'saved')
        attempt.stage = 'adoption'
        if wake is not None:
            adopt_by_wake(attempt, result, wake, sid, folder, model, remaining(),
                          queue_wake_workspace_write=queue_wake_workspace_write, effort=effort)
        elif opener is None:
            open_link(result['url'], remaining(), foreground=foreground)
        else:
            opener(result['url'])
        while wake is None:
            remaining()
            try:
                client = owners(timeout=min(remaining(), 2))
                with client:
                    adopt_by_owner(attempt, result, client, sid, model, deadline, poll)
                    break
            except codex_live.EndpointUnavailable:
                raise
            except (codex_live.DeliveryError, OSError):
                if attempt.adopted:
                    raise  # Never replay a possibly sent settings mutation.
                time.sleep(min(poll, max(0, deadline-time.monotonic())))
        attempt.stage = 'verification'
        with factory(mode='saved', timeout=remaining()) as reader:
            stored = require_thread(reader.call('thread/read', {'threadId': sid, 'includeTurns': False}).get('thread'),
                                    sid, folder, title)
        result.update(session=sessions.codex_row(stored, 'saved'), stage='complete')
        return result
    except BaseException as error:
        if not isinstance(error, (Exception, KeyboardInterrupt)):
            raise
        if isinstance(error, codex_live.EndpointUnavailable):
            message = error.diagnosis()
        elif isinstance(error, (CreationError, codex_wake_open.WakeError)):
            message = str(error)
        else:
            message = 'Codex creation/adoption failed; do not create another thread automatically'
            if isinstance(error, (codex_queue.QueueUnavailable, subprocess.SubprocessError)):
                # Keep the probe's stage and budget so a timeout under load reads as one (#379).
                message += f' ({error})'
            elif isinstance(error, sessions.DiscoveryError):
                # Keep the app-server cause (an RPC timeout or protocol error) as well (#383).
                message += f' ({discovery_cause(error)})'
        failure = CreationError(message, attempt.attempted, attempt.sid, attempt.adopted, attempt.stage, result=result)
        failure.cancelled = isinstance(error, KeyboardInterrupt)
        raise failure from None


APP_SERVER_EXITED = 'Codex app-server exited:'
MAX_CAUSE = 500


def discovery_cause(error):
    """A creator failure's cause without the app-server's own stderr, which is not a protocol error."""
    text = str(error)
    if text.startswith(APP_SERVER_EXITED):
        return APP_SERVER_EXITED[:-1]
    return text[:MAX_CAUSE] + ('...' if len(text) > MAX_CAUSE else '')


class ModelSwitchError(ValueError):
    def __init__(self, reason, uncertain=False):
        super().__init__(reason)
        self.uncertain = uncertain


def set_model(sid, model, timeout=10, client_factory=None, owner_factory=None):
    """Change one existing thread's model for its next turns.

    Sends only {model} through the exact Desktop owner, never permissions or
    any other field, and never interrupts an active turn. One attempt: a
    possibly sent mutation is never replayed.
    """
    import sessions
    try:
        sid = str(uuid.UUID(str(sid)))
    except ValueError:
        raise ModelSwitchError('SESSION_ID must be an exact Codex thread UUID') from None
    if not isinstance(model, str) or not model.strip():
        raise ModelSwitchError('--model must be a nonempty string')
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise ModelSwitchError('Timeout must be between 0 and 3600 seconds')
    factory = client_factory or sessions.CodexClient
    owners = owner_factory or codex_live.Client
    client = None
    try:
        with factory(mode='saved',timeout=timeout,experimental=True) as catalog:
            require_model(catalog, model)
        client = owners(timeout=timeout)
        with client:
            owner = client.owner(sid)
            previous = owner_settings(client, sid, owner)['model']
            if previous != model:
                response = client.call('thread-follower-update-thread-settings',
                    {'conversationId':sid,'threadSettings':{'model':model}}, 2, owner, mutation=True)
                result = response.get('result')
                if (response.get('resultType') != 'success' or not isinstance(result, dict)
                        or result.get('applied') is not True):
                    raise ModelSwitchError('Exact Codex Desktop owner did not confirm the model update', True)
            current = owner_settings(client, sid, owner)['model']
            if current != model:
                raise ModelSwitchError(f'Exact Codex Desktop owner reads back model {current!r}, not {model!r}',
                                       client.mutation_sent)
        return {'session':sid,'owner':owner,'model':current,'previous_model':previous,
                'changed':previous != model,'applies':'next turn; an active turn is not interrupted'}
    except ModelSwitchError:
        raise
    except (CreationError, codex_live.DeliveryError, sessions.DiscoveryError, OSError) as error:
        # Never replay: a possibly sent mutation is reported uncertain instead.
        sent = client is not None and client.mutation_sent
        raise ModelSwitchError(str(error) if isinstance(error, (CreationError, codex_live.DeliveryError))
                               else 'Codex model switch transport failed', sent) from None
