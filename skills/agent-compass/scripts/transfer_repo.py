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


def write_plan(path, workspace, commit, held_back, repo, reads, job, working_tree=False, expected_digests=None):
    """What a launcher that runs later (a consultation's own command) pushes, written now: the push itself happens in
    that command, right before it sends (push_planned), so nothing is pushed for a launch that never runs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {'workspace': workspace, 'commit': commit, 'held_back': held_back, 'repo': repo, 'reads': reads, 'job': job}
    if working_tree:
        doc['working_tree'] = True
    if expected_digests is not None:
        doc['expected_digests'] = expected_digests
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')
    return path


def push_planned(path, run=gh):
    """Push what `write_plan` wrote (push): the permission is asked again and the files are read now."""
    plan = json.loads(Path(path).read_text(encoding='utf-8'))
    return push(plan['workspace'], plan['commit'], plan['held_back'], plan['repo'], plan['reads'], plan['job'],
                run=run, working_tree=bool(plan.get('working_tree')), expected_digests=plan.get('expected_digests'))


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


def snapshot(workspace, commit, held_back, form, bound=None, count=None, working_tree=False):
    """What a launch pushes for `commit` (or its tracked working tree when `working_tree` is true) in `form`
    ('archive', 'branch' or 'import'). `held_back` ({name: why}, the working tree's reading) is added to what each
    entry says (workspace_transfer.entry_held_back), and the files' bytes and number are checked against `bound` and
    `count` before any is read and again on the actual snapshot bytes (TooLarge). {'entries': [(path, mode, blob id)],
    'tree', 'files', 'bytes', 'archive' (gzip tar bytes, for an archive), 'left_out': {path: why}, 'objects': the
    object directory, 'extra_blobs': {blob id: bytes}}."""
    if working_tree:
        source_entries, head_map, dirty, disk_issues = _working_tree_entries(workspace, commit)
        merged_held = {**disk_issues, **held_back}
    else:
        source_entries = listing(workspace, commit)
        head_map, dirty, merged_held = {}, set(), held_back
    kept, left = _candidates(source_entries, merged_held, form)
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
    actual_bytes = sum(len(contents[b]) for _, _, b in entries)
    if bound is not None and actual_bytes > bound:
        raise TooLarge(f"the {scope}'s {len(entries)} file(s) that may leave hold {actual_bytes} bytes, more than the "
                       f'{bound} the runner is declared to read')
    if count is not None and len(entries) > count:
        raise TooLarge(f"the {scope} has {len(entries)} file(s) that may leave, more than the {count} the runner is "
                       'declared to read')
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
    common = subprocess.run(['git', '-C', workspace, 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                            capture_output=True, timeout=30, **NO_WINDOW).stdout.decode('utf-8', 'replace').strip()
    digests = ({path: workspace_transfer.digest(contents[blob]) for path, _, blob in entries} if working_tree else None)
    return {'entries': entries, 'tree': tree_id(entries), 'files': len(entries),
            'bytes': actual_bytes, 'archive': archive, 'left_out': left,
            'objects': str(Path(common) / 'objects'), 'extra_blobs': extra_blobs,
            **({'digests': digests} if digests is not None else {})}


def parts_of(archive, part_bytes):
    """The archive as base64 text parts of whole LINE-character lines, each at most `part_bytes` bytes."""
    lines = base64.encodebytes(archive).splitlines(keepends=True)
    per = max(1, part_bytes // (LINE + 1))
    return [b''.join(lines[i:i + per]) for i in range(0, len(lines), per)] or [b'']


def blob_id(data):
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def reach(workspace, commit, held_back, run=gh_routing):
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
    forms = {}
    for form in ('archive', *TREE_FORMS):       # what each form would push, by the same set the push leaves out
        own, _ = _candidates(entries, held_back, form)
        wt_own, _ = _candidates(wt_entries, wt_held, form)
        forms[form] = {'files': len(own), 'bytes': sum(size or 0 for _, _, _, size in own),
                       'working_tree': {'files': len(wt_own), 'bytes': sum(size or 0 for _, _, _, size in wt_own)}}
    return {'repo': repo, 'files': len(kept), 'bytes': sum(size or 0 for _, _, _, size in kept), 'left_out': left,
            'workflows': workflows(kept), 'forms': forms,
            'working_tree': {'files': len(wt_kept), 'bytes': sum(size or 0 for _, _, _, size in wt_kept),
                             'left_out': wt_left}}


def returns_place(reads, job):
    """Where a runner that changes the workspace writes its change back (`returns_branch` of its declaration), for
    `job`: {'branch', 'path', 'binary', 'part_lines', 'bound'}, or None when it declares no return branch. 'bound'
    is the most it is declared to carry (files_bytes): a returned change is never expanded beyond it."""
    if not reads.get('returns_branch'):
        return None
    return {'branch': reads['returns_branch'], 'path': f'{RETURNS_PREFIX}{job}', 'binary': bool(reads['returns_binary']),
            'part_lines': reads['returns_part_lines'], 'bound': reads['files_bytes']}


def push(workspace, commit, held_back, repo, reads, job, now=None, run=gh, git=None, returns=False, working_tree=False,
         expected_digests=None):
    """At the launch: build what may leave of `commit` (or its tracked working tree when `working_tree` is true)
    (snapshot) in the form `reads` declares (workspace_access.transfer_repository) and push it as one parentless commit
    on the new branch agentcompass/<job> of `repo`, record it, and sweep old ones. With `returns` (work that changes the
    workspace, by a runner that declares a return branch), the place its change comes back to is recorded too, so it
    ends with the branch. Returns {'repo', 'branch', 'commit', 'tree', 'form', 'files', 'bytes', 'left_out', 'parts',
    'entries', 'returns'} ('parts' [{name, bytes, sha256, blob}] for an archive; 'entries' [[path, mode, blob]];
    'returns' returns_place or None). Raises OSError or ValueError when nothing was pushed."""
    if not re.fullmatch(r'[A-Za-z0-9_-]+', job):
        raise ValueError('job id must be letters, digits, _ -')
    form, branch = reads['form'], BRANCH_PREFIX + job
    refused = permit(workspace, repo, run)      # the routing answer may be old: asked again before anything is built
    if refused:
        raise PermissionError(refused)
    place = returns_place(reads, job) if returns else None
    if place:
        missing = return_branch_missing(repo, place['branch'], run)
        if missing:
            raise NoReturnBranch(missing)
    built = snapshot(workspace, commit, held_back, form, reads.get('files_bytes'), reads.get('files_count'),
                     working_tree=working_tree)
    if expected_digests is not None and built.get('digests') != expected_digests:
        raise ValueError('workspace files changed after the transfer plan was prepared; roll again')
    parts = parts_of(built['archive'], reads['part_bytes']) if form == 'archive' else []
    listed = [{'name': f'part_{n:03d}.b64.txt', 'bytes': len(p), 'sha256': hashlib.sha256(p).hexdigest(),
               'blob': blob_id(p)} for n, p in enumerate(parts, 1)]
    # The import runner computes the tree from the files it received and reports it: nothing it is given holds it.
    what = f'the working-tree files of commit {commit}' if working_tree else f'the files of commit {commit}'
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
        (Path(scratch) / 'objects' / 'info' / 'alternates').write_text(objects + '\n', encoding='utf-8', newline='\n')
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
