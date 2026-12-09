import contextlib
import io
from datetime import datetime, timedelta
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error

import pytest
import consult_bridge
from consult_bridge import receive, answer_text


class _WindowsOs:
    name = 'nt'

    def __getattr__(self, member):
        return getattr(os, member)


class CaptureTests(unittest.TestCase):
    @pytest.mark.slow
    def test_cli_sends_one_pinned_pro_request_and_captures_answer(self):
        response = {'id': 'resp_pinned', 'status': 'completed', 'model': 'chatgpt-web/gpt-6-pro',
                    'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': '测试完成'}]}]}
        wire = ('data: ' + json.dumps({'type': 'response.completed', 'response': response}) + '\n\n').encode()
        requests = []
        class Bridge(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                assert self.path == '/healthz'
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'service': 'codex-chatgpt-web', 'mode': 'browser-only',
                                             'accepting_turns': True}).encode())

            def do_POST(self):
                requests.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                self.wfile.write(wire)

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Bridge)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory(prefix='pro consultation ') as folder:
            root = Path(folder)
            prompt = root / 'question.txt'
            prompt.write_text('无敏感信息的测试', encoding='utf-8')
            out = root / 'run'
            (root / 'config.json').write_text(json.dumps({'mode': 'browser-only', 'browserInteractionMode': 'automatic',
                'host': '127.0.0.1', 'port': server.server_port, 'proAvailable': True}))
            env = {k: v for k, v in os.environ.items() if k.upper() in ('SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP')}
            env.update(HOME=str(root), USERPROFILE=str(root), PATH='', PRO_CONSULT_HOME=str(root),
                       PRO_CONSULT_LAUNCHER=str(root / 'not-installed.exe'))
            entry = Path(__file__).resolve().parents[3] / 'agentcompass'
            done = subprocess.run([sys.executable, '-X', 'utf8', str(entry), 'chatgpt-web',
                                   '--prompt', str(prompt), '--out', str(out)], cwd=root, env=env,
                                  capture_output=True, text=True, encoding='utf-8', timeout=20)
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0][0], '/v1/responses')
            payload = requests[0][1]
            self.assertEqual(payload['model'], 'chatgpt-web/gpt-6-pro')
            self.assertEqual(payload['reasoning'], {'effort': 'max'})
            self.assertEqual(payload['tools'], [])
            self.assertEqual(payload['tool_choice'], 'none')
            self.assertEqual(payload['input'][0]['content'][0]['text'], prompt.read_text(encoding='utf-8'))
            self.assertEqual((out / 'response.md').read_text(encoding='utf-8'), '测试完成')
            state = json.loads((out / 'state.json').read_text(encoding='utf-8'))
            self.assertEqual(state['status'], 'completed')
            self.assertEqual(state['requested_model'], payload['model'])

    def test_complete_unicode_and_final_only(self):
        response = {'id': 'resp_test', 'status': 'completed', 'output': [
            {'type': 'message', 'phase': 'commentary', 'content': [{'type': 'output_text', 'text': 'working'}]},
            {'type': 'message', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': '建议与计划'}]}]}
        wire = 'data: ' + json.dumps({'type': 'response.completed', 'response': response}) + '\n\n'
        with tempfile.TemporaryDirectory() as folder:
            result = receive(io.BytesIO(wire.encode()), Path(folder), {})
            self.assertEqual(answer_text(result), '建议与计划')
            self.assertTrue((Path(folder) / 'response.json').exists())

    def test_delta_and_done_are_not_completion(self):
        with tempfile.TemporaryDirectory() as folder:
            wire = b'data: {"type":"response.output_text.delta","delta":"partial"}\n\ndata: [DONE]\n\n'
            with self.assertRaisesRegex(ValueError, 'without response.completed'):
                receive(io.BytesIO(wire), Path(folder), {})

    def test_failure_retains_terminal_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            wire = b'data: {"type":"response.failed","response":{"id":"resp_failed"}}\n\n'
            state = {}
            with self.assertRaisesRegex(ValueError, 'response.failed'):
                receive(io.BytesIO(wire), Path(folder), state)
            self.assertEqual(state['response_id'], 'resp_failed')
            self.assertTrue((Path(folder) / 'terminal.json').exists())

    def test_failed_model_selection_reads_as_one_sentence_and_blocks_ready_for_that_bridge_version(self):
        wire = (b'data: {"type":"response.failed","response":{"id":"r","error":{"code":"model_version_unavailable"}}}'
                + b'\n\n')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = {'bridge_version': '6.1.18', 'created_at': 'then'}
            with self.assertRaises(consult_bridge.Refusal) as caught:
                receive(io.BytesIO(wire), root, state)
            self.assertIn('update ChatGPT Web', str(caught.exception))
            self.assertNotIn('Traceback', str(caught.exception))
            consult_bridge.record_outcome(root, {'version': '6.1.18'}, state['error_code'])
            self.assertIsNotNone(consult_bridge.blocker(root, '6.1.18'))
            self.assertIsNone(consult_bridge.blocker(root, '6.2.1'))
            consult_bridge.record_outcome(root, {'version': '6.1.18'}, None)
            self.assertIsNone(consult_bridge.blocker(root, '6.1.18'))

    def run_main(self, root, name, wire, version='6.1.18', busy_wait=None):
        (root / 'prompt.md').write_text('question', encoding='utf-8')
        argv = ['consult_bridge.py', '--prompt', str(root / 'prompt.md'), '--out', str(root / name),
                *(['--busy-wait', str(busy_wait)] if busy_wait is not None else [])]
        with mock.patch.object(sys, 'argv', argv), mock.patch.object(consult_bridge, 'bridge_home', return_value=root):
            with mock.patch.object(consult_bridge, 'ensure_connection', return_value=('http://127.0.0.1:1', {'version': version})):
                with mock.patch.object(consult_bridge.urllib.request, 'urlopen', return_value=contextlib.nullcontext(io.BytesIO(wire))):
                    consult_bridge.main()

    def test_main_records_a_failed_selection_and_a_completed_run_clears_it(self):
        failed = (b'data: {"type":"response.failed","response":{"id":"r","error":{"code":"model_version_unavailable"}}}'
                  + b'\n\n')
        done = {'id': 'r2', 'status': 'completed', 'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'ok'}]}]}
        completed = b'data: ' + json.dumps({'type': 'response.completed', 'response': done}).encode() + b'\n\n'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(consult_bridge.Refusal):
                self.run_main(root, 'first', failed)
            record = json.loads((root / consult_bridge.LAST_FILE).read_text(encoding='utf-8'))
            self.assertTrue(record['blocked_until'])
            self.assertIsNotNone(consult_bridge.blocker(root, '6.1.18'))
            self.run_main(root, 'second', completed)
            self.assertIsNone(json.loads((root / consult_bridge.LAST_FILE).read_text(encoding='utf-8'))['blocked_until'])
            self.assertIsNone(consult_bridge.blocker(root, '6.1.18'))

    def test_a_pushed_transfer_ends_when_nothing_is_sent(self):
        # Rule (main): after the transfer push, every way out before the request is sent removes the branch.
        pushed = {'repo': 'owner/dot-transfer', 'branch': 'agentcompass/j'}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'prompt.md').write_text('question', encoding='utf-8')
            argv = ['consult_bridge.py', '--prompt', str(root / 'prompt.md'), '--out', str(root / 'run'),
                    '--transfer-plan', str(root / 'plan.json')]
            with mock.patch.object(sys, 'argv', argv), mock.patch.object(consult_bridge, 'bridge_home', return_value=root), \
                    mock.patch.object(consult_bridge, 'ensure_connection', return_value=('http://127.0.0.1:1', {'version': '1'})), \
                    mock.patch.object(consult_bridge, 'push_transfer', return_value=pushed), \
                    mock.patch.object(consult_bridge, 'record_submission', side_effect=OSError('locked')), \
                    mock.patch.object(consult_bridge, 'transfer_done') as done, \
                    mock.patch.object(consult_bridge.urllib.request, 'urlopen', side_effect=AssertionError('sent')):
                with self.assertRaisesRegex(consult_bridge.Refusal, 'nothing was sent'):
                    consult_bridge.main()
            done.assert_called_once_with(pushed)

    def test_an_unreadable_or_contended_record_never_fails_the_client(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # A time without a zone reads as UTC (like account_state._time); any other record reads as none; none raises.
            for text, blocked in (('{"blocked_until": "2999-01-01T00:00:00", "bridge_version": "1"}', True),
                                  ('{"blocked_until": 5, "bridge_version": "1"}', False), ('[]', False), ('not json', False)):
                (root / consult_bridge.LAST_FILE).write_text(text, encoding='utf-8')
                self.assertEqual(consult_bridge.blocker(root, '1') is not None, blocked, text)
            with mock.patch.object(consult_bridge.os, 'replace', side_effect=PermissionError('busy')):
                consult_bridge.record_outcome(root, {'version': '1'}, consult_bridge.SELECTION_FAILED)
            self.assertEqual([p.name for p in root.iterdir()], [consult_bridge.LAST_FILE])

    def test_existing_out_folder_and_stopped_bridge_are_plain_refusals(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'prompt.md').write_text('question', encoding='utf-8')
            (root / 'run').mkdir()
            argv = ['consult_bridge.py', '--prompt', str(root / 'prompt.md'), '--out', str(root / 'run')]
            with mock.patch.object(sys, 'argv', argv):
                with mock.patch.object(consult_bridge, 'bridge_home', return_value=root):
                    with mock.patch.object(consult_bridge, 'ensure_connection', return_value=('http://127.0.0.1:1', {})):
                        with self.assertRaisesRegex(consult_bridge.Refusal, 'already exists'):
                            consult_bridge.main()
            with mock.patch.object(consult_bridge, 'connection', side_effect=urllib.error.URLError('refused')):
                with mock.patch.object(consult_bridge, 'launcher_command', return_value=None):
                    with self.assertRaisesRegex(consult_bridge.Refusal, 'not running'):
                        consult_bridge.ensure_connection(root)

    def test_native_capabilities_option_changes_only_the_instructions_and_is_off_by_default(self):
        sent = []

        def capture(request, timeout):
            sent.append(json.loads(request.data))
            raise urllib.error.URLError('stop here')

        for flags in ([], ['--native-capabilities']):
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / 'prompt.md').write_text('question', encoding='utf-8')
                argv = ['consult_bridge.py', '--prompt', str(root / 'prompt.md'), '--out', str(root / 'run'), *flags]
                with mock.patch.object(sys, 'argv', argv), mock.patch.object(consult_bridge, 'bridge_home', return_value=root):
                    with mock.patch.object(consult_bridge, 'ensure_connection', return_value=('http://127.0.0.1:1', {})):
                        with mock.patch.object(consult_bridge.urllib.request, 'urlopen', side_effect=capture):
                            with self.assertRaises(consult_bridge.Refusal):
                                consult_bridge.main()
                self.assertEqual(json.loads((root / 'run' / 'state.json').read_text())['native_capabilities'], bool(flags))
        self.assertEqual(sent[0]['instructions'], consult_bridge.INSTRUCTIONS)
        self.assertEqual(sent[1]['instructions'], consult_bridge.NATIVE_INSTRUCTIONS)
        self.assertEqual({k: v for k, v in sent[0].items() if k not in ('instructions', 'prompt_cache_key', 'client_metadata', 'input')},
                         {k: v for k, v in sent[1].items() if k not in ('instructions', 'prompt_cache_key', 'client_metadata', 'input')})

    def test_reading_a_repository_grants_reading_only_and_the_note_ends_the_saved_answer(self):
        # Rule (consult_bridge.main): --read-repository swaps the advice-only instruction for the one that lets ChatGPT read
        # the named repository and run nothing (and cannot be given with the wider native grant); --answer-note text ends
        # response.md, so the parent who collects the answer reads what kind of answer it is. Neither is on by default.
        sent = []
        done = {'id': 'r', 'status': 'completed', 'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'the review'}]}]}
        wire = b'data: ' + json.dumps({'type': 'response.completed', 'response': done}).encode() + b'\n\n'

        def capture(request, timeout):
            sent.append(json.loads(request.data))
            return contextlib.nullcontext(io.BytesIO(wire))

        for flags in ([], ['--read-repository', '--answer-note', 'ran nothing']):
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / 'prompt.md').write_text('question', encoding='utf-8')
                argv = ['consult_bridge.py', '--prompt', str(root / 'prompt.md'), '--out', str(root / 'run'), *flags]
                with mock.patch.object(sys, 'argv', argv), mock.patch.object(consult_bridge, 'bridge_home', return_value=root):
                    with mock.patch.object(consult_bridge, 'ensure_connection', return_value=('http://127.0.0.1:1', {})):
                        with mock.patch.object(consult_bridge.urllib.request, 'urlopen', side_effect=capture):
                            consult_bridge.main()
                self.assertEqual((root / 'run' / 'response.md').read_text(encoding='utf-8'),
                                 'the review' + ('\n\n---\nran nothing\n' if flags else ''))
        self.assertEqual(sent[0]['instructions'], consult_bridge.INSTRUCTIONS)
        self.assertEqual(sent[1]['instructions'], consult_bridge.READ_INSTRUCTIONS)
        self.assertIn('Do not run code', consult_bridge.READ_INSTRUCTIONS)
        with mock.patch.object(sys, 'argv', ['consult_bridge.py', '--read-repository', '--native-capabilities']):
            with self.assertRaises(SystemExit):
                consult_bridge.main()

    DONE = {'id': 'r', 'status': 'completed', 'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'ok'}]}]}
    COMPLETED = b'data: ' + json.dumps({'type': 'response.completed', 'response': DONE}).encode() + b'\n\n'

    def surface_home(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / 'runtime').mkdir()
        (root / 'runtime' / 'launcher-browser.json').write_text('{}', encoding='utf-8')
        return root

    def preflight_said(self, status, error):
        """What the preflight helper leaves when it fails: its `not_ready` line (when it saw a status) and its `Error:` line."""
        return mock.Mock(returncode=1, stdout=(json.dumps({'not_ready': status}) + '\n').encode() if status else b'',
                         stderr=f'file:///x.mjs:38\n\nError: {error}\n    at file:///x.mjs'.encode())

    def test_a_browser_surface_that_is_not_ready_holds_ready_back_and_says_what_the_helper_said(self):
        # Rule (consult_bridge.main, record_outcome, blocker): a failed preflight sends nothing, saves `ui_preflight_failed`
        # with the helper's own `Error:` line and the status it saw, and holds `--check` (and the router's reading) back
        # like a failed model selection; a consultation that is then sent lifts it.
        root = self.surface_home()
        failed = self.preflight_said('error', 'Browser surface not ready (error)')
        with mock.patch.object(consult_bridge, 'user_env', os.environ.get), \
                mock.patch.object(consult_bridge, 'os', _WindowsOs()), mock.patch.object(consult_bridge, 'observed_surface', return_value='ready'), \
                mock.patch.object(consult_bridge.subprocess, 'run', side_effect=[failed, mock.Mock(returncode=0, stderr=b'')]):
            with self.assertRaisesRegex(consult_bridge.Refusal, 'not ready to send .Browser surface not ready'):
                self.run_main(root, 'first', self.COMPLETED)
            self.assertEqual(json.loads((root / 'first' / 'state.json').read_text())['status'], 'ui_preflight_failed')
            self.assertEqual(json.loads((root / consult_bridge.LAST_FILE).read_text())['surface_status'], 'error')
            with mock.patch.object(consult_bridge, 'observed_surface', return_value='error'):
                self.assertIn('Browser surface not ready', consult_bridge.blocker(root, '6.1.18'))
            self.run_main(root, 'second', self.COMPLETED)
            self.assertIsNone(consult_bridge.blocker(root, '6.1.18'))

    def test_a_preflight_hold_ends_only_by_what_caused_it(self):
        # Rule (consult_bridge.blocker, record_outcome): the record keeps the cause. A hold set by a status the surface
        # showed ends when that status is observed ready or working; a helper failure with no status (no control found, no
        # answer in time) is not tested by looking at the surface, so it ends by its time or by a send that gets through.
        root = self.surface_home()
        health = {'version': '6.1.18'}
        for status, lifted_by in (('error', ('ready', 'running', 'loading')), (None, ())):
            consult_bridge.record_outcome(root, health, consult_bridge.PREFLIGHT_FAILED, 'x', status=status)
            for seen in ('ready', 'running', 'loading', 'error', None):
                with mock.patch.object(consult_bridge, 'observed_surface', return_value=seen):
                    self.assertEqual(consult_bridge.blocker(root, '6.1.18') is None, seen in lifted_by, (status, seen))
        # The helper failed without a status: the next send that gets through the preflight ends it.
        failed = self.preflight_said(None, 'No unique observed Browser navigation control')
        with mock.patch.object(consult_bridge, 'user_env', os.environ.get), \
                mock.patch.object(consult_bridge, 'os', _WindowsOs()), mock.patch.object(consult_bridge, 'observed_surface', return_value='ready'), \
                mock.patch.object(consult_bridge.subprocess, 'run', side_effect=[failed, mock.Mock(returncode=0, stderr=b'')]):
            with self.assertRaises(consult_bridge.Refusal):
                self.run_main(root, 'first', self.COMPLETED)
            self.assertIsNone(json.loads((root / consult_bridge.LAST_FILE).read_text()).get('surface_status'))
            self.assertIsNotNone(consult_bridge.blocker(root, '6.1.18'))
            self.run_main(root, 'second', self.COMPLETED)
            self.assertIsNone(consult_bridge.blocker(root, '6.1.18'))

    def test_a_wait_for_a_working_surface_only_looks_and_a_wait_that_ends_holds_the_route_for_a_stated_time(self):
        # Rule (consult_bridge.main, blocker): the wait polls with the read-only observation and runs the preflight, which
        # clicks, once, when the surface reads ready. A wait that reaches its bound sends nothing and takes the route out for
        # BUSY_HOLD_MINUTES (the router and `--check` read the hold), ended by that time or by the surface observed ready.
        root = self.surface_home()
        ready = mock.Mock(returncode=0, stdout=b'', stderr=b'')
        with mock.patch.object(consult_bridge, 'user_env', os.environ.get), \
                mock.patch.object(consult_bridge, 'os', _WindowsOs()), mock.patch.object(consult_bridge.time, 'sleep') as slept:
            with mock.patch.object(consult_bridge, 'observed_surface', side_effect=['running', 'loading', 'ready']), \
                    mock.patch.object(consult_bridge.subprocess, 'run', side_effect=[ready]) as clicked, \
                    mock.patch.object(sys, 'stderr', io.StringIO()) as told:
                self.run_main(root, 'waited', self.COMPLETED)
            self.assertEqual((slept.call_count, clicked.call_count), (2, 1))
            self.assertIn('"wait_up_to_seconds": ', told.getvalue())
            with mock.patch.object(consult_bridge, 'observed_surface', return_value='running'), \
                    mock.patch.object(consult_bridge.subprocess, 'run') as clicked, \
                    self.assertRaisesRegex(consult_bridge.Refusal, 'busy, not failing.*out until'):
                self.run_main(root, 'bound', self.COMPLETED, busy_wait=0)
            clicked.assert_not_called()
        self.assertEqual(json.loads((root / 'bound' / 'state.json').read_text())['status'], consult_bridge.SURFACE_BUSY)
        record = json.loads((root / consult_bridge.LAST_FILE).read_text())
        hold = datetime.fromisoformat(record['blocked_until']) - datetime.fromisoformat(record['at'])
        self.assertEqual(hold, timedelta(minutes=consult_bridge.BUSY_HOLD_MINUTES))
        for seen, held in (('running', True), (None, True), ('ready', False)):
            with mock.patch.object(consult_bridge, 'observed_surface', return_value=seen):
                self.assertEqual(consult_bridge.blocker(root, '6.1.18') is not None, held, seen)
        # `--check` reads a page that cannot take a prompt as not ready, a working one as a wait.
        for seen, said in (('error', True), ('signed-out', True), ('running', False), ('ready', False), (None, False)):
            with mock.patch.object(consult_bridge, 'observed_surface', return_value=seen):
                self.assertEqual(consult_bridge.surface_reason(root) is not None, said, seen)

    def failure(self, code, streamed=False, text=None):
        events = [{'type': 'response.output_text.delta', 'delta': 'x'}] if streamed else []
        output = [{'type': 'message', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': text}]}] if text else []
        events.append({'type': 'response.failed', 'response': {'id': 'r', 'output': output,
                                                               'error': {'code': code, 'message': 'it failed'}}})
        return b''.join(b'data: ' + json.dumps(e).encode() + b'\n\n' for e in events)

    def test_a_failure_before_the_page_took_the_prompt_says_nothing_was_sent_and_one_the_events_cannot_place_says_so(self):
        # Rule (consult_bridge.receive, main): a bridge failure at the composer's controls with nothing streamed was not
        # sent (state `not_sent`, plain refusal, may be sent again); an output event or kept text means it was submitted;
        # any other failure does not say, so it keeps "do not resend" and says the bridge could not tell.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaisesRegex(consult_bridge.NotSent, 'nothing was sent.*may be sent again'):
            self.run_main(root, 'a', self.failure('chatgpt_effort_locked'))
        self.assertEqual(json.loads((root / 'a' / 'state.json').read_text())['status'], 'not_sent')
        with self.assertRaisesRegex(consult_bridge.NotSent, 'nothing was sent'):
            self.run_main(root, 'b', self.failure(consult_bridge.SELECTION_FAILED))
        self.assertEqual(json.loads((root / 'b' / 'state.json').read_text())['status'], 'not_sent')
        with mock.patch('sys.stdout', new=io.StringIO()):
            with self.assertRaisesRegex(consult_bridge.Incomplete, 'was submitted'):
                self.run_main(root, 'c', self.failure('chatgpt_effort_locked', streamed=True))
            with self.assertRaisesRegex(consult_bridge.Incomplete, 'could not tell.*Do not resend: it may already be submitted'):
                self.run_main(root, 'd', self.failure('upstream_server_error'))
            with self.assertRaisesRegex(consult_bridge.Incomplete, 'was submitted'):
                self.run_main(root, 'e', self.failure('upstream_server_error', text='cut'))
        states = {n: json.loads((root / n / 'state.json').read_text()) for n in 'cde'}
        self.assertEqual([(s['status'], s['submission']) for s in states.values()],
                         [('incomplete', 'sent'), ('incomplete', 'unknown'), ('incomplete', 'sent')])

    def test_an_answer_the_bridge_could_not_capture_whole_is_incomplete_and_kept_apart_from_an_answer(self):
        # Rule (consult_bridge.receive, main): a response.failed that carries text keeps it as `partial-response.md` marked
        # incomplete, never as `response.md`; the run is `incomplete`, tells the parent where the text is, and says do
        # not resend a prompt already submitted.
        event = {'type': 'response.failed', 'response': {'id': 'r', 'status': 'failed',
                 'output': [{'type': 'message', 'phase': 'commentary', 'content': [{'type': 'output_text', 'text': 'notice'}]},
                            {'type': 'message', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': 'cut off in'}]}],
                 'error': {'code': 'browser_stream_inconsistent', 'message': 'final DOM could not be aligned'}}}
        wire = b'data: ' + json.dumps(event).encode() + b'\n\n'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with mock.patch('sys.stdout', new=io.StringIO()) as said, \
                    self.assertRaisesRegex(consult_bridge.Incomplete, 'Do not resend.*partial-response.md|partial-response.md.*Do not resend'):
                self.run_main(root, 'run', wire)
            state = json.loads((root / 'run' / 'state.json').read_text())
            self.assertEqual((state['status'], state['answer_complete'], state['do_not_resend']), ('incomplete', False, True))
            partial = (root / 'run' / 'partial-response.md').read_text(encoding='utf-8')
            self.assertTrue(partial.startswith('INCOMPLETE:'))
            self.assertIn('cut off in', partial)
            self.assertNotIn('notice', partial)
            self.assertFalse((root / 'run' / 'response.md').exists())
            self.assertIn('"status": "incomplete"', said.getvalue())

    def test_tools_are_never_accepted_as_advice(self):
        with self.assertRaisesRegex(ValueError, 'non-advisory'):
            answer_text({'status': 'completed', 'output': [{'type': 'function_call'}]})

    def test_empty_answer_not_success(self):
        with self.assertRaisesRegex(ValueError, 'no answer'):
            answer_text({'status': 'completed', 'output': []})


if __name__ == '__main__':
    unittest.main()
