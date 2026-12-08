# Maintainer-only reference evidence

Edit `skills/agent-compass/references/five-axis-scores.json` by hand. Model rows contain fixed category and facet scores, the hourly API spend, and duration by effort. The capacity section records community plan/window measurements. `quota_weights` records dated family/model/window weights, in metered quota dollars per list-price dollar. Preserve the evidence or add a new dated source next to the value. Missing evidence is not a zero or permission to borrow another plan's number.

When ready, run `agentcompass data publish` from the checkout; this validates the set and writes the published copy. Users can keep their own overrides independently. The optional evidence collectors below are not installed, do not run in CI or at release, and need not reproduce any shipped figure.

For an evidence capture only: install `numpy pandas pyarrow` in a maintainer environment and run `python -X utf8 audit/calibration/sources.py fetch`. The fetch writes the maintainer's external cache, not the released reference set. `arena_capture.py` and `community.py` are analysis helpers. The saved v0.7.15 measurements are historical inputs for `audit/estimation_loo.py`, not delivery inputs.
