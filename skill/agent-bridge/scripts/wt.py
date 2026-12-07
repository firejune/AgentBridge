#!/usr/bin/env python3
"""Agent worktrees: one root, one way in (new, adopt) and one way out (remove, sweep by live use).

Git state cannot tell whether a worktree is in use, so sweep removes a worktree
only when it is clean, its work has landed on the base branch, its owner
session is not alive, and no live session cwd and no open file is inside it.
Explicit removal can retain an unproven branch tip in a local Git ref. Sweep
expires that ref only after the exact commit is reachable from the origin base.
Landing checks base content and merged PR heads (exact tip, rebase patch-id twin,
or ancestor of a squash-merged train head): squash merges never make the branch
an ancestor of the base. This module depends on sessions.py only for live
session discovery, so it can be split out without touching messaging.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sessions

OWNER_FILE = 'OWNER.json'
CLOSED_REFS = 'refs/bridge/closed/'
ORIGIN_REFS = 'refs/remotes/origin/'
EXACT_HISTORY_ENV = {'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_GRAFT_FILE': os.devnull,
                     'GIT_NO_LAZY_FETCH': '1'}
ROOT_ENV = 'AGENT_BRIDGE_WT_ROOT'
WORKSPACE_ENV = 'AGENT_BRIDGE_WORKSPACE'
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')
HEX_SHA = re.compile(r'[0-9a-fA-F]{7,40}')
PR_SPEC = re.compile(r'(?:#|.*/pull/)(\d+)/?$')
AUTO_FETCH_LIMIT = 20
PROVIDERS = ('claude', 'codex', 'agy')
# Session ids the harnesses export to their own shells.
SESSION_ENV = (('claude', 'CLAUDE_CODE_SESSION_ID'), ('codex', 'CODEX_THREAD_ID'))
# Codex thread state when the shared app-server observed it; notLoaded is the only dead one.
CODEX_DEAD = {'notLoaded'}


class WorktreeError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def git(cwd, *args, check=True, env=None):
    result = subprocess.run(['git', '-C', str(cwd), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, env={**os.environ, **env} if env else None,
                            text=True, timeout=60)
    if check and result.returncode:
        raise WorktreeError(f'git {" ".join(args)} failed in {cwd}: {result.stderr.strip()[-500:]}')
    return result


def out(cwd, *args):
    return git(cwd, *args).stdout.strip()


def inside(path, folder):
    """True when path is folder or below it (both resolved)."""
    try:
        path = Path(path).expanduser().resolve()
    except (OSError, TypeError, ValueError):
        return False
    return path == folder or folder in path.parents


def check_name(kind, value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise WorktreeError(f'{kind} must match {NAME.pattern}: {value!r}')
    return value


def slugify(text):
    return re.sub(r'-+', '-', re.sub(r'[^a-z0-9]+', '-', text.lower())).strip('-')[:40].strip('-')


# --- Locations ---------------------------------------------------------------

def main_checkout(path):
    """The main working tree of the repository that holds path."""
    common = Path(out(path, 'rev-parse', '--path-format=absolute', '--git-common-dir'))
    if common.name != '.git':
        raise WorktreeError(f'{path} belongs to a bare or unusual repository ({common}); not supported')
    return common.parent.resolve()


def workspace_default(cwd=None):
    if os.environ.get(WORKSPACE_ENV):
        return Path(os.environ[WORKSPACE_ENV]).expanduser().resolve()
    cwd = Path(cwd or os.getcwd()).resolve()
    try:
        return main_checkout(cwd).parent
    except (WorktreeError, OSError, subprocess.SubprocessError):
        return cwd


def root_default(workspace):
    return Path(os.environ[ROOT_ENV]).expanduser().resolve() if os.environ.get(ROOT_ENV) else workspace / '.worktrees'


def harness_dirs(repo):
    """Worktree locations owned by an agent harness: read, never moved or removed."""
    return [repo / '.claude' / 'worktrees', Path.home() / '.codex' / 'worktrees']


def location(path, repo, root):
    if path == repo:
        return 'main'
    if inside(path, root):
        return 'root'
    if any(inside(path, h.resolve()) for h in harness_dirs(repo)):
        return 'harness'
    return 'other'


def is_checkout(path):
    return (path / '.git').is_dir()


def scan_repos(workspace, root):
    """Main checkouts directly under the workspace, plus checkouts found under the root."""
    found = []
    for parent in [workspace, *([d for d in root.iterdir() if d.is_dir()] if root.is_dir() else [])]:
        try:
            children = sorted(parent.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_dir() and not child.is_symlink() and is_checkout(child):
                found.append(child.resolve())
    return found


def origin_url(repo):
    url = git(repo, 'config', '--get', 'remote.origin.url', check=False).stdout.strip()
    return re.sub(r'(\.git)?/*$', '', re.sub(r'^(git@|ssh://git@|https?://)([^:/]+)[:/]', r'\2/', url)).lower() if url else None


def classify(checkouts):
    """Split checkouts into repos and clones (a second checkout of the same origin)."""
    groups = {}
    for path in checkouts:
        groups.setdefault(origin_url(path) or f'local:{path}', []).append(path)
    repos, clones = [], []
    for url, paths in groups.items():
        named = [p for p in paths if url.rsplit('/', 1)[-1] == p.name.lower()]
        canonical = (named or sorted(paths, key=lambda p: (len(p.name), p.name)))[0]
        repos.append(canonical)
        clones.extend({'path': str(p), 'of': str(canonical), 'origin': None if url.startswith('local:') else url}
                      for p in paths if p != canonical)
    return sorted(repos), sorted(clones, key=lambda c: c['path'])


def worktrees(repo):
    rows, row = [], None
    for line in out(repo, 'worktree', 'list', '--porcelain').splitlines() + ['']:
        if not line:
            if row:
                rows.append(row)
            row = None
            continue
        key, _, value = line.partition(' ')
        if key == 'worktree':
            row = {'path': value}
        elif row is not None:
            row[key] = value or True
    return rows


# --- Ownership ---------------------------------------------------------------
# OWNER.json lives in the worktree's own admin directory (.git/worktrees/<id>/),
# not in its files: it cannot be committed by `git add -A`, never makes the
# tree dirty, is not walked by tools, and goes away with the worktree.

def owner_path(path):
    return Path(out(path, 'rev-parse', '--absolute-git-dir')) / OWNER_FILE


def read_owner(path):
    try:
        data = json.loads(owner_path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, WorktreeError):
        return None
    return data if isinstance(data, dict) else None


def calling_session():
    for provider, name in SESSION_ENV:
        if os.environ.get(name):
            return provider, os.environ[name]
    return None, None


def write_owner(path, agent, issue, repo, purpose, session=None, provider=None, extra=None, force=False):
    target = owner_path(path)
    if target.exists() and not force:
        raise WorktreeError(f'{path} already has an owner record; pass --force to replace it')
    if session is None:
        env_provider, env_session = calling_session()
        if provider in (None, env_provider):
            provider, session = env_provider, env_session
    record = {'agent': agent, 'session': session, 'provider': provider, 'issue': issue, 'repo': repo,
              'created': now(), 'purpose': purpose, **(extra or {})}
    target.write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return record


def resolve_repo(spec, workspace):
    candidate = Path(spec).expanduser()
    if not candidate.is_dir():
        candidate = workspace / spec
    if not candidate.is_dir():
        raise WorktreeError(f'No repository {spec!r} as a path or under {workspace}')
    return main_checkout(candidate.resolve())


def issue_slug(repo, issue):
    result = subprocess.run(['gh', 'issue', 'view', issue, '--json', 'title', '--jq', '.title'], cwd=repo,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                            text=True, timeout=30)
    return slugify(result.stdout) if result.returncode == 0 else ''


def new(repo_spec, agent, issue, base='main', detach=None, slug=None, session=None, provider=None,
        workspace=None, root=None, slugger=issue_slug):
    agent, issue = check_name('AGENT', agent), check_name('ISSUE', issue)
    workspace = Path(workspace).resolve() if workspace else workspace_default()
    root = Path(root).resolve() if root else root_default(workspace)
    repo = resolve_repo(repo_spec, workspace)
    path = root / repo.name / f'{agent}-{issue}'
    if path.exists() or path.is_symlink():
        raise WorktreeError(f'{path} already exists; not reusing it')
    path.parent.mkdir(parents=True, exist_ok=True)
    if detach:
        git(repo, 'worktree', 'add', '--detach', str(path), detach)
        branch, start, purpose = None, detach, 'pin'
    else:
        start = f'origin/{base}' if git(repo, 'rev-parse', '--verify', '--quiet', f'origin/{base}^{{commit}}',
                                        check=False).returncode == 0 else base
        tail = slugify(slug) if slug is not None else slugger(repo, issue)
        branch = f'{agent}/{issue}' + (f'-{tail}' if tail else '')
        if git(repo, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}', check=False).returncode == 0:
            raise WorktreeError(f'Branch {branch} already exists; not reusing it')
        git(repo, 'worktree', 'add', '--no-track', '-b', branch, str(path), start)
        purpose = 'work'
    record = write_owner(path, agent, issue, repo.name, purpose, session, provider,
                         {'branch': branch, 'base': start, 'head': out(path, 'rev-parse', 'HEAD')})
    return {'created': True, 'path': str(path), 'branch': branch, 'owner': record}


def adopt(path, agent, issue, purpose='work', session=None, provider=None, force=False):
    agent, issue = check_name('AGENT', agent), check_name('ISSUE', issue)
    path = Path(path).expanduser().resolve()
    if not path.is_dir():
        raise WorktreeError(f'{path} is not a directory')
    repo = main_checkout(path)
    if Path(out(path, 'rev-parse', '--show-toplevel')).resolve() != path:
        raise WorktreeError(f'{path} is not the top of a worktree')
    if path == repo:
        raise WorktreeError(f'{path} is the main checkout; only linked worktrees get an owner')
    branch = git(path, 'symbolic-ref', '--quiet', '--short', 'HEAD', check=False).stdout.strip() or None
    record = write_owner(path, agent, issue, repo.name, purpose, session, provider,
                         {'branch': branch, 'adopted': True}, force=force)
    return {'adopted': True, 'path': str(path), 'owner': record}


# --- Live use ----------------------------------------------------------------

def live_sessions(providers=PROVIDERS):
    """Sessions that may be alive, each with a state: alive or unknown. Errors block removal."""
    rows, errors = [], {}
    if 'claude' in providers:
        for record in sessions.claude_live_records(sessions.claude_sessions_dir()):
            rows.append({'provider': 'claude', 'id': record['sessionId'], 'cwd': record.get('cwd'),
                         'pid': record['pid'], 'state': 'alive'})
    others = [p for p in ('codex', 'agy') if p in providers]
    for provider in others:
        found = sessions.discover(provider, limit=1000)
        if provider in found['errors']:
            errors[provider] = found['errors'][provider]
            continue
        for row in found['providers'][provider]['sessions']:
            if provider == 'codex' and row.get('runtime_observed') and row.get('status') in CODEX_DEAD:
                continue
            if provider == 'agy' and row.get('archived') is True:
                continue
            state = 'alive' if row.get('runtime_observed') else 'unknown'
            rows.append({'provider': provider, 'id': row['id'], 'cwd': row.get('cwd'), 'state': state})
    return rows, errors


def open_files(skip=(), *, cwd_only=False):
    """Every (pid, command, path) the user's processes hold open, cwd included. One lsof call."""
    args = ['lsof', '-nP', '-w', '-F', 'pcn']
    if cwd_only:
        args.extend(('-d', 'cwd'))
    process = subprocess.Popen(args, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, text=True)
    try:
        stdout, _ = process.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise
    # lsof exits 1 when it could not read some process; the rest is still valid.
    if process.returncode and not stdout:
        raise WorktreeError(f'lsof failed with exit code {process.returncode}')
    skip = {*skip, process.pid}
    rows, pid, cmd = [], None, None
    for line in stdout.splitlines():
        tag, value = line[:1], line[1:]
        if tag == 'p':
            pid, cmd = int(value), None
        elif tag == 'c':
            cmd = value
        elif tag == 'n' and value.startswith('/') and pid not in skip:
            if cwd_only:
                rows.append((pid, cmd, value))
                if value.endswith(' (deleted)'):
                    rows.append((pid, cmd, value.removesuffix(' (deleted)')))
            else:
                rows.append((pid, cmd, value.split(' (', 1)[0]))
    return rows


# --- Assessment --------------------------------------------------------------

def gh_pulls(repo):
    """PRs of the repository by head branch, or an error string. The only network call."""
    try:
        result = subprocess.run(['gh', 'pr', 'list', '--state', 'all', '--limit', '1000', '--json',
                                 'number,state,url,headRefName,headRefOid,mergeCommit,baseRefName,mergedAt'],
                                cwd=repo, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    if result.returncode:
        return result.stderr.strip()[-300:] or f'gh exited {result.returncode}'
    pulls = {}
    for item in json.loads(result.stdout):
        pulls.setdefault(item['headRefName'], []).append(item)
    return pulls


def parse_landed_in(spec):
    """Parse --landed-in into ('pr', number, sha_fallback) or ('sha', None, hex_prefix)."""
    text = spec.strip() if isinstance(spec, str) else ''
    if not text or text.startswith('-') or any(ch.isspace() for ch in text):
        raise WorktreeError(f'--landed-in must be a PR number (#N, N, URL) or commit SHA (7-40 hex chars), not {spec!r}')
    matched = PR_SPEC.fullmatch(text)
    if matched:
        number = int(matched.group(1))
        if number <= 0:
            raise WorktreeError(f'--landed-in PR number must be positive: {spec!r}')
        return 'pr', number, None
    if text.isdigit() and len(text) < 40:
        number = int(text)
        if number <= 0:
            raise WorktreeError(f'--landed-in PR number must be positive: {spec!r}')
        return 'pr', number, (text.lower() if len(text) >= 7 else None)
    if HEX_SHA.fullmatch(text):
        return 'sha', None, text.lower()
    raise WorktreeError(f'--landed-in must be a PR number (#N, N, URL) or commit SHA (7-40 hex chars), not {spec!r}')


def merge_commit_oid(pr):
    mc = pr.get('mergeCommit')
    oid = mc.get('oid') if isinstance(mc, dict) else mc
    return oid.lower() if isinstance(oid, str) and HEX_SHA.fullmatch(oid) else None


def pr_head_oid(pr):
    oid = pr.get('headRefOid')
    return oid.lower() if isinstance(oid, str) and HEX_SHA.fullmatch(oid) else None


def expected_base_branch(base):
    return base.split('/', 1)[1] if isinstance(base, str) and '/' in base else base


def all_pulls(pulls):
    seen, items = set(), []
    for rows in pulls.values():
        for item in rows:
            key = (item.get('number'), item.get('headRefOid'), item.get('state'))
            if key not in seen:
                seen.add(key)
                items.append(item)
    return items


def ensure_pr_head(path, number, oid):
    if not isinstance(oid, str) or not oid or oid.startswith('-'):
        return False
    if git(path, 'cat-file', '-e', f'{oid}^{{commit}}', check=False).returncode == 0:
        return True
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        return False
    if git(path, 'fetch', '--no-tags', 'origin', f'refs/pull/{number}/head', check=False).returncode != 0:
        return False
    return git(path, 'cat-file', '-e', f'{oid}^{{commit}}', check=False).returncode == 0


def is_ancestor(path, older, newer):
    return bool(older and newer) and git(path, 'merge-base', '--is-ancestor', older, newer, check=False).returncode == 0


def local_commit_oids(path, oids):
    unique = [oid for oid in dict.fromkeys(oids) if oid]
    if not unique:
        return set()
    proc = subprocess.run(['git', '-C', str(path), 'cat-file', '--batch-check=%(objectname) %(objecttype)'],
                          input='\n'.join(unique) + '\n', stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, timeout=60)
    if proc.returncode:
        return set()
    commits = {parts[0] for line in proc.stdout.splitlines()
               if len(parts := line.split()) == 2 and parts[1] == 'commit'}
    return {oid for oid in unique if oid in commits or any(full.startswith(oid) for full in commits)}


def verify_landed_in(path, head, pulls, base, spec):
    """Verify an explicit --landed-in PR or merge/head SHA covers HEAD."""
    kind, number, sha_prefix = parse_landed_in(spec)
    runner_head = (head or out(path, 'rev-parse', 'HEAD')).lower()
    if isinstance(pulls, str):
        return False, f'cannot verify --landed-in {spec.strip()} for HEAD {runner_head}: PR lookup failed'
    items = all_pulls(pulls)

    def match_sha(prefix):
        needles = {prefix}
        resolved = git(path, 'rev-parse', '--verify', '--quiet', f'{prefix}^{{commit}}', check=False)
        if resolved.returncode == 0 and resolved.stdout.strip():
            needles.add(resolved.stdout.strip().lower())
        return [p for p in items if any(oid and any(oid.startswith(n) for n in needles)
                                        for oid in (merge_commit_oid(p), pr_head_oid(p)))]

    hits = [p for p in items if p.get('number') == number] if kind == 'pr' else []
    if not hits and sha_prefix is not None:
        hits = match_sha(sha_prefix)
    if not hits:
        label = f'PR #{number}' if kind == 'pr' and sha_prefix is None else f'--landed-in {spec.strip()}'
        return False, f'{label} matched no pull request for HEAD {runner_head}'
    merged_hits = [p for p in hits if str(p.get('state') or '').upper() == 'MERGED']
    chosen = merged_hits or hits
    if len({(p.get('number'), pr_head_oid(p)) for p in chosen}) > 1:
        return False, f'--landed-in {spec.strip()} matched multiple pull requests for HEAD {runner_head}'
    pr = chosen[0]
    pr_num = pr.get('number')
    state = str(pr.get('state') or 'unknown')
    pr_head = pr_head_oid(pr)
    if state.upper() != 'MERGED':
        return False, f'PR #{pr_num} is {state.lower()}, not merged (PR head {pr_head or "unknown"}, HEAD {runner_head})'
    expected = expected_base_branch(base)
    if expected and pr.get('baseRefName') not in (None, expected):
        return False, (f'PR #{pr_num} merged into {pr["baseRefName"]}, not {expected} '
                       f'(PR head {pr_head or "unknown"}, HEAD {runner_head})')
    if not pr_head or not ensure_pr_head(path, pr_num, pr_head):
        return False, f'PR #{pr_num} head {pr_head or "unknown"} is unavailable to verify HEAD {runner_head}'
    if not is_ancestor(path, runner_head, pr_head):
        mc = merge_commit_oid(pr)
        extra = f' (merge {mc})' if sha_prefix and mc and mc != pr_head and mc.startswith(sha_prefix) else ''
        return False, f'HEAD {runner_head} is not an ancestor of PR #{pr_num} head {pr_head}{extra}'
    return True, f'PR #{pr_num} merged containing this HEAD ({pr_head[:12]})'


def merged_pr_ancestor_landed(path, head, pulls, base):
    """Detect when HEAD is an ancestor of a merged PR head (e.g. a squash-merged train)."""
    if not head or not base or isinstance(pulls, str) or not pulls:
        return None
    runner_head = head.lower()
    expected = expected_base_branch(base)
    ordered = sorted((p for p in all_pulls(pulls)
                      if str(p.get('state') or '').upper() == 'MERGED'
                      and p.get('baseRefName') in (None, expected)
                      and pr_head_oid(p)),
                     key=lambda p: (p.get('mergedAt') or '', p.get('number') or 0), reverse=True)
    seen_oids, candidates = set(), []
    for pr in ordered:
        oid = pr_head_oid(pr)
        if oid not in seen_oids:
            seen_oids.add(oid)
            candidates.append(pr)
    if not candidates:
        return None

    def find_ancestor(prs):
        if not prs:
            return None
        oids = [pr_head_oid(p) for p in prs]
        check = git(path, 'rev-list', '-n', '1', runner_head, '--not', *oids, check=False)
        if check.returncode != 0 or check.stdout.strip():
            return None
        hit = next((p for p in prs if is_ancestor(path, runner_head, pr_head_oid(p))), None)
        return f'PR #{hit["number"]} merged containing this HEAD ({pr_head_oid(hit)[:12]})' if hit else None

    try:
        present = local_commit_oids(path, [pr_head_oid(p) for p in candidates])
        found = find_ancestor([p for p in candidates if pr_head_oid(p) in present])
        if found is not None:
            return found
        missing = [p for p in candidates if pr_head_oid(p) not in present
                   and isinstance(p.get('number'), int) and not isinstance(p.get('number'), bool) and p['number'] > 0]
        if not missing:
            return None
        fork = git(path, 'merge-base', base, runner_head, check=False)
        if fork.returncode == 0 and fork.stdout.strip():
            fork_oid = fork.stdout.strip()
            present_mc = local_commit_oids(path, [mc for p in missing if (mc := merge_commit_oid(p))])
            if present_mc:
                recent_on_base = set(git(path, 'rev-list', f'{fork_oid}..{base}', check=False).stdout.splitlines())
                missing = [p for p in missing
                           if (mc := merge_commit_oid(p)) is None or mc not in present_mc or mc in recent_on_base]
        to_fetch = missing[:AUTO_FETCH_LIMIT]
        if not to_fetch:
            return None
        refs = [f'refs/pull/{p["number"]}/head' for p in to_fetch]
        if len(refs) == 1 or git(path, 'fetch', '--no-tags', 'origin', *refs, check=False).returncode != 0:
            for pr in to_fetch:
                git(path, 'fetch', '--no-tags', 'origin', f'refs/pull/{pr["number"]}/head', check=False)
        fetched = local_commit_oids(path, [pr_head_oid(p) for p in to_fetch])
        return find_ancestor([p for p in to_fetch if pr_head_oid(p) in fetched])
    except (OSError, subprocess.SubprocessError):
        return None


def pr_state(pulls, branch, head=None):
    if isinstance(pulls, str):
        return {'state': 'unknown', 'error': pulls}
    found = pulls.get(branch or '', [])
    for state in ('OPEN', 'MERGED', 'CLOSED'):
        # Of several merged PRs from one branch name, prefer the one whose head is this HEAD.
        hits = sorted((p for p in found if p['state'] == state), key=lambda p: p.get('headRefOid') != head)
        if hits:
            return {'state': state.lower(), 'number': hits[0]['number'], 'url': hits[0]['url'],
                    'head': hits[0].get('headRefOid')}
    return {'state': 'none'}


def base_ref(repo, base=None):
    names = [f'origin/{base}'] if base else []
    head = git(repo, 'symbolic-ref', '--quiet', '--no-recurse', ORIGIN_REFS + 'HEAD', check=False).stdout.strip()
    head = head.removeprefix('refs/remotes/') if head.startswith(ORIGIN_REFS) else None
    names += [n for n in (head, 'origin/main', 'origin/master') if n]
    return next((n for n in names if git(repo, 'rev-parse', '--verify', '--quiet', f'{n}^{{commit}}',
                                         check=False).returncode == 0), None)


def ref_rows(repo, prefix):
    result = git(repo, 'for-each-ref', '--format=%(refname)%00%(objectname)%00%(objecttype)%00%(symref)',
                 prefix, env=EXACT_HISTORY_ENV)
    return [line.split('\0') for line in result.stdout.split('\n') if line]


def origin_base(repo, base):
    if base is not None:
        candidates = [ORIGIN_REFS + base]
    else:
        head = git(repo, 'symbolic-ref', '--quiet', '--no-recurse', ORIGIN_REFS + 'HEAD', check=False).stdout.strip()
        candidates = [head, ORIGIN_REFS + 'main', ORIGIN_REFS + 'master']
    for name in candidates:
        if name.startswith(ORIGIN_REFS):
            for ref, oid, kind, symref in ref_rows(repo, name):
                if ref == name and kind == 'commit' and not symref:
                    return ref, oid
    return None, None


def exact_ancestor(repo, tip, base_oid):
    result = git(repo, 'merge-base', '--is-ancestor', tip, base_oid, check=False, env=EXACT_HISTORY_ENV)
    if result.returncode not in (0, 1):
        raise WorktreeError('could not verify Git ancestry')
    return result.returncode == 0


def ref_transaction(repo, *operations):
    """Check ref types under Git's transaction locks, since oid CAS also accepts symrefs."""
    commands = ''.join(f'option no-deref\n{operation}\n' for operation in operations)
    expected = b'start: ok\nprepare: ok\n'
    args = ['git', '-C', str(repo), 'update-ref', '--stdin']
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
            env={**os.environ, **EXACT_HISTORY_ENV}) as proc:
        try:
            proc.stdin.write(f'start\n{commands}prepare\n'.encode())
            proc.stdin.flush()
            deadline = time.monotonic() + 60
            response = b''
            with selectors.DefaultSelector() as ready:
                ready.register(proc.stdout, selectors.EVENT_READ)
                while len(response) < len(expected):
                    if not ready.select(max(0, deadline - time.monotonic())):
                        raise WorktreeError('Git ref transaction prepare timed out')
                    chunk = proc.stdout.read1(len(expected) - len(response))
                    if not chunk:
                        break
                    response += chunk
            if response == expected:
                for operation in operations:
                    ref = operation.split()[1]
                    symbolic = git(repo, 'symbolic-ref', '--quiet', '--no-recurse', ref, check=False)
                    if symbolic.returncode != 1:
                        raise WorktreeError(f'expected a direct ref: {ref}')
                proc.communicate(b'commit\n', timeout=60)
                if proc.returncode == 0:
                    return
            errors.seek(0)
            detail = errors.read().decode(errors='replace').strip()[-500:]
            raise WorktreeError(f'Git ref transaction failed: {detail or "prepare was not confirmed"}')
        finally:
            if proc.poll() is None:
                try:
                    proc.communicate(timeout=1)  # EOF aborts an uncommitted transaction.
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()


def retention_candidates(repo, base):
    refs = ref_rows(repo, CLOSED_REFS)
    if not refs:
        return []
    base_name, base_oid = origin_base(repo, base)
    rows = []
    for ref, tip, kind, symref in refs:
        row = {'repo': str(repo), 'ref': ref, 'tip': tip, 'base': base_name, 'base_tip': base_oid, 'action': 'keep'}
        if ref != CLOSED_REFS + tip or kind != 'commit' or symref:
            row['reason'] = 'not a direct retained tip matching its ref name'
        elif not base_oid:
            row['reason'] = 'no configured origin base'
        else:
            try:
                if exact_ancestor(repo, tip, base_oid):
                    row['action'] = 'expire'
                else:
                    row['reason'] = 'tip is not reachable from the origin base'
            except WorktreeError as error:
                row['reason'] = str(error)
        rows.append(row)
    return rows


def expire_retention(row):
    try:
        ref_transaction(row['repo'], f'verify {row["base"]} {row["base_tip"]}',
                        f'delete {row["ref"]} {row["tip"]}')
    except (WorktreeError, OSError, subprocess.SubprocessError) as error:
        return {'expired': False, 'reason': str(error)}
    return {'expired': True}


def content_landed(path, base, head='HEAD'):
    """Every path the branch changed (merge-base to tip) is identical on base."""
    fork = git(path, 'merge-base', base, head, check=False)
    if fork.returncode:
        return False, f'no merge-base with {base}'
    # -z: names arrive verbatim (no C-quoting of non-ASCII, spaces or quotes); :(literal) stops glob magic.
    names = git(path, 'diff', '-z', '--no-renames', '--name-only', fork.stdout.strip(), head).stdout
    changed = [p for p in names.split('\0') if p]
    if not changed:
        return True, 'no changes beyond the merge-base'
    same = git(path, 'diff', '--quiet', '--no-renames', head, base, '--',
               *(f':(literal){p}' for p in changed), check=False).returncode == 0
    return same, (f'{len(changed)} changed paths equal {base}' if same else f'changed paths differ from {base}')


def rebase_twin_landed(path, base, pr, head='HEAD'):
    """True when a merged PR's head has the same non-empty branch-diff patch-id against base as HEAD."""
    oid, number = pr.get('head'), pr.get('number')
    try:
        if not ensure_pr_head(path, number, oid):
            return False

        def branch_patch_id(rev):
            fork = git(path, 'merge-base', base, rev, check=False)
            fork_oid = fork.stdout.strip()
            if fork.returncode or not fork_oid:
                return None
            diff = subprocess.run(['git', '-C', str(path), 'diff', '--no-renames', fork_oid, rev, '--'],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=60)
            if diff.returncode or not diff.stdout:
                return None
            # --verbatim keeps whitespace: a whitespace-only follow-up must not pass as the merged patch.
            patched = subprocess.run(['git', 'patch-id', '--verbatim'], input=diff.stdout,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
            if patched.returncode:
                return None
            parts = patched.stdout.decode('ascii', 'replace').split()
            return parts[0] if parts else None

        head_id = branch_patch_id(head)
        return bool(head_id and head_id == branch_patch_id(oid))
    except (OSError, subprocess.SubprocessError):
        return False


def dirty_count(path):
    status = git(path, 'status', '--porcelain', '--untracked-files=all', check=False)
    return None if status.returncode else len([l for l in status.stdout.splitlines() if l])


def last_touched(path):
    stamps = []
    for probe in (Path(out(path, 'rev-parse', '--absolute-git-dir')) / name for name in ('index', 'HEAD', 'logs/HEAD')):
        try:
            stamps.append(probe.stat().st_mtime)
        except OSError:
            pass
    return datetime.fromtimestamp(max(stamps), timezone.utc).isoformat(timespec='seconds') if stamps else None


def assess(repo, entry, root, live, holders, pulls, base, blockers, *, owner_exemption=None, landed_in=None,
           retain_unlanded=False):
    path = Path(entry['path'])
    resolved = path.resolve() if path.exists() else path
    branch = entry['branch'].removeprefix('refs/heads/') if isinstance(entry.get('branch'), str) else None
    head = entry.get('HEAD')
    row = {'path': str(path), 'repo': repo.name, 'location': location(resolved, repo, root),
           'branch': branch, 'detached': bool(entry.get('detached')), 'head': (entry.get('HEAD') or '')[:12]}
    reasons = []
    if row['location'] == 'main':
        reasons = ['main checkout']
        expected = base.split('/', 1)[1] if base else None
        if expected and branch != expected:  # The main checkout stays on the base branch (#38 rule 1).
            reasons.append(f'main checkout is on {branch or "a detached HEAD"}, not {expected}')
        return {**row, 'action': 'keep', 'reasons': reasons}
    if not path.is_dir():
        return {**row, 'action': 'keep', 'reasons': ['directory is missing (git worktree prune clears it)']}
    if row['location'] == 'harness':
        reasons.append('harness-owned location; left to its harness')
    if entry.get('locked'):
        reasons.append('locked')
    owner = read_owner(path)
    row['owner'] = owner
    if owner is None:
        reasons.append(f'no {OWNER_FILE}; adopt it to make it sweepable')
    row['dirty'] = dirty_count(path)
    if row['dirty'] is None:
        reasons.append('git status failed')
    elif row['dirty']:
        reasons.append(f'dirty: {row["dirty"]} modified or untracked files')
    row['pr'] = pr_state(pulls, branch, head) if branch else {'state': 'none'}
    landing_failure = False
    if row['pr']['state'] == 'open':
        reasons.append(f'PR #{row["pr"]["number"]} is open')
    if landed_in is not None:
        row['landed'], row['landed_by'] = verify_landed_in(path, head, pulls, base, landed_in)
        if not row['landed']:
            reasons.append(f'not landed: {row["landed_by"]}')
            if row['pr']['state'] == 'closed':
                reasons.append(f'PR #{row["pr"]["number"]} was closed without merging')
    else:
        if row['pr']['state'] == 'closed':
            reasons.append(f'PR #{row["pr"]["number"]} was closed without merging')
        merged_here = row['pr']['state'] == 'merged' and head and row['pr'].get('head') == head
        if merged_here:
            row['landed'], row['landed_by'] = True, f'PR #{row["pr"]["number"]} merged at this HEAD'
        elif row['pr']['state'] == 'merged' and base and rebase_twin_landed(path, base, row['pr'], head):
            row['landed'], row['landed_by'] = True, f'PR #{row["pr"]["number"]} merged a rebase of this HEAD (same patch-id)'
        elif row['pr']['state'] in ('none', 'unknown', 'merged'):
            # A merged PR whose head is neither HEAD nor a rebase twin falls back to the content test,
            # then checks whether any merged PR head (such as a squash-merged train) contains HEAD.
            if base:
                row['landed'], row['landed_by'] = content_landed(path, base, head)
                if not row['landed']:
                    covering = merged_pr_ancestor_landed(path, head, pulls, base)
                    if covering is not None:
                        row['landed'], row['landed_by'] = True, covering
            else:
                row['landed'], row['landed_by'] = False, 'no origin base branch to compare with'
            if not row['landed']:
                landing_failure = True
                reasons.append(f'not landed: {row["landed_by"]}')
        else:
            row['landed'] = False
    sid = owner.get('session') if owner else None
    exempt = owner_exemption if owner and (owner.get('provider'), sid) == owner_exemption else None
    owner_live = [s for s in live if sid and s['id'] == sid and (s['provider'], s['id']) != exempt]
    if owner_live:
        s = owner_live[0]
        reasons.append(f'owner session {s["provider"]}:{sid} is ' + ('alive' if s['state'] == 'alive'
                                                                       else 'possibly alive (runtime unknown)'))
    row['in_use_by'] = [{'provider': s['provider'], 'id': s['id'], 'cwd': s['cwd'], 'state': s['state']}
                        for s in live if s['cwd'] and inside(s['cwd'], resolved)]
    if row['in_use_by']:
        reasons.append(f'{len(row["in_use_by"])} live session cwd inside')
    row['open_by'] = [{'pid': pid, 'command': cmd} for pid, cmd in
                      sorted({(pid, cmd) for pid, cmd, name in holders if inside(name, resolved)})]
    if row['open_by']:
        reasons.append(f'{len(row["open_by"])} processes have files or cwd inside')
    reasons.extend(blockers)
    if not reasons and row['detached']:
        _, base_oid = origin_base(repo, expected_base_branch(base))
        if not head or not base_oid or not exact_ancestor(repo, head, base_oid):
            reasons.append('detached HEAD is not reachable from the origin base')
    row['last_touched'] = last_touched(path)
    action = 'keep' if reasons else 'remove'
    if (retain_unlanded and landing_failure and len(reasons) == 1 and row['location'] == 'root'
            and branch and not row['detached'] and owner and owner.get('purpose') != 'pin'):
        action = 'retain'
    return {**row, 'action': action, 'reasons': reasons}


def survey(workspace=None, root=None, repo_filter=None, base=None, providers=PROVIDERS,
           live=None, holders=None, pulls_for=None, *, sweep_mode=False):
    pulls_for = pulls_for or gh_pulls
    workspace = Path(workspace).resolve() if workspace else workspace_default()
    root = Path(root).resolve() if root else root_default(workspace)
    repos, clones = classify(scan_repos(workspace, root))
    if repo_filter:
        repos = [r for r in repos if r.name == repo_filter or str(r) == str(Path(repo_filter).expanduser().resolve())]
        clones = [c for c in clones if Path(c['of']) in repos]
    blockers, errors = [], {}
    if live is None:
        live, errors = live_sessions(providers)
        blockers += [f'{p} session discovery failed' for p in errors]
    if holders is None:
        try:
            holders = open_files(skip={os.getpid()})
        except (WorktreeError, OSError, subprocess.SubprocessError) as error:
            holders, errors['lsof'] = [], str(error)
            blockers.append('open-file check (lsof) failed')
    rows, retained = [], []
    for repo in repos:
        if sweep_mode:
            try:
                retained.extend(retention_candidates(repo, base))
            except (WorktreeError, OSError, subprocess.SubprocessError) as error:
                errors[f'retention {repo.name}'] = str(error)
        try:  # Repositories can move while the workspace is scanned; report, keep going.
            entries = worktrees(repo)
            pulls = pulls_for(repo) if len(entries) > 1 else {}
            ref = base_ref(repo, base)
            for entry in entries:
                row = assess(repo, entry, root, live, holders, pulls, ref, blockers)
                if sweep_mode:
                    row['_entry'] = entry
                rows.append(row)
        except (WorktreeError, OSError, subprocess.SubprocessError) as error:
            errors[f'repo {repo.name}'] = str(error)
    report = {'workspace': str(workspace), 'root': str(root), 'worktrees': rows, 'clones': clones,
              'errors': errors, 'providers': list(providers)}
    if sweep_mode:
        report['retained_refs'] = retained
    return report


def resolve_target(spec, workspace=None, root=None):
    explicit_root = (Path(root).expanduser().resolve() if root
                     else (root_default(Path(workspace).expanduser().resolve()) if workspace else None))
    if not spec:
        return spec, explicit_root
    candidate = Path(spec).expanduser()
    if candidate.is_absolute() or spec in ('.', '..') or spec.startswith(('./', '../')):
        return str(candidate.resolve()), explicit_root
    lookup_root = explicit_root or root_default(workspace_default())
    parts = candidate.parts
    if len(parts) == 2 and all(p not in ('', '.', '..') for p in parts):
        under_root = lookup_root / candidate
        if under_root.exists() or not candidate.exists():
            return str(under_root.resolve()), explicit_root
    return str(candidate.resolve()), explicit_root


def remove_closed(cwd, provider=None, sid=None, *, root=None, landed_in=None):
    """Assess and remove just one linked worktree (for a closed route or `wt remove`)."""
    result = {'path': cwd, 'branch': None, 'removed': False}
    subject = 'route cwd' if (provider or sid) else 'path'
    caller_cwd = 'close command cwd' if (provider or sid) else 'command cwd'
    try:
        if landed_in is not None:
            parse_landed_in(landed_in)
        if not cwd or not Path(cwd).is_dir():
            raise WorktreeError(f'{subject} is missing or is not a worktree')
        top = git(cwd, 'rev-parse', '--show-toplevel', check=False)
        if top.returncode:
            raise WorktreeError(f'{subject} is not a worktree')
        path = Path(top.stdout.rstrip('\n')).resolve()
        result['path'] = str(path)
        repo = main_checkout(path)
        entry = next((row for row in worktrees(repo) if Path(row['path']).resolve() == path), None)
        if entry is None or not inside(cwd, path):
            raise WorktreeError(f'{subject} is not in a registered Git worktree')
        branch = entry.get('branch')
        if isinstance(branch, str):
            result['branch'] = branch.removeprefix('refs/heads/')
        if path == repo:
            raise WorktreeError('main checkout')
        if any(inside(path, folder.resolve()) for folder in harness_dirs(repo)):
            raise WorktreeError('harness-owned location; left to its harness')
        managed_root = Path(root).expanduser().resolve() if root else root_default(workspace_default(path))
        if not inside(path, managed_root) or path == managed_root:
            raise WorktreeError('outside the managed .worktrees root')
        if read_owner(path) is None:
            raise WorktreeError(f'no {OWNER_FILE}; adopt it to make it removable')
        if inside(Path.cwd(), path):
            raise WorktreeError(f'{caller_cwd} is inside the worktree')
        live, errors = live_sessions()
        if sid:
            live = [session for session in live if (session['provider'], session['id']) != (provider, sid)]
        blockers = [f'{name} session discovery failed' for name in errors]
        try:
            holders = open_files(skip={os.getpid()})
        except (WorktreeError, OSError, subprocess.SubprocessError):
            holders = []
            blockers.append('open-file check (lsof) failed')
        pulls = gh_pulls(repo) if (result['branch'] or landed_in is not None) else {}
        if isinstance(pulls, str):
            blockers.append('PR lookup failed')
        row = assess(repo, entry, managed_root, live, holders, pulls, base_ref(repo), blockers,
                     owner_exemption=calling_session(), landed_in=landed_in, retain_unlanded=landed_in is None)
        if row['action'] == 'keep':
            return {**result, 'reason': '; '.join(row['reasons'])}
        outcome = remove(row, expected_entry=entry)
        outcome.pop('branch_deleted', None)
        return {**result, **outcome}
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        return {**result, 'reason': str(error)}


def retain_tip(repo, branch_ref, tip):
    retained_ref = CLOSED_REFS + tip
    existing = ref_rows(repo, retained_ref)
    if existing and existing != [[retained_ref, tip, 'commit', '']]:
        raise WorktreeError(f'retention ref collision: {retained_ref}')
    retain = f'verify {retained_ref} {tip}' if existing else f'create {retained_ref} {tip}'
    ref_transaction(repo, f'verify {branch_ref} {tip}', retain)
    return retained_ref


def remove(row, *, expected_entry):
    """Remove one assessed worktree and CAS-delete its branch at the assessed tip."""
    path = Path(row['path'])
    result = {'removed': False}
    try:
        if dirty_count(path) != 0:
            raise WorktreeError('became dirty')
        if any(inside(name, path.resolve()) for _, _, name in open_files(skip={os.getpid()})):
            raise WorktreeError('a process opened it')
        repo = main_checkout(path)
        branch_ref = expected_entry.get('branch')
        if branch_ref and not branch_ref.startswith('refs/heads/'):
            raise WorktreeError('worktree branch is outside refs/heads')
        tip = expected_entry['HEAD']

        def check_entry():
            if expected_entry not in worktrees(repo) or read_owner(path) != row['owner']:
                raise WorktreeError('worktree registration, HEAD or owner changed')

        check_entry()
        retained_ref = None
        if row['action'] == 'retain':
            retained_ref = retain_tip(repo, branch_ref, tip)
            result.update(retained_ref=retained_ref, retained_tip=tip, retention_reason=row['landed_by'])
            check_entry()
        git(repo, 'worktree', 'remove', str(path))  # Git rechecks cleanliness and locks.
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        return {**result, 'reason': str(error)}

    if branch_ref:
        try:
            if any(entry.get('branch') == branch_ref for entry in worktrees(repo)):
                raise WorktreeError('branch is checked out')
            verify = [f'verify {retained_ref} {tip}'] if retained_ref else []
            ref_transaction(repo, *verify, f'delete {branch_ref} {tip}')
        except (WorktreeError, OSError, subprocess.SubprocessError) as error:
            return {**result, 'worktree_removed': True, 'reason': f'worktree removed; branch deletion failed: {error}'}
    return {**result, 'removed': True, 'branch_deleted': row['branch']}


def sweep(apply=False, **kwargs):
    report = survey(**kwargs, sweep_mode=True)
    for row in report['worktrees']:
        entry = row.pop('_entry')
        if row['action'] == 'remove':
            row['result'] = remove(row, expected_entry=entry) if apply else {'removed': False, 'reason': 'dry run'}
    expirable = [r for r in report['retained_refs'] if r['action'] == 'expire']
    for row in expirable:
        row['result'] = expire_retention(row) if apply else {'expired': False, 'reason': 'dry run'}
    linked = [r for r in report['worktrees'] if r['location'] != 'main']
    removable = [r for r in linked if r['action'] == 'remove']
    report['applied'] = apply
    report['summary'] = {'removable': len(removable), 'removed': sum(r['result']['removed'] for r in removable),
                         'keep': len(linked) - len(removable), 'clones': len(report['clones']),
                         'retention_expirable': len(expirable),
                         'retention_expired': sum(r['result']['expired'] for r in expirable),
                         'retention_keep': len(report['retained_refs']) - len(expirable)}
    return report


# --- Text output -------------------------------------------------------------

def text(report, sweep_mode=False):
    lines = [f'workspace {report["workspace"]}  root {report["root"]}']
    for key, value in report['errors'].items():
        lines.append(f'! {key}: {value}')
    for row in report['worktrees']:
        if row['location'] == 'main' and sweep_mode:
            continue
        owner = row.get('owner') or {}
        who = f'{owner.get("agent")}#{owner.get("issue")}' if owner else '-'
        pr = row.get('pr', {})
        pr_text = f'PR#{pr["number"]} {pr["state"]}' if pr.get('number') else pr.get('state', '-')
        dirty = row.get('dirty')
        state = '-' if dirty is None else ('clean' if dirty == 0 else f'dirty:{dirty}')
        users = len(row.get('in_use_by', [])) + len(row.get('open_by', []))
        lines.append(f'{row["action"]:6} {row["location"]:7} {row["path"]}  [{row["branch"] or "detached"}] '
                     f'{who} {pr_text} {state} in-use:{users} {row.get("last_touched") or ""}')
        shown = row['reasons'][1:] if row['location'] == 'main' else row['reasons']
        if shown:
            lines.append('       - ' + '; '.join(shown))
        if row.get('result', {}).get('reason'):
            lines.append('       - ' + row['result']['reason'])
    for clone in report['clones']:
        lines.append(f'clone  {clone["path"]}  (same origin as {clone["of"]}; reported, never removed)')
    for row in report.get('retained_refs', []):
        result = row.get('result', {})
        action = 'expired' if result.get('expired') else row['action']
        lines.append(f'{action:7} {row["repo"]}  {row["ref"]}')
        reason = row.get('reason') or result.get('reason')
        if reason:
            lines.append(f'       - {reason}')
    if 'summary' in report:
        lines.append(json.dumps(report['summary']))
    return '\n'.join(lines)


def main(argv=None, prog='wt'):
    parser = argparse.ArgumentParser(prog=prog, description=__doc__.split('\n\n')[0])
    places = argparse.ArgumentParser(add_help=False)
    places.add_argument('--workspace', help=f'Workspace holding the repositories (env {WORKSPACE_ENV}; '
                                            'default: parent of the current repository)')
    places.add_argument('--root', help=f'Worktree root (env {ROOT_ENV}; default: <workspace>/.worktrees)')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('new', parents=[places],
                       help='Create a worktree at <root>/<repo>/<agent>-<issue> and write its owner')
    p.add_argument('repo')
    p.add_argument('agent')
    p.add_argument('issue')
    p.add_argument('--base', default='main')
    p.add_argument('--detach', metavar='REF', help='Read-only pin, no branch')
    p.add_argument('--slug', help='Branch suffix (default: from the issue title via gh)')
    p.add_argument('--session', help='Owner session id (default: the calling session from the environment)')
    p.add_argument('--provider', choices=PROVIDERS)
    p = sub.add_parser('adopt', help='Write the owner record of an existing worktree so sweep can judge it')
    p.add_argument('path')
    p.add_argument('--agent', required=True)
    p.add_argument('--issue', required=True)
    p.add_argument('--purpose', choices=['work', 'pin'], default='work')
    p.add_argument('--session')
    p.add_argument('--provider', choices=PROVIDERS)
    p.add_argument('--force', action='store_true', help='Replace an existing owner record')
    p = sub.add_parser('remove', parents=[places],
                       help='Remove one eligible worktree and keep unproven commits in a local Git ref')
    p.add_argument('path', help='Worktree path or <repo>/<agent>-<issue> under the root')
    p.add_argument('--landed-in', metavar='PR_OR_SHA',
                   help='Verify HEAD is an ancestor of this merged PR (#N, N, URL, or squash/head SHA)')
    for cmd in ('list', 'sweep'):
        p = sub.add_parser(cmd, parents=[places], help='List worktrees with owner, PR, state and live use' if cmd == 'list'
                           else 'Preview landed worktree removal and reachable retention ref expiry')
        p.add_argument('--repo', help='Only this repository (name or path)')
        p.add_argument('--base', help='Base branch on origin (default: origin/HEAD, then main, master)')
        p.add_argument('--providers', default=','.join(PROVIDERS),
                       help='Session providers to consult; a failing one blocks removal (default: all)')
        p.add_argument('--text', action='store_true', help='One line per worktree instead of JSON')
        if cmd == 'sweep':
            p.add_argument('--apply', action='store_true', help='Remove eligible worktrees and expire reachable refs')
    args = parser.parse_args(argv)
    exit_code = 0
    try:
        if args.cmd == 'new':
            result = new(args.repo, args.agent, args.issue, args.base, args.detach, args.slug, args.session,
                         args.provider, args.workspace, args.root)
        elif args.cmd == 'adopt':
            result = adopt(args.path, args.agent, args.issue, args.purpose, args.session, args.provider, args.force)
        elif args.cmd == 'remove':
            try:
                target, explicit_root = resolve_target(args.path, args.workspace, args.root)
            except (ValueError, OSError) as error:
                result = {'path': args.path, 'branch': None, 'removed': False, 'reason': str(error)}
            else:
                result = remove_closed(target, None, None, root=explicit_root, landed_in=args.landed_in)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if not result['removed']:
                reason = ' '.join(str(result.get('reason') or 'refused').splitlines())
                print(f'refused: {result["path"]}: {reason}', file=sys.stderr, flush=True)
                return 1
            return 0
        else:
            providers = tuple(p for p in args.providers.split(',') if p)
            unknown = set(providers) - set(PROVIDERS)
            if unknown:
                raise WorktreeError(f'Unknown providers: {", ".join(sorted(unknown))}')
            kwargs = dict(workspace=args.workspace, root=args.root, repo_filter=args.repo, base=args.base,
                          providers=providers)
            result = sweep(args.apply, **kwargs) if args.cmd == 'sweep' else survey(**kwargs)
            if args.cmd == 'sweep' and args.apply:
                summary = result['summary']
                exit_code = int(summary['removed'] != summary['removable'] or
                                summary['retention_expired'] != summary['retention_expirable'])
            if args.text:
                print(text(result, args.cmd == 'sweep'), flush=True)
                return exit_code
    except (WorktreeError, OSError, subprocess.SubprocessError) as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False), flush=True)
        return 1
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
