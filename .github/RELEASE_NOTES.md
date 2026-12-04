AgentCompass v0.7.12 fixes the dispatch errors of the last week at their causes and removes the last places where code read failure text with a regex.

- **A launch from an archived Paseo session is refused before anything is sent.** The bridge checks the parent first and `roll` answers `parent_agent_archived` with the way out (roll from an open session, or unarchive it); it used to end as `host_creation_failed:unknown`. A launch the host refused before sending is kept on the dispatch as `not_sent`: it is not a worker failure, enters no fall-back and counts as no launch.
- **CLI dispatches are settled by their worker's process.** A `cli` claim records the process it started: when it has exited the dispatch is `completed` and its workspace is free, and while it runs the claim is renewed past the 10-minute lease. A process that cannot be read keeps the lease behaviour.
- **Failure text is read by the classifier, never matched by a regex.** The bridge names a create failure from structured fields only; one no field names is classified from Paseo's message, with the same consequence on a create failure and on a failed turn. No answer is `unknown` and cools nothing. A definitive create failure is settled first and its latches are written after.
- **One manual clear.** `agentcompass hold --clear ACCOUNT` clears the account's provider holds and its quota, plan and model latches; `ACCOUNT/MODEL` clears that model's hold and latch. The gate's refusal and the exclusion texts name this command.
- **Answers say what is true.** `--no-score` without a profile is no longer reported as a classifier time-out, a workspace held by a running agent names that agent and its state, and an automatic deferral no longer offers `--basis`.
- **Skill and rule text.** Prohibitions the gate already enforces are removed from the skill documents and host rules; each rule keeps one owner.

The full list is in the [changelog](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.12/CHANGELOG.md).

Verified on the released tree: full regression (`pytest -n 4`: 3101 passed, 5 skipped, and one stale assertion of `setup/test_onboard.py` corrected and re-run with its file, 64 passed); able-to-fail recorded per rule in the version's commits; routing contract and doc checks (`check_router_contract.py`, `agentcompass/test_docs.py`); `packaging/verify_release.py --with-windows-sandbox` (11/11 PASS: privacy check, foreign-machine check F01 to F13, zero-dispatch check, gateway coverage, schema 9 published reference data check against released readers, `setup/`, `scripts/`, `tray/` and `usage-float/` suites, and Windows Sandbox installer/GUI/uninstall check W01).

The Windows tray installer is unsigned; Windows SmartScreen may warn on first launch. See [packaging/SIGNING.md](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.12/packaging/SIGNING.md).

Status: alpha. Accounts come from discovery on your machine; choose which ones take part in the tray.
