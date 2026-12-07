import contextlib
import io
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

    def test_a_browser_surface_that_is_not_ready_holds_ready_back_and_says_what_the_helper_said(self):
        # Rule (consult_bridge.main, record_outcome, blocker): a failed preflight sends nothing, saves `ui_preflight_failed`
        # with the helper's own `Error:` line, and holds `--check` (and the router's reading) back like a failed model
        # selection; a consultation that is then sent lifts it.
        done = {'id': 'r', 'status': 'completed', 'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'ok'}]}]}
        completed = b'data: ' + json.dumps({'type': 'response.completed', 'response': done}).encode() + b'\n\n'
        said = ['file:///x.mjs:38', ' if(...)throw Error(1)', '', 'Error: Browser surface not ready', '    at file:///x.mjs']
        failed = mock.Mock(returncode=1, stdout=b'{"not_ready":"error"}\n', stderr='\n'.join(said).encode())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'runtime').mkdir()
            (root / 'runtime' / 'launcher-browser.json').write_text('{}', encoding='utf-8')
            with mock.patch.object(consult_bridge.os, 'name', 'nt'), mock.patch.object(consult_bridge.subprocess, 'run',
                                                                                    side_effect=[failed, mock.Mock(returncode=0, stderr=b'')]):
                with self.assertRaisesRegex(consult_bridge.Refusal, 'not ready to send .Browser surface not ready'):
                    self.run_main(root, 'first', completed)
                self.assertEqual(json.loads((root / 'first' / 'state.json').read_text())['status'], 'ui_preflight_failed')
                with mock.patch.object(consult_bridge, 'observed_surface', return_value='error'):
                    self.assertIn('Browser surface not ready', consult_bridge.blocker(root, '6.1.18'))
                self.run_main(root, 'second', completed)
                self.assertIsNone(consult_bridge.blocker(root, '6.1.18'))

    def test_a_surface_still_working_is_waited_for_and_a_failing_hold_ends_when_the_surface_is_observed(self):
        # Rule (consult_bridge.main, blocker): a Browser surface still working on the previous answer is busy, not failing.
        # A send waits for it within the bound it announces, then refuses without a hold; only a surface that is not
        # working and cannot take a prompt holds `ready` back, and that hold ends when the surface is observed ready or busy.
        done = {'id': 'r', 'status': 'completed', 'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'ok'}]}]}
        completed = b'data: ' + json.dumps({'type': 'response.completed', 'response': done}).encode() + b'\n\n'
        busy = mock.Mock(returncode=1, stdout=b'{"not_ready":"running"}\n', stderr=b'Error: Browser surface not ready (running)\n')
        ready = mock.Mock(returncode=0, stdout=b'', stderr=b'')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'runtime').mkdir()
            (root / 'runtime' / 'launcher-browser.json').write_text('{}', encoding='utf-8')
            patched = (mock.patch.object(consult_bridge.os, 'name', 'nt'), mock.patch.object(consult_bridge.time, 'sleep'))
            with patched[0], patched[1] as slept:
                with mock.patch.object(consult_bridge.subprocess, 'run', side_effect=[busy, busy, ready]), \
                        mock.patch.object(sys, 'stderr', io.StringIO()) as told:
                    self.run_main(root, 'waited', completed)
                self.assertEqual(slept.call_count, 2)
                self.assertIn('"wait_up_to_seconds": ', told.getvalue())
                self.assertEqual(json.loads((root / 'waited' / 'state.json').read_text())['status'], 'completed')
                # Still working at the end of the bound: nothing sent, no hold, and the registry does not count it as sent.
                with mock.patch.object(consult_bridge.subprocess, 'run', side_effect=[busy]), \
                        mock.patch.object(consult_bridge, 'BUSY_WAIT_SECONDS', 0), \
                        self.assertRaisesRegex(consult_bridge.Refusal, 'busy, not failing'):
                    self.run_main(root, 'bound', completed, busy_wait=0)
                self.assertEqual(json.loads((root / 'bound' / 'state.json').read_text())['status'], consult_bridge.SURFACE_BUSY)
                self.assertIsNone(consult_bridge.blocker(root, '6.1.18'))
                # A failing surface holds `ready` back until it is observed ready or working.
                consult_bridge.record_outcome(root, {'version': '6.1.18'}, consult_bridge.PREFLIGHT_FAILED, 'Browser surface not ready (error)')
                for seen, held in (('error', True), (None, True), ('ready', False), ('running', False)):
                    with mock.patch.object(consult_bridge, 'observed_surface', return_value=seen):
                        self.assertEqual(consult_bridge.blocker(root, '6.1.18') is not None, held, seen)
                # `--check` reads the surface too: a page that cannot take a prompt is not ready, a working one is.
                for seen, said in (('error', True), ('signed-out', True), ('running', False), ('ready', False), (None, False)):
                    with mock.patch.object(consult_bridge, 'observed_surface', return_value=seen):
                        self.assertEqual(consult_bridge.surface_reason(root) is not None, said, seen)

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
