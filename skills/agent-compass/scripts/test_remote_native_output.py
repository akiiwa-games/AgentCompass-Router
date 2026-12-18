"""Rule tests for native `--output` atomic writing/notifications and read-only Git cwd auto-inference."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
DOT_SCRIPTS = SCRIPTS.parents[1] / 'dot-subagent' / 'scripts'
for folder in (SCRIPTS, DOT_SCRIPTS):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import gemini_task  # noqa: E402
import host_job  # noqa: E402
import host_placement  # noqa: E402
import roll  # noqa: E402
import route_judge  # noqa: E402
import run_dot_task  # noqa: E402
import scorer_client  # noqa: E402
import workspace_transfer  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, 'init')
    _git(root, 'config', 'user.email', 'test@example.com')
    _git(root, 'config', 'user.name', 'Test User')
    (root / 'README.md').write_text('hello\n', encoding='utf-8', newline='\n')
    _git(root, 'add', 'README.md')
    _git(root, 'commit', '-m', 'init')
    return root


class OutputPathValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_validates_relative_and_gitignored_tmp_paths_and_refuses_bad_targets(self):
        # Rule: relative paths resolve against cwd; `_tmp/...` is allowed; empty, directory, credential, `.git/`, and
        # system paths are refused.
        rel = host_placement.validate_output_path('_tmp/task-1/report.md', cwd=self.root)
        self.assertEqual(Path(rel), (self.root / '_tmp' / 'task-1' / 'report.md').resolve(strict=False))

        existing_dir = self.root / 'sub'
        existing_dir.mkdir()
        for bad in (
            '',
            '   ',
            str(existing_dir),
            '_tmp/dir/',
            str(self.root / '.env'),
            str(self.root / '.env.local'),
            str(self.root / '.ssh' / 'report.md'),
            str(self.root / '.git' / 'report.md'),
            str(self.root / 'secret.pem'),
            str(self.root / 'client.json'),
            r'C:\Windows\System32\report.md' if os.name == 'nt' else '/etc/report.md',
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(host_placement.InvalidOutputPath):
                    host_placement.validate_output_path(bad, cwd=self.root)

    def test_atomic_write_output_normalizes_lf_creates_parents_and_surfaces_errors(self):
        target = self.root / '_tmp' / 'nested' / 'out.md'
        written = host_placement.atomic_write_output(target, 'line1\r\nline2\rline3')
        self.assertEqual(Path(written['output_path']), target.resolve())
        raw = target.read_bytes()
        self.assertEqual(raw, b'line1\nline2\nline3')
        self.assertEqual(written['bytes_written'], len(raw))
        self.assertEqual([p.name for p in target.parent.iterdir()], ['out.md'])

        with mock.patch.object(os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                host_placement.atomic_write_output(target, 'fail')
        # No leftover temp files after failed atomic replace.
        self.assertEqual([p.name for p in target.parent.iterdir()], ['out.md'])

    def test_output_flag_never_triggers_local_only_file_transfer_workspace_or_write(self):
        args = argparse.Namespace(
            task='Research public APIs and summarize',
            brief=None,
            hours=0.2,
            task_id=None,
            workspace=None,
            local_only=None,
            file=[],
            apply_to=None,
            fast=False,
            can_wait_hours=None,
            access=None,
            output=str(self.root / '_tmp' / 'research' / 'summary.md'),
        )
        task = roll.build_task(args, args.task, 'parent-1')
        needs = task.get('needs') or {}
        self.assertFalse(needs.get('local_only'))
        self.assertFalse(needs.get('file_transfer'))
        self.assertNotIn('workspace', needs)
        self.assertNotIn('output', scorer_client.scorer_task_fields(task))
        self.assertEqual(roll.task_access(args, {'access': 'read-only'}), 'read_only')


class GeminiNativeOutputAndOneClickTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_gemini_task_launch_backgrounds_on_paseo_with_output_and_falls_back_when_job_ends_children(self):
        prompt = self.root / 'prompt.md'
        prompt.write_text('Research report\n', encoding='utf-8', newline='\n')
        out_file = self.root / '_tmp' / 'gem' / 'report.md'
        args = argparse.Namespace(title='Research', output=str(out_file), _validated_output=str(out_file))
        decision = {'decision_id': 'dec-1', 'selected_bundle': {'provider': 'gemini-app', 'account': 'gemini-app-a'}}
        task = {'task_id': 't-1', 'objective': 'Research report'}

        with mock.patch.object(gemini_task, 'state_dir', return_value=self.root / 'state'), \
             mock.patch.object(gemini_task, 'start_background', return_value=4242) as bg_start, \
             mock.patch.object(host_job, 'ends_children', return_value=False), \
             mock.patch.object(roll.registry, 'record_external_launch', return_value=None):
            res, code = roll.gemini_task_launch(
                args, {'parent_id': 'parent-1', 'parent_host': 'paseo'}, prompt, task=task, decision=decision,
            )
        self.assertEqual(code, 0)
        self.assertTrue(res['launched'])
        self.assertEqual(res['caller_action'], 'already_launched_do_not_respawn')
        self.assertEqual(res['output_path'], str(out_file))
        self.assertEqual(res['worker']['pid'], 4242)
        self.assertEqual(res['worker']['completion_notification']['status'], 'watching')
        bg_start.assert_called_once()
        facts = json.loads((Path(res['worker']['run']) / 'run.json').read_text(encoding='utf-8'))
        self.assertEqual(facts['output_path'], str(out_file.resolve(strict=False)))
        self.assertTrue(facts['notify'])

        # When host kills child processes on command return, fall back to run_next_argv while preserving output_path.
        with mock.patch.object(gemini_task, 'state_dir', return_value=self.root / 'state2'), \
             mock.patch.object(host_job, 'ends_children', return_value=True), \
             mock.patch.object(roll.registry, 'record_external_launch', return_value=None):
            res2, code2 = roll.gemini_task_launch(
                args, {'parent_id': 'parent-1', 'parent_host': 'paseo'}, prompt, task=task, decision=decision,
            )
        self.assertEqual(code2, 0)
        self.assertFalse(res2['launched'])
        self.assertEqual(res2['caller_action'], 'run_next_argv')
        self.assertEqual(res2['output_path'], str(out_file))

    def test_gemini_task_run_atomically_writes_output_notifies_parent_and_fails_loudly_on_write_error(self):
        out_file = self.root / '_tmp' / 'gem-out' / 'final.md'
        _, run_dir = gemini_task.prepare(
            'gemini-app-a', 'Do research\n', runs_dir=self.root / 'runs',
            output_path=out_file, parent_id='parent-1', notify=True, title='Research',
        )

        def fake_tool(argv, timeout, environ=None, home=None):
            out_dir = Path(argv[argv.index('--out') + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / 'response.md').write_bytes(b'Full report\r\nLine 2\r\n')
            (out_dir / 'state.json').write_text(json.dumps({
                'status': 'completed', 'final': True, 'send_started': True, 'submitted': True,
                'conversation_url': 'https://gemini.google.com/app/abcdef123456',
            }), encoding='utf-8')
            return {'status': 'completed'}, 0

        notices = []
        with mock.patch.object(gemini_task, 'missing', return_value=None), \
             mock.patch.object(gemini_task, '_tool', side_effect=fake_tool), \
             mock.patch.object(gemini_task, '_registry_note'):
            answer, code = gemini_task.run(
                run_dir, wait=60, send=lambda payload: (notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(code, gemini_task.EXIT_OK)
        self.assertTrue(answer['output_written'])
        self.assertEqual(out_file.read_bytes(), b'Full report\nLine 2\n')
        self.assertEqual(answer['output_bytes'], len(b'Full report\nLine 2\n'))
        self.assertEqual(len(notices), 1)
        self.assertIn(str(out_file.resolve()), notices[0]['text'])

        # Write failure must fail loudly (EXIT_FAILED + output_error + notice error), never silently swallow.
        _, run_dir_fail = gemini_task.prepare(
            'gemini-app-a', 'Do research\n', runs_dir=self.root / 'runs',
            output_path=self.root / '_tmp' / 'gem-fail' / 'final.md', parent_id='parent-1', notify=True, title='Fail',
        )
        fail_notices = []
        with mock.patch.object(gemini_task, 'missing', return_value=None), \
             mock.patch.object(gemini_task, '_tool', side_effect=fake_tool), \
             mock.patch.object(gemini_task, '_registry_note'), \
             mock.patch.object(host_placement, 'atomic_write_output', side_effect=OSError('permission denied')):
            ans_fail, code_fail = gemini_task.run(
                run_dir_fail, wait=60, send=lambda payload: (fail_notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(code_fail, gemini_task.EXIT_FAILED)
        self.assertFalse(ans_fail['output_written'])
        self.assertIn('permission denied', ans_fail['output_error'])
        self.assertEqual(len(fail_notices), 1)
        self.assertIn('Output write FAILED', fail_notices[0]['text'])


class DotNativeOutputAndOneClickTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_roll_dot_starts_background_watcher_on_paseo_with_output_flag(self):
        prompt = self.root / 'prompt.md'
        prompt.write_text('Research on Dot\n', encoding='utf-8', newline='\n')
        out_file = self.root / '_tmp' / 'dot' / 'report.md'
        args = argparse.Namespace(file=[], apply_to=None, title='Dot Research',
                                  output=str(out_file), _validated_output=str(out_file))
        fake_proc = mock.Mock(returncode=0, stderr='task_id=dot-task-99\n')

        with mock.patch.object(roll.subprocess, 'run', return_value=fake_proc), \
             mock.patch.object(roll, '_start_dot_watcher', return_value=(7777, self.root / 'dot.log')) as start_watch, \
             mock.patch.object(host_job, 'ends_children', return_value=False), \
             mock.patch.object(roll.registry, 'record_external_launch', return_value=None):
            res, code = roll.dot(
                args, {'parent_id': 'parent-1', 'parent_host': 'paseo'}, prompt,
                task={'task_id': 't-dot', 'objective': 'Research on Dot'},
                decision={'decision_id': 'dec-dot', 'selected_bundle': {'provider': 'dot', 'account': 'dot', 'model': 'dot'}},
            )
        self.assertEqual(code, 0)
        self.assertTrue(res['launched'])
        self.assertEqual(res['output_path'], str(out_file))
        self.assertEqual(res['worker']['completion_notification']['status'], 'watching')
        self.assertEqual(res['worker']['completion_notification']['pid'], 7777)
        self.assertIn('--output', res['continuation_argv'])
        self.assertIn(str(out_file), res['continuation_argv'])
        watch_argv = start_watch.call_args.args[0]
        self.assertIn('--output', watch_argv)
        self.assertIn('--notify-parent', watch_argv)
        self.assertIn('parent-1', watch_argv)

    def test_dot_status_command_writes_output_atomically_notifies_parent_and_fails_loudly_on_error(self):
        out_file = self.root / '_tmp' / 'dot-out' / 'reply.md'
        result_json = self.root / '_tmp' / 'dot-out' / 'result.json'
        notices = []
        with mock.patch.object(run_dot_task, 'wait_task', return_value=(run_dot_task.EXIT_OK, 'Dot reply\r\nDone\r\n')), \
             mock.patch.object(run_dot_task, '_record_completed_dispatch'):
            rc = run_dot_task.status_command(
                {'base_url': 'http://127.0.0.1:1', 'api_key': 'k'}, 'dot-1',
                wait=10.0, output=out_file, notify_parent='parent-1', notify_title='Dot Task',
                notify_result=result_json, send=lambda payload: (notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(rc, run_dot_task.EXIT_OK)
        self.assertEqual(out_file.read_bytes(), b'Dot reply\nDone\n')
        self.assertEqual(len(notices), 1)
        self.assertIn(str(out_file.resolve()), notices[0]['text'])
        saved = json.loads(result_json.read_text(encoding='utf-8'))
        self.assertTrue(saved['output_written'])
        self.assertEqual(saved['output_bytes'], len(b'Dot reply\nDone\n'))

        # Write failure surfaces EXIT_FAILED and notifies parent with failure details.
        fail_notices = []
        with mock.patch.object(run_dot_task, 'wait_task', return_value=(run_dot_task.EXIT_OK, 'Dot reply\n')), \
             mock.patch.object(run_dot_task, '_record_completed_dispatch'), \
             mock.patch.object(run_dot_task, '_atomic_write_output', side_effect=OSError('read-only fs')):
            rc_fail = run_dot_task.status_command(
                {'base_url': 'http://127.0.0.1:1', 'api_key': 'k'}, 'dot-2',
                wait=10.0, output=self.root / '_tmp' / 'dot-fail' / 'reply.md',
                notify_parent='parent-1', notify_title='Dot Fail',
                send=lambda payload: (fail_notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(rc_fail, run_dot_task.EXIT_FAILED)
        self.assertEqual(len(fail_notices), 1)
        self.assertIn('Output write FAILED', fail_notices[0]['text'])


class LocalOutputContractTests(unittest.TestCase):
    def test_local_worker_prompt_includes_output_contract_once(self):
        out_path = str(Path('D:/work/_tmp/local/report.md'))
        prompt, _ = roll.prepare_worker_prompt('Inspect module', 'parent-1', 'paseo', 'parent-1', watched=True, output_path=out_path)
        self.assertIn('## Output file (required by `--output`)', prompt)
        self.assertIn(out_path, prompt)
        # Re-wrapping for resume does not duplicate the output contract.
        resumed = roll.prepare_resume_prompt(prompt, 'parent-1', 'paseo', 'parent-1', output_path=out_path)
        self.assertEqual(resumed.count('## Output file (required by `--output`)'), 1)


class ReadonlyGitCwdInferenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_infers_readonly_git_cwd_when_no_workspace_and_no_local_only(self):
        repo = _init_git_repo(self.root / 'repo')
        args = argparse.Namespace(access=None)
        profile = {'access': 'read-only', 'local_only': False, 'needs_repo_files': True}
        task = {'objective': 'Audit this repo', 'cwd': str(repo)}

        updated_task, updated_needs, inferred = route_judge._infer_readonly_git_workspace(task, {}, profile, args)
        self.assertEqual(inferred, host_placement.canonical_dir(repo))
        self.assertIn('workspace', updated_needs)
        self.assertEqual(updated_needs['workspace']['access'], 'read-only')
        self.assertFalse(workspace_transfer.writes(updated_needs['workspace'], profile))
        self.assertIsNotNone(getattr(args, '_workspace_state', None))
        self.assertEqual(updated_task['needs']['workspace']['dir'], inferred)

    def test_does_not_infer_for_non_git_or_write_or_local_only_or_explicit_write_access(self):
        non_git = self.root / 'p4_or_plain'
        non_git.mkdir()
        repo = _init_git_repo(self.root / 'repo2')
        ro_profile = {'access': 'read-only', 'local_only': False, 'needs_repo_files': True}

        cases = [
            ('non_git_dir', {'cwd': str(non_git)}, {}, ro_profile, argparse.Namespace(access=None)),
            ('write_profile', {'cwd': str(repo)}, {}, {'access': 'write', 'local_only': False, 'needs_repo_files': True}, argparse.Namespace(access=None)),
            ('local_only_profile', {'cwd': str(repo)}, {}, {'access': 'read-only', 'local_only': True, 'needs_repo_files': True}, argparse.Namespace(access=None)),
            ('local_only_flag', {'cwd': str(repo)}, {'local_only': True}, ro_profile, argparse.Namespace(access=None)),
            ('no_repo_files', {'cwd': str(repo)}, {}, {'access': 'read-only', 'local_only': False, 'needs_repo_files': False}, argparse.Namespace(access=None)),
            ('explicit_access_write', {'cwd': str(repo)}, {}, ro_profile, argparse.Namespace(access='write')),
            ('explicit_file_transfer', {'cwd': str(repo)}, {'file_transfer': True}, ro_profile, argparse.Namespace(access=None)),
        ]
        for label, task, needs, profile, args in cases:
            with self.subTest(case=label):
                _, out_needs, inferred = route_judge._infer_readonly_git_workspace(task, dict(needs), profile, args)
                self.assertIsNone(inferred)
                self.assertNotIn('workspace', out_needs)


if __name__ == '__main__':
    unittest.main()
