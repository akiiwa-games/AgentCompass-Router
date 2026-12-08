"""Public parsing/recovery; artifact journeys are covered by packaging QA."""
import os
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import pytest

from agentcompass import __version__

pytestmark = pytest.mark.slow

ENTRY = Path(__file__).resolve().parent


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="public cli empty home ")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP")}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), PATH="", AGENTCOMPASS_PUBLIC_DATA="off")

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-X", "utf8", str(ENTRY), *args],
                              cwd=self.home, env=self.env, capture_output=True,
                              text=True, encoding="utf-8", timeout=30)

    def test_version_works_outside_the_checkout_without_accounts(self):
        done = self.run_cli("--version")
        self.assertEqual((done.returncode, done.stdout.strip()), (0, __version__), done.stderr)

    def test_missing_task_gives_public_recovery_without_creating_state(self):
        done = self.run_cli("plan", "--dry-run")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("agentcompass plan --input", done.stdout)
        self.assertIn("agentcompass roll --task", done.stdout)
        self.assertIn("agentcompass setup", done.stdout)
        self.assertNotIn("route_judge.py", done.stdout)
        self.assertFalse((self.home / ".agent-compass/router-ledger.jsonl").exists())

    def test_unknown_command_and_invalid_stage_flags_are_rejected(self):
        for args in (("nope",), ("roll", "--x")):
            with self.subTest(args=args):
                done = self.run_cli(*args)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn("agentcompass", done.stdout + done.stderr)

    def test_usage_help_does_not_collect_or_expose_internal_entry(self):
        done = self.run_cli("usage", "-h")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("agentcompass usage", done.stdout)
        self.assertIn("--show", done.stdout)
        self.assertNotIn(".py", done.stdout)

    def test_no_accounts_preserves_the_complete_setup_recovery_command(self):
        # The host identity is external fixture context. Disable the scorer so
        # this recovery test cannot contact an authenticated model service.
        self.env['CODEX_THREAD_ID'] = 'fixture-session'
        done = self.run_cli('roll', '--task', 'Inspect the fixture project', '--no-score')
        self.assertEqual(done.returncode, 2, done.stderr + done.stdout)
        result = json.loads(done.stdout)
        self.assertEqual(result['status'], 'blocked')
        self.assertIn(' setup`', result['next_action'])
        command = result['next_action'].split('`', 2)[1]
        import shlex
        # Execute the documented recovery's help in the same isolated home.
        # The checkout's recovery command names python; give the empty-home fixture only that runtime on PATH.
        recovery_env = {**self.env, 'PATH': str(Path(sys.executable).parent)}
        recovered = subprocess.run([*shlex.split(command), '-h'], cwd=self.home,
                                   env=recovery_env, capture_output=True, text=True, timeout=30)
        self.assertEqual(recovered.returncode, 0, recovered.stderr)

    def test_data_help_replaces_source_refresh_and_guards_publish_outside_checkout(self):
        import io
        from unittest.mock import patch
        from agentcompass import cli

        help_done = self.run_cli("data", "-h")
        self.assertEqual(help_done.returncode, 0, help_done.stderr)
        self.assertIn("data [--refresh]", help_done.stdout)
        self.assertIn("data publish [--check", help_done.stdout)
        self.assertNotIn("--no-fetch", help_done.stdout)
        removed = self.run_cli("data", "refresh")
        self.assertEqual(removed.returncode, 2, removed.stdout + removed.stderr)

        err = io.StringIO()
        with patch.object(cli.locations, "checkout_root", return_value=None), patch("sys.stderr", err):
            self.assertEqual(cli.data_command(["publish"]), 2)
        self.assertIn("agentcompass data --refresh", err.getvalue())

        # A check is read-only and does not require a checkout or a publication.
        with patch.object(cli.locations, "checkout_root", return_value=None), \
                patch.object(cli.subprocess, "call", return_value=0) as call:
            self.assertEqual(cli.data_command(["publish", "--check"]), 0)
        self.assertEqual(call.call_args.args[0][-2:], ["publish", "--check"])

    def test_data_status_and_refresh_report_the_set_in_effect_and_keep_the_channel_state(self):
        """Rule (router-internals, Reference data): `agentcompass data` prints which set routing reads; `data --refresh`,
        the step updaters run after an update, exits 0 with the channel off or offline and deletes no state."""
        state = self.home / ".agent-compass"
        old_set = state / "public-data" / "sets" / "0123456789ab"
        old_set.mkdir(parents=True)
        (old_set / "public-data.json").write_text('{"schema_version": 6}', encoding="utf-8")
        (state / "public-data-config.json").write_text('{"enabled": true}', encoding="utf-8")
        shown = self.run_cli("data")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        report = json.loads(shown.stdout)
        self.assertEqual((report["source"], report["enabled"]), ("bundled", False))
        refreshed = self.run_cli("data", "--refresh")
        self.assertEqual(refreshed.returncode, 0, refreshed.stderr)
        self.assertEqual(json.loads(refreshed.stdout)["refresh"]["status"], "disabled")
        self.assertTrue(old_set.is_dir() and (state / "public-data-config.json").is_file())


if __name__ == "__main__":
    unittest.main()
