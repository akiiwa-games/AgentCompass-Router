import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import dispatch_flow
import gemini_task
import host_job
import public_data
import roll
import second_opinion

# conftest.py replaces host_job.ends_children per test so host job state never leaks into unrelated tests;
# keep a reference to the real function so this module can test its rules directly.
_REAL_ENDS_CHILDREN = host_job.ends_children


class PopenBreakawayTests(unittest.TestCase):
    def test_windows_adds_breakaway_and_preserves_existing_flags(self):
        seen = []
        fake_proc = mock.Mock(pid=1234)

        def fake_popen(argv, **kwargs):
            seen.append((argv, kwargs))
            return fake_proc

        base = 0x08000000 | 0x00000200
        with mock.patch.object(host_job.os, 'name', 'nt'), \
                mock.patch.object(host_job.subprocess, 'Popen', side_effect=fake_popen):
            proc = host_job.popen_breakaway(['python', '-c', 'pass'], creationflags=base, stdin=subprocess.DEVNULL)

        self.assertIs(proc, fake_proc)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1]['creationflags'], base | host_job.CREATE_BREAKAWAY_FROM_JOB)

    def test_windows_retries_without_breakaway_on_access_denied(self):
        win_denied = OSError('access denied')
        win_denied.winerror = host_job.ERROR_ACCESS_DENIED
        for label, err in (('permission_error', PermissionError(13, 'denied')), ('winerror_5', win_denied)):
            with self.subTest(case=label):
                calls = []
                fake_proc = mock.Mock(pid=5678)

                def fake_popen(argv, **kwargs):
                    calls.append(kwargs.get('creationflags', 0))
                    if len(calls) == 1:
                        raise err
                    return fake_proc

                base = 0x08000000 | 0x00000200
                with mock.patch.object(host_job.os, 'name', 'nt'), \
                        mock.patch.object(host_job.subprocess, 'Popen', side_effect=fake_popen):
                    proc = host_job.popen_breakaway(['python', '-c', 'pass'], creationflags=base)

                self.assertIs(proc, fake_proc)
                self.assertEqual(calls, [base | host_job.CREATE_BREAKAWAY_FROM_JOB, base])

    def test_windows_does_not_retry_unrelated_oserror(self):
        calls = []

        def fake_popen(argv, **kwargs):
            calls.append(kwargs.get('creationflags', 0))
            raise FileNotFoundError('missing exe')

        with mock.patch.object(host_job.os, 'name', 'nt'), \
                mock.patch.object(host_job.subprocess, 'Popen', side_effect=fake_popen):
            with self.assertRaises(FileNotFoundError):
                host_job.popen_breakaway(['missing'], creationflags=0x08000000)

        self.assertEqual(len(calls), 1)

    def test_non_windows_leaves_creationflags_untouched(self):
        seen = []

        def fake_popen(argv, **kwargs):
            seen.append(kwargs)
            return mock.Mock(pid=99)

        with mock.patch.object(host_job.os, 'name', 'posix'), \
                mock.patch.object(host_job.subprocess, 'Popen', side_effect=fake_popen):
            host_job.popen_breakaway(['python'], start_new_session=True)

        self.assertEqual(seen, [{'start_new_session': True}])


class EndsChildrenRulesTests(unittest.TestCase):
    def test_failed_job_query_cannot_promise_a_watcher(self):
        import ctypes
        with mock.patch.object(host_job.os, 'name', 'nt'), mock.patch.object(ctypes, 'WinDLL', create=True) as dll, \
                mock.patch.object(host_job, 'ends_children', _REAL_ENDS_CHILDREN), \
                mock.patch.object(dispatch_flow, 'tray_running', return_value=False):
            dll.return_value.IsProcessInJob.return_value = 0
            self.assertIs(host_job._own_limits(), host_job._UNREADABLE)
            self.assertIsNone(dispatch_flow.notice_promised({'status': 'watching'}))
            dll.return_value.IsProcessInJob.return_value = 1
            self.assertIs(host_job._own_limits(), host_job._NO_JOB)

    def test_kill_without_breakaway_returns_true_without_probing(self):
        with mock.patch.object(host_job.os, 'name', 'nt'), \
                mock.patch.object(host_job, '_own_limits', return_value=0x2000), \
                mock.patch.object(host_job.subprocess, 'run') as run_mock:
            self.assertTrue(_REAL_ENDS_CHILDREN())
        run_mock.assert_not_called()

    def test_kill_with_breakaway_ok_probes_with_create_breakaway_flag(self):
        captured = []

        def fake_run(argv, **kwargs):
            captured.append(kwargs.get('creationflags', 0))
            return mock.Mock(stdout='False\n')

        with mock.patch.object(host_job.os, 'name', 'nt'), \
                mock.patch.object(host_job.subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
                mock.patch.object(host_job, '_own_limits', return_value=0x2800), \
                mock.patch.object(host_job.subprocess, 'run', side_effect=fake_run):
            self.assertFalse(_REAL_ENDS_CHILDREN())

        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0] & host_job.CREATE_BREAKAWAY_FROM_JOB)

    def test_kill_with_breakaway_ok_returns_true_when_outer_job_denies_breakaway(self):
        with mock.patch.object(host_job.os, 'name', 'nt'), \
                mock.patch.object(host_job.subprocess, 'CREATE_NO_WINDOW', 0x08000000, create=True), \
                mock.patch.object(host_job, '_own_limits', return_value=0x2800), \
                mock.patch.object(host_job.subprocess, 'run', side_effect=PermissionError(13, 'denied')):
            self.assertTrue(_REAL_ENDS_CHILDREN())

    @unittest.skipUnless(os.name == 'nt', 'Windows job objects')
    def test_real_windows_job_0x2800_breakaway_and_nested_0x2000_boundary(self):
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]

        def make_job(flags):
            limits = (ctypes.c_byte * 144)()
            ctypes.cast(limits, ctypes.POINTER(wintypes.DWORD))[4] = flags
            handle = kernel.CreateJobObjectW(None, None)
            self.addCleanup(kernel.CloseHandle, handle)
            self.assertTrue(kernel.SetInformationJobObject(handle, 9, limits, ctypes.sizeof(limits)))
            return handle

        probe_script = (
            'import runpy, sys; sys.stdin.readline(); sys.argv = [sys.argv[1], "3"]; '
            'runpy.run_path(sys.argv[0], run_name="__main__")'
        )
        read = {}
        for name, nested in (
            ('as_tests_run', ()),
            ('breakaway_ok', (0x2800,)),
            ('breakaway_inside_kill', (0x2000, 0x2800)),
            ('launcher_inside_breakaway', (0x2800, 0x3000)),
        ):
            child = subprocess.Popen(
                [sys.executable, '-c', probe_script, host_job.__file__],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            self.addCleanup(child.kill)
            for flags in nested:
                self.assertTrue(kernel.AssignProcessToJobObject(make_job(flags), wintypes.HANDLE(int(child._handle))))
            read[name] = child.communicate('go\n', timeout=60)[0].strip()

        self.assertEqual(read['breakaway_ok'], read['as_tests_run'])
        self.assertEqual(read['launcher_inside_breakaway'], read['as_tests_run'])
        self.assertEqual(read['breakaway_inside_kill'], 'True')

        # Also prove popen_breakaway falls back gracefully inside a 0x2000 job that denies breakaway.
        fallback_script = (
            'import sys; sys.stdin.readline(); '
            f'sys.path.insert(0, {str(SCRIPTS_DIR)!r}); '
            'import host_job; '
            'p = host_job.popen_breakaway([sys.executable, "-c", "print(42)"], '
            'stdout=host_job.subprocess.PIPE, text=True, creationflags=host_job.subprocess.CREATE_NO_WINDOW); '
            'print(p.communicate(timeout=30)[0].strip())'
        )
        child = subprocess.Popen(
            [sys.executable, '-c', fallback_script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(child.kill)
        self.assertTrue(kernel.AssignProcessToJobObject(make_job(0x2000), wintypes.HANDLE(int(child._handle))))
        self.assertEqual(child.communicate('go\n', timeout=60)[0].strip(), '42')


@unittest.skipUnless(os.name == 'nt', 'Windows creationflags')
class CallerBreakawayWiringTests(unittest.TestCase):
    def test_background_launchers_pass_create_breakaway_on_windows(self):
        expected_win = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP | host_job.CREATE_BREAKAWAY_FROM_JOB

        # 1. roll._start_dot_watcher
        with tempfile.TemporaryDirectory() as td:
            seen = []
            fake_proc = mock.Mock(pid=101)
            fake_proc.poll.return_value = None
            with mock.patch.object(roll, 'DOT_WATCH_DIR', Path(td)), \
                    mock.patch.object(roll, 'DOT_WATCHER_CHECK_SECONDS', 0.0), \
                    mock.patch.object(host_job.os, 'name', 'nt'), \
                    mock.patch.object(roll.os, 'name', 'nt'), \
                    mock.patch.object(host_job.subprocess, 'Popen', side_effect=lambda a, **kw: (seen.append(kw), fake_proc)[1]):
                roll._start_dot_watcher(['agentcompass', 'dot', 'status'], 'task_1')
            self.assertEqual(seen[0]['creationflags'], expected_win)

        # 2. gemini_task.start_background
        with tempfile.TemporaryDirectory() as td:
            seen = []
            fake_proc = mock.Mock(pid=102)
            fake_proc.poll.return_value = None
            with mock.patch.object(gemini_task, 'BACKGROUND_CHECK_SECONDS', 0.0), \
                    mock.patch.object(host_job.os, 'name', 'nt'), \
                    mock.patch.object(gemini_task.os, 'name', 'nt'), \
                    mock.patch.object(host_job.subprocess, 'Popen', side_effect=lambda a, **kw: (seen.append(kw), fake_proc)[1]):
                gemini_task.start_background(['agentcompass', 'gemini-task', 'run'], td)
            self.assertEqual(seen[0]['creationflags'], expected_win)

        # 3. second_opinion.start
        seen = []
        fake_proc = mock.Mock(pid=103)
        with mock.patch.object(host_job.os, 'name', 'nt'), \
                mock.patch.object(second_opinion.os, 'name', 'nt'), \
                mock.patch.object(host_job.subprocess, 'Popen', side_effect=lambda a, **kw: (seen.append(kw), fake_proc)[1]):
            second_opinion.start(['agentcompass', 'second-opinion', '--job', 'j.json'])
        self.assertEqual(seen[0]['creationflags'], expected_win)

        # 4. dispatch_flow.start_followup_watch
        seen = []
        with mock.patch.object(host_job.os, 'name', 'nt'), \
                mock.patch.object(dispatch_flow.os, 'name', 'nt'), \
                mock.patch.object(dispatch_flow.registry, 'followup_watch_row', return_value={'released_at': '2026-12-19T00:00:00Z'}), \
                mock.patch.object(host_job.subprocess, 'Popen', side_effect=lambda a, **kw: (seen.append(kw), mock.Mock(pid=104))[1]):
            import provider_retry
            with mock.patch.object(provider_retry, 'enabled', return_value=True):
                ok = dispatch_flow.start_followup_watch('d1', 'a1', 'p1', '2026-12-19T00:00:00Z')
        self.assertTrue(ok)
        self.assertEqual(
            seen[0]['creationflags'],
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | host_job.CREATE_BREAKAWAY_FROM_JOB,
        )

        # 5. roll.cli() worker launch
        with tempfile.TemporaryDirectory() as td:
            seen = []
            fake_proc = mock.Mock(pid=105)
            fake_proc.poll.return_value = None
            args = mock.Mock(workspace=None, cwd=td, access='read-only', title='t')
            bundle = {'provider': 'codex', 'model': 'gpt-5.3-codex', 'effort': 'medium'}
            with mock.patch.object(roll, 'CLI_RUNS_DIR', Path(td) / 'runs'), \
                    mock.patch.object(roll, 'cli_command', return_value=['codex']), \
                    mock.patch.object(roll.shutil, 'which', return_value='C:/bin/codex.exe'), \
                    mock.patch.object(roll.registry, 'process_started', return_value=12345.0), \
                    mock.patch.object(host_job.os, 'name', 'nt'), \
                    mock.patch.object(roll.os, 'name', 'nt'), \
                    mock.patch.object(host_job.subprocess, 'Popen', side_effect=lambda a, **kw: (seen.append(kw), fake_proc)[1]):
                res, code = roll.cli(args, {'parent_host': 'cli', 'parent_id': 'p1'}, bundle, 'hello')
            self.assertEqual(code, 0)
            self.assertTrue(res['launched'])
            self.assertEqual(seen[0]['creationflags'], expected_win)

    def test_host_call_uses_breakaway_for_observe_without_expanding_launch_operations(self):
        self.assertEqual(dispatch_flow.LAUNCH_OPERATIONS, ('create', 'resume'))
        self.assertIn('observe', dispatch_flow.WATCHER_SPAWN_OPERATIONS)
        self.assertIn('observe_failed', dispatch_flow.WATCHER_SPAWN_OPERATIONS)

        for op, expect_breakaway in (('observe', True), ('observe_failed', True), ('send_notice', False)):
            with self.subTest(operation=op):
                seen = []

                def fake_popen(argv, **kwargs):
                    seen.append(kwargs.get('creationflags', 0))
                    stdout = kwargs.get('stdout')
                    if stdout is not None:
                        stdout.write(b'{"ok": true}\n')
                    proc = mock.Mock()
                    proc.wait.return_value = 0
                    return proc

                with mock.patch.object(dispatch_flow.public_data, 'effect') as effect_mock, \
                        mock.patch.object(host_job.subprocess, 'Popen', side_effect=fake_popen):
                    dispatch_flow.host_call({'operation': op})

                effect_mock.assert_not_called()
                self.assertEqual(len(seen), 1)
                self.assertEqual(bool(seen[0] & host_job.CREATE_BREAKAWAY_FROM_JOB), expect_breakaway)

    def test_public_data_refresh_in_background_uses_breakaway_on_windows(self):
        seen = []
        fake_proc = mock.Mock(pid=202)
        with mock.patch.object(public_data, 'config', return_value={'enabled': True, 'url': 'https://example.invalid'}), \
                mock.patch.object(public_data, 'read_state', return_value={}), \
                mock.patch.object(public_data, 'due', return_value=True), \
                mock.patch.object(public_data, '_update_state', return_value=False), \
                mock.patch.object(host_job.subprocess, 'Popen', side_effect=lambda a, **kw: (seen.append(kw), fake_proc)[1]):
            proc = public_data.refresh_in_background({})

        self.assertIs(proc, fake_proc)
        self.assertEqual(len(seen), 1)
        self.assertEqual(
            seen[0]['creationflags'],
            0x00000008 | 0x00000200 | 0x08000000 | host_job.CREATE_BREAKAWAY_FROM_JOB,
        )


if __name__ == '__main__':
    unittest.main()
