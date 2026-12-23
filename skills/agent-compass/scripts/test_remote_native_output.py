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

import dispatch_flow  # noqa: E402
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
        # Real Git worktree `.git` pointer file (`is_file() == True`) must also be refused.
        repo = _init_git_repo(self.root / 'main-repo')
        wt_dir = self.root / 'wt-repo'
        _git(repo, 'worktree', 'add', '-b', 'wt-check', str(wt_dir))
        self.assertTrue((wt_dir / '.git').is_file())
        for bad in (
            '',
            '   ',
            str(existing_dir),
            '_tmp/dir/',
            str(wt_dir / '.git'),
            str(self.root / '_tmp' / '.git'),
            str(self.root / '.git-credentials'),
            str(self.root / '.docker' / 'config.json'),
            str(self.root / '.config' / 'gcloud' / 'credentials.db'),
            str(self.root / '.azure' / 'accessTokens.json'),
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

    def test_dot_atomic_write_refuses_silent_fallback_when_host_placement_unavailable(self):
        real_import = __import__

        def block_host_placement(name, *args, **kwargs):
            if name == 'host_placement':
                raise ImportError('blocked for test')
            return real_import(name, *args, **kwargs)

        with mock.patch.dict(sys.modules, {'host_placement': None}), \
             mock.patch('builtins.__import__', side_effect=block_host_placement):
            with self.assertRaises(RuntimeError):
                run_dot_task._atomic_write_output(self.root / '_tmp' / 'blocked.md', 'hello')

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
        args = argparse.Namespace(title='Research', output=str(out_file), _validated_output=str(out_file),
                                  parent_id='parent-1')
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

        # Repeated run() must not overwrite user edits to --output and must not re-send an already-delivered notice.
        out_file.write_bytes(b'User edited report\n')
        with mock.patch.object(gemini_task, 'missing', return_value=None), \
             mock.patch.object(gemini_task, '_tool', side_effect=AssertionError('must not re-run tool')), \
             mock.patch.object(gemini_task, '_registry_note'):
            answer2, code2 = gemini_task.run(
                run_dir, wait=60, send=lambda payload: (notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(code2, gemini_task.EXIT_OK)
        self.assertTrue(answer2.get('output_already_written'))
        self.assertEqual(out_file.read_bytes(), b'User edited report\n')
        self.assertEqual(len(notices), 1)

        # Write failure must fail loudly (EXIT_FAILED + status=output_write_failed + failed registry settle + distinct notice key).
        _, run_dir_fail = gemini_task.prepare(
            'gemini-app-a', 'Do research\n', runs_dir=self.root / 'runs',
            output_path=self.root / '_tmp' / 'gem-fail' / 'final.md', parent_id='parent-1', notify=True, title='Fail',
        )
        fail_notices = []
        reg_calls = []
        with mock.patch.object(gemini_task, 'missing', return_value=None), \
             mock.patch.object(gemini_task, '_tool', side_effect=fake_tool), \
             mock.patch.object(gemini_task, '_registry_note', side_effect=lambda *a: reg_calls.append(a)), \
             mock.patch.object(host_placement, 'atomic_write_output', side_effect=OSError('permission denied')):
            ans_fail, code_fail = gemini_task.run(
                run_dir_fail, wait=60, send=lambda payload: (fail_notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(code_fail, gemini_task.EXIT_FAILED)
        self.assertEqual(ans_fail['status'], 'output_write_failed')
        self.assertEqual(ans_fail['remote_status'], 'completed')
        self.assertEqual(ans_fail['delivery_status'], 'output_write_failed')
        self.assertFalse(ans_fail['output_written'])
        self.assertIn('permission denied', ans_fail['output_error'])
        self.assertEqual(reg_calls[-1][0], 'failed')
        self.assertEqual(len(fail_notices), 1)
        self.assertIn('Output write FAILED', fail_notices[0]['text'])

        # Retrying once write succeeds uses a distinct message_id and writes the file.
        retry_notices = []
        with mock.patch.object(gemini_task, 'missing', return_value=None), \
             mock.patch.object(gemini_task, '_registry_note'):
            ans_ok, code_ok = gemini_task.run(
                run_dir_fail, wait=60, send=lambda payload: (retry_notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(code_ok, gemini_task.EXIT_OK)
        self.assertEqual(ans_ok['status'], 'completed')
        self.assertEqual(len(retry_notices), 1)
        self.assertNotEqual(retry_notices[0]['message_id'], fail_notices[0]['message_id'])

    def test_gemini_notice_recovery_sets_check_first_and_background_startup_rejects_early_exit(self):
        _, run_dir = gemini_task.prepare(
            'gemini-app-a', 'Do research\n', runs_dir=self.root / 'runs',
            parent_id='parent-1', notify=True, title='Recover',
        )
        facts = json.loads((run_dir / 'run.json').read_text(encoding='utf-8'))
        answer = {'status': 'completed', 'delivery_status': 'completed', 'attempt': 'attempt-1'}
        seen = []
        with mock.patch.object(dispatch_flow, 'NOTICE_RETRY_SECONDS', ()), \
                mock.patch.object(dispatch_flow, 'NOTICE_RESEND_SECONDS', ()):
            r1 = gemini_task._deliver_notice(
                facts, answer, run_dir, send=lambda p: (seen.append(p), {'sent': False, 'error': 'timeout'})[1],
            )
            self.assertFalse(r1['sent'])
            self.assertFalse(seen[0].get('check_first', False))
            r2 = gemini_task._deliver_notice(
                facts, answer, run_dir, send=lambda p: (seen.append(p), {'sent': True})[1],
            )
            self.assertTrue(r2['sent'])
            self.assertTrue(seen[1].get('check_first'))

        dead = mock.Mock(pid=999, poll=mock.Mock(return_value=2), returncode=2)
        with mock.patch.object(gemini_task.subprocess, 'Popen', return_value=dead):
            with self.assertRaises(OSError):
                gemini_task.start_background(['python', '-c', ''], run_dir)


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
        args = argparse.Namespace(file=[], apply_to=None, title='---Heading Title', parent_id='parent-1',
                                  output=str(out_file), _validated_output=str(out_file))
        fake_proc = mock.Mock(returncode=0, stdout='', stderr='task_id=dot-task-99\n')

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
        # Leading-dash title is passed safely with `--notify-title=<val>` so argparse never exits 2.
        self.assertIn('--notify-title=---Heading Title', watch_argv)

    def test_a_dot_task_of_a_session_paseo_does_not_have_promises_no_notification(self):
        # Rule (roll.has_paseo_parent): a terminal session is known by its harness's id only, so no notice reaches it;
        # the answer hands it a command that waits for the task instead.
        prompt = self.root / 'prompt.md'
        prompt.write_text('Research\n', encoding='utf-8', newline='\n')
        # Not named, named by the caller as its own session id, or as the id made up for a session without one.
        for given, env in ((None, {'CLAUDE_CODE_SESSION_ID': 'claude-session'}),
                           ('claude-session', {'CLAUDE_CODE_SESSION_ID': 'claude-session'}),
                           (f'claude-session-{os.getppid()}', {'CLAUDECODE': '1', 'CLAUDE_CONFIG_DIR': str(self.root)})):
            with self.subTest(given=given):
                self._dot_without_callback(prompt, given, env)

    def _dot_without_callback(self, prompt, given, env):
        args = argparse.Namespace(file=[], apply_to=None, title='T', output=None, parent_id=given)
        fake_proc = mock.Mock(returncode=0, stdout='', stderr='task_id=dot-task-98\n')
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(roll.subprocess, 'run', return_value=fake_proc), \
             mock.patch.object(roll, '_start_dot_watcher') as start_watch, \
             mock.patch.object(host_job, 'ends_children', return_value=False):
            res, code = roll.dot(args, {'parent_id': 'claude-session', 'parent_host': 'paseo'}, prompt)
        self.assertEqual((code, res['launched']), (0, True))
        start_watch.assert_not_called()
        self.assertNotIn('completion_notification', res['worker'])
        self.assertIn('continuation_argv', res['next'])
        argv = res['continuation_argv']
        self.assertEqual(argv[argv.index('--wait') + 1], str(roll.DOT_WATCH_SECONDS))

    def test_roll_dot_sync_reply_without_task_id_writes_output_atomically_and_rejects_empty(self):
        prompt = self.root / 'prompt.md'
        prompt.write_text('Sync query\n', encoding='utf-8', newline='\n')
        out_file = self.root / '_tmp' / 'dot-sync' / 'reply.md'
        args = argparse.Namespace(file=[], apply_to=None, title='Sync',
                                  output=str(out_file), _validated_output=str(out_file))
        fake_sync = mock.Mock(returncode=0, stdout='Sync answer\r\nLine 2\r\n', stderr='')
        with mock.patch.object(roll.subprocess, 'run', return_value=fake_sync):
            res, code = roll.dot(args, {'parent_id': 'parent-1', 'parent_host': 'paseo'}, prompt)
        self.assertEqual(code, 0)
        self.assertTrue(res['output_written'])
        self.assertEqual(out_file.read_bytes(), b'Sync answer\nLine 2\n')

        fake_empty = mock.Mock(returncode=0, stdout='', stderr='')
        with mock.patch.object(roll.subprocess, 'run', return_value=fake_empty):
            res_empty, code_empty = roll.dot(args, {'parent_id': 'parent-1', 'parent_host': 'paseo'}, prompt)
        self.assertEqual(code_empty, 1)
        self.assertEqual(res_empty['error'], 'dot_empty_sync_reply')

    def test_dot_sync_output_requires_acceptance_of_the_workspace_reply(self):
        ws = _init_git_repo(self.root / 'repo')
        transfer = dict(repo='owner/transfer', files=1, bytes=6, left_out={}, workflows={})
        state = workspace_transfer.read(str(ws), probe=lambda _: False, reach=lambda *a: transfer)
        tree = _git(ws, 'rev-parse', 'HEAD^{tree}')
        pushed = dict(transfer, tree=tree, branch='agentcompass/job', commit=state['commit'], parts=[])
        remote = dict(state=state, writing=False, label='Dot', chosen=dict(mode='transfer', form='archive'),
                      abilities={'transfer_repository': {'reads_by': 'connector'}})
        prompt = self.root / 'prompt.md'
        prompt.write_bytes(b'Review')
        target = self.root / 'report.md'
        target.write_bytes(b'previous report')
        args = argparse.Namespace(file=[], apply_to=None, output=str(target))
        proc = subprocess.CompletedProcess([], 0, 'unverified reply', '')
        with mock.patch.object(roll, 'WORKSPACE_TRANSFERS_DIR', self.root / 'plans'), \
                mock.patch.object(roll.transfer_repo, 'push', return_value=pushed), \
                mock.patch.object(roll.transfer_repo, 'collected') as collected, \
                mock.patch.object(roll.subprocess, 'run', return_value=proc), \
                mock.patch.object(host_placement, 'atomic_write_output', wraps=host_placement.atomic_write_output) as write:
            rejected, code = roll.dot(args, {}, prompt, remote=remote)
            write.assert_not_called()
            self.assertEqual(target.read_bytes(), b'previous report')
            self.assertEqual((roll.status_of(rejected, code), code, rejected['output_written']), ('error', 1, False))
            diagnostic = Path(rejected['remote_workspace']['manifest']).with_name('reply.md')
            self.assertEqual(diagnostic.read_text(encoding='utf-8'), proc.stdout)
            self.assertNotIn(proc.stdout, json.dumps(rejected))
            with self.subTest('wrong tree without --output'):
                collected.reset_mock()
                rejected, code = roll.dot(argparse.Namespace(file=[], apply_to=None), {}, prompt, remote=remote)
                self.assertEqual((roll.status_of(rejected, code), code, rejected['worker']['reply']), ('error', 1, None))
                collected.assert_called_once()
            with self.subTest('empty reply still ends the transfer'):
                collected.reset_mock()
                proc.stdout = ''
                empty, code = roll.dot(args, {}, prompt, remote=remote)
                self.assertEqual((roll.status_of(empty, code), code, empty['worker']['reply']), ('error', 1, None))
                collected.assert_called_once()
            write.assert_not_called()
            proc.stdout = f'Accepted report: {tree}'
            accepted, code = roll.dot(args, {}, prompt, remote=remote)
            self.assertEqual((code, accepted['output_written'], write.call_count), (0, True, 1))
            self.assertEqual(target.read_text(encoding='utf-8'), proc.stdout)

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

        # Write failure without manifest settles registry as failed and notifies parent with output_write_failed.
        fail_notices = []
        failed_settled = []
        with mock.patch.object(run_dot_task, 'wait_task', return_value=(run_dot_task.EXIT_OK, 'Dot reply\n')), \
             mock.patch.object(run_dot_task, '_record_failed_dispatch', side_effect=lambda tid, note: failed_settled.append((tid, note))), \
             mock.patch.object(run_dot_task, '_atomic_write_output', side_effect=OSError('read-only fs')):
            rc_fail = run_dot_task.status_command(
                {'base_url': 'http://127.0.0.1:1', 'api_key': 'k'}, 'dot-2',
                wait=10.0, output=self.root / '_tmp' / 'dot-fail' / 'reply.md',
                notify_parent='parent-1', notify_title='Dot Fail',
                send=lambda payload: (fail_notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(rc_fail, run_dot_task.EXIT_FAILED)
        self.assertEqual(failed_settled, [('dot-2', 'dot_output_write_failed')])
        self.assertEqual(len(fail_notices), 1)
        self.assertIn('status=output_write_failed', fail_notices[0]['text'])
        self.assertIn('Output write FAILED', fail_notices[0]['text'])

        # wait_task exception and timeout both notify parent (never silent exit).
        err_notices = []
        with mock.patch.object(run_dot_task, 'wait_task', side_effect=RuntimeError('socket reset')):
            rc_err = run_dot_task.status_command(
                {'base_url': 'http://127.0.0.1:1', 'api_key': 'k'}, 'dot-3',
                wait=10.0, notify_parent='parent-1', notify_title='Dot Err',
                send=lambda payload: (err_notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(rc_err, run_dot_task.EXIT_FAILED)
        self.assertEqual(len(err_notices), 1)
        self.assertIn('status=watcher_error', err_notices[0]['text'])

        timeout_notices = []
        timeout_res = self.root / '_tmp' / 'dot-timeout' / 'result.json'
        with mock.patch.object(run_dot_task, 'wait_task', return_value=(run_dot_task.EXIT_PENDING, 'still running')):
            rc_to = run_dot_task.status_command(
                {'base_url': 'http://127.0.0.1:1', 'api_key': 'k'}, 'dot-4',
                wait=10.0, notify_parent='parent-1', notify_title='Dot Timeout',
                notify_result=timeout_res, send=lambda payload: (timeout_notices.append(payload), {'sent': True})[1],
            )
        self.assertEqual(rc_to, run_dot_task.EXIT_PENDING)
        self.assertEqual(len(timeout_notices), 1)
        self.assertIn('status=timeout_or_pending', timeout_notices[0]['text'])
        self.assertTrue(json.loads(timeout_res.read_text(encoding='utf-8')).get('recoverable'))

    def test_unsupported_output_routes_do_not_silently_echo_output_path(self):
        prompt = self.root / 'prompt.md'
        prompt.write_text('Research\n', encoding='utf-8', newline='\n')
        out_file = str(self.root / '_tmp' / 'unsupported.md')
        args = argparse.Namespace(brief=None, file=[], apply_to=None, local_only=None, workspace=None,
                                  output=out_file, _validated_output=out_file)
        bundle = {'provider': 'grok-bot', 'account': 'grok-bot', 'model': 'grok-bot', 'bundle_id': 'grok_bot'}
        decision = {'decision_id': 'dec-gb-1', 'selected_bundle': bundle, 'task_profile': {}}
        import run_grok_bot
        fake_receipt = {'task_id': 'gb-1', 'state': 'completed', 'delivery': 'accepted', 'reply': 'done'}
        with mock.patch.object(run_grok_bot, 'submit', return_value=fake_receipt), \
                mock.patch.object(roll.registry, 'record_external_launch'):
            res, code = roll.grok_bot(args, {'parent_id': 'p1', 'output_path': out_file}, prompt,
                                      {'task_id': 'gb-task-1'}, bundle, decision=decision)
        self.assertEqual(code, 0)
        self.assertNotIn('output_path', res)
        self.assertTrue(res.get('output_unsupported'))
        self.assertTrue(any('not supported by grok-bot' in w for w in res.get('warnings', [])))


class LocalOutputContractTests(unittest.TestCase):
    def test_resume_replaces_the_previous_output_and_references(self):
        for old in ({'output_path': 'old.md'}, {'ref_workspaces': ['old-repo']}):
            prompt = roll.prepare_resume_prompt('body', 'p', **old)
            again = roll.prepare_resume_prompt(prompt, 'p', output_path='new.md', ref_workspaces=['new-repo'])
            self.assertEqual(again, roll.prepare_resume_prompt('body', 'p', output_path='new.md', ref_workspaces=['new-repo']))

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
        args = argparse.Namespace(stage='roll', access=None)
        profile = {'access': 'read-only', 'local_only': False, 'needs_repo_files': True}
        task = {'objective': 'Audit this repo', 'cwd': str(repo)}

        updated_task, updated_needs, inferred = route_judge._infer_readonly_git_workspace(task, {}, profile, args)
        self.assertEqual(inferred, host_placement.canonical_dir(repo))
        self.assertIn('workspace', updated_needs)
        self.assertEqual(updated_needs['workspace']['access'], 'read-only')
        self.assertFalse(workspace_transfer.writes(updated_needs['workspace'], profile))
        self.assertIsNotNone(getattr(args, '_workspace_state', None))
        self.assertEqual(updated_task['needs']['workspace']['dir'], inferred)

    def test_does_not_infer_for_non_git_p4_plan_stage_write_or_local_only(self):
        non_git = self.root / 'p4_or_plain'
        non_git.mkdir()
        repo = _init_git_repo(self.root / 'repo2')
        p4_git = _init_git_repo(self.root / 'p4_git')
        (p4_git / '.p4config').write_text('P4CLIENT=demo\n', encoding='utf-8', newline='\n')
        ro_profile = {'access': 'read-only', 'local_only': False, 'needs_repo_files': True}

        cases = [
            ('non_git_dir', {'cwd': str(non_git)}, {}, ro_profile, argparse.Namespace(stage='roll', access=None)),
            ('p4_coexisting_git', {'cwd': str(p4_git)}, {}, ro_profile, argparse.Namespace(stage='roll', access=None)),
            ('standalone_plan_stage', {'cwd': str(repo)}, {}, ro_profile, argparse.Namespace(stage='plan', access=None)),
            ('write_profile', {'cwd': str(repo)}, {}, {'access': 'write', 'local_only': False, 'needs_repo_files': True}, argparse.Namespace(stage='roll', access=None)),
            ('local_only_profile', {'cwd': str(repo)}, {}, {'access': 'read-only', 'local_only': True, 'needs_repo_files': True}, argparse.Namespace(stage='roll', access=None)),
            ('local_only_flag', {'cwd': str(repo)}, {'local_only': True}, ro_profile, argparse.Namespace(stage='roll', access=None)),
            ('no_repo_files', {'cwd': str(repo)}, {}, {'access': 'read-only', 'local_only': False, 'needs_repo_files': False}, argparse.Namespace(stage='roll', access=None)),
            ('explicit_access_write', {'cwd': str(repo)}, {}, ro_profile, argparse.Namespace(stage='roll', access='write')),
            ('explicit_file_transfer', {'cwd': str(repo)}, {'file_transfer': True}, ro_profile, argparse.Namespace(stage='roll', access=None)),
        ]
        for label, task, needs, profile, args in cases:
            with self.subTest(case=label):
                _, out_needs, inferred = route_judge._infer_readonly_git_workspace(task, dict(needs), profile, args)
                self.assertIsNone(inferred)
                self.assertNotIn('workspace', out_needs)

        # _replan_args preserves `--access write` across quota rereads.
        replanned = roll._replan_args(argparse.Namespace(access='write', score_timeout=30, usage_cache=None, keep_whole=None))
        self.assertEqual(replanned.access, 'write')
        self.assertEqual(replanned.stage, 'roll')

    def test_paseo_parent_not_found_cli_fallback_preserves_output_contract(self):
        with tempfile.TemporaryDirectory() as td:
            out_file = (Path(td) / '_tmp' / 'fallback-report.md').resolve()
            captured = {}

            def fake_cli(args, cli_out, bundle, cli_text):
                captured['cli_text'] = cli_text
                captured['cli_out'] = cli_out
                return dict(cli_out, launched=True, dispatch_mode='cli'), 0

            args = argparse.Namespace(
                workspace=None,
                access='read-only',
                resume=None,
                new_worker=False,
                _exclude_agents=None,
                usage_cache=None,
                title='Fallback test',
                _validated_output=str(out_file),
            )
            decision = {
                'decision_id': 'dec_fallback_1',
                'selected_bundle': {'provider': 'codex', 'model': 'gpt-5.3-codex', 'bundle_id': 'codex/gpt-5.3-codex'},
                'task_profile': {'access': 'read-only', 'local_only': False},
            }
            task = {'objective': 'Check fallback', 'profile': {'access': 'read-only'}}
            base_out = {'parent_host': 'paseo', 'parent_address': 'parent_missing', 'assumptions': [], 'warnings': []}
            env_clean = {k: v for k, v in os.environ.items() if k != 'PASEO_AGENT_ID'}
            with (
                mock.patch.dict(os.environ, env_clean, clear=True),
                mock.patch.object(roll.dispatch_flow, 'reconcile'),
                mock.patch.object(roll.registry, 'reusable_workers', return_value=[]),
                mock.patch.object(roll.registry, 'prepare', return_value={'dispatch_id': 'disp_paseo_1'}),
                mock.patch.object(roll.dispatch_flow, 'launch', return_value={'state': 'failed', 'error': 'parent_agent_not_found'}),
                mock.patch.object(roll.registry, 'record_host_claim', return_value={'dispatch_id': 'disp_cli_1'}),
                mock.patch.object(roll.registry, 'supersede_preflight'),
                mock.patch.object(roll, 'settle_claim'),
                mock.patch.object(roll, 'cli', side_effect=fake_cli),
            ):
                res, code = roll.paseo(args, base_out, decision, task, 'Original brief', 'parent_missing', {}, judge=object())

            self.assertEqual(code, 0)
            self.assertTrue(res.get('launched'))
            self.assertIn('## Output file (required by `--output`)', captured['cli_text'])
            self.assertIn(str(out_file), captured['cli_text'])


if __name__ == '__main__':
    unittest.main()
