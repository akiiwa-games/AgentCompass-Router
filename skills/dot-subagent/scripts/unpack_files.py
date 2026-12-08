"""Unpack the file blocks of a Dot reply into an empty directory and check every sha256.

    python -I -X utf8 unpack_files.py <reply.md> <empty-output-dir> [--keep-unverified]

The reply must carry blocks written exactly as

    === FILE: <relative/path> sha256=<64 lowercase hex> ===
    <file content>
    === END FILE ===

Exit 0 only when at least one block was found and every hash matched. A path is relative and made of plain names
(letters, digits, `_`, `.`, `-`); nothing outside the output directory is ever written and an existing file is never
overwritten. A file whose hash does not match is not written, unless --keep-unverified, which writes it with an
`.unverified` suffix so it can be read. The dot-subagent runner writes CRLF; the reply is normalized to LF first.
The code that comes back is untrusted: read it and run its tests before relying on it.
"""

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys

HEADER = re.compile(r'^=== FILE: (?P<name>\S+)(?: sha256=(?P<sha>[0-9a-f]{64}))? ===$')
END = '=== END FILE ==='
PART = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.\-]*$')
DOT_PART = re.compile(r'^\.[A-Za-z0-9_][A-Za-z0-9_.\-]*$')    # `.gitignore`, `.github`: a plain name behind one dot


def safe_parts(name):
    parts = name.replace('\\', '/').lstrip('./').split('/') if False else name.split('/')
    if not parts or any(part in ('.', '..') for part in parts) or not all(PART.match(part) for part in parts):
        raise ValueError(f'unsafe file name {name!r}')
    return parts


def _candidates(body):
    return body + '\n', body


def _matches(candidates, claimed):
    return any(hashlib.sha256(c.encode('utf-8')).hexdigest() == claimed for c in candidates)


def parse(reply, require_sha=True):
    """[(name, claimed sha256, content candidates, marker)] from a reply; a candidate is the text with and without a
    final newline. A file may itself hold the line `=== END FILE ===`: a block ends at the first such line after which
    its content matches its sha256 (so that file comes back whole), else at the first one, and `marker` is True when
    its text up to the next header holds more than one such line (it cannot be told where the file ends)."""
    lines = reply.replace('\r\n', '\n').split('\n')
    blocks, i = [], 0
    while i < len(lines):
        match = HEADER.match(lines[i])
        if not match or (require_sha and not match['sha']):
            i += 1
            continue
        ends = [j for j in range(i + 1, len(lines)) if lines[j] == END]
        if not ends:
            raise ValueError(f'block {match["name"]!r} has no {END} line')
        found = next((j for j in ends if match['sha'] and _matches(_candidates('\n'.join(lines[i + 1:j])), match['sha'])),
                     None)
        j = ends[0] if found is None else found
        following = next((k for k in range(i + 1, len(lines)) if HEADER.match(lines[k])), len(lines))
        marker = found is None and sum(1 for e in ends if e < following) > 1
        blocks.append((match['name'], match['sha'], _candidates('\n'.join(lines[i + 1:j])), marker))
        i = j + 1
    return blocks


def unpack(reply, out, keep_unverified=False, allow_existing=False):
    """Write the verified files under `out`; returns [(name, status)] with status 'ok', 'mismatch' or 'exists'."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    if not allow_existing and any(out.iterdir()):
        raise ValueError('output directory must be empty')
    root = out.resolve()
    results = []
    seen_targets = set()
    for name, claimed, candidates, _ in parse(reply, require_sha=not allow_existing):
        parts = safe_parts(name)
        target = root.joinpath(*parts)
        if root not in target.parents:
            raise ValueError(f'unsafe file name {name!r}')
        if claimed:
            content = next((c for c in candidates if hashlib.sha256(c.encode('utf-8')).hexdigest() == claimed), None)
        else:
            content = candidates[0]
        if content is None and allow_existing and keep_unverified:
            content = candidates[0]
        if content is None and not keep_unverified:
            results.append((name, 'mismatch'))
            continue
        if (target in seen_targets) or (not allow_existing and target.exists()):
            results.append((name, 'exists'))
            continue
        seen_targets.add(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            target = target.with_name(target.name + '.unverified')
            content = candidates[0]
        target.write_bytes(content.encode('utf-8'))
        results.append((name, 'ok' if not target.name.endswith('.unverified') else 'mismatch'))
    return results


# What became of each returned file of workspace work (apply), in the words the collector prints.
APPLY_SAYS = {
    'ok': 'written',
    'removed': 'removed, as the runner removed it',
    'same': 'already as returned: nothing to write',
    'mismatch': 'NOT written: its sha256 is missing or does not match its content',
    'marker': 'NOT written: its sha256 does not match, and its text holds the line `=== END FILE ===` that ends a '
              'block, so where the file ends cannot be told; its returned text is in the saved reply',
    'binary': 'NOT written: it is not UTF-8 text, and this runner is not declared able to return such a file',
    'not_a_file': 'NOT written: the runner made it a symbolic link or a submodule, which is not written from a return',
    'unsafe': 'NOT written: its name is not a plain relative path inside the workspace',
    'dot_name': 'NOT written: a file or directory whose name starts with a dot (.gitignore, .github/...) is not written '
                'from a reply: such files configure tools, git and CI; its returned text is in the saved reply',
    'ignored': 'NOT written: it is a new file on a path git ignores here (or git could not say), where a review of the '
               'workspace would not show it; its returned text is in the saved reply',
    'left_out': 'NOT written: it was left out of what the runner was given (the manifest\'s left_out), so no return '
                'writes it; its returned text is in the saved reply',
    'changed_locally': 'NOT written: the file here is not what the runner was shown (changed, created or deleted here '
                       'since the work was sent, or never sent); its returned text is in the saved reply',
    'duplicate': 'NOT written: this return already holds a file of this name as this file system compares names '
                 '(the same name, or one that differs only in letter case where case is not told apart)',
    'not_utf8_name': 'NOT written: its name is not UTF-8 text, so it cannot be told what file it names here',
    'blocked': 'NOT written: it cannot be written here (a file stands where one of its directories would be, or the file '
               'there is read-only), so no file of this return is written; the returned change is saved beside the '
               'manifest',
    'held': 'NOT written: another file of this return cannot be written here, so none is',
    'write_failed': 'NOT written: the file system refused the write (the file may be locked or in use); the file is '
                    'as it was, and the returned change is saved beside the manifest',
    'linked': 'NOT written: its path passes through a link in the workspace to a place whose name starts with a dot '
              '(such as .git) or is not a plain name',
    'not_applied': 'NOT written: this work was sent as a report only',
}


def digest(data):
    """A file as the runner and this machine both read it: its bytes with CRLF as LF (agent-compass
    workspace_transfer.digest computes the same when it writes the manifest)."""
    return hashlib.sha256(data.replace(b'\r\n', b'\n')).hexdigest()


def _keep_crlf(target, data):
    """Keep CRLF line endings when replacing a CRLF file here with LF text (`parse` normalizes a reply to LF)."""
    if b'\n' not in data or b'\r\n' in data or not target.is_file() or target.is_symlink():
        return data
    existing = target.read_bytes()
    if b'\r\n' in existing and b'\n' not in existing.replace(b'\r\n', b''):
        return data.replace(b'\n', b'\r\n')
    return data


def git_ignores(root, name):
    """Whether git ignores `name` in the repository at `root`; True also when git cannot say."""
    try:
        asked = subprocess.run(['git', '-C', str(root), 'check-ignore', '-q', '--', name], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return True
    return asked.returncode != 1


def admit(root, shown, name, data):
    """Whether a returned file may be written into the workspace at `root`: `data` its bytes as they would be written,
    None when the runner removed it. `shown` is the manifest's {name: digest} of what the runner was shown. Returns
    (status, target): status None to write (or remove), 'same' when the file here is already as returned, else a key of
    APPLY_SAYS. The rule: a plain relative path that stays inside `root` with no part that starts with a dot, both as
    returned and as the file system resolves it (links followed: a link to .git is not a way in), and the file here
    still what the runner was shown: listed with the same digest, or absent from both
    and, for a new file, on a path git does not ignore (so `git status` shows it)."""
    try:
        parts = safe_parts(name)
    except ValueError:
        dotted = name.split('/')
        return ('dot_name' if all(PART.match(p) or DOT_PART.match(p) for p in dotted) else 'unsafe'), None
    key = '/'.join(parts)
    target = root.joinpath(*parts)
    real = target.resolve()
    if root not in real.parents:
        return 'unsafe', None
    if not all(PART.match(part) for part in real.relative_to(root).parts):
        return 'linked', None       # a link inside the workspace leads to a dot name (.git) or another unplain name
    present = target.is_symlink() or target.exists()
    if data is None and not present:
        return 'same', target
    if present:
        here = digest(target.read_bytes()) if target.is_file() and not target.is_symlink() else None
        if here is not None and data is not None and here == digest(data):
            return 'same', target
        return (None if here is not None and here == shown.get(key) else 'changed_locally'), target
    if key in shown:
        return 'changed_locally', target        # sent, and deleted here since
    return ('ignored' if git_ignores(root, key) else None), target


def taken(seen, target):
    """Whether `target` is already written by this return, as this file system compares names (so `Dup.txt` and
    `dup.txt` are one file where case is not told apart); else note it."""
    key = os.path.normcase(str(target.resolve()))
    if key in seen:
        return True
    seen.add(key)
    return False


def apply(reply, manifest):
    """Write the files a runner returned from work on a copy of a workspace into that workspace. `manifest` is what the
    runner was shown (agent-compass workspace_transfer.manifest: `root`, `apply`, `files` {name: digest}). Returns
    [(name, status)], a key of APPLY_SAYS. A file is written only when its sha256 matches its content, its name is a
    plain relative path that stays inside `root` (links followed) with no part that starts with a dot, and the file here
    is still what the runner was shown: listed in the manifest with the same digest, or absent from both and on a path
    git does not ignore (so `git status` shows it), and never a path the manifest names as left out of what the runner
    was given (`left_out`). Nothing else is touched and nothing is committed. Whether the task
    still holds the workspace is the caller's question (run_dot_task.apply_workspace_reply)."""
    root = Path(manifest['root']).resolve()
    shown = manifest.get('files') or {}
    withheld = set(manifest.get('left_out') or ())
    results, done = [], set()
    for name, claimed, candidates, marker in parse(reply, require_sha=False):
        if not manifest.get('apply'):
            results.append((name, 'not_applied'))
            continue
        if name in withheld:
            results.append((name, 'left_out'))
            continue
        content = next((c for c in candidates if claimed and hashlib.sha256(c.encode('utf-8')).hexdigest() == claimed), None)
        if content is None:
            results.append((name, 'marker' if marker else 'mismatch'))
            continue
        data = content.encode('utf-8')
        status, target = admit(root, shown, name, data)
        if target is not None and taken(done, target):
            results.append((name, 'duplicate'))
            continue
        if status is None:
            out_bytes = _keep_crlf(target, data)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(out_bytes)
        results.append((name, 'ok' if status in (None, 'same') else status))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('reply')
    parser.add_argument('out')
    parser.add_argument('--keep-unverified', action='store_true')
    parser.add_argument('--allow-existing', action='store_true',
                        help='Allow unpacking into a non-empty workspace directory and updating existing files.')
    args = parser.parse_args(argv)
    try:
        results = unpack(Path(args.reply).read_bytes().decode('utf-8'), args.out,
                         keep_unverified=args.keep_unverified, allow_existing=args.allow_existing)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 2
    for name, status in results:
        print(f'{name}: {status}')
    if not results:
        print('ERROR: no file blocks found', file=sys.stderr)
        return 1
    return 0 if all(status == 'ok' for _, status in results) else 1


if __name__ == '__main__':
    raise SystemExit(main())
