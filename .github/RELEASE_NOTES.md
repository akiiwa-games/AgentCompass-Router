AgentCompass v0.7.25 fixes the tray of v0.7.24, which closed at once on every machine.

- **If you installed v0.7.24, download `AgentCompass-tray-setup.exe` below and run it once.** The tray cannot start there, so its one-click update is not available. Your settings, accounts and scores are kept. From v0.7.23 or earlier the one-click update works as usual.
- The cause was a module loaded before its folder was on the search path. The release check now starts the installed tray and requires it to stay up, so a build whose tray cannot start is not published.
- `agentcompass roll --dry-run` now says when the chosen route has to wait for a quota reset.
