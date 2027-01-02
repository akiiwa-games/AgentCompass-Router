"""The Gemini Task route: the Gemini app's Task mode (gemini.google.com, `Chat | Task` under the composer), Google's
cloud agent that works on a Linux computer of its own, driven through the gemini-web tool's signed-in Chrome.

The tool stays in its own repository and is found here at run time, never configured in tracked code:

- `tool_dir`: `GEMINI_WEB_DIR` when set, else the folder two levels above an installed `gemini-web` skill (a host's
  skills folder, SKILL_DIRS), when that folder holds `gemini_app.py`.
- `python_for_tool`: `GEMINI_WEB_PYTHON` when set, else the Python on PATH (the tool needs Playwright, which the router's
  own interpreter may not have).
- `list_accounts`: the tool's `accounts` command (bridge account names only). A bridge account `<name>` is the router
  account `gemini-app-<name>` (ACCOUNT_PREFIX); whether it is signed in is learned from its usage reading.
- `read_usage` / `usage_windows`: the tool's background `usage --if-running`, the allowance page's two windows
  (`current`, `weekly`) in percent with their reset times, read like any other account's windows by the usage
  collector. When a bridge is stopped it keeps the last reading with its time (`usage_core.mark_surface_down`) so the
  account stays routable (`account_state.SURFACE_DOWN`). Only the background periodic collector explicitly opts into
  `read_usage(..., start_if_stopped=True)` for a non-auth transient error, missing reading or stale reading outside
  cooldown: it verifies bridge status and account lock before starting, runs one silent headless probe
  (`GEMINI_WEB_HEADLESS=1`, no window, no focus steal), and stops only a headless bridge this call started with no
  concurrent owner (`stop_bridge`). Synchronous `roll` reads (`decision_reading`) and tray manual refreshes stay
  `--if-running` only. A task run also starts the bridge and reads the allowance at its end (`run`).

A launch (`prepare`, from roll) writes the prompt and the run's facts into a run directory and hands the parent one
command (`agentcompass gemini-task run --run <dir>`), which sends the prompt once, waits for the task, applies the files
it returns against the workspace manifest and says what became of everything (`run`). A sent prompt is never sent again:
an attempt whose `state.json` says `submitted` is only ever collected (the tool's `collect`, by the conversation's
address), never re-run; nor is any attempt whose runner did not end by itself before sending (the tool writes
`send_started` before it clicks Send and `final` when it ends). One start of a run at a time (its lock); a start that
began to send writes STARTING first, so a runner that left no readable state, or a command stopped after a push, is an
unknown outcome: never sent again and nothing settled early (the job branch ends by the sweep's age). Statuses that need the owner (OWNER_ACTIONS) reach
the parent as that, and take the account out of routing until a fact clears them (`owner_hold`).

Work on a workspace whose commit no stranger can fetch reaches the task through the user's private transfer repository
in the `import` form (workspace_transfer, transfer_repo): `run` pushes the job branch right before the first send
(`_push`), has the tool import it by its address (`--import-repo`) and records the push in the manifest (the tree the
reply must report). The branch is removed when the task is collected, seen failed or nothing was sent. An import the
account's app refuses with the answer measured to mean it cannot read the repository (UNREADABLE_CALL, no word of
the app's) takes the account out of transfer work through that repository for a while (transfer_repo.mark_unreadable);
nothing was sent, and the brief rolls on to another route.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

if str(Path(__file__).resolve().parent) not in sys.path:     # run as `agentcompass gemini-task` (python -I)
    sys.path.insert(0, str(Path(__file__).resolve().parent))

SURFACE = 'gemini-app'
ACCOUNT_PREFIX = 'gemini-app-'
TOOL_ENV = 'GEMINI_WEB_DIR'
PYTHON_ENV = 'GEMINI_WEB_PYTHON'
# Where a host keeps its installed skills, relative to the home: an installed `gemini-web` skill there points at the tool.
SKILL_DIRS = ('.codex/skills', '.claude/skills', '.agents/skills', '.gemini/skills', '.pi/agent/skills')
# The allowance page's window cards (the tool's `usage`, testid -> window id and label).
WINDOWS = {'current-usage': ('current', 'Current'), 'weekly-usage': ('weekly', 'Weekly')}
# A conversation's own address (the tool's `collect` reopens it); a Task gets one only near its end (2026-12-07).
CONVERSATION = re.compile(r'^https://gemini\.google\.com/app/[0-9a-f]{8,}$')
LIST_SECONDS = 60
USAGE_SECONDS = 180         # a stopped bridge is started headless, the page read, and the bridge stopped again
STOP_SECONDS = 30
AUTH_ERROR_CODES = frozenset(('login_required', 'dialog_required', 'approval_required'))
# How long `run` waits for the task after sending: with the grace below it ends within the 30 minutes a host's background
# command commonly gets, so its own timeout, and the bridge's release, happen before the host kills it.
WAIT_SECONDS = 1380
RUN_GRACE_SECONDS = 300     # beyond the wait: page load, Task switch, send and the closing reads
RELEASE_SECONDS = 60
HOLDS_FILE = 'gemini-task-holds.json'
DOT_SCRIPTS = Path(__file__).resolve().parents[2] / 'dot-subagent' / 'scripts'

# What the owner does for each status the tool stops on for them. These reach the parent as owner actions, never as
# failures to retry.
OWNER_ACTIONS = {
    'login_required': ('the bridge profile of this account is signed out of gemini.google.com. The owner signs in once: '
                       '`python -X utf8 {tool}/gemini_web.py show gemini --account {account}`.'),
    'dialog_required': ('the page shows a consent, account or plan dialog (the first Task use asks "Hand off tasks to '
                        'Gemini"). Only the owner answers it, in the bridge window (`python -X utf8 {tool}/gemini_web.py '
                        'show gemini --account {account}`); nothing was clicked.'),
    'approval_required': ('the task waits for an approval in its conversation; nothing is approved automatically. The '
                          'owner decides in the conversation ({url}); then run this command again to collect the '
                          'result (it is not sent again).'),
}
# The channel's own reading of a reply: the page is read as rendered text, where indentation and blank lines survive
# only inside code blocks (measured 2026-12-07: a returned Python file lost its indentation, so its sha256 could not
# match). Every file block therefore travels inside a code block of its own.
CHANNEL_NOTE = ('\n## Reply format on this channel\n'
                'Your reply is read as rendered text, where indentation survives only inside code blocks. Put each file '
                'block, from its `=== FILE:` line to its `=== END FILE ===` line, inside a code block of its own (a line '
                'of three backticks before and after it). Compute each sha256 over the file exactly as you wrote it.\n')


def state_dir():
    return Path(os.environ.get('ROUTER_STATE_DIR') or Path.home() / '.agent-compass').expanduser()


def _home(home=None, environ=None):
    environ = os.environ if environ is None else environ
    return Path(home) if home is not None else Path(environ.get('ROUTER_PROVIDER_HOME') or Path.home())


def tool_dir(home=None, environ=None):
    """The gemini-web tool's folder on this machine, or None."""
    environ = os.environ if environ is None else environ
    given = str(environ.get(TOOL_ENV) or '').strip()
    candidates = [Path(given).expanduser()] if given else [
        (_home(home, environ) / rel / 'gemini-web').resolve().parents[1] for rel in SKILL_DIRS
        if (_home(home, environ) / rel / 'gemini-web' / 'SKILL.md').is_file()]
    return next((c for c in candidates if (c / 'gemini_app.py').is_file()), None)


def python_for_tool(environ=None):
    """The interpreter that runs the tool, or None."""
    environ = os.environ if environ is None else environ
    given = str(environ.get(PYTHON_ENV) or '').strip()
    if given:
        return given
    found = shutil.which('python', path=environ.get('PATH'))
    if found:
        return found
    return None if getattr(sys, 'frozen', False) else sys.executable


def missing(home=None, environ=None):
    """Why the route is not on this machine, in words a person can act on, or None when the tool and an interpreter
    for it are there."""
    if tool_dir(home, environ) is None:
        return ('the gemini-web tool was not found: install its skill (a `gemini-web` folder with SKILL.md in a host '
                f'skills folder: {", ".join("~/" + d for d in SKILL_DIRS)}) or set {TOOL_ENV} to the tool\'s folder')
    if python_for_tool(environ) is None:
        return f'no Python on PATH runs the gemini-web tool; set {PYTHON_ENV} to an interpreter that has Playwright'
    return None


def account_name(account):
    """The tool's bridge account of router account `account`."""
    return account[len(ACCOUNT_PREFIX):] if str(account or '').startswith(ACCOUNT_PREFIX) else account


def router_account(name):
    return ACCOUNT_PREFIX + name


def is_account(account):
    return str(account or '').startswith(ACCOUNT_PREFIX)


# The tray's collector, a process with no console, runs the tool every few minutes: a child started without this
# opens a console window of its own (Windows Terminal, where that is the default) and takes the focus.
NO_WINDOW = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}


class ToolNotStarted(OSError):
    """The tool's process never started (no tool, no interpreter, or the interpreter could not be run): nothing it would
    do happened. Any other OSError of `_tool` comes after it started, when what it did is unknown until its state says."""


def _tool(args, timeout, environ=None, home=None):
    """Run the tool's gemini_app.py with `args`; its JSON answer and exit code. Raises ToolNotStarted when it did not
    start, and OSError when it ran and gave no JSON answer."""
    tool, python = tool_dir(home, environ), python_for_tool(environ)
    if tool is None or python is None:
        raise ToolNotStarted(missing(home, environ))
    sub_env = None
    if isinstance(environ, dict) and 'GEMINI_WEB_HEADLESS' in environ:
        sub_env = {**os.environ, 'GEMINI_WEB_HEADLESS': str(environ['GEMINI_WEB_HEADLESS'])}
    try:
        proc = subprocess.run([python, '-X', 'utf8', str(tool / 'gemini_app.py'), *args], cwd=str(tool),
                              capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout,
                              env=sub_env, **NO_WINDOW)
    except OSError as exc:
        raise ToolNotStarted(f'gemini_app.py could not be started ({exc})') from None
    try:
        return json.loads(proc.stdout), proc.returncode
    except ValueError:
        raise OSError(f'gemini_app.py {args[0]} exited {proc.returncode} without a JSON answer') from None


def list_accounts(environ=None, home=None):
    """The router accounts of the tool's bridge accounts (names only)."""
    answer, _ = _tool(['accounts'], LIST_SECONDS, environ, home)
    return [router_account(n) for n in answer.get('accounts') or [] if isinstance(n, str) and n]


def _pid_alive(pid):
    """False only for a confirmed absent or exited process; an inconclusive query returns None."""
    if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= 0xffffffff:
        return None
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False if ctypes.get_last_error() == 87 else None  # ERROR_INVALID_PARAMETER: no such PID
        try:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return None


def bridge_status(account, environ=None, home=None):
    """Read-only bridge readiness (`gemini_app.py status --account <name>`), or None when the query fails."""
    try:
        answer, code = _tool(['status', '--account', account_name(account)], STOP_SECONDS, environ, home)
    except ToolNotStarted:
        raise
    except (OSError, subprocess.TimeoutExpired):
        return None
    if code == 0 and isinstance(answer, dict) and answer.get('status') == 'ok' and isinstance(answer.get('bridge'), dict):
        return answer
    return None


def _account_lock_active(status_answer, account):
    """True for a live account lock, False for no or stale lock, None when it cannot be checked."""
    runs = (status_answer or {}).get('runs')
    if not isinstance(runs, str) or not runs.strip():
        return None
    lock_file = Path(runs).parent / 'locks' / f"gemini_app-{account_name(account) or 'default'}.lock"
    try:
        doc = json.loads(lock_file.read_text(encoding='utf-8'))
        pid = int(doc.get('pid'))
    except FileNotFoundError:
        return False
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return _pid_alive(pid) if pid > 0 else None


def stop_bridge(account, environ=None, home=None):
    """Stop a bridge temporarily started for a usage probe (`gemini_web.py stop --account <name>`), without a window."""
    tool, python = tool_dir(home, environ), python_for_tool(environ)
    if tool is None or python is None:
        return False
    script = tool / 'gemini_web.py'
    if not script.is_file():
        return False
    try:
        proc = subprocess.run([python, '-X', 'utf8', str(script), 'stop', '--account', account_name(account)],
                              cwd=str(tool), capture_output=True, text=True, encoding='utf-8', errors='replace',
                              timeout=STOP_SECONDS, **NO_WINDOW)
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def read_usage(account, environ=None, home=None, *, start_if_stopped=False):
    """The tool's background reading of the account's allowance page: with `start_if_stopped=False` (default) passes
    `--if-running` and returns `bridge_stopped` without starting a stopped bridge; with `start_if_stopped=True` checks
    bridge status and account lock first, falls back to `--if-running` if already running, otherwise runs without
    `--if-running` under `GEMINI_WEB_HEADLESS=1` (no window, no focus steal) and stops the bridge via `stop_bridge`
    only when post-probe status confirms a headless bridge with no concurrent account lock."""
    probe = ['--probe-task'] if (owner_hold(account) or {}).get('status') == 'dialog_required' else []
    if not start_if_stopped:
        answer, _ = _tool(['usage', '--account', account_name(account), '--if-running', *probe],
                          USAGE_SECONDS, environ, home)
        return answer
    probe_env = {**(os.environ if environ is None else environ), 'GEMINI_WEB_HEADLESS': '1'}
    before = bridge_status(account, environ=probe_env, home=home)
    if before is None:
        return {'status': 'bridge_stopped'}
    if _account_lock_active(before, account) is not False:
        return {'status': 'account_busy'}
    if before['bridge'].get('running'):
        answer, _ = _tool(['usage', '--account', account_name(account), '--if-running', *probe],
                          USAGE_SECONDS, environ, home)
        return answer
    answer = None
    failed = False
    try:
        answer, _ = _tool(['usage', '--account', account_name(account), *probe], USAGE_SECONDS, probe_env, home)
        return answer
    except ToolNotStarted:
        raise
    except Exception:
        failed = True
        raise
    finally:
        explicit = answer.get('bridge_started') if isinstance(answer, dict) else None
        if explicit is not False and (failed or answer is not None):
            try:
                after = bridge_status(account, environ=probe_env, home=home)
            except ToolNotStarted:
                after = None
            bridge = (after or {}).get('bridge') or {}
            if (bridge.get('running') is True and bridge.get('headless') is True
                    and _account_lock_active(after, account) is False):
                stop_bridge(account, environ=probe_env, home=home)


# ---- owner holds ---------------------------------------------------------------------------------------------------
# An owner stop (`login_required`, `dialog_required`) takes the account out of routing at once, with the owner step as the
# reason, until a fact clears it: a run that got past that page, or a reading that did (a good allowance reading after a
# sign-in stop; a dialog probe that found none after a dialog stop). No person clears it and no time ends it.

def _holds_path():
    return state_dir() / HOLDS_FILE


def _holds():
    try:
        doc = json.loads(_holds_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _write_holds(change):
    import override_store
    path = _holds_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with override_store.locked(path):
        doc = _holds()
        change(doc)
        override_store.write(path, doc)


def owner_hold(account):
    """The account's owner hold ({status, at, where}), or None."""
    hold = _holds().get(account)
    return hold if isinstance(hold, dict) and hold.get('status') in ('login_required', 'dialog_required') else None


def hold_for_owner(account, status, where=None):
    from datetime import datetime, timezone
    _write_holds(lambda doc: doc.__setitem__(account, {'status': status, 'where': where,
                                                       'at': datetime.now(timezone.utc).isoformat()}))


def clear_owner_hold(account):
    if owner_hold(account):
        _write_holds(lambda doc: doc.pop(account, None))


def observe_reading(account, answer):
    """A reading clears the hold it got past: a good allowance reading a sign-in hold, a probe with no dialog a dialog
    hold. The first-use consent opens only when a task is sent, so a probe clears what it can see and a run that meets
    the consent again holds the account again."""
    hold = owner_hold(account)
    if not hold or not isinstance(answer, dict) or answer.get('status') != 'ok':
        return
    if hold['status'] == 'login_required' or (answer.get('dialog_probe') or {}).get('dialog') is False:
        clear_owner_hold(account)


def owner_step(account, status, environ=None):
    """The owner action of an owner hold, in the words a person acts on."""
    return OWNER_ACTIONS[status].format(tool=tool_dir(environ=environ) or '<gemini-web>', account=account_name(account),
                                        url='its conversation')


def usage_windows(answer):
    """(plan badge, [{id, label, used_pct, resets_at}]) of a `usage` answer with status ok. A card without a percentage
    is left out, never read as 0."""
    out = []
    for testid, card in (answer.get('windows') or {}).items():
        if testid in WINDOWS and isinstance(card, dict) and isinstance(card.get('percent_used'), (int, float)):
            wid, label = WINDOWS[testid]
            out.append({'id': wid, 'label': label, 'used_pct': float(card['percent_used']),
                        'resets_at': card.get('resets_at')})
    plan = answer.get('plan')
    return (plan.strip() if isinstance(plan, str) and plan.strip() else None), out


# ---- launch --------------------------------------------------------------------------------------------------------

def compose(prompt_text, files=None, base_dir=None, expect_files=False):
    """The text sent to the task: the worker prompt, the files of a workspace packet as file blocks, the file return
    format when files come back (dot-subagent's run_dot_task owns both block formats) and this channel's reply note."""
    if str(DOT_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(DOT_SCRIPTS))
    import run_dot_task
    text = run_dot_task.augment_prompt_with_files(prompt_text, files or None, base_dir=base_dir, expect_files=expect_files)
    return text.rstrip() + '\n' + (CHANNEL_NOTE if expect_files else '')


def prepare(account, text, *, manifest=None, runs_on=None, decision_id=None, writes=False, runs_dir=None,
            transfer_plan=None, output_path=None, parent_id=None, notify=False, title=None):
    """A new run directory holding the prompt and the run's facts; returns (run id, run directory). `transfer_plan`:
    what `run` pushes to the transfer repository right before it sends (transfer_repo.write_plan)."""
    import host_placement
    validated_output = host_placement.validate_output_path(output_path) if output_path is not None else None
    run_id = uuid.uuid4().hex
    run_dir = Path(runs_dir or state_dir() / 'gemini-task-runs') / run_id
    run_dir.mkdir(parents=True)
    (run_dir / 'prompt.md').write_bytes(text.encode('utf-8'))
    facts = {'schema': 'agent-compass.gemini-task-run.v1', 'run_id': run_id, 'account': account,
             'manifest': str(manifest) if manifest else None, 'runs_on': runs_on, 'decision_id': decision_id,
             'writes': bool(writes),
             **({'transfer_plan': str(transfer_plan)} if transfer_plan else {}),
             **({'output_path': validated_output} if validated_output else {}),
             **({'parent_id': str(parent_id)} if parent_id else {}),
             **({'notify': bool(notify and parent_id)} if notify and parent_id else {}),
             **({'title': str(title)} if title else {})}
    (run_dir / 'run.json').write_text(json.dumps(facts, indent=1) + '\n', encoding='utf-8', newline='\n')
    return run_id, run_dir


BACKGROUND_CHECK_SECONDS = 0.15


def start_background(argv, run_dir):
    """Start `agentcompass gemini-task run --run <dir>` detached with no console window; verify it did not exit
    immediately with an error before returning its PID."""
    import host_job
    log_path = Path(run_dir) / 'background.log'
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt' else 0
    with open(log_path, 'ab') as log_handle:
        process = host_job.popen_breakaway(
            [str(a) for a in argv],
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=log_handle,
            creationflags=flags,
            start_new_session=os.name != 'nt',
        )
    deadline = time.monotonic() + BACKGROUND_CHECK_SECONDS
    while True:
        rc = process.poll()
        if rc is not None:
            if rc != 0:
                raise OSError(f'Gemini Task background runner exited immediately with code {rc}')
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    return process.pid


NOTICE_INLINE = 8000
NOTICE_SUMMARY = 1500
NOTICE_PREFIX = 'agentcompass-gemini-task:'
NOTICE_RECEIPTS_FILE = 'notice-receipts.json'
OUTPUT_RECEIPT_FILE = 'output-written.json'


def _read_json_file(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json_file(path, data):
    try:
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1) + '\n', encoding='utf-8', newline='\n')
    except OSError:
        pass


def _notice_text(facts, answer, run_dir):
    title = facts.get('title') or facts.get('run_id') or 'Gemini Task'
    account = answer.get('account') or facts.get('account') or 'gemini-app'
    status = answer.get('status') or 'unknown'
    lines = [f'[AgentCompass Gemini Task] {account} on "{title}": status={status}']
    if answer.get('remote_status') and answer['remote_status'] != status:
        lines.append(f"Remote status: {answer['remote_status']}; delivery status: {answer['delivery_status']}")
    if answer.get('conversation_url'):
        lines.append(f"Conversation: {answer['conversation_url']}")
    if answer.get('output_path'):
        if answer.get('output_written'):
            lines.append(f"Output file: {answer['output_path']} ({answer.get('output_bytes', 0)} bytes, UTF-8 LF)")
        elif answer.get('output_error'):
            lines.append(f"Output write FAILED ({answer['output_path']}): {answer['output_error']}")
    if answer.get('response_file'):
        lines.append(f"Response file: {answer['response_file']}")
    if answer.get('files'):
        lines.append(f"Workspace files: {answer['files']}")
    if answer.get('owner_action'):
        lines.append(f"Owner action required: {answer['owner_action']}")
    if answer.get('next'):
        lines.append(f"Next: {answer['next']}")
    if status in ('completed', 'blocked_needs_input') and answer.get('response_file'):
        try:
            body = Path(answer['response_file']).read_text(encoding='utf-8')
        except OSError:
            body = ''
        if body:
            if status == 'blocked_needs_input':
                snippet = body[:NOTICE_SUMMARY]
                suffix = '\n...' if len(body) > NOTICE_SUMMARY else ''
                lines.append(f'\nBlocked reason (first {min(len(body), NOTICE_SUMMARY)} chars):\n{snippet}{suffix}')
            elif len(body) <= NOTICE_INLINE and not answer.get('output_written'):
                lines.append(f'\nAnswer:\n{body}')
            else:
                snippet = body[:NOTICE_SUMMARY]
                suffix = '\n...' if len(body) > NOTICE_SUMMARY else ''
                lines.append(f'\nSummary (first {min(len(body), NOTICE_SUMMARY)} chars):\n{snippet}{suffix}')
    return '\n'.join(lines) + '\n'


def _deliver_notice(facts, answer, run_dir, send=None):
    if not (facts.get('notify') and facts.get('parent_id')):
        return None
    import dispatch_flow
    text = _notice_text(facts, answer, run_dir)
    key = (f"{NOTICE_PREFIX}{facts.get('run_id') or run_dir}:{answer.get('status')}:"
           f"{answer.get('delivery_status') or ''}:{answer.get('attempt') or ''}")
    message_id = dispatch_flow.notice_message_id(key)
    receipts_path = Path(run_dir) / NOTICE_RECEIPTS_FILE
    receipts = _read_json_file(receipts_path)
    prior = receipts.get(message_id) if isinstance(receipts.get(message_id), dict) else None
    if prior and prior.get('sent'):
        return dict(prior, already_recorded=True)
    previously_attempted = bool(prior and prior.get('attempted'))
    receipts[message_id] = {**(prior or {}), 'attempted': True, 'message_id': message_id}
    _write_json_file(receipts_path, receipts)

    receipt = dispatch_flow.deliver_notice(facts['parent_id'], text, key, retry=previously_attempted, send=send,
                                           dispatch_id=f"gemini-app:{facts.get('run_id')}")
    receipts[message_id] = {**receipt, 'attempted': True}
    _write_json_file(receipts_path, receipts)
    return receipt


def _attempts(run_dir):
    return sorted((p for p in run_dir.glob('attempt-*') if p.is_dir()), key=lambda p: int(p.name.split('-')[1]))


def _state(attempt):
    try:
        return json.loads((attempt / 'state.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _registry():
    import dispatch_registry
    return dispatch_registry


def _registry_note(how, run_id, note=None):
    """Tell the dispatch registry what became of the run (a missing or unreadable registry is not this run's fault):
    completed, seen open, not sent (its workspace hold ends now; the row stays open for a later send) or failed."""
    try:
        registry = _registry()
        if how == 'completed':
            registry.complete_external(SURFACE, run_id)
        elif how == 'open':
            registry.external_task_runs(SURFACE, run_id)
        elif how == 'not_sent':
            registry.end_external_hold(SURFACE, run_id)
        else:
            registry.settle_host_claim(f'{SURFACE}:{run_id}', 'failed', note)
    except Exception:
        pass


def _take_workspace(facts, run_id):
    """Before a send of writing work: the run's row holds its workspace again (a hold an earlier unsent attempt ended),
    or another writer has it and nothing may be sent. None when the send may go ahead."""
    if not facts.get('writes'):
        return None
    try:
        registry = _registry()
        row = registry.external_task_runs(SURFACE, run_id)
        busy = bool(row and row.get('state') == registry.EXTERNAL_LAUNCHED and row.get('workspace')
                    and registry.parse(row['lease_until']) <= registry.utcnow())
    except Exception:
        return None
    return ({'status': 'workspace_has_active_writer', 'do_not_resend': False,
             'next': 'Another writer holds the workspace now; nothing was sent. Run this command again once it is free.'}
            if busy else None)


def not_sent(state):
    """True only for an attempt whose runner ended by itself (`final`) before it started sending: the one attempt
    that may be followed by a new send. A missing, unfinished or killed attempt may have been sent."""
    return bool(state) and bool(state.get('final')) and not state.get('send_started') and not state.get('submitted')


def _applied(attempt):
    try:
        data = json.loads((attempt / 'applied.json').read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _keep_reading(account, answer):
    """The allowance a task run read while its bridge was up, into the usage cache as any reading is."""
    observe_reading(account, answer)
    try:
        import usage_core
        usage_core.put_gemini_app_reading(account, answer)
    except Exception:
        pass


def _moment(value):
    """An aware time from the page's ISO text, else None (an order by text would put a +08:00 time out of place)."""
    from datetime import datetime, timezone
    try:
        moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def latch_limit(account, environ=None, reading=None):
    """A `limit_reached` answer: the account's windows the page shows used up latch until their reset, like any
    confirmed quota failure (quota_exhaustion); with none shown used up, the whole account until the soonest reset.
    The page is the run's own reading, taken while its bridge was up (`reading`); only without one is it read now, which
    a bridge the run already stopped answers with no windows. No latch waits for a person: each ends by its reset time,
    or, with no reset readable, when it is re-probed.

    The store keeps one end per account (quota_exhaustion.record): several windows used up together all end at the latest
    of their resets. The receipt is read back from the store, so it says what was latched and until when, never more."""
    import quota_exhaustion
    if not (isinstance(reading, dict) and reading.get('status') == 'ok'):
        try:
            reading = read_usage(account, environ)
        except (OSError, subprocess.TimeoutExpired):
            reading = {}
    _, windows = usage_windows(reading) if reading.get('status') == 'ok' else (None, [])
    out = [w for w in windows if w['used_pct'] >= 100]
    resets = sorted((t, w['resets_at']) for w in (out or windows) if (t := _moment(w.get('resets_at'))) is not None)
    quota_exhaustion.record(account, 'limit_reached', windows=[w['id'] for w in out] or None,
                            source='gemini-task limit_reached',
                            resets_at=(resets[-1] if out else resets[0])[1] if resets else None)
    held = sorted(quota_exhaustion.exhausted_windows(account, read_only=True))
    due, stated = quota_exhaustion.ends(account) or (None, False)
    return {'windows': 'all' if held in ([], [quota_exhaustion.ALL]) else held,
            'until': due.isoformat() if due else None, 'end': quota_exhaustion.end_kind(stated),
            'text': quota_exhaustion.end_text(account)}


def _apply(facts, response, run_id, *, outcome=None):
    """Write the returned files the manifest admits (dot-subagent's run_dot_task.apply_workspace_reply, under the
    workspace hold of this run); its exit code, with what it says on stderr."""
    if str(DOT_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(DOT_SCRIPTS))
    import run_dot_task
    return run_dot_task.apply_workspace_reply(response, Path(facts['manifest']), run_id,
                                              dispatch_mode=SURFACE, outcome=outcome)


EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_PENDING, EXIT_OWNER = 0, 1, 2, 3, 4
# The import call's answer measured to mean the account cannot read the repository (2026-12-08: an account without
# GitHub linked in its app, and one whose Google GitHub app was not installed on the repository, answered [13] with
# nothing on the page). Any other failure of the call may be passing and takes no account out.
UNREADABLE_CALL = 13


def _read_transfer_plan(facts):
    """(plan, None) when `facts['transfer_plan']` names a readable plan with `repo` and `job`, else (None, why)."""
    try:
        plan = json.loads(Path(facts['transfer_plan']).read_text(encoding='utf-8'))
        if not isinstance(plan, dict) or not plan.get('repo') or not plan.get('job'):
            raise ValueError('missing repo or job')
        return plan, None
    except (OSError, ValueError, TypeError) as exc:
        return None, f"the transfer plan {facts['transfer_plan']} could not be read ({exc})."


def _push(facts, plan=None):
    """Right before a send: push the run's planned job branch (transfer_repo.push_planned) and record it in the
    manifest (workspace_transfer.record_push). A leftover of an earlier unsent attempt is removed first. Returns
    (the tool's import arguments, None) or (None, why nothing could be pushed)."""
    import transfer_repo
    import workspace_transfer
    if plan is None:
        plan, refused = _read_transfer_plan(facts)
        if refused:
            return None, refused
    transfer_repo.remove(plan['repo'], transfer_repo.BRANCH_PREFIX + plan['job'])
    try:
        pushed = transfer_repo.push_planned(facts['transfer_plan'])
        workspace_transfer.record_push(facts['manifest'], pushed)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        transfer_repo.remove(plan['repo'], transfer_repo.BRANCH_PREFIX + plan['job'])
        return None, (f"the work was to reach the task through the private transfer repository {plan['repo']}, and the "
                      f"push did not happen ({exc}). Check `gh auth status` and that this login can push there.")
    return ['--import-repo', f"https://github.com/{pushed['repo']}/tree/{pushed['branch']}"], None


def _settle_transfer(facts):
    """The task was collected, seen failed, or nothing was sent: remove the job branch the manifest or plan names."""
    if not facts.get('transfer_plan'):
        return
    import transfer_repo
    try:
        plan = json.loads(Path(facts['transfer_plan']).read_text(encoding='utf-8'))
        transfer_repo.remove(plan['repo'], transfer_repo.BRANCH_PREFIX + plan['job'])
        transfer_repo.sweep()
    except (OSError, ValueError, KeyError):
        pass        # the sweep removes it by its age


# A start of a send writes this before anything is pushed or sent, naming the attempt it starts; while that attempt has
# no readable state, whether the prompt was sent is unknown, and no later start sends or removes anything.
STARTING = 'starting.json'


def _unknown(run_dir, why, state=None):
    url = str((state or {}).get('conversation_url') or '')
    collectable = bool(CONVERSATION.match(url))
    return ({'status': 'outcome_unknown', 'run': str(run_dir), 'do_not_resend': True,
             **({'conversation_url': url} if collectable else {}),
             'next': (f'A start of this run began to send ({why}) and did not end by itself. Run this command again '
                      'to collect the task by its conversation\'s address; the prompt is never sent again.'
                      if collectable else
                      f'A start of this run began to send ({why}) and left no word of whether the prompt was sent. It is '
                      'never sent again from here: the owner finds it among the Gemini app\'s recent tasks. A job branch '
                      'it pushed stays until the transfer repository\'s sweep removes it by its age.')}, EXIT_FAILED)


def run(run_dir, wait=WAIT_SECONDS, environ=None, *, output_path=None, send=None):
    """Send the run's prompt once, wait for the task and settle it. Returns (answer, exit code). One start of a run at a
    time: another start while it runs touches nothing (the run's lock beside its run.json)."""
    import override_store
    run_dir = Path(run_dir)
    hold = override_store.locked(run_dir / 'run.json', timeout=0)
    try:
        hold.__enter__()
    except TimeoutError:
        return ({'status': 'run_in_progress', 'run': str(run_dir), 'do_not_resend': True,
                 'next': 'Another start of this run is running now; nothing was pushed, removed or sent. Wait for it.'},
                EXIT_PENDING)
    try:
        try:
            answer, code = _run(run_dir, wait, environ, output_path=output_path)
        except Exception as exc:  # noqa: BLE001 - background watcher must report errors instead of dying silently
            answer = {
                'status': 'watcher_error',
                'run': str(run_dir),
                'do_not_resend': True,
                'error': f'{type(exc).__name__}: {exc}'[:300],
                'next': 'Gemini Task watcher encountered an error. Run continuation_argv to inspect or collect the task.',
            }
            code = EXIT_FAILED
        try:
            facts = json.loads((run_dir / 'run.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            facts = {}
        if facts.get('notify') and facts.get('parent_id'):
            _write_json_file(run_dir / 'result.json', answer)      # the send may wait more than an hour
            notice = _deliver_notice(facts, answer, run_dir, send=send)
            if notice is not None:
                answer = dict(answer, notice=notice)
        _write_json_file(run_dir / 'result.json', answer)
        return answer, code
    finally:
        hold.__exit__(None, None, None)


def _run(run_dir, wait, environ, *, output_path=None):
    facts = json.loads((run_dir / 'run.json').read_text(encoding='utf-8'))
    account, run_id = facts['account'], facts['run_id']
    tool = tool_dir(environ=environ)
    try:
        intent = json.loads((run_dir / STARTING).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        intent = None
    if intent is not None and _state(run_dir / str(intent.get('attempt'))) is None:
        return _unknown(run_dir, 'its runner gave no readable state, or the command was stopped')
    attempts = _attempts(run_dir)
    last = attempts[-1] if attempts else None
    state = _state(last) if last else None
    url = str((state or {}).get('conversation_url') or '')
    sending, collecting = False, False
    try:
        if state and state.get('status') == 'completed':
            # Collected before. When its files could not all be written (a reply whose formatting broke a hash), the
            # answer is read again from the conversation; it is never sent again.
            applied = _applied(last)
            if (facts.get('manifest') and applied.get('code') not in (None, EXIT_OK)
                    and applied.get('status') != 'blocked_needs_input' and CONVERSATION.match(url)):
                collecting = True
                _tool(['collect', '--out', str(last), '--wait', str(wait), '--again', '--stop-started'],
                      wait + RUN_GRACE_SECONDS, environ)
        elif last is not None and not not_sent(state):
            # Sent, or may have been: never again. Collected by its conversation's address when the page gave one.
            if not CONVERSATION.match(url):
                return ({'status': (state or {}).get('status') or 'unknown', 'run': str(run_dir), 'do_not_resend': True,
                         'next': 'The prompt may have been sent (its runner sent it, or did not end by itself) and its '
                                 'conversation has no address to collect it by. Do not send it again: the owner finds '
                                 'it among the Gemini app\'s recent tasks.'}, EXIT_FAILED)
            collecting = True
            _tool(['collect', '--out', str(last), '--wait', str(wait), '--stop-started'], wait + RUN_GRACE_SECONDS, environ)
        else:
            absent = missing(environ=environ)       # found before anything is held, pushed or sent
            if absent:
                return {'status': 'tool_unavailable', 'run': str(run_dir), 'do_not_resend': False, 'next': absent}, EXIT_FAILED
            plan = None
            if facts.get('transfer_plan'):
                plan, refused = _read_transfer_plan(facts)
                if refused:
                    return ({'status': 'transfer_push_failed', 'run': str(run_dir), 'do_not_resend': False,
                             'next': 'Nothing was sent: ' + refused + ' Then run this command again.'}, EXIT_FAILED)
            blocked = _take_workspace(facts, run_id)
            if blocked:
                return dict(blocked, run=str(run_dir)), EXIT_FAILED
            last = run_dir / f'attempt-{len(attempts) + 1}'
            (run_dir / STARTING).write_text(json.dumps({'attempt': last.name}) + '\n', encoding='utf-8', newline='\n')
            importing = []
            if plan is not None:
                importing, refused = _push(facts, plan)
                if refused:
                    (run_dir / STARTING).unlink(missing_ok=True)
                    _registry_note('not_sent', run_id)
                    return ({'status': 'transfer_push_failed', 'run': str(run_dir), 'do_not_resend': False,
                             'next': 'Nothing was sent: ' + refused + ' Then run this command again.'}, EXIT_FAILED)
            sending = True
            _tool(['run', '--task', '--model', 'Neon', '--account', account_name(account),
                   '--prompt-file', str(run_dir / 'prompt.md'), *importing, '--out', str(last), '--wait', str(wait),
                   '--stop-started'], wait + RUN_GRACE_SECONDS, environ)
    except subprocess.TimeoutExpired:
        # The runner was killed: the bridge it started is stopped (`release`), and the attempt, which did not end by
        # itself, is only ever collected from here on.
        try:
            _tool(['release', '--out', str(last)], RELEASE_SECONDS, environ)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return ({'status': 'runner_timeout', 'run': str(run_dir), 'do_not_resend': True,
                 'next': 'The gemini-web runner did not end in time. Run this command again: it collects the task by '
                         'its conversation\'s address when the page gave one, and never sends the prompt again.'},
                EXIT_PENDING)
    except OSError as exc:
        if collecting:
            kind = 'tool_unavailable' if isinstance(exc, ToolNotStarted) else 'runner_error'
            return ({'status': kind, 'run': str(run_dir), 'attempt': last.name, 'do_not_resend': True,
                     'next': f'Could not collect the task ({exc}). The prompt is not sent again; run this command '
                             'again once the tool can run.'}, EXIT_FAILED)
        if not sending or isinstance(exc, ToolNotStarted):
            (run_dir / STARTING).unlink(missing_ok=True)
            _registry_note('not_sent', run_id)
            _settle_transfer(facts)
            return {'status': 'tool_unavailable', 'run': str(run_dir), 'do_not_resend': False, 'next': str(exc)}, EXIT_FAILED
        current = _state(last)
        if not not_sent(current):
            return _unknown(run_dir, str(exc), current)     # it ran and did not end before sending: nothing is settled
    state = _state(last) or {}
    status = state.get('status') or 'runner_error'
    sent = not not_sent(state)
    if (state.get('import') or {}).get('status') == 'imported' and facts.get('transfer_plan'):
        import transfer_repo
        started = _moment(state.get('started_at'))
        if started is not None:                     # this account was seen reading the repository from then on
            try:
                plan = json.loads(Path(facts['transfer_plan']).read_text(encoding='utf-8'))
                transfer_repo.readable(account, plan['repo'], started.timestamp())
            except (OSError, ValueError, KeyError):
                pass
    if status == 'import_failed' and not sent and facts.get('transfer_plan'):
        return _import_refused(facts, run_dir, last, account, run_id, state)
    if isinstance(state.get('usage'), dict):
        _keep_reading(account, state['usage'])
    answer = {'status': status, 'run': str(run_dir), 'attempt': last.name, 'account': account,
              'conversation_url': state.get('conversation_url'), 'model': state.get('model'),
              'steps': state.get('steps'), 'do_not_resend': sent}
    if status not in ('login_required', 'dialog_required') and (state.get('send_started') or status == 'completed'):
        clear_owner_hold(account)                   # this run got past the page an owner stop was on
    if status == 'completed':
        response = (last / 'response.md').read_text(encoding='utf-8')
        answer['response_file'] = str(last / 'response.md')
        answer['remote_status'] = 'completed'
        code = EXIT_OK
        if facts.get('manifest'):
            apply_outcome = {}
            code = _apply(facts, response, run_id, outcome=apply_outcome)
            apply_status = apply_outcome.get('delivery_status') or ('completed' if code == EXIT_OK else 'apply_failed')
            (last / 'applied.json').write_text(
                json.dumps({'code': code, 'status': apply_status}) + '\n', encoding='utf-8', newline='\n')
            if code != EXIT_OK:
                if apply_status == 'blocked_needs_input':
                    answer['status'] = 'blocked_needs_input'
                    if apply_outcome.get('writes'):
                        answer['files'] = 'Remote worker returned BLOCKED / needs_input; nothing was written to the workspace.'
                        answer['next'] = ('Remote worker reported missing prerequisites or refused to apply changes. '
                                          'Review the blocked reason in response_file, supply the missing inputs or '
                                          'authorization, or re-roll locally (--local-only).')
                    else:
                        answer['files'] = 'Read-only remote worker returned BLOCKED / needs_input; no --output was published.'
                        answer['next'] = ('Read-only remote worker reported missing prerequisites. Review the blocked '
                                          'reason in response_file and supply the missing inputs before rolling again.')
                else:
                    answer['status'] = 'apply_failed'
                    answer['files'] = 'Reply not accepted in full; see stderr. No --output was published.'
                    answer['next'] = 'Repeat this command to collect the reply without resending the prompt.'
            else:
                answer['files'] = 'written as stderr says'
        target_output = output_path if output_path is not None else facts.get('output_path')
        if code == EXIT_OK and target_output:
            import host_placement
            receipt_path = last / OUTPUT_RECEIPT_FILE
            resp_sha = hashlib.sha256(response.encode('utf-8')).hexdigest()
            try:
                validated_target = host_placement.validate_output_path(target_output)
                prior_out = _read_json_file(receipt_path)
                if (prior_out.get('written') is True
                        and prior_out.get('output_path') == validated_target
                        and prior_out.get('response_sha256') == resp_sha):
                    answer['output_path'] = prior_out['output_path']
                    answer['output_bytes'] = prior_out.get('output_bytes', 0)
                    answer['output_written'] = True
                    answer['output_already_written'] = True
                else:
                    written = host_placement.atomic_write_output(validated_target, response)
                    answer['output_path'] = written['output_path']
                    answer['output_bytes'] = written['bytes_written']
                    answer['output_written'] = True
                    _write_json_file(receipt_path, {
                        'written': True,
                        'output_path': written['output_path'],
                        'output_bytes': written['bytes_written'],
                        'attempt': last.name,
                        'response_sha256': resp_sha,
                    })
            except (OSError, ValueError) as exc:
                answer['status'] = 'output_write_failed'
                answer['output_path'] = str(target_output)
                answer['output_written'] = False
                answer['output_error'] = f'{type(exc).__name__}: {exc}'
                answer['next'] = (
                    f"Task completed (response kept at {answer['response_file']}), but writing --output "
                    f"{target_output} failed: {type(exc).__name__}: {exc}. Fix the path/permissions and run "
                    'continuation_argv again to retry writing --output without resending.'
                )
                code = EXIT_FAILED
        answer['delivery_status'] = answer['status']
        said = [line.split(':', 1)[1].strip() for line in response.splitlines()
                if line.strip().lower().startswith('verified on:')]
        answer['verified_on'] = said[-1] if said else None
        answer['runs_on'] = facts.get('runs_on')
        answer['not_verified_here'] = ('Nothing of this result was run on this machine: the task worked on its own '
                                       'computer (verified_on, as its reply says). Read the code and run its tests here '
                                       'before relying on it.')
        if code != EXIT_OK:
            _registry_note('failed', run_id, f"gemini_task_{answer['delivery_status']}")
        else:
            _registry_note('completed', run_id)
        _settle_transfer(facts)
        return answer, code
    if status in OWNER_ACTIONS:
        answer['owner_action'] = OWNER_ACTIONS[status].format(tool=tool or '<gemini-web>', account=account_name(account),
                                                              url=state.get('conversation_url') or 'its conversation')
        answer['next'] = ('This needs the owner, not a retry: tell the user ' + answer['owner_action']
                          + (' The prompt was not sent.' if not sent else ''))
        if status in ('login_required', 'dialog_required'):
            hold_for_owner(account, status, state.get('dialog_at'))
        _registry_note('not_sent' if not sent else 'open', run_id)
        if not sent:
            _settle_transfer(facts)
        return answer, EXIT_OWNER
    if status == 'limit_reached':
        answer['latched'] = latched = latch_limit(account, environ, state.get('usage'))
        answer['next'] = (f"The account is at its Gemini app usage limit; {latched['windows'] if latched['windows'] == 'all' else ', '.join(latched['windows'])} "
                          f"latched, {latched['text'] or 'until the next roll'}. Roll the brief again: another route takes it.")
        _registry_note('not_sent' if not sent else 'failed', run_id, 'gemini_task_limit_reached')
        _settle_transfer(facts)
        return answer, EXIT_FAILED
    if status == 'timeout_or_pending':
        _registry_note('open', run_id)
        answer['next'] = ('The task is still running in the cloud. Run this command again later to collect it; the '
                          'prompt is not sent again.')
        return answer, EXIT_PENDING
    if sent and not state.get('final'):
        return _unknown(run_dir, state.get('message') or f'its runner did not end by itself ({status})', state)
    # Not sent (account_busy, bridge_unavailable, an error before sending): this command may run again, and the
    # workspace is free meanwhile. Sent and ended by itself (`final`) with a failure: never resent.
    answer['message'] = state.get('message')
    answer['next'] = ('Run this command again later: the prompt was not sent.' if not sent else
                      'The prompt was sent, or may have been, and the run failed; do not send it again (conversation_url).')
    _registry_note('failed' if sent else 'not_sent', run_id, f'gemini_task_{status}')
    _settle_transfer(facts)
    return answer, EXIT_FAILED


def _import_refused(facts, run_dir, last, account, run_id, state):
    """The task's app did not import the job branch, so nothing was sent and the branch goes. When its import call gave
    the answer measured to mean the account cannot read the transfer repository (UNREADABLE_CALL with no word of the
    app's: GitHub not linked in its app, or Google's GitHub app not installed on that repository), the account is out of
    transfer work through that repository for a while (transfer_repo.mark_unreadable) and the brief rolls on to another
    route; otherwise (a refusal in the app's words, another failure of the call, a page that did not open) this command
    may run again."""
    import transfer_repo
    _settle_transfer(facts)
    _registry_note('not_sent', run_id)
    call, said = state.get('import_call') or {}, state.get('message') or 'the import did not complete'
    answer = {'status': 'import_failed', 'run': str(run_dir), 'attempt': last.name, 'account': account,
              'do_not_resend': False, 'message': said}
    repo = (json.loads(Path(facts['transfer_plan']).read_text(encoding='utf-8')) or {}).get('repo')
    if call.get('code') == UNREADABLE_CALL and not call.get('said') and repo:
        transfer_repo.mark_unreadable(account, repo, said)
        until = (transfer_repo.unreadable(account, repo) or {}).get('until')
        answer['next'] = ('Nothing was sent: this account could not import the private transfer repository (' + said
                          + '). It is out of work that goes through that repository'
                          + (f' for {transfer_repo.UNREADABLE_SECONDS // 3600} h' if until else '')
                          + ', so roll the brief again: another route takes it. To use this account for such work, link '
                          'GitHub in its Gemini app and install Google\'s GitHub app on the transfer repository.')
    else:
        answer['next'] = f'Nothing was sent: {said}. Run this command again (it pushes and imports again), or roll again.'
    return answer, EXIT_FAILED


def main(argv=None):
    parser = argparse.ArgumentParser(prog='agentcompass gemini-task',
                                     description='Run or collect a Gemini Task route launch that roll prepared.')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p_run = sub.add_parser('run', help='Send the prepared prompt once, wait for the task, apply returned files.')
    p_run.add_argument('--run', required=True, help='The run directory roll prepared (next_argv names it).')
    p_run.add_argument('--wait', type=int, default=WAIT_SECONDS, help='Seconds to wait for the task now.')
    p_run.add_argument('--output', help='Optional local file path to atomically write the completed reply (UTF-8 LF).')
    args = parser.parse_args(argv)
    answer, code = run(args.run, args.wait, output_path=args.output)
    print(json.dumps(answer, ensure_ascii=False, indent=1))
    return code


if __name__ == '__main__':
    sys.exit(main())
