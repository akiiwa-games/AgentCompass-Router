AgentCompass v0.7.18 adds OpenCode Go subscription support and Magpie vendor metering.

- A Paseo custom provider extending OpenCode advertises its Go models through `additionalModels`; discovery reads them, and the collector settles the Go account from the Console meters (5h / 7d / 30d dollar windows), so Go models dispatch on their subscription instead of the free allowance. Usage Float shows each Go window separately with its remaining dollars.
- Magpie gateways can meter extra vendors each publish: every vendor the gateway reading names becomes its own account with the gateway's published windows, priced by a locally declared credit rate when given.
- In the tray model panel, Pi's Codex models stay visible under their own account even while the native Codex account is off.
