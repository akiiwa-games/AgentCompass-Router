import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

import unpack_files


def block(name, content, claimed=None):
    sha = claimed or hashlib.sha256(content.encode('utf-8')).hexdigest()
    return f'=== FILE: {name} sha256={sha} ===\n{content}=== END FILE ===\n'


class UnpackTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.out = Path(self.directory.name) / 'out'

    def test_files_are_written_and_verified_including_nested_paths_and_unicode(self):
        reply = 'EXECUTED: yes\n' + block('a.py', 'x = 1\n') + block('pkg/b_test.py', 'print("é—日本")\n') + 'NOTES: none\n'
        results = unpack_files.unpack(reply, self.out)
        self.assertEqual(results, [('a.py', 'ok'), ('pkg/b_test.py', 'ok')])
        self.assertEqual((self.out / 'a.py').read_bytes(), b'x = 1\n')
        self.assertEqual((self.out / 'pkg' / 'b_test.py').read_bytes(), 'print("é—日本")\n'.encode('utf-8'))

    def test_the_runners_crlf_is_normalized_before_hashing(self):
        reply = (block('a.py', 'x = 1\ny = 2\n')).replace('\n', '\r\n')
        self.assertEqual(unpack_files.unpack(reply, self.out), [('a.py', 'ok')])
        self.assertEqual((self.out / 'a.py').read_bytes(), b'x = 1\ny = 2\n')

    def test_a_file_without_a_final_newline_is_accepted_when_that_is_what_was_hashed(self):
        sha = hashlib.sha256(b'no newline').hexdigest()
        reply = f'=== FILE: a.txt sha256={sha} ===\nno newline\n=== END FILE ===\n'
        self.assertEqual(unpack_files.unpack(reply, self.out), [('a.txt', 'ok')])
        self.assertEqual((self.out / 'a.txt').read_bytes(), b'no newline')

    def test_a_file_holding_the_end_marker_comes_back_whole_or_is_refused_by_that_name(self):
        # Rule (unpack_files.parse): a block ends where its content matches its sha256, so a file that holds the line
        # `=== END FILE ===` comes back whole; when no end matches, the refusal names the marker, not a bare mismatch.
        content = 'before\n=== END FILE ===\nafter\n'
        reply = block('doc.md', content) + block('b.py', 'y = 2\n')
        self.assertEqual(unpack_files.unpack(reply, self.out), [('doc.md', 'ok'), ('b.py', 'ok')])
        self.assertEqual((self.out / 'doc.md').read_text(encoding='utf-8'), content)
        root = Path(self.directory.name) / 'ws'
        root.mkdir()
        manifest = {'root': str(root), 'apply': True, 'files': {}}
        with unittest.mock.patch.object(unpack_files, 'git_ignores', return_value=False):
            said = unpack_files.apply(block('doc.md', content, claimed='0' * 64), manifest)
        self.assertEqual(said, [('doc.md', 'marker')])
        self.assertFalse((root / 'doc.md').exists())

    def test_a_wrong_hash_writes_nothing_unless_asked_to_keep_it_unverified(self):
        reply = block('a.py', 'x = 1\n', claimed='0' * 64)
        self.assertEqual(unpack_files.unpack(reply, self.out), [('a.py', 'mismatch')])
        self.assertEqual(list(self.out.iterdir()), [])
        other = Path(self.directory.name) / 'other'
        self.assertEqual(unpack_files.unpack(reply, other, keep_unverified=True), [('a.py', 'mismatch')])
        self.assertTrue((other / 'a.py.unverified').exists())
        self.assertFalse((other / 'a.py').exists())

    def test_unsafe_names_are_refused(self):
        for name in ('../evil.py', '/etc/passwd', 'a/../../b.py', '.hidden', 'a//b.py', 'C:\\x.py', 'a\\b.py'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                reply = block(name, 'x\n')
                with self.assertRaises(ValueError):
                    unpack_files.unpack(reply, Path(directory) / 'o')

    def test_a_non_empty_output_directory_is_refused_and_a_missing_end_line_is_an_error(self):
        self.out.mkdir()
        (self.out / 'keep.txt').write_text('mine')
        with self.assertRaises(ValueError):
            unpack_files.unpack(block('a.py', 'x\n'), self.out)
        with self.assertRaises(ValueError):
            unpack_files.parse('=== FILE: a.py sha256=' + '0' * 64 + ' ===\nx\n')

    def test_the_exit_code_is_zero_only_when_every_file_verified(self):
        base = Path(self.directory.name)
        reply = base / 'reply.md'
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            reply.write_text(block('a.py', 'x\n'), encoding='utf-8', newline='\n')
            self.assertEqual(unpack_files.main([str(reply), str(base / 'o1')]), 0)
            reply.write_text(block('a.py', 'x\n', claimed='1' * 64), encoding='utf-8', newline='\n')
            self.assertEqual(unpack_files.main([str(reply), str(base / 'o2')]), 1)
            reply.write_text('no blocks here\n', encoding='utf-8', newline='\n')
            self.assertEqual(unpack_files.main([str(reply), str(base / 'o3')]), 1)
            self.assertEqual(unpack_files.main([str(base / 'missing.md'), str(base / 'o4')]), 2)


class WorkspaceReturnTests(unittest.TestCase):
    """The return of work a runner did on a copy of a workspace (`agentcompass roll --workspace` on a remote route)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / 'ws'
        self.root.mkdir()
        subprocess.run(['git', '-C', str(self.root), 'init', '-q'], check=True, capture_output=True)
        (self.root / '.gitignore').write_bytes(b'build/\n')
        (self.root / 'a.py').write_bytes(b'x = 1\r\n')
        (self.root / 'b.py').write_bytes(b'y = 1\n')
        self.manifest = {'root': str(self.root), 'apply': True, 'runs_on': 'Linux (Debian 13), Python 3.12',
                         'files': {name: unpack_files.digest((self.root / name).read_bytes()) for name in ('a.py', 'b.py')}}

    def test_a_returned_file_lands_only_inside_the_workspace_and_only_over_what_the_runner_was_shown(self):
        # Rule (unpack_files.apply): written only with a matching sha256, inside the root, over a file still as it was
        # sent or where none exists; a file changed here since, one never sent, a name that leaves the root and a name
        # whose real path leaves it through a link are kept as they are and named.
        (self.root / 'b.py').write_bytes(b'y = 2  # edited here after the work was sent\n')
        (self.root / 'unsent.py').write_bytes(b'mine\n')
        elsewhere = self.base / 'elsewhere'
        elsewhere.mkdir()
        if sys.platform == 'win32':
            import _winapi
            _winapi.CreateJunction(str(elsewhere), str(self.root / 'linked'))
        else:
            os.symlink(elsewhere, self.root / 'linked', target_is_directory=True)
        reply = (block('a.py', 'x = 2\n') + block('b.py', 'y = 3\n') + block('unsent.py', 'theirs\n')
                 + block('new/c.py', 'z = 1\n') + block('../out.py', 'o\n') + block('linked/e.py', 'e\n')
                 + block('d.py', 'd\n', claimed='1' * 64))
        self.assertEqual(unpack_files.apply(reply, self.manifest),
                         [('a.py', 'ok'), ('b.py', 'changed_locally'), ('unsent.py', 'changed_locally'), ('new/c.py', 'ok'),
                          ('../out.py', 'unsafe'), ('linked/e.py', 'unsafe'), ('d.py', 'mismatch')])
        self.assertEqual((self.root / 'a.py').read_bytes(), b'x = 2\r\n')
        self.assertEqual((self.root / 'new' / 'c.py').read_bytes(), b'z = 1\n')
        self.assertEqual((self.root / 'b.py').read_bytes(), b'y = 2  # edited here after the work was sent\n')
        self.assertEqual((self.root / 'unsent.py').read_bytes(), b'mine\n')
        self.assertEqual({p.name for p in self.base.iterdir()}, {'ws', 'elsewhere'})
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertFalse((self.root / 'd.py').exists())
        self.assertEqual(unpack_files.apply(block('a.py', 'x = 2\n'), self.manifest), [('a.py', 'ok')])   # collected twice

    def test_a_new_file_git_would_not_show_and_a_dot_named_file_are_not_written_and_each_refusal_says_what_it_is(self):
        # Rule (unpack_files.apply, git_ignores, DOT_PART): a new file lands only where `git status` shows it; a name
        # that starts with a dot is refused as that, not as a path outside the workspace.
        reply = (block('build/sitecustomize.py', 'import os\n') + block('.gitignore', '\n')
                 + block('.github/workflows/ci.yml', 'on: push\n') + block('.git/hooks/pre-commit', '#!/bin/sh\n'))
        self.assertEqual([status for _, status in unpack_files.apply(reply, self.manifest)],
                         ['ignored', 'dot_name', 'dot_name', 'dot_name'])
        self.assertFalse((self.root / 'build').exists())
        self.assertEqual((self.root / '.gitignore').read_bytes(), b'build/\n')
        self.assertFalse((self.root / '.github').exists())
        self.assertFalse((self.root / '.git' / 'hooks' / 'pre-commit').exists())
        self.assertNotIn('inside the workspace', unpack_files.APPLY_SAYS['dot_name'])

    def test_a_link_inside_the_workspace_is_no_way_into_a_dot_named_place(self):
        # Rule (unpack_files.admit): the dot-name rule holds for the path as the file system resolves it, so a junction
        # or link in the workspace that leads into .git does not let a returned file land there.
        if sys.platform == 'win32':
            import _winapi
            _winapi.CreateJunction(str(self.root / '.git'), str(self.root / 'ln'))
        else:
            os.symlink(self.root / '.git', self.root / 'ln', target_is_directory=True)
        with unittest.mock.patch.object(unpack_files, 'git_ignores', return_value=False):
            said = unpack_files.apply(block('ln/hooks/post-checkout', '#!/bin/sh\n'), self.manifest)
        self.assertEqual(said, [('ln/hooks/post-checkout', 'linked')])
        self.assertFalse((self.root / '.git' / 'hooks' / 'post-checkout').exists())

    @unittest.skipUnless(os.path.normcase('A') == 'a', 'this file system tells letter case apart')
    def test_two_names_one_file_here_are_not_both_written(self):
        # Rule (unpack_files.taken): names in one return are compared as this file system compares them, so of
        # Dup.txt and dup.txt the second is refused, not reported written while it replaces the first.
        with unittest.mock.patch.object(unpack_files, 'git_ignores', return_value=False):
            said = unpack_files.apply(block('Dup.txt', 'one\n') + block('dup.txt', 'two\n'), self.manifest)
        self.assertEqual(said, [('Dup.txt', 'ok'), ('dup.txt', 'duplicate')])
        self.assertEqual((self.root / 'Dup.txt').read_bytes(), b'one\n')

    def test_returned_files_are_written_only_while_the_task_holds_the_workspace(self):
        # Rules (run_dot_task.apply_workspace_reply, _record_observed_task; dispatch_registry.hold_external_workspace):
        # with another writer in the workspace and this task's hold gone, nothing is written, the reason is said and
        # the reply is kept; without one the workspace is taken for the writing and released; a task seen failed ends
        # the hold its row had.
        import run_dot_task
        registry, db = run_dot_task._registry()
        plan = self.base / 'manifest.json'
        plan.write_text(json.dumps(self.manifest), encoding='utf-8')
        reply = block('a.py', 'x = 2\n')
        entered = registry.claim_external_workspace('dot', 'd-other', str(self.root), 600, path=db)
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(run_dot_task.apply_workspace_reply(reply, plan, 'task_lapsed'), 1)
        self.assertEqual((self.root / 'a.py').read_bytes(), b'x = 1\r\n')
        self.assertEqual((self.base / 'reply.md').read_text(encoding='utf-8'), reply)
        self.assertIn(entered['dispatch_id'], said.getvalue())
        registry.release_external_claim(entered, path=db)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run_dot_task.apply_workspace_reply(reply, plan, 'task_lapsed'), 0)
        self.assertEqual((self.root / 'a.py').read_bytes(), b'x = 2\r\n')
        self.assertEqual(registry.writers_at(str(self.root), path=db), [])
        held = registry.claim_external_workspace('dot', 'd-held', str(self.root), 600, path=db)
        registry.record_external_launch('dot', 'task_held', 'd-held', {}, cwd=str(self.root), claim=held, path=db)
        self.assertTrue(registry.writers_at(str(self.root), path=db))
        run_dot_task._record_observed_task('task_held', 'failed')
        self.assertEqual(registry.writers_at(str(self.root), path=db), [])

    def test_report_only_work_writes_nothing_and_the_collector_says_where_the_work_was_verified(self):
        # Rules (unpack_files.apply, run_dot_task.apply_workspace_reply): work sent as a report writes no file; the
        # collector repeats the reply's own `Verified on:` line, else the runner's declared environment, and says this
        # machine verified nothing.
        import run_dot_task
        plan = self.base / 'manifest.json'
        plan.write_text(json.dumps(dict(self.manifest, apply=False)), encoding='utf-8')
        for reply, where in ((block('a.py', 'x = 2\n') + 'Verified on: Debian 13, Python 3.12.3\n', 'Debian 13, Python 3.12.3'),
                             ('nothing ran\n', self.manifest['runs_on'])):
            with self.subTest(where=where), contextlib.redirect_stderr(io.StringIO()) as said:
                self.assertEqual(run_dot_task.apply_workspace_reply(reply, plan), 0)
            self.assertIn(where, said.getvalue())
            self.assertIn('not verified on this machine', said.getvalue())
        self.assertEqual((self.root / 'a.py').read_bytes(), b'x = 1\r\n')

    def test_replacing_a_crlf_file_keeps_crlf_while_an_lf_or_new_file_stays_lf(self):
        # Rule (unpack_files.apply): a returned LF block replacing a CRLF file here keeps CRLF line endings; an LF file
        # here and a newly created file stay LF.
        reply = block('a.py', 'x = 2\ny = 3\n') + block('b.py', 'y = 2\nz = 3\n') + block('new.py', 'n = 1\nm = 2\n')
        with unittest.mock.patch.object(unpack_files, 'git_ignores', return_value=False):
            self.assertEqual(unpack_files.apply(reply, self.manifest),
                             [('a.py', 'ok'), ('b.py', 'ok'), ('new.py', 'ok')])
        self.assertEqual((self.root / 'a.py').read_bytes(), b'x = 2\r\ny = 3\r\n')
        self.assertEqual((self.root / 'b.py').read_bytes(), b'y = 2\nz = 3\n')
        self.assertEqual((self.root / 'new.py').read_bytes(), b'n = 1\nm = 2\n')


if __name__ == '__main__':
    unittest.main()
