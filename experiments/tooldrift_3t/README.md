# ToolDrift-3T: 3,000-item SubQ pilot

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
