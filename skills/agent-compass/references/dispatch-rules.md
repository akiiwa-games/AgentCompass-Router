# Rules for a dispatching session

The global rule block AgentCompass installs is a short pointer to this skill. Read this file before you launch, continue or replace a worker, an advisor or any sub-agent. Each rule names the reference that holds its details; this file does not repeat them.

## 1. One entry, then do exactly `next_action`

1. Launch through `agentcompass roll` only, one brief per independent task ([SKILL.md](../SKILL.md#dispatch)). Never call Paseo `create_agent`, a host's `Agent`/`Task`, `spawn_agent`, `invoke_subagent`, `run_dot_task.py` or a host's worker launcher (`paseo run`, `orca orchestration worker-start`) yourself. A model CLI asked for one answer from a shell (`claude -p`, `codex exec`, `agy -p`, `gemini -p`, `opencode run`, `pi -p`) is a quick call, not a dispatch; work you hand to a worker still goes through `roll`. A host's built-in tool agent is tool use, not a dispatch: in Claude Code `web-fetch` (reads a web page), `statusline-setup` (what `/statusline` runs) and `claude-code-guide` (answers questions about Claude Code). Codex and Antigravity have none; `Explore`, `Plan`, `general-purpose` and every other agent type are dispatches. Antigravity's `browser_subagent` and each host's own web tools are ordinary tools.
2. Read `status` and do exactly `next_action`; `launched` means the worker runs, so start nothing else for that task. Result variants: [roll reference](roll-reference.md).
3. Dot, Grok Bot and the Gemini Task (`gemini-app`) work on their own machines, and a ChatGPT Web consultation (`chatgpt-web`, an advisor) is answered in the browser; each receives the brief's full text. `--local-only "<reason>"` keeps the work off all four. `--workspace` does not: it is how work that needs the repository's files can reach a remote runner at all (without it such work stays on this machine), and the router may send work on a workspace to Dot or the Gemini Task with the files git tracks there (never ignored files or credentials), and the answer says what the runner sees and how the result returns; a read-only review never goes to the ChatGPT Web consultation as its worker: `roll` launches a worker and, when that advisor is open for the brief, also sends it the brief and commit as a second opinion, whose answer is advice from a reader that ran nothing (`second_opinion` in the result; `--no-second-opinion` declines it; [roll reference](roll-reference.md)).
4. A delegated worker follows the [worker contract](worker-communication.md) at the end of its brief.

## 2. Model and effort belong to the router

1. Never pick a model or effort, and never raise the effort the router returned.
2. Only when the user named a model or effort in this request: add `--provider <p> --account <a> --model <m> --effort <e> --basis "<the user's words>"` to `roll` ([router internals, record an override](router-internals.md#b-record-an-explicit-user-modeleffort-override)).
3. When an automatic route's account or model becomes unavailable (subscription expired, account removed, quota exhausted), roll again; do not pick a substitute model yourself. When a route the user named cannot start because of an account, model or host fact (`status: blocked`, `caller_action: tell_user`, carrying `start_after_hours` and `retry_at` when a refusing quota window has an observed reset or, latched, a known end), tell the user why (and when it can start, when known) so the user can wait, name another route, or let the router choose; never wait or substitute on your own.

## 3. Continue a worker, or replace it

Worker notifications carry a continuation verdict (`Continuation: same worker`, `roll`, `rotate` or `unknown`). Act on it; host fields such as `contextWindowUsedTokens` and `contextWindowMaxTokens` are not the rotation measure.

1. `same worker`: send follow-up or related work to that worker (Paseo `send_agent_prompt`, a host's `SendMessage`, or `agentcompass roll --resume <id>` / a matching `--workspace` for a new brief).
   `unknown` names why the verdict could not be made; in each case send the follow-up to the same worker as well, and the gate still checks what it enforces on that turn (when it refuses, follow point 2):
   - session telemetry (`session_state_unavailable`, `carried_context_unavailable`, or the session log's own reason): the worker's carried context could not be read;
   - `turn_check_unavailable: <error>` (including `worker_not_resolvable`, a worker with no dispatch row of this router): its context is under the threshold, but whether a new turn would be refused could not be read;
   - `verdict_unavailable`: the notifier got no verdict at all, so nothing was checked.
   Only `roll` and `rotate` are reasons to replace a worker.
2. `rotate` (the worker reached `rotate_after_carried_tokens`, set in the tray) or `roll` (the verdict names the reason): do not send the follow-up to that worker. Write the progress and the remaining work into a handoff brief and run `agentcompass roll --brief <handoff.md>` for a fresh worker. Changing the owner, model or effort also means rolling again.
3. A correction or redesign of a worker's own task is the same task, not a new one. When the result is rejected or the design changes (wrong approach, a constraint was missed, scope moves), send the corrected task to that worker instead of cancelling it and rolling a fresh one. Its context about the code and the earlier attempt is what the redo needs. Replace it only when point 2 applies or its context window cannot hold the rest of the work. A different kind of task with little shared context still gets its own brief and its own roll.
4. Control messages (steer, cut scope, answer a question, wrap up and hand off) to your own running worker are always fine. When an idle worker, or one whose state is unknown, is to be replaced: collect its output, `cancel_agent` if needed, and roll the handoff. What the gate checks on a new turn: [gate contract](parent-address-gate.md#disabled-target-quota-and-context-rotation-gate-contract).

## 4. Permission mode on every launch

`roll` sets the mode for the launches it performs. When you start a worker yourself (`status: native`, or a native launch recorded with `record`), pass the mode explicitly; a provider default can leave a worker waiting on a permission prompt while its status still says running.

- First choice: `selected_bundle.modeId` (or `route_bundle.modeId`) from the router; otherwise the provider's mode in [router internals, launch contract](router-internals.md#3-worker-launch-communication--permission-contract).
- Narrow the mode for read-only roles (reviewer, advisor); never widen it.
- After launch, read the agent's status once to confirm the mode took effect and it is not waiting on a permission.

## 5. Gate and audit

1. When the gate hook is installed (`agentcompass gate-hook`, wired into each host's `PreToolUse` / `tool_call`), a native sub-agent launch passes only on what `roll` (`status: native`) or `record` (section 6) wrote for it: run one of them first. A Paseo schedule (`create_schedule`, `update_schedule`, `paseo schedule create|update`) needs no step from you; when the gate's refusal names a provider and model, repeat the call with them, and a model the user named for the schedule passes on `record --constraint user_override`. `agentcompass uninstall` removes the hook. How the gate decides: [gate contract](parent-address-gate.md).
2. The daily audit matches recorded child-agent spawn logs against consumed dispatches and standalone `record` rows, and reviews every `--keep-whole` reason.
3. Route only sub-agent, worker and advisor sessions. A one-shot, tool-less classification or structured-JSON call made inside a business or evaluation script is not a dispatch: do not write `record` entries for it.
4. An account outside host policy's `allowed_accounts` and a model unchecked in model management are out of automatic routing: no plan, fallback, automatic resume or scorer chooses them. A route the user names in this request (`roll --provider/--account/--model --basis`, `record --constraint user_override`) still dispatches on them, and the decision carries a warning that names the switch. They take no new work on a worker that already exists either: your new turn to your own idle worker on such a route, `roll --resume <agent_id>` and a LiWork `orchestration send --to dispatch:<id>` are refused. When the user named that route in this request, continue it with `roll --resume <agent_id> --provider <provider> --account <account> --model <model> --basis "<their words>"` (for a LiWork send, `record --constraint user_override` with the route and `--basis` first, then send again); otherwise roll the follow-up work as a new brief. Stopping such a worker (`cancel_agent`, `orchestration worker-stop`) is never refused. A `hard_constraint` record does not override them: a project rule is shared between machines, the switches are this machine's. A plan they block names the account or model and the switch, as the user's own setting; do not ask the user to change it, offer the named route. An account's `cwd_regex` is the user's boundary too, and it holds for a named route as well ([router internals](router-internals.md#b-record-an-explicit-user-modeleffort-override)).

## 6. A launch the router cannot perform

Some launches must go through the host's own sub-agent tool, for example a review agent defined in a project's `.claude/agents/` that a commit gate counts by agent type. Record the forced route first, then launch natively with the same model and an explicit permission mode:

```bash
agentcompass record --constraint hard_constraint --provider <p> --account <a> --model <m> --effort <e> --basis "<the project rule or user instruction that forces this route>"
```

Use `--constraint user_override` when the user named the route; only that constraint launches on an account kept out of automatic routing on this host (any other answers `status: blocked`, exit 2, and its `next_action` says why). `record` says in `warnings` what it did not look at or read: each quota window of the named model that was not read, a flag the stage does not take, a name read as another row. `record` writes the current session ID, so the gate matches it even right after another `roll`. Unlike a one-use `status: native` hand-over, a standalone `record` row authorizes matching native launches of its session for 15 minutes (a launch carrying another session ID or no session ID cannot use a session's `record` row; a `record` run in a bare shell with no session ID in the environment names no session and matches any launch of that route during the 15-minute window). Project-specific instructions of this kind (which agent, which model) belong in that project's own `CLAUDE.md` / `AGENTS.md`.

## 7. Parent address and worker messages

1. Every worker carries the real parent session ID, host and message address and the [worker communication contract](worker-communication.md); without them, do not launch, and never substitute `top-level`, a task ID or the worker's own ID. `roll` fills both in on the launches it performs. After `status: native`, pass the full contents of `worker_prompt_file` as the prompt, unchanged. After `record`, which writes no prompt file, end the brief yourself with the contract's shared rules and its section for a dispatch without a completion watcher, then the footer `roll` writes: `Parent session agent ID: <id>.` and `Parent host: <host>. Parent message address: <address>.` ([parent address gate](parent-address-gate.md)).
2. Each dispatch has one report channel, written into the contract: on a dispatch with a completion watcher, the watcher sends one `[AgentCompass worker notification]` that already contains the worker's final reply; on one without (CLI, Dot, Grok Bot, Herdr, native, Cindy, T3, agy), the worker sends `[Worker final report]` itself.
3. When you add work to, release or resume your own worker with `send_agent_prompt`, omit `notifyOnFinish` (or set it `true`): that completion notification is the one end message for the turn.
4. None of this stops a main session from asking the real user, and it does not replace platform approvals.
