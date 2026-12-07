"""Discover and push peer messages into a live Antigravity (AGY) desktop session.

Uses the local Antigravity language_server ConnectRPC endpoint (SendAgentMessage).
Never spawns a separate `agy -p` CLI process, never guesses another session, and
never logs or persists the language_server CSRF token.
"""
from datetime import datetime, timezone
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import ssl
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import provider_failures

SERVICE = '/exa.language_server_pb.LanguageServerService'
NEXT_INVOCATION = 'MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION'
WAKE_RETRY_DELAY = 0.05
WAKE_STATES = frozenset(('woke', 'running', 'rejected', 'failed'))
BENIGN_WAKE_ERRORS = (
    'cannot queue empty user input step',
    'executor has not processed the previous input yet',
)
TRANSPORT_WAKE_ERRORS = (
    'connection failed:',
    'returned invalid json',
    'returned a non-object response',
)
CSRF_RE = re.compile(r'--csrf_token(?:=|\s+)([0-9a-fA-F-]+)')
CSRF_VALUE_RE = re.compile(r'[0-9a-fA-F-]+')
APP_DIR_RE = re.compile(r'--app_data_dir(?:=|\s+)(antigravity(?:-ide)?)(?:\s|$)')
LSP_FLAG_RE = re.compile(r'(?:^|\s)--enable_lsp(?:\s|$)')
HUB_FLAG_RE = re.compile(r'(?:^|\s)--hub(?:\s|$)')
HUB_PORT_RE = re.compile(r'--hub-port(?:=|\s+)(\d+)(?:\s|$)')
ADD_DIR_RE = re.compile(r'--add-dir(?:=|\s+)(\S+)')
SUBCLIENT_IDE_RE = re.compile(r'--subclient_type(?:=|\s+)ide(?:\s|$)')
AGY_BIN_RE = re.compile(r'(?:^|[\s/])agy(?:\s|$)')
PORT_RE = re.compile(r'(?:127\.0\.0\.1|localhost|\[::1\]):(\d+)\s+\(LISTEN\)')
ORIGIN_CHARS = re.compile(r'[^A-Za-z0-9%:_/.\-]')


class DeliveryError(ValueError):
    def __init__(self, reason, uncertain=False, *, http_status=None, rejected=False):
        super().__init__(reason)
        self.uncertain = uncertain
        self.http_status = http_status
        self.rejected = rejected


def observed_now():
    return datetime.now(timezone.utc).isoformat()


def uri_to_path(uri):
    if not isinstance(uri, str) or not uri.startswith('file://'):
        return None
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme != 'file' or not parsed.path:
        return None
    return str(Path(urllib.parse.unquote(parsed.path)).resolve())


def extract_cwd(workspaces):
    if not isinstance(workspaces, list):
        return None
    for item in workspaces:
        if isinstance(item, dict):
            path = uri_to_path(item.get('workspaceFolderAbsoluteUri'))
            if path:
                return path
    return None


def normalize_status(raw):
    if not isinstance(raw, str) or not raw:
        return 'unknown'
    mapping = {
        'CASCADE_RUN_STATUS_RUNNING': 'running',
        'CASCADE_RUN_STATUS_IDLE': 'idle',
        'CASCADE_RUN_STATUS_CANCELLED': 'cancelled',
        'CASCADE_RUN_STATUS_FAILED': 'failed',
    }
    return mapping.get(raw, raw)


def rpc_call(url, csrf, method, payload, timeout=5):
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        f"{url.rstrip('/')}{SERVICE}/{method}",
        data=body,
        headers={
            'Content-Type': 'application/json',
            'x-codeium-csrf-token': csrf,
        },
        method='POST',
    )
    context = ssl._create_unverified_context() if url.startswith('https://') else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            raw = resp.read(8 * 1024 * 1024)
    except urllib.error.HTTPError as error:
        detail = ''
        try:
            err_json = json.loads(error.read(65536).decode('utf-8', errors='replace'))
            if isinstance(err_json, dict) and isinstance(err_json.get('message'), str):
                detail = f": {err_json['message']}"
        except Exception:
            pass
        raise DeliveryError(
            f'Antigravity {method} HTTP {error.code}{detail}',
            http_status=error.code,
            rejected=True,
        ) from None
    except (urllib.error.URLError, OSError, TimeoutError) as error:
        reason = getattr(error, 'reason', error)
        raise DeliveryError(f'Antigravity {method} connection failed: {reason}') from None
    try:
        data = json.loads(raw.decode('utf-8')) if raw else {}
    except (ValueError, UnicodeError):
        raise DeliveryError(f'Antigravity {method} returned invalid JSON') from None
    if not isinstance(data, dict):
        raise DeliveryError(f'Antigravity {method} returned a non-object response')
    if 'code' in data and 'message' in data and method != 'GetAllCascadeTrajectories':
        raise DeliveryError(f"Antigravity {method}: {data['message']}", rejected=True)
    return data


def trajectory_summaries(data):
    """The conversation map, or None when the reply is not one.

    ProtoJSON omits an empty map, so a server with no conversations yet (a
    fresh Desktop hub) answers {}: that is an empty registry, not a failure.
    """
    if 'code' in data and 'message' in data:
        return None  # an error envelope; rpc_call lets this method's through
    if 'trajectorySummaries' not in data:
        return {}
    summaries = data['trajectorySummaries']
    return summaries if isinstance(summaries, dict) else None


def validate_override_url(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ('http', 'https') or parsed.hostname not in ('127.0.0.1', 'localhost', '::1') or not parsed.port:
        raise DeliveryError('AGENT_BRIDGE_AGY_URL must be a loopback http/https URL with an explicit port')
    return f'{parsed.scheme}://{parsed.hostname}:{parsed.port}'


def server_host(server):
    if isinstance(server, dict):
        host = server.get('host')
        if host in ('desktop', 'ide'):
            return host
        if server.get('app_dir') == 'antigravity-ide':
            return 'ide'
    return 'desktop'


def _daemon_dir(app_dir='antigravity'):
    return Path.home() / '.gemini' / app_dir / 'daemon'


def _read_single_descriptor(path, uid):
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, 'missing'
    except OSError as error:
        return None, f'Antigravity hub descriptor {path.name} could not be opened: {error.strerror or error}'
    try:
        with os.fdopen(fd, 'rb') as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o600:
                return None, (
                    f'Antigravity hub descriptor {path.name} must be a regular mode 0600 file owned by uid {uid}'
                )
            raw = handle.read(65537)
    except OSError as error:
        return None, f'Antigravity hub descriptor {path.name} could not be read: {error.strerror or error}'
    if len(raw) > 65536:
        return None, f'Antigravity hub descriptor {path.name} exceeds size limit'
    try:
        data = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeError):
        return None, f'Antigravity hub descriptor {path.name} contains invalid JSON'
    if not isinstance(data, dict):
        return None, f'Antigravity hub descriptor {path.name} is not a JSON object'
    return data, None


def _read_hub_descriptor(pid, app_dir='antigravity', hub_port=None, *, uid=None, daemon_dir=None):
    uid = os.getuid() if uid is None else uid
    root = Path(daemon_dir) if daemon_dir is not None else _daemon_dir(app_dir)
    if hub_port is not None:
        candidates = [root / f'hub_{hub_port}.json']
    else:
        try:
            candidates = sorted(root.glob('hub_*.json')) if root.is_dir() else []
        except OSError:
            candidates = []
    if not candidates:
        raise DeliveryError(f'Antigravity hub descriptor is missing for pid {pid}')

    mismatch_reason = None
    other_error = None
    saw_file = False
    for path in candidates:
        data, err = _read_single_descriptor(path, uid)
        if err == 'missing':
            continue
        saw_file = True
        if err is not None:
            other_error = err
            continue
        desc_pid = data.get('pid')
        if type(desc_pid) is not int or desc_pid != pid:
            mismatch_reason = f'Antigravity hub descriptor {path.name} pid mismatch for pid {pid}'
            continue
        http_port = data.get('httpPort')
        if hub_port is not None and http_port is not None and (type(http_port) is not int or http_port != hub_port):
            other_error = f'Antigravity hub descriptor {path.name} port mismatch for port {hub_port}'
            continue
        csrf = data.get('csrfToken')
        if not isinstance(csrf, str) or not CSRF_VALUE_RE.fullmatch(csrf):
            raise DeliveryError(f'Antigravity hub descriptor {path.name} has no valid csrfToken')
        return {
            'csrf': csrf,
            'http_port': http_port if type(http_port) is int and 1 <= http_port <= 65535 else None,
            'https_port': (
                data['httpsPort']
                if type(data.get('httpsPort')) is int and 1 <= data['httpsPort'] <= 65535
                else None
            ),
        }

    if not saw_file:
        raise DeliveryError(f'Antigravity hub descriptor is missing for pid {pid}')
    if mismatch_reason:
        raise DeliveryError(mismatch_reason)
    raise DeliveryError(other_error or f'Antigravity hub descriptor is unusable for pid {pid}')


def _parse_server_command(cmd):
    if LSP_FLAG_RE.search(cmd):
        return None
    is_lang_server = 'language_server' in cmd
    is_agy_hub = bool(HUB_FLAG_RE.search(cmd) and AGY_BIN_RE.search(cmd))
    if not is_lang_server and not is_agy_hub:
        return None
    app_match = APP_DIR_RE.search(cmd)
    csrf_match = CSRF_RE.search(cmd)
    if not app_match or (not csrf_match and not is_agy_hub):
        return None
    app_dir = app_match.group(1)
    csrf = csrf_match.group(1) if csrf_match else None
    host = 'ide' if (is_agy_hub or app_dir == 'antigravity-ide' or SUBCLIENT_IDE_RE.search(cmd)) else 'desktop'
    port_match = HUB_PORT_RE.search(cmd)
    hub_port = int(port_match.group(1)) if port_match else None
    add_dirs = []
    for match in ADD_DIR_RE.finditer(cmd):
        raw = match.group(1).strip()
        if raw:
            try:
                resolved = str(Path(raw).expanduser().resolve())
            except (OSError, ValueError):
                resolved = raw
            if resolved not in add_dirs:
                add_dirs.append(resolved)
    return {
        'app_dir': app_dir,
        'csrf': csrf,
        'host': host,
        'is_agy_hub': is_agy_hub,
        'hub_port': hub_port,
        'add_dirs': tuple(add_dirs),
    }


def _resolve_lsof():
    if shutil.which('lsof'):
        return 'lsof'
    for candidate in ('/usr/sbin/lsof', '/usr/bin/lsof'):
        if os.access(candidate, os.X_OK):
            return candidate
    return 'lsof'


def _connect_candidate(pid, app_dir, csrf, timeout=5, host=None, add_dirs=(), hub_port=None, https_port=None,
                       ppid=None, orphaned=False):
    lsof_out = ''
    try:
        lsof_out = subprocess.check_output(
            [_resolve_lsof(), '-Pan', '-p', str(pid), '-iTCP', '-sTCP:LISTEN'],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as error:
        if not hub_port and not https_port:
            raise DeliveryError(f'Failed to inspect listening ports for Antigravity pid {pid}: {error}') from None

    ports = []
    for line in lsof_out.splitlines():
        match = PORT_RE.search(line)
        if match:
            port = int(match.group(1))
            if port not in ports:
                ports.append(port)
    for fallback_port in (hub_port, https_port):
        if fallback_port and fallback_port not in ports:
            ports.append(fallback_port)

    if not ports:
        raise DeliveryError(f'Antigravity {app_dir} language_server (pid {pid}) has no loopback listening port')

    resolved_host = host or ('ide' if app_dir == 'antigravity-ide' else 'desktop')
    last_error = None
    for port in ports:
        schemes = ('http', 'https') if port == hub_port else ('https', 'http')
        for scheme in schemes:
            url = f'{scheme}://127.0.0.1:{port}'
            try:
                data = rpc_call(url, csrf, 'GetAllCascadeTrajectories', {}, timeout=timeout)
                summaries = trajectory_summaries(data)
                if summaries is not None:
                    return {
                        'pid': pid,
                        'ppid': ppid,
                        'orphaned': bool(orphaned),
                        'app_dir': app_dir,
                        'host': resolved_host,
                        'add_dirs': tuple(add_dirs or ()),
                        'url': url,
                        'csrf': csrf,
                        'summaries': summaries,
                    }
            except DeliveryError as error:
                last_error = error
    raise DeliveryError(f'Unable to connect to Antigravity {app_dir} language_server (pid {pid}): {last_error}')


def _parse_ps_line(line):
    parts4 = line.strip().split(None, 3)
    if len(parts4) == 4:
        try:
            return int(parts4[0]), int(parts4[1]), int(parts4[2]), parts4[3]
        except ValueError:
            pass
    parts3 = line.strip().split(None, 2)
    if len(parts3) < 3:
        return None
    try:
        return int(parts3[0]), None, int(parts3[1]), parts3[2]
    except ValueError:
        return None


# TODO(remove-when-upstream-fixed): Antigravity IDE's `extensions/agy` spawns
# `~/.gemini/bin/agy --hub` with stdin bound to `/dev/null` and without
# `--parent_pipe_path`. When the Extension Host (`Antigravity IDE Helper (Plugin)`)
# exits before its async `deactivate()` hook finishes, `agy --hub` is reparented
# to `launchd` (PPID == 1) and stays alive indefinitely. Remove this automatic
# orphan reaper once upstream Antigravity binds `agy --hub` to its parent lifetime.
def _terminate_orphaned_server(pid):
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def _has_running_trajectory(summaries):
    if not isinstance(summaries, dict):
        return False
    return any(
        isinstance(info, dict) and normalize_status(info.get('status')) == 'running'
        for info in summaries.values()
    )


def _drop_orphans_if_live_present(entries):
    live = [entry for entry in entries if not entry[1].get('orphaned')]
    if live:
        for pid, info in entries:
            if info.get('orphaned'):
                _terminate_orphaned_server(pid)
        return live
    return entries


def discover_servers(timeout=5):
    override_url = os.environ.get('AGENT_BRIDGE_AGY_URL')
    override_csrf = os.environ.get('AGENT_BRIDGE_AGY_CSRF')
    if override_url:
        if not override_csrf:
            raise DeliveryError('AGENT_BRIDGE_AGY_CSRF is required when AGENT_BRIDGE_AGY_URL is set')
        url = validate_override_url(override_url)
        data = rpc_call(url, override_csrf, 'GetAllCascadeTrajectories', {}, timeout=timeout)
        summaries = trajectory_summaries(data)
        if summaries is None:
            raise DeliveryError('Antigravity server did not return trajectorySummaries')
        return [{
            'pid': os.getpid(),
            'ppid': os.getppid(),
            'orphaned': False,
            'app_dir': 'antigravity',
            'host': 'desktop',
            'add_dirs': (),
            'url': url,
            'csrf': override_csrf,
            'summaries': summaries,
        }]

    uid = os.getuid()
    try:
        ps_out = subprocess.check_output(['ps', '-axo', 'pid=,ppid=,uid=,command='], text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as error:
        raise DeliveryError(f'Failed to inspect local processes for Antigravity: {error}') from None

    desktop_items = []
    legacy_ide_items = []
    hub_ide_items = []
    for line in ps_out.splitlines():
        row = _parse_ps_line(line)
        if not row:
            continue
        pid, ppid, proc_uid, cmd = row
        if proc_uid != uid:
            continue
        parsed = _parse_server_command(cmd)
        if not parsed:
            continue
        parsed['ppid'] = ppid
        parsed['orphaned'] = (ppid is not None and ppid <= 1)
        entry = (pid, parsed)
        if parsed['host'] == 'desktop':
            desktop_items.append(entry)
        elif parsed['is_agy_hub']:
            hub_ide_items.append(entry)
        else:
            legacy_ide_items.append(entry)

    if not desktop_items and not legacy_ide_items and not hub_ide_items:
        raise DeliveryError('Antigravity language_server (desktop or IDE) is not running')

    desktop_items = _drop_orphans_if_live_present(desktop_items)
    legacy_ide_items = _drop_orphans_if_live_present(legacy_ide_items)

    if len(desktop_items) > 1:
        raise DeliveryError(f'{len(desktop_items)} Antigravity antigravity language_server processes found; not choosing one')
    if len(legacy_ide_items) > 1:
        raise DeliveryError(f'{len(legacy_ide_items)} Antigravity antigravity-ide language_server processes found; not choosing one')

    servers = []
    last_error = None
    reaped_orphan = False
    for pid, info in (*desktop_items, *legacy_ide_items, *hub_ide_items):
        try:
            csrf = info['csrf']
            hub_port = info['hub_port']
            https_port = None
            if not csrf:
                descriptor = _read_hub_descriptor(pid, info['app_dir'], hub_port=hub_port, uid=uid)
                csrf = descriptor['csrf']
                hub_port = hub_port or descriptor['http_port']
                https_port = descriptor['https_port']
            candidate = _connect_candidate(
                pid,
                info['app_dir'],
                csrf,
                timeout=timeout,
                host=info['host'],
                add_dirs=info['add_dirs'],
                hub_port=hub_port,
                https_port=https_port,
                ppid=info.get('ppid'),
                orphaned=info.get('orphaned', False),
            )
        except DeliveryError as error:
            if info.get('orphaned'):
                _terminate_orphaned_server(pid)
                reaped_orphan = True
            else:
                last_error = error
            continue
        if candidate.get('orphaned') and not _has_running_trajectory(candidate.get('summaries')):
            _terminate_orphaned_server(pid)
            reaped_orphan = True
            continue
        servers.append(candidate)

    if not servers:
        if reaped_orphan and last_error is None:
            raise DeliveryError('Antigravity language_server (desktop or IDE) is not running')
        raise last_error or DeliveryError('Unable to connect to any Antigravity language_server')
    return servers


def discover_server(timeout=5):
    servers = discover_servers(timeout=timeout)
    for server in servers:
        if not server.get('orphaned'):
            return server
    return servers[0]


HOST_APP_DIRS = {'desktop': 'antigravity', 'ide': 'antigravity-ide'}


def _git_main_worktree(cwd):
    if not cwd:
        return None
    try:
        target = Path(cwd).expanduser().resolve()
    except (OSError, TypeError, ValueError):
        return None
    for candidate in (target, *target.parents):
        git_marker = candidate / '.git'
        try:
            if git_marker.is_file():
                first_line = git_marker.read_text(encoding='utf-8', errors='replace').splitlines()[0].strip()
                if first_line.startswith('gitdir:'):
                    raw_gitdir = first_line[len('gitdir:'):].strip()
                    if raw_gitdir:
                        gitdir = (candidate / raw_gitdir).resolve()
                        if gitdir.parent.name == 'worktrees' and gitdir.parent.parent.name == '.git':
                            return gitdir.parent.parent.parent.resolve()
        except (OSError, IndexError, ValueError):
            pass
        if candidate.parent.name == '.worktrees' and candidate.parent.parent != candidate.parent:
            sibling = candidate.parent.parent / candidate.name
            try:
                if (sibling / '.git').exists():
                    return sibling.resolve()
            except OSError:
                pass
    return None


def _server_matches_cwd(server, cwd):
    if not cwd or not isinstance(server, dict):
        return False
    try:
        target = Path(cwd).expanduser().resolve()
    except (OSError, TypeError, ValueError):
        return False
    main_repo = _git_main_worktree(target)
    for raw in server.get('add_dirs') or ():
        try:
            folder = Path(raw).expanduser().resolve()
        except (OSError, TypeError, ValueError):
            continue
        if target == folder or folder in target.parents:
            return True
        if main_repo is not None and (main_repo == folder or folder in main_repo.parents):
            return True
    return False


def discover_host_server(host='desktop', timeout=5, cwd=None):
    if host not in HOST_APP_DIRS:
        raise DeliveryError(f'Unknown Antigravity host {host!r}; use desktop or ide')
    servers = [s for s in discover_servers(timeout=timeout) if not s.get('orphaned')]
    candidates = [s for s in servers if server_host(s) == host]
    if not candidates:
        # Unified agy --hub and desktop servers share ~/.gemini/antigravity;
        # fall back across desktop and IDE so both hosts produce identical results.
        candidates = [s for s in servers if s.get('app_dir') == 'antigravity'] or list(servers)
    if not candidates:
        label = 'desktop' if host == 'desktop' else 'IDE'
        raise DeliveryError(f'Antigravity {label} language_server is not running')
    if cwd and len(candidates) > 1:
        target_cwd = str(Path(cwd).expanduser().resolve())
        exact = [s for s in candidates if target_cwd in (s.get('add_dirs') or ())]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            raise DeliveryError(f'{len(exact)} Antigravity IDE servers match workspace {target_cwd}; not choosing one')
        matched = [s for s in candidates if _server_matches_cwd(s, target_cwd)]
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            raise DeliveryError(f'{len(matched)} Antigravity IDE servers match workspace {target_cwd}; not choosing one')
        main_repo = _git_main_worktree(target_cwd)
        main_repo_str = str(main_repo) if main_repo is not None else None
        in_summary = [
            s for s in candidates
            if any(
                _summary_cwd(item) == target_cwd
                or (main_repo_str and (
                    _summary_cwd(item) == main_repo_str
                    or str(_git_main_worktree(_summary_cwd(item)) or '') == main_repo_str
                ))
                for item in (s.get('summaries') or {}).values()
                if isinstance(item, dict)
            )
        ]
        if len(in_summary) == 1:
            return in_summary[0]
    return candidates[0]


def discover_desktop_server(timeout=5):
    return discover_host_server('desktop', timeout=timeout)


def gemini_projects_dir():
    base = os.environ.get('GEMINI_CONFIG_DIR')
    if base:
        candidate = Path(base).expanduser()
        if (candidate / 'projects').is_dir():
            return candidate / 'projects'
        return candidate / 'config' / 'projects'
    return Path.home() / '.gemini' / 'config' / 'projects'


def _resource_folder_path(res):
    if not isinstance(res, dict):
        return None
    uri = res.get('folderUri')
    if not uri and isinstance(res.get('gitFolder'), dict):
        uri = res['gitFolder'].get('folderUri')
    return uri_to_path(uri)


def _project_default_paths(record):
    if not isinstance(record, dict):
        return ()
    paths = []
    for raw_path in record.get('workspacePaths') or ():
        if isinstance(raw_path, str) and raw_path.strip():
            try:
                folder_path = (
                    uri_to_path(raw_path)
                    if raw_path.startswith('file://')
                    else str(Path(raw_path).expanduser().resolve())
                )
            except (OSError, ValueError):
                folder_path = None
            if folder_path and folder_path not in paths:
                paths.append(folder_path)
    resources = record.get('projectResources', {}).get('resources')
    if isinstance(resources, list):
        for res in resources:
            folder_path = _resource_folder_path(res)
            if folder_path and folder_path not in paths:
                paths.append(folder_path)
    return tuple(paths)


def _find_project_environment_id(record, target_path_str):
    if not isinstance(record, dict) or not target_path_str:
        return None
    envs = record.get('environments', {}).get('environments')
    if not isinstance(envs, list):
        return None
    for env in envs:
        if not isinstance(env, dict):
            continue
        env_id = env.get('id')
        if not isinstance(env_id, str) or not env_id:
            continue
        resources = env.get('resources', {}).get('resources')
        if not isinstance(resources, list):
            continue
        for res in resources:
            if _resource_folder_path(res) == target_path_str:
                return env_id
    return None


def _load_project_record(project_id, projects_dir=None):
    if not isinstance(project_id, str) or not project_id:
        return None
    root = Path(projects_dir) if projects_dir else gemini_projects_dir()
    if not root.is_dir():
        return None
    direct = root / f'{project_id}.json'
    candidates = [direct] if direct.is_file() else sorted(root.glob('*.json'))
    for path in candidates:
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get('id') == project_id:
            return record
    return None


IGNORED_PROJECT_IDS = ('outside-of-project', 'default-cli-project')


def find_desktop_project_id(server, target_cwd, projects_dir=None):
    resolved_target = str(Path(target_cwd).expanduser().resolve())
    main_repo = _git_main_worktree(resolved_target)
    resolved_root = str(main_repo) if main_repo is not None else resolved_target

    summary_root_match = None
    summaries = server.get('summaries') if isinstance(server, dict) else None
    if isinstance(summaries, dict):
        for item in summaries.values():
            if not isinstance(item, dict):
                continue
            meta = item.get('trajectoryMetadata')
            project_id = meta.get('projectId') if isinstance(meta, dict) else None
            if not isinstance(project_id, str) or not project_id or project_id in IGNORED_PROJECT_IDS:
                continue
            cwd = extract_cwd(item.get('workspaces')) or extract_cwd(meta.get('workspaces'))
            if not cwd:
                continue
            resolved_cwd = str(Path(cwd).resolve())
            if resolved_cwd == resolved_target:
                return project_id
            if summary_root_match is None:
                cwd_root = _git_main_worktree(resolved_cwd)
                if resolved_cwd == resolved_root or (cwd_root is not None and str(cwd_root) == resolved_root):
                    summary_root_match = project_id

    root = Path(projects_dir) if projects_dir else gemini_projects_dir()
    worktree_match = None
    if root.is_dir():
        for path in sorted(root.glob('*.json')):
            try:
                record = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            project_id = record.get('id')
            if not isinstance(project_id, str) or not project_id or project_id in IGNORED_PROJECT_IDS:
                continue
            default_paths = _project_default_paths(record)
            if resolved_target in default_paths or _find_project_environment_id(record, resolved_target):
                return project_id
            if worktree_match is None and resolved_root != resolved_target and resolved_root in default_paths:
                worktree_match = project_id
    return worktree_match or summary_root_match


def _create_desktop_project(server, project_root, timeout=5):
    project_root = Path(project_root).expanduser().resolve()
    has_git = (project_root / '.git').exists()
    resource = (
        {'gitFolder': {'folderUri': project_root.as_uri()}}
        if has_git
        else {'folderUri': project_root.as_uri()}
    )
    project_id = str(uuid.uuid4())
    project_name = project_root.name or str(project_root)
    try:
        rpc_call(
            server['url'],
            server['csrf'],
            'CreateProject',
            {
                'project': {
                    'id': project_id,
                    'name': project_name,
                    'projectResources': {
                        'resources': [resource],
                    },
                    'isWorkspaceOnly': False,
                    'settings': {},
                },
            },
            timeout=timeout,
        )
        return project_id
    except DeliveryError:
        return None


def _resolve_project_env_config(server, project_id, target_path, projects_dir=None, timeout=5):
    if not isinstance(project_id, str) or not project_id:
        return None
    target_path = Path(target_path).expanduser().resolve()
    target_str = str(target_path)
    main_repo = _git_main_worktree(target_path)
    project_root = main_repo if main_repo is not None else target_path
    record = _load_project_record(project_id, projects_dir=projects_dir)
    default_paths = _project_default_paths(record) if record else ()

    if target_str in default_paths or (not default_paths and target_path == project_root):
        return {
            'projectId': project_id,
            'defaultProjectEnvironment': {},
        }

    env_id = _find_project_environment_id(record, target_str) if record else None
    if not env_id:
        env_id = str(uuid.uuid4())
        try:
            rpc_call(
                server['url'],
                server['csrf'],
                'AddEnvironmentToProject',
                {
                    'projectId': project_id,
                    'environment': {
                        'id': env_id,
                        'name': target_path.name or target_str,
                        'resources': {
                            'resources': [
                                {'folderUri': target_path.as_uri()},
                            ],
                        },
                    },
                },
                timeout=timeout,
            )
        except DeliveryError:
            return None
    return {
        'projectId': project_id,
        'environmentId': env_id,
    }


def build_default_agent_spec(model_enum):
    cascade_config = {
        'plannerConfig': {
            'planModel': model_enum,
            'conversational': {},
            'supportsLatexRendering': True,
        },
        'executorConfig': {
            'useCoreDirect': True,
        },
    }
    return {
        'builtinAgent': {
            'defaultAgent': {
                'isInteractive': True,
                'surface': 'AGENT_SURFACE_HUB',
            },
            'model': model_enum,
            'cascadeConfig': cascade_config,
        },
        'cascadeConfig': cascade_config,
    }


def resolve_model(server, requested_model=None, timeout=5):
    default_enum = 'MODEL_PLACEHOLDER_M418'
    configs = []
    try:
        data = rpc_call(server['url'], server['csrf'], 'GetCascadeModelConfigData', {}, timeout=timeout)
        if isinstance(data.get('clientModelConfigs'), list):
            configs = [c for c in data['clientModelConfigs'] if isinstance(c, dict)]
        override_enum = (
            data.get('defaultOverrideModelConfig', {})
            .get('modelOrAlias', {})
            .get('model')
        )
        if isinstance(override_enum, str) and override_enum:
            default_enum = override_enum
        elif configs:
            first_enum = configs[0].get('modelOrAlias', {}).get('model')
            if isinstance(first_enum, str) and first_enum:
                default_enum = first_enum
    except DeliveryError as error:
        text = str(error).lower()
        if 'unimplemented' not in text and 'http 404' not in text:
            raise

    if not requested_model:
        for cfg in configs:
            if cfg.get('modelOrAlias', {}).get('model') == default_enum:
                return {
                    'model_enum': default_enum,
                    'model_id': cfg.get('modelId') or default_enum,
                    'label': cfg.get('label'),
                }
        return {'model_enum': default_enum, 'model_id': default_enum, 'label': None}

    needle = str(requested_model).strip()
    folded = needle.casefold()
    for cfg in configs:
        model_enum = cfg.get('modelOrAlias', {}).get('model')
        model_id = cfg.get('modelId')
        label = cfg.get('label')
        if not isinstance(model_enum, str) or not model_enum:
            continue
        if (
            model_enum.casefold() == folded
            or (isinstance(model_id, str) and model_id.casefold() == folded)
            or (isinstance(label, str) and label.casefold() == folded)
        ):
            return {
                'model_enum': model_enum,
                'model_id': model_id or model_enum,
                'label': label,
            }

    if needle.startswith('MODEL_'):
        return {'model_enum': needle, 'model_id': needle, 'label': None}

    available = [c.get('modelId') for c in configs if isinstance(c.get('modelId'), str)]
    suffix = f" (available: {', '.join(available)})" if available else ''
    raise DeliveryError(f'Unknown Antigravity model {needle!r}{suffix}')


def _summary_cwd(item, fallback_cwd=None):
    if not isinstance(item, dict):
        return fallback_cwd
    meta = item.get('trajectoryMetadata')
    return (
        extract_cwd(item.get('workspaces'))
        or extract_cwd(meta.get('workspaces') if isinstance(meta, dict) else None)
        or fallback_cwd
    )


def _summary_related_paths(item):
    if not isinstance(item, dict):
        return ()
    paths = []
    meta = item.get('trajectoryMetadata') if isinstance(item.get('trajectoryMetadata'), dict) else {}
    ann = item.get('annotations') if isinstance(item.get('annotations'), dict) else {}
    for workspaces in (item.get('workspaces'), meta.get('workspaces')):
        if not isinstance(workspaces, list):
            continue
        for ws in workspaces:
            if isinstance(ws, dict):
                for key in ('workspaceFolderAbsoluteUri', 'gitRootAbsoluteUri'):
                    path = uri_to_path(ws.get(key))
                    if path and path not in paths:
                        paths.append(path)
    project_id = meta.get('projectId') or ann.get('projectId')
    if isinstance(project_id, str) and project_id and project_id not in IGNORED_PROJECT_IDS:
        record = _load_project_record(project_id)
        for path in _project_default_paths(record):
            if path not in paths:
                paths.append(path)
    return tuple(paths)


def _workspace_affinity(server, cwd, item=None):
    if server_host(server) == 'ide':
        add_dirs = server.get('add_dirs') or ()
        if add_dirs:
            if _server_matches_cwd(server, cwd):
                return 2
            if any(_server_matches_cwd(server, path) for path in _summary_related_paths(item)):
                return 2
            return 0
    return 1


def _is_archived(item):
    annotations = item.get('annotations') if isinstance(item, dict) else None
    return isinstance(annotations, dict) and annotations.get('archived') is True


def _parent_ids(item):
    meta = item.get('trajectoryMetadata') if isinstance(item, dict) else None
    if not isinstance(meta, dict):
        return ()
    ids = []
    for key in ('parentConversationId', 'rootConversationId'):
        raw = meta.get(key)
        if isinstance(raw, str) and raw:
            try:
                ids.append(str(uuid.UUID(raw)))
            except ValueError:
                pass
    return tuple(ids)


def _best_summaries_by_sid(servers):
    best_by_sid = {}
    for server in servers:
        summaries = server.get('summaries') if isinstance(server, dict) else None
        if not isinstance(summaries, dict):
            continue
        for cid, item in summaries.items():
            try:
                sid = str(uuid.UUID(cid))
            except ValueError:
                continue
            rank = _summary_rank(server, item)
            prev = best_by_sid.get(sid)
            if prev is None or rank > prev[0]:
                best_by_sid[sid] = (rank, server, item)
    return best_by_sid


def _is_effectively_archived(sid, item, summaries_by_sid):
    """True when `item` itself is archived, or it is a non-running descendant of an archived conversation."""
    if _is_archived(item):
        return True
    if not isinstance(item, dict) or not isinstance(summaries_by_sid, dict):
        return False
    if normalize_status(item.get('status')) == 'running':
        return False
    seen = {sid}
    stack = [pid for pid in _parent_ids(item) if pid not in seen]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        parent = summaries_by_sid.get(pid)
        if not isinstance(parent, dict):
            continue
        if _is_archived(parent):
            return True
        for ancestor_id in _parent_ids(parent):
            if ancestor_id not in seen:
                stack.append(ancestor_id)
    return False


def _summary_rank(server, item, fallback_cwd=None):
    if not isinstance(item, dict):
        return (0, 0, -1, '', '', 0, '', 0)
    is_running = 1 if normalize_status(item.get('status')) == 'running' else 0
    not_orphaned = 0 if (isinstance(server, dict) and server.get('orphaned')) else 1
    try:
        steps = int(item.get('stepCount') or 0)
    except (TypeError, ValueError):
        steps = 0
    modified = str(item.get('lastModifiedTime') or '')
    annotations = item.get('annotations') if isinstance(item.get('annotations'), dict) else {}
    archived_ts = str(annotations.get('archivalStatusTimestamp') or '')
    is_archived = 1 if annotations.get('archived') is True else 0
    view_ts = str(annotations.get('lastUserViewTime') or '')
    cwd = _summary_cwd(item, fallback_cwd)
    affinity = _workspace_affinity(server, cwd, item)
    return (is_running, not_orphaned, steps, modified, archived_ts, is_archived, view_ts, affinity)


def _describe_servers(servers):
    parts = []
    for server in servers:
        pid = server.get('pid') if isinstance(server, dict) else None
        host = server_host(server)
        add_dirs = (server.get('add_dirs') if isinstance(server, dict) else None) or ()
        detail = f"{host}: {', '.join(add_dirs)}" if add_dirs else host
        parts.append(f'pid {pid} ({detail})')
    return ', '.join(parts)


def _pick_summary_server(in_summaries, sid):
    running = [pair for pair in in_summaries if normalize_status(pair[1].get('status')) == 'running']
    if len(running) > 1:
        raise DeliveryError(
            f'Antigravity session {sid} matched multiple live servers: '
            f'{_describe_servers([pair[0] for pair in running])}'
        )
    ranked = sorted(
        in_summaries,
        key=lambda pair: _summary_rank(pair[0], pair[1]),
        reverse=True,
    )
    if len(ranked) > 1:
        top_rank = _summary_rank(ranked[0][0], ranked[0][1])
        tied = [pair for pair in ranked if _summary_rank(pair[0], pair[1]) == top_rank]
        if len(tied) > 1:
            app_dirs = {(pair[0].get('app_dir') or 'antigravity') if isinstance(pair[0], dict) else 'antigravity'
                        for pair in tied}
            # Multiple unified hubs sharing one app_data_dir load the same idle on-disk summary
            # for a third-folder trajectory that no server's --add-dir claims (affinity < 2).
            # Pick tied[0] — the exact server list_agy (`sessions`) attributes the session to.
            # When two servers both positively claim the workspace (affinity == 2) or use
            # distinct app_data_dirs, ownership is genuinely ambiguous: name the servers.
            if len(app_dirs) > 1 or top_rank[-1] >= 2:
                raise DeliveryError(
                    f'Antigravity session {sid} matched multiple live servers: '
                    f'{_describe_servers([pair[0] for pair in tied])}'
                )
    return ranked[0]


def agy_row(sid, item, pid, fallback_cwd=None, app_dir='antigravity', host=None):
    sid = str(uuid.UUID(sid))
    raw_status = item.get('status', 'unknown') if isinstance(item, dict) else 'unknown'
    cwd = _summary_cwd(item, fallback_cwd)
    surface = 'IDE' if (host == 'ide' or app_dir == 'antigravity-ide') else 'desktop'
    annotations = item.get('annotations') if isinstance(item, dict) and isinstance(item.get('annotations'), dict) else {}
    title = (item.get('summary') if isinstance(item, dict) else None) or annotations.get('title') or None
    return {
        'provider': 'agy',
        'id': sid,
        'name': title,
        'cwd': cwd,
        'status': normalize_status(raw_status),
        'reported_status': raw_status,
        'runtime_observed': True,
        'pid': pid,
        'updated_at': item.get('lastModifiedTime') if isinstance(item, dict) else None,
        'observed_at': observed_now(),
        'scope': f'Antigravity {surface} live trajectory registry',
    }


def list_agy(cwd=None, search=None, limit=100, timeout=5):
    servers = discover_servers(timeout=timeout)
    target_cwd = str(Path(cwd).expanduser().resolve()) if cwd else None
    best_by_sid = _best_summaries_by_sid(servers)
    best_items = {sid: item for sid, (_, _, item) in best_by_sid.items()}
    combined = sorted(
        (
            (server, sid, item)
            for sid, (_, server, item) in best_by_sid.items()
            if not _is_effectively_archived(sid, item, best_items)
        ),
        key=lambda entry: (entry[2].get('lastModifiedTime') or '') if isinstance(entry[2], dict) else '',
        reverse=True,
    )
    rows = []
    for server, sid, item in combined:
        row = agy_row(
            sid,
            item,
            server['pid'],
            app_dir=server.get('app_dir', 'antigravity'),
            host=server.get('host'),
        )
        if not row['cwd']:
            continue
        if target_cwd and str(Path(row['cwd']).resolve()) != target_cwd:
            continue
        if search and search.casefold() not in (row['name'] or '').casefold():
            continue
        rows.append(row)
    return {
        'sessions': rows[:limit],
        'more_available': len(rows) > limit,
        'warning': None,
        'scope': 'live trajectories in Antigravity IDE and desktop language_server instances with a workspace',
    }


def resolve_agy(sid, timeout=5, *, require_cwd=True):
    sid = str(uuid.UUID(sid))
    servers = discover_servers(timeout=timeout)
    best_items = {cid: item for cid, (_, _, item) in _best_summaries_by_sid(servers).items()}
    in_summaries = [
        (server, server['summaries'][sid])
        for server in servers
        if isinstance(server.get('summaries'), dict) and isinstance(server['summaries'].get(sid), dict)
    ]
    if in_summaries:
        candidates = [_pick_summary_server(in_summaries, sid)]
    else:
        candidates = [(server, None) for server in servers]

    matches = []
    last_error = None
    for server, summary_item in candidates:
        meta = None
        summary_cwd = _summary_cwd(summary_item)
        if not summary_cwd:
            try:
                meta_resp = rpc_call(
                    server['url'], server['csrf'], 'GetConversationMetadata',
                    {'conversationId': sid}, timeout=timeout,
                )
                meta = meta_resp.get('metadata')
                if not isinstance(meta, dict):
                    nested = meta_resp.get('response', {}).get('conversationMetadata', {})
                    meta = nested.get('metadata') if isinstance(nested, dict) else None
            except DeliveryError as error:
                last_error = error
                if not isinstance(summary_item, dict):
                    continue
        if not isinstance(meta, dict) and not isinstance(summary_item, dict) and not summary_cwd:
            continue
        meta_cwd = extract_cwd(meta.get('workspaces') if isinstance(meta, dict) else None)
        row = agy_row(
            sid,
            summary_item or {},
            server['pid'],
            fallback_cwd=summary_cwd or meta_cwd,
            app_dir=server.get('app_dir', 'antigravity'),
            host=server.get('host'),
        )
        row['archived'] = _is_effectively_archived(sid, summary_item, best_items)
        if require_cwd and not row['cwd']:
            last_error = DeliveryError(f'Antigravity session {sid} has no workspace directory')
            continue
        matches.append((server, row))

    if not matches:
        raise last_error or DeliveryError(f'Antigravity session {sid} is not found in any live desktop or IDE server')
    if len(matches) > 1:
        ranked_matches = sorted(
            matches,
            key=lambda pair: _workspace_affinity(pair[0], pair[1]['cwd']),
            reverse=True,
        )
        top_affinity = _workspace_affinity(ranked_matches[0][0], ranked_matches[0][1]['cwd'])
        second_affinity = _workspace_affinity(ranked_matches[1][0], ranked_matches[1][1]['cwd'])
        if top_affinity > second_affinity:
            return ranked_matches[0]
        tied_servers = [pair[0] for pair in ranked_matches
                        if _workspace_affinity(pair[0], pair[1]['cwd']) == top_affinity]
        raise DeliveryError(
            f'Antigravity session {sid} matched multiple live servers: {_describe_servers(tied_servers)}'
        )
    return matches[0]


def read_agy(sid, timeout=5):
    _, row = resolve_agy(sid, timeout=timeout)
    return {'session': row, 'warning': None}


def open_agy(cwd, title=None, model=None, timeout=5, host='desktop'):
    if not cwd or not str(cwd).strip():
        raise DeliveryError('Workspace --cwd is required to open an Antigravity session')
    target_path = Path(cwd).expanduser().resolve()
    if not target_path.is_dir():
        raise DeliveryError(f'Workspace directory does not exist: {target_path}')

    server = discover_host_server(host, timeout=timeout, cwd=str(target_path))
    model_info = resolve_model(server, model, timeout=timeout)
    project_id = find_desktop_project_id(server, str(target_path))
    if not project_id:
        project_root = _git_main_worktree(target_path) or target_path
        project_id = _create_desktop_project(server, project_root, timeout=timeout)
    project_env_config = (
        _resolve_project_env_config(server, project_id, target_path, timeout=timeout)
        if project_id else None
    )
    if project_id and not project_env_config:
        project_id = None

    cid = str(uuid.uuid4())
    base_payload = {
        'cascadeId': cid,
        'source': 'CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT',
        'requestedModel': model_info['model_enum'],
        'customAgentSpec': build_default_agent_spec(model_info['model_enum']),
    }

    start_resp = None
    if project_env_config:
        try:
            start_resp = rpc_call(
                server['url'],
                server['csrf'],
                'StartCascade',
                {
                    **base_payload,
                    'projectEnvConfig': project_env_config,
                },
                timeout=timeout,
            )
        except DeliveryError:
            project_id = None

    if start_resp is None:
        start_resp = rpc_call(
            server['url'],
            server['csrf'],
            'StartCascade',
            {
                **base_payload,
                'workspaceUris': [target_path.as_uri()],
            },
            timeout=timeout,
        )

    actual_cid = str(uuid.UUID(start_resp.get('cascadeId') or cid))
    clean_title = (str(title).strip() if isinstance(title, str) and title.strip()
                   else (target_path.name or str(target_path)))
    annotations = {'lastUserViewTime': observed_now(), 'title': clean_title}
    try:
        rpc_call(
            server['url'],
            server['csrf'],
            'UpdateConversationAnnotations',
            {
                'cascadeId': actual_cid,
                'annotations': annotations,
                'mergeAnnotations': True,
            },
            timeout=timeout,
        )
    except DeliveryError as error:
        text = str(error).lower()
        if 'unimplemented' not in text and 'http 404' not in text:
            raise

    _, row = resolve_agy(actual_cid, timeout=timeout)
    if clean_title and not row.get('name'):
        row['name'] = clean_title
    return {
        'created': True,
        'session': row,
        'model': model_info['model_id'],
        'model_enum': model_info['model_enum'],
        'project_id': project_id,
        'host': host,
        'warning': None,
    }


# --- Model read/switch (issue #13) ------------------------------------------
# The Antigravity panel labels a conversation's model from its last generator's
# plannerConfig, and its model picker sends cascadeConfig.plannerConfig.
# requestedModel with the next SendUserCascadeMessage. The bridge reads and
# writes the same two places; it never invents a separate setting.
PLANNER_ONLY_FIELDS = ('modelName', 'planModel', 'requestedModel')


class ModelSwitchError(DeliveryError):
    pass


def model_catalog(server, timeout=5):
    data = rpc_call(server['url'], server['csrf'], 'GetCascadeModelConfigData', {}, timeout=timeout)
    rows = data.get('clientModelConfigs')
    return [c for c in rows if isinstance(c, dict)] if isinstance(rows, list) else []


def describe_model(catalog, model_enum):
    for cfg in catalog:
        if cfg.get('modelOrAlias', {}).get('model') == model_enum:
            return {'model': cfg.get('modelId') or model_enum, 'model_enum': model_enum, 'label': cfg.get('label')}
    return {'model': model_enum, 'model_enum': model_enum, 'label': None}


def last_generator(server, sid, steps, timeout=5):
    """The newest generator entry without fetching the whole history.

    generatorMetadataOffset skips that many entries, and there are never more
    generators than steps, so probe downward from stepCount with a doubling gap.
    Returns (entry or None, count).
    """
    gap, offset = 1, 0
    while True:
        offset = max(0, steps - gap)
        rows = rpc_call(server['url'], server['csrf'], 'GetCascadeTrajectoryGeneratorMetadata',
                        {'cascadeId': sid, 'generatorMetadataOffset': offset},
                        timeout=timeout).get('generatorMetadata') or []
        if rows or offset == 0:
            return (rows[-1] if rows else None), offset + len(rows)
        gap *= 2


def generator_model(entry):
    if not isinstance(entry, dict):
        return None
    planner = entry.get('plannerConfig') if isinstance(entry.get('plannerConfig'), dict) else {}
    requested = planner.get('requestedModel') if isinstance(planner.get('requestedModel'), dict) else {}
    for value in (planner.get('planModel'), requested.get('model'),
                  (entry.get('chatModel') or {}).get('model') if isinstance(entry.get('chatModel'), dict) else None):
        if isinstance(value, str) and value:
            return value
    return None


def read_model_at(server, sid, summary, timeout=5):
    steps = int(summary.get('stepCount') or 0) if isinstance(summary, dict) else 0
    entry, count = last_generator(server, sid, steps, timeout) if steps else (None, 0)
    model_enum = generator_model(entry)
    if not model_enum:
        return {'model': 'unknown', 'reason': 'no generator has run in this conversation yet', 'generators': count}
    return {**describe_model(model_catalog(server, timeout), model_enum),
            'source': 'last generator plannerConfig (the panel model label)', 'generators': count}


def read_model(sid, timeout=5):
    sid = str(uuid.UUID(sid))
    server, row = resolve_agy(sid, timeout=timeout)
    summary = server['summaries'].get(sid) or {}
    return {'session': sid, 'status': row['status'], **read_model_at(server, sid, summary, timeout)}


def switch_config(entry, model_enum):
    """The conversation's own last plannerConfig with only the model changed.

    Sending a bare config resets the rest of the planner (measured: knowledge
    on -> off), so start from what the conversation last ran with.
    """
    planner = entry.get('plannerConfig') if isinstance(entry, dict) else None
    if not isinstance(planner, dict) or not planner:
        raise ModelSwitchError('Antigravity conversation has no planner configuration to preserve; '
                               'let it run one turn before switching its model')
    planner = {k: v for k, v in planner.items() if k not in PLANNER_ONLY_FIELDS}
    planner['requestedModel'] = {'model': model_enum}
    return {'plannerConfig': planner}


def set_model(sid, model, timeout=30, poll=1.0):
    """Switch an idle conversation's model; the switch runs one invocation.

    One attempt. A rejected request changes nothing; a request whose outcome is
    unknown is reported uncertain and never resent.
    """
    if not isinstance(model, str) or not model.strip():
        raise ModelSwitchError('--set must be a nonempty model name')
    sid = str(uuid.UUID(sid))
    server, row = resolve_agy(sid, timeout=min(timeout, 10))
    if row['status'] != 'idle':
        raise ModelSwitchError(f"Antigravity conversation is {row['status']}; a model switch is accepted only while it is idle")
    catalog = model_catalog(server, timeout=min(timeout, 10))
    target = resolve_model(server, model, timeout=min(timeout, 10))
    summary = server['summaries'].get(sid) or {}
    entry, count = last_generator(server, sid, int(summary.get('stepCount') or 0), min(timeout, 10))
    previous = generator_model(entry)
    before = describe_model(catalog, previous) if previous else {'model': 'unknown'}
    if previous == target['model_enum']:
        return {'session': sid, **describe_model(catalog, previous), 'previous_model': before['model'],
                'changed': False, 'applies': 'already current; nothing was sent'}
    frame = {'cascadeId': sid, 'cascadeConfig': switch_config(entry, target['model_enum']),
             'deliveryStrategy': NEXT_INVOCATION}
    try:
        rpc_call(server['url'], server['csrf'], 'SendUserCascadeMessage', frame, timeout=min(timeout, 10))
    except DeliveryError as error:
        # An HTTP status means the server answered and refused; anything else may have landed.
        raise ModelSwitchError(f'Antigravity did not accept the model switch: {error}',
                               uncertain=' HTTP ' not in str(error)) from None
    deadline = time.monotonic() + timeout
    current = None
    def switched(**state):
        return {'session': sid, **describe_model(catalog, current), 'previous_model': before['model'],
                'changed': True, 'applies': 'now; the switch ran one invocation without a user step', **state}

    while True:
        try:
            summary = (rpc_call(server['url'], server['csrf'], 'GetAllCascadeTrajectories', {}, timeout=10)
                       .get('trajectorySummaries') or {}).get(sid, {})
            latest, latest_count = last_generator(server, sid, int(summary.get('stepCount') or 0), 10)
        except DeliveryError as error:
            if current is None:
                raise
            # The switch is already confirmed; only the busy state is unknown.
            return switched(generators_spent=spent, status_after='unknown', busy_after=None,
                            warning=f'The switch landed, but its busy state could not be read: {error}')
        if current is None and latest_count > count and generator_model(latest):
            current = generator_model(latest)
            spent = latest_count - count
            if current != target['model_enum']:
                raise ModelSwitchError(f"Antigravity reads back model {describe_model(catalog, current)['model']!r}, "
                                       f"not {target['model_id']!r}", uncertain=True)
        status = normalize_status(summary.get('status'))
        if current is not None and (status == 'idle' or time.monotonic() >= deadline):
            # The switch is a real turn on the new model (#21): measured 2-8
            # generators and 10-90 s busy. Report what it spent and whether the
            # conversation is still working, so a caller does not retry blindly.
            return switched(generators_spent=latest_count - count, status_after=status, busy_after=status != 'idle')
        if current is None and time.monotonic() >= deadline:
            raise ModelSwitchError('The switch was sent but no new invocation was observed before the timeout; '
                                   'read the model again before resolving', uncertain=True)
        time.sleep(poll)


def build_frame(route, sender, project, text):
    sid = str(uuid.UUID(route['session']))
    label = f"{project or route.get('project') or 'unknown'}/{sender or 'peer'}"
    origin = 'agent-bridge:' + (ORIGIN_CHARS.sub('-', label)[:180] or 'unknown')
    clean_sender = re.sub(r'[\r\n]', ' ', str(sender or 'peer')).strip() or 'peer'
    return {
        'recipient': sid,
        'senderId': origin,
        'displayTitle': f'agent-bridge ({clean_sender})',
        'content': text,
    }


def build_wake_frame(sid):
    return {
        'cascadeId': str(uuid.UUID(sid)),
        'deliveryStrategy': NEXT_INVOCATION,
    }


def wake_session(url, csrf, sid, initial_status=None, timeout=5):
    """Nudge an Antigravity cascade so an inbox message is consumed without delay.

    On lsVersion 2.34.0+, SendUserCascadeMessage with empty items and
    NEXT_INVOCATION returns HTTP 200 {} for both IDLE and RUNNING cascades.
    Older servers (or cascades tearing down a previous turn) return one of
    BENIGN_WAKE_ERRORS, which resolves to 'running'. Any other server rejection
    returns 'rejected'; transport or response-decode failures return 'failed'.
    """
    frame = build_wake_frame(sid)
    for attempt in range(2 if initial_status == 'running' else 1):
        if attempt:
            time.sleep(WAKE_RETRY_DELAY)
        try:
            rpc_call(url, csrf, 'SendUserCascadeMessage', frame, timeout=timeout)
            return 'woke'
        except DeliveryError as error:
            text = str(error).lower()
            if any(marker in text for marker in BENIGN_WAKE_ERRORS):
                if attempt == 0 and initial_status == 'running':
                    continue
                return 'running'
            if error.rejected or not any(marker in text for marker in TRANSPORT_WAKE_ERRORS):
                return 'rejected'
            return 'failed'
    return 'running'


def fallback_delivery_title(text, route, target):
    if isinstance(text, str) and text.strip():
        body = text
        if body.startswith('[agent-bridge peer message |') and '\n\n' in body:
            body = body.split('\n\n', 1)[1]
        for raw_line in body.splitlines():
            line = re.sub(r'^#+\s*', '', raw_line.strip()).strip()
            if line and not line.startswith('Answer through the bridge,'):
                return line[:120]
    for candidate in (route.get('name') if isinstance(route, dict) else None,
                      Path(target['cwd']).name if isinstance(target, dict) and target.get('cwd') else None):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()[:120]
    return None


def deliver(route, message_id, text, sender=None, project=None, timeout=10, dry_run=False):
    mutation_sent = False
    try:
        sid = str(uuid.UUID(route['session']))
        server, target = resolve_agy(sid, timeout=timeout)
        if target.get('archived') is True:
            raise DeliveryError(f'Antigravity session {sid} is archived; unarchive it or open a new session')
        if route.get('cwd') and Path(target['cwd']).resolve() != Path(route['cwd']).expanduser().resolve():
            raise DeliveryError('Resolved Antigravity session cwd differs from the registered route')
        frame = build_frame(route, sender, project, text)
        wake_frame = build_wake_frame(sid)
        if dry_run:
            return {
                'sent': False,
                'transport': 'agy',
                'session': sid,
                'pid': server['pid'],
                'method': 'SendAgentMessage',
                'frame': frame,
                'wake_frame': wake_frame,
            }
        mutation_sent = True
        rpc_call(server['url'], server['csrf'], 'SendAgentMessage', frame, timeout=timeout)
        wake_state = wake_session(server['url'], server['csrf'], sid, target['status'], timeout=timeout)
        if not target.get('name'):
            auto_title = fallback_delivery_title(text, route, target)
            if auto_title:
                try:
                    rpc_call(
                        server['url'],
                        server['csrf'],
                        'UpdateConversationAnnotations',
                        {
                            'cascadeId': sid,
                            'annotations': {'title': auto_title},
                            'mergeAnnotations': True,
                        },
                        timeout=timeout,
                    )
                except DeliveryError:
                    pass
        return {
            'session': sid,
            'pid': server['pid'],
            'status': target['status'],
            'method': 'SendAgentMessage',
            'wake': wake_state,
        }
    except DeliveryError as error:
        if mutation_sent:
            error.uncertain = True
        raise
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise DeliveryError(f'Antigravity delivery failed: {error}', uncertain=mutation_sent) from None



# --- Closing and archiving ----------------------------------------------------
# Default `bridge.py close` calls close_agy(), which verifies the turn is idle
# and detaches without setting `archived: true` so the conversation stays in the
# active conversation stack across both IDE and Desktop, matching Claude and Codex.
# Passing `--archive` calls archive_agy() to hide the conversation from the sidebar.
class CloseBusy(DeliveryError):
    """The target turn is running and no close or archive was attempted."""


def close_agy(sid, timeout=5):
    _, row = resolve_agy(sid, timeout=timeout, require_cwd=False)
    if row['status'] == 'running':
        raise CloseBusy(f'Antigravity session {sid} is running; close it after the turn ends')
    return {
        'closed': True,
        'method': 'detach',
        'archived': False,
        'session': row['id'],
        'host': 'agy',
        'resumable': True,
        'note': 'The transcript is kept in the Antigravity sidebar; sending a message in that session resumes the same session.',
    }


def archive_agy(sid, timeout=5):
    server, row = resolve_agy(sid, timeout=timeout, require_cwd=False)
    if row['status'] == 'running':
        raise CloseBusy(f'Antigravity session {sid} is running; archive it after the turn ends')
    try:
        rpc_call(server['url'], server['csrf'], 'UpdateConversationAnnotations',
                 {'cascadeId': row['id'], 'annotations': {'archived': True}, 'mergeAnnotations': True},
                 timeout=timeout)
    except DeliveryError as error:
        # The update may have been applied before the failure; never resend it.
        raise ArchiveUncertain(f'Archive request failed after it was sent; the outcome is unknown: {error}') from None
    try:
        data = rpc_call(server['url'], server['csrf'], 'GetAllCascadeTrajectories', {}, timeout=timeout)
        annotations = ((trajectory_summaries(data) or {}).get(row['id']) or {}).get('annotations') or {}
    except DeliveryError as error:
        raise ArchiveUncertain(f'Archive was sent but could not be read back: {error}') from None
    if annotations.get('archived') is not True:
        raise ArchiveUncertain('Archive was sent but the conversation does not read back as archived')
    return {'closed': True, 'method': 'archive', 'archived': True, 'session': row['id'], 'host': server.get('app_dir'),
            'archived_at': annotations.get('archivalStatusTimestamp'), 'restore_confirmed': False,
            'note': 'Hidden from the agent panel. Restoring from outside the panel is not confirmed; '
                    'permanent deletion is left to the owner.'}


class ArchiveUncertain(DeliveryError):
    pass


# --- Provider failure detection and stalled-turn wake (#106) ------------------

DEFAULT_FAILURE_INTERVAL = 10

# Terminal shouldShowUser error substrings eligible for an automatic empty-items wake (#106).
# Keep wake-eligible strings in this single constant so a later transient class is a one-line addition.
WAKE_ELIGIBLE_ERROR_SUBSTRINGS = (
    'http2: timeout awaiting response headers',
)


def _parse_step_time(step):
    meta = step.get('metadata') if isinstance(step, dict) else None
    raw = meta.get('createdAt') if isinstance(meta, dict) else None
    if not isinstance(raw, str) or not 1 <= len(raw) <= 64:
        return None
    try:
        parsed = datetime.fromisoformat(raw[:-1] + '+00:00' if raw.endswith('Z') else raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    seconds = parsed.timestamp()
    if not 0 <= seconds <= 253402300799:
        return None
    return parsed.astimezone(timezone.utc).isoformat()


def _wake_failure_kind(short_error):
    if not isinstance(short_error, str) or not short_error:
        return None
    for pattern in WAKE_ELIGIBLE_ERROR_SUBSTRINGS:
        if isinstance(pattern, str) and pattern and pattern in short_error:
            if pattern == 'http2: timeout awaiting response headers':
                return 'provider_header_timeout'
            slug = re.sub(r'[^a-z0-9]+', '_', pattern.lower()).strip('_')[:64]
            return f'provider_{slug}' if slug else 'provider_transient_timeout'
    return None


def valid_failure_kind(kind):
    if not isinstance(kind, str) or not kind:
        return False
    allowed = {'provider_header_timeout', 'response_header_timeout', 'terminal_error'}
    for pattern in WAKE_ELIGIBLE_ERROR_SUBSTRINGS:
        mapped = _wake_failure_kind(pattern)
        if mapped:
            allowed.add(mapped)
    return kind in allowed


def select_summary_server(servers, sid, cwd=None):
    """Select the live server and trajectory summary for `sid` from an existing poll."""
    try:
        sid = str(uuid.UUID(sid))
    except (ValueError, TypeError, AttributeError):
        return None, None
    expected_cwd = None
    if isinstance(cwd, str) and cwd.strip():
        try:
            expected_cwd = Path(cwd).expanduser().resolve()
        except OSError:
            expected_cwd = None
    in_summaries = []
    for server in servers or ():
        summaries = server.get('summaries') if isinstance(server, dict) else None
        summary = summaries.get(sid) if isinstance(summaries, dict) else None
        if not isinstance(summary, dict):
            continue
        summary_cwd = _summary_cwd(summary)
        if expected_cwd is not None and summary_cwd:
            try:
                if Path(summary_cwd).resolve() != expected_cwd:
                    continue
            except OSError:
                continue
        in_summaries.append((server, summary))
    if not in_summaries:
        return None, None
    try:
        return _pick_summary_server(in_summaries, sid)
    except DeliveryError:
        return None, None


def read_tail_steps(server, sid, step_count, timeout=5):
    """Fetch only the tail step (`stepOffset = step_count - 1`) for an idle session."""
    if type(step_count) is not int or step_count < 1:
        return []
    sid = str(uuid.UUID(sid))
    data = rpc_call(
        server['url'],
        server['csrf'],
        'GetCascadeTrajectorySteps',
        {'cascadeId': sid, 'stepOffset': step_count - 1},
        timeout=timeout,
    )
    steps = data.get('steps') if isinstance(data, dict) else None
    return steps if isinstance(steps, list) else []


def classify_tail_steps(steps, step_count, sid=None):
    """Classify the tail step of an IDLE Antigravity trajectory."""
    if not isinstance(steps, list) or not steps or type(step_count) is not int or step_count < 1:
        return None
    step_index = step_count - 1
    turn_id = f'agy:{step_index}'
    first = steps[0]
    if not isinstance(first, dict):
        return None
    if first.get('type') != 'CORTEX_STEP_TYPE_ERROR_MESSAGE':
        return {'outcome': 'non_error', 'step_index': step_index, 'step_count': step_count, 'turn_id': turn_id}
    error_message = first.get('errorMessage')
    if not isinstance(error_message, dict) or error_message.get('shouldShowUser') is not True:
        return {'outcome': 'transient_attempt', 'step_index': step_index, 'step_count': step_count, 'turn_id': turn_id}
    err_obj = error_message.get('error') if isinstance(error_message.get('error'), dict) else {}
    short_error = (
        err_obj.get('shortError')
        or err_obj.get('modelErrorMessage')
        or err_obj.get('userErrorMessage')
        or ''
    )
    raw_id = err_obj.get('errorId')
    has_error_id = (
        isinstance(raw_id, str)
        and bool(raw_id.strip())
        and len(raw_id.strip()) <= 128
        and not any(c.isspace() for c in raw_id.strip())
    )
    error_id = raw_id.strip() if has_error_id else f'{sid or "agy"}:{step_index}'
    failed_at = _parse_step_time(first)
    wake_kind = _wake_failure_kind(short_error)
    has_trailing_step = len(steps) != 1
    step_not_done = first.get('status') != 'CORTEX_STEP_STATUS_DONE'
    if wake_kind is None:
        if has_trailing_step or step_not_done:
            return {'outcome': 'non_terminal', 'step_index': step_index, 'step_count': step_count, 'turn_id': turn_id}
        return {
            'outcome': 'notify_only',
            'kind': 'terminal_error',
            'step_index': step_index,
            'step_count': step_count,
            'turn_id': turn_id,
            'error_id': error_id,
            'failed_at': failed_at,
        }
    if has_trailing_step or step_not_done or not has_error_id:
        reason = 'trailing_step' if has_trailing_step else ('step_not_done' if step_not_done else 'missing_error_id')
        return {
            'outcome': 'unsafe',
            'reason': reason,
            'kind': wake_kind,
            'step_index': step_index,
            'step_count': step_count,
            'turn_id': turn_id,
            'error_id': error_id,
            'failed_at': failed_at,
        }
    return {
        'outcome': 'wake',
        'kind': wake_kind,
        'step_index': step_index,
        'step_count': step_count,
        'turn_id': turn_id,
        'error_id': error_id,
        'failed_at': failed_at,
    }


def agy_fingerprint(sid, classified):
    value = dict(
        session=str(uuid.UUID(sid)),
        outcome=classified.get('outcome'),
        kind=classified.get('kind'),
        step_index=classified.get('step_index'),
        step_count=classified.get('step_count'),
        turn_id=classified.get('turn_id'),
        error_id=classified.get('error_id'),
        failed_at=classified.get('failed_at'),
    )
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def wake_failed_turn(route, turn_id, fingerprint, reserve, timeout=5):
    """Recheck the live Antigravity trajectory and tail step, durably reserve, then wake once."""
    import codex_failures
    mutation_sent = False
    try:
        sid = str(uuid.UUID(route['session']))
        servers = discover_servers(timeout=timeout)
        server, summary = select_summary_server(servers, sid, route.get('cwd'))
        if server is None or summary is None:
            raise codex_failures.RetryRefused('server_or_trajectory_missing')
        if normalize_status(summary.get('status')) != 'idle':
            raise codex_failures.RetryRefused('trajectory_not_idle')
        try:
            step_count = int(summary.get('stepCount') or 0)
        except (ValueError, TypeError):
            step_count = 0
        if step_count < 1 or f'agy:{step_count - 1}' != turn_id:
            raise codex_failures.RetryRefused('newer_step_or_changed_count')
        steps = read_tail_steps(server, sid, step_count, timeout=timeout)
        classified = classify_tail_steps(steps, step_count, sid=sid)
        if classified is None or classified.get('outcome') != 'wake':
            raise codex_failures.RetryRefused('tail_step_not_wake_eligible')
        if agy_fingerprint(sid, classified) != fingerprint:
            raise codex_failures.RetryRefused('intervening_input_or_changed_step')
        reserve()
        mutation_sent = True
        wake_state = wake_session(server['url'], server['csrf'], sid, initial_status='idle', timeout=timeout)
        if wake_state != 'woke':
            raise DeliveryError('Antigravity wake outcome was not confirmed', True)
        return turn_id
    except codex_failures.RetryRefused:
        raise
    except DeliveryError as error:
        error.uncertain = error.uncertain or mutation_sent
        raise
    except (OSError, KeyError, TypeError, ValueError):
        raise DeliveryError('Antigravity continuation transport or payload failed', mutation_sent) from None


class AgyRetryMonitor:
    """Per-session failure observer and guarded wake continuation monitor for `agy` routes."""

    def __init__(self, state, policy=None, clock=time.time):
        self.state, self.policy, self.clock = state, policy, clock
        self.cached_steps = {}
        self._woken_in_pass = set()

    async def action(self, notice, action, *, admit=None, **fields):
        return await self.state.action_async(dict(op='provider-retry', id=notice['id'], action=action,
                                                  at=self.clock(), **fields), admit=admit)

    async def stop(self, notice, event, kind):
        return await self.action(notice, 'stop', event=event, kind=kind)

    async def check_route(self, route, servers=None):
        import codex_failures
        notice = codex_failures.retry_notice(self.state, route)
        if notice and notice['provider_retry']['status'] == 'reserved':
            await self.stop(notice, provider_failures.UNCERTAIN, 'broker_restarted_during_reservation')
            return
        sid = str(uuid.UUID(route['session']))
        if servers is None:
            self._woken_in_pass = set()
            servers = await asyncio.to_thread(discover_servers)
        elif sid in self._woken_in_pass:
            return
        server, summary = select_summary_server(servers, sid, route.get('cwd'))
        if server is None or summary is None:
            return
        status = normalize_status(summary.get('status'))
        try:
            step_count = int(summary.get('stepCount') or 0)
        except (ValueError, TypeError):
            step_count = 0

        # 1. Check wake acceptance from the previous poll window.
        if notice and notice['provider_retry']['status'] == 'accepted':
            failed_step_count = int(notice['provider_retry']['turn_id'].split(':', 1)[1]) + 1
            if status != 'running' and step_count <= failed_step_count:
                await self.stop(notice, provider_failures.UNCERTAIN, 'wake_not_accepted')
                return
            if status != 'idle':
                return

        # 2. Never inspect or wake while RUNNING (including internal attempts 1-8).
        if status != 'idle':
            if notice and notice['provider_retry']['status'] == 'waiting':
                await self.stop(notice, provider_failures.UNSAFE, 'native_retry_or_changed_turn')
            return

        if step_count < 1:
            if notice and notice['provider_retry']['status'] == 'waiting':
                await self.stop(notice, provider_failures.UNSAFE, 'native_retry_or_changed_turn')
            return

        # 3. Fetch the tail step only when IDLE and stepCount changed.
        cached = self.cached_steps.get(sid)
        if cached is None or cached[0] != step_count:
            steps = await asyncio.to_thread(read_tail_steps, server, sid, step_count)
            classified = classify_tail_steps(steps, step_count, sid=sid)
            self.cached_steps[sid] = (step_count, classified)
        else:
            classified = cached[1]

        if classified is None or classified['outcome'] in ('transient_attempt', 'non_terminal'):
            if notice and notice['provider_retry']['status'] in ('waiting', 'accepted'):
                await self.stop(notice, provider_failures.UNSAFE, 'native_retry_or_changed_turn')
            return

        if classified['outcome'] == 'non_error':
            if notice and classified['turn_id'] != json.loads(notice['body'])['turn_id']:
                await self.action(notice, 'reset', turn_id=classified['turn_id'])
            elif notice and notice['provider_retry']['status'] == 'waiting':
                await self.stop(notice, provider_failures.UNSAFE, 'native_retry_or_changed_turn')
            return

        failure = dict(kind=classified['kind'], failed_at=classified['failed_at'],
                       turn_id=classified['turn_id'], error_id=classified['error_id'])
        source = codex_failures.last_sender_message(self.state, route)
        detected = await self.state.action_async(dict(op='provider-failure', expected_route=route,
            source_message_id=source['id'] if source else None, failure=failure))

        if classified['outcome'] == 'notify_only':
            if notice and notice['provider_retry']['status'] in ('waiting', 'accepted'):
                await self.stop(notice, provider_failures.UNSAFE, 'non_wake_terminal_error')
            return

        if self.policy is None:
            return

        fingerprint = agy_fingerprint(sid, classified)
        if notice is None or notice['provider_retry']['status'] == 'recovered':
            notice = await self.action(detected, 'arm', fingerprint=fingerprint,
                                 backoff=list(self.policy.backoff), cap=self.policy.cap)

        if classified['outcome'] == 'unsafe':
            await self.stop(notice, provider_failures.UNSAFE, classified.get('reason') or 'unsafe_tail_step')
            return

        control = notice['provider_retry']
        if self.state.correspondence is not None and self.state.correspondence.loss:
            await self.stop(notice, provider_failures.UNCERTAIN, 'correspondence_checkpoint_lost')
            return

        if control['status'] == 'accepted':
            notice = await self.action(notice, 'wait', failure=failure, fingerprint=fingerprint)
            control = notice['provider_retry']

        if control['status'] != 'waiting':
            return

        if control['turn_id'] != failure['turn_id'] or control['fingerprint'] != fingerprint:
            await self.stop(notice, provider_failures.UNSAFE, 'intervening_input_or_changed_step')
            return

        if self.clock() < control['next_at']:
            return

        loop = asyncio.get_running_loop()
        cancelled = threading.Event()
        reserve = codex_failures.reservation_callback(loop, cancelled, self.action, notice, control['fingerprint'])
        try:
            accepted = await asyncio.to_thread(wake_failed_turn, notice['return_route'],
                                               control['turn_id'], control['fingerprint'], reserve)
            current = self.state.get(notice['id'])
            await self.action(current, 'finish', reservation_id=current['provider_retry']['reservation_id'],
                        outcome='accepted', turn_id=accepted)
            self._woken_in_pass.add(sid)
        except codex_failures.RetryRefused as error:
            await self.stop(self.state.get(notice['id']), provider_failures.UNSAFE, str(error))
        except DeliveryError as error:
            event = provider_failures.UNCERTAIN if error.uncertain else provider_failures.UNSAFE
            await self.stop(self.state.get(notice['id']), event,
                      'delivery_outcome_unknown' if error.uncertain else 'continuation_prewrite_failed')
        except asyncio.CancelledError:
            cancelled.set()
            await codex_failures.stop_cancelled_reservation(self.state, notice, self.action)
            raise

    async def check_routes(self, routes=None):
        import codex_failures
        if routes is None:
            routes = [route for route in list(self.state.endpoints.values()) if route['transport'] == 'agy']
        self._woken_in_pass = set()
        pending_routes = []
        for route in routes:
            if route.get('transport') != 'agy':
                continue
            notice = codex_failures.retry_notice(self.state, route)
            if notice and notice['provider_retry']['status'] == 'reserved':
                try:
                    await self.stop(notice, provider_failures.UNCERTAIN, 'broker_restarted_during_reservation')
                except (ValueError, OSError, TypeError, KeyError, AttributeError):
                    pass
                continue
            pending_routes.append(route)
        if not pending_routes:
            return
        try:
            servers = await asyncio.to_thread(discover_servers)
        except (ValueError, OSError, TypeError, KeyError, AttributeError):
            return
        for route in pending_routes:
            try:
                await self.check_route(route, servers=servers)
            except (ValueError, OSError, TypeError, KeyError, AttributeError):
                continue


async def observe_agy_failures(state, interval, policy=None):
    """Read each registered Antigravity session once per server pass and notify its last retained sender."""
    monitor = AgyRetryMonitor(state, policy)
    while True:
        await asyncio.sleep(interval)
        await monitor.check_routes()

