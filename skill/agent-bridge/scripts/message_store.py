"""Owner-private correspondence checkpoint. Runtime credentials never enter it."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import marshal
import math
import os
from pathlib import Path
import stat
import sys
import time
import uuid

import route_store
from codex_rollout import valid_turn_id
import provider_failures
import peer_wake
import retention

MESSAGE_FIELDS = ('id', 'conversation', 'project', 'sender', 'recipient', 'channel',
                  'sender_channel', 'body', 'reply_to', 'state', 'created')
INTENT_FIELDS = ('project', 'sender', 'recipient', 'channel', 'sender_channel', 'body', 'key', 'reply_to')
STATES = frozenset(('pending', 'dispatching', 'submitted', 'received', 'in_progress',
                    'uncertain', 'done', 'answered', 'failed'))
ARCHIVED_REASON = 'archived'
FRAME_BYTES = 1024 * 1024
SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_RECEIPTS = 8192
RESTORE_MESSAGES = 2048


# Shared with routing snapshots, including full-flush and directory barriers.
atomic_write = route_store.atomic_write

MALFORMED_CONTENT = (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError, OverflowError)


SLOW_SECONDS = 1
WRITE_STAGES = ('write', 'fsync', 'fullfsync', 'rename', 'directory_sync')


@contextmanager
def measure_stage(totals, stage):
    started = time.monotonic()
    try:
        yield
    finally:
        totals[stage] += time.monotonic() - started


def log_slow(event, *, timestamp=None, **fields):
    # Volatile diagnostics with fixed labels only. Stderr is best effort.
    try:
        record = dict(event=event, timestamp=timestamp or datetime.now(timezone.utc).isoformat(), **fields)
        sys.stderr.write(json.dumps(record) + '\n')
        sys.stderr.flush()
    except Exception:
        pass  # A diagnostic cannot change durable acceptance.


class UnsafeCheckpointError(ValueError):
    """Refuse startup while retaining an unsafe file for owner repair."""


def encoded(value):
    return (json.dumps(value, ensure_ascii=False) + '\n').encode()


def retry_record(raw):
    fields = {'version', 'status', 'attempts', 'backoff', 'cap', 'turn_id', 'fingerprint',
              'kind', 'failed_at', 'source_message_id', 'next_at', 'reservation_id', 'event_id'}
    if (not isinstance(raw, dict) or set(raw) != fields
            or type(raw['version']) is not int or raw['version'] != 1):
        raise ValueError('Invalid provider retry checkpoint')
    if raw['status'] not in ('waiting', 'reserved', 'accepted', 'unsafe', 'uncertain', 'exhausted', 'recovered'):
        raise ValueError('Invalid provider retry status')
    if not isinstance(raw['backoff'], list):
        raise ValueError('Invalid provider retry backoff')
    policy = provider_failures.retry_policy(tuple(raw['backoff']), raw['cap'])
    if type(raw['attempts']) is not int or not 0 <= raw['attempts'] <= policy.cap:
        raise ValueError('Invalid provider retry count')
    provider_failures.retry_event_body(provider_failures.DETECTED_EVENT, provider='codex',
        kind=raw['kind'], failed_at=raw['failed_at'], correlation=raw['turn_id'])
    if (not isinstance(raw['fingerprint'], str) or len(raw['fingerprint']) != 64
            or any(character not in '0123456789abcdef' for character in raw['fingerprint'])):
        raise ValueError('Invalid provider retry fingerprint')
    for field in ('source_message_id', 'reservation_id', 'event_id'):
        if raw[field] is not None and str(uuid.UUID(raw[field])) != raw[field]:
            raise ValueError('Invalid provider retry correlation')
    due = raw['next_at']
    if due is not None and (type(due) not in (int, float) or not math.isfinite(due) or due < 0):
        raise ValueError('Invalid provider retry deadline')
    if raw['status'] == 'reserved' and (raw['reservation_id'] is None or raw['event_id'] is None):
        raise ValueError('Missing provider retry reservation')
    return {field: raw[field] for field in sorted(fields)}


def message_record(raw):
    result = {key: raw[key] for key in MESSAGE_FIELDS}
    for key in ('id', 'conversation'):
        if str(uuid.UUID(result[key])) != result[key]:
            raise ValueError('Invalid message identity')
    if result['reply_to'] is not None:
        uuid.UUID(result['reply_to'])
    if 'mcp_operation_send' in raw:
        if type(raw['mcp_operation_send']) is not bool or result['reply_to'] is not None:
            raise ValueError('Invalid MCP operation send')
        result['mcp_operation_send'] = raw['mcp_operation_send']
    if 'independent_reply' in raw:
        if raw['independent_reply'] is not True or result['reply_to'] is None:
            raise ValueError('Invalid independent reply')
        result['independent_reply'] = True
    if result['state'] not in STATES:
        raise ValueError('Invalid message state')
    if raw.get('auto_delivery') == 'ready' and result['state'] == 'pending':
        result['auto_delivery'] = 'ready'
    compact = raw.get('body_expired') is True
    if not compact and 'body_ttl_anchor_at' in raw:
        raise ValueError('Compaction anchor belongs only to compact correspondence')
    if not isinstance(result['body'], str) or (result['body'] != '' if compact else not 1 <= len(result['body'].encode()) <= 32768):
        raise ValueError('Invalid message body')
    for field in ('project', 'sender', 'recipient'):
        route_store.identifier(result[field])
    if not isinstance(result['created'], str):
        raise ValueError('Invalid message time')
    for field in ('route', 'return_route'):
        result[field] = route_store.route_record(raw[field], pinned=bool(raw[field].get('channel')))
    if (result['route']['project'] != result['project']
            or result['route']['name'] != result['recipient']
            or result['return_route']['name'] != result['sender']):
        raise ValueError('Inconsistent message routes')
    if 'reason' in raw:
        if (raw['reason'] != ARCHIVED_REASON or result['state'] != 'failed'
                or result['route']['transport'] != 'codex'):
            raise ValueError('Invalid delivery reason')
        result['reason'] = ARCHIVED_REASON
    if 'codex_queue_accepted' in raw:
        if (raw['codex_queue_accepted'] is not True or result['route']['transport'] != 'codex'
                or result['state'] not in ('submitted', 'received', 'in_progress', 'answered', 'done')):
            raise ValueError('Invalid Codex queue acceptance')
        result['codex_queue_accepted'] = True
    if 'codex_queue_read' in raw:
        marker = raw['codex_queue_read']
        if (result['route']['transport'] != 'codex' or 'close_request' in raw
                or marker not in ('ready', 'retrieved') or result['state'] == 'pending'):
            raise ValueError('Invalid Codex queue read marker')
        result['codex_queue_read'] = marker
    if 'codex_hook_offer_recorded' in raw:
        if (raw['codex_hook_offer_recorded'] is not True or result['route']['transport'] != 'codex'
                or 'close_request' in raw):
            raise ValueError('Invalid Codex hook offer marker')
        result['codex_hook_offer_recorded'] = True
    if 'codex_turn_id' in raw:
        if (result['route']['transport'] != 'codex' or not valid_turn_id(raw['codex_turn_id'])
                or result['state'] not in ('submitted', 'received', 'in_progress', 'answered', 'done')):
            raise ValueError('Invalid accepted Codex turn ID')
        result['codex_turn_id'] = raw['codex_turn_id']
    if 'codex_error_notified' in raw:
        if result['route']['transport'] != 'codex' or raw['codex_error_notified'] is not True:
            raise ValueError('Invalid Codex turn error receipt')
        result['codex_error_notified'] = True
    if 'codex_error_notice' in raw:
        if (result['return_route']['transport'] != 'codex' or raw.get('one_way') is not True
                or raw['codex_error_notice'] not in ('new', 'attempted')):
            raise ValueError('Invalid Codex turn error notice')
        result['codex_error_notice'] = raw['codex_error_notice']
    if 'close_request' in raw:
        request = raw['close_request']
        close_id = request['close_id']
        route = route_store.route_record(request['target'])
        if (str(uuid.UUID(close_id)) != close_id or route['transport'] != 'codex'
                or result['route']['transport'] != 'codex'
                or result['return_route']['transport'] != 'realtime' or result['reply_to'] is not None):
            raise ValueError('Invalid Codex close control record')
        result['close_request'] = {'close_id': close_id, 'target': route}
    if raw.get('dispatch_started_at') is not None:
        started = raw['dispatch_started_at']
        if (not isinstance(started, str) or len(started) > 40
                or datetime.fromisoformat(started).utcoffset() is None):
            raise ValueError('Invalid dispatch start time')
        result['dispatch_started_at'] = started
    if raw.get('acknowledged_at') is not None:
        if not isinstance(raw['acknowledged_at'], str):
            raise ValueError('Invalid acknowledgement time')
        result['acknowledged_at'] = raw['acknowledged_at']
    for field in ('delivered_at', 'completed_at', 'retention_adopted_at', 'reply_deadline_at', 'last_reply_at'):
        if field in raw:
            if not retention.valid_time(raw[field]):
                raise ValueError('Invalid retention time')
            result[field] = raw[field]
    if 'one_way' in raw:
        if type(raw['one_way']) is not bool:
            raise ValueError('Invalid message intent')
        result['one_way'] = raw['one_way']
    if result.get('one_way') and ('reply_deadline_at' in result or result['reply_to'] is not None):
        raise ValueError('Conflicting message intent')
    if compact:
        if (not retention.valid_time(raw.get('compacted_at'))
                or not retention.valid_time(raw.get('lookup_expires_at'))
                or raw['lookup_expires_at'] != raw['compacted_at'] + retention.LOOKUP_TTL
                or not isinstance(raw.get('body_sha256'), str)
                or len(raw['body_sha256']) != 64
                or any(c not in '0123456789abcdef' for c in raw['body_sha256'])
                or type(raw.get('body_chars')) is not int or not 1 <= raw['body_chars'] <= 32768
                or type(raw.get('body_bytes')) is not int or not 1 <= raw['body_bytes'] <= 32768):
            raise ValueError('Invalid compact correspondence')
        state = result['state']
        one_way = (result.get('one_way') is True and
                   (state == 'received' or state == 'submitted'
                    and result['route']['transport'] in retention.PUSH_TRANSPORTS))
        expired_request = (state in ('submitted', 'received')
                           and retention.valid_time(result.get('delivered_at'))
                           and retention.valid_time(result.get('reply_deadline_at'))
                           and raw['compacted_at'] >= max(result['delivered_at'], result['reply_deadline_at']) + retention.BODY_TTL)
        if state not in ('done', 'answered') and not one_way and not expired_request:
            raise ValueError('Unsafe compact message state')
        # The body was removed against this immutable planner anchor. A later
        # correlated answer may change completed_at/state without changing when
        # the original body satisfied its TTL.
        anchor = raw.get('body_ttl_anchor_at')
        if not retention.valid_time(anchor) or raw['compacted_at'] < anchor + retention.BODY_TTL:
            raise ValueError('Compact message precedes safe body TTL')
        for field in ('body_expired', 'compacted_at', 'lookup_expires_at', 'body_ttl_anchor_at', 'body_sha256', 'body_chars', 'body_bytes'):
            result[field] = raw[field]
    if raw.get('provider_retry') is not None:
        result['provider_retry'] = retry_record(raw['provider_retry'])
    # claude-peer wake evidence (#121): normalized fields and fixed codes only, no diagnostics.
    # A malformed entry is dropped on its own; it never costs the correspondence.
    wakes = peer_wake.wake_records(raw.get('wakes'))
    if wakes:
        result['wakes'] = wakes
    # Provider diagnostics may contain secrets. Neither diagnostics nor event
    # payloads are needed to reconcile delivery, so never serialize them.
    result.update(note=None, events=[])
    if len(encoded(result)) > FRAME_BYTES:
        raise ValueError('Correspondence message exceeds frame byte limit')
    return result


def intent_record(key, intent):
    if not isinstance(key, str) or not 1 <= len(key) <= 256 or not isinstance(intent, dict):
        raise ValueError('Invalid idempotency record')
    if set(intent) == {'fingerprint'}:
        digest = intent['fingerprint']
        if (not isinstance(digest, str) or len(digest) != 64
                or any(c not in '0123456789abcdef' for c in digest)):
            raise ValueError('Invalid idempotency fingerprint')
        return dict(intent)
    if (not set(INTENT_FIELDS).issubset(intent)
            or set(intent) - set(INTENT_FIELDS) - {'one_way', 'reply_deadline_seconds'}
            or intent['key'] != key
            or any(value is not None and not isinstance(value, str)
                   for field, value in intent.items() if field in INTENT_FIELDS)):
        raise ValueError('Invalid idempotency record')
    if 'one_way' in intent and type(intent['one_way']) is not bool:
        raise ValueError('Invalid one-way intent')
    seconds = intent.get('reply_deadline_seconds')
    if seconds is not None and (not retention.valid_time(seconds) or seconds > retention.LOOKUP_TTL):
        raise ValueError('Invalid reply deadline')
    return dict(intent)


def receipt_record(key, value):
    expiry = value['expires']
    if type(expiry) not in (int, float) or not math.isfinite(expiry) or expiry <= 0:
        raise ValueError('Invalid receipt expiry')
    if (len(key) != 3 or any(not isinstance(k, str) for k in key)
            or len(key[0]) != 64 or len(key[1]) != 64):
        raise ValueError('Invalid receipt binding')
    fields = ('id', 'acknowledged', 'acknowledged_at', 'broker_instance', 'reconcile_until')
    result = {field: value['result'][field] for field in fields}
    if (result['id'] != key[2] or result['acknowledged'] is not True
            or not isinstance(result['acknowledged_at'], str)
            or result['reconcile_until'] != value['expires']):
        raise ValueError('Invalid receipt')
    uuid.UUID(result['id'])
    uuid.UUID(result['broker_instance'])
    normalized = dict(result=result, expires=value['expires'])
    if len(encoded(normalized)) > 1024:
        raise ValueError('Receipt exceeds byte limit')
    return [list(key), normalized]


def snapshot_record(value):
    expiry = value['expires']
    if (type(expiry) not in (int, float) or not math.isfinite(expiry) or expiry <= 0
            or not isinstance(value['owner'], str) or len(value['owner']) != 64
            or not isinstance(value['context'], str) or len(value['context']) != 64):
        raise ValueError('Invalid snapshot binding or expiry')
    fields = ('id', 'agent_session_id', 'created_at', 'project', 'sender', 'recipient',
              'provenance', 'reply_to', 'state', 'acknowledged', 'acknowledged_at',
              'body_chars', 'body_bytes', 'body_sha256')
    items = []
    for item in value['items']:
        metadata = {field: item[field] for field in fields}
        for address in ('sender', 'recipient'):
            metadata[address] = {field: item[address].get(field)
                                 for field in ('project', 'name', 'transport', 'channel', 'generation')}
        items.append(metadata)
    size = len(json.dumps(items, ensure_ascii=False).encode())
    if size != value['bytes'] or size > 4 * 1024 * 1024:
        raise ValueError('Invalid inbox snapshot byte count')
    return dict(owner=value['owner'], context=value['context'], items=items,
                expires=value['expires'], bytes=size)


def signature(value):
    """Exact bytes of a source record, or None when it cannot be compared safely.

    Format 2 has no object references, so equal bytes mean equal types, values
    and order: 1, True and 1.0 differ, unlike with ==.
    """
    try:
        return marshal.dumps(value, 2)
    except ValueError:
        return None


def message_signature(raw):
    # message_record never reads these two fields and always writes them empty.
    return signature({key: value for key, value in raw.items() if key not in ('note', 'events')})


def fragment(value):
    return json.dumps(value, ensure_ascii=False).encode()


def message_entry(raw):
    record = message_record(raw)
    return (fragment(record), 'one_way' in record or 'reply_deadline_at' in record,
            {key: record[key] for key in ('id', 'sender', 'recipient', 'created')})


def compact_entry(raw):
    data = fragment(message_record(raw))
    if len(data) + 1 > retention.MAX_COMPACT_BYTES:
        raise ValueError('Compact correspondence limit reached')
    return (data,)


def key_entry(row):
    key, intent, mid = row
    record = intent_record(key, intent)
    return fragment([key, record, mid]), set(record) != set(INTENT_FIELDS)


def loss_identity(raw):
    item = {field: raw[field] for field in ('id', 'sender', 'recipient', 'created')}
    if any(value is not None and not isinstance(value, str) for value in item.values()):
        raise ValueError('Invalid loss identity')
    return item


def loss_report(raw):
    if (not isinstance(raw, dict) or not isinstance(raw['file'], str)
            or not isinstance(raw['reason'], str) or type(raw['detected_at']) is not int
            or type(raw['unknown_identities']) is not bool or not isinstance(raw['lost'], list)):
        raise ValueError('Invalid loss report')
    report = {field: raw[field] for field in ('file', 'reason', 'detected_at', 'unknown_identities')}
    report['lost'] = [loss_identity(item) for item in raw['lost']]
    return report


class MessageStore:
    def __init__(self, directory, max_messages):
        # RouteStore already owns the directory's exclusive lock and validates
        # its owner and 0700 permissions for the whole lifetime of this store.
        self.path = Path(directory) / 'correspondence.json'
        self.manifest = self.path.with_name('correspondence-index.json')
        self.loss = self.path.with_name('correspondence-lost.json').exists()
        self.max_messages = max_messages
        self.retained_limit = max_messages
        self.last_save_seconds = None
        self.max_save_seconds = 0.0
        self.checkpoint_bytes = 0
        # Validated records of the last encoded checkpoint, by section and key.
        self.validated = dict(messages={}, compact={}, keys={})
        self.max_bytes = max_messages * FRAME_BYTES + SNAPSHOT_BYTES + MAX_RECEIPTS * 1024 + retention.MAX_COMPACT * retention.MAX_COMPACT_BYTES
        self.restore_bytes = max(max_messages, RESTORE_MESSAGES) * FRAME_BYTES + SNAPSHOT_BYTES + MAX_RECEIPTS * 1024 + retention.MAX_COMPACT * retention.MAX_COMPACT_BYTES

    def read(self, path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, 'rb') as source:
                info = os.fstat(source.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077):
                    raise UnsafeCheckpointError(f'{path}: must be owner-private and regular')
                ceiling = self.restore_bytes
                if info.st_size > ceiling and path == self.path:
                    # A larger prior configuration may exceed the default restore
                    # floor. Its metadata index bounds the old payload independently
                    # of the new retention setting. Never replay the index as mail.
                    try:
                        index = self.read(self.manifest)
                    except (FileNotFoundError, *MALFORMED_CONTENT, UnicodeError) as error:
                        raise UnsafeCheckpointError(f'{path}: oversized checkpoint requires valid index {self.manifest}') from error
                    if not isinstance(index, dict) or index.get('version') != 1 or not isinstance(index.get('messages'), list):
                        raise UnsafeCheckpointError(f'{path}: oversized checkpoint requires valid index {self.manifest}')
                    try:
                        for item in index['messages']:
                            loss_identity(item)
                    except MALFORMED_CONTENT as error:
                        raise UnsafeCheckpointError(f'{self.manifest}: invalid metadata identities for {path}') from error
                    ceiling = max(ceiling, len(index['messages']) * FRAME_BYTES + SNAPSHOT_BYTES + MAX_RECEIPTS * 1024)
                if info.st_size > ceiling:
                    raise UnsafeCheckpointError(f'{path}: exceeds restoration byte ceiling')
                try:
                    return json.load(source)
                except RecursionError:
                    raise ValueError('Correspondence JSON nesting limit exceeded') from None
        except OSError as error:
            if error.filename is not None:
                raise
            raise OSError(error.errno, error.strerror or str(error), str(path)) from error

    def save(self, state):
        started = time.monotonic()
        cpu_started = time.thread_time()
        stages = dict(validation_serialize=0.0,
                      manifest=dict.fromkeys(WRITE_STAGES, 0.0),
                      payload=dict.fromkeys(WRITE_STAGES, 0.0))
        outcome = 'failed'
        try:
            self._save(state, stages)
            outcome = 'saved'
        finally:
            self.last_save_seconds = time.monotonic() - started
            self.max_save_seconds = max(self.max_save_seconds, self.last_save_seconds)
            if self.last_save_seconds > SLOW_SECONDS:
                log_slow('checkpoint_save_slow', duration_seconds=self.last_save_seconds,
                         thread_cpu_seconds=time.thread_time() - cpu_started,
                         bytes=self.checkpoint_bytes, retained_count=len(state.messages),
                         outcome=outcome, stages_seconds=stages)

    def update_save_status(self, saved):
        """Copy a worker's finished save status on the broker loop."""
        self.retained_limit = saved.retained_limit
        self.last_save_seconds = saved.last_save_seconds
        self.max_save_seconds = saved.max_save_seconds
        self.checkpoint_bytes = saved.checkpoint_bytes
        self.validated = saved.validated

    def _entries(self, section, rows, sign, build):
        """Validate and encode new or changed rows; reuse the ones proven unchanged.

        An entry is reused only for the exact source it was built from, so it
        stays correct even if the write that followed failed.
        """
        known, fresh = self.validated[section], {}
        entries = []
        for key, raw in rows:
            signed = sign(raw)
            previous = known.get(key) if signed is not None else None
            entry = previous[1] if previous is not None and previous[0] == signed else build(raw)
            if signed is not None:
                fresh[key] = signed, entry
            entries.append(entry)
        return entries, fresh

    def _encode_checkpoint(self, state):
        if len(state.compact_messages) > retention.MAX_COMPACT:
            raise ValueError('Compact correspondence limit reached')
        compact, known_compact = self._entries(
            'compact', state.compact_messages.items(), message_signature, compact_entry)
        messages, known_messages = self._entries(
            'messages', state.messages.items(), message_signature, message_entry)
        if len(messages) > self.retained_limit:
            raise ValueError('Correspondence message count limit reached')
        current = time.time()
        receipts = [receipt_record(key, value) for key, value in state.inbox_receipts.items()
                    if value['expires'] > current]
        snapshots = {key: snapshot_record(value) for key, value in state.inbox_snapshots.items()
                     if value['expires'] > current}
        if len(receipts) > MAX_RECEIPTS or len(snapshots) > 16:
            raise ValueError('Correspondence inbox count limit reached')
        if sum(value['bytes'] for value in snapshots.values()) > SNAPSHOT_BYTES:
            raise ValueError('Correspondence inbox byte limit reached')
        keys, known_keys = self._entries(
            'keys', ((key, [key, intent, mid]) for key, (intent, mid) in state.keys.items()
                     if mid in state.messages or mid in state.compact_messages), signature, key_entry)
        # Version 2 is required once compact receipts exist: a v1 writer cannot
        # preserve their dedup and return routes. Rollback needs this reader.
        version = 2 if (compact or any(entry[1] for entry in messages)
                               or any(entry[1] for entry in keys)) else 1
        # The same bytes as encoding the whole checkpoint object at once.
        data = b''.join((
            b'{"version": %d, "messages": [' % version, b', '.join(entry[0] for entry in messages),
            b'], "compact": [', b', '.join(entry[0] for entry in compact),
            b'], "keys": [', b', '.join(entry[0] for entry in keys),
            b'], "receipts": ', fragment(receipts), b', "snapshots": ', fragment(snapshots), b'}\n'))
        if len(data) > self.max_bytes:
            raise ValueError('Correspondence checkpoint byte limit reached')
        self.validated = dict(messages=known_messages, compact=known_compact, keys=known_keys)
        return data, [entry[2] for entry in messages], len(messages)

    def _save(self, state, stages):
        with measure_stage(stages, 'validation_serialize'):
            data, index, message_count = self._encode_checkpoint(state)

        def write_manifest():
            with measure_stage(stages, 'validation_serialize'):
                manifest_data = encoded(dict(version=1, messages=index))
            atomic_write(self.manifest, manifest_data,
                         measure=lambda stage: measure_stage(stages['manifest'], stage))

        def write_payload():
            atomic_write(self.path, data,
                         measure=lambda stage: measure_stage(stages['payload'], stage))

        # After initialization, commit the bounded metadata index first. It is
        # never replayed as mail. Truncation leaves IDs diagnosable.
        if not self.path.exists():
            # No accepted checkpoint exists yet. Write the payload first so an
            # interrupted initial save cannot leave a speculative loss index.
            write_payload()
            write_manifest()
        else:
            write_manifest()
            write_payload()
        self.retained_limit = max(self.max_messages, message_count)
        self.checkpoint_bytes = len(data)

    def load(self):
        self.read_loss_reports()
        empty = dict(messages=[], compact=[], keys=[], receipts=[], snapshots={})
        try:
            raw = self.read(self.path)
        except FileNotFoundError:
            if not self.manifest.exists():
                return empty
            return self.lost('checkpoint missing', empty)
        except UnsafeCheckpointError:
            raise
        except (ValueError, UnicodeError):
            return self.lost('checkpoint corrupt', empty)
        try:
            decoded = self.decode(raw)
        except MALFORMED_CONTENT:
            return self.lost('invalid checkpoint records; entire checkpoint dropped', empty)
        self.retained_limit = max(self.max_messages, len(decoded['messages']))
        # Signed facade handles bind the old broker instance and are unreachable.
        return dict(decoded, receipts=[], snapshots={})

    def decode(self, raw):
        """Strict read-only validation shared by startup and offline dry run."""
        if (not isinstance(raw, dict) or raw['version'] not in (1, 2)
                or not isinstance(raw['messages'], list)):
            raise ValueError('Invalid checkpoint version or count')
        messages = [message_record(m) for m in raw['messages']]
        compact = [message_record(m) for m in raw.get('compact', [])]
        if raw['version'] == 1 and (compact or any('one_way' in m or 'reply_deadline_at' in m for m in messages)):
            raise ValueError('Retention intents require checkpoint version 2')
        if (len(compact) > retention.MAX_COMPACT
                or any(not m.get('body_expired') or len(encoded(m)) > retention.MAX_COMPACT_BYTES for m in compact)
                or any(m.get('body_expired') for m in messages)):
            raise ValueError('Invalid compact correspondence count')
        ids = {m['id'] for m in messages + compact}
        if len(ids) != len(messages) + len(compact):
            raise ValueError('Duplicate message')
        keys = raw['keys']
        if (not isinstance(keys, list) or len(keys) > len(ids)
                or any(not isinstance(row, list) or len(row) != 3 for row in keys)):
            raise ValueError('Invalid idempotency rows')
        if len({row[0] for row in keys}) != len(keys):
            raise ValueError('Invalid idempotency count')
        compact_ids = {m['id'] for m in compact}
        for key, intent, mid in keys:
            if mid not in ids or (mid in compact_ids) != ('fingerprint' in intent):
                raise ValueError('Invalid idempotency binding')
            intent_record(key, intent)
            if raw['version'] == 1 and set(intent) != set(INTENT_FIELDS):
                raise ValueError('Retention intents require checkpoint version 2')
        receipts, snapshots = raw['receipts'], raw['snapshots']
        if len(receipts) > MAX_RECEIPTS or len(snapshots) > 16:
            raise ValueError('Invalid inbox count')
        receipts = [receipt_record(key, value) for key, value in receipts]
        snapshots = {key: snapshot_record(value) for key, value in snapshots.items()}
        if sum(value['bytes'] for value in snapshots.values()) > SNAPSHOT_BYTES:
            raise ValueError('Invalid inbox byte count')
        return dict(messages=messages, compact=compact, keys=keys, receipts=receipts, snapshots=snapshots, version=raw['version'])

    def retention_dry_run(self, current=None):
        # Deliberately does not call load(), RouteStore(), loss handling or save().
        # A broker may be live: the atomic payload is coherent but waiters are not
        # present in a checkpoint; its counts are an offline upper bound only.
        directory = self.path.parent.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
                or stat.S_IMODE(directory.st_mode) != 0o700):
            raise UnsafeCheckpointError('Retention dry run requires an owner-private state directory')
        raw = self.decode(self.read(self.path))
        current = time.time() if current is None else current
        planned = retention.plan({m['id']: m for m in raw['messages']},
                                 {m['id']: m for m in raw['compact']}, {}, current, self.max_messages)
        return dict(planned['counts'], dry_run=True, live_waiters_visible=False,
                    counts_are_upper_bound=True, checkpoint_version=raw['version'])

    def read_loss_reports(self):
        path = self.path.with_name('correspondence-lost.json')
        try:
            raw = self.read(path)
        except FileNotFoundError:
            return []
        except UnsafeCheckpointError:
            raise
        except MALFORMED_CONTENT:
            return self.quarantine_loss_ledger(path)
        try:
            previous = raw.get('previous', [])
            if not isinstance(previous, list):
                raise ValueError('Invalid loss history')
            return [loss_report(item) for item in previous] + [loss_report(raw)]
        except MALFORMED_CONTENT:
            return self.quarantine_loss_ledger(path)

    def quarantine_loss_ledger(self, path):
        quarantine = self.quarantine(path, 'correspondence-lost-corrupt')
        self.loss = True
        report = dict(file=path.name, reason='Malformed loss ledger; previous history quarantined',
                      detected_at=time.time_ns(), lost=[], unknown_identities=True)
        atomic_write(path, encoded(dict(report, previous=[])))
        print(json.dumps(dict(correspondence_drop=path.name, reason=report['reason'],
                              quarantine=quarantine.name, lost_ids=[], unknown_identities=True)),
              file=sys.stderr, flush=True)
        return [report]

    def lost(self, reason, empty):
        try:
            index = self.read(self.manifest)['messages']
            if not isinstance(index, list):
                raise ValueError('Invalid correspondence index')
            records = [loss_identity(row) for row in index]
        except (*MALFORMED_CONTENT, OSError):
            records = [dict(id=None, sender=None, recipient=None, created=None)]
        self.record_loss(reason, records)
        if self.path.exists() and not self.path.is_symlink():
            self.quarantine(self.path, 'correspondence-corrupt')
        return empty

    def quarantine(self, path, stem):
        destination = path.with_name(stem + '.json')
        if destination.exists():
            destination = path.with_name(f'{stem}-{time.time_ns()}-{uuid.uuid4().hex}.json')
        os.replace(path, destination)
        route_store.sync_directory(path.parent)
        return destination

    def record_loss(self, reason, records):
        self.loss = True
        report = dict(file=self.path.name, reason=reason, detected_at=time.time_ns(), lost=records,
                      unknown_identities=any(row['id'] is None for row in records))
        loss_path = self.path.with_name('correspondence-lost.json')
        report['previous'] = self.read_loss_reports()
        loss_data = encoded(report)
        if len(loss_data) > self.restore_bytes:
            raise ValueError('Correspondence loss ledger byte limit reached; owner intervention required')
        atomic_write(loss_path, loss_data)
        print(json.dumps(dict(correspondence_drop=self.path.name, reason=reason,
                              lost_ids=[row['id'] for row in records])), file=sys.stderr, flush=True)
