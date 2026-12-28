"""V2 pilot: System 2-maintained System 1 prompt and confidence fallback, with a System 2 memory of
all delayed labels and System 0 rules layered on top.

`collect --stream dev|test` makes the model calls; `analyze --stream dev|test` routes, scores and
plots. Dev is the v1 test stream; test is a fresh slice disjoint from every v1 item.
"""
import argparse
import collections
import csv
import json
import random
from pathlib import Path

import numpy as np

import analyze
import data
import run
from client import BudgetExceeded, Client
from skills import Memory, Skills, compile_rule, rule_quality, wilson_lower

SLICE = run.STATE / "slice_v2.json"
LEDGER = run.STATE / "cache_v2.jsonl"
CSV = Path.home() / "data/aml2021/amazon dataset/amazon_train.csv"
OUT = {"dev": run.RESULTS / "v2_dev", "test": run.RESULTS / "v2"}
BASELINES = ("fallback_plain", "fallback_refresh", "evolving_fallback")


class Models(run.Models):
    memory_key = "past_examples"
    memory_note = " past_examples are similar products and where they were filed, oldest first."


class LabelMemory(Memory):
    """Every delayed true label, right or wrong before, so confusable categories stay balanced.

    Equally similar titles go to the most recent; results are listed oldest first."""

    def __init__(self, k=5, floor=0.15):
        super().__init__(k, floor)

    def retrieve(self, title):
        if not self.rows:
            return []
        self.fit()
        vectorizer, matrix = self.index
        scores = (matrix @ vectorizer.transform([title]).T).toarray().ravel()
        best = sorted(range(len(scores)), key=lambda i: (-scores[i], -i))[:self.k]
        return [{"title": self.rows[i][0], "category": self.rows[i][1]}
                for i in sorted(best) if scores[i] >= self.floor]


def fresh_split(rows, used_titles, labels, seed=2, size=data.TEST):
    """A natural-frequency stream over `labels` that shares no title with `used_titles`."""
    unused = [(i, r) for i, r in rows if "n" + r["BROWSE_NODE_ID"] in labels
              and data.clean(r["TITLE"], 200).lower() not in used_titles]
    return data.split(unused, seed=seed, exemplars=0, calibration=0, dev=0, test=size)["test"]


def build_fresh(v1):
    used = {i["title"].lower() for part in v1.values() for i in part}
    csv.field_size_limit(10 ** 9)
    with open(CSV, newline="", encoding="utf-8", errors="replace") as f:
        rows = [(n, {"TITLE": r["TITLE"][:200], "BRAND": r["BRAND"][:60],
                     "BULLET_POINTS": r["BULLET_POINTS"][:300], "BROWSE_NODE_ID": r["BROWSE_NODE_ID"]})
                for n, r in enumerate(csv.DictReader(f))]
    items = fresh_split(rows, used, {i["label"] for i in v1["exemplars"]})
    SLICE.write_text(json.dumps(items))
    return items


def load_stream(name, v1, config):
    if name == "dev":
        items = v1["test"]
    else:
        items = json.loads(SLICE.read_text()) if SLICE.exists() else build_fresh(v1)
    c = config["test"]
    return run.Stream(items, c["shock"], c["group"], seed=1 if name == "dev" else 3)


def run_base(models, stream, taxonomy):
    """System 1 (maintained prompt, memory) and System 2 (memory) answers for every item.

    The routed arm uses only these System 2 answers; see `ours_answers`."""
    categories = run.NewCategories(models, stream, taxonomy)
    memory, guidance, failures, prompts = LabelMemory(), "", [], []
    s1, s2, cost = [], [], 0.0
    for block in stream.blocks():
        options = dict(categories.taxonomy)
        memory.fit()

        def both(t):
            item = stream.items[t]
            past = memory.retrieve(item["title"])
            return (models.s1(item, options, guidance, past), models.s2(item, options, past))
        for a, b in models.map(both, block):
            s1.append(a)
            s2.append(b)
        revealed = stream.revealed_after(block)
        categories.add(revealed)
        for t in revealed:
            memory.add(stream.items[t]["title"], stream.truth[t])
        new = [{"title": stream.items[t]["title"],
                "predicted": f"{s1[t]['label']} ({categories.taxonomy.get(s1[t]['label'], '')[:60]})",
                "true": f"{stream.truth[t]} ({categories.taxonomy[stream.truth[t]][:60]})"}
               for t in revealed if s1[t]["label"] != stream.truth[t]]
        if new:
            failures += new
            guidance, spent = models.guidance(guidance, failures[-40:])
            cost += spent
            prompts.append({"after_item": block.stop, "prompt": guidance})
    return {"s1": s1, "s2": s2, "extra_cost": categories.cost + cost, "prompts": prompts}


def ours_answers(evolving, base):
    """System 1 keeps the maintained prompt without memory; System 2 answers with the memory."""
    return {"s1": evolving["s1"], "s2": base["s2"], "extra_cost": evolving["extra_cost"]}


def route(models, stream, base, prepared, exemplars, params):
    """Layer System 0 rules over confidence fallback on the answers in `base`.

    A rule serves after agreeing with the fallback answer in shadow and matching a true label. It is
    regenerated as soon as a true label contradicts it, goes back to shadow when a new category
    appears, and is dropped when spot checks disagree with it. No rule serves a category that System 1
    confused with a new one. Only calls a deployment would make are charged."""
    use_rules = params["rules"]
    categories = run.NewCategories(models, stream, prepared["taxonomy"])
    skills = Skills(theta_s2=params["theta_s2"])
    for row in prepared["calibration"]:
        skills.s2_score[row["label"]].append(row["label"] == row["truth"])
    rules, tried, labels, records, events = {}, {}, [], [], []
    served = collections.Counter()
    false_fires = collections.defaultdict(list)
    drifted = set()  # answers System 1 gave on items that turned out to be in a new category
    changed = 0  # number of labels seen when the last new category appeared
    calibration = sum(row["cost"] for row in prepared["calibration"]) if use_rules else 0.0
    overhead = 0.0

    def log(t, kind, category, **more):
        events.append({"item": t, "event": kind, "category": category, **more})

    def compile_for(t, c):
        nonlocal overhead
        positives = [i["title"] for i, y in exemplars + labels if y == c][-20:]
        if not positives:
            return
        others = [i["title"] for i, y in exemplars if y != c]
        negatives = false_fires[c][-20:] + random.Random(c).sample(others, min(20, len(others)))
        code, cost = models.rule(c, categories.taxonomy, positives, negatives)
        overhead += cost
        match = compile_rule(code)
        if not match or any(match(i) for i, y in labels if y != c):
            return
        precision, recall = rule_quality(match, c, exemplars)
        # exemplars predate any new category, so its rules rest on labels and shadow agreement
        if c in categories.base and (precision < params["rule_precision"] or recall < 0.2):
            return
        hits = sum(y == c and match(i) for i, y in labels[changed:])
        rules[c] = {"match": match, "code": code, "serving": False, "n": 0, "agree": 0, "hits": hits}
        log(t, "shadow", c, precision=precision, recall=recall, code=code)

    for block in stream.blocks():
        for t in block:
            item = stream.items[t]
            matched = [c for c, r in rules.items() if r["match"](item)]
            fired = [c for c in matched if rules[c]["serving"]]
            spot = t in stream.spot
            s1, s2 = base["s1"][t], base["s2"][t]
            if len(fired) == 1 and not spot:
                pred, level = fired[0], 0
                cost = s1["cost"] if t in stream.labeled else 0.0
            else:
                escalate = (s1["conf"] < params["tau"] or bool(spot and fired)
                            or params["drift"] and s1["label"] in drifted)
                pred = (s2["label"] or s1["label"]) if escalate else s1["label"]
                level = 2 if escalate else 1
                cost = s1["cost"] + (s2["cost"] if escalate else 0.0)
            records.append({"i": t, "truth": stream.truth[t], "pred": pred, "level": level,
                            "cost": cost})
            served[pred] += 1
            for c in matched:
                if not rules[c]["serving"]:
                    rules[c]["n"] += 1
                    rules[c]["agree"] += pred == c
            if spot and len(fired) == 1 and skills.observe_lower(fired[0], fired[0] != pred):
                del rules[fired[0]]
                log(t, "demote", fired[0], reason="spot check")

        revealed = stream.revealed_after(block)
        known = len(categories.taxonomy)
        categories.add(revealed)
        if len(categories.taxonomy) > known:
            changed = len(labels)
            for c, rule in rules.items():
                if rule["serving"]:
                    skills.level[c] = 2
                    log(block.stop, "demote", c, reason="new category")
                rule.update(serving=False, n=0, agree=0, hits=0)
        stale = set()
        for t in revealed:
            item, truth = stream.items[t], stream.truth[t]
            labels.append((item, truth))
            if truth not in categories.base and base["s1"][t]["label"] in categories.base:
                c = base["s1"][t]["label"]
                drifted.add(c)
                if c in rules:
                    if rules[c]["serving"]:
                        skills.level[c] = 2
                        log(block.stop, "demote", c, reason="confused with a new category")
                    del rules[c]
            s2 = base["s2"][t]
            if use_rules and records[t]["level"] != 2:
                overhead += s2["cost"]
            if truth in rules and rules[truth]["match"](item):
                rules[truth]["hits"] += 1
            if s2["label"]:
                skills.s2_score[s2["label"]].append(s2["label"] == truth)
            for c, rule in list(rules.items()):
                if c != truth and rule["match"](item):
                    false_fires[c].append(item["title"])
                    stale.add(c)
                    if rule["serving"]:
                        skills.level[c] = 2
                        log(block.stop, "demote", c, reason="true label")
                    del rules[c]
        for c, rule in rules.items():
            if (not rule["serving"] and c not in drifted and rule["n"] >= params["n_min"]
                    and rule["hits"] >= params["min_hits"] and skills.s2_ok(c)
                    and wilson_lower(rule["agree"], rule["n"]) >= params["theta_promote"]):
                rule["serving"] = True
                skills.level[c] = 0
                skills.cusum[c] = 0.0
                log(block.stop, "promote", c, agree=rule["agree"], n=rule["n"])
        if use_rules:
            busy = {c for c, n in served.items()
                    if n >= params["min_traffic"] and tried.get(c) != len(labels) // 25}
            for c in sorted((busy | stale) - set(rules) - drifted):
                if c in categories.taxonomy:
                    tried[c] = len(labels) // 25
                    compile_for(block.stop, c)
    return {"records": records, "events": events, "calibration_cost": calibration,
            "extra_cost": overhead + base["extra_cost"]}


# ---------------------------------------------------------------- analysis

def as_arm(result):
    records = result["records"]
    return analyze.Arm([r["pred"] == r["truth"] for r in records], [r["cost"] for r in records],
                       result["extra_cost"] + result["calibration_cost"],
                       np.array([r["level"] for r in records]))


def summarize(stream, prepared, frozen, refresh, evolving, ours, no_s0, s1_memory):
    truth = stream.truth
    arm = as_arm(ours)
    families = {
        "fallback_plain": analyze.Fallback(frozen["s1"], frozen["s2"], truth, 0.0),
        "fallback_refresh": analyze.Fallback(refresh["s1"], refresh["s2"], truth,
                                             refresh["extra_cost"]),
        "evolving_fallback": analyze.Fallback(evolving["s1"], refresh["s2"], truth,
                                              evolving["extra_cost"] + refresh["extra_cost"])}
    fires = analyze.rule_fires(prepared, stream)
    arms = {"ours": arm, "ours_no_s0": as_arm(no_s0),
            "ours_s1_memory": as_arm(s1_memory),
            "s2_only": analyze.single(refresh["s2"], truth, refresh["extra_cost"], 2),
            "s1_only": analyze.single(refresh["s1"], truth, refresh["extra_cost"], 1),
            "s0_only": analyze.s0_only(prepared, stream, fires),
            "evolving_prompt": analyze.single(evolving["s1"], truth, evolving["extra_cost"], 1),
            "hindsight_fixed": analyze.hindsight(prepared, stream, fires, refresh,
                                                 arm.cost_per_item)}
    comparisons = {}
    for name, family in families.items():
        cheapest = min(c for c, _ in family.points)
        matched = family.at(max(arm.cost_per_item, cheapest))
        arms[name] = matched
        difference = arm.correct - matched.correct
        reach = [c for c, a in family.points if a >= arm.correct.mean()]
        comparisons[name] = {
            "baseline_accuracy": float(matched.correct.mean()),
            "baseline_cost_per_1k_items": 1000 * matched.cost_per_item,
            "margin": float(difference.mean()), "margin_ci95": analyze.bootstrap(difference),
            "cost_per_1k_items_to_match_ours": 1000 * min(reach) if reach else None,
            "max_accuracy_any_cost": max(a for _, a in family.points)}
    bins = []
    for start in range(0, len(truth), analyze.WINDOW):
        chunk = arm.levels[start:start + analyze.WINDOW]
        bins.append({"start": start, **{f"s{k}": float((chunk == k).mean()) for k in (0, 1, 2)}})
    level0 = [r for r in ours["records"] if r["level"] == 0]
    return {
        "items": len(truth), "shock": stream.shock, "merged": sorted(stream.group),
        "merged_share_post_shock": float(np.mean([y == stream.new_label for y in truth[stream.shock:]])),
        "arms": {k: analyze.describe(v, stream) for k, v in arms.items()},
        "kill_line": {"required_margin": analyze.KILL_MARGIN, "comparisons": comparisons},
        "verdict": "GO" if all(c["margin"] > analyze.KILL_MARGIN for c in comparisons.values())
        else "NO-GO",
        "ours": {"share_by_level": {f"s{k}": float((arm.levels == k).mean()) for k in (0, 1, 2)},
                 "share_over_time": bins,
                 "s0_items": len(level0),
                 "s0_accuracy": (sum(r["pred"] == r["truth"] for r in level0) / len(level0)
                                 if level0 else None),
                 "promotions": sum(e["event"] == "promote" for e in ours["events"]),
                 "demotions": sum(e["event"] == "demote" for e in ours["events"]),
                 "calibration_cost": ours["calibration_cost"], "overhead_cost": ours["extra_cost"]},
        "_series": {k: v.correct.tolist() for k, v in arms.items()},
        "_points": {k: [[1000 * c, a] for c, a in f.points] for k, f in families.items()}}


# ---------------------------------------------------------------- CLI

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["collect", "analyze"])
    parser.add_argument("--stream", choices=["dev", "test"], default="dev")
    parser.add_argument("--cap", type=float, default=7.5)
    parser.add_argument("--params", help="JSON overrides for the router")
    args = parser.parse_args()
    v1 = json.loads((run.STATE / "slice.json").read_text())
    config = json.loads((run.HERE / "config.json").read_text())
    params = {**json.loads((run.HERE / "config_v2.json").read_text()), **json.loads(args.params or "{}")}
    prepared = json.loads((run.RESULTS / "prepared.json").read_text())
    stream = load_stream(args.stream, v1, config)
    client = Client(LEDGER, cap=args.cap)
    models = Models(client, s1_options="descriptions")
    out = OUT[args.stream]
    # dev shares its items with the v1 test run, whose baseline answers are reused
    baselines = run.RESULTS / "test_descriptions" if args.stream == "dev" else out
    try:
        if args.stage == "collect":
            plain = run.Models(client, s1_options="descriptions")
            if args.stream == "test":
                for name, fn in (("frozen", run.run_frozen), ("refresh", run.run_refresh),
                                 ("evolving", run.run_evolving)):
                    run.dump(out / f"{name}.json", fn(plain, stream, prepared["taxonomy"]))
                    print(f"{name} done; v2 spend ${client.spent:.3f}", flush=True)
            run.dump(out / "base.json", run_base(models, stream, prepared["taxonomy"]))
        else:
            loaded = {n: json.loads((baselines / f"{n}.json").read_text())
                      for n in ("frozen", "refresh", "evolving")}
            base = json.loads((out / "base.json").read_text())
            exemplars = [(i, i["label"]) for i in v1["exemplars"]]
            answers = ours_answers(loaded["evolving"], base)
            ours = route(models, stream, answers, prepared, exemplars, params)
            no_s0 = route(models, stream, answers, prepared, exemplars, {**params, "rules": False})
            s1_memory = route(models, stream, base, prepared, exemplars, params)
            summary = summarize(stream, prepared, loaded["frozen"], loaded["refresh"],
                                loaded["evolving"], ours, no_s0, s1_memory)
            analyze.plot(summary, out / "plot.png", {
                "ours": ("v2", "C3", 2.2), "evolving_fallback": ("maintained prompt + fallback", "C4", 1.4),
                "ours_no_s0": ("v2 without System 0", "C6", 1.0),
                "ours_s1_memory": ("v2 with memory also in System 1", "C8", 1.0),
                "evolving_prompt": ("maintained prompt only", "C9", 1.0)})
            del summary["_series"], summary["_points"]
            run.dump(out / "ours.json", {**ours, "params": params})
            run.dump(out / "summary.json", summary)
            with (out / "items.jsonl").open("w") as f:
                for t, (item, r) in enumerate(zip(stream.items, ours["records"])):
                    f.write(json.dumps({**r, "row": item["id"], "labeled": t in stream.labeled,
                                        "spot": t in stream.spot, "conf": answers["s1"][t]["conf"],
                                        "s1": answers["s1"][t]["label"],
                                        "s2": base["s2"][t]["label"]}) + "\n")
            for k, v in summary["arms"].items():
                print(f"{k:18s} acc {v['accuracy']:.4f} $/1k {v['cost_per_1k_items']:.3f} "
                      f"pre {v['accuracy_pre_shock']:.3f} post {v['accuracy_post_shock']:.3f} "
                      f"last500 {v['accuracy_last_500']:.3f} recover {v['items_to_recover']}")
            for k, v in summary["kill_line"]["comparisons"].items():
                print(k, json.dumps(v))
            print(summary["verdict"], json.dumps(
                {k: v for k, v in summary["ours"].items() if k != "share_over_time"}))
    except BudgetExceeded as error:
        raise SystemExit(f"BUDGET CAP: {error}")
    finally:
        print(f"v2 spend (list price) ${client.spent:.3f}", flush=True)


if __name__ == "__main__":
    main()
