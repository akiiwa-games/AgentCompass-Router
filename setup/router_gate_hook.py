"""Native PreToolUse hook that enforces routing (`agentcompass roll`) before spawning subagents.

Supports Claude Code, Codex CLI, Antigravity IDE/CLI, and Pi hook payloads on stdin.

Dispatch-labelled Paseo launches consume a task-bound, one-use durable claim.
Native sub-agent launches pass only on one of two writer facts:
1. an unconsumed `status: native` hand-over recorded by `roll` in `dispatch_registry`;
2. a recent standalone `record` row of this session in `router-ledger.jsonl`.
A Paseo schedule (`create_schedule`, a re-targeting `update_schedule`) is routed by the gate itself: it plans the
schedule's prompt and answers with the provider and model to create it with. A `plan` row never authorizes a worker launch.
"""
from __future__ import annotations

import ast
import datetime as dt
import hashlib
import importlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import sqlite3
import tempfile
import time
import warnings
from pathlib import Path

HOME = Path.home()
DEFAULT_LEDGER = HOME / ".agent-compass" / "router-ledger.jsonl"
LEDGER_TAIL_BYTES = 1024 * 1024
def router_command() -> str:
    """What the deny messages tell the agent to run: the console script when installed, else this checkout's package directory."""
    if getattr(sys, "frozen", False):
        return "agentcompass"
    here = Path(__file__).resolve()
    root = here.parents[1]
    if (
        "site-packages" in here.parts
        or not (root / "pyproject.toml").is_file()
        or not (root / "agentcompass" / "__main__.py").is_file()
    ):
        return "agentcompass"
    return f"python -X utf8 {(root / 'agentcompass').as_posix()}"


ROUTER_CMD = router_command()

# What this run could not check, one "what (detail)" each, in the order it happened. The gate allows when a check cannot
# be made (its documented degrade: it guards against accidental launches and is not a security boundary); the answer
# carries this list (`format_response`) so that allow is not silent. The detail is an error's type, never its text,
# which may hold a path, a credential or the task.
UNEVALUATED: list[str] = []


def note_unevaluated(what: str, detail: object) -> None:
    entry = f"{what} ({detail if isinstance(detail, str) else type(detail).__name__})"
    if entry not in UNEVALUATED:
        UNEVALUATED.append(entry)


def attempt(check: str, call, default):
    """The one place a failing check is caught: `default` stands in for its answer and the check is noted."""
    try:
        return call()
    except Exception as exc:
        note_unevaluated(check, exc)
        return default


def unevaluated_notice() -> str:
    return ("[Router Gate] Allowed without checking: " + "; ".join(UNEVALUATED)
            + ". The call was not judged on these; nothing was blocked because of them.") if UNEVALUATED else ""


# What the gate fills into the call it allows, under the call's own argument names (`format_response`). Only a host
# whose hook may change a call's arguments without also deciding its permission takes it:
#   antigravity  `overwrite`: "Replacement arguments merged (shallow top-level merge) into toolCall.args before
#                execution" beside any decision (antigravity.google/docs/hooks, PreToolUse)
#   pi           a `tool_call` handler may mutate `event.input` in place (pi docs, extensions.md), which the generated
#                extension does with this answer's `input` (sync_host_globals.PI_ROUTER_GATE_TS)
# Claude Code and Codex take `updatedInput` together with `permissionDecision: "allow"`, which also skips the host's own
# permission prompt (code.claude.com/docs/en/hooks, PreToolUse decision control); the gate decides no permission, so
# there the same values go back as a refusal the caller repeats the call with (`fill_reason`).
REWRITE: dict = {}
REWRITING_HARNESSES = frozenset({"antigravity", "pi"})
DEFAULT_PASEO_AGENTS = HOME / ".paseo" / "agents"
DEFAULT_WINDOW_SECONDS = 900  # 15 minutes

# Every tool set below holds base names. A host exposes an MCP tool as `mcp__<server>__<tool>`, and a proxy that
# re-exports another host's tools nests the prefix (`mcp__magpie__mcp__paseo__send_agent_prompt`); base_tool_name
# strips exactly that structure before any comparison, so a prefix never changes what a call is.
DIRECT_SUBAGENT_TOOLS = frozenset({
    "Agent", "Task", "dispatch_agent", "spawn_agent", "invoke_subagent", "create_agent",
    "delegate_task",  # T3 Code's orchestrator MCP server (`t3-code`)
    # Claude Code's Workflow runs a script whose agent() calls start sub-agents inside the runtime; those launches
    # never pass through a PreToolUse hook, so the Workflow call itself is the launch.
    "Workflow",
    "create_schedule",  # Paseo: "Create a recurring schedule that starts a new agent on a cron cadence."
})

# Claude Code built-in agents that are a host tool or command in agent form. Calling one hands no work to a worker,
# so that call is not a launch:
#   web-fetch          stands in for the WebFetch tool in a session that has none of its own; WebFetch is its only
#                      tool, and the host presents calling it as ordinary tool use (the session's own agent list)
#   statusline-setup   what the `/statusline` command runs to write the status line setting
#   claude-code-guide  answers questions about Claude Code itself
# (code.claude.com/docs/en/sub-agents, "Built-in subagents"). Explore, Plan, general-purpose, claude and fork do the
# session's own work in another context: they stay launches. Codex `spawn_agent` roles (default, explorer, worker)
# and Antigravity `invoke_subagent` types (self, DeepCoder, DeepInvestigator, teamwork_*) are all delegated work, so
# those hosts have no entry here. A project or user definition of one of these names replaces the built-in and
# carries tools of its own (same page, "Choose the subagent scope"); that one is a launch.
CLAUDE_AGENT_TOOLS = frozenset({"Agent", "Task"})
HOST_TOOL_AGENTS = frozenset({"web-fetch", "statusline-setup", "claude-code-guide"})

# Paseo update_schedule re-targets an existing schedule's new-agent launch when it names a provider or model.
SCHEDULE_RETARGET_TOOLS = frozenset({"update_schedule"})
SCHEDULE_TARGET_FIELDS = ("provider", "model")
PASEO_TURN_TOOLS = frozenset({"send_agent_prompt", "run_turn", "send_message"})
CODEMODE_TOOLS = frozenset({"codemode", "execute_code"})
WORKER_QUESTION_TOOLS = frozenset({"AskUserQuestion", "ask_user_question", "request_user_input", "request_user_input_async"})
SHELL_TOOLS = frozenset({"Bash", "bash", "PowerShell", "powershell", "exec", "exec_command", "run_command", "shell"})

# `mcp__<server>__`, nested when a proxy re-exports another server's tools (`mcp__magpie__mcp__paseo__x`). Server
# names are the host's normalized identifiers (letters, digits, `_`, `-`), so one may itself hold `__` or end in `_`.
# Because the class holds `_`, nested prefixes are also one prefix whose server name is `magpie__mcp__paseo`: one
# optional prefix accepts exactly the names a repeated one does, and its single greedy run keeps a match linear in
# the name's length, where a repeated `(?:mcp__[...]+?__)*` backtracks exponentially on a name that fails.
MCP_PREFIX = r"mcp__[A-Za-z0-9_-]+__"
CODEMODE_TURN_AGENT_RE = re.compile(r"\b(?:mcp__\w+__)?(?:run_turn|send_message|send_agent_prompt)\s*\(")
WRAPPED_AGENT_CALL_RE = re.compile(
    r"\b((?:mcp__\w+__)?(?:create_agent|spawn_agent|run_turn|send_message|send_agent_prompt))\s*\("
)
# Literal-only extraction: never evaluate wrapper code. Dynamic JS remains a
# legacy presence check; it cannot supply a trustworthy structured launch spec.
JS_TOKEN_RE = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|//[^\n]*|/\*[\s\S]*?\*/|[A-Za-z_$][\w$]*|[^\s]''')
CODEX_EXEC_CMD_RE = re.compile(r'exec_command\s*\(\s*\{\s*(?:"cmd"|cmd)\s*:\s*("(?:\\.|[^"\\])*")', re.S)
LAUNCH_PROVIDER_RE = re.compile(
    r"""(?:(?:\\?["']provider\\?["']|\bprovider)\s*:\s*\\?["']([\w.-]+)|--provider(?:=|\s+)(?:\\?["'])?([\w.-]+)|CLAUDE_CONFIG_DIR\s*=\s*(?:\\?["'])?[^\s"']*\.(claude(?:-[\w.-]+)?)\b)""",
    re.I,
)
UUID_RE = re.compile(r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.I)
TURN_TARGET_ARG_RE = re.compile(
    r"\b(?:agentId|agent_id|id|target)\s*:\s*(?:\\?[\"']([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\\?[\"']|([A-Za-z_$][\w$]*))",
    re.I,
)


# What the installed hook matchers must route here: every base name evaluate_payload acts on.
HOOKED_TOOLS = DIRECT_SUBAGENT_TOOLS | SCHEDULE_RETARGET_TOOLS | PASEO_TURN_TOOLS | CODEMODE_TOOLS | SHELL_TOOLS

# One pattern classifies a name here and, anchored, is the installed matcher (and the Pi extension's test), so the
# hook and the gate cannot disagree: a whole name is a hooked base tool behind any number of MCP server prefixes
# (see MCP_PREFIX), wherever each server name ends (`mcp__paseo___create_agent`, `mcp__my__srv__Agent`).
# The syntax is the subset Python and JavaScript share (no named groups, no lookbehind).
TOOL_NAME_PATTERN = (f"(?:{MCP_PREFIX})?("
                     + "|".join(sorted(HOOKED_TOOLS, key=lambda n: (n.lower(), n))) + ")")
TOOL_NAME_RE = re.compile(TOOL_NAME_PATTERN)


def base_tool_name(name: str) -> str:
    """The hooked tool a call names, prefixes removed (`mcp__magpie__Agent` is `Agent`); any other name unchanged."""
    name = str(name or "")
    match = TOOL_NAME_RE.fullmatch(name)
    return match.group(1) if match else name


def hook_matcher() -> str:
    """The PreToolUse matcher: TOOL_NAME_PATTERN anchored, as Claude Code and Gemini test a matcher unanchored.

    `ListAgents` does not reach the hook. Worker question tools keep their substring reach (`x.ask_user_question`).
    """
    questions = "|".join(sorted(WORKER_QUESTION_TOOLS, key=lambda n: (-len(n), n)))
    return f"^{TOOL_NAME_PATTERN}$|{questions}"


def parse_ts(value: object) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return parsed.astimezone(dt.timezone.utc) if parsed.tzinfo else None


def normalize_input(raw_input: object) -> dict:
    if isinstance(raw_input, dict):
        return raw_input
    if isinstance(raw_input, str):
        return {"_raw": raw_input}
    return {}


def harness_kind_of(payload: dict) -> str:
    if "toolCall" in payload or "workspaceRoots" in payload:
        return "antigravity"
    return "pi" if "toolName" in payload and "tool_name" not in payload else "claude_or_codex"


def extract_tool_call(payload: dict) -> tuple[str, dict, str]:
    """Return (tool_name, tool_input, harness_kind) from a hook stdin payload."""
    kind = harness_kind_of(payload)
    if kind == "antigravity":
        tc = payload.get("toolCall") or {}
        name = str(tc.get("name") or "")
        args = normalize_input(tc.get("args"))
        return name, args, kind
    if kind == "pi":
        name = str(payload.get("toolName") or "")
        args = normalize_input(payload.get("input"))
        return name, args, kind
    name = str(payload.get("tool_name") or "")
    args = normalize_input(payload.get("tool_input"))
    return name, args, "claude_or_codex"


def extract_shell_commands(tool_input: dict) -> list[tuple[str, bool]]:
    """The texts of a call the gate reads for launches, each with whether the tool's own contract calls it a shell command
    line: a `command` / `cmd` / `CommandLine` argument and the literal `cmd` of an `exec_command({cmd: ...})` inside code
    are; the code itself (`code`, `_raw`: a JavaScript or Python program of a code-mode tool) is not, and is read as a
    command line too only because a launcher may be spelled in it."""
    direct = (
        tool_input.get("command")
        or tool_input.get("cmd")
        or tool_input.get("CommandLine")
    )
    if direct:
        return [(str(direct), True)]
    raw = str(tool_input.get("_raw") or tool_input.get("code") or "")
    if not raw:
        return []
    extracted = []
    for match in CODEX_EXEC_CMD_RE.finditer(raw):
        try:
            extracted.append(json.loads(match.group(1)))
        except ValueError:
            extracted.append(match.group(1))
    return [(command, True) for command in extracted] or [(raw, False)]


def literal_call_args(tokens: list[str], start: int) -> dict:
    """Read a complete static object; never authorize a partial dynamic expression."""
    if start >= len(tokens) or tokens[start] != "{":
        return {}

    def string(token: str) -> str | None:
        if token[:1] not in ("'", '"'):
            return None
        try:
            return ast.literal_eval(token)
        except (ValueError, SyntaxError):
            return None

    def object_at(i: int, depth: int = 0) -> tuple[dict, int]:
        if depth > 30 or tokens[i] != '{':
            raise ValueError('Not a static object')
        result = {}
        i += 1
        while tokens[i] != '}':
            key = string(tokens[i])
            if key is None:
                if not re.fullmatch(r'[A-Za-z_$][\w$]*', tokens[i]):
                    raise ValueError('Dynamic key/spread')
                key = tokens[i]
            if key in result or tokens[i + 1] != ':':
                raise ValueError('Duplicate/dynamic property')
            i += 2
            value = tokens[i]
            if value == '{':
                result[key], i = object_at(i, depth + 1)
            elif string(value) is not None:
                result[key] = string(value)
                i += 1
            elif value in ('true', 'false', 'null'):
                result[key] = {'true': True, 'false': False, 'null': None}[value]
                i += 1
            else:
                raise ValueError('Dynamic value')
            if tokens[i] == ',':
                i += 1
            elif tokens[i] != '}':
                raise ValueError('Dynamic expression')
        return result, i + 1

    try:
        result, end = object_at(start)
        return result if tokens[end] == ')' else {}
    except (ValueError, IndexError):
        return {}


def wrapped_agent_calls(tool_name: str, tool_input: dict) -> list[tuple[str, dict]]:
    if tool_name not in CODEMODE_TOOLS | SHELL_TOOLS:
        return []
    code = str(tool_input.get("code") or tool_input.get("script") or tool_input.get("_raw") or "")
    tokens = [token for token in JS_TOKEN_RE.findall(code) if not token.startswith(("//", "/*"))]
    return [
        (base_tool_name(token), literal_call_args(tokens, i + 2))
        for i, token in enumerate(tokens[:-1])
        if (WRAPPED_AGENT_CALL_RE.fullmatch(token + "(") or
            re.split(r'__|\.', token)[-1] in WORKER_QUESTION_TOOLS) and tokens[i + 1] == "("
    ]


def _target_options_dict(options_obj: object) -> dict[str, str]:
    if isinstance(options_obj, dict):
        return {str(k): str(v) for k, v in options_obj.items() if k and v not in (None, "")}
    if isinstance(options_obj, list):
        return {str(i["id"]): str(i["value"]) for i in options_obj
                if isinstance(i, dict) and i.get("id") and i.get("value") not in (None, "")}
    return {}


def normalize_launch(spec: dict) -> dict[str, str]:
    # Paseo agent records keep launch settings under "config"; T3 delegate_task nests target.{driverKind,model,options}.
    settings = next((v for v in (spec.get("settings"), spec.get("config")) if isinstance(v, dict)), {})
    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    opts = _target_options_dict(target.get("options"))
    raw_driver = str(target.get("driverKind") or "").strip()
    driver_prov = router_owner("account_fleet", "t3_driver_family")(raw_driver) if raw_driver else ""
    provider = str(spec.get("provider") or target.get("provider") or driver_prov or "").strip()
    provider, sep, paired_model = provider.partition("/")
    model = str((paired_model if sep else "") or spec.get("model") or spec.get("Model")
                or target.get("model") or settings.get("model") or "").strip()
    if provider == "pi" and model.startswith("openai-codex/"):
        model = model.removeprefix("openai-codex/")
    elif provider == "opencode" and model.startswith("opencode/"):
        model = model.removeprefix("opencode/")
    effort = str(spec.get("effort") or spec.get("reasoning_effort") or spec.get("thinkingOptionId")
                 or target.get("effort") or target.get("thinkingOptionId")
                 or opts.get("effort") or opts.get("reasoningEffort") or settings.get("thinkingOptionId") or "").strip()
    account = str(spec.get("account") or "").strip()
    return {k: v for k, v in {"provider": provider, "model": model, "effort": effort, "account": account}.items() if v}


# `paseo schedule create|update` options that name the launch, as the MCP tools' argument keys normalize_launch reads.
PASEO_SCHEDULE_OPTIONS = {"--provider": "provider", "--model": "model", "--thinking": "thinkingOptionId", "--mode": "mode",
                          "--prompt": "prompt", "--cwd": "cwd"}
# Every option of `paseo schedule create|update` that takes a value (`--help`, paseo 0.17), so the one word left is the
# command's argument: the prompt of a create, the id of an update.
PASEO_SCHEDULE_VALUE_OPTIONS = frozenset({
    "--every", "--cron", "--timezone", "--name", "--provider", "--model", "--mode", "--thinking", "--cwd", "--prompt",
    "--max-runs", "--expires-in", "--host", "--home", "-o", "--format"})
PASEO_SCHEDULE_ARGUMENT = {"create_schedule": "prompt", "update_schedule": "id"}
ORCA_LAUNCH_OPTIONS = {
    "--agent": "provider", "-a": "provider", "--provider": "provider",
    "--model": "model", "-m": "model",
    "--effort": "effort", "--reasoning-effort": "effort",
}
ORCA_RAW_FLAGS = {
    "--agent": "--agent", "-a": "--agent", "--provider": "--agent",
    "--model": "--model", "-m": "--model",
    "--effort": "--effort", "--reasoning-effort": "--effort",
}


UNKNOWN_CLI_VALUE = "<not a literal>"
UNSPECIFIED_LAUNCH_VALUE = "<unspecified>"

# The Paseo CLI (commander): global options are accepted before and between command words, on the root and on
# `schedule`/`agent` alike (`paseo --json schedule create`, `paseo schedule --json create`).
PASEO_VALUE_OPTIONS = frozenset({"-o", "--format", "--host", "--home"})
PASEO_GROUP_COMMANDS = frozenset({"agent", "schedule"})
# Commands that create and start an agent. A schedule launch is judged as the MCP schedule tools.
PASEO_LAUNCH_COMMANDS = frozenset({("run",), ("agent", "run"), ("agent", "create"), ("agent", "start"),
                                   ("agent", "spawn"), ("create_agent",)})
PASEO_SCHEDULE_COMMANDS = {("schedule", "create"): "create_schedule", ("schedule", "update"): "update_schedule"}
# A cli_turn_calls entry for a worker launcher a shell command runs, args {"trigger": "shell:<launcher>"}; the launch
# itself is judged on the shell call.
SHELL_LAUNCH = "shell_launch"
# Words of the Dot runner that only inspect: help, a dry check, diagnostics, or an existing task's status or result.
# A CLI asked for its help prints it and starts nothing, whichever spelling asks.
HELP_FLAGS = frozenset({"--help", "-h"})
DOT_INSPECT_WORDS = HELP_FLAGS | {"--check-only", "doctor", "status", "--task-id"}
ORCA_LAUNCH_COMMANDS = frozenset({("orchestration", "worker-start"), ("agent", "launch")})
# LiWork ships the Orca CLI under both names. `orchestration send --to dispatch:<id>` hands the worker of that dispatch
# another turn (it reopens a settled one): a cli_turn_calls entry ORCA_TURN, args {"dispatch": <id>, "program": <word>}.
ORCA_PROGRAMS = frozenset({"orca", "liwork"})
ORCA_SEND_COMMAND = ("orchestration", "send")
ORCA_DISPATCH_PREFIX = "dispatch:"
ORCA_TURN = "orca_turn"
ORCA_LAUNCH_TRIGGER = "shell:orca worker launch"
ORCA_PROBE_SECONDS = 5
# Programs that run another command line: shells take it after -c / -Command / /c, package runners as their argv.
SHELL_PROGRAMS = frozenset({"bash", "sh", "zsh", "dash", "pwsh", "powershell", "cmd"})
POSIX_SHELL_COMMAND_FLAG_RE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")   # `-c`, `-lc`, `-ec`
# `//c` is `/c` written through Git Bash, which would otherwise convert `/c` into a path.
WINDOWS_SHELL_COMMAND_FLAGS = frozenset({"-c", "-command", "/c", "/k", "//c", "//k"})
# Options of a POSIX shell that take a value; its first other non-option word is a script file.
POSIX_SHELL_VALUE_OPTIONS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
PACKAGE_RUNNERS = {"npx": (), "bunx": (), "pnpm": ("dlx", "exec"), "yarn": ("dlx", "exec")}
START_PROCESS = frozenset({"start-process", "saps"})
PYTHON_STEM_RE = re.compile(r"py|python(?:\d+(?:\.\d+)*)?w?")
PYTHON_VALUE_FLAGS = frozenset({"-X", "-W"})
NODE_VALUE_FLAGS = frozenset({"-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions"})
NODE_CODE_FLAGS = frozenset({"-e", "--eval", "-p", "--print"})
# Words before a program that run it rather than being it: shell keywords and prefix commands without options.
COMMAND_PREFIX_WORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "time", "exec",
                                  "command", "call"})
ENV_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.S)
# Programs that run the command after their own options: name -> (subcommands of which one must follow, options that
# take a value, positional arguments before the command). `timeout 600 <command>`, `uv tool run <command>`.
UV_VALUE_OPTIONS = frozenset({"--with", "--with-requirements", "--python", "-p", "--project", "--directory",
                              "--package", "--extra", "--group", "--env-file", "--index", "--from"})
PASS_THROUGH_WRAPPERS = {
    "env": ((), frozenset({"-u", "--unset", "-C", "--chdir"}), 0),   # -S / --split-string: command_words
    "timeout": ((), frozenset({"-s", "--signal", "-k", "--kill-after"}), 1),
    "sudo": ((), frozenset({"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-C", "-D",
                            "--chdir", "-r", "--role", "-t", "--type", "-U", "--other-user"}), 0),
    "nice": ((), frozenset({"-n", "--adjustment"}), 0),
    "nohup": ((), frozenset(), 0),
    "setsid": ((), frozenset(), 0),
    "stdbuf": ((), frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}), 0),
    "winpty": ((), frozenset(), 0),
    "wsl": ((), frozenset({"-d", "--distribution", "-u", "--user", "--cd"}), 0),
    "uv": ((("run",), ("tool", "run")), UV_VALUE_OPTIONS, 0),
    "uvx": ((), UV_VALUE_OPTIONS, 0),
    "pipx": ((("run",),), frozenset({"--spec", "--python", "--pip-args"}), 0),
    "poetry": ((("run",),), frozenset({"-C", "--directory", "-P", "--project"}), 0),
}
ENV_SPLIT_OPTIONS = ("-S", "--split-string")
LAUNCHER_SUFFIXES = (".exe", ".cmd", ".bat", ".ps1", ".js", ".mjs", ".cjs")


def program_name(word: str) -> str:
    """`C:\\x\\Paseo.CMD` -> `paseo.cmd`; the program a command word runs, lower-cased."""
    return word.replace("\\", "/").rsplit("/", 1)[-1].lower()


def program_stem(word: str) -> str:
    """`C:\\x\\Paseo.CMD` -> `paseo`: the program name without a Windows or Node launcher suffix."""
    name = program_name(word)
    return next((name[:-len(s)] for s in LAUNCHER_SUFFIXES if name.endswith(s)), name)


class ShellParseError(ValueError):
    """A command line no shell would run: an unterminated quote, substitution, comment or here-string."""


# How a command line is read: by the shell of the tool that sent it, or the shell a wrapper starts.
POSIX, POWERSHELL, CMD = "posix", "powershell", "cmd"
SHELL_TOOL_DIALECTS = {"Bash": POSIX, "bash": POSIX, "PowerShell": POWERSHELL, "powershell": POWERSHELL}
HOST_SHELL_DIALECT = POWERSHELL if os.name == "nt" else POSIX
# A line the chosen dialect cannot parse is read in this one before it counts as undecidable.
FALLBACK_DIALECT = {POSIX: POWERSHELL, POWERSHELL: POSIX}
SHELL_ESCAPE = {POSIX: "\\", POWERSHELL: "`", CMD: "^"}
# Characters a POSIX backslash outside quotes escapes. Before any other character it is kept, as a Windows path
# separator in a command a host sends through bash.
POSIX_ESCAPED = frozenset(" \t\"'\\;&|()<>{}$`#")
HEREDOC_RE = re.compile(r"""<<(-?)[ \t]*(['"]?)([^\s'"<>;|&()]+)\2""")
# cmd keeps the quotes of `cmd /c "<program>" ...` only for a quoted executable name (`cmd /?`).
CMD_SPECIAL = frozenset('&<>()@^|')
CMD_EXECUTABLE_SUFFIXES = (".exe", ".cmd", ".bat", ".com")


def program_dialect(program: object) -> str | None:
    """The dialect of a shell named as a program (`powershell`, `bash.exe`, `/bin/sh`, `cmd`), else None."""
    if not isinstance(program, str):
        return None
    stem = program_stem(program.strip())
    return (POWERSHELL if stem in ("pwsh", "powershell") else CMD if stem == "cmd"
            else POSIX if stem in SHELL_PROGRAMS else None)


def shell_dialect(tool_name: str, tool_input: dict) -> str:
    """The shell a call's command line is written for, decided from the call.

    A tool that names its shell keeps it (`Bash`, `PowerShell`). Any other shell tool (Codex `exec_command` and
    `exec`, Antigravity `run_command`, `shell`) runs the shell its `shell` argument names, else the host's default
    shell: PowerShell on Windows, a POSIX shell elsewhere.
    """
    named = SHELL_TOOL_DIALECTS.get(base_tool_name(tool_name))
    return named or program_dialect(tool_input.get("shell")) or HOST_SHELL_DIALECT


def read_heredoc(line: str, i: int, delimiter: str, strip_tabs: bool) -> tuple[str, int]:
    """The body of a here-document that starts at `i`, and the index after its delimiter line (or the end)."""
    lines = []
    while i < len(line):
        end = line.find("\n", i)
        end = len(line) if end < 0 else end
        text = line[i:end].rstrip("\r")
        i = end + 1
        if (text.lstrip("\t") if strip_tabs else text) == delimiter:
            break
        lines.append(text)
    return "\n".join(lines), min(i, len(line))


def arithmetic_end(line: str, start: int) -> int:
    """Index of the `)` that balances the `(` at `start` of a POSIX `((...))` arithmetic text."""
    depth = 0
    for i in range(start, len(line)):
        depth += {"(": 1, ")": -1}.get(line[i], 0)
        if not depth:
            return i
    raise ShellParseError("unterminated ((")


def simple_commands(line: str, dialect: str = POSIX) -> list[tuple[list[str], list[str]]]:
    """Each simple command a line runs, as (words, here-document bodies fed to its stdin), read in `dialect`.

    Commands end at an unquoted `;` `&&` `||` `|` `&` newline or bracket; the commands inside `$(...)` are included.
    Quotes are removed from words; quoted text, here-document bodies and PowerShell here-strings and `@(...)`
    arrays are argument text. Raises ShellParseError when the line does not parse.
    """
    return parse_commands(line, 0, dialect, nested=False)[0]


def parse_commands(line: str, i: int, dialect: str, nested: bool) -> tuple[list, int]:
    """simple_commands from `i`; when `nested`, up to the `)` that closes a `$(` and that index."""
    posix, powershell, cmd = dialect == POSIX, dialect == POWERSHELL, dialect == CMD
    escape = SHELL_ESCAPE[dialect]
    commands, words, stdin, heredocs = [], [], [], []
    word, in_word, depth, n = [], False, 0, len(line)

    def end_word():
        nonlocal word, in_word
        if in_word:
            words.append("".join(word))
        word, in_word = [], False

    def end_command():
        nonlocal stdin
        end_word()
        if words:
            commands.append((list(words), stdin))
            words.clear()
            stdin = []

    def substitution(start: int) -> int:
        """Collect the commands of the `$(` whose `(` is at `start`; the index of its `)`."""
        if posix and line[start + 1:start + 2] == "(":     # `$(( 1 << 2 ))` is arithmetic, not commands
            return arithmetic_end(line, start)
        inner, end = parse_commands(line, start + 1, dialect, nested=True)
        commands.extend(inner)
        return end

    def standalone(at: int) -> bool:
        return line[at + 1:at + 2] in ("", " ", "\t", "\r", "\n", ";", "|", "&", ")")

    while i < n:
        c, nxt = line[i], line[i + 1:i + 2]
        if c == escape and line.startswith(("\n", "\r\n"), i + 1):    # line continuation
            i = line.index("\n", i) + 1
        elif c == escape and nxt and (not posix or nxt in POSIX_ESCAPED):
            word.append(nxt)
            in_word, i = True, i + 2
        elif c in " \t\r":
            end_word()
            i += 1
        elif c == "\n":
            end_command()
            i += 1
            for delimiter, strip_tabs, bodies in heredocs:
                body, i = read_heredoc(line, i, delimiter, strip_tabs)
                bodies.append(body)
            heredocs.clear()
        elif c == "#" and not in_word and not cmd:
            end = line.find("\n", i)
            i = n if end < 0 else end
        elif powershell and c == "<" and nxt == "#" and not in_word:
            end = line.find("#>", i + 2)
            if end < 0:
                raise ShellParseError("unterminated <#")
            i = end + 2
        elif powershell and c == "@" and not in_word and nxt in ("'", '"') and line.startswith(("\n", "\r\n"), i + 2):
            body = line.index("\n", i) + 1
            end = line.find("\n" + nxt + "@", body - 1)
            if end < 0:
                raise ShellParseError("unterminated here-string")
            word.append(line[body:end].rstrip("\r"))
            in_word, i = True, end + 3
        elif powershell and c == "@" and not in_word and nxt == "(":
            # An array `@('a','b')`: its items are argument values, kept with their quotes for Start-Process.
            end = parse_commands(line, i + 2, dialect, nested=True)[1]
            word.append(line[i:end + 1])
            in_word, i = True, end + 1
        elif c == "'" and not cmd:
            end = line.find("'", i + 1)
            if end < 0:
                raise ShellParseError("unterminated '")
            word.append(line[i + 1:end])
            in_word, i = True, end + 1
        elif c == '"':
            in_word, i = True, i + 1
            while i < n and line[i] != '"':
                ch, after = line[i], line[i + 1:i + 2]
                if after and ((posix and ch == "\\" and after in '"\\$`\n') or (powershell and ch == "`")):
                    word.append("" if after == "\n" else after)
                    i += 2
                elif ch == "$" and after == "(" and not cmd:
                    end = substitution(i + 1)
                    word.append(line[i:end + 1])
                    i = end + 1
                else:
                    word.append(ch)
                    i += 1
            if i >= n:
                raise ShellParseError('unterminated "')
            i += 1
        elif c == "$" and nxt == "(" and not cmd:
            end = substitution(i + 1)
            word.append(line[i:end + 1])
            in_word, i = True, end + 1
        elif c == "$" and nxt == "{" and not cmd:
            end = line.find("}", i)
            if end < 0:
                raise ShellParseError("unterminated ${")
            word.append(line[i:end + 1])
            in_word, i = True, end + 1
        elif posix and c == "<" and nxt == "<" and line[i + 2:i + 3] != "<" and HEREDOC_RE.match(line, i):
            match = HEREDOC_RE.match(line, i)
            heredocs.append((match.group(3), bool(match.group(1)), stdin))
            end_word()
            i = match.end()
        elif c == ")" and nested and not depth:
            end_command()
            return commands, i
        elif posix and c == "(" and nxt == "(" and not in_word and not words:
            end_command()       # `(( x = 1 << 2 ))`: an arithmetic command, whose `<<` is a shift
            i = arithmetic_end(line, i) + 1
        elif c in "()":
            depth += 1 if c == "(" else -1
            end_command()
            i += 1
        elif c in "{}" and (powershell or (posix and not in_word and standalone(i))):
            # PowerShell script blocks; a POSIX `{ ...; }` group, not brace expansion inside a word (`{a,b}`).
            end_command()
            i += 1
        elif c in ";|&":
            end_command()
            i += 1
        else:
            word.append(c)
            in_word, i = True, i + 1
    if nested:
        raise ShellParseError("unterminated $(")
    end_command()
    return commands, n


def cmd_command_line(args: list[str]) -> str:
    """The line `cmd /c` runs: its arguments as Windows quotes them, then cmd's outer-quote rule (`cmd /?`).

    The quotes stay only around a quoted executable name with whitespace (`"C:\\Program Files\\x\\paseo.cmd" run`);
    otherwise the first and last quote go (`"cd x & paseo run"` runs `cd x & paseo run`).
    """
    line = " ".join(f'"{arg}"' if not arg or re.search(r"\s", arg) else arg for arg in args)
    if not line.startswith('"'):
        return line
    quoted = line[1:].partition('"')[0]
    if (line.count('"') == 2 and not CMD_SPECIAL & set(quoted) and re.search(r"\s", quoted)
            and program_name(quoted).endswith(CMD_EXECUTABLE_SUFFIXES)):
        return line
    last = line.rfind('"')
    return line[1:last] + line[last + 1:] if last > 0 else line[1:]


def posix_shell_script(args: list) -> bool:
    """Whether a POSIX shell's arguments name a script file: a non-option word, unless `-s` reads stdin."""
    i = 0
    while i < len(args) and isinstance(args[i], str):
        word = args[i]
        if word in ("-", "--"):     # end of options: the next word, if any, is the script
            return i + 1 < len(args)
        if word in POSIX_SHELL_VALUE_OPTIONS:
            i += 2
        elif word.startswith(("-", "+")):
            if word.startswith("-") and not word.startswith("--") and "s" in word[1:]:
                return False
            i += 1
        else:
            return True
    return False


def command_words(words: list) -> list:
    """A simple command from its program on: leading assignments, shell keywords and wrappers removed."""
    i = 0
    while i < len(words) and isinstance(words[i], str):
        word = words[i]
        stem = program_stem(word)
        if ENV_ASSIGNMENT_RE.fullmatch(word) or word.lower() in COMMAND_PREFIX_WORDS:
            i += 1
        elif word.startswith("$") and i + 1 < len(words) and words[i + 1] == "=":   # PowerShell `$out = <command>`
            i += 2
        elif stem in PASS_THROUGH_WRAPPERS:
            subcommands, value_options, positionals = PASS_THROUGH_WRAPPERS[stem]
            subcommand = next((s for s in subcommands if tuple(words[i + 1:i + 1 + len(s)]) == s), None)
            if subcommands and subcommand is None:
                break   # another subcommand of the wrapper (`uv pip install`): the wrapper is the program
            i += 1 + len(subcommand or ())
            while i < len(words) and isinstance(words[i], str) and words[i].startswith("-") and words[i] != "-":
                option, sep, value = words[i].partition("=")
                if stem == "env" and option in ENV_SPLIT_OPTIONS:
                    # `env -S 'prog args'` splits its value into the command, before the words that follow.
                    value = value if sep else words[i + 1] if i + 1 < len(words) else None
                    try:
                        split = shlex.split(value) if isinstance(value, str) else []
                    except ValueError:
                        split = []
                    return command_words([*split, *words[i + (1 if sep else 2):]]) if split else []
                i += 2 if words[i] in value_options else 1
                if words[i - 1] == "--":
                    break
            i += positionals
        elif word.lower() == "start":
            # cmd `start ["title"] [/b ...] <program>`; in PowerShell `start` is Start-Process.
            i += 1
            while i < len(words) and isinstance(words[i], str) and (not words[i] or words[i].startswith("/")):
                i += 1
            return ["Start-Process", *words[i:]]
        else:
            break
    return words[i:]


def paseo_command(args: list) -> tuple[tuple[str, ...], list] | None:
    """(command words, the words after them) of a `paseo` argv, skipping global options as commander does.

    None when a command word is not a literal: what it runs is unknown.
    """
    path, i = [], 0
    while i < len(args) and len(path) < 2:
        word = args[i]
        if not isinstance(word, str):
            return None
        if word.startswith("-"):
            i += 2 if word in PASEO_VALUE_OPTIONS else 1
            continue
        path.append(word)
        i += 1
        if path[0] not in PASEO_GROUP_COMMANDS:
            break
    return tuple(path), args[i:]


def cli_flag_options(words: list, mapping: dict[str, str]) -> dict[str, str]:
    """Extract launch flags (`--opt value` or `--opt=value`) mapped to normalize_launch keys; non-literals become UNKNOWN_CLI_VALUE."""
    options = {}
    for i, word in enumerate(words):
        if isinstance(word, str):
            flag, sep, value = word.partition("=")
            if flag in mapping:
                raw = value if sep else (words[i + 1] if i + 1 < len(words) else None)
                options[mapping[flag]] = raw if isinstance(raw, str) and raw else UNKNOWN_CLI_VALUE
    return options


def orca_send_dispatch(words: list) -> str | None:
    """The dispatch an `orchestration send` addresses: its id for `--to dispatch:<id>`, UNKNOWN_CLI_VALUE when the
    target is not a literal (a shell variable), None when the send addresses something else (a Run, a bot, a group,
    a handle) or names no target."""
    target = cli_flag_options(words, {"--to": "to"}).get("to")
    if target is None:
        return None
    if target == UNKNOWN_CLI_VALUE or "$" in target or "`" in target:    # a quoted expansion reaches here as written
        return UNKNOWN_CLI_VALUE
    if not target.startswith(ORCA_DISPATCH_PREFIX):
        return None
    dispatch = target[len(ORCA_DISPATCH_PREFIX):]
    return dispatch if re.fullmatch(r"[\w-]+", dispatch) else UNKNOWN_CLI_VALUE


def paseo_schedule_args(tool: str, words: list) -> dict[str, str]:
    """A `paseo schedule create|update` command as the arguments of the MCP tool it is: its launch options, and its one
    argument when that is a literal."""
    args = cli_flag_options(words, PASEO_SCHEDULE_OPTIONS)
    argument, skip = None, False
    for word in words:
        if skip:
            skip = False
        elif isinstance(word, str) and word.startswith("-"):
            skip = word in PASEO_SCHEDULE_VALUE_OPTIONS
        elif argument is None:
            argument = word
    if isinstance(argument, str) and argument:
        args.setdefault(PASEO_SCHEDULE_ARGUMENT[tool], argument)
    return args


def cli_turn_calls(tool_name: str, tool_input: dict) -> list[tuple[str, dict]]:
    """Normalize the static Paseo CLI sends, schedule launches and worker launchers a call runs; never execute it.

    A shell line is parsed, in the dialect of the call (shell_dialect), into simple commands, and each is judged by the
    program it runs, seen through interpreters, shells and wrappers (`python <script>`, `bash -c`, `bash <<EOF`,
    `cmd /c`, `eval`, `iex`, `Start-Process`, `npx`, PASS_THROUGH_WRAPPERS). A launcher name that
    is an argument, a path, a search pattern or quoted text given to another program is not a launch. A model CLI
    asked for one answer (`claude -p`, `codex exec`) is a quick call that starts no worker and is not read. A line that
    does not parse, and a program or argument that is not a literal, is undecidable and is not a launch: the gate's
    fail-open degrade, since it guards against accidental launches and is not a security boundary.
    """
    if tool_name not in SHELL_TOOLS | CODEMODE_TOOLS:
        return []
    targets = []

    def launch(label: str, extra: dict | None = None):
        targets.append((SHELL_LAUNCH, {"trigger": f"shell:{label}", **(extra or {})}))

    def argv(words: list, depth: int, stdin: list = ()):
        words = command_words(words)
        if not words or not isinstance(words[0], str) or depth > 4:
            return
        exe = program_name(words[0])
        stem = program_stem(words[0])
        args = words[1:]
        literal_args = [w for w in args if isinstance(w, str)]
        if stem == "paseo":
            paseo(args)
        elif exe == "run_dot_task.py" or stem == "dot-subagent":
            if not any(isinstance(w, str) and (w in DOT_INSPECT_WORDS or w.startswith("--task-id=")) for w in args):
                launch("run_dot_task.py")
        elif stem in ORCA_PROGRAMS:
            if HELP_FLAGS.intersection(literal_args):
                pass
            elif tuple(args[:2]) in ORCA_LAUNCH_COMMANDS:
                launch("orca worker launch", {**cli_flag_options(args[2:], ORCA_LAUNCH_OPTIONS),
                                              "orca_flags": cli_flag_options(args[2:], ORCA_RAW_FLAGS)})
            elif tuple(args[:2]) == ORCA_SEND_COMMAND and (dispatch := orca_send_dispatch(args[2:])):
                targets.append((ORCA_TURN, {"dispatch": dispatch, "program": words[0]}))
        elif stem in SHELL_PROGRAMS:
            dialect = CMD if stem == "cmd" else POWERSHELL if stem in ("pwsh", "powershell") else POSIX
            flags = [i for i, w in enumerate(words) if isinstance(w, str) and (
                POSIX_SHELL_COMMAND_FLAG_RE.fullmatch(w) if dialect == POSIX
                else w.lower() in WINDOWS_SHELL_COMMAND_FLAGS)]
            rest = [w for w in words[flags[0] + 1:] if isinstance(w, str)] if flags else []
            if rest:
                # A POSIX shell runs the one string after -c; PowerShell joins what follows; cmd as cmd_command_line.
                shell(rest[0] if dialect == POSIX else " ".join(rest) if dialect == POWERSHELL
                      else cmd_command_line(rest), depth + 1, dialect)
            elif not flags and dialect == POSIX and not posix_shell_script(args):
                for body in stdin:      # `bash <<'EOF'`: the here-document is the script, unless a script file is
                    shell(body, depth + 1, POSIX)   # given (`bash run.sh <<EOF`: it is that script's stdin)
        elif stem == "eval":
            shell(" ".join(literal_args), depth + 1, POSIX)
        elif stem in ("invoke-expression", "iex"):
            shell(" ".join(w for w in literal_args if w.lower() != "-command"), depth + 1, POWERSHELL)
        elif stem in PACKAGE_RUNNERS:
            rest = words[1:]
            if PACKAGE_RUNNERS[stem]:
                if not rest or rest[0] not in PACKAGE_RUNNERS[stem]:
                    return
                rest = rest[1:]
            while rest and isinstance(rest[0], str) and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in ("-p", "--package") else rest[1:]
            argv(rest, depth + 1)
        elif exe in START_PROCESS:
            start_process(args, depth)
        elif PYTHON_STEM_RE.fullmatch(stem):
            python_interpreter(args, depth)
        elif stem == "node":
            node_interpreter(args, depth)

    def python_interpreter(args: list, depth: int):
        """`python [options] <script> ...` runs the script; `-c` runs code; `-m` and stdin run no script by path."""
        i = 0
        while i < len(args) and isinstance(args[i], str):
            word = args[i]
            if word == "-c":
                if i + 1 < len(args) and isinstance(args[i + 1], str):
                    python(args[i + 1], depth + 1)
                return
            if word in ("-m", "-"):
                return
            if word.startswith("-"):
                i += 2 if word in PYTHON_VALUE_FLAGS else 1
                continue
            argv(args[i:], depth + 1)
            return

    def node_interpreter(args: list, depth: int):
        """`node [options] <script> ...` runs the script; inline `-e` code is not read."""
        i = 0
        while i < len(args) and isinstance(args[i], str):
            word = args[i]
            if word in NODE_CODE_FLAGS:
                return
            if word.startswith("-"):
                i += 2 if word in NODE_VALUE_FLAGS else 1
                continue
            argv(args[i:], depth + 1)
            return

    def paseo(args: list):
        if HELP_FLAGS.intersection(w for w in args if isinstance(w, str)):
            return
        parsed = paseo_command(args)
        if parsed is None:
            return
        path, rest = parsed
        if path in PASEO_SCHEDULE_COMMANDS:
            # Same launch as MCP create_schedule / update_schedule: the provider settings become its arguments.
            targets.append((PASEO_SCHEDULE_COMMANDS[path], paseo_schedule_args(PASEO_SCHEDULE_COMMANDS[path], rest)))
        elif path in PASEO_LAUNCH_COMMANDS:
            launch("paseo agent create")
        elif path in (('send',), ('agent', 'send')):
            ids = [w for w in rest if not (isinstance(w, str) and w.startswith('-'))]
            if ids and isinstance(ids[0], str) and UUID_RE.fullmatch(ids[0]):
                targets.append(('run_turn', {'agentId': ids[0]}))

    def start_process(args: list, depth: int):
        """PowerShell `Start-Process <file> [-ArgumentList] a,b,...`: the program and its literal arguments."""
        program, listed, i = None, [], 0
        while i < len(args):
            word = args[i] if isinstance(args[i], str) else ''
            lower = word.lower()
            if lower == '-filepath' and i + 1 < len(args):
                program, i = args[i + 1], i + 2
            elif lower in ('-argumentlist', '-args'):
                i += 1
                while i < len(args) and not (isinstance(args[i], str) and re.fullmatch(r'-[A-Za-z]+', args[i])
                                              and args[i].lower() not in ('-c', '-q', '-o', '-h', '-y', '-p')):
                    listed.append(args[i] if isinstance(args[i], str) else '')
                    i += 1
            elif re.fullmatch(r'-[A-Za-z]+', word):
                i += 2 if lower in ('-workingdirectory', '-verb', '-windowstyle', '-redirectstandardoutput',
                                    '-redirectstandarderror', '-redirectstandardinput', '-credential') else 1
            else:
                if program is None:
                    program = word
                else:
                    listed.append(word)
                i += 1
        if not isinstance(program, str) or not program:
            return
        elements = []
        for word in listed:
            if word.startswith("@(") and word.endswith(")"):    # an array literal, kept raw by the tokenizer
                for match in re.finditer(r"""'((?:[^']|'')*)'|"((?:[^"`]|`.)*)"|([^\s,]+)""", word[2:-1]):
                    single, double, bare = match.groups()
                    elements.append(single.replace("''", "'") if single is not None
                                    else re.sub(r"`(.)", r"\1", double) if double is not None else bare)
            else:
                elements.extend(part for part in word.split(",") if part)
        # Start-Process joins the elements with spaces into one Windows command line and adds no quotes, so only
        # double quotes written into an element keep a spaced path together (its documented `"`"C:\x y\a.py`""`).
        items = [item.replace('"', '') for item in re.findall(r'(?:"[^"]*"|[^\s"])+', " ".join(elements))]
        argv([program, *items], depth + 1)

    def python(code: str, depth: int):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')   # shell text read as Python: its escapes are not ours to judge
                tree = ast.parse(code)
        except (SyntaxError, ValueError):
            return
        bindings = {}

        def literal(node):
            if isinstance(node, ast.Name):
                return bindings.get(node.id)
            if isinstance(node, (ast.List, ast.Tuple)):
                return [literal(item) for item in node.elts]
            return node.value if isinstance(node, ast.Constant) else None

        def in_source_order(node):
            yield node
            for child in ast.iter_child_nodes(node):
                yield from in_source_order(child)

        for node in in_source_order(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        bindings[target.id] = literal(node.value)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == 'subprocess'
                    and node.func.attr in ('run', 'Popen', 'call', 'check_call', 'check_output')):
                argument = node.args[0] if node.args else next(
                    (kw.value for kw in node.keywords if kw.arg == 'args'), None)
                value = literal(argument)
                if isinstance(value, list):
                    argv(value, depth)
                elif isinstance(value, str):
                    shell(value, depth + 1, POSIX)

    def shell(command: str, depth: int, dialect: str, program: bool = False):
        """Reads `command` for launches. `program`: it is a code-mode tool's code, not a shell command line."""
        if depth > 4:
            return
        # Also accepts a Python script supplied directly as a wrapper's code.
        python(command, depth)
        commands = None
        failure = None
        for reading in (dialect, FALLBACK_DIALECT.get(dialect)):
            try:
                commands = simple_commands(command, reading) if reading else None
            except ShellParseError as exc:
                failure = exc
                continue    # read it in the other dialect before it counts as undecidable
            break
        if commands is None:
            # Undecidable in both readings: not a launch (see the docstring). The answer says so for a shell command
            # line; a program that does not parse as one never was a shell command.
            if not program:
                note_unevaluated("reading a shell command for launches", failure)
            return
        if not commands:
            return
        for words, stdin in commands:
            argv(words, depth, stdin)

    for command, line in extract_shell_commands(tool_input):
        shell(command, 0, shell_dialect(tool_name, tool_input), program=not line)
    return targets


def _agent_frontmatter(file: Path) -> dict[str, str]:
    try:
        lines = file.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return {}
    meta: dict[str, str] = {}
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            key, sep, value = line.partition(":")
            if sep and key.strip() and value.strip():
                meta.setdefault(key.strip(), value.strip().strip("'\""))
    return meta


def _claude_agent_directories(cwd: object) -> list[Path]:
    start = Path(str(cwd)) if cwd else Path.cwd()
    directories = [folder / ".claude" / "agents" for folder in (start, *start.parents)]
    directories.append(Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude") / "agents")
    return directories


def defined_agent_names(directory: Path) -> set[str]:
    """Names the agent files under one `agents` directory define: the frontmatter `name`, else the file's own name.
    An unreadable file or directory defines nothing here: refusing to read a page costs more than the rare miss."""
    names = set()
    try:
        files = sorted(directory.rglob("*.md"))
    except OSError:
        return names
    for file in files:
        meta = _agent_frontmatter(file)
        names.add((meta.get("name") or file.stem).casefold())
    return names


def custom_agent_names(cwd: object) -> set[str]:
    """Agent names defined where Claude Code reads project and user definitions: every `.claude/agents` from the
    working directory upwards, and the user's Claude home. Definitions passed on the command line, by managed
    settings or by a plugin are not visible to a hook."""
    return set().union(*(defined_agent_names(directory) for directory in _claude_agent_directories(cwd)))


def custom_agent_field(subagent_type: str, field: str, cwd: object) -> str | None:
    """Explicit non-`inherit` `field` (`model` or `effort`) declared by the first matching `.claude/agents/*.md`, else None."""
    folded = subagent_type.strip().casefold()
    if not folded:
        return None
    for directory in _claude_agent_directories(cwd):
        try:
            files = sorted(directory.rglob("*.md"))
        except OSError:
            continue
        for file in files:
            meta = _agent_frontmatter(file)
            if (meta.get("name") or file.stem).casefold() == folded:
                declared = str(meta.get(field) or "").strip()
                return declared if declared and declared.lower() != "inherit" else None
    return None


def host_tool_agent(tool_name: str, tool_input: dict, cwd: object = None) -> bool:
    """Whether this Agent call runs a built-in agent that only stands in for a host tool (see HOST_TOOL_AGENTS)."""
    agent = str(tool_input.get("subagent_type") or "")
    return (tool_name in CLAUDE_AGENT_TOOLS and agent in HOST_TOOL_AGENTS
            and agent.casefold() not in custom_agent_names(cwd))


def detect_subagent_launch(tool_name: str, tool_input: dict, cwd: object = None) -> str | None:
    """Return a short description of the subagent launch if this tool call spawns one, else None."""
    tool_name = base_tool_name(tool_name)
    if not tool_name:
        return None
    if tool_name == SHELL_LAUNCH:
        return str(tool_input.get("trigger") or "") or None
    if tool_name in DIRECT_SUBAGENT_TOOLS:
        return None if host_tool_agent(tool_name, tool_input, cwd) else f"tool:{tool_name}"
    if tool_name in SCHEDULE_RETARGET_TOOLS:
        # A model set to null clears the stored one (Paseo then starts the provider's default): a new target too.
        retargets = any(tool_input.get(k) for k in SCHEDULE_TARGET_FIELDS) or tool_input.get("model", "") is None
        return f"tool:{tool_name}" if retargets else None
    if tool_name in CODEMODE_TOOLS:
        if any(name in DIRECT_SUBAGENT_TOOLS for name, _ in wrapped_agent_calls(tool_name, tool_input)):
            return f"{tool_name}:create_agent"
        return None
    if tool_name in SHELL_TOOLS:
        if any(name in DIRECT_SUBAGENT_TOOLS for name, _ in wrapped_agent_calls(tool_name, tool_input)):
            return f"{tool_name}:create_agent"
        return next((args["trigger"] for name, args in cli_turn_calls(tool_name, tool_input)
                     if name == SHELL_LAUNCH), None)
    return None


def load_paseo_agent(agent_id: str, paseo_agents_dir: Path | None = None) -> dict | None:
    base = paseo_agents_dir or Path(os.environ.get("ROUTER_PASEO_AGENTS_DIR", DEFAULT_PASEO_AGENTS))
    if not agent_id or not re.fullmatch(r"[\w-]+", agent_id) or not base.is_dir():
        return None
    try:
        for candidate in base.glob(f"*/{agent_id}.json"):
            doc = json.loads(candidate.read_text(encoding="utf-8", errors="replace"))
            if isinstance(doc, dict):
                return doc
    except (OSError, ValueError):
        return None
    return None


def agent_labels(doc: object) -> dict:
    return doc["labels"] if isinstance(doc, dict) and isinstance(doc.get("labels"), dict) else {}


def recorded_sessions(doc: object) -> set[str]:
    """The provider session a Paseo agent record says the agent runs (`persistence.sessionId`, `runtimeInfo.sessionId`):
    the ID that agent's harness reports to its hooks as `session_id`."""
    if not isinstance(doc, dict):
        return set()
    return {str(part.get("sessionId")) for part in (doc.get("persistence"), doc.get("runtimeInfo"))
            if isinstance(part, dict) and part.get("sessionId")}


def is_caller(agent_id: str, identities: set[str], paseo_agents_dir: Path | None = None) -> bool:
    """The Paseo agent `agent_id` is the calling session: its ID is one of the caller's identities, or its record's
    provider session is (a Paseo-hosted caller whose hook carries only its host session ID)."""
    return agent_id in identities or bool(recorded_sessions(load_paseo_agent(agent_id, paseo_agents_dir)) & identities)


def owns_worker(doc: object, agent_id: str, identities: set[str], paseo_agents_dir: Path | None = None) -> bool:
    """Only unambiguous persisted parent labels prove ownership: every parent label names the caller (`is_caller`), and
    the target is not the caller itself. `identities` are the caller's IDs (`caller_identities`)."""
    labels = agent_labels(doc)
    parents = [labels.get(key) for key in ("router.parent_id", "paseo.parent-agent-id") if labels.get(key)]
    return bool(identities and parents and agent_id not in identities and not (recorded_sessions(doc) & identities)
                and all(is_caller(parent, identities, paseo_agents_dir) for parent in parents))


def owns_running_worker(doc: object, agent_id: str, identities: set[str], paseo_agents_dir: Path | None = None) -> bool:
    """A parent can control an existing turn; unknown state cannot authorize one."""
    return (owns_worker(doc, agent_id, identities, paseo_agents_dir)
            and doc.get("status", doc.get("lastStatus")) == "running")


def caller_parent_ids(caller_id: str | None, paseo_agents_dir: Path | None = None) -> set[str]:
    """IDs a worker reports up to; a turn sent to one of them is never a dispatch."""
    labels = agent_labels(load_paseo_agent(caller_id, paseo_agents_dir)) if caller_id else {}
    return {v for v in (labels.get("router.parent_id"), labels.get("paseo.parent-agent-id")) if v and v != caller_id}


def is_delegated_worker(agent_id: str, paseo_agents_dir: Path | None = None) -> bool:
    """The agent was started by a parent: router labels or a persisted parent label."""
    labels = agent_labels(load_paseo_agent(agent_id, paseo_agents_dir))
    return bool(any(k.startswith("router.") for k in labels)
                or labels.get("router.parent_id") or labels.get("paseo.parent-agent-id"))


def detect_target_agent_ids(tool_name: str, tool_input: dict) -> list[str]:
    """Extract target Paseo agent ID(s) from a turn tool or codemode/shell wrapper."""
    tool_name = base_tool_name(tool_name)
    if tool_name in PASEO_TURN_TOOLS:
        direct = str(tool_input.get("agentId") or tool_input.get("agent_id") or tool_input.get("id") or tool_input.get("target") or "").strip()
        return [direct] if direct and re.fullmatch(r"[\w-]+", direct) else []
    if tool_name in CODEMODE_TOOLS | SHELL_TOOLS:
        code = str(tool_input.get("code") or tool_input.get("script") or tool_input.get("_raw") or "")
        if not CODEMODE_TURN_AGENT_RE.search(code):
            return []
        ids = []
        for match in TURN_TARGET_ARG_RE.finditer(code):
            uid, var = match.group(1), match.group(2)
            if uid:
                ids.append(uid)
            elif var:
                bound = re.search(rf"\b{re.escape(var)}\s*=\s*\\?[\"']({UUID_RE.pattern})\\?[\"']", code, re.I)
                if bound:
                    ids.append(bound.group(1))
        return list(dict.fromkeys(ids))
    return []


class RouterTreeMismatch(Exception):
    """The skill tree the hook loads lacks a module or function this hook version calls (hook and skill from different installs)."""


def router_owner(module: str, *names: str):
    """The named functions of a router module (one function: itself). A missing module or function is one explicit
    outcome, RouterTreeMismatch, which evaluate_payload turns into a denial that names the action."""
    try:
        loaded = router_module(module)
        found = tuple(getattr(loaded, name) for name in names)
    except (ImportError, AttributeError) as exc:
        raise RouterTreeMismatch(f"{module}.{'/'.join(names)}: {exc}") from exc
    return found[0] if len(found) == 1 else found


def router_module(name: str):
    checkout = Path(__file__).resolve().parents[1] / "skills/agent-compass"
    skill = Path(os.environ.get("ROUTER_SKILL_ROOT") or (
        checkout if (checkout / "scripts").is_dir() else HOME / ".codex/skills/agent-compass"))
    if str(skill / "scripts") not in sys.path:
        sys.path.insert(0, str(skill / "scripts"))
    return importlib.import_module(name)


def check_worker_compaction_limit(
    agent_id: str | None,
    paseo_agents_dir: Path | None = None,
    home: Path | None = None,
    identities: set[str] | None = None,
) -> str | None:
    """Block a parent's new turn to its own idle worker at the configured historical-token rotation threshold. A message
    to an agent the caller does not own is communication, and control of the caller's own running turn passes.
    `identities` are the caller's IDs (`caller_identities`)."""
    ids = identities or set()
    doc = load_paseo_agent(agent_id, paseo_agents_dir) if agent_id else None
    if not owns_worker(doc, agent_id, ids, paseo_agents_dir) or owns_running_worker(doc, agent_id, ids, paseo_agents_dir):
        return None
    base = paseo_agents_dir or Path(os.environ.get("ROUTER_PASEO_AGENTS_DIR", DEFAULT_PASEO_AGENTS))
    home_dir = home or (base.parents[1] if base.name == "agents" and base.parent.name == ".paseo" else base.parent)
    try:
        account_fleet = router_module("account_fleet")
        worker_sessions = router_module("worker_sessions")
    except ImportError:
        return None
    max_tokens = read_reference(lambda: worker_sessions.rotation_threshold(account_fleet.load_accounts()))
    state = worker_sessions.session_state(agent_id, home=home_dir)
    compactions = state.get("compactions") or 0
    compacted_tok = state.get("compacted_tokens") or 0
    current_tok = state.get("context_tokens") or 0
    carried = worker_sessions.worker_historical_tokens(state)
    if not (isinstance(carried, (int, float)) and carried >= max_tokens):
        return None
    return (
        f"[Router Gate] 拦截向已达历史累计上下文上限的旧 worker 续派任务 (agent_id={agent_id}, "
        f"historical_context_tokens={carried:,}/{max_tokens:,}, compactions={compactions})："
        f"该 worker 历史累计未压缩上下文达 {carried:,} tokens"
        f"（已达配置的上下文轮换阈值 rotate_after_carried_tokens={max_tokens:,}；"
        f"历次压缩前累计 {compacted_tok:,} + 当前窗口 {current_tok:,}，非压缩后当前窗口），继续追加 prompt 会导致上下文漂移与质量退化。"
        "禁止向该旧 worker 开启新 turn；父会话仍可向自己明确运行中的 worker 发控制消息以收尾交接。"
        "若已 idle 或状态未知，请收取已有输出，必要时调用 cancel_agent，再把当前进展与剩余工作写成交接任务书 <handoff.md>，"
        f"运行 {ROUTER_CMD} roll --brief <handoff.md> 由新 worker 接手。"
    )


def target_spec(spec: dict, labels: dict) -> dict[str, str]:
    """Launch spec of a new or existing worker; router labels name its account and bundle exactly."""
    target = normalize_launch(spec)
    for key, label in (("account", "router.account"), ("bundle_id", "router.bundle_id")):
        if isinstance(labels.get(label), str) and labels[label]:
            target[key] = labels[label]
    return target


CLAUDE_NATIVE_TOOLS = CLAUDE_AGENT_TOOLS | {"dispatch_agent"}


def launch_target(name: str, args: dict, trigger: str, raw_input: dict | None = None) -> dict[str, str]:
    target = target_spec(args, args.get("labels") if isinstance(args.get("labels"), dict) else {})
    if name in CLAUDE_NATIVE_TOOLS:
        target["harness"] = "claude"
    if (name in CODEMODE_TOOLS | SHELL_TOOLS or name == SHELL_LAUNCH) and not target.get("provider"):
        for source in (args, raw_input):
            if not source:
                continue
            match = LAUNCH_PROVIDER_RE.search(json.dumps(source, ensure_ascii=False))
            if match:
                target["provider"] = next(group for group in match.groups() if group)
                break
    if trigger == "shell:run_dot_task.py":
        target["provider"] = "dot"
    return target


def bundle_launch_model(bundle: dict, fallback_provider: str | None = None) -> str | None:
    """Normalized wire model spelling a catalog bundle launches as (`launch_model`, else `model`)."""
    raw = bundle.get("launch_model") or bundle.get("model")
    if not isinstance(raw, str) or not raw.strip():
        return None
    prov = str(bundle.get("provider") or fallback_provider or "").strip()
    return normalize_launch({"provider": prov, "model": raw}).get("model")


def launch_model_problem(spec: dict) -> str | None:
    """Why a launch call's provider/model carries a malformed `/` pin (empty prefix or model segment), else None."""
    settings = next((v for v in (spec.get("settings"), spec.get("config")) if isinstance(v, dict)), {})
    target = spec.get("target") if isinstance(spec.get("target"), dict) else {}
    model_pin_problem = router_owner("model_resolution", "model_pin_problem")
    for p_field, raw_prov_val in (("provider", spec.get("provider")), ("target.provider", target.get("provider")),
                                  ("target.driverKind", target.get("driverKind"))):
        raw_provider = str(raw_prov_val or "").strip()
        if raw_provider and raw_provider not in (UNKNOWN_CLI_VALUE, UNSPECIFIED_LAUNCH_VALUE) and "/" in raw_provider:
            head, _, tail = raw_provider.partition("/")
            if not head.strip() or not tail.strip():
                return (f"invalid_model_pin: {p_field} {raw_provider!r} is malformed "
                        "(empty provider or model segment around '/'); write <provider> or <provider>/<model>.")
            if problem := model_pin_problem(tail, p_field):
                return problem
    for field, raw_model in (("model", spec.get("model")), ("Model", spec.get("Model")),
                             ("target.model", target.get("model")), ("settings.model", settings.get("model"))):
        if raw_model not in (None, "", UNKNOWN_CLI_VALUE, UNSPECIFIED_LAUNCH_VALUE):
            if problem := model_pin_problem(raw_model, field):
                return problem
    return None


def model_line_matches(requested: str, routed: str | None, accounts: dict | None) -> bool:
    """Whether `requested` is a declared `line` in `accounts.json` `families` matching `routed` (`model_resolution`)."""
    if not routed or not isinstance(accounts, dict):
        return False
    family_patterns, family_row = router_owner("model_resolution", "family_patterns", "family_row")
    try:
        families = family_patterns(accounts)
    except router_owner("public_data", "ReferenceDataError"):
        return False
    return any(r.get("line") == requested for r in families) and bool((hit := family_row(routed, families)) and hit.get("line") == requested)


def resolve_target(target: dict, accounts: dict | None) -> tuple[str | None, list[dict]]:
    """Owning account and the bundles the target can be, by bundle_id or by model/effort/Pi harness."""
    table = (accounts or {}).get("accounts") or {}
    provider = target.get("provider")
    account = target.get("account") or (provider if provider in table else None)
    candidates = []
    if target.get("bundle_id") and table:
        candidates = router_owner("account_fleet", "bundle_rows")(accounts, target["bundle_id"])
    elif not target.get("bundle_id") and bool(target.get("model")):
        if target["model"] != UNKNOWN_CLI_VALUE:
            router_owner("model_resolution", "check_model_pin")(target["model"], "model")
        pin_pool, pin_matching_bundles, bundle_harness = router_owner("account_fleet", "pin_pool", "pin_matching_bundles", "bundle_harness")
        pool = [dict(b, bundle_id=b["id"], launch_model=bundle_launch_model(b, b["account"]) or "")
                for b in pin_pool(accounts, account=account, provider=provider)]
        by_line = ([c for c in pool if bundle_harness(c, c["account"], c["bundle_id"]) == "claude"
                    and model_line_matches(target["model"], c.get("launch_model"), accounts)]
                   if target.get("harness") == "claude" else [])
        matched = by_line or pin_matching_bundles(target["model"], pool, accounts)
        candidates = [c for c in matched if target.get("effort") in (None, c.get("effort"))]
    if not account and len({c["account"] for c in candidates}) == 1:
        account = candidates[0]["account"]
    elif not account and provider and table:
        owners = {b["account"] for b in router_owner("account_fleet", "pin_pool")(accounts, provider=provider)}
        account = next(iter(owners)) if len(owners) == 1 else None
    return account, [c for c in candidates if c["account"] == account]


def native_own_account(name: str, target: dict, accounts: dict | None) -> str | None:
    """The calling session's own account for a native sub-agent launch (Claude Code `Agent`/`Task`, Codex
    `spawn_agent`) that names no provider or account, when discovery records it (provider_inventory.session_account);
    None otherwise (parent-address-gate.md states that limit). Only the unchecked-model rule reads it, and only for a
    launch that names a model (resolve_target matches bundles by model): every quota, window, floor and cooldown check
    on a native launch resolves the launch as it is written."""
    family = "claude" if name in CLAUDE_AGENT_TOOLS else "codex" if name == "spawn_agent" else None
    if not family or any(target.get(k) for k in ("provider", "account", "bundle_id")):
        return None
    return router_owner("provider_inventory", "session_account")(family, (accounts or {}).get("_discovery") or {})


def native_unchecked_text(account: str, model: str, row: dict) -> str:
    """The unchecked-model refusal of a native launch: the model the launch asked for, the account it runs on, and the
    route record or native hand-over it was matched against."""
    bundle = row.get("bundle") if isinstance(row.get("bundle"), dict) else {}
    # The shape decision_ledger and dispatch_registry write: `bundle_id` when catalogued, else `model`.
    matched = bundle.get("bundle_id") or bundle.get("model")
    kind = row.get("constraint") or row.get("dispatch_mode") or row.get("stage")
    return (f"[Router Gate] 拦截：原生子 agent 请求的模型 {model} 在本会话账号 {account} 上的档位都在模型管理中未勾选"
            f"（不参与自动派发）；匹配到的路由记录是 {matched}（{kind}），不是用户点名的路由。"
            "只有用户在本次请求中点名的路由（user_override 记录）可以启动它。" + DISABLED_RECOVERY)


DISABLED_RECOVERY = (
    f"请把任务写进 <task.md>，运行 {ROUTER_CMD} roll --brief <task.md> 由路由在参与自动派发的模型中选择；"
    "用户在本次请求中点名了该模型时，用 --provider/--account/--model --basis \"<用户原话>\" 记录后启动。"
)


def check_target_disabled(account: str | None, candidates: list[dict]) -> str | None:
    """Refusal of a launch when every matching bundle on `account` is unchecked in model management (out of automatic
    routing, so the launch passes only on a route the user named, which the caller decides from the launch's authority),
    else None. Host policy is not read here: a launch carries the authority of the route it matches. A new turn to an
    existing worker has no such route and is read by turn_out_of_routing."""
    if not account:
        return None
    unchecked_bundles, unchecked_bundles_text = router_owner("host_policy", "unchecked_bundles", "unchecked_bundles_text")
    found = unchecked_bundles(candidates)
    if not found:
        return None
    return (f"[Router Gate] 拦截：{unchecked_bundles_text(found)}，只有用户在本次请求中点名的路由"
            "（user_override 记录）可以启动它。" + DISABLED_RECOVERY)


def named_turn(rows: list[dict], bundle: dict, accounts: dict) -> bool:
    """A recent `record --constraint user_override` names the route of `bundle`: the user named it in this request, so
    a turn on it reaches past the automatic-routing switches. The same account, and the same row or the same model (a
    target that names no model is named by any record on its account)."""
    row_key = router_owner("account_fleet", "row_key")

    def same(recorded: dict) -> bool:
        if recorded.get("account") != bundle.get("account"):
            return False
        if bundle.get("bundle_id") and recorded.get("bundle_id") == bundle["bundle_id"]:
            return True
        if not bundle.get("model"):
            return not bundle.get("bundle_id")
        return bool(recorded.get("model")) and row_key(recorded["model"], accounts) == row_key(bundle["model"], accounts)

    return any(row.get("stage") == "record" and row.get("constraint") == "user_override"
               and isinstance(row.get("bundle"), dict) and same(row["bundle"]) for row in rows)


def turn_out_of_routing(bundle: dict, accounts: dict | None, route_rows) -> str | None:
    """Which automatic-routing switches a new turn on `bundle` would reach past (turn_refusal.out_of_routing: the
    account outside `allowed_accounts`, the model unchecked), unless a recent record is the user's naming of that route
    (named_turn). None when the turn may go, and when the fleet or the policy cannot be read (fail-open)."""
    if not accounts or not bundle.get("account"):
        return None
    out_of_routing = router_owner("turn_refusal", "out_of_routing")
    switched = attempt("the automatic-routing switches of the target", lambda: out_of_routing(bundle, accounts), None)
    if not switched or attempt("the user's naming of the target route", lambda: named_turn(route_rows(), bundle, accounts), False):
        return None
    return switched


def out_of_routing_text(who: str, switched: str, named: str, stop: str) -> str:
    return (f"[Router Gate] 拦截：{who} 所在的路由不参与自动派发（{switched}；这是用户在本机的设置），不再向它派发新一轮。"
            f"用户在本次请求中点名了该路由时，{named}"
            f"否则把后续任务写进 <task.md>，运行 {ROUTER_CMD} roll --brief <task.md>，由路由在参与自动派发的模型中选择；"
            f"需要让它停下时用 {stop}。")


def orca_executable(program: object) -> str | None:
    """The LiWork (Orca) CLI the command itself runs, as a file this hook can start without a shell: the word as written
    when it is a file, else as PATH finds it; a batch launcher stands for the executable beside it."""
    word = program if isinstance(program, str) else ""
    found = word if word and Path(word).is_file() else shutil.which(word) if word else None
    if not found:
        return None
    path = Path(found)
    if path.suffix.lower() in (".cmd", ".bat"):
        path = path.with_suffix(".exe")
    return str(path) if path.is_file() else None


def orca_worker(program: object, dispatch: str) -> dict | None:
    """What the worker of a LiWork (Orca) dispatch runs, `{"agent", "model", "effort"}` as LiWork started it
    (`orchestration worker-show --dispatch <id> --json --full`: `result.worker.startOptions.launch.effective`); None
    when the CLI is not found, does not answer in ORCA_PROBE_SECONDS (it is stopped with what it started; a stop that
    itself fails raises, and the caller's `attempt` reads that as no answer) or names no agent."""
    exe = orca_executable(program)
    if not exe:
        return None
    # The answer goes to a file, never a pipe: the CLI starts a process of its own, and a pipe that process still holds
    # would keep this hook waiting past the time limit.
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
               else {"start_new_session": True})
    with tempfile.TemporaryFile() as answer:
        try:
            process = subprocess.Popen([exe, "orchestration", "worker-show", "--dispatch", dispatch, "--json", "--full"],
                                       stdin=subprocess.DEVNULL, stdout=answer, stderr=subprocess.DEVNULL, **options)
        except OSError:
            return None
        try:
            process.wait(ORCA_PROBE_SECONDS)
        except subprocess.TimeoutExpired:
            router_owner("subscription_cli", "stop_process")(process)
            return None
        answer.seek(0)
        try:
            doc = json.loads(answer.read().decode("utf-8", errors="replace"))
        except ValueError:
            return None
    try:
        launch = doc["result"]["worker"]["startOptions"]["launch"]["effective"]
    except (KeyError, TypeError):
        return None
    if not isinstance(launch, dict) or not isinstance(launch.get("agent"), str) or not launch["agent"]:
        return None
    return {key: launch[key] for key in ("agent", "model", "effort") if isinstance(launch.get(key), str) and launch[key]}


def orca_accounts_out(accounts: dict) -> list[str]:
    """The accounts LiWork (Orca) can start a worker on (the `orca` row of account_fleet.NATIVE_HOST_TOOLS) that are out
    of automatic routing as a whole: outside `allowed_accounts`, or every model unchecked."""
    bundles, bundle_harness, hosts = router_owner("account_fleet", "bundles", "bundle_harness", "NATIVE_HOST_TOOLS")
    out_of_routing = router_owner("turn_refusal", "out_of_routing")
    policy = router_owner("host_policy", "load_policy")()
    names = sorted({b["account"] for bundle_id, b in bundles(accounts).items()
                    if bundle_harness(b, b["account"], bundle_id) in hosts["orca"]["harnesses"]})
    return [name for name in names if out_of_routing({"account": name}, accounts, policy)]


def check_orca_turn(args: dict, accounts: dict | None, route_rows) -> str | None:
    """Refusal of a LiWork (Orca) `orchestration send --to dispatch:<id>` whose worker runs on a route out of automatic
    routing (turn_out_of_routing), else None. The worker's route is read from LiWork (orca_worker); when LiWork does not
    say, nothing is refused. A target that is not a literal cannot be read at all: it is refused only while an account
    LiWork can start is out of automatic routing as a whole, with the way out (write the id out)."""
    if not accounts:
        return None
    dispatch = args.get("dispatch")
    if dispatch == UNKNOWN_CLI_VALUE:
        out = attempt("the accounts out of automatic routing", lambda: orca_accounts_out(accounts), [])
        if not out:
            return None
        return ("[Router Gate] 拦截：这条 orchestration send 的目标（--to）不是字面量，门禁读不出它续派的是哪个 worker；"
                f"本机账号 {', '.join(out)} 不参与自动派发（用户在本机的设置），发给这些账号上 worker 的新一轮只在用户点名时放行。"
                "请把目标写成字面量 --to dispatch:<id>（一条命令一个），门禁会逐个核对后放行其余的。")
    worker = attempt("the route of the LiWork worker", lambda: orca_worker(args.get("program"), dispatch), None)
    if not worker:
        return None
    target = launch_target(SHELL_LAUNCH, {"provider": worker["agent"], **{k: worker[k] for k in ("model", "effort") if k in worker}},
                           ORCA_LAUNCH_TRIGGER)
    account = attempt("the account of the LiWork worker", lambda: resolve_target(target, accounts)[0], None)
    if not account:
        return None
    bundle = {"account": account, **({"model": target["model"]} if target.get("model") else {})}
    switched = turn_out_of_routing(bundle, accounts, route_rows)
    if not switched:
        return None
    model = target.get("model") or "<该 worker 的模型>"
    return out_of_routing_text(
        f"LiWork dispatch {dispatch} 的 worker", switched,
        f"先运行 {ROUTER_CMD} record --constraint user_override --provider {target.get('provider') or account} "
        f"--account {account} --model {model} --basis \"<用户原话>\" 记录，再重发这条消息。",
        f"orchestration worker-stop --dispatch {dispatch}")


def read_reference(read):
    """``read()``, a read of the reference set in effect with no effect of its own. When it fails on a fetched set, it
    reads again from the shipped set as a whole (public_data.with_fallback), and the fetched set is set aside; only when
    the shipped set fails too does the error reach the caller, whose degrade then applies. No network, no thread."""
    try:
        public_data = router_module("public_data")
    except ImportError:
        return read()
    return public_data.with_fallback(read)


def check_route_authority(row: dict, trigger: str) -> str | None:
    """Refuse a native launch matched to a record carrying `host_policy_violation` (written by `record` when a
    non-`user_override` constraint targets an account outside this host's automatic routing)."""
    violation = row.get("host_policy_violation")
    if not isinstance(violation, dict):
        return None
    return (f"[Router Gate] 拦截 ({trigger})：{violation.get('reason')}。"
            f"这条 {row.get('constraint')} 记录不是启动授权：项目规则不覆盖本机的自动派发开关。"
            "用户在本次请求中点名了该路由时，改用 "
            f"{ROUTER_CMD} record --constraint user_override ... --basis \"<用户原话>\" 记录后启动；"
            f"否则运行 {ROUTER_CMD} roll --brief <task.md>，由路由在参与自动派发的账号中选择。")


def load_dispatch_accounts() -> dict | None:
    """The fleet, read from the reference set in effect (read_reference); configuration unreadable also from the
    shipped set degrades to None (no account or bundle resolves, nothing is refused)."""
    return attempt("the account fleet", lambda: read_reference(router_module("account_fleet").load_accounts), None)


def target_windows(candidates: list[dict], accounts: dict | None) -> list[str] | None:
    """Quota windows the resolved target bundles draw; None when unknown."""
    if not candidates or not accounts:
        return None
    def windows() -> list[str]:
        pools = router_module("quota_pools").bundle_pools
        return sorted({wid for bundle in candidates for wid in pools(dict(bundle, id=bundle["bundle_id"]), accounts)})
    return attempt("the quota windows of the target", windows, None)


def check_account_quota_exhausted(
    account: str | None,
    usage_cache_path: Path | None = None,
    now: dt.datetime | None = None,
    accounts: dict | None = None,
    windows: list[str] | None = None,
    bundles: list[dict] | None = None,
    model: str | None = None,
    records: list[dict] | tuple[dict, ...] | None = None,
    exclude_dispatch_id: str | None = None,
    exclude_agent_id: str | None = None,
) -> str | None:
    """Block reason when a window the launch draws refuses it, decided by the router itself.

    `bundles` are the target's resolved bundles; without them the launch is probed as `model` on `account`
    (an unknown model draws every window). Which windows bind and when they refuse come from
    quota_pools.launch_blockers on usage_reading.usage_snapshot, the same rules and reading routing uses:
    the launch floor, a window used up inside its cycle, an empty short window, active in-flight
    reservations, and a scope from data only. `windows` are the quota windows the launch draws, for the
    confirmed-exhaustion latch (an account-wide latch blocks every launch). When the router modules cannot
    be loaded only that latch is checked and the gate otherwise allows: it never invents quota rules of its own.
    """
    if not account:
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    auth = attempt("inference authentication hold",
                   lambda: router_owner("provider_retry", "auth_reason")(account, now), None)
    if auth:
        return f"[Router Gate] {auth}. Roll the brief on another account."
    latched_windows, without_own, window_refusal = router_owner(
        "turn_refusal", "latched_windows", "without_own", "window_refusal")
    # Confirmed upstream exhaustion is durable even with no/stale usage cache.
    # This applies to new launches and resumed turns, never to read-only investigation.
    if accounts is None:
        accounts = load_dispatch_accounts()
    if latch := latched_windows(account, windows, usage_cache_path, HOME, accounts):
        key, held = latch
        every, end_text = router_owner("quota_exhaustion", "ALL", "end_text")
        drawn = f"every window of {account}" if every in held else f"window {', '.join(sorted(held))} of {account}"
        clear = f'{router_owner("provider_retry", "CLEAR_COMMAND")} {account}'
        return (
            f'[Router Gate] A confirmed quota failure is recorded for {drawn}, which this launch draws: '
            f'{end_text(key) or "0 left until it is re-probed"}, or until a newer successful usage reading shows the '
            f'window under 100% used. `{clear}` ends it early. While the owned worker is running, send a control message with completion '
            f'notifications enabled; otherwise collect existing output, cancel_agent if needed, and run {ROUTER_CMD} roll --brief <task.md>.'
        )
    if records is None:
        records = attempt("the in-flight quota reservations",
                          lambda: router_module("dispatch_registry").reservations(now=now, read_only=True, timeout=0.5), ())
        # A watcher that died without sending still owes the parent one end notice. A failure here
        # must not become a launch denial, and a second read does not send it again.
        try:
            router_module("dispatch_flow").deliver_end_notices(now=now, timeout=0.5)
        except Exception:
            pass
    # The reference read (accounts, the window verdict on them) falls back to the shipped set as a whole; the
    # end notices above are an effect and stay outside it.
    found = attempt("quota window verdict", lambda: read_reference(lambda: window_refusal(
        account, accounts, now, usage_cache_path, without_own(records, exclude_dispatch_id, exclude_agent_id),
        bundles, model)), None) if accounts is not None else None
    if not found:
        return None
    what, wid, why = found
    return (
        f"[Router Gate] 拦截向额度不足的窗口派发或续跑任务：{account} 的 {what} 所用窗口 {wid} 不可用（{why}）。"
        "运行中的受控子会话仍可由父会话直接发送控制消息收尾；idle 或运行状态未知的 worker 请先收取已有输出，"
        f"必要时 cancel_agent，再把进展写进 <task.md> 运行 {ROUTER_CMD} roll --brief <task.md> 改派其他可用账号/档位。"
    )


def is_dot_route(row: dict | None) -> bool:
    bundle = row.get("bundle") if isinstance(row, dict) else None
    return isinstance(bundle, dict) and bundle.get("provider") == "dot"


def _read_tail_text(path: Path, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    last_exc: OSError | None = None
    for attempt in range(3):
        try:
            size = path.stat().st_size
            if size <= 0:
                return ""
            with path.open("rb") as fh:
                if size > max_bytes:
                    offset = size - max_bytes
                    fh.seek(offset - 1)
                    prev = fh.read(1)
                    text = fh.read(max_bytes).decode("utf-8", errors="replace")
                    return text if prev == b"\n" else text.partition("\n")[2]
                return fh.read().decode("utf-8", errors="replace")
        except OSError as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.02)
    assert last_exc is not None
    raise last_exc


def recent_routes(
    ledger_path: Path,
    now: dt.datetime | None = None,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
) -> list[dict]:
    """Read recent decisions newest first, bounded to the last 1 MiB across the ledger and its rotated
    `<stem>.1<suffix>` sibling (plan lines carry a decision snapshot): the rows that carry a route, and the
    Workflow records, which name none (check_workflow_record)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    rotated = ledger_path.with_name(f"{ledger_path.stem}.1{ledger_path.suffix}")
    chunks: list[str] = []
    size = 0
    if ledger_path.is_file():
        try:
            size = ledger_path.stat().st_size
            chunks.append(_read_tail_text(ledger_path, LEDGER_TAIL_BYTES))
        except OSError:
            return []
    elif not rotated.is_file():
        return []
    remaining = LEDGER_TAIL_BYTES - size
    if remaining > 0 and rotated.is_file():
        try:
            chunks.insert(0, _read_tail_text(rotated, remaining))
        except OSError:
            pass
    if not chunks:
        return []
    tail = "\n".join(chunks)
    carries_route = router_owner("decision_ledger", "carries_route")
    rows = []
    for line in reversed([ln.strip() for ln in tail.splitlines() if ln.strip()]):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if ((carries_route(row) or (isinstance(row, dict) and row.get("trigger") == "workflow"))
                and (at := parse_ts(row.get("at"))) is not None):
            if -60 <= (now - at).total_seconds() <= window_seconds:
                rows.append(row)
    return rows


CORRELATION_KEYS = {
    "parent": ("parent_agent_id", "parentAgentId", "parent_id", "parentId", "session_id", "sessionId"),
    "task": ("task_id", "taskId"),
    "task_name": ("task_name", "taskName"),
    "target": ("target_agent_id", "targetAgentId", "agent_id", "agentId", "target"),
    "chain": ("chain_id", "chainId", "chain"),
}


def correlation_fields(*sources: dict) -> dict[str, str]:
    result = {}
    for source in sources:
        for key, aliases in CORRELATION_KEYS.items():
            for alias in aliases:
                value = source.get(alias)
                if key == "chain" and isinstance(value, dict):
                    value = value.get("id")
                if isinstance(value, str) and value:
                    result[key] = value
                    break
    return result


def _merged_route_bundle(row: dict, accounts: dict | None = None) -> dict:
    raw = row.get("bundle")
    if not isinstance(raw, dict):
        return {}
    bid = raw.get("bundle_id")
    if isinstance(bid, str) and bid and isinstance(accounts, dict):
        acct, matches = resolve_target({"bundle_id": bid}, accounts)
        if matches:
            return {**matches[0], **({"account": acct} if acct and not matches[0].get("account") else {}), **raw}
    return dict(raw)


def route_spec(row: dict, accounts: dict | None = None) -> dict[str, str]:
    merged = _merged_route_bundle(row, accounts)
    if isinstance(merged.get("launch_model"), str) and merged["launch_model"].strip():
        merged = {**merged, "model": merged["launch_model"]}
    return normalize_launch(merged)


def route_family(row: dict, accounts: dict | None = None) -> str | None:
    """Product/execution family of a routed bundle via `provider_inventory.bundle_family`."""
    return router_owner("provider_inventory", "bundle_family")(_merged_route_bundle(row, accounts), accounts)


def launch_field_hint(name: str, trigger: str, requested: dict | None = None, *, missing_agy_model: bool = False) -> str:
    if name in CLAUDE_NATIVE_TOOLS:
        return f"传入参数 `model`（模型系列别名）与 `effort` 指定已授权路由的模型与档位（{router_owner('host_placement', 'claude_agent_effort_note')()}）"
    if name == "spawn_agent":
        return "传入参数 `model`（及 `reasoning_effort`）指定已授权路由的模型与档位"
    if name == "invoke_subagent":
        if missing_agy_model or (requested or {}).get("model") == UNSPECIFIED_LAUNCH_VALUE:
            return ("改用不带 `--parent-host native` 的 `roll` 直接启动 worker，或告知用户"
                    "（hook 输入缺少具体的 `modelName` 字段，无法确认当前会话模型，而 `invoke_subagent` 的 `Model` 不接受具体模型 ID）")
        return ("在当前会话 `modelName` 与已授权路由一致时传入 `Model=\"inherit\"`"
                "（`invoke_subagent` 的 `Model` 仅接受抽象档位枚举，不接受具体模型 ID；"
                "若当前会话模型与路由不一致，请告知用户或改用不带 `--parent-host native` 的 `roll` 直接启动）")
    if name == "delegate_task":
        return "传入 `target.driverKind`、`target.model`（及 `target.options`）"
    if trigger == "shell:orca worker launch":
        return "传入 `--agent`、`--model`（及 `--effort`）"
    return "显式传入与已授权路由一致的 `provider`/`model`/`effort`"


def _call_host_fields(name: str, args: dict, trigger: str, payload: dict) -> tuple[str, dict, str]:
    """Extract `(call_tool, actual_fields, concrete_agy_model)` in the host tool's own vocabulary."""
    call_tool = "Agent" if name in CLAUDE_NATIVE_TOOLS else (trigger if name == SHELL_LAUNCH else name)
    if call_tool == "Agent":
        sub_type = str(args.get("subagent_type") or "").strip()
        raw_m, raw_e = str(args.get("model") or "").strip(), str(args.get("effort") or "").strip()
        sm = str(payload.get("model") or "").strip()
        m_val = (raw_m if raw_m and raw_m.lower() != "inherit"
                 else (custom_agent_field(sub_type, "model", payload.get("cwd")) if sub_type else None)
                 or (sm if sm and sm.lower() != "inherit" else UNSPECIFIED_LAUNCH_VALUE))
        e_val = (raw_e if raw_e and raw_e.lower() != "inherit"
                 else (custom_agent_field(sub_type, "effort", payload.get("cwd")) if sub_type else None))
        return call_tool, {"model": m_val, **({"effort": e_val} if e_val else {})}, ""
    if call_tool == "spawn_agent":
        raw_m, raw_e = str(args.get("model") or "").strip(), str(args.get("reasoning_effort") or "").strip()
        sm = str(payload.get("model") or "").strip()
        return call_tool, {"model": raw_m or (sm if sm and sm.lower() != "inherit" else UNSPECIFIED_LAUNCH_VALUE),
                           **({"reasoning_effort": raw_e} if raw_e else {})}, ""
    if call_tool == "invoke_subagent":
        raw_m = str(args.get("Model") or args.get("model") or "").strip() or "inherit"
        sm = str(payload.get("modelName") or payload.get("model") or "").strip()
        return call_tool, {"Model": raw_m}, (sm if sm and sm.lower() not in ("auto", "inherit") else UNSPECIFIED_LAUNCH_VALUE)
    if call_tool == "delegate_task":
        raw_t = args.get("target") if isinstance(args.get("target"), dict) else {}
        opts = _target_options_dict(raw_t.get("options"))
        return call_tool, {"target": {"driverKind": str(raw_t.get("driverKind") or "").strip() or UNSPECIFIED_LAUNCH_VALUE,
                                      "model": str(raw_t.get("model") or "").strip() or UNSPECIFIED_LAUNCH_VALUE,
                                      **({"options": opts} if opts else {})}}, ""
    if call_tool == "shell:orca worker launch":
        flags = dict(args.get("orca_flags") or {})
        return call_tool, {"--agent": flags.get("--agent") or UNSPECIFIED_LAUNCH_VALUE,
                           "--model": flags.get("--model") or UNSPECIFIED_LAUNCH_VALUE,
                           **({"--effort": flags["--effort"]} if flags.get("--effort") else {})}, ""
    return call_tool, {}, ""


def native_launch_spec(
    name: str, args: dict, trigger: str, payload: dict, accounts: dict | None,
) -> tuple[dict[str, str], str | None]:
    """Resolve `(requested, required_family)` for standalone `record` rows from the call's facts and declared data."""
    requested = normalize_launch(args)
    call_tool, actual, concrete_sm = _call_host_fields(name, args, trigger, payload)
    if call_tool in ("Agent", "spawn_agent"):
        if (own := native_own_account(name, {}, accounts)) and not requested.get("account"):
            requested["account"] = own
        requested["model"] = actual["model"]
        if call_tool == "Agent" and actual.get("effort") and not requested.get("effort"):
            requested["effort"] = actual["effort"]
        return requested, ("claude" if call_tool == "Agent" else "codex")
    if call_tool == "invoke_subagent":
        requested["model"] = concrete_sm if actual["Model"].lower() == "inherit" else actual["Model"]
        return requested, "antigravity"
    if trigger == "shell:run_dot_task.py":
        for k in ("provider", "account", "model"):
            requested.setdefault(k, "dot")
        return requested, "dot"
    requested.setdefault("provider", UNSPECIFIED_LAUNCH_VALUE)
    requested.setdefault("model", UNSPECIFIED_LAUNCH_VALUE)
    return requested, None


def _row_session_ids(row: dict, task: dict | None = None, identity: dict[str, str] | None = None) -> set[str]:
    """Session and parent IDs recorded on a route row (`parent_id`, `host_session_id`, `session_ids`)."""
    t_doc = task if isinstance(task, dict) else (row.get("task") if isinstance(row.get("task"), dict) else {})
    ident = identity if identity is not None else correlation_fields(row, t_doc)
    raw_sids = row.get("session_ids") if isinstance(row.get("session_ids"), list) else ()
    return {str(v) for v in (ident.get("parent"), row.get("host_session_id"), t_doc.get("host_session_id"), *raw_sids)
            if isinstance(v, str) and v}


def _session_matches_row(
    row: dict, caller_sessions: set[str], paseo_agents_dir: Path | None = None,
    task: dict | None = None, identity: dict[str, str] | None = None,
) -> tuple[bool, bool]:
    """Return `(has_row_sessions, matched)` for `row` against `caller_sessions`."""
    row_sessions = _row_session_ids(row, task, identity)
    if not row_sessions:
        return False, False
    matched = bool(caller_sessions) and (
        bool(caller_sessions & row_sessions) or any(is_caller(rid, caller_sessions, paseo_agents_dir) for rid in row_sessions)
    )
    return True, matched


def _route_label(row: dict) -> str:
    bundle = row.get("bundle") if isinstance(row.get("bundle"), dict) else {}
    choice, bid = row.get("choice"), bundle.get("bundle_id")
    return f"{choice}/{bid}" if choice and bid and choice != bid else str(choice or bid or bundle.get("model") or row.get("dispatch_id") or "")


def _session_candidates(
    rows: list[dict], context: dict, identities: set[str] | None, paseo_agents_dir: Path | None,
) -> list[dict]:
    """Rows matching this caller's session and correlation fields (one rule for hand-overs and `record` rows)."""
    caller_sessions = set(identities or ()) | ({context["parent"]} if context.get("parent") else set())
    scored = []
    for row in rows:
        task = row.get("task") if isinstance(row.get("task"), dict) else {}
        identity = correlation_fields(row, task)
        has_sessions, session_matched = _session_matches_row(row, caller_sessions, paseo_agents_dir, task, identity)
        if has_sessions and not session_matched:
            continue
        shared = (context.keys() & identity.keys()) - {"parent"}
        if any(context[k] != identity[k] for k in shared):
            continue
        scored.append(((1 if session_matched else 0) + len(shared), row))
    if not scored:
        return []
    strongest = max(s for s, _ in scored)
    if strongest:
        scored = [item for item in scored if item[0] == strongest]
        latest_t = scored[0][1].get("task") if isinstance(scored[0][1].get("task"), dict) else {}
        if (context.keys() & correlation_fields(scored[0][1], latest_t).keys()) - {"parent"}:
            scored = scored[:1]
    return [row for _, row in scored]


def matching_handovers(
    handovers: list[dict], name: str, args: dict, trigger: str, payload: dict, context: dict,
    identities: set[str] | None = None, paseo_agents_dir: Path | None = None,
) -> tuple[list[dict], str, bool]:
    """Compare a native launch directly against open hand-overs' `native_tool` and `launch_fields` in the host's own fields."""
    candidates = _session_candidates(handovers, context, identities, paseo_agents_dir)
    if not candidates:
        return [], "parent/task/target/chain 不匹配；没有本次请求的兼容记录", False
    call_tool, actual, concrete_sm = _call_host_fields(name, args, trigger, payload)
    missing_agy = call_tool == "invoke_subagent" and actual["Model"] == "inherit" and concrete_sm == UNSPECIFIED_LAUNCH_VALUE
    matched, mismatches = [], []
    for h_row in candidates:
        exp_tool = h_row.get("native_tool")
        exp_fields = h_row.get("launch_fields") if isinstance(h_row.get("launch_fields"), dict) else {}
        diffs = []
        if call_tool != exp_tool:
            diffs.append(f"tool: requested={call_tool!r}, routed={exp_tool!r}")
        elif call_tool == "delegate_task":
            exp_t = exp_fields.get("target") if isinstance(exp_fields.get("target"), dict) else {}
            act_t = actual.get("target") or {}
            diffs.extend(f"target.{k}: requested={act_t.get(k, UNSPECIFIED_LAUNCH_VALUE if k != 'options' else {})!r}, routed={exp_t.get(k)!r}"
                         for k in dict.fromkeys([*exp_t, *act_t])
                         if act_t.get(k, UNSPECIFIED_LAUNCH_VALUE if k != "options" else {}) != exp_t.get(k))
        else:
            diffs.extend(f"{k}: requested={actual.get(k, UNSPECIFIED_LAUNCH_VALUE)!r}, routed={exp_fields.get(k)!r}"
                         for k in dict.fromkeys([*exp_fields, *actual])
                         if actual.get(k, UNSPECIFIED_LAUNCH_VALUE) != exp_fields.get(k))
            if call_tool == "invoke_subagent" and h_row.get("hook_model") and concrete_sm != h_row["hook_model"]:
                diffs.append(f"modelName: requested={concrete_sm!r}, routed={h_row['hook_model']!r}")
        if not diffs:
            matched.append(h_row)
        else:
            mismatches.append(f"route={_route_label(h_row)!r}: " + "; ".join(diffs))
    return (matched, "", missing_agy) if matched else ([], " | ".join(mismatches[:3]), missing_agy)


def match_route(
    rows: list[dict], requested: dict, context: dict, trigger: str, accounts: dict | None = None, *,
    identities: set[str] | None = None, paseo_agents_dir: Path | None = None,
    required_family: str | None = None, allow_line: bool = False,
) -> tuple[dict | None, str]:
    carries_route = router_owner("decision_ledger", "carries_route")
    candidates = _session_candidates([r for r in rows if carries_route(r)], context, identities, paseo_agents_dir)
    if not candidates:
        return None, "parent/task/target/chain 不匹配；没有本次请求的兼容记录"
    mismatches = []
    for row in candidates:
        chosen = route_spec(row, accounts)
        diffs = []
        if required_family and (routed_fam := route_family(row, accounts)) != required_family:
            diffs.append(f"provider: requested={required_family!r}, routed={chosen.get('provider') or routed_fam!r}")
        diffs.extend(
            f"{k}: requested={v!r}, routed={chosen.get(k)!r}" for k, v in requested.items()
            if not ((allow_line and k == "model" and model_line_matches(v, chosen.get(k), accounts)) or v == chosen.get(k))
        )
        if is_dot_route(row) and trigger != "shell:run_dot_task.py":
            diffs.append("dot_text requires run_dot_task.py")
        if not diffs:
            return row, ""
        mismatches.append(f"route={_route_label(row)!r}: " + "; ".join(diffs))
    return None, " | ".join(mismatches[:3])


def build_deny_reason(
    trigger: str, window_seconds: int = DEFAULT_WINDOW_SECONDS, *, needed: int = 1, open_count: int = 0,
) -> str:
    minutes = max(1, round(window_seconds / 60))
    status_clause = (
        f"本次调用启动 {needed} 个子 agent，只有 {open_count} 个可用授权（status: native；每个子 agent 需独立授权，本次未消耗任何授权）"
        if needed > 1 and open_count < needed
        else "本会话没有尚未使用的 roll 原生派发授权（status: native）"
    )
    return (
        f"[Router Gate] 拦截未授权的子 agent 启动 ({trigger})："
        f"{status_clause}，且最近 {minutes} 分钟内无有效的独立 record 记录"
        "（plan 记录或已由 roll 直接启动的派发不授权原生子 agent 启动；"
        "status: native 授权为单次有效，门禁放行时即已核销——即使此后宿主或权限确认拒绝/取消了该次调用，原授权也已消耗）。"
        "请把任务书写进 <task.md>（若前次放行后被宿主拒绝，重新运行 roll 获取新授权），一条命令完成分类、选路与启动：\n"
        f"  {ROUTER_CMD} roll --brief <task.md>\n"
        "（若 roll 已返回 status: launched，worker 已由 roll 启动，请勿再调用原生子 agent 工具；"
        "宿主无自动启动器时 roll 会返回 status: native 供单次原生启动；"
        f"仅路由无法代为启动的强制场景先运行 {ROUTER_CMD} record 记录后启动。）"
    )


def registry_unreadable_deny_reason(trigger: str, exc: BaseException) -> str:
    return (
        f"[Router Gate] 拦截子 agent 启动 ({trigger})：无法读取派发注册表 dispatch.sqlite3"
        f"（{type(exc).__name__}；文件损坏或被并发写锁占用），门禁按降级合同拒绝放行（不可读状态不构成启动授权）。"
        f"请等待并发写操作结束后重试；若注册表文件损坏，修复或移开损坏文件后重新运行 {ROUTER_CMD} roll --brief <task.md>。"
    )


WORKFLOW_TRIGGER = "tool:Workflow"
SCHEDULE_TRIGGERS = frozenset({"tool:create_schedule", "tool:update_schedule"})


def workflow_deny_reason(cause: str) -> str:
    return (
        f"[Router Gate] 拦截未授权的 Workflow 启动 (tool:Workflow)：{cause}。"
        "Workflow 的脚本会在运行时内部启动多个子 agent，roll 不适用（roll 会立即启动一个普通 worker，替换掉 workflow）。"
        "只有用户在本次请求中明确要求用 workflow 时才可调用：在本会话中先运行\n"
        f"  {ROUTER_CMD} record --trigger workflow --basis \"<用户要求 workflow 的原话>\"\n"
        "再重试（15 分钟内有效，只授权本会话的 Workflow）。用户没有要求 workflow 时不要调用：自己做，或用 roll 派发单个 worker。"
    )


# A schedule is routed by the gate itself: the caller is asked for nothing it does not know. The plan of the schedule's
# prompt runs in a process of its own, inside the hook's time limit (sync_host_globals.HOOK_TIMEOUT_SECONDS): the
# classifier call is cut at SCHEDULE_SCORE_SECONDS and the whole plan at SCHEDULE_PLAN_SECONDS.
SCHEDULE_SCORE_SECONDS = 20
SCHEDULE_PLAN_SECONDS = 35
SCHEDULE_LOCAL_ONLY = "a Paseo schedule starts its agent on this machine"
SCHEDULE_ROUTE = "the schedule's route"      # what an allow says it did not judge (note_unevaluated)
SCHEDULE_ROUTE_FIELDS = ("provider", "model")


def schedule_task_id(objective: str) -> str:
    """The task a schedule's prompt is planned as: the same prompt reads the same plan, whoever asks and however often."""
    return "schedule-" + hashlib.sha256(objective.encode("utf-8")).hexdigest()[:16]


def run_schedule_plan(objective: str, cwd: str | None) -> str | None:
    """Plan a schedule's prompt as `agentcompass plan --input` does; the plan row it writes is what the gate reads.
    Returns why no plan was made (a word for the notice, never the plan's own text), else None."""
    task = {"objective": objective, "task_id": schedule_task_id(objective),
            "needs": {"local_only": True, "local_only_reason": SCHEDULE_LOCAL_ONLY}, **({"cwd": cwd} if cwd else {})}
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "task.json"
        source.write_text(json.dumps({"task": task}, ensure_ascii=False), encoding="utf-8", newline="\n")
        command = router_owner("entry", "argv")("plan", "--input", str(source), "--score-timeout", SCHEDULE_SCORE_SECONDS)
        try:
            done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=SCHEDULE_PLAN_SECONDS, **options)
        except subprocess.TimeoutExpired:
            return f"the plan did not answer in {SCHEDULE_PLAN_SECONDS}s"
        except OSError as exc:
            return type(exc).__name__
    return None if done.returncode == 0 else f"the plan ended with exit {done.returncode}"


def stored_schedule(schedule_id: object, paseo_agents_dir: Path | None = None) -> dict[str, str]:
    """What Paseo keeps of the schedule an update names (`schedules/<id>.json` beside its agents): its prompt and the
    provider and model of its new-agent target. {} when it cannot be read."""
    base = paseo_agents_dir or Path(os.environ.get("ROUTER_PASEO_AGENTS_DIR", DEFAULT_PASEO_AGENTS))
    if not isinstance(schedule_id, str) or not re.fullmatch(r"[\w-]+", schedule_id):
        return {}
    try:
        doc = json.loads((base.parent / "schedules" / f"{schedule_id}.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    target = doc.get("target") if isinstance(doc, dict) and isinstance(doc.get("target"), dict) else {}
    config = target.get("config") if isinstance(target.get("config"), dict) else {}
    kept = {"prompt": doc.get("prompt") if isinstance(doc, dict) else None,
            **{k: v for k, v in normalize_launch(config).items() if k in SCHEDULE_ROUTE_FIELDS}}
    return {k: v for k, v in kept.items() if isinstance(v, str) and v}


def schedule_fill_reason(trigger: str, fill: dict) -> str:
    """The refusal of a host that takes no fill: the same call again with the values the gate chose, and no other step."""
    said = "，".join(f'{k}="{v}"' for k, v in fill.items())
    flags = " ".join(f"--{k} {v}" for k, v in fill.items())
    return (f"[Router Gate] 已为这个 schedule 选好路由 ({trigger})，本次调用没有创建或修改任何 schedule。"
            f"原样重试并加上 {said}（命令行形式：{flags}）。不需要运行其他命令。")


def schedule_mismatch_reason(trigger: str, given: dict, want: dict) -> str:
    route = "/".join(want[k] for k in SCHEDULE_ROUTE_FIELDS)
    asked = "，".join(f"{k}={v!r}" for k, v in given.items())
    return (f"[Router Gate] 这个 schedule 的请求与路由不一致 ({trigger})：请求 {asked}，路由为它的 prompt 选的是 {route}。"
            f"改用 provider=\"{route}\" 重试（update_schedule 同时给出 provider 与 model）。"
            "用户在本次请求中点名了该模型时，先在本会话运行\n"
            f"  {ROUTER_CMD} record --constraint user_override --provider <p> --account <a> --model <m> --effort <e> "
            "--basis \"<用户原话>\"\n再原样重试（15 分钟内有效）。")


def judge_schedule(
    rows: list[dict], args: dict, context: dict, trigger: str, accounts: dict | None, identities: set[str], *,
    unchecked: str | None = None, cwd: str | None = None, paseo_agents_dir: Path | None = None, reread=None,
) -> tuple[str | None, dict]:
    """(refusal, fill) for a schedule call; (None, {}) lets it through as it is.

    1. A route the call names passes when this session planned it, or the user named it (a `user_override` record of
       this session). An unchecked model passes on the user's naming only.
    2. Otherwise the gate plans the schedule's prompt itself, once per prompt in the window, and the call takes the
       plan's provider and model: what the call left out is the fill, and a route it names otherwise is refused with
       the plan's.
    3. A prompt or route that is not a literal in the call, and a plan that could not be made, are not judged: the
       call passes and the answer says so (note_unevaluated)."""
    carries_route = router_owner("decision_ledger", "carries_route")
    stored = stored_schedule(args.get("id"), paseo_agents_dir) if trigger == "tool:update_schedule" else {}
    named = {k: v for k, v in normalize_launch(args).items() if k in SCHEDULE_ROUTE_FIELDS}
    if UNKNOWN_CLI_VALUE in named.values():
        note_unevaluated(SCHEDULE_ROUTE, "its provider or model is not a literal in the call")
        return unchecked, {}
    kept = {k: v for k, v in stored.items() if k in SCHEDULE_ROUTE_FIELDS}
    if args.get("model", "") is None or named.get("provider") not in (None, kept.get("provider")):
        kept.pop("model", None)    # the stored model is the stored provider's, and a cleared model is no model
    route = {**kept, **named}
    if len(route) == len(SCHEDULE_ROUTE_FIELDS) and identities:
        own = [row for row in rows if carries_route(row) and written_by(row, identities, paseo_agents_dir)]
        by_user = [row for row in own if row.get("stage") == "record" and row.get("constraint") == "user_override"
                   and row.get("trigger") != "workflow"]
        plans = [] if unchecked else [row for row in own if row.get("stage") == "plan"]
        for candidates in (by_user, plans):
            if candidates and match_route(candidates, route, context, trigger, accounts=accounts, identities=identities,
                                          paseo_agents_dir=paseo_agents_dir)[0]:
                return None, {}
    if unchecked:
        return unchecked, {}
    objective = args.get("prompt") if isinstance(args.get("prompt"), str) and args["prompt"] != UNKNOWN_CLI_VALUE else None
    objective = (objective or stored.get("prompt") or "").strip()
    if not objective:
        note_unevaluated(SCHEDULE_ROUTE, "its prompt is not a literal in the call")
        return None, {}
    task_id = schedule_task_id(objective)

    def planned(found: list[dict]) -> dict | None:
        return next((row for row in found if carries_route(row) and row.get("stage") == "plan"
                     and row.get("task_id") == task_id), None)

    row = planned(rows)
    if row is None:
        why = run_schedule_plan(objective, cwd)
        row = planned(reread() if reread else rows)
        if row is None:
            note_unevaluated(SCHEDULE_ROUTE, why or "the plan chose no route")
            return None, {}
    want = {k: v for k, v in route_spec(row, accounts).items() if k in SCHEDULE_ROUTE_FIELDS}
    if is_dot_route(row) or len(want) != len(SCHEDULE_ROUTE_FIELDS):
        note_unevaluated(SCHEDULE_ROUTE, "the plan chose a route Paseo does not start")
        return None, {}
    if any(route[k] != want[k] for k in route):
        return schedule_mismatch_reason(trigger, route, want), {}
    if len(route) == len(want):
        return None, {}
    if trigger == "tool:create_schedule":
        return None, {"provider": "/".join(want[k] for k in SCHEDULE_ROUTE_FIELDS)}
    return None, want


def caller_identities(payload: dict, caller_id: str | None) -> set[str]:
    """IDs that name the calling session: the host's session ID and, under Paseo, the calling agent."""
    session_vars = router_owner("worker_context", "OWN_SESSION_ID_VARS")
    env_ids = (os.environ.get(var, "").strip() for var in session_vars)
    return {
        str(v) for v in (
            payload.get("session_id"), payload.get("sessionId"),
            payload.get("conversation_id"), payload.get("conversationId"),
            payload.get("parent_agent_id"), payload.get("callerAgentId"),
            caller_id, *env_ids,
        ) if v
    }


def written_by(row: dict, identities: set[str], paseo_agents_dir: Path | None = None) -> bool:
    """The row was written by the calling session: its `session_ids` (the writer's own IDs, never the parent link
    in parent_id/host_session_id, which a worker's rows carry for its parent) name the caller (`is_caller`: one of
    its IDs, or the Paseo agent whose provider session the hook carries)."""
    ids = row.get("session_ids")
    return isinstance(ids, list) and any(is_caller(str(v), identities, paseo_agents_dir) for v in ids if v)


def check_workflow_record(rows: list[dict], identities: set[str], paseo_agents_dir: Path | None = None) -> str | None:
    """A Workflow passes only on this session's `record --trigger workflow` of the user's own naming (`user_override`).
    The record names no route: a Workflow's agents run on the calling session's own account and model."""
    if not identities:
        return workflow_deny_reason("hook 输入里没有会话 ID，无法确认授权记录属于本会话")
    for row in rows:
        if (row.get("stage") == "record" and row.get("constraint") == "user_override"
                and row.get("trigger") == "workflow" and written_by(row, identities, paseo_agents_dir)):
            return None
    return workflow_deny_reason("最近 15 分钟内本会话没有 `--trigger workflow` 的 user_override 记录")


def format_response(allowed: bool, harness_kind: str, reason: str = "") -> dict:
    """The answer in the shape of the host. An allow carries what this run could not check (`UNEVALUATED`) where the host
    reads a message beside an allow: `systemMessage`, a field of Claude Code's and Codex's hook output for every hook,
    shown to the user and no decision; Antigravity's optional `reason` ("the explanation shown to the agent or to you for
    the decision", antigravity.google/docs/hooks, PreToolUse). Pi's `tool_call` return only controls blocking, so the
    notice goes to stderr, which the generated extension shows (`PI_ROUTER_GATE_TS`)."""
    notice = unevaluated_notice() if allowed else ""
    if notice and harness_kind == "pi":
        print(notice, file=sys.stderr)
    fill = dict(REWRITE) if allowed and harness_kind in REWRITING_HARNESSES else {}
    if harness_kind == "antigravity":
        if allowed:
            return {"decision": "allow", **({"reason": notice} if notice else {}), **({"overwrite": fill} if fill else {})}
        return {"decision": "deny", "reason": reason}
    if harness_kind == "pi":
        return {"block": False, **({"input": fill} if fill else {})} if allowed else {"block": True, "reason": reason}
    if allowed:
        return {"systemMessage": notice} if notice else {}
    return {
        "decision": "block",
        "reason": reason,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }


def evaluate_payload(
    payload: dict, ledger_path: Path | None = None, now: dt.datetime | None = None,
    window_seconds: int | None = None, usage_cache_path: Path | None = None, paseo_agents_dir: Path | None = None,
) -> dict:
    """The hook's answer to one payload (`decide`). The one place a failure inside the decision is caught: the call is
    allowed, as every unmade check is, and the answer names the failure's type (`format_response`)."""
    UNEVALUATED.clear()
    REWRITE.clear()
    try:
        return decide(payload, ledger_path, now, window_seconds, usage_cache_path, paseo_agents_dir)
    except Exception as exc:
        note_unevaluated("the gate's decision", exc)
        return format_response(True, harness_kind_of(payload))


def decide(
    payload: dict, ledger_path: Path | None, now: dt.datetime | None,
    window_seconds: int | None, usage_cache_path: Path | None, paseo_agents_dir: Path | None,
) -> dict:
    tool_name, tool_input, harness_kind = extract_tool_call(payload)
    tool_name = base_tool_name(tool_name)
    if os.environ.get("ROUTER_GATE_BYPASS") == "1":
        return format_response(True, harness_kind)
    try:
        return _decide_checked(payload, tool_name, tool_input, harness_kind,
                               ledger_path, now, window_seconds, usage_cache_path, paseo_agents_dir)
    except RouterTreeMismatch as exc:
        return format_response(False, harness_kind,
            f"[Router Gate] 拦截：本钩子与已加载的 agent-compass 技能目录版本不一致（{exc}）。"
            "请运行 `agentcompass setup` 使钩子与技能目录来自同一次安装后重试。")


def _expand_subagent_calls(calls: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """Expand a non-empty Antigravity `invoke_subagent` `Subagents` list into one launch per entry."""
    expanded: list[tuple[str, dict]] = []
    for name, args in calls:
        entries = args.get("Subagents") if base_tool_name(name) == "invoke_subagent" and isinstance(args, dict) else None
        if isinstance(entries, list) and entries:
            shared = {k: v for k, v in args.items() if k != "Subagents"}
            expanded.extend((name, {**shared, **e} if isinstance(e, dict) else {**shared, "Model": UNSPECIFIED_LAUNCH_VALUE}) for e in entries)
        else:
            expanded.append((name, args))
    return expanded


def observe_admitted_paseo_turn(agent_id, doc):
    """The gate already established an owned idle worker; only a router-bound worker can be observed.
    A failed observation setup never changes the host's admission decision."""
    labels = agent_labels(doc)
    dispatch_id, parent_id = labels.get('router.dispatch_id'), labels.get('router.parent_id')
    baseline = doc.get('lastUserMessageAt')
    if not all(isinstance(value, str) and value for value in (dispatch_id, parent_id)):
        return
    try:
        router_module('dispatch_flow').start_followup_watch(dispatch_id, agent_id, parent_id, baseline)
    except Exception:
        pass


def _decide_checked(
    payload: dict, tool_name: str, tool_input: dict, harness_kind: str, ledger_path: Path | None,
    now: dt.datetime | None, window_seconds: int | None, usage_cache_path: Path | None, paseo_agents_dir: Path | None,
) -> dict:
    caller_id = str(payload.get("parent_agent_id") or payload.get("callerAgentId")
                    or os.environ.get("PASEO_AGENT_ID") or "").strip() or None
    # Who the caller is, for ownership: its Paseo agent ID and the host session ID its hook payload carries.
    identities = caller_identities(payload, caller_id)

    calls = wrapped_agent_calls(tool_name, tool_input) or [(tool_name, tool_input)]
    calls.extend(cli_turn_calls(tool_name, tool_input))
    calls = _expand_subagent_calls(calls)

    if any(re.split(r'__|\.', name)[-1] in WORKER_QUESTION_TOOLS for name, _ in calls):
        worker = os.environ.get('AGENTCOMPASS_WORKER') == '1' or (
            caller_id and is_delegated_worker(caller_id, paseo_agents_dir))
        if worker:
            return format_response(False, harness_kind,
                '[Router Gate] Delegated workers cannot use request_user_input_async, request_user_input '
                'or other user-question dialogs. Send the question to the actual parent ID using the '
                'host messaging channel (e.g. Paseo send_agent_prompt or host SendMessage). If delivery '
                'fails, return BLOCKED / needs_input through the result channel and end the turn.')
    executing = []
    for name, args in calls:
        if (name == "send_agent_prompt"
                and identities and args.get("notifyOnFinish") is False):
            for agent_id in detect_target_agent_ids(name, args):
                # Only persisted ownership proves direction; absent/conflicting
                # labels or caller identity leave this notification check open.
                if owns_worker(load_paseo_agent(agent_id, paseo_agents_dir), agent_id, identities, paseo_agents_dir):
                    if harness_kind in REWRITING_HARNESSES and name == tool_name and len(calls) == 1:
                        REWRITE["notifyOnFinish"] = True    # the one value it may have: the host fills it in
                        break
                    return format_response(False, harness_kind,
                        '[Router Gate] Parent-to-worker send_agent_prompt must keep completion '
                        'notifications enabled. Set notifyOnFinish: true or omit it; completion '
                        'notifications and the final reply are the result channel for workers '
                        'without messaging tools (e.g. agy). Worker-to-parent questions and final reports may use false.')
        if name in SHELL_TOOLS and not any(n in DIRECT_SUBAGENT_TOOLS for n, _ in wrapped_agent_calls(name, args)):
            trigger = None  # shell launches are in `calls` as individual SHELL_LAUNCH entries from cli_turn_calls
        else:
            trigger = detect_subagent_launch(name, args, payload.get("cwd"))
        if trigger or name in PASEO_TURN_TOOLS or name == ORCA_TURN or (
            name in CODEMODE_TOOLS | SHELL_TOOLS and CODEMODE_TURN_AGENT_RE.search(json.dumps(args, ensure_ascii=False))
        ):
            executing.append((name, args, trigger))
    if not executing:
        return format_response(True, harness_kind)

    ledger = ledger_path or Path(os.environ.get("ROUTER_LEDGER", DEFAULT_LEDGER))
    win = window_seconds if window_seconds is not None else int(os.environ.get("ROUTER_GATE_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS))
    rows, roll_ids = None, None
    accounts = load_dispatch_accounts()
    upward = caller_parent_ids(caller_id, paseo_agents_dir)
    tc_obj = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    raw_call_id = str(payload.get("tool_use_id") or payload.get("tool_call_id") or payload.get("call_id") or tc_obj.get("id") or "").strip() or None
    native_needed = sum(
        1 for n, a, t in executing
        if t and not (isinstance(a.get("labels"), dict) and any(k.startswith("router.") for k in a["labels"]))
        and t != WORKFLOW_TRIGGER and t not in SCHEDULE_TRIGGERS and n != "create_agent" and t != "shell:paseo agent create"
    )
    native_launch_index = 0
    pending_native_claims: list[tuple[list[str], str | None, str]] = []
    admitted_paseo_turns: dict[str, dict] = {}
    reserved_handover_ids: set[str] = set()
    claim_native_handovers_fn = None

    def route_rows() -> list[dict]:
        nonlocal rows
        if rows is None:
            rows = recent_routes(ledger, now=now, window_seconds=win)
        return rows

    for name, args, trigger in executing:
        if name == ORCA_TURN:
            if reason := check_orca_turn(args, accounts, route_rows):
                return format_response(False, harness_kind, reason)
            continue
        if trigger:
            if malformed := launch_model_problem(args):
                return format_response(False, harness_kind, f"[Router Gate] 拦截格式错误的模型参数 ({trigger})：{malformed}")
            targets = [launch_target(name, args, trigger, tool_input)]
        else:
            # The gate governs dispatch, not communication. A turn is dispatch only when it hands more work to the
            # caller's own idle worker (persisted parent labels name the caller, `owns_worker`); a message to any other agent,
            # an ancestor, or an agent whose ownership cannot be proven is communication and passes unchecked, and
            # control of the caller's own running turn passes too.
            docs = {agent_id: load_paseo_agent(agent_id, paseo_agents_dir)
                    for agent_id in detect_target_agent_ids(name, args) or detect_target_agent_ids(tool_name, tool_input)
                    if agent_id not in upward}
            agent_ids = [agent_id for agent_id, doc in docs.items()
                         if owns_worker(doc, agent_id, identities, paseo_agents_dir)
                         and not owns_running_worker(doc, agent_id, identities, paseo_agents_dir)]
            targets = [dict(target_spec(docs[agent_id], agent_labels(docs[agent_id])), agent_id=agent_id,
                            dispatch_id=agent_labels(docs[agent_id]).get("router.dispatch_id")) for agent_id in agent_ids]
        dispatch_id = args.get("labels", {}).get("router.dispatch_id") if isinstance(args.get("labels"), dict) else None
        unchecked = None    # an unchecked model: refused below unless the launch's authority is the user's naming
        native_unchecked = None     # (account, model) of a native launch's unchecked model, named in its refusal
        for target in targets:
            try:
                account, candidates = resolve_target(target, accounts)
                if trigger and (found := check_target_disabled(account, candidates)):
                    unchecked = found
                    if (name in CLAUDE_AGENT_TOOLS or name == "spawn_agent") and target.get("model"):
                        native_unchecked = (account, target["model"])
                if not trigger and (switched := turn_out_of_routing(
                        {k: v for k, v in (("account", account), ("bundle_id", target.get("bundle_id")),
                                           ("model", target.get("model"))) if v}, accounts, route_rows)):
                    return format_response(False, harness_kind, out_of_routing_text(
                        f"worker {target['agent_id']}", switched,
                        f"运行 {ROUTER_CMD} roll --resume {target['agent_id']} "
                        f"--provider {next((c['provider'] for c in candidates if c.get('provider')), target.get('provider') or account)} "
                        f"--account {account} "
                        f"--model {target.get('model') or '<该 worker 的模型>'} --basis \"<用户原话>\" --brief <task.md> 续派。",
                        "cancel_agent"))
                own = native_own_account(name, target, accounts) if trigger else None
                if own and own != account:
                    own_target = dict(target, account=own)
                    if found := check_target_disabled(own, resolve_target(own_target, accounts)[1]):
                        unchecked, native_unchecked = found, (own, target["model"])
                # A schedule starts its runs at its own times: a window used up now says nothing about them, and
                # the route the gate itself hands out for it must pass when the caller repeats it.
                reason = None if trigger in SCHEDULE_TRIGGERS else check_account_quota_exhausted(
                    account or target.get("provider"), usage_cache_path=usage_cache_path, now=now, accounts=accounts,
                    windows=target_windows(candidates, accounts), bundles=candidates, model=target.get("model"),
                    exclude_dispatch_id=dispatch_id or target.get("dispatch_id"), exclude_agent_id=target.get("agent_id"),
                )
            except ValueError as exc:
                if str(exc).startswith("invalid_model_pin:"):
                    return format_response(False, harness_kind, f"[Router Gate] 拦截格式错误的模型参数 ({trigger or name})：{exc}")
                raise
            if reason:
                return format_response(False, harness_kind, reason)
        if not trigger:
            for agent_id in agent_ids:
                if compaction_reason := check_worker_compaction_limit(agent_id, paseo_agents_dir=paseo_agents_dir, identities=identities):
                    return format_response(False, harness_kind, compaction_reason)
            if name == 'send_agent_prompt':
                admitted_paseo_turns.update((agent_id, docs[agent_id]) for agent_id in agent_ids)
            continue
        labels = args.get('labels')
        if isinstance(labels, dict) and any(k.startswith('router.') for k in labels):
            try:
                dispatch_registry = router_module('dispatch_registry')
                if unchecked and dispatch_registry.dispatch_constraint(labels.get('router.dispatch_id')) != 'user_override':
                    return format_response(False, harness_kind, unchecked)
                dispatch_registry.claim(args, parent_id=caller_id, call_id=raw_call_id, now=now)
            except (ValueError, OSError, ImportError, sqlite3.Error) as exc:
                return format_response(False, harness_kind, '[Router Gate] Bound dispatch rejected: ' + str(exc))
            continue
        if unchecked and (trigger == WORKFLOW_TRIGGER or name == 'create_agent' or trigger == 'shell:paseo agent create'):
            return format_response(False, harness_kind, unchecked)
        # Workflow and schedules are not worker launches roll can make: each has its own authorization.
        if trigger == WORKFLOW_TRIGGER or trigger in SCHEDULE_TRIGGERS:
            if rows is None:
                rows = recent_routes(ledger, now=now, window_seconds=win)
            if trigger == WORKFLOW_TRIGGER:
                reason, fill = check_workflow_record(rows, identities, paseo_agents_dir), {}
            else:
                reason, fill = judge_schedule(
                    rows, args, correlation_fields(payload, tool_input, args), trigger, accounts, identities,
                    unchecked=unchecked, cwd=next((v for v in (args.get("cwd"), payload.get("cwd"))
                                                   if isinstance(v, str) and v and v != UNKNOWN_CLI_VALUE), None),
                    paseo_agents_dir=paseo_agents_dir,
                    reread=lambda: recent_routes(ledger, now=now, window_seconds=win))
            if reason:
                return format_response(False, harness_kind, reason)
            if fill:
                # The host applies a fill only to the call it shows the hook: a schedule tool called as itself.
                if harness_kind not in REWRITING_HARNESSES or name != tool_name or len(executing) != 1:
                    return format_response(False, harness_kind, schedule_fill_reason(trigger, fill))
                REWRITE.update(fill)
            continue
        if name == 'create_agent' or trigger == 'shell:paseo agent create':
            return format_response(False, harness_kind,
                f'[Router Gate] This Paseo host supports labels ({trigger}). Write the task brief to <task.md> and run '
                + ROUTER_CMD + ' roll --brief <task.md>; it routes and launches in one step. Or pass the returned '
                'create_agent object with router.* labels (title/initialPrompt/workspaceId may be edited; '
                'provider/settings/labels may not). An unbound ledger entry is not launch authorization.')
        effective_call_id = f"{raw_call_id}:{native_launch_index}" if (raw_call_id and native_launch_index) else raw_call_id
        native_launch_index += 1
        context = correlation_fields(payload, tool_input, args)
        native_handovers, claim_native_handovers_fn, roll_decision_ids = router_owner(
            "dispatch_registry", "native_handovers", "claim_native_handovers", "roll_decision_ids",
        )
        # Fact 1: an unconsumed `status: native` hand-over recorded by `roll`, matched directly on `launch_fields`.
        try:
            handovers = native_handovers(now=now, call_id=effective_call_id, timeout=0.5)
        except (OSError, ValueError, sqlite3.Error) as exc:
            return format_response(False, harness_kind, registry_unreadable_deny_reason(trigger, exc))
        available_handovers = [
            h for h in handovers
            if h.get("dispatch_id") not in reserved_handover_ids or (bool(effective_call_id) and h.get("claim_id") == effective_call_id)
        ]
        matched_handovers, handover_diag, missing_agy = (
            matching_handovers(available_handovers, name, args, trigger, payload, context, identities, paseo_agents_dir)
            if available_handovers else ([], "", False)
        )
        unchecked_refusal = None
        if matched_handovers:
            allowed_handovers = []
            for h_row in matched_handovers:
                if unchecked and h_row.get("constraint") != "user_override":
                    if unchecked_refusal is None:
                        unchecked_refusal = native_unchecked_text(*native_unchecked, h_row) if native_unchecked else unchecked
                else:
                    allowed_handovers.append(h_row)
            if allowed_handovers:
                reserved_handover_ids.add(allowed_handovers[0]["dispatch_id"])
                pending_native_claims.append(([h["dispatch_id"] for h in allowed_handovers], effective_call_id, trigger))
                continue
        # Fact 2: a recent standalone `record` row of this session (never a `plan` row, workflow record, or roll dispatch).
        if rows is None:
            rows = recent_routes(ledger, now=now, window_seconds=win)
        if roll_ids is None:
            try:
                roll_ids = roll_decision_ids(timeout=0.5)
            except (OSError, ValueError, sqlite3.Error) as exc:
                return format_response(False, harness_kind, registry_unreadable_deny_reason(trigger, exc))
        record_rows = router_owner("decision_ledger", "standalone_record_rows")(rows, roll_ids)
        requested, required_family = native_launch_spec(name, args, trigger, payload, accounts)
        row, record_diag = (
            match_route(record_rows, requested, context, trigger, accounts=accounts, identities=identities,
                        paseo_agents_dir=paseo_agents_dir, required_family=required_family, allow_line=name in CLAUDE_NATIVE_TOOLS)
            if record_rows else (None, "")
        )
        if row is not None and (reason := check_route_authority(row, trigger)):
            return format_response(False, harness_kind, reason)
        if row is not None and unchecked and row.get("constraint") != "user_override":
            return format_response(False, harness_kind, native_unchecked_text(*native_unchecked, row) if native_unchecked else unchecked)
        if row is not None:
            continue
        if unchecked_refusal:
            return format_response(False, harness_kind, unchecked_refusal)
        if mismatch_diag := next((d for d in (handover_diag, record_diag) if d and not d.startswith("parent/task/target/chain")), ""):
            hint = launch_field_hint(name, trigger, requested, missing_agy_model=missing_agy)
            return format_response(False, harness_kind,
                f"[Router Gate] 启动参数与已授权路由不匹配 ({trigger})：{mismatch_diag}。请{hint}，或重新运行 {ROUTER_CMD} roll --brief <task.md>。")
        if not identities and not context.get("parent") and any(_row_session_ids(r) for r in (*handovers, *record_rows)):
            return format_response(False, harness_kind,
                f"[Router Gate] 拦截子 agent 启动 ({trigger})：检测到带会话身份的路由授权（status: native 或会话 record），"
                "但本次 hook 输入与环境变量均未携带会话 ID，无法匹配任何命名会话的授权。"
                f"请运行 `{ROUTER_CMD} setup` 更新宿主钩子配置，并重启当前宿主会话（如更新前已启动的 Pi 会话）使新钩子生效。")
        if record_rows and record_diag:
            return format_response(False, harness_kind,
                f"[Router Gate] 启动参数与当前会话记录不匹配 ({trigger})：{record_diag}。"
                f"请在本会话运行 {ROUTER_CMD} roll --brief <task.md>（或强制场景运行 {ROUTER_CMD} record）。")
        caller_sessions = set(identities or ()) | ({context["parent"]} if context.get("parent") else set())
        open_count = sum(1 for h in handovers if not h.get("launched_at") and _session_matches_row(h, caller_sessions, paseo_agents_dir)[1])
        return format_response(False, harness_kind, build_deny_reason(trigger, win, needed=native_needed, open_count=open_count))
    if pending_native_claims and claim_native_handovers_fn is not None:
        first_trigger = pending_native_claims[0][2]
        try:
            claimed = claim_native_handovers_fn([(ids, cid) for ids, cid, _ in pending_native_claims], now=now, timeout=0.5)
        except (OSError, ValueError, sqlite3.Error) as exc:
            return format_response(False, harness_kind, registry_unreadable_deny_reason(first_trigger, exc))
        if claimed is None:
            return format_response(False, harness_kind, build_deny_reason(first_trigger, win))
    for agent_id, doc in admitted_paseo_turns.items():
        observe_admitted_paseo_turn(agent_id, doc)
    return format_response(True, harness_kind)


def read_payload(raw: str) -> tuple[dict | None, str]:
    """(payload, "") for a JSON object, else (None, what was wrong with the input)."""
    if not raw.strip():
        return None, "empty"
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return None, type(exc).__name__
    return (payload, "") if isinstance(payload, dict) else (None, f"JSON {type(payload).__name__}, not an object")


def main() -> int:
    UNEVALUATED.clear()
    payload, unreadable = read_payload(sys.stdin.read())
    if payload is None:
        # No payload names a host and nothing to judge: allowed, as the gate always did, but the answer says the gate
        # got nothing it could read (a host whose payload changed would otherwise switch the gate off silently), in the
        # shape every host's allow defaults to.
        note_unevaluated("reading the hook's stdin", unreadable)
        result = format_response(True, "claude_or_codex")
    else:
        result = evaluate_payload(payload)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
