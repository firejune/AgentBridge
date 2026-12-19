"""Adopt one newly persisted local Codex thread with the proven Desktop wake flow."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import time
import uuid
from xml.parsers.expat import ExpatError

import codex_preview
import codex_queue

APP_SIGNATURE = codex_queue.SIGNATURE.replace('identifier "codex"', 'identifier "com.openai.codex"')
QUEUE_HELP_TIMEOUT = 10
WAKE_CAPABILITY_TIMEOUT = 2 * codex_queue.MAX_PROBE_TIMEOUT + QUEUE_HELP_TIMEOUT
QUEUED_WAKE_TIMEOUT = WAKE_CAPABILITY_TIMEOUT + 10  # leave time for the opener
PREFLIGHT_TIMEOUT = (WAKE_CAPABILITY_TIMEOUT + codex_preview.CONFIG_TIMEOUT
                     + 3 * codex_queue.MAX_PROBE_TIMEOUT + codex_queue.HOLDER_RECHECK_SECONDS + 5)
MARKER = 'AB_WAKE_TEST_OK'
PROMPT = (
    'Human-authorized Agent Bridge Desktop wake validation. '
    'Reply exactly AB_WAKE_TEST_OK. Do not use any tools. Validation nonce: '
)
MAX_LINE = 4 * 1024 * 1024
MAX_TAIL = 16 * 1024 * 1024
READ_ONLY_PROFILE = {
    'type': 'managed',
    'file_system': {'type': 'restricted', 'entries': [
        {'path': {'type': 'special', 'value': {'kind': 'root'}}, 'access': 'read'},
    ]},
    'network': 'restricted',
}
CONTEXT_ERROR = 'The supported signed local Codex Desktop queue owner could not be verified'
TARGET_ERROR = 'The exact newly saved Codex thread could not be verified'
EVIDENCE_ERROR = 'The exact Codex Desktop wake turn could not be verified'


class WakeError(ValueError):
    """Public, path-free Desktop wake refusal."""


@dataclass(frozen=True)
class Desktop:
    state: Path
    queue: Path
    owner: tuple[str, str, str]
    app_version: str
    app_build: str


def budget(timeout):
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise WakeError('Codex Desktop wake deadline expired')
    deadline = time.monotonic() + timeout

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise WakeError('Codex Desktop wake deadline expired')
        return left

    return remaining


def _preflight_probe(label, call, remaining, *args, limit=None):
    timeout = remaining()
    if limit is not None:
        timeout = min(timeout, limit)
    try:
        result = call(*args, timeout=timeout)
    except codex_queue.ProbeTimeout as error:
        raise WakeError(f'Codex Desktop {label} timed out ({error.detail})') from None
    except subprocess.TimeoutExpired:
        raise WakeError(f'Codex Desktop {label} timed out after {timeout:.2f} s') from None
    try:
        remaining()
    except WakeError:
        raise WakeError(f'Codex Desktop {label} timed out after {timeout:.2f} s') from None
    return result


def _owner(queue, remaining, *, thread=None, unloaded_ok=False):
    codex_preview.require_owned_store(queue)

    def read(argv, timeout=None):
        try:
            left = remaining()
        except WakeError:
            left = 0
        return codex_queue.probe_output(argv, timeout=left if timeout is None else min(timeout, left))

    try:
        owner = codex_queue.desktop_queue_owner(queue, read, explain=True, recheck_read=read,
                                                include_command=True, thread=thread, unloaded_ok=unloaded_ok)
    except codex_queue.QueueOwnerUnavailable as error:
        raise WakeError(f'{CONTEXT_ERROR}. {error.detail}') from None
    if owner is None:
        raise WakeError(CONTEXT_ERROR)
    return owner


def _verify_wake_capabilities(remaining):
    """Authenticate the app and its CLI, then read their queue wake declarations."""
    app = codex_queue.APP
    _preflight_probe('app signature check', codex_queue.verify_signature, remaining, app, APP_SIGNATURE)
    try:
        with (app / 'Contents/Info.plist').open('rb') as source:
            metadata = plistlib.load(source)
    except (OSError, ValueError, ExpatError, AttributeError, IndexError, OverflowError, TypeError):
        raise WakeError('The signed Codex Desktop Info.plist could not be read') from None
    url_types = metadata.get('CFBundleURLTypes') if isinstance(metadata, dict) else None
    if not isinstance(url_types, list) or not any(
            isinstance(entry, dict) and isinstance(entry.get('CFBundleURLSchemes'), list)
            and 'codex' in entry['CFBundleURLSchemes'] for entry in url_types):
        raise WakeError('The signed Codex Desktop app does not declare the codex URL scheme')

    _preflight_probe('CLI signature check', codex_queue.verify_signature, remaining,
                     codex_queue.CLI_BUNDLE, codex_queue.SIGNATURE)
    queue_help = _preflight_probe('queue help check', codex_queue.checked_output, remaining,
                                  [str(codex_queue.CLI), 'queue', '--help'], limit=QUEUE_HELP_TIMEOUT)
    # Clap renders option declarations in the Options section, at columns 2 and 6.
    options = re.search(r'^Options:[ \t]*\n(.*?)(?=^\S|\Z)', queue_help, re.MULTILINE | re.DOTALL)
    declarations = re.findall(r'^  (?:    |-[A-Za-z0-9], )?(--[a-z0-9-]+)(?=[ \t]|$)',
                              options[1], re.MULTILINE) if options else ()
    missing = [option for option in ('--thread', '--message', '--disable') if option not in declarations]
    if missing:
        raise WakeError('The signed Codex Desktop queue help does not advertise ' + ', '.join(missing))

    return tuple(
        value if isinstance(value, str) and re.fullmatch(r'[0-9][0-9A-Za-z.]{0,63}', value) else 'unknown'
        for value in (metadata.get('CFBundleShortVersionString'), metadata.get('CFBundleVersion'))
    )


def _open_wake_url(thread, timeout):
    subprocess.run(['/usr/bin/open', '-g', '-a', str(codex_queue.APP), f'codex://threads/wake/{thread}'],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=timeout, check=True)


def prepare(timeout=PREFLIGHT_TIMEOUT):
    """Validate the sole supported local app and default owner/store before creation."""
    remaining = budget(timeout)
    try:
        state, queue = codex_queue.default_stores()
        version, build = _verify_wake_capabilities(remaining)
        # The existing public config reader has a bounded independent budget.
        # The config read gets its own budget, bounded by what is left of the preflight deadline.
        if codex_preview.state_path(str(codex_queue.CLI), min(remaining(), codex_preview.CONFIG_TIMEOUT)) != state:
            raise WakeError(CONTEXT_ERROR)
        codex_preview.require_owned_store(state)
        # ChatGPT Dot may share the queue; the new thread's writer lock is checked after its turn (#371).
        owner = _owner(queue, remaining, unloaded_ok=True)
        remaining()
        return Desktop(state, queue, owner, version, build)
    except WakeError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise WakeError(CONTEXT_ERROR) from None


def _uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def request_queued_wake(thread, timeout=QUEUED_WAKE_TIMEOUT):
    """Request one Desktop wake for an exact thread after queue acceptance."""
    if not _uuid(thread):
        raise WakeError('Invalid Codex Desktop wake thread identity')
    remaining = budget(timeout)
    try:
        _verify_wake_capabilities(remaining)
    except WakeError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        raise WakeError('The signed Codex Desktop capabilities could not be verified for queue wake') from None
    try:
        _open_wake_url(thread, remaining())
    except (OSError, subprocess.SubprocessError):
        raise WakeError('The Codex Desktop wake request could not be confirmed') from None
    remaining()


def _saved_rollout(state, route):
    if (route.get('transport') != 'codex' or not _uuid(route['session'])
            or route.get('executable') not in (None, 'codex', str(codex_queue.CLI))):
        raise WakeError(TARGET_ERROR)
    registered = Path(route['cwd'])
    cwd, archived, recorded_path = codex_preview._saved_thread_row(
        route, include_rollout=True, path=state)
    if (archived or not registered.is_absolute() or not Path(cwd).is_absolute()
            or not isinstance(recorded_path, str)):
        raise WakeError(TARGET_ERROR)
    cwd = Path(cwd).resolve(strict=True)
    path = Path(recorded_path)
    sessions = state.parent / 'sessions'
    if (not cwd.is_dir() or cwd != registered.resolve(strict=True) or not path.is_absolute()
            or path.resolve(strict=True) != path or not path.is_relative_to(sessions)
            or not path.name.startswith('rollout-') or not path.name.endswith('-' + route['session'] + '.jsonl')):
        raise WakeError(TARGET_ERROR)
    codex_preview.require_owned_store(path)
    return cwd, path


def _workspace_profile(cwd):
    entries = [
        {'path': {'type': 'special', 'value': {'kind': 'root'}}, 'access': 'read'},
        {'path': {'type': 'path', 'path': str(cwd)}, 'access': 'write'},
        {'path': {'type': 'special', 'value': {'kind': 'slash_tmp'}}, 'access': 'write'},
        {'path': {'type': 'special', 'value': {'kind': 'tmpdir'}}, 'access': 'write'},
    ]
    entries.extend({'path': {'type': 'path', 'path': str(cwd / name)}, 'access': 'read',
                    'missing_path_behavior': 'skip'} for name in ('.git', '.agents', '.codex', '.aws'))
    return {'type': 'managed', 'network': 'restricted',
            'file_system': {'type': 'restricted', 'entries': entries}}


def _permissions(context, cwd):
    profile = context.get('active_permission_profile')
    settings = context.get('permission_profile')
    approval, sandbox = context.get('approval_policy'), context.get('sandbox_policy')
    if (profile == {'id': ':read-only'} and settings == READ_ONLY_PROFILE
            and approval == 'on-request' and sandbox == {'type': 'read-only'}):
        public_sandbox = {'type': 'readOnly'}
    elif (profile == {'id': ':danger-full-access'} and settings == {'type': 'disabled'}
            and approval == 'never' and sandbox == {'type': 'danger-full-access'}):
        public_sandbox = {'type': 'dangerFullAccess'}
    elif (profile == {'id': ':workspace'} and approval == 'on-request'
            and isinstance(sandbox, dict)
            and set(sandbox) == {'type', 'network_access', 'exclude_tmpdir_env_var', 'exclude_slash_tmp'}
            and sandbox['type'] == 'workspace-write'
            and all(sandbox[key] is False for key in ('network_access', 'exclude_tmpdir_env_var', 'exclude_slash_tmp'))
            and settings == _workspace_profile(cwd)):
        public_sandbox = {'type': 'workspaceWrite', 'networkAccess': False}
    else:
        raise WakeError('The Codex Desktop wake turn used unrecognized permission settings')
    return {'activePermissionProfile': profile, 'approvalPolicy': approval, 'sandboxPolicy': public_sandbox}


class _Attestation:
    def __init__(self, thread, cwd, model, proof):
        self.thread, self.cwd, self.model, self.proof = thread, cwd, model, proof
        self.turn = self.permissions = None
        self.saw_input = self.saw_final = False

    def feed(self, record):
        kind, payload = record['type'], record['payload']
        if not isinstance(payload, dict):
            raise WakeError(EVIDENCE_ERROR)
        event = payload.get('type') if kind == 'event_msg' else None
        if event == 'task_started':
            turn, attribution = payload.get('turn_id'), payload.get('turn_attribution')
            if (self.turn is not None or not _uuid(turn) or payload.get('root_turn_id') != turn
                    or not isinstance(attribution, dict) or attribution.get('turn_trigger') != 'queue'
                    or attribution.get('turn_id') != turn or attribution.get('root_turn_id') != turn
                    or attribution.get('parent_turn_id') is not None):
                raise WakeError(EVIDENCE_ERROR)
            self.turn = turn
        elif kind == 'turn_context':
            if (self.turn is None or self.permissions is not None or payload.get('turn_id') != self.turn
                    or payload.get('cwd') != str(self.cwd)):
                raise WakeError(EVIDENCE_ERROR)
            if _turn_model(payload) != self.model:
                raise WakeError('The Codex Desktop wake turn used a different model')
            self.permissions = _permissions(payload, self.cwd)
        elif event in ('model_reroute', 'error', 'turn_aborted'):
            raise WakeError(EVIDENCE_ERROR)
        elif event == 'item_completed':
            item = payload.get('item')
            if (self.permissions is None or payload.get('thread_id') != self.thread
                    or payload.get('turn_id') != self.turn or not isinstance(item, dict)):
                raise WakeError(EVIDENCE_ERROR)
            if item.get('type') == 'UserMessage':
                if (self.saw_input or self.saw_final or item.get('content') != [
                        {'type': 'text', 'text': self.proof, 'text_elements': []}]):
                    raise WakeError(EVIDENCE_ERROR)
                self.saw_input = True
            elif item.get('type') == 'AgentMessage':
                if (not self.saw_input or self.saw_final or item.get('phase') != 'final_answer'
                        or item.get('content') != [{'type': 'Text', 'text': MARKER}]):
                    raise WakeError(EVIDENCE_ERROR)
                self.saw_final = True
            else:
                raise WakeError(EVIDENCE_ERROR)
        elif event == 'task_complete':
            if (not self.saw_final or payload.get('turn_id') != self.turn
                    or payload.get('root_turn_id') != self.turn or payload.get('last_agent_message') != MARKER):
                raise WakeError(EVIDENCE_ERROR)
            return {'model': self.model, 'permission_settings': self.permissions, 'turn_id': self.turn}
        elif kind == 'response_item' and payload.get('type') not in (
                'additional_tools', 'configuration_update', 'message', 'reasoning'):
            raise WakeError(EVIDENCE_ERROR)
        return None


def _record(line):
    item = json.loads(line)
    if not isinstance(item, dict):
        raise WakeError(EVIDENCE_ERROR)
    return item


def _identity(info):
    return info.st_dev, info.st_ino


def _turn_model(context):
    model = context.get('model')
    return model if isinstance(model, str) and model.strip() and model.isprintable() else None


@contextmanager
def _open_rollout(path, thread, cwd):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as source:
        initial = os.fstat(source.fileno())
        if (not stat.S_ISREG(initial.st_mode) or initial.st_uid != os.getuid()
                or initial.st_mode & 0o022 or _identity(path.lstat()) != _identity(initial)):
            raise WakeError(TARGET_ERROR)
        line = source.readline(MAX_LINE + 1)
        if not line.endswith(b'\n') or len(line) > MAX_LINE:
            raise WakeError(TARGET_ERROR)
        metadata = _record(line)
        if (metadata.get('type') != 'session_meta' or not isinstance(metadata.get('payload'), dict)
                or metadata['payload'].get('id') != thread or metadata['payload'].get('cwd') != str(cwd)):
            raise WakeError(TARGET_ERROR)
        yield source, initial


def read_saved_model(route):
    """Read the newest complete model context from the registered Desktop rollout."""
    try:
        state, _ = codex_queue.default_stores()
        cwd, path = _saved_rollout(state, route)
        with _open_rollout(path, route['session'], cwd) as (source, initial):
            start = max(source.tell(), initial.st_size - MAX_TAIL)
            source.seek(start - 1)
            data = source.read(initial.st_size - start + 1)
            observed = path.lstat()
            if (len(data) != initial.st_size - start + 1 or _identity(observed) != _identity(initial)
                    or observed.st_size < initial.st_size):
                raise WakeError(EVIDENCE_ERROR)
        # The prefix may begin inside a record. The last fragment may still be written.
        for line in reversed(data.split(b'\n')[1:-1]):
            if len(line) > MAX_LINE:
                raise WakeError(EVIDENCE_ERROR)
            record = _record(line)
            if record.get('type') != 'turn_context':
                continue
            context = record.get('payload')
            if (not isinstance(context, dict) or context.get('cwd') != str(cwd)
                    or not _uuid(context.get('turn_id'))):
                raise WakeError(EVIDENCE_ERROR)
            model = _turn_model(context)
            if model is not None:
                return model
            break
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        raise WakeError('The registered Codex Desktop rollout could not be read') from None
    raise WakeError('No model recorded in the bounded Codex Desktop rollout')


def _tail(source, path, initial, parser, remaining):
    while True:
        remaining()
        observed = path.lstat()
        position = source.tell()
        if _identity(observed) != _identity(initial) or observed.st_size < position:
            raise WakeError(EVIDENCE_ERROR)
        line = source.readline(MAX_LINE + 1)
        if len(line) > MAX_LINE or position + len(line) - initial.st_size > MAX_TAIL:
            raise WakeError(EVIDENCE_ERROR)
        if not line.endswith(b'\n'):
            source.seek(position)
            time.sleep(min(.1, remaining()))
            continue
        result = parser.feed(_record(line))
        if result is not None:
            return result


def adopt(preflight, route, expected_model, timeout):
    """Queue one nonce-bound message and require fresh, exact Desktop turn evidence."""
    remaining = budget(timeout)
    try:
        cwd, path = _saved_rollout(preflight.state, route)
        thread = route['session']
        with _open_rollout(path, thread, cwd) as (source, initial):
            if initial.st_size > MAX_TAIL:
                raise WakeError(TARGET_ERROR)
            source.seek(initial.st_size - 1)
            if source.read(1) != b'\n' or os.fstat(source.fileno()).st_size != initial.st_size:
                raise WakeError(TARGET_ERROR)
            if _owner(preflight.queue, remaining, thread=thread, unloaded_ok=True) != preflight.owner:
                raise WakeError(CONTEXT_ERROR)
            proof = PROMPT + str(uuid.uuid4())
            codex_queue.enqueue(thread, proof, remaining())
            _open_wake_url(thread, remaining())
            result = _tail(source, path, initial, _Attestation(thread, cwd, expected_model, proof), remaining)
            # The Desktop that ran the proven turn now holds the thread's writer lock alone.
            if (_owner(preflight.queue, remaining, thread=thread) != preflight.owner
                    or _saved_rollout(preflight.state, route) != (cwd, path)):
                raise WakeError(CONTEXT_ERROR)
            remaining()
            return result
    except WakeError:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise WakeError(EVIDENCE_ERROR) from None
