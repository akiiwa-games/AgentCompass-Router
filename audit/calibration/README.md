# Maintainer-only reference evidence

Edit `skills/agent-compass/references/five-axis-scores.json` by hand. Model rows contain fixed category and facet scores, the hourly API spend, and duration by effort. The capacity section records community plan/window measurements. `quota_weights` records dated family/model/window weights, in metered quota dollars per list-price dollar. Preserve the evidence or add a new dated source next to the value. Missing evidence is not a zero or permission to borrow another plan's number.

When ready, run `agentcompass data publish` from the checkout; this validates the set and writes the published copy. Users can keep their own overrides independently. The optional evidence collectors below are not installed, do not run in CI or at release, and need not reproduce any shipped figure.

For an evidence capture only: install `numpy pandas pyarrow` in a maintainer environment and run `python -X utf8 audit/calibration/sources.py fetch`. The fetch writes the maintainer's external cache, not the released reference set. `arena_capture.py` and `community.py` are analysis helpers. The saved v0.7.15 measurements are historical inputs for `audit/estimation_loo.py`, not delivery inputs.

## Publishing a model between releases

Use the same channel for a value-only update compatible with installed readers.
Bump the schema before publishing data that old readers would interpret differently;
never overwrite a frozen older channel. Schema 13 aligns `gemini-task` scoring
with `--model Neon` (schema 12 added quota-weight semantics).
Run `agentcompass data publish` only when ready to publish, then
`agentcompass data publish --check-released`.

The Grok allowance formula did not change. The corrected Claude capacity inputs
change its derived Premium, Super and Ultra weekly allowances from $244.50,
$1,217 and $1,718 to $255, $785 and $1,590, respectively.

For unchanged v0.7.15 cells, the citation with each value fingerprint attests to
those exact shipped numbers. For an edit, remove that cell's fingerprint from
the baseline and add its own dated citation to the row's `figure_sources`, keyed
by the validation path relative to that row (for example
`duration_multiplier.by_effort.high`). Keep duration effort bases alongside the
numbers. Do not regenerate the baseline fingerprints for edited figures.
