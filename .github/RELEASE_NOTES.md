AgentCompass v0.7.27 gives read-only remote audits the history and files they were missing.

- A read-only audit sent to the Dot or Gemini Task with `--workspace` (and, if you like, `--base-ref`) now includes the diff from the baseline commit, and any read-only files you attach with `--file`. File labels keep non-ASCII names and never show your OS user name. Clean commits that are already pushed are still fetched as before.
- The task classifier sees which files are attached, by redacted label, and keeps a task on this machine when it needs host-only MCP servers or tools, local files or skills that were not attached, binaries that cannot be sent, or history across several branches. Reference data schema 13 ships the updated classifier cases.
- A read-only remote worker that stops with `BLOCKED / needs_input` is now recorded as blocked and waiting for input, not as a failure, and the dispatch health report lists it separately. Write tasks and tree checks are as strict as before.
