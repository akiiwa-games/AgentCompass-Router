"""The Gemini Task route (gemini_task), one test per rule: the tool is found at run time, never configured in tracked code;
a usage card without a percentage is no reading; a sent prompt is never sent again; a status that needs the owner reaches
the parent as an owner action; `limit_reached` latches the account until its reset; a completed run says where it ran.
No test says which route wins.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import gemini_task
import quota_exhaustion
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

    def fake_tool(self, state, calls, response=None):
        """The tool as `run` sees it: each run or collect writes `state` (and a response) into its --out folder."""
        def tool(args, timeout, environ=None, home=None):
            calls.append(args[0])
            out = Path(args[args.index('--out') + 1])
            out.mkdir(parents=True, exist_ok=True)
            (out / 'state.json').write_text(json.dumps(state), encoding='utf-8')
            if response is not None:
                (out / 'response.md').write_text(response, encoding='utf-8')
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


if __name__ == '__main__':
    unittest.main()
