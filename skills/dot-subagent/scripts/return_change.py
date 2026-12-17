"""A change a runner returned through the transfer repository's return branch, collected into the workspace.

For work that reached the runner through the user's private transfer repository and changes the workspace, the runner
is told (agent-compass workspace_transfer.return_lines) to write one git patch against the tree it was given to
`returns/<job>/` on the return branch, in base64 parts, and to reply with two short lines:

    RESULT TREE <the git tree of its copy after the work>
    FILE change.patch <bytes> <sha256> parts=<n> gzip=yes

`collect` fetches the parts with the local gh login, checks the patch's size and sha256 against that line, applies it
in a scratch index to the files the runner was given (the manifest's `transfer.entries`, git tree `transfer.tree`;
read from the workspace's own object store, of which nothing is written) and checks that this gives the tree the
runner reported. Only then is each changed, added or removed file written under the manifest rule
(unpack_files.admit), in the form git would check it out here. A return that does not check out writes nothing.
"""

import base64
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import zlib

import github_return
import unpack_files

PATCH = 'change.patch'
RESULT_TREE = re.compile(r'^\W*RESULT TREE[ \t]+([0-9a-f]{40})\W*$', re.M)
INLINE_PREFIX = '=== PATCH:'
INLINE_HEADER = re.compile(r'=== PATCH: base=([0-9a-f]{40}) tree=([0-9a-f]{40}) gzip\+base64 ===')
INLINE_END = '=== END PATCH ==='
READ_MARK = 'return-read'      # beside the manifest: the returned change was read (it may now be removed there)
GIT_SECONDS = 120


class Refused(ValueError):
    """Nothing was written: why."""


class NotFetched(Refused):
    """The returned change could not be read now (the next collection tries again)."""


def reported(message):
    """(the RESULT TREE the reply names or None, the FILE line of change.patch as a tuple or None)."""
    text = message.replace('\r\n', '\n')
    trees = RESULT_TREE.findall(text)
    lines = [line for line in github_return.FILE_LINE.findall(text) if line[0] == PATCH]
    return (trees[-1] if trees else None), (lines[-1] if lines else None)


def fetch(repo, returns, line, get=github_return.gh_get):
    """The patch the FILE `line` names, read from returns['path'] on returns['branch'] and checked by size and sha256.
    It is never expanded beyond returns['bound'], the most this runner is declared to carry (a bound from this side,
    not the runner's own number): beyond it, Refused. What does not decode or match is NotFetched: read again later."""
    _, size, digest, parts, zipped = line
    bound = returns['bound']
    try:
        joined = b''.join(get(repo, returns['branch'], f"{returns['path']}/{PATCH}.part{n:03d}.b64.txt")
                          for n in range(1, int(parts) + 1))
    except OSError as exc:
        raise NotFetched(f"the returned change could not be read from {returns['path']}/ on branch "
                         f"{returns['branch']} of {repo} ({exc})") from None
    try:
        data = base64.b64decode(joined)
        if zipped == 'yes':
            unzip = zlib.decompressobj(16 + zlib.MAX_WBITS)
            data = unzip.decompress(data, bound + 1)
            if len(data) <= bound and not unzip.eof:
                raise ValueError('the gzip stream ends early')
    except (ValueError, zlib.error) as exc:
        raise NotFetched(f'the {parts} part(s) of the returned change do not decode ({exc})') from None
    if len(data) > bound:
        raise Refused(f'the returned change expands beyond {bound} bytes, the most this runner is declared to carry '
                      '(files_bytes), so it is not read further')
    if len(data) != int(size) or hashlib.sha256(data).hexdigest() != digest.lower():
        raise NotFetched(f'the returned change is {len(data)} bytes with sha256 {hashlib.sha256(data).hexdigest()}, not '
                         f'the {size} bytes with sha256 {digest.lower()} the reply reports (the runner may still have been '
                         'writing it)')
    return data


def _env():
    # No GIT_* variable of the caller's environment reaches these calls: a directory or object store set there would
    # change what is read.
    return {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}


def _git(*args, data=None, env=None, cwd=None, own_config=False):
    # The scratch repository reads bytes as they are; only the checkout form here reads the workspace's own settings.
    proc = subprocess.run(['git', *([] if own_config else ['-c', 'core.autocrlf=false']), *args], input=data, capture_output=True, env=env,
                          cwd=cwd, timeout=GIT_SECONDS)
    if proc.returncode != 0:
        raise Refused(f'git {args[0]}: ' + proc.stderr.decode('utf-8', 'replace').strip()[:300])
    return proc.stdout


def _not_text(data):
    if b'\0' in data:
        return True
    try:
        data.decode('utf-8')
    except UnicodeDecodeError:
        return True
    return False


def changes(root, transfer, patch, tree, *, admitted=None):
    """Apply `patch` to the files the runner was given, in a scratch repository that reads the workspace's objects, and
    check that it gives `tree`. Returns [(path, new mode or None when removed, bytes as git keeps them or None, bytes
    as they would be checked out here or None, problem or None)] for each file the change touches; `problem`
    'not_utf8_name' for a name that is not UTF-8 (nothing of it is read)."""
    objects = Path(_git('-C', str(root), 'rev-parse', '--path-format=absolute', '--git-common-dir', env=_env())
                   .decode('utf-8', 'replace').strip()) / 'objects'
    with tempfile.TemporaryDirectory(prefix='agentcompass-return-') as scratch:
        index = str(Path(scratch) / 'index')
        env = dict(_env(), GIT_INDEX_FILE=index)
        _git('init', '-q', scratch, env=_env())
        alternates = [str(objects)]
        base_objects = transfer.get('base_objects')
        if base_objects and Path(base_objects).is_dir():
            alternates.append(str(Path(base_objects).resolve()))
        (Path(scratch) / '.git' / 'objects' / 'info' / 'alternates').write_text(
            '\n'.join(alternates) + '\n', encoding='utf-8', newline='\n')
        if transfer.get('commit'):
            _git('read-tree', transfer['commit'], env=env, cwd=scratch)
        else:
            rows = ''.join(f'{mode} blob {blob}\t{path}\n' for path, mode, blob in transfer['entries'])
            _git('update-index', '--index-info', data=rows.encode('utf-8'), env=env, cwd=scratch)
        base = _git('write-tree', env=env, cwd=scratch).decode().strip()
        if base != transfer['tree']:
            raise Refused(f"the files the runner was given give tree {base} here, not {transfer['tree']}")
        patch_file = Path(scratch) / PATCH
        patch_file.write_bytes(patch)
        try:
            _git('apply', '--cached', '--binary', '--whitespace=nowarn', str(patch_file), env=env, cwd=scratch)
        except Refused as exc:
            raise Refused(f"the returned change does not apply to the files of the commit the runner was given ({exc})"
                          ) from None
        made = _git('write-tree', env=env, cwd=scratch).decode().strip()
        if made != tree:
            raise Refused(f'applied to the files the runner was given, the returned change gives tree {made}, not the '
                          f'tree {tree} the runner reported')
        raw = _git('diff-tree', '-r', '--no-renames', '-z', base, made, env=env, cwd=scratch).split(b'\0')
        alt_dirs = [str(Path(scratch) / '.git' / 'objects'), *alternates[1:]]
        reading = dict(_env(), GIT_ALTERNATE_OBJECT_DIRECTORIES=os.pathsep.join(alt_dirs))
        out = []
        for meta, path in zip(raw[0::2], raw[1::2]):
            if not meta:
                continue
            _, new_mode, _, new_blob, status = meta.decode().lstrip(':').split(' ')
            try:
                name = path.decode('utf-8')
            except UnicodeDecodeError:
                out.append((path.decode('utf-8', 'backslashreplace'), None, None, None, 'not_utf8_name'))
                continue
            if admitted is not None and name not in admitted and status != 'A':
                out.append((name, None, None, None, 'left_out'))
                continue
            if status == 'D':
                out.append((name, None, None, None, None))
                continue
            kept = _git('cat-file', 'blob', new_blob, env=env, cwd=scratch)
            here = (_git('-C', str(root), 'cat-file', '--filters', f'--path={name}', new_blob, env=reading,
                         own_config=True)
                    if new_mode in ('100644', '100755') else None)
            out.append((name, new_mode, kept, here, None))
        return out


def collect(message, manifest, saved_dir, get=github_return.gh_get):
    """Collect the change a runner returned through the return branch into the workspace of `manifest`. Returns
    [(path, status)] (unpack_files.APPLY_SAYS keys: 'ok' written, 'removed', 'same', or why not written). Raises
    Refused when the return does not check out (nothing is written), NotFetched when it cannot be read now. A collection
    after the first works from the change the first saved beside the manifest (what the runner wrote may be gone by
    then): a file already written says 'same', one the first could not write is written now."""
    transfer = manifest['transfer']
    returns, given = transfer['returns'], transfer['tree']
    tree, line = reported(message)
    if not tree:
        raise Refused('the reply reports no `RESULT TREE <tree>` line, so what its change gives cannot be checked')
    if line is None or int(line[3]) == 0:
        # No change to read: the tree it was given says so; an empty change.patch of no parts beside it (the return
        # recipe run on no change) is the same answer.
        if tree != given:
            raise Refused(f'the reply reports tree {tree}, a change of the tree {given} it was given, but no '
                          f'`FILE {PATCH} ...` line naming a returned change with parts')
        _mark(saved_dir)
        return []
    saved = Path(saved_dir) / PATCH
    if (Path(saved_dir) / READ_MARK).exists():
        if not saved.is_file():
            raise Refused('the returned change was read at an earlier collection and refused there, so it is not read '
                          'again')
        patch = saved.read_bytes()
        if len(patch) != int(line[1]) or hashlib.sha256(patch).hexdigest() != line[2].lower():
            raise Refused(f'the returned change saved at {saved} is not the {line[1]} bytes with sha256 '
                          f'{line[2].lower()} the reply reports')
    else:
        try:
            patch = fetch(transfer['repo'], returns, line, get)
        except NotFetched:
            raise
        except Refused:
            _mark(saved_dir)        # read, and refused for good: what the runner wrote may go
            raise
        saved.write_bytes(patch)
        _mark(saved_dir)            # saved here first: from now on a collection reads it from here
    return apply_checked(manifest, transfer, patch, tree, binary=returns.get('binary'))


def has_inline(message):
    for line in message.splitlines():
        if unpack_files.HEADER.fullmatch(line):
            return False
        if line.startswith(INLINE_PREFIX) or line == INLINE_END:
            return True
    return False


def collect_inline(message, manifest):
    spec = manifest.get('inline_patch')
    if not spec or manifest.get('mode') != 'fetch':
        raise Refused('the workspace manifest did not offer an inline patch on a fetched commit')
    lines = message.splitlines()
    headers = [i for i, line in enumerate(lines) if line.startswith(INLINE_PREFIX)]
    ends = [i for i, line in enumerate(lines) if line == INLINE_END]
    if (len(headers) != 1 or len(ends) != 1 or ends[0] <= headers[0]
            or not (header := INLINE_HEADER.fullmatch(lines[headers[0]]))
            or any(unpack_files.HEADER.fullmatch(line) for line in lines)):
        raise Refused('expected exactly one inline patch block and no file blocks')
    commit, tree = header.groups()
    if commit != spec['commit'] or commit != manifest['commit']:
        raise Refused('the inline patch names a different base from the fetched commit')
    bound = spec['bound']
    if sum(map(len, lines[headers[0] + 1:ends[0]])) > 4 * ((bound + 2) // 3):
        raise Refused(f'the encoded inline patch exceeds the {bound}-byte patch bound')
    try:
        zipped = base64.b64decode(''.join(lines[headers[0] + 1:ends[0]]), validate=True)
        unzip = zlib.decompressobj(16 + zlib.MAX_WBITS)
        patch = unzip.decompress(zipped, bound + 1)
        if len(patch) > bound:
            raise Refused(f'the inline patch expands beyond {bound} bytes')
        if not unzip.eof or unzip.unused_data:
            raise ValueError('expected one complete gzip stream')
    except Refused:
        raise
    except (ValueError, zlib.error) as exc:
        raise Refused(f'the inline patch did not decode: {exc}') from None
    root = Path(manifest['root']).resolve()
    base = _git('rev-parse', commit + '^{tree}', cwd=root, env=_env()).decode().strip()
    return apply_checked(manifest, {'commit': commit, 'tree': base}, patch, tree, binary=False, strict=True)


def apply_checked(manifest, transfer, patch, tree, *, binary, strict=False):
    root = Path(manifest['root']).resolve()
    shown = manifest.get('files') or {}
    planned, seen = [], set()
    withheld = set(manifest.get('left_out') or ())
    for name, mode, kept, here, problem in changes(root, transfer, patch, tree,
                                                   admitted=shown if strict else None):
        if name in withheld:
            planned.append((name, 'left_out', None, None))
            continue
        if problem:
            planned.append((name, problem, None, None))
            continue
        if mode is not None and here is None:
            planned.append((name, 'not_a_file', None, None))
            continue
        if kept is not None and not binary and _not_text(kept):
            planned.append((name, 'binary', None, None))
            continue
        status, target = unpack_files.admit(root, shown, name, here)
        if target is not None and unpack_files.taken(seen, target):
            status = 'duplicate'
        elif status is None:
            status = blocked(root, target, here is None)
        planned.append((name, status, target, here))
    if any(status == 'blocked' or (strict and status not in (None, 'same')) for _, status, _, _ in planned):
        # What can be known before writing says not every admitted file can be written: none is.
        return [(name, 'held' if status is None else status) for name, status, _, _ in planned]
    return [write(root, name, status, target, here) for name, status, target, here in planned]


def blocked(root, target, removing):
    """'blocked' when an admitted file cannot be written (or removed) here, as far as can be known before writing: a
    file stands where one of its directories would be, or the file there is read-only; else None."""
    if target.exists() and not (target.is_file() and os.access(target, os.W_OK)):
        return 'blocked'
    if removing:
        return None
    parent = target.parent
    while parent != root and not parent.exists():
        parent = parent.parent
    return None if parent.is_dir() else 'blocked'


def write(root, name, status, target, here):
    """Write (or remove) one admitted file: (name, outcome) and, when the file system refuses, its error. A file is
    replaced whole (written beside it, then moved over it), so a failed write leaves it as it was."""
    if status is not None:
        return name, status
    try:
        if here is None:
            target.unlink()
            parent = target.parent
            while parent != root and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
            return name, 'removed'
        target.parent.mkdir(parents=True, exist_ok=True)
        beside = target.with_name(target.name + '.agentcompass-return')
        try:
            beside.write_bytes(here)
            os.replace(beside, target)
        finally:
            beside.unlink(missing_ok=True)
        return name, 'ok'
    except OSError as exc:
        return name, 'write_failed', f'{type(exc).__name__}: {exc}'


def _mark(saved_dir):
    (Path(saved_dir) / READ_MARK).write_text('read\n', encoding='utf-8', newline='\n')


def read(manifest_path):
    """Whether the returned change of the transfer whose manifest is `manifest_path` was read (collect got that far)."""
    return (Path(manifest_path).parent / READ_MARK).exists()
