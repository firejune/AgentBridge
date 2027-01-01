"""Single-process broker: durable routing and bounded correspondence."""
import asyncio
from collections import deque, namedtuple
from concurrent.futures import ThreadPoolExecutor
from copy import copy, deepcopy
from datetime import datetime, timezone
import fcntl
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import stat
from subprocess import TimeoutExpired
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import route_store
import retros
import codex_archive
import codex_hook_mail
import codex_preview
import codex_queue
import codex_wake_open
from codex_live import DeliveryError, ThreadArchived
from new_session_policy import CODEX_SELF_ARCHIVE, load_policy
import message_store
import retention
import usage
import provider_failures
import codex_failures
import codex_turn_errors
import agy_live
import peer_wake

DEFAULT_SOCKET = Path.home() / '.local/share/agent-bridge/bridge.sock'
MAX_FRAME = 1024 * 1024
INBOX_TTL = 3600
INBOX_MAX_SNAPSHOTS = 16
INBOX_SNAPSHOT_BYTES = 4 * 1024 * 1024
INBOX_TOTAL_BYTES = 16 * 1024 * 1024
INBOX_PAGE_BYTES = 128 * 1024
INBOX_MAX_RECEIPTS = 8192
CLOSE_KEY_PREFIX = 'agent-bridge-close:'
CLOSE_ROUTE_MISMATCH = 'Codex close generation or session does not match the closing route'
INBOX_REPLY_KEY_PREFIX = 'agent-bridge-inbox-reply:'
LEGACY_MCP_SENDER = re.compile(r'mcp-(?:[0-9a-f]{16}|[0-9a-f]{32})')
PROVIDER_NOTICE_KEY_PREFIXES = tuple(event + ':' for event in (
    provider_failures.DETECTED_EVENT, provider_failures.RETRY_EVENT, provider_failures.EXHAUSTED,
    provider_failures.UNSAFE, provider_failures.UNCERTAIN, codex_turn_errors.EVENT))
CLOSE_OPERATOR_FILE = 'close-operator.json'
CLOSE_OPERATOR_GUARD_VERSION = 1
CLOSE_OPERATOR_CASCADE_GUARD_VERSION = 1
CLOSING_ROUTE_ERROR = 'Codex route is closing'
CODEX_STOP_TTL = 30
CODEX_STOP_LIMIT = 256
CODEX_RECEIVE_SECONDS = 10
CODEX_READ_NO_MATCH = 'No correspondence matches this Codex thread and message ID.'
CODEX_READ_BEFORE_SETTLEMENT = 'Codex retrieved the message before queue settlement'
CODEX_READ_FROM_QUEUE = 'Codex received the message from the queue notice'
READ_ONLY_OPS = ('ping', 'routes', 'channels', 'show', 'conversation', 'inbox', 'retention-plan',
                 'close-operator-status', 'delivery-state')
TIMED_CLAIM_OPS = ('claim', 'claim-guarded', 'release-claim')
# Operations that only mutate staged correspondence. Routing, archive, wait
# registration and callbacks that inspect live state remain ordering barriers.
GROUPED_MUTATIONS = (*TIMED_CLAIM_OPS, 'send', 'send-with-retention', 'reply',
                     'ack', 'progress', 'resolve', 'finish', 'note-pending')
MAX_COMMIT_GROUP = 64
Mutation = namedtuple('Mutation', 'future operation args admit grouped queued_at')
CHECKPOINT_FIELDS = ('messages', 'compact_messages', 'keys', 'inbox_receipts', 'inbox_snapshots')
Checkpoint = namedtuple('Checkpoint', CHECKPOINT_FIELDS)


def now():
    return datetime.now(timezone.utc).isoformat()


def seconds_since(stamp, current):
    """Age of an ISO UTC stamp written by now(), or None when unreadable."""
    try:
        parsed = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return current - parsed.timestamp()


def dispatch_age(message, current):
    started = message.get('dispatch_started_at')
    if started is None:
        # Older records may lack the stamp; the event that entered the state has it.
        started = next((entry.get('at') for entry in reversed(message.get('events') or ())
                        if entry.get('state') == 'dispatching'), None)
    return seconds_since(started, current)


def identifier(value):
    if not isinstance(value,str) or not re.fullmatch(r'[a-z][a-z0-9_-]*',value):
        raise ValueError('Use a lowercase identifier')
    return value


def wire(value):
    data = (json.dumps(value,ensure_ascii=False)+'\n').encode()
    if len(data) > MAX_FRAME:
        raise ValueError('Response exceeds frame limit; use a smaller query')
    return data


def route_key(route):
    return tuple(route.get(k) for k in ('project','name','transport','session','cwd','channel','generation'))


def same_archive_endpoint(left, right):
    fields = ('transport', 'session', 'cwd')
    return all(left.get(field) == right.get(field) for field in fields)


def same_codex_thread(left, right):
    return left['transport'] == right['transport'] == 'codex' and left['session'] == right['session']


TERMINAL_STATES = frozenset(('done', 'answered', 'failed'))
RECIPIENT_SETTLED_STATES = frozenset(('done', 'answered'))
CODEX_QUEUE_READABLE_STATES = frozenset(('dispatching', 'submitted', 'uncertain', 'received', 'in_progress'))
SAVED_STATE_REMOVED = ('The saved-state release was removed (#212): Agent Bridge never writes Codex state. '
                       'Archive the thread natively in Codex, then run close --finish.')
UNKNOWN_MESSAGE_ERROR = 'Unknown message; broker may have restarted'
REGISTER_CONFLICT_ERROR = 'Route name is already in use; use a different name'
LEGACY_CAPACITY_ERROR = ('In-memory message limit reached: no evictable terminal messages; '
                         'pending or protected work is retained')
TTL_CAPACITY_ERROR = ('Active-message limit reached: TTL or protected work prevents safe cleanup; '
                      'inspect retention --live; no messages evicted before TTL')
MESSAGE_CAPACITY_ERRORS = frozenset((LEGACY_CAPACITY_ERROR, TTL_CAPACITY_ERROR))
GUARDED_CLAIM_WINDOW = 10
CLAIM_RELEASE_NOTE = 'Claude claim response was lost. The claim was released before any peer write.'
# Legitimate pushes settle in well under a minute and `close --timeout` caps at
# 600 s. A sender that dies mid-push never reports; past this bound the broker
# moves the message to `uncertain` by name. It never resends (issue #153).
DISPATCH_LIMIT = 600
DISPATCH_CHECK_INTERVAL = 30
DISPATCH_EXPIRED_NOTE = (f'Dispatch outcome was not reported within {DISPATCH_LIMIT} s; '
                         'check the receiving session before resolving')
PENDING_ATTENTION_SECONDS = 3600
AUTO_DELIVERY_GRACE = 60
# The broker keeps one close request at a time in the operator chat and sends the rest itself (#424).
CLOSE_TURN_INTERVAL = 3
CLOSE_TURN_STALL_SECONDS = 600  # without progress for this long, a request stops holding the line
CLOSE_TURN_HOLDS = 3
CLOSE_TURN_HOLD_SECONDS = 120
CLOSE_TURN_WAIT = 'Close request waits its turn'
CLOSE_RELEASE_NOTE = 'Close operator released the handoff without acting: '
CLOSE_HELD_NOTE = 'Close request held before sending: '
CLOSE_AGAIN_NOTE = 'Close requested again'
STALE_DELIVERY_LIMIT = 20
ARCHIVE_BLOCKED_ERROR = 'Archive cleanup blocked by an active delivery, provider continuation or wait'
SELF_ARCHIVE_TIMEOUT = 180


def close_progress_at(message):
    return message['events'][-1]['at'] if message['events'] else message['created']


def close_turn_history(message):
    """Whether this close request was dispatched, and how often it was held, since it was last asked for."""
    dispatched, holds = False, 0
    for event in message['events']:
        note = event.get('note') or ''
        if note == CLOSE_AGAIN_NOTE:
            dispatched, holds = False, 0
        elif event['state'] == 'dispatching':
            dispatched = True
        elif note.startswith(CLOSE_HELD_NOTE):
            holds += 1
    return dispatched, holds


def delivery_destination(route):
    return route['transport'], route['session']


UNREACHABLE_WAKE_CODES = frozenset(('no_desktop_session', 'live_unreachable', 'inbox_off', 'archived'))


def unreachable_wake(wake):
    """A kept wake record (#121) showing the routed Claude session could not be reached."""
    return isinstance(wake, dict) and (wake.get('state') == 'unsupported'
                                       or wake.get('code') in UNREACHABLE_WAKE_CODES)


def valid_claim_token(token):
    if not isinstance(token, str) or len(token) != 36:
        return False
    try:
        value = uuid.UUID(token)
    except ValueError:
        return False
    return value.version == 4 and str(value) == token


def guarded_claim_fields(args):
    token = args.get('claim_token')
    if not valid_claim_token(token):
        raise ValueError('Invalid delivery claim token')
    admit_until = args.get('admit_until')
    if type(admit_until) not in (int, float) or not 0 < admit_until <= time.monotonic() + GUARDED_CLAIM_WINDOW:
        raise ValueError('Invalid delivery claim admission deadline')
    return token, admit_until


def post_intent(args, reply_to):
    intent = {key: args.get(key) for key in
              ('project', 'sender', 'recipient', 'channel', 'sender_channel', 'body', 'key')}
    intent['reply_to'] = reply_to
    if args.get('one_way') is True:
        intent['one_way'] = True
    if args.get('reply_deadline_seconds') is not None:
        intent['reply_deadline_seconds'] = args['reply_deadline_seconds']
    return intent


def public_message(message):
    if ('dispatch_claim' not in message and 'dispatch_claim_deadline' not in message
            and 'reply_deadline_at' not in message and 'auto_delivery' not in message):
        return message
    result = {key:value for key,value in message.items()
              if key not in ('dispatch_claim', 'dispatch_claim_deadline', 'auto_delivery')}
    result.update(retention.request_status(message, time.time()))
    return result


def build_id(root=None):
    """Name the source a process runs: a digest of every module beside this one."""
    digest = hashlib.sha256()
    for path in sorted(Path(root or Path(__file__).resolve().parent).glob('*.py')):
        digest.update(path.name.encode() + b'\0' + path.read_bytes() + b'\0')
    return digest.hexdigest()[:12]


class BrokerConnectError(ValueError):
    """A socket connection failed before a broker request was sent."""

    def __init__(self, error):
        super().__init__('Broker unavailable; start bridge.py serve for this socket')
        self.errno = error.errno


class BrokerResponseError(ValueError):
    """The broker did not return a usable response to a request."""


class IdempotencyConflict(ValueError):
    """The same key was used for a different message intent."""


class State:
    def __init__(self, max_messages=2048, store=None, retention_ttl=False, retention_prepare=False,
                 *, checkpoint_executor=None, socket_path=DEFAULT_SOCKET):
        if max_messages < 1:
            raise ValueError('Message retention size must be positive')
        self.instance = str(uuid.uuid4())
        self.build = build_id()  # Read once: the source this process started from.
        self.max_messages = max_messages
        if retention_ttl and max_messages > 2048:
            raise ValueError('TTL active-message limit cannot exceed 2048')
        if retention_ttl and retention_prepare:
            raise ValueError('Retention prepare and TTL modes are mutually exclusive')
        self.retention_ttl = retention_ttl
        self.retention_prepare = retention_prepare
        self.compact_messages = {}
        self.endpoints, self.channels, self.messages, self.keys = {}, {}, {}, {}
        self.codex_stops = {}
        self.codex_mail_claims = {}
        self.codex_turn_errors = {}
        self.initial_self_archive_submissions = set()
        self.socket_path = socket_path
        self.sends_close_turns = Path(socket_path).expanduser() == DEFAULT_SOCKET
        self.events = deque(maxlen=1024)
        self.sequence = 0
        self.subscribers = []
        self.answers = {}
        self.waiters = {}
        self.inbox_snapshots = {}
        self.inbox_receipts = {}
        self.mutation_queue = deque()
        self.active_mutation = None
        self.claim_log = None
        self.mutations_closed = False
        self.checkpoint_executor = checkpoint_executor
        self.store = store
        if store is not None:
            self.endpoints, self.channels = store.load()
        self.correspondence = None
        self.pending_publications = None
        if store is not None:
            self.correspondence = message_store.MessageStore(store.directory, max_messages)
            saved = self.correspondence.load()
            self.messages = {m['id']: m for m in saved['messages']}
            self.compact_messages = {m['id']: m for m in saved['compact']}
            self.keys = {key: (intent, mid) for key, intent, mid in saved['keys']}
            self.inbox_receipts = {tuple(key): value for key, value in saved['receipts']}
            self.inbox_snapshots = saved['snapshots']
            before = deepcopy(self.messages)
            self.make_room(restoring=True)
            dropped = [message_store.loss_identity(m) for mid, m in before.items()
                       if mid not in self.messages and mid not in self.compact_messages]
            if dropped and not self.retention_ttl:
                self.correspondence.record_loss('message retention limit reduced; oldest unguarded terminal messages evicted', dropped)
            if len(self.messages) > self.max_messages:
                print(json.dumps(dict(correspondence_over_limit=self.correspondence.path.name,
                                      kept=len(self.messages), limit=self.max_messages)),
                      file=sys.stderr, flush=True)
            reply_parents = {m['reply_to'] for m in self.messages.values()}
            for mid, message in (self.messages | self.compact_messages).items():
                self.answers[mid] = asyncio.Event()
                if mid in reply_parents or ('close_request' in message and message['state'] == 'done'):
                    self.answers[mid].set()
                if message['state'] == 'dispatching':
                    if message.get('codex_queue_read') == 'retrieved':
                        self.status(message, 'received', CODEX_READ_BEFORE_SETTLEMENT)
                    else:
                        message.update(state='uncertain', note='Broker restarted during delivery; resolve explicitly')
            # Every broker epoch reconciles the checkpoint and metadata index,
            # including removal of receipts/snapshots bound to the retired epoch.
            # Periodic no-op sweeps still avoid cloning and checkpoint writes.
            self.correspondence.save(self)
        # Volatile endpoint history distinguishes unused inbox pins from removed
        # return routes. Restored endpoints are already initialized this epoch.
        self.inbox_initialized_routes = set(self.endpoints)

    def commit_routing(self, endpoints, channels):
        # Commit to disk before accepting the action in memory. Save failures
        # leave both maps and the previous complete file untouched.
        if self.store is not None:
            self.store.save(endpoints, channels)
        self.endpoints, self.channels = endpoints, channels

    def routing_change(self, collection, key, item):
        endpoints, channels = self.endpoints.copy(), self.channels.copy()
        (endpoints if collection == 'endpoints' else channels)[key] = item
        self.commit_routing(endpoints, channels)
        if collection == 'endpoints':
            self.inbox_initialized_routes.add(key)
        return item

    def routing_remove(self, collection, key):
        endpoints, channels = self.endpoints.copy(), self.channels.copy()
        item = (endpoints if collection == 'endpoints' else channels).pop(key)
        self.commit_routing(endpoints, channels)
        return item

    def make_room(self, parent=None, *, restoring=False):
        if self.retention_prepare:
            self.sweep_retention(parent=parent)
        if self.retention_ttl:
            self.sweep_retention(parent=parent)
            if not restoring and len(self.messages) >= self.max_messages:
                raise ValueError(TTL_CAPACITY_ERROR)
            return
        target = self.max_messages if restoring else self.max_messages - 1
        if len(self.messages) <= target:
            return
        # Plan evictions first. A refused send must also be atomic for an
        # in-memory broker whose retention limit has been lowered.
        remaining = self.messages.copy()
        evicted = []
        while len(remaining) > target:
            # On restore every retained reply already exists. Protect its parent
            # just as an incoming reply protects its parent during normal sends.
            parents = {m['reply_to'] for m in remaining.values()} if restoring else set()
            # Insertion order defines oldest. Keep a reply's parent, active waits,
            # and replies whose unfinished parent may still need their answer.
            for mid, message in remaining.items():
                ancestor = remaining.get(message['reply_to'])
                if (mid == parent or mid in parents or self.waiters.get(mid)
                        or message['state'] not in TERMINAL_STATES
                        or (message.get('provider_retry') is not None
                            and message['provider_retry']['status'] != 'recovered')
                        or (ancestor and (ancestor['state'] not in TERMINAL_STATES
                                          or self.waiters.get(ancestor['id'])))):
                    continue
                del remaining[mid]
                evicted.append(mid)
                break
            else:
                if restoring:
                    break  # Lowering a setting cannot discard protected mail.
                raise ValueError(LEGACY_CAPACITY_ERROR)
        for mid in evicted:
            del self.messages[mid]
            self.answers.pop(mid, None)
        self.keys = {key: value for key, value in self.keys.items()
                     if value[1] in remaining or value[1] in self.compact_messages}

    def retention_plan(self, current=None, parent=None):
        return retention.plan(self.messages, self.compact_messages, self.waiters,
                              time.time() if current is None else current, self.max_messages, parent)

    def retention_changes(self, planned):
        return bool(planned['adopt'] or self.retention_ttl and (planned['drop'] or planned['compact'] or planned['remove']))

    def sweep_retention(self, current=None, parent=None, planned=None):
        if not self.retention_ttl and not self.retention_prepare:
            return False
        current = time.time() if current is None else current
        planned = self.retention_plan(current, parent) if planned is None else planned
        if not self.retention_changes(planned):
            return False
        for mid, since in planned['adopt'].items():
            self.messages[mid]['retention_adopted_at'] = since
        removed = []
        if self.retention_ttl:
            sources = retention.provider_sources(self.messages, self.compact_messages)
            for mid in planned['remove']:
                message = self.messages.get(mid)
                # A reused plan must never remove work that since advanced or
                # acquired a waiter/provider dependency before the write.
                if message is not None and retention.age_removable(
                        message, self.waiters, sources, current, parent):
                    del self.messages[mid]
                    self.answers.pop(mid, None)
                    removed.append(mid)
            for mid in planned['drop']:
                del self.compact_messages[mid]
                self.answers.pop(mid, None)
            for mid in planned['compact']:
                self.compact_messages[mid] = retention.compact_message(self.messages.pop(mid), current, planned['anchors'][mid])
            retained = self.messages.keys() | self.compact_messages.keys()
            compacted = set(planned['compact'])
            self.keys = {key: ({'fingerprint': retention.fingerprint(intent)}
                               if mid in compacted else intent, mid)
                         for key, (intent, mid) in self.keys.items() if mid in retained}
        return bool(planned['adopt'] or self.retention_ttl and (removed or planned['drop'] or planned['compact']))

    def get(self, mid):
        if mid in self.messages:
            return self.messages[mid]
        if mid in self.compact_messages:
            return self.compact_messages[mid]
        raise ValueError(UNKNOWN_MESSAGE_ERROR)

    def delivery_blockers(self):
        blockers = {}
        for message in self.messages.values():
            if message['state'] in ('dispatching', 'uncertain'):
                destination = delivery_destination(message['route'])
                blockers.setdefault(destination, {'id':message['id'], 'state':message['state'],
                                                   'since':message.get('dispatch_started_at')})
        return blockers

    @staticmethod
    def delivery_wait(blocker):
        note = f"pending behind {blocker['id']}"
        if blocker['since'] is not None:
            note += f" since {blocker['since']}"
        return {'blocked_by':blocker, 'note':note}

    def pending_delivery(self, message, blockers):
        if message['state'] == 'pending':
            blocker = blockers.get(delivery_destination(message['route']))
            if blocker:
                return self.delivery_wait(blocker)
        return {}

    def route_is_closing(self, route):
        return route['transport'] == 'codex' and any(
            'closing' in item and same_codex_thread(route, item) for item in self.endpoints.values())

    def require_open_route(self, route):
        if self.route_is_closing(route):
            raise ValueError(CLOSING_ROUTE_ERROR)

    def route(self, project, name=None, channel=None):
        if channel:
            item = self.channels.get((project,channel))
            if not item or not item['active']:
                raise ValueError('Channel is missing or closed')
            item = item['route']
        else:
            item = self.endpoints.get((project,name))
            if not item:
                raise ValueError('Unregistered endpoint')
        self.require_open_route(item)
        return deepcopy(item)

    def request_codex_stop(self, args):
        project, name = identifier(args['project']), identifier(args['name'])
        channel = args.get('channel', False)
        if type(channel) is not bool:
            raise ValueError('Invalid Codex stop route selector')
        route = self.route(project, channel=name) if channel else self.route(project, name=name)
        if route['transport'] != 'codex':
            raise ValueError('Cooperative stop requires a Codex route')
        reason = args.get('reason')
        if reason is not None and (not isinstance(reason, str) or not reason.strip()
                                   or len(reason) > 256 or not reason.isprintable()):
            raise ValueError('Stop reason must be 1 to 256 printable characters')
        current = time.monotonic()
        self.codex_stops = {sid: item for sid, item in self.codex_stops.items() if item['until'] > current}
        if route['session'] in self.codex_stops:
            raise ValueError('A cooperative stop is already pending for this Codex thread')
        if len(self.codex_stops) >= CODEX_STOP_LIMIT:
            raise ValueError('Too many pending Codex stop requests')
        receipt = {'id': str(uuid.uuid4()), 'requested_at': now(), 'reason': reason}
        self.codex_stops[route['session']] = {**receipt, 'until': current + CODEX_STOP_TTL,
                                             'route': route, 'claimed': False}
        return {'id': receipt['id'], 'requested_at': receipt['requested_at'],
                'state': 'requested', 'expires_in': CODEX_STOP_TTL}

    def codex_stop_hook_action(self, args):
        session = args['session']
        current = time.monotonic()
        item = self.codex_stops.get(session)
        if item is None:
            return None
        if item['until'] <= current:
            del self.codex_stops[session]
            return None
        if args['op'] == 'codex-stop-finish':
            if item['claimed'] and args.get('id') == item['id']:
                del self.codex_stops[session]
                return True
            return False
        deadline = args.get('deadline')
        if type(deadline) not in (int, float) or not current < deadline <= current + 1 or item['claimed']:
            return None
        route = item['route']
        try:
            active = self.route(route['project'], route['name'], channel=route.get('channel'))
        except ValueError:
            active = None
        if active != route:
            del self.codex_stops[session]
            return None
        item['claimed'] = True
        return {key: item[key] for key in ('id', 'requested_at', 'reason')}

    def codex_route_matches(self, message, session):
        return (message is not None and delivery_destination(message['route']) == ('codex', session)
                and not self.route_dropped(message['route']))

    def codex_mail_ready(self, message, session):
        if (message is None or message.get('codex_queue_read') != 'ready' or message.get('body_expired')
                or message.get('codex_hook_offer_recorded')
                or 'close_request' in message or message['state'] not in ('dispatching', 'submitted')
                or not self.codex_route_matches(message, session)):
            return False
        try:
            self.require_open_route(message['route'])
        except ValueError:
            return False
        return True

    def codex_pretool_action(self, args):
        session, deadline = args.get('session'), args.get('deadline')
        current = time.monotonic()
        if (not codex_hook_mail.exact_uuid(session) or type(deadline) not in (int, float)
                or not current < deadline <= current + 1):
            return None
        preview = args['op'] == codex_hook_mail.CLAIM_OP
        if not preview:
            claim = self.codex_mail_claims.get(session)
            if (claim is None or claim['id'] != args.get('id') or claim['deadline'] != deadline
                    or claim['digest'] != args.get('digest')):
                return None
            # Claims are deliberately volatile. A failed checkpoint leaves the
            # mail available, and a later tool call can make a new selection.
            del self.codex_mail_claims[session]
        stop = self.codex_stop_hook_action({'op': 'codex-stop-claim', 'session': session,
                                             'deadline': deadline})
        if stop is not None:
            return {'kind': 'stop', **stop}
        if session in self.codex_stops:  # A concurrent invocation owns the pending stop.
            return None
        if preview:
            for key, item in tuple(self.codex_mail_claims.items()):
                if item['deadline'] <= current:
                    del self.codex_mail_claims[key]
            if session in self.codex_mail_claims or len(self.codex_mail_claims) >= codex_hook_mail.MAX_CLAIMS:
                return None
            messages = (m for m in self.messages.values() if self.codex_mail_ready(m, session))
            ids, reason = codex_hook_mail.bounded_reason(messages, self.socket_path)
            if not ids:
                return None
            claim_id = str(uuid.uuid4())
            self.codex_mail_claims[session] = {'id': claim_id, 'deadline': deadline, 'ids': ids,
                                               'digest': codex_hook_mail.reason_digest(reason)}
            return {'kind': 'mail', 'id': claim_id, 'reason': reason}
        messages = [self.messages.get(mid) for mid in claim['ids']]
        if not all(self.codex_mail_ready(message, session) for message in messages):
            return None  # The queue won, or the route changed after preview.
        for message in messages:
            # Persist the one-shot offer before emitting the denial. The queue
            # read stays armed even if the denial never reaches the model.
            message['codex_hook_offer_recorded'] = True
        return {'kind': 'mail', 'id': claim['id']}

    def codex_arm_queue(self, args):
        message = self.get(args['id'])
        route = message['route']
        if (route['transport'] != 'codex' or 'close_request' in message or message['state'] != 'dispatching'
                or not self.codex_route_matches(message, route['session'])):
            raise ValueError('Codex queue message is no longer eligible for submission')
        self.require_open_route(route)
        message.setdefault('codex_queue_read', 'ready')
        return True

    def codex_mark_read(self, message, note):
        message['codex_queue_read'] = 'retrieved'
        if message['state'] == 'submitted':
            self.status(message, 'received', note)
            return True
        return False

    def codex_read_queue(self, args):
        mid, session = args.get('id'), args.get('session')
        if not codex_hook_mail.exact_uuid(mid) or not codex_hook_mail.exact_uuid(session):
            raise ValueError(CODEX_READ_NO_MATCH)
        message = self.messages.get(mid) or self.compact_messages.get(mid)
        if message is None or not message.get('codex_queue_read'):
            return {'legacy': True}
        if not self.codex_route_matches(message, session):
            raise ValueError(CODEX_READ_NO_MATCH)
        if message.get('body_expired'):
            return {'legacy': True}  # Keep the expired-body diagnostic.
        if message['state'] in RECIPIENT_SETTLED_STATES:
            return {'already_handled': True}
        if message['state'] not in CODEX_QUEUE_READABLE_STATES:
            return {'legacy': True}  # Keep delivery-failure diagnostics.
        if message['codex_queue_read'] == 'retrieved':
            return {'already_retrieved': True}
        deadline = args.get('deadline')
        current = time.monotonic()
        if type(deadline) not in (int, float) or not current < deadline <= current + CODEX_RECEIVE_SECONDS:
            raise ValueError('Codex queued read expired before admission')
        self.require_open_route(message['route'])
        marked = self.codex_mark_read(message, CODEX_READ_FROM_QUEUE)
        return {'message': public_message(message), 'marked_received': marked}

    def matches(self, sub, event):
        if event['type'] == 'close_archive':
            return route_key(event['route']) == sub['route']
        m = event['message']
        destinations = [m['route']]
        if event['type'] == 'status':
            destinations.append(m['return_route'])
        return any(route_key(route) == sub['route'] for route in destinations)

    def publish(self, m, kind):
        m = public_message(m)
        if self.pending_publications is not None:
            self.pending_publications.append((deepcopy(m), kind))
            return
        self.emit({'type':kind,'message':deepcopy(m)})

    def close_archive_event(self, route, path, note, *, reason=None):
        event = {'type': 'close_archive', 'route': route_store.route_record(route),
                 'archive_path': path, 'note': note}
        if reason is not None:
            event['reason'] = reason
        self.emit(event)

    def emit(self, event):
        self.sequence += 1
        event.update(seq=self.sequence, instance=self.instance)
        self.events.append(event)
        for sub in self.subscribers:
            if sub['overflow']:
                continue
            if self.matches(sub,event):
                try:
                    sub['queue'].put_nowait(event)
                except asyncio.QueueFull:
                    # Disconnect visibly instead of silently dropping messages.
                    while not sub['queue'].empty():
                        sub['queue'].get_nowait()
                    sub['queue'].put_nowait({'error':'Subscriber fell behind; reconnect and inspect inbox'})
                    sub['overflow'] = True

    def status(self, m, state, note=None, event=None, reason=None):
        if state != 'pending' or m.get('state') != 'pending':
            m.pop('auto_delivery', None)
        m.update(state=state,note=note)
        entry = {'state':state,'note':note,'at':now()}
        m.pop('reason', None)
        if reason is not None:
            m['reason'] = entry['reason'] = reason
        if state in ('done', 'answered'):
            m.setdefault('completed_at', time.time())
        if state == 'received' or (state == 'submitted' and m['route']['transport'] in retention.PUSH_TRANSPORTS):
            m.setdefault('delivered_at', time.time())
        if state == 'pending':
            m.pop('delivered_at', None)
            m.pop('codex_turn_id', None)
            if m.get('codex_queue_read') == 'ready':
                m.pop('codex_queue_read')
        if m.get('body_expired'):
            # A late answer changes correlation metadata, never recreates content.
            m['events'] = []
            m['note'] = None
        if state == 'dispatching':
            m['dispatch_started_at'] = entry['at']
        else:
            m.pop('dispatch_claim', None)
            m.pop('dispatch_claim_deadline', None)
            if state != 'uncertain':
                m.pop('dispatch_started_at', None)
        if event:
            entry['event'] = event
        m['events'].append(entry)
        m['events'] = m['events'][-100:]
        self.publish(m,'status')
        if self.pending_publications is None and 'close_request' in m and state == 'done':
            self.answers[m['id']].set()
        return m

    @staticmethod
    def independent_reply_parent(parent):
        if parent is None:
            return False
        if parent['reply_to'] is not None:
            return True  # An MCP send operation always posts a root message.
        if 'mcp_operation_send' in parent:
            return not parent['mcp_operation_send']
        # Older checkpoints have no operation marker. Keep roots from legacy
        # facade return routes operation-only, even if the operation expired.
        origin = parent['return_route']
        return not (origin['transport'] == 'realtime' and origin.get('session') is None
                    and LEGACY_MCP_SENDER.fullmatch(origin['name']))

    def independent_inbox_message(self, message):
        if 'close_request' in message:
            return False
        parent_id = message['reply_to']
        return (parent_id is None or message.get('independent_reply') is True
                or self.independent_reply_parent(
                    self.messages.get(parent_id) or self.compact_messages.get(parent_id)))

    def post(self, args, reply_to=None, *, close_request=None, inbox_reply=False, closing_origin=None):
        body, key = args['body'], args['key']
        if not isinstance(body,str) or not body.strip() or len(body.encode()) > 32768:
            raise ValueError('Message must contain 1–32768 UTF-8 bytes')
        if not isinstance(key,str) or not key.strip() or len(key)>256:
            raise ValueError('Provide an idempotency key of at most 256 characters')
        if key.startswith(CLOSE_KEY_PREFIX) and close_request is None:
            raise ValueError('Idempotency key prefix is reserved for close handoffs')
        if key.startswith(INBOX_REPLY_KEY_PREFIX) and not inbox_reply:
            raise ValueError('Idempotency key prefix is reserved for MCP inbox replies')
        if key.startswith(codex_turn_errors.KEY_PREFIX):
            raise ValueError('Idempotency key prefix is reserved for Codex error notices')
        one_way = args.get('one_way', False)
        deadline = args.get('reply_deadline_seconds')
        if type(one_way) is not bool:
            raise ValueError('one_way must be boolean')
        if deadline is not None and (not retention.valid_time(deadline) or deadline > retention.LOOKUP_TTL):
            raise ValueError('Reply deadline must be positive and at most 604800 seconds')
        if one_way and (deadline is not None or reply_to):
            raise ValueError('One-way intent cannot include a reply deadline or be a reply')
        mcp_operation_send = args.get('mcp_operation_send', False)
        if type(mcp_operation_send) is not bool or (mcp_operation_send and reply_to):
            raise ValueError('Invalid MCP operation send')
        intent = post_intent(args, reply_to)
        if key in self.keys:
            original_intent, mid = self.keys[key]
            if not retention.matches(original_intent, intent):
                raise IdempotencyConflict('Idempotency key already used with different content')
            return self.get(mid)
        if reply_to:
            parent = self.get(reply_to)
            if 'close_request' in parent:
                raise ValueError('Codex close handoffs use native archive verification')
            destination, origin = deepcopy(parent['return_route']), deepcopy(parent['route'])
            self.require_open_route(destination)
            self.require_open_route(origin)
            self.require_open_route(destination)
            self.require_open_route(origin)
            conversation = parent['conversation']
        else:
            destination = self.route(args['project'],args.get('recipient'),args.get('channel'))
            origin = (route_store.route_record(closing_origin) if closing_origin is not None
                      else self.route(args['project'],args.get('sender'),args.get('sender_channel')))
            if route_key(destination)==route_key(origin):
                raise ValueError('Sender and recipient addresses must differ')
            conversation = str(uuid.uuid4())
        mid = args['message_id'] if 'message_id' in args else str(uuid.uuid4())
        if not valid_claim_token(mid) or mid in self.messages or mid in self.compact_messages:
            raise ValueError('Invalid or already used message ID')
        # Validate both addresses and the reply parent before removing history.
        self.make_room(reply_to)
        m = {'id':mid,'conversation':conversation,'project':destination['project'],
             'sender':origin['name'],'recipient':destination['name'],'route':destination,
             'return_route':origin,'channel':destination.get('channel'),
             'sender_channel':origin.get('channel'),'body':body,'reply_to':reply_to,
             'state':'pending','created':now(),'events':[],'note':None}
        if close_request is not None:
            m['close_request'] = close_request
        elif closing_origin is None and destination['transport'] in retention.PUSH_TRANSPORTS:
            m['auto_delivery'] = 'ready'
        if reply_to:
            if self.independent_reply_parent(parent):
                m['independent_reply'] = True
        else:
            m['mcp_operation_send'] = mcp_operation_send
        if one_way:
            m['one_way'] = True
        if deadline is not None:
            m['reply_deadline_at'] = time.time() + deadline
        self.messages[mid] = m
        self.keys[key] = (intent,mid)
        self.answers[mid] = asyncio.Event()
        self.publish(m,'message')
        if reply_to:
            parent['last_reply_at'] = time.time()
            self.status(parent,'answered',mid)
            if self.pending_publications is None:
                self.answers[reply_to].set()
        return m

    @staticmethod
    def inbox_metadata(message, slot):
        def address(route):
            return {key: route.get(key) for key in ('project', 'name', 'transport', 'channel', 'generation')}
        body = message['body']
        return {'id': message['id'], 'agent_session_id': slot,
                'created_at': message['created'], 'project': message['project'],
                'sender': address(message['return_route']), 'recipient': address(message['route']),
                'provenance': 'broker_route', 'reply_to': None, 'state': message['state'],
                'acknowledged': message.get('acknowledged_at') is not None,
                'acknowledged_at': message.get('acknowledged_at'),
                'body_chars': len(body), 'body_bytes': len(body.encode('utf-8')),
                'body_sha256': hashlib.sha256(body.encode('utf-8')).hexdigest()}

    def inbox_action(self, args):
        # Runs in the same event-loop turn as route/epoch checks and inbox mutations.
        if args.get('instance') is not None and args['instance'] != self.instance:
            raise ValueError('BROKER_RESTARTED')
        if args['op'] == 'inbox_reply' and args.get('instance') is None:
            raise ValueError('INVALID_ARGUMENT')
        owner, context, routes = args['owner'], args['context'], args['routes']
        if (not isinstance(owner, str) or len(owner) != 64 or not isinstance(context, str)
                or len(context) != 64 or not isinstance(routes, list) or len(routes) > 64):
            raise ValueError('INVALID_ARGUMENT')
        selected = {}
        uninitialized = []
        for entry in routes:
            expected = entry['route']
            key = (expected['project'], expected['name'])
            actual = self.endpoints.get(key)
            if (args['op'] == 'inbox_list' and entry['slot'] in args.get('uninitialized_pins', ())
                    and actual is None and key not in self.inbox_initialized_routes):
                uninitialized.append(entry['slot'])
                continue  # A configured pin need not have sent its first message.
            if actual is None or route_key(actual) != route_key(expected):
                raise ValueError('ROUTE_CHANGED')
            selected[route_key(expected)] = entry['slot']
        current = time.time()
        self.inbox_snapshots = {k: v for k, v in self.inbox_snapshots.items() if v['expires'] > current}
        self.inbox_receipts = {k: v for k, v in self.inbox_receipts.items() if v['expires'] > current}
        op = args['op']
        if op == 'inbox_list':
            limit, offset = args.get('limit', 20), args.get('offset', 0)
            if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
                raise ValueError('INVALID_ARGUMENT')
            snapshot_id = args.get('snapshot')
            if snapshot_id:
                snapshot = self.inbox_snapshots.get(snapshot_id)
                if snapshot is None:
                    raise ValueError('CURSOR_EXPIRED')
                if (snapshot['owner'], snapshot['context']) != (owner, context):
                    raise ValueError('NOT_FOUND')
            else:
                if offset:
                    raise ValueError('INVALID_ARGUMENT')
                items = []
                for message in self.messages.values():
                    slot = selected.get(route_key(message['route']))
                    if (slot is not None and message['state'] not in TERMINAL_STATES
                            and self.independent_inbox_message(message)):
                        items.append(self.inbox_metadata(message, slot))
                items.sort(key=lambda m: (m['created_at'], m['id']))
                size = len(json.dumps(items, ensure_ascii=False).encode())
                if size > INBOX_SNAPSHOT_BYTES:
                    raise ValueError('CAPACITY_EXCEEDED')
                if any(len(json.dumps(item, ensure_ascii=False).encode()) > INBOX_PAGE_BYTES // 2 for item in items):
                    raise ValueError('INBOX_ITEM_TOO_LARGE')
                snapshot_id = str(uuid.uuid4())
                snapshot = {'owner': owner, 'context': context, 'items': items,
                            'expires': current + INBOX_TTL, 'bytes': size}
            if offset > len(snapshot['items']):
                raise ValueError('INVALID_ARGUMENT')
            page = []
            for item in snapshot['items'][offset:offset + limit]:
                if len(json.dumps(page + [item], ensure_ascii=False).encode()) > INBOX_PAGE_BYTES:
                    break
                page.append(item)
            end = offset + len(page)
            if end < len(snapshot['items']) and snapshot_id not in self.inbox_snapshots:
                if (len(self.inbox_snapshots) >= INBOX_MAX_SNAPSHOTS
                        or sum(v['bytes'] for v in self.inbox_snapshots.values()) + snapshot['bytes'] > INBOX_TOTAL_BYTES):
                    raise ValueError('CAPACITY_EXCEEDED')
                self.inbox_snapshots[snapshot_id] = snapshot
            return {'messages': page, 'snapshot': snapshot_id, 'offset': end,
                    'has_more': end < len(snapshot['items']), 'expires': snapshot['expires'],
                    'uninitialized_agent_session_ids': uninitialized,
                    'broker_instance': self.instance}
        mid = args['id']
        receipt_key = (owner, context, mid)
        receipt = self.inbox_receipts.get(receipt_key)
        if op == 'inbox_ack' and receipt is not None:
            return dict(receipt['result'])
        message = self.messages.get(mid)
        if message is None:
            raise ValueError('MESSAGE_UNAVAILABLE')
        slot = selected.get(route_key(message['route']))
        if slot is None or not self.independent_inbox_message(message):
            raise ValueError('NOT_FOUND')
        if message.get('body_expired'):
            raise ValueError('MESSAGE_BODY_EXPIRED')
        if op == 'inbox_get':
            offset, count = args.get('offset', 0), args.get('max_chars', 8000)
            if type(offset) is not int or not 0 <= offset <= len(message['body']) or type(count) is not int or not 1 <= count <= 16000:
                raise ValueError('INVALID_ARGUMENT')
            result = self.inbox_metadata(message, slot)
            end = min(offset + count, len(message['body']))
            result.update(body=message['body'][offset:end], offset=offset, end=end,
                          has_more=end < len(message['body']), broker_instance=self.instance)
            # Check the actual envelope as well: oversized route metadata never
            # mutates a message or makes an unacknowledged payload unavailable.
            if len(wire({'result': result, 'instance': self.instance})) > INBOX_PAGE_BYTES:
                raise ValueError('INBOX_ITEM_TOO_LARGE')
            return result
        if op == 'inbox_reply':
            return self.reply_to_inbox(owner, message, args)
        if op != 'inbox_ack':
            raise ValueError('INVALID_ARGUMENT')
        if message['state'] in TERMINAL_STATES:
            raise ValueError('ACK_EXPIRED')
        if message['state'] in ('dispatching', 'uncertain'):
            raise ValueError('DELIVERY_UNKNOWN')
        if len(self.inbox_receipts) >= INBOX_MAX_RECEIPTS:
            raise ValueError('CAPACITY_EXCEEDED')
        result = {'id': mid, 'acknowledged': True, 'acknowledged_at': now(),
                  'broker_instance': self.instance, 'reconcile_until': current + INBOX_TTL}
        self.inbox_receipts[receipt_key] = {'result': result, 'expires': current + INBOX_TTL}
        message['acknowledged_at'] = result['acknowledged_at']
        self.status(message, 'done', 'Explicit MCP inbox acknowledgement')
        return dict(result)

    def reply_to_inbox(self, owner, parent, args):
        mid = parent['id']
        if ('provider_retry' in parent or any(record[1] == mid and key.startswith(PROVIDER_NOTICE_KEY_PREFIXES)
                                             for key, record in self.keys.items())):
            raise ValueError('NOT_FOUND')
        if parent['state'] in ('dispatching', 'uncertain'):
            raise ValueError('DELIVERY_UNKNOWN')
        destination = parent['return_route']
        transport = destination['transport']
        if transport not in ('realtime', 'codex', 'claude-peer', 'agy'):
            raise ValueError('UNSUPPORTED_TRANSPORT')
        if transport != 'realtime' and not destination.get('session'):
            raise ValueError('NOT_FOUND')
        body, key = args.get('body'), args.get('key')
        if (not isinstance(body, str) or not body.strip()
                or not isinstance(key, str) or not key.strip() or len(key) > 256):
            raise ValueError('INVALID_ARGUMENT')
        try:
            body_size = len(body.encode())
        except UnicodeEncodeError:
            raise ValueError('INVALID_ARGUMENT') from None
        if body_size > 32768:
            raise ValueError('INVALID_ARGUMENT')
        digest = hashlib.sha256(json.dumps([owner, key]).encode()).hexdigest()
        downstream_key = INBOX_REPLY_KEY_PREFIX + digest
        replayed = downstream_key in self.keys
        try:
            message = self.post({'body': body, 'key': downstream_key}, mid, inbox_reply=True)
        except IdempotencyConflict:
            raise ValueError('IDEMPOTENCY_CONFLICT') from None
        except ValueError as error:
            if str(error) in MESSAGE_CAPACITY_ERRORS:
                raise ValueError('CAPACITY_EXCEEDED') from None
            if str(error) == CLOSING_ROUTE_ERROR:
                raise ValueError('ROUTE_CHANGED') from None
            raise
        return {'message': public_message(message), 'replayed': replayed}

    def archive_correspondence(self, args, *, verified_close=False):
        expected = args['expected_route']
        key = (expected['project'], expected['name'])
        if self.endpoints.get(key) != expected:
            raise ValueError('Archive route is missing or changed')
        if not verified_close:
            self.require_open_route(expected)
        transport, sid, cwd = (expected.get(field) for field in ('transport', 'session', 'cwd'))
        if (transport not in ('codex', 'claude-peer', 'agy') or not isinstance(sid, str)
                or str(uuid.UUID(sid)) != sid or not cwd):
            raise ValueError('Archive cleanup requires a provider session UUID and workspace')

        records = self.messages | self.compact_messages
        selected, active, uncertain = set(), set(), set()
        for mid, message in records.items():
            if any(same_archive_endpoint(expected, message[field]) for field in ('route', 'return_route')):
                selected.add(mid)
            if message['state'] == 'dispatching' or self.waiters.get(message['reply_to']):
                active.add(mid)
            if self.waiters.get(mid):
                active.update((mid, message['reply_to']))
            control = message.get('provider_retry', {})
            if control.get('status') in ('reserved', 'accepted'):
                active.update((mid, control.get('source_message_id'), control.get('event_id')))
            elif control.get('status') == 'uncertain':
                uncertain.update((mid, control.get('source_message_id'), control.get('event_id')))
            if message['state'] == 'uncertain':
                uncertain.add(mid)
        protected = selected & (active | uncertain)
        if args.get('check_only') is True:
            if selected & active:
                raise ValueError(self.archive_blocked(records, selected & active))
            return dict(supported=True, matched=len(selected), retained=len(protected))
        if args.get('archived') is not True:
            raise ValueError('Archive cleanup requires confirmed provider archival')

        if verified_close:
            selected.discard(args.get('close_retro_id'))
            protected &= selected
        removed = selected - protected
        for mid in removed:
            self.messages.pop(mid, None)
            self.compact_messages.pop(mid, None)
            self.answers.pop(mid, None)
        self.keys = {key: value for key, value in self.keys.items() if value[1] not in removed}
        self.inbox_receipts = {key: value for key, value in self.inbox_receipts.items() if key[2] not in removed}
        # Invalidate the full snapshot so surviving pagination offsets stay stable.
        self.inbox_snapshots = {key: value for key, value in self.inbox_snapshots.items()
                                if not any(item['id'] in removed for item in value['items'])}
        result = dict(removed=len(removed), retained=len(protected), complete=not protected)
        if protected:
            result['active_retained'] = len(selected & active)
        return result

    @staticmethod
    def archive_blocked(records, blocking, current=None):
        # Name what blocks the close so the operator knows whether waiting helps.
        # The fixed prefix stays first; callers match on it.
        current = time.time() if current is None else current
        dispatching = sorted((records[mid] for mid in blocking if records[mid]['state'] == 'dispatching'),
                             key=lambda m: m['id'])
        parts = []
        if dispatching:
            shown = []
            for message in dispatching:
                age = dispatch_age(message, current)
                shown.append(f"id {message['id']}" + ('' if age is None else f', {max(0, int(age))} s'))
            noun = 'delivery' if len(dispatching) == 1 else 'deliveries'
            verb = 'it becomes' if len(dispatching) == 1 else 'each becomes'
            parts.append(f"{len(dispatching)} {noun} still dispatching ({'; '.join(shown)}); "
                         f'{verb} uncertain after {DISPATCH_LIMIT} s')
        others = sorted(blocking - {message['id'] for message in dispatching})
        if others:
            noun = 'wait or provider continuation' if len(others) == 1 else 'waits or provider continuations'
            parts.append(f"{len(others)} {noun} (IDs: {', '.join(others)})")
        return f"{ARCHIVE_BLOCKED_ERROR}: {', '.join(parts)}"

    def expired_dispatches(self, current):
        return [mid for mid, message in self.messages.items()
                if message['state'] == 'dispatching'
                and (age := dispatch_age(message, current)) is not None and age > DISPATCH_LIMIT]

    def expire_dispatches(self, current=None):
        # An unresolved dispatch never returns to `pending`. A timely body read
        # is independent of the queue settlement and can already prove receipt.
        current = time.time() if current is None else current
        expired = self.expired_dispatches(current)
        for mid in expired:
            message = self.messages[mid]
            if message.get('codex_queue_read') == 'retrieved':
                self.status(message, 'received', CODEX_READ_BEFORE_SETTLEMENT)
            else:
                self.status(message, 'uncertain', DISPATCH_EXPIRED_NOTE, 'push_failed')
        return {'expired': len(expired)}

    def purge_archive_events(self, removed):
        if not removed:
            return

        def mark(event):
            if event.get('message', {}).get('id') in removed:
                event['_archive_purged'] = True
        for event in self.events:
            mark(event)
        self.events = deque((event for event in self.events if not event.get('_archive_purged')), maxlen=1024)
        for sub in self.subscribers:
            for event in sub.get('backlog', ()):
                mark(event)
            task = sub.get('next_event')
            if task is not None and task.done() and not task.cancelled() and task.exception() is None:
                mark(task.result())
            queued = []
            while not sub['queue'].empty():
                event = sub['queue'].get_nowait()
                mark(event)
                if not event.get('_archive_purged'):
                    queued.append(event)
            for event in queued:
                sub['queue'].put_nowait(event)

    def action(self, args, *, verified_close=False):
        # Synchronous entry point for standalone State use. The serving broker
        # admits mutations through action_async or an explicitly serialized batch.
        result, staged = self.stage_action(args, verified_close=verified_close)
        if staged is not None:
            self.correspondence.save(staged)
            self.publish_action(staged, args['op'])
        return result

    async def action_async(self, args, *, admit=None):
        if args['op'] in READ_ONLY_OPS:
            return self.apply_action(args)
        if admit is None and self.correspondence is not None and args['op'] in GROUPED_MUTATIONS:
            return await self.enqueue_mutation(self.commit_action, (args,), grouped=True)
        # Key lookups join this FIFO so a miss includes earlier durable sends.
        return await self.serialized(self.commit_action, args, admit=admit)

    async def serialized(self, operation, *args, admit=None):
        return await self.enqueue_mutation(operation, args, admit=admit)

    async def enqueue_mutation(self, operation, args, *, admit=None, grouped=False):
        if self.mutations_closed:
            raise ValueError('Broker is stopping')
        future = asyncio.get_running_loop().create_future()
        self.mutation_queue.append(Mutation(future, operation, args, admit, grouped, time.monotonic()))
        if self.active_mutation is None:
            self.active_mutation = asyncio.create_task(self.run_mutations())
        # Cancelling a queued caller withdraws it. Once admitted, the runner
        # owns the operation and must finish it even if the caller disconnects.
        return await future

    async def run_mutations(self):
        try:
            while self.mutation_queue and not self.mutations_closed:
                first = self.mutation_queue.popleft()
                if first.future.cancelled():
                    continue
                group = [first]
                if first.grouped:
                    while (self.mutation_queue and self.mutation_queue[0].grouped
                           and len(group) < MAX_COMMIT_GROUP):
                        request = self.mutation_queue.popleft()
                        if not request.future.cancelled():
                            group.append(request)
                try:
                    if first.grouped:
                        outcomes = await self.commit_group(group)
                    else:
                        if first.admit is not None:
                            first.admit()
                        outcomes = [(await first.operation(*first.args), None)]
                except Exception as error:
                    outcomes = [(None, error)] * len(group)
                for request, (result, error) in zip(group, outcomes):
                    if not request.future.done():
                        if error is None:
                            request.future.set_result(result)
                        else:
                            request.future.set_exception(error)
                if self.mutation_queue:
                    await asyncio.sleep(0)  # Let completed RPCs send their responses.
        finally:
            self.active_mutation = None

    async def drain_mutations(self):
        self.mutations_closed = True
        while self.mutation_queue:
            future = self.mutation_queue.popleft().future
            if not future.done():
                future.set_exception(ValueError('Broker is stopping'))
        if self.active_mutation is not None:
            await asyncio.gather(asyncio.shield(self.active_mutation), return_exceptions=True)

    async def save_staged(self, staged):
        checkpoint = Checkpoint(*(getattr(staged, field) for field in CHECKPOINT_FIELDS))
        store = copy(self.correspondence)
        try:
            await asyncio.get_running_loop().run_in_executor(
                self.checkpoint_executor, store.save, checkpoint)
        finally:
            self.correspondence.update_save_status(store)

    async def commit_action(self, args, *, verified_close=False):
        result, staged = self.stage_action(args, verified_close=verified_close)
        if staged is not None:
            await self.save_staged(staged)
            self.publish_action(staged, args['op'])
        return result

    async def commit_group(self, group):
        base = self
        outcomes = []
        publications = []
        stage_starts = []
        changed = []
        for request in group:
            stage_starts.append(time.monotonic())
            args, = request.args
            try:
                result, staged = base.stage_action(args)
            except (ValueError, KeyError, TypeError, OSError) as error:
                outcomes.append((None, error))
                changed.append(False)
                continue
            outcomes.append((result, None))
            changed.append(staged is not None)
            if staged is not None:
                publications.extend(self.staged_events(staged))
                base = staged

        save_started = time.monotonic()
        if base is not self:
            try:
                await self.save_staged(base)
            except Exception as error:
                # Later outcomes may depend on staged changes that failed to
                # commit. Fail the group and never replay the write here.
                outcomes = [(None, error)] * len(group)
            else:
                self.install_checkpoint(base)
                self.publish_staged_events(publications)

        finished = time.monotonic()
        for request, started, did_change, (_, error) in zip(group, stage_starts, changed, outcomes):
            args, = request.args
            elapsed = finished - request.queued_at
            if args['op'] in TIMED_CLAIM_OPS and elapsed > message_store.SLOW_SECONDS:
                self.log_claim_timing(
                    args['op'], 'failed' if error else ('saved' if did_change else 'no_save'),
                    elapsed, dict(queue_wait=started - request.queued_at,
                                  stage_prepare=save_started - started,
                                  durable_save=finished - save_started if base is not self else 0.0))
        return outcomes

    def log_claim_timing(self, operation, outcome, elapsed, timings):
        # Stderr can block. Keep one outstanding diagnostic off the broker
        # loop and the dedicated checkpoint executor.
        if self.claim_log is not None and not self.claim_log.done():
            return
        try:
            write = partial(message_store.log_slow, 'claim_mutation_slow', timestamp=now(),
                            operation=operation, outcome=outcome, duration_seconds=elapsed,
                            stages_seconds=timings)
            self.claim_log = asyncio.get_running_loop().run_in_executor(None, write)
        except Exception:
            pass  # A failed diagnostic submission cannot change the result.

    def stage_action(self, args, *, verified_close=False):
        # Stage mutations in isolation. A failed durable write must not acknowledge
        # an ACK, publish an event, wake a waiter or leave a half-posted reply.
        mutations = ('send', 'send-with-retention', 'reply', 'ack', 'progress', 'resolve', 'claim', 'finish',
                     'claim-guarded', 'release-claim', 'note-pending',
                     'inbox_ack', 'inbox_reply', 'provider-failure', 'provider-retry', 'retention-sweep',
                     'archive-correspondence', 'close-dispatch', 'close-operator', 'close-operator-release', 'close-hold', 'close-retro-notify',
                     'dispatch-expire', 'codex-queue-arm', 'codex-queue-read', codex_hook_mail.OFFER_OP,
                     codex_turn_errors.EVENT)
        if args['op'] == 'codex-queue-read' and codex_hook_mail.exact_uuid(args.get('id')):
            message = self.messages.get(args['id'])
            if (message is None or message.get('codex_queue_read') != 'ready'
                    or message['state'] not in CODEX_QUEUE_READABLE_STATES):
                return self.codex_read_queue(args), None  # No mutation needed for an old or completed read.
        archive = args['op'] == 'archive-correspondence'
        if archive and args.get('check_only') is True:
            return self.archive_correspondence(args), None
        if args['op'] == 'dispatch-expire':
            args = dict(args, at=time.time())
            if not self.expired_dispatches(args['at']):
                return {'expired': 0}, None  # No deep copy or checkpoint write on an idle tick.
        planned = None
        planned_at = None
        if args['op'] == 'retention-sweep':
            if not self.retention_ttl and not self.retention_prepare:
                return {'changed': False}, None
            planned_at = time.time()
            planned = self.retention_plan(planned_at)
            if not self.retention_changes(planned):
                return {'changed': False}, None  # No deep copy or checkpoint write on an idle tick.
        if args['op'] in ('register', 'register-successor') and self.correspondence is not None:
            # The route is saved first, as before. Moving pending mail is a separate checkpoint
            # write; a retry of the same registration finds and moves whatever is left (#257).
            route, detail = self.registered(args)
            moving = self.readdress_candidates(route)
            if not moving:
                return self.register_result(route, [], detail), None
            staged = copy(self)
            for field in CHECKPOINT_FIELDS:
                setattr(staged, field, deepcopy(getattr(self, field)))
            staged.answers = self.answers.copy()
            staged.pending_publications = []
            return self.register_result(route, staged.readdress(route, moving), detail), staged
        if self.correspondence is None or args['op'] not in mutations:
            if planned is not None:
                return {'changed': self.sweep_retention(planned_at, planned=planned)}, None
            archive_before = (self.messages.keys() | self.compact_messages.keys()) if archive else set()
            result = self.apply_action(args, verified_close=verified_close)
            if archive:
                self.purge_archive_events(archive_before - (self.messages.keys() | self.compact_messages.keys()))
            return result, None
        staged = copy(self)
        if args['op'] in TIMED_CLAIM_OPS:
            # These three operations only write their target message. Share
            # untouched records and copy the target before editing or logging it.
            staged.messages = self.messages.copy()
            mid = args['id']
            if mid in staged.messages:
                staged.messages[mid] = deepcopy(staged.messages[mid])
        else:
            for field in CHECKPOINT_FIELDS:
                setattr(staged, field, deepcopy(getattr(self, field)))
            staged.answers = self.answers.copy()
        staged.pending_publications = []
        result = ({'changed': staged.sweep_retention(planned_at, planned=planned)}
                  if planned is not None else staged.apply_action(args, verified_close=verified_close))
        if args['op'] == 'retention-sweep' and not result['changed']:
            return result, None
        if args['op'] == codex_hook_mail.OFFER_OP and (result is None or result['kind'] != 'mail'):
            return result, None
        if args['op'] == codex_turn_errors.EVENT and result is None:
            return result, None
        if (args['op'] in ('inbox_reply', 'provider-failure', 'provider-retry', 'release-claim', 'note-pending')
                and not staged.pending_publications):
            return result, None  # A no-op needs no repeated checkpoint write.
        if archive and not result['removed']:
            return result, None
        return result, staged

    def install_checkpoint(self, staged):
        for field in (*CHECKPOINT_FIELDS, 'answers'):
            setattr(self, field, getattr(staged, field))

    @staticmethod
    def staged_events(staged):
        for message, kind in staged.pending_publications:
            answer = None
            if message['state'] == 'answered' or ('close_request' in message and message['state'] == 'done'):
                # A later stage can evict this message before the group commits.
                answer = staged.answers[message['id']]
            yield message, kind, answer

    def publish_staged_events(self, publications):
        for message, kind, answer in publications:
            self.publish(message, kind)
            if answer is not None:
                answer.set()

    def publish_action(self, staged, op):
        archive = op == 'archive-correspondence'
        archive_before = (self.messages.keys() | self.compact_messages.keys()) if archive else set()
        self.install_checkpoint(staged)
        if archive:
            self.purge_archive_events(archive_before - (self.messages.keys() | self.compact_messages.keys()))
        self.publish_staged_events(self.staged_events(staged))

    def provider_failure(self, origin, source_message_id, failure):
        key = (origin['project'], origin['name'])
        current = self.endpoints.get(key)
        self.require_open_route(origin)
        source = codex_failures.last_sender_message(self, origin)
        if (current != origin or origin['transport'] not in ('codex', 'agy')
                or (source['id'] if source else None) != source_message_id):
            raise ValueError('Provider observation route or task changed')
        destination = source['return_route'] if source else origin
        transport = origin['transport']
        if not isinstance(failure, dict):
            raise ValueError('Invalid normalized provider failure')
        if transport == 'codex':
            if (set(failure) != {'kind', 'failed_at', 'turn_id'}
                    or codex_failures.transient_kind(failure['kind']) is None
                    and failure['kind'] != 'httpConnectionFailed'):
                raise ValueError('Invalid normalized provider failure')
            if not isinstance(failure['turn_id'], str) or not 1 <= len(failure['turn_id']) <= 256:
                raise ValueError('Invalid provider failure turn')
            rollout_key = codex_turn_errors.error_key(origin['session'], failure['turn_id'])
            if rollout_key in self.keys:
                notice = self.get(self.keys[rollout_key][1])
                if (notice.get('body_expired') or route_store.route_record(notice['return_route']) != origin
                        or not codex_failures.matches_rollout_notice(json.loads(notice['body']), failure,
                                                                    source_message_id)):
                    raise codex_failures.RetryRefused('intervening_input_or_route_changed')
                return notice
            identity = [origin['project'], origin['name'], origin['session'], failure['turn_id'],
                        route_key(destination)]
            extra = {}
        else:
            if (set(failure) != {'kind', 'failed_at', 'turn_id', 'error_id'}
                    or not agy_live.valid_failure_kind(failure['kind'])):
                raise ValueError('Invalid normalized provider failure')
            if (not isinstance(failure['turn_id'], str) or not re.fullmatch(r'agy:\d+', failure['turn_id'])
                    or len(failure['turn_id']) > 256):
                raise ValueError('Invalid provider failure turn')
            error_id = failure['error_id']
            if not isinstance(error_id, str) or not 1 <= len(error_id) <= 128 or any(c.isspace() for c in error_id):
                raise ValueError('Invalid provider failure error ID')
            identity = [origin['project'], origin['name'], origin['session'], failure['turn_id'],
                        error_id, route_key(destination)]
            extra = dict(error_id=error_id)
        failed_at = failure['failed_at']
        if failed_at is not None:
            parsed = datetime.fromisoformat(failed_at)
            if parsed.tzinfo is None or len(failed_at) > 40:
                raise ValueError('Invalid provider failure time')
        dedup_key = provider_failures.DETECTED_EVENT + ':' + hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode()).hexdigest()
        if dedup_key in self.keys:
            return self.get(self.keys[dedup_key][1])
        observed_at = now()
        source_label = ('turn_duration' if transport == 'codex' else 'step_metadata') if failed_at else 'unavailable'
        body = json.dumps(dict(event=provider_failures.DETECTED_EVENT, provider=transport,
                               kind=failure['kind'], failed_at=failed_at,
                               failure_time_source=source_label,
                               observed_at=observed_at, turn_id=failure['turn_id'],
                               source_message_id=source_message_id, **extra), sort_keys=True)
        return self.provider_notice(origin, destination, body, dedup_key,
                                    provider_failures.DETECTED_EVENT, protect=source_message_id)

    def provider_notice(self, origin, destination, body, dedup_key, event, *, conversation=None, protect=None,
                        one_way=False):
        if dedup_key in self.keys:
            return self.get(self.keys[dedup_key][1])
        self.make_room(protect)
        mid = str(uuid.uuid4())
        notice = dict(id=mid, conversation=conversation or str(uuid.uuid4()), project=destination['project'],
                      sender=origin['name'], recipient=destination['name'], route=deepcopy(destination),
                      return_route=deepcopy(origin), channel=destination.get('channel'),
                      sender_channel=origin.get('channel'), body=body, reply_to=None,
                      state='pending', created=now(), events=[], note=None)
        self.messages[mid] = notice
        intent = dict(project=notice['project'], sender=notice['sender'], recipient=notice['recipient'],
                      channel=notice['channel'], sender_channel=notice['sender_channel'], body=body,
                      key=dedup_key, reply_to=None)
        if one_way:
            notice['one_way'] = intent['one_way'] = True
            notice['codex_error_notice'] = 'new'
        self.keys[dedup_key] = (intent, mid)
        self.answers[mid] = asyncio.Event()
        self.status(notice, 'pending', event=event)
        return notice

    def apply_action(self, args, *, verified_close=False):
        op = args['op']
        if op == codex_turn_errors.EVENT:
            return codex_turn_errors.reserve_notice(self, args['route'], args['observation'])
        if op == 'codex-stop':
            return self.request_codex_stop(args)
        if op in ('codex-stop-claim', 'codex-stop-finish'):
            return self.codex_stop_hook_action(args)
        if op in (codex_hook_mail.CLAIM_OP, codex_hook_mail.OFFER_OP):
            return self.codex_pretool_action(args)
        if op == 'codex-queue-arm':
            return self.codex_arm_queue(args)
        if op == 'codex-queue-read':
            return self.codex_read_queue(args)
        if op == 'archive-correspondence':
            return self.archive_correspondence(args, verified_close=verified_close)
        if op == 'close-prepare':
            return self.prepare_close(args)
        if op == 'close-retro-notify' and verified_close:
            route = self.closing_route(args)
            if not route.get('closing_self_archive'):
                raise ValueError('Retrospective notification requires a verified self-archive')
            return public_message(self.post(args, closing_origin=route))
        if op == 'close-operator-status':
            explicit = args.get('explicit', False)
            if type(explicit) is not bool:
                raise ValueError('explicit must be a boolean')
            operator = self.close_operator(prefer_native_for_direct=not explicit)
            # Without a target this only reads the enrollment (ping's health line, #196).
            if operator is not None and 'expected_route' in args:
                self.check_close_scope(self.open_close_target(args['expected_route']), operator)
            return {'operator': operator}
        if op == 'close-dispatch':
            return self.dispatch_close(args)
        if op == 'close-operator':
            return self.claim_close(args)
        if op == 'close-operator-release':
            return self.release_close(args)
        if op == 'close-hold':
            return self.hold_close(args)
        if op == 'retention-plan':
            return dict(self.retention_plan()['counts'], dry_run=True, live_waiters_visible=True,
                        active_waits=sum(self.waiters.values()), retention_ttl_enabled=self.retention_ttl,
                        retention_prepare_enabled=self.retention_prepare,
                        retention_mode='ttl' if self.retention_ttl else 'prepare' if self.retention_prepare else 'legacy')
        if op == 'retention-sweep':
            return {'changed': self.sweep_retention()}
        if op == 'dispatch-expire':
            return self.expire_dispatches(args.get('at'))
        if op == 'provider-failure':
            return public_message(self.provider_failure(args['expected_route'], args['source_message_id'], args['failure']))
        if op == 'provider-retry':
            return public_message(codex_failures.retry_action(self, args))
        if op in ('inbox_list', 'inbox_get', 'inbox_ack', 'inbox_reply'):
            return self.inbox_action(args)
        if op == 'ping':
            return self.ping_result()
        if op in ('register', 'register-successor'):
            route, detail = self.registered(args)
            return self.register_result(route, self.readdress(route, self.readdress_candidates(route)), detail)
        if op == 'routes':
            return [self.route_with_turn_error(x) if args.get('include_turn_errors') is True else x
                    for (p,_),x in self.endpoints.items() if p==args['project']]
        if op == 'reopen-routes':
            project = identifier(args['project'])
            sessions = {str(uuid.UUID(sid)) for sid in args['sessions']}
            # Without a transport, Codex and Claude reopen both read cross-project aliases.
            transport = args.get('transport')
            if transport is None:
                transports = ('codex', 'claude-peer')
            elif transport in ('codex', 'claude-peer', 'agy'):
                transports = (transport,)
            else:
                raise ValueError(f'Unsupported reopen transport {transport!r}')
            return [route for route in self.endpoints.values() if route['project'] == project
                    or (route['transport'] in transports and route['session'] in sessions)]
        if op in ('unregister', 'unregister-if-current', 'unregister-archived'):
            return self.unregister_route(args)
        if op == 'channel-bind':
            return self.bind_channel(args)
        if op == 'channels':
            return self.list_channels(args)
        if op == 'channel-close':
            return self.close_channel(args)
        if op in ('send','send-with-retention','reply'):
            result = public_message(self.post(args, args.get('id') if op=='reply' else None))
            route = result['route']
            if args.get('warn_unwatched') is True:
                stale = self.stale_deliveries(result)
                if stale:
                    result = {**result, 'stale_deliveries': stale}
            if (args.get('warn_unwatched') is True and route['transport'] == 'realtime'
                    and route.get('session') is None and self.route_subscribers(route) == 0):
                return {**result, 'warning': (f"no watcher attached to {route['project']}/{route['name']}; "
                                              'the recipient will not be woken until one subscribes')}
            return result
        if op == 'lookup-message-key':
            key = args['key']
            if not isinstance(key, str) or not key.strip() or len(key) > 256:
                raise ValueError('Provide an idempotency key of at most 256 characters')
            entry = self.keys.get(key)
            message = None
            if entry is not None:
                row = self.get(entry[1])
                message = {field: row[field] for field in ('id', 'route', 'body', 'state')}
            return {'instance': self.instance, 'message': message}
        if op == 'delivery-state':
            mid = args['id']
            post = args.get('post')
            if post is not None:
                entry = self.keys.get(post['key'])
                reply_to = post.get('id') if post['op'] == 'reply' else None
                if entry is None or not retention.matches(entry[0], post_intent(post, reply_to)):
                    return {'id': mid, 'state': 'unknown'}
                mid = entry[1]
            message = self.get(mid)
            return {'id': message['id'], 'state': message['state']}
        if op == 'show':
            message = public_message(self.get(args['id']))
            message = self.message_with_turn_error(message)
            if message['state'] == 'pending':
                return message | self.pending_delivery(message, self.delivery_blockers())
            return message
        if op == 'conversation':
            cid = self.get(args['id'])['conversation']
            return [public_message(m) for m in (self.messages | self.compact_messages).values() if m['conversation']==cid]
        if op == 'inbox':
            return self.inbox_rows(args)
        if op in ('ack','progress','resolve','claim','claim-guarded','release-claim','note-pending','finish'):
            return self.message_action(args)
        raise ValueError('Unknown operation')

    def route_with_turn_error(self, route):
        saved = self.codex_turn_errors.get((route['project'], route['name']))
        if saved is not None and saved[0] is route and saved[1] is not None:
            return {**route, 'last_turn_error': saved[1][0]}
        return route

    def message_with_turn_error(self, message):
        route = message['route']
        key = route['project'], route['name']
        saved = self.codex_turn_errors.get(key)
        if saved is not None and saved[0] is self.endpoints.get(key) and saved[1] is not None:
            served = codex_turn_errors.served_message(self, saved[0], saved[1])
            if served is not None and served['id'] == message['id']:
                return {**message, 'last_turn_error': saved[1][0]}
        return message

    def ping_result(self):
        return {'instance':self.instance,'build':self.build,
                'messages':len(self.messages),'subscribers':len(self.subscribers),
                'correspondence_lost': bool(self.correspondence and self.correspondence.loss),
                'correspondence_over_limit': len(self.messages) > self.max_messages,
                'retention_ttl_enabled': self.retention_ttl,
                'retention_prepare_enabled': self.retention_prepare, 'retention_protocol': 1,
                'compact_receipts': len(self.compact_messages),
                'checkpoint_last_save_seconds': self.correspondence.last_save_seconds if self.correspondence else None,
                'checkpoint_max_save_seconds': self.correspondence.max_save_seconds if self.correspondence else 0.0,
                'checkpoint_bytes': self.correspondence.checkpoint_bytes if self.correspondence else 0,
                'max_messages': self.max_messages, 'attention': self.attention(),
                'closing_routes': sum('closing' in route for route in self.endpoints.values())}

    def attention(self, current=None):
        # Counts and ages only: no IDs, bodies, routes or names (issue #153).
        current = time.time() if current is None else current
        pending, dispatching, uncertain = [], [], 0
        for message in self.messages.values():
            if message['state'] == 'pending':
                # A pull recipient (realtime) collects its mail itself, so `pending` is its resting
                # state there; counting it buries the pushes that did not go out.
                if message['route']['transport'] in retention.PUSH_TRANSPORTS:
                    pending.append(seconds_since(message.get('created'), current))
            elif message['state'] == 'dispatching':
                dispatching.append(dispatch_age(message, current))
            elif message['state'] == 'uncertain':
                uncertain += 1

        def oldest(ages):
            known = [age for age in ages if age is not None]
            return max(0, int(max(known))) if known else None
        return {'pending_over_hour': sum(1 for age in pending
                                         if age is not None and age > PENDING_ATTENTION_SECONDS),
                'oldest_pending_seconds': oldest(pending), 'dispatching': len(dispatching),
                'oldest_dispatching_seconds': oldest(dispatching), 'uncertain': uncertain}

    def stale_deliveries(self, sent):
        current = time.time()
        origin = route_key(sent['return_route'])
        rows = []
        for message in reversed(self.messages.values()):
            if (message['id'] == sent['id'] or route_key(message['return_route']) != origin
                    or message['route']['transport'] not in retention.PUSH_TRANSPORTS
                    or message['state'] not in ('pending', 'uncertain')):
                continue
            since = (message.get('dispatch_started_at') if message['state'] == 'uncertain' else None)
            age = seconds_since(since or message['created'], current)
            if age is not None and age >= PENDING_ATTENTION_SECONDS:
                rows.append({'id': message['id'], 'state': message['state']})
                if len(rows) == STALE_DELIVERY_LIMIT:
                    break
        return rows

    def auto_delivery_ready(self, message, current):
        age = seconds_since(message['created'], current)
        return (message['state'] == 'pending' and message.get('auto_delivery') == 'ready'
                and age is not None and AUTO_DELIVERY_GRACE <= age < PENDING_ATTENTION_SECONDS
                and not message.get('body_expired')
                and not message.get('codex_hook_offer_recorded')
                and not message.get('delivered_at')
                and self.auto_delivery_route_current(message['route'])
                and self.auto_delivery_route_current(message['return_route'])
                and retention.request_status(message, current).get('request_status') != 'expired')

    def auto_delivery_route_current(self, route):
        if route.get('channel') is not None:
            channel = self.channels.get((route['project'], route['channel']))
            current = channel['route'] if channel and channel.get('active') else None
        else:
            current = self.endpoints.get((route['project'], route['name']))
        return (current is not None and route_key(current) == route_key(route)
                and current.get('executable') == route.get('executable')
                and not self.route_is_closing(route))

    def reserved_delivery_destinations(self):
        return {delivery_destination(message['return_route']) for message in self.messages.values()
                if message.get('provider_retry', {}).get('status') == 'reserved'}

    def next_auto_delivery(self):
        current = time.time()
        blockers = self.delivery_blockers()
        reserved = self.reserved_delivery_destinations()
        args = {'auto_delivery_instance': self.instance}
        for message in self.messages.values():
            if message.get('auto_delivery') != 'ready':
                continue
            try:
                self.check_delivery_claim(message, args, current=current, blockers=blockers, reserved=reserved)
            except ValueError:
                continue
            return public_message(message)
        return None

    def close_turn_holder(self, message, current):
        """Another close request the same operator chat still has to finish, or None."""
        destination = delivery_destination(message['route'])
        for other in self.messages.values():
            if (other is not message and 'close_request' in other and other['state'] in ('submitted', 'in_progress')
                    and delivery_destination(other['route']) == destination):
                age = seconds_since(close_progress_at(other), current)
                if age is not None and age < CLOSE_TURN_STALL_SECONDS:
                    return other
        return None

    def close_turn_managed(self, message):
        """Whether the broker sends this close request in turn.

        Such a request goes through the Desktop queue, which only the default broker may use.
        An explicit --handoff has no reviewed scope and keeps its one direct delivery.
        """
        if not self.sends_close_turns or 'close_request' not in message:
            return False
        target = self.close_target(message['close_request'])
        return target is not None and 'closing_native_scope' in target

    def close_turn_eligible(self, message):
        """A dispatched request may have reached the operator, so only a new close command sends it again."""
        if message['state'] != 'pending' or not self.close_turn_managed(message):
            return False
        dispatched, holds = close_turn_history(message)
        return not dispatched and holds < CLOSE_TURN_HOLDS

    def next_close_handoff(self):
        """The next close request to send. One that cannot be sent now is noted and goes behind the others."""
        current = time.time()
        waiting = []
        for message in self.messages.values():
            if not self.close_turn_eligible(message):
                continue
            _, holds = close_turn_history(message)
            age = seconds_since(close_progress_at(message), current)
            if not holds or age is None or age >= CLOSE_TURN_HOLD_SECONDS:
                waiting.append((holds, message['created'], message))
        if not waiting:
            return None
        message = min(waiting, key=lambda row: row[:2])[2]
        blockers, reserved = self.delivery_blockers(), self.reserved_delivery_destinations()
        if (self.close_turn_holder(message, current) is not None
                or delivery_destination(message['route']) in blockers.keys() | reserved):
            return None
        args = {'close_id': message['close_request']['close_id']}
        try:
            self.check_delivery_claim(message, args, current=current, blockers=blockers, reserved=reserved)
        except ValueError as error:
            return {'held': message['id'], 'reason': str(error)}
        return public_message(message)

    def hold_close(self, args):
        message = self.get(args['id'])
        if message['state'] != 'pending' or 'close_request' not in message:
            return {'held': False}
        self.status(message, 'pending', (CLOSE_HELD_NOTE + args['reason'])[:400])
        return {'held': True}

    def register_route(self, args):
        project, name = identifier(args['project']), identifier(args['name'])
        transport = args.get('transport','realtime')
        if transport not in ('realtime','codex','claude','claude-peer','agy'):
            raise ValueError('Unknown transport')
        cwd = str(Path(args['cwd']).expanduser().resolve(strict=True))
        if not Path(cwd).is_dir():
            raise ValueError('Working directory must be a directory')
        sid = args.get('session')
        if transport != 'realtime' or sid:
            sid = str(uuid.UUID(sid or ''))
        executable = args.get('executable')
        if executable is not None and not isinstance(executable, str):
            raise ValueError('Executable must be a string')
        item = dict(project=project,name=name,transport=transport,cwd=cwd,
                    session=sid,executable=executable)
        self.require_open_route(item)
        current = self.endpoints.get((project, name))
        if current is not None:
            self.require_open_route(current)
            # One event-loop turn: this authoritative check precedes every
            # routing write, regardless of any caller's read-only preflight.
            if (args.get('require_unused') is True
                    or any(current.get(field) != item[field] for field in ('transport', 'cwd', 'session'))
                    or executable is not None and current.get('executable') != executable):
                raise ValueError(REGISTER_CONFLICT_ERROR)
            # An omitted executable never clears an execution-bearing value.
            return current
        return self.routing_change('endpoints', (project,name), item)

    def registered(self, args):
        """The route after `register` or `register-successor`, and result fields only a move has."""
        if args['op'] == 'register':
            return self.register_route(args), {}
        return self.move_to_successor(args)

    def move_to_successor(self, args):
        """Point a claude-peer route and the active channels it owns at the session that replaced its own (#385).

        The caller proves the succession from Claude Desktop metadata; the broker compares the
        route that proof was made for. A distinct wire operation keeps an older broker from reading
        this as a plain registration. Only the session changes; message routes stay pinned.
        """
        project, name = identifier(args['project']), identifier(args['name'])
        key = project, name
        session = str(uuid.UUID(args['session']))
        current = self.endpoints.get(key)
        if current is None or current != args['expected_route']:
            raise ValueError('Endpoint changed during register; its current route was kept')
        self.require_open_route(current)
        if current['transport'] != 'claude-peer' or current['session'] == session:
            raise ValueError('Only a claude-peer route can move to a different successor session')
        endpoints, channels = self.endpoints.copy(), self.channels.copy()
        route = endpoints[key] = {**current, 'session': session}
        moved = []
        for channel_key, item in self.channels.items():
            if channel_key[0] == project and item['active'] and item['owner'] == name:
                # Like any new binding, the pinned route gets its own generation.
                generation = item['generation'] + 1
                channels[channel_key] = {**item, 'generation': generation,
                                         'route': {**item['route'], 'session': session, 'generation': generation}}
                moved.append({'name': item['name'], 'generation': generation})
        self.commit_routing(endpoints, channels)
        return route, {'previous_session': current['session'], 'moved_channels': moved}

    @staticmethod
    def register_result(route, moved, detail):
        if route['transport'] != 'claude-peer':
            return route
        return {**route, 'readdressed': len(moved), 'readdressed_ids': moved, **detail}

    def readdress_candidates(self, route):
        """Pending mail for this project/name that went to an earlier, unreachable Claude session (#257).

        A message moves only when it is pending, has no channel, names the same project and name
        with a different session in the same directory, and carries a wake record showing that
        session could not be reached. The wake record guards against a name reused by someone else.
        """
        if route['transport'] != 'claude-peer':
            return []
        try:
            cwd = Path(route['cwd']).resolve()
        except (OSError, RuntimeError, ValueError):
            return []
        moving = []
        for message in self.messages.values():
            old = message['route']
            if (message['state'] != 'pending' or message.get('channel') is not None
                    or old.get('channel') is not None or old['transport'] != 'claude-peer'
                    or (old['project'], old['name']) != (route['project'], route['name'])
                    or old['session'] == route['session']
                    or not any(unreachable_wake(wake) for wake in message.get('wakes') or ())):
                continue
            try:
                if Path(old['cwd']).resolve() != cwd:
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            moving.append(message['id'])
        return moving

    def readdress(self, route, ids):
        """Point each listed pending message at `route`. Nothing is pushed; `deliver ID` sends it."""
        for mid in ids:
            message = self.messages[mid]
            message.pop('auto_delivery', None)
            previous = message['route']['session']
            message['route'] = deepcopy(route)
            # The kept wakes describe the previous session. Clearing them keeps the guard per
            # session: a later registration cannot move this message again on old evidence.
            message.pop('wakes', None)
            self.status(message, 'pending',
                        f"readdressed from Claude session {previous} to {route['session']} on register")
        return list(ids)

    def unregister_route(self, args):
        op = args['op']
        key = (args['project'], args['name'])
        current = self.endpoints.get(key)
        # A distinct wire operation prevents an older broker from ignoring
        # the comparison and removing a replacement endpoint by name.
        if op == 'unregister-archived' and (args.get('archived') is not True
                or current != args.get('expected_route')):
            raise ValueError('Confirmed archive endpoint is missing or changed')
        if current is None:
            raise ValueError(f'No participant {args["name"]!r} is registered in project {args["project"]!r}')
        self.require_open_route(current)
        if op == 'unregister-if-current' and current != args['expected_route']:
            raise ValueError('Endpoint changed during close; its current route was kept')
        owned = sorted(name for (project,name),item in self.channels.items()
                       if project==args['project'] and item.get('active') and item['owner']==args['name'])
        if owned:
            raise ValueError(f'{args["name"]!r} owns active channel(s) {", ".join(owned)}; close or hand them off first')
        return self.routing_remove('endpoints', key)

    def bind_channel(self, args):
        project, name = args['project'], identifier(args['name'])
        existing = self.channels.get((project,name))
        generation = existing['generation'] if existing else 0
        if args.get('expect_generation',0) != generation:
            raise ValueError(f'Channel generation changed; current generation is {generation}')
        if not args['description'].strip():
            raise ValueError('Channel description is required')
        route = self.route(project,args['owner'])
        route.update(channel=name,generation=generation+1)
        item = dict(project=project,name=name,owner=args['owner'],description=args['description'],
                    route=route,generation=generation+1,active=True)
        return self.routing_change('channels', (project,name), item)

    def route_subscribers(self, route):
        target = route_key(route)
        return sum(sub['route'] == target for sub in self.subscribers)

    def list_channels(self, args):
        result = []
        for (project,_),item in self.channels.items():
            if project==args['project']:
                result.append({**item,'subscribers':self.route_subscribers(item['route'])})
        return result

    def close_channel(self, args):
        item = self.channels.get((args['project'],args['name']))
        if not item or item['generation']!=args['expect_generation']:
            raise ValueError('Channel missing or generation changed')
        item = dict(item, active=False, generation=item['generation']+1)
        return self.routing_change('channels', (args['project'],args['name']), item)

    def inbox_rows(self, args):
        if not args.get('name') and not args.get('channel'):
            raise ValueError('Select a recipient or channel')
        blockers = self.delivery_blockers()
        return [{k:m[k] for k in ('id','sender','recipient','state','channel','sender_channel','reply_to','created')}
                | {'session':m['route']['session'],'generation':m['route'].get('generation'),
                   'route_dropped':self.route_dropped(m['route'])}
                | self.pending_delivery(m, blockers)
                for m in self.messages.values() if m['project']==args['project']
                and (not args.get('name') or m['recipient']==args['name'])
                and (not args.get('channel') or m['channel']==args['channel'])
                and (not args.get('session') or m['route']['session']==args['session'])
                and (args.get('all') or m['state'] not in ('done','answered'))]

    def route_dropped(self, route):
        """True when the message's route is no longer the registered one (#257). Broker state only.

        A route dropped on restore, unregistered, or registered again under another session or
        transport no longer reaches anyone. Channel routes compare with their channel binding.
        """
        if route.get('channel') is not None:
            item = self.channels.get((route['project'], route['channel']))
            current = item['route'] if item and item.get('active') else None
        else:
            current = self.endpoints.get((route['project'], route['name']))
        fields = ('transport', 'session', 'name', 'generation') if route.get('channel') is not None else ('transport', 'session')
        return current is None or any(current.get(field) != route.get(field) for field in fields)

    def message_action(self, args):
        op = args['op']
        m = self.get(args['id'])
        if m.get('body_expired'):
            raise ValueError('Message body expired; only lookup and correlated replies remain available')
        if op == 'note-pending':
            return self.note_pending(m, args)
        if op == 'release-claim':
            return self.release_claim(m, args)
        if op in ('claim', 'claim-guarded'):
            return self.claim_message(m, args)
        if op=='finish':
            return self.finish_delivery(m, args)
        if m['state'] in ('done','answered'):
            raise ValueError('Message is already complete')
        if 'close_request' in m and (op != 'resolve' or args.get('state') != 'done'
                or self.close_target(m['close_request']) is not None):
            raise ValueError('Codex close handoffs use native archive verification')
        if op in ('ack','progress') and m['state'] in ('dispatching','uncertain'):
            raise ValueError('Resolve delivery outcome first')
        state = {'ack':'received','progress':'in_progress'}.get(op,args.get('state'))
        if op=='resolve' and (state not in ('pending','submitted','done') or not args.get('note','').strip()):
            raise ValueError('Recovery requires a supported state and explanation')
        if op == 'resolve' and state == 'pending' and m.get('codex_queue_accepted'):
            raise ValueError('Codex Desktop already accepted this notification; it cannot be redelivered')
        if op == 'resolve' and state == 'pending' and m.get('codex_queue_read') == 'retrieved':
            raise ValueError('Codex already retrieved the message; it cannot be redelivered')
        if state not in TERMINAL_STATES:
            self.require_open_route(m['route'])
            self.require_open_route(m['return_route'])
            if m.get('reason') == message_store.ARCHIVED_REASON:
                raise ValueError('Archived delivery is terminal')
        if op == 'resolve' and state == 'submitted' and m.get('codex_queue_read') == 'retrieved':
            return self.status(m, 'received', args.get('note'))
        return self.status(m,state,args.get('note'))

    def note_pending(self, m, args):
        # Annotate a message only while it is still pending: never rewrite a claim
        # another caller took meanwhile, and never change its state.
        note = args.get('note')
        if not isinstance(note, str) or not note.strip():
            raise ValueError('A pending note requires an explanation')
        if m['state'] != 'pending':
            return {'noted':False}
        self.status(m, 'pending', note)
        return {'noted':True}

    def release_claim(self, m, args):
        token, admit_until = guarded_claim_fields(args)
        if time.monotonic() < admit_until:
            raise ValueError('Delivery claim admission is still open')
        if (m['state'] != 'dispatching' or m.get('dispatch_claim') != token
                or m.get('dispatch_claim_deadline') != admit_until):
            return {'released':False}
        rearm = m.get('auto_delivery') == 'claiming'
        self.status(m, 'pending', CLAIM_RELEASE_NOTE, 'push_failed')
        if rearm:
            m['auto_delivery'] = 'ready'
        return {'released':True}

    def check_delivery_claim(self, m, args, *, current, blockers, reserved):
        auto_instance = args.get('auto_delivery_instance')
        if auto_instance is not None and (auto_instance != self.instance
                                          or not self.auto_delivery_ready(m, current)):
            raise ValueError('Automatic delivery is no longer eligible')
        if retention.request_status(m, current).get('request_status') == 'expired':
            raise ValueError('Request reply deadline expired; delivery is not retried')
        if m['state']!='pending':
            raise ValueError('Only pending messages may be delivered')
        if m.get('codex_error_notice') == 'attempted':
            raise ValueError('Codex error notice already had its one delivery attempt')
        if m.get('codex_error_notice') and (self.route_dropped(m['route']) or self.route_dropped(m['return_route'])):
            raise ValueError('Codex error notice route changed')
        self.require_open_route(m['route'])
        self.require_open_route(m['return_route'])
        if 'close_request' in m:
            if args.get('close_id') != m['close_request']['close_id']:
                raise ValueError('A close handoff cannot be delivered manually')
            ahead = self.close_turn_holder(m, current) if self.close_turn_managed(m) else None
            if ahead is not None:
                raise ValueError(f"{CLOSE_TURN_WAIT} behind {ahead['id']}")
            self.check_close_operator(m)
        destination = delivery_destination(m['route'])
        if destination in reserved:
            raise ValueError('Recipient has a reserved provider continuation')
        blocker = blockers.get(destination)
        if blocker:
            note = self.delivery_wait(blocker)['note']
            raise ValueError(f"Recipient has an active or uncertain delivery. Message {m['id']} {note}")

    def claim_message(self, m, args):
        self.check_delivery_claim(m, args, current=time.time(), blockers=self.delivery_blockers(),
                                  reserved=self.reserved_delivery_destinations())
        op = args['op']
        auto_instance = args.get('auto_delivery_instance')
        if op == 'claim-guarded':
            token, admit_until = guarded_claim_fields(args)
            if time.monotonic() >= admit_until:
                raise ValueError('Delivery claim admission expired')
            if m.get('codex_error_notice') == 'new':
                m['codex_error_notice'] = 'attempted'
            rearm_on_release = auto_instance is None and m.get('auto_delivery') == 'ready'
            self.status(m, 'dispatching')
            if rearm_on_release:
                m['auto_delivery'] = 'claiming'
            m.update(dispatch_claim=token, dispatch_claim_deadline=admit_until)
            return {'dispatch_claim':token}
        if m.get('codex_error_notice') == 'new':
            m['codex_error_notice'] = 'attempted'
        self.status(m,'dispatching')
        if args.get('guarded') is True:
            m['dispatch_claim'] = str(uuid.uuid4())
            return {'dispatch_claim':m['dispatch_claim']}
        return m

    def finish_delivery(self, m, args):
        if args.get('codex_queue_accepted') is True:
            return self.finish_codex_queue(m, args)
        if m['state'] not in ('dispatching', 'pending', 'uncertain'):
            return m
        if args.get('expect_dispatch_claim') != m.get('dispatch_claim'):
            raise ValueError('Delivery claim changed. Inspect the current state.')
        if m['state']!='dispatching':
            return m
        if args['state'] not in ('submitted','failed','uncertain','pending'):
            raise ValueError('Invalid delivery result')
        event = args.get('event')
        if event not in (None,'pushed','push_failed'):
            raise ValueError('Invalid delivery event')
        if args['state']=='pending' and (event!='push_failed' or not args.get('note','').strip()):
            # A failed push stays deliverable, but never silently.
            raise ValueError('Returning to pending requires a push_failed event and reason')
        reason = args.get('reason')
        if reason is not None and (reason != message_store.ARCHIVED_REASON
                or args['state'] != 'failed' or m['route']['transport'] != 'codex'):
            raise ValueError('Invalid delivery reason')
        if m.get('codex_queue_read') == 'retrieved':
            return self.status(m, 'received', CODEX_READ_BEFORE_SETTLEMENT)
        turn_id = args.get('codex_turn_id')
        if turn_id is not None:
            if (m['route']['transport'] != 'codex' or args['state'] != 'submitted' or event != 'pushed'
                    or not codex_turn_errors.valid_turn_id(turn_id)):
                raise ValueError('Invalid accepted Codex turn ID')
            m['codex_turn_id'] = turn_id
        # Keep the normalized wake outcome on the message before it is published (#121).
        peer_wake.record_wake(m, args.get('wake'))
        return self.status(m,args['state'],args.get('note'),event,reason)

    def finish_codex_queue(self, m, args):
        if m['route']['transport'] != 'codex' or args.get('state') != 'submitted':
            raise ValueError('Queue acceptance requires a submitted Codex notification')
        if m.get('codex_queue_accepted'):
            return m
        if m['state'] == 'dispatching':
            if m.get('dispatch_claim') is not None:
                raise ValueError('Delivery claim changed. Inspect the current state.')
            m['codex_queue_accepted'] = True
            self.status(m, 'submitted', args.get('note'), 'pushed')
            if m.get('codex_queue_read') == 'retrieved':
                self.status(m, 'received')
        elif m['state'] in ('received', 'in_progress', 'answered', 'done'):
            # A close operator can claim and finish before the queue CLI returns.
            m['codex_queue_accepted'] = True
        else:
            return m
        # The one-shot permission is returned only after the checkpoint commits.
        return {**m, 'queue_wake_reserved': self.correspondence is not None}

    def open_close_target(self, expected):
        key = (identifier(expected['project']), identifier(expected['name']))
        current = self.endpoints.get(key)
        if not current or route_store.route_record(current) != expected:
            raise ValueError('Endpoint is missing or changed')
        if current['transport'] != 'codex':
            raise ValueError('Close handoff requires a Codex endpoint')
        return current

    def check_close_scope(self, current, operator):
        self.require_open_route(current)
        key = (current['project'], current['name'])
        if operator is not None and same_codex_thread(current, operator['route']):
            raise ValueError('The Codex close operator cannot archive itself')
        if any(other_key != key and same_codex_thread(current, item)
               for other_key, item in self.endpoints.items()):
            raise ValueError('This Codex thread has another registered route; detach that alias before closing')
        if any(channel['active'] and ((channel['project'], channel['owner']) == key
                                     or same_codex_thread(current, channel['route']))
               for channel in self.channels.values()):
            raise ValueError('Close or hand off active channels before closing this Codex thread')
        self.archive_correspondence({'expected_route': current, 'check_only': True})
        blocking = []
        for message in self.messages.values():
            state = message['state']
            if state in TERMINAL_STATES:
                continue
            is_reply = message['reply_to'] is not None
            if state == 'received' and (message.get('one_way') or is_reply):
                continue
            recipient, sender = message['route'], message['return_route']
            if message.get('codex_error_notice') and same_archive_endpoint(current, sender):
                continue  # Informational notice about this route; active deliveries were checked above.
            # These transports submit the reply body to the live session itself.
            if (state == 'submitted' and is_reply and recipient['transport'] in ('claude-peer', 'agy')
                    and same_archive_endpoint(current, sender)):
                continue
            endpoints = (recipient, sender)
            if state == 'uncertain' and any(same_archive_endpoint(current, item) for item in endpoints):
                continue  # Archive cleanup retains it and its idempotency key.
            if any(same_codex_thread(current, item) for item in endpoints):
                blocking.append(message['id'])
        if blocking:
            raise ValueError('This Codex thread has unfinished correspondence; reconcile it before closing '
                             f"(IDs: {', '.join(sorted(blocking))})")

    def prepare_close(self, args, *, self_archive=False):
        current = self.open_close_target(args['expected_route'])
        key = (identifier(args['project']), identifier(args['name']))
        if key != (current['project'], current['name']):
            raise ValueError('Endpoint is missing or changed')
        native_scope = args.get('native_scope')
        if 'closing' in current:
            if self_archive or current.get('closing_self_archive'):
                raise ValueError('Codex self-archive is already reserved; inspect the route and use --finish')
            if args.get('check_only') is True or (native_scope is not None
                                                 and current.get('closing_native_scope') != native_scope):
                raise ValueError('Codex route is closing; inspect the existing archive handoff')
            message = self.close_message(current['closing'])
            prepared = {'route': current, 'message': message}
            if message is None or message['state'] == 'pending':
                # A released or undelivered handoff is delivered again to the same operator (#377).
                # One missing from the store is created again under the same close ID (#403).
                prepared['operator'] = self.close_operator(
                    prefer_native_for_direct='closing_native_scope' in current)
            return prepared
        native_root_only = native_scope is not None
        if 'cascade' in args and not native_root_only:
            raise ValueError('A Codex archive cascade requires a reviewed subtree')
        operator = None if self_archive else self.close_operator(prefer_native_for_direct=native_root_only)
        if self_archive and not native_root_only:
            raise ValueError('Codex self-archive requires a reviewed subtree')
        if native_root_only and not self_archive and (operator is None or operator != args.get('expected_operator')):
            raise ValueError('Enrolled Codex close operator changed before native archive preparation')
        self.check_close_scope(current, operator)
        cascade = None
        if native_root_only:
            if 'cascade' in args:
                if self_archive and self.close_operator(prefer_native_for_direct=True) is not None:
                    raise ValueError('The enrolled Codex close operator is preferred for this route')
                cascade = self.check_cascade_review(current, native_scope, args['cascade'])
                if not self_archive and not cascade['closing_cascade_deferred']:
                    raise ValueError('A Codex operator cascade requires deferred descendants')
            else:
                self.check_native_close(current, native_scope)
        if args.get('check_only') is True:
            return {'ready': True}
        route = dict(current, closing=str(uuid.uuid4()))
        if native_root_only:
            route['closing_native_scope'] = native_scope
        if cascade is not None:
            route.update(cascade)
        if self_archive:
            route['closing_self_archive'] = True
            if 'retro' in args:
                stage_close_retro(self, route, args['retro'])
        route = self.routing_change('endpoints', key, route)
        return {'route': route, 'operator': operator}

    def close_operator(self, *, prefer_native_for_direct=False):
        if self.store is None:
            return None
        path = self.store.directory / CLOSE_OPERATOR_FILE
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError:
            raise ValueError('Codex close operator configuration is unavailable') from None
        try:
            with os.fdopen(fd, 'rb') as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ValueError('operator configuration is not owner-private')
                settings = json.loads(source.read(4097)) if info.st_size <= 4096 else None
            required = {'project', 'name', 'session', 'sender'}
            if (not isinstance(settings, dict) or not required <= settings.keys()
                    or settings.keys() - required - {'prefer_native_for_direct'}
                    or type(settings.get('prefer_native_for_direct', False)) is not bool):
                raise ValueError('invalid operator configuration fields')
            if prefer_native_for_direct and not settings.get('prefer_native_for_direct', False):
                return None
            project = identifier(settings['project'])
            route = self.route(project, identifier(settings['name']))
            sender = self.route(project, identifier(settings['sender']))
            if (route['transport'] != 'codex' or route['session'] != str(uuid.UUID(settings['session']))
                    or sender['transport'] != 'realtime'):
                raise ValueError('operator or sender route differs')
            return {'route': route, 'sender': sender}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise ValueError('Codex close operator configuration or enrolled route is invalid') from None

    def close_message(self, close_id):
        entry = self.keys.get(CLOSE_KEY_PREFIX + close_id)
        if entry is None:
            return None
        message = self.get(entry[1])
        if message.get('close_request', {}).get('close_id') != close_id:
            raise ValueError('Codex close key conflicts with existing correspondence')
        return message

    def close_target(self, request):
        target = request['target']
        current = self.endpoints.get((target['project'], target['name']))
        if current and current.get('closing') == request['close_id'] and route_store.route_record(current) == target:
            return current
        return None

    def check_native_close(self, target, expected_scope):
        descendants, scope = codex_archive.native_handoff_scope(target)
        if scope != expected_scope:
            raise ValueError('Codex native close subtree or saved profile changed')
        self.check_native_routes(target, descendants)

    def check_cascade_review(self, target, scope, review):
        if not isinstance(review, dict) or review.keys() != {'reviewed', 'deferred', 'held'}:
            raise ValueError('Invalid Codex self-archive review')
        reviewed, deferred, held = (route_store.descendant_ids(review[key], target['session'])
                                    for key in ('reviewed', 'deferred', 'held'))
        snapshot, unarchived = codex_archive.self_archive_scope(target, reviewed, deferred, scope, reserving=True)
        # The saved leaf-first pass can prove writer refusal only on the
        # bottom-most unarchived members. Their unarchived ancestors are covered.
        expected_held = sorted(sid for sid in unarchived if not snapshot.descendants(sid) & unarchived)
        if held != expected_held:
            raise ValueError('Codex held descendants differ from the reviewed cascade')
        self.check_native_routes(target, reviewed)
        return dict(zip(route_store.CASCADE_FIELDS, (reviewed, deferred)))

    def check_native_routes(self, target, descendants):
        subtree = set(descendants) | {target['session']}
        protected = [route for route in self.endpoints.values() if route != target]
        protected.extend(channel['route'] for channel in self.channels.values() if channel['active'])
        if any(route['transport'] == 'codex' and route['session'] in subtree for route in protected):
            raise NativeCloseSubtreeProtected('A registered Codex route or active channel protects the native close subtree')

    def dispatch_close(self, args):
        target = self.closing_route(args)
        if target.get('closing_self_archive'):
            raise ValueError('Codex self-archive does not use a close operator')
        close_id = target['closing']
        previous = self.close_message(close_id)
        if previous is not None:
            if previous['state'] == 'pending' and any(close_turn_history(previous)):
                self.status(previous, 'pending', CLOSE_AGAIN_NOTE)  # A person or tower asked for it again.
            return {'message': previous, 'created': False}
        operator = self.close_operator(prefer_native_for_direct='closing_native_scope' in target)
        if operator is None or operator != args['operator'] or same_codex_thread(target, operator['route']):
            raise ValueError('Enrolled Codex close operator changed; closing route kept')
        destination, sender = operator['route'], operator['sender']
        message = self.post({'project': destination['project'], 'recipient': destination['name'],
                             'sender': sender['name'], 'key': CLOSE_KEY_PREFIX + close_id,
                             'body': 'Verify this Agent Bridge native archive request using close-operator.'},
                            close_request={'close_id': close_id, 'target': route_store.route_record(target)})
        return {'message': message, 'created': True}

    def check_close_operator(self, message):
        request = message['close_request']
        target = self.close_target(request)
        if self.close_message(request['close_id']) != message or target is None:
            raise ValueError('Codex close request does not match a closing route')
        native_scope = target.get('closing_native_scope')
        operator = self.close_operator(prefer_native_for_direct=native_scope is not None)
        if operator != {'route': message['route'], 'sender': message['return_route']}:
            raise ValueError('Enrolled Codex close operator changed; closing route kept')
        if 'closing_reviewed_descendants' in target:
            reviewed = target['closing_reviewed_descendants']
            deferred = target['closing_cascade_deferred']
            try:
                codex_archive.self_archive_scope(target, reviewed, deferred, native_scope)
                self.check_native_routes(target, reviewed)
            except ValueError as error:
                raise CloseScopeRefusal(str(error)) from None
            return {**request, 'native_scope': native_scope, 'cascade': {'reviewed': reviewed, 'deferred': deferred}}
        if native_scope is not None:
            try:
                self.check_native_close(target, native_scope)
            except ValueError as error:
                raise CloseScopeRefusal(str(error)) from None
            return {**request, 'native_scope': native_scope}
        return request

    def claim_close(self, args):
        message = self.get(args['id'])
        if 'close_request' not in message or message['route']['session'] != args['operator_session']:
            raise ValueError('This Codex chat is not the enrolled close operator for the request')
        try:
            request = self.check_close_operator(message)
        except CloseScopeRefusal as error:
            if message['state'] != 'submitted':
                raise
            # Nothing was archived. Left as `submitted`, a repeated close would not send it (#424).
            message.pop('codex_queue_accepted', None)
            self.status(message, 'pending', CLOSE_RELEASE_NOTE + str(error)[:300])
            return {'released': True, 'id': message['id'], 'reason': str(error)}
        version = args.get('native_guard_version')
        if 'native_scope' in request and (type(version) is not int or version != CLOSE_OPERATOR_GUARD_VERSION):
            raise ValueError('Guarded Codex close requires an updated close-operator CLI. Closing route kept.')
        version = args.get('cascade_guard_version')
        if 'cascade' in request and (type(version) is not int or version != CLOSE_OPERATOR_CASCADE_GUARD_VERSION):
            raise ValueError('Codex operator cascade requires an updated close-operator CLI. Closing route kept.')
        if message['state'] not in ('dispatching', 'submitted', 'uncertain'):
            raise ValueError('Codex close request cannot be claimed again')
        self.status(message, 'in_progress', CLOSE_CLAIM_NOTE)
        return request

    def release_close(self, args):
        """Return a claim to `pending` when the claiming CLI refused before acting (#377).

        The next `close --archive` for the route then delivers the same handoff again.
        """
        message = self.get(args['id'])
        if 'close_request' not in message or message['route']['session'] != args['operator_session']:
            raise ValueError('This Codex chat is not the enrolled close operator for the request')
        reason = args.get('reason')
        if not isinstance(reason, str) or not reason.isprintable() or not 0 < len(reason) <= 300:
            raise ValueError('A close-operator release needs a short printable reason')
        if message['state'] != 'in_progress' or message.get('note') != CLOSE_CLAIM_NOTE:
            raise ValueError('Codex close request is not an open operator claim')
        # The queue acceptance belongs to the delivery being released; the resend records its own.
        message.pop('codex_queue_accepted', None)
        self.status(message, 'pending', CLOSE_RELEASE_NOTE + reason)
        return {'released': True, 'id': message['id']}

    def closing_route(self, args):
        key = (identifier(args['project']), identifier(args['name']))
        current = self.endpoints.get(key)
        if (not current or 'closing' not in current or current['closing'] != args['close_id']
                or current['session'] != args['session']):
            raise ValueError(CLOSE_ROUTE_MISMATCH)
        return current

    def finished_close_target(self, args):
        key = (identifier(args['project']), identifier(args['name']))
        if key in self.endpoints:
            return None
        message = self.close_message(args['close_id'])
        if message is None or message['state'] != 'done':
            return None
        target = message['close_request']['target']
        if ((target['project'], target['name']) == key and target['session'] == args['session']
                and target['transport'] == 'codex'):
            return target
        return None


class NativeCloseSubtreeProtected(ValueError):
    pass


class CloseScopeRefusal(ValueError):
    """The thread's saved state does not allow this archive now; the request itself is still valid."""


CLOSE_CLAIM_NOTE = 'Enrolled Codex operator accepted the native archive handoff'
HANDOFF_ARCHIVE_STEP = 'Archive the thread in Codex Desktop or have an enrolled operator claim the handoff'


def unsent_handoff(state, route):
    """How to send a close request that is undelivered (#401) or missing (#403), or None."""
    message = state.close_message(route['closing'])
    if message is None:
        if 'closing_native_scope' not in route:
            return None  # An explicit handoff may have no operator: the owner archives by hand.
        missing = 'No archive request is on record for this close'
    elif state.close_turn_eligible(message):
        return (f"The archive request {message['id']} waits its turn in the close operator's line. Agent Bridge sends it "
                'by itself. Rerun this command after the archive.')
    elif message['state'] == 'pending':
        missing = f"The archive request {message['id']} was not delivered to the close operator"
    else:
        return None
    flags = '--archive' if 'closing_native_scope' in route else '--archive --handoff'
    return (f"{missing}, and --finish does not send it. Run close {route['name']} --project {route['project']} {flags} to send it, "
            'then rerun this command if the route is still closing.')


async def finish_close(state, args, *, requeue=False):
    finished_target = None if requeue else state.finished_close_target(args)
    route = finished_target if finished_target is not None else state.closing_route(args)
    timeout = args.get('timeout', 10)
    if not 0 < timeout <= 600:
        raise ValueError('Timeout must be between 0 and 600 seconds')
    if 'saved_state' in args:
        # Agent Bridge never writes Codex state (#212); an older CLI may still send the flag.
        raise ValueError(SAVED_STATE_REMOVED)
    if requeue:
        return await requeue_self_archive(state, args, timeout)
    if finished_target is not None:
        try:
            proof = await asyncio.wait_for(asyncio.to_thread(codex_preview.verify_archive, route), timeout)
        except (asyncio.TimeoutError, ValueError):
            raise ValueError(CLOSE_ROUTE_MISMATCH) from None
        if state.finished_close_target(args) != route:
            raise ValueError(CLOSE_ROUTE_MISMATCH)
        return {**route, 'closing': args['close_id'], 'route_removed': True, 'already_finished': True,
                'operator_receipt': 'done', 'rollout_format': proof['rollout_format'],
                'identity': proof['identity']}
    if route.get('closing_self_archive'):
        return await finish_self_archive(state, args, route, timeout)
    if 'closing_reviewed_descendants' in route:
        return await state.serialized(commit_operator_cascade, state, args, route, timeout)
    try:
        proof = await asyncio.wait_for(asyncio.to_thread(codex_preview.verify_archive, route), timeout)
    except asyncio.TimeoutError:
        raise ValueError('Codex archive verification timed out; closing route kept') from None
    except codex_preview.NativeArchivePending as error:
        if error.archive_bit_set:
            raise ValueError(f'{error}. The archive bit is set, but the rollout is still under sessions/. '
                             'Leave the thread as is and report it. '
                             'This state cannot be finished through Agent Bridge yet.') from None
        unsent = unsent_handoff(state, route)
        if unsent is not None:
            raise ValueError(f'{error}. The archive bit is 0. {unsent}') from None
        raise ValueError(f'{error}. The archive bit is 0. {HANDOFF_ARCHIVE_STEP}, '
                         'then rerun this exact command.') from None
    result = await state.serialized(commit_close, state, args, route)
    if proof is not None:
        result.update({key: proof[key] for key in ('rollout_format', 'identity') if key in proof})
    return result


async def start_self_archive(state, args):
    timeout = args.get('timeout', SELF_ARCHIVE_TIMEOUT)
    if not 0 < timeout <= 600:
        raise ValueError('Timeout must be between 0 and 600 seconds')
    deadline = time.monotonic() + timeout

    async def reserve():
        # Reuse the same durable delivery guard and subtree checks as native handoffs.
        if state.store is None or not load_policy(state.store.directory).get(CODEX_SELF_ARCHIVE, True):
            raise ValueError('Codex self-archive requires an enabled owner policy and persistent routing')
        route = state.prepare_close(args, self_archive=True)['route']
        state.initial_self_archive_submissions.add(route['closing'])
        return route

    route = await state.serialized(reserve)
    finish = {'project': route['project'], 'name': route['name'],
              'session': route['session'], 'close_id': route['closing']}

    async def confirm_enqueue():
        try:
            return await confirm_self_archive_enqueue(state, finish, route)
        except (OSError, ValueError):
            raise DeliveryError('Self-archive enqueue checkpoint could not be confirmed', uncertain=True) from None

    async def submit_reviewed():
        if state.closing_route(finish) != route:
            raise ValueError('Endpoint changed before self-archive enqueue')
        state.check_native_routes(route, route['closing_reviewed_descendants'])
        await asyncio.to_thread(queue_self_archive, route, deadline)
        return await confirm_enqueue()

    reviewed = 'closing_reviewed_descendants' in route
    cancelled = False
    try:
        if reviewed:
            route = await state.serialized(submit_reviewed)
        else:
            await asyncio.to_thread(queue_self_archive, route, deadline)
            route = await state.serialized(confirm_enqueue)
    except asyncio.CancelledError:
        # Cancellation need not stop an admitted mutation or its worker thread.
        cancelled = True
        raise
    except codex_archive.DescendantRefusal as error:
        return await state.serialized(refuse_self_archive, state, finish, route, str(error), error.fields)
    except codex_queue.QueueOwnerUnavailable as error:
        return await state.serialized(refuse_self_archive, state, finish, route,
                                      f'{error} No self-archive entry was submitted.')
    except codex_queue.QueueSignatureUnavailable as error:
        reason = f'{error.summary} No self-archive entry was submitted.'
        return await state.serialized(refuse_self_archive, state, finish, route, reason,
                                      {'note': f'{reason} {error.explanation}'})
    except codex_queue.QueueUnavailable as error:
        # The queue adapter supplies a fixed summary. Details can include the route path.
        return await state.serialized(refuse_self_archive, state, finish, route,
                                      f'{error.summary} No self-archive entry was submitted.')
    except ThreadArchived:
        readback, error = await read_self_archive(route, max(0, deadline - time.monotonic()))
        if error is not None:
            if route.get('closing_reviewed_descendants'):
                return {**pending_self_archive(state, route, reason=error),
                        **wake_not_requested('Root archive bit was already set')}
            return await state.serialized(refuse_self_archive, state, finish, route,
                                          'Existing archive bit has no verified native archive')
        if not readback['complete'] and readback['late_blocker'] is None:
            if reviewed and any(not row['archived'] for row in readback['results'] if row['id'] != route['session']):
                return {**pending_self_archive(state, route, readback),
                        **wake_not_requested('Root archive bit was already set')}
            return await state.serialized(refuse_self_archive, state, finish, route,
                                          'Existing archive bit has no verified native archive',
                                          self_archive_fields(readback))
        result = await commit_self_archive(state, finish, route, 'self_archive',
                                           'Thread already natively archived; archive verified')
        wake_reason = ('Root archive bit was already set' if result['archive_path'] == 'pending_self_archive'
                       else 'Thread was already natively archived')
        return {**result, **wake_not_requested(wake_reason)}
    except ValueError as error:
        if isinstance(error, DeliveryError) and error.uncertain:
            note = 'Queue acceptance is uncertain; verify with --finish'
            return {**pending_self_archive(state, route, reason='queue_acceptance_uncertain', note=note),
                    **wake_not_requested('Queue acceptance is uncertain')}
        # The queue adapter marks failures after launch uncertain. A definite refusal is safe to release.
        return await state.serialized(refuse_self_archive, state, finish, route, str(error))
    finally:
        if not cancelled:
            state.initial_self_archive_submissions.discard(finish['close_id'])
    wake, deadline = await wake_self_archive(route, deadline)
    result = await verify_self_archive(state, finish, route, deadline,
                                       'self_archive', 'Queued self-archive verified')
    return {**result, **wake}


async def confirm_self_archive_enqueue(state, args, route):
    if state.closing_route(args) != route:
        raise ValueError('Endpoint changed during self-archive enqueue')
    return state.routing_change('endpoints', (route['project'], route['name']),
                                {**route, 'closing_self_archive_enqueued': True})


async def requeue_self_archive(state, args, timeout):
    deadline = time.monotonic() + timeout

    def eligible_route():
        route = state.closing_route(args)
        if not route.get('closing_self_archive'):
            raise ValueError(f'This close is a handoff, not a self-archive. {HANDOFF_ARCHIVE_STEP}, '
                             'then rerun this command without --requeue-self-archive.')
        if route.get('closing_self_archive_enqueued'):
            raise ValueError('Self-archive queue acceptance is already confirmed; use ordinary --finish')
        if route.get('closing_self_archive_requeued'):
            raise ValueError('Self-archive requeue was already attempted; use ordinary --finish')
        if route['closing'] in state.initial_self_archive_submissions:
            raise ValueError('The initial self-archive submission is in progress; use ordinary --finish')
        if state.store is None or not load_policy(state.store.directory).get(CODEX_SELF_ARCHIVE, True):
            raise ValueError('Codex self-archive requires an enabled owner policy and persistent routing')
        return route

    route = eligible_route()
    report, error = await read_self_archive(route, max(0, deadline - time.monotonic()))
    if error is not None:
        raise ValueError(f'Cannot verify the root archive bit ({error}); closing route kept')
    if report['results'][-1]['status'] != 'not_archived':
        raise ValueError('Root archive bit is already set; use ordinary --finish')
    try:
        await asyncio.to_thread(check_self_archive_queue, route, deadline)
    except ThreadArchived:
        raise ValueError('Root archive bit is already set; use ordinary --finish') from None
    except codex_queue.QueueUnavailable as error:
        raise ValueError(error.summary) from None

    async def reserve_requeue():
        if eligible_route() != route:
            raise ValueError('Endpoint changed before self-archive requeue')
        state.check_native_routes(route, [row['id'] for row in report['results'][:-1]])
        if time.monotonic() >= deadline:
            raise ValueError('Codex self-archive deadline expired before reserving the requeue attempt')
        # Persist the one-time operator override before launch. A lost receipt
        # or a restart must never make a second override available.
        return state.routing_change('endpoints', (route['project'], route['name']),
                                    {**route, 'closing_self_archive_requeued': True})

    route = await state.serialized(reserve_requeue)
    try:
        await asyncio.to_thread(submit_self_archive_queue, route, deadline)
    except codex_queue.QueueUnavailable as error:
        raise ValueError(f'{error.summary} Closing route kept.') from None
    except DeliveryError as error:
        if not error.uncertain:
            raise
    else:
        try:
            route = await state.serialized(confirm_self_archive_enqueue, state, args, route)
        except (OSError, ValueError):
            pass  # The request was accepted, but the confirmation could not be saved.
    if not route.get('closing_self_archive_enqueued'):
        return {**pending_self_archive(state, route, reason='queue_acceptance_uncertain',
                                       note='Requeue acceptance is uncertain; verify with ordinary --finish'),
                **wake_not_requested('Queue acceptance is uncertain')}
    wake, deadline = await wake_self_archive(route, deadline)
    result = await verify_self_archive(state, args, route, deadline, 'self_archive', 'Queued self-archive verified')
    return {**result, **wake}


async def finish_self_archive(state, args, route, timeout):
    deadline = time.monotonic() + timeout
    note = 'Queued self-archive verified'
    wake = wake_not_requested('Self-archive queue acceptance was not confirmed')
    if route.get('closing_self_archive_enqueued'):
        readback, error = await read_self_archive(route, timeout)
        if error == 'archive_readback_timeout':
            wake = wake_not_requested('Native archive precheck timed out')
            return {**pending_self_archive(state, route, reason=error), **wake}
        if readback is not None and (readback['complete'] or readback['late_blocker'] is not None):
            result = await commit_self_archive(state, args, route, 'self_archive', note)
            reason = ('Native archive verification is pending' if result['archive_path'] == 'pending_self_archive'
                      else 'Thread was already natively archived')
            return {**result, **wake_not_requested(reason)}
        # Before structured reports, any incomplete legacy readback led to a wake.
        if ('closing_reviewed_descendants' not in route or readback is None or not readback['root_archived']):
            if state.closing_route(args) != route:
                raise ValueError('Endpoint changed during archive verification')
            wake, deadline = await wake_self_archive(route, deadline)
        else:
            wake = wake_not_requested('Root archive is already verified')
    result = await verify_self_archive(state, args, route, deadline, 'self_archive', note)
    return {**result, **wake}


async def wake_self_archive(route, deadline):
    started = time.monotonic()
    try:
        await asyncio.to_thread(codex_wake_open.request_queued_wake, route['session'])
    except codex_wake_open.WakeError as error:
        wake = wake_not_requested(str(error))
    else:
        wake = {'wake_requested': True}
    # Keep the verification time remaining before the independently bounded wake.
    return wake, deadline + (time.monotonic() - started)


def wake_not_requested(reason):
    return {'wake_requested': False, 'wake_reason': reason}


def queue_self_archive(route, deadline):
    check_self_archive_queue(route, deadline)
    submit_self_archive_queue(route, deadline)


def check_self_archive_queue(route, deadline):
    # The read-only queue checks run to completion; `deadline` bounds the waiting steps (#380).
    codex_queue.check_available(route)
    if 'closing_reviewed_descendants' in route:
        codex_archive.check_cascade_quiescence(route, deadline, clock=time.monotonic)
    else:
        _, scope = codex_archive.native_handoff_scope(route)
        if scope != route['closing_native_scope']:
            raise ValueError('Codex native close subtree or saved profile changed before queue submission')


def submit_self_archive_queue(route, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError('Codex self-archive deadline expired before queue submission; '
                         f'retry with --timeout {SELF_ARCHIVE_TIMEOUT}')
    # The submit itself runs to completion (#383); the deadline only refuses before it starts.
    codex_queue.enqueue_self_archive(route)


async def refuse_self_archive(state, args, route, reason, fields=None):
    if state.closing_route(args) != route:
        raise ValueError('Endpoint changed during archive refusal')
    reopened = route_store.route_record(route)
    state.routing_change('endpoints', (route['project'], route['name']), reopened)
    result = {**route, 'route_removed': False, 'archive_path': 'not_archived',
              'reason': reason, 'note': reason, **(fields or {}), **wake_not_requested('No queue entry was accepted')}
    remove_close_retro(state, route, result)
    state.close_archive_event(route, 'not_archived', reason)
    return result


def verify_self_archive_readback(route):
    report = codex_archive.self_archive_readback(route)
    if report is None or not report['results']:
        raise ValueError('Structured archive readback unavailable')
    rows = report['results']
    late = [row for row in rows if row['method'] == 'late_native_readback' and not row['archived']]
    return {**report, 'complete': all(row['archived'] for row in rows),
            'late_blocker': min(late, key=lambda row: row['status'] != 'not_archived', default=None)}


ARCHIVE_READBACK_ERRORS = (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError, TypeError)


async def read_self_archive(route, timeout=None):
    try:
        return await asyncio.wait_for(asyncio.to_thread(verify_self_archive_readback, route), timeout), None
    except (asyncio.TimeoutError, TimeoutExpired):
        return None, 'archive_readback_timeout'
    except ARCHIVE_READBACK_ERRORS:
        # Native exceptions can include rollout paths, SQLite details or subprocess output.
        return None, 'archive_readback_unavailable'


def self_archive_fields(report):
    if report is None:
        return {'readback': 'unavailable', 'root_archived': None}
    return {key: report[key] for key in ('root_archived', 'count', 'results')}


def pending_self_archive(state, route, report=None, *, reason=None,
                         note='Codex self-archive is not yet verified; verify with --finish'):
    if reason is None:
        if report is None:
            reason = 'archive_readback_unavailable'
        else:
            blocker = report['late_blocker'] or next((row for row in report['results'] if not row['archived']), {})
            reason = blocker.get('reason') or 'archive_unverified'
    state.close_archive_event(route, 'pending_self_archive', note, reason=reason)
    return {**route, **self_archive_fields(report), 'archive_path': 'pending_self_archive',
            'route_removed': False, 'reason': reason, 'note': note}


async def verify_self_archive(state, args, route, deadline, path, note):
    report = error = None
    while True:
        remaining = deadline - time.monotonic()
        observed, failure = await read_self_archive(route, max(0, remaining))
        # An expired poll did not observe anything new; retain the last completed observation.
        if failure != 'archive_readback_timeout' or (report is None and error is None):
            report, error = observed, failure
        if observed is not None:
            if observed['complete'] or observed['late_blocker'] is not None:
                return await commit_self_archive(state, args, route, path, note)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return pending_self_archive(state, route, report, reason=error)
        await asyncio.sleep(min(0.25, remaining))


async def commit_self_archive(state, args, route, path, note):
    async def commit():
        if state.closing_route(args) != route:
            raise ValueError('Endpoint changed during archive verification')
        report, error = await read_self_archive(route)
        if error is not None:
            return pending_self_archive(state, route, reason=error)
        reviewed = 'closing_reviewed_descendants' in route
        blocker = report['late_blocker']
        if report['complete'] or blocker is not None:
            try:
                if reviewed:
                    state.check_native_routes(route, [row['id'] for row in report['results'][:-1]])
                else:
                    # Keep the legacy whole-set and route/channel protection check at commit.
                    check_close_commit(state, args, route)
            except NativeCloseSubtreeProtected as error:
                return pending_self_archive(state, route, report, note=f'{error}. Closing route kept.',
                                            reason='native_close_subtree_protected')
            except (asyncio.TimeoutError, TimeoutExpired):
                return pending_self_archive(state, route, reason='archive_readback_timeout')
            except ARCHIVE_READBACK_ERRORS:
                return pending_self_archive(state, route, reason='archive_readback_unavailable')
        if blocker is not None and blocker['status'] == 'not_archived':
            sid = blocker['id']
            instruction = (f'Archive Codex thread {sid} natively in Codex Desktop first, '
                           'then run the finish command. Closing route kept.')
            return {**pending_self_archive(state, route, report, note=instruction,
                                           reason='late_descendant_not_archived'), 'descendant': sid,
                    'descendant_state': 'not_archived'}
        if not report['complete']:
            return pending_self_archive(state, route, report)
        result = await commit_verified_close(state, route)
        archive_path = report['results'][-1]['method'] if reviewed else path
        archive_note = note
        if archive_path == 'root_cascade':
            archive_note = 'Native root cascade and all reviewed archives verified'
        elif reviewed and not route.get('closing_self_archive_enqueued'):
            archive_note = 'Native archives for the reviewed subtree verified'
        state.close_archive_event(route, archive_path, archive_note)
        return {**result, **self_archive_fields(report), 'archive_path': archive_path, 'note': archive_note}

    return await state.serialized(commit)


def close_retro_path(state, route):
    return state.store.directory / 'pending-close-retros' / (route['closing'] + '.json')


def remove_close_retro(state, route, result):
    try:
        close_retro_path(state, route).unlink(missing_ok=True)
    except OSError as error:
        result['retro_error'] = str(error)


def stage_close_retro(state, route, prepared):
    row = prepared['row']
    if ((row['project'], row['runner'], row['session']) != (route['project'], route['name'], route['session'])
            or str(uuid.UUID(row['id'])) != row['id'] or not Path(prepared['store']).is_absolute()):
        raise ValueError('Retrospective does not match the closing route')
    path = close_retro_path(state, route)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    route_store.atomic_write(path, wire(prepared), prefix='.retro-')


async def record_self_archive_retro(state, route, result):
    pending = close_retro_path(state, route)
    try:
        fd = os.open(pending, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as source:
            prepared = json.loads(source.read(MAX_FRAME))
        row = prepared['row']
        store = Path(prepared['store'])
        await asyncio.to_thread(retros.append, store, row, once=True)
    except FileNotFoundError as error:
        if error.filename == str(pending):
            return None  # Reservations created by older clients have no staged retrospective.
        result.update(retro_recorded=False, retro_error=str(error))
        return None
    except (OSError, ValueError, KeyError, TypeError) as error:
        result.update(retro_recorded=False, retro_error=str(error))
        return None
    result.update(retro_id=row['id'], store=str(store), notification=None)
    target = prepared['target']
    body = retros.notification_body(row, target)
    if body is None:
        return None
    try:
        return await state.commit_action(
            {'op': 'close-retro-notify', 'close_id': route['closing'], 'session': route['session'],
             'project': route['project'], 'name': route['name'], 'sender': route['name'],
             'recipient': target, 'body': body, 'key': 'retro-' + row['id']}, verified_close=True)
    except (OSError, ValueError) as error:
        result['notification'] = {'error': str(error), 'retry': False}
        return None


def check_close_commit(state, args, route):
    if state.closing_route(args) != route:
        raise ValueError('Endpoint changed during archive verification')
    # Reviewed self-archives already checked their freshly observed subtree under this lock.
    if 'closing_native_scope' in route and 'closing_reviewed_descendants' not in route:
        state.check_native_close(route, route['closing_native_scope'])


async def commit_close(state, args, route):
    check_close_commit(state, args, route)
    return await commit_verified_close(state, route)


async def commit_operator_cascade(state, args, route, timeout):
    check_close_commit(state, args, route)
    report, error = await read_self_archive(route, timeout)
    if error is not None:
        raise ValueError(f'Codex native subtree verification failed ({error}); closing route kept')
    if not report['complete']:
        raise ValueError('Codex native subtree archive is incomplete; closing route kept. '
                         'Rerun the same finish command after verifying the subtree in Codex Desktop.')
    state.check_native_routes(route, [row['id'] for row in report['results'][:-1]])
    result = await commit_verified_close(state, route)
    root = report['results'][-1]
    return {**result, **self_archive_fields(report),
            **{key: root[key] for key in ('rollout_format', 'identity') if key in root}}


async def commit_verified_close(state, route):
    result = {**route, 'route_removed': False}
    self_archive = route.get('closing_self_archive')
    retro_message = await record_self_archive_retro(state, route, result) if self_archive else None
    if retro_message is not None:
        result['notification'] = {key: retro_message[key] for key in ('id', 'state')}
    cleanup_args = {'op': 'archive-correspondence', 'expected_route': route, 'archived': True}
    if retro_message is not None:
        cleanup_args['close_retro_id'] = retro_message['id']
    try:
        cleanup = await state.commit_action(cleanup_args, verified_close=True)
    except (ValueError, OSError) as error:
        return {**result, 'cleanup_error': str(error),
                'correspondence_cleanup': {'confirmed': False, 'state': 'rejected'}}
    result['correspondence_cleanup'] = cleanup
    if cleanup.get('active_retained'):
        result['cleanup_error'] = 'Archive confirmed; active correspondence remains'

    message = state.close_message(route['closing'])
    try:
        state.routing_remove('endpoints', (route['project'], route['name']))
    except (ValueError, OSError) as error:
        result['route_error'] = str(error)
        result.setdefault('cleanup_error', 'Archive confirmed; route removal was not confirmed')
        return result
    result['route_removed'] = True
    if self_archive:
        remove_close_retro(state, route, result)
        if retro_message is not None:
            result['retro_message'] = retro_message
    if message is not None:
        try:
            await state.commit_action({'op': 'resolve', 'id': message['id'], 'state': 'done',
                                       'note': 'Native Codex archive verified and route removed'})
            result['operator_receipt'] = 'done'
        except (OSError, ValueError):
            result['operator_receipt'] = 'needs_reconciliation'
            result['operator_error'] = 'Archive confirmed; close operator receipt needs reconciliation'
    return result


async def write(writer, payload):
    writer.write(wire(payload))
    await asyncio.wait_for(writer.drain(),5)


async def wait_answer(state, args, reader):
    mid = args['id']
    pending = []

    def register_wait():
        message = state.get(mid)
        timeout = args.get('timeout',60)
        if not 0 < timeout <= 3600:
            raise ValueError('Timeout must be between 0 and 3600 seconds')
        state.waiters[mid] = state.waiters.get(mid, 0) + 1
        pending.extend((asyncio.create_task(state.answers[mid].wait()), asyncio.create_task(reader.read(1))))
        return message, timeout

    async def queued_registration():
        return register_wait()

    try:
        # Register immediately when idle so protection starts in this turn.
        # An active or stopping writer must still enforce the FIFO boundary.
        if state.active_mutation is None and not state.mutations_closed:
            message, timeout = register_wait()
        else:
            message, timeout = await state.serialized(queued_registration)
        done,_ = await asyncio.wait(pending,timeout=timeout,return_when=asyncio.FIRST_COMPLETED)
        if pending[1] in done:
            return None
        if 'close_request' in message:
            current = state.get(mid)['state']
            return {'id': mid, 'timed_out': current != 'done', 'close_status': current, 'replies': []}
        replies = [public_message(m) for m in state.messages.values() if m['reply_to']==mid]
        return ({'id':mid,'timed_out':not bool(replies),'replies':replies}
                | ({'body_expired': True} if message.get('body_expired') else {}))
    finally:
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending,return_exceptions=True)
            state.waiters[mid] -= 1
            if not state.waiters[mid]:
                del state.waiters[mid]


async def watch(state, args, reader, writer):
    if len(state.subscribers)>=256:
        raise ValueError('Subscriber limit reached')
    route = state.route(args['project'],args.get('name'),args.get('channel'))
    cursor = args.get('after')
    if cursor is not None:
        if args.get('instance') != state.instance:
            raise ValueError('Broker instance changed; register and resynchronize')
        if cursor>state.sequence or (state.events and cursor<state.events[0]['seq']-1):
            raise ValueError('Event cursor is outside retained history; inspect inbox')
    sub = {'route':route_key(route),'queue':asyncio.Queue(maxsize=128),'overflow':False}
    backlog = [event for event in state.events if cursor is not None and event['seq']>cursor and state.matches(sub,event)]
    sub['backlog'] = backlog
    state.subscribers.append(sub)  # Register before yielding to avoid a subscribe/send race.
    disconnected = asyncio.create_task(reader.read(1))
    try:
        await write(writer,{'type':'subscribed','instance':state.instance,'seq':state.sequence,'route':route})
        for event in backlog:
            if not event.get('_archive_purged'):
                await write(writer,event)
        sub['backlog'] = []
        while True:
            next_event = asyncio.create_task(sub['queue'].get())
            sub['next_event'] = next_event
            try:
                done,_ = await asyncio.wait([disconnected,next_event],return_when=asyncio.FIRST_COMPLETED)
                if disconnected in done:
                    return
                event = next_event.result()
                if event.get('_archive_purged'):
                    continue
                await write(writer,event)
                if 'error' in event:
                    return
            finally:
                next_event.cancel()
                await asyncio.gather(next_event,return_exceptions=True)
    finally:
        state.subscribers.remove(sub)
        disconnected.cancel()
        await asyncio.gather(disconnected,return_exceptions=True)


async def retention_loop(state):
    while True:
        await asyncio.sleep(60)
        try:
            await state.action_async({'op': 'retention-sweep'})
        except (ValueError, OSError):
            # Fixed count-only diagnostic; never reveal routes, bodies or IDs.
            print(json.dumps({'event': 'retention_sweep_failed'}), file=sys.stderr, flush=True)


async def dispatch_loop(state, interval=DISPATCH_CHECK_INTERVAL):
    # Always on: a sender that died mid-push must not block its recipient forever.
    while True:
        await asyncio.sleep(interval)
        try:
            await state.action_async({'op': 'dispatch-expire'})
        except (ValueError, OSError):
            # Fixed count-only diagnostic; never reveal routes, bodies or IDs.
            print(json.dumps({'event': 'dispatch_expire_failed'}), file=sys.stderr, flush=True)


async def auto_delivery_loop(state, interval=DISPATCH_CHECK_INTERVAL):
    # One push at a time, independently of dispatch expiry and its own cadence.
    while True:
        await asyncio.sleep(interval)
        message = state.next_auto_delivery()
        if message is not None:
            await auto_delivery(state, message)


async def close_turn_loop(state, interval=CLOSE_TURN_INTERVAL):
    from delivery import push_codex
    while True:
        await asyncio.sleep(interval)
        try:
            # Reads the native store only when a request waits and nothing is ahead of it.
            message = state.next_close_handoff()
            if message is None:
                continue
            if 'held' in message:
                await state.action_async({'op': 'close-hold', 'id': message['held'], 'reason': message['reason']})
                continue
            await auto_delivery(state, message, push=lambda path, m, auto_instance: push_codex(
                path, m, close_dispatch=True, guarded_close=True))
        except (ValueError, OSError):
            print(json.dumps({'event': 'close_turn_failed'}), file=sys.stderr, flush=True)


async def auto_delivery(state, message, push=None):
    # Use the same delivery entry point as the CLI, with the broker instance and
    # eligibility checked atomically at claim. Do not hold the checkpoint lock over I/O.
    from delivery import push_if_peer
    worker = asyncio.create_task(asyncio.to_thread(
        push or push_if_peer, state.socket_path, message, auto_instance=state.instance))
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise
    except (ValueError, OSError, TimeoutExpired):
        # Delivery already owns settlement. Leave any ambiguous claim fenced.
        pass
    except Exception:
        print(json.dumps({'event': 'auto_delivery_failed'}), file=sys.stderr, flush=True)


async def serve(path, max_messages=2048, state_dir=None, usage_interval=usage.DEFAULT_INTERVAL_MINUTES,
                codex_executable='codex', claude_live=True,
                codex_failure_interval=codex_failures.DEFAULT_INTERVAL,
                retry_backoff=provider_failures.DEFAULT_BACKOFF, retry_cap=provider_failures.DEFAULT_CAP,
                agy_failure_interval=agy_live.DEFAULT_FAILURE_INTERVAL, retention_ttl=False, retention_prepare=False):
    retry_policy = provider_failures.retry_policy(retry_backoff, retry_cap)
    if type(codex_failure_interval) is not int or codex_failure_interval < 0:
        raise ValueError('Codex failure observation interval must be a nonnegative integer')
    if type(agy_failure_interval) is not int or agy_failure_interval < 0:
        raise ValueError('Antigravity failure observation interval must be a nonnegative integer')
    path = Path(path).expanduser().absolute()
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    lock = path.with_suffix('.lock').open('a')
    try:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError as error:
        lock.close()
        raise ValueError('Broker is already running for this socket') from error
    server = None
    store = None
    checkpoint_executor = None
    state = None
    collectors = []
    failure_observer = None
    agy_failure_observer = None
    retention_task = None
    dispatch_task = None
    auto_delivery_task = None
    close_turn_task = None
    stopping = asyncio.Event()
    handlers = set()
    writers = set()
    try:
        if path.exists():
            if not stat.S_ISSOCK(path.stat().st_mode):
                raise ValueError('Refusing to replace a non-socket file')
            path.unlink()
        store = route_store.RouteStore(state_dir or path.with_suffix('.state'))
        # A provider worker can wait for a durable reservation while using the
        # default executor. Keep checkpoint IO independent of those workers.
        checkpoint_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ab-checkpoint')
        state = State(max_messages, store, retention_ttl=retention_ttl, retention_prepare=retention_prepare,
                      checkpoint_executor=checkpoint_executor, socket_path=path)
        if retention_ttl or retention_prepare:
            retention_task = asyncio.create_task(retention_loop(state))
        dispatch_task = asyncio.create_task(dispatch_loop(state))
        auto_delivery_task = asyncio.create_task(auto_delivery_loop(state))
        close_turn_task = asyncio.create_task(close_turn_loop(state))
        if codex_failure_interval:
            failure_observer = asyncio.create_task(
                codex_failures.observe_codex_failures(state, codex_failure_interval, retry_policy))
        if agy_failure_interval:
            agy_failure_observer = asyncio.create_task(
                agy_live.observe_agy_failures(state, agy_failure_interval, retry_policy))
        if usage_interval:
            # Read-only limit sampling beside the broker; it never touches `state`.
            collectors = [usage.Collector(usage.UsageStore(store.directory / 'usage', provider=provider),
                                          usage_interval, codex_executable,
                                          claude_live=claude_live).start()
                          for provider in usage.PROVIDERS]
        async def handle(reader,writer):
            if stopping.is_set():
                writer.transport.abort()
                return
            handlers.add(asyncio.current_task())
            writers.add(writer)
            try:
                raw = await asyncio.wait_for(reader.readline(),10)
                args = json.loads(raw)
                if not isinstance(args,dict):
                    raise ValueError('Request must be an object')
                op = args.get('op')
                if op == codex_turn_errors.EVENT:
                    raise ValueError('Unknown operation')  # Observations originate in the broker only.
                if op=='watch':
                    await watch(state,args,reader,writer)
                elif op=='wait':
                    result = await wait_answer(state,args,reader)
                    if result is not None:
                        await write(writer,{'result':result,'instance':state.instance})
                elif op=='shutdown':
                    await write(writer,{'result':{'stopping':True},'instance':state.instance})
                    stopping.set()
                elif op in ('close-finish', 'close-requeue-self-archive'):
                    result = await finish_close(state, args, requeue=op == 'close-requeue-self-archive')
                    await write(writer,{'result':result,'instance':state.instance})
                elif op=='close-self-archive':
                    result = await start_self_archive(state, args)
                    await write(writer,{'result':result,'instance':state.instance})
                else:
                    result = await state.action_async(args)
                    await write(writer,{'result':result,'instance':state.instance})
            except (ValueError,KeyError,TypeError,OSError,asyncio.TimeoutError) as error:
                try:
                    await write(writer,{'error':str(error),'instance':state.instance})
                except (OSError,asyncio.TimeoutError):
                    pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass
                handlers.discard(asyncio.current_task())
                writers.discard(writer)
        server = await asyncio.start_unix_server(handle,path=str(path),limit=MAX_FRAME)
        os.chmod(path,0o600)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT,signal.SIGTERM):
            loop.add_signal_handler(sig,stopping.set)
        print(json.dumps({'ready':True,'socket':str(path),'instance':state.instance}),flush=True)
        await stopping.wait()
    finally:
        stopping.set()
        if server is not None:
            server.close()
        # Python 3.12.1+ waits for active clients in wait_closed(). Cancel
        # handlers and abort transports first, including stalled readers/writers,
        # then drain any admitted operation before releasing either store lock.
        active = list(handlers) + [task for task in (failure_observer, agy_failure_observer, retention_task,
                                                   dispatch_task, auto_delivery_task, close_turn_task)
                                   if task is not None]
        for writer in list(writers):
            writer.transport.abort()
        for task in active:
            task.cancel()

        async def close_resources():
            await asyncio.gather(*active, return_exceptions=True)
            if state is not None:
                await state.drain_mutations()
            if checkpoint_executor is not None:
                checkpoint_executor.shutdown()
            for collector in collectors:
                collector.stop()
            if server is not None:
                await server.wait_closed()
                path.unlink(missing_ok=True)
            if store is not None:
                store.close()
            lock.close()

        closing = asyncio.create_task(close_resources())
        interrupted = False
        while not closing.done():
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                interrupted = True
        closing.result()
        if interrupted:
            raise asyncio.CancelledError


def broker_response(line):
    if not line:
        raise BrokerResponseError('Broker disconnected; delivery outcome may be unknown')
    if len(line)>MAX_FRAME:
        raise BrokerResponseError('Broker frame exceeds limit')
    try:
        result = json.loads(line)
    except ValueError:
        raise BrokerResponseError('Broker sent an unreadable response') from None
    if not isinstance(result, dict):
        raise BrokerResponseError('Broker sent an invalid response')
    if 'error' in result:
        raise ValueError(result['error'])
    return result


def stream(path, args, timeout=None):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            sock.connect(str(Path(path).expanduser()))
        except OSError as error:
            raise BrokerConnectError(error) from error
        sock.sendall(wire(args))
        with sock.makefile('rb') as reader:
            while True:
                yield broker_response(reader.readline(MAX_FRAME+1))


def request(path, args, timeout=10, *, deadline=None):
    if deadline is not None:
        return timed_request(path, args, deadline)
    connection = stream(path,args,timeout)
    try:
        return next(connection)['result']
    finally:
        connection.close()


def timed_request(path, args, deadline):
    """Read one broker reply against an absolute monotonic deadline."""
    def limit(sock):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Broker request timed out')
        sock.settimeout(remaining)

    payload = wire(args)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        limit(sock)
        try:
            sock.connect(str(Path(path).expanduser()))
        except OSError as error:
            raise BrokerConnectError(error) from error
        limit(sock)
        sock.sendall(payload)
        line = bytearray()
        while len(line) <= MAX_FRAME:
            limit(sock)
            chunk = sock.recv(min(65536, MAX_FRAME + 1 - len(line)))
            if not chunk:
                raise BrokerResponseError('Broker disconnected; delivery outcome may be unknown')
            end = chunk.find(b'\n')
            if end >= 0:
                line.extend(chunk[:end+1])
                response = broker_response(line)
                if 'result' not in response:
                    raise BrokerResponseError('Broker reply has no result')
                return response['result']
            line.extend(chunk)
        raise BrokerResponseError('Broker frame exceeds limit')
