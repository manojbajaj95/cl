"""Metrics, kill-line verdict and plot from the saved per-item results."""
import json
import random
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

import run
from skills import compile_rule

KILL_MARGIN, WINDOW, RECOVERY_SLACK = 0.02, 100, 0.05


def best_at_cost(points, budget):
    """Best accuracy a threshold family reaches at cost <= budget, mixing two thresholds if needed.

    Returns (accuracy, (index_low, index_high, weight_on_high))."""
    cost, acc = (np.array(x, dtype=float) for x in zip(*points))
    low, high = np.flatnonzero(cost <= budget), np.flatnonzero(cost > budget)
    if not len(low):
        return float("nan"), None
    i = low[np.argmax(acc[low])]
    best = (float(acc[i]), (int(i), int(i), 0.0))
    if len(high):
        weight = (budget - cost[low][:, None]) / (cost[high][None, :] - cost[low][:, None])
        mixed = acc[low][:, None] + weight * (acc[high][None, :] - acc[low][:, None])
        a, b = np.unravel_index(np.argmax(mixed), mixed.shape)
        if mixed[a, b] > best[0]:
            best = (float(mixed[a, b]), (int(low[a]), int(high[b]), float(weight[a, b])))
    return best


class Arm:
    def __init__(self, correct, cost, extra=0.0, levels=None):
        self.correct = np.array(correct, dtype=float)
        self.cost = np.array(cost, dtype=float)
        self.extra = extra
        self.levels = levels

    @property
    def cost_per_item(self):
        return float(self.cost.sum() + self.extra) / len(self.cost)


def single(preds, truth, extra, level):
    return Arm([p["label"] == y for p, y in zip(preds, truth)], [p["cost"] for p in preds], extra,
               np.full(len(truth), level))


class Fallback:
    """AnyS1-style: keep System 1 unless its confidence is below tau."""

    def __init__(self, s1, s2, truth, extra):
        conf = np.array([p["conf"] for p in s1])
        self.a, self.b = single(s1, truth, 0, 1), single(s2, truth, 0, 2)
        self.extra = extra
        self.taus = [0.0] + sorted(set(conf.tolist()))[1:] + [2.0]
        self.arms = []
        for tau in self.taus:
            up = conf < tau
            self.arms.append(Arm(np.where(up, self.b.correct, self.a.correct),
                                 self.a.cost + up * self.b.cost, extra, np.where(up, 2, 1)))
        self.points = [(a.cost_per_item, float(a.correct.mean())) for a in self.arms]

    def at(self, budget):
        accuracy, mix = best_at_cost(self.points, budget)
        if mix is None:
            return None
        low, high, w = mix
        a, b = self.arms[low], self.arms[high]
        arm = Arm((1 - w) * a.correct + w * b.correct, (1 - w) * a.cost + w * b.cost, self.extra,
                  (1 - w) * a.levels + w * b.levels)
        arm.s2_share = float((1 - w) * (a.levels == 2).mean() + w * (b.levels == 2).mean())
        arm.tau = [self.taus[low], self.taus[high], w]
        return arm


def rule_fires(prepared, stream):
    rules = {c: compile_rule(r["code"]) for c, r in prepared["rules"].items()}
    return [[c for c, f in rules.items() if f and f(item)] for item in stream.items]


def s0_only(prepared, stream, fires):
    precision = {c: r["precision"] for c, r in prepared["rules"].items()}
    preds = [max(f, key=lambda c: (precision[c], c)) if f else None for f in fires]
    return Arm([p == y for p, y in zip(preds, stream.truth)], np.zeros(len(preds)),
               sum(r["cost"] for r in prepared["rules"].values()), np.zeros(len(preds)))


def hindsight(prepared, stream, fires, refresh, budget):
    """One level per category, chosen with the true labels, at cost <= budget."""
    truth = stream.truth
    s1, s2 = refresh["s1"], refresh["s2"]
    correct1 = np.array([p["label"] == y for p, y in zip(s1, truth)], dtype=float)
    correct2 = np.array([p["label"] == y for p, y in zip(s2, truth)], dtype=float)
    cost1 = np.array([p["cost"] for p in s1])
    cost2 = np.array([p["cost"] for p in s2])
    zero = set()
    for c in prepared["rules"]:
        hit = [i for i, f in enumerate(fires) if c in f]
        if hit and np.mean([truth[i] == c for i in hit]) >= correct1[hit].mean():
            zero.add(c)
    correct, cost, levels = correct1.copy(), cost1.copy(), np.ones(len(truth))
    groups = {}
    for i, f in enumerate(fires):
        chosen = [c for c in f if c in zero]
        if len(chosen) == 1:
            correct[i], cost[i], levels[i] = chosen[0] == truth[i], 0.0, 0
        else:
            groups.setdefault(s1[i]["label"], []).append(i)
    spend = budget * len(truth) - refresh["extra_cost"] - cost.sum()
    gains = [((correct2[g] - correct1[g]).sum(), cost2[g].sum(), g) for g in groups.values()]
    for gain, price, g in sorted(gains, key=lambda x: -x[0] / x[1]):
        if gain <= 0 or spend <= 0:
            break
        w = min(1.0, spend / price)
        correct[g] += w * (correct2[g] - correct1[g])
        cost[g] += w * cost2[g]
        levels[g] += w
        spend -= w * price
    return Arm(correct, cost, refresh["extra_cost"], levels)


def rolling(x, window=WINDOW):
    return np.convolve(x, np.ones(window) / window, mode="valid")


def recovery(arm, shock):
    pre = float(arm.correct[max(0, shock - 500):shock].mean())
    post = arm.correct[shock:]
    ok = np.flatnonzero(rolling(post) >= pre - RECOVERY_SLACK) if len(post) >= WINDOW else []
    return pre, (int(ok[0]) + WINDOW if len(ok) else None)


def describe(arm, stream):
    shock = stream.shock
    affected = np.array([y == stream.new_label for y in stream.truth])
    pre, items = recovery(arm, shock)
    return {"accuracy": float(arm.correct.mean()),
            "cost_per_1k_items": 1000 * arm.cost_per_item,
            "accuracy_pre_shock": float(arm.correct[:shock].mean()),
            "accuracy_post_shock": float(arm.correct[shock:].mean()),
            "accuracy_last_500": float(arm.correct[-500:].mean()),
            "accuracy_merged_items": float(arm.correct[affected].mean()) if affected.any() else None,
            "pre_shock_level_500": pre,
            "items_to_recover": items}


def bootstrap(difference, seed=0, n=5000):
    """Paired percentile interval over items."""
    rng = np.random.default_rng(seed)
    means = [difference[rng.integers(0, len(difference), len(difference))].mean() for _ in range(n)]
    return [float(np.quantile(means, q)) for q in (0.025, 0.975)]


def churn(ours, stream):
    """Wrong promotions and lower-level errors served before each demotion."""
    promoted, wrong, demoted = {}, [], 0
    promotions = 0
    for e in ours["events"]:
        if e["event"] == "promote":
            promotions += 1
            promoted.setdefault(e["category"], e["item"])
        elif e["event"] == "demote":
            demoted += 1
            start = promoted.pop(e["category"], 0)
            wrong.append(sum(r["level"] < 2 and r["pred"] == e["category"] and r["truth"] != r["pred"]
                             for r in ours["records"][start:e["item"] + 1]))
    return {"promotions": promotions, "demotions": demoted,
            "wrong_served_before_demotion": int(sum(wrong))}


def summarize(stream, prepared, results):
    truth = stream.truth
    ours = results["ours"]
    records = ours["records"]
    arm = Arm([r["pred"] == r["truth"] for r in records], [r["cost"] for r in records],
              ours["extra_cost"] + ours["calibration_cost"], np.array([r["level"] for r in records]))
    refresh, frozen, evolving = results["refresh"], results.get("frozen"), results["evolving"]
    fires = rule_fires(prepared, stream)
    fallback = {"fallback_refresh": Fallback(refresh["s1"], refresh["s2"], truth, refresh["extra_cost"]),
                "evolving_fallback": Fallback(evolving["s1"], refresh["s2"], truth,
                                              evolving["extra_cost"] + refresh["extra_cost"])}
    arms = {"ours": arm,
            "s2_only": single(refresh["s2"], truth, refresh["extra_cost"], 2),
            "s1_only": single(refresh["s1"], truth, refresh["extra_cost"], 1),
            "s0_only": s0_only(prepared, stream, fires),
            "evolving_prompt": single(evolving["s1"], truth, evolving["extra_cost"], 1)}
    if frozen:
        fallback["fallback_plain"] = Fallback(frozen["s1"], frozen["s2"], truth, 0.0)
        arms["s2_only_plain"] = single(frozen["s2"], truth, 0.0, 2)
        arms["s1_only_plain"] = single(frozen["s1"], truth, 0.0, 1)
    if "memory" in results:
        m = results["memory"]
        fallback["fallback_memory"] = Fallback(m["s1"], m["s2"], truth, m["extra_cost"])
        arms["s2_only_memory"] = single(m["s2"], truth, m["extra_cost"], 2)
        arms["s1_only_memory"] = single(m["s1"], truth, m["extra_cost"], 1)
    budget = arm.cost_per_item
    matched = {name: f.at(budget) for name, f in fallback.items()}
    arms.update({k: v for k, v in matched.items() if v is not None})
    arms["hindsight_fixed"] = hindsight(prepared, stream, fires, refresh, budget)

    def versus(name, budget_arm):
        baseline = matched[name] if budget_arm is arm else fallback[name].at(budget_arm.cost_per_item)
        if baseline is None:
            return None
        difference = budget_arm.correct - baseline.correct
        return {"cost_per_1k_items": 1000 * budget_arm.cost_per_item,
                "baseline_accuracy": float(baseline.correct.mean()),
                "margin": float(difference.mean()), "margin_ci95": bootstrap(difference),
                "baseline_s2_share": baseline.s2_share}
    kill = [n for n in ("fallback_plain", "fallback_refresh") if n in matched]
    comparisons = {name: versus(name, arm) for name in matched}
    without_calibration = Arm(arm.correct, arm.cost, ours["extra_cost"])
    cheaper = {}
    for name, f in fallback.items():
        reach = [c for c, a in f.points if a >= arm.correct.mean()]
        cheaper[name] = {"cost_per_1k_items_to_match_ours": 1000 * min(reach) if reach else None,
                         "max_accuracy_any_cost": max(a for _, a in f.points)}
    go = all(comparisons[n] and comparisons[n]["margin"] > KILL_MARGIN for n in kill)
    bins = []
    for start in range(0, len(records), WINDOW):
        chunk = arm.levels[start:start + WINDOW]
        bins.append({"start": start, **{f"s{k}": float((chunk == k).mean()) for k in (0, 1, 2)}})
    summary = {
        "items": len(truth), "shock": stream.shock, "merged": sorted(stream.group),
        "merged_share_post_shock": float(np.mean([y == stream.new_label for y in truth[stream.shock:]])),
        "arms": {k: describe(v, stream) for k, v in arms.items()},
        "kill_line": {"required_margin": KILL_MARGIN, "against": kill, "comparisons": comparisons,
                      "without_calibration_cost": {n: versus(n, without_calibration) for n in kill},
                      "fallback_reach": cheaper},
        "verdict": "GO" if go else "NO-GO",
        "ours": {"share_by_level": {f"s{k}": float((arm.levels == k).mean()) for k in (0, 1, 2)},
                 "share_over_time": bins, **churn(ours, stream),
                 "calibration_cost": ours["calibration_cost"], "overhead_cost": ours["extra_cost"]},
    }
    summary["_series"] = {k: v.correct.tolist() for k, v in arms.items()}
    summary["_points"] = {k: [[1000 * c, a] for c, a in f.points] for k, f in fallback.items()}
    return summary


def plot(summary, path, extra_styles=None):
    fig, (top, middle, bottom) = plt.subplots(3, 1, figsize=(10, 12))
    styles = {"ours": ("System 2/1/0", "C3", 2.2), "s2_only": ("S2 only", "C0", 1.2),
              "s1_only": ("S1 only", "C1", 1.2), "s0_only": ("S0 only", "C7", 1.0),
              "fallback_refresh": ("confidence fallback (equal cost)", "C2", 1.4),
              "fallback_plain": ("plain fallback (equal cost)", "C5", 1.0),
              "evolving_prompt": ("S2-maintained S1 prompt", "C4", 1.2),
              "fallback_memory": ("post hoc: fallback + correction memory", "C6", 1.4)}
    for name, (label, colour, width) in {**styles, **(extra_styles or {})}.items():
        if name in summary["_series"]:
            y = rolling(np.array(summary["_series"][name]))
            top.plot(np.arange(len(y)) + WINDOW, y, color=colour, lw=width, label=label)
    top.set(ylabel=f"accuracy (rolling {WINDOW})", xlabel="stream item")
    top.legend(fontsize=8, ncol=2)
    bins = summary["ours"]["share_over_time"]
    x = [b["start"] + WINDOW / 2 for b in bins]
    middle.stackplot(x, *[[b[f"s{k}"] for b in bins] for k in (0, 1, 2)],
                     labels=["System 0", "System 1", "System 2"], colors=["C7", "C1", "C0"])
    middle.set(ylabel="share of items served (ours)", xlabel="stream item", ylim=(0, 1))
    middle.legend(loc="center left", fontsize=8)
    for axis in (top, middle):
        axis.axvline(summary["shock"], color="k", ls=":", lw=1)
    for name, points in summary["_points"].items():
        cost, acc = zip(*points)
        bottom.plot(cost, acc, label=name.replace("_", " "), lw=1.2)
    for name, marker in (("ours", "*"), ("s2_only", "s"), ("s1_only", "o"),
                         ("evolving_prompt", "^"), ("hindsight_fixed", "D"), ("s0_only", "v")):
        a = summary["arms"][name]
        bottom.scatter(a["cost_per_1k_items"], a["accuracy"], marker=marker, s=90, zorder=3,
                       label=name.replace("_", " "))
    bottom.set(xlabel="$ per 1K items (list price)", ylabel="accuracy, whole stream")
    bottom.legend(fontsize=8, ncol=2)
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)


def main(name="test", s1_options="names"):
    slice_ = json.loads((run.STATE / "slice.json").read_text())
    config = json.loads((run.HERE / "config.json").read_text())
    prepared = json.loads((run.RESULTS / "prepared.json").read_text())
    stream = run.load_stream(slice_, config, name)
    out = run.RESULTS / f"{name}_{s1_options}"
    results = {p: json.loads((out / f"{p}.json").read_text())
               for p in ("refresh", "evolving", "ours", "frozen", "memory", "ours_norewrite") if (out / f"{p}.json").exists()}
    summary = summarize(stream, prepared, results)
    if "ours_norewrite" in results:
        post_hoc = summarize(stream, prepared, {**results, "ours": results["ours_norewrite"]})
        summary["post_hoc_no_rewrite"] = {
            "arm": post_hoc["arms"]["ours"], "comparisons": post_hoc["kill_line"]["comparisons"],
            "share_by_level": post_hoc["ours"]["share_by_level"]}
    plot(summary, out / "plot.png")
    with (out / "items.jsonl").open("w") as f:
        for t, (item, truth) in enumerate(zip(stream.items, stream.truth)):
            record = results["ours"]["records"][t]
            f.write(json.dumps({"i": t, "row": item["id"], "truth": truth, "ours": record["pred"],
                                "level": record["level"], "labeled": t in stream.labeled,
                                "spot": t in stream.spot,
                                "s1": results["refresh"]["s1"][t]["label"],
                                "s2": results["refresh"]["s2"][t]["label"],
                                "evolving": results["evolving"]["s1"][t]["label"]}) + "\n")
    del summary["_series"], summary["_points"]
    run.dump(out / "summary.json", summary)
    print(json.dumps({k: v for k, v in summary.items() if k != "ours"}, indent=1))
    print(json.dumps({k: v for k, v in summary["ours"].items() if k != "share_over_time"}))


if __name__ == "__main__":
    main(*sys.argv[1:])
