AgentCompass v0.7.16 decides each launch on a quota reading taken for it, and stops choosing an account whose turns keep failing on quota or sign-in.

- **A launch reads the quota it is decided on.** The chosen route's quota is collected right before the launch (at most 20 s). If the fresh reading refuses it, the same `roll` picks the next route; a relaunch after a failed attempt does the same.
- **A failed sign-in holds the account.** When a worker's turn ends because the provider or gateway cannot authenticate the account, the account takes no work for six hours or until it replies again. The tray card says where to sign in again.
- **Later worker turns count.** A turn you give a dispatched worker later (`send_agent_prompt`) that fails on quota or sign-in is recorded like a first turn, so the router stops choosing that account.
- **A refused CLI worker counts too.** A worker started without Paseo that exits on the provider's refusal (a payment past due, a used-up quota) is recorded, so the router stops choosing that account.
- **Named routes in the tray.** The decision list shows the routes a session named itself, with the router's own choice.
- **Gateway pools are not read as free.** A Magpie pool member that shows room no longer releases a used-up quota before its reset.
- **Dot work comes back without hand steps.** A patch the Dot returns is checked against the commit it was given and written by `next_argv`; a rate-limited status read is reported as still open.
- **Reference figures are fixed values** with source and date, and can be overridden locally in `reference-overrides.json`. `agentcompass data refresh` is gone.
- **Setup:** keeps your proxy variables; writes global rules only inside its marked block and leaves a block you edited alone.
- **Paseo bridge** on `@getpaseo/client` 0.20.0 and `ws` 8.23.1.

Upgrade notes: reference data moves to schema 12; nothing to do. If you used `agentcompass data refresh`, figures are now edited by the maintainer and shipped with releases; local choices go in `reference-overrides.json`.

The full list is in the [changelog](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.16/CHANGELOG.md).

Verified on the released tree: full regression (`pytest -n 4`: 3118 passed, 6 skipped; two CLI tests that stubbed no executable check fixed and re-run green); each rule and gate change of the version carries its able-to-fail run in its commit; `packaging/verify_release.py` (privacy check, foreign-machine check F01 to F13, zero-dispatch check, gateway coverage, the published reference set and its released readers, and the `setup/`, `skills/agent-compass/scripts/`, `tray/` and usage-float suites, all PASS); the installer's install, use and uninstall check on a GitHub Windows runner (`release.yml` job `installer-check`).

The Windows tray installer is unsigned; Windows SmartScreen may warn on first launch. See [packaging/SIGNING.md](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.16/packaging/SIGNING.md).

Status: alpha. Accounts come from discovery on your machine; choose which ones take part in the tray.
