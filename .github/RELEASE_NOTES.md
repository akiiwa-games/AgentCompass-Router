AgentCompass v0.7.23 adds Claude Opus 5.6 and Sonnet 5.6, prices quota with a single pressure formula and tightens worker cancellation and failure recording.

- Claude Opus 5.6 and Sonnet 5.6 are in reference schema 13, for Claude and Pi accounts at their five launch efforts. Facets that no public leaderboard lists are marked as estimates.
- Quota cost is now the task's demand level times a squared pressure adjusted for the task's relative spend. A window under its recovery line still has a price, and a nearly used-up window is held back earlier.
- On Windows, cancelling a CLI worker ends its whole process tree, including right after launch. If the host does not let AgentCompass own that tree, the launch is recorded as failed and no worker starts.
- A provider failure that reaches the completion watcher after a live status check saw the same error is now recorded once, so the account is held instead of chosen again.
- On a busy machine a running Paseo daemon is no longer taken for offline, which had skipped the tray's due notices and could send a worker to the CLI instead of Paseo.
- The README and tray wording about the quota recovery line and the frozen calibration panel matches the new behaviour.
