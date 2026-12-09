import base64
import gzip
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import return_change
import unpack_files

VERBATIM = '* -text -eol -crlf -filter -ident'
ENV = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}


def git(cwd, *args, data=None, env=None):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'commit.gpgsign=false',
                           '-c', 'core.autocrlf=false', *args], cwd=cwd, input=data, capture_output=True, check=True,
                          env=env or ENV).stdout


class Runner:
    """What the runner does on its own computer, played with git here: rebuild the files it was given, change them,
    write one patch against the tree it was given, and split it into the parts it writes to the return branch."""

    def __init__(self, root, entries, tree, workspace):
        self.dir = Path(root)
        self.dir.mkdir()
        git(self.dir, 'init', '-q')
        (self.dir / '.git' / 'info' / 'attributes').write_text(VERBATIM + '\n', encoding='utf-8', newline='\n')
        objects = git(workspace, 'rev-parse', '--path-format=absolute', '--git-common-dir').decode().strip()
        (self.dir / '.git' / 'objects' / 'info' / 'alternates').write_text(objects + '/objects\n', encoding='utf-8',
                                                                           newline='\n')
        rows = ''.join(f'{mode} blob {blob}\t{path}\n' for path, mode, blob in entries)
        git(self.dir, 'update-index', '--index-info', data=rows.encode())
        git(self.dir, 'checkout-index', '-a', '-f')
        self.tree = tree

    def reply(self, part_lines=2, add=True):
        if add:
            git(self.dir, 'add', '-A', '-f')
        patch = git(self.dir, 'diff', '--cached', '--binary', '--full-index', '--no-renames', self.tree)
        made = git(self.dir, 'write-tree').decode().strip()
        lines = base64.encodebytes(gzip.compress(patch, mtime=0)).splitlines(keepends=True)
        parts = [b''.join(lines[i:i + part_lines]) for i in range(0, len(lines), part_lines)]
        served = {f'returns/j/change.patch.part{n:03d}.b64.txt': part for n, part in enumerate(parts, 1)}
        message = (f'Done.\nRESULT TREE {made}\nFILE change.patch {len(patch)} {hashlib.sha256(patch).hexdigest()} '
                   f'parts={len(parts)} gzip=yes\nVerified on: Linux\n')
        return message, served, made


class ACollectedChangeIsTheRunnersChangeToTheCommitItWasGiven(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.ws = self.root / 'ws'
        self.ws.mkdir()
        git(self.ws, 'init', '-q')
        git(self.ws, 'config', 'core.autocrlf', 'false')     # written as git checks it out here
        files = {'doc.md': b'x\n=== END FILE ===\ny\n', 'crlf.txt': b'a\r\nb\r\n', 'old.txt': b'old\n',
                 'kept.txt': b'kept\n', 'pkg/mod.py': b'v = 1\n'}
        for name, data in files.items():
            (self.ws / name).parent.mkdir(parents=True, exist_ok=True)
            (self.ws / name).write_bytes(data)
        git(self.ws, 'add', '-A')
        git(self.ws, 'commit', '-q', '-m', 'base')
        entries = []
        for line in git(self.ws, 'ls-tree', '-r', '-z', 'HEAD').decode().split('\0'):
            if line:
                meta, path = line.split('\t', 1)
                mode, _, blob = meta.split()
                entries.append([path, mode, blob])
        self.tree = git(self.ws, 'rev-parse', 'HEAD^{tree}').decode().strip()
        self.manifest = {'root': str(self.ws), 'apply': True,
                         'files': {n: unpack_files.digest(d) for n, d in files.items()},
                         'transfer': {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j', 'tree': self.tree,
                                      'entries': entries,
                                      'returns': {'branch': 'dot-returns', 'path': 'returns/j', 'binary': True,
                                                  'bound': 10 ** 6}}}
        self.runner = Runner(self.root / 'runner', entries, self.tree, self.ws)
        self.saved = self.root / 'saved'
        self.saved.mkdir()

    def collect(self, message, served, manifest=None):
        get = lambda repo, branch, path: served[path]       # noqa: E731
        with mock.patch.object(unpack_files, 'git_ignores', return_value=False):
            return return_change.collect(message, manifest or self.manifest, self.saved, get=get)

    def inline_reply(self, *, result=None):
        commit = git(self.ws, 'rev-parse', 'HEAD').decode().strip()
        git(self.runner.dir, 'add', '-A')
        patch = git(self.runner.dir, 'diff', '--cached', '--binary', '--full-index', '--no-renames', self.tree)
        made = git(self.runner.dir, 'write-tree').decode().strip()
        block = base64.encodebytes(gzip.compress(patch, mtime=0)).decode()
        self.manifest.update(mode='fetch', commit=commit, inline_patch={'commit': commit, 'bound': 1000000})
        del self.manifest['transfer']
        return f'=== PATCH: base={commit} tree={result or made} gzip+base64 ===\n{block}=== END PATCH ===\n'

    def test_inline_patch_is_collected_by_the_workspace_status_path(self):
        import contextlib
        import io
        import json
        import run_dot_task

        (self.runner.dir / 'doc.md').write_bytes(b'updated\n')
        reply = self.inline_reply()
        manifest = self.saved / 'manifest.json'
        manifest.write_text(json.dumps(self.manifest), encoding='utf-8')
        holder = mock.Mock(hold_external_workspace=mock.Mock(return_value=None))
        with mock.patch.object(run_dot_task, '_registry', return_value=(holder, self.saved / 'db')), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run_dot_task.apply_workspace_reply(reply, manifest), 0)
        self.assertEqual((self.ws / 'doc.md').read_bytes(), b'updated\n')

    def test_inline_patch_with_wrong_result_tree_writes_nothing(self):
        (self.runner.dir / 'doc.md').write_bytes(b'updated\n')
        with self.assertRaisesRegex(return_change.Refused, 'not the tree'):
            return_change.collect_inline(self.inline_reply(result='a' * 40), self.manifest)
        self.assertEqual((self.ws / 'doc.md').read_bytes(), b'x\n=== END FILE ===\ny\n')

    def test_inline_patch_cannot_modify_a_file_not_admitted_by_the_manifest(self):
        (self.runner.dir / 'doc.md').write_bytes(b'updated\n')
        (self.runner.dir / 'kept.txt').write_bytes(b'not admitted\n')
        reply = self.inline_reply()
        del self.manifest['files']['kept.txt']
        self.assertEqual(dict(return_change.collect_inline(reply, self.manifest)),
                         {'doc.md': 'held', 'kept.txt': 'left_out'})
        self.assertEqual((self.ws / 'doc.md').read_bytes(), b'x\n=== END FILE ===\ny\n')
        self.assertEqual((self.ws / 'kept.txt').read_bytes(), b'kept\n')

    def change(self):
        d = self.runner.dir
        (d / 'doc.md').write_bytes(b'x\n=== END FILE ===\nz\n')
        (d / 'crlf.txt').write_bytes(b'a\r\nB\r\n')
        (d / 'old.txt').unlink()
        (d / 'new.txt').write_bytes(b'new\n')
        (d / 'pkg' / 'img.bin').write_bytes(b'\x00\x01\xffbin')
        (d / 'kept.txt').write_bytes(b'runner\n')

    def test_the_change_is_applied_to_the_given_files_whatever_they_hold_and_only_where_the_file_is_as_sent(self):
        # Rule (return_change.collect): the runner's change applied to the commit it was given is written, whatever the
        # files hold (the block end line, CRLF, a removed, an added and a binary file), and a file changed here since
        # it was sent is kept and named (unpack_files.admit).
        self.change()
        (self.ws / 'kept.txt').write_bytes(b'mine\n')
        message, served, _ = self.runner.reply()
        said = dict(self.collect(message, served))
        self.assertEqual(said, {'doc.md': 'ok', 'crlf.txt': 'ok', 'old.txt': 'removed', 'new.txt': 'ok',
                                'pkg/img.bin': 'ok', 'kept.txt': 'changed_locally'})
        for name in ('doc.md', 'crlf.txt', 'new.txt', 'pkg/img.bin'):
            self.assertEqual((self.ws / name).read_bytes(), (self.runner.dir / name).read_bytes(), name)
        self.assertFalse((self.ws / 'old.txt').exists())
        self.assertEqual((self.ws / 'kept.txt').read_bytes(), b'mine\n')

    def test_a_return_that_does_not_check_out_writes_nothing_and_says_why(self):
        # Rule (return_change.collect): the patch must match the reply's size and sha256 and, applied to the files the
        # runner was given, give the tree it reported; else nothing is written.
        self.change()
        message, served, made = self.runner.reply()
        before = {p: p.read_bytes() for p in self.ws.rglob('*') if p.is_file() and '.git' not in p.parts}
        claimed = message.split()[message.split().index('change.patch') + 2]
        for broken, why in ((message.replace(made, '0' * 40), 'not the tree'),
                            (message.replace(claimed, '1' * 64), 'sha256')):
            with self.subTest(why=why), self.assertRaisesRegex(return_change.Refused, why):
                self.collect(broken, served)
        # A patch that does not match the reply may be one the runner is still writing: read again, never ended.
        self.saved = self.root / 'fresh'
        self.saved.mkdir()
        with self.assertRaises(return_change.NotFetched):
            self.collect(message.replace(claimed, '1' * 64), served)
        after = {p: p.read_bytes() for p in self.ws.rglob('*') if p.is_file() and '.git' not in p.parts}
        self.assertEqual(before, after)

    def test_a_file_that_is_not_text_is_written_only_for_a_runner_declared_able(self):
        # Rule (return_change.collect, returns_binary): a returned file that is not text is not written for a runner
        # whose declaration says it cannot return one.
        (self.runner.dir / 'img.bin').write_bytes(b'\x00\x01bin')
        message, served, _ = self.runner.reply()
        manifest = dict(self.manifest, transfer=dict(self.manifest['transfer'], returns=dict(
            self.manifest['transfer']['returns'], binary=False)))
        self.assertEqual(self.collect(message, served, manifest), [('img.bin', 'binary')])
        self.assertFalse((self.ws / 'img.bin').exists())

    def test_nothing_is_written_unless_every_admitted_file_can_be_and_a_refused_write_is_named(self):
        # Rule (return_change.collect, blocked): when what can be known before writing says an admitted file cannot be
        # written (here: read-only), no file is written; a write the file system refuses anyway is named per file
        # and leaves that file as it was.
        self.change()
        message, served, _ = self.runner.reply()
        before = {p: p.read_bytes() for p in self.ws.rglob('*') if p.is_file() and '.git' not in p.parts}
        os.chmod(self.ws / 'doc.md', 0o444)
        self.addCleanup(os.chmod, self.ws / 'doc.md', 0o644)
        said = dict(self.collect(message, served))
        self.assertEqual(said['doc.md'], 'blocked')
        self.assertEqual({said[n] for n in ('crlf.txt', 'old.txt', 'new.txt', 'pkg/img.bin')}, {'held'})
        after = {p: p.read_bytes() for p in self.ws.rglob('*') if p.is_file() and '.git' not in p.parts}
        self.assertEqual(before, after)
        os.chmod(self.ws / 'doc.md', 0o644)
        real = os.replace

        def refuse(src, dst):
            if Path(dst).name == 'crlf.txt':
                raise PermissionError(13, 'in use')
            real(src, dst)
        with mock.patch.object(return_change.os, 'replace', refuse):
            said = {row[0]: row[1:] for row in self.collect(message, served)}
        self.assertEqual(said['crlf.txt'][0], 'write_failed')
        self.assertIn('in use', said['crlf.txt'][1])
        self.assertEqual((self.ws / 'crlf.txt').read_bytes(), b'a\r\nb\r\n')
        self.assertEqual(said['doc.md'], ('ok',))
        self.assertEqual(sorted(p.name for p in self.ws.iterdir()), ['.git', 'crlf.txt', 'doc.md', 'kept.txt', 'new.txt',
                                                                     'pkg'])

    def test_a_name_that_is_not_utf8_is_refused_by_that_reason(self):
        # Rule (return_change.changes): a returned file whose name is not UTF-8 is refused as that, not a crash.
        blob = git(self.runner.dir, 'hash-object', '-w', '--stdin', data=b'odd\n').decode().strip()
        git(self.runner.dir, 'update-index', '--add', '--index-info', data=f'100644 {blob}\t'.encode() + b'\xffodd.txt\n')
        message, served, _ = self.runner.reply(add=False)
        self.assertEqual(self.collect(message, served), [('\\xffodd.txt', 'not_utf8_name')])

    def test_the_given_tree_with_a_change_of_no_parts_is_no_change(self):
        # Rule (return_change.collect): a reply that reports the tree it was given changed nothing, also when it names
        # an empty change.patch of no parts (a runner that ran the return recipe on no change): nothing is fetched or
        # written and the return is marked read. A changed tree with no parts is refused: there is no change to check.
        nothing = f'FILE change.patch 0 {hashlib.sha256(b"").hexdigest()} parts=0 gzip=yes\n'
        self.assertEqual(self.collect(f'RESULT TREE {self.tree}\n{nothing}', {}), [])
        self.assertTrue((self.saved / return_change.READ_MARK).exists())
        (self.saved / return_change.READ_MARK).unlink()
        with self.assertRaises(return_change.Refused) as refused:
            self.collect(f'RESULT TREE {"1" * 40}\n{nothing}', {})
        self.assertNotIsInstance(refused.exception, return_change.NotFetched)

    def test_a_return_is_never_expanded_beyond_what_the_runner_is_declared_to_carry(self):
        # Rule (return_change.fetch, bound): the patch is decompressed only up to the declared bound (files_bytes),
        # whatever size the reply claims; beyond it the return is refused for good (and marked read, so it is removed).
        bomb = gzip.compress(b'\0' * (8 * 10 ** 6), mtime=0)
        served = {'returns/j/change.patch.part001.b64.txt': base64.encodebytes(bomb)}
        message = (f'RESULT TREE {self.tree}\nFILE change.patch 10 {"0" * 64} parts=1 gzip=yes\n')
        manifest = dict(self.manifest, transfer=dict(self.manifest['transfer'], returns=dict(
            self.manifest['transfer']['returns'], bound=1000)))
        produced, real = [], return_change.zlib.decompressobj

        class Counted:
            def __init__(self, *args):
                self.inner = real(*args)

            def decompress(self, *args):
                produced.append(self.inner.decompress(*args))
                return produced[-1]

            eof = property(lambda self: self.inner.eof)
        with mock.patch.object(return_change.zlib, 'decompressobj', Counted):
            with self.assertRaisesRegex(return_change.Refused, 'beyond 1000') as caught:
                self.collect(message, served, manifest)
        self.assertNotIsInstance(caught.exception, return_change.NotFetched)
        self.assertLessEqual(sum(map(len, produced)), 1001)
        self.assertTrue(return_change.read(self.saved / 'manifest.json'))

    def test_a_later_collection_works_from_the_change_saved_here(self):
        # Rule (return_change.collect): once a collection has read the change, a later one reads it from beside the
        # manifest, not from GitHub (where it is removed): it writes what the first could not and says 'same' for the
        # rest.
        self.change()
        message, served, _ = self.runner.reply()
        os.chmod(self.ws / 'doc.md', 0o444)
        self.addCleanup(os.chmod, self.ws / 'doc.md', 0o644)
        self.assertEqual(dict(self.collect(message, served))['doc.md'], 'blocked')
        os.chmod(self.ws / 'doc.md', 0o644)
        said = dict(self.collect(message, {}))
        self.assertEqual(set(said.values()), {'ok', 'removed'})
        self.assertEqual(set(dict(self.collect(message, {})).values()), {'same'})


if __name__ == '__main__':
    unittest.main()
