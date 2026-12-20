"""Work on a workspace done by a runner on a computer of its own.

`--workspace` names a directory of this machine. A runner that works elsewhere can take that work only when what it
would work on is what the workspace holds, and that is read here, from git, never assumed:

- `read` asks git what the workspace holds: its commit, whether that commit is on a remote a stranger can fetch (asked
  without any credential of this machine), which files git tracks, and which of them differ from the commit.
- `transfer` is the rule. It reads the runner's declared abilities (`workspace_access` of its row in accounts.json) and
  those facts, and answers how the work reaches the runner (`fetch`: the runner fetches the public commit itself and the
  local changes ride in the packet; `packet`: every file rides in the packet; `transfer`: the commit's files that may
  leave this machine are pushed to the user's private transfer repository, transfer_repo, and the runner reads them
  there, the local changes riding in the packet) or why it does not.
- `packet` is what leaves this machine for a chosen transfer, `manifest` what the runner was shown (the returned files
  are checked against it), `section` what the worker is told, `said` what the parent is told.

Only files git tracks are ever sent; a file git ignores never is, nor one git does not track yet (it is named to the
runner and the parent as held back: `git add` sends it), nor one named as credentials or keys (NEVER_SENT), nor a symbolic link, nor one whose real path is outside the workspace, nor one that is not text. No token
of this machine goes to a runner: the address a runner fetches from is rebuilt from the host, port and path alone, and
only an address outside this machine's own network that answers with a git advertisement is one.
"""
import fnmatch
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import zlib

import host_placement
import transfer_repo

# Names by which credentials and keys are conventionally kept. A file so named is not sent even when git tracks it: git
# tracking one is a mistake this machine should not repeat to another computer. Matched on the file's own name, lower
# case. `.env.*` also holds back a harmless `.env.example`; the answer names every file held back.
NEVER_SENT = ('.env', '.env.*', '*.pem', '*.key', '*.p12', '*.pfx', '*.jks', '*.keystore', '*.ppk', 'id_rsa*', 'id_dsa*',
              'id_ecdsa*', 'id_ed25519*', '.netrc', '_netrc', '.npmrc', '.pypirc', '.git-credentials', 'credentials',
              'credentials.*', '*credentials*.json', 'client_secret*', 'secrets.*', '*.secret', '.envrc', '*.tfvars',
              '*.tfvars.json', '*.tfstate', 'kubeconfig', '*.kubeconfig', 'service-account*.json',
              'service_account*.json', '.dockercfg', '.htpasswd')
PROBE_SECONDS = 8       # the one network request `read` makes; without an answer the commit is not known to be public
GIT_SECONDS = 30
TEXT_PROBE_BYTES = 8192     # as git decides it: a NUL in the first block is not text
TEXT_CHECK_BYTES = 1 << 20  # a file up to this size is decoded whole; a larger one fits no packet measured so far
# The two block layouts a packet takes (a consultation's, `packet_text`; Dot's, skills/dot-subagent run_dot_task): a file
# costs its text and what the larger layout writes around it, its name counted as often as it is written.
CONSULT_HEAD = '=== FILE: {name} ({size} bytes, UTF-8) ===\n'
CONSULT_TAIL = '=== END FILE: {name} ===\n'
DOT_BLOCK = '=== FILE: {name} sha256=' + '0' * 64 + ' ===\n=== END FILE ===\n'
# How long a remote writer holds the workspace from the last time its task was seen open (at the launch, and at every
# read of its status): the last resort when nobody reads it. A failed task ends the hold at once, a collected one too.
HOLD_SECONDS = 7200
# Address ranges that are a machine's own place in a network, never a place a stranger reaches: this host, loopback,
# private (RFC 1918, RFC 4193), link-local, and the shared range carrier and mesh networks use (RFC 6598).
OWN_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    '0.0.0.0/8', '10.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16', '172.16.0.0/12', '192.168.0.0/16',
    '::/127', 'fc00::/7', 'fe80::/10'))
# Last labels of host names that are never public: reserved for private or special use (RFC 6761, RFC 6762, RFC 8375,
# ICANN's .internal and its deferred .home and .corp) or not delegated at all and common inside networks.
PRIVATE_SUFFIXES = ('local', 'localhost', 'internal', 'lan', 'home', 'corp', 'intranet', 'private', 'test', 'invalid',
                    'example', 'arpa')
ADVERTISEMENT = 'application/x-git-upload-pack-advertisement'
SUBMODULE = 'a submodule: its files are another repository, neither fetched with this one nor sent'
OUTSIDE = 'its real path is outside the workspace (reached through a link)'
UNTRACKED = 'git does not track it (`git add` sends it)'


def _git(workspace, *args):
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    proc = subprocess.run(['git', '-C', workspace, '-c', 'core.quotepath=off', *args], capture_output=True,
                          timeout=GIT_SECONDS, env=env)
    if proc.returncode != 0:
        raise OSError(proc.stderr.decode('utf-8', 'replace').strip()[:200] or f'git {args[0]} failed')
    return proc.stdout.decode('utf-8', 'replace')


def own_network(address):
    """Whether an IP address is in one of OWN_NETWORKS (an IPv4 address mapped into IPv6 is read as itself)."""
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, 'ipv4_mapped', None) or ip
    return any(ip.version == net.version and ip in net for net in OWN_NETWORKS)


def public_address(url):
    """The https address of a git remote, rebuilt from its host, port and path alone: no user, password or token of the
    remote's own address survives. None when the remote is not an address a stranger could fetch from: a path of this
    machine, a host in this machine's own network (OWN_NETWORKS) or with a private name (PRIVATE_SUFFIXES, a bare
    name), or an ssh or git address with a port of its own, where the https port is not known and is not guessed."""
    url = (url or '').strip()
    found = (re.match(r'^https://(?:[^@/]*@)?(?P<host>[^/:@]+)(?::(?P<port>\d+))?/(?P<path>[^?#]+)$', url)
             or re.match(r'^(?:ssh|git)://(?:[^@/]*@)?(?P<host>[^/:@]+)/(?P<path>[^?#]+)$', url)
             or re.match(r'^(?:[^@/:]+@)?(?P<host>[^/:@]+\.[^/:@]+):(?P<path>[^/][^?#]*)$', url))
    if not found:
        return None
    host, path = found['host'].lower().rstrip('.'), found['path'].strip('/')
    if not re.fullmatch(r'[A-Za-z0-9._~/-]+', path) or not re.fullmatch(r'[a-z0-9.-]+', host):
        return None
    try:
        if own_network(host):
            return None
    except ValueError:      # a name, not an address
        if '.' not in host or host.rsplit('.', 1)[-1] in PRIVATE_SUFFIXES or host.rsplit('.', 1)[-1].isdigit():
            return None
    port = found.groupdict().get('port')
    return f"https://{host}{':' + port if port else ''}/{path}"


def is_advertisement(status, content_type, head):
    """Whether an answer is git's smart-HTTP reference advertisement, not merely a page served with status 200."""
    return (status == 200 and (content_type or '').split(';')[0].strip().lower() == ADVERTISEMENT
            and re.match(rb'[0-9a-f]{4}# service=git-upload-pack', head or b'') is not None)


def answers_a_stranger(address):
    """Whether a git remote answers a stranger: its host resolves, on this machine, to no address of this machine's own
    network (OWN_NETWORKS), and it answers the smart-HTTP reference listing with a git advertisement to a request that
    carries no credential and goes through no configured proxy (plain urllib: no git configuration, no credential
    helper). A resolver that answers every name with a placeholder of a transparent proxy cannot be read for this; the
    name rules of public_address and the advertisement still hold there."""
    parts = urllib.parse.urlsplit(address)
    try:
        resolved = {info[4][0] for info in socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)}
        if not resolved or any(own_network(a.split('%')[0]) for a in resolved):
            return False
        request = urllib.request.Request(address + '/info/refs?service=git-upload-pack',
                                         headers={'User-Agent': 'git/2.0 (AgentCompass)'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=PROBE_SECONDS) as response:
            return is_advertisement(response.status, response.headers.get('Content-Type'), response.read(64))
    except (urllib.error.URLError, OSError, ValueError):
        return False


def digest(data):
    """A file as the runner and this machine both read it: its bytes with CRLF as LF. The return check
    (dot-subagent unpack_files.apply) computes the same."""
    return hashlib.sha256(data.replace(b'\r\n', b'\n')).hexdigest()


def _held_back(path, name, root):
    """Why a file git lists is not sent, or None. `root` is the workspace's real path: a file reached through a link
    (a junction, a linked directory) whose real path is outside it is not the workspace's (as unpack_files.apply reads
    a returned file's path)."""
    if path.is_symlink():
        return 'a symbolic link'
    if not path.is_file():
        return 'not a regular file'
    try:
        if root not in path.resolve().parents:
            return OUTSIDE
    except OSError:
        return 'not readable'
    if _named_secret(name):
        return 'named as a credential or key file'
    try:
        with path.open('rb') as handle:
            head = handle.read(TEXT_PROBE_BYTES)
            return _not_text(head + (handle.read() if path.stat().st_size <= TEXT_CHECK_BYTES else b''))
    except OSError:
        return 'not readable'


def _named_secret(name):
    return any(fnmatch.fnmatchcase(name.rsplit('/', 1)[-1].lower(), pattern) for pattern in NEVER_SENT)


def _not_text(data, *, strict=False):
    """Why bytes are not what the channel carries (UTF-8 text), or None: a NUL in the first block is not text (as git
    decides it), and bytes up to TEXT_CHECK_BYTES are decoded whole; a longer file is read by its first block unless
    `strict` is true, which checks the entire payload for NUL bytes and valid UTF-8."""
    if b'\0' in (data if strict else data[:TEXT_PROBE_BYTES]):
        return 'not text'
    if strict or len(data) <= TEXT_CHECK_BYTES:
        try:
            data.decode('utf-8')
        except UnicodeDecodeError:
            return 'not UTF-8 text'
    return None


def entry_held_back(name, mode, data=None, *, strict=False):
    """Why a file of a commit never leaves this machine, or None, read from the commit's own entry: its name, its git
    mode and, when `data` (the blob's bytes) is given, its text. Whatever the working tree holds: a file deleted or
    replaced there is held back as the commit has it."""
    if mode == '120000':
        return 'a symbolic link'
    if mode == '160000':
        return SUBMODULE
    if mode not in ('100644', '100755'):
        return 'not a regular file'
    if _named_secret(name):
        return 'named as a credential or key file'
    return None if data is None else _not_text(data, strict=strict)


def _fetchable(workspace, commit, probe):
    """({'url', 'commit'}, None) when `commit` is on a remote that answers a stranger, else (None, why not)."""
    refs = [r for r in _git(workspace, 'for-each-ref', '--contains', commit, '--format=%(refname)', 'refs/remotes/').split('\n') if r]
    if not refs:
        return None, (f'commit {commit[:10]} is on no remote-tracking branch of this workspace (not pushed, as far as '
                      'this machine has seen)')
    remotes = [r for r in _git(workspace, 'remote').split('\n') if r]
    remotes.sort(key=lambda name: name != 'origin')
    why = 'none of its remotes has a network address'
    for remote in remotes:
        if not any(ref.startswith(f'refs/remotes/{remote}/') for ref in refs):
            continue
        address = public_address(_git(workspace, 'remote', 'get-url', remote).strip())
        if address is None:
            continue
        if probe(address):
            return {'url': address, 'commit': commit}, None
        why = (f'{address} does not answer a request without credentials (a private repository, or not reachable now), '
               'and no credential of this machine is given to a runner')
    return None, why


def resolve_git_toplevel(directory):
    """Resolve `directory` to `(canonical_repo_root, rel_subdir_posix_or_None)`, or `(None, None)` if not a Git repo."""
    if not directory:
        return None, None
    try:
        top = _git(directory, 'rev-parse', '--show-toplevel').strip()
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    if not top:
        return None, None
    try:
        top_resolved = Path(top).resolve()
        dir_resolved = Path(directory).resolve()
    except OSError:
        return None, None
    top_canon = os.path.normcase(os.path.normpath(str(top_resolved)))
    dir_canon = os.path.normcase(os.path.normpath(str(dir_resolved)))
    if top_canon == dir_canon:
        return top_canon, None
    try:
        rel = dir_resolved.relative_to(top_resolved).as_posix()
    except ValueError:
        return None, None
    return top_canon, rel


def _read_single_repo(workspace):
    """Read git commit, tracked files, held_back, changed, deleted for a verified repo root `workspace`."""
    listed = [n for n in _git(workspace, 'ls-files', '-z', '--cached').split('\0') if n]
    staged = [e.split('\t', 1) for e in _git(workspace, 'ls-files', '-z', '--stage').split('\0') if '\t' in e]
    status = [e for e in _git(workspace, 'status', '--porcelain=v1', '-z', '--no-renames',
                              '--untracked-files=all').split('\0') if e]
    try:
        commit = _git(workspace, 'rev-parse', '--verify', 'HEAD').strip()
    except OSError:
        commit = None       # no commit yet
    root, real_root = Path(workspace), Path(workspace).resolve()
    submodules = {name for entry, name in staged if entry.startswith('160000 ')}
    files, held_back = {}, {}
    for name in dict.fromkeys(listed):
        path = root / name
        if not path.exists() and not path.is_symlink():
            continue        # deleted here: `status` names it
        why = SUBMODULE if name in submodules else _held_back(path, name, real_root)
        if why:
            held_back[name] = why
        else:
            files[name] = path.stat().st_size
    # A file git does not track yet is the user's own until they add it: named, never sent.
    held_back.update({entry[3:]: UNTRACKED for entry in status if entry.startswith('?? ')})
    differs = [entry[3:] for entry in status]
    return {
        'commit': commit,
        'files': files,
        'held_back': held_back,
        'changed': [n for n in differs if n in files or n in held_back],
        'deleted': [n for n in differs if n not in files and n not in held_back],
    }


def read(workspace, probe=None, reach=None, *, defer=False, ref_workspaces=()):
    """What git says the canonical `workspace` holds (and optional read-only `ref_workspaces`). `{'dir', 'unreadable': why}`
    when git cannot say; else the commit, whether a runner can fetch it (`fetch`, else `no_fetch`: why not), `files`
    ({name: bytes}: what may be sent), `held_back` ({name: why}: tracked but never sent, or not tracked yet), `changed`
    (names that differ from the commit and exist), `deleted` (names of the commit that are gone) and, for a commit no
    stranger can fetch, `transfer`: whether the configured transfer repository can carry it (transfer_repo.reach /
    reach_multi; None when none is configured)."""
    probe = probe or answers_a_stranger
    state = {'dir': workspace}
    try:
        top = _git(workspace, 'rev-parse', '--show-toplevel').strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return dict(state, unreadable=f'git reads no repository there ({exc}), and which files may leave this machine '
                                      'is read from git')
    top_canon = os.path.normcase(os.path.normpath(str(Path(top).resolve())))
    ws_canon = os.path.normcase(os.path.normpath(workspace))
    focus_subdir = None
    requested_dir = None
    if top_canon != ws_canon:
        if host_placement.is_p4_directory(workspace) or host_placement.is_p4_directory(top_canon):
            return dict(state, unreadable=f'it is a directory inside the repository {top}, not the repository itself')
        try:
            focus_subdir = Path(workspace).resolve().relative_to(Path(top).resolve()).as_posix()
        except ValueError:
            return dict(state, unreadable=f'it is a directory inside the repository {top}, not the repository itself')
        requested_dir = ws_canon
        workspace = top_canon
        state['dir'] = workspace
        state['focus_subdir'] = focus_subdir
        state['requested_dir'] = requested_dir
    elif ref_workspaces and (host_placement.is_p4_directory(workspace) or host_placement.is_p4_directory(top_canon)):
        return dict(state, unreadable=f'workspace {workspace} is inside a Perforce workspace; --ref-workspace supports pure Git repositories only')
    try:
        primary_data = _read_single_repo(workspace)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return dict(state, unreadable=f'git could not read it ({exc})')
    commit = primary_data['commit']
    files = primary_data['files']
    held_back = primary_data['held_back']
    state.update(commit=commit, fetch=None, no_fetch=None, files=files, held_back=held_back, transfer=None,
                 changed=primary_data['changed'], deleted=primary_data['deleted'])

    # Normalize and read any additional read-only reference Git repositories.
    ref_list = []
    seen_roots = {workspace}
    for ref_raw in (ref_workspaces or ()):
        if host_placement.is_p4_directory(ref_raw):
            return dict(state, unreadable=f'reference workspace {ref_raw} is inside a Perforce workspace')
        ref_top, ref_sub = resolve_git_toplevel(ref_raw)
        if not ref_top or host_placement.is_p4_directory(ref_top):
            return dict(state, unreadable=f'reference workspace {ref_raw} is not a pure Git repository')
        if ref_top in seen_roots:
            if ref_top == workspace and ref_sub and not state.get('focus_subdir'):
                state['focus_subdir'] = ref_sub
            continue
        seen_roots.add(ref_top)
        try:
            rdata = _read_single_repo(ref_top)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return dict(state, unreadable=f'git could not read reference workspace {ref_top} ({exc})')
        if not rdata['commit']:
            return dict(state, unreadable=f'reference workspace {ref_top} has no commit yet')
        ref_list.append({'dir': ref_top, 'focus_subdir': ref_sub, **rdata})

    if ref_list:
        aliases = transfer_repo.mount_aliases([workspace, *[r['dir'] for r in ref_list]])
        state['alias'] = aliases[0]
        for r, alias in zip(ref_list, aliases[1:]):
            r['alias'] = alias
        state['ref_repos'] = ref_list

    def resolve():
        if ref_list:
            if not commit:
                state.update(fetch=None, no_fetch='the workspace has no commit yet', transfer=None)
                return
            all_repos = [{'alias': state['alias'], 'workspace': workspace, 'commit': commit, 'held_back': held_back},
                         *[{'alias': r['alias'], 'workspace': r['dir'], 'commit': r['commit'],
                            'held_back': r['held_back']} for r in ref_list]]
            carried = (reach or transfer_repo.reach_multi)(all_repos)
            state.update(fetch=None,
                         no_fetch='multiple repositories (--ref-workspace) are packaged together through the transfer repository',
                         transfer=carried)
            return
        try:
            fetch, no_fetch = _fetchable(workspace, commit, probe) if commit else (
                None, 'the workspace has no commit yet')
        except (OSError, subprocess.TimeoutExpired) as exc:
            state.update(unreadable=f'git could not read it ({exc})')
            return
        sent_changes = [n for n in state['changed'] if n in files]
        carried = (reach or transfer_repo.reach)(workspace, commit, held_back) if commit and (not fetch or sent_changes) else None
        state.update(fetch=fetch, no_fetch=no_fetch, transfer=carried)

    if defer:
        state['_resolve_reach'] = resolve
        ref_key = tuple(r['dir'] for r in ref_list)
        _DEFERRED[(workspace, ref_key)] = state
        if not ref_key:
            _DEFERRED[workspace] = state
        if requested_dir:
            _DEFERRED[(requested_dir, ref_key)] = state
            if not ref_key:
                _DEFERRED[requested_dir] = state
    else:
        resolve()
    return state


# Deferred readings of this process by workspace: a re-plan of a stored task (its facts carry REACH_DEFERRED) resolves
# the same reading the launch sends from (roll args._workspace_state); another process reads the workspace again.
_DEFERRED = {}
REACH_DEFERRED = 'deferred'


def deferred(found):
    """Whether `found` (facts) still lacks the answer of the git host probe: a live reading, or one stored as JSON."""
    return isinstance(found, WorkspaceFacts) or (isinstance(found, dict) and found.get('reach') == REACH_DEFERRED)


def resolved(found):
    """The facts the eager read gives of the workspace `found` describes: the probe asked once per reading."""
    if isinstance(found, WorkspaceFacts):
        found.resolve()
        return dict(found)
    ref_dirs = tuple(found.get('ref_workspace_dirs') or ())
    state = _DEFERRED.get((found['dir'], ref_dirs)) or (None if ref_dirs else _DEFERRED.get(found['dir']))
    if state is None or state.get('commit') != found.get('commit'):
        state = read(found['dir'], defer=True, ref_workspaces=ref_dirs)
    if resolve := state.pop('_resolve_reach', None):
        resolve()
    return facts(state, found.get('access'))


class WorkspaceFacts(dict):
    """Same serializable fields as eager facts; only an eligible remote candidate resolves reach."""
    def __init__(self, state, access, values):
        super().__init__(values)
        self.state, self.access = state, access

    def resolve(self):
        if resolve := self.state.pop('_resolve_reach', None):
            resolve()
        new = facts(self.state, self.access)
        if self != new:
            self.update(new)
            for key in self.keys() - new.keys():
                self.pop(key)



def _block_cost(name, size):
    """The bytes a file of `size` takes in a packet. A consultation's block is followed by one line break (a file whose
    text ends without one gets another), so each file counts two more: never less than is written."""
    consult = len(CONSULT_HEAD.format(name=name, size=size).encode()) + len(CONSULT_TAIL.format(name=name).encode()) + 2
    return size + max(consult, len(DOT_BLOCK.format(name=name).encode()))


def _packed(state, names):
    return sum(_block_cost(n, state['files'][n]) for n in names)


def facts(state, access=None):
    """The compact facts of `state` a plan reads (`needs.workspace`): counts and sizes, never file names. `access` is the
    caller's own `--access`, when given."""
    out = {'dir': state['dir'], **({'access': access} if access else {})}
    if state.get('focus_subdir'):
        out['focus_subdir'] = state['focus_subdir']
        if state.get('requested_dir'):
            out['requested_dir'] = state['requested_dir']
    if state.get('unreadable'):
        return dict(out, unreadable=state['unreadable'])
    ref_repos = state.get('ref_repos') or []
    if ref_repos:
        out['ref_workspaces'] = [r['alias'] for r in ref_repos]
        out['ref_workspace_dirs'] = [r['dir'] for r in ref_repos]
    sent_changes = [n for n in state['changed'] if n in state['files']]
    carried = state.get('transfer')
    total_files = len(state['files']) + sum(len(r['files']) for r in ref_repos)
    total_bytes = _packed(state, state['files']) + sum(_packed(r, r['files']) for r in ref_repos)
    total_changed = len(sent_changes) + sum(len([n for n in r['changed'] if n in r['files']]) for r in ref_repos)
    total_changed_bytes = _packed(state, sent_changes) + sum(
        _packed(r, [n for n in r['changed'] if n in r['files']]) for r in ref_repos)
    total_deleted = len(state['deleted']) + sum(len(r['deleted']) for r in ref_repos)
    total_held_back = len(state['held_back']) + sum(len(r['held_back']) for r in ref_repos)
    total_held_back_changed = (len([n for n in state['changed'] if n in state['held_back']])
                               + sum(len([n for n in r['changed'] if n in r['held_back']]) for r in ref_repos))
    if carried:     # what the rule reads of the transfer repository: never its archive, never its name
        forms = {}
        for form, sizes in (carried.get('forms') or {}).items():
            if ref_repos:
                forms[form] = dict(sizes, changed=total_changed, changed_bytes=total_changed_bytes)
            else:
                out_of = form_set(state, form)
                own = [n for n in sent_changes if n not in out_of]
                forms[form] = dict(sizes, changed=len(own), changed_bytes=_packed(state, own))
        out = dict(out, **({'no_transfer': carried['why']} if carried.get('why') else
                           {'transfer': {'files': carried['files'], 'bytes': carried['bytes'], 'forms': forms,
                                         **({'working_tree': {'files': carried['working_tree']['files'],
                                                              'bytes': carried['working_tree']['bytes']}}
                                            if carried.get('working_tree') else {})}}))
    value = dict(out, commit=state['commit'], fetch=state['fetch'], no_fetch=state['no_fetch'],
                files=total_files, bytes=total_bytes,
                changed=total_changed, changed_bytes=total_changed_bytes,
                deleted=total_deleted, held_back=total_held_back,
                held_back_changed=total_held_back_changed)
    if '_resolve_reach' not in state:
        return value
    return WorkspaceFacts(state, access, dict(value, reach=REACH_DEFERRED))


def writes(found, profile):
    """Whether the work changes the workspace: the caller's `--access`, else the classifier's answer, and anything else
    writes (as roll.task_access reads them)."""
    stated = found.get('access') or (profile or {}).get('access')
    return stated not in ('read-only', 'read_only')


def ref_workspace_writes(explicit_access, profile):
    """Strict read-only check for `--ref-workspace`: refuse if either the caller's `--access` or the classifier's
    `profile.access` is `write`, or if neither explicitly states `read-only`."""
    if explicit_access == 'write':
        return True
    prof_access = (profile or {}).get('access')
    if prof_access == 'write':
        return True
    if explicit_access in ('read-only', 'read_only') or prof_access in ('read-only', 'read_only'):
        return False
    return True


def transfer(abilities, found, writing):
    """The rule. How a runner with the declared `abilities` would work on the workspace `found` describes (`facts`):
    `{'mode': 'fetch', 'overlay': bool}` (it fetches the public commit itself; the local changes, when there are any,
    ride in the packet), `{'mode': 'packet'}` (every file rides in the packet), or `{'refused': why}`. A runner takes the
    work only when it would work on what the workspace holds: local changes that do not fit its packet keep the work
    here. Files that are never sent (`held_back`) are a difference the answer names, not a refusal."""
    if not isinstance(abilities, dict):
        return {'refused': 'this worker runs on a computer of its own and declares no way to receive a workspace '
                           '(workspace_access)'}
    if found.get('unreadable'):
        return {'refused': f"the work is on {found['dir']}, and {found['unreadable']}; this worker runs on a computer of "
                           'its own'}
    if writing and not abilities.get('returns_files'):
        return {'refused': 'the work changes the workspace, and this worker cannot return files'}
    if writing and found.get('ref_workspaces'):
        return {'refused': 'multi-repository transfer (--ref-workspace) is only supported for read-only tasks'}
    if writing and found.get('focus_subdir'):
        return {'refused': f"the work is on {found.get('requested_dir') or found['dir']}, which is a subdirectory "
                           f"inside the repository {found['dir']}; write transfers require the repository root"}
    if deferred(found):
        return transfer(abilities, resolved(found), writing)
    is_multi = bool(found.get('ref_workspaces'))
    limit = abilities.get('packet_bytes') if abilities.get('receives_files') else None
    fits = lambda size: limit is not None and size <= limit       # noqa: E731
    why = []
    if is_multi:
        why.append('multiple repositories (--ref-workspace) require the private transfer repository')
    else:
        if not abilities.get('fetches_public_repository'):
            why.append('this worker cannot fetch a repository by itself')
        elif not found.get('fetch'):
            why.append(found['no_fetch'])
        elif not found['changed']:
            return {'mode': 'fetch', 'overlay': False}      # deletions are told, not sent
        elif fits(found['changed_bytes']):
            return {'mode': 'fetch', 'overlay': True}
        else:
            why.append(f"the commit can be fetched, but the {found['changed']} locally changed file(s) "
                       f"({found['changed_bytes']} bytes as a packet) do not fit beside it")
        if fits(found['bytes']):
            return {'mode': 'packet'}
        why.append(f"its {found['files']} file(s) ({found['bytes']} bytes as a packet) do not fit one packet"
                   + (f' (at most {limit} bytes: {abilities.get("packet_bytes_reason") or "the declared bound of this worker"})'
                      if limit is not None else ': this worker receives no files'))
    # The user's private transfer repository (transfer_repo): used when the commit is not public, when multiple
    # read-only repositories are packaged together, or when local uncommitted changes on a public or private commit do
    # not fit beside it in one packet. The runner must declare how it reads that repository and how much.
    reads, carried = abilities.get('transfer_repository'), found.get('transfer')
    needs_transfer = is_multi or (not found.get('fetch')) or (bool(found['changed']) and not fits(found['changed_bytes']))
    if isinstance(reads, dict) and needs_transfer and not carried and not found.get('no_transfer'):
        why.append("no transfer repository is set (the tray's private transfer repository, or DOT_TRANSFER_REPO), so the "
                   f"{'repositories' if is_multi else ('working tree' if found.get('fetch') else 'commit')} cannot reach it through one")
    elif carried or found.get('no_transfer'):
        if not isinstance(reads, dict):
            why.append('this worker declares no way to read the transfer repository (transfer_repository)')
        elif not carried:
            why.append(found['no_transfer'])
        else:
            # What this form carries (form_set): the commit's files with an inline overlay when local changes fit the
            # packet, or the tracked working-tree snapshot when uncommitted changes exceed packet_bytes (or for
            # multi-repository read-only transfers).
            own = {'files': carried['files'], 'bytes': carried['bytes'], 'changed': found['changed'],
                   'changed_bytes': found['changed_bytes'], **(carried.get('forms') or {}).get(reads.get('form'), {})}
            wt_sizes = own.get('working_tree') or carried.get('working_tree')
            use_wt = (bool((found['changed'] or found['deleted']) and isinstance(wt_sizes, dict)) if is_multi
                      else bool(own['changed'] and not fits(own['changed_bytes']) and isinstance(wt_sizes, dict)))
            target = wt_sizes if use_wt else own
            scope = 'combined repositories' if is_multi else ('working tree' if use_wt else 'commit')
            if reads.get('files_bytes') and target['bytes'] > reads['files_bytes']:
                why.append(f"the {scope}'s {target['files']} file(s) that may leave hold {target['bytes']} bytes, more than "
                           f"this worker is declared to read through the transfer repository (at most "
                           f"{reads['files_bytes']}: {reads['files_bytes_reason']})")
            elif reads.get('files_count') and target['files'] > reads['files_count']:
                why.append(f"the {scope} has {target['files']} file(s) that may leave, more than this worker is declared to "
                           f"read through the transfer repository (at most {reads['files_count']}: "
                           f"{reads['files_count_reason']})")
            elif use_wt:
                return {'mode': 'transfer', 'overlay': False, 'working_tree': True, 'form': reads['form']}
            elif is_multi:
                return {'mode': 'transfer', 'overlay': False, 'working_tree': False, 'form': reads['form']}
            elif own['changed'] and not fits(own['changed_bytes']):
                why.append(f"the commit can go through the transfer repository, but the {own['changed']} locally "
                           f"changed file(s) ({own['changed_bytes']} bytes as a packet) do not fit beside it")
            else:
                return {'mode': 'transfer', 'overlay': bool(own['changed']), 'form': reads['form']}
    return {'refused': f"the work is on {found['dir']}, which cannot reach this worker's own computer: " + '; '.join(why)}


def packet(state, chosen):
    """The names sent for the `chosen` transfer, in git's order: every sendable file, or only those that differ from the
    fetched commit."""
    if chosen['mode'] == 'packet':
        return list(state['files'])
    out_of = form_set(state, chosen.get('form')) if chosen['mode'] == 'transfer' else {}
    return ([n for n in state['changed'] if n in state['files'] and n not in out_of] if chosen.get('overlay') else [])


def form_set(state, form):
    """{path: why} of the workspace's tracked paths a transfer `form` leaves out by where they are
    (transfer_repo.form_left_out): decided once here, and read by the bound (transfer_repo.reach's 'forms'), the packet
    of local changes, what the runner is told (not_seen), the manifest and its `left_out`, and so by what a reply may
    write (none of them)."""
    carried = state.get('transfer') or {}
    if state.get('ref_repos'):
        all_repos = [{'alias': state['alias'], 'files': state.get('files', {}), 'held_back': state.get('held_back', {}),
                      'deleted': state.get('deleted', [])}, *state['ref_repos']]
        out = {}
        mounted_names = []
        for r in all_repos:
            raw_names = list(dict.fromkeys([*r.get('files', {}), *r.get('held_back', {}), *r.get('deleted', [])]))
            prefix = f"{r['alias']}/"
            for p, why in transfer_repo.form_left_out(form, raw_names).items():
                out[f'{prefix}{p}'] = why
            mounted_names.extend(f'{prefix}{p}' for p in raw_names)
        mounted_names.extend([*carried.get('workflows', {}), *carried.get('left_out', {})])
        out.update(transfer_repo.form_left_out(form, list(dict.fromkeys(mounted_names))))
        return out
    names = [*state.get('files', {}), *state.get('held_back', {}), *state.get('deleted', []),
             *carried.get('workflows', {}), *carried.get('left_out', {})]
    return transfer_repo.form_left_out(form, list(dict.fromkeys(names)))


def _transfer_left_out(state, chosen):
    """{path: why} left out of the transfer itself, aligned to the actual snapshot when `working_tree` is used."""
    pushed = chosen.get('pushed')
    if pushed and isinstance(pushed.get('left_out'), dict):
        return pushed['left_out']
    carried = state.get('transfer') or {}
    if chosen.get('working_tree') and isinstance((carried.get('working_tree') or {}).get('left_out'), dict):
        return carried['working_tree']['left_out']
    return carried.get('left_out') or {}


def preview(state, chosen):
    """What a launch would carry, said by a dry run before anything is pushed or sent: the chosen way and the packet,
    and for a transfer what would be pushed, where and in which form; or why the runner does not take the work."""
    if chosen.get('refused'):
        return {'refused': chosen['refused']}
    out = {'mode': chosen['mode'], 'packet_files': len(packet(state, chosen))}
    if chosen['mode'] == 'transfer':
        carried = state['transfer']
        own = (carried.get('forms') or {}).get(chosen['form'], carried)
        sized = (own.get('working_tree') or carried.get('working_tree') or own) if chosen.get('working_tree') else own
        out.update(repo=carried['repo'], form=chosen['form'], commit=state['commit'], files=sized['files'],
                   bytes=sized['bytes'], left_out={**_transfer_left_out(state, chosen), **form_set(state, chosen['form'])},
                   **({'working_tree': True} if chosen.get('working_tree') else {}),
                   branch=f'{transfer_repo.BRANCH_PREFIX}<job>, ' + (
                       "named by the launch and pushed by its next_argv right before it sends" if chosen['form'] == 'import'
                       else 'named and pushed only by the launch'))
    return out


def inline_patch(state, chosen, abilities, writing):
    """Only a clean fetched base can be reconstructed exactly without retaining an overlay."""
    return (writing and chosen['mode'] == 'fetch' and not state['changed'] and not state['deleted']
            and not chosen.get('overlay') and (abilities.get('transfer_repository') or {}).get('form') == 'archive'
            and (abilities.get('transfer_repository') or {}).get('files_bytes')) or None


def _save_base_objects(directory, extra_blobs):
    """Write extra working-tree blobs as loose git objects in the transfer's own directory (never into the workspace's
    `.git`), so return_change can rebuild the exact base tree the runner received."""
    objects_dir = Path(directory) / 'base-objects'
    for sha, data in extra_blobs.items():
        raw = b'blob %d\0' % len(data) + data
        obj_path = objects_dir / sha[:2] / sha[2:]
        obj_path.parent.mkdir(parents=True, exist_ok=True)
        if not obj_path.exists():
            obj_path.write_bytes(zlib.compress(raw))
    return objects_dir


def manifest(state, chosen, abilities, writing, *, base_objects=None):
    """What the runner was shown, for the return: `files` holds the digest of every file it saw as the workspace holds it
    (the packet's files; with a fetch, also every file of the commit unchanged here). A returned file replaces only a
    file listed here that still has this digest, or creates one that does not exist."""
    root = Path(state['dir'])
    seen = set(packet(state, chosen))
    if chosen['mode'] in ('fetch', 'transfer'):
        # A fetch brings every file of the public commit; the transfer repository only the files that may leave, and
        # in a tree form not those it leaves out by their path (transfer_repo.form_left_out). When the transfer pushes
        # a working-tree snapshot (`working_tree`), tracked uncommitted changes are already in the pushed tree.
        differs = set(state['deleted']) if chosen.get('working_tree') else (set(state['changed']) | set(state['deleted']))
        pool = state['files'] if chosen['mode'] == 'transfer' else (*state['files'], *state['held_back'])
        if chosen['mode'] == 'transfer':
            differs |= set(form_set(state, chosen.get('form')))
            if chosen.get('working_tree'):
                differs |= set(_transfer_left_out(state, chosen))
        seen |= {n for n in pool if n not in differs and (root / n).is_file() and not (root / n).is_symlink()}
    # A transfer names what it left out of what the runner is given, and what rode the packet (record_push reads it):
    # a reply writes no left-out path (dot-subagent unpack_files.apply).
    left_out_set = ((set(_transfer_left_out(state, chosen)) | set(form_set(state, chosen.get('form'))))
                    - set(packet(state, chosen))) if chosen['mode'] == 'transfer' else None
    # The import form pushes in the launch's own command, right before it sends (record_push adds the tree then).
    pushed = chosen.get('pushed') or ({**chosen['planned'], 'tree': None} if chosen.get('planned') else {})
    pushed_digests = (chosen.get('pushed') or {}).get('digests')
    if chosen['mode'] == 'transfer' and chosen.get('working_tree') and isinstance(pushed_digests, dict):
        # Use the exact digests computed when the working-tree snapshot was pushed rather than re-reading disk, so
        # local edits made between push and manifest creation are never misrecorded as what the runner saw.
        files_digests = dict(sorted(pushed_digests.items()))
    elif chosen['mode'] == 'transfer' and state.get('ref_repos'):
        # Multi-repo transfer manifest (both working-tree and clean commit modes): compute mounted `{alias}/{path}`
        # digests across all repositories using the exact same form and transfer exclusions as `snapshot_multi`.
        files_digests = {}
        all_repos = [{'alias': state['alias'], 'dir': state['dir'], 'files': state['files'],
                      'changed': state.get('changed', []), 'deleted': state['deleted']},
                     *state['ref_repos']]
        form_excluded = set(form_set(state, chosen.get('form')))
        transfer_excluded = set(_transfer_left_out(state, chosen))
        is_wt = bool(chosen.get('working_tree'))
        for r in all_repos:
            rroot = Path(r['dir'])
            prefix = f"{r['alias']}/"
            r_differs = set(r['deleted']) if is_wt else (set(r.get('changed', [])) | set(r['deleted']))
            for n in sorted(r['files']):
                mounted = f'{prefix}{n}'
                if n in r_differs or mounted in form_excluded or mounted in transfer_excluded:
                    continue
                p = rroot / n
                if not p.is_file() or p.is_symlink():
                    continue
                data = p.read_bytes()
                if is_wt and _not_text(data, strict=True):
                    left_out_set.add(mounted)
                else:
                    files_digests[mounted] = digest(data)
    elif chosen['mode'] == 'transfer' and chosen.get('working_tree'):
        # Align deferred working-tree manifest filtering with transfer_repo.snapshot(working_tree=True, strict=True):
        # files failing full NUL/UTF-8 checks go to left_out instead of files / expected_digests.
        files_digests = {}
        for n in sorted(seen):
            data = (root / n).read_bytes()
            if _not_text(data, strict=True):
                left_out_set.add(n)
            else:
                files_digests[n] = digest(data)
    else:
        files_digests = {n: digest((root / n).read_bytes()) for n in sorted(seen)}
    left_out = sorted(left_out_set) if left_out_set is not None else None
    patch_bound = inline_patch(state, chosen, abilities, writing)
    return {**({'inline_patch': {'commit': state['commit'], 'bound': patch_bound}} if patch_bound else {}),
            'schema': 'agent-compass.workspace-transfer/1', 'root': state['dir'], 'apply': bool(writing),
            'mode': chosen['mode'], 'commit': state['commit'] if chosen['mode'] in ('fetch', 'transfer') else None,
            # The tree the runner must report (section): the return is taken only from a reply that shows it. With a
            # return branch, the files it was given (entries) are what its change is applied to before anything is
            # written (dot-subagent return_change).
            **({'transfer': {'repo': pushed['repo'], 'branch': pushed['branch'], 'tree': pushed['tree'],
                             **({'entries': pushed['entries'], 'returns': pushed['returns'],
                                 **({'base_objects': str(base_objects)} if base_objects else {})}
                                if writing and pushed.get('returns') else {})}}
               if pushed else {}),
            'runs_on': abilities.get('runs_on'),
            **({'left_out': left_out, 'sent': sorted(packet(state, chosen))} if left_out is not None else {}),
            'files': files_digests}


def _names(names, limit=8):
    names = list(names)
    return ', '.join(names[:limit]) + (f' and {len(names) - limit} more' if len(names) > limit else '')


def not_seen(state, chosen):
    """What the runner does not see of the workspace, in sentences: the difference the answer names."""
    out = ['files git ignores (never sent)']
    if state.get('ref_repos'):
        held = {f"{state['alias']}/{n}": why for n, why in state['held_back'].items()}
        for r in state['ref_repos']:
            held.update({f"{r['alias']}/{n}": why for n, why in r['held_back'].items()})
    else:
        held = state['held_back']
    if chosen['mode'] == 'transfer':     # and what the commit itself holds that never leaves, unless it rode the packet
        sent = set(packet(state, chosen))
        held = {n: why for n, why in {**held, **_transfer_left_out(state, chosen),
                                      **form_set(state, chosen['form'])}.items() if n not in sent}
    if chosen['mode'] == 'fetch':
        # The others are in the public commit; a submodule's files are not, and the fetch does not bring them.
        held = {n: why for n, why in held.items() if n in state['changed'] or why == SUBMODULE}
    if held:
        out.append(f'{len(held)} file(s) held back: ' + _names(f'{n} ({why})' for n, why in held.items()))
    return out


def section(state, chosen, abilities, writing):
    """What the worker is told beside the brief: where its copy of the workspace comes from, what it does not have, how
    its result returns and that it says where it verified."""
    lines = ['## Workspace (added by AgentCompass)', '',
             'You work on your own computer, on a copy of the workspace the brief speaks of. Build the copy in a new '
             'empty directory and work only there.', '']
    sent = packet(state, chosen)
    if chosen['mode'] == 'fetch':
        fetch = state['fetch']
        lines += [f"- Get it: `git init work && cd work && git fetch --depth=1 {fetch['url']} {fetch['commit']} && "
                  'git checkout FETCH_HEAD`. The repository is public: use no credential.']
        if sent:
            lines.append(f'- The {len(sent)} file(s) under "Input Files" below are the workspace\'s own uncommitted '
                         'versions: write each over the fetched one at its relative path before you start.')
        if state['deleted']:
            lines.append('- Deleted in the workspace, so delete them after the checkout: ' + ', '.join(state['deleted']) + '.')
    elif chosen['mode'] == 'transfer' and chosen.get('form') == 'import':
        lines += import_lines(state, chosen['planned'], abilities['transfer_repository'],
                              working_tree=bool(chosen.get('working_tree')))
        if sent:
            lines.append(f'- The {len(sent)} file(s) under "Input Files" below are the workspace\'s own uncommitted '
                         'versions: write each over the unpacked one at its relative path after you report the tree.')
        if state['deleted'] and not chosen.get('working_tree'):
            lines.append('- Deleted in the workspace, so delete them after you report the tree: '
                         + ', '.join(state['deleted']) + '.')
    elif chosen['mode'] == 'transfer':
        pushed, reads = chosen['pushed'], abilities['transfer_repository']
        what = (f"the tracked working-tree snapshot of commit {state['commit']}" if chosen.get('working_tree')
                else f"the files of commit {state['commit']}")
        lines += [f"- Get it from the user's private GitHub repository `{pushed['repo']}`, branch `{pushed['branch']}`, "
                  f"which the user connected to you on purpose. Read it only through {reads['reads_by']}; ask for no "
                  f'token or key, and write nothing to that repository. The branch holds {what} '
                  f"as one gzip tar archive in {len(pushed['parts'])} base64 text part(s):",
                  *[f"  {n}. `{p['name']}`: {p['bytes']} bytes, sha256 {p['sha256']}, blob {p['blob']}"
                    for n, p in enumerate(pushed['parts'], 1)],
                  "- Fetch each part by its blob id (the connector's `fetch_blob`; not `fetch_file`), write the text it "
                  'returns to a file with your own code (pass it to the shell in chunks of at most 48,000 characters; '
                  'never retype it) and check its size and sha256. Fetch a part that does not match once more; if it '
                  'still does not match, stop and report which.',
                  f"- Then `mkdir work && cat part_*.b64.txt | base64 -d | tar -xz -C work && cd work && git init -q && "
                  f"printf '%s\\n' '{transfer_repo.VERBATIM}' > .git/info/attributes && git add -A -f && git write-tree` "
                  f"must print `{pushed['tree']}`: exactly the files that left the user's machine. Report "
                  'that line; if it differs, stop and report.']
        if sent:
            lines.append(f'- The {len(sent)} file(s) under "Input Files" below are the workspace\'s own uncommitted '
                         'versions: write each over the unpacked one at its relative path before you start.')
        if state['deleted'] and not chosen.get('working_tree'):
            lines.append('- Deleted in the workspace, so delete them after unpacking: ' + ', '.join(state['deleted']) + '.')
    else:
        lines.append(f'- Get it: the {len(sent)} file(s) under "Input Files" below are the whole workspace as you '
                     'receive it. Write each to its relative path.')
    pushed_info = chosen.get('pushed') if isinstance(chosen.get('pushed'), dict) else None
    actual_diffs = list(pushed_info.get('diff_files') or []) if pushed_info is not None else None
    if state.get('ref_repos'):
        all_repos = [{'alias': state['alias'], 'commit': state['commit'], 'focus_subdir': state.get('focus_subdir'),
                      'changed': state.get('changed') or [], 'deleted': state.get('deleted') or [], 'role': 'primary'},
                     *[{'alias': r['alias'], 'commit': r['commit'], 'focus_subdir': r.get('focus_subdir'),
                        'changed': r.get('changed') or [], 'deleted': r.get('deleted') or [], 'role': 'reference'}
                       for r in state['ref_repos']]]
        lines.append('- Multiple Git repositories are mounted as separate top-level directories in this snapshot:')
        for r in all_repos:
            sub = f", focus subdir `{r['focus_subdir']}/`" if r.get('focus_subdir') else ''
            prefix = f"{r['alias']}/"
            if actual_diffs is not None:
                matched = [df for df in actual_diffs if df.startswith(prefix)]
                diff_hint = f', uncommitted diff in `{matched[0]}`' if matched else ''
            elif chosen.get('working_tree') and not writing and (r['changed'] or r['deleted']):
                diff_hint = (f", uncommitted diff (when within transfer limits) in `{prefix}{transfer_repo.DIFF_PATCH_NAME}` "
                             '(or `.agentcompass-diff-N.patch` if that name is occupied)')
            else:
                diff_hint = ''
            lines.append(f"  - `{r['alias']}/` ({r['role']}, commit {r['commit'][:10]}{sub}{diff_hint})")
    else:
        if state.get('focus_subdir'):
            lines.append(f"- Focus directory: the brief targets subdirectory `{state['focus_subdir']}/` inside the "
                         'repository (the full repository is provided for context).')
        if actual_diffs is not None:
            if actual_diffs:
                lines.append(f"- Uncommitted changes summary: `{actual_diffs[0]}` in the snapshot root "
                             'holds the unified diff against HEAD of the tracked text files that may leave this machine — '
                             'start there to review local uncommitted edits.')
        elif chosen.get('working_tree') and not writing and (state.get('changed') or state.get('deleted')):
            lines.append(f"- Uncommitted changes summary: when within transfer limits, `{transfer_repo.DIFF_PATCH_NAME}` "
                         '(or `.agentcompass-diff-N.patch` if that name is occupied) in the snapshot root holds the '
                         'unified diff against HEAD of the tracked text files that may leave this machine.')
    lines.append('- You do not have: ' + '; '.join(not_seen(state, chosen)) + '. Say so where the work needs one of them; '
                 'do not guess its content.')
    if writing and (chosen.get('pushed') or {}).get('returns'):
        lines += return_lines(chosen['pushed'])
    elif writing:
        lines.append('- Return every file you create or change, complete, in the File Return Format below, with its path '
                     'relative to the workspace root; return no file you did not change. Push nothing and open no pull '
                     'request.')
        if inline_patch(state, chosen, abilities, writing):
            lines += [
                '- If whole files are too large for the reply, send one patch instead (no file blocks). Stage only '
                'the intended changes. Generate the raw patch with '
                '`git diff --cached --binary --full-index --no-renames <fetched-commit>` '
                '(or use that diff between the fetched commit and your new commit).',
                '- Emit `=== PATCH: base=<fetched-commit> tree=<result-tree> gzip+base64 ===`, '
                'then base64 of the gzip-compressed raw patch, then `=== END PATCH ===` on its own line. '
                'Use the full commit hash and the full result tree hash (`git write-tree` for staged changes, '
                'or `git rev-parse HEAD^{tree}` after committing).',
            ]
    else:
        lines.append('- This work only reports: return no files.')
    lines.append('- End your reply with one line `Verified on: <OS and version>, <language runtime and version>` read from '
                 'the computer you worked on, and list above it the commands you ran with their outcome. What you did not '
                 'run, say you did not run.')
    return '\n'.join(lines) + '\n'


def import_lines(state, planned, reads, working_tree=False):
    """How a runner whose app imports the branch (the `import` form) gets its copy, and the check its reply passes: it
    unpacks the archive the import put on its computer and reports, on one `TRANSFER TREE` line, the git tree id those
    files make. Nothing it is given holds that id (not this text, not the pushed commit's message), so a reported id
    equal to the pushed tree is a hash the runner computed of the files it held, equal to what left this machine; it is
    not a proof of what the runner then ran or changed. The return is taken only from a reply with exactly one such line
    equal to the pushed tree (dot-subagent run_dot_task.apply_workspace_reply). The executable paths reach the runner's
    POSIX shell quoted one word each (shlex.quote: launch_values.shell_word also serves PowerShell and refuses a path
    holding a quote or starting with a dash, which a POSIX command after `--` carries as it is)."""
    import shlex
    run_x = planned.get('executable') or []
    chmod = f" && git update-index --chmod=+x -- {' '.join(shlex.quote(p) for p in run_x)}" if run_x else ''
    what = (f"tracked working-tree snapshot of commit {state['commit']} (including uncommitted tracked changes)"
            if working_tree else f"files of the workspace's commit {state['commit']}")
    return [f"- The user's private GitHub repository `{planned['repo']}`, branch `{planned['branch']}`, which the user "
            f"connected to you on purpose, is attached to this task through {reads['reads_by']}: an archive of that "
            'branch is on your computer among the files uploaded to you (one top-level folder inside). It holds the '
            f"{what} that may leave the user's machine. Use only that "
            'attachment: ask for no token or key, and write nothing to any repository.',
            '- Unpack it with your own code into a new empty directory and work in its top-level folder (`work` below). '
            f"Before you change anything, in `work`: `git init -q && printf '%s\\n' '{transfer_repo.VERBATIM}' > "
            f".git/info/attributes && git add -A -f{chmod} && git write-tree`, and report what it prints as one line "
            '`TRANSFER TREE <tree>`, once in your reply. It is the hash of the files you received; nothing you return '
            'is taken unless it equals the tree of what was sent. If you cannot run it, say so and why.']


def return_lines(pushed):
    """How a runner that changed its copy returns the change through the return branch of the transfer repository:
    one git patch against the tree it was given, written by its own code in parts, and two short reply lines."""
    back, tree = pushed['returns'], pushed['tree']
    where = f"`{back['path']}/` on branch `{back['branch']}` of `{pushed['repo']}`"
    return ['- Return your change through the transfer repository, not in your reply. When the work is done, in `work` '
            '(delete first any file you made only to run something, such as caches or build output): '
            f"`git add -A -f && git diff --cached --binary --full-index --no-renames {tree} > ../change.patch && git "
            'write-tree`, and report the tree it prints as one line `RESULT TREE <tree>`. If you changed nothing, '
            f'report `RESULT TREE {tree}` and write nothing.',
            '- Then, from your own code (never typed or pasted by you): `cd .. && gzip -9 -n -c change.patch | base64 -w '
            f"76 | split -l {back['part_lines']} -d -a 3 --numeric-suffixes=1 --additional-suffix=.b64.txt - "
            'change.patch.part`, and write each part, in order and one after the other, with your GitHub connector to '
            f"{where} under the same name (change.patch.part001.b64.txt, ...). Write to no other path or branch: never "
            f"`main`, never `{pushed['branch']}`. If one write has not returned after 60 seconds, stop and report which "
            'parts were written.',
            '- Report one line `FILE change.patch <bytes of change.patch> <sha256 of change.patch> parts=<number of '
            'parts> gzip=yes`. Return no file blocks and do not type the change into your reply. Push nothing and open '
            'no pull request.']


def said(state, chosen, abilities, writing, label):
    """What the parent is told: what the remote worker sees and does not see, how its result arrives, and where the work
    is verified."""
    sent = packet(state, chosen)
    size = _packed(state, sent)
    if chosen['mode'] == 'fetch':
        fetch = state['fetch']
        sees = (f"commit {fetch['commit'][:10]} of {fetch['url']}, which it fetches itself"
                + (f', and the {len(sent)} file(s) changed here since that commit, sent in the packet ({size} bytes)' if sent else '')
                + (f"; it is told to delete the {len(state['deleted'])} file(s) deleted here" if state['deleted'] else ''))
    elif chosen['mode'] == 'transfer' and chosen.get('form') == 'import':
        planned = chosen['planned']
        wt_count = (state['transfer'].get('working_tree') or {}).get('files', state['transfer']['files'])
        what = (f"the {wt_count} file(s) of the tracked working-tree snapshot of commit {state['commit'][:10]}"
                if chosen.get('working_tree')
                else f"the {state['transfer']['files']} file(s) of commit {state['commit'][:10]}")
        sees = (f"{what} that may leave this machine "
                '(less any found not to be UTF-8 text when they are read, and the paths the import form leaves out), '
                f"which next_argv pushes right before it sends, to branch {planned['branch']} of the private transfer "
                f"repository {planned['repo']} (one commit with no parent: nothing else of the repository), and which "
                f"reach the runner's computer through {abilities['transfer_repository']['reads_by']}; it rebuilds their "
                'git tree there and reports it, and is not told it'
                + (f', and the {len(sent)} file(s) changed here since that commit, sent in the packet ({size} bytes)' if sent else '')
                + (f"; it is told to delete the {len(state['deleted'])} file(s) deleted here"
                   if state['deleted'] and not chosen.get('working_tree') else '')
                + '. next_argv takes the result only from a reply that reports the tree of what it pushed. The branch is '
                'removed when next_argv collects the result, sees the task failed or sends nothing, else after '
                f"{transfer_repo.KEEP_SECONDS // 3600} h")
    elif chosen['mode'] == 'transfer':
        pushed = chosen['pushed']
        what = (f"the {pushed['files']} file(s) of the tracked working-tree snapshot of commit {state['commit'][:10]}"
                if chosen.get('working_tree')
                else f"the {pushed['files']} file(s) of commit {state['commit'][:10]}")
        sees = (f"{what} that may leave this machine "
                f"({pushed['bytes']} bytes), which roll pushed as a gzip tar archive in {len(pushed['parts'])} part(s) "
                f"to branch {pushed['branch']} of the private transfer repository {pushed['repo']} (commit "
                f"{pushed['commit'][:10]}, no parent: nothing else of the repository), and which it reads through "
                f"{abilities['transfer_repository']['reads_by']} and checks against git tree {pushed['tree'][:10]}"
                + (f', and the {len(sent)} file(s) changed here since that commit, sent in the packet ({size} bytes)' if sent else '')
                + (f"; it is told to delete the {len(state['deleted'])} file(s) deleted here"
                   if state['deleted'] and not chosen.get('working_tree') else '')
                + f". next_argv takes the result only from a reply that reports that tree. The branch is removed when "
                f"next_argv collects the result or sees the task failed, else after "
                f"{transfer_repo.KEEP_SECONDS // 3600} h")
    else:
        sees = f'the {len(sent)} file(s) git tracks here, sent in the packet ({size} bytes)'
    back = (chosen.get('pushed') or {}).get('returns') if writing else None
    arrives = (f"its change comes back as one git patch on branch {back['branch']} of the private transfer repository "
               f"({back['path']}/), and its reply only names it; next_argv fetches it, checks its size and sha256, applies "
               f"it to the files it was given and checks that this gives the tree the runner reported, and only then "
               f"writes each changed, added or removed file into {state['dir']} where the file is still as it was sent "
               '(a file changed here meanwhile is kept and named; a new file on a path git ignores, under a name that '
               'starts with a dot, or a link is not written' + ('' if back['binary'] else ', nor a file that is not text')
               + '), and commits nothing; a return that does not check out writes nothing and says why. What it wrote '
               f"there is removed when next_argv has read it or sees the task failed, else after "
               f"{transfer_repo.KEEP_SECONDS // 3600} h. Until its result is collected the workspace counts as having a "
               'writer: every read of next_argv that finds the task open keeps that, a failed task ends it, and with no '
               f'read it ends by itself after {HOLD_SECONDS // 3600} h; a result that arrives after that is written '
               'only if no other writer has the workspace then' if back else
               'the files it changes come back whole in its reply; next_argv checks each sha256 and writes it into '
               f"{state['dir']} only where the file is still as it was sent (a file changed here meanwhile is kept and "
               'named; a new file on a path git ignores, or under a name that starts with a dot, is not written), and '
               'commits nothing. Until its result is collected the workspace counts as having a writer: every read of '
               'next_argv that finds the task open keeps that, a failed task ends it, and with no read it ends by itself '
               f'after {HOLD_SECONDS // 3600} h; a result that arrives after that is written only if no other writer has '
               'the workspace then' if writing else 'a report only: no file is written here')
    return [f"Remote work on workspace {state['dir']}: {label} works on a computer of its own "
            f"({abilities.get('runs_on') or 'environment not declared'}), not in this directory. It sees: {sees}. "
            f"It does not see: {'; '.join(not_seen(state, chosen))}.",
            f'Its result: {arrives}. Nothing is verified on this machine: the reply says where it was verified '
            '(`Verified on:`).']


RAN_NOTHING = ('Advice from a reader that ran nothing: no test was run, no command was run on any computer, and '
               'nothing was verified on any machine. What it says it read, it read through the access it names.')


def packet_text(state, chosen):
    """The files of the `chosen` transfer as text a prompt carries (a consultation has no file channel): each file whole
    between two lines that name it, in the order of `packet`."""
    root = Path(state['dir'])
    blocks = []
    for name in packet(state, chosen):
        data = (root / name).read_bytes().replace(b'\r\n', b'\n')
        blocks.append(CONSULT_HEAD.format(name=name, size=len(data)) + data.decode('utf-8')
                      + ('' if data.endswith(b'\n') else '\n') + CONSULT_TAIL.format(name=name))
    return '\n'.join(blocks)


def consult_section(state, chosen, abilities):
    """What a consultation (a runner that only reads and answers) is told beside the brief: which commit of which
    repository to read and how, which files ride in the prompt, what it cannot see, that it runs nothing, and to say which
    access each fact came from and what it could not read. The files themselves follow as `packet_text`."""
    sent = packet(state, chosen)
    by = abilities.get('reads_repository_by') or 'a way of your own to read a public repository'
    lines = ['## Workspace (added by AgentCompass)', '',
             'You are a reader of code, not a runner: you run nothing and change nothing, and no test was or will be run '
             'for you. The brief speaks of a workspace; this is what of it you have.', '']
    if chosen['mode'] == 'fetch':
        fetch = state['fetch']
        lines += [f"- Repository: {fetch['url']}", f"- Commit: {fetch['commit']}",
                  f'- Read it through {by}, at exactly that commit (not the default branch, not another commit). A file '
                  'you cannot read there is "not read": say so.']
        if sent:
            lines.append(f'- The {len(sent)} file(s) under "Files" below are the workspace\'s own versions, changed since '
                         'that commit and not pushed: they replace the commit\'s file at the same path.')
        else:
            lines.append('- The workspace holds no change since that commit.')
        if state['deleted']:
            lines.append('- Deleted in the workspace since that commit (treat them as absent): ' + ', '.join(state['deleted']) + '.')
    elif chosen['mode'] == 'transfer':
        planned = chosen['planned']
        what = (f"the tracked working-tree snapshot of commit {state['commit']}" if chosen.get('working_tree')
                else f"the files of the workspace's commit {state['commit']}")
        lines += [f"- Repository: {planned['repo']}, the user's private transfer repository, which the user connected to "
                  'you on purpose.', f"- Branch: {planned['branch']}",
                  f"- Read it through {abilities['transfer_repository']['reads_by']}, at exactly that branch (not the "
                  f"default branch, not another one). It holds {what} that may leave the user's machine. A file you "
                  'cannot read there is "not read": say so. Change nothing in that repository.']
        if chosen.get('working_tree'):
            lines.append('- Tracked uncommitted changes and deletions in the workspace are already applied in that branch.')
        else:
            lines.append(f'- The {len(sent)} file(s) under "Files" below are the workspace\'s own versions, changed since '
                         'that commit and not pushed: they replace the file at the same path.' if sent
                         else '- The workspace holds no change since that commit.')
            if state['deleted']:
                lines.append('- Deleted in the workspace since that commit (treat them as absent): ' + ', '.join(state['deleted']) + '.')
    else:
        lines.append(f'- The {len(sent)} file(s) under "Files" below are the whole workspace as git tracks '
                     'it. Nothing else of it reaches you: do not read a repository, a web page or your memory in its place.')
    pushed_info = chosen.get('pushed') if isinstance(chosen.get('pushed'), dict) else None
    actual_diffs = list(pushed_info.get('diff_files') or []) if pushed_info is not None else None
    if state.get('ref_repos'):
        all_repos = [{'alias': state['alias'], 'commit': state['commit'], 'focus_subdir': state.get('focus_subdir'),
                      'changed': state.get('changed') or [], 'deleted': state.get('deleted') or [], 'role': 'primary'},
                     *[{'alias': r['alias'], 'commit': r['commit'], 'focus_subdir': r.get('focus_subdir'),
                        'changed': r.get('changed') or [], 'deleted': r.get('deleted') or [], 'role': 'reference'}
                       for r in state['ref_repos']]]
        lines.append('- Multiple Git repositories are mounted as separate top-level directories in this branch:')
        for r in all_repos:
            sub = f", focus subdir `{r['focus_subdir']}/`" if r.get('focus_subdir') else ''
            prefix = f"{r['alias']}/"
            if actual_diffs is not None:
                matched = [df for df in actual_diffs if df.startswith(prefix)]
                diff_hint = f', uncommitted diff in `{matched[0]}`' if matched else ''
            elif chosen.get('working_tree') and (r['changed'] or r['deleted']):
                diff_hint = (f", uncommitted diff (when within transfer limits) in `{prefix}{transfer_repo.DIFF_PATCH_NAME}` "
                             '(or `.agentcompass-diff-N.patch` if that name is occupied)')
            else:
                diff_hint = ''
            lines.append(f"  - `{r['alias']}/` ({r['role']}, commit {r['commit'][:10]}{sub}{diff_hint})")
    else:
        if state.get('focus_subdir'):
            lines.append(f"- Focus directory: the brief targets subdirectory `{state['focus_subdir']}/` inside the "
                         'repository (the full repository is provided for context).')
        if actual_diffs is not None:
            if actual_diffs:
                lines.append(f"- Uncommitted changes summary: `{actual_diffs[0]}` in the branch root holds "
                             'the unified diff against HEAD of the tracked text files that may leave this machine — start '
                             'there to review local uncommitted edits.')
        elif chosen.get('working_tree') and (state.get('changed') or state.get('deleted')):
            lines.append(f"- Uncommitted changes summary: when within transfer limits, `{transfer_repo.DIFF_PATCH_NAME}` "
                         '(or `.agentcompass-diff-N.patch` if that name is occupied) in the branch root holds the '
                         'unified diff against HEAD of the tracked text files that may leave this machine.')
    lines += ['- You cannot see: ' + '; '.join(not_seen(state, chosen)) + '. Say so where the review needs one of them; '
              'do not guess its content.',
              '- For each finding or statement about the code say which access you used: the commit read through your '
              'connector, the text in this prompt, or none (then mark it "not read" and do not answer from memory). End '
              'with a list of everything you could not read.',
              '- Report only: no file is returned or written, and nothing you say was run. Do not claim a test passes or '
              'fails; say what you would run and why.']
    return '\n'.join(lines) + '\n' + (f'\n## Files\n\n{packet_text(state, chosen)}' if sent else '')


def consult_said(state, chosen, abilities, label):
    """What the parent is told of a consultation on a workspace: what the consultant reads and how, what it does not
    see, and that its answer is advice from a reader that ran nothing."""
    sent = packet(state, chosen)
    size = _packed(state, sent)
    if chosen['mode'] == 'fetch':
        fetch = state['fetch']
        sees = (f"commit {fetch['commit'][:10]} of {fetch['url']}, which it reads through "
                f"{abilities.get('reads_repository_by') or 'its own access'}"
                + (f', and the {len(sent)} file(s) changed here since that commit, sent in the prompt ({size} bytes)' if sent else '')
                + (f"; it is told the {len(state['deleted'])} file(s) deleted here are absent" if state['deleted'] else ''))
    elif chosen['mode'] == 'transfer':
        planned = chosen['planned']
        wt_count = (state['transfer'].get('working_tree') or {}).get('files', state['transfer']['files'])
        what = (f"the {wt_count} file(s) of the tracked working-tree snapshot of commit {state['commit'][:10]}"
                if chosen.get('working_tree')
                else f"the {state['transfer']['files']} file(s) of commit {state['commit'][:10]}")
        sees = (f"{what} that may leave this machine "
                '(any found not to be UTF-8 text when they are read stays out too), which next_argv pushes right before '
                f"it sends, to branch {planned['branch']} of the private transfer repository {planned['repo']} (one "
                'commit with no parent: nothing else of the repository), and which it reads through '
                f"{abilities['transfer_repository']['reads_by']}"
                + (f', and the {len(sent)} file(s) changed here since that commit, sent in the prompt ({size} bytes)' if sent else '')
                + (f"; it is told the {len(state['deleted'])} file(s) deleted here are absent"
                   if state['deleted'] and not chosen.get('working_tree') else '')
                + '. The command removes the branch when the answer is complete or nothing was sent, and otherwise it '
                f'goes {transfer_repo.KEEP_SECONDS // 3600} h after the push')
    else:
        sees = f'the {len(sent)} file(s) git tracks here, sent in the prompt ({size} bytes)'
    return [f"Read-only consultation on workspace {state['dir']}: {label} is a consultation, not a worker on a computer of "
            f"its own. It sees: {sees}. It does not see: {'; '.join(not_seen(state, chosen))}.",
            f'Its answer: {RAN_NOTHING} It writes nothing into the workspace.']


REVIEW_COMMITS = 60     # commits between the base and the reviewed commit a prompt names, newest first
REVIEW_FILES = 150      # files that differ between them a prompt names with their counts


def _public_ancestor(workspace, commit, probe):
    """({'url', 'commit'}, None): the newest commit of `commit`'s history that a remote answering a stranger holds (the
    nearest merge base with its remote-tracking branches), else (None, why not)."""
    remotes = sorted((r for r in _git(workspace, 'remote').split('\n') if r), key=lambda name: name != 'origin')
    why = 'no remote of this workspace holds a commit of its history'
    for remote in remotes:
        address = public_address(_git(workspace, 'remote', 'get-url', remote).strip())
        refs = [r for r in _git(workspace, 'for-each-ref', '--format=%(objectname)', f'refs/remotes/{remote}/').split() if r]
        bases = set()
        for ref in refs:
            try:
                bases.add(_git(workspace, 'merge-base', commit, ref).strip())
            except OSError:
                continue        # no common history with that branch
        if address is None or not bases:
            continue
        nearest = min(sorted(bases), key=lambda b: int(_git(workspace, 'rev-list', '--count', f'{b}..{commit}')))
        if probe(address):
            return {'url': address, 'commit': nearest}, None
        why = f'{address} does not answer a request without credentials, so the base is not readable there'
    return None, why


def review_change(state, probe=answers_a_stranger):
    """What a second reader of a review is told of the change, read from git: the base it compares the workspace's commit
    with (for a public commit its first parent there; else the newest commit of its history a public remote holds), the
    commits between them (their messages only when the commit is public: an unpushed commit's history stays on this
    machine, transfer_repo) and the sendable files that differ, and those it deletes, with their line counts. None
    without a commit."""
    workspace, commit = state['dir'], state.get('commit')
    if not commit:
        return None
    try:
        if state.get('fetch'):
            parents = _git(workspace, 'rev-list', '--parents', '-n', '1', commit).split()[1:]
            base, no_base = ({'url': state['fetch']['url'], 'commit': parents[0]}, None) if parents else (
                None, 'the commit has no parent')
        else:
            base, no_base = _public_ancestor(workspace, commit, probe)
        if base is None:
            return {'commit': commit, 'base': None, 'no_base': no_base}
        commits = [line.split(' ', 1) for line in _git(workspace, 'log', '--format=%H %s', f'{base["commit"]}..{commit}')
                   .splitlines() if line]
        # A path the commit deletes is named at the base, which a public remote holds.
        deleted = set(_git(workspace, 'diff', '--name-only', '--no-renames', '--diff-filter=D', base['commit'], commit)
                      .splitlines())
        files = []
        for line in _git(workspace, 'diff', '--numstat', '--no-renames', base['commit'], commit).splitlines():
            added, removed, name = line.split('\t', 2)
            if name in state['files'] or name in deleted:
                files.append((name, added, removed))
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {'commit': commit, 'base': None, 'no_base': f'git could not compare it with a base ({exc})'}
    return {'commit': commit, 'base': base, 'commits': commits if state.get('fetch') else None, 'count': len(commits),
            'files': files, 'deleted': sorted(deleted)}


def review_section(change, chosen):
    """What a second reader is told of the change it reviews (`review_change`), with what its connector does well as it
    was measured: it reads a file and a line range at a full sha or a branch, and a comparison of two commits returns
    counts per file and no patch text."""
    lines = ['## The change under review (added by AgentCompass)', '']
    where = ('at the branch named under Workspace below' if chosen.get('mode') == 'transfer'
             else 'in the repository named under Workspace below' if chosen.get('mode') == 'fetch'
             else 'as the files under Files below hold it')
    lines.append(f"- Commit under review: {change['commit']}, {where}.")
    base = change.get('base')
    if not base:
        lines.append(f"- No base you can read: {change['no_base']}. Review the files as the commit holds them, and say "
                     'which findings would need the earlier version to confirm.')
        return '\n'.join(lines) + '\n'
    reads = chosen.get('mode') in ('fetch', 'transfer')     # the consultation's connector is granted (consult_reading)
    lines.append(f"- Base: {base['commit']} of {base['url']}, " + (
        'read through your connector at that full sha.' if reads else
        'which you cannot read in this conversation: review the files as the commit holds them, and say which findings '
        'would need the earlier version to confirm.'))
    commits = change['commits']
    if commits is None:
        lines.append(f"- Commits between them: {change['count']}, on this machine only; their messages are not sent.")
    else:
        lines.append(f'- Commits between them, newest first ({len(commits)}):')
        lines += [f'  {sha[:12]} {subject}' for sha, subject in commits[:REVIEW_COMMITS]]
        if len(commits) > REVIEW_COMMITS:
            lines.append(f'  and {len(commits) - REVIEW_COMMITS} older ones')
    files = change['files']
    lines.append(f'- Files that differ between them, lines added and removed ({len(files)}):')
    lines += [f'  {name} +{added} -{removed}' + (' (deleted)' if name in change['deleted'] else '')
              for name, added, removed in files[:REVIEW_FILES]]
    if len(files) > REVIEW_FILES:
        lines.append(f'  and {len(files) - REVIEW_FILES} more')
    if not reads:
        return '\n'.join(lines) + '\n'
    lines.append('- Comparing two commits through your connector returns counts per file and no patch text'
                 + (', and the base and the commit are in two different repositories here' if chosen.get('mode') != 'fetch'
                    else '') + ': to see a change, read the file at the base and at the commit by line ranges, a few '
                 'hundred lines at a time, and compare them yourself'
                 + (", or page through a single commit's own patch" if chosen.get('mode') == 'fetch' else '') + '. Read '
                 'what the brief asks about first; you need not read every file.')
    return '\n'.join(lines) + '\n'


def record_push(manifest_path, pushed):
    """The push of a launch that pushes right before it sends (the `import` form) into its manifest: the repository,
    branch and tree the reply must report, and a file the push left out (one found not to be text) counts as seen only
    when it rode the packet (`sent`); otherwise it joins `left_out`, which no reply writes."""
    path = Path(manifest_path)
    doc = json.loads(path.read_text(encoding='utf-8'))
    sent = set(doc.get('sent') or ())
    gone = {n for n in pushed.get('left_out', {}) if n not in sent}
    if pushed.get('working_tree') and isinstance(pushed.get('digests'), dict):
        expected = {n: d for n, d in (doc.get('files') or {}).items() if n not in sent and n not in gone}
        if pushed['digests'] != expected:
            raise ValueError('workspace files changed after the transfer plan was prepared; roll again')
    doc['transfer'] = {'repo': pushed['repo'], 'branch': pushed['branch'], 'tree': pushed['tree'],
                       **({'form': pushed['form']} if pushed.get('form') else {})}
    doc['files'] = {n: d for n, d in doc['files'].items() if n not in gone}
    if pushed.get('working_tree'):
        doc['left_out'] = sorted(gone)
    else:
        doc['left_out'] = sorted(set(doc.get('left_out') or ()) | gone)
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')
    return doc


def write_plan(directory, state, chosen, abilities, writing):
    """Write the transfer's two files under `directory`: the names to send and the manifest of what the runner saw.
    Returns (names file or None, manifest file)."""
    directory.mkdir(parents=True, exist_ok=True)
    sent = packet(state, chosen)
    names = None
    if sent:
        names = directory / 'files.txt'
        names.write_text('\n'.join(sent) + '\n', encoding='utf-8', newline='\n')
    pushed = chosen.get('pushed') or {}
    base_objects = (_save_base_objects(directory, pushed['extra_blobs'])
                    if writing and pushed.get('returns') and pushed.get('extra_blobs') else None)
    plan = directory / 'manifest.json'
    plan.write_text(json.dumps(manifest(state, chosen, abilities, writing, base_objects=base_objects),
                               ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')
    return names, plan
