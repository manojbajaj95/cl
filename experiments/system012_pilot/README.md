# System 2/1/0 kill-line pilot on SubQ (Phase 1)

## Result: NO-GO

On the preregistered configuration ([PREREG.md](PREREG.md)), System 2/1/0 beat confidence fallback by
about 1 point, short of the 2 points required, at 4.2x the cost per item.

2,000 test items, top-100 nodes; at item 1,000 three nodes (25.8% of later items) merge into a new ID.
Accuracy in %, cost in $ per 1K items at list price. "Recovery" is the number of post-shock items until a
100-item window is within 5 points of the arm's own accuracy over the 500 items before the shock.

| Arm (System 1 sees category names) | All | Pre | Post | $/1K | Recovery |
|---|---|---|---|---|---|
| System 2/1/0 | 76.2 | 77.2 | 75.1 | 0.541 | 165 |
| Confidence fallback, plain (equal cost) | 75.1 | 87.6 | 62.5 | 0.129 | never |
| Confidence fallback, adds new category (equal cost) | 75.1 | 87.6 | 62.6 | 0.129 | never |
| System 2 only (adds new category) | 74.9 | 87.3 | 62.5 | 0.131 | never |
| System 1 only (adds new category) | 71.8 | 82.7 | 60.9 | 0.062 | never |
| System 0 only (initial rules) | 50.7 | 55.7 | 45.6 | 0.071 | 155 |
| System 2-maintained System 1 prompt | 72.4 | 72.3 | 72.4 | 0.089 | 160 |
| Hindsight-best fixed placement | 74.6 | 87.7 | 61.4 | 0.061 | never |

System 2/1/0 minus fallback: plain +1.1 points (95% CI -0.8 to +3.1), with new category +1.1
(-0.9 to +3.0). The fallbacks never reach 76.2 at any threshold, and could not spend the 0.541 budget.
Dropping the calibration calls leaves the margin unchanged at a cost of $0.496. Fallback over the System
2-maintained prompt scored 74.9 at $0.210.

Share of items served by each level (System 2/1/0):

| Items | S0 | S1 | S2 |
|---|---|---|---|
| 0-499 | 7% | 15% | 78% |
| 500-999 | 10% | 41% | 49% |
| 1000-1499 (after shock) | 20% | 32% | 48% |
| 1500-1999 | 17% | 54% | 30% |

92 promotions, 4 demotions, 39 wrong answers served by System 1/0 before those demotions.

![plot](results/test_names/plot.png)

### System 1 with full descriptions (secondary, preregistered)

System 2/1/0 77.1 at $0.624; fallbacks 75.3 and 75.5 (+1.9 and +1.7). The System 2-maintained prompt
alone scored 81.1 at $0.243, and fallback over it 82.1 at $0.289: **5.0 points better than System 2/1/0
at under half the cost.**

## Why System 2/1/0 lost accuracy before the shock

`n1045` (phone back covers) and `n1295` (phone cases) are near duplicates. Of 136 pre-shock `n1045`
items, the number answered `n1295`:

| System 2, no memory | Fallback + correction memory | System 2/1/0 | System 2/1/0, no rewrites |
|---|---|---|---|
| 8 | 124 | 78 | 26 |

Outside `n1045`, pre-shock accuracy of System 2 is close with and without memory (86.2 vs 84.5). The
memory stores only corrected errors and the prompt calls it newer than the descriptions, so a few
corrections towards `n1295` pull most `n1045` items with them.

## Post-hoc ablations (run after seeing test results; not evidence for a GO)

The `memory` arm and the `rewrite` switch were added after preregistration; default behaviour is unchanged.

| Arm | All | $/1K |
|---|---|---|
| System 2/1/0 without description rewrites, names | 79.5 | 0.331 |
| System 2/1/0 without description rewrites, descriptions | 79.4 | 0.480 |
| Fallback + correction memory, names (equal cost) | 76.0 | 0.116 |
| Fallback + correction memory, descriptions | 75.9 | 0.251 |

Without rewrites, names mode is 3.5 points above fallback with memory and 4.4 above plain fallback.
With descriptions it is still 2.8 points below fallback over the System 2-maintained prompt. This is a
lead for a new preregistered run on a fresh slice.

## Limits

- One seed and one shock. Intervals cover item sampling only, not model or label-draw randomness.
- The dataset is a Kaggle mirror (1.5M rows, 9,615 nodes), not the official release.
- On SubQ, Snap bills every option token while Savant caches the prompt, so there is little or no price
  gap between System 1 and System 2.
- Savant ran at `reasoning_effort=low`. Fallback thresholds were picked on test labels.
- Costs are computed from API token usage at list price, not read from the SubQ bill.

## Run

```
export SUBQ_API_KEY=...
python run.py prepare
python run.py run --stream test --arms refresh evolving ours frozen
python run.py run --stream test --arms memory
python run.py run --stream test --arms ours --tag _norewrite --params '{"rewrite":false}'
python analyze.py test names          # repeat all with --s1-options descriptions
python -m pytest -q test_run.py       # offline, mocked SubQ
```

Data: unzip the mirror into `~/data/aml2021/`. Responses are cached with their cost in
`~/data/system012/cache.jsonl` (outside git); `--cap` stops the run at that total spend.
Logs are in `results/<stream>_<s1-options>/`: per-arm JSON (predictions, costs, router events,
rewrites, rules, prompts), `items.jsonl`, `summary.json`, `plot.png`.
Total v1 spend: $5.98.

## V2: NO-GO

Preregistered in [PREREG_V2.md](PREREG_V2.md) before any call on its test items: 2,000 new items over
the same 100 nodes, the same three-node merge at item 1,000 (25.1% of later items), one run. System 1
sees full descriptions in every arm. `ours` keeps the System 2-maintained prompt's answer at confidence
0.5 or more, otherwise asks System 2, which sees similar previously labelled items (all delayed
labels); no description rewrites; System 0 rules on top.

| Arm | All | Pre | Post | $/1K | Recovery |
|---|---|---|---|---|---|
| `ours` (v2) | 81.6 | 87.8 | 75.4 | 0.363 | 600 |
| Maintained prompt + fallback (equal cost) | 82.0 | 88.6 | 75.3 | 0.273 | 719 |
| Confidence fallback, plain (equal cost) | 76.9 | 88.6 | 65.2 | 0.308 | never |
| Confidence fallback, adds new category (equal cost) | 76.8 | 88.6 | 64.9 | 0.312 | never |
| Maintained prompt only | 81.5 | 86.6 | 76.4 | 0.246 | 308 |
| System 2 only (adds new category) | 76.5 | 88.3 | 64.7 | 0.140 | never |
| System 1 only (adds new category) | 75.3 | 85.5 | 65.0 | 0.225 | never |
| System 0 only (initial rules) | 52.5 | 57.9 | 47.0 | 0.071 | 100 |
| Hindsight-best fixed placement | 78.5 | 89.0 | 68.0 | 0.225 | never |
| Secondary: `ours` without System 0 | 81.6 | 87.8 | 75.4 | 0.274 | 600 |
| Secondary: `ours`, memory also in System 1 | 79.8 | 87.0 | 72.5 | 0.370 | 578 |

| Kill line: `ours` minus | Margin, points | 95% CI | Required |
|---|---|---|---|
| plain fallback | +4.7 | +3.4 to +6.1 | more than 2 |
| fallback with new category | +4.9 | +3.5 to +6.2 | more than 2 |
| maintained prompt + fallback | -0.35 | -0.85 to +0.2 | more than 2 |

Share of items served by each level:

| Items | S0 | S1 | S2 |
|---|---|---|---|
| 0-499 | 0% | 92% | 8% |
| 500-999 | 2% | 90% | 8% |
| 1000-1499 (after shock) | 1% | 85% | 14% |
| 1500-1999 | 3% | 82% | 15% |

![v2 plot](results/v2/plot.png)

What this shows:

- The gain over plain fallback comes from the System 2-maintained prompt. Alone it scores 81.5 at
  $0.246; routing and memory add 0.1 points to it.
- System 0 does not pay. It served 31 items (1.6%, 77% correct) and raised cost from $0.274 to $0.363
  per 1K through calibration, code generation and label checks.
- System 1 with descriptions still costs more per item than System 2 with prompt caching ($0.225 against
  $0.140), so moving work down a level saves nothing between those two.
- Recovery is measured against each arm's own pre-shock accuracy and is noisy; no post-shock difference
  among the top arms is meaningful here.

The three System 0 restrictions, the 0.5 threshold and keeping the memory out of System 1 were chosen on
the v1 test stream (`results/v2_dev/`), which also predicted NO-GO. The limits above apply, and v2
repeats v1's shock on fresh items rather than testing a new one.

v2 spend: $3.30 ($1.04 development). Both pilots: $9.27.

```
python v2.py collect --stream test
python v2.py analyze --stream test
```

`collect` builds `~/data/system012/slice_v2.json` if it is missing and needs the v1 `slice.json`. v2 has
its own cache and cap (`~/data/system012/cache_v2.jsonl`, `--cap 7.5`).
