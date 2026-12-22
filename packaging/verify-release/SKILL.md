---
name: verify-release
description: >
  Pre-release behavioral verification for AgentCompass (router + tray).
  Installs from the built release artifacts (wheel and Inno Setup installer) into clean,
  foreign-looking machine profiles and, for the installer, a fresh GitHub Windows runner (Windows Sandbox
  stays a tool to run by hand), proving user-visible behaviors before tagging or syncing to another computer.
---

# Release Verification Skill (`verify-release`)

Verify **AgentCompass** (router + tray) from its packaged artifacts in a clean, foreign-looking machine profile, and the installer on a fresh GitHub Windows runner, before cutting a release or syncing to a second host (`LITTLESPRING` / `LS`).

## Principles (pstack)

1. **Test behavior, not implementation** (`principle-test-behavior-not-implementation`): invoke the installed `agentcompass` console script, `router_gate_hook.py`, `router_data` / `router_window`, and `AgentCompass.exe` against local HTTP fixtures and fake provider CLIs.
2. **Prove it works from packaged artifacts** (`principle-prove-it-works`): build the `.whl` and `AgentCompass-Setup-X.exe` from an isolated git copy, install the wheel into a fresh venv (the installer on a fresh runner, see 2; by hand also a Windows Sandbox guest), and verify that `site-packages` (never the repo checkout) is executing.
3. **Never touch the real user profile**: all non-guest harnesses run inside throwaway `HOME`/`USERPROFILE`/`ROUTER_STATE_DIR` directories with `sitecustomize.py` network interception (`sandbox_net.json`) and verify `real_state_snapshot()` is unpolluted afterwards.

## Environment & Prerequisites

- **OS:** Windows 10/11 with Python 3.11+ (`python -X utf8`), the dev and tray extras, Git and Node.js (`node`) on `PATH`. The offline Usage Float fixture needs a local `usage-float/` Git checkout.
- **Installer check:** runs on a GitHub Windows runner (`installer-check` job of `release.yml`), nothing to enable here. Optional by hand: Windows Sandbox (`wsb.exe`) enabled and the Inno Setup installer staged under `%TEMP%\agentcompass-tools\innosetup-*.exe`.
- **No live credentials or network required:** provider HTTP (`chatgpt.com`, `api.anthropic.com`, `raw.githubusercontent.com`, `cloudcode-pa.googleapis.com`, Magpie gateway) and CLIs (`claude`, `codex`, `agy`) are served by local fixtures inside each harness.

## How to Run

### 1. Fast Foreign-Machine + Zero-Dispatch Suite (every pre-release iteration)

```powershell
python -X utf8 packaging/verify_release.py
```

This runs:
- `packaging/foreign_machine_check.py`: builds the wheel, installs into a clean venv, and executes `F01`–`F15` across foreign profiles (`--only F10` runs one feature; F09 always runs). F11 checks Oh My Pi logins, F12 tray updates, F13 product layout, F14 remote delivery and Gemini Task, and F15 local Paseo IPC and Windows job behavior. Non-Windows hosts report the job checks as not executed.
- `packaging/zero_dispatch_check.py`: verifies every dispatch surface (`D01`–`D13`) from the installed wheel.
- One repository-wide `pytest` regression (capped at 8 local xdist workers by default; override with `--pytest-workers N|auto`), then the separate Usage Float tests when installed. Each step's full stdout and stderr are written under `logs/` inside the run report directory.

### 2. Installer check before a tag (GitHub Windows runner)

Push the release commit, then:

```powershell
gh workflow run release.yml --ref main
```

The job to read is `installer-check`: it installs the built `AgentCompass-tray-setup.exe` on a fresh runner, uses it and uninstalls it (job summary or the `installer-check-report` artifact; the report lists what a runner leaves uncovered). It needs only the `tray` job, so it runs whatever the others do. The other jobs run as for a tag, without publishing (`release` runs only for a tag): `wheel` first refuses a release subtitle that a published release already has, so write this release's `.github/RELEASE_SUBTITLE` before the dispatch; when `wheel` fails, `sandbox` (which needs it) is skipped and the run ends red although `installer-check` is green.

### 2b. By hand: Windows Sandbox Installer & GUI

```powershell
python -X utf8 packaging/verify_release.py --with-windows-sandbox
```

This additionally boots an offline Windows Sandbox (`packaging/windows_sandbox_check.py --connect`), installs the wheel and builds/installs `AgentCompass-Setup-<version>.exe` via Inno Setup, drives the tray GUI and `router_window`, and verifies clean uninstall.

### 3. Second-Host (`LITTLESPRING` / `LS`) Post-Release Acceptance

After pushing the release tag and waiting for `.github/workflows/release.yml` to publish the release assets:
1. Upgrade the wheel on `LS` (`pip install --upgrade <wheel or git tag>`).
2. Run `agentcompass data --refresh`, `agentcompass doctor`, `agentcompass providers`, `agentcompass usage`, and `agentcompass plan --demo --dry-run` on `LS` and verify zero errors, no upgrade-check items, a `Reference data:` line naming the release's published set (`schema` as in `references/public-data.json`), and fresh quota readings.

## Feature Inventory

Tracked in [`features.json`](features.json). Update both `features.json` and `packaging/foreign_machine_check.py` whenever a user-visible routing, quota, gate, setup, or tray behavior changes (`maintain-verification-skill`).
