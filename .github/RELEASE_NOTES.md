AgentCompass v0.7.24 removes the ChatGPT Web bridge and the Pro consultation, reconnects Dot through its own Chrome profile and reads the new Antigravity sign-in entry.

- The ChatGPT Web service, the `chatgpt-pro-consult` skill and the second opinion on read-only reviews are gone. An update removes the skill links AgentCompass installed and leaves folders you made yourself alone.
- Dot no longer needs that bridge. The tray keeps a separate Chrome profile for it. After updating, sign in to ChatGPT once with the button on the Dot2API card; later address changes reconnect on their own.
- Dot reconnection waits for the page before it judges the sign-in, never closes a sign-in window you have open, and does not run twice when the tray and the panel both try.
- Antigravity is read as signed in again with agy 1.5.30 and later, which keep a new sign-in under another keyring entry (#3). Before, the plan could not be read and Antigravity left automatic routing.
