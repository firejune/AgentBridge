"""Subscription-limit sampling (issue #7; Antigravity #34, Claude #83). No model turn.

For Codex the collector reads `account/rateLimits/read` from a short-lived
`codex app-server --stdio`, then stops it; Antigravity and Claude are read as
described in their sections. It never starts a thread or a turn,
never sends to a session, and never stores account identifiers (Claude samples
carry only an opaque hash of theirs, #125). A failed read is recorded as unknown
(null values), never as 0%.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading

from new_session_policy import OPEN_LOCKS, load_policy
import sessions

DEFAULT_INTERVAL_MINUTES = 15
MIN_INTERVAL_MINUTES = 5
RETENTION_DAYS = 30
MAX_BYTES = 5 * 1024 * 1024
DEDUP_SECONDS = 3600
MAX_BACKOFF_SECONDS = 4 * 3600
# Unchanged values are re-recorded at least hourly, so an observation older
# than the de-duplication hour plus two default intervals is stale.
STALE_AFTER_SECONDS = DEDUP_SECONDS + 2 * DEFAULT_INTERVAL_MINUTES * 60
# A resets_at that moves by more than this is a new reset period.
RESET_TOLERANCE_SECONDS = 60
SOURCE = 'codex app-server account/rateLimits/read'
FIELDS = ('observed_at', 'provider', 'limit_id', 'slot', 'used_percent', 'window_mins',
          'resets_at', 'allowed', 'reset_credits', 'source', 'status', 'reason')
# The only app-server methods a collection cycle may send.
READ_METHODS = ('initialize', 'initialized', 'account/rateLimits/read')

# Reset events outlive the samples they were derived from.
EVENT_RETENTION_DAYS = 365
EVENT_MAX_BYTES = 1024 * 1024
EVENT_FIELDS = ('provider', 'limit_id', 'slot', 'kind', 'source', 'window_start', 'window_end',
                'used_before', 'used_after', 'resets_at_before', 'resets_at_after', 'note')
ANNOUNCEMENT_FIELDS = ('at', 'source', 'note')
# A reset seen within one default sampling interval of the due resets_at is the
# scheduled one; only a window that closes earlier than that is early.
SCHEDULE_TOLERANCE_SECONDS = DEFAULT_INTERVAL_MINUTES * 60
# Wider observation windows (broker down, long backoff) are listed but neither
# measure an interval nor anchor an estimate: their timing is too loose.
MAX_EVENT_WINDOW_SECONDS = 3 * 3600
MIN_INTERVALS = 3


def utc(moment):
    return moment.astimezone(timezone.utc).isoformat()


def parse_time(value):
    return datetime.fromisoformat(value)


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def normalize(result, observed):
    """Map one rateLimits response to records. Keeps original units; drops identities."""
    if not isinstance(result, dict):
        raise ValueError('rate limit response is not an object')
    buckets = result.get('rateLimitsByLimitId')
    if not isinstance(buckets, dict) or not buckets:
        single = result.get('rateLimits')
        if not isinstance(single, dict) or not isinstance(single.get('limitId'), str):
            raise ValueError('rate limit response has no buckets')
        buckets = {single['limitId']: single}
    allowed = result.get('ordinaryUsageAllowed')
    allowed = allowed if isinstance(allowed, bool) else None
    credits = result.get('rateLimitResetCredits')
    credits = number(credits.get('availableCount')) if isinstance(credits, dict) else None
    records = []
    for limit_id in sorted(buckets):
        bucket = buckets[limit_id]
        if not isinstance(bucket, dict) or not isinstance(limit_id, str):
            raise ValueError('rate limit bucket is not an object')
        for slot in ('primary', 'secondary'):
            window = bucket.get(slot)
            if window is None:
                continue
            if not isinstance(window, dict):
                raise ValueError('rate limit window is not an object')
            resets = number(window.get('resetsAt'))
            resets_at = utc(datetime.fromtimestamp(resets, timezone.utc)) if resets is not None else None
            status = 'stale' if resets_at is not None and parse_time(resets_at) <= observed else 'ok'
            records.append(dict(observed_at=utc(observed), provider='codex', limit_id=limit_id,
                                slot=slot, used_percent=number(window.get('usedPercent')),
                                window_mins=number(window.get('windowDurationMins')),
                                resets_at=resets_at, allowed=allowed, reset_credits=credits,
                                source=SOURCE, status=status, reason=None))
    if not records:
        raise ValueError('rate limit response has no windows')
    return records


def failed(observed, reason, provider='codex'):
    return dict(observed_at=utc(observed), provider=provider, limit_id=None, slot=None,
                used_percent=None, window_mins=None, resets_at=None, allowed=None,
                reset_credits=None, source=SOURCES[provider], status='failed', reason=reason)


# --- Antigravity (#34, #112) ---------------------------------------------------
# The language server exposes `RetrieveUserQuotaSummary`, returning both the
# weekly (7d) and 5-hour windows per model group (`gemini-weekly`, `gemini-5h`,
# `3p-weekly`, `3p-5h`). Collector reads send `{}` so the server's 5-minute
# in-memory cache is used; only an explicit `usage --refresh` sends
# `{"forceRefresh": true}`. `3p-*` buckets are stored as `partner-*`, while old
# `agy/gemini` and `agy/partner` records remain readable as history. Capacity
# risk (`AT RISK` / `holds until reset`) is judged on the weekly buckets only.
AGY_SOURCE = 'antigravity language_server RetrieveUserQuotaSummary'
AGY_FAMILIES = ('gemini', 'partner')
AGY_BUCKET_ORDER = {
    'gemini-weekly': 0,
    'gemini-5h': 1,
    'partner-weekly': 2,
    'partner-5h': 3,
    'gemini': 4,
    'partner': 5,
}


def agy_family(model_id):
    return 'gemini' if str(model_id).startswith('gemini') else 'partner'


def agy_bucket_id(bucket_id, window=None):
    raw = str(bucket_id).strip()
    if raw == '3p':
        raw = 'partner'
    elif raw.startswith('3p-'):
        raw = 'partner-' + raw[3:]
    if raw in AGY_FAMILIES and window in ('weekly', '5h'):
        raw = f'{raw}-{window}'
    return raw


def agy_family_of_bucket(limit_id):
    text = str(limit_id or '')
    for family in AGY_FAMILIES:
        if text == family or text.startswith((f'{family}-', f'{family}:')):
            return family
    return None


def is_agy_weekly(row):
    return row.get('provider') == 'agy' and (
        str(row.get('limit_id') or '').endswith('-weekly') or row.get('window_mins') == 10080
    )


def has_capacity_verdict(row):
    return row.get('provider') != 'agy' or is_agy_weekly(row)


def bucket_sort_key(limit_id, slot):
    return (AGY_BUCKET_ORDER.get(limit_id, 99), limit_id or '', slot or '')


def _agy_record(observed, limit_id, used, window_mins, resets_at):
    status = 'stale' if resets_at is not None and parse_time(resets_at) <= observed else 'ok'
    return dict(observed_at=utc(observed), provider='agy', limit_id=limit_id, slot='primary',
                used_percent=used, window_mins=window_mins, resets_at=resets_at, allowed=None,
                reset_credits=None, source=AGY_SOURCE, status=status, reason=None)


def _normalize_agy_summary(inner, observed):
    raw_buckets = []
    if isinstance(inner.get('groups'), list):
        for group in inner['groups']:
            if isinstance(group, dict) and isinstance(group.get('buckets'), list):
                raw_buckets.extend(group['buckets'])
    if isinstance(inner.get('buckets'), list):
        raw_buckets.extend(inner['buckets'])
    records = []
    seen_ids = set()
    families_with_5h = set()
    has_numeric = False
    for bucket in raw_buckets:
        if not isinstance(bucket, dict) or not isinstance(bucket.get('bucketId'), str):
            continue
        raw_id = bucket['bucketId'].strip()
        if not raw_id:
            continue
        window = bucket.get('window')
        limit_id = agy_bucket_id(raw_id, window)
        if window == 'weekly' or limit_id.endswith('-weekly'):
            window_mins = 10080
        elif window == '5h' or limit_id.endswith('-5h'):
            window_mins = 300
        else:
            window_mins = number(bucket.get('windowDurationMins'))
        fraction = number(bucket.get('remainingFraction'))
        resets = bucket.get('resetTime')
        resets_at = utc(parse_time(resets.replace('Z', '+00:00'))) if isinstance(resets, str) else None
        if fraction is None:
            if not limit_id.endswith('-weekly'):
                continue
            used = None
        else:
            used = round((1 - fraction) * 100, 4)
            has_numeric = True
        family = agy_family_of_bucket(limit_id)
        if family and window_mins == 300:
            families_with_5h.add(family)
        seen_ids.add(limit_id)
        records.append(_agy_record(observed, limit_id, used, window_mins, resets_at))
    if not has_numeric:
        raise ValueError('no bucket reports remainingFraction')
    for family in sorted(families_with_5h):
        weekly_id = f'{family}-weekly'
        if weekly_id not in seen_ids:
            records.append(_agy_record(observed, weekly_id, None, 10080, None))
    records.sort(key=lambda r: bucket_sort_key(r['limit_id'], r['slot']))
    return records


def normalize_agy(result, observed):
    if not isinstance(result, dict):
        raise ValueError('quota response is not an object')
    inner = result.get('response') if isinstance(result.get('response'), dict) else result
    if isinstance(inner.get('groups'), list) or isinstance(inner.get('buckets'), list):
        return _normalize_agy_summary(inner, observed)
    configs = result.get('clientModelConfigs')
    if not isinstance(configs, list):
        raise ValueError('quota response has no groups, buckets or clientModelConfigs')
    families = {}
    for config in configs:
        quota = config.get('quotaInfo') if isinstance(config, dict) else None
        if not isinstance(quota, dict) or not isinstance(config.get('modelId'), str):
            continue
        fraction = number(quota.get('remainingFraction'))
        if fraction is None:
            continue  # A model without a reading says nothing about its family.
        resets = quota.get('resetTime')
        resets_at = utc(parse_time(resets.replace('Z', '+00:00'))) if isinstance(resets, str) else None
        families.setdefault(agy_family(config['modelId']), []).append((config['modelId'], fraction, resets_at))
    if not families:
        raise ValueError('no model reports quotaInfo')
    records = []
    for family in sorted(families):
        # clientModelConfigs carries only the 5h window; weekly is unknown (never 0% or 100%).
        records.append(_agy_record(observed, f'{family}-weekly', None, 10080, None))
        models = families[family]
        values = {(fraction, resets_at) for _, fraction, resets_at in models}
        groups = ([(f'{family}-5h', *values.pop())] if len(values) == 1
                  else [(f'{family}-5h:{model}', fraction, resets_at) for model, fraction, resets_at in sorted(models)])
        for limit_id, fraction, resets_at in groups:
            used = None if fraction is None else round((1 - fraction) * 100, 4)
            records.append(_agy_record(observed, limit_id, used, 300, resets_at))
    records.sort(key=lambda r: bucket_sort_key(r['limit_id'], r['slot']))
    return records


def read_agy(timeout=10, refresh=False):
    """One read-only RPC on whichever Antigravity language server is running."""
    import agy_live  # local: keeps Codex-only use free of the Antigravity module
    servers = agy_live.discover_servers(timeout=timeout)
    live = [s for s in servers if not s.get('orphaned')]
    server = (live or servers)[0]
    payload = {'forceRefresh': True} if refresh else {}
    return agy_live.rpc_call(server['url'], server['csrf'], 'RetrieveUserQuotaSummary', payload, timeout=timeout)


def refresh_agy(state_dir, timeout=10, now=None):
    """Explicit one-shot Antigravity sample with forceRefresh; never called by Collector."""
    directory = Path(state_dir).expanduser() / 'usage'
    store = UsageStore(directory, provider='agy')
    events = EventStore(directory, provider='agy')
    clock = (lambda: now) if now is not None else (lambda: datetime.now(timezone.utc))
    return sample(store, lambda: read_agy(timeout=timeout, refresh=True), clock, events)


# --- Claude (#83) ----------------------------------------------------------------
# Two accounts can share one machine: Claude Desktop and the Claude Code login
# that the IDE extension and terminal CLI use. Neither read starts a model turn.
# Desktop keeps its own 15-minute history of plan usage (`fh` = 5h %, `sd` = 7d %)
# with no reset times. The Claude Code login is read live from the usage endpoint
# the CLI's /usage calls, with the login's access token read per call from the
# Keychain and never stored, logged or refreshed (a refresh would rotate the CLI's
# refresh token). Without the token, or when the call fails, the CLI's own cache in
# ~/.claude.json is used; the CLI writes it only at session start or on /usage, and
# only for its login account. Each surface is one limit_id; samples keep the time
# their source measured them, not the time they were read.
CLAUDE_SOURCES = dict(desktop='claude desktop plan-usage-history.json',
                      ide='claude code /api/oauth/usage', ide_cache='claude code ~/.claude.json cache')
CLAUDE_SOURCE = 'claude desktop history + claude code usage'
CLAUDE_USAGE_URL = 'https://api.anthropic.com/api/oauth/usage'
CLAUDE_KEYCHAIN_SERVICE = 'Claude Code-credentials'
CLAUDE_DESKTOP_DIR = Path('~/Library/Application Support/Claude')
CLAUDE_DESKTOP_SLOTS = (('fh', 'primary', 300), ('sd', 'secondary', 10080))
# Desktop history is backfilled this far so a first read already has a burn rate.
CLAUDE_BACKFILL = timedelta(hours=3)
TOKEN_MARGIN_SECONDS = 60
# Issue #125: the Claude login can switch accounts, and a bucket's history must
# never blend two of them. Each Claude sample carries `account`, a one-way hash
# of the identifier its source already reports (Desktop's `org`, the Claude Code
# login's `accountUuid`); the identifier itself is never stored or printed.
CLAUDE_ACCOUNT_SALT = 'agent-bridge usage account v1'
CLAUDE_FIELDS = FIELDS + ('account',)
CLAUDE_CALLER_ENV = 'CLAUDE_CODE_SESSION_ID'
CLAUDE_CALLER_WARNING = ('warning: you are a Claude session; read your own Claude limits from the app '
                         '(get_usage). Bridge Claude figures may lag or mix accounts.')


def account_key(identifier):
    """An opaque, stable key for an account identifier; None when there is none."""
    if not isinstance(identifier, str) or not identifier:
        return None
    return hashlib.sha256(f'{CLAUDE_ACCOUNT_SALT}\0{identifier}'.encode()).hexdigest()[:16]


def claude_login(config_path=None):
    """The Claude Code login's account key from its config, or None."""
    try:
        config = json.loads(Path(config_path or claude_config_path()).read_text())
        return account_key((config.get('oauthAccount') or {}).get('accountUuid'))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def claude_caller_warning(summary, provider, env=None):
    """The one line a Claude Code caller sees before Claude buckets (#125), or None."""
    env = os.environ if env is None else env
    if not env.get(CLAUDE_CALLER_ENV):
        return None
    if claude_report_fresh(summary):
        return None  # A session reported its own get_usage reading within the hour (#264).
    shown = provider == 'claude' or any(row.get('provider') == 'claude' for row in summary.get('buckets', []))
    return CLAUDE_CALLER_WARNING if shown else None


# Issue #264: a Claude session hands over the `plan` of its own `get_usage` reading.
# None of the readers above sees the login a Desktop session runs under (its token
# never reaches the session, and Desktop's history skips some organizations), so the
# account of the newest report is taken as the current Claude login. Reports are not
# polled; a session sends one when it has read its usage anyway.
CLAUDE_REPORT_ID = 'session'
CLAUDE_REPORT_SOURCE = 'claude desktop get_usage (session report)'
# The seat, not the org: Team limits are per member, and claude/ide rows already
# hash accountUuid, so the same login keeps one key across surfaces.
CLAUDE_REPORT_ACCOUNT_ENVS = ('CLAUDE_CODE_ACCOUNT_UUID', 'CLAUDE_CODE_ORGANIZATION_UUID')
CLAUDE_REPORT_FRESH_SECONDS = 3600
CLAUDE_REPORT_LABELS = {'5-hour limit': ('primary', 300), 'Weekly · all models': ('secondary', 10080)}
CLAUDE_REPORT_MODEL = re.compile(r'Weekly · (\S(?:.*\S)?)')


def claude_report_slot(label):
    """(slot, window minutes) for a get_usage window label; None for a label we do not know."""
    if label in CLAUDE_REPORT_LABELS:
        return CLAUDE_REPORT_LABELS[label]
    match = CLAUDE_REPORT_MODEL.fullmatch(label)
    return (f'weekly:{match[1]}', 10080) if match else None


def normalize_claude_report(payload, observed, account):
    """Records for one get_usage `plan` (or the whole result); refuses anything it cannot vouch for."""
    if isinstance(payload, dict) and isinstance(payload.get('plan'), dict):
        payload = payload['plan']  # The whole get_usage result: only its plan is a reading.
    if not isinstance(payload, dict):
        raise ValueError('report is not a get_usage plan object')
    if payload.get('status') != 'ok':
        raise ValueError('get_usage status is not "ok"; nothing recorded')
    windows = payload.get('windows')
    if not isinstance(windows, list):
        raise ValueError('get_usage plan has no windows list')
    records, seen = [], set()
    for index, window in enumerate(windows):
        if not isinstance(window, dict) or not isinstance(window.get('label'), str):
            raise ValueError(f'window {index} has no label')
        slot = claude_report_slot(window['label'])
        if slot is None:
            continue  # Unknown labels are skipped, never guessed into a bucket.
        used = window.get('percentUsed')
        if isinstance(used, bool) or number(used) is None or not 0 <= used <= 100:
            raise ValueError(f'window {index}: percentUsed must be a number from 0 to 100')
        resets = window.get('resetsAt')
        try:
            resets_at = None if resets is None else claude_time(resets)
        except ValueError:
            resets_at = None
        if resets is not None and resets_at is None:
            raise ValueError(f'window {index}: resetsAt must be an ISO 8601 time')
        if slot[0] in seen:
            raise ValueError(f'window {index}: label repeats an earlier window')
        seen.add(slot[0])
        records.append(claude_record(observed, CLAUDE_REPORT_ID, slot[0], used, slot[1], resets_at,
                                     CLAUDE_REPORT_SOURCE, account=account))
    if not records:
        raise ValueError('get_usage plan has no known window')
    return records


def report_claude(state_dir, payload, env=None, now=None):
    """Record a Claude session's get_usage reading; returns a receipt without identifiers."""
    env = os.environ if env is None else env
    if not env.get(CLAUDE_CALLER_ENV):
        raise ValueError(f'--report-claude is accepted only from a Claude Code session ({CLAUDE_CALLER_ENV} unset)')
    account = next((account_key(env.get(name)) for name in CLAUDE_REPORT_ACCOUNT_ENVS if env.get(name)), None)
    if account is None:
        raise ValueError('the session environment names no Claude organization or account; nothing recorded')
    now = now or datetime.now(timezone.utc)
    records = normalize_claude_report(payload, now, account)
    store = UsageStore(Path(state_dir).expanduser() / 'usage', provider='claude')
    if store.append(records, now):
        EventStore(store.directory, provider='claude').merge(detect(store.load()), now)
    return dict(recorded=len(records), observed_at=utc(now), source=CLAUDE_REPORT_SOURCE,
                windows=[dict(limit_id=r['limit_id'], slot=r['slot'], used_percent=r['used_percent'],
                              resets_at=r['resets_at']) for r in records])


def mark_open_lock(summary, state_dir):
    """Say on the Claude Code login's rows whether the owner locked opening new IDE sessions (#405).

    `open_locked` is None when the policy file cannot be read: --new refuses then, too.
    """
    try:
        locked = 'claude/ide' in load_policy(state_dir)[OPEN_LOCKS]
    except (OSError, ValueError):
        locked = None
    for row in summary['buckets']:
        if row['limit_id'] == 'ide':
            row['open_locked'] = locked


def open_lock_text(row):
    """The lock stops only new sessions, so it never changes a score or rank."""
    return {True: 'LOCKED for new sessions',
            None: 'lock unknown (policy.json unreadable)'}.get(row.get('open_locked', False))


def claude_current(summary, records, now):
    """Show only the current Claude login's buckets: the account of the newest session report (#264).

    With no report, the summary is unchanged. Buckets whose latest read saw another
    account are dropped and counted, so a figure of another login never reads as ours.
    A report past CLAUDE_REPORT_FRESH_SECONDS no longer says which login is current:
    nothing is hidden or marked then, or an old report would hide live figures (#386).
    `claude_ide` keeps the Claude Code login's rows for recommend(), hidden or not (#391):
    only the account its latest read saw, so two logins' windows never make one score.
    """
    latest, ide_account = {}, None
    for item in records:  # Store order is read order, as in current_account().
        if item['status'] != 'failed':
            latest[item['limit_id'], item['slot']] = item.get('account')
            if item['limit_id'] == 'ide':
                ide_account = item.get('account')
    ide = {row['slot']: row for row in summary['buckets']
           if row['limit_id'] == 'ide' and latest.get(('ide', row['slot'])) == ide_account}
    if ide:
        summary['claude_ide'] = ide
    reports = [r for r in records if r.get('source') == CLAUDE_REPORT_SOURCE and r['status'] != 'failed']
    if not reports:
        return summary
    newest = max(reports, key=lambda r: r['observed_at'])
    age = (now - parse_time(newest['observed_at'])).total_seconds()
    summary['claude_report'] = dict(observed_at=newest['observed_at'], age_seconds=age,
                                    fresh=age <= CLAUDE_REPORT_FRESH_SECONDS, hidden=[])
    if not summary['claude_report']['fresh']:
        return summary
    shown, hidden = [], summary['claude_report']['hidden']
    for row in summary['buckets']:
        if latest.get((row['limit_id'], row['slot'])) == newest['account']:
            shown.append(dict(row, current=True))
        else:
            hidden.append(dict(limit_id=row['limit_id'], slot=row['slot']))
    if ide and ide_account == newest['account']:
        del summary['claude_ide']  # One login has one limit: the session report already ranks it.
    shown.sort(key=lambda row: row['limit_id'] != CLAUDE_REPORT_ID)  # Stable: the report's rows first.
    summary['buckets'] = shown
    return summary


def claude_report_fresh(summary):
    reports = [summary] + list(summary.get('summaries') or [])
    return any((item.get('claude_report') or {}).get('fresh') for item in reports)


def format_claude_report(report):
    when = f"{local(report['observed_at'])}, {span(report['age_seconds'])} ago"
    if not report['fresh']:
        return [f'claude: current login unknown; latest session report is older than 1h ({when}), every login is shown']
    lines = [f'claude: current login = latest session report ({when})']
    if report['hidden']:
        count = len(report['hidden'])
        lines.append(f"claude: {count} bucket{'s' if count > 1 else ''} of another account hidden "
                     '(--json lists them under claude_report.hidden)')
    return lines


def claude_config_path():
    base = os.environ.get('CLAUDE_CONFIG_DIR')
    return Path(base).expanduser() / '.claude.json' if base else Path('~/.claude.json').expanduser()


def claude_token(now):
    """The Claude Code login's access token, or None. Never refreshed."""
    if os.environ.get('CLAUDE_CONFIG_DIR'):
        return None  # A custom config dir uses a differently named Keychain item.
    if sys.platform == 'darwin':
        found = subprocess.run(['security', 'find-generic-password', '-s', CLAUDE_KEYCHAIN_SERVICE, '-w'],
                               capture_output=True, text=True, timeout=10)
        if found.returncode:
            return None
        raw = found.stdout
    else:
        path = Path('~/.claude/.credentials.json').expanduser()
        if not path.exists():
            return None
        raw = path.read_text()
    oauth = json.loads(raw).get('claudeAiOauth') or {}
    token, expires = oauth.get('accessToken'), number(oauth.get('expiresAt'))
    if not isinstance(token, str) or expires is None or expires / 1000 <= now.timestamp() + TOKEN_MARGIN_SECONDS:
        return None
    return token


def claude_live(token, timeout=10):
    import urllib.request
    request = urllib.request.Request(CLAUDE_USAGE_URL, headers={
        'Authorization': f'Bearer {token}', 'anthropic-beta': 'oauth-2025-04-20', 'User-Agent': 'agent-bridge'})
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return json.load(reply)


def read_claude(live=True, desktop_dir=None, config_path=None, token=claude_token, fetch=claude_live, clock=None):
    """Raw per-surface readings; a surface that cannot be read carries its error category."""
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    result = {}
    path = Path(desktop_dir or CLAUDE_DESKTOP_DIR).expanduser() / 'plan-usage-history.json'
    try:
        result['desktop'] = json.loads(path.read_text())
    except FileNotFoundError:
        result['desktop'] = dict(error='desktop history not found')
    except (OSError, ValueError):
        result['desktop'] = dict(error='desktop history unreadable')
    if live:
        try:
            found = token(now)
            if found:
                result['ide'] = dict(observed=utc(now), utilization=fetch(found), source=CLAUDE_SOURCES['ide'],
                                     account=claude_login(config_path))
        except Exception as error:  # noqa: BLE001 - the token or reply must never reach a log.
            result['ide_live_error'] = claude_failure(error)
    if 'ide' not in result:
        try:
            config = json.loads(Path(config_path or claude_config_path()).read_text())
            cache = config.get('cachedUsageUtilization') or {}
            login = (config.get('oauthAccount') or {}).get('accountUuid')
            if not cache or cache.get('accountUuid') != login or number(cache.get('fetchedAtMs')) is None:
                raise ValueError('no usage cache for the Claude Code login')
            observed = datetime.fromtimestamp(cache['fetchedAtMs'] / 1000, timezone.utc)
            result['ide'] = dict(observed=utc(observed), utilization=cache.get('utilization'),
                                 source=CLAUDE_SOURCES['ide_cache'], account=account_key(login))
        except FileNotFoundError:
            result['ide'] = dict(error=result.get('ide_live_error') or 'claude code config not found')
        except ValueError as error:
            reason = str(error) if str(error) == 'no usage cache for the Claude Code login' else 'invalid claude code config'
            result['ide'] = dict(error=result.get('ide_live_error') or reason)
        except (OSError, TypeError):
            result['ide'] = dict(error=result.get('ide_live_error') or 'invalid claude code config')
    return result


def claude_failure(error):
    import urllib.error
    if isinstance(error, urllib.error.HTTPError):
        return f'http {error.code}'
    if isinstance(error, (urllib.error.URLError, OSError)) and not isinstance(error, FileNotFoundError):
        return 'usage endpoint unavailable'
    if isinstance(error, FileNotFoundError):
        return 'claude code config not found'
    if isinstance(error, subprocess.TimeoutExpired) or 'timed out' in str(error):
        return 'timeout'
    return 'invalid or failed response'


def claude_record(observed, limit_id, slot, used, window, resets_at, source, allowed=None, account=None):
    status = 'stale' if resets_at is not None and parse_time(resets_at) <= observed else 'ok'
    return dict(observed_at=utc(observed), provider='claude', limit_id=limit_id, slot=slot,
                used_percent=used, window_mins=window, resets_at=resets_at, allowed=allowed,
                reset_credits=None, source=source, status=status, reason=None, account=account)


def claude_time(value):
    return utc(parse_time(value.replace('Z', '+00:00'))) if isinstance(value, str) else None


def normalize_claude_desktop(history, now):
    samples = history.get('samples') if isinstance(history, dict) else None
    if not isinstance(samples, list):
        raise ValueError('desktop history has no samples')
    samples = [s for s in samples if isinstance(s, dict) and number(s.get('t')) is not None
               and isinstance(s.get('u'), dict)]
    if not samples:
        raise ValueError('desktop history is empty')
    samples.sort(key=lambda s: s['t'])
    org = samples[-1].get('org')  # The account Desktop is signed in to now; stored only as a hash.
    account = account_key(org)
    cutoff = now - CLAUDE_BACKFILL
    records = []
    for item in samples:
        observed = datetime.fromtimestamp(item['t'] / 1000, timezone.utc)
        if item.get('org') != org or observed < cutoff or observed > now + timedelta(minutes=5):
            continue
        for key, slot, window in CLAUDE_DESKTOP_SLOTS:
            used = number(item['u'].get(key))
            if used is not None:  # A missing field is unknown, never 0.
                records.append(claude_record(observed, 'desktop', slot, used, window, None,
                                             CLAUDE_SOURCES['desktop'], account=account))
    if not records:
        raise ValueError('no recent desktop sample')
    return records


def normalize_claude_ide(reading):
    utilization = reading.get('utilization')
    if not isinstance(utilization, dict):
        raise ValueError('claude code usage has no utilization')
    observed, source, account = parse_time(reading['observed']), reading['source'], reading.get('account')
    records = []
    for key, slot, window in (('five_hour', 'primary', 300), ('seven_day', 'secondary', 10080)):
        bucket = utilization.get(key)
        if isinstance(bucket, dict) and number(bucket.get('utilization')) is not None:
            allowed = False if bucket.get('locked_reason') else None
            records.append(claude_record(observed, 'ide', slot, bucket['utilization'], window,
                                         claude_time(bucket.get('resets_at')), source, allowed, account))
    for limit in utilization.get('limits') or []:
        if not isinstance(limit, dict) or limit.get('kind') != 'weekly_scoped':
            continue
        model = ((limit.get('scope') or {}).get('model') or {}).get('display_name')
        if isinstance(model, str) and number(limit.get('percent')) is not None:
            records.append(claude_record(observed, 'ide', f'weekly:{model}', limit['percent'], 10080,
                                         claude_time(limit.get('resets_at')), source, account=account))
    if not records:
        raise ValueError('claude code usage has no windows')
    return records


def normalize_claude(result, observed):
    """Records for every surface that read; a surface that failed is its own failed record."""
    if not isinstance(result, dict):
        raise ValueError('claude usage reading is not an object')
    records, failures = [], []
    for surface, normalizer in (('desktop', lambda r: normalize_claude_desktop(r, observed)),
                                ('ide', normalize_claude_ide)):
        reading = result.get(surface)
        try:
            if not isinstance(reading, dict) or 'error' in reading:
                raise ValueError((reading or {}).get('error') or f'{surface} not read')
            records += normalizer(reading)
        except ValueError as error:  # Our own fixed categories; never payload text.
            failures.append((surface, str(error)))
        except (KeyError, TypeError, OverflowError):
            failures.append((surface, 'invalid or failed response'))
    if not records:
        raise ValueError('; '.join(f'{s}: {r}' for s, r in failures))
    for surface, reason in failures:
        records.append(dict(failed(observed, reason, 'claude'), limit_id=surface))
    return records



SOURCES = {'codex': SOURCE, 'agy': AGY_SOURCE, 'claude': CLAUDE_SOURCE}


def read_codex(executable='codex', timeout=10):
    """One read-only RPC on a private app-server; the process is stopped on exit."""
    with sessions.CodexClient(executable, mode='saved', timeout=timeout) as client:
        return client.call('account/rateLimits/read', {})


def series(item):
    """One bucket of one account: samples of two accounts never compare (#125)."""
    return item['limit_id'], item['slot'], item.get('account')


def current_account(items):
    """A bucket's samples from the account its latest read saw (#125), oldest first.

    `items` are in store order, which is read order: the last one came from the
    newest read, even when its source time is older (a switched account's backfill).
    Samples of any other account, including older ones that recorded no account,
    are dropped rather than blended into the burn rate and risk. Providers that
    record no account are unchanged: every sample shares the key None.
    """
    account = items[-1].get('account')
    return sorted((item for item in items if item.get('account') == account), key=lambda r: r['observed_at'])


class UsageStore:
    """Bounded, owner-private JSONL history; every write replaces the file atomically."""
    name, fields, key = '{provider}.jsonl', FIELDS, 'observed_at'

    def __init__(self, directory, retention_days=RETENTION_DAYS, max_bytes=MAX_BYTES, provider='codex'):
        self.provider = provider
        if provider == 'claude' and self.fields is FIELDS:
            self.fields = CLAUDE_FIELDS  # Samples only; events and announcements keep their shape.
        self.name = self.name.format(provider=provider)
        self.directory = Path(directory).expanduser().absolute()
        self.path = self.directory / self.name
        self.retention = timedelta(days=retention_days)
        self.max_bytes = max_bytes

    def private(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise ValueError('Usage state directory must be owner-private (0700)')

    def load(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return []
        with os.fdopen(fd, 'r', encoding='utf-8') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError('Usage history must be an owner-private regular file')
            records = []
            for line in source:
                try:
                    item = json.loads(line)
                    parse_time(item[self.key])
                    records.append({field: item.get(field) for field in self.fields})
                except (ValueError, KeyError, TypeError):
                    # Dropped on the next write. Never echo the line itself.
                    print(json.dumps(dict(usage_drop=self.provider, reason='invalid history line')),
                          file=sys.stderr, flush=True)
            return records

    def bound(self, records, now):
        cutoff = now - self.retention
        records = [item for item in records if parse_time(item[self.key]) >= cutoff]
        lines = [json.dumps(item, ensure_ascii=False) + '\n' for item in records]
        size = sum(len(line.encode()) for line in lines)
        start = 0
        while start < len(lines) and size > self.max_bytes:
            size -= len(lines[start].encode())
            start += 1
        return records[start:], ''.join(lines[start:]).encode()

    def save(self, records, now):
        self.private()
        records, data = self.bound(records, now)
        name = None
        try:
            fd, name = tempfile.mkstemp(prefix='.' + self.name.split('.')[0] + '-', dir=self.directory)
            with os.fdopen(fd, 'wb') as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, self.path)
            name = None
        finally:
            if name is not None:
                Path(name).unlink(missing_ok=True)
        return records

    def append(self, new, now):
        """Add samples, skipping any equal to its bucket's last one within the hour."""
        records = self.load()
        last, read_by = {}, {}
        for item in records:
            last[series(item)] = item
            read_by[item['limit_id'], item['slot']] = item.get('account')  # store order = read order
        # A read whose account differs from the bucket's last stored read is an account
        # switch (#125): its newest sample is kept even when dedup would drop it, so
        # current_account() follows A -> B -> A although A's reading did not change.
        switch = {}
        for item in new:
            bucket = item['limit_id'], item['slot']
            if (item.get('provider') == 'claude' and bucket in read_by
                    and item.get('account') != read_by[bucket]
                    and (bucket not in switch or item['observed_at'] > switch[bucket]['observed_at'])):
                switch[bucket] = item
        kept = []
        for item in new:
            previous = last.get(series(item))
            if switch.get((item['limit_id'], item['slot'])) is item:
                kept.append(item)
                last[series(item)] = item if previous is None or item['observed_at'] >= previous['observed_at'] else previous
                continue
            if (item.get('provider') == 'claude' and previous is not None
                    and parse_time(item['observed_at']) <= parse_time(previous['observed_at'])):
                continue  # Claude sources carry their own time: an older or equal sample says nothing new.
            same_window = (same_reset(previous['resets_at'], item['resets_at'])
                           or (item.get('provider') == 'agy'
                               and previous['used_percent'] == 0
                               and item['used_percent'] == 0)) if previous is not None else False
            same = previous is not None and same_window and all(
                previous[field] == item[field] for field in (
                    'used_percent', 'window_mins', 'allowed', 'reset_credits', 'status'))
            if (same and item.get('source') != CLAUDE_REPORT_SOURCE  # A report is its own freshness (#264).
                    and (now - parse_time(previous['observed_at'])).total_seconds() < DEDUP_SECONDS):
                continue
            kept.append(item)
            last[series(item)] = item
        if kept or len(self.bound(records, now)[0]) != len(records):
            self.save(records + kept, now)
        return kept


class EventStore(UsageStore):
    """Reset events derived from the samples, kept for a year and de-duplicated by window."""
    name, fields, key = '{provider}-events.jsonl', EVENT_FIELDS, 'window_end'

    def __init__(self, directory, retention_days=EVENT_RETENTION_DAYS, max_bytes=EVENT_MAX_BYTES, provider='codex'):
        super().__init__(directory, retention_days, max_bytes, provider)

    def merge(self, events, now):
        """Add events whose (bucket, window) is new; written only when something is added."""
        records = self.load()
        known = {event_key(item) for item in records}
        kept = [item for item in events if event_key(item) not in known]
        for item in kept:
            known.add(event_key(item))
        if kept:
            self.save(sorted(records + kept, key=lambda r: (r['window_end'], r['window_start'])), now)
        return kept


class AnnouncementStore(UsageStore):
    """External promo-reset announcements, written only by `usage --seed-announcements`."""
    name, fields, key = 'codex-announcements.jsonl', ANNOUNCEMENT_FIELDS, 'at'

    def __init__(self, directory, retention_days=EVENT_RETENTION_DAYS, max_bytes=EVENT_MAX_BYTES):
        super().__init__(directory, retention_days, max_bytes)

    def seed(self, path, now):
        """Merge announcements from a JSONL file; `at` needs an explicit UTC offset."""
        new = []
        for number_, line in enumerate(Path(path).expanduser().read_text(encoding='utf-8').splitlines(), 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                at = parse_time(item['at'])
            except (ValueError, KeyError, TypeError) as error:
                raise ValueError(f'announcement line {number_}: needs an ISO 8601 "at"') from error
            if at.utcoffset() is None:
                raise ValueError(f'announcement line {number_}: "at" has no UTC offset')
            if item.get('source', 'announcement') != 'announcement':
                raise ValueError(f'announcement line {number_}: source must be "announcement"')
            note = item.get('note')
            new.append(dict(at=utc(at), source='announcement', note=note if isinstance(note, str) else None))
        records = self.load()
        known = {parse_time(item['at']) for item in records}
        kept = []
        for item in new:
            if parse_time(item['at']) not in known:
                known.add(parse_time(item['at']))
                kept.append(item)
        if kept:
            self.save(sorted(records + kept, key=lambda r: r['at']), now)
        return kept


def event_key(event):
    return (event['source'], event['limit_id'], event['slot'], event['window_start'], event['window_end'])


def classify(before, after):
    """scheduled / early / unknown from the due time the earlier sample reported."""
    if before['resets_at'] is None:
        return 'unknown'
    closes = parse_time(after['observed_at'])
    due = parse_time(before['resets_at'])
    return 'early' if (due - closes).total_seconds() > SCHEDULE_TOLERANCE_SECONDS else 'scheduled'


def detect(records):
    """Reset events between consecutive successful samples of each bucket. Reads only."""
    buckets = {}
    for item in records:
        if item['status'] != 'failed' and item['used_percent'] is not None:
            buckets.setdefault(series(item), []).append(item)
    events = []
    for (limit_id, slot, _), items in sorted(buckets.items(),
                                             key=lambda entry: (bucket_sort_key(*entry[0][:2]), entry[0][2] or '')):
        items.sort(key=lambda r: r['observed_at'])
        for before, after in zip(items, items[1:]):
            if is_reset(before, after):
                events.append(dict(provider=before['provider'], limit_id=limit_id, slot=slot,
                                   kind=classify(before, after), source='observed',
                                   window_start=before['observed_at'], window_end=after['observed_at'],
                                   used_before=before['used_percent'], used_after=after['used_percent'],
                                   resets_at_before=before['resets_at'], resets_at_after=after['resets_at'],
                                   note=None))
    return events


def announced(announcements):
    """Announcements as account-wide early events: a point window, no bucket."""
    return [dict(provider='codex', limit_id=None, slot=None, kind='early', source='announcement',
                 window_start=item['at'], window_end=item['at'], used_before=None, used_after=None,
                 resets_at_before=None, resets_at_after=None, note=item['note'])
            for item in announcements]


def same_reset(before, after):
    # The server's resetsAt drifts by a second between reads; that is not a new value.
    if before is None or after is None:
        return before == after
    return abs((parse_time(after) - parse_time(before)).total_seconds()) <= RESET_TOLERANCE_SECONDS


def failure_reason(error):
    # Exception text can carry app-server stderr or account payloads: keep a category only.
    if 'timed out' in str(error):
        return 'timeout'
    if isinstance(error, FileNotFoundError):
        return 'codex executable not found'
    if isinstance(error, OSError):
        return 'app-server unavailable'
    return 'invalid or failed response'


def sample(store, reader, clock, events=None, normalizer=None):
    now = clock()
    try:
        records = (normalizer or NORMALIZERS[store.provider])(reader(), now)
    except (ValueError, OSError, KeyError, TypeError, OverflowError,
            subprocess.TimeoutExpired) as error:
        # normalize_claude raises only its own per-surface categories.
        reason = (str(error) if store.provider == 'claude' and type(error) is ValueError
                  else failure_reason(error))
        records = [failed(now, reason, store.provider)]
    if store.append(records, now) and events is not None:
        # Derived from the history alone, so events survive the samples' 30 days.
        events.merge(detect(store.load()), now)
    return records


class Collector:
    """Broker-resident daemon thread. Owns no session, route or message state."""
    def __init__(self, store, interval_minutes=DEFAULT_INTERVAL_MINUTES, executable='codex',
                 reader=None, clock=None, claude_live=True):
        if interval_minutes < MIN_INTERVAL_MINUTES:
            raise ValueError(f'Usage interval must be at least {MIN_INTERVAL_MINUTES} minutes')
        self.store, self.interval = store, interval_minutes * 60
        self.events = EventStore(store.directory, provider=store.provider)
        self.reader = reader or dict(agy=read_agy, claude=lambda: read_claude(live=claude_live)).get(
            store.provider, lambda: read_codex(executable))
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.failures = 0
        self.short_used, self.moved_at = {}, None
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self.run, name=f'usage-collector-{store.provider}', daemon=True)

    def delay(self):
        if not self.failures:
            # A burst can empty a 5-hour window between two default reads (#393).
            busy = self.moved_at is not None and self.clock() - self.moved_at < PACE_SINCE
            return min(self.interval, MIN_INTERVAL_MINUTES * 60) if busy else self.interval
        return min(self.interval * 2 ** min(self.failures, 8), max(self.interval, MAX_BACKOFF_SECONDS))

    def cycle(self):
        try:
            records = sample(self.store, self.reader, self.clock, self.events)
        except Exception as error:  # noqa: BLE001 - the thread must outlive any one cycle.
            # Storage failures never stop the broker; report without paths or payloads.
            print(json.dumps(dict(usage_sample=self.store.provider, status='store_failed',
                                  reason=type(error).__name__)), file=sys.stderr, flush=True)
            self.failures += 1
            return
        self.failures = self.failures + 1 if records[0]['status'] == 'failed' else 0
        if self.store.provider == 'agy' and not self.failures:  # A local read; the others ask a remote service.
            used = {r['limit_id']: r['used_percent'] for r in records
                    if is_short_window(r) and r['used_percent'] is not None}
            if any(value > self.short_used.get(key, value) for key, value in used.items()):
                self.moved_at = parse_time(records[0]['observed_at'])
            self.short_used = used

    def run(self):
        while not self.stopping.is_set():
            self.cycle()
            self.stopping.wait(self.delay())

    def start(self):
        self.thread.start()
        return self

    def stop(self, timeout=1):
        # Never hold broker shutdown for a read in flight; the thread is a daemon.
        self.stopping.set()
        if self.thread.is_alive():
            self.thread.join(timeout)


# --- query -------------------------------------------------------------------

def parse_since(value):
    match = re.fullmatch(r'([1-9][0-9]*)([mhd])', value or '')
    if not match:
        raise ValueError('--since takes a duration such as 90m, 6h or 2d')
    return timedelta(**{dict(m='minutes', h='hours', d='days')[match[2]]: int(match[1])})


def is_reset(before, after):
    if before.get('provider') == 'agy':
        # Antigravity reports a rolling `now + 5h` resetTime while used_percent == 0,
        # and active fractions jitter slightly within the same resetTime window.
        return (bool(before['used_percent'])
                and after['used_percent'] < before['used_percent']
                and not same_reset(before['resets_at'], after['resets_at']))
    if after['used_percent'] < before['used_percent']:
        return True
    if before.get('provider') == 'claude' and before['used_percent'] == 0 and before['resets_at'] is None:
        return False  # An idle Claude 5h window has no reset time; its first use only opens one.
    if before['resets_at'] is None or after['resets_at'] is None:
        return before['resets_at'] != after['resets_at']
    moved = abs((parse_time(after['resets_at']) - parse_time(before['resets_at'])).total_seconds())
    return moved > RESET_TOLERANCE_SECONDS


def summarize(records, now, since):
    """Per bucket: latest values, freshness, resets and the burn rate inside one period."""
    cutoff = now - since
    failures = [r for r in records if r['status'] == 'failed']
    latest_failure = max((parse_time(r['observed_at']) for r in failures), default=None)
    buckets = {}
    for item in records:
        if item['status'] != 'failed':
            buckets.setdefault((item['limit_id'], item['slot']), []).append(item)
    rows = []
    for (limit_id, slot), items in sorted(buckets.items(), key=lambda entry: bucket_sort_key(*entry[0])):
        items = current_account(items)
        last = items[-1]
        observed = parse_time(last['observed_at'])
        age = (now - observed).total_seconds()
        # A failure names its limit_id when only that surface failed (Claude); None is all.
        # A session report is not read by the collector, so a collector failure
        # (all surfaces, None) never makes a fresh report look failed (#264).
        failed_after = any(parse_time(r['observed_at']) > observed for r in failures
                           if r['limit_id'] == limit_id
                           or (r['limit_id'] is None and limit_id != CLAUDE_REPORT_ID))
        freshness = ('failed' if failed_after else 'stale' if age > STALE_AFTER_SECONDS
                     or last['status'] == 'stale' else 'fresh')
        window = [r for r in items if parse_time(r['observed_at']) >= cutoff
                  and r['used_percent'] is not None]
        resets, segment = [], window[:1]
        for before, after in zip(window, window[1:]):
            if is_reset(before, after):
                resets.append(dict(after=before['observed_at'], before=after['observed_at'],
                                   used_before=before['used_percent'], used_after=after['used_percent'],
                                   resets_at_before=before['resets_at'], resets_at_after=after['resets_at']))
                segment = [after]
            else:
                segment.append(after)
        rate = None
        if len(segment) >= 2:
            hours = (parse_time(segment[-1]['observed_at'])
                     - parse_time(segment[0]['observed_at'])).total_seconds() / 3600
            if hours > 0:
                rate = dict(percent_per_hour=(segment[-1]['used_percent'] - segment[0]['used_percent']) / hours,
                            hours=hours, samples=len(segment))
        used = last['used_percent']
        rows.append(dict(provider=last['provider'], limit_id=limit_id, slot=slot,
                         used_percent=used, remaining_percent=None if used is None else max(0, 100 - used),
                         window_mins=last['window_mins'], resets_at=last['resets_at'],
                         allowed=last['allowed'], reset_credits=last['reset_credits'],
                         observed_at=last['observed_at'], age_seconds=age, freshness=freshness,
                         rate=rate, resets=resets))
    return dict(buckets=rows, last_failure=None if latest_failure is None else utc(latest_failure))


# Risk (#32): the recent burn against the official resets_at. The early-reset
# estimate is not guaranteed, so it never makes a bucket look safe. The window
# is 3 h, not 1 h: the store keeps a sample only when it changes or an hour has
# passed (DEDUP_SECONDS), so one hour often holds a single record. summarize()
# already restarts the window at a reset inside it.
RISK_BURN_SINCE = timedelta(hours=3)
RISK_BURN_LABEL = '3h'
# Pace (#393): how fast a short window was used at its fastest in the last hour.
# An average hides a burst, and the latest reading alone hides it again at the
# first quiet one. The span is one default interval, less a minute of jitter.
# Short windows only: a few busy hours say nothing about a week.
SHORT_WINDOW_MINS = 300
PACE_SINCE = timedelta(hours=1)
PACE_SPAN = timedelta(minutes=DEFAULT_INTERVAL_MINUTES - 1)


def seconds_until_reset(row, now):
    reset = row['resets_at']
    return None if reset is None else (parse_time(reset) - now).total_seconds()


def risk(row, rate, now):
    used, remaining = row['used_percent'], row['remaining_percent']
    if (used is not None and used >= 100) or row['allowed'] is False:
        return dict(state='exhausted', reason='usage is at the limit')
    if row['freshness'] != 'fresh':
        return dict(state='unknown', reason=f"latest sample is {row['freshness']}")
    if remaining is None or row['resets_at'] is None:
        return dict(state='unknown', reason='remaining or resets_at missing')
    if rate is None:
        return dict(state='unknown', reason=f'fewer than 2 samples in the last {RISK_BURN_LABEL}')
    until = seconds_until_reset(row, now)
    if until <= 0:
        return dict(state='unknown', reason='reset is due; waiting for a new sample')
    burn = rate['percent_per_hour']
    if burn <= 0:
        return dict(state='holds', burn_per_hour=burn)
    empty = remaining / burn * 3600
    if empty < until:
        return dict(state='at_risk', burn_per_hour=burn, empty_at=utc(now + timedelta(seconds=empty)))
    return dict(state='holds', burn_per_hour=burn)


def is_short_window(row):
    return bool(row['window_mins']) and 0 < row['window_mins'] <= SHORT_WINDOW_MINS


def recent_pace(items, now):
    """Fastest percent per hour over any span of PACE_SPAN or more that ends in the last hour, or None.

    `items` are one bucket's samples; only the current account and reset period count.
    An unchanged reading is not stored, so after a quiet spell a span can start too
    early: the pace is then too low, never too high.
    """
    items = [r for r in current_account(items) if r['used_percent'] is not None]
    for index in range(len(items) - 1, 0, -1):
        if is_reset(items[index - 1], items[index]):
            items = items[index:]
            break
    times, fastest = [parse_time(r['observed_at']) for r in items], None
    for end in range(len(items) - 1, 0, -1):
        if times[end] <= now - PACE_SINCE:
            break
        starts = [i for i in range(end) if times[end] - times[i] >= PACE_SPAN]
        # The nearest start, and others up to twice the span: any longer one holds a
        # shorter one at least as fast, and could mix in a burst from hours ago.
        for start in [i for i in starts if times[end] - times[i] <= 2 * PACE_SPAN] or starts[-1:]:
            used = items[end]['used_percent'] - items[start]['used_percent']
            pace = max(0, used / ((times[end] - times[start]).total_seconds() / 3600))
            fastest = pace if fastest is None else max(fastest, pace)
    return fastest


def runway(row, items, now):
    """What a short window has left at its reset at the recent pace; None when it cannot be told."""
    until = seconds_until_reset(row, now)
    if row['freshness'] != 'fresh' or not row['remaining_percent'] or until is None or until <= 0:
        return None
    pace = recent_pace(items, now)
    if pace is None:
        return None
    left = row['remaining_percent'] - pace * until / 3600
    empty = utc(now + timedelta(hours=row['remaining_percent'] / pace)) if left < 0 else None
    return dict(percent_per_hour=pace, left_at_reset=left, empty_at=empty)


def assess(summary, records, now):
    short = {(r['limit_id'], r['slot']): r['rate'] for r in summarize(records, now, RISK_BURN_SINCE)['buckets']}
    for row in summary['buckets']:
        row['pace'] = runway(row, [r for r in records if r['status'] != 'failed' and (r['limit_id'], r['slot'])
                                   == (row['limit_id'], row['slot'])], now) if is_short_window(row) else None
        row['risk'] = risk(row, short.get((row['limit_id'], row['slot'])), now) if has_capacity_verdict(row) else None
    return summary


def recommendation_window(row, now, window):
    if row is None:
        return None, f'{window} reading missing'
    if row['freshness'] != 'fresh':
        return None, f"{window} reading {row['freshness']}"
    until = seconds_until_reset(row, now)
    if row['remaining_percent'] is None or until is None:
        return None, f'{window} remaining quota or reset time missing'
    if until <= 0:
        return None, f'{window} reset due; waiting for a new reading'
    if not row['window_mins'] or row['window_mins'] < 0:
        return None, f'{window} length missing or invalid'
    return row['remaining_percent'] - until / (row['window_mins'] * 60) * 100, None


def assess_recommendation(pool, weekly, short, now):
    remaining = weekly['remaining_percent'] if weekly else None
    reset = weekly['resets_at'] if weekly else None
    weekly_headroom, weekly_reason = recommendation_window(weekly, now, 'weekly')
    short_headroom, short_reason = (None, None) if pool == 'codex' else recommendation_window(short, now, 'short window')
    pace = None if short_headroom is None else short.get('pace')
    entry = dict(pool=pool, state='unknown', score=None, weekly=weekly_headroom, short=short_headroom,
                 remaining_percent=remaining, resets_at=reset, pace=pace)
    if weekly_reason:
        return dict(entry, reason=weekly_reason)
    if remaining == 0 or weekly['allowed'] is False:
        return dict(entry, state='excluded', reason='weekly quota exhausted')
    if short_reason:
        return dict(entry, reason=short_reason)
    if short is not None and short['remaining_percent'] < 10:
        return dict(entry, state='excluded', reason=f"short window below 10% until {short['resets_at']}")
    scores = [weekly_headroom] + ([] if short_headroom is None else [short_headroom])
    scores += [] if pace is None else [pace['left_at_reset']]  # At the recent pace (#393).
    return dict(entry, state='eligible', score=min(scores), reason=None)


def recommend(summary, now):
    """Rank provider pools using only the already filtered subscription summary.

    `claude` is the login of the newest session report. `claude-ide` is the Claude Code
    login (IDE extension and CLI), listed only when it has readings and is not that login (#391).
    """
    rows = {(r['provider'], r['limit_id'], r['slot']): r for r in summary['buckets']
            if r['provider'] != 'claude' or r.get('current')}
    codex_weekly = next((r for r in rows.values() if r['provider'] == 'codex'
                         and r['limit_id'] == 'codex' and r['window_mins'] == 7 * 24 * 60), None)
    pools = (
        ('claude', rows.get(('claude', CLAUDE_REPORT_ID, 'secondary')), ('claude', CLAUDE_REPORT_ID, 'primary')),
        ('codex', codex_weekly, None),
        ('agy', rows.get(('agy', 'gemini-weekly', 'primary')), ('agy', 'gemini-5h', 'primary')),
    )
    ranking = [assess_recommendation(pool, weekly, rows.get(short_key), now)
               for pool, weekly, short_key in pools]
    if (summary.get('claude_report') or {}).get('fresh') is False:
        ranking[0]['reason'] = 'no session report within 1h'  # No row is current, so its weekly reading is missing.
    ide = summary.get('claude_ide')
    if ide:
        entry = assess_recommendation('claude-ide', ide.get('secondary'), ide.get('primary'), now)
        ranking.append(dict(entry, open_locked=next(iter(ide.values())).get('open_locked', False)))
    ranking.sort(key=lambda row: (row['score'] is None, -(row['score'] or 0), row['pool']))
    return dict(pool=ranking[0]['pool'] if ranking[0]['state'] == 'eligible' else None, ranking=ranking)


def format_recommendation(result):
    parts = []
    for row in result['ranking']:
        score = f"{row['score']:+.1f}" if row['state'] == 'eligible' else f"{row['state']} ({row['reason']})"
        windows = []
        for label, key in (('7d', 'weekly'), ('5h', 'short')):
            value = row[key]
            if value is not None:
                windows.append(f'{label} {value:+.1f}')
        if row['pace'] and row['pace']['empty_at']:
            windows.append(pace_text(row['pace']))
        breakdown = f" [{', '.join(windows)}]" if windows else ''
        lock = open_lock_text(row)
        parts.append(f"{row['pool']} {score}{breakdown}" + (f' {lock}' if lock else ''))
    return f"recommend: {result['pool'] or 'none'} ({' · '.join(parts)})"


def pace_text(pace):
    return f"5h empty ~{local(pace['empty_at'])} at the last hour's fastest pace, {pace['percent_per_hour']:.0f}%p/h"


def risk_text(verdict):
    state = verdict['state']
    if state == 'at_risk':
        return f"AT RISK: empty ~{local(verdict['empty_at'])} before reset"
    if state == 'exhausted':
        return 'EXHAUSTED'
    if state == 'holds':
        return 'holds until reset'
    return f"risk unknown ({verdict['reason']})"


def width(event):
    return (parse_time(event['window_end']) - parse_time(event['window_start'])).total_seconds()


def midpoint(event):
    return parse_time(event['window_start']) + timedelta(seconds=width(event) / 2)


def intervals(events):
    """Hours between consecutive early events of ONE source; a too-wide window breaks the chain."""
    early = sorted((e for e in events if e['kind'] == 'early'), key=midpoint)
    return [(midpoint(b) - midpoint(a)).total_seconds() / 3600 for a, b in zip(early, early[1:])
            if width(a) <= MAX_EVENT_WINDOW_SECONDS and width(b) <= MAX_EVENT_WINDOW_SECONDS]


def median(values):
    values = sorted(values)
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2


def estimate(observed, announcements, now):
    """Next early reset from one source's intervals, anchored at the latest early event.

    Observed intervals are used once there are MIN_INTERVALS of them, otherwise the
    announcements'; the two are never pooled. Returns state 'too_few' with both counts
    when neither source has enough, and never a time in that case.
    """
    counts = dict(observed=len(intervals(observed)), announcement=len(intervals(announcements)))
    source = next((name for name in ('observed', 'announcement') if counts[name] >= MIN_INTERVALS), None)
    if source is None:
        return dict(state='too_few', counts=counts)
    hours = intervals(observed if source == 'observed' else announcements)
    early = sorted((e for e in observed + announcements if e['kind'] == 'early'), key=midpoint)
    latest = early[-1]
    if width(latest) > MAX_EVENT_WINDOW_SECONDS:
        return dict(state='no_anchor', counts=counts, source=source, n=len(hours))
    anchor = midpoint(latest)
    centre = anchor + timedelta(hours=median(hours))
    low, high = anchor + timedelta(hours=min(hours)), anchor + timedelta(hours=max(hours))
    state = 'lapsed' if now > high else 'overdue' if now > centre else 'ahead'
    return dict(state=state, counts=counts, source=source, n=len(hours),
                mean_hours=sum(hours) / len(hours), median_hours=median(hours),
                min_hours=min(hours), max_hours=max(hours), anchor=utc(anchor),
                anchor_source=latest['source'], centre=utc(centre), low=utc(low), high=utc(high))


def horizons(official, guess):
    """Asymmetric planning times.

    spend: the earlier of the official reset and the estimate's centre, because what is
    saved past an early reset is lost. stop risk: the official resets_at only, because
    an early reset is never guaranteed.
    """
    usable = guess['state'] in ('ahead', 'overdue')
    spend, basis = official, 'official'
    if usable and (official is None or parse_time(guess['centre']) < parse_time(official)):
        spend, basis = guess['centre'], 'estimate'
    return dict(spend_horizon=spend, spend_basis=basis if spend is not None else None,
                stop_risk_horizon=official)


def _valid_event(item, provider):
    if provider == 'agy':
        return (bool(item.get('used_before'))
                and item.get('used_after') is not None
                and item['used_after'] < item['used_before']
                and not same_reset(item.get('resets_at_before'), item.get('resets_at_after')))
    return True


def all_events(store_dir, records, provider='codex'):
    """Persisted events plus those derivable from the current samples, de-duplicated."""
    merged, known = [], set()
    for item in EventStore(store_dir, provider=provider).load() + detect(records):
        if not _valid_event(item, provider):
            continue
        if event_key(item) not in known:
            known.add(event_key(item))
            merged.append(item)
    return sorted(merged, key=lambda r: (r['window_end'], r['window_start']))


def annotate(summary, events, announcements, now):
    for row in summary['buckets']:
        observed = [e for e in events if (e['limit_id'], e['slot']) == (row['limit_id'], row['slot'])]
        guess = estimate(observed, announcements, now)
        row['early_reset'] = guess
        row.update(horizons(row['resets_at'], guess))
        row['events'] = observed
    return summary


def local(value):
    return parse_time(value).astimezone().strftime('%m-%d %H:%M %Z')


def span(seconds):
    seconds = int(abs(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    return f'{days}d{hours}h' if days else f'{hours}h{minutes:02d}m' if hours else f'{minutes}m'


def pct(value):
    """Codex reports whole percents; Antigravity fractions become long decimals."""
    return f'{round(value, 1):g}'


def window_name(minutes):
    if minutes is None:
        return 'window ?'
    return f'{minutes // 1440}d' if minutes % 1440 == 0 else f'{minutes // 60}h' if minutes % 60 == 0 else f'{minutes}m'


def bucket_window_suffix(row):
    limit_id = str(row.get('limit_id') or '')
    if row['window_mins'] is None or limit_id.endswith(('-weekly', '-5h')) or limit_id.startswith(('gemini-5h:', 'partner-5h:')):
        return ''
    return f" {window_name(row['window_mins'])}"


def format_summary(summary, now):
    if 'summaries' in summary:
        return '\n'.join(format_summary(item, now) for item in summary['summaries'])
    lines = []
    for row in summary['buckets']:
        name = f"{row['provider']}/{row['limit_id']}" + ('' if row['slot'] == 'primary' else f"/{row['slot']}")
        name += ' [current login]' if row.get('current') else ''
        remaining = 'unknown' if row['remaining_percent'] is None else f"{pct(row['remaining_percent'])}% left"
        if row['used_percent'] is not None and row['used_percent'] >= 100:
            remaining = 'EXHAUSTED 0% left'
        if row['resets_at'] is None:
            resets = 'resets unknown'
        else:
            until = seconds_until_reset(row, now)
            resets = (f"resets {local(row['resets_at'])} (in {span(until)})" if until > 0
                      else f"reset was due {local(row['resets_at'])}")
        window = bucket_window_suffix(row)
        parts = [f"{name}{window}: {remaining}", resets,
                 f"observed {local(row['observed_at'])} ({span(row['age_seconds'])} ago, {row['freshness']})"]
        if row['allowed'] is False:
            parts.append('usage not allowed')
        if open_lock_text(row):
            parts.append(open_lock_text(row))
        if row['rate']:
            parts.append(f"burn {row['rate']['percent_per_hour']:+.2f}%p/h over {span(row['rate']['hours'] * 3600)}")
        else:
            parts.append('burn unknown (fewer than 2 samples in this period)')
        guess = row.get('early_reset') or {}
        if guess.get('state') in ('ahead', 'overdue'):
            parts.append(f"next early reset ~{local(guess['centre'])} "
                         f"[est, n={guess['n']}, {guess['source']}"
                         + (', overdue]' if guess['state'] == 'overdue' else ']'))
        if row.get('risk'):
            parts.append(risk_text(row['risk']))
        elif (row.get('pace') or {}).get('empty_at'):
            parts.append(pace_text(row['pace']))
        lines.append(' · '.join(parts))
        for boundary in row['resets']:
            lines.append(f"  RESET between {local(boundary['after'])} and {local(boundary['before'])}: "
                         f"used {boundary['used_before']:g}% -> {boundary['used_after']:g}%"
                         + ('' if boundary['resets_at_before'] == boundary['resets_at_after']
                            else ', next reset moved'))
    provider = summary.get('provider', 'codex')
    if summary.get('claude_report'):
        lines[:0] = format_claude_report(summary['claude_report'])
    if not summary['buckets']:
        lines.append(f'{provider}: unknown (no successful read recorded)')
    if summary['last_failure']:
        lines.append(f"{provider}: last failed read {local(summary['last_failure'])}")
    return '\n'.join(lines)


def hours(value):
    return f'{value:.1f}h'


def format_event(event):
    when = (local(event['window_start']) if event['window_start'] == event['window_end']
            else f"{local(event['window_start'])} … {local(event['window_end'])}")
    line = f"  {event['kind']:<9} {when}"
    if event['used_before'] is not None:
        line += f"  used {event['used_before']:g}% -> {event['used_after']:g}%"
    if event['resets_at_before'] != event['resets_at_after']:
        before = 'unknown' if event['resets_at_before'] is None else local(event['resets_at_before'])
        after = 'unknown' if event['resets_at_after'] is None else local(event['resets_at_after'])
        line += f", resets {before} -> {after}"
    if width(event) > MAX_EVENT_WINDOW_SECONDS:
        line += f"  (window {span(width(event))}, too wide to time)"
    line += f"  [{event['source']}]"
    return line + (f" {event['note']}" if event['note'] else '')


def format_events(summary, announcements):
    lines = [f"announcements ({len(announcements)}):"] + [format_event(e) for e in announcements]
    if not announcements:
        lines = ['announcements: none seeded']
    for row in summary['buckets']:
        name = f"{row['provider']}/{row['limit_id']}" + ('' if row['slot'] == 'primary' else f"/{row['slot']}")
        lines.append(f"{name} {window_name(row['window_mins'])} events ({len(row['events'])}):")
        lines += [format_event(e) for e in row['events']] or ['  none observed']
        guess = row['early_reset']
        counts = guess['counts']
        if guess['state'] == 'too_few':
            lines.append(f"early-reset intervals: too few (observed n={counts['observed']}, "
                         f"announcement n={counts['announcement']}; need {MIN_INTERVALS}) · no estimate")
        elif guess['state'] == 'no_anchor':
            lines.append(f"early-reset intervals [{guess['source']}, n={guess['n']}] · no estimate: "
                         f"the latest early reset's window is too wide to anchor one")
        else:
            lines.append(f"early-reset intervals [{guess['source']}, n={guess['n']}]: "
                         f"mean {hours(guess['mean_hours'])} · median {hours(guess['median_hours'])} · "
                         f"range {hours(guess['min_hours'])}–{hours(guess['max_hours'])}")
            note = dict(ahead='', overdue=' (overdue: centre has passed)',
                        lapsed=' (lapsed: window passed with no early reset; not used)')[guess['state']]
            lines.append(f"next early reset ~{local(guess['centre'])} [est, n={guess['n']}, {guess['source']}] "
                         f"window {local(guess['low'])} … {local(guess['high'])}, "
                         f"from {guess['anchor_source']} reset {local(guess['anchor'])}{note}")
        spend = 'unknown' if row['spend_horizon'] is None else f"{local(row['spend_horizon'])} ({row['spend_basis']})"
        stop = 'unknown' if row['stop_risk_horizon'] is None else f"{local(row['stop_risk_horizon'])} (official resets_at)"
        lines.append(f"spend horizon: {spend}")
        lines.append(f"stop risk horizon: {stop}")
    if 'summaries' in summary:
        for item in summary['summaries']:
            if not item['buckets']:
                lines.append(f"{item.get('provider', 'codex')}: unknown (no successful read recorded)")
    elif not summary['buckets']:
        lines.append(f"{summary.get('provider', 'codex')}: unknown (no successful read recorded)")
    return '\n'.join(lines)


def _query_one(directory, since, provider, now):
    records = UsageStore(directory, provider=provider).load()
    # Promo-reset announcements exist only for Codex.
    announcements = announced(AnnouncementStore(directory).load()) if provider == 'codex' else []
    summary = annotate(summarize(records, now, parse_since(since)), all_events(directory, records, provider),
                       announcements, now)
    summary['provider'] = provider
    assess(summary, records, now)
    if provider == 'claude':
        mark_open_lock(summary, directory.parent)
        claude_current(summary, records, now)
    summary['announcements'] = announcements
    return records, summary


def query(state_dir, since='6h', provider='codex', now=None):
    """Reads the history, event and announcement files; never collects or calls anything."""
    now = now or datetime.now(timezone.utc)
    directory = Path(state_dir).expanduser() / 'usage'
    if provider == 'all':
        providers = [p for p in PROVIDERS if UsageStore(directory, provider=p).path.exists()] or list(PROVIDERS)
        if len(providers) == 1:
            records, summary = _query_one(directory, since, providers[0], now)
            return records, summary, now
        all_records, summaries = [], []
        for item in providers:
            records, summary = _query_one(directory, since, item, now)
            all_records.extend(records)
            summaries.append(summary)
        combined = dict(
            provider='all',
            buckets=[row for item in summaries for row in item['buckets']],
            last_failure=max((item['last_failure'] for item in summaries if item['last_failure']), default=None),
            announcements=[a for item in summaries for a in item['announcements']],
            summaries=summaries,
        )
        combined.update({key: item[key] for item in summaries for key in ('claude_report', 'claude_ide') if key in item})
        return all_records, combined, now
    if provider not in PROVIDERS:
        raise ValueError(f'Collected providers are {", ".join(PROVIDERS)}')
    records, summary = _query_one(directory, since, provider, now)
    return records, summary, now


def snapshot(state_dir, provider='all', now=None):
    """The limits and recommendation as fixed public fields, for the remote facade (#395). Files only.

    Fields are named one by one, so a new internal one (an account key, a source)
    is never published by accident.
    """
    _, summary, now = query(state_dir, provider=provider, now=now)
    def rounded(value):
        return None if value is None else round(value, 2)
    def pace(value):
        return value and dict(percent_per_hour=rounded(value['percent_per_hour']),
                              left_at_reset=rounded(value['left_at_reset']), empty_at=value['empty_at'])
    def risk_fields(value):
        return value and dict(state=value['state'], reason=value.get('reason'),
                              burn_per_hour=rounded(value.get('burn_per_hour')), empty_at=value.get('empty_at'))
    limits = [dict(provider=row['provider'], limit_id=row['limit_id'], slot=row['slot'], window_mins=row['window_mins'],
                   used_percent=rounded(row['used_percent']), remaining_percent=rounded(row['remaining_percent']),
                   resets_at=row['resets_at'], allowed=row['allowed'], observed_at=row['observed_at'],
                   age_seconds=int(row['age_seconds']), freshness=row['freshness'],
                   current_login=bool(row.get('current')), open_locked=row.get('open_locked', False), risk=risk_fields(row['risk']), pace=pace(row['pace']))
              for row in summary['buckets']]
    recommendation = None
    if provider == 'all':
        found = recommend(summary, now)
        recommendation = dict(pool=found['pool'], ranking=[
            dict(pool=row['pool'], state=row['state'], score=rounded(row['score']), weekly_headroom=rounded(row['weekly']),
                 short_headroom=rounded(row['short']), weekly_remaining_percent=rounded(row['remaining_percent']),
                 weekly_resets_at=row['resets_at'], pace=pace(row['pace']), reason=row['reason'],
                 open_locked=row.get('open_locked', False))
            for row in found['ranking']])
    return dict(provider=provider, server_time=utc(now), recommend=recommendation, limits=limits)


def seed_announcements(state_dir, path, now=None):
    now = now or datetime.now(timezone.utc)
    store = AnnouncementStore(Path(state_dir).expanduser() / 'usage')
    return dict(added=len(store.seed(path, now)), total=len(store.load()), path=str(store.path))


def brief(state_dir, provider='codex', now=None):
    """The compact per-bucket lines a bridge message carries (#32). Files only; never raises."""
    try:
        _, summary, now = query(state_dir, '1h', provider, now)
    except Exception as error:  # A broken store must never fail or delay a send.
        return dict(provider=provider, state='unknown', reason=f'usage unreadable: {error}', lines=[])
    rows, lines = [], []
    for row in summary['buckets']:
        label = (row['limit_id'] if row['provider'] == 'agy' or row['window_mins'] is None
                 else window_name(row['window_mins']))
        if row['provider'] == 'claude' and row['window_mins'] is not None:
            label = f"{row['limit_id']} {label}"  # Desktop and Claude Code can be two accounts (#125).
        name = f"{row['provider']} {label}" + ('' if row['slot'] == 'primary' else f" {row['slot']}")
        remaining = 'unknown' if row['remaining_percent'] is None else f"{pct(row['remaining_percent'])}% left"
        verdict = row.get('risk')
        burn = verdict.get('burn_per_hour') if verdict else None
        parts = [f'{name}: {remaining}']
        if burn is not None:
            parts.append(f'burn {burn:+.2f}%p/h ({RISK_BURN_LABEL})')
        if row['resets_at']:
            parts.append(f"resets {local(row['resets_at'])}")
        if verdict:
            parts.append(risk_text(verdict))
        lines.append(' · '.join(parts))
        rows.append(dict(limit_id=row['limit_id'], slot=row['slot'], remaining_percent=row['remaining_percent'],
                         resets_at=row['resets_at'], observed_at=row['observed_at'],
                         **(verdict or {'state': None})))
    order = ('exhausted', 'at_risk', 'unknown', 'holds')
    verdict_states = [r['state'] for r in rows if r.get('state') in order]
    worst = min(verdict_states, key=order.index, default='unknown')
    if not rows:
        lines.append(f'{provider}: risk unknown (no successful read recorded)')
    return dict(provider=provider, state=worst, buckets=rows, lines=lines)


NORMALIZERS = {'codex': normalize, 'agy': normalize_agy, 'claude': normalize_claude}
PROVIDERS = tuple(NORMALIZERS)
