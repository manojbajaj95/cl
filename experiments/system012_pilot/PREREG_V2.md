# Preregistration, v2 pilot

Written after the v1 result and the v2 development runs, before any model call on the v2 test items.

## Data and stream

- 2,000 new items over the same 100 categories as v1, at natural frequencies, sharing no title or row
  with any v1 exemplar, calibration, development or test item. Sampling seed 2.
  `slice_v2.json` sha256 `4e17b403dc91f7633bd9bc12455809e913fb3d03f65119b01537e2632cd2d70e`.
- Shock at item 1000: `n1045`, `n5` and `n1251` are filed under one new ID (25.1% of later items).
  Same merge as v1, so this is a fresh sample of the same shock, not a new shock.
- Delayed true labels for 5% of items and System 2 spot checks on 3%, in blocks of 50. Seed 3.
- `subq-savant-1.5` (low reasoning effort) and `subq-snap-1.3`, list prices. System 1 sees full
  category descriptions in every arm, because the strongest v1 baseline did.

## System under test (`ours`, parameters in `config_v2.json`)

- System 1: the single System 2-maintained prompt, without memory. Its answer is kept when its
  confidence is at least 0.5.
- System 2: answers the rest, shown the five most similar previously labelled products (all delayed
  true labels, not only errors; no instruction that they override the descriptions).
- After a new category appears, items where System 1 gives an answer that labels have shown it
  confuses with that category also go to System 2.
- No description rewrites.
- System 0: generated rules on top. A rule serves after at least 5 shadow matches with a Wilson lower
  bound of 0.7 and one matching true label; it goes back to shadow when a new category appears.

## Kill line

GO only if `ours` is more than 2.0 points more accurate than **each** of these at equal cost per item
over the whole stream:

1. plain confidence fallback (initial categories);
2. confidence fallback that adds the new category from the delayed labels;
3. the System 2-maintained System 1 prompt with confidence fallback.

As in v1, each baseline picks its thresholds on test labels (mixing two if needed), which favours it,
and gets its cheapest setting if that costs more than `ours`. Codegen, calibration, label scoring,
prompt maintenance and category description calls are charged to the arm that uses them.

Secondary, not part of the verdict: `ours` without System 0, and `ours` with the memory shown to
System 1 as well.

## What development showed

Development used the v1 test stream, so these numbers are tuned and are not evidence.

| Arm | Accuracy | $ per 1K |
|---|---|---|
| `ours` | 81.8 | 0.383 |
| `ours` without System 0 | 81.85 | 0.277 |
| `ours`, memory also in System 1 | 80.65 | 0.408 |
| maintained prompt + fallback | 82.1 | 0.289 |

**We expect NO-GO.** Choices made on development: memory moved out of System 1 (it cost 2 points
there); the 0.5 threshold; and the three System 0 restrictions (one matching true label, shadow reset on
a new category, no rules for confused categories), added because promoted rules kept serving a merged
category. System 0 served under 1% of items and did not pay for itself.

## Budget

Hard cap of $7.50 for all v2 calls, development included, in a separate ledger
(`~/data/system012/cache_v2.jsonl`). v1 spent $5.98.

## Run

```
python v2.py collect --stream test
python v2.py analyze --stream test
```

One run. Results are reported whatever they are.
