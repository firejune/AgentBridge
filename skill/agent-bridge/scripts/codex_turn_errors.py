"""Read-only Codex rollout observations for terminal errors and collab failures."""
from collections import deque
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import time

import codex_preview
import codex_queue
import codex_rollout
from codex_rollout import valid_turn_id
import usage

EVENT = 'codex_turn_error'
KEY_PREFIX = EVENT + ':'
MESSAGE = 'Codex reported an error for this turn.'
COLLAB_MESSAGE = 'Codex reported an errored collaborator in this turn.'
MAX_BYTES = 64 * 1024 * 1024
MAX_LINE = 8 * 1024 * 1024
MAX_TURNS = 64
MAX_POINTERS = 64
MAX_POINTER_HISTORY = 4096
READ_SECONDS = 3
TOKEN = r'[A-Za-z][A-Za-z0-9_]{0,127}'
POINTER = re.compile(r' receive-codex ([0-9a-f-]{36})\Z')
INTERESTING = (b'"task_started"', b'"task_complete"', b'"turn_aborted"', b'"token_count"',
               b'"CollabAgentToolCall"', b'bridge.py receive-codex')


def safe_code(value):
    """Keep provider enum values verbatim and admit only schema-shaped tagged details."""
    if isinstance(value, str):
        return value if re.fullmatch(TOKEN, value) else None
    if not isinstance(value, dict) or len(value) != 1:
        return None
    kind, details = next(iter(value.items()))
    if not re.fullmatch(TOKEN, kind) or not isinstance(details, dict):
        return None
    for key, item in details.items():
        if key in ('http_status_code', 'httpStatusCode'):
            if item is not None and (type(item) is not int or not 0 <= item <= 65535):
                return None
        elif key in ('turn_kind', 'turnKind'):
            if item not in ('review', 'compact'):
                return None
        else:
            return None
    return value


def timestamp(value):
    try:
        if isinstance(value, str) and len(value) <= 40:
            stamp = usage.parse_time(value.replace('Z', '+00:00'))
            if stamp.utcoffset() is not None:
                return usage.utc(stamp)
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return usage.utc(datetime.fromtimestamp(value, timezone.utc))
    except (ValueError, OverflowError, OSError):
        pass
    return None


def empty_reset(records, at):
    """Find an unambiguous, still-future reset among exhausted usage windows."""
    resets = {reset for row in records
              if row.get('status') == 'ok' and usage.number(row.get('used_percent')) == 100
              and (reset := timestamp(row.get('resets_at'))) is not None and reset > at}
    return next(iter(resets)) if len(resets) == 1 else None


def snapshot_reset(snapshot, at):
    if not isinstance(snapshot, dict):
        return None
    bucket = {'limitId': 'rollout'}
    for slot in ('primary', 'secondary'):
        window = snapshot.get(slot)
        if isinstance(window, dict):
            bucket[slot] = {'usedPercent': window.get('used_percent'), 'resetsAt': window.get('resets_at')}
    try:
        return empty_reset(usage.normalize({'rateLimits': bucket}, usage.parse_time(at)), at)
    except (ValueError, OSError, OverflowError):
        return None


def saved_usage_reset(directory, at):
    """Use only the latest nearby successful sample and a reset still ahead at failure."""
    try:
        rows = usage.UsageStore(directory).load()
        if not rows:
            return None
        observed_at = rows[-1]['observed_at']
        age = (usage.parse_time(at) - usage.parse_time(observed_at)).total_seconds()
        if not 0 <= age <= 15 * 60:
            return None
        return empty_reset((row for row in rows if row['observed_at'] == observed_at), at)
    except (OSError, ValueError, TypeError):
        return None


def error_record(event, at, snapshot):
    error = event.get('error')
    if not isinstance(error, dict):
        return None
    code = safe_code(error.get('codex_error_info'))
    if code is None:
        return None
    result = dict(code=code, turn_id=event['turn_id'], at=at)
    if code == 'usage_limit_exceeded':
        reset = timestamp(error.get('resets_at')) or snapshot_reset(snapshot, at)
        if reset is not None and reset > at:
            result['resets_at'] = reset
    return result


def pointer_id(payload):
    if payload.get('type') != 'message' or payload.get('role') != 'user':
        return None
    content = payload.get('content')
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        return None
    item = content[0]
    prompt = item.get('text')
    if item.get('type') == 'input_text' and isinstance(prompt, str) and len(prompt) < 4096:
        match = POINTER.search(prompt)
        if match is not None and prompt == codex_queue.notice(match[1]):
            return match[1]
    return None


def collab_error(event, sid):
    item = event.get('item')
    if event.get('thread_id') != sid or not isinstance(item, dict) or item.get('type') != 'CollabAgentToolCall':
        return False
    agents = item.get('agents_states')
    return isinstance(agents, dict) and any(
        isinstance(state, dict) and isinstance(state.get('errored'), str) for state in agents.values())


def scan(value, sid, *, archived=False):
    """Return bounded observations in file order, without retaining raw diagnostics."""
    # A running collaborator can update status before it can supersede a completed turn.
    latest = completed = active = collab = snapshot = clean_at = None
    pointers = {}
    pointer_turns = {}
    errors = deque(maxlen=MAX_TURNS)
    used = 0
    deadline = time.monotonic() + READ_SECONDS
    with codex_rollout.open_bound_rollout(value, sid, archived=archived) as source:
        while line := source.readline(MAX_LINE + 1):
            used += len(line)
            if used > MAX_BYTES or len(line) > MAX_LINE or time.monotonic() >= deadline:
                raise codex_rollout.RolloutRefusal('rollout_observation_budget')
            if not line.endswith(b'\n'):
                raise codex_rollout.RolloutRefusal('rollout_record_incomplete')
            if not any(marker in line for marker in INTERESTING):
                continue
            row = codex_rollout.record(line)
            payload = row.get('payload')
            at = timestamp(row.get('timestamp'))
            if not isinstance(payload, dict) or at is None:
                continue
            if row['type'] == 'response_item' and active:
                mid = pointer_id(payload)
                if mid:
                    first_turn = pointer_turns.setdefault(mid, active)
                    if first_turn == active and len(pointers) < MAX_POINTERS:
                        pointers.setdefault(mid, at)
                    elif first_turn != active:
                        pointer_turns[mid] = None  # Exact text in multiple turns is ambiguous.
                    if len(pointer_turns) > MAX_POINTER_HISTORY:
                        raise codex_rollout.RolloutRefusal('rollout_observation_budget')
                continue
            if row['type'] != 'event_msg':
                continue
            kind, turn = payload.get('type'), payload.get('turn_id')
            if kind == 'token_count' and active and turn in (None, active):
                current_snapshot = snapshot_reset_value(payload)
                if current_snapshot is not None:
                    snapshot = current_snapshot
            if not valid_turn_id(turn):
                continue
            if kind == 'task_started':
                active, collab, snapshot, pointers = turn, None, None, {}
            elif kind == 'item_completed' and active == turn and collab_error(payload, sid):
                collab = collab or dict(code='collab_agent_errored', turn_id=turn, at=at)
                latest = (collab, dict(pointers), False)
            elif kind == 'task_complete' and active in (None, turn):
                error = error_record(payload, at, snapshot)
                completed = None
                if error is not None or collab is not None:
                    completed = latest = (error or collab, dict(pointers), True)
                    errors.append(completed)
                elif payload.get('error') is None:
                    latest = None
                    clean_at = at
                active, collab, snapshot, pointers = None, None, None, {}
            elif kind == 'turn_aborted' and active == turn:
                active, collab, snapshot, pointers = None, None, None, {}
    observations = list(errors)
    if latest is not None and not latest[2]:
        observations.append(latest)
    for _, exact, _ in observations:
        for mid in tuple(exact):
            if pointer_turns[mid] is None:
                del exact[mid]
    return latest, completed, tuple(errors), clean_at


def snapshot_reset_value(payload):
    """Copy only the bounded usage fields from one same-turn snapshot."""
    limits = payload.get('rate_limits')
    if not isinstance(limits, dict):
        return None
    return {slot: {field: limits[slot].get(field) for field in ('used_percent', 'resets_at')}
            for slot in ('primary', 'secondary') if isinstance(limits.get(slot), dict)}


def error_key(session, turn_id):
    return KEY_PREFIX + hashlib.sha256(json.dumps([session, turn_id]).encode()).hexdigest()


def read_route(route, path, cached=None):
    value, archived = codex_preview.saved_rollout(route, path=path)
    sid = route['session']
    stamp = codex_rollout.bound_signature(value, sid, archived=archived)
    if cached is not None and cached[0] == stamp:
        result = cached[1]
    else:
        result = scan(value, sid, archived=archived)
        if codex_rollout.bound_signature(value, sid, archived=archived) != stamp:
            raise codex_rollout.RolloutRefusal('rollout_changed')
    if codex_preview.saved_rollout(route, path=path) != (value, archived):
        raise codex_rollout.RolloutRefusal('rollout_binding_changed')
    return stamp, result


def served_candidates(state, route, observation):
    """Correlate a native accepted turn or an exact, broker-accepted queue pointer."""
    error, pointers, _ = observation
    notice_ids = {mid for key, (_, mid) in state.keys.items()
                  if key.startswith(('provider_', KEY_PREFIX))}
    candidates = []
    for message in (state.messages | state.compact_messages).values():
        target = message['route']
        if (message['id'] in notice_ids or 'close_request' in message
                or target['transport'] != 'codex' or target['session'] != route['session']
                or target['cwd'] != route['cwd'] or target['executable'] != route['executable']):
            continue
        current = state.endpoints.get((target['project'], target['name']))
        if (current is None or any(current[field] != target[field]
                                   for field in ('transport', 'session', 'cwd', 'executable'))
                or state.route_dropped(target)):
            continue
        accepted = message.get('codex_turn_id')
        if accepted is None:
            # Older running brokers kept the fixed IPC receipt only in events.
            suffix = f" tool output accepted by turn {error['turn_id']}"
            for event in reversed(message['events']):
                if event.get('state') == 'pending':
                    break  # A pending transition ends the previous delivery attempt.
                if event.get('state') == 'submitted' and event.get('note') in (
                        'Codex active' + suffix, 'Codex idle' + suffix):
                    accepted = error['turn_id']
                    break
        if accepted == error['turn_id']:
            at = timestamp(message.get('delivered_at'))
        elif message.get('codex_queue_accepted') or message.get('codex_queue_read') == 'retrieved':
            at = pointers.get(message['id'])
            if at is not None and not (message['created'] <= at <= error['at']):
                at = None
        else:
            at = None
        if at is not None:
            candidates.append((at, message))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates


def last_candidate(candidates):
    if candidates and (len(candidates) == 1 or candidates[0][0] > candidates[1][0]):
        return candidates[0][1]
    return None


def served_message(state, route, observation):
    return last_candidate(served_candidates(state, route, observation))


def reserve_notice(state, route, observation):
    error, _, settled = observation
    if (not settled or state.endpoints.get((route['project'], route['name'])) is not route
            or state.correspondence is not None and state.correspondence.loss):
        return None
    key = error_key(route['session'], error['turn_id'])
    if key in state.keys:
        return None
    candidates = served_candidates(state, route, observation)
    source = last_candidate(candidates)
    if source is None or any(message.get('codex_error_notified') for _, message in candidates):
        return None
    # A pre-existing legacy report is already visible. Keep that receipt.
    for legacy_key, (_, mid) in state.keys.items():
        if legacy_key.startswith('provider_failure_detected:'):
            notice = state.get(mid)
            if (notice['return_route']['transport'] != 'codex'
                    or notice['return_route']['session'] != route['session'] or notice.get('body_expired')):
                continue
            try:
                legacy = json.loads(notice['body'])
            except ValueError:
                continue
            if (isinstance(legacy, dict) and legacy.get('event') == 'provider_failure_detected'
                    and legacy.get('turn_id') == error['turn_id']):
                return None
    target, destination = source['route'], source['return_route']
    origin = state.endpoints[target['project'], target['name']]
    if state.route_dropped(destination):
        return None
    state.require_open_route(origin)
    state.require_open_route(destination)
    body = dict(event=EVENT, provider='codex', message=COLLAB_MESSAGE if
                error['code'] == 'collab_agent_errored' else MESSAGE, source_message_id=source['id'],
                codex_error_info=error['code'], turn_id=error['turn_id'], at=error['at'])
    if 'resets_at' in error:
        body['resets_at'] = error['resets_at']
    notice = state.provider_notice(origin, destination, json.dumps(body, sort_keys=True), key, EVENT,
                                   conversation=source['conversation'], protect=source['id'], one_way=True)
    for _, message in candidates:
        if message['id'] in state.messages or message['id'] in state.compact_messages:
            message['codex_error_notified'] = True
    return notice


class Monitor:
    def __init__(self, state):
        self.state = state
        self.cache = {}

    async def check_route(self, route, path):
        from delivery import push_if_peer

        key = route['project'], route['name']
        self.cache = {key: entry for key, entry in self.cache.items()
                      if self.state.endpoints.get(key) is entry[0]}
        cached = self.cache.get(key)
        binding = await asyncio.to_thread(read_route, route, path, cached[1] if cached else None)
        if self.state.endpoints.get(key) is not route:
            return
        self.cache[key] = (route, binding)
        latest, completed, errors, clean_at = binding[1]
        if (self.state.store is not None and completed is not None and completed[0]['code'] == 'usage_limit_exceeded'
                and 'resets_at' not in completed[0]):
            reset = await asyncio.to_thread(saved_usage_reset, self.state.store.directory / 'usage',
                                            completed[0]['at'])
            if reset:
                enriched = ({**completed[0], 'resets_at': reset}, *completed[1:])
                if latest is completed:
                    latest = enriched
                completed = enriched
        if self.state.endpoints.get(key) is not route:
            return
        previous_route, previous = self.state.codex_turn_errors.get(key, (None, None))
        previous_at = previous[0]['at'] if previous_route is route and previous is not None else None
        clean_after_previous = (clean_at is not None and (previous_at is None or clean_at > previous_at
            or clean_at == previous_at and any(error['turn_id'] == previous[0]['turn_id']
                                               for error, _, _ in errors)))
        if (latest is not None and (previous_at is None or latest[0]['at'] >= previous_at)
                or latest is None and clean_after_previous):
            self.state.codex_turn_errors[key] = (route, latest)
        if completed is None or error_key(route['session'], completed[0]['turn_id']) in self.state.keys:
            return
        source = served_message(self.state, route, completed)
        if source is None or source.get('codex_error_notified'):
            return
        try:
            notice = await self.state.action_async(dict(op=EVENT, route=route, observation=completed))
            if notice is not None:
                await asyncio.to_thread(push_if_peer, self.state.socket_path, notice)
        except (OSError, ValueError):
            # The durable receipt is authoritative even when the push fails.
            pass
