AgentCompass v0.7.26 fixes finished workers whose result never came back to the session that dispatched them.

- A main session in Paseo that waited for about an hour, or whose host restarted, no longer misses the result. Paseo unloads such a session, and AgentCompass took it for gone. This affected every worker that reports through Paseo, Dot and Gemini Task included.
- When Paseo cannot take a Dot or Gemini Task notice at first, AgentCompass tries again under a new message ID after 15 and 60 minutes. A notice that still fails is listed in the session's next `agentcompass roll` answer.
- Claude Code and Codex sessions in a plain terminal cannot be messaged. `roll` no longer promises them a notification for Dot; for Dot and CLI workers it gives a command to run in the background, whose end wakes the session.
- **If you are still on v0.7.24, download `AgentCompass-tray-setup.exe` below and run it once**: its tray cannot start, so the one-click update is not available there.
