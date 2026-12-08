AgentCompass v0.7.14 lets work on a local repository go to the runners that work on a computer of their own, and puts ChatGPT Web to use as a second reader of reviews.

- **Work on a `--workspace` can leave this machine.** `--workspace` no longer marks work local-only. The classifier answers whether the work needs the repository's files (`needs_repo_files`) and whether it must run here (`local_only`); a runner takes the work as its declared abilities allow. `--local-only` still keeps work on this machine.
- **A private transfer repository carries commits that are not public.** Set it in the tray (Private Transfer Repo). `roll` then pushes the files of the commit that may leave as one parentless commit on a branch of its own, only to a repository seen to be private, and removes the branch when the result is collected or after 24 hours. Credential files, untracked files, the history and commit messages are never pushed. `roll --dry-run` shows what would be pushed. Without the setting nothing changes.
- **The Dot's changes come back checked.** A change returns as one patch on the `dot-returns` branch and is written only after its size, sha256 and resulting tree match what was sent.
- **Reviews get a second opinion.** A dispatched read-only review is also sent to the advisor route (ChatGPT Web) while its allowance has a free seat; the answer arrives as a message. `--no-second-opinion` declines it.
- **ChatGPT Web and the Gemini app's Task mode are routes the router can find, price and launch**, each with honest readiness and its own allowance. The Gemini route needs the separate gemini-web tool and fetches public repositories only.
- **Routing.** A route that draws on no quota window goes first among equals. A pooled account at its own limit is no longer chosen because its pool shows room.

Upgrade notes: a caller-supplied `task.profile` must now carry `needs_repo_files`. A working Dot leaves routing once after the update, until the tray has registered its plugin again.

The full list is in the [changelog](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.14/CHANGELOG.md).

Verified on the released tree: full regression (`pytest -n 4`: 3249 passed, 5 skipped; two failures were fixed, one in `roll --dry-run` and one in a scanner's list, and their files re-run, 114 passed); able-to-fail recorded per rule in the version's commits; routing contract and doc checks (`check_router_contract.py`, `agentcompass/test_docs.py`); `packaging/verify_release.py --with-windows-sandbox` (privacy check, foreign-machine check F01 to F13, zero-dispatch check, gateway coverage, the published reference set and its released readers, and the `setup/`, `skills/agent-compass/scripts/`, `tray/` and usage-float suites: 10/10 PASS; the Windows Sandbox installer check W01 did not start in that run because the Inno Setup installer was missing from the machine's temporary tools folder, and passed when run again on its own with the installer in place, 0 failed assertions).

The Windows tray installer is unsigned; Windows SmartScreen may warn on first launch. See [packaging/SIGNING.md](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.14/packaging/SIGNING.md).

Status: alpha. Accounts come from discovery on your machine; choose which ones take part in the tray.
