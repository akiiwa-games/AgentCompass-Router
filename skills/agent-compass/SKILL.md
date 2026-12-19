---
name: agent-compass
description: Multi-agent task router and subscription quota scheduler. Choose owner, model and effort, local or remote placement, advisor use, and continuation for delegated work. Reads local usage and effective account policy, profiles the task with the configured System-One scorer, then allocates a compatible worker. Use for independent worker or advisor work; ordinary local execution needs no routing.
---

# AgentCompass

## Execution ownership

Decide per unit of the work, with no default either way. A unit is one deliverable; steps that each need the result of the one before are one unit. Delegate a unit that does not depend on this conversation when delegating pays for the handoff (a brief to write, a fresh worker learning the project, a result to check): other work can go on in parallel without waiting on it, or it needs an isolated large context, a specialist capability or another account's quota. Do the rest yourself. The size of the whole job, elapsed time and context use are not the test; judge again when the work changes.

The main session is the only coordinator. Write one brief per delegated unit and roll them together; never hand several units to one worker to coordinate, and start a unit that needs another's result after that result returns. Send follow-up or related work to the worker that already holds the context: use `send_agent_prompt` while its continuation verdict says `same worker`, or `roll --resume <id>` (passing the same `--workspace` also matches an idle worker there). If routing itself is broken, diagnose and repair it directly. A delegated worker (`AGENTCOMPASS_WORKER=1` or a `Parent session agent ID:` contract) follows its [worker contract](references/worker-communication.md).

## Dispatch

To delegate work to a subagent, worker or advisor, run one command; the router picks the model, launches the worker and returns what to do next:

```bash
agentcompass roll --task "<what the worker should do>"
```

Before you launch, continue or replace a worker, read [the dispatch rules](references/dispatch-rules.md): model and effort overrides, re-rolling an unavailable owner, the configured context rotation threshold (`rotate_after_carried_tokens`, set in the tray), permission modes, the gate and `record`, and parent messaging.

Long or multi-line assignments: `--task -` reads stdin, `--brief <file>` reads a file; the worker always gets your text unchanged. Several single-task briefs go in one call, `--brief a.md --brief b.md`: they are classified at the same time and routed one after another (`status: batch`, one result per brief).

`agentcompass` is the only entry and works from any directory; do not run files under `scripts/`. Installed package (`uv tool install` / `pip install`): type it as shown. Source checkout without an install: `python -X utf8 <checkout>/agentcompass roll ...` (the same arguments; your global agent rules spell the absolute path). `agentcompass -h` lists the commands, `agentcompass <command> -h` shows the options of one.

Read `status` in the result and do exactly `next_action`: it says how the result arrives and what to do next. What each `status` means (`launched`, `pending`, `split`, `native`, `blocked`, `error`, `batch`): [roll reference](references/roll-reference.md) and [the dispatch lifecycle](references/dispatch-lifecycle.md). The full result is at `details` (or print it with `--verbose`).

Optional, only when true (`agentcompass roll -h`): `--workspace <dir>` (for both edits and read-only code audits/forensics on a Git repository, including Git subdirectories for read-only tasks and uncommitted changes packaged over the private transfer repository; a pure Git root or subdirectory meeting all read-only inference conditions is inferred automatically, while other repo-file work must pass `--workspace` or `--file`), `--ref-workspace <dir>` (repeatable; additional read-only Git repositories packaged alongside `--workspace` in one transfer snapshot — read-only tasks only, rejecting write tasks, non-Git, and Perforce directories), `--output <path>` (persists the finished reply to `<path>` on disk, including `_tmp/...` report paths: `gemini-app` and Dot write it atomically through their local collector, local workers are instructed by their prompt contract to write `<path>` themselves, and on non-Paseo hosts or hosts that terminate background children the caller runs the returned continuation command to collect and write `<path>`), `--hours <n>`, `--can-wait-hours <h>` (only when the work is not urgent: how many hours it may wait for a stronger model's quota window to reset; without it, `roll` launches the best model that can start now), `--local-only "<dependency>"` (keeps the work off Dot, Grok Bot, the ChatGPT Web consultation and the Gemini Task, which receive the brief off this machine; use only for a host-bound dependency such as a local daemon/GUI/credentials/Perforce/git-ignored inputs or material that must not leave this machine — never merely for public web/doc research, saving a report via `--output` or to `_tmp/`, single- or multi-repo Git code reviews/edits, uncommitted `git diff`, local commits, or the repo's own tests, which use `--output`, `--workspace`, and `--ref-workspace`), `--keep-whole "<reason>"`, `--no-second-opinion` (a read-only review is also sent to the advisor of its kind as a second opinion when it is open; the result's `second_opinion` says so), `--new-worker`, `--resume <agent_id>`, `--file <path>`, `--apply-to <path>`, `--fast`, and for a user-named model `--provider/--account/--model/--effort --basis "<user quote>"`.

Herdr core auto-detects its actual terminal. Read [Herdr first-time setup and support limits](references/herdr.md) for installation and completion collection. Raw shell roll in Cindy is refused; the Cindy plugin is a separate repository (`cindy-agentcompass-plugin`).

Troubleshooting after an update: if local state under `~/.agent-compass`, hooks or global rule blocks fail with an old-shape error, run `agentcompass doctor` and apply the printed fix (`re-run "agentcompass setup"`, an edit the message names, or `delete "<file>"` with what it discards).

More: [dispatch rules](references/dispatch-rules.md) · [roll reference](references/roll-reference.md) (result variants, Dot/Grok/CLI/native) · [router internals](references/router-internals.md) (when to delegate, plan and record, scoring, launch contract, reference index).
