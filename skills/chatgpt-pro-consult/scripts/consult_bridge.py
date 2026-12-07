"""Advice-only client for the isolated codex-chatgpt-web Browser-only bridge.

Only the selected UTF-8 prompt is sent. No Codex harness, OAuth file or tools.
Uses the public local Responses endpoint, never ChatGPT private endpoints.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
import urllib.request
import urllib.error
import uuid

# Configuration comes from the environment; nothing about a particular installation is built in.
HOME_ENV = 'PRO_CONSULT_HOME'            # required: the bridge's isolated home with config.json
LAUNCHER_ENV = 'PRO_CONSULT_LAUNCHER'    # optional: starts the bridge with its isolated profile
LAUNCHER_ARGS_ENV = 'PRO_CONSULT_LAUNCHER_ARGS'
START_WAIT_SECONDS = 90
# What the last consultation proved is kept in the bridge home; provider_inventory.consult_blocker reads the same file.
LAST_FILE = 'last-consultation.json'
# Every prompt this client hands to the bridge is appended here before it is sent, whichever entry ran the client (roll's
# next_argv or `agentcompass chatgpt-web --prompt` directly); dispatch_registry.consult_submissions counts the account's
# cadence from it. A `not_sent` line for the same request takes the seat back when the bridge says nothing was sent.
SUBMISSIONS_FILE = 'submissions.jsonl'
SELECTION_FAILED = 'model_version_unavailable'   # the bridge's code when it cannot select and verify the model
PREFLIGHT_FAILED = 'ui_preflight_failed'         # this client's code when the app's Browser surface is not ready to send
SURFACE_BUSY = 'ui_surface_busy'                 # this client's code when the surface was still working at the wait's end
BLOCKING = (SELECTION_FAILED, PREFLIGHT_FAILED, SURFACE_BUSY)   # the codes that hold `ready` back
# The bridge's own failures at the composer's controls, raised before the prompt is placed: nothing was sent.
NOT_SENT_CODES = (SELECTION_FAILED, 'chatgpt_model_controls_unavailable', 'chatgpt_effort_locked')
BUSY_HOLD_MINUTES = 30                           # the launcher keeps a finished turn's tab this long (RETAINED_TURN_TAB_TTL_MS)
BUSY_STATUSES = ('running', 'loading', 'active_request')   # the launcher's words (and the bridge's) for work in progress
FAILING_STATUSES = ('error', 'signed-out')          # what the launcher shows when the page cannot take a prompt
BUSY_WAIT_SECONDS = 600                          # how long a send waits for a surface still working on the previous answer
BUSY_POLL_SECONDS = 10
# A failed selection holds `ready` back until the bridge version changes or this long has passed: the declared cadence
# of consultations is 5 per 12 hours, so one window.
BLOCK_HOURS = 12
# The legacy /pro alias leaves the browser model family unpinned. Use the skill's
# declared GPT-6 Pro target; the bridge verifies model family and Pro before send.
MODEL = 'chatgpt-web/gpt-6-pro'
INSTRUCTIONS = ('Provide consultation and planning advice only. Do not execute actions or '
                'request tools. Separate supplied facts, assumptions and inferences. Compare '
                'meaningful alternatives, identify failure cases and unresolved questions, '
                'and suggest verification steps. The parent agent owns implementation and decisions.')
# --native-capabilities: the bridge's read-only transport already tells ChatGPT to use its own tools (browsing, a connected
# GitHub connector, its code sandbox); only the instruction above forbade them. This one lifts that and keeps the rest.
NATIVE_INSTRUCTIONS = ('Provide consultation and planning advice. You may use the ChatGPT-native capabilities of this '
                       'conversation (web browsing, a connected GitHub connector, your own code sandbox) to read '
                       'public or connected sources and to run code in that sandbox; use them only to read and '
                       'compute, never to change anything outside this conversation. State exactly which access you '
                       'used for each fact and what any attempt returned; when a capability is unavailable or '
                       'refused, say so and do not substitute memory or a guess. Separate supplied facts, '
                       'assumptions and inferences, compare meaningful alternatives, and identify failure cases. The '
                       'parent agent owns implementation and decisions.')
# --read-repository: the narrower of the two. ChatGPT may read the repository the prompt names through its own connector
# (and the web) and nothing else: its code sandbox is not used, so the answer is advice from a reader that ran nothing.
READ_INSTRUCTIONS = ('Provide consultation and code-review advice. You may use the ChatGPT-native capabilities of this '
                     'conversation (a connected GitHub connector, web browsing) only to read the repository the prompt '
                     'names, at the commit it names. Do not run code, tests or commands in any sandbox, and change '
                     'nothing outside this conversation. State exactly which access you used for each fact and what any '
                     'attempt returned; when a file or a capability is unavailable or refused, mark it "not read" and do '
                     'not substitute memory or a guess. Separate supplied facts, assumptions and inferences, and '
                     'identify failure cases. The parent agent owns implementation and decisions.')


class Refusal(ValueError):
    """A failure the caller reads as one plain sentence saying what to do."""


class NotSent(Refusal):
    """A consultation the bridge failed before the page took the prompt: nothing was sent, and it may be sent again."""


class Incomplete(Refusal):
    """A prompt that was, or may have been, submitted and whose answer the bridge could not hand over whole: not a
    success, and not a reason to resend. `sent` is whether the events say the page took it."""
    def __init__(self, text, sent):
        super().__init__(text)
        self.sent = sent


def save(path, data):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, path)


def user_env(name):
    """Process environment, falling back to the Windows user environment for older processes."""
    value = os.environ.get(name)
    if not value and os.name == 'nt':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
                value = winreg.QueryValueEx(key, name)[0]
        except OSError:
            pass
    return os.path.expandvars(value) if value else None


def bridge_home():
    """The bridge home, as the router resolves it too (env_vars.consult_home_setting): the submissions record this client
    writes there is read from the same folder."""
    scripts = str(Path(__file__).resolve().parents[2] / 'agent-compass' / 'scripts')
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import env_vars
    value = env_vars.consult_home_setting()
    if not value:
        raise ValueError(f'{HOME_ENV} is not configured; set it to the bridge home containing config.json.')
    return value


def connection(home):
    config = json.loads((home / 'config.json').read_text(encoding='utf-8'))
    if config.get('mode') != 'browser-only' or config.get('browserInteractionMode') != 'automatic':
        raise ValueError('The consultation bridge must be automatic Browser-only mode.')
    if config.get('host') != '127.0.0.1' or not isinstance(config.get('port'), int):
        raise ValueError('Expected an isolated loopback bridge.')
    base = f"http://127.0.0.1:{config['port']}"
    with urllib.request.urlopen(base + '/healthz', timeout=5) as response:
        health = json.load(response)
    if health.get('service') != 'codex-chatgpt-web' or health.get('mode') != 'browser-only':
        raise ValueError('Unexpected bridge service or tools-enabled mode.')
    if not health.get('accepting_turns', False):
        raise ValueError('Bridge is draining; no request submitted.')
    if not config.get('proAvailable'):
        raise ValueError('Setup has not detected Pro; refresh account capabilities after login.')
    return base, health


def last_record(home):
    try:
        record = json.loads((home / LAST_FILE).read_text(encoding='utf-8'))
        return record if isinstance(record, dict) else None
    except (OSError, ValueError):
        return None


def blocker(home, version):
    """The sentence saying why the bridge cannot be called ready, or None. Ends by time or by a new bridge version."""
    try:
        record = json.loads((home / LAST_FILE).read_text(encoding='utf-8'))
        until = datetime.fromisoformat(record['blocked_until'])
        until = until if until.tzinfo else until.replace(tzinfo=timezone.utc)   # as account_state._time reads a naive time
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if datetime.now(timezone.utc) >= until or record.get('bridge_version') != version:
        return None
    if record.get('code') == PREFLIGHT_FAILED:
        # Only a hold whose cause was a status the surface showed ends by that status changing; one the helper failed
        # without a status (no control found, no answer in time) ends by its time or by a send that gets through.
        if record.get('surface_status') and observed_surface(home) in ('ready', *BUSY_STATUSES):
            return None
        return preflight_sentence(version, record.get('at'), record.get('detail'), bool(record.get('surface_status')))
    if record.get('code') == SURFACE_BUSY:
        if observed_surface(home) == 'ready':
            return None
        return busy_hold_sentence(record.get('detail'), until)
    return selection_sentence(version, record.get('at'))


def observed_surface(home):
    """What the launcher says the Browser surface is now (`ready`, `running`, ...), read-only, or None when it cannot be
    observed."""
    helper = Path(__file__).with_name('browser_surface_observe.mjs')
    if not (home / 'runtime' / 'launcher-browser.json').is_file():
        return None
    try:
        out = subprocess.run(['node', str(helper), '--home', str(home)], capture_output=True, timeout=20,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return json.loads(out.stdout.decode('utf-8').strip().splitlines()[-1]).get('browser_status') if out.returncode == 0 else None
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def surface_reason(home):
    """The sentence saying the Browser surface shows a state a send would fail on now, or None. A surface that is ready,
    working on an answer, or not observable is not reported here: a send waits for the first two and the third is told by
    the send itself."""
    seen = observed_surface(home)
    if seen not in FAILING_STATUSES:
        return None
    return (f'The ChatGPT Web Browser surface shows "{seen}" and would not take a prompt; nothing was sent. Restart '
            'ChatGPT Web from the AgentCompass tray (Hosted Services); this reads again as ready once the page does.')


def preflight_sentence(version, at, detail, by_status=False):
    return (f'The ChatGPT Web Browser surface was not ready to send ({detail or "no detail"}; bridge {version}, failed {at}); '
            'nothing was sent. Restart ChatGPT Web from the AgentCompass tray (Hosted Services), then retry. This clears '
            + ('when the surface is observed ready or working, ' if by_status else '')
            + f'on the next consultation that is sent, when the bridge version changes, or after {BLOCK_HOURS} hours.')


def busy_sentence(waited, seen, until):
    return (f'The ChatGPT Web Browser surface was still working on an earlier answer after {waited} s (it showed '
            f'"{seen}"); nothing was sent. It is busy, not failing: the route is out until {until:%H:%M} UTC '
            f'({BUSY_HOLD_MINUTES} minutes) or until the surface is observed ready; run this again then.')


def busy_hold_sentence(detail, until):
    return (f'The ChatGPT Web Browser surface is still working on an earlier answer ({detail or "busy"}); nothing was sent. '
            f'The route is out until {until:%H:%M} UTC or until the surface is observed ready.')


def selection_sentence(version, at):
    return (f'ChatGPT Web cannot select and verify GPT-6 Pro in its browser (bridge {version}, failed {at}); '
            'nothing was sent. The model picker of the ChatGPT page does not match what this bridge version expects: '
            'update ChatGPT Web from the AgentCompass tray (Update), then retry. This clears when the bridge version '
            f'changes or after {BLOCK_HOURS} hours.')


def record_outcome(home, health, code, detail=None, status=None):
    """Keep the last consultation's result: a failed model selection or surface blocks `ready`, a completed answer lifts
    it. `status` is the surface status that caused a preflight failure, when it was one (the record keeps the cause)."""
    now = datetime.now(timezone.utc)
    blocked = code in BLOCKING
    hold = timedelta(minutes=BUSY_HOLD_MINUTES) if code == SURFACE_BUSY else timedelta(hours=BLOCK_HOURS)
    record = {'at': now.isoformat(), 'outcome': 'completed' if code is None else 'failed', 'code': code,
              'bridge_version': health.get('version'), **({'detail': detail} if detail else {}),
              **({'surface_status': status} if status else {}),
              'blocked_until': (now + hold).isoformat() if blocked else None}
    # Advisory: a write another consultation or a reader got in the way of is lost, never a failed consultation. Each
    # writer has its own temporary name, so two at once cannot take the same one.
    temporary = home / f'{LAST_FILE}.{os.getpid()}.tmp'
    try:
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(temporary, home / LAST_FILE)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def record_submission(home, event, request_id, out=None):
    """Append one line to the bridge home's submissions record. `submitted` is written before the request leaves, so the
    count is true at the moment of sending; an OSError is the caller's: a prompt that cannot be recorded is not sent."""
    line = {'event': event, 'at': datetime.now(timezone.utc).isoformat(), 'request_id': request_id,
            **({'model': MODEL, 'out': os.path.abspath(out)} if event == 'submitted' else {})}
    with open(home / SUBMISSIONS_FILE, 'a', encoding='utf-8', newline='\n') as record:
        record.write(json.dumps(line, ensure_ascii=False) + '\n')


def launcher_command():
    value = user_env(LAUNCHER_ENV)
    if not value:
        return None
    launcher = Path(value).expanduser()
    if not launcher.is_file():
        return None
    extra = shlex.split(user_env(LAUNCHER_ARGS_ENV) or '', posix=os.name != 'nt')
    if launcher.suffix.lower() == '.ps1':
        return ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
                '-File', str(launcher), *extra]
    return [str(launcher), *extra]


def ensure_connection(home):
    """Connect, starting the bridge through its configured launcher if it is not running."""
    try:
        return connection(home)
    except urllib.error.URLError:
        command = launcher_command()
        if not command:
            raise Refusal('The ChatGPT Web bridge is not running. Start it from the AgentCompass tray '
                          '(Hosted Services, ChatGPT Web) and run this again; nothing was sent.')
    # Only the configured launcher carries the isolated profile; the upstream app's default
    # shortcut can open a different, logged-out profile.
    print(json.dumps({'status': 'starting_bridge', 'launcher': user_env(LAUNCHER_ENV)}), file=sys.stderr, flush=True)
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    deadline = time.monotonic() + START_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(3)
        try:
            return connection(home)
        except urllib.error.URLError:
            continue
    raise Refusal(f'Started the bridge launcher, but the bridge was not ready within {START_WAIT_SECONDS}s. '
                     'If it needs login, ask the user to sign in through the bridge\'s own profile. '
                     'Do not start the upstream app directly.')


def message_text(response, final_only=False):
    messages = [item for item in response.get('output', []) if item.get('type') == 'message']
    final = [item for item in messages if item.get('phase') == 'final_answer'] or ([] if final_only else messages)
    return '\n\n'.join(part['text'] for item in final for part in item.get('content', [])
                       if part.get('type') == 'output_text' and isinstance(part.get('text'), str))


def answer_text(response):
    if response.get('status') != 'completed':
        raise ValueError('No completed response received.')
    if any(item.get('type') not in ('message', 'reasoning') for item in response.get('output', [])):
        raise ValueError('Unexpected non-advisory output; no tool is executed.')
    text = message_text(response)
    if not text.strip():
        raise ValueError('Completed response has no answer text.')
    return text


def receive(stream, directory, state):
    """Persist SSE before interpretation; EOF/deltas alone never count as success."""
    with (directory / 'events.sse').open('wb') as log:
        data = []
        streamed = False        # an output event came before a failure: the page took the prompt
        for raw in stream:
            log.write(raw)
            log.flush()
            line = raw.decode('utf-8').rstrip('\r\n')
            if line.startswith('data:'):
                data.append(line[5:].lstrip())
            elif not line and data:
                payload = '\n'.join(data)
                data = []
                if payload == '[DONE]':
                    continue
                event = json.loads(payload)
                kind = event.get('type', '')
                response = event.get('response', {})
                streamed = streamed or kind.startswith('response.output') or '.delta' in kind
                if response.get('id'):
                    state['response_id'] = response['id']
                    save(directory / 'state.json', state)
                if kind in ('response.failed', 'response.incomplete', 'error'):
                    save(directory / 'terminal.json', event)
                    code = (response.get('error') or event.get('error') or {}).get('code')
                    state['error_code'] = code
                    message = (response.get('error') or event.get('error') or {}).get('message')
                    if code == SELECTION_FAILED:
                        raise NotSent(selection_sentence(state.get('bridge_version'), state.get('created_at')))
                    if code in NOT_SENT_CODES and not streamed:
                        raise NotSent(f'The ChatGPT Web bridge could not set up the page ({code}: {message or "no message"}); '
                                      'nothing was sent, and the prompt may be sent again once that is fixed.')
                    kept = message_text(response, final_only=True).strip()
                    sent = bool(kept) or streamed or code == 'chatgpt_submitted_turn_failed'
                    if kept:
                        (directory / 'partial-response.md').write_text(
                            f'INCOMPLETE: the bridge could not capture this answer whole ({code}); it stops where the '
                            f'capture failed and is not the answer.\n\n{kept}\n', encoding='utf-8')
                    raise Incomplete(
                        ('The ChatGPT Web consultation was submitted, but its answer could not be captured whole '
                         if sent else
                         'The ChatGPT Web bridge reported a failure and its events do not say whether the page took the '
                         'prompt: the bridge could not tell, so it may have been submitted ')
                        + f'({code or kind}: {message or "no message"}). '
                        + (f'The text that arrived, which stops where the capture failed, is in '
                           f'{directory / "partial-response.md"}: read it as incomplete, it is not the answer. ' if kept
                           else 'No answer text was kept. ')
                        + f'Do not resend: {"the prompt was already submitted" if sent else "it may already be submitted"} '
                          f'(see {directory / "state.json"}).', sent)
                if kind == 'response.completed':
                    save(directory / 'response.json', response)
                    return response
        raise ValueError('Stream ended without response.completed; submission state is uncertain.')


def _transfer_repo():
    """AgentCompass's transfer_repo, from the sibling agent-compass skill."""
    scripts = str(Path(__file__).resolve().parents[2] / 'agent-compass' / 'scripts')
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import transfer_repo
    return transfer_repo


def push_transfer(plan, out):
    """Push what roll planned for this consultation (transfer_repo.push_planned), right before the request is sent.
    When the push does not happen, nothing is sent."""
    try:
        return _transfer_repo().push_planned(plan)
    except Exception as exc:
        save(out / 'state.json', {'status': 'not_sent', 'submission_attempted': False, 'UI_submitted': False,
                                  'detail': f'transfer repository push: {exc}',
                                  'created_at': datetime.now(timezone.utc).isoformat()})
        raise Refusal(f'Nothing was sent: the workspace was to reach ChatGPT through the private transfer repository, and '
                      f'the push did not happen ({exc}). Check `gh auth status` and that this login can push there, then '
                      'roll the brief again.') from None


def transfer_done(pushed):
    try:
        _transfer_repo().collected({'transfer': pushed})
    except Exception:
        pass        # a branch not removed now goes by its age (transfer_repo.sweep)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--prompt', type=Path)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--timeout', type=int, default=1800)
    parser.add_argument('--busy-wait', type=int, default=BUSY_WAIT_SECONDS,
                        help='seconds a send waits for a Browser surface still working on the previous answer')
    parser.add_argument('--observe', action='store_true',
                        help='print what the launcher says the Browser surface is now, read-only; contacts nothing else')
    parser.add_argument('--native-capabilities', action='store_true',
                        help="let ChatGPT use its own browsing, connectors and code sandbox (default: advice only)")
    parser.add_argument('--read-repository', action='store_true',
                        help="let ChatGPT read the repository the prompt names through its own connector, and run nothing")
    parser.add_argument('--transfer-plan', type=Path,
                        help="push the workspace's files to the user's private transfer repository right before sending "
                             "(written by agentcompass roll; the branch is removed when the answer is complete)")
    parser.add_argument('--answer-note',
                        help='text appended to the saved answer (response.md), so the parent who collects it reads it')
    args = parser.parse_args()
    if args.read_repository and args.native_capabilities:
        parser.error('--read-repository and --native-capabilities are two different grants: give one')
    home = bridge_home()
    if args.observe:
        print(json.dumps({'surface': observed_surface(home)}))
        return
    base, health = ensure_connection(home)
    if args.check:
        reason = blocker(home, health.get('version')) or surface_reason(home)
        print(json.dumps({'ready': reason is None, 'mode': 'browser-only', 'model': MODEL,
                          'version': health.get('version'), 'port': health.get('port'),
                          **({'reason': reason} if reason else {}),
                          'model_evidence': 'account capability; verify exact live model label separately'}))
        if reason:
            sys.exit(1)
        return
    if not args.prompt or not args.out:
        parser.error('--prompt and --out are required for a consultation')
    prompt = args.prompt.read_text(encoding='utf-8-sig')
    if not prompt.strip():
        raise ValueError('Prompt is empty.')
    # Exclusive creation prevents accidental duplicate submission of the same run.
    try:
        args.out.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise Refusal(f'The output folder {args.out} already exists, so it may hold an earlier request; nothing was '
                      'sent. Give --out a new folder.') from None
    # The Windows app can leave a newly acquired BrowserView at 0x0 after settings/reload.
    # Restore only its observed Browser navigation before creating or sending this request.
    descriptor = bridge_home() / 'runtime' / 'launcher-browser.json'
    if os.name == 'nt' and descriptor.is_file():
        helper = Path(__file__).with_name('browser_surface_preflight.mjs')
        started = time.monotonic()
        told = False
        while True:
            waited = int(time.monotonic() - started)
            # The wait only looks (read-only); the preflight, which clicks the navigation control, runs when the surface
            # does not read as working.
            seen = observed_surface(home)
            preflight = None
            if seen not in BUSY_STATUSES:
                preflight = subprocess.run(['node', str(helper), '--home', str(bridge_home()),
                                            '--out', str(args.out / 'browser_surface_preflight.json'),
                                            '--base', base],
                                           capture_output=True, timeout=25,
                                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                if preflight.returncode == 0:
                    break
                # What the helper said (its `not_ready` status line and its own `Error: ...` line), so a surface is told,
                # not guessed at.
                seen = None
                for line in preflight.stdout.decode('utf-8', 'replace').splitlines():
                    try:
                        seen = json.loads(line).get('not_ready', seen)
                    except (ValueError, AttributeError):
                        continue
            if seen in BUSY_STATUSES:
                # Still working on the previous answer: busy, not failing. Wait for it, within a bound the caller is told.
                if not told:
                    told = True
                    print(json.dumps({'status': 'waiting_for_surface', 'surface': seen,
                                      'wait_up_to_seconds': args.busy_wait}), file=sys.stderr, flush=True)
                if waited < args.busy_wait:
                    time.sleep(BUSY_POLL_SECONDS)
                    continue
                until = datetime.now(timezone.utc) + timedelta(minutes=BUSY_HOLD_MINUTES)
                save(args.out / 'state.json', {'status': SURFACE_BUSY, 'submission_attempted': False, 'UI_submitted': False,
                     'surface': seen, 'waited_seconds': waited, 'created_at': datetime.now(timezone.utc).isoformat(),
                     'recovery': 'The surface was still working on an earlier answer; no request was sent. Run again.'})
                record_outcome(home, health, SURFACE_BUSY, f'it showed "{seen}" for {waited} s')
                raise Refusal(busy_sentence(waited, seen, until))
            said = [line.strip() for line in preflight.stderr.decode('utf-8', 'replace').splitlines()
                    if line.strip().startswith('Error:')]
            detail = said[0][len('Error:'):].strip() if said else f'the helper exited {preflight.returncode}'
            save(args.out / 'state.json', {'status': PREFLIGHT_FAILED,
                 'submission_attempted': False, 'UI_submitted': False, 'detail': detail,
                 'created_at': datetime.now(timezone.utc).isoformat(),
                 'recovery': 'Inspect the observed bridge Browser surface; no request was sent.'})
            # The surface is not working and cannot take a prompt: `ready` and the router's reading of the account say so
            # too. The record keeps the cause: a status the surface showed (it ends when that changes), or a helper failure
            # without one (it ends by its time or by a send that gets through).
            record_outcome(home, health, PREFLIGHT_FAILED, detail, status=seen)
            raise Refusal(preflight_sentence(health.get('version'), datetime.now(timezone.utc).isoformat(), detail,
                                             bool(seen)))
        if (last_record(home) or {}).get('code') in (PREFLIGHT_FAILED, SURFACE_BUSY):
            record_outcome(home, health, None)      # a send got through the preflight: what held it back is over
    transfer = push_transfer(args.transfer_plan, args.out) if args.transfer_plan else None
    try:
        request_id = str(uuid.uuid4())
        turn_id = str(uuid.uuid4())
        payload = {'model': MODEL, 'reasoning': {'effort': 'max'}, 'instructions': (NATIVE_INSTRUCTIONS if args.native_capabilities
                                    else READ_INSTRUCTIONS if args.read_repository else INSTRUCTIONS),
                   'input': [{'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': prompt}],
                              'internal_chat_message_metadata_passthrough': {'turn_id': turn_id}}],
                   'tools': [], 'tool_choice': 'none', 'stream': True,
                   'store': False, 'prompt_cache_key': 'consult-' + request_id,
                   # Protocol lifecycle IDs belong to this consultation, not the parent Codex task.
                   # No workspace/sandbox authority is supplied or needed in Browser-only mode.
                   'client_metadata': {'x-codex-turn-metadata': json.dumps({
                       'thread_id': 'consult-' + request_id, 'turn_id': turn_id})}}
        save(args.out / 'request.json', payload)
        state = {'status': 'prepared', 'request_id': request_id,
                 'prompt_sha256': hashlib.sha256(prompt.encode()).hexdigest(),
                 'created_at': datetime.now(timezone.utc).isoformat(),
                 'requested_model': MODEL, 'observed_model': None, 'bridge_version': health.get('version'),
                 'native_capabilities': args.native_capabilities, 'read_repository': args.read_repository,
                 'answer_note': args.answer_note}
        save(args.out / 'state.json', state)
        req = urllib.request.Request(base + '/v1/responses', data=json.dumps(payload).encode(),
                                     headers={'Content-Type': 'application/json', 'Accept': 'text/event-stream'})
        try:
            record_submission(home, 'submitted', request_id, args.out)
        except OSError as exc:
            raise Refusal(f'The submission could not be recorded in {home / SUBMISSIONS_FILE} ({exc}), so the account\'s '
                          'allowance would be read wrong; nothing was sent.') from None
        state['status'] = 'submission_attempted'
        save(args.out / 'state.json', state)
        print(json.dumps({'status': state['status'], 'out': str(args.out)}), flush=True)
    except BaseException:
        if transfer:
            transfer_done(transfer)      # nothing was sent, so nothing reads the branch
        raise
    try:
        with urllib.request.urlopen(req, timeout=args.timeout) as stream:
            result = receive(stream, args.out, state)
        text = answer_text(result)
        note = f'\n\n---\n{args.answer_note}\n' if args.answer_note else ''
        (args.out / 'response.md').write_text(text + note, encoding='utf-8')
        state.update(status='completed', response_id=result.get('id'), returned_model=result.get('model'))
    except BaseException as exc:
        if isinstance(exc, urllib.error.HTTPError):
            (args.out / 'http-error.txt').write_bytes(exc.read(65536))
        incomplete = isinstance(exc, Incomplete)
        partial = args.out / 'partial-response.md'
        state.update(status='not_sent' if isinstance(exc, NotSent) else 'incomplete' if incomplete else 'unresolved',
                     error_type=type(exc).__name__,
                     **({'answer_complete': False, 'do_not_resend': True, 'submission': 'sent' if exc.sent else 'unknown',
                         **({'partial_response': str(partial)} if partial.is_file() else {})} if incomplete else {}))
        save(args.out / 'state.json', state)
        if isinstance(exc, NotSent):
            try:
                record_submission(home, 'not_sent', request_id)
            except OSError:
                pass        # the seat stays counted: held rather than guessed free
        if incomplete:
            print(json.dumps({'status': 'incomplete', 'do_not_resend': True, 'state': str(args.out / 'state.json'),
                              **({'partial_response': str(partial)} if partial.is_file() else {})}), flush=True)
        if state.get('error_code'):
            record_outcome(home, health, state['error_code'])
        if transfer and isinstance(exc, NotSent):
            transfer_done(transfer)      # nothing reached ChatGPT, so nothing reads the branch
        if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
            raise Refusal(f'The ChatGPT Web bridge stopped answering ({exc.reason}). The request may or may not have '
                          f'reached ChatGPT: read {args.out / "state.json"} and do not resend automatically.') from None
        raise
    save(args.out / 'state.json', state)
    record_outcome(home, health, None)
    if transfer:
        transfer_done(transfer)      # the answer is complete: the branch is no longer read
    print(json.dumps({'status': 'completed', 'response': str(args.out / 'response.md'),
                      'model_evidence': 'Inspect live model before claiming exact GPT version.'}))


if __name__ == '__main__':
    try:
        main()
    except Refusal as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f'{type(exc).__name__}: {exc}', file=sys.stderr)
        sys.exit(1)
