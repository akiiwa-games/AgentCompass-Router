"""Global agent rules written by `sync_host_globals.py`: the neutral public default and local overlays.

The repository only ships a generic English rule block. A user who wants different wording (another language, house
rules, dated notes) drops Markdown files into ``~/.agent-compass/host-rules/`` and sync uses them instead:

    shared.md          ~/.claude/CLAUDE.md, ~/.pi, ~/.gemini and opencode global instructions
    codex.md           ~/.codex/AGENTS.md (and secondary Codex homes)
    daemon-append.md   the Paseo daemon ``appendSystemPrompt``
    dispatch.md        not written anywhere: the user's own dispatch workflow (worktrees, review habits). The default
                       rules name it when it exists; an overlay names it with @@PERSONAL_DISPATCH@@

An overlay is used verbatim except for placeholders that depend on where this checkout and the user's home are:

    @@AGENTCOMPASS@@        the router command: `agentcompass` for the Windows installer or an installed package, otherwise
                            `python -X utf8 <checkout>/agentcompass` (same sub-commands, any working directory)
    @@ROUTER_HOOK_SCRIPT@@  what the gate hook runs: `<app>/cli/agentcompass.exe gate-hook` for the Windows installer,
                            otherwise the absolute path of setup/router_gate_hook.py
    @@HOME_POSIX@@          the user's home directory with forward slashes
    @@DISPATCH_RULES@@      absolute path of this install's skills/agent-compass/references/dispatch-rules.md
    @@SKILL_DIR@@           absolute path of this install's skills/agent-compass
    @@PERSONAL_DISPATCH@@   absolute path of ~/.agent-compass/host-rules/dispatch.md
    @@SHARED@@              codex.md / daemon-append.md only: the whole shared rule text (overlay, else the default),
                            so the common rules live in one file and the others hold only what differs
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "agent-compass" / "scripts"
for _entry in (REPO, SCRIPTS):
    if str(_entry) not in sys.path:
        sys.path.append(str(_entry))
try:
    from agentcompass import install as ac_install  # noqa: E402
except ImportError:  # a bare copy of setup/ without the package
    ac_install = None
import state_upgrade  # noqa: E402


def agentcompass_command() -> str:
    """The one way agents call the router: `agentcompass` when installed (Windows installer or package), else the checkout's package directory."""
    if ac_install is not None and (ac_install.frozen() or ac_install.shape(__file__) == "wheel"):
        return "agentcompass"
    if ac_install is None and "site-packages" in Path(__file__).resolve().parts:
        return "agentcompass"
    return f"python -X utf8 {(REPO / 'agentcompass').as_posix()}"


def router_hook_reference() -> str:
    """@@ROUTER_HOOK_SCRIPT@@: the installer's exe-based hook command, else the hook script's path."""
    script = Path(__file__).resolve().with_name("router_gate_hook.py")
    if ac_install is not None and ac_install.frozen():
        return ac_install.gate_hook_command(script)
    return script.as_posix()


ROUTER_HOOK_SCRIPT = router_hook_reference()

OVERLAY_FILES = {"shared": "shared.md", "codex": "codex.md", "daemon-append": "daemon-append.md"}

# The ownership rule has one copy: the first paragraph of the skill's "Execution ownership" section. The rules written
# to every host quote it from there.
OWNERSHIP_RULE = (REPO / "skills/agent-compass/SKILL.md").read_text(encoding="utf-8").split(
    "## Execution ownership\n", 1
)[1].split("\n## ", 1)[0].strip().split("\n\n", 1)[0]

LARGE_DATA_POLICY = """For large CSV/JSON/tables/logs, filter and summarize inside the tool call before replying. Keep full research on disk (`--output <path>` for Gemini Web Task/Dot; never `--local-only` for output/`_tmp/`) and report paths; never silently truncate source data.
"""

SKILL_DIR = (REPO / "skills" / "agent-compass").as_posix()
DISPATCH_RULES = f"{SKILL_DIR}/references/dispatch-rules.md"
# Optional personal dispatch workflow; never copied into a host file, only named by the rules that point to it.
PERSONAL_DISPATCH_FILE = "dispatch.md"

# The installed block is a pointer: the dispatch procedure lives in the skill's docs, read only when dispatching. The
# docs path names this install's own copy of the skill, so the pointer and the docs it names always ship together.
DEFAULT_SHARED = """# Agent routing rules (AgentCompass)

Cross-project delegation rules. Project facts and business rules belong in each repo's AGENTS.md / CLAUDE.md.

## 1. Background processes

1. A command timeout only returns output to you; clean up any still-running child process once you have enough output.
2. Before ending a turn, every long task you started is finished, killed, or handed to the user with PID and purpose.

## 2. Delegation goes through AgentCompass

1. """ + OWNERSHIP_RULE + """ Delegated workers (`AGENTCOMPASS_WORKER=1` or `Parent session agent ID:`) do not delegate again. Send follow-up work back to the worker holding its context (dispatch rules §3).
2. Dispatch only via `@@AGENTCOMPASS@@ roll --task "<assignment>"` (or `--brief <file>`, one per independent task). Never call `create_agent`, `Agent`/`Task`, `spawn_agent`, or `invoke_subagent` directly (Claude Code's `web-fetch`, `statusline-setup`, `claude-code-guide` are tool use; `Explore`/`Plan`/`general-purpose` and all Codex/Antigravity agents are dispatches).
3. Follow the result's `status` and `next_action` (if awaiting notification, end your turn; never poll). Never pick model or effort yourself.
4. For single-repo Git edits/reviews (including uncommitted changes), pass `--workspace <dir>`; for read-only multi-repo Git reviews, also pass `--ref-workspace <dir>` (read-only only — never for write tasks). Never add `--local-only` for ordinary Git work or `--output`/`_tmp/` (use `--local-only` only for host-bound dependencies or material that must not leave this machine).
5. Before dispatching, load `agent-compass` and read `@@DISPATCH_RULES@@`. A worker messages its parent directly (never a UI question tool) and follows its brief's reporting contract.
@@PERSONAL_DISPATCH_LINE@@

## 3. Large files, tables and logs

""" + LARGE_DATA_POLICY

DEFAULT_CODEX = DEFAULT_SHARED

DEFAULT_DAEMON_APPEND = (
    "AgentCompass: delegate independent work when delegating pays for handoff, else do it yourself; delegated workers (AGENTCOMPASS_WORKER=1 or Parent session agent ID) do not delegate again. "
    "Dispatch only via `@@AGENTCOMPASS@@ roll --task \"<assignment>\"` — never create_agent/Agent/spawn_agent/invoke_subagent (Claude Code web-fetch/statusline-setup/claude-code-guide are tool use). "
    "Do exactly next_action (never poll; never pick model/effort). "
    "Use --output <path> for reports, --workspace <dir> for single-repo Git edits/reviews (incl. uncommitted), and --ref-workspace <dir> for read-only multi-repo reviews; never add --local-only for Git work or --output/_tmp/ (only for host-bound deps or non-exportable material). "
    "Read @@DISPATCH_RULES@@ before dispatching.@@PERSONAL_DISPATCH_SENTENCE@@ "
    "Workers message parents directly (no UI question tools) per brief contract."
)


def personal_dispatch_path(home: Path) -> Path:
    return overlay_dir(home) / PERSONAL_DISPATCH_FILE


def _personal_dispatch_lines(home: Path) -> tuple[str, str]:
    """(numbered list line, sentence) naming the user's dispatch workflow file, or empty strings when there is none."""
    path = personal_dispatch_path(home)
    try:
        present = path.is_file() and bool(path.read_bytes().strip())
    except OSError:
        present = False
    if not present:
        return "", ""
    return (f"6. Before dispatching, also read `{path.as_posix()}` (your own dispatch workflow).\n",
            f" Also read {path.as_posix()} before dispatching.")


def overlay_dir(home: Path) -> Path:
    return home / ".agent-compass" / "host-rules"


def render(text: str, home: Path) -> str:
    return (
        text.replace("@@AGENTCOMPASS@@", agentcompass_command())
        .replace("@@ROUTER_HOOK_SCRIPT@@", ROUTER_HOOK_SCRIPT)
        .replace("@@HOME_POSIX@@", home.as_posix())
        .replace("@@REPO@@", REPO.as_posix())
        .replace("@@DISPATCH_RULES@@", DISPATCH_RULES)
        .replace("@@SKILL_DIR@@", SKILL_DIR)
        .replace("@@PERSONAL_DISPATCH@@", personal_dispatch_path(home).as_posix())
    )


def load(kind: str, home: Path) -> tuple[str, str]:
    """Return ``(rendered_text, source)`` where source is ``overlay`` or ``default``."""
    path = overlay_dir(home) / OVERLAY_FILES[kind]
    raw = state_upgrade.read_host_rule_file(path) if path.exists() else None
    if raw is not None and raw.strip():
        if kind != "shared" and "@@SHARED@@" in raw:
            shared = load("shared", home)[0]
            raw = raw.replace("@@SHARED@@", shared.strip("\n"))
        return render(raw, home), "overlay"
    default = {"shared": DEFAULT_SHARED, "codex": DEFAULT_CODEX, "daemon-append": DEFAULT_DAEMON_APPEND}[kind]
    line, sentence = _personal_dispatch_lines(home)
    default = default.replace("@@PERSONAL_DISPATCH_LINE@@\n", line).replace("@@PERSONAL_DISPATCH_SENTENCE@@", sentence)
    return render(default, home), "default"
