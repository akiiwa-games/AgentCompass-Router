# AgentCompass Technical Reference & Operations Guide

Back to [README.md](../README.md).

## Contents

1. [How Scoring & Allocation Work](#1-how-scoring--allocation-work)
2. [After an Update & Moving from a Git Checkout](#2-after-an-update--moving-from-a-git-checkout)
3. [Packaging, Incremental Updates & Runtime Ports](#3-packaging-incremental-updates--runtime-ports)
4. [Repository Layout](#4-repository-layout)
5. [Provider Inventory & Quota Collection](#5-provider-inventory--quota-collection)
6. [Windows Tray & Decision Console (`tray/`)](#6-windows-tray--decision-console-tray)
7. [Host Rollout & System-Level Skill Loading (`setup/`)](#7-host-rollout--system-level-skill-loading-setup)
8. [Deployment & Tests](#8-deployment--tests)

---

## 1. How Scoring & Allocation Work

```mermaid
flowchart LR
  B[task.md + hours] --> C[Task classifier<br/>work kind, category demands & hours]
  C --> A[Score & quota check<br/>gates → fit → quota cost]
  Q[(live quota windows<br/>5h / 7d, in USD)] --> A
  A --> L[(ledger)]
  A --> W[launch worker<br/>mode + parent contract]
  G{{spawn gate hook}} -. blocks unrouted spawns .-> W
```

```text
fit        = sum_a w_a * (min(z_a, c_a) - t1_a) / sum_a w_a   (in panel standard deviations; zero point t1_a = panel weakest)
targets    = t1: panel minimum, t2: panel median, t3: panel maximum (measured or interpolated High values of the panel's members; the anchor claude-opus-5-5 at High is z = 0.0, the origin)
cap c_a    = t_a at demand levels 1 and 2; ceiling_a at level 3 (the highest measured or interpolated High value of any
             catalogued model, never an estimate, converted or manual value)
D          = sum_a w_a * (t3_a - t2_a) / sum_a w_a  (same active categories as fit)
continuity = D when coupling in ("medium", "high") and resuming its worker, else 0
score N    = fit + continuity + boost - quota_cost
```

The System-One classifier selects one of 11 atomic `work_kind`s (`primary_level` `1–3`, plus an optional composite
`secondary_kind` and `secondary_level` `0–3`), which `task_intake.project_axis_demand` maps deterministically onto `0–3`
demands across `creativity`, `coding`, `aesthetics` and `tool_operation` (`aesthetics`
level 1 evaluates `design` only, while levels 2 and 3 evaluate `min(design, image_recognition)` sharing
`tool_operation.image_recognition`; `tool_operation` level 1 imposes no ability requirement, level 2 evaluates per-effort
`responsiveness`, and level 3 evaluates `min(responsiveness, image_recognition)` and requires image input; both apply the cap
per facet). A task the classifier marks `needs_visual` or `needs_gui` requires image input at every level: a model whose public data says it takes none leaves the task, and one with no cited modality leaves automatic routing. Routine levels pay nothing
for ability above their target; a level-3 demand keeps crediting ability up to the category's ceiling, so the hardest tasks
can prefer a model measured above the panel's best. The level scale of a facet is `(t1, t2, t3)`, the panel's minimum, median and
maximum measured or interpolated High value (owner, 2026-11-18; a category value such as `coding` has its own triad on the same definition, and a panel
that does not give `t1 < t2 < t3` is a build error). The anchor is the origin of `z`, not a level: it is level 3 only on a facet where it
is the panel's best. A value above `t3` is a level above 3, extrapolated by `t3 - t2` and shown as that number; the manual scores
(`agentcompass score set`, the Scoring page) speak this scale. `tool_operation.responsiveness` at demand level 3 asks what level 2
asks, the panel median: a level-3 task adds image recognition, not more responsiveness. Each category's `continuity` supplies its own `t3 - t2` to D. A model's category scores are panel standard scores (`z`)
from public cited boards; a facet a model lacks is estimated from its same-series sibling (same declared size) or its
`arena.ai` Overall tier fit, and a small row's facet that has neither from its larger model (its own gap for the same
version, else the fleet's size step, used only where the measured pairs agree in direction; an ability value never above the
larger model's), and, last, an ability facet with no source from the model's own other ability facets. Every facet then has a
value at every effort (own-curve interpolation, else the panel's median effort step; `minimal` and `ultra` from the fleet's step
next to them, `none`, reasoning switched off, from the fleet's own readings at none; `default` reads the declared effort, High), and no curve
inverts along effort: High is the anchor, ability never falls and responsiveness never rises as effort rises, Time/Task never
shortens (rules and formulas in [`calibration/README.md`](../audit/calibration/README.md)). Release
verification checks the result against saved gateway catalogs (`audit/gateway_coverage.py`; `audit/gateway-catalogs/*.json`, rows
`{provider, model, efforts}` only; the Magpie catalog is built from Magpie's source by `audit/magpie_catalog.py`, one documented
command, the same bytes for the same checkout): every gated offered (model, effort) is scored at that effort or is on
`audit/gateway-coverage-known-gaps.json` with the input that is missing (the shipped launch table and bundles too), and a listed
entry that is covered or ungated fails too; each entry names its missing input as one kind of a closed set, the file's
`kinds` table stating what would close it. A catalog's `gate` is decided per pair: a row is gated when its model's maker
(`maker`, the namespace of its models.dev `canonical_model_id`) is its provider's maker (`gate.makers`, declared in
`audit/magpie-makers.json` with the Magpie source line it reads). The rest of the catalog, and every model on
`audit/gateway-out-of-scope.json` (retired; deprecated, with the vendor's shutdown date; unlisted, absent from a maker page
that enumerates the callable model ids, the file's `id_lists`; a moving `-latest` pointer; special-purpose; each with the
maker's dated notice), is a printed report, never a failure. The same check refuses an alias whose two names the saved
models.dev listings tell apart (`audit/models-dev-names.json`, written by `audit/magpie_catalog.py --names-out`; rule in
[`calibration/README.md`](../audit/calibration/README.md), To add a model), and does not count as covered a pair
whose provider's own listing gives the name another canonical id than the ids of the row it resolves to (its own, and the
undated ids of the names moved to it: a listing repeating a moved name is that row; known-gap kind
`other_weights_on_provider`, both ids on the entry), the row being the one `accounts.json` `provider_names` makes it on
that provider (the rule in [router-internals.md](../skills/agent-compass/references/router-internals.md), One resolver);
every `provider_names` declaration must agree with the saved models.dev listings, and a listing of a maker's default name
on a provider that declares nothing must be the default's row or repeat the name, and a `community` declaration of
another row on a listing that only repeats the name is refused (`declaration_violations`), counted on each run as listings
under a default, under a provider's declaration and under neither.

**Quota economy** (decision `d-798d68faa6`). Each window charges `Q = D × P` in the same panel SDs as fit.
Only the largest Q counts. Zero spend costs nothing; a window can charge at most one demand level D.

- At the start of a segment let `t` be the fraction of the period left and `a` the fraction of quota left
  after in-flight reservations. A clock starting on first use ignores prior waits. Non-resetting balances and
  free rolling seats have t = 1.
- M2_fixed: reference spend `S0_w` is base task hours times the static median of model list-price hourly rate × High
  duration × quota weight, one vote per canonical model per (quota source, window), among enabled, verified, host-allowed
  bundles. Named-only windows fall back to that window's full catalog median, then the panel anchor if no rate exists.
  Cadence uses one dispatch. Dynamic candidate filtering cannot move this reference.
- At each segment, let `v = t sqrt(S/S0_w)` and `du = segment draw / C`. Average hill1 pressure exactly:
  for positive room and draw within room, `v² / ((a+v)(a-du+v))`; for overshoot,
  `(a v/(a+v) + du-a)/du`. Zero total spend costs zero; a depleted counted member contributes one even with zero draw.
  A paired short window instead integrates P_burst_0, the point pressure `(u t / (1-u+ut))²` over used share,
  saturated at one. Idle paired short windows have zero initial pressure. Exact integration uses the closed form,
  Taylor expansion near t=1 and GL4 only for the scaled small interval.
- Uniform burn splits across resets into the current, full intermediate and final partial cycles, then averages by
  duration and equally across counted pool members. `health_factor` H averages initial pressure (unscaled clock);
  `quota_price` is candidate Q/S. Live overview quotes the long-window zero-draw limit D×(t/a)²/S0_w or
  paired-short standard-task quote D×H/S0_w; empty counted members have no quote. The two quote meanings differ.
  Overshoot naturally saturates concavely, so global convexity is not assumed. A two-model synthetic pool with extreme
  price outliers has a sensitive median; no trimming is applied. The $50 small-pool floor is separate launch policy,
  not part of pricing gauge invariance.

Equal net scores `N` go to the candidate that starts sooner (shorter wait before reset), then the one whose account is declared
`unmetered` or `unlimited` (a `cadence` such an account carries is already priced in `N`; a metered API account is not one),
then the larger pace slack (`e_start - u_start` before the task starts, so lagging windows under the recovery line are spent before they reset),
then finishes sooner, then spends fewer list-price USD,
then has the higher demand-weighted category level and preferred harness (`candidate_ranking.five_axis_order`). A near tie needs no caller action: `decision.margin` is the
winner's lead in `N` over the best candidate of another model (none when the route is forced or no other model is in the pool the winner was chosen from: the candidates within `can_wait_hours` ranked by `five_axis_order`, else—when nothing can start within `can_wait_hours`—the eligible waiting candidates ordered by earliest start first and `five_axis_order` on equal waits, so the caller defers to the soonest reset and rolls again then),
and it is information only.

Hard gates run first: sign-in and credential health, host policy, modality (text-only models never get visual work),
`local_only`, a demanded category with no data, and per-window safety reserves net of in-flight work. A bundle that draws from
several pools must clear every window; the tightest window binds. The same model on a different harness keeps its score
(Codex vs Pi is only a tie-break step for read-heavy vs. edit-heavy work). Unknown capacity stays unknown: the account stays
out of automatic routing until public data has it. A free allowance whose vendor publishes no capacity at all, declared so
with the vendor page and the date read (`capacity_unpublished` on its plan in `plan-templates.json`), is an ordinary quota
pool: its capacity is the larger of this account's own observation at its limit error and a dated maintainer measurement
shipped beside the declaration (`capacity_measured`), both lower bounds, either alone when only one exists, else unknown as
above; once known it is priced, waits and recovers like any
window ([free pools](../skills/agent-compass/references/router-internals.md#2-how-the-allocator-scores-candidates)). A named model matches over every bundle existing on the addressed accounts before any preference, availability or effort filter (`account_fleet.pin_pool` -> `pin_matching_bundles`: a bare name names every bundle of its `row_key` across accounts, a prefixed `P/rest` obeys `P`—advertised spelling or `P`'s account, provider, `bundle_providers` or Magpie preset `bundle_presets`—a prefix naming nothing in the pool is dropped in `_unrecognized_prefix_matches` and `rest` is read from the start, and a pin with an empty `/` or `:` segment or incomplete `auto:` id is refused at the caller boundary as `invalid_model_pin` while an already-stored malformed override stays inert until expiry, never comparing a resolved row id against a raw spelling or re-resolving a row key as a name; when a named model's matching bundles are held back only by resetting quota windows or `cadence`, `plan` defers to its earliest-starting bundle rather than substituting another model or blocking, and returns `choice: none` / `named_model_unavailable` only when every matching bundle is excluded by a fact; [Pins](../skills/agent-compass/references/router-internals.md#model-names-efforts-and-pins)).
A metered USD account is not one of those resetting windows. The account, the spend reading, the balance, and the leftover-field cleanup are defined in [Metered USD](#metered-usd).
The shipped panel and targets are fixed declarations. A new model does not change the existing panel or targets.
Category scores live in [`skills/agent-compass/references/five-axis-scores.json`](../skills/agent-compass/references/five-axis-scores.json),
and plan window structure in [`skills/agent-compass/references/plan-templates.json`](../skills/agent-compass/references/plan-templates.json).

| Layer | What it is | Required? |
|---|---|---|
| **Core**: [`skills/agent-compass`](../skills/agent-compass/SKILL.md) | Classifier, allocator, ledger, and `roll` (`classify → allocate → launch` with explicit permission mode and parent-session contract). Python 3.11+, Windows-first, POSIX-compatible. | **Yes** |
| **Gate**: [`setup/router_gate_hook.py`](../setup/router_gate_hook.py) | Pre-tool spawn gate and configured context rotation threshold (`rotate_after_carried_tokens`, set in the tray) check for hosts with pre-tool hooks. | Opt-in |
| **Tray**: [`tray/`](../tray/) | Windows system tray, decision console, quota view, and the services the tray hosts (`usage-float`, `dot2api`, `easytier`, `muse2api`). | Optional |

---

## 2. After an Update & Moving from a Git Checkout

### After an update

What a released version wrote for you is kept: each single-file step below carries its file into the current shape in memory when read and takes the current shape the next time that file is saved (its read never writes). The one cross-file step (`host_policy.upgrade_legacy_disabled`) carries `verified: false` from `accounts-override.json` into `host-policy.json` on a live fleet load (`account_fleet.load_accounts(read_only=False)`) and in `agentcompass setup`, while read-only paths (`doctor`, `plan --dry-run`, `route_simulation`, `host_policy.load_policy`) never write and still enforce the exclusion in memory. The steps are:

- `user_scores.LOCAL_UPGRADES`: `user-scores.json` of an earlier schema.
- `accounts_override.LOCAL_UPGRADES`: `accounts-override.json`. For a shared Pi login, `accounts_override.HarnessPreferences` honors a Pi suspension saved through v0.7.18 under either the matched login or the account holding its curated Pi rows. It applies only to that subscription. An explicit Pi checkbox on the execution account takes precedence. A reason string in `disabled` is read as `true`, as releases through v0.5.0 read it. The `migration_ambiguous_enabled` record of the v0.2.0 to v0.5.0 tray is dropped, because those releases applied none of its entries. Obsolete meter fields on a dollar account (`windows`, `capacity_usd`, `burn_pct_per_worker_hour`, `burn_basis`, `budget_duration`, `timezone`, a nested `litellm` object, or `backend_kind` of `litellm` / `proxy` / `api-proxy`) and a top-level `litellm_proxies` section (v0.1.0 to v0.5.0) are dropped on read while keeping `endpoint`, `api_key`, `budget_usd` and every other field. An `allowed_cwd` becomes a `cwd_regex` only where the regex accepts exactly the directories the v0.5.0 matcher (`account_fleet.account_cwd_allowed`, which compared path components) accepted: a path with a drive (`D:/work/app`, any case or slash, a trailing separator, `.`, `..` or doubled separators in it), or a relative name with no `.` or `..` segment (`work/app`, found anywhere in the directory). A `~` path, a path without a drive (`/work/app`, which v0.5.0 resolved against the current drive) and a relative `.` or `..` are refused with the edit that carries them, not guessed. A directory is matched in its normalized form (`D:/work/app/../app2` is `D:/work/app2`) by every `cwd_regex`.
- `host_policy.upgrade_legacy_disabled` (`host_policy.LEGACY_DISABLED_UPGRADE`): an account carrying `verified: false` in `accounts-override.json` (written by v0.1.0 to v0.5.0 setup or hand-edits to turn the account off) is carried into `host-policy.json` (`allowed_accounts` omitting it, `known_accounts` keeping it so `sync_discovered` does not re-add it) and then removed from `accounts-override.json` while keeping every other field; `host-policy.json` is written first under process locks (`override_store.locked`). Read-only callers (`doctor`, `plan --dry-run`, `route_simulation`, `host_policy.load_policy`) do not write; `host_policy.load_policy` still excludes those accounts in memory whether or not `host-policy.json` exists, and a failed write surfaces the unwritable file in `doctor` and plan warnings.
- `state_upgrade.HOST_RULE_UPGRADES`: a `host-rules/shared.md`, `codex.md` or `daemon-append.md` overlay. `python -X utf8 @@ROUTE_JUDGE@@` becomes `@@AGENTCOMPASS@@`, and `ROUTER_WORKER`, `ROUTER_ACCOUNTS_OVERRIDE`, `ROUTER_LIVE_MODELS` and `route-agent-work` take their current names. The overlay file itself is never rewritten, and the words of the overlay are the user's own: only the retired placeholder `@@ROUTE_JUDGE@@` on its own, which cannot be rendered, is refused. The other files in `host-rules/` (`dispatch.md`, `personal-routing-policy.md`) are not overlays and are never checked.
- `provider_inventory.LOCAL_UPGRADES`: the removals you made in a launcher live in `provider-inventory.json`, so that file is read before it is replaced. The `route-manager.providers.v2.local` schema of v0.1.0 to v0.3.1 holds the same removals as today's and is read as the current one; an inventory that cannot be read, or one of an unknown schema that holds removals, is refused. One of another schema without removals holds only derived data and is replaced by the next publish.
- `plugins.load`: the `usage-float-autostart-disabled` marker keeps Usage Float's autostart off until the plugin table is saved, which also removes the marker.

Caches, ledgers and the dispatch database are not migrated: they are rebuilt or skipped. A decision of `dispatch.sqlite3` an earlier version recorded in a shape this one does not read (an older task profile, or a field AgentCompass sets for itself in its stored task, such as the `force_fast` v0.7.0's `record --fast` wrote) is refused on its own (`decision <id> was recorded by an earlier version of AgentCompass (...); roll or record it again`) while new dispatches proceed, and a dispatch routed before the update that fails after it ends with `older_profile` and a reason instead of being replanned. A database without tables gets them on first use. The activity file, the JSON caches, the ledger rows of an older shape, `~/.usage-float/usage-cache.json` and `~/.cache/agentcompass-calibration` are read as empty or skipped, so `doctor` does not list them. Run:

```powershell
agentcompass doctor
```

`doctor` inspects local state read-only without modifying user files and lists only what needs you: files that cannot be carried without guessing, a provider inventory or database that cannot be read, installed hooks, skill links and global rule blocks, and the leftovers named below. Each line prints a fix that works when followed:

1. **Re-run `agentcompass setup`** (`agentcompass setup --yes --hooks`) — refreshes global rule blocks, skill links, and `PreToolUse` / `tool_call` hooks.
2. **Edit the file as the message says** — an `accounts.<name>.allowed_cwd` next to a `cwd_regex` (remove the `allowed_cwd`; this widens the account to what the `cwd_regex` allows, because v0.5.0 applied both) or one that is not carried (write the `cwd_regex`), a `host-policy.json` with a field or list shape this version does not know (no released version wrote one), an entry of `user-scores.json` the message names, or a `host-rules` overlay that uses `@@ROUTE_JUDGE@@` alone.
3. **Delete a named file**, with what the deletion discards printed next to it: `accounts-override.json` without `schema_version` (the v0.1.0 full copy; discards every account choice in it, the tray writes a new file), `host-policy.json` (discards which accounts take part in automatic routing on this machine; every account does again), `user-scores.json` (discards your own scores), a host-rules overlay (the shipped default rules are used), `router-overrides.json` (the temporary priorities it holds), `provider-inventory.json` that cannot be read (discards which credentials you removed in the launcher), `dispatch.sqlite3` that sqlite cannot read (the recorded decisions and the reservations of running workers).

### Local reference values
Use the existing `agentcompass score set` for capability scores. For capacity, hourly cost, duration, and quota weights, edit `reference-overrides.json` under `~/.agent-compass` (or `ROUTER_STATE_DIR`):

```json
{
  "models": {"example-model": {"usd_per_hour": 10, "duration": {"high": 1.2}}},
  "capacity": {"antigravity": {"pro": {"gemini-weekly": 120}}},
  "quota_weights": {"antigravity": {"example-model": {"gemini-weekly": 1.5}}}
}
```

Use the catalogue model ID, plan/window IDs and router effort labels. Omit values you don't want to override; `"*"` is a weight for all windows of that family unless overridden by a specific local window; a local wildcard also replaces public per-window weights. Duration remains relative to the reference anchor. Values must be finite and positive. These edits win over the shipped or newer published figures. The file is local, is never rewritten by an update, and is never published.

### Metered USD

A dollar account is an `accounts-override.json` entry with `billing: metered`, a non-empty `endpoint`, a non-empty `api_key`, and an optional `budget_usd` greater than 0. A metered account without an endpoint is not this account. Subscription windows are not this account.

A Claude or Codex harness that has both a base URL and an API key, and whose base is not `https://api.anthropic.com` or `https://api.openai.com`, is a candidate dollar account. Discovery stays on the local files. Each usage poll reads that key again from the harness configuration. The key is not written to `accounts-override.json`, the usage cache, or any other file. Those two official hosts are not probed. An explicit Magpie gateway (`usage-float.json` with `source: magpie`, or a usage-cache row whose `backend_kind` is `gateway`) is not a candidate. A Claude harness with `ANTHROPIC_AUTH_TOKEN` on a non-official HTTPS base is a live subscription source until a usage probe records that credential as not Magpie; it is not a candidate, and the usage poll keeps reading its subscription windows. After that record, the harness is a candidate. `ANTHROPIC_API_KEY` alone on a custom base stays a candidate. One harness whose Codex config is not valid UTF-8 is skipped; the other harnesses and the handwritten dollar accounts are still read. A handwritten dollar account with the same provider id is the account that is read. The same origin and the same key are one account, and the handwritten entry wins; its endpoint, key, and budget are the ones read. A different key at that origin is a separate account and shows its own spend.

Spend is read only from `GET {origin}/key/info`. The request does not follow a redirect, so the key is not sent to another origin or another path. No completion request is sent. A 200 with a spend number displays `已用 $X`, or `已用 $X / $Y` when `max_budget` is present. That reading is stored for the key and base that were sent. If either has changed when the reading is stored, the reading is discarded and the new key does not inherit it. The stored spend is what changes a candidate's billing from `unknown` to `metered`. Category evidence stays with that same key and base, and the amount follows the latest read (类别证据保留、金额按最近一次读取). A later 401 or 403 shows no number, and the hover says there is no permission to query usage, the same display as an account that has not succeeded; `usage_reading.usage_snapshot` reports status `'no_permission'` for those rows. It does not keep the previous dollars on screen. A later timeout, network error, redirect, or other ordinary read failure is a read failure or a stale reading under the existing cache rules. It is not a new success and it does not reset the failure count. That category evidence is dropped only when the key or base changes. On a candidate, a 401 or 403 does not by itself make billing `metered` when no spend has been stored. For an `accounts-override.json` dollar account, a miss with no stored category evidence is an ordinary read failure and the hover names that reason. For a candidate with no stored spend, a 404, a timeout, or any other miss leaves billing `unknown` and shows no number. Routing adds no rule for a missing amount: that stays the existing data gap. Background collection logs rotate at 1 MB (`usage-collect.log` → `usage-collect.log.1`, keeping one rotated sibling); `audit/dispatch_health.py` reads both segments coherently in chronological order and reports unreadable or unstable segments explicitly.

With a budget, the in-memory fleet has `windows.balance` (no `hours`) and `capacity_usd.balance`. Remaining is budget minus spent. The existing starter safety margin excludes the account when that remaining is inside the margin. The balance does not reset (`resets_at` is null, `reset_in_hours` is null). A window whose `hours` is absent never moves its recovery clock (`elapsed_frac` stays 0). With no budget there is no window, the account is not excluded for exhaustion, and it stays a metered last resort (`quota_pools.metered_usd_uncapped`).

Old meter fields on that account (`windows`, `capacity_usd`, `burn_pct_per_worker_hour`, `burn_basis`, `budget_duration`, `timezone`, a nested `litellm` object, or `backend_kind` of `litellm` / `proxy` / `api-proxy`) and a top-level `litellm_proxies` section in `accounts-override.json` are dropped automatically on read by `accounts_override.LOCAL_UPGRADES` and omitted on the next save, leaving `endpoint`, `api_key`, `budget_usd` and every other field intact. Obsolete `usage-config.json` or Usage Float keys (`llm_proxy_timezone`, `llm_proxy_budget_duration`, `llm_proxy_api_key`, `llm_proxy_endpoint`, `llm_proxy_provider_id`, and `litellm_proxies`) are named by `doctor`; `agentcompass setup` or saving Usage Float settings once removes them.

### Moving from a Git Checkout to the Installed Product

A machine switching from a git checkout to the installed product keeps plugins under `~/.agent-compass/plugins/<id>` and the EasyTier node under `%ProgramData%\AgentCompass\easytier`:

```powershell
# 1. Quit the checkout tray, run AgentCompass-tray-setup.exe from Releases, then re-run setup with the installer's exe.
#    Setup replaces hook, skill and rule entries that pointed at the checkout or a wheel.
& "$env:LOCALAPPDATA\AgentCompass\cli\agentcompass.exe" setup --yes --hooks

# 2. Install or re-register the EasyTier node in %ProgramData%\AgentCompass\easytier (asks for administrator rights through UAC).
python -X utf8 "$env:LOCALAPPDATA\AgentCompass\app\current\tray\easytier_setup.py" install --binaries DIR --config THIS_HOSTS_TOML

# 3. Remove a leftover wheel so it cannot shadow the installer's exe on PATH (`agentcompass doctor` prints the exact command).
uv tool uninstall agentcompass      # or: python -m pip uninstall -y agentcompass
```

---

## 3. Packaging, Incremental Updates & Runtime Ports

- The router is a Python package, not a frozen executable: skills stay real directories because Claude, Codex and Antigravity read `SKILL.md`, and `agentcompass` runs the sibling scripts by path (`python -I`).
- A packaged install (no `.git`) checks [GitHub Releases](https://github.com/akiiwa-games/AgentCompass-Router/releases) at most once per 6 hours using conditional `ETag` requests and a failure/rate-limit cooldown on periodic checks (one cache shared by the tray's AgentCompass update and the hosted services check; a failed non-forced read such as a rate limit falls back to the last good release, labelled with its time; an explicit update or forced check that hits an API rate-limit refusal falls back to the `releases/latest` web redirect and `expanded_assets` page with the same SHA-256 verification) and points the installer build at the tray's **Update AgentCompass** button and a uv install at `uv tool upgrade agentcompass`; a development checkout fast-forwards with git. `AGENTCOMPASS_GITHUB_ORG` and `AGENTCOMPASS_USAGE_FLOAT_REPO` override the org and the usage-float clone URL.
- Tray extras: `pip install "agentcompass[tray]"`. `packaging/build.ps1` builds a one-folder PyInstaller tray (`AgentCompass.exe`) and CLI (`cli/agentcompass.exe`), a versioned application code package (`app-<version>.zip`), a release `manifest.json`, and with Inno Setup 6 a per-user installer (`AgentCompass-tray-setup.exe`, `PrivilegesRequired=lowest`) that registers the "AgentCompass" scheduled task; uninstall removes the task, the `PRO_CONSULT_*` / `CODEX_WEB_GPT_EXTERNAL_TRAY` variables and the Startup shortcuts. Builds are unsigned unless `AGENTCOMPASS_SIGNTOOL` and a certificate are set (SmartScreen will warn; see `packaging/SIGNING.md`). Tagged pushes (`v*`) attach the wheel, `AgentCompass-tray-setup.exe`, `app-<version>.zip` and `manifest.json` to the Release.
- **Incremental Windows updates (since `0.4.0`)**:
  - The Windows installer separates the frozen runtime (`_internal/`, `cli/_internal/`, boot executables `AgentCompass.exe` and `cli/agentcompass.exe`, and `runtime-info.json`) from application code (`app/current/`, unpacked from `app/packages/app-<version>.zip`, with the previous version retained at `app/previous/` for automatic startup/update rollback).
  - On update (`tray/updates.py`), an installed tray reads `manifest.json` from the Release and compares `runtime_fingerprint` (and `required_runtime_fingerprint` / `min_runtime_version` inside `app-<version>.zip`) against `<install>/runtime-info.json`.
  - **Code-package update (`app-<version>.zip`)** is used whenever the runtime fingerprint matches: only Python code (`tray/`, `agentcompass/`), bundled `skills/` and `setup/` files, policy data, `i18n_catalog.py`, and scripts like `tray/easytier_supervisor.ps1` changed. The updater downloads `app-<version>.zip`, verifies its SHA-256, atomically swaps `app/current/` (keeping `app/previous/`), checks the published reference data (`agentcompass data --refresh`), and restarts the tray. If `app/current/` ever fails to load at startup, `app_bootstrap.py` automatically falls back to `app/previous/`.
  - **Full installer update (`AgentCompass-tray-setup.exe`)** is required and chosen automatically when any part of the runtime changes:
    1. Python version or PyInstaller / boot executable loader (`packaging/app_bootstrap.py`, `packaging/tray_entry.py`, `packaging/cli_entry.py`) changes;
    2. Bundled third-party libraries with native extensions (`psutil`, `pystray`, `Pillow`, `pywin32`) are added, removed, or upgraded;
    3. `packaging/agentcompass.iss` installer actions change (scheduled task registration, environment variable writes/cleanup, shortcuts, uninstall cleanup, post-install `agentcompass setup`);
    4. `packaging/agentcompass-tray.spec` packaging configuration changes (exe names, icons, `hiddenimports`, files bundled into the runtime);
    5. The CLI executable's runtime portion (`cli/agentcompass.exe` / `cli/_internal/`) changes;
    6. The code package's `required_runtime_fingerprint` or `min_runtime_version` exceeds the installed runtime.
  - **Setup follows the update**: on a machine that ran `agentcompass setup` (`~/.agent-compass/setup-manifest.json` exists, until `agentcompass uninstall`), an update applies it again with the new files, `agentcompass setup --yes --no-usage`: skill links, rule blocks and an installed gate hook are refreshed, and the hook choice stays as it was. A run without a prompt makes no account choice either: an account taken out of host policy stays out, and only an answer given at the setup prompt (or `--disable`) changes it. The installer runs it itself before it starts the tray (also when run by hand; `/SETUP=hooks` or `/SETUP=nohooks` still decides the hook explicitly); after a code-package, wheel or Git update the updater runs it, and a failure is reported without stopping the tray restart. A machine that was never set up is not set up by an update.
  - **The installer and a running tray**: the installer stops the tray, then waits up to a minute for the tray's and the CLI's program files to be released. If they are not, it exits with code 7 before changing any file, and it starts the tray it stopped again whenever the install does not finish. The installer starts the tray through the `AgentCompass` scheduled task, never as its own child process, and builds with `RedirectionGuard=no`: a child of Inno Setup (6.7 and later) inherits Windows' RedirectionGuard and cannot follow a junction a non-elevated process made, which is what the skill links of `agentcompass setup` are.
  - **Transition compatibility (`<=0.3.18` → `0.4.0`)**: Legacy clients (`<=0.3.18`) only look for `AgentCompass-tray-setup.exe` in a Release and upgrade to `0.4.0` through the full installer; from `0.4.0` onward, clients carry `runtime-info.json` and `app/current/` and use `app-<version>.zip` for subsequent code-only releases.
- Reference data ships with the version and the maintainer publishes changes between releases (a new model, a corrected hand-written score or launch row): `roll`/`plan` check `published/<schema>/` on the repository's `main` branch at most every 6 hours in a background process, verify every sha256 against its manifest, and use the fetched set only when it is complete, accepted by this version's own readers (an offline plan completes with it) and newer than the installed copy. A process keeps the whole set it took; a reader that fails on a fetched set all the same reruns the read-only part on the shipped set (when the fetched set is taken again is stated in [Never on the failure line](../skills/agent-compass/references/router-internals.md#5-reference-data-shipped-and-published)). Your own settings (`user-scores.json`, `accounts-override.json`, host policy) still win. Nothing reads the boards at run time. `agentcompass data` shows the source, `agentcompass data --refresh` checks now, `AGENTCOMPASS_PUBLIC_DATA=off` disables it ([details](../skills/agent-compass/references/router-internals.md#5-reference-data-shipped-and-published)).
- Loopback ports default to Dot2API 8788, account login 17851, Dot Chrome CDP 17852, EasyTier 15888, Muse2API 18610. `AGENTCOMPASS_PORT_*` overrides `~/.agent-compass/ports.json`, which overrides the defaults; `doctor` reports conflicts.
- Paseo dispatch via `roll` needs Node.js: `npm --prefix setup/paseo-bridge ci` (the host rollout script does this when it detects Paseo).
- The demo uses a fixed synthetic quota snapshot and reference fleet, makes no network calls, writes no ledger and launches nothing. Add `--format json` for the full breakdown.

---

## 4. Repository Layout

Companion repositories and runtime directories are separate local checkouts or ignored host state, not bundled here. Contributors should read [`AGENTS.md`](../AGENTS.md) for the module ownership map, regeneration commands, and architectural invariants.

| Path | Description |
|---|---|
| `agentcompass/` | Public console package (`agentcompass`), checkout vs. installed path resolution (`locations.py`), `doctor.py`, and canonical loopback ports (`ports.py`). |
| `skills/` | Agent skills (`agent-compass`, `dot-subagent`), including the split allocator modules (`allocator`, `account_fleet`, `task_intake`, `axis_scores`, `quota_economy`, `quota_pools`, `quota_overrides`, `candidate_eval`, `candidate_ranking`, `ledger_snapshot`, `worker_sessions`), the CLI stages (`route_judge`) with their owner modules (`scorer_client`, `decision_ledger`, `subscription_cli`, `usage_reading`, `env_vars`), dispatch/usage scripts. |
| `setup/` | Onboarding (`onboard.py`), global host rule and skill sync (`sync_host_globals.py`, `host_rules.py`), `PreToolUse` / `tool_call` spawn and rotation gate (`router_gate_hook.py`), and Paseo SDK dispatch bridge (`paseo_dispatch_bridge.mjs`). |
| `tray/` | Windows tray (`app.pyw`), decision console shell (`router_window.py`) and page mixins (`panel_scoring.py`, `panel_quota.py`, `panel_policy.py`, `panel_models.py`, `panel_strategy.py`, `panel_system.py`, `panel_plugins.py`, `panel_widgets.py`), Tk-free view model (`router_data.py`), `radar_chart.py`, `quota_line.py`, `decision_theatre.py`, updaters, and service supervisor. |
| `packaging/` & `audit/` | Wheel/PyInstaller/Inno Setup bundling (`app_bundle.py`, `app_bootstrap.py`, `check_payload.py`), behavioral harnesses (`verify_release.py`, `sandbox_check.py`, `guest_check.py`, `foreign_machine_check.py`, `zero_dispatch_check.py`), read-only ledger compliance audit (`audit/router_audit.py`), the maintainer calibration report (`audit/calibration_report.py`), and the gateway coverage check (`audit/gateway_coverage.py` over `audit/gateway-catalogs/`, the known-gap and out-of-scope lists; `audit/magpie_catalog.py` builds the Magpie catalog). |
| `usage-float/`, `dot2api/`, `easytier/` | Optional companion checkouts and runtime state; see [usage-float](https://github.com/akiiwa-games/usage-float#readme). |

---

## 5. Provider Inventory & Quota Collection

AgentCompass checks local account availability on every allocation through
[`skills/agent-compass/scripts/provider_inventory.py`](../skills/agent-compass/scripts/provider_inventory.py) without making network calls:

- **Local discovery**: Inspects native CLI sign-ins (`~/.claude`, `~/.claude-*`, `~/.codex`, `~/.codex-*`, `~/.grok`, `agy`), Paseo provider bindings (`~/.paseo/config.json`), CC Switch SQLite provider/health records, Magpie gateway configurations (`usage-float.json` / `settings.json`), and the Gemini app's Task mode through the separate gemini-web tool (not part of this product): its folder is `GEMINI_WEB_DIR` or the folder an installed `gemini-web` skill links to, its interpreter `GEMINI_WEB_PYTHON` or the `python` on PATH (it needs Playwright); each bridge account `<name>` is the account `gemini-app-<name>`, and one whose last reading says it is signed out is `auth_failed` with the sign-in step (`gemini_task.py`).
- **Pause and resume**: Disabled or removed accounts, rejected credentials, or plugins turned off in the tray (`status=paused`, `reason=plugin_disabled_in_agentcompass`; for Dot also the `dot_*` reasons below) are excluded on the next allocation and resume once credentials or plugins are restored.
- **Account states**: Each account has one state, used by dispatch and every account list ([`account_state.py`](../skills/agent-compass/scripts/account_state.py)). `ready`: the reading is good. `plan_inactive`: the plan is free, expired, cancelled or unpaid, the usage API answered 402 or a subscription error code, or a launch reported a lapse; excluded at once. `usage_failing`: the reading came back with an error, is missing, or (with no error) has not moved for 2 hours (unless the collector keeps finding the surface the reading needs not running, as with a stopped Gemini app bridge); shown at once with its reason and last good reading, dispatch carries a warning, and the account is excluded once that reading is 6 hours old (`AGENTCOMPASS_USAGE_FAILING_EXCLUDE_HOURS` or `scoring.usage_failing_exclude_hours`). `auth_failed`: 401/403; excluded at once. A good reading returns the account to `ready` with no action. `plan`/`roll` list all of these in `warnings`.
- **Plan sources**: The usage API's `plan_type` outranks the credential's claim, which is the fallback; a disagreement is a warning. An account's directory comes from its own configuration, never from `CLAUDE_CONFIG_DIR` or `CODEX_HOME` in the caller's environment, and a process with those pointing elsewhere does not publish `provider-inventory.json`. `plan_state_residue.py` lists what the earlier behaviour left behind (read-only).
- **Shared quota owners**: Multiple launchers or aliases pointing to the same subscription share one quota owner so concurrent tasks do not double-count remaining allowance.

Inspect the live inventory at any time:

```bash
agentcompass providers
```

### Subscription Quota Collection (`usage_collector.py`)

Quota windows are collected by [`usage_collector.py`](../skills/agent-compass/scripts/usage_collector.py) (`agentcompass usage` runs it once; the tray runs it every 5 minutes) into `~/.agent-compass/usage-cache.json` with a receipt at `~/.agent-compass/usage-collector.json`. Routing only reads that file (`agentcompass usage --show` prints it), or `ROUTER_USAGE_CACHE` / `--usage-cache` when set. The [usage-float](https://github.com/akiiwa-games/usage-float) display plugin is optional. The collector code derives from usage-float (MIT; see [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)):

- **Multi-account discovery**: Detects primary and additional Claude/Codex homes (`~/.claude`, `~/.claude-*`, `~/.codex`, `~/.codex-*`), named Paseo accounts with configured homes, remote Magpie gateways (`magpie_usage.py`), and the gemini-web tool's bridge accounts (its `usage` command reads the Gemini app's `current` 5-hour and `weekly` windows in percent with their resets).
- **One gateway, several subscriptions**: A Magpie gateway serves several subscription vendors side by side, and each is an account of its own, named `<gateway account>/<vendor>` from the vendors the gateway's own reading publishes (`usage_core.discover_gateway_vendors`, `usage_magpie.vendor_accounts`); nothing names a vendor in code, so one added to the gateway appears on the next poll and one removed goes with it. A vendor is read by its gateway's request, bound to the gateway's credential plus the vendor, and is in routing when the gateway read it. Its windows are the ones the gateway published: a window metered in the vendor's own unit (credits) is that share of the allowance, never a time window, and a prepaid balance beside it is the card's text. Its capacity is those units times a rate the account declares locally (`credit_usd` in `~/.agent-compass/accounts-override.json`, the dollar value of one unit: 0.01 for 100 credits to the dollar); without a rate the account's capacity is unknown, so it is usable by name and outside automatic routing, never priced as free. The models it serves are its own: a bundle whose launch name carries the vendor as a path segment (`magpie/<vendor>/<model>`, `<vendor>/<model>`) belongs to the vendor account whatever account derived it first (`provider_inventory._claim_vendor_launches`).
- **Pi on a Codex subscription**: Pi keeps its own sign-in and routing switches. Turning off the native Codex launcher does not turn off Pi. When the two sign-ins match, Pi draws on that subscription’s quota, including when the match is a secondary Codex account or a command requests Pi alone.
- **Window ids**: a window is named by how long it is, whichever reader read it. The ChatGPT usage endpoint, read for Codex and for Pi, gives `five_hour`, `usage` (7 days) or `usage-<minutes>m` from each slot's own length (`usage_core.rate_limit_windows`), never the slot's name, so a configured window that a fresh reading reports is observed.
- **OpenCode Go**: a Paseo custom provider extending `opencode` advertises its Go models through `additionalModels`; discovery reads those ids and settles the account as a subscription whose windows are the Console meters the collector reads (`rolling` 5h, `weekly` 7d, `monthly` 30d, with their dollar limits as capacities; the Zen usage API is the percent-only fallback for a key). Go draws on that subscription, never on the free `opencode` allowance.
- **Polling cadence**: Active accounts poll roughly every 5 minutes, idle accounts every 30 minutes, and accounts with unknown/stale activity every 15 minutes. Antigravity, whose reading runs `agy -p /usage`, polls every hour whatever its activity; a manual refresh reads it at once. The Gemini app also polls every hour, first via `usage --if-running`: when the bridge is stopped, its last reading is kept with its time and marked `surface_down_at` (while that mark is under 2 hours old the account stays `ready` on that reading, with windows past reset read as renewed). Only the background periodic collector (`usage_collector.collect`) explicitly opts into silent headless self-heal (`GEMINI_WEB_HEADLESS=1`, no window or focus steal) when the account has a non-auth transient error, no reading, or a reading past the hourly refresh bound and is outside self-heal cooldown (1 hour after success, exponential backoff up to 6 hours on probe failure); before starting and before stopping (`gemini_web.py stop`) it verifies bridge status and account lock so visible windows and concurrent task runs are never interrupted, while headless bridges started by failed/timed-out probes are still cleaned up. Synchronous `roll` quota reads (`decision_reading`) and tray manual refreshes stay `--if-running` only and never start the browser. Hard auth/owner stops (`login_required`, `dialog_required`, `approval_required`, or an active owner hold) never trigger self-heal. A task run also starts the bridge and reads the allowance at its end. Failed probes follow the same cadence and per-credential `429` backoff.
- **Read-only credential handling**: The collector never rotates or overwrites CLI OAuth tokens. Token refresh is left to the owning CLI (`claude`, `codex`, `agy`). Snapshots are bound to a one-way SHA-256 fingerprint of their credential source and updated via cross-process file locks and atomic file replacement.

### Adding an isolated Claude account

The account's Paseo provider extends Claude Code with both `CLAUDE_CONFIG_DIR` and `CLAUDE_SECURESTORAGE_CONFIG_DIR` set to its signed-in home. Keep both paths identical: an empty secure-storage path can select the primary account's credentials.

After signing in to the isolated home:
1. Close the Usage Float window (so its shutdown does not overwrite `config.json`).
2. Run `python setup/register_claude_account.py --account team-backup --home <signed-in-home> --label 'Team backup'`. The script backs up existing settings, registers the named Paseo provider, enables that account's `7d` and `5h` Usage Float rows, and adds its projects directory to capacity analytics. `--account` is required; `--home` defaults to `~/.<account>`.
3. Run `paseo reload` and reopen Usage Float.

---

## 6. Windows Tray & Decision Console (`tray/`)

### System Tray Menu

The tray menu is at most two levels deep and performs no blocking I/O or network probes when opened:

1. **Open AgentCompass** (default action on left-click) — opens the main decision and management panel.
2. **Pre-Reset Priority** — quick submenu to boost a subscription whose weekly quota is about to reset.
3. **One single-click entry per enabled tray-hosted service that has a window**:
   - `Usage Float: …` — shows the floating HUD or auxiliary-screen panel.
   - `EasyTier: …` — opens the mesh LAN status window.
4. **Exit** — closes the tray icon while leaving background bridges and services running (`app.pyw --attach-only` reconnects without starting paused services).

The tray icon displays a status dot: **green** when core usage collection and all enabled always-on plugins are healthy, **amber** while a pre-reset priority boost is active, and **red** when an enabled service has stopped. A fault of the enabled Dot also shows, amber or red by its class, and the tooltip says so.

### Main Panel Tabs (`tray/router_window.py` & `tray/panel_*.py`)

`router_window.py` delegates each page to `tray/panel_*.py`. Closing the resident panel hides it while the tray is running; the panel process exits when the tray exits or upgrades:

- **Decision Console** (`panel_scoring.py`):
  - **Recent Decisions** (top right, always visible): The last 30 router decisions and named routes. Click one to load it: snapshots are shown as recorded, even when scoring failed or no winner was chosen. Plans without snapshots are replanned from their recorded profile against current quota and marked *recomputed*. Named routes show the caller's choice without a ranking.
  - **Routing Result** (bottom right, always visible): The loaded decision in one summary (winner, score and lead over the runner-up, binding window, this task's share, quota cost, boost, delay and warnings; the full reason is in the hover text) above three views: the eligible candidates with their gap to the winner, the blocked candidates with every recorded reason, and the quota line. A candidate the snapshot left out is counted, not listed.
  - **Decision film** (`decision_theatre.py`): Replays a decision step by step (`task → kind → routes → ranking → five-axis radar`) comparing the winner against the best-ranked other model (routes of the same model share axis scores).
  - **Quota line** (`quota_line.py`): Plots up to four windows on their own reset clocks (the chosen window first, then sibling and remaining windows): the straight recovery line `C × elapsed / period`, actual usage up to now (**On or below pace** at or under the line, **Ahead of pace** over it; solid where readings were recorded in the current period, dotted when fitted; display-only and never read by the router's economics), the chosen task's projected spend up to the reset edge, and the closing pace line to reset. Recomputed decisions and snapshots without a saved block derive it via `ledger_snapshot.with_quota_line` from `decision.system.quota_windows` and candidate `economy`; malformed fields degrade gracefully without blocking the rest of the decision.
  - **Radar Comparison**: Switch between **Decision Score (5D)** (the winner against the best-ranked other model on creativity (`creativity`), coding, aesthetics, tool operation, and quota economy, mapped to `0..1` shares `(min(z, t3) - t1) / (t3 - t1)`) and **Model DNA (5D)** (any two models on the same five axes from their static profiles; quota economy there is price economy `1 − usd_per_hour / max_usd_per_hour`, not live quota). Each model is a sheet of tinted glass inside a hairline frame of full scale, and the chart shows the two models' five values and nothing else. Hovering any vertex shows the formula and raw values; in a decision, a category the task demands at level 3 also shows its score above the anchor and the level-3 cap (the ceiling, with the model that sets it), since the spoke stops at the panel's best.
- **Account Quotas & In-Flight Tasks**:
  - Live status badges (`Ready`, `Paused`, `Plugin Disabled`, `Out of auto routing`), remaining percentage and API-equivalent USD per window, 3h/24h burn rates, reset countdowns, one-click quota refresh (the affected card shows **Refreshing…**, then **Refresh failed** when the read was tried and did not succeed, or the collector's own state when it is waiting, such as a rate-limit cooldown or a Gemini app bridge that is not running; hover for the reason and the next step), and active worker sessions with their cumulative uncompressed context against the configured context rotation threshold (`rotate_after_carried_tokens`, set in the tray).
- **Settings** — direct sidebar links to **Manage Models**, **Local Scores**, **Routing Policy** and **System Settings**.
  - **Manage Models** shows discovered harness/account combinations (an excluded account card shows a short next step on the card and the full login-location guidance on hover), selected model chips and a model picker with select-all, invert and clear. Model discovery runs in the background through registered `paseo_provider`, `openai_compatible` or `static` probes. Discovered chat models become selectable bundles scored from their default profile (subscription pools on by default, metered proxies off); a successful provider listing removes delisted models from the picker and groups launch aliases with the offered ID. A failed probe preserves configured models. The picker retains saved choices for models that return. The account directory icon edits one shared, case-insensitive `cwd_regex`. Preferences are sparse overrides with backups under `~/.agent-compass/backups/`.
  - **Local Scores**: search by display name or model ID. Select a model and drag one or more capability points (0–4 in tenths), or enter a precise category or facet level. **Save ratings** commits this model's edits together, **Discard** drops its unsaved changes, and **Clear rating** removes only the chosen local override. A local facet takes precedence over its category. If reading the new ratings fails, use **Reload** before editing again. While a rating or policy save is pending, wait for it to finish before switching languages. The table shows effective High levels (1 = weakest, 2 = median, 3 = best; higher levels extrapolate), with sources and evidence on hover. The plot shows local category inputs where set, otherwise the table levels. Its read-only economy axis uses the same relative hourly price as the model comparison, not live quota. Scores follow `user > maintainer > measured > estimated`; the editor and `agentcompass score set|clear` share the local writer. `agentcompass score suggest` gives read-only suggestions.
  - **Routing Policy** holds the weekly safety margin, short-window floor, context rotation threshold (`rotate_after_carried_tokens`) and presets. Expand the reference section for facets, boards, dates, targets, coverage, continuity and live quota pricing. Saving writes only edited parameters. Reopening the resident panel refreshes unchanged fields and keeps drafts. Temporary priorities stay on **Manage Models**.
  - **Private Transfer Repo** (私有中转仓库, System Settings): the GitHub `owner/name` of the user's private repository through which `roll --workspace` carries a commit no stranger can fetch — or a tracked working-tree snapshot when uncommitted tracked changes on a public or private workspace exceed the runner's inline `packet_bytes` — to a remote runner (Dot or the Gemini app's Task mode). Saved as `transfer_repo` in `~/.agent-compass/transfer-repo.json` (seamlessly reading/migrating legacy `~/.agent-compass/dot-plugin.json`; `DOT_TRANSFER_REPO` outranks it); saving empty records an explicit clear and turns the transfer off. When unset and `gh` is signed in, `agentcompass setup` and the tray's background collector tick can read-only discover and claim a unique existing private `dot-transfer` / `agentcompass-transfer` repository (never creating one and never adding auto-discovery queries to the routing hot path). The repository is checked to be private, and not a remote of the workspace, at routing and again before each push.
  - **CLI updates** live on the Manage Models toolbar: **Check for Updates** checks and updates supported installs in the background, and **Auto-update daily** enables daily maintenance. Active CLI sessions never block an update and are never stopped. Native installs, including Oh My Pi, use the vendor's self-updater. On Windows a registered provider's npm launcher is also eligible when its command shim points to the executable declared by its installed package. A DeepSeek Harness Node adapter can also be updated when it names the installed package’s declared DSH entry point. Before npm replaces a Windows native image that is locked, its old image is renamed outside node_modules and an unlocked copy is put back for npm; retained images are cleaned during later maintenance once Windows permits deletion. Provider environments select the same installation and npm prefix the router launches. Unknown/manual installs receive no guessed installer; Grok Bot's pinned build stays on Integrations. The CLI update log is on the same toolbar.
    - A native check that reports an available update must be followed by a version change; a successful command exit with no change is `failed`. Without a native check, a successful exit with no version change is `unverified`, excluded from the current count and shown as needing attention in the pill and progress window.
    - **Accepted limitation — mapped images**: retaining a locked exe/dll/.node keeps the already-mapped process running; new launches use the replacement file. Claude installations whose npm shim launches a native binary use this preservation path.
    - **Accepted limitation — later file reads**: files opened later through the original installation path can contain the new version. In particular, the same Node process (such as Pi) can keep cached old JS modules while a later `require` or cache reload reads new JS; executable-adjacent resources can also be new. The old installation directory is not frozen.
- **Hosted Services** (托盘托管):
  - One card per service the tray hosts, with `Enabled` and `Autostart` toggles, health status, and service-specific controls. The page lists the services supported today.

### Tray-Hosted Services

The tray hosts local services for the agents on this machine: it installs each one on first enable, starts and stops it, shows its state and keeps it updated. The table is the supported set. State is stored atomically in `~/.agent-compass/plugins.json`:

| Service | Window in Tray Menu | Autostarts by Default | Description |
|---|---|---|---|
| **Usage Collector & Capacity Stats** (`core`) | No (background) | Always on | Runs the router's collector (`agentcompass usage`) and `tray/capacity_stats.py --once` every 5 minutes, writing `~/.agent-compass/usage-cache.json` and `~/.agent-compass/capacity.json`; each tick also ends the transfer repository's due records (a pushed branch or returned change older than 24 hours), asking GitHub only when one is due. |
| `usage-float` | Yes | Yes | Borderless subscription quota HUD and live wallpaper switcher (`~/.agent-compass/plugins/usage-float`). |
| `easytier` | Yes | Yes | Per-host mesh VPN supervisor running `easytier-core.exe` (`127.0.0.1:15888` RPC portal) via a SYSTEM scheduled task. |
| `dot2api` | No (background) | Yes | Local Dot2API server (`127.0.0.1:8788`) exposed via a Cloudflared quick tunnel; `tray/dot_browser.py` manages a dedicated persistent Chrome profile (`%LOCALAPPDATA%\AgentCompass Dot Browser\chrome-profile`, loopback CDP `127.0.0.1:17852`, signed in once via the **登录 ChatGPT** button on the Dot2API card) and `tray/dot_reconnect.py` automatically registers a new tunnel URL or a renewed Dot token (a changed MCP link) in ChatGPT and prunes stale plugin entries (retrying failed cleanups independently), retrying every 20 minutes four times and then every 6 hours. The tray starts the service and reports its last log line when it does not answer (reinstalling the package link once when it dangles), renews the caller and Dot tokens a week before they end, each on its own, and notifies a renewal that keeps failing again every day (`services.renew_dot_tokens`), and keeps a tunnel running: it starts one when the process has exited and replaces one whose public address has not answered for five minutes while the tunnel's own log says it is failing and this machine can reach Cloudflare, each replacement that did not bring the address back waiting twice as long as the one before (`services.repair_tunnel`). Each state it cannot repair shows in the service's tray line, amber or red in the Hosted Services page and never the grey of a stopped service, and `agentcompass providers` lists `dot` as `paused` with `dot_credential_expired` / `_revoked` / `_unknown` (the caller's key in `client.json` against the local `dot2api.sqlite3`, read-only) or `dot_plugin_not_connected` (`connect.json` against `~/.agent-compass/dot-plugin.json`: the address and the fingerprint of the MCP link must match, and a record without a fingerprint counts as not given; no record means connected by hand) or `dot_paused_in_chatgpt` (the wake found the Dot paused, including `auto_wake_error` starting with `paused:`; the account owner resumes it, a paused Dot is looked at again every 20 minutes, and new Dot activity clears the stale pause) until the files say otherwise (`skills/agent-compass/scripts/dot_health.py`). On an already-connected host, `dot_reconnect` also reads the local `dot2api.sqlite3` (scoped to the resolved `(tenant, principal, queue)` from `connect.json`/`client.json`, with task-progress actions scoped to that queue's `tasks.id` and subscription events to its `subscriptions.id`) and sends a wake-only message on stalled queues (`queue_stalled`), expired subscriptions (`subscription_expired`), or stuck renewals (`renewal_stuck`), persisting the wake cooldown before sending (failing closed if state saving fails) and suppressing manual renewal reminders only while `dot_reconnect.auto_wake_eligible()` holds; when the tray is not running and the plugin is enabled, `skills/dot-subagent/scripts/run_dot_task.py` verifies loopback port and local token ownership against `dot2api` before spawning a detached `dot_reconnect` while waiting on a queued task. |
| `muse2api` *(opt-in)* | No (background) | Once enabled | Clones `www222fff/muse2api` (`127.0.0.1:18610`, data in `~/.muse2api/data`) for headless Chrome muse.ai chat, image, and video generation. |

**Sign in & import** on the Muse2API card (`tray/account_login.py`) adds an account without DevTools or a browser extension. It opens installed Chrome on its own profile (`%LOCALAPPDATA%\AgentCompass Account Login\chrome-profile`, loopback CDP `127.0.0.1:17851`), waits up to 10 minutes for `hatch_sess` and `hatch_native_auth_device` on muse.ai, reads them over CDP, posts them to `/admin/accounts` (refreshing the existing account when the session is already imported), and closes the window. Cookies are never written to disk by the shell.

### Temporary Pre-Reset Priority

Choosing a model in the **Pre-Reset Priority** submenu and the expected time to its reset (1, 3, 6, 12 or 24 hours) applies a `+0.35` score boost and prices that subscription's weekly window as resetting at that time, so a nearer time is a stronger priority (`~/.agent-compass/router-overrides.json`); a model in effect offers **Cancel Priority** first:
- The submenu and the one-click buttons of the panel's model page show the same menu. It is the user's own list once edited (model page, **Edit menu…**: add any model of an account in automatic routing that a window of a day or longer binds, remove an entry with its `×`), kept as `priority_targets` in `~/.agent-compass/accounts-override.json`; until then it is the list shipped in `accounts.json`. A panel button opens the same expected reset times.
- Requires a fresh usage reading no older than 15 minutes and remaining weekly quota above `safety_margin_pct` (`5%`).
- Once the weekly window resets, the allocator latches `reset_confirmed_at` and retires the boost automatically, displaying a `Reset Confirmed` badge for 12 hours.

### EasyTier Mesh Setup

The node lives in `%ProgramData%\AgentCompass\easytier`: per machine like its task, outside any user profile, and untouched when the tray is reinstalled or uninstalled (both replace the installer's app directory). The tray remains unprivileged while `AgentCompass EasyTier` runs as a `SYSTEM` scheduled task (`SDDL GRGX` grants the interactive user only read/start/stop permissions on that task, while that folder, its `AgentCompass` parent, `bin/`, `private/`, `logs/`, and `state/` are writable only by `SYSTEM` and `Administrators`; a pre-made junction there is refused):

```powershell
python tray\easytier_setup.py check
python tray\easytier_setup.py install --binaries DIR --config THIS_HOSTS_TOML [--hook pre-start.ps1] [--legacy legacy.json] [--switch --expect-peer HOSTNAME]
python tray\easytier_setup.py switch|recover|rollback --expect-peer HOSTNAME
python tray\easytier_setup.py arm-recovery --expect-peer HOSTNAME --minutes 10
python tray\easytier_setup.py detach-switch --expect-peer HOSTNAME
python tray\easytier_setup.py cleanup
python tray\easytier_setup.py uninstall
```

---

## 7. Host Rollout & System-Level Skill Loading (`setup/`)

When landing AgentCompass on a machine, **system-level skill loading is required** so every coding agent session discovers `agent-compass` (and `dot-subagent`) regardless of the active workspace directory:

```powershell
# Synchronize system-level skills and global rules (AGENTS.md / CLAUDE.md / GEMINI.md / Paseo prompt)
python -X utf8 setup\sync_host_globals.py

# Also install (or keep refreshing) the PreToolUse / tool_call spawn gate
python -X utf8 setup\sync_host_globals.py --hooks

# Preview only, or undo everything this setup recorded
python -X utf8 setup\sync_host_globals.py --dry-run
python -X utf8 setup\sync_host_globals.py --uninstall
```

Safety properties of the sync (`agentcompass setup` runs the same code):

- **Your text is never replaced.** Rules go into a block between `<!-- agentcompass:begin -->` and `<!-- agentcompass:end -->` (global rule files and the Paseo prompt alike); only that block is written and anything outside it is kept. A block you edited by hand since setup last wrote it is left untouched: setup prints a `[drift]` line naming the rule file in `~/.agent-compass/host-rules/` to move the edit into, and exits with status 1.
- **The shipped rules are a neutral English default** (`setup/host_rules.py`). To use your own wording, put `shared.md` (Claude, Pi, Gemini, OpenCode), `codex.md` and `daemon-append.md` (Paseo `appendSystemPrompt`) into `~/.agent-compass/host-rules/`; they are used verbatim, with `@@AGENTCOMPASS@@` (the router command: `agentcompass` when installed, otherwise `python -X utf8 <checkout>/agentcompass`), `@@ROUTER_HOOK_SCRIPT@@` and `@@HOME_POSIX@@` filled in.
- **Every run that changes a file backs it up first** into `~/.agent-compass/backups/host-setup-<timestamp>/`, and records the change in `~/.agent-compass/setup-manifest.json`, which `--uninstall` / `agentcompass uninstall` reads to remove the blocks, hook entries, junctions and Paseo prompt again.
- **The spawn gate is opt-in** (`--hooks`). It blocks every native sub-agent launch, including Claude Code's built-in Explore agent, unless `roll` handed an expressible launch to this caller (`status: native`, carrying `native_tool` and `launch_fields` in `dispatch.sqlite3`, compared directly against the call's fields and consumed once on the launch it authorizes) or this session wrote a standalone `record` entry in the last 15 minutes (`plan` rows authorize only Paseo schedule creation/re-targeting). Claude Code's built-in tool agents (`web-fetch`, `statusline-setup`, `claude-code-guide`) are not launches; a project or user agent definition that takes one of those names is. A model CLI asked for one answer from a shell (`claude -p`, `codex exec`) is a quick call and is not a launch either. The list and its reasons are in the [dispatch rules](../skills/agent-compass/references/dispatch-rules.md). The gate governs dispatch, not communication: a message to an agent the caller does not own passes unchecked, and an account or model kept out of automatic routing still takes a route the user names, while a worker that already runs on it gets no new turn otherwise (a parent's turn to its own worker, `roll --resume`, a LiWork `orchestration send --to dispatch:<id>`) ([gate contract](../skills/agent-compass/references/parent-address-gate.md#disabled-target-quota-and-context-rotation-gate-contract)). Installations that already have the hook keep it up to date automatically.
- Harness directories (`~/.pi`, `~/.gemini`, `~/.config/opencode`, ...) are only written when that harness is installed.

**System-level skill loading by host harness:**
1. **OpenAI Codex (`~/.codex/skills/<name>`)**: Linked as directory junctions to `<repo>/skills/<name>`, with global delegation rules in `~/.codex/AGENTS.md` (and `~/.codex-*/AGENTS.md`).
2. **Claude Code (`~/.claude/skills/<name>` & `~/.claude-*/skills`)**: Linked via directory junctions to `~/.codex/skills/<name>`, with global rules in `~/.claude/CLAUDE.md` (and `~/.claude-*/CLAUDE.md`).
3. **Google Antigravity (`agy` / Gemini CLI)**:
   - Global skill roots must be registered as **absolute paths** in `~/.gemini/config/skills.json` (`~/.codex/skills`, `~/.agents/skills`, `~/.claude/skills`).
   - Because Antigravity's Go `os.ReadDir` 1-level scanner skips top-level Windows directory junctions (`ReparsePoint`), any junctioned skill in `~/.codex/skills` **must also be materialized as a real top-level directory** in `~/.gemini/skills/<name>` containing a real `SKILL.md` file and live directory junctions for `scripts/` and `references/` (automated by `setup/sync_host_globals.py`).
   - Global delegation rules must be synced to `~/.gemini/GEMINI.md` and `~/.gemini/config/GEMINI.md`.
4. **Pi (`~/.pi/agent/skills/<name>`) & OpenCode**: Populated with skill junctions and global `AGENTS.md` rules (`~/.pi/agent/AGENTS.md`, `~/.config/opencode/AGENTS.md`).
5. **Orca & T3 Code (orchestrator apps)**: Both run the real Claude Code / Codex CLIs on your own `~/.claude` and `~/.codex`, so those rules and skills already reach their agents. Orca additionally keeps a private Codex home per signed-in account (`<Orca userData>/codex-accounts/<id>/home`) and mirrors only `config.toml` into it, so `setup` writes the rules block and links the `agent-compass` skill there too. `roll` recognises an Orca session (`ORCA_AGENT_SESSION_ID` / `ORCA_TERMINAL_HANDLE`) and a T3 thread (`T3_MCP_URL` + `T3_MCP_BEARER_TOKEN`, or `--parent-host t3`) and returns the host's own launch command (`orca orchestration worker-start ...` / the T3 `delegate_task` MCP tool) instead of starting a CLI worker that could not report back. The gate hook blocks both launch paths without a router record.
6. **Paseo Daemon (`~/.paseo/config.json`)**: `daemon.appendSystemPrompt` must be updated via `setup/sync_host_globals.py` so Paseo-spawned sessions inherit the routing and worker communication contract.
7. **Cindy & Magpie (host-managed task / gateway plugins)**:
   - **[cindy-agentcompass-plugin](https://github.com/akiiwa-games/cindy-agentcompass-plugin)**: Cindy manages its own task creation, runs and message history (`cindy.tasks.create` / `send` / `getRun` / `readMessages`) and does not expose an addressable parent mailbox to child shells (raw shell `roll` in Cindy is refused). The Cindy plugin routes with its built-in engine, or with `agentcompass roll --dry-run --score` when set to the CLI (a dry run starts nothing), then dispatches the task and collects `[Worker final report]` replies through Cindy's own task API.
   - **[magpie-agentcompass-router](https://github.com/akiiwa-games/magpie-agentcompass-router)**: [Magpie](https://github.com/yetone/magpie) manages its own local HTTP gateway and account pools. The Magpie plugin runs AgentCompass's task profiling and Model DNA routing at the gateway request layer (`magpie.hooks` → `magpie.middleware` and `/v1/systemone` decision provider) to select `<model>:<effort>` per turn.

---

## 8. Deployment & Tests

**Installed product** (the normal machine). The installer registers the "AgentCompass" logon task, and runs `agentcompass setup --yes` only when it was started with `/SETUP=hooks` or `/SETUP=nohooks` (the hook flag follows that value; without either, setup is not run); the tray's **Update AgentCompass** button does the update (code package or full installer, see section 3). The tray executable also runs its bundled helper modules, and these are the command-line forms of the same steps:

```powershell
$tray = "$env:LOCALAPPDATA\AgentCompass\AgentCompass.exe"          # the installer's default directory
& $tray --run-component deploy check                 # report what is in place and what is not; changes nothing
& $tray --run-component deploy install               # startup task, user environment variables
& $tray --run-component deploy restart               # restart the tray without stopping background services
& $tray --run-component updates check                # print whether a newer GitHub release exists (downloads nothing), then one line each for the Dot2API and Usage Float clones: version and commits behind upstream
& $tray --run-component updates update               # fast-forward the enabled hosted-service clones (Dot2API, Usage Float, Muse2API), then print the same release notice
& $tray --run-component updates update-agentcompass  # what the tray button runs: update AgentCompass itself and restart the tray
```

`deploy install` does not link skills in the installed product (`agentcompass setup` does), and `updates update` never updates AgentCompass itself.

**Git checkout** (development). `python tray\deploy.py <check|install|restart|all|icons|startup>` and `python tray\updates.py <check|build|update|update-agentcompass>` take the same actions. Differences: `deploy install` also links the checkout's `skills/` into `~/.codex/skills` and `~/.claude/skills`, `updates check` prints the checkout's `git describe` and a `git pull` hint instead of a release comparison (the three clone lines follow in both shapes), and `update-agentcompass` fast-forwards the checkout (`git pull --ff-only`, refused when the tree is dirty or the branch does not track `origin`).

```powershell
# Hermetic pytest suites (isolated temp HOME/APPDATA per xdist worker; no manual env redirection needed)
pytest <test files of the touched feature>   # a feature change within a version: only its own tests
pytest -n auto                              # regression: the full suite, only before a release
```

**CI (`.github/workflows/ci.yml`, on push to `main` and on pull requests):**

- `tests` (`windows-latest`): installs `-e ".[dev,tray]"` and runs `pytest -n auto -m "not slow"`, the fast suite under the same hermetic setup (`conftest.py`, `hermetic_run.py`). Tests marked `slow` (real subprocesses, packaging, sandbox checks, real Tk main loops) are not run there.
- `posix-cli` (`ubuntu-latest`): builds the wheel, installs it into a fresh virtualenv and runs `agentcompass plan --demo --dry-run` and `agentcompass doctor`, the macOS / Linux CLI path of the README.
- Packaging, sandbox and tray-installer checks stay in `release.yml` (tag push, or `gh workflow run release.yml --ref <branch>` before a tag: every job runs, the `release` job only for a tag). Its `installer-check` job (`windows-latest`) installs the `tray-installer` artifact that the release would publish and runs the installer's install → use → uninstall check on that fresh machine: `python -X utf8 packaging/guest_check.py --runner --installer <setup.exe> --version <v> --out <dir>`, the `product` step of the Windows Sandbox check: no Python on the new-shell `PATH`, the `cli` folder on the user `PATH`, `agentcompass --version`, `doctor` and `plan --demo --dry-run` in a new shell, the installed tray still running 15 s after it is started, `/SETUP=hooks` (skill links, rules, gate hook without Python), a routed and an unrouted launch through the installed gate hook, an in-place upgrade, and an uninstall that removes the `PATH` entry, links and hooks. The runner has network, so every program the install puts down, and `node`, is blocked from it by Windows Firewall rules created before the install (the installed tray starts through its scheduled task, outside the check's environment), and the check shows a rule holds, also for the cli started as setup's usage collector is (interpreter form, an environment without proxy variables); a hook answer counts as an allow only as exit 0 plus a JSON object without a refusal. The report lists what that leaves uncovered (the tray's scheduled start and background collection run but offline; the usage reading `record` needs is seeded by this checkout's collector, as setup). Its report is the `installer-check-report` artifact and the job summary; the `release` job needs the job. What a runner cannot give and the sandbox check still asserts (a machine with no network, no Git and no Python at all: a runner has all three, so the check leaves Python off the `PATH` it starts commands with and blocks the installed programs from the network; the Herdr `hc` runtime, which is not on the image; the tray's windows, the `installer` step's Inno Setup build and the guest's clean-profile and fixture-CLI isolation assertions) is run only by hand: `python -X utf8 packaging/verify_release.py --with-windows-sandbox` or `packaging/windows_sandbox_check.py --connect`. `python -X utf8 packaging/verify_release.py` runs the pre-release verification with the running interpreter, which must have the dev and tray extras installed (it names any missing module and stops); it caps the local repository pytest step at 8 xdist workers by default (`--pytest-workers N|auto` overrides it without skipping tests), writes each step's full stdout and stderr under `logs/` inside the run directory, and places the report in `verify-release-report/` in the repository root unless `--report` says otherwise.
- Lint: `[tool.ruff]` in `pyproject.toml` selects only defect rules (syntax errors, undefined names, unused imports and variables). `ruff check` is not a CI step until the tree is clean under that rule set.

### Calibration report (`audit/calibration_report.py`)

Maintainer-only and read-only for the whole run: it reads `dispatch.sqlite3` and the retained two-segment ledger window (`router-ledger.1.jsonl` + `router-ledger.jsonl`) from the state directory via `decision_ledger.read_two_segment_snapshot`, takes prices and capacities from the shipped reference data plus the plan facts already in the state directory's `provider-inventory.json` (never through fleet discovery, which rewrites that file), and writes only `report.md` and `report.json`. Older rotations beyond the single `.1` archive are overwritten and outside this retained window, so the report never claims complete all-time history. It compares expectation with outcome: classifier `expected_hours` against active duration (by work kind and by dominant demand category); recorded tokens at public list price against `expected_usd`, with the actual list-price USD per active hour against the `usd_per_hour` the estimate used (so the hours error and the rate error read apart) and the share of the window's cited capacity (by model and effort); and how dispatches ended (completed, failed, relaunched on another candidate, canceled, other, open, plus how many workers rotation replaced and how many started by rotation). Cache-write tokens are priced where the data lists a cache-write price; otherwise the USD is a lower bound (`>=`) with the cache-write token count beside it. Pinned (`user_override`) and `--keep-whole` dispatches are their own groups and stay out of the routed tables. Every cell shows its sample size, and a cell under `MIN_CELL` samples is marked too small to read. Ratios are medians of the per-dispatch ratios, and a retried task's later attempts are left out of the hours and spend cells (only the completed attempt carries active time). A **Coverage** block names what was not measured or not read: only completed dispatches carry active time and tokens, only Claude and Codex session logs are read, so other harnesses, non-Paseo hosts and failed or canceled dispatches record no measurement; it states the retained two-segment ledger window and completeness status, and explicitly counts unreadable rows, unreadable ledger lines, missing ledgers, unreadable segments (`ledger_segments_unreadable`, role and error type only, never full paths), and unstable generations (`ledger_unstable_generation`) rather than reporting `skipped=0` over a smaller denominator.

```powershell
python -X utf8 audit/calibration_report.py --since 2026-11-01 --until 2026-11-13   # writes <state dir>/calibration/<run date>/report.{md,json}
```

A missing state directory or an unreadable database stops the run with a message naming the file. The default output directory is under the state directory; `--out DIR` writes the two files to `DIR` instead, the one place the run may write elsewhere. The files hold counts, medians and group names only (no task text, paths, ids or credentials), and nothing in them is a routing input: recorded outcomes never reach allocation. The maintainer reads the report and edits shipped reference data by hand; the loop and its boundaries are in `audit/calibrate/SKILL.md`.
