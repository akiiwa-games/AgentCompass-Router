"""The Gemini Task route (gemini_task), one test per rule: the tool is found at run time, never configured in tracked code;
a usage card without a percentage is no reading; a sent prompt is never sent again, nor one whose runner was killed;
the runner's bridge is released when this side times it out; a status that needs the owner reaches the parent as an
owner action; `limit_reached` latches the account until its reset; a completed run says where it ran; a reply whose files
did not verify is read again from the conversation; a stopped bridge keeps the last reading and the account routable.
No test says which route wins.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import subprocess

import account_state
import dispatch_registry
import gemini_task
import host_placement
import quota_exhaustion
import usage_core
from router_test_support import isolated_router_state


def setUpModule():
    isolated_router_state(unittest.addModuleCleanup, policy=False)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='gemini-task-'))
        self.addCleanup(__import__('shutil').rmtree, self.root, True)
        self.tool = self.root / 'tool'
        self.tool.mkdir()
        (self.tool / 'gemini_app.py').write_text('', encoding='utf-8')
        self.env = {gemini_task.TOOL_ENV: str(self.tool), gemini_task.PYTHON_ENV: 'python', 'PATH': ''}

    def prepared(self, manifest=None):
        _, run_dir = gemini_task.prepare('gemini-app-a', 'do it\n', manifest=manifest, runs_on='Linux',
                                         runs_dir=self.root / 'runs')
        return run_dir

    def fake_tool(self, state, calls, response=None, killed=False):
        """The tool as `run` sees it: each run or collect writes `state` (and a response) into its --out folder; `killed`
        times the run out after its first write, as a tool killed mid-run leaves it."""
        def tool(args, timeout, environ=None, home=None):
            calls.append(args[0])
            if args[0] == 'release':
                return {'status': 'released'}, 0
            out = Path(args[args.index('--out') + 1])
            out.mkdir(parents=True, exist_ok=True)
            (out / 'state.json').write_text(json.dumps(state), encoding='utf-8')
            if response is not None:
                (out / 'response.md').write_text(response, encoding='utf-8')
            if killed:
                raise subprocess.TimeoutExpired(args, timeout)
            return {'status': state.get('status')}, 0
        return tool


class TheToolIsFoundAtRunTime(Base):
    def test_an_installed_skill_names_the_tool_and_without_one_the_reason_says_what_to_do(self):
        # Rule (gemini_task.tool_dir, missing): the tool is the folder an installed gemini-web skill sits in; without
        # one (and without GEMINI_WEB_DIR) the route is missing, with a reason naming both ways to provide it.
        home = self.root / 'home'
        why = gemini_task.missing(home, {'PATH': ''})
        self.assertIn(gemini_task.TOOL_ENV, why)
        tool = home / '.claude'                     # a skill folder <tool>/skills/gemini-web, as a link resolves it
        (tool / 'skills' / 'gemini-web').mkdir(parents=True)
        (tool / 'skills' / 'gemini-web' / 'SKILL.md').write_text('x', encoding='utf-8')
        (tool / 'gemini_app.py').write_text('', encoding='utf-8')
        self.assertEqual(gemini_task.tool_dir(home, {'PATH': ''}), tool.resolve())
        self.assertIsNone(gemini_task.missing(home, {'PATH': '', gemini_task.PYTHON_ENV: 'python'}))


class UsageCards(Base):
    def test_a_card_without_a_percentage_is_left_out_never_read_as_zero(self):
        # Rule (gemini_task.usage_windows): only a card with a percentage is a window reading.
        plan, windows = gemini_task.usage_windows({'plan': 'ULTRA', 'windows': {
            'current-usage': {'percent_used': 12, 'resets_at': '2026-12-07T19:37:00+08:00'},
            'weekly-usage': {'percent_used': None}}})
        self.assertEqual(plan, 'ULTRA')
        self.assertEqual([(w['id'], w['used_pct']) for w in windows], [('current', 12.0)])


class ASentPromptIsNeverSentAgain(Base):
    def test_a_submitted_attempt_is_only_collected(self):
        # Rule (gemini_task.run): once an attempt says submitted, running the command again collects it by its
        # conversation's address and never starts a new run; without an address it says not to resend.
        run_dir = self.prepared()
        calls = []
        pending = {'status': 'timeout_or_pending', 'submitted': True,
                   'conversation_url': 'https://gemini.google.com/app/0123456789abcdef'}
        with patch.object(gemini_task, '_tool', self.fake_tool(pending, calls)):
            first, code = gemini_task.run(run_dir, wait=1, environ=self.env)
            self.assertEqual(code, gemini_task.EXIT_PENDING)
            gemini_task.run(run_dir, wait=1, environ=self.env)
        self.assertEqual(calls, ['run', 'collect'])
        self.assertTrue(first['do_not_resend'])
        (run_dir / 'attempt-1' / 'state.json').write_text(json.dumps(dict(pending, conversation_url=None)), encoding='utf-8')
        with patch.object(gemini_task, '_tool', self.fake_tool(pending, calls)):
            answer, _ = gemini_task.run(run_dir, wait=1, environ=self.env)
        self.assertEqual(calls, ['run', 'collect'])
        self.assertTrue(answer['do_not_resend'])

    def test_a_task_run_requests_the_neon_mode(self):
        # Rule (gemini_task.run, accounts.json same_model['gemini-task']): every Task send explicitly passes
        # --model Neon so the Gemini app switches from its default Hydrogen picker to 4 Neon.
        run_dir = self.prepared()
        seen_args = []
        base_tool = self.fake_tool({'status': 'timeout_or_pending', 'submitted': True}, [])

        def capture(args, *rest, **kw):
            seen_args.append(list(args))
            return base_tool(args, *rest, **kw)

        with patch.object(gemini_task, '_tool', capture):
            gemini_task.run(run_dir, wait=1, environ=self.env)
        self.assertEqual(len(seen_args), 1)
        args = seen_args[0]
        self.assertEqual(args[:2], ['run', '--task'])
        self.assertIn('--model', args)
        self.assertEqual(args[args.index('--model') + 1], 'Neon')


    def test_an_attempt_whose_runner_was_killed_is_never_sent_again_and_its_bridge_is_released(self):
        # Rules (gemini_task.run, not_sent): only an attempt that ended by itself before sending may be followed by a
        # send; a runner this side timed out has its bridge released (the tool's `release`).
        run_dir = self.prepared()
        calls = []
        with patch.object(gemini_task, '_tool', self.fake_tool({'status': 'launching_browser', 'submitted': False},
                                                               calls, killed=True)):
            first, code = gemini_task.run(run_dir, wait=1, environ=self.env)
            again, _ = gemini_task.run(run_dir, wait=1, environ=self.env)
        self.assertEqual(calls, ['run', 'release'])
        self.assertEqual(code, gemini_task.EXIT_PENDING)
        self.assertTrue(first['do_not_resend'] and again['do_not_resend'])
        self.assertEqual([p.name for p in run_dir.glob('attempt-*')], ['attempt-1'])

    def test_a_reply_whose_files_did_not_verify_is_read_again_from_the_conversation(self):
        # Rule (gemini_task.run): the same command reads a completed answer again (`collect --again`), never resends.
        manifest = self.root / 'manifest.json'
        manifest.write_text(json.dumps({'root': str(self.root), 'apply': False, 'files': {},
                                        'transfer': {'form': 'import', 'tree': 'a' * 40}}), encoding='utf-8')
        output = self.root / 'report.md'
        output.write_bytes(b'previous')
        run_id, run_dir = gemini_task.prepare('gemini-app-a', 'review', manifest=manifest, runs_dir=self.root / 'runs',
                                              output_path=output, parent_id='parent', notify=True)
        dispatch_registry.record_external_launch(gemini_task.SURFACE, run_id, run_id, {})
        done = {'status': 'completed', 'submitted': True, 'send_started': True, 'final': True,
                'conversation_url': 'https://gemini.google.com/app/0123456789abcdef'}
        calls, notices = [], []
        bad, good = ('TRANSFER TREE ' + digit * 40 for digit in 'ba')

        def collect(reply):
            with patch.object(gemini_task, '_tool', side_effect=self.fake_tool(done, calls, reply)) as tool:
                answer, code = gemini_task.run(run_dir, wait=1, environ=self.env,
                                               send=lambda p: notices.append(p['text']) or {'sent': True})
                if reply == good:
                    self.assertIn('--again', tool.call_args.args[0])
                return answer, code

        with patch.object(host_placement, 'atomic_write_output', wraps=host_placement.atomic_write_output) as write:
            answer, code = collect(bad)
            self.assertEqual(code, gemini_task.EXIT_FAILED)
            write.assert_not_called()
            self.assertEqual(output.read_bytes(), b'previous')
            self.assertEqual(Path(answer['response_file']).read_text(encoding='utf-8'), bad)
            self.assertEqual(answer['remote_status'], 'completed')
            self.assertEqual(answer['status'], 'apply_failed')
            self.assertEqual(answer['delivery_status'], 'apply_failed')
            self.assertIn('status=apply_failed', notices[0].splitlines()[0])
            row = next(r for r in dispatch_registry.read_dispatches() if r['external_task_id'] == run_id)
            self.assertEqual(row['state'], 'failed')
            self.assertEqual(collect(good)[1], gemini_task.EXIT_OK)
            write.assert_called_once()
        self.assertEqual(calls, ['run', 'collect'])
        self.assertEqual(output.read_text(encoding='utf-8'), good)
        self.assertIn('status=completed', notices[1].splitlines()[0])

    def test_blocked_needs_input_reply_reports_blocked_status_and_cleans_transfer(self):
        # Rule (gemini_task.run, _notice_text): a remote worker (read-only or writing) that explicitly replies
        # `BLOCKED / needs_input` before unpacking reports `blocked_needs_input` (with reason summary in the notice,
        # no `--output` or workspace written, and transfer cleaned); writing replies never say "Read-only remote
        # worker"; a writing reply with a mismatched `TRANSFER TREE` stays `apply_failed`.
        done = {'status': 'completed', 'submitted': True, 'send_started': True, 'final': True,
                'conversation_url': 'https://gemini.google.com/app/0123456789abcdef'}
        blocked_reply = 'BLOCKED / needs_input\n\nMissing out-of-repo baseline diff.\n'
        wrong_tree_reply = f"BLOCKED / needs_input\nTRANSFER TREE {'b' * 40}\n"
        for label, apply_flag, reply, expected_status, expected_note in (
            ('readonly', False, blocked_reply, 'blocked_needs_input', 'gemini_task_blocked_needs_input'),
            ('write', True, blocked_reply, 'blocked_needs_input', 'gemini_task_blocked_needs_input'),
            ('write_wrong_tree', True, wrong_tree_reply, 'apply_failed', 'gemini_task_apply_failed'),
        ):
            with self.subTest(case=label):
                case_dir = self.root / f'case-{label}'
                case_dir.mkdir()
                manifest = case_dir / 'manifest.json'
                manifest.write_text(json.dumps({
                    'root': str(case_dir), 'apply': apply_flag, 'files': {},
                    'transfer': {'form': 'import', 'tree': 'a' * 40},
                }), encoding='utf-8', newline='\n')
                output = case_dir / 'report.md'
                output.write_bytes(b'previous')
                run_id, run_dir = gemini_task.prepare(
                    'gemini-app-a', 'review', manifest=manifest, runs_dir=case_dir / 'runs',
                    output_path=output, parent_id='parent', notify=True,
                )
                dispatch_registry.record_external_launch(gemini_task.SURFACE, run_id, run_id, {})
                notices = []
                with patch.object(gemini_task, '_tool', side_effect=self.fake_tool(done, [], reply)), \
                        patch.object(gemini_task, '_settle_transfer') as settled, \
                        patch.object(host_placement, 'atomic_write_output', wraps=host_placement.atomic_write_output) as write:
                    answer, code = gemini_task.run(
                        run_dir, wait=1, environ=self.env,
                        send=lambda p: notices.append(p['text']) or {'sent': True},
                    )
                self.assertEqual(code, gemini_task.EXIT_FAILED)
                write.assert_not_called()
                self.assertEqual(output.read_bytes(), b'previous')
                settled.assert_called_once()
                self.assertEqual(answer['status'], expected_status)
                self.assertEqual(answer['delivery_status'], expected_status)
                self.assertIn(f'status={expected_status}', notices[0].splitlines()[0])
                if expected_status == 'blocked_needs_input':
                    self.assertIn('Missing out-of-repo baseline diff.', notices[0])
                if apply_flag and expected_status == 'blocked_needs_input':
                    self.assertNotIn('Read-only remote worker', answer['files'])
                    self.assertNotIn('Read-only remote worker', answer['next'])
                    self.assertNotIn('Read-only remote worker', notices[0])
                    self.assertIn('nothing was written to the workspace', answer['files'])
                    self.assertIn('--local-only', answer['next'])
                elif not apply_flag:
                    self.assertIn('Read-only remote worker', answer['files'])
                row = next(r for r in dispatch_registry.read_dispatches() if r['external_task_id'] == run_id)
                self.assertEqual(row['state'], 'failed')
                self.assertEqual(row['events'][-1]['reason'], expected_note)

    def test_a_collect_that_could_not_run_says_so_instead_of_rereading_the_old_state(self):
        # Rule (gemini_task.run): when `collect` does not start or exits without a JSON answer, the call fails saying so
        # (never re-reading the old state as still pending) and keeps `do_not_resend`.
        run_dir = self.prepared()
        pending = {'status': 'timeout_or_pending', 'submitted': True,
                   'conversation_url': 'https://gemini.google.com/app/0123456789abcdef'}
        with patch.object(gemini_task, '_tool', self.fake_tool(pending, [])):
            self.assertEqual(gemini_task.run(run_dir, wait=1, environ=self.env)[1], gemini_task.EXIT_PENDING)
        for failure in (FileNotFoundError('python'), subprocess.CompletedProcess([], 1, stdout='Traceback', stderr='')):
            with self.subTest(failure=type(failure).__name__), \
                    patch('gemini_task.subprocess.run', side_effect=[failure]), \
                    patch.object(gemini_task, '_registry_note') as noted:
                answer, code = gemini_task.run(run_dir, wait=1, environ=self.env)
            self.assertEqual(code, gemini_task.EXIT_FAILED)
            self.assertNotEqual(answer['status'], 'timeout_or_pending')
            self.assertTrue(answer['do_not_resend'])
            self.assertFalse(noted.called)


class OwnerStatusesReachTheParent(Base):
    def test_each_owner_status_is_an_owner_action_not_a_failure_to_retry(self):
        # Rule (gemini_task.run, OWNER_ACTIONS): a status only the owner can clear exits EXIT_OWNER with what to do.
        for status in gemini_task.OWNER_ACTIONS:
            with self.subTest(status=status):
                calls = []
                with patch.object(gemini_task, '_tool', self.fake_tool({'status': status}, calls)):
                    answer, code = gemini_task.run(self.prepared(), wait=1, environ=self.env)
                self.assertEqual(code, gemini_task.EXIT_OWNER)
                self.assertTrue(answer['owner_action'])
                self.assertIn('not a retry', answer['next'])


class TheLimitLatches(Base):
    def test_limit_reached_latches_the_used_up_window_until_its_reset(self):
        # Rule (gemini_task.latch_limit): a limit_reached run latches the windows the page shows used up, like a
        # confirmed quota failure, ending at the reset the page gives.
        soon = lambda hours: (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
        reading = {'status': 'ok', 'plan': 'ULTRA', 'windows': {
            'current-usage': {'percent_used': 100, 'resets_at': soon(3)},
            'weekly-usage': {'percent_used': 40, 'resets_at': soon(100)}}}
        with patch.object(gemini_task, '_tool', self.fake_tool({'status': 'limit_reached'}, [])), \
                patch.object(gemini_task, 'read_usage', return_value=reading):
            answer, code = gemini_task.run(self.prepared(), wait=1, environ=self.env)
        self.assertEqual(code, gemini_task.EXIT_FAILED)
        row = json.loads(Path(quota_exhaustion.store_path()).read_text(encoding='utf-8'))['accounts']['gemini-app-a']
        self.assertEqual(row.get('windows'), ['current'])
        self.assertEqual(row['resets_at'][:16], reading['windows']['current-usage']['resets_at'][:16])
        self.assertEqual(answer['latched']['windows'], ['current'])

    def test_the_latch_reads_the_page_the_run_read_while_its_bridge_was_up(self):
        # Rule (gemini_task.latch_limit): the run's own reading decides the latch; a bridge the run already stopped
        # answers a new read with no windows, which would latch the whole account to a re-probe instead of the reset.
        soon = datetime.now(timezone.utc) + timedelta(hours=3)
        usage = {'status': 'ok', 'plan': 'ULTRA', 'windows': {
            'current-usage': {'percent_used': 100, 'resets_at': soon.isoformat()},
            'weekly-usage': {'percent_used': 40, 'resets_at': None}}}
        with patch.object(gemini_task, '_tool', self.fake_tool({'status': 'limit_reached', 'usage': usage}, [])),                 patch.object(gemini_task, 'read_usage', return_value={'status': 'bridge_stopped'}),                 patch.object(gemini_task, '_keep_reading'):
            answer, _ = gemini_task.run(self.prepared(), wait=1, environ=self.env)
        self.assertEqual(answer['latched']['windows'], ['current'])
        self.assertEqual(datetime.fromisoformat(answer['latched']['until']), soon)

    def test_the_receipt_says_what_the_store_latched_and_until_when(self):
        # Rule (gemini_task.latch_limit): the receipt is read back from the latch store. With no page read, the whole
        # account is held until it is re-probed, and the answer says that, not "until the reset".
        with patch.object(gemini_task, '_tool', self.fake_tool({'status': 'limit_reached'}, [])),                 patch.object(gemini_task, 'read_usage', return_value={'status': 'bridge_stopped'}):
            answer, _ = gemini_task.run(self.prepared(), wait=1, environ=self.env)
        due, stated = quota_exhaustion.ends('gemini-app-a')
        self.assertFalse(stated)
        self.assertEqual((answer['latched']['windows'], answer['latched']['until']), ('all', due.isoformat()))
        self.assertIn(quota_exhaustion.end_kind(False), answer['next'])
        self.assertNotIn('until the reset', answer['next'])


class TheResultSaysWhereItRan(Base):
    def test_a_completed_run_names_the_computer_it_ran_on_and_that_nothing_ran_here(self):
        # Rule (gemini_task.run): the answer carries the runner's declared computer, what its reply says it verified
        # on, and that nothing was run on this machine.
        reply = 'Done.\nVerified on: Linux x86_64, Python 3.11\n'
        with patch.object(gemini_task, '_tool', self.fake_tool({'status': 'completed', 'submitted': True}, [], reply)):
            answer, code = gemini_task.run(self.prepared(), wait=1, environ=self.env)
        self.assertEqual(code, gemini_task.EXIT_OK)
        self.assertEqual((answer['runs_on'], answer['verified_on']), ('Linux', 'Linux x86_64, Python 3.11'))
        self.assertIn('Nothing of this result was run on this machine', answer['not_verified_here'])


class AStoppedBridgeKeepsTheLastReading(Base):
    def test_a_background_read_of_a_stopped_bridge_keeps_the_last_reading_with_its_time(self):
        # Rule (usage_core.fetch_gemini_app_usage): no bridge is started for a reading; the last one stays as it was,
        # and the collector records that it found the bridge stopped, so the old reading stays a reading
        # (account_state.SURFACE_DOWN). A read that fails for another reason clears that record (mark_provider_stale).
        read_at = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        good = {'status': 'ok', 'plan': 'ULTRA', 'read_at': read_at,
                'windows': {'current-usage': {'percent_used': 7, 'resets_at': None}}}
        usage_core.put_gemini_app_reading('gemini-app-b', good)
        with patch.object(gemini_task, 'read_usage', return_value={'status': 'bridge_stopped'}):
            kept = usage_core.fetch_gemini_app_usage('gemini-app-b')
        self.assertEqual((kept.fetched_at, kept.windows[0].used_pct), (read_at, 7.0))
        row = lambda: usage_core.load_usage_cache()['providers']['gemini-app-b']
        self.assertIsNone(account_state.reading(row(), datetime.now(timezone.utc))[0])
        with patch.object(gemini_task, 'read_usage', return_value={'status': 'tool_error'}):
            usage_core.fetch_gemini_app_usage('gemini-app-b')
        self.assertNotIn(account_state.SURFACE_DOWN, row())


if __name__ == '__main__':
    unittest.main()


class TheJobBranchIsImported(Base):
    """Work through the private transfer repository (the `import` form): the run pushes the job branch right before it
    sends and the tool imports it by its address; an import the account's app refuses with no word of its own takes the
    account out of transfer work and sends nothing."""

    def planned(self):
        plan = self.root / 'transfer-plan.json'
        plan.write_text(json.dumps({'repo': 'o/t', 'job': 'j1'}), encoding='utf-8')
        manifest = self.root / 'manifest.json'
        manifest.write_text(json.dumps({'files': {}}), encoding='utf-8')
        _, run_dir = gemini_task.prepare('gemini-app-a', 'do it\n', manifest=manifest, runs_dir=self.root / 'runs',
                                         transfer_plan=plan)
        return run_dir

    def test_the_job_branch_is_pushed_right_before_the_send_and_imported_by_its_address(self):
        order, calls = [], []
        tool = self.fake_tool({'status': 'timeout_or_pending', 'submitted': True}, calls)

        def run_tool(args, *rest, **kw):
            order.append(('tool', args[0], args[args.index('--import-repo') + 1] if '--import-repo' in args else None))
            return tool(args, *rest, **kw)
        pushed = {'repo': 'o/t', 'branch': 'agentcompass/j1', 'tree': 'f' * 40, 'left_out': {}}
        with patch.object(gemini_task, '_tool', run_tool), \
                patch('transfer_repo.push_planned', side_effect=lambda p: order.append(('push',)) or pushed), \
                patch('workspace_transfer.record_push', side_effect=lambda m, p: order.append(('record', p['tree']))), \
                patch('transfer_repo.remove', return_value=True):
            gemini_task.run(self.planned(), environ=self.env)
        self.assertEqual(order, [('push',), ('record', 'f' * 40),
                                 ('tool', 'run', 'https://github.com/o/t/tree/agentcompass/j1')])

    def test_an_import_refused_without_a_word_takes_the_account_out_of_transfer_work_and_sends_nothing(self):
        pushed = {'repo': 'o/t', 'branch': 'agentcompass/j1', 'tree': 'f' * 40, 'left_out': {}}
        # Rule (gemini_task._import_refused): only the answer measured to mean the account cannot read the repository
        # (the import call's code 13 with nothing on the page) takes it out, for that repository; a worded refusal or
        # another silent code (a transient failure) does not.
        for call, marked in (({'code': 13, 'said': None}, True), ({'code': 3, 'said': 'too large (1111)'}, False),
                             ({'code': 8, 'said': None}, False),
                             ({'code': 13, 'said': 'not found'}, False)):
            with self.subTest(call=call):
                state = {'status': 'import_failed', 'final': True, 'submitted': False, 'import_call': call,
                         'message': 'the import call failed'}
                with patch.object(gemini_task, '_tool', self.fake_tool(state, [])), \
                        patch('transfer_repo.push_planned', return_value=pushed), \
                        patch('workspace_transfer.record_push'), \
                        patch('transfer_repo.remove', return_value=True) as removed, \
                        patch('transfer_repo.mark_unreadable') as mark:
                    answer, code = gemini_task.run(self.planned(), environ=self.env)
                self.assertEqual((answer['status'], answer['do_not_resend'], code), ('import_failed', False, 1))
                self.assertEqual(mark.called, marked)
                if marked:
                    self.assertEqual(mark.call_args.args[:2], ('gemini-app-a', 'o/t'))
                self.assertIn(('o/t', 'agentcompass/j1'), [c.args[:2] for c in removed.call_args_list[1:]])


class OneRunHasOneSender(Base):
    """Two starts of the same run: one sends, the other touches nothing (gemini_task.run holds the run's lock)."""
    planned = TheJobBranchIsImported.planned

    def test_a_second_start_of_a_run_that_is_running_pushes_removes_and_sends_nothing(self):
        # Rule (gemini_task.run): while one start of a run holds it, another start pushes nothing, removes nothing and
        # sends nothing, and says not to send again.
        import override_store
        run_dir, calls = self.planned(), []
        with override_store.locked(run_dir / 'run.json'), \
                patch.object(gemini_task, '_tool', self.fake_tool({'status': 'timeout_or_pending'}, calls)), \
                patch('transfer_repo.push_planned') as push, patch('transfer_repo.remove') as removed:
            answer, code = gemini_task.run(run_dir, environ=self.env)
        self.assertEqual((calls, push.called, removed.called), ([], False, False))
        self.assertEqual((answer['status'], answer['do_not_resend'], code), ('run_in_progress', True, gemini_task.EXIT_PENDING))


class AnUnknownOutcomeIsNeverSettledEarly(Base):
    planned = TheJobBranchIsImported.planned

    def test_a_runner_that_started_and_left_no_word_keeps_the_branch_and_is_never_sent_again(self):
        # Rule (gemini_task.run, _tool): a runner that did not start is certainly not sent (the branch goes, the run may
        # send later); a runner that started and left no readable answer or state is unknown: the branch stays for the
        # sweep, nothing is noted as not sent, and no later start of the run pushes or sends.
        pushed = {'repo': 'o/t', 'branch': 'agentcompass/j1', 'tree': 'f' * 40, 'left_out': {}}
        for started, unknown in ((subprocess.CompletedProcess([], 1, stdout='Traceback', stderr=''), True),
                                 (FileNotFoundError('python'), False)):
            with self.subTest(unknown=unknown):
                run_dir = self.planned()
                with patch('gemini_task.subprocess.run', side_effect=[started]), \
                        patch('transfer_repo.push_planned', return_value=pushed) as push, \
                        patch('workspace_transfer.record_push'), \
                        patch('transfer_repo.remove', return_value=True) as removed, \
                        patch.object(gemini_task, '_registry_note') as noted:
                    answer, _ = gemini_task.run(run_dir, environ=self.env)
                    again, _ = gemini_task.run(run_dir, environ=self.env) if unknown else (None, None)
                self.assertEqual(removed.call_count, 1 if unknown else 2)     # the leftover check before the push
                self.assertEqual(any(c.args[0] == 'not_sent' for c in noted.call_args_list), not unknown)
                self.assertEqual(answer['do_not_resend'], unknown)
                if unknown:
                    self.assertEqual((push.call_count, again['do_not_resend']), (1, True))

    def test_a_runner_that_wrote_send_started_and_did_not_end_by_itself_is_unknown_until_collected(self):
        # Rule (gemini_task.run): an attempt whose state says sending began without `final` is an unknown outcome, not a
        # failed run: neither the registry nor the transfer branch is settled early, it is never sent again, and a
        # later collection settles both.
        pushed = {'repo': 'o/t', 'branch': 'agentcompass/j1', 'tree': 'f' * 40, 'left_out': {}}
        url = 'https://gemini.google.com/app/0123456789abcdef'
        run_dir = self.planned()

        def crashed_after_send_started(args, timeout, environ=None, home=None):
            out = Path(args[args.index('--out') + 1])
            out.mkdir(parents=True, exist_ok=True)
            (out / 'state.json').write_text(
                json.dumps({'status': 'sending', 'send_started': True, 'final': False, 'conversation_url': url}),
                encoding='utf-8')
            raise OSError('gemini_app.py run exited 1 without a JSON answer')

        with patch.object(gemini_task, '_tool', crashed_after_send_started), \
                patch('transfer_repo.push_planned', return_value=pushed) as push, \
                patch('workspace_transfer.record_push'), \
                patch('transfer_repo.remove', return_value=True) as removed, \
                patch.object(gemini_task, '_registry_note') as noted:
            first, code = gemini_task.run(run_dir, environ=self.env)
        self.assertEqual((first['status'], first['do_not_resend'], code), ('outcome_unknown', True, gemini_task.EXIT_FAILED))
        self.assertEqual(removed.call_count, 1)             # only the leftover check before the push
        self.assertFalse(any(c.args[0] in ('failed', 'not_sent') for c in noted.call_args_list))

        calls = []
        done = {'status': 'completed', 'submitted': True, 'send_started': True, 'final': True, 'conversation_url': url}
        with patch.object(gemini_task, '_tool', self.fake_tool(done, calls, 'Done.\n')), \
                patch.object(gemini_task, '_apply', return_value=0), \
                patch('transfer_repo.push_planned', return_value=pushed) as push_again, \
                patch('transfer_repo.remove', return_value=True) as removed_on_collect, \
                patch.object(gemini_task, '_registry_note') as noted_on_collect:
            collected, code = gemini_task.run(run_dir, environ=self.env)
        self.assertEqual((calls, push_again.called, code), (['collect'], False, gemini_task.EXIT_OK))
        self.assertEqual(collected['status'], 'completed')
        self.assertTrue(any(c.args[0] == 'completed' for c in noted_on_collect.call_args_list))
        self.assertTrue(removed_on_collect.called)

    def test_an_unreadable_transfer_plan_does_not_leave_the_run_outcome_unknown(self):
        # Rule (gemini_task.run): a transfer plan that cannot be read before pushing fails before anything is pushed or
        # sent and leaves no STARTING marker behind, so a retry does not answer outcome_unknown.
        run_dir = self.planned()
        plan_path = Path(json.loads((run_dir / 'run.json').read_text(encoding='utf-8'))['transfer_plan'])
        saved = plan_path.read_text(encoding='utf-8')
        plan_path.unlink()
        answer, code = gemini_task.run(run_dir, environ=self.env)
        self.assertEqual((answer['status'], answer['do_not_resend'], code),
                         ('transfer_push_failed', False, gemini_task.EXIT_FAILED))
        self.assertFalse((run_dir / gemini_task.STARTING).exists())
        plan_path.write_text(saved, encoding='utf-8')
        pushed = {'repo': 'o/t', 'branch': 'agentcompass/j1', 'tree': 'f' * 40, 'left_out': {}}
        calls = []
        with patch.object(gemini_task, '_tool', self.fake_tool({'status': 'timeout_or_pending', 'submitted': True}, calls)), \
                patch('transfer_repo.push_planned', return_value=pushed), \
                patch('workspace_transfer.record_push'), \
                patch('transfer_repo.remove', return_value=True):
            retried, retry_code = gemini_task.run(run_dir, environ=self.env)
        self.assertEqual((calls, retried['status'], retry_code), (['run'], 'timeout_or_pending', gemini_task.EXIT_PENDING))


class TheToolOpensNoWindow(Base):
    def test_the_tool_is_started_without_a_console_window(self):
        # Rule (gemini_task._tool, NO_WINDOW): the tray's collector has no console, so a tool process started without
        # the flag opens a console window of its own and takes the focus every time usage is read.
        seen = {}

        def run(argv, **kw):
            seen.update(kw)
            return subprocess.CompletedProcess(argv, 0, '{"status": "ok"}', '')
        with patch.object(gemini_task, 'tool_dir', return_value=self.tool), \
                patch.object(gemini_task, 'python_for_tool', return_value='python'), \
                patch.object(gemini_task.subprocess, 'run', run):
            self.assertEqual(gemini_task._tool(['usage'], 5), ({'status': 'ok'}, 0))
        self.assertEqual(seen.get('creationflags', 0), subprocess.CREATE_NO_WINDOW if gemini_task.os.name == 'nt' else 0)


class SelfHealOnStoppedBridge(Base):
    def _reading(self, hours_ago=0.0, pct=12.0, bridge_started=False):
        read_at = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
        return {'status': 'ok', 'plan': 'ULTRA', 'read_at': read_at, 'bridge_started': bridge_started,
                'windows': {'current-usage': {'percent_used': pct, 'resets_at': None}}}

    def test_self_heal_is_opt_in_and_stays_off_for_sync_hot_paths(self):
        # Rule (usage_core.fetch_gemini_app_usage, usage_core.collect_local_usage, usage_collector.collect):
        # silent self-heal runs only when explicitly opted in by the background collector; default callers
        # (including decision_reading's forced hot path and tray manual refresh) stay `--if-running` only.
        usage_core.put_gemini_app_reading('gemini-app-sync', self._reading(hours_ago=5, pct=7))
        usage_core.mark_provider_stale('gemini-app-sync', '更新失败')
        calls = []

        def fake_read(account, environ=None, home=None, *, start_if_stopped=False):
            calls.append(start_if_stopped)
            return self._reading(hours_ago=0, pct=21, bridge_started=True) if start_if_stopped else {'status': 'bridge_stopped'}

        with patch.object(gemini_task, 'read_usage', side_effect=fake_read):
            usage_core.fetch_gemini_app_usage('gemini-app-sync')
            usage_core.collect_local_usage(['gemini-app-sync'], force=True)
            usage_core.fetch_all(['gemini-app-sync'], force=True)
        self.assertEqual(calls, [False, False, False])

        # Background collector (`usage_collector.collect`) explicitly opts into self-heal.
        import usage_collector
        with patch.object(usage_collector.venice_usage, 'refresh'), \
                patch.object(usage_collector, 'resolve_targets', return_value=['gemini-app-sync']), \
                patch.object(usage_core, 'active_providers', return_value=['gemini-app-sync']), \
                patch.object(gemini_task, 'read_usage', side_effect=fake_read):
            usage_collector.collect(force=True)
        self.assertEqual(calls, [False, False, False, False, True])

    def test_transient_error_and_stale_reading_self_heal_on_bridge_stopped(self):
        # Rule (usage_core.fetch_gemini_app_usage): when opted in (`allow_self_heal=True`), a non-auth transient error
        # or a reading past the stale probe bound triggers one silent self-heal probe on `bridge_stopped` and clears
        # the error.
        usage_core.put_gemini_app_reading('gemini-app-heal', self._reading(hours_ago=24, pct=7))
        usage_core.mark_provider_stale('gemini-app-heal', '更新失败')
        fresh = self._reading(hours_ago=0, pct=21, bridge_started=True)
        calls = []

        def fake_read(account, environ=None, home=None, *, start_if_stopped=False):
            calls.append(start_if_stopped)
            return fresh if start_if_stopped else {'status': 'bridge_stopped'}

        with patch.object(gemini_task, 'read_usage', side_effect=fake_read):
            healed = usage_core.fetch_gemini_app_usage('gemini-app-heal', allow_self_heal=True)
        self.assertEqual(calls, [False, True])
        self.assertTrue(healed.available and not healed.error)
        self.assertEqual(healed.windows[0].used_pct, 21.0)
        row = usage_core.load_usage_cache()['providers']['gemini-app-heal']
        self.assertIsNone(row.get('error'))
        self.assertIsNone(account_state.reading(row, datetime.now(timezone.utc))[0])

        # Stale reading without error also self-heals once past GEMINI_APP_STALE_PROBE_AFTER_SECONDS.
        usage_core.put_gemini_app_reading('gemini-app-stale', self._reading(hours_ago=3, pct=9))
        stale_calls = []

        def fake_stale_read(account, environ=None, home=None, *, start_if_stopped=False):
            stale_calls.append(start_if_stopped)
            return self._reading(hours_ago=0, pct=15, bridge_started=True) if start_if_stopped else {'status': 'bridge_stopped'}

        with patch.object(gemini_task, 'read_usage', side_effect=fake_stale_read):
            refreshed = usage_core.fetch_gemini_app_usage('gemini-app-stale', allow_self_heal=True)
        self.assertEqual(stale_calls, [False, True])
        self.assertEqual(refreshed.windows[0].used_pct, 15.0)

    def test_auth_errors_and_owner_holds_never_trigger_self_heal(self):
        # Rule (usage_core._gemini_app_auth_blocked): hard auth / owner-intervention errors (`login_required`,
        # `dialog_required`, `approval_required`) and active owner holds never start a stopped bridge.
        for code in ('login_required', 'dialog_required', 'approval_required'):
            with self.subTest(error_code=code):
                acct = f'gemini-app-auth-{code}'
                usage_core.mark_provider_stale(acct, '更新失败', code=code)
                calls = []
                with patch.object(gemini_task, 'read_usage',
                                  side_effect=lambda a, *_, start_if_stopped=False: calls.append(start_if_stopped) or {'status': 'bridge_stopped'}):
                    usage_core.fetch_gemini_app_usage(acct, allow_self_heal=True)
                self.assertEqual(calls, [False])

        gemini_task.hold_for_owner('gemini-app-held', 'dialog_required', 'after_send')
        usage_core.mark_provider_stale('gemini-app-held', '更新失败')
        held_calls = []
        with patch.object(gemini_task, 'read_usage',
                          side_effect=lambda a, *_, start_if_stopped=False: held_calls.append(start_if_stopped) or {'status': 'bridge_stopped'}):
            usage_core.fetch_gemini_app_usage('gemini-app-held', allow_self_heal=True)
        self.assertEqual(held_calls, [False])

    def test_self_heal_cooldown_prevents_repeated_bridge_starts(self):
        # Rule (usage_core._gemini_self_heal_in_cooldown): once a self-heal probe runs (even if it fails or on force),
        # another probe is suppressed during the cooldown window and allowed again after the cooldown elapses.
        acct = 'gemini-app-cool'
        usage_core.mark_provider_stale(acct, '更新失败')
        calls = []

        def failing_probe(account, environ=None, home=None, *, start_if_stopped=False):
            calls.append(start_if_stopped)
            return {'status': 'usage_unreadable'} if start_if_stopped else {'status': 'bridge_stopped'}

        t0 = 1_800_000_000.0
        with patch.object(gemini_task, 'read_usage', side_effect=failing_probe), \
                patch.object(usage_core.time, 'time', return_value=t0):
            usage_core.fetch_gemini_app_usage(acct, allow_self_heal=True)
            self.assertEqual(calls, [False, True])
            # Inside cooldown (even via forced background collection): no second start_if_stopped probe.
            usage_core.collect_local_usage([acct], force=True, allow_gemini_self_heal=True)
            self.assertEqual(calls, [False, True, False])

        # After cooldown elapses (1 failure -> 2x base cooldown), probing is allowed again.
        later = t0 + usage_core._gemini_self_heal_cooldown(1) + 5
        with patch.object(gemini_task, 'read_usage', side_effect=failing_probe), \
                patch.object(usage_core.time, 'time', return_value=later):
            usage_core.fetch_gemini_app_usage(acct, allow_self_heal=True)
        self.assertEqual(calls, [False, True, False, False, True])

    def test_read_usage_start_if_stopped_runs_headless_and_stops_only_started_bridge(self):
        # Rule (gemini_task.read_usage): `start_if_stopped=True` checks bridge status first, omits `--if-running`,
        # forces `GEMINI_WEB_HEADLESS=1`, and stops the bridge via `gemini_web.py stop` only when this call started
        # a headless bridge with no concurrent owner.
        (self.tool / 'gemini_web.py').write_text('', encoding='utf-8')
        runs_dir = self.root / 'gw' / 'runs'
        runs_dir.mkdir(parents=True, exist_ok=True)
        seen_runs = []
        status_replies = [
            {'status': 'ok', 'bridge': {'account': 'a', 'running': False}, 'runs': str(runs_dir)},
            {'status': 'ok', 'bridge': {'account': 'a', 'running': True, 'headless': True, 'pid': 1234}, 'runs': str(runs_dir)},
        ]

        def fake_subproc_run(argv, **kw):
            seen_runs.append((argv, kw))
            if Path(argv[3]).name == 'gemini_app.py' and argv[4] == 'status':
                return subprocess.CompletedProcess(argv, 0, json.dumps(status_replies.pop(0)), '')
            if Path(argv[3]).name == 'gemini_app.py' and argv[4] == 'usage':
                return subprocess.CompletedProcess(argv, 0, json.dumps({'status': 'ok', 'bridge_started': True}), '')
            return subprocess.CompletedProcess(argv, 0, 'stopped', '')

        with patch.object(gemini_task.subprocess, 'run', side_effect=fake_subproc_run):
            ans = gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
        self.assertEqual(ans['status'], 'ok')
        usage_calls = [(a, k) for a, k in seen_runs if Path(a[3]).name == 'gemini_app.py' and a[4] == 'usage']
        stop_calls = [(a, k) for a, k in seen_runs if Path(a[3]).name == 'gemini_web.py']
        self.assertEqual(len(usage_calls), 1)
        self.assertEqual(len(stop_calls), 1)
        app_argv, app_kw = usage_calls[0]
        stop_argv, stop_kw = stop_calls[0]
        self.assertNotIn('--if-running', app_argv)
        self.assertEqual((app_kw.get('env') or {}).get('GEMINI_WEB_HEADLESS'), '1')
        self.assertEqual(stop_argv[4:], ['stop', '--account', 'a'])
        self.assertEqual(stop_kw.get('creationflags', 0), subprocess.CREATE_NO_WINDOW if gemini_task.os.name == 'nt' else 0)

        # When bridge_started is False, stop_bridge is not called.
        stopped_status = {'status': 'ok', 'bridge': {'account': 'a', 'running': False}, 'runs': str(runs_dir)}
        with patch.object(gemini_task, 'bridge_status', return_value=stopped_status), \
                patch.object(gemini_task, '_tool', return_value=({'status': 'ok', 'bridge_started': False}, 0)), \
                patch.object(gemini_task, 'stop_bridge') as stop_mock:
            gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
        self.assertFalse(stop_mock.called)

    def test_started_bridge_is_not_stopped_without_a_readable_post_check(self):
        # A start receipt does not establish who holds the bridge now.
        before = {'bridge': {'running': False}, 'runs': str(self.root / 'runs')}
        headless = {'bridge': {'running': True, 'headless': True}}
        locks = self.root / 'locks'
        locks.mkdir()
        lock = locks / 'gemini_app-a.lock'

        def probe(*args):
            lock.write_bytes(b'{')  # another process is writing its lock during the probe
            return {'status': 'ok', 'bridge_started': True}, 0

        for after in (None, headless, dict(headless, runs=before['runs'])):
            lock.unlink(missing_ok=True)
            with self.subTest(after=after), patch.object(gemini_task, 'bridge_status', side_effect=[before, after]), \
                    patch.object(gemini_task, '_tool', side_effect=probe), \
                    patch.object(gemini_task, 'stop_bridge') as stop:
                answer = gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
                self.assertEqual(answer['status'], 'ok')
                stop.assert_not_called()

    @unittest.skipUnless(gemini_task.os.name == 'nt', 'Windows process queries')
    def test_failed_lock_owner_query_is_not_proof_the_bridge_is_idle(self):
        import ctypes

        before = {'bridge': {'running': False}, 'runs': str(self.root / 'runs')}
        after = dict(before, bridge={'running': True, 'headless': True})
        locks = self.root / 'locks'
        locks.mkdir()

        def probe(*args):
            (locks / 'gemini_app-a.lock').write_bytes(b'{"pid": 73}')
            return {'status': 'ok', 'bridge_started': True}, 0

        with patch.object(ctypes, 'WinDLL') as dll, patch.object(gemini_task, 'stop_bridge') as stop, \
                patch.object(gemini_task, 'bridge_status', side_effect=[before, after]), \
                patch.object(gemini_task, '_tool', side_effect=probe):
            kernel = dll.return_value
            kernel.OpenProcess.return_value = 123
            kernel.GetExitCodeProcess.return_value = 0
            gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
            kernel.CloseHandle.assert_called_once_with(123)
            stop.assert_not_called()
            self.assertIsNone(gemini_task._pid_alive(73))
            # The next probe must not start through the same unresolved lock either.
            with patch.object(gemini_task, 'bridge_status', return_value=before):
                answer = gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
            self.assertEqual(answer['status'], 'account_busy')

    def test_read_usage_start_if_stopped_cleans_open_error_leak_and_protects_concurrent_bridges(self):
        # Rule (gemini_task.read_usage):
        # 1. OpenError JSON (`runner_error` / `bridge_unavailable`, no `bridge_started` field) still stops a headless
        #    bridge that came up during this call when no account lock is held (no orphan Chrome leak).
        # 2. A bridge already running before the call falls back to `--if-running` without stopping it.
        # 3. A live account lock or a visible (non-headless) bridge is never stopped even after a timeout/error.
        runs_dir = self.root / 'gw2' / 'runs'
        locks_dir = runs_dir.parent / 'locks'
        runs_dir.mkdir(parents=True, exist_ok=True)
        locks_dir.mkdir(parents=True, exist_ok=True)
        before_down = {'status': 'ok', 'bridge': {'account': 'a', 'running': False}, 'runs': str(runs_dir)}
        after_headless = {'status': 'ok', 'bridge': {'account': 'a', 'running': True, 'headless': True, 'pid': 4321}, 'runs': str(runs_dir)}
        after_visible = {'status': 'ok', 'bridge': {'account': 'a', 'running': True, 'headless': False, 'pid': 4321}, 'runs': str(runs_dir)}

        # Case 1 (Leak A): OpenError JSON omits `bridge_started`, but post-check sees a headless bridge -> stop it.
        with patch.object(gemini_task, 'bridge_status', side_effect=[before_down, after_headless]), \
                patch.object(gemini_task, '_tool', return_value=({'status': 'runner_error', 'message': 'boom'}, 1)), \
                patch.object(gemini_task, 'stop_bridge') as stop_mock:
            ans = gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
        self.assertEqual(ans['status'], 'runner_error')
        self.assertTrue(stop_mock.called)

        # Case 2 (Race B1): Bridge already running before probe -> falls back to `--if-running`, never stops.
        seen_tool_args = []
        with patch.object(gemini_task, 'bridge_status', return_value=after_visible), \
                patch.object(gemini_task, '_tool', side_effect=lambda args, *a, **k: (seen_tool_args.append(args) or {'status': 'ok'}, 0)), \
                patch.object(gemini_task, 'stop_bridge') as stop_mock:
            ans = gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
        self.assertEqual(ans['status'], 'ok')
        self.assertEqual(len(seen_tool_args), 1)
        self.assertIn('--if-running', seen_tool_args[0])
        self.assertFalse(stop_mock.called)

        # Case 3 (Race B2): Timeout while a visible user window is running -> never stop it.
        with patch.object(gemini_task, 'bridge_status', side_effect=[before_down, after_visible]), \
                patch.object(gemini_task, '_tool', side_effect=subprocess.TimeoutExpired(['usage'], 5)), \
                patch.object(gemini_task, 'stop_bridge') as stop_mock:
            with self.assertRaises(subprocess.TimeoutExpired):
                gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
        self.assertFalse(stop_mock.called)

        # Case 4a (Race B3 pre-check): Live account lock before probe -> returns `account_busy`, never runs or stops.
        lock_file = locks_dir / 'gemini_app-a.lock'
        lock_file.write_text(json.dumps({'pid': gemini_task.os.getpid(), 'since': '2026-12-17T00:00:00Z'}), encoding='utf-8')
        try:
            with patch.object(gemini_task, 'bridge_status', return_value=before_down), \
                    patch.object(gemini_task, '_tool') as tool_mock, \
                    patch.object(gemini_task, 'stop_bridge') as stop_mock:
                ans = gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
            self.assertEqual(ans['status'], 'account_busy')
            self.assertFalse(tool_mock.called)
            self.assertFalse(stop_mock.called)
        finally:
            lock_file.unlink(missing_ok=True)

        # Case 4b (Race B3 post-check): Concurrent `gemini_app` run acquires the lock mid-probe and probe times out -> never stop it.
        def lock_then_timeout(*a, **k):
            lock_file.write_text(json.dumps({'pid': gemini_task.os.getpid(), 'since': '2026-12-17T00:00:00Z'}), encoding='utf-8')
            raise subprocess.TimeoutExpired(['usage'], 5)

        try:
            with patch.object(gemini_task, 'bridge_status', side_effect=[before_down, after_headless]), \
                    patch.object(gemini_task, '_tool', side_effect=lock_then_timeout), \
                    patch.object(gemini_task, 'stop_bridge') as stop_mock:
                with self.assertRaises(subprocess.TimeoutExpired):
                    gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
            self.assertFalse(stop_mock.called)
        finally:
            lock_file.unlink(missing_ok=True)

        # Case 5: Timeout with headless bridge and no lock -> stop_bridge cleans up the orphan headless Chrome.
        with patch.object(gemini_task, 'bridge_status', side_effect=[before_down, after_headless]), \
                patch.object(gemini_task, '_tool', side_effect=subprocess.TimeoutExpired(['usage'], 5)), \
                patch.object(gemini_task, 'stop_bridge') as stop_mock:
            with self.assertRaises(subprocess.TimeoutExpired):
                gemini_task.read_usage('gemini-app-a', environ=self.env, start_if_stopped=True)
        self.assertTrue(stop_mock.called)
