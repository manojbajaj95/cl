"""Compute preregistered metrics and redraw the pilot figure from saved JSONL."""
import argparse
import json
import math
from pathlib import Path
import random

from .run import PRIMARY

WINDOW = 50
COLORS = ("#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00")
TIERS = ("#56B4E9", "#E69F00", "#009E73")


def wilson(k, n):
    if not n:
        return None
    p = k / n
    z = 1.959963984540054
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    error = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return [max(0., center - error), min(1., center + error)]


def basic(rows):
    if not rows:
        raise ValueError("cannot summarize an empty phase")
    n = len(rows)
    correct = sum(r["correct"] for r in rows)
    return {"n": n, "accuracy": correct / n, "accuracy_ci95": wilson(correct, n),
            "cost_per_1k": 1000 * sum(r["cost"] for r in rows) / n,
            "tier_load": [sum(r["tier"] == tier for r in rows) / n for tier in range(3)]}


def cumulative(rows):
    total = [0]
    for row in rows:
        total.append(total[-1] + row["correct"])
    return total


def recover(rows, cuts):
    total = cumulative(rows)
    phase_bounds = [0, *cuts, len(rows)]
    values = []
    for previous, cut, end in zip(phase_bounds, phase_bounds[1:], phase_bounds[2:]):
        if cut - previous < WINDOW or end - cut < WINDOW:
            values.append(None)
            continue
        reference = (total[cut] - total[cut - WINDOW]) / WINDOW
        values.append(next((t - cut for t in range(cut + WINDOW, end + 1)
                            if (total[t] - total[t - WINDOW]) / WINDOW >= reference - .02 - 1e-12), None))
    return values


def paired_interval(full, other, cuts, draws=2000):
    rng = random.Random(43)
    diffs = [(a["correct"] - b["correct"], a["cost"] - b["cost"])
             for a, b in zip(full, other, strict=True)]
    strata = []
    limits = [0, *cuts, len(diffs)]
    for start, end in zip(limits, limits[1:]):
        grouped = {}
        for t in range(start, end, 25):
            block = diffs[t:min(t + 25, end)]
            grouped.setdefault(len(block), []).append(tuple(map(sum, zip(*block))))
        strata.extend(grouped.values())
    acc, cost = [], []
    for _ in range(draws):
        sampled = [rng.choice(group) for group in strata for _ in group]
        acc.append(sum(x[0] for x in sampled) / len(full))
        cost.append(1000 * sum(x[1] for x in sampled) / len(full))
    return {"accuracy_delta_ci95": [sorted(acc)[int(p * (draws - 1))] for p in (.025, .975)],
            "cost_per_1k_delta_ci95": [sorted(cost)[int(p * (draws - 1))] for p in (.025, .975)]}


def decide(metrics):
    if not all(name in metrics for name in PRIMARY):
        return {"status": "INCOMPLETE", "reason": "missing one or more primary arms"}
    full = metrics[PRIMARY[0]]
    comparison = {}
    for name in PRIMARY[1:]:
        other = metrics[name]
        gain = full["accuracy"] - other["accuracy"]
        cost_ratio = full["cost_per_1k"] / other["cost_per_1k"] if other["cost_per_1k"] else None
        comparison[name] = {"accuracy_delta": gain, "cost_ratio": cost_ratio,
                            "accuracy_path": gain >= .02 - 1e-12 and full["cost_per_1k"] <= other["cost_per_1k"],
                            "cost_path": gain >= -.005 - 1e-12 and cost_ratio is not None and cost_ratio <= .70}
    share_pass = min(full["tier_load"]) >= .15
    go = share_pass and any(all(c[path] for c in comparison.values()) for path in ("accuracy_path", "cost_path"))
    return {"status": "GO" if go else "NO-GO", "tier_load_pass": share_pass, "primary_comparisons": comparison}


def plot(out, series, metrics, cuts):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.size": 9, "axes.spines.top": False, "axes.spines.right": False,
                         "axes.axisbelow": True, "pdf.fonttype": 42})
    fig, axes = plt.subplots(1, 3, figsize=(13.5, 3.5), layout="constrained",
                             gridspec_kw={"width_ratios": [1.25, 1, 1.3]})
    rolling, scatter, bars = axes
    for index, (name, rows) in enumerate(series.items()):
        col = COLORS[index]
        total = cumulative(rows)
        x = range(WINDOW, len(rows) + 1)
        rolling.plot(x, [100 * (total[t] - total[t - WINDOW]) / WINDOW for t in x],
                     label=name, color=col, lw=1.25)
        score = metrics[name]
        y = score["accuracy"] * 100
        lo, hi = score["accuracy_ci95"]
        scatter.errorbar(score["cost_per_1k"], y, yerr=[[max(0., y - lo * 100)], [max(0., hi * 100 - y)]],
                         marker="o", color=col, linestyle="none", capsize=3)
    for cut in cuts:
        rolling.axvline(cut, color="#666666", linewidth=.9, linestyle="--")
    labels, offset = [], 0
    for phase in range(len(cuts) + 1):
        for index, (name, score) in enumerate(metrics.items()):
            bottom = 0
            for tier, value in enumerate(score["phases"][phase]["tier_load"]):
                bars.bar(offset, 100 * value, bottom=bottom, color=TIERS[tier], width=.86,
                         label=f"S{tier}" if not offset else None)
                bottom += value * 100
            labels.append((offset, str(index + 1)))
            offset += 1
        bars.text(offset - (len(metrics) + 1) / 2, 105, f"P{phase}", ha="center")
        offset += .6
    bars.set_xticks(*zip(*labels), fontsize=7)
    bars.set_ylim(0, 114)
    bars.legend(ncol=3, loc="lower center", bbox_to_anchor=(.5, -0.24), frameon=False)
    handles, names = rolling.get_legend_handles_labels()
    fig.legend(handles, [f"{i + 1}  {n}" for i, n in enumerate(names)], loc="outside upper center",
               ncol=len(names), frameon=False)
    rolling.set(title=f"A   {WINDOW}-item rolling accuracy", xlabel="Processed items", ylabel="Accuracy (%)")
    scatter.set(title="B   Accuracy vs. list-price cost", xlabel="Dollars per 1K items", ylabel="Accuracy (%)")
    bars.set(title="C   Serving tier share by phase", xlabel="Arm number", ylabel="Traffic (%)")
    for ax in axes:
        ax.grid(axis="y", alpha=.23)
    fig.savefig(out / "plot.png", dpi=300)
    fig.savefig(out / "plot.pdf")
    plt.close(fig)


def analyze(out_dir, draw=True):
    out = Path(out_dir)
    plan = json.loads((out / "plan.json").read_text())
    if "spend_usd" not in plan:
        raise ValueError("pilot did not finish")
    cuts = plan["shocks"]
    series, metrics = {}, {}
    for name in plan["arms"]:
        rows = [json.loads(line) for line in (out / f"{name}.jsonl").read_text().splitlines()]
        if len(rows) != plan["n"] or any(r["t"] != t for t, r in enumerate(rows)):
            raise ValueError(f"incomplete or misordered rows for {name}")
        if series and any((a["gold"], a["phase"]) != (b["gold"], b["phase"])
                          for a, b in zip(next(iter(series.values())), rows)):
            raise ValueError(f"unpaired stream for {name}")
        series[name] = rows
        metrics[name] = basic(rows)
        points = [0, *cuts, len(rows)]
        metrics[name]["phases"] = [basic(rows[a:b]) for a, b in zip(points, points[1:])]
        metrics[name]["recovery_items"] = recover(rows, cuts)
    verdict = decide(metrics)
    if PRIMARY[0] in series:
        for name in PRIMARY[1:]:
            if name in series:
                metrics[name]["paired_vs_full"] = paired_interval(series[PRIMARY[0]], series[name], cuts)
    result = {"plan": plan, "arms": metrics, "verdict": verdict}
    (out / "metrics.json").write_text(json.dumps(result, indent=2) + "\n")
    summary = {"n_items": plan["n"], "shocks": cuts, "total_subq_spend_usd": plan["spend_usd"],
               "unreconciled_reservations_usd": plan.get("unreconciled_reservations_usd", 0),
               "arms": {name: {"accuracy_pct": round(100 * m["accuracy"], 4),
                               "cost_per_1k_usd": round(m["cost_per_1k"], 6),
                               "recovery_items": m["recovery_items"],
                               "tier_load_pct": {f"S{i}": round(100 * share, 4)
                                                 for i, share in enumerate(m["tier_load"])}}
                        for name, m in metrics.items()},
               "verdict": verdict}
    if "profile" in plan:
        summary["profile"] = plan["profile"]
        summary["additional_subq_spend_usd"] = plan["additional_subq_spend_usd"]
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    if draw:
        plot(out, series, metrics, cuts)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out_dir", type=Path)
    args = parser.parse_args()
    result = analyze(args.out_dir)
    print(json.dumps(result["verdict"], indent=2))


if __name__ == "__main__":
    main()
