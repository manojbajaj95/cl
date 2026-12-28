# Phase 1 kill-line pilot: fixed before the test run

Written after the dev runs (`results/dev_*`) and before any test-stream item was classified.

## Kill line (from the scoping doc)

"Not a paper if a plain confidence-fallback baseline (e.g., AnyS1-style threshold) matches our accuracy
within 2 percentage points at equal cost."

**GO** only if System 2/1/0 beats *both* of these by more than 2 points of whole-stream accuracy:

- `fallback_plain`: System 1, escalating to System 2 below a confidence threshold; initial category list only.
- `fallback_refresh`: the same, with a new category added once the delayed labels show it.

Equal cost: each fallback gets its best accuracy at a cost per item no higher than ours, mixing two
thresholds if needed. The thresholds are chosen on the test labels, which favours the baseline.
Cost is list price (the 50% promotion is ignored). Ours includes the System 2 calibration calls, label
checks, description rewrites and rule generation. Category descriptions written from exemplars are
shared by every arm and left out.

## Stream

- Kaggle mirror `aibuzz/amazon-ml-product-browse-node-classification` of Amazon ML Challenge 2021
  (1.5M rows, 9,615 nodes), top 100 nodes, natural frequencies, `data.split(seed=0)`.
- Test: 2,000 items. At item 1,000 the three most frequent nodes (`n1045`, `n5`, `n1251`) merge into
  `n_new`. No model is told; it appears only in delayed true labels.
- Dev: 500 items, shock at 250, nodes ranked 4-6 merged.
- Delayed true labels on 5% of items (one 50-item block late); 3% System 2 spot checks.

## Configuration

- System 2 `subq-savant-1.5` (reasoning_effort low), System 1 `subq-snap-1.3`, System 0 generated Python.
- System 1 options are category **names** (`--s1-options names`). With full descriptions Snap cost
  $0.223 per 1K items on dev, more than Savant with prompt caching ($0.126), so there was no cheaper
  tier to fall back from. Names cost $0.062 at 82.4% against 83.6%. Rewritten descriptions still
  reach System 1.
- `theta_promote=0.7`, `theta_s2=0.6`, `tau_floor=0.5`, `rule_precision=0.7`: best dev margin in a grid
  over theta_promote {0.5, 0.7} x tau_floor {0.5, 0.9} x rule_precision {0.7, 0.9}. The settings
  differed by at most 0.6 points, which is noise at 500 items.

## Secondary (reported, not part of the verdict)

`--s1-options descriptions`; fallback over the System 2-maintained prompt; cost without calibration.

## What dev already showed

Ours 85.0% at $0.54 per 1K; both fallbacks 86.0% at $0.125; S2 only 85.6% at $0.126.
Margin -1.0 points (NO-GO on dev).
