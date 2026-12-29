# ToolDrift-3T: paired SubQ pilot preregistration

## 3,000-item execution amendment

The final paid pilot uses 3,000 requests, seed 42, and shocks at 1,000,
1,750, and 2,400. Run `full_s210`, `static_3tier`, and `no_s0` first
(fresh-ledger worst-case envelope: $4.72616). Append `top_down_s210` and
`plain_fallback` on the same ledger only if the three primary arms finish
with at least $1.20 left below the $5.50 cap and their incremental
preflight fits. This changes only the horizon and run order; the controls
and kill line below are unchanged.

See the [final results and verdict](README.md#tooldrift-3t-3000-item-subq-pilot).

The runner may fill exact-request cache entries in parallel. This does not
feed predictions to an arm in advance: it still serves and updates in stream
order. Experimental ledger spend includes those paid prefetches, including
unused predictions; per-arm $/1K counts the calls that arm logically used
and does not treat a shared cache hit as free.

The runner backs off on explicit HTTP 429 responses. If a prior process
exited before settling its requests, a deliberate replay keeps those old
reservations against the cap and reports them separately from settled spend.

## Original 1,500-item design

**Question.** Does online System 2/1/0 beat both Static 3-Tier (a frozen
workflow library) and No-S0 (evolving Snap instruction + Savant fallback)
when each serving tier handles at least 15% of traffic? The distinction from
*The Harness* is online control across shocks, not retraining the mid-tier.

**Stream.** Seed 42; exactly 1,500 offline synthetic JSON requests. Start with
24 executable workflows grouped into four functional slices of six:
billing, incidents, access, and data operations. Route to an endpoint but
track tier, cooldown, audits and promotion evidence per functional slice.
At 500 a schema/prefix migration changes deterministic signatures; at 875 a
policy maps two generic intents into risk-specific endpoints; at 1,200 two
endpoints are retired and three onboarded. The simulator validates endpoint
availability; model options contain the candidate union so do not reveal
timing or guarantee availability. Tool descriptions are locally authored
enterprise schema templates, not a run against external applications or a
download of an existing benchmark. Workload construction targets 40% anchored
metadata, 40% paraphrased intent, 20% explicit multi-constraint cases. Those
classes are not provided to the routers and do not imply observed tier share.
Independent 5% gold labels are released after 25 items. Other online reference
labels are Savant predictions, not benchmark gold.

**Arms.** Run all five arms. Full S2/1/0 starts each slice at S2, operates cheap-first, and
uses frozen Snap weights, Savant-maintained Snap guidance, and compiled
deterministic predicate specs. Static 3-Tier uses the first 200 requests for
Savant/Snap warmup, then freezes the warmup rules and instruction with no
online adaptation; these 200 requests count in the metrics. No-S0 updates
Snap guidance on the same cadence as full and falls back to Savant; paid
teacher spot checks furnish guidance evidence. The other two arms are top-down
S2/1/0 (Savant selects the route before delegation; pay for the S2 gate even
if a lower tier serves), and plain frozen Snap with confidence fallback.
Top-down tests this concrete paid-gate design, not every top-down architecture.

**Controller.** Use per-slice Bernoulli betting-mixture confidence sequences
(one-sided alpha .05, spent across evidence resets), minimum 15 confident
paired Snap/Savant outcomes, Snap confidence threshold .75, and a single
global Savant gold lower-bound screen at .75 using an anytime-valid .05
confidence sequence on all released gold (query Savant at release if it
did not already classify that request). Snap conditional upper error must
be <= empirical Savant error + .02, with
positive expected savings net of spot checks and maintenance (500-item
amortization horizon). No-S0 can refresh guidance every 100 items. Full
can refresh once initially and after a demotion at a 100-item boundary
when no slice depends on the current prompt; a version change resets paired
evidence but not the global Savant gold buffer.
Each slice compiles a fixed bundle of endpoint predicates on its synthesis
buffer. Rule validation uses strictly later, disjoint cases after freeze:
precision LCB >= .97, recall >= .15, and cross-slice false-positive UCB <= .01.
Predicting the wrong endpoint within the right slice still counts against
precision and recall.
Two distinct Bernoulli CUSUMs (gold vs. paid Savant spot checks) use
delta .10 and threshold 4; deterministic guard violations demote immediately.
Demotion quarantines rules and blocks re-promotion for 50 slice items. Normal
audit probability is .03, boosted to .15 for 50 items after promotion or an
aggregate alert. The confidence sequences assume the corresponding conditional
mean is stable over a frozen evidence episode; agreement with the teacher is
not a guarantee of gold accuracy.

**Power check before spend.** The shared screen has 14 released labels by
item 300 and clears the lower bound at that point with 14 correct
classifications; a 95%-accurate Savant is not guaranteed to clear that
early on so few labels. Pooling removes the workflow-level gold bottleneck but does
not power the 15% S0 load test. Even a single, ideal one-sided .05 validation
needs at least 99 error-free rule fires before it can certify precision
of .97 (`.97^98 > .05`). Only the two busiest slices have more than 99
anchored requests in either schema version (110 and 100 after migration).
Even giving correctly scoped rules free pretraining and ignoring all
other gates, at most 12 of the 1,500 requests would remain for certified
S0 serving. Treat a paid run as diagnostic, not a powered verdict on the
architecture. The longer offline mock tests successful transitions with
the original thresholds; it is not a result from the paid stream.

**Decision.** GO requires either >=2.0 points higher accuracy at no higher
list-price $/1K against **both** primary baselines, or >=30% lower $/1K with
accuracy no more than 0.5 points below **either** baseline, and all serving
tiers >=15% overall. Report each baseline comparison, overall and phase
accuracy (Wilson 95% intervals), paired accuracy/cost delta intervals
(phase-stratified 25-item block bootstrap, descriptive for this single seed),
and serving load shares including warmup. Recovery is the first completely
post-shock 50-item trailing accuracy within two points (or better) of the
last pre-shock 50-item window, censored at the next shock/end.

**Budget.** Five-arm preflight is about $2.77. Hard ceiling $5.50 list price
across the whole run; no LoRA,
weight updates, or web-search models. Use Savant 1.5 (low reasoning, 1,500
classification/2,500 synthesis output tokens) and Snap 1.3 Decisions API.
Decision-time costs include serving, shadow calls, audit, validation, and
maintenance. Arm values charge each logical call; cross-arm exact replays
are only paid once in the experiment ledger. The preflight reserves all
Savant classification items, Snap decisions for every item/arm, and all
scheduled updates. The client uses UTF-8 request bytes plus 768 framing
tokens as its input envelope, does not retry ambiguous requests, and stops
if reported usage violates that envelope; the provider's output limits and
usage accounting must honor it. Keep the same ledger on resume.

```sh
python3 -m experiments.tooldrift_3t.run --dry-run
python3 -m experiments.tooldrift_3t.run --out-dir tooldrift-3t-results
python3 -m experiments.tooldrift_3t.analyze tooldrift-3t-results
```
