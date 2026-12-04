AgentCompass v0.7.13 makes the two automatic-routing switches hold for workers that already exist, and closes the LiWork paths that went around them.

- **A switched-off route takes no new work on an existing worker.** An account outside `allowed_accounts` and a model unchecked in model management were read only when a worker was chosen; a worker already running on them kept getting turns. Now a parent's new turn to its own idle worker on such a route and `roll --resume <agent_id>` are refused (`cause: resume_worker_out_of_routing`), and the continuation verdict says `roll`. Stopping a worker is never refused.
- **The user's naming still reaches past the switch.** `roll --resume <agent_id> --provider <provider> --account <account> --model <model> --basis "<their words>"` continues that worker; the decision keeps the words.
- **LiWork continuation and launches are read by the gate.** `orca|liwork orchestration send --to dispatch:<id>` is a new turn to that dispatch's worker and is refused on the same condition, from the route LiWork started the worker on; when LiWork does not answer, nothing is refused. `orchestration worker-start` and `agent launch` are read as launches under both names of the CLI; only `orca` was read before.
- **Local-only work stays off the ChatGPT Web consultation.** It receives the brief off this machine. The mark is reference data and reached installs through the data channel on 2026-12-04.
- **Tray.** The capacity scan keeps one scratch folder in the system temporary directory instead of leaving one behind per scan, and removes what a killed scan left there. The model checkbox hover says what an unchecked model now means for a worker already on it.

The full list is in the [changelog](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.13/CHANGELOG.md).

Verified on the released tree: full regression (`pytest -n 4`: 3103 passed, 5 skipped; the nine cadence tests that still marked their work local-only were corrected and re-run with their file, 74 passed, and one test that failed on a child-process crash passed when run alone); able-to-fail recorded per rule in the version's commits; routing contract and doc checks (`check_router_contract.py`, `agentcompass/test_docs.py`); `packaging/verify_release.py --with-windows-sandbox` (11/11 PASS: privacy check, foreign-machine check F01 to F13, zero-dispatch check, gateway coverage, the published reference set and its released readers, the `setup/`, `skills/agent-compass/scripts/`, `tray/` and usage-float suites, and the Windows Sandbox installer check W01).

The Windows tray installer is unsigned; Windows SmartScreen may warn on first launch. See [packaging/SIGNING.md](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.13/packaging/SIGNING.md).

Status: alpha. Accounts come from discovery on your machine; choose which ones take part in the tray.
