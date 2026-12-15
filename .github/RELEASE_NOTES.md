AgentCompass v0.7.21 adjusts routing to the pace of subscription usage and makes fallback more reliable.

- Routing weighs how much of a quota window a task would use against how much time will have elapsed. A fresh reading of a full window that starts on first use now counts as available capacity.
- OpenCode Go uses the limits reported by its Console. Existing model choices follow the same served model after the DeepSeek V4.1 Flash update.
- The task classifier skips exhausted accounts and briefly pauses failed backends. It can use OpenCode Go as a fallback, and Jev accepts a key file through `TYPESAFE_KEY_FILE`.
- When a Paseo status check times out, AgentCompass keeps completed replies and waits for confirmation before launching a replacement worker.
