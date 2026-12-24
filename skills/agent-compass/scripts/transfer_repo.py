"""The user's private transfer repository as a way for a commit of this machine to reach a runner on a computer of its own.

The transfer repository is the user's local setting (the tray's "private transfer repository": `transfer_repo` of
`transfer-repo.json` in the state directory, falling back to legacy `dot-plugin.json`, or `DOT_TRANSFER_REPO`), a
GitHub repository `owner/name`. Without it nothing
here runs. With it, a commit that no stranger can fetch reaches a runner whose declared abilities read that repository
(`workspace_access.transfer_repository` in accounts.json; workspace_transfer.transfer is the rule):

- `reach` says, for routing, whether it can: the repository is private (asked of GitHub with the user's own `gh`
  login; a public one, or one whose visibility cannot be read, is refused), it is not one of the workspace's own remotes,
  and how many files of the commit may leave this machine and their bytes, read from the commit's own entries (names,
  modes and sizes: no file is read and nothing is built for routing).
- `snapshot` is what a launch pushes: the commit's files that may leave this machine, decided by each entry of the commit
  (workspace_transfer.entry_held_back: name, mode and text) and by every name the working tree holds back, so a file
  named as credentials, a binary, a link or a submodule is never pushed, also when it is gone from the working tree; and
  the git tree id those files make. The declared bound is applied to the sizes before any file is read. The commit
  itself, its history and its other files are never pushed.
- `push` writes one commit with no parent on a new branch `agentcompass/<job>` of the transfer repository, never forced
  and never on another branch, in the form the runner declares it reads (`form`): `branch`, a tree of exactly those
  files, for a reader that reads files at a branch through its connector; `import`, the same tree, for a runner whose
  app imports the branch by its address and hands it to the runner's computer as GitHub's archive of it (the runner
  rebuilds the tree id from what it received, so the archive must hold the files byte for byte: IMPORT_LEFT_OUT);
  `archive`, the files as one gzip tar archive in base64 text parts, for a runner whose connector returns whole text
  blobs and that rebuilds the tree on its own computer (it checks the tree id to show it holds exactly those files). It records the push before it is made (one file per push in `transfer-pushes/`); `remove` deletes such a branch, and only one this module
  recorded. The push and the deletion use the user's own `gh` login on this machine; no credential goes to a runner.
- `unreadable` says whether an account was seen unable to read a transfer repository (its import gave the answer
  measured to mean so: `mark_unreadable`): a local observation of that account and that repository, never a shipped
  default, that ends by itself after UNREADABLE_SECONDS or when a run of that account that started after it is seen
  reading that repository (`readable`).
- `collected` removes the branch a transfer manifest names (the result was collected, or the task was seen failed);
  `sweep` removes every recorded branch older than KEEP_SECONDS, at each push, each collection and each tray collector
  tick (tray/usage_collect.py), so a branch whose task nobody collects ends by its age without another transfer.
"""
import base64
import difflib
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
from urllib.parse import quote

import override_store
import workspace_transfer

REPO = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+')
BRANCH_PREFIX = 'agentcompass/'
CONFIG_FILE = 'transfer-repo.json'
LEGACY_CONFIG_FILE = 'dot-plugin.json'
PROBE_FILE = 'transfer-repo-probe.json'
AUTO_DISCOVER_NAMES = ('dot-transfer', 'agentcompass-transfer')
AUTO_DISCOVER_LIMIT = 100
AUTO_DISCOVER_COOLDOWN_SECONDS = 3600
# How long a pushed branch stays when its task is never collected. A Dot task holds a lease of about an hour and is
# retried up to three times (dot-subagent SKILL.md, Outcomes), each attempt fetching the parts again; a day covers that
# with a queue in front of it.
KEEP_SECONDS = 24 * 3600
LINE = 76                   # base64 line length, as `base64 -w 76` writes it
GH_SECONDS = 60
PUSH_SECONDS = 600
# What the runner's git is told so that `git add` stores each file byte for byte (no line-ending or filter conversion
# from the repository's own .gitattributes): $GIT_DIR/info/attributes outranks every other attributes file.
VERBATIM = '* -text -eol -crlf -filter -ident'
# The one identity a transfer commit carries. author.* and committer.* outrank user.* in git's configuration, and a
# value given with -c outranks every configuration file (system, global, the repository's own): all four are given.
IDENTITY = tuple(arg for key in ('user', 'author', 'committer') for arg in (
    '-c', f'{key}.name=AgentCompass transfer', '-c', f'{key}.email=transfer@agentcompass.invalid'))


# The tray's collector, a process with no console, runs the sweep: a child started without this opens a console
# window of its own.
NO_WINDOW = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}


def state_dir():
    return Path(os.environ.get('ROUTER_STATE_DIR') or Path.home() / '.agent-compass').expanduser()


def pushes_dir():
    return state_dir() / 'transfer-pushes'


def _record_path(repo, branch, returns_branch=None):
    """The record of one push: its file name alone says which repository and branch and, for work whose change comes
    back on a return branch, that branch (`owner~name~job~returns_branch.json`; git allows no `~` in a name), so a
    record whose content is damaged is still known, with what was written back for it, and removed by its file's own
    age. Without `returns_branch`, the record of `branch` as it exists."""
    owner, name = repo.split('/')
    stem = f'{owner}~{name}~{branch[len(BRANCH_PREFIX):]}'
    if returns_branch:
        return pushes_dir() / f'{stem}~{returns_branch}.json'
    found = sorted(pushes_dir().glob(f'{stem}~*.json')) if pushes_dir().is_dir() else []
    return found[0] if found else pushes_dir() / f'{stem}.json'


def _returns_of(record):
    """The place on the return branch a record's push had its change written back to (returns_place), read from the
    record's file name; None when it had none."""
    named = record.stem.split('~')
    return {'branch': named[3], 'path': RETURNS_PREFIX + named[2]} if len(named) == 4 else None


def _records():
    """[(record file, repo, branch, pushed at)] of every recorded push."""
    out = []
    for path in sorted(pushes_dir().glob('*~*~*.json')) if pushes_dir().is_dir() else ():
        owner, name, job = path.stem.split('~')[:3]
        try:
            at = float(json.loads(path.read_text(encoding='utf-8'))['at'])
        except (OSError, ValueError, KeyError, TypeError):
            at = path.stat().st_mtime
        out.append((path, f'{owner}/{name}', BRANCH_PREFIX + job, at))
    return out


def config_path(base=None):
    return (Path(base).expanduser() if base is not None else state_dir()) / CONFIG_FILE


def legacy_config_path(base=None):
    return (Path(base).expanduser() if base is not None else state_dir()) / LEGACY_CONFIG_FILE


def _read_json_dict(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def configured_source(base=None, environ=None):
    """Return `(repo, source)` without any network call or file write.

    `source` is one of:
    - `'env'`: `DOT_TRANSFER_REPO` names a valid `owner/name`.
    - `'config'`: `transfer-repo.json` holds a valid `owner/name`.
    - `'cleared'`: `transfer-repo.json` explicitly sets `transfer_repo` to empty (user turned transfer off).
    - `'legacy'`: `transfer-repo.json` has no `transfer_repo` entry yet, and legacy `dot-plugin.json` holds a valid one.
    - `'none'`: no valid repository is configured.
    """
    env = os.environ if environ is None else environ
    env_value = env.get('DOT_TRANSFER_REPO')
    if isinstance(env_value, str) and REPO.fullmatch(env_value.strip()):
        return env_value.strip(), 'env'
    cfg = _read_json_dict(config_path(base))
    if cfg is not None and 'transfer_repo' in cfg:
        raw = cfg.get('transfer_repo')
        clean = raw.strip() if isinstance(raw, str) else ''
        if not clean:
            return None, 'cleared'
        return (clean, 'config') if REPO.fullmatch(clean) else (None, 'none')
    legacy = _read_json_dict(legacy_config_path(base))
    if legacy is not None:
        raw = legacy.get('transfer_repo')
        clean = raw.strip() if isinstance(raw, str) else ''
        if REPO.fullmatch(clean):
            return clean, 'legacy'
    return None, 'none'


def configured(base=None, environ=None):
    """The configured transfer repository `owner/name`, or None. A value that is not a GitHub `owner/name` is None."""
    return configured_source(base=base, environ=environ)[0]


def save_configured(repo, base=None):
    """Persist `transfer_repo` atomically into `transfer-repo.json` (empty string records an explicit clear)."""
    clean = repo.strip() if isinstance(repo, str) else ''
    path = config_path(base)
    with override_store.locked(path):
        existing = _read_json_dict(path) or {}
        existing['transfer_repo'] = clean
        override_store.write(path, existing)
    return clean


def _write_configured_if_source(repo, expected_sources, base=None):
    """Under the config file lock, re-check disk state and write only if it still matches `expected_sources`."""
    clean = repo.strip() if isinstance(repo, str) else ''
    path = config_path(base)
    with override_store.locked(path):
        current_repo, current_source = configured_source(base=base, environ={})
        if current_source not in expected_sources:
            return False, current_repo, current_source
        existing = _read_json_dict(path) or {}
        existing['transfer_repo'] = clean
        override_store.write(path, existing)
        return True, clean, 'config'


def migrate_legacy_config(base=None):
    """Copy a legacy `dot-plugin.json` `transfer_repo` into `transfer-repo.json` once; return migrated repo or None."""
    repo, source = configured_source(base=base, environ={})
    if source != 'legacy' or not repo:
        return None
    wrote, final_repo, _ = _write_configured_if_source(repo, ('legacy',), base=base)
    return final_repo if wrote else None


def git_root(path):
    """Canonical git top-level directory for `path` (including subdirectories), or None if not in a git repo."""
    try:
        candidate = Path(path).expanduser()
        if not candidate.is_dir():
            return None
        proc = subprocess.run(['git', '-C', str(candidate), 'rev-parse', '--show-toplevel'],
                              capture_output=True, timeout=10, **NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    top = proc.stdout.decode('utf-8', 'replace').strip()
    return top or None


class WorkspaceDiscoveryError(OSError):
    """Raised when local workspace history exists but cannot be read safely."""


def known_workspaces(extra=(), state_base=None):
    """Deduplicated git roots known on this machine (extra paths, cwd, and all dispatch.sqlite3 workspaces).

    Raises `WorkspaceDiscoveryError` if `dispatch.sqlite3` exists on disk but cannot be read, so callers fail closed
    instead of auto-claiming without the full business-repo exclusion list.
    """
    raw = [*(extra or ())]
    try:
        raw.append(Path.cwd())
    except OSError:
        pass
    root = Path(state_base).expanduser() if state_base is not None else state_dir()
    db = root / 'dispatch.sqlite3'
    if db.is_file():
        conn = None
        try:
            conn = sqlite3.connect(f'file:{db.as_posix()}?mode=ro', uri=True, timeout=2)
            rows = conn.execute(
                "SELECT DISTINCT json_extract(data, '$.workspace') FROM dispatches "
                "WHERE json_extract(data, '$.workspace') IS NOT NULL"
            ).fetchall()
            raw.extend(r[0] for r in rows if isinstance(r[0], str) and r[0].strip())
        except sqlite3.Error as exc:
            raise WorkspaceDiscoveryError('workspace_history_unreadable') from exc
        finally:
            if conn is not None:
                conn.close()
    roots = []
    seen = set()
    for item in raw:
        top = git_root(item)
        if not top:
            continue
        key = os.path.normcase(os.path.normpath(top))
        if key not in seen:
            seen.add(key)
            roots.append(top)
    return tuple(roots)


def discover_private_repo(run=None, workspaces=()):
    """Read-only lookup via `gh` for an existing private transfer repository owned by the signed-in user.

    Never creates a remote repository and never runs on the routing hot path. Returns a dict with `status` in
    (`found`, `not_found`, `ambiguous`, `truncated`, `gh_unavailable`, `gh_unauthenticated`, `error`), `repo`,
    and `candidates`. Error `detail` is a redacted classification code, never raw CLI stderr/stdout.
    """
    run = gh if run is None else run
    code, out, err = run(
        'repo', 'list', '--visibility', 'private',
        '--json', 'nameWithOwner,name,isPrivate,visibility',
        '--limit', str(AUTO_DISCOVER_LIMIT),
    )
    if code == 127:
        return {'status': 'gh_unavailable', 'repo': None, 'candidates': [], 'detail': 'gh_not_installed'}
    if code != 0:
        low = (err or out or '').lower()
        unauth = any(tok in low for tok in ('auth login', 'not logged', 'authentication', 'no oauth token', 'gh auth'))
        return {'status': 'gh_unauthenticated' if unauth else 'error', 'repo': None, 'candidates': [],
                'detail': 'gh_auth_required' if unauth else 'gh_command_failed'}
    try:
        items = json.loads(out)
    except ValueError:
        return {'status': 'error', 'repo': None, 'candidates': [], 'detail': 'gh_invalid_json'}
    if not isinstance(items, list):
        return {'status': 'error', 'repo': None, 'candidates': [], 'detail': 'gh_invalid_json'}
    workspace_dirs = []
    seen_ws = set()
    for w in (workspaces or ()):
        if not w:
            continue
        resolved = git_root(w) or str(Path(w))
        key = os.path.normcase(os.path.normpath(resolved))
        if key not in seen_ws:
            seen_ws.add(key)
            workspace_dirs.append(resolved)
    candidates = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get('isPrivate') is not True:
            continue
        vis = item.get('visibility')
        if not isinstance(vis, str) or vis.strip().upper() != 'PRIVATE':
            continue
        full = str(item.get('nameWithOwner') or '').strip()
        if not REPO.fullmatch(full) or full.lower() in seen:
            continue
        repo_name = full.split('/', 1)[1].lower()
        if repo_name not in AUTO_DISCOVER_NAMES:
            continue
        listed_name = item.get('name')
        if listed_name is not None and str(listed_name).strip().lower() != repo_name:
            continue
        if any(own_remote(ws, full) is not False for ws in workspace_dirs):
            continue
        seen.add(full.lower())
        candidates.append(full)
    if len(items) >= AUTO_DISCOVER_LIMIT:
        return {'status': 'truncated', 'repo': None, 'candidates': candidates, 'detail': 'repo_list_truncated'}
    if len(candidates) == 1:
        return {'status': 'found', 'repo': candidates[0], 'candidates': candidates}
    if len(candidates) > 1:
        return {'status': 'ambiguous', 'repo': None, 'candidates': candidates}
    return {'status': 'not_found', 'repo': None, 'candidates': []}


def ensure_configured(run=None, workspaces=None, base=None, environ=None, dry_run=False, allow_network=True):
    """Migrate a legacy setting or auto-claim a unique existing private transfer repo (off the routing hot path)."""
    repo, source = configured_source(base=base, environ=environ)
    if source in ('env', 'config'):
        return {'action': 'configured', 'repo': repo, 'source': source}
    if source == 'cleared':
        return {'action': 'cleared', 'repo': None, 'source': 'cleared'}
    if source == 'legacy':
        if dry_run:
            return {'action': 'would_migrate', 'repo': repo, 'source': 'legacy'}
        wrote, final_repo, final_source = _write_configured_if_source(repo, ('legacy',), base=base)
        if wrote:
            return {'action': 'migrated', 'repo': final_repo, 'source': 'config'}
        return {'action': 'configured' if final_repo else 'cleared', 'repo': final_repo, 'source': final_source}
    if not allow_network:
        return {'action': 'not_configured', 'repo': None, 'source': 'none'}
    if workspaces is None:
        root = Path(base).expanduser() if base is not None else state_dir()
        try:
            workspaces = known_workspaces(state_base=root)
        except WorkspaceDiscoveryError:
            return {'action': 'error', 'repo': None, 'source': 'none',
                    'candidates': [], 'detail': 'workspace_history_unreadable'}
    found = discover_private_repo(run=run, workspaces=workspaces)
    if found['status'] == 'found' and found['repo']:
        if dry_run:
            return {'action': 'would_claim', 'repo': found['repo'], 'source': 'none', 'candidates': found['candidates']}
        wrote, final_repo, final_source = _write_configured_if_source(found['repo'], ('none',), base=base)
        if wrote:
            return {'action': 'claimed', 'repo': final_repo, 'source': 'config', 'candidates': found['candidates']}
        return {'action': 'configured' if final_repo else 'cleared', 'repo': final_repo, 'source': final_source}
    return {'action': found['status'], 'repo': None, 'source': 'none',
            'candidates': found.get('candidates', []), 'detail': found.get('detail')}


def maintain(run=None, workspaces=None, base=None, environ=None, now=None, cooldown=AUTO_DISCOVER_COOLDOWN_SECONDS):
    """Low-frequency background maintenance for the tray collector tick: migrate legacy config or probe `gh`."""
    repo, source = configured_source(base=base, environ=environ)
    if source in ('env', 'config', 'cleared'):
        return {'action': 'configured' if repo else 'cleared', 'repo': repo, 'source': source}
    if source == 'legacy':
        wrote, final_repo, final_source = _write_configured_if_source(repo, ('legacy',), base=base)
        if wrote:
            return {'action': 'migrated', 'repo': final_repo, 'source': 'config'}
        return {'action': 'configured' if final_repo else 'cleared', 'repo': final_repo, 'source': final_source}
    now = time.time() if now is None else float(now)
    root = Path(base).expanduser() if base is not None else state_dir()
    probe = root / PROBE_FILE
    try:
        with override_store.locked(probe):
            last = _read_json_dict(probe) or {}
            last_at = last.get('at')
            if isinstance(last_at, (int, float)) and now - float(last_at) < cooldown:
                return {'action': 'cooldown', 'repo': None, 'source': 'none'}
            # Reserve this probe slot before releasing the lock so concurrent ticks do not probe gh twice.
            override_store.write(probe, {'at': now, 'action': 'probing', 'repo': None})
    except (OSError, TimeoutError):
        return {'action': 'cooldown', 'repo': None, 'source': 'none'}
    result = ensure_configured(run=run, workspaces=workspaces, base=base, environ=environ, dry_run=False, allow_network=True)
    try:
        with override_store.locked(probe):
            override_store.write(probe, {'at': now, 'action': result.get('action'), 'repo': result.get('repo')})
    except (OSError, TimeoutError):
        pass
    return result


def gh(*args, timeout=GH_SECONDS):
    """Run the gh CLI (the user's own login): (exit code, stdout, stderr). A missing gh is exit 127."""
    executable = shutil.which('gh')
    if not executable:
        return 127, '', 'gh is not installed'
    try:
        proc = subprocess.run([executable, *args], capture_output=True, timeout=timeout, **NO_WINDOW)
    except subprocess.TimeoutExpired:
        return 1, '', f'gh did not answer within {timeout:g} s'
    except OSError as exc:
        return 1, '', str(exc)
    return proc.returncode, proc.stdout.decode('utf-8', 'replace'), proc.stderr.decode('utf-8', 'replace')


def gh_routing(*args):
    """gh as routing asks it (reach): bounded like routing's one other network request (workspace_transfer
    PROBE_SECONDS), so a gh that hangs costs a routing decision seconds, not a minute; no answer excludes the runner."""
    return gh(*args, timeout=workspace_transfer.PROBE_SECONDS)


def visibility(repo, run=gh):
    """'private', 'public' or 'internal' (an organisation's repository its members can read), as GitHub answers the
    user's own login; else why it could not be read."""
    code, out, err = run('api', f'repos/{repo}', '--jq', '.visibility')
    if code == 0 and out.strip() in ('private', 'public', 'internal'):
        return out.strip()
    return f'GitHub did not say whether {repo} is private ({(err or out).strip()[:160] or f"gh exit {code}"})'


def write_plan(path, workspace, commit, held_back, repo, reads, job, working_tree=False, expected_digests=None,
               include_diff=False, ref_repos=None, alias=None, base_commit=None, extra_files=None):
    """What a launcher that runs later (a consultation's own command) pushes, written now: the push itself happens in
    that command, right before it sends (push_planned), so nothing is pushed for a launch that never runs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {'workspace': workspace, 'commit': commit, 'held_back': held_back, 'repo': repo, 'reads': reads, 'job': job}
    if working_tree:
        doc['working_tree'] = True
    if include_diff:
        doc['include_diff'] = True
    if base_commit:
        doc['base_commit'] = base_commit
    if extra_files:
        doc['extra_files'] = list(extra_files)
    if expected_digests is not None:
        doc['expected_digests'] = expected_digests
    if ref_repos:
        doc['ref_repos'] = ref_repos
    if alias:
        doc['alias'] = alias
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')
    return path


def push_planned(path, run=gh):
    """Push what `write_plan` wrote (push): the permission is asked again and the files are read now."""
    plan = json.loads(Path(path).read_text(encoding='utf-8'))
    return push(plan['workspace'], plan['commit'], plan['held_back'], plan['repo'], plan['reads'], plan['job'],
                run=run, working_tree=bool(plan.get('working_tree')), expected_digests=plan.get('expected_digests'),
                include_diff=bool(plan.get('include_diff')), ref_repos=plan.get('ref_repos'),
                alias=plan.get('alias'), base_commit=plan.get('base_commit'),
                extra_files=plan.get('extra_files'))


def remote_url(repo):
    return f'https://github.com/{repo}.git'


def own_remote(workspace, repo):
    """Whether `repo` is one of the workspace's own remotes, or None when the remotes cannot be read. A remote counts
    when its URL ends in <owner>/<name> (`.git` optional) whatever the host and form (https, scp-like, ssh:// on any
    port, a host alias of the user's ssh configuration), since which host an alias names cannot be known here."""
    try:
        proc = subprocess.run(['git', '-C', workspace, 'remote', '-v'], capture_output=True, timeout=30, **NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    wanted = repo.lower().split('/')
    for line in proc.stdout.decode('utf-8', 'replace').splitlines():
        url = (line.split() + ['', ''])[1].lower().rstrip('/')
        url = url[:-len('.git')] if url.endswith('.git') else url
        if re.split(r'[:/\\]+', url)[-2:] == wanted:
            return True
    return False


def permit(workspace, repo, run=gh):
    """Why `repo` may not take a push from `workspace`, or None: only a repository GitHub calls private (not public, not
    internal, not unreadable) that is not one of the workspace's own remotes. Asked at routing and again at the push."""
    own = own_remote(workspace, repo)
    if own is None:
        return (f"this workspace's git remotes could not be read, so it is not known that the configured transfer "
                f'repository {repo} is not one of them; work is pushed only to a separate private transfer repository')
    if own:
        return (f'the configured transfer repository {repo} is a remote of this workspace itself; work is pushed only to '
                'a separate private transfer repository')
    seen = visibility(repo, run)
    if seen in ('public', 'internal'):
        return f'the configured transfer repository {repo} is {seen}, and work is pushed only to a private one'
    if seen != 'private':
        return seen + '; work is pushed only to a repository seen to be private'
    return None


def tree_id(entries):
    """The git tree id of `entries` [(path, mode, blob id)], as `git write-tree` computes it."""
    root = {}
    for path, mode, blob in entries:
        node, parts = root, path.split('/')
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = (mode, blob)

    def write(node):
        items = []
        for name, value in node.items():
            if isinstance(value, dict):
                items.append((name.encode() + b'/', b'40000 ' + name.encode() + b'\0' + bytes.fromhex(write(value))))
            else:
                items.append((name.encode(), value[0].encode() + b' ' + name.encode() + b'\0' + bytes.fromhex(value[1])))
        body = b''.join(entry for _, entry in sorted(items))
        return hashlib.sha1(b'tree %d\0' % len(body) + body).hexdigest()

    return write(root)


def _blobs(workspace, ids):
    """{blob id: bytes} read from the workspace's object store."""
    proc = subprocess.run(['git', '-C', workspace, 'cat-file', '--batch'], input=''.join(f'{i}\n' for i in ids).encode(),
                          capture_output=True, timeout=300, **NO_WINDOW)
    if proc.returncode != 0:
        raise OSError(proc.stderr.decode('utf-8', 'replace').strip()[:200] or 'git cat-file failed')
    data, at, out = proc.stdout, 0, {}
    for _ in ids:
        end = data.index(b'\n', at)
        blob, kind, size = data[at:end].decode().split(' ')
        at = end + 1
        out[blob] = data[at:at + int(size)]
        at += int(size) + 1
    return out


def listing(workspace, commit):
    """The commit's entries [(path, mode, blob id or gitlink, size or None)], read with `git ls-tree -r -l`: no file."""
    listed = subprocess.run(['git', '-C', workspace, '-c', 'core.quotepath=off', 'ls-tree', '-r', '-l', '-z', '--full-tree',
                             commit], capture_output=True, timeout=60, **NO_WINDOW)
    if listed.returncode != 0:
        raise OSError(listed.stderr.decode('utf-8', 'replace').strip()[:200] or 'git ls-tree failed')
    out = []
    for item in listed.stdout.decode('utf-8', 'replace').split('\0'):
        if item:
            meta, path = item.split('\t', 1)
            mode, _kind, blob, size = meta.split()
            out.append((path, mode, blob, int(size) if size.isdigit() else None))
    return out


# A file here, at its path on a branch of the transfer repository (the `branch` form), is a GitHub Actions workflow of
# that repository: GitHub would start it on the push, and a login without the `workflow` scope may not push it. So it
# stays out of that form; the `archive` form holds files only inside its parts, where nothing runs. Nothing else of
# the repository's settings is read or changed.
WORKFLOWS = '.github/workflows/'
WORKFLOW_WHY = ('a GitHub Actions workflow: at its path in the transfer repository it would run there, so the branch '
                'form leaves it out')


def workflows(entries):
    """{path: why} of the entries the `branch` form leaves out as GitHub Actions workflows."""
    return {path: WORKFLOW_WHY for path, *_ in entries if path.startswith(WORKFLOWS)}


# The forms that push the files as a tree at their own paths (the others push an archive in parts).
TREE_FORMS = ('branch', 'import')
# In the `import` form GitHub builds the archive the runner receives (`git archive` of the branch), and a
# .gitattributes file there changes what it holds: export-ignore drops files, export-subst rewrites them, eol and text
# attributes convert line endings. Left out, the archive holds every pushed file byte for byte, so the tree the runner
# rebuilds from it is the pushed tree (measured 2026-12-08: a 476-file branch's GitHub archive gave its tree exactly).
IMPORT_LEFT_OUT = ('.gitattributes',)
IMPORT_WHY = ('a .gitattributes file: GitHub builds the archive the runner imports by it (export-ignore, export-subst, '
              'line endings), so the import form leaves it out and the archive holds the other files byte for byte')


def form_left_out(form, names):
    """{path: why} of the paths a form leaves out by where they are (`names`: paths, or entries whose first item is the
    path): workflows in a tree form, and .gitattributes files in the import form."""
    paths = [n if isinstance(n, str) else n[0] for n in names]
    out = workflows([(p,) for p in paths]) if form in TREE_FORMS else {}
    if form == 'import':
        out.update({p: IMPORT_WHY for p in paths if p.rsplit('/', 1)[-1] in IMPORT_LEFT_OUT})
    return out


def _candidates(entries, held_back, form=None):
    """(entries that may leave in `form` by name and mode, {path: why} of the others)."""
    kept, left = [], {}
    running = form_left_out(form, entries)
    for path, mode, blob, size in entries:
        why = workspace_transfer.entry_held_back(path, mode) or held_back.get(path) or running.get(path)
        if why:
            left[path] = why
        else:
            kept.append((path, mode, blob, size))
    return kept, left


class TooLarge(ValueError):
    """The commit's files that may leave exceed the bound the runner declares: nothing was read or pushed."""


def _disk_entry_issue(root, real_root, path):
    """Verify a tracked working-tree path is a regular non-symlink file whose real path stays inside `real_root`.
    Returns (why_held_back_or_None, exists_bool)."""
    disk = root / path
    if disk.is_symlink():
        return 'a symbolic link', True
    if not disk.exists():
        return None, False
    if not disk.is_file():
        return 'not a regular file', True
    try:
        if real_root not in disk.resolve().parents:
            return workspace_transfer.OUTSIDE, True
    except OSError:
        return 'not readable', True
    return None, True


def working_tree_listing(workspace):
    """Tracked working-tree entries [(path, mode, index blob id, disk size or None)] from `git ls-files --stage`,
    skipping paths deleted on disk. Untracked and gitignored files are never listed."""
    listed = subprocess.run(['git', '-C', workspace, '-c', 'core.quotepath=off', 'ls-files', '-z', '--stage'],
                            capture_output=True, timeout=60, **NO_WINDOW)
    if listed.returncode != 0:
        raise OSError(listed.stderr.decode('utf-8', 'replace').strip()[:200] or 'git ls-files failed')
    root = Path(workspace)
    real_root = root.resolve()
    by_path = {}
    for item in listed.stdout.decode('utf-8', 'replace').split('\0'):
        if not item or '\t' not in item:
            continue
        meta, path = item.split('\t', 1)
        parts = meta.split()
        if len(parts) < 3:
            continue
        by_path[path] = (parts[0], parts[1])
    out = []
    for path, (mode, blob) in by_path.items():
        if mode == '160000':
            out.append((path, mode, blob, None))
            continue
        why, exists = _disk_entry_issue(root, real_root, path)
        if not exists:
            continue        # deleted in working tree: absent from the snapshot
        if why == 'a symbolic link':
            out.append((path, '120000', blob, None))
            continue
        if why == 'not a regular file':
            out.append((path, '040000', blob, None))
            continue
        if why:
            out.append((path, mode, blob, None))
            continue
        try:
            size = (root / path).stat().st_size
        except OSError:
            size = None
        out.append((path, mode, blob, size))
    return out


def _dirty_tracked_paths(workspace):
    """Tracked paths whose working-tree or staged state differs from HEAD."""
    proc = subprocess.run(['git', '-C', workspace, '--no-optional-locks', '-c', 'core.quotepath=off', 'status',
                           '--porcelain=v1', '-z', '--no-renames', '--untracked-files=no'],
                          capture_output=True, timeout=60, **NO_WINDOW)
    if proc.returncode != 0:
        raise OSError(proc.stderr.decode('utf-8', 'replace').strip()[:200] or 'git status failed')
    return {entry[3:] for entry in proc.stdout.decode('utf-8', 'replace').split('\0') if len(entry) > 3}


def _working_tree_entries(workspace, commit):
    """Align working-tree entry sizes to the actual source read by `snapshot` (HEAD blob size for unmodified tracked
    files, disk size for dirty/staged ones) and collect any working-tree path boundary issues."""
    head_map = {path: (blob, size) for path, _mode, blob, size in listing(workspace, commit)}
    dirty = _dirty_tracked_paths(workspace)
    root = Path(workspace)
    real_root = root.resolve()
    sized, disk_issues = [], {}
    for path, mode, blob, disk_size in working_tree_listing(workspace):
        if mode != '160000':
            why, exists = _disk_entry_issue(root, real_root, path)
            if not exists:
                continue
            if why:
                disk_issues[path] = why
                sized.append((path, mode, blob, None))
                continue
        if path not in dirty and path in head_map and blob == head_map[path][0]:
            sized.append((path, mode, head_map[path][0], head_map[path][1]))
        else:
            sized.append((path, mode, blob, disk_size))
    return sized, head_map, dirty, disk_issues


DIFF_PATCH_NAME = '.agentcompass-diff.patch'
BASE_DIFF_PATCH_NAME = '.agentcompass-base-diff.patch'
EXTRA_FILES_PREFIX = '.agentcompass-extra/'
_AUTO_BASE_CANDIDATES = (
    ('@{upstream}', None),
    ('refs/remotes/origin/HEAD', None),
    ('refs/remotes/origin/main', 'origin/main'),
    ('refs/remotes/origin/master', 'origin/master'),
    ('refs/heads/main', 'main'),
    ('refs/heads/master', 'master'),
)


def _git_local(workspace, *args):
    proc = subprocess.run(['git', '-C', workspace, '--no-optional-locks', '-c', 'core.quotepath=off', *args],
                          capture_output=True, timeout=30, **NO_WINDOW)
    return proc.returncode, proc.stdout.decode('utf-8', 'replace').strip()


def resolve_base_commit(workspace, commit, base_ref=None):
    """Resolve a local baseline commit for read-only diff packaging (zero network, no credentials).

    With an explicit `base_ref`, verifies it as a commit (raising ValueError if unresolvable) and uses
    `merge-base(base_ref, commit)` when they share history (matching `git diff base_ref...HEAD`), else the commit
    itself. Without `base_ref`, inspects local upstream/default branch refs and nearest remote-tracking ancestor and
    returns `{'base_commit', 'base_ref', 'auto'}` only when a distinct ancestor exists, else None. The nearest
    remote-tracking ancestor is tried only for a commit no remote-tracking ref contains (an unpushed one).
    """
    if not commit:
        if base_ref:
            raise ValueError(f'workspace {workspace} has no commit yet; --base-ref {base_ref!r} cannot be resolved')
        return None
    if base_ref:
        code, ref_sha = _git_local(workspace, 'rev-parse', '--verify', '--quiet', f'{base_ref}^{{commit}}')
        if code != 0 or not ref_sha:
            raise ValueError(f'--base-ref {base_ref!r} could not be resolved as a Git commit in {workspace}')
        mb_code, mb_sha = _git_local(workspace, 'merge-base', ref_sha, commit)
        base_sha = mb_sha if (mb_code == 0 and mb_sha) else ref_sha
        if base_sha == commit:
            return {'base_commit': None, 'base_ref': base_ref, 'auto': False, 'same_as_head': True}
        return {'base_commit': base_sha, 'base_ref': base_ref, 'auto': False}
    for ref, default_label in _AUTO_BASE_CANDIDATES:
        code, ref_sha = _git_local(workspace, 'rev-parse', '--verify', '--quiet', f'{ref}^{{commit}}')
        if code != 0 or not ref_sha:
            continue
        mb_code, mb_sha = _git_local(workspace, 'merge-base', ref_sha, commit)
        if mb_code != 0 or not mb_sha or mb_sha == commit:
            continue
        label = default_label or ref
        if ref == '@{upstream}':
            s_code, s_name = _git_local(workspace, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{upstream}')
            if s_code == 0 and s_name:
                label = s_name
        elif ref == 'refs/remotes/origin/HEAD':
            s_code, s_name = _git_local(workspace, 'symbolic-ref', '--quiet', '--short', 'refs/remotes/origin/HEAD')
            if s_code == 0 and s_name:
                label = s_name
        return {'base_commit': mb_sha, 'base_ref': label, 'auto': True}
    # Fallback: nearest remote-tracking ancestor distinct from HEAD (for unpushed commits on non-main branches).
    # A commit some remote-tracking ref already contains is pushed: an unrelated remote branch is no baseline for it.
    r_code, refs_out = _git_local(workspace, 'for-each-ref', '--format=%(objectname)', 'refs/remotes/')
    if r_code == 0 and refs_out:
        bases = set()
        for ref_sha in refs_out.splitlines():
            if not ref_sha:
                continue
            mb_code, mb_sha = _git_local(workspace, 'merge-base', ref_sha, commit)
            if mb_code == 0 and mb_sha == commit:
                return None
            if mb_code == 0 and mb_sha:
                bases.add(mb_sha)
        if bases:
            best_sha, best_dist = None, None
            for b in sorted(bases):
                c_code, c_out = _git_local(workspace, 'rev-list', '--count', f'{b}..{commit}')
                if c_code == 0 and c_out.isdigit():
                    dist = int(c_out)
                    if best_dist is None or dist < best_dist:
                        best_sha, best_dist = b, dist
            if best_sha:
                return {'base_commit': best_sha, 'base_ref': 'nearest remote ancestor', 'auto': True}
    return None


def mount_aliases(roots):
    """Deterministic, collision-free top-level directory names for multi-repo read-only snapshots."""
    used = set()
    out = []
    for root in roots:
        base = re.sub(r'[^A-Za-z0-9._-]+', '_', Path(root).name).strip('._') or 'repo'
        candidate = base
        idx = 2
        while candidate.lower() in used:
            candidate = f'{base}-{idx}'
            idx += 1
        used.add(candidate.lower())
        out.append(candidate)
    return out


def _pick_diff_path(existing_paths, prefix='', name=DIFF_PATCH_NAME):
    """Return a non-colliding path for a synthetic read-only diff patch (avoiding both files and directories)."""
    occupied = set(existing_paths)
    for p in existing_paths:
        parts = p.split('/')
        for i in range(1, len(parts)):
            occupied.add('/'.join(parts[:i]))
    base = f'{prefix}{name}'
    if base not in occupied:
        return base
    stem, suffix = name.rsplit('.', 1) if '.' in name else (name, '')
    ext = f'.{suffix}' if suffix else ''
    idx = 2
    while f'{prefix}{stem}-{idx}{ext}' in occupied:
        idx += 1
    return f'{prefix}{stem}-{idx}{ext}'


def _build_unified_diff(workspace, base_commit, entries, contents, base_entries, deleted_base_entries,
                        merged_held, form, prefix=''):
    """Build a read-only unified diff patch in memory from already-validated target snapshot contents and base commit.

    Never invokes `git diff -- <paths>` against the live working tree (preventing pathspec globbing, filter bypass,
    and second-read drift). Every modified, added, or deleted path passes the exact same `held_back`, `form_left_out`,
    and strict UTF-8/NUL checks as the snapshot itself.
    """
    if not base_commit:
        return None
    base_map = {p: (mode, blob) for p, mode, blob, _ in base_entries}
    # 1. Modified / added paths (already validated in `entries` and `contents`).
    mod_items = []
    need_base_blobs = set()
    for path, mode, blob in entries:
        if path not in base_map:
            mod_items.append((path, None, None, contents[blob]))
        elif base_map[path][1] != blob:
            old_mode, old_blob = base_map[path]
            if old_mode not in ('100644', '100755'):
                continue
            mod_items.append((path, old_mode, old_blob, contents[blob]))
            need_base_blobs.add(old_blob)
    # 2. Deleted paths: apply the full `_candidates` + mounted `form_left_out` filter before reading base blobs.
    del_kept, _ = _candidates(deleted_base_entries, merged_held, form)
    if prefix and del_kept:
        mounted_left = form_left_out(form, [f'{prefix}{p}' for p, _, _, _ in del_kept])
        if mounted_left:
            del_kept = [item for item in del_kept if f'{prefix}{item[0]}' not in mounted_left]
    for _, _, old_blob, _ in del_kept:
        need_base_blobs.add(old_blob)
    if not mod_items and not del_kept:
        return None
    base_blobs = _blobs(workspace, sorted(need_base_blobs)) if need_base_blobs else {}
    changes = []
    for path, old_mode, old_blob, new_data in mod_items:
        if old_blob is None:
            old_text = ''
            from_name = '/dev/null'
        else:
            old_data = base_blobs[old_blob]
            if workspace_transfer.entry_held_back(path, old_mode, old_data, strict=True) is not None:
                continue
            old_text = old_data.decode('utf-8')
            from_name = f'a/{path}'
        new_text = new_data.decode('utf-8')
        if old_text == new_text and old_blob is not None:
            continue
        changes.append((path, from_name, f'b/{path}', old_text.splitlines(), new_text.splitlines()))
    for path, old_mode, old_blob, _ in del_kept:
        old_data = base_blobs[old_blob]
        if workspace_transfer.entry_held_back(path, old_mode, old_data, strict=True) is not None:
            continue
        old_text = old_data.decode('utf-8')
        changes.append((path, f'a/{path}', '/dev/null', old_text.splitlines(), []))
    if not changes:
        return None
    chunks = []
    for path, from_name, to_name, old_lines, new_lines in sorted(changes, key=lambda item: item[0]):
        diff_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile=from_name, tofile=to_name, lineterm=''))
        if diff_lines:
            chunks.append(f'diff --git a/{path} b/{path}\n' + '\n'.join(diff_lines) + '\n')
    if not chunks:
        return None
    patch = ''.join(chunks).encode('utf-8')
    if workspace_transfer._not_text(patch, strict=True) is not None:
        return None
    return patch


def working_tree_diff_patch(workspace, commit, entries, contents, head_entries, deleted_head_entries,
                            merged_held, form, prefix=''):
    """Build a read-only unified diff patch between HEAD and the validated working-tree snapshot."""
    return _build_unified_diff(workspace, commit, entries, contents, head_entries, deleted_head_entries,
                               merged_held, form, prefix=prefix)


def base_commit_diff_patch(workspace, base_commit, entries, contents, merged_held, form, prefix=''):
    """Build a read-only unified diff patch between `base_commit` and the validated snapshot (`entries`/`contents`)."""
    if not base_commit:
        return None
    base_entries = listing(workspace, base_commit)
    target_paths = {p for p, _, _ in entries}
    deleted_base_entries = [item for item in base_entries if item[0] not in target_paths]
    return _build_unified_diff(workspace, base_commit, entries, contents, base_entries, deleted_base_entries,
                               merged_held, form, prefix=prefix)


def _snapshot_single_entries(workspace, commit, held_back, form, working_tree=False, include_diff=False,
                             bound=None, count=None, prefix='', base_commit=None):
    """Collect body entries, contents, extra_blobs, left_out, digests, diff context, and objects dir for one repo."""
    head_entries = listing(workspace, commit) if commit else []
    if working_tree:
        source_entries, head_map, dirty, disk_issues = _working_tree_entries(workspace, commit)
        merged_held = {**disk_issues, **held_back}
    else:
        source_entries = head_entries
        head_map, dirty, merged_held = {}, set(), held_back
    kept, left = _candidates(source_entries, merged_held, form)
    if prefix:
        # Also apply form_left_out to mounted paths (e.g. .gitattributes inside a mounted subdir).
        mounted_left = form_left_out(form, [f'{prefix}{p}' for p, _, _, _ in kept])
        if mounted_left:
            filtered = []
            for item in kept:
                mp = f'{prefix}{item[0]}'
                if mp in mounted_left:
                    left[item[0]] = mounted_left[mp]
                else:
                    filtered.append(item)
            kept = filtered
    total = sum(size or 0 for _, _, _, size in kept)
    scope = 'working tree' if working_tree else 'commit'
    if bound is not None and total > bound:
        raise TooLarge(f"the {scope}'s {len(kept)} file(s) that may leave hold {total} bytes, more than the {bound} the "
                       'runner is declared to read')
    if count is not None and len(kept) > count:
        raise TooLarge(f"the {scope} has {len(kept)} file(s) that may leave, more than the {count} the runner is declared "
                       'to read')
    extra_blobs = {}
    if working_tree:
        from_disk = []
        from_store = []
        for path, mode, blob, _ in kept:
            if path in dirty or path not in head_map or blob != head_map[path][0]:
                from_disk.append((path, mode))
            else:
                from_store.append((path, mode, head_map[path][0]))
        contents = _blobs(workspace, sorted({blob for _, _, blob in from_store})) if from_store else {}
        root = Path(workspace)
        real_root = root.resolve()
        resolved = []
        for path, mode, blob in from_store:
            resolved.append((path, mode, blob, contents[blob], False))
        for path, mode in from_disk:
            why, exists = _disk_entry_issue(root, real_root, path)
            if not exists:
                continue
            if why:
                left[path] = why
                continue
            try:
                data = (root / path).read_bytes()
            except OSError:
                left[path] = 'not readable'
                continue
            new_blob = blob_id(data)
            contents[new_blob] = data
            resolved.append((path, mode, new_blob, data, True))
        entries = []
        for path, mode, blob, data, is_disk in sorted(resolved, key=lambda item: item[0]):
            why = workspace_transfer.entry_held_back(path, mode, data, strict=True)
            if why:
                left[path] = why
            else:
                entries.append((path, mode, blob))
                if is_disk:
                    extra_blobs[blob] = data
    else:
        contents = _blobs(workspace, sorted({blob for _, _, blob, _ in kept})) if kept else {}
        entries = []
        for path, mode, blob, _ in kept:
            why = workspace_transfer.entry_held_back(path, mode, contents[blob])
            if why:
                left[path] = why
            else:
                entries.append((path, mode, blob))
    digests = ({f'{prefix}{path}': workspace_transfer.digest(contents[blob]) for path, _, blob in entries}
               if working_tree else None)
    diff_ctx = None
    if include_diff and (working_tree or (base_commit and base_commit != commit)):
        source_paths = {p for p, _, _, _ in source_entries}
        deleted_head_entries = [item for item in head_entries if item[0] not in source_paths] if working_tree else []
        diff_ctx = {
            'workspace': workspace, 'commit': commit, 'entries': list(entries), 'head_entries': head_entries,
            'deleted_head_entries': deleted_head_entries, 'merged_held': merged_held, 'form': form, 'prefix': prefix,
            'working_tree': working_tree, 'base_commit': base_commit if base_commit != commit else None,
        }
    mounted_entries = [(f'{prefix}{path}', mode, blob) for path, mode, blob in entries]
    mounted_left = {f'{prefix}{path}': why for path, why in left.items()}
    common = subprocess.run(['git', '-C', workspace, 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                            capture_output=True, timeout=30, **NO_WINDOW).stdout.decode('utf-8', 'replace').strip()
    return {
        'entries': mounted_entries,
        'contents': contents,
        'extra_blobs': extra_blobs,
        'left_out': mounted_left,
        'digests': digests,
        'diff_ctx': diff_ctx,
        'objects': str(Path(common) / 'objects'),
    }


def _attach_extra_files(extra_files, entries, contents, extra_blobs, bound, count):
    """Attach validated read-only external files under `.agentcompass-extra/` within `bound`/`count`."""
    if not extra_files:
        return [], sum(len(contents[b]) for _, _, b in entries)
    cur_bytes = sum(len(contents[b]) for _, _, b in entries)
    cur_files = len(entries)
    existing = {p for p, _, _ in entries}
    attached = []
    for item in extra_files:
        mount = str(item.get('mount') or '')
        raw_path = Path(item['path'])
        if not mount.startswith(EXTRA_FILES_PREFIX) or '..' in mount.split('/') or mount in existing:
            raise ValueError(f'invalid extra file mount path: {mount!r}')
        if raw_path.is_symlink():
            raise ValueError(f'extra file {mount} is a symbolic link and cannot be sent')
        if not raw_path.is_file():
            raise ValueError(f'extra file {mount} is not a regular file')
        if workspace_transfer._named_secret(raw_path.name):
            raise ValueError(f'extra file {mount} is named as a credential or key file and cannot be sent')
        data = raw_path.read_bytes()
        why = workspace_transfer._not_text(data, strict=True)
        if why:
            raise ValueError(f'extra file {mount} is {why} and cannot be sent')
        if bound is not None and cur_bytes + len(data) > bound:
            raise TooLarge(f'adding extra read-only file {mount} ({len(data)} bytes) exceeds the {bound} byte limit')
        if count is not None and cur_files + 1 > count:
            raise TooLarge(f'adding extra read-only file {mount} exceeds the {count} file limit')
        blob = blob_id(data)
        contents[blob] = data
        extra_blobs[blob] = data
        entries.append((mount, '100644', blob))
        existing.add(mount)
        attached.append(mount)
        cur_bytes += len(data)
        cur_files += 1
    if attached:
        entries.sort(key=lambda item: item[0])
    return attached, cur_bytes


def _attach_diff_patches(diff_contexts, entries, contents, extra_blobs, left_out, bound, count):
    """After all repository body and extra files have been reserved within `bound`/`count`, spend remaining budget on diff patches."""
    diff_files = []
    cur_bytes = sum(len(contents[b]) for _, _, b in entries)
    cur_files = len(entries)

    def _try_mount(ctx, patch_bytes, default_name):
        nonlocal cur_bytes, cur_files
        if not patch_bytes:
            return
        rel_existing = {p for p, _, _ in ctx['entries']} | {
            df[len(ctx['prefix']):] for df in diff_files if df.startswith(ctx['prefix'])
        }
        patch_rel = _pick_diff_path(rel_existing, name=default_name)
        mounted_patch = f"{ctx['prefix']}{patch_rel}"
        if ((bound is not None and cur_bytes + len(patch_bytes) > bound)
                or (count is not None and cur_files + 1 > count)):
            left_out[mounted_patch] = 'diff patch omitted to stay within transfer size/file limits'
            return
        patch_blob = blob_id(patch_bytes)
        contents[patch_blob] = patch_bytes
        extra_blobs[patch_blob] = patch_bytes
        entries.append((mounted_patch, '100644', patch_blob))
        diff_files.append(mounted_patch)
        cur_bytes += len(patch_bytes)
        cur_files += 1

    for ctx in diff_contexts:
        if not ctx:
            continue
        if ctx.get('working_tree'):
            wt_patch = working_tree_diff_patch(
                ctx['workspace'], ctx['commit'], ctx['entries'], contents,
                ctx['head_entries'], ctx['deleted_head_entries'], ctx['merged_held'], ctx['form'], prefix=ctx['prefix'],
            )
            _try_mount(ctx, wt_patch, DIFF_PATCH_NAME)
        if ctx.get('base_commit'):
            base_patch = base_commit_diff_patch(
                ctx['workspace'], ctx['base_commit'], ctx['entries'], contents,
                ctx['merged_held'], ctx['form'], prefix=ctx['prefix'],
            )
            _try_mount(ctx, base_patch, BASE_DIFF_PATCH_NAME)
    if diff_files:
        entries.sort(key=lambda item: item[0])
    return diff_files, cur_bytes


def snapshot(workspace, commit, held_back, form, bound=None, count=None, working_tree=False, include_diff=False,
             base_commit=None, extra_files=None):
    """What a launch pushes for `commit` (or its tracked working tree when `working_tree` is true) in `form`
    ('archive', 'branch' or 'import'). `held_back` ({name: why}, the working tree's reading) is added to what each
    entry says (workspace_transfer.entry_held_back), and the files' bytes and number are checked against `bound` and
    `count` before any is read and again on the actual snapshot bytes (TooLarge). {'entries': [(path, mode, blob id)],
    'tree', 'files', 'bytes', 'archive' (gzip tar bytes, for an archive), 'left_out': {path: why}, 'objects': the
    object directory, 'extra_blobs': {blob id: bytes}}."""
    scope = 'working tree' if working_tree else 'commit'
    part = _snapshot_single_entries(workspace, commit, held_back, form, working_tree=working_tree,
                                    include_diff=include_diff, bound=bound, count=count, base_commit=base_commit)
    entries, contents, extra_blobs, left_out = part['entries'], part['contents'], part['extra_blobs'], part['left_out']
    body_bytes = sum(len(contents[b]) for _, _, b in entries)
    if bound is not None and body_bytes > bound:
        raise TooLarge(f"the {scope}'s {len(entries)} file(s) that may leave hold {body_bytes} bytes, more than the "
                       f'{bound} the runner is declared to read')
    if count is not None and len(entries) > count:
        raise TooLarge(f"the {scope} has {len(entries)} file(s) that may leave, more than the {count} the runner is "
                       'declared to read')
    attached_extra, _ = _attach_extra_files(extra_files, entries, contents, extra_blobs, bound, count)
    diff_files, actual_bytes = _attach_diff_patches([part['diff_ctx']], entries, contents, extra_blobs, left_out,
                                                    bound, count)
    archive = None
    if form == 'archive':
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode='wb', mtime=0, compresslevel=6) as zipped:
            with tarfile.open(fileobj=zipped, mode='w', format=tarfile.PAX_FORMAT) as tar:
                for path, mode, blob in sorted(entries):
                    info = tarfile.TarInfo(path)
                    info.size, info.mode, info.mtime = len(contents[blob]), 0o755 if mode == '100755' else 0o644, 0
                    tar.addfile(info, io.BytesIO(contents[blob]))
        archive = buffer.getvalue()
    return {'entries': entries, 'tree': tree_id(entries), 'files': len(entries),
            'bytes': actual_bytes, 'archive': archive, 'left_out': left_out,
            'objects': part['objects'], 'extra_blobs': extra_blobs,
            **({'digests': part['digests']} if part['digests'] is not None else {}),
            **({'diff_files': diff_files} if diff_files else {}),
            **({'extra_files': attached_extra} if attached_extra else {})}


def snapshot_multi(repos, form, bound=None, count=None, working_tree=True, include_diff=True, extra_files=None):
    """Build a combined read-only snapshot of multiple Git repositories, each mounted under its own top-level
    directory `<alias>/`, enforcing combined `bound` (files_bytes) and `count` (files_count) limits. Body files for
    all repositories and any extra read-only files are reserved before remaining budget is allocated to diff patches."""
    # Pre-check combined candidate sizes before reading blobs.
    pre_files, pre_bytes = 0, 0
    for r in repos:
        wt = bool(r.get('working_tree', working_tree))
        if wt:
            src, _, _, issues = _working_tree_entries(r['workspace'], r['commit'])
            merged = {**issues, **(r.get('held_back') or {})}
        else:
            src = listing(r['workspace'], r['commit'])
            merged = r.get('held_back') or {}
        kept, _ = _candidates(src, merged, form)
        pre_files += len(kept)
        pre_bytes += sum(size or 0 for _, _, _, size in kept)
    for ef in (extra_files or ()):
        pre_files += 1
        pre_bytes += int(ef.get('bytes') or 0)
    if bound is not None and pre_bytes > bound:
        raise TooLarge(f"the combined repositories' {pre_files} file(s) that may leave hold {pre_bytes} bytes, more than "
                       f'the {bound} the runner is declared to read')
    if count is not None and pre_files > count:
        raise TooLarge(f'the combined repositories have {pre_files} file(s) that may leave, more than the {count} the '
                       'runner is declared to read')

    entries, contents, extra_blobs, left_out, digests, diff_contexts, objects = [], {}, {}, {}, {}, [], []
    for r in repos:
        alias = r['alias']
        wt = bool(r.get('working_tree', working_tree))
        rem_bound = (bound - sum(len(contents[b]) for _, _, b in entries)) if bound is not None else None
        rem_count = (count - len(entries)) if count is not None else None
        part = _snapshot_single_entries(
            r['workspace'], r['commit'], r.get('held_back') or {}, form,
            working_tree=wt, include_diff=include_diff,
            bound=rem_bound, count=rem_count, prefix=f'{alias}/',
            base_commit=r.get('base_commit'),
        )
        entries.extend(part['entries'])
        contents.update(part['contents'])
        extra_blobs.update(part['extra_blobs'])
        left_out.update(part['left_out'])
        if part['digests'] is not None:
            digests.update(part['digests'])
        if part['diff_ctx']:
            diff_contexts.append(part['diff_ctx'])
        if part['objects'] not in objects:
            objects.append(part['objects'])
    entries.sort(key=lambda item: item[0])
    body_bytes = sum(len(contents[b]) for _, _, b in entries)
    if bound is not None and body_bytes > bound:
        raise TooLarge(f"the combined repositories' {len(entries)} file(s) that may leave hold {body_bytes} bytes, "
                       f'more than the {bound} the runner is declared to read')
    if count is not None and len(entries) > count:
        raise TooLarge(f'the combined repositories have {len(entries)} file(s) that may leave, more than the {count} the '
                       'runner is declared to read')
    attached_extra, _ = _attach_extra_files(extra_files, entries, contents, extra_blobs, bound, count)
    diff_files, actual_bytes = _attach_diff_patches(diff_contexts, entries, contents, extra_blobs, left_out,
                                                    bound, count)
    archive = None
    if form == 'archive':
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode='wb', mtime=0, compresslevel=6) as zipped:
            with tarfile.open(fileobj=zipped, mode='w', format=tarfile.PAX_FORMAT) as tar:
                for path, mode, blob in entries:
                    info = tarfile.TarInfo(path)
                    info.size, info.mode, info.mtime = len(contents[blob]), 0o755 if mode == '100755' else 0o644, 0
                    tar.addfile(info, io.BytesIO(contents[blob]))
        archive = buffer.getvalue()
    return {'entries': entries, 'tree': tree_id(entries), 'files': len(entries),
            'bytes': actual_bytes, 'archive': archive, 'left_out': left_out,
            'objects': objects, 'extra_blobs': extra_blobs,
            **({'digests': digests} if working_tree else {}),
            **({'diff_files': diff_files} if diff_files else {}),
            **({'extra_files': attached_extra} if attached_extra else {})}


def parts_of(archive, part_bytes):
    """The archive as base64 text parts of whole LINE-character lines, each at most `part_bytes` bytes."""
    lines = base64.encodebytes(archive).splitlines(keepends=True)
    per = max(1, part_bytes // (LINE + 1))
    return [b''.join(lines[i:i + per]) for i in range(0, len(lines), per)] or [b'']


def blob_id(data):
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def reach(workspace, commit, held_back, run=gh_routing, extra_files=None):
    """For routing: whether the configured transfer repository can carry `commit` of `workspace`. None when none is
    configured, {'why': ...} when it cannot, else {'repo', 'files', 'bytes', 'left_out', 'workflows', 'forms'}: the
    files that may leave by name and mode and their sizes (an upper bound: a file found not to be text at the launch
    stays out too), and the others with why; 'forms' {form: {'files', 'bytes'}} the same after what each form leaves out
    by path (form_left_out), which is what a bound declared for that form is checked against. No file is read."""
    repo = configured()
    if not repo:
        return None
    refused = permit(workspace, repo, run)
    if refused:
        return {'why': refused}
    try:
        entries = listing(workspace, commit)
        kept, left = _candidates(entries, held_back)
        wt_entries, _, _, wt_disk_issues = _working_tree_entries(workspace, commit)
        wt_held = {**wt_disk_issues, **held_back}
        wt_kept, wt_left = _candidates(wt_entries, wt_held)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {'why': f'the files of commit {commit[:10]} could not be listed for the transfer repository ({exc})'}
    ex_files = len(extra_files or ())
    ex_bytes = sum(int(f.get('bytes') or 0) for f in (extra_files or ()))
    forms = {}
    for form in ('archive', *TREE_FORMS):       # what each form would push, by the same set the push leaves out
        own, _ = _candidates(entries, held_back, form)
        wt_own, _ = _candidates(wt_entries, wt_held, form)
        forms[form] = {'files': len(own) + ex_files, 'bytes': sum(size or 0 for _, _, _, size in own) + ex_bytes,
                       'working_tree': {'files': len(wt_own) + ex_files,
                                        'bytes': sum(size or 0 for _, _, _, size in wt_own) + ex_bytes}}
    return {'repo': repo, 'files': len(kept) + ex_files, 'bytes': sum(size or 0 for _, _, _, size in kept) + ex_bytes,
            'left_out': left, 'workflows': workflows(kept), 'forms': forms,
            'working_tree': {'files': len(wt_kept) + ex_files,
                             'bytes': sum(size or 0 for _, _, _, size in wt_kept) + ex_bytes,
                             'left_out': wt_left}}


def reach_multi(repos, run=gh_routing, extra_files=None):
    """For routing multiple read-only repositories together through the configured private transfer repository."""
    repo = configured()
    if not repo:
        return None
    # Verify remotes for every repository, and check visibility once.
    for r in repos:
        own = own_remote(r['workspace'], repo)
        if own is None:
            return {'why': (f"git remotes of {r['workspace']} could not be read, so it is not known that the "
                            f'configured transfer repository {repo} is not one of them; work is pushed only to a '
                            'separate private transfer repository')}
        if own:
            return {'why': (f"the configured transfer repository {repo} is a remote of {r['workspace']}; work is "
                            'pushed only to a separate private transfer repository')}
    seen = visibility(repo, run)
    if seen in ('public', 'internal'):
        return {'why': f'the configured transfer repository {repo} is {seen}, and work is pushed only to a private one'}
    if seen != 'private':
        return {'why': seen + '; work is pushed only to a repository seen to be private'}

    ex_files = len(extra_files or ())
    ex_bytes = sum(int(f.get('bytes') or 0) for f in (extra_files or ()))
    total_files = ex_files
    total_bytes = ex_bytes
    wt_total_files = ex_files
    wt_total_bytes = ex_bytes
    left_all, wt_left_all, wf_all = {}, {}, {}
    forms = {f: {'files': ex_files, 'bytes': ex_bytes, 'working_tree': {'files': ex_files, 'bytes': ex_bytes}}
             for f in ('archive', *TREE_FORMS)}
    for r in repos:
        alias = r['alias']
        ws, commit, held_back = r['workspace'], r['commit'], r.get('held_back') or {}
        try:
            entries = listing(ws, commit)
            kept, left = _candidates(entries, held_back)
            wt_entries, _, _, wt_disk_issues = _working_tree_entries(ws, commit)
            wt_held = {**wt_disk_issues, **held_back}
            wt_kept, wt_left = _candidates(wt_entries, wt_held)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            return {'why': f'the files of {ws} ({commit[:10]}) could not be listed for the transfer repository ({exc})'}
        total_files += len(kept)
        total_bytes += sum(size or 0 for _, _, _, size in kept)
        wt_total_files += len(wt_kept)
        wt_total_bytes += sum(size or 0 for _, _, _, size in wt_kept)
        left_all.update({f'{alias}/{p}': why for p, why in left.items()})
        wt_left_all.update({f'{alias}/{p}': why for p, why in wt_left.items()})
        wf_all.update({f'{alias}/{p}': why for p, why in workflows(kept).items()})
        for form in ('archive', *TREE_FORMS):
            own, _ = _candidates(entries, held_back, form)
            wt_own, _ = _candidates(wt_entries, wt_held, form)
            forms[form]['files'] += len(own)
            forms[form]['bytes'] += sum(size or 0 for _, _, _, size in own)
            forms[form]['working_tree']['files'] += len(wt_own)
            forms[form]['working_tree']['bytes'] += sum(size or 0 for _, _, _, size in wt_own)
    return {'repo': repo, 'files': total_files, 'bytes': total_bytes, 'left_out': left_all,
            'workflows': wf_all, 'forms': forms,
            'working_tree': {'files': wt_total_files, 'bytes': wt_total_bytes, 'left_out': wt_left_all}}


def returns_place(reads, job):
    """Where a runner that changes the workspace writes its change back (`returns_branch` of its declaration), for
    `job`: {'branch', 'path', 'binary', 'part_lines', 'bound'}, or None when it declares no return branch. 'bound'
    is the most it is declared to carry (files_bytes): a returned change is never expanded beyond it."""
    if not reads.get('returns_branch'):
        return None
    return {'branch': reads['returns_branch'], 'path': f'{RETURNS_PREFIX}{job}', 'binary': bool(reads['returns_binary']),
            'part_lines': reads['returns_part_lines'], 'bound': reads['files_bytes']}


def push(workspace, commit, held_back, repo, reads, job, now=None, run=gh, git=None, returns=False, working_tree=False,
         expected_digests=None, include_diff=False, ref_repos=None, alias=None, base_commit=None, extra_files=None):
    """At the launch: build what may leave of `commit` (or its tracked working tree when `working_tree` is true)
    (snapshot) in the form `reads` declares (workspace_access.transfer_repository) and push it as one parentless commit
    on the new branch agentcompass/<job> of `repo`, record it, and sweep old ones. With `returns` (work that changes the
    workspace, by a runner that declares a return branch), the place its change comes back to is recorded too, so it
    ends with the branch. Returns {'repo', 'branch', 'commit', 'tree', 'form', 'files', 'bytes', 'left_out', 'parts',
    'entries', 'returns'} ('parts' [{name, bytes, sha256, blob}] for an archive; 'entries' [[path, mode, blob]];
    'returns' returns_place or None). Raises OSError or ValueError when nothing was pushed."""
    if not re.fullmatch(r'[A-Za-z0-9_-]+', job):
        raise ValueError('job id must be letters, digits, _ -')
    if ref_repos and returns:
        raise ValueError('multi-repository transfer (--ref-workspace) is read-only and does not support return branches')
    if extra_files and returns:
        raise ValueError('extra read-only files (--file) cannot be combined with write transfers')
    form, branch = reads['form'], BRANCH_PREFIX + job
    refused = permit(workspace, repo, run)      # the routing answer may be old: asked again before anything is built
    if refused:
        raise PermissionError(refused)
    for ref in (ref_repos or ()):
        ref_refused = permit(ref['workspace'], repo, run)
        if ref_refused:
            raise PermissionError(ref_refused)
    place = returns_place(reads, job) if returns else None
    if place:
        missing = return_branch_missing(repo, place['branch'], run)
        if missing:
            raise NoReturnBranch(missing)
    if ref_repos:
        primary_alias = alias or mount_aliases([workspace, *[r['workspace'] for r in ref_repos]])[0]
        all_repos = [{'alias': primary_alias, 'workspace': workspace, 'commit': commit, 'held_back': held_back,
                      'working_tree': working_tree,
                      **({'base_commit': base_commit} if base_commit else {})}, *ref_repos]
        built = snapshot_multi(all_repos, form, reads.get('files_bytes'), reads.get('files_count'),
                               working_tree=working_tree, include_diff=include_diff, extra_files=extra_files)
    else:
        built = snapshot(workspace, commit, held_back, form, reads.get('files_bytes'), reads.get('files_count'),
                         working_tree=working_tree, include_diff=include_diff, base_commit=base_commit,
                         extra_files=extra_files)
    if expected_digests is not None and built.get('digests') != expected_digests:
        raise ValueError('workspace files changed after the transfer plan was prepared; roll again')
    parts = parts_of(built['archive'], reads['part_bytes']) if form == 'archive' else []
    listed = [{'name': f'part_{n:03d}.b64.txt', 'bytes': len(p), 'sha256': hashlib.sha256(p).hexdigest(),
               'blob': blob_id(p)} for n, p in enumerate(parts, 1)]
    # The import runner computes the tree from the files it received and reports it: nothing it is given holds it.
    what = (f'the multi-repository working-tree snapshot of {1 + len(ref_repos)} repositories' if ref_repos
            else f'the working-tree files of commit {commit}' if working_tree else f'the files of commit {commit}')
    message = (f'AgentCompass transfer {job}: {what} that may leave the machine it was made on'
               + (f' (git tree {built["tree"]})' if form != 'import' else '')
               + (f', as a gzip tar archive in {len(parts)} base64 part(s)' if form == 'archive' else '')
               + f'. Removed when the work is collected, or after {KEEP_SECONDS // 3600} h.')
    rows = ([f'100644 blob {p["blob"]}\t{p["name"]}' for p in listed] if form == 'archive'
            else [f'{mode} blob {blob}\t{path}' for path, mode, blob in built['entries']])
    push_blobs = ({p['blob']: data for p, data in zip(listed, parts)} if form == 'archive'
                  else (built.get('extra_blobs') or {}))
    stamp = time.time() if now is None else now
    # The intent is recorded before the push: a record that cannot be written stops the push, and a push that fails
    # ends its record only when the branch is seen gone; otherwise the sweep removes it by its age.
    record = _record_path(repo, branch, place and place['branch'])
    record.parent.mkdir(parents=True, exist_ok=True)
    noted = {'repo': repo, 'branch': branch, 'source_commit': commit, 'at': stamp}
    with open(record, 'x', encoding='utf-8', newline='\n') as handle:
        json.dump(noted, handle)
    try:
        pushed = (git or _git_push)(repo, branch, message, rows, push_blobs, built['objects'])
    except BaseException:
        remove(repo, branch, run=run)
        raise
    try:
        override_store.write(record, dict(noted, commit=pushed))
    except OSError:
        pass        # the intent stays recorded, which is all the removal reads
    sweep(now=stamp, run=run)
    return {'repo': repo, 'branch': branch, 'commit': pushed, 'tree': built['tree'], 'form': form,
            'files': built['files'], 'bytes': built['bytes'], 'left_out': built['left_out'], 'parts': listed,
            'entries': [list(entry) for entry in built['entries']], 'returns': place,
            **({'working_tree': True, 'digests': built['digests']} if working_tree else {}),
            **({'diff_files': built['diff_files']} if built.get('diff_files') else {}),
            **({'extra_files': built['extra_files']} if built.get('extra_files') else {}),
            **({'extra_blobs': built['extra_blobs']} if working_tree and built.get('extra_blobs') else {})}


def _git_push(repo, branch, message, rows, blobs, objects):
    """Build the commit in a temporary bare repository and push it to the new branch, without force, with the user's
    gh login as git's credential. `rows` are index entries (`<mode> blob <id>\t<path>`); `blobs` the contents written
    here, and any other blob is read from the workspace's `objects` (git alternates: read only, nothing of the
    workspace's repository is written, and none of its hooks runs)."""
    with tempfile.TemporaryDirectory(prefix='agentcompass-transfer-') as scratch:
        index = str(Path(scratch) / 'transfer-index')

        # No GIT_* variable of the caller's environment reaches these calls: an author, committer, directory or
        # object store set there would change what is pushed.
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}

        def git(*args, data=None):
            proc = subprocess.run(['git', '--git-dir', scratch, *IDENTITY, *args], input=data, capture_output=True,
                                  timeout=PUSH_SECONDS, env={**env, 'GIT_INDEX_FILE': index}, **NO_WINDOW)
            if proc.returncode != 0:
                raise OSError(f'git {args[0]} failed: ' + proc.stderr.decode('utf-8', 'replace').strip()[:300])
            return proc.stdout.decode('utf-8', 'replace').strip()

        subprocess.run(['git', 'init', '-q', '--bare', scratch], check=True, capture_output=True, timeout=60, env=env, **NO_WINDOW)
        obj_dirs = list(dict.fromkeys([objects] if isinstance(objects, str) else list(objects)))
        (Path(scratch) / 'objects' / 'info' / 'alternates').write_text('\n'.join(obj_dirs) + '\n', encoding='utf-8', newline='\n')
        for data in blobs.values():
            git('hash-object', '-w', '--no-filters', '--stdin', data=data)
        if rows:
            git('update-index', '--index-info', data=('\n'.join(rows) + '\n').encode())
        commit = git('commit-tree', git('write-tree'), '-m', message)
        git('-c', 'credential.helper=', '-c', 'credential.helper=!gh auth git-credential', 'push', '--no-verify',
            remote_url(repo), f'{commit}:refs/heads/{branch}')
        return commit


GONE = ('HTTP 404', 'Not Found', 'Reference does not exist')
# Where a runner writes back a change (returns_place): a directory of this name per job on the branch its declaration
# names; the branch name is a plain git name.
RETURNS_PREFIX = 'returns/'
RETURN_BRANCH = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')


def _gone(code, out, err):
    return code == 0 or any(said in out + err for said in GONE)


class NoReturnBranch(ValueError):
    """The runner's return branch does not exist in the transfer repository, so it could not write its change back."""


def return_branch_missing(repo, branch, run=gh):
    """Before a push for work that comes back on the return branch: why the runner could not write there (the branch
    does not exist in `repo`, and what the user does), or None. The branch is the user's to create: never made here."""
    code, out, err = run('api', f'repos/{repo}/branches/{quote(branch, safe="")}')
    if code == 0 or not any(said in out + err for said in GONE):
        return None     # there, or not answered as missing: the push itself says what else is wrong
    return (f'the runner writes its change back to the branch `{branch}` of the transfer repository {repo}, and that '
            f'branch does not exist. Create it once (on GitHub: the branch menu of {repo}, or `gh api repos/{repo}/git/'
            f'refs -f ref=refs/heads/{branch} -f sha=<the commit of its default branch>`), then roll again')


def remove_returns(repo, returns, run=gh):
    """Delete what the runner wrote for one job on the return branch: every file under `returns['path']`
    (returns/<job>, a name this module gave), one contents DELETE each, never forced and nothing else of that branch.
    True when nothing is left there. A place this module could not have given (the branch `main` or `master`, or
    not a returns/<job> path) holds nothing of its own to remove: no request, True."""
    branch, path = returns.get('branch'), returns.get('path')
    if not (isinstance(branch, str) and RETURN_BRANCH.fullmatch(branch) and branch not in ('main', 'master')
            and isinstance(path, str) and re.fullmatch(re.escape(RETURNS_PREFIX) + r'[A-Za-z0-9_-]+', path)):
        return True
    return _remove_under(repo, branch, path, path, run)


def _remove_under(repo, branch, path, top, run):
    # Names under the job's path are the runner's: any character, so each is encoded in the request.
    code, out, err = run('api', f'repos/{repo}/contents/{quote(path)}?ref={quote(branch, safe="")}')
    if code != 0:
        return any(said in out + err for said in GONE)
    try:
        listed = json.loads(out)
    except ValueError:
        return False
    done = True
    for item in listed if isinstance(listed, list) else [listed]:
        name = str(item.get('path', ''))
        if not name.startswith(top + '/'):
            continue        # not under the job's path: never this module's to remove
        if item.get('type') == 'dir':
            done = _remove_under(repo, branch, name, top, run) and done
            continue
        code, out, err = run('api', '-X', 'DELETE', f'repos/{repo}/contents/{quote(name)}', '-f',
                             f'message=AgentCompass: remove {top} (the returned change was collected or is too old)',
                             '-f', f'sha={item.get("sha")}', '-f', f'branch={branch}')
        done = _gone(code, out, err) and done
    return done


def remove(repo, branch, run=gh, keep_returns=False):
    """Delete a branch this module recorded, and what the runner wrote back for it on the return branch when the record
    names that place (unless `keep_returns`: a returned change not yet read). The record ends once both are gone
    (deleted now, or answered as not found: gone is gone). Anything not recorded here is left alone. True when the
    branch is gone."""
    if not isinstance(repo, str) or not REPO.fullmatch(repo) or not str(branch).startswith(BRANCH_PREFIX):
        return False
    record = _record_path(repo, branch)
    if not record.exists():
        return False
    returns = _returns_of(record)     # by the file's name: a damaged record still says it
    gone = _gone(*run('api', '-X', 'DELETE', f'repos/{repo}/git/refs/heads/{branch}'))
    ended = gone and (not returns or (not keep_returns and remove_returns(repo, returns, run)))
    if ended:
        record.unlink(missing_ok=True)
    return gone


def sweep(now=None, run=gh):
    """Remove every recorded branch pushed more than KEEP_SECONDS ago. Returns the branches removed."""
    stamp = time.time() if now is None else now
    return [branch for _, repo, branch, at in _records() if stamp - at > KEEP_SECONDS and remove(repo, branch, run=run)]


def collected(manifest, run=gh, keep_returns=False):
    """The task a transfer manifest belongs to was collected or seen failed: remove the branch it names and what was
    written back for it (unless `keep_returns`: the returned change could not be read yet, so the next collection reads
    it, or the sweep removes it), and sweep."""
    pushed = (manifest or {}).get('transfer') or {}
    if pushed.get('repo') and pushed.get('branch'):
        remove(pushed['repo'], pushed['branch'], run=run, keep_returns=keep_returns)
    sweep(run=run)


# ---- an account seen unable to read the transfer repository -------------------------------------------------------
# A runner whose app reads the transfer repository through the user's own link to GitHub (the `import` form) reads it
# only when that link exists on the account that runs it and reaches the repository; that is a local fact of the
# account and that repository, found by trying. An account seen unable to read a repository is out of transfer work
# through that repository until UNREADABLE_SECONDS pass (a failed import costs seconds and no task, so trying again
# after that is cheap) or a run of that account is seen reading it after the mark. It is an aged observation, not a
# fact of now: a route the user names passes it (candidate_eval) and the run finds out.
UNREADABLE_FILE = 'transfer-unreadable.json'
UNREADABLE_SECONDS = 6 * 3600


def _unreadable_path():
    return state_dir() / UNREADABLE_FILE


def _unreadable_doc():
    try:
        doc = json.loads(_unreadable_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _unreadable_key(account, repo):
    return f'{repo} {account}'         # a space is in neither an owner/name nor an account id


def unreadable(account, repo, now=None):
    """Why `account` is out of work through the transfer repository `repo` ({'why', 'at', 'until'}), or None: seen
    unable to read it less than UNREADABLE_SECONDS ago and not seen reading it since. No repository, no mark."""
    if not repo:
        return None
    seen = _unreadable_doc().get(_unreadable_key(account, repo))
    stamp = time.time() if now is None else now
    if not isinstance(seen, dict) or not isinstance(seen.get('at'), (int, float)) or stamp - seen['at'] >= UNREADABLE_SECONDS:
        return None
    return {'why': str(seen.get('why') or 'its read of the transfer repository failed'), 'at': seen['at'],
            'until': seen['at'] + UNREADABLE_SECONDS}


def _change_unreadable(change):
    path = _unreadable_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with override_store.locked(path):
        doc = _unreadable_doc()
        change(doc)
        override_store.write(path, doc)


def mark_unreadable(account, repo, why, now=None):
    """`account` was seen unable to read the transfer repository `repo` (`why`, in the words of what failed)."""
    stamp = time.time() if now is None else now
    _change_unreadable(lambda doc: doc.__setitem__(_unreadable_key(account, repo), {'why': str(why)[:600], 'at': stamp}))


def readable(account, repo, seen_at):
    """A run of `account` that started at `seen_at` (epoch seconds) was seen reading `repo`: a mark older than that
    reading ends; a newer one stays (re-reading an old success clears no newer failure)."""
    key = _unreadable_key(account, repo)

    def clear(doc):
        if isinstance(doc.get(key), dict) and isinstance(doc[key].get('at'), (int, float)) and doc[key]['at'] < seen_at:
            doc.pop(key)
    if key in _unreadable_doc():
        _change_unreadable(clear)
