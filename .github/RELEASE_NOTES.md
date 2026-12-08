AgentCompass v0.7.14 lets work on a local repository go to the runners that work on a computer of their own, and puts ChatGPT Web to use as a second reader of reviews.

- **Work on a `--workspace` can leave this machine.** `--workspace` no longer marks work local-only. The classifier answers whether the work needs the repository's files (`needs_repo_files`) and whether it must run here (`local_only`); a runner takes the work as its declared abilities allow. `--local-only` still keeps work on this machine.
- **A private transfer repository carries commits that are not public.** Set it in the tray (Private Transfer Repo). `roll` then pushes the files of the commit that may leave as one parentless commit on a branch of its own, only to a repository seen to be private, and removes the branch when the result is collected or after 24 hours. Credential files, untracked files, the history and commit messages are never pushed. `roll --dry-run` shows what would be pushed. Without the setting nothing changes.
- **The Dot's changes come back checked.** A change returns as one patch on the `dot-returns` branch and is written only after its size, sha256 and resulting tree match what was sent.
- **Reviews get a second opinion.** A dispatched read-only review is also sent to the advisor route (ChatGPT Web) while its allowance has a free seat; the answer arrives as a message. `--no-second-opinion` declines it.
- **ChatGPT Web and the Gemini app's Task mode are routes the router can find, price and launch**, each with honest readiness and its own allowance. The Gemini route needs the separate gemini-web tool and fetches public repositories only.
- **Routing.** A route that draws on no quota window goes first among equals. A pooled account at its own limit is no longer chosen because its pool shows room.

Upgrade notes: a caller-supplied `task.profile` must now carry `needs_repo_files`. A working Dot leaves routing once after the update, until the tray has registered its plugin again.

The full list is in the [changelog](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.14/CHANGELOG.md).

VERIFICATION PENDING

The Windows tray installer is unsigned; Windows SmartScreen may warn on first launch. See [packaging/SIGNING.md](https://github.com/akiiwa-games/AgentCompass-Router/blob/v0.7.14/packaging/SIGNING.md).

Status: alpha. Accounts come from discovery on your machine; choose which ones take part in the tray.
