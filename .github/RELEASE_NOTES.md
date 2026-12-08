AgentCompass v0.7.15 makes the Gemini app's Task mode a route for work on a local repository, and keeps accounts in routing when the page their usage is read from is not open.

- **The Gemini app's Task mode reads unpushed work.** With a private transfer repository set in the tray, `roll` can give a Task the files of a commit that is not public: the job branch is pushed right before the send, the app imports it, and the branch is removed when the run ends. The Gemini account needs GitHub linked and Google's GitHub app installed on that repository. Bounds: 100 MB and 5,000 files per job.
- **Its changes come back checked.** A returned file is written only when the Task reports the git tree of the files it received and that equals what was pushed.
- **An account stays routable while its usage page is closed.** The Gemini app's allowance is read only while its browser runs. The account now stays a candidate on its last reading; a window past its reset is treated as renewed, and `plan`, `roll` and the tray say that this is an assumption.
- **Task hours are the measured ones.** The classifier budgeted 2 or 4 hours for work that runs about a quarter of an hour, so a small plan's five-hour window looked too small for its stronger models and they were left out. The bands now carry the measured active time (0.13 to 0.62 hours).
- **Quota is priced per account.** A window's price reads its own account's quota only; an account with room no longer makes another account's scarce quota look cheap.
- **No more console windows from the tray.** Reading the Gemini app's usage opened a terminal window every few minutes; it no longer does.
- **The classifier knows which system this machine runs.** Work that needs another operating system is no longer held on this machine.
- **Tray: a failed quota refresh says so.** The card shows "refresh failed" with the reason and the next step on hover; a rejected login points to the provider's own sign-in.
- **The installer is checked on a fresh GitHub Windows runner** before every release: install, use, uninstall.

Upgrade notes: reference data moves to schema 11; nothing to do. The Gemini route still needs the separate gemini-web tool.

The full list is in the [changelog](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.15/CHANGELOG.md).

Verified on the released tree: full regression (`pytest -n 4`: 3279 passed, 5 skipped), and after the last merges the `skills/agent-compass/scripts/` suite again (three test failures fixed: a two-pool reset test that asserted the removed cross-account pricing, a clock read twice in one plan test, and a mock that returned no row value; their tests re-run green); able-to-fail sampled over the version's gate and rule tests (19 mutations: 18 red, 1 stayed green, a missing case of the import-refusal test, listed for the next version); `packaging/verify_release.py` (privacy check, foreign-machine check F01 to F13, zero-dispatch check, gateway coverage, the published reference set and its released readers, and the `setup/`, `skills/agent-compass/scripts/`, `tray/` and usage-float suites, all PASS); the installer's install, use and uninstall check on a GitHub Windows runner (`release.yml` job `installer-check`).

The Windows tray installer is unsigned; Windows SmartScreen may warn on first launch. See [packaging/SIGNING.md](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.15/packaging/SIGNING.md).

Status: alpha. Accounts come from discovery on your machine; choose which ones take part in the tray.
