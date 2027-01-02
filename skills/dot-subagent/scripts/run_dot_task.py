"""Send one text task to the local Dot and print its reply. Never print credentials."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import return_change
import unpack_files

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_PENDING = 3

TASK_INSTRUCTIONS = (
    "This task is a chat completion request. payload.messages is the conversation, oldest "
    "first; each entry has a role and text content. Write the next assistant reply, honoring "
    "any system messages. Complete the task with the result "
    '{"content": "<your reply>"}. Reply with the answer only, without mentioning this task.'
)

FILE_RETURN_CONTRACT = """

## File Return Format (Required for Modified or Created Files)
For every file you create or modify, emit the complete file in your reply using this exact block format (compute the exact UTF-8 sha256 in Python first):

=== FILE: <relative/path> sha256=<64 lowercase hex> ===
<full file content>
=== END FILE ===
"""


def client_path() -> Path:
    return Path.home() / ".dot2api" / "client.json"


def load_config() -> dict:
    env_url = os.environ.get("DOT2API_BASE_URL", "").strip()
    env_key = os.environ.get("DOT2API_API_KEY", "").strip()
    if env_url or env_key:
        if not env_url or not env_key:
            raise RuntimeError("Set both DOT2API_BASE_URL and DOT2API_API_KEY, or neither.")
        file_config = {}
    else:
        path = client_path()
        if not path.is_file():
            raise RuntimeError(f"Missing {path}. Deploy dot2api before dispatching.")
        file_config = json.loads(path.read_text(encoding="utf-8"))
        env_url = str(file_config.get("base_url", "")).rstrip("/")
        env_key = str(file_config.get("api_key", ""))
    if not env_url or not env_key:
        raise RuntimeError("Dot client config needs base_url and api_key.")
    return {
        "base_url": env_url.rstrip("/"),
        "api_key": env_key,
        "queue": str(file_config.get("queue", "dot")),
        "completion_timeout": int(file_config.get("completion_timeout", 900)),
        "task_ttl": int(file_config.get("task_ttl", 7200)),
    }


class DotUnavailable(Exception):
    """The Dot service cannot be used now; the message is the one sentence a caller reads, with what to do."""


NOT_RUNNING = ("The Dot service is not running on this machine. Start Dot2API from the AgentCompass tray "
               "(Hosted Services); the tray starts it at sign-in and repairs its environment itself.")
REJECTED = ("The Dot service rejected the credential (expired or revoked). The AgentCompass tray renews it "
            "while it runs; open it, or run the tray's Dot2API restart, then try again.")


def request(config: dict, method: str, path: str, body: dict | None, timeout: float):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        config["base_url"] + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {config['api_key']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise DotUnavailable(REJECTED) from None
        return exc.code, exc.read()
    except (urllib.error.URLError, ConnectionError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (ConnectionError, OSError)) and not isinstance(reason, TimeoutError):
            raise DotUnavailable(NOT_RUNNING) from None
        raise


def reply_text(result) -> str:
    if isinstance(result, dict):
        for key in ("content", "text", "output"):
            if isinstance(result.get(key), str):
                return result[key]
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False)


def parse_sse(payload: bytes) -> tuple[str, str | None, str | None]:
    """Return reply text, task id, and a terminal error message."""
    text: list[str] = []
    task_id = None
    error = None
    for raw in payload.decode("utf-8", "replace").splitlines():
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if isinstance(event.get("id"), str):
            task_id = event["id"]
        err = event.get("error")
        if isinstance(err, dict) and "choices" not in event:
            error = str(err.get("message") or "Dot request failed")
            if isinstance(err.get("task_id"), str):
                task_id = err["task_id"]
            continue
        choices = event.get("choices")
        if isinstance(choices, list) and choices:
            delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                text.append(delta["content"])
    return "".join(text), task_id, error


class ReadLimited(RuntimeError):
    """Dot2API refused a task read for its rate limit (HTTP 429): the task is not failed, read it again later."""


READ_LIMITED = "Dot limits how often a task is read (HTTP 429); the task is still open, read this task id later."


def task_view(config: dict, task_id: str) -> dict:
    status, raw = request(config, "GET", f"/v1/tasks/{task_id}", None, 30)
    if status == 429:
        raise ReadLimited(READ_LIMITED)
    if status != 200:
        raise RuntimeError(f"Reading task failed with HTTP {status}")
    body = json.loads(raw.decode())
    task = body.get("task")
    if not isinstance(task, dict):
        raise RuntimeError("Task response has no task")
    return task


def seconds(value) -> float | None:
    """Epoch seconds from a number or an ISO-8601 string; None when it is neither."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def describe(task: dict, now: float | None = None) -> str:
    """One line: status, attempts and ages. A running task has no heartbeat, so its age is the only hint."""
    now = time.time() if now is None else now
    parts = [f"status={task.get('status')}", f"attempts={task.get('attempts')}/{task.get('max_attempts')}"]
    for label, key in (("age", "created_at"), ("idle", "updated_at")):
        moment = seconds(task.get(key))
        if moment is not None:
            parts.append(f"{label}={int(now - moment)}s")
    return " ".join(parts)


def pack_context_files(files: list[str] | None, base_dir: str | Path | None = None) -> str:
    """Format local files as === FILE: <rel_path> sha256=<hex> === blocks for the prompt."""
    if not files:
        return ""
    root = Path(base_dir).resolve() if base_dir else Path.cwd().resolve()
    sections = ["\n\n## Input Files\n"]
    for item in files:
        path = Path(item)
        full = path.resolve() if path.is_absolute() else (root / path).resolve()
        if not full.is_file():
            raise FileNotFoundError(f"Input file not found: {item}")
        try:
            rel = full.relative_to(root).as_posix()
        except ValueError:
            rel = full.name
        content = full.read_text(encoding="utf-8").replace("\r\n", "\n")
        if not content.endswith("\n"):
            content += "\n"
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        sections.append(f"=== FILE: {rel} sha256={digest} ===\n{content}=== END FILE ===\n")
    return "\n".join(sections)


def augment_prompt_with_files(
    prompt: str,
    files: list[str] | None = None,
    base_dir: str | Path | None = None,
    expect_files: bool = False,
) -> str:
    out = prompt
    packed = pack_context_files(files, base_dir=base_dir)
    if packed:
        out = out.rstrip() + packed
    if expect_files and "=== FILE:" not in prompt:
        out = out.rstrip() + "\n" + FILE_RETURN_CONTRACT
    return out


def _atomic_write_output(output: str | Path, message: str) -> dict:
    """Atomically write `message` as UTF-8 (LF) to `output` via AgentCompass's validated writer.

    Refuses to fall back to an unvalidated write if `host_placement` cannot be imported.
    """
    compass_scripts = str(Path(__file__).resolve().parents[2] / "agent-compass" / "scripts")
    if compass_scripts not in sys.path:
        sys.path.insert(0, compass_scripts)
    try:
        import host_placement
    except ImportError as exc:
        raise RuntimeError(
            f"AgentCompass host_placement.atomic_write_output is unavailable ({exc}); refusing unvalidated --output write."
        ) from exc
    return host_placement.atomic_write_output(output, message)


def handle_completed_reply(
    message: str,
    output: str | Path | None = None,
    unpack_to: str | Path | None = None,
    apply_to: str | Path | None = None,
    apply_manifest: str | Path | None = None,
    task_id: str | None = None,
    output_meta: dict | None = None,
) -> int:
    if apply_manifest:
        apply_outcome: dict = {}
        rc = apply_workspace_reply(message, Path(apply_manifest), task_id, outcome=apply_outcome)
        if isinstance(output_meta, dict) and apply_outcome:
            output_meta.update(apply_outcome)
        if rc != EXIT_OK:
            return rc  # reply.md is diagnostic only; never publish a refused or blocked reply to --output.
    output_failed = False
    if output:
        try:
            written = _atomic_write_output(output, message)
            print(f"output_written path={written['output_path']} bytes={written['bytes_written']}", file=sys.stderr)
            if isinstance(output_meta, dict):
                output_meta.update(
                    output_path=written["output_path"],
                    output_bytes=written["bytes_written"],
                    output_written=True,
                )
        except (OSError, ValueError, RuntimeError) as exc:
            err = f"{type(exc).__name__}: {exc}"
            print(f"ERROR: failed to write --output {output}: {err}", file=sys.stderr)
            if isinstance(output_meta, dict):
                output_meta.update(
                    output_path=str(output),
                    output_written=False,
                    output_error=err,
                )
            output_failed = True
    if apply_manifest:
        return EXIT_FAILED if output_failed else EXIT_OK
    if unpack_to:
        results = unpack_files.unpack(message, unpack_to, keep_unverified=False, allow_existing=False)
        for name, st in results:
            print(f"unpacked {name}: {st}", file=sys.stderr)
        if not results or not all(st == "ok" for _, st in results):
            print("ERROR: failed to unpack all verified file blocks", file=sys.stderr)
            return EXIT_FAILED
    if apply_to:
        results = unpack_files.unpack(message, apply_to, keep_unverified=True, allow_existing=True)
        for name, st in results:
            print(f"applied {name}: {st}", file=sys.stderr)
        if not results:
            print("ERROR: reply contained no === FILE: ... === blocks to apply", file=sys.stderr)
            return EXIT_FAILED
    return EXIT_FAILED if output_failed else EXIT_OK


# The line an import runner reports the tree it computed on (agent-compass workspace_transfer.import_lines).
TRANSFER_TREE = re.compile(r"TRANSFER TREE ([0-9a-f]{40})", re.IGNORECASE)

# An explicit remote worker refusal to proceed due to missing prerequisites (worker-communication.md).
# Anchored to the first non-empty line (after any leading standalone tree line) and closed by end of line or
# punctuation, so ordinary reports whose heading or prose merely mention `BLOCKED / needs_input` never count as a
# refusal and never bypass transfer tree verification.
_BLOCKED_NEEDS_INPUT_LINE = re.compile(
    r"^(?:#{1,6}\s+)?(?:status\s*:\s*)?(?:\*\*|__|[*_`])?BLOCKED\s*/\s*needs_input"
    r"(?:\*\*|__|[*_`])?\s*(?:$|[:：—–\-.,;!?)）\]】(（，、])",
    re.IGNORECASE,
)
# A standalone line reporting the git tree (`TRANSFER TREE <id>` for import, `tree <id>` for archive).
_LEADING_TREE_LINE = re.compile(r"(?:TRANSFER\s+TREE|tree)\s*:?\s*([0-9a-f]{40})", re.IGNORECASE)


def _standalone_tree_ids(message: str) -> list[str]:
    return [m.group(1).lower() for m in (
        _LEADING_TREE_LINE.fullmatch(line.strip().strip("`").strip())
        for line in (message or "").lstrip("\ufeff").splitlines()
    ) if m]


def _is_transient_io_error(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and (
        exc.errno in (errno.EAGAIN, errno.EBUSY, errno.EINTR, errno.ETIMEDOUT, errno.EIO)
        or getattr(exc, "winerror", None) in (32, 33)
    )


def is_blocked_needs_input_reply(message: str, tree: str | None = None) -> bool:
    """True only when the reply's first non-empty line, skipping leading standalone tree lines, is an explicit
    `BLOCKED / needs_input` declaration. Any standalone tree line naming another tree than `tree` (the pushed one,
    compared case-insensitively) is work on other files, never a refusal."""
    expected = tree.lower() if isinstance(tree, str) else None
    if expected and any(t != expected for t in _standalone_tree_ids(message)):
        return False
    for raw in (message or "").lstrip("\ufeff").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _LEADING_TREE_LINE.fullmatch(line.strip("`").strip()):
            continue
        return bool(_BLOCKED_NEEDS_INPUT_LINE.match(line))
    return False


def apply_workspace_reply(message: str, manifest_path: Path, task_id: str | None = None,
                          dispatch_mode: str = "dot", *, outcome: dict | None = None) -> int:
    """The return of work on a copy of a workspace (roll --workspace on a remote route): keep the reply beside the
    manifest, write each returned file the manifest admits (unpack_files.apply) and say what became of every one, and
    say where the work was verified. A reply to a transfer that does not report the manifest's git tree is not taken
    (exit 1, nothing written). When a remote worker explicitly declares
    `BLOCKED / needs_input` on its first non-empty line (after any leading tree line, and without reporting any
    mismatched standalone `TRANSFER TREE` or `tree` line anywhere in the reply, compared case-insensitively), it is
    recorded as `blocked_needs_input` in `outcome` instead of `apply_failed`
    while still exiting 1 and publishing nothing to `--output` or the workspace. Files are written only while the
    task holds the workspace in the dispatch registry, or
    after taking it again by the writer rule (dispatch_registry.hold_external_workspace): with another writer there,
    or a registry that cannot say, nothing is written and the reply is kept. Exit 1 when a returned file was not
    written. `dispatch_mode` is the remote route the task ran on (agent-compass's gemini_task passes its own)."""
    saved = manifest_path.with_name("reply.md")

    writes = False

    def _set_outcome(status: str, *, recoverable: bool = False) -> None:
        if isinstance(outcome, dict):
            outcome.update(delivery_status=status, reply_path=str(saved),
                           writes=writes, recoverable=recoverable)

    try:
        raw = manifest_path.read_text(encoding="utf-8")
        saved.write_text(message, encoding="utf-8", newline="\n")
        manifest = json.loads(raw)
        if not isinstance(manifest, dict) or not manifest.get("root"):
            raise ValueError("missing workspace root")
        writes = bool(manifest.get("apply"))
        if "transfer" in manifest and not isinstance(manifest["transfer"], dict):
            raise ValueError("invalid transfer record")
    except (OSError, ValueError) as exc:
        print(f"ERROR: could not save the reply or read its workspace manifest: {exc}", file=sys.stderr)
        _set_outcome("apply_failed")
        return EXIT_FAILED
    tree = (manifest.get("transfer") or {}).get("tree")
    if ("transfer" in manifest or manifest.get("mode") == "transfer") and (
            not isinstance(tree, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", tree)):
        # Both archive and import require a complete object id before checking what the runner reported.
        print("ERROR: the manifest names a transfer but no valid git tree of what was pushed, so the reply cannot be shown to "
              "be work on the files that left this machine and it is not taken"
              + ("; nothing was written" if manifest.get("apply") else "") + f". The reply is kept at {saved}",
              file=sys.stderr)
        _set_outcome("apply_failed")
        return EXIT_FAILED
    expected_tree = tree.lower() if isinstance(tree, str) else None
    blocked_header = is_blocked_needs_input_reply(message)
    blocked_reply = blocked_header and is_blocked_needs_input_reply(message, tree if isinstance(tree, str) else None)

    def _blocked_outcome(before: str = "") -> int:
        if writes:
            print(f"BLOCKED / needs_input: remote worker refused or reported missing prerequisites{before}; "
                  f"nothing was written to workspace {manifest['root']}. The reply is kept at {saved}",
                  file=sys.stderr)
        else:
            print(f"BLOCKED / needs_input: read-only remote worker reported missing prerequisites{before}. "
                  f"No --output was written; the reply is kept at {saved}", file=sys.stderr)
        _set_outcome("blocked_needs_input")
        return EXIT_FAILED

    if tree and blocked_header and not blocked_reply:
        mismatched_trees = [t for t in _standalone_tree_ids(message) if t != expected_tree]
        print(f"ERROR: the reply reports mismatched git tree line(s) ({', '.join(s[:12] for s in mismatched_trees)}) "
              f"where the pushed tree {tree} is expected, so it is not shown to be work on the files of commit "
              f"{manifest.get('commit')} that left this machine and it is not taken"
              + ("; nothing was written" if manifest.get("apply") else "")
              + f". The reply is kept at {saved}", file=sys.stderr)
        _set_outcome("apply_failed")
        return EXIT_FAILED
    if tree and (manifest.get("transfer") or {}).get("form") == "import":
        # The import runner is never told the tree: it computes it from the files it received and reports it on one
        # line. Exactly one such line, equal to the pushed tree, is a hash it computed of the files it held, equal to
        # what left this machine (not a proof of what it ran); none, several, or the id elsewhere in the text is not
        # taken.
        said = [m.group(1).lower() for m in (
            TRANSFER_TREE.fullmatch(line.strip().strip("`").strip())
            for line in (message or "").lstrip("\ufeff").splitlines()
        ) if m]
        if said != [expected_tree]:
            if blocked_reply and not said:
                return _blocked_outcome(f" before unpacking commit {manifest.get('commit')}")
            print(f"ERROR: the reply reports {len(said)} `TRANSFER TREE` line(s)"
                  + (f" ({', '.join(s[:12] for s in said)})" if said else "")
                  + f" where exactly one equal to the pushed tree {tree} is taken, so it is not shown to be work on "
                  f"the files of commit {manifest.get('commit')} that left this machine and it is not taken"
                  + ("; nothing was written" if manifest.get("apply") else "") + f". The reply is kept at {saved}",
                  file=sys.stderr)
            _set_outcome("apply_failed")
            return EXIT_FAILED
    elif tree and expected_tree not in message.lower():
        # The runner was told to unpack the transfer and report its git tree: a reply without it is not shown to be
        # work on the files that left this machine (a part fetched wrong, or another commit).
        if blocked_reply:
            return _blocked_outcome(f" before unpacking commit {manifest.get('commit')}")
        print(f"ERROR: the reply does not report git tree {tree}, so it is not shown to be work on the files of commit "
              f"{manifest.get('commit')} that left this machine and it is not taken"
              + ("; nothing was written" if manifest.get("apply") else "")
              + f". The reply is kept at {saved}", file=sys.stderr)
        _set_outcome("apply_failed")
        return EXIT_FAILED
    if blocked_reply:
        return _blocked_outcome()
    registry = claim = db = None
    if manifest.get("apply"):
        try:
            registry, db = _registry()
            claim = registry.hold_external_workspace(dispatch_mode, task_id, manifest["root"], path=db)
        except Exception as exc:
            holders = getattr(exc, "holders", None)
            why = ("another writer has it now (" + "; ".join(
                f"{h.get('state')} dispatch {h.get('dispatch_id')}" for h in holders) + ")" if holders
                else f"the dispatch registry could not say who holds it ({type(exc).__name__})")
            print(f"returned files NOT written: this task no longer holds workspace {manifest['root']}, and it could "
                  f"not be taken again: {why}. Nothing was written; the reply, with every returned file, is kept at "
                  f"{saved}", file=sys.stderr)
            # A busy registry or workspace may become available without changing the reply. A malformed registry,
            # missing code or permission refusal is not a reason to keep collecting the same reply.
            sqlite_code = getattr(exc, "sqlite_errorcode", None)
            sqlite_msg = str(exc).lower() if sqlite_code is None else ""
            sqlite_busy = isinstance(exc, sqlite3.OperationalError) and (
                (sqlite_code is not None and sqlite_code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                                                                   sqlite3.SQLITE_IOERR))
                or (sqlite_code is None and (
                    sqlite_msg in ("database is locked", "database is busy", "database table is locked")
                    or sqlite_msg.startswith("database table is locked:"))))
            transient_io = _is_transient_io_error(exc)
            _set_outcome("apply_failed", recoverable=bool(holders) or sqlite_busy or transient_io)
            return EXIT_FAILED
    returned = bool((manifest.get("transfer") or {}).get("returns")) and manifest.get("apply")
    try:
        # Work that went through the transfer repository and changes the workspace returns as one patch on the
        # return branch (return_change); any other returns its files as blocks in the reply.
        if returned:
            results = return_change.collect(message, manifest, manifest_path.parent)
        elif manifest.get("apply") and return_change.has_inline(message):
            results = return_change.collect_inline(message, manifest)
        else:
            results = unpack_files.apply(message, manifest)
    except return_change.Refused as exc:
        print(f"ERROR: nothing was written: {exc}. The reply is kept at {saved}"
              + ("; the next run of this command reads the returned change again" if isinstance(exc, return_change.NotFetched)
                 else ""), file=sys.stderr)
        _set_outcome("apply_failed", recoverable=isinstance(exc, return_change.NotFetched))
        return EXIT_FAILED
    except subprocess.SubprocessError as exc:
        print(f"ERROR: nothing was written: {type(exc).__name__}: {exc}. The reply is kept at {saved}", file=sys.stderr)
        _set_outcome("apply_failed", recoverable=isinstance(exc, subprocess.TimeoutExpired))
        return EXIT_FAILED
    except OSError as exc:
        # Each file is written by itself and says its own failure (return_change.write); this is a failure before
        # any file was written (the reply's change could not be saved or checked here).
        print(f"ERROR: nothing was written: {type(exc).__name__}: {exc}. The reply is kept at {saved}", file=sys.stderr)
        _set_outcome("apply_failed", recoverable=_is_transient_io_error(exc))
        return EXIT_FAILED
    finally:
        if claim:
            registry.release_external_claim(claim, path=db)
    for name, state, *why in results:
        print(f"returned {name}: {unpack_files.APPLY_SAYS[state]}" + "".join(f" ({w})" for w in why), file=sys.stderr)
    if manifest.get("apply") and not results:
        print("returned no files: nothing was written into the workspace", file=sys.stderr)
    said = [line.strip() for line in message.splitlines() if line.strip().lower().startswith("verified on:")]
    where = said[-1].split(":", 1)[1].strip() if said else ""
    declared = manifest.get("runs_on") or "not declared"
    print(f"verified on: {where} (as the reply says)" if where else
          f"verified on: the reply does not say; the runner is declared as {declared}", file=sys.stderr)
    print(f"not verified on this machine; workspace {manifest['root']}; reply saved to {saved}", file=sys.stderr)
    held = [name for name, state, *_ in results if state not in ("ok", "removed", "same") and manifest.get("apply")]
    if held:
        print(f"ERROR: {len(held)} returned file(s) were not written: {', '.join(held)}", file=sys.stderr)
        _set_outcome("apply_failed")
        return EXIT_FAILED
    _set_outcome("completed")
    return EXIT_OK


def submit_task_api(
    config: dict,
    messages: list[dict],
    idempotency_key: str | None = None,
) -> tuple[int, str | None, bytes]:
    """Create a task directly via POST /v1/tasks so client timeout/disconnect never cancels the task."""
    body: dict = {
        "queue": config.get("queue", "dot"),
        "instructions": TASK_INSTRUCTIONS,
        "payload": {"model": "dot", "messages": messages},
        "ttl_seconds": int(config.get("task_ttl", 7200)),
    }
    # dot2api requires idempotency_key on POST /v1/tasks (models.Submit); a fresh one per submission.
    body["idempotency_key"] = idempotency_key or f"task-{os.urandom(12).hex()}"
    status, raw = request(config, "POST", "/v1/tasks", body, 30)
    if status in (200, 201):
        try:
            parsed = json.loads(raw.decode() or "{}")
        except json.JSONDecodeError:
            parsed = {}
        task = parsed.get("task") if isinstance(parsed, dict) else None
        if isinstance(task, dict) and isinstance(task.get("id"), str):
            return status, task["id"], raw
    return status, None, raw


AUTO_WAKE_CHECK_INTERVAL = 60.0


def _tray_running() -> bool:
    if os.name != "nt":
        return False
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenMutexW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel.OpenMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenMutexW(0x00100000, False, "Local\\AgentCompassTray")
    if handle:
        kernel.CloseHandle(handle)
        return True
    return False


def _dot2api_plugin_disabled() -> bool:
    path = Path.home() / ".agent-compass" / "plugins.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    entry = (data.get("plugins") or {}).get("dot2api") if isinstance(data, dict) else None
    return isinstance(entry, dict) and entry.get("enabled") is False


def _auto_wake_command() -> list[str] | None:
    if getattr(sys, "frozen", False):
        tray_exe = Path(sys.executable).resolve().parents[1] / "AgentCompass.exe"
        return [str(tray_exe), "--run-component", "dot_reconnect"] if tray_exe.is_file() else None
    script = Path(__file__).resolve().parents[3] / "tray" / "dot_reconnect.py"
    return [sys.executable, "-X", "utf8", str(script)] if script.is_file() else None


def _url_port(url: str) -> int | None:
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.port is not None:
            return parsed.port
    except ValueError:
        return None
    if parsed.scheme == "https":
        return 443
    if parsed.scheme == "http":
        return 80
    return None


def _is_local_dot2api_service(config: dict, home: Path, db: Path, dot_health) -> bool:
    base_url = config.get("base_url")
    if not dot_health.is_local_service(base_url):
        return False
    port = _url_port(str(base_url))
    if port is None:
        return False
    allowed_ports: set[int] = set()
    client_path = home / ".dot2api" / "client.json"
    try:
        client = json.loads(client_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        client = {}
    client_base = client.get("base_url") if isinstance(client, dict) else None
    if isinstance(client_base, str) and dot_health.is_local_service(client_base):
        client_port = _url_port(client_base)
        if client_port is not None:
            allowed_ports.add(client_port)
    try:
        repo_root = str(Path(__file__).resolve().parents[3])
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from agentcompass import ports as ac_ports

        allowed_ports.add(ac_ports.get("dot2api", home=home))
    except Exception:
        allowed_ports.add(8788)
    if port not in allowed_ports:
        return False
    api_key = config.get("api_key")
    if isinstance(api_key, str) and api_key.strip() and db.is_file():
        try:
            row = dot_health.token_row(db, api_key.strip())
        except Exception:
            return False
        if row is None or row[1]:
            return False
    return True


def _maybe_trigger_local_auto_wake(config: dict, now: float | None = None) -> subprocess.Popen | None:
    compass_scripts = str(Path(__file__).resolve().parents[2] / "agent-compass" / "scripts")
    if compass_scripts not in sys.path:
        sys.path.insert(0, compass_scripts)
    try:
        import dot_health
    except ImportError:
        return None
    home = Path.home()
    db = home / ".dot2api/data/dot2api.sqlite3"
    if not _is_local_dot2api_service(config, home, db, dot_health):
        return None
    if _tray_running() or _dot2api_plugin_disabled():
        return None
    check_now = time.time() if now is None else now
    activity = dot_health.queue_activity(db, now=check_now, home=home)
    reason = dot_health.wake_reason(activity, check_now)
    if not reason:
        return None
    cmd = _auto_wake_command()
    if not cmd:
        return None
    popen_kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    print(f"auto_wake triggered ({reason})", file=sys.stderr)
    return proc


def wait_task(config: dict, task_id: str, deadline: float) -> tuple[int, str]:
    limited = 0
    last_wake_check = 0.0
    wake_proc: subprocess.Popen | None = None
    while True:
        try:
            task = task_view(config, task_id)
        except ReadLimited:
            # A rate-limited read says nothing about the task: wait longer each time, within the caller's wait.
            limited += 1
            if time.monotonic() >= deadline:
                print(f"task_id={task_id}", file=sys.stderr)
                print("OPEN read rate-limited", file=sys.stderr)
                return EXIT_PENDING, READ_LIMITED
            time.sleep(max(0.0, min(2.0 * 2 ** limited, 60.0, deadline - time.monotonic())))
            continue
        limited = 0
        status = task.get("status")
        if status == "completed":
            return EXIT_OK, reply_text(task.get("result"))
        if status not in ("queued", "running"):
            _record_observed_task(task_id, status)
            print(f"task_id={task_id}", file=sys.stderr)
            print(f"FAILED {describe(task)}", file=sys.stderr)
            return EXIT_FAILED, str(task.get("error") or f"Dot task {status}")
        if time.monotonic() >= deadline:
            _record_observed_task(task_id, status)
            print(f"task_id={task_id}", file=sys.stderr)
            print(f"OPEN {describe(task)}", file=sys.stderr)
            return EXIT_PENDING, "Dot has not finished; read this task id later (run --task-id, or status --task-id)."
        if status == "queued" and (last_wake_check == 0.0 or time.monotonic() - last_wake_check >= AUTO_WAKE_CHECK_INTERVAL):
            if wake_proc is not None and wake_proc.poll() is not None:
                wake_proc = None
            if wake_proc is None:
                last_wake_check = time.monotonic()
                try:
                    wake_proc = _maybe_trigger_local_auto_wake(config)
                except Exception:
                    pass
        time.sleep(2)


def doctor(config: dict) -> int:
    try:
        with urllib.request.urlopen(config["base_url"] + "/readyz", timeout=5) as response:
            ready = response.status == 200
    except (OSError, urllib.error.URLError):
        print("status: failed")
        print(f"base_url: {config['base_url']}")
        print("ready: false")
        return EXIT_FAILED
    try:
        status, raw = request(config, "GET", "/v1/models", None, 15)
    except DotUnavailable as exc:
        status, raw = 401, b""
        print(str(exc), file=sys.stderr)
    model = ""
    if status == 200:
        body = json.loads(raw.decode())
        data = body.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            model = str(data[0].get("id", ""))
    print("status: ok" if ready and status == 200 else "status: failed")
    print(f"base_url: {config['base_url']}")
    print(f"ready: {str(ready).lower()}")
    print(f"auth: {'accepted' if status == 200 else 'rejected'}")
    if model:
        print(f"model: {model}")
    return EXIT_OK if ready and status == 200 else EXIT_FAILED


def _registry():
    """(AgentCompass's dispatch registry module, its database): where a roll recorded this task and the workspace it
    writes into."""
    db = Path(os.environ.get("ROUTER_DISPATCH_DB") or Path.home() / ".agent-compass/dispatch.sqlite3")
    compass_scripts = str(Path(__file__).resolve().parents[2] / "agent-compass" / "scripts")
    if compass_scripts not in sys.path:
        sys.path.insert(0, compass_scripts)
    import dispatch_registry

    return dispatch_registry, db


def _record_completed_dispatch(task_id: str | None) -> None:
    if not task_id:
        return
    try:
        registry, db = _registry()
        if db.exists():
            registry.complete_external("dot", task_id, path=db)
    except Exception:
        pass


def _record_failed_dispatch(task_id: str | None, note: str) -> None:
    if not task_id:
        return
    try:
        registry, db = _registry()
        if db.exists():
            registry.settle_host_claim(f"dot:{task_id}", "failed", note, path=db)
    except Exception:
        pass


def _record_observed_task(task_id: str | None, status) -> None:
    """Tell the registry what was just seen of a task that is not completed: one still open keeps the hold it has on a
    workspace, any other state is a task that ended without a result and ends the hold."""
    if not task_id:
        return
    try:
        registry, db = _registry()
        if not db.exists():
            return
        if status in ("queued", "running"):
            registry.external_task_runs("dot", task_id, path=db)
        else:
            registry.settle_host_claim(f"dot:{task_id}", "failed", f"dot_task_{status}", path=db)
    except Exception:
        pass


def _transfer_collected(apply_manifest, completed=False) -> None:
    """The task of a workspace transfer was collected or seen failed: the branch roll pushed for it to the user's
    transfer repository is no longer read, so it is removed, and so is what the runner wrote back on the return branch
    once it was read (agent-compass transfer_repo.collected). A completed task whose returned change could not be read
    yet keeps it there for the next collection (or the sweep)."""
    try:
        manifest = json.loads(Path(apply_manifest).read_text(encoding="utf-8")) if apply_manifest else {}
        if manifest.get("transfer"):
            _registry()     # puts agent-compass's scripts on the path
            import transfer_repo

            keep = bool(completed and manifest["transfer"].get("returns") and not return_change.read(apply_manifest))
            transfer_repo.collected(manifest, keep_returns=keep)
    except Exception:
        pass


NOTICE_INLINE = 8000
NOTICE_SUMMARY = 1500
NOTICE_PREFIX = "agentcompass-dot-task:"


def _deliver_dot_notice(
    parent_id: str,
    task_id: str,
    status: str,
    message: str,
    *,
    title: str | None = None,
    output_meta: dict | None = None,
    result_file: str | Path | None = None,
    remote_status: str | None = None,
    delivery_status: str | None = None,
    recoverable: bool = False,
    send=None,
) -> dict:
    label = title or task_id
    lines = [f'[AgentCompass Dot] "{label}" (task_id={task_id}): status={status}']
    if remote_status and remote_status != status:
        lines.append(f"Remote status: {remote_status}; delivery status: {delivery_status or status}")
    meta = output_meta if isinstance(output_meta, dict) else {}
    if meta.get("output_path"):
        if meta.get("output_written"):
            lines.append(f"Output file: {meta['output_path']} ({meta.get('output_bytes', 0)} bytes, UTF-8 LF)")
        elif meta.get("output_error"):
            lines.append(f"Output write FAILED ({meta['output_path']}): {meta['output_error']}")
    if recoverable:
        lines.append("Next: task is still open or recoverable; run continuation_argv to resume waiting/collecting.")
    if status == "blocked_needs_input":
        if meta.get("reply_path"):
            lines.append(f"Blocked reply file: {meta['reply_path']}")
        if meta.get("writes"):
            lines.append("Next: remote worker reported BLOCKED / needs_input; nothing was written to the workspace. "
                         "Re-roll locally (--local-only) or supply missing prerequisites/authorization before retrying.")
        else:
            lines.append("Next: read-only remote worker reported BLOCKED / needs_input; no --output was written. "
                         "Supply the missing prerequisites or adjust the brief before rolling again.")
        if message:
            snippet = message[:NOTICE_SUMMARY]
            suffix = "\n..." if len(message) > NOTICE_SUMMARY else ""
            lines.append(f"\nBlocked reason (first {min(len(message), NOTICE_SUMMARY)} chars):\n{snippet}{suffix}")
    elif status == "completed":
        if len(message) <= NOTICE_INLINE and not meta.get("output_written"):
            lines.append(f"\nAnswer:\n{message}")
        elif message:
            snippet = message[:NOTICE_SUMMARY]
            suffix = "\n..." if len(message) > NOTICE_SUMMARY else ""
            lines.append(f"\nSummary (first {min(len(message), NOTICE_SUMMARY)} chars):\n{snippet}{suffix}")
    elif message:
        lines.append(f"Detail: {message[:NOTICE_SUMMARY]}")
    text = "\n".join(lines) + "\n"
    compass_scripts = str(Path(__file__).resolve().parents[2] / "agent-compass" / "scripts")
    if compass_scripts not in sys.path:
        sys.path.insert(0, compass_scripts)
    import dispatch_flow

    def save(notice: dict) -> None:
        if not result_file:
            return
        try:
            out_doc = {
                "task_id": task_id,
                "status": status,
                **({"remote_status": remote_status} if remote_status else {}),
                **({"delivery_status": delivery_status} if delivery_status else {}),
                **meta,
                "recoverable": recoverable,
                "notice": notice,
            }
            p = Path(result_file)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(out_doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
        except OSError:
            pass

    save({"sent": False, "sending": True})    # the send may wait more than an hour: the result is readable before
    receipt = dispatch_flow.deliver_notice(
        parent_id, text, f"{NOTICE_PREFIX}{task_id}:{status}:{delivery_status or ''}",
        dispatch_id=f"dot:{task_id}", send=send)
    save(receipt)
    return receipt


def _accept_reply(task_id, message, *, echo, **options):
    """Both `run` and `status` settle the local delivery, not just the remote task."""
    meta = {}
    rc = handle_completed_reply(message, task_id=task_id, output_meta=meta, **options)
    if rc == EXIT_OK:
        status = "completed"
        _record_completed_dispatch(task_id)
    else:
        status = ("output_write_failed" if meta.get("output_written") is False
                  else meta.get("delivery_status") or "apply_failed")
        _record_failed_dispatch(task_id, f"dot_{status}")
    if echo and not (options.get("apply_manifest") and status == "apply_failed"):
        print(message)
    return rc, status, meta


def _settle_completed_delivery(
    task_id: str,
    message: str,
    *,
    output: str | Path | None = None,
    unpack_to: str | Path | None = None,
    apply_to: str | Path | None = None,
    apply_manifest: str | Path | None = None,
    notify_parent: str | None = None,
    notify_title: str | None = None,
    notify_result: str | Path | None = None,
    echo: bool = False,
    send=None,
) -> int:
    rc, delivery_status, meta = _accept_reply(task_id, message, echo=echo, output=output, unpack_to=unpack_to,
                                               apply_to=apply_to, apply_manifest=apply_manifest)
    if apply_manifest and delivery_status == "apply_failed":
        message = (f"Reply not accepted in full; check stderr for details. "
                   f"Diagnostic path: {Path(apply_manifest).with_name('reply.md')}")
    _transfer_collected(apply_manifest, completed=True)
    if notify_parent:
        _deliver_dot_notice(
            notify_parent,
            task_id,
            delivery_status,
            message,
            title=notify_title,
            output_meta=meta,
            result_file=notify_result,
            remote_status="completed",
            delivery_status=delivery_status,
            recoverable=(rc != EXIT_OK and bool(meta.get("recoverable"))),
            send=send,
        )
    return rc


def status_command(
    config: dict,
    task_id: str,
    wait: float = 0.0,
    output: str | Path | None = None,
    unpack_to: str | Path | None = None,
    apply_to: str | Path | None = None,
    apply_manifest: str | Path | None = None,
    notify_parent: str | None = None,
    notify_title: str | None = None,
    notify_result: str | Path | None = None,
    send=None,
) -> int:
    """Read a task (or wait up to `wait` seconds if > 0): exit 0 completed, 3 still open, 1 failed."""
    output_meta: dict = {}
    if wait and wait > 0:
        try:
            code, message = wait_task(config, task_id, time.monotonic() + wait)
        except Exception as exc:  # noqa: BLE001 - watcher must report unexpected errors to parent
            err_msg = f"{type(exc).__name__}: {exc}"
            print(f"FAILED waiting for Dot task {task_id}: {err_msg}", file=sys.stderr)
            if notify_parent:
                _deliver_dot_notice(
                    notify_parent,
                    task_id,
                    "watcher_error",
                    err_msg,
                    title=notify_title,
                    output_meta=output_meta,
                    result_file=notify_result,
                    recoverable=True,
                    send=send,
                )
            return EXIT_FAILED
        if code == EXIT_OK:
            return _settle_completed_delivery(
                task_id,
                message,
                echo=not (output and notify_parent),
                output=output,
                unpack_to=unpack_to,
                apply_to=apply_to,
                apply_manifest=apply_manifest,
                notify_parent=notify_parent,
                notify_title=notify_title,
                notify_result=notify_result,
                send=send,
            )
        print(message, file=sys.stderr)
        if code == EXIT_FAILED:
            _transfer_collected(apply_manifest)
        if notify_parent:
            _deliver_dot_notice(
                notify_parent,
                task_id,
                "timeout_or_pending" if code == EXIT_PENDING else "failed",
                message,
                title=notify_title,
                output_meta=output_meta,
                result_file=notify_result,
                recoverable=(code == EXIT_PENDING),
                send=send,
            )
        return code
    try:
        task = task_view(config, task_id)
    except ReadLimited:
        print(f"task_id={task_id}")
        print("OPEN read rate-limited")
        print(READ_LIMITED)
        return EXIT_PENDING
    except Exception as exc:  # noqa: BLE001
        err_msg = f"{type(exc).__name__}: {exc}"
        print(f"FAILED reading Dot task {task_id}: {err_msg}", file=sys.stderr)
        if notify_parent:
            _deliver_dot_notice(
                notify_parent,
                task_id,
                "watcher_error",
                err_msg,
                title=notify_title,
                output_meta=output_meta,
                result_file=notify_result,
                recoverable=True,
                send=send,
            )
        return EXIT_FAILED
    print(f"task_id={task_id}")
    print(describe(task))
    state = task.get("status")
    if state == "completed":
        message = reply_text(task.get("result"))
        if output or unpack_to or apply_to or apply_manifest:
            return _settle_completed_delivery(
                task_id,
                message,
                output=output,
                unpack_to=unpack_to,
                apply_to=apply_to,
                apply_manifest=apply_manifest,
                notify_parent=notify_parent,
                notify_title=notify_title,
                notify_result=notify_result,
                send=send,
            )
        _record_completed_dispatch(task_id)
        if notify_parent:
            _deliver_dot_notice(
                notify_parent,
                task_id,
                "completed",
                message,
                title=notify_title,
                output_meta=output_meta,
                result_file=notify_result,
                remote_status="completed",
                delivery_status="completed",
                send=send,
            )
        return EXIT_OK
    if state in ("queued", "running"):
        _record_observed_task(task_id, state)
        print("No heartbeat: running does not prove progress. Dot's reply is the only proof.")
        return EXIT_PENDING
    _record_observed_task(task_id, state)
    err_msg = str(task.get("error") or f"Dot task {state}")
    print(err_msg)
    _transfer_collected(apply_manifest)
    if notify_parent:
        _deliver_dot_notice(
            notify_parent,
            task_id,
            "failed",
            err_msg,
            title=notify_title,
            output_meta=output_meta,
            result_file=notify_result,
            send=send,
        )
    return EXIT_FAILED


def run_task(
    config: dict,
    prompt: str,
    system: str | None,
    task_id: str | None,
    wait: float,
    no_wait: bool = False,
    idempotency_key: str | None = None,
    output: str | Path | None = None,
    unpack_to: str | Path | None = None,
    apply_to: str | Path | None = None,
    apply_manifest: str | Path | None = None,
) -> int:
    deadline = time.monotonic() + wait

    def finish(found_id, reply):
        return _settle_completed_delivery(found_id, reply, echo=True, output=output, unpack_to=unpack_to,
                                          apply_to=apply_to, apply_manifest=apply_manifest)

    def fail(message):
        print(str(message), file=sys.stderr)
        _transfer_collected(apply_manifest)
        return EXIT_FAILED

    def wait_for_reply(found_id):
        code, message = wait_task(config, found_id, deadline)
        if code == EXIT_OK:
            return finish(found_id, message)
        if code == EXIT_FAILED:
            return fail(message)
        print(message, file=sys.stderr)
        return code

    if task_id:
        return wait_for_reply(task_id)
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    status, created_id, raw = submit_task_api(config, messages, idempotency_key=idempotency_key)
    if created_id:
        print(f"task_id={created_id}", file=sys.stderr)
        if no_wait or wait <= 0:
            print(created_id)
            return EXIT_OK
        return wait_for_reply(created_id)
    if status in (404, 405):
        status, raw = request(
            config,
            "POST",
            "/v1/chat/completions",
            {"model": "dot", "stream": True, "messages": messages},
            max(10.0, min(wait + 15.0, float(config["completion_timeout"] + 60))),
        )
        if status == 200:
            reply, found_id, error = parse_sse(raw)
            if error:
                if found_id and "not answered" in error.lower():
                    print(f"task_id={found_id}", file=sys.stderr)
                    return wait_for_reply(found_id)
                return fail(error)
            return finish(found_id, reply)
    try:
        body = json.loads(raw.decode() or "{}")
    except json.JSONDecodeError:
        body = {}
    err = body.get("error") if isinstance(body, dict) else None
    message = err.get("message") if isinstance(err, dict) else f"HTTP {status}"
    found = err.get("task_id") if isinstance(err, dict) else None
    if status == 504 and isinstance(found, str):
        print(f"task_id={found}", file=sys.stderr)
        return wait_for_reply(found)
    return fail(message)


def add_task_io_args(subparser: argparse.ArgumentParser, include_prompt: bool = True) -> None:
    if include_prompt:
        subparser.add_argument("--prompt", default="")
        subparser.add_argument("--prompt-file")
        subparser.add_argument("--system")
        subparser.add_argument("--file", dest="files", action="append", default=[],
                               help="Pack a local file into the prompt (repeatable).")
        subparser.add_argument("--files-from", help="A file naming one --file path per line (for many files).")
        subparser.add_argument("--base-dir", help="Base directory for relative --file paths (default: cwd).")
        subparser.add_argument("--expect-files", action="store_true",
                               help="Append the === FILE: ... === return format contract to the prompt.")
        subparser.add_argument("--idempotency-key", help="Optional idempotency key for POST /v1/tasks.")
    subparser.add_argument("--output", help="Write the completed assistant reply to this file path.")
    subparser.add_argument("--unpack-to", help="Unpack verified === FILE: ... === blocks into this empty directory.")
    subparser.add_argument("--apply-to", help="Unpack === FILE: ... === blocks directly into this existing workspace directory.")
    subparser.add_argument("--apply-manifest",
                           help="The manifest of workspace work (written by `agentcompass roll --workspace` on a remote "
                                "route): write each returned file it admits into its workspace and say where the work "
                                "was verified.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor")
    status = commands.add_parser("status")
    status.add_argument("--task-id", required=True)
    status.add_argument("--wait", type=float, default=0.0,
                        help="Optional seconds to wait for completion before returning.")
    status.add_argument("--notify-parent", help="Optional Paseo parent agent ID to notify when collection finishes.")
    status.add_argument("--notify-title", help="Optional task title included in the parent completion notice.")
    status.add_argument("--notify-result", help="Optional JSON file path to record the collection and notice outcome.")
    add_task_io_args(status, include_prompt=False)
    submit = commands.add_parser("submit", help="Submit a task via POST /v1/tasks, print task_id immediately, and exit 0.")
    add_task_io_args(submit, include_prompt=True)
    run = commands.add_parser("run")
    add_task_io_args(run, include_prompt=True)
    run.add_argument("--task-id")
    run.add_argument("--wait", type=float)
    run.add_argument("--no-wait", action="store_true",
                     help="Submit the task and return immediately after printing task_id.")
    args = parser.parse_args()
    try:
        return dispatch(args)
    except DotUnavailable as exc:
        print(f"Status: blocked\n{exc}", file=sys.stderr)
        return EXIT_USAGE


def dispatch(args) -> int:
    notify_parent = getattr(args, "notify_parent", None) if args.command == "status" else None
    try:
        config = load_config()
    except (DotUnavailable, OSError, json.JSONDecodeError, RuntimeError, ValueError) as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        if notify_parent:
            _deliver_dot_notice(
                notify_parent,
                args.task_id,
                "watcher_error",
                err_msg,
                title=getattr(args, "notify_title", None),
                result_file=getattr(args, "notify_result", None),
                recoverable=True,
            )
        print(f"Status: blocked\n{exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.command == "doctor":
        return doctor(config)
    if args.command == "status":
        try:
            return status_command(
                config,
                args.task_id,
                wait=args.wait,
                output=args.output,
                unpack_to=args.unpack_to,
                apply_to=args.apply_to,
                apply_manifest=args.apply_manifest,
                notify_parent=notify_parent,
                notify_title=getattr(args, "notify_title", None),
                notify_result=getattr(args, "notify_result", None),
            )
        except Exception as exc:  # noqa: BLE001 - watcher must notify parent on unexpected errors
            err_msg = f"{type(exc).__name__}: {exc}"
            if notify_parent:
                _deliver_dot_notice(
                    notify_parent,
                    args.task_id,
                    "watcher_error",
                    err_msg,
                    title=getattr(args, "notify_title", None),
                    result_file=getattr(args, "notify_result", None),
                    recoverable=True,
                )
            print(f"FAILED reading the task: {exc}", file=sys.stderr)
            return EXIT_FAILED
    task_id = getattr(args, "task_id", None)
    prompt = args.prompt
    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    elif not prompt and not task_id and not sys.stdin.isatty():
        prompt = sys.stdin.read()
    if not task_id and not prompt.strip():
        print("A prompt or --task-id is required.", file=sys.stderr)
        return EXIT_USAGE
    if not task_id:
        try:
            expect_files = bool(args.expect_files or args.unpack_to or args.apply_to)
            listed = Path(args.files_from).read_text(encoding="utf-8").splitlines() if args.files_from else []
            prompt = augment_prompt_with_files(
                prompt,
                files=[*args.files, *(line for line in listed if line.strip())],
                base_dir=args.base_dir or args.apply_to,
                expect_files=expect_files,
            )
        except (OSError, ValueError) as exc:
            print(f"Status: blocked\n{exc}", file=sys.stderr)
            return EXIT_USAGE
    if args.command == "submit":
        return run_task(
            config,
            prompt,
            args.system,
            None,
            0.0,
            no_wait=True,
            idempotency_key=args.idempotency_key,
        )
    wait = args.wait if args.wait is not None else float(config["task_ttl"])
    return run_task(
        config,
        prompt,
        args.system,
        task_id,
        wait,
        no_wait=args.no_wait,
        idempotency_key=args.idempotency_key,
        output=args.output,
        unpack_to=args.unpack_to,
        apply_to=args.apply_to,
        apply_manifest=args.apply_manifest,
    )


if __name__ == "__main__":
    raise SystemExit(main())
