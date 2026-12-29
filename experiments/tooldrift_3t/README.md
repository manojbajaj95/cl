# ToolDrift-3T: 3,000-item SubQ pilot

## Preregistered v1

**NO-GO.** Full S2/1/0 beat Static 3-Tier by 2.80 accuracy points, but
cost 3.24× as much per 1,000 items. It was 0.77 points less accurate than
No-S0 and cost 2.49× as much. Full served every request at S2, missing
the requirement that each tier serve at least 15%.

| Arm | Accuracy | List-price $/1K | Recovery at 1,000 / 1,750 / 2,400 | S0 / S1 / S2 |
|---|---:|---:|---:|---:|
| Full S2/1/0 (cheap-first) | 80.03% | $0.20158 | 50 / 155 / 50 | 0.00% / 0.00% / 100.00% |
| Static 3-Tier | 77.23% | $0.06218 | 50 / 154 / 50 | 10.37% / 68.93% / 20.70% |
| No-S0 | 80.80% | $0.08099 | 50 / 396 / 50 | 0.00% / 82.03% / 17.97% |
| Top-down S2/1/0 | 80.03% | $0.20078 | 50 / 155 / 50 | 0.00% / 0.00% / 100.00% |
| Plain fallback | 85.23% | $0.09603 | 50 / 435 / 50 | 0.00% / 77.87% / 22.13% |

Recovery is in processed requests; 50 is the earliest measurable value
under the preregistered window. Accuracy and per-arm cost cover all 3,000
requests, including warmup and relevant shadow calls, audits and maintenance.

### What the pilot establishes

- **The shared Savant gold screen blocked the first promotion.** A paid-cache-only
  replay reproduced the absence of promotions. Savant got 108/133 delayed
  gold labels correct; the anytime lower bound peaked at 0.696, below
  0.75. Incidents and billing each met the other S1 gates on at least one
  tick. This is not evidence about how well an active, validated S0 tier
  would perform: the full arm never reached S1.
- **Cheap-first versus top-down was not tested with active lower tiers.**
  The two arms matched in accuracy, tier shares, and recovery because
  both served from Savant. Their small cost gap comes from different
  amounts of shadow Snap evaluation, not cheaper top-down serving.
- **Plain fallback had the highest accuracy** in this single seeded
  stream. It is exploratory and does not change the primary kill-line verdict.

### Spend and artifacts

The three primary arms settled at **$0.60664352**. After retaining
$0.00101392 in unresolved reservations following a shared HTTP 429
interruption, $4.89234256 remained under the $5.50 cap, exceeding the
$1.20 requirement for running the two optional arms. All five arms
settled at **$0.65883624**; counting the retained reservations, total
budget exposure was **$0.65985016**. This is separate from the per-arm
costs above, which charge each arm for the calls it logically used even
when the experiment shared the response.

- [Protocol and kill line](PREREG.md)
- [Summary JSON](results/pilot_3k/summary.json), [detailed phase and interval metrics](results/pilot_3k/metrics.json), and [run manifest](results/pilot_3k/plan.json)
- [Plot (PNG)](results/pilot_3k/plot.png) · [Plot (PDF)](results/pilot_3k/plot.pdf)
- [Per-request and transition logs](results/pilot_3k/)

## Calibrated-gate v2 — exploratory replay

**NO-GO.** Calibration allowed both adaptive arms to promote, but only
6 of 3,000 requests (0.20%) in each arm were served by S0, well below
the 15% requirement. Cheap-first beat Static 3-Tier by 3.43 accuracy
points at 3.14× the cost. It was 0.13 points less accurate than No-S0
at 2.41× the cost. The v1 results above are unchanged.

| Arm | Accuracy | List-price $/1K | Recovery at 1,000 / 1,750 / 2,400 | S0 / S1 / S2 |
|---|---:|---:|---:|---:|
| Full S2/1/0 (cheap-first) | 80.67% | $0.19495 | 50 / 155 / 50 | 0.20% / 21.93% / 77.87% |
| Static 3-Tier | 77.23% | $0.06218 | 50 / 154 / 50 | 10.37% / 68.93% / 20.70% |
| No-S0 | 80.80% | $0.08099 | 50 / 396 / 50 | 0.00% / 82.03% / 17.97% |
| Top-down S2/1/0 | 80.03% | $0.20074 | 50 / 155 / 50 | 0.20% / 21.23% / 78.57% |
| Plain fallback | 85.23% | $0.09603 | 50 / 435 / 50 | 0.00% / 77.87% / 22.13% |

**Calibration.** The shared Savant gold lower-bound threshold moved from
0.75 to 0.60 at one-sided alpha 0.05; the S1 paired quality and cost gates
did not change. S0 still freezes a candidate before validation and uses
only later cases. Its v2 gate requires at least 20 post-freeze firings,
precision LCB ≥0.90, recall ≥0.15, and cross-slice false-fire UCB ≤0.02,
with S0 alpha 0.10 spent across candidate episodes. Both adaptive arms
first promoted incidents to S1 at item 756 and billing to S0 at item
2,948. The three baseline prediction and transition logs are byte-for-byte
identical to v1. Since calibration follows v1 on the same stream, this
is not an independent confirmation.

**Cheap-first vs. top-down.** Cheap-first was 0.63 points more accurate
(paired 95% block-bootstrap interval +0.30 to +1.00 points) and 2.88%
cheaper (difference −$0.00579/1K; interval −$0.00895 to −$0.00302/1K).
The arms had identical recovery latencies and S0 load, so this comparison
mainly reflects S1 delegation, not meaningful S0 coverage.

**Spend.** Cache-only replay made no API calls: **$0.00 additional SubQ
spend** under the $1.00 cap. The ledger remained at $0.65883624 settled
plus $0.00101392 held from v1. Per-arm rates still reflect list-price
logical calls, not the replay's zero incremental cash cost.

- [Summary JSON](results/pilot_3k_v2_calibrated/summary.json) · [Phase and interval metrics](results/pilot_3k_v2_calibrated/metrics.json) · [Run manifest](results/pilot_3k_v2_calibrated/plan.json)
- [Plot (PNG)](results/pilot_3k_v2_calibrated/plot.png) · [Plot (PDF)](results/pilot_3k_v2_calibrated/plot.pdf) · [Prediction and transition logs](results/pilot_3k_v2_calibrated/)
