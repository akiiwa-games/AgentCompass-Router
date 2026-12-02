AgentCompass v0.7.11 changes background Antigravity usage polling to an hourly cadence while keeping manual refreshes immediate.

- **Hourly Antigravity background polling.** Because each Antigravity quota read invokes a full `agy -p /usage` CLI session, `usage_core.provider_poll_seconds("antigravity")` now returns `ANTIGRAVITY_REFRESH_SECONDS` (`3600` seconds) regardless of session activity. Cached Antigravity readings stay current for that hour, and post-reset retries of an unchanged reading follow the same hourly cadence. Manual refreshes (`force=True`) still read immediately; all other providers keep their existing polling cadence.

The full list is in the [changelog](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.11/CHANGELOG.md).

Verified on the released tree: full regression (`pytest -n auto`: 3070 passed, 5 skipped; 4 CPU-saturation timing tests re-ran 4/4 passed standalone); able-to-fail check on `test_usage_core_safety.py::UsageSafetyTests::test_antigravity_reads_hourly_whatever_the_activity_and_manual_refresh_is_immediate`; routing contract and doc checks (`check_router_contract.py`, `agentcompass/test_docs.py`); `packaging/verify_release.py --with-windows-sandbox` (11/11 PASS: privacy check, foreign-machine check F01 to F13, zero-dispatch check over 13 surfaces, gateway coverage, schema 9 published reference data check against released readers, `setup/`, `scripts/`, `tray/` and `usage-float/` suites, and Windows Sandbox installer/GUI/uninstall check W01).

The Windows tray installer is unsigned; Windows SmartScreen may warn on first launch. See [packaging/SIGNING.md](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.11/packaging/SIGNING.md).

Status: alpha. Accounts come from discovery on your machine; choose which ones take part in the tray.
