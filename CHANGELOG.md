# Changelog

One entry per released tag, newest first. The full notes of each release are on the [Releases](https://github.com/akiiwa-games/AgentCompass-Router/releases) page.

## v0.7.30 - 2026-12-30

- Accelerated tray, panel, local IPC, and usage reads, parked the warm resident panel offscreen while removing `WS_EX_LAYERED` compositing lag and restoring foreground reveal, and added partial SQLite indexes on `dispatch.sqlite3` so 10-second notice-gate polling no longer scans the full table.
- Redesigned the Decision Compass to show **Recent Decisions** (top right) and **Routing Result** (bottom right, with Eligible, Blocked, and Quota Line views) side by side, removed the inline simulator panel, and kept replayed rows, quota lines, and decision films bound to the selected decision without inventing a winner.
- Hardened tray and usage caches with input-stability and invalidation-generation fences (`tray/router_data.py`, `tray/cli_updates.py`), content-hashed JSON stamps and direct SQLite / no-DB-only export caching (`usage_core.py`), request-generation guards on Quota and Decision Compass async loads (`panel_quota.py`, `panel_scoring.py`), eligible-only film winners (`decision_theatre.py`), and preserved valid null-choice snapshot rows in `recent_ledger_with_skipped()`.

## v0.7.29 - 2026-12-29

- Introduced `M2_fixed` static canonical-model catalog reference rates and exact piecewise `hill1_integral`, with `P_burst_0` paired short windows using cancellation-free relative-denominator GL4 accuracy in `p_unified_integral`.
- Made in-flight reservations cycle-accurate using stored `expected_hours`, shared `_waterfill` pool conservation, `natural_reset_hours` capacity and spend-split gates (keeping unconfirmed reset predictions as urgency horizons only), preserved committed rolling short-window cycle boundaries on deferral re-anchoring, and `deferred_hours` recovery/display offsets.
- Kept depleted counted pool members in the fixed pressure denominator, and fixed rolling-clock `unstarted` detection to distinguish running full-remaining windows from unstarted clocks.
- Added `read_only=True` inventory discovery on `roll --dry-run` remote workspace previews, `fast_route_lacks`, and tray read paths, and made pre-deferral observed `FiveAxisEconomy.report()` output independent of candidate order.
- Settled foreground `run_dot_task.run_task()` completions through `_settle_completed_delivery` with transfer cleanup on terminal failures without touching `EXIT_PENDING`; made non-Windows `antigravity_plan._keyring_entry()` catch invalid base64 per entry and fall through to the next keyring user; updated `tray/plugins.py` `save()` to preserve unknown top-level keys, unknown fields inside known plugin rows, and unknown plugin rows.

## v0.7.28 - 2026-12-25

- Added Gemini Helium (`gemini-helium`) to reference schema 13 with `antigravity-resilient` (`low`–`xhigh`) and `pi` (`minimal`–`xhigh`) launch efforts, curated Antigravity bundles, display label `Helium`, and calibrated scores from AA FrontierCode-AA 2.0, AA `-ln(TTFA)`, AA Time/Task, LMArena `creative_writing`, and drift-corrected Design Arena `website`/`3d` (with `tier: none` and `own_ability_median` for unmeasured ability facets).
- End a Paseo notice immediately on `agent_request_key_conflict` or a timeline row under the notice id carrying different text, without deriving another message id. Only an accepted parent timeline row with the notice's id and exact text proves delivery; otherwise the notice settles as `undelivered` and is reported once in `undelivered_end_notices` (with updated `undelivered_end_notices_meaning`). Persist `pending.conflicted` and an in-flight `catchup` claim on the receipt so a concurrent watcher takeover, a second catch-up, or a parent archived mid-lookup cannot resend or overwrite the result.
- Verify watcher ownership by `.lock` PID and `paseo_dispatch_bridge.mjs --watch <dispatch_id>` command line for `watcher_pending`, `fallback_pending`, `dispatch_registry.needs_reader`, and `due_end_notices`, preventing OS PID reuse from blocking catch-up and avoiding redundant bridge spawns while a live watcher owns the receipt.
- Keep a non-archived `closed` worker open within its lease when a bound resume's turn has not yet landed, in both `setup/paseo_dispatch_bridge.mjs` and `skills/agent-compass/scripts/dispatch_registry.py`.

## v0.7.27 - 2026-12-24

- Read-only remote audits on a `--workspace` (with an optional `--base-ref`) carry the diff from the baseline commit as `.agentcompass-base-diff.patch`, and read-only files named with `--file`, to the Dot and Gemini Task. Their labels keep non-ASCII file names and leave out the OS user name. Clean commits that are already pushed are still fetched.
- The System-One classifier sees redacted `attached_files` labels and keeps work local when it needs host-only MCP servers or tools, external local files or skills that are not attached, held-back binaries, or history across several branches. Reference schema 13 is published with the updated `classifier-cases.json`.
- A read-only remote worker that declares `BLOCKED / needs_input` settles as `blocked_needs_input` (`dot_blocked_needs_input`, `gemini_task_blocked_needs_input`), and `audit/dispatch_health.py` counts it apart from real failures. Write tasks and tree checks keep their gates, and a normal report whose heading mentions `BLOCKED / needs_input` is still accepted.

## v0.7.26 - 2026-12-23

- A worker's end notice reaches a Paseo parent whose session is not loaded (`closed`: idle for an hour, or a host restart). Only a missing or archived parent ends it.
- A Dot or Gemini Task notice whose outcome Paseo left unknown is sent again under a new message id after 15 and 60 minutes, checked against the parent's timeline first. One given up is named in the parent's next router answer (`undelivered_end_notices`).
- `roll` promises no notification to a parent Paseo does not have (Claude Code or Codex in a terminal). For Dot and CLI workers it names a command that waits for the end, to run in the background.

## v0.7.25 - 2026-12-23

- Fixed the tray of v0.7.24, which ended at once on every install (`No module named 'override_store'`). A machine on v0.7.24 has no running tray to update from: run the v0.7.25 installer once. The installer check now starts the installed tray and requires it to stay up.
- `roll --dry-run` says when its route has to wait for a quota reset (`start_after_hours`).

## v0.7.24 - 2026-12-23

- Removed the ChatGPT Web bridge, the `chatgpt-pro-consult` skill and the second opinion on read-only reviews. An update retires the skill links AgentCompass installed and leaves user-owned folders alone.
- Dot reconnects through a dedicated Chrome profile that the tray manages, signed in once from the Dot2API card. The tray and the panel share one reconnect lock, an open sign-in window is never closed, and a page that is still loading is no longer read as signed out.
- Read agy's `antigravity-unified` keyring entry, used by sign-ins from agy 1.5.30 on, so the Antigravity plan is known again (#3).

## v0.7.23 - 2026-12-22

- Added Claude Opus 5.6 and Sonnet 5.6 to reference schema 13, with their launch efforts and calibrated scores. Facets no leaderboard lists are marked as estimates.
- Price quota as demand level times task-adjusted squared pressure (`D × P`), so one formula covers a window's room, the time to its reset and the task's relative spend.
- On Windows a CLI worker's wrapper owns its process tree before the worker starts, so cancelling right after launch ends the whole tree. A launch the host refuses to own is recorded as failed. The release check verifies process identity before ending a process, so a reused PID is left alone.
- A failure the completion watcher reports after a live status check already saw the error is now recorded once, so the account is held.
- A busy machine no longer reads a running Paseo daemon as offline: the local probe gets at least five seconds, so the tray still sends due notices and `roll` does not fall back to a CLI worker for that reason.
- The README recovery-line description matches the new formula, and the tray says the level-3 cap and facet best come from the frozen calibration panel.

## v0.7.22 - 2026-12-21

- Price a task by quota window health and relative consumption. Codex and Pi can use verified extra credits when subscription quota runs out, as a last resort for automatic routing.
- Run Gemini Web Task on Neon (high) with reference schema 13. The background collector can start a stopped Gemini bridge headlessly to refresh a reading.
- Remember the private transfer repository, include tracked working-tree changes and mount additional Git repositories for read-only reviews with `--ref-workspace`.
- Infer the current Git workspace for eligible read-only tasks. Dot and Gemini collectors validate workspace replies before atomically publishing `--output` reports.
- Connect through Paseo 0.22's owner IPC, keep background workers alive in Windows jobs that allow breakaway (0x2800) and adapt launches to OpenCode 2.5 and later.
- Recheck exclusive writer claims at launch, reject conflicting output targets on live dispatches and distinguish CLI diagnostics from worker replies. Keep quota gates closed on missing readings and leave Gemini bridges alone when lock ownership is unclear.

## v0.7.21 - 2026-12-15

- Price quota by usage pace and count fresh, full windows that start on first use.
- Use OpenCode Go Console limits and preserve model selections across the DeepSeek V4.1 Flash update.
- Skip exhausted classifier accounts, retry failed backends after a cooldown and support OpenCode Go fallback.
- Keep partial Paseo status results and defer replacement when a worker may have resumed.

## v0.7.20 - 2026-12-13

- Open Manage Models, Local Scores, Routing Policy and System Settings directly from the tray sidebar.
- Drag four capability points on the five-axis chart or enter precise category and facet ratings. Save edits together per model. Quota economy stays read-only.
- Reopening the panel picks up external changes without discarding drafts. Saving a routing policy writes only edited fields.

## v0.7.19 - 2026-12-12

- Refresh keeps newer accepted model scores when a server sends an older publication or an earlier request completes late.
- GPT-6.3 Astra has calibrated scores and duration estimates for routing on Pi. Pi can share Codex quota without enabling the native Codex launcher.
- The tray shortens OpenCode to OC in account, harness and CLI update labels.

## v0.7.18 - 2026-12-11

- Added OpenCode Go subscription windows and separate Magpie vendor meters. The model panel keeps Pi models visible when native Codex is off.
- Dot reconnect reads installed plugins from ChatGPT settings.

## v0.7.17 - 2026-12-10

- The model settings page removes delisted models after a successful catalog refresh, groups launch aliases, and shows dispatch exclusions once.
- The decision panel reads models and recent decisions in the background. The model settings page reuses unchanged rows and open menus.
- CLI updates recognize Pi and OpenCode installations by their launchers. The OpenCode catalog includes current dispatch IDs and updated benchmark evidence.
- Pi Google AI Ultra uses its own account. Five-hour quota windows are priced against their own reset period.

## v0.7.16 - 2026-12-09

- Shipped reference figures are fixed values, each with its source and date. The fetching and parsing chain leaves the install (`agentcompass data refresh` and the `calibration` extra are gone); window capacities from community measurements and quota weights are filled in. A user can override hourly cost, duration, window capacity and quota weights in `reference-overrides.json` under the local state directory. Reference data schema 12; installs of v0.7.15 keep the set published for schema 11.
- A launch is decided on a quota reading taken for it: the chosen route's source is collected once (at most 20 s per source and per roll); a reading older than 120 s re-runs the same plan on the stored task, and a route the fresh reading refuses is passed over in the same command (`readings`, `passed_over`). A relaunch after a failed attempt is decided the same way and keeps its chain's exclusions.
- A worker turn that ends because the provider or gateway cannot authenticate the account holds that account for six hours, or until it is seen replying; the classifier says so (`authentication_failed`), not a pattern in code. A route the user names is refused by that fact. Tray: the card says where to sign in again and offers no clear link, since the hold ends by itself.
- A dispatched worker's later turns are watched like its first: a later turn that fails on quota, plan or authentication is recorded and latches or holds the account. The first follow-up turn is watched too.
- A gateway pool's usage reading (a Magpie pool) no longer releases a confirmed quota latch before its reset: a member's room does not show whether inference reaches it.
- The completion observer checks that a sighting is of the bound worker before it records a provider failure.
- A worker started without Paseo (a CLI worker) that exits with an error is recorded as the provider failure of its turn, from the end of what it printed, so an account the provider refuses (a payment past due) is held instead of chosen again. Its claim lasts until the CLI itself ends.
- Tray: the decision list also shows routes a session named (`点名`), with what the router would have chosen.
- A Dot reply that returns a patch (when whole files are too large) is applied by `next_argv` only when it applies to the commit that was sent, gives the declared tree and touches only admitted files; otherwise nothing is written and the reason is printed. A task read the Dot refuses with HTTP 429 is reported open (exit 3) and retried within `--wait`, not as a failed task.
- `roll --workspace` asks the git host whether a commit is publicly fetchable only when a remote runner could take the work.
- Classifier: work that must use this machine's existing sign-in (a push with its GitHub credentials) is `local_only`; running existing tests once and reporting is read-only exploration.
- `agentcompass setup` keeps the proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`) for its usage collection. Global rules and the Paseo prompt are written only inside the managed block; a block edited by hand is left alone and reported as drift (exit 1), and a v0.7.15 record does not make that report repeat.
- The Paseo bridge uses `@getpaseo/client` 0.20.0 and `ws` 8.23.1 (no known advisories); it reports that version to the daemon.
- `tzdata` is installed on Windows, so a reset stated in a named time zone is read.
- The fast test suite runs on Linux as well; the tray's hidden launches pass Windows-only options only on Windows.

## v0.7.15 - 2026-12-08

- The Gemini app's Task mode reads work on a commit no stranger can fetch. Its row declares the private transfer repository in a new form, `import`: `agentcompass gemini-task run` pushes the job branch right before it sends, the app imports it by its address, and the branch is removed when the run ends. Bounds: 100 MB (the app's stated limit) and 5,000 files (the vendor's page). The account's Gemini must have GitHub linked and Google's GitHub app installed on that repository; an account whose import is refused for that reason leaves this kind of work for 6 hours, or until it is seen importing, and the brief rolls on to another route. A named route is not refused by that record.
- A change such a Task returns is written only when its reply reports, on one `TRANSFER TREE` line, the git tree of the files it received and that equals the tree that was pushed; the Task is never told the tree. A reply writes no path that was left out of what the runner was given.
- One start of a Gemini Task run at a time. A start that began to send and did not end by itself answers `outcome_unknown` and is never sent again: with a conversation address the same command collects it, without one its branch ends with the 24-hour sweep. A collection that fails says so (`runner_error`, `tool_unavailable`) instead of repeating the last status.
- The hours the classifier budgets for a task are the measured active time of dispatches in each band: 0.13, 0.17, 0.25 and 0.62 hours, where the bands were 0.1, 0.5, 2.0 and 4.0. Work budgeted at 2 or 4 hours was read as not fitting a five-hour window that holds it several times over, which excluded the stronger models of a small plan. Pass `--hours` for work that is known to run long.
- A quota window is priced on its own account's quota only. Its value ladder no longer starts at what other accounts could do with the room they have, which let one account read as unused (the Gemini app, on its estimated weekly capacity) cut every other window's price to about four tenths. `system.quota_windows` and a candidate's components no longer carry `outside_fit` and `substitute_slack`.
- An account whose usage is read from a surface that is not running (the Gemini app's browser) stays in routing on its last reading instead of leaving as `reading_too_old`. While the surface is recorded down, a window past its reset is read as renewed; `plan`, `roll` and the tray card's hover say it is an assumption, not a reading. A launch that finds the allowance used up latches the window until the reset the page gave.
- The classifier is told which system this machine runs. Work that needs an operating system this machine does not run is not `local_only`, so it can go to a runner that has it.
- Tray: a quota refresh the user asked for that fails marks that card "refresh failed", greys the old reading and gives the collector's reason and the next step on hover; a login the provider rejected says to sign in again in that provider's own CLI or app. Cards that read fine are not marked, and the mark clears on the next good read.
- Release process: the installer's install, use and uninstall check runs on a fresh GitHub Windows runner (`release.yml` job `installer-check`) and the `release` job needs it. The Windows Sandbox check stays as a tool to run by hand.
- Tray: reading the Gemini app's usage, and the transfer repository's sweep, no longer open a console window that takes the focus every few minutes. A Gemini app card refreshes without starting its browser, and the assumed-renewal hover shows only on a window that is read that way.
- The record of an account seen unable to read the transfer repository is passed only for an account the user names, not for a model named on any account, and `roll` and `record` say so in `warnings`.
- A returned file keeps the line endings of the file it replaces.
- The test run's process guard no longer recurses on Linux and allows the POSIX liveness probe `kill(pid, 0)`.
- Reference data schema 11 (the `import` form). Installs of v0.7.14 keep the set published for schema 10.

## v0.7.14 - 2026-12-08

- Work on a `--workspace` can go to a runner on a computer of its own. `--workspace` no longer marks work local-only: the classifier answers a new required profile field, `needs_repo_files`, and `local_only` is narrowed to work that must run on this machine. A runner takes the work as its declared `workspace_access` allows: it fetches a public pushed commit itself, or receives the files as a packet within its measured bound. The reference set is schema 10.
- A commit no stranger can fetch reaches a runner through the user's private transfer repository (tray: Private Transfer Repo, or `DOT_TRANSFER_REPO`). `roll` pushes the commit's files that may leave this machine as one parentless commit on a branch `agentcompass/<job>` under a fixed transfer identity, as an archive in text parts for the Dot or as a tree for ChatGPT Web, only to a repository seen to be private that is not the workspace's own remote, and removes the branch when the result is collected, the task fails or 24 hours pass. Files that never leave (credential names, held-back and untracked files, the history and commit messages) are not pushed. New answers: `transfer_push_failed`, `return_branch_missing`; `roll --dry-run` shows `remote_workspace` (what would be pushed, or why the runner is refused). Without the setting nothing changes.
- A change the Dot makes on such work comes back as one patch on the transfer repository's `dot-returns` branch. `next_argv` checks its size, sha256 and resulting tree against the files that were sent before anything is written, writes all admitted files or none, and names each file it did not write. A file block that contains the block's own end line comes back whole.
- A dispatched read-only review gets a second opinion: when the advisor route for that kind is open (ChatGPT Web, by its `advisor_for` declaration), the same `roll` sends it the brief and commit and its answer arrives as a message. `second_opinion` in the result says it was sent or why not; `--no-second-opinion` declines it; `agentcompass second-opinion --job <file>` finishes one a host could not keep running. An advisor is never the automatic worker of a review it advises.
- ChatGPT Web: readiness says when the model cannot be selected; the allowance of 5 prompts per 12 hours counts every prompt the client submitted, from its submission time, whichever entry ran it, and a consultation that was not sent holds no seat; a busy surface is waited for and then held for 30 minutes; an incomplete answer is kept and not resent.
- The Gemini app's Task mode is a route (`gemini-app`, `agentcompass gemini-task run`) on machines that have the gemini-web tool. It fetches public repositories only. Its Google AI Ultra windows carry a maintainer estimate, marked as an estimate.
- Among candidates of equal net score, a route declared `unmetered` or `unlimited` goes first.
- A pool member that cannot take a turn adds no room in any window, and a reading in which no member can take a turn releases no latch: an account at its own limit is no longer chosen because its pool shows room.
- Dot upkeep in the tray: caller tokens are renewed, a changed tunnel address is repaired and the Dot reconnected, each step on its own; `dot` reads `paused` with the reason when it cannot work.
- Antigravity: a refresh the user asks for reads the plan tier now; a window with no capacity on the plan is `capacity_unknown` only.
- `roll --dry-run` writes no details file. A read refused while another process replaces an inventory file is waited out.
- Upgrade: a caller-supplied profile must carry `needs_repo_files`; stored decisions and ledger rows of v0.7.13 are skipped, not migrated. A working Dot leaves routing once after the update until the tray has registered its plugin again.

## v0.7.13 - 2026-12-04

- A route the user took out of automatic routing (an account outside `allowed_accounts`, a model unchecked in model management) takes no new work on a worker that already exists. A parent's new turn to its own idle worker on such a route and `roll --resume <agent_id>` (`status: blocked`, `cause: resume_worker_out_of_routing`) are refused, and the continuation verdict says `roll`. The user's naming of that route still reaches past the switch: `roll --resume <agent_id> --provider <provider> --account <account> --model <model> --basis "<their words>"`. This replaces the v0.7.1 rule that continuing a worker does not read the switches. Stopping a worker is never refused.
- The spawn gate reads a LiWork `orca|liwork orchestration send --to dispatch:<id>` as a new turn to that dispatch's worker and refuses it on the same condition, after reading the route LiWork started the worker on. A recent `record --constraint user_override` for that route lets it pass. A target that is not a literal is refused only while an account LiWork can start is out of automatic routing as a whole. When LiWork does not answer, nothing is refused.
- Work marked local-only (`--workspace`, `--local-only`) is kept off the ChatGPT Web consultation, which receives the brief off this machine. The mark is reference data (`excluded_when: local_only`) and reached installs through the data channel on 2026-12-04.
- The spawn gate reads `orchestration worker-start` and `agent launch` as a launch under both names of the LiWork CLI (`orca`, `liwork`). Only `orca` was read, so the same launch under the other name passed every launch check.
- Tray: the capacity scan keeps one scratch folder in the system temporary directory instead of leaving one behind per scan, and removes the copies a killed scan left there once they are an hour old. The model checkbox hover says a worker already on an unchecked model gets no new turn.

## v0.7.12 - 2026-12-04

- Dispatch from an archived Paseo session: the bridge checks the parent before it sends anything and `roll` answers `parent_agent_archived` with the way out (roll from an open session, or unarchive it). It used to end as `host_creation_failed:unknown`. A launch the host refused before sending anything is kept on the dispatch as `not_sent`, and every reader goes by that field: it is not a worker failure, enters no fall-back, counts as no launch, and answers with the refusal's own way out whenever it is read.
- CLI dispatches are settled by their worker's process: a `cli` claim records the process it started; when that process has exited the dispatch is `completed` (`cli_process_exited`) and its workspace is free, and while it runs the claim is renewed past the 10-minute lease. A worker that had already ended when its start was recorded ends its claim at once. A process that cannot be read keeps the lease behaviour. A dispatch refused by a non-Paseo host for an unknown parent no longer falls back to a CLI worker that ends `expired`; hot registry queries are indexed.
- Failure text is read by the configured classifier, never matched by a regex. The bridge names a create failure from structured fields only; a failure no field names is classified from Paseo's message (`provider_retry.classify_creation`): `account` cools the account, `model` or `transient` cools that model, `none` or `task_input` is the request's, no answer is `unknown` and cools nothing. The classifier's answer carries two flags, `quota_exhausted` and `subscription_inactive`, which count only on an `account` answer and have the same consequence on a create failure and on a failed turn (the quota windows the bundle draws are latched; the plan is latched). A definitive create failure is settled first and its latches are written after, so a latch that cannot be written never leaves the dispatch unsettled. The text patterns in `quota_exhaustion`, `account_state` and the bridge are removed. Remote text is cut without splitting a character, and a lone surrogate in a host's JSON is replaced on the way in.
- `agentcompass hold --clear ACCOUNT` clears provider holds, quota latches, plan latches and model latches of that account, and `ACCOUNT/MODEL` that model's hold and latch; the gate's refusal and the model-latch exclusion name this command. The script entries `quota_exhaustion.py --clear`, `account_state.py --clear` and `model_latch.py --clear` are removed.
- Answers say what is true: `--no-score` without a profile (or a dry run without `--score`) is no longer reported as a classifier time-out; a workspace held by a running agent names that agent and its state; an automatic deferral no longer offers `--basis`; `score --dry-run` with no cached profile says to run without `--dry-run`; `agentcompass continuation-verdict` runs from a checkout or a wheel under `python -I`.
- Skill and rule text: prohibitions the gate already enforces are removed from the skill documents and host rules, each rule keeps one owner, and `--local-only` and the `unknown` continuation verdict are described as they behave.
- Tray: a pool's reset time shows its soonest counted member whatever the spend. Capacity alerts no longer fail on a window without a reset time.
- Maintainer tools: `audit/dispatch_health.py`, a read-only local dispatch patrol; `audit/router_audit.py` crash fixes; the packaging checks delete their sandbox directories (git's read-only object files were left behind in `%TEMP%` on every run).

## v0.7.11 - 2026-12-02

- Usage collection: Antigravity background polling runs hourly (`usage_core.ANTIGRAVITY_REFRESH_SECONDS = 3600`) regardless of session activity, because each read runs a full `agy -p /usage` CLI session. Cached Antigravity readings stay current for that hour, and retries of an unchanged reading after a window reset follow the same hourly cadence. Manual refresh (`force=True`) still reads immediately; other providers keep their existing cadence.

## v0.7.10 - 2026-11-26

- Antigravity through Paseo (`antigravity-resilient`) launches on the bare model id with a separate `thinkingOptionId` (matching plugin v0.3.0), each model at the options it lists itself (`thinkingOptionIds`); models that take no thinking options (`gemini-pro-orchestrator`, `gpt-oss-120b-medium`) omit `thinkingOptionId`. Direct `agy` CLI callers (`roll` without Paseo, native `invoke_subagent`, Orca, T3) keep naming models `<model>-<effort>` (`account_fleet.agy_cli_model`).
- Discovery (`setup/paseo_dispatch_bridge.mjs`, `live_models`, `tray/model_catalog.py`) preserves each model's `thinkingOptionIds` and `defaultThinkingOptionId`; `auto_bundles` derives one bundle per option; named `<model>-<option>` aliases resolve to the bare model at that option. Earlier stored bundle choices (such as `gpt-oss-120b@medium`) and active `<model>-<effort>` holds continue to apply, and Antigravity telemetry reads either `conversationId` or `sessionId`. Model-scoped holds on `antigravity-resilient` now hold the bare model across its options, matching Claude and Codex.
- Reference data moves to schema 9 (`published/9/`; `published/8/` stays untouched for earlier installs) and drops unused schema-8 keys (`defer_if_reset_within_hours`, `needs_judgment_margin`). Shipped quick-menu defaults (`priority_targets`) are set to **Carbon**, **Opus 5.5**, and **Astra 6.2** (with static `carbon_*` bundles on `antigravity`).
- Fixed: `record` checks the overlaid fleet for free-pool accounts and refuses uncatalogued effort levels when the launch contract offers none; pooled window `refusal_schedule` reports the binding member's reset time; Paseo bridge stops stuck retry loops on workers bound from an unlabeled state (`bound_unlabeled_from`) and `reviveRetryWatch` does not overwrite a completed receipt; `audit/router_audit.py` classifies `specialist:pro` from `specialty`.
- Tray: unified `accounts-override.json` path resolution with `account_fleet.accounts_override_path()`; the quick-menu priority editor recognizes legacy `panel:boost` rules; completed missing English catalog entries.

## v0.7.9 - 2026-11-25

- Tray: the quick-menu editor (**Edit menu…**) lists exactly the models the menu can still take, so every row can be added; the list no longer opens with whole-account rows the menu cannot hold. It has one button, **Add to quick menu**, and shows the answer of each action in its own window. The second form, which set a rule for a chosen target and hours, is removed: the expected reset time is chosen on a menu entry. A priority for a whole account is no longer set from the tray. The first edit keeps the names of the shipped entries.

## v0.7.8 - 2026-11-25

- A Paseo dispatch that `roll` answers `pending` settles itself: its `--watch` process finds the created worker by its label, binds it, settles the dispatch and notifies the parent. The answer is `caller_action: "wait_for_notification"` when a watcher will act after the command returns, and `"run_next_argv"` otherwise; that command (`launch --dispatch-id ... --watch-seconds N`) carries the operation to its end in the foreground.
- A notification is promised only when something will send it: a process the command starts is in no Windows job (`host_job.ends_children`; a launcher's own job is read past), or the tray of this session is running, whose pass restarts a watcher the host ended. Otherwise a launched worker gets the unwatched contract and reports to the parent itself.
- A fallback step (a relaunch, a retry, a replan) runs only from an owner that may launch: the dispatch's watcher, a `roll` of the same task, the tray's pass (`dispatch --dispatch-action reconcile --carry-fallback`). A plain `reconcile` reads and settles. A stopped step or a due retry is taken over only inside the root dispatch's life; past it the chain is closed once and the parent told once.
- A resume whose send or relabel has no known outcome (a timeout, a dropped connection, an unreadable answer, Paseo's `agent_request_outcome_unknown`) keeps the worker bound or puts its labels back; no second worker is created beside it. A resume the host refused is not a deadline failure, and a resume that was never bound leaves its worker reusable.
- The gate routes a Paseo schedule itself: `create_schedule` and `update_schedule` are judged by a plan the gate runs for the schedule's prompt. On Antigravity and Pi the planned route and `notifyOnFinish` are filled in; on Claude Code and Codex the call is refused once with the exact values to repeat. A route the user named passes on its `user_override` record. A schedule's plan is the caller's by any ID that names the session.
- A schedule's route is not checked against the window read now (its runs start at their own times), and an `update_schedule` is judged on the route the schedule ends with: a cleared `model` or another provider asks for the plan's model.
- A Workflow is authorized by `record --trigger workflow --basis "<the user's words>"`: no route and no `--constraint`.
- `plan` without `--hours` asks the classifier for them, as `roll` does.
- A cached pooled usage reading of an earlier shape is collected again by the plan that needs it; no manual `usage --force` after an update.
- Tray: the pre-reset priority menu is the user's own list (settings, **Edit menu…**, kept as `priority_targets` in `accounts-override.json`); each entry offers the expected time to the reset (1, 3, 6, 12 or 24 hours) in the tray menu and in the settings page, and its own cancel while in effect. The editor changes the stored list entry by entry: an entry whose account or model is switched off, and an entry's label, stay.
- A turn a worker starts at or past a resume's deadline is not that resume's send: a resume settled as never bound is not attached to the worker's next turn.

## v0.7.7 - 2026-11-24

- A route the user names is refused only by a fact: a window used up, a confirmed latch, the launch floor, a missing price. The answer is `status: blocked`, `caller_action: tell_user`, exit 2, and names the window, its state and, when known, the time it ends (the row's binding wait over every window that holds it). An estimate never refuses a named route: the full-capacity estimate, the local estimate of a free allowance, a stale or missing reading and the fast-spend estimate launch with one warning. `record` and the re-check before launch read one set of blockers.
- Fast mode: Claude has no fast mode in the product (the paid-usage-credit contract, its data rows and its `+fast` bundles are removed). A named `--fast` on a route that cannot run fast launches in its plain mode with one note; a worker that was started fast on such a route is not resumed, and the answer says to start a fresh one.
- A free pool is an ordinary quota pool: its capacity is the larger of the account's own observation and the shipped maintainer measurement (`plan-templates.json` `opencode.free`), its use is read from `opencode.db` over the bundles that draw it, and the vendor's free-limit error latches the allowance until the reset the vendor states. No hold waits for a person to clear it: every hold ends by a time or an observed fact.
- An account pool (a Magpie pool of several accounts) is priced by each member's own window: own capacity, use and reset, the work split by room, the members as each other's substitutes. The pool is used up only when every member is, and its wait is the earliest refill that holds the work. A cached pooled reading without members is fetched again.
- A wait the router offers is one it can keep: a latched window passes the full-capacity rule before a wait is offered. A candidate held back only by quota waits, `--can-wait-hours` is the one limit, and a wait longer than allowed is a deferral, not a question to the user. A blocked chain owner gives way to the next route.
- Native launches are authorized by a one-use hand-over from `roll` or a standalone record; the gate fails closed on an unreadable registry, matches sessions and audit spawns on recorded facts, and has no model-name rule left.
- The fallback chain: a claim ends with the step that holds it, a relaunch plans the task AgentCompass stored, a relaunch that cannot be made says so to the parent, and a refusal of the local state reaches the parent with its fix.
- Local state of earlier versions: legacy meter fields and `verified: false` are upgraded on read instead of excluding the account.
- The dispatch watcher recovers a lock left by a dead watcher and retries a store that is busy for a moment.
- Tray: a hover text is destroyed with its widget (a line could stay on screen after its list was rebuilt). Both executables and the installer carry the compass icon.
- Removed: the unused `self` dispatch answer, dead helpers and constants in the router scripts, the tray, the audit and the packaging.
- Maintainers: `packaging/experience_run.py` plays a main session's working day through the public entry under account situations, with `audit/experience_report.py` as its report; `AGENTS.md` says what a change within a version carries and what runs once at the release.

## v0.7.6 - 2026-11-22

- `sync_host_globals`: the setup of v0.7.5 stopped with `shutil.Error` when the backup of an Antigravity skill copy it was retiring held a directory link to a folder that no longer exists (found on a machine that had used a checkout). A backup's links are restored as links (`_restore_materialized_skill`) and a link to nothing is left out.
- A retired link is re-created at its earlier target only while that target exists.
- An Antigravity copy is kept only while this version makes it (`SKILLS_TO_CODEX` and a hub skill of that name).
- A removal that fails in `_retire_links_to_nothing` is reported and its entry kept; the setup goes on to the hooks and the manifest.

## v0.7.5 - 2026-11-22

- The GitHub repository is `akiiwa-games/AgentCompass-Router`. Only the repository name and its URLs change (`origin.PRODUCT_REPO`, the project URLs, the installer's product URL, the documents); GitHub redirects the old address, so earlier installs keep finding updates and published data.
- The Windows tray carries a notice whose watcher died (Antigravity on Windows ends a command's processes when it returns, measured 2026-11-21): it runs `dispatch --dispatch-action reconcile` when a pass can change something (`dispatch_registry.needs_reader`, a watcher the bridge would restart, a receipt that proves an unrecorded ending), starts nothing otherwise, and backs off after a pass that changed nothing.
- One end notice per brief: a notice waits until its fallback chain is final, a relaunched attempt is recorded `relaunched` and not announced, and `reconcile` observes a covered failure whichever reader settled it.
- A send whose outcome Paseo reports as unknown is resolved from the parent's timeline; a resend takes a derived message id, 15 minutes after the first send and 60 after the second; after the third the notice is `undelivered` and the parent's next router answer names it once (`undelivered_end_notices`).
- A later dispatch of the same parent silences the earlier notice only once its turn landed (`end_notice.source: continued`, `continued_by`); the "took over" notice is removed.
- A launching claim stays with its `roll`: `missing_agent` leaves a claim in flight alone and `fallback_to_create` acts only on the claim it was given. A removed worker leaves a due notice. A reclaimed watcher lock holds its pid once. A turn that ended on its reply reads as replied after a late close of a tool call it started.
- The installer registers the logon task through `deploy startup` (no execution time limit, priority 4, 20 s delay); the task registered by earlier installers carried Task Scheduler's default 72 hour limit.
- The tray's Integrations page is Hosted Services (托盘托管): the services the tray installs, starts, stops and updates. Gemini Web is no longer one of them: its tray entry, the `gemini-web` skill, the `gemini_web` port and its launcher are removed. `sync_host_globals` removes a managed skill link whose target no longer exists, with its Antigravity copy.
- `tray/services.py` imports the router's dispatch modules on first use.
- The README and `llms.txt` say how AgentCompass differs from an HTTP proxy router.

## v0.7.4 - 2026-11-21

- An answer that refuses, defers or does nothing names what decided it and a way out: `roll`, `plan`, `record`, `dispatch`, the Paseo bridge (`condition` beside `error`) and the gate (what it denied on, and which check it could not make). A flag a stage does not read is said; a plan says when the user's own local settings kept the closest candidates out.
- The stages `select` and `delegate`, `subscription_judge.py` and the flags `--judge` and `--timeout` are removed. A plan decides a near tie by its documented order. `references/judge-workflow.md` is now `references/task-classifier.md`.
- A dispatch cadence is counted from the dispatches that launched, finished ones included, and is priced as a rolling limit. Automatic routing is held to it on every account that declares one; a route the user names launches past it with one warning; a project rule is refused at the limit.
- `roll --resume <id>` resumes a named worker whatever the age of its last dispatch. An account's `cwd_regex` is matched against the directory the worker runs in; an explicit `--resume` of a worker whose directory is unknown on such an account is refused.
- Pi's ChatGPT usage window is named by its length and read by the launch check. Antigravity's three Orchestrator options are scored between their planner and Gemini 4 Hydrogen.
- Nine maintainer scores set to the level the public boards measure (published 2026-11-21; data schema 8).
- Fixed: a store's lock file is no longer written to, so two first users cannot deny each other on Windows; a collection error after completion no longer leaves a dispatch open; `roll --resume --dry-run` answers instead of raising.
- Exit codes that moved: `record --basis` over 400 characters and `record --trigger workflow` without `user_override` exit 1; `record` with a project rule outside `allowed_accounts` is `blocked`, exit 2; `--account` alone is refused; `roll` with route flags refuses a `--constraint` other than `user_override`; a Dot runner's exit 3 with no task id is an error.

## v0.7.3 - 2026-11-20

- A model you name reaches the bundle you named. A bare name (`gpt-5.5`) names that model on every account, whatever prefix an account lists it under; one account being unavailable never blocks another. A name with a prefix (`openai/gpt-5.5`) is obeyed: it names only the bundles that prefix names (the listed spelling, or the account, provider, serving provider or Magpie preset of that id) and is never replaced by the same model elsewhere; when they cannot run, the answer lists each with its reason. A prefix that names no account or provider of your fleet is ignored and the rest is read as the name. Changed against v0.7.2: `openai/gpt-5.5` no longer launches another account's bare `gpt-5.5` while an `openai/gpt-5.5` bundle exists and cannot run; write the bare name when any account will do. Fixed: naming `opencode/deepseek-v4-flash` could launch `deepseek/deepseek-v4-flash` beside it, and `record` rewrote the named model onto the other row.
- A model name with an empty part around `/` (`/gpt-5.5`, `openai/`) is refused with a message instead of being read as the bare name. A temporary priority already stored with such a name stays in the file, matches nothing and ends at its own expiry.
- A `-preview` name is the released row of that name on every provider. A provider that shut its preview endpoint down, and a dated snapshot, keep their own declarations.
- One lookup order for a model spelling in every table (the full id, what follows each `/`, the last segment), so `<preset>/<publisher>/<model>` ids reach their row. A Magpie preset whose id differs from the catalog it serves (`opencode-zen`, `tencent-cloud` and 15 more) is read as that catalog on Magpie accounts only.
- The background Antigravity usage read can no longer open a sign-in page. When agy could not refresh its token (seen with a network failure on the token endpoint, sign-in intact), `agy -p /usage` started an interactive sign-in and opened the browser twice per collection pass. The read is now held to one process, which refuses the start of the browser, and a read that reached its time limit is not run again.

## v0.7.2 - 2026-11-19

- A model name reads the row its provider really serves (`accounts.json` `provider_names`, cited declarations). A name whose maker moved it to a newer dated snapshot reads the new one on any provider and with no provider known: DeepSeek's `deepseek-v4-pro` reads `deepseek-v4-pro-0813`; `deepseek-v4-flash` and `deepseek-v4.1-flash` read `deepseek-v4.1-flash-1017`. A spelling with an effort, a date, `-latest` or `-preview` reads the same row.
- A provider whose own listing names another dated snapshot keeps its own declaration (OpenCode's and Vivgrid's `deepseek-v4-flash`, listed as the `-0731` weights, has no row there); a listing that only repeats the name reads the maker's default. DeepSeek's repository ids (`deepseek-ai/DeepSeek-V4-Pro`, `-V4-Flash`, `-V4.1-Flash`) keep the weights they hold. Google's retired `gemini-3.1-flash-lite-preview` has no row; Mistral's two spellings of the Ministral 3 models are one row.
- What you stored is read on the row it meant: a model's checkbox under its earlier id, a manual score keyed by a moved name (it follows the name; a key naming the dated row wins for that row), temporary priorities and quick reset-priority targets. Your files keep their keys. Names that became one model and hold different choices leave it unchecked, and `agentcompass doctor` lists them.
- Every pair the Cindy catalog offers is covered (399 of 399); the eight known gaps of a provider serving other weights than the row are closed. The data schema stays 8: v0.7.1 accepts the published set and ignores the new table.
- Tray quota cards: an account out of automatic routing says so in one wording; a title that says a state no longer cuts the reading time, and a long title wraps; an account whose plan has no capacity says whether the plan could not be read or has no capacity data, instead of "Mode B".

## v0.7.1 - 2026-11-19

- A route you name (`--provider/--account/--model/--effort --basis`) launches past the automatic-routing switches (`allowed_accounts`, an unchecked model); facts still refuse it. The gate governs dispatch, not messages to a running worker.
- Reference data the maintainer publishes between releases reaches installs again: `published/<schema>/` on `main`, accepted before use, with the shipped set as fall-back. Off switch: `AGENTCOMPASS_PUBLIC_DATA=off`. The boards are still read once per release.
- Every model and effort the launch table and the Cindy and Magpie gateways offer has a value by a declared method or is on a known-gap list of a closed set of kinds; no inversion across effort or size. Fleet fits are frozen per release, so adding a model changes only its own rows.
- Gemini 4 Neon (Antigravity). `gpt-6-pro` is GPT-6 Astra at one operating point above Max with a 600 s response floor. The calibration panel takes `muse-spark-1.3` for `deepseek-v4.1-flash-free`. The aliases `gemini-4-pro` and `gemini-4-ultra` are removed.
- Scores and model checkboxes written under a name v0.7.0 resolved differently are kept (manual scores schema 4).
- On Windows no launch passes a value through `cmd.exe`: a `.cmd` launcher is started as the program it runs.
- The tray asks the host for model lists every six hours in the background instead of every ten minutes.

## v0.7.0 - 2026-11-18

- Level 3 of each facet's score scale is the calibration panel's best measured value instead of the anchor model; a level above 3 is shown as its number. Manual scores move to schema 3: the shipped ones and your own are converted by a declared rule so that each stands for the same value as before.
- Reference data ships with the version: the between-release public data channel is removed and nothing is fetched at run time.
- Settings written by earlier releases (account choices, host-rules overlays, removed providers, Usage Float autostart, manual scores) are carried into the current shape when read instead of being refused; `agentcompass doctor` lists only what needs you.
- Reference data rebuilt on 2026-11-18: the calibration panel adds `gpt-6-sol` and `grok-4.6` and drops `mimo-v2.6-pro` and `qwen3.8-max`; `qwen3-max` is removed.
- A manual responsiveness level bounds the other efforts, as a manual ability level already did.

## v0.6.8 - 2026-11-18

- GPT-6.2 Astra and GPT-6.2 Sol (`gpt-6.2-astra`, `gpt-6.2-sol`, released 2026-11-17) are in the shipped model data beside GPT-6 Astra and GPT-6.1 Sol, with their list prices, their Artificial Analysis readings and Codex and Pi bundles.
- The Artificial Analysis source reads the page's current record shape; it read no record after the page changed.

## v0.6.7 - 2026-11-17

- The classifier answers one of 11 work kinds with a depth (and an optional second kind); the four category demands are projected from a declared signature table instead of being asked one by one. The `divergence` category is renamed `creativity`.
- Aesthetics levels 2 and 3 also ask image recognition. Manual scores move to schema 2; `agentcompass score suggest` lists manual scores that differ from measured boards.
- After a watched launch, `roll` tells the coordinator to finish independent work and end its turn instead of polling in a shell.
- Ledger and dispatch rows written by earlier versions carry the old profile; `agentcompass doctor` lists them.

## v0.6.6 - 2026-11-17

- The default context rotation threshold rises from 2M to 4M carried tokens (the quota-saving preset from 1.5M to 3M), so workers are replaced less often.
- `roll` resumes an idle worker of the parent under the threshold that passes the gate checks for an explicit chain, the same brief or the same `--workspace`; an explicit `--resume` works across a different routed bundle with a warning and refuses a busy, worn or gated worker with a `blocked` result. The rules tell sessions to send follow-up work back to the worker holding its context.

## v0.6.5 - 2026-11-17

- The one-click update no longer fails when the anonymous GitHub API quota is used up: it reads the latest release from the release page instead, with the same SHA-256 check. Periodic checks send conditional requests and wait after a refusal.
- `codex exec` from a shell is a quick call like `claude -p`, and the spawn gate no longer reads it as a worker launch.

## v0.6.4 - 2026-11-17

- The spawn gate no longer blocks Claude Code's built-in tool agents (`web-fetch`, `statusline-setup`, `claude-code-guide`): calling one launches no worker. A project or user agent definition that takes one of those names is still a launch. The default rules name the same exception.
- `orca orchestration worker-start -h` and `codex exec -h` ask for help and are no longer read as launches.

## v0.6.3 - 2026-11-16

- Google Gemini Decision 1 (Decisions API) is a selectable task classifier (`scorer_type: gemini_decision`, key `gemini_api_key` or `GEMINI_API_KEY`). It bills input tokens, so it runs only when chosen.

## v0.6.2 - 2026-11-13

- The installer starts the tray through its scheduled task and no longer turns on Inno Setup's RedirectionGuard: a tray or setup run started by the installer could not follow the skill links (`WinError 448`), which stopped Usage Float and the installer's own setup run.
- The Windows Sandbox check follows v0.6.0 routing and asserts that no installer-started tray carries RedirectionGuard.

## v0.6.1 - 2026-11-13

- A task marked `needs_visual` or `needs_gui` requires a model that takes image input at every `tool_operation` level, not only at level 3.
- An update applies an earlier `agentcompass setup` again (skill links, rule blocks, an installed gate hook); a machine that was never set up is left alone.
- `agentcompass setup --yes` no longer writes an account back into the allowed list that the user had taken out.
- The installer waits for a stopped tray to release its files; when it cannot continue it changes nothing and starts the tray again.
- `agentcompass doctor` names the right fix for a leftover `route-agent-work` skill link.

## v0.6.0 - 2026-11-13

- Top-level (level 3) demands are capped at the best measured model, not at the anchor, so a model above the anchor is credited on the hardest tasks. A change of the calibration panel stops a data refresh until it is accepted.
- Adding a model is a data edit: per-model facts moved from code into `references/accounts.json`, and `agentcompass data refresh --model <id>` merges only that model's measurements on the shipped scale.
- Gemini 4 Hydrogen joins the catalogue, scored from public boards.
- Antigravity Ultra: the Claude / GPT quota windows were sized at 5x / 20x the Pro figure, about fifty times too large. Ultra 20x now uses a maintainer measurement (about $24 per 5 hours and $48 per week at list prices); on Ultra 5x the capacity is unknown and those bundles leave automatic routing. The Gemini windows are unchanged.
- The continuation verdict says "same worker" only when a new turn to that worker would be admitted; otherwise it says to roll and names the reason.
- The spawn gate reads a shell call in the dialect it runs in and decides from the program each command runs.
- Public reference data moves to schema 4: v0.5.1 and earlier keep their last data set until they update.
- `agentcompass score list|set|clear` starts again; CI runs the fast test suite on every pull request.

## v0.5.1 - 2026-11-13

- A dollar API key shows the dollars it has spent (read from the key's own spend endpoint, no completion request); a budget is a balance that does not recover. Self-built harness keys are found without a network call.
- A dispatch's quota reservation is released when the worker ends; a watched worker sends one end notification.
- One tray switch per account decides whether it takes part in routing; every exclusion shows its reason.
- Old local state shapes are named by `agentcompass doctor` instead of being read silently.
- CLI updates run while sessions stay open; a failed release check stops the update; `agentcompass data --refresh` validates a fetched set again.

## v0.5.0 - 2026-11-12

- One scoring: four categories (creativity, coding, aesthetics, tool operation) fitted to the task's need and capped at the target, minus the quota economy. The older floors, tier gates and exchange-rate pricing are removed.
- Category scores and plan capacity come from cited public data; plans are read from each account, never assumed.
- `roll --workspace` takes a directory with one writer per directory; context rotation follows `rotate_after_carried_tokens`; completed dispatches record ground truth.
- Tray: a scores page with manual scores, strategy presets, quota-line views.

## v0.4.5 - 2026-11-10

- A failing tray component no longer rolls the installed app back; failures are written to the tray error log.
- Claude Fable 5.2 joins the catalogue (not auto-routed on metered accounts without a cited price).
- `roll --can-wait-hours`; `--workspace` implies `--local-only`; `--allow-concurrent` and `--wait` removed.
- README rewritten around the quota recovery line.

## v0.4.4 - 2026-11-10

- `roll` retries transient failures and switches to the next-best model by itself; failing providers are held out of dispatch.
- The dispatch gate recognises sub-agent launches behind MCP prefixes and authorizes `Workflow` and Paseo schedules.
- Global rule files carry a short pointer to the skill instead of the full dispatch procedure.

## v0.4.3 - 2026-11-09

- Failed usage readings retry after 2 minutes, doubling up to the normal interval.
- Quota, Integrations and Scoring & Capabilities pages repaired (remaining-quota bars, reading times, update badges, display scale).

## v0.4.2 - 2026-11-08

- Every task judgement comes from the classifier; an unavailable classifier blocks `roll` instead of guessing.
- Each account has one state (`ready`, `plan_inactive`, `usage_failing`, `auth_failed`) shared by `plan`, `roll` and the tray.
- One model resolver, step-down within what the provider dispatches, and named models are never silently replaced.

## v0.4.1 - 2026-11-07

- New `realtime_loop` task flag and per-effort responsiveness from community measurements keep slow-per-turn models away from live-loop tasks.

## v0.4.0 - 2026-11-06

- Incremental Windows updates: the installer carries only the runtime and updates download a small code package, with automatic rollback if it fails to start; the full installer is used only when the runtime changes.
- A review brief is never resumed on the worker that wrote the work.
