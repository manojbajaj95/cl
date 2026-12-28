"""Stream runner: baselines and the closed-loop System 2/1/0 router.

Stages: `prepare` (category descriptions, System 2 calibration, initial System 0 rules),
then `run --stream dev|test --arms refresh evolving ours frozen`
(`memory` is a post-hoc ablation).
"""
import argparse
import collections
import json
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import data
from client import BudgetExceeded, Client, obj
from skills import Memory, Skills, compile_rule, rule_quality

HERE = Path(__file__).parent
STATE = Path.home() / "data/system012"
RESULTS = HERE / "results"
BLOCK, LABEL_SHARE, SPOT_SHARE, WORKERS = 50, 0.05, 0.03, 10
RULE_MAX_TOKENS = 10000
TASK = ("You classify Amazon product listings into browse-node categories. "
        "Choose the one category ID under which this product is filed.")
MEMORY_NOTE = (" past_corrections shows how similar products are currently filed; "
               "it is newer than the category descriptions.")


def product(item):
    return {"title": item["title"], "brand": item["brand"], "bullets": item["bullets"]}


def payload(item, corrections, key="past_corrections"):
    state = {"product": product(item)}
    if corrections:
        state[key] = corrections
    return state


def lines(taxonomy):
    return "\n".join(f"{k}: {taxonomy[k]}" for k in sorted(taxonomy))


class Models:
    memory_key, memory_note = "past_corrections", MEMORY_NOTE

    def __init__(self, client, workers=WORKERS, s1_options="names"):
        self.client = client
        self.s1_options = s1_options
        self.pool = ThreadPoolExecutor(workers)

    def map(self, fn, xs):
        return list(self.pool.map(fn, xs))

    def s1(self, item, taxonomy, guidance="", corrections=(), full=()):
        """System 1 is billed for every option token, so "names" drops descriptions not in `full`."""
        if self.s1_options == "names":
            taxonomy = {k: v if k in full else v.split(":")[0] for k, v in taxonomy.items()}
        instructions = TASK + (self.memory_note if corrections else "") + (f"\n{guidance}" if guidance else "")
        return self.client.snap(payload(item, list(corrections), self.memory_key), instructions, taxonomy)

    def s2(self, item, taxonomy, corrections=(), sample=0):
        system = TASK + (self.memory_note if corrections else "") + "\nCategories:\n" + lines(taxonomy)
        answer, cost = self.client.savant(
            system, json.dumps(payload(item, list(corrections), self.memory_key)),
            obj(category={"type": "string", "enum": sorted(taxonomy)}), sample)
        return {"label": answer and answer.get("category"), "cost": cost}

    def describe(self, titles, note=""):
        answer, cost = self.client.savant(
            "You name an unlabeled product category from example listings. Give a short name and a "
            "description (at most 35 words) of what belongs in it." + note,
            json.dumps(titles), obj(name={"type": "string"}, description={"type": "string"}))
        return (f"{answer['name']}: {answer['description']}" if answer else None), cost

    def rewrite(self, category, taxonomy, evidence):
        answer, cost = self.client.savant(
            "You maintain the description of one product category used by a fast classifier that "
            "cannot be retrained. The taxonomy has changed or the classifier has confused categories. "
            "Using the evidence (true labels are authoritative and newer than any description), "
            "rewrite the description in at most 60 words. If products formerly of this kind are now "
            "filed elsewhere, say which category ID they go to.",
            json.dumps({"category": category, "current": taxonomy[category],
                        "other_categories": {k: taxonomy[k] for k in evidence["mentions"] if k != category},
                        "true_labels": evidence["labels"], "ambiguous": evidence["ambiguous"]}),
            obj(description={"type": "string"}))
        return (answer["description"] if answer else taxonomy[category]), cost

    def guidance(self, current, failures):
        answer, cost = self.client.savant(
            "You maintain the single instruction prompt of a fast product classifier that cannot be "
            "retrained. It sees your prompt and the category list. Update the prompt so that it avoids "
            "the failures below (true categories are authoritative; the taxonomy may have changed). "
            "Keep it under 200 words.",
            json.dumps({"current_prompt": current, "failures": failures}),
            obj(prompt={"type": "string"}))
        return (answer["prompt"] if answer else current), cost

    def rule(self, category, taxonomy, positives, negatives):
        answer, cost = self.client.savant(
            "Write a high-precision Python rule that recognizes one product category. Define exactly "
            "`def match(title, brand, bullets):` (all three are strings) returning True only when clearly "
            "in the category. You may use the preloaded `re` module and basic builtins; no imports, no "
            "while loops, no try, no names starting with underscore. Generalize beyond the examples; "
            "prefer abstaining. Answer quickly: a few keyword checks in under 25 lines is enough.",
            json.dumps({"category": taxonomy[category], "in_category": positives,
                        "not_in_category": negatives}),
            obj(code={"type": "string"}), max_tokens=RULE_MAX_TOKENS)
        return (answer["code"] if answer else ""), cost


# ---------------------------------------------------------------- preparation

def prepare(models, slice_):
    by_label = collections.defaultdict(list)
    for item in slice_["exemplars"]:
        by_label[item["label"]].append(item)
    labels = sorted(by_label)
    described = models.map(lambda c: models.describe([i["title"] for i in by_label[c][:20]]), labels)
    taxonomy = {c: text or c for c, (text, _) in zip(labels, described)}
    calibration = models.map(lambda i: models.s2(i, taxonomy), slice_["calibration"])

    def initial_rule(c):
        rng = random.Random(c)
        others = [i for i in slice_["exemplars"] if i["label"] != c]
        return models.rule(c, taxonomy, [i["title"] for i in by_label[c][:20]],
                           [i["title"] for i in rng.sample(others, min(20, len(others)))])
    written = models.map(initial_rule, labels)
    history = [(i, i["label"]) for i in slice_["exemplars"]]
    rules = {}
    for c, (code, cost) in zip(labels, written):
        compiled = compile_rule(code)
        precision, recall = rule_quality(compiled, c, history) if compiled else (0.0, 0.0)
        rules[c] = {"code": code, "cost": cost, "compiles": compiled is not None,
                    "precision": precision, "recall": recall}
    return {"taxonomy": taxonomy, "rules": rules,
            "describe_cost": sum(cost for _, cost in described),
            "calibration": [{"truth": i["label"], **p} for i, p in zip(slice_["calibration"], calibration)]}


# ---------------------------------------------------------------- stream

class Stream:
    def __init__(self, items, shock, group, new_label="n_new", seed=1):
        self.items, self.shock, self.group, self.new_label = items, shock, set(group), new_label
        self.truth = [new_label if t >= shock and i["label"] in self.group else i["label"]
                      for t, i in enumerate(items)]
        rng = random.Random(seed)
        self.labeled = {t for t in range(len(items)) if rng.random() < LABEL_SHARE}
        rng = random.Random(seed + 1)
        self.spot = {t for t in range(len(items)) if rng.random() < SPOT_SHARE}

    def blocks(self):
        for start in range(0, len(self.items), BLOCK):
            yield range(start, min(start + BLOCK, len(self.items)))

    def revealed_after(self, block):
        """Labels that arrive once `block` is done: the audited items of the block before it."""
        return [t for t in range(block.start - BLOCK, block.start) if t in self.labeled]


class NewCategories:
    """Shared taxonomy refresh: a label seen for the first time becomes a new option."""

    def __init__(self, models, stream, base):
        self.models, self.stream = models, stream
        self.taxonomy = dict(base)
        self.titles = collections.defaultdict(list)
        self.cost = 0.0
        self.base = set(base)

    def add(self, revealed):
        changed = set()
        for t in revealed:
            label = self.stream.truth[t]
            if label not in self.base and len(self.titles[label]) < 10:
                self.titles[label].append(self.stream.items[t]["title"])
                changed.add(label)
        for label in sorted(changed):
            text, cost = self.models.describe(self.titles[label])
            self.cost += cost
            self.taxonomy[label] = text or label


def run_frozen(models, stream, base):
    """Plain System 1 and System 2 with the initial category list."""
    s1 = models.map(lambda i: models.s1(i, base), stream.items)
    s2 = models.map(lambda i: models.s2(i, base), stream.items)
    return {"s1": s1, "s2": s2, "extra_cost": 0.0}


def run_refresh(models, stream, base):
    """System 1 and System 2 with new categories added from the delayed labels."""
    categories = NewCategories(models, stream, base)
    s1, s2 = [], []
    for block in stream.blocks():
        taxonomy = dict(categories.taxonomy)
        items = [stream.items[t] for t in block]
        s1 += models.map(lambda i: models.s1(i, taxonomy), items)
        s2 += models.map(lambda i: models.s2(i, taxonomy), items)
        categories.add(stream.revealed_after(block))
    return {"s1": s1, "s2": s2, "extra_cost": categories.cost}


def run_memory(models, stream, base):
    """Post-hoc ablation: run_refresh plus the router's correction memory, with no routing state."""
    categories = NewCategories(models, stream, base)
    memory, s1, s2 = Memory(), [], []
    for block in stream.blocks():
        taxonomy = dict(categories.taxonomy)
        memory.fit()

        def both(t):
            item = stream.items[t]
            corrections = memory.retrieve(item["title"])
            return (models.s1(item, taxonomy, corrections=corrections),
                    models.s2(item, taxonomy, corrections))
        for a, b in models.map(both, block):
            s1.append(a)
            s2.append(b)
        revealed = stream.revealed_after(block)
        categories.add(revealed)
        for t in revealed:
            truth = stream.truth[t]
            if truth not in categories.base or {s1[t]["label"], s2[t]["label"]} != {truth}:
                memory.add(stream.items[t]["title"], truth)
    return {"s1": s1, "s2": s2, "extra_cost": categories.cost}


def run_evolving(models, stream, base):
    """System 1 under a single System 2-maintained prompt, updated after failures."""
    categories = NewCategories(models, stream, base)
    guidance, failures, s1, prompts, cost = "", [], [], [], 0.0
    for block in stream.blocks():
        taxonomy = dict(categories.taxonomy)
        s1 += models.map(lambda t: models.s1(stream.items[t], taxonomy, guidance), block)
        revealed = stream.revealed_after(block)
        categories.add(revealed)
        new = [{"title": stream.items[t]["title"],
                "predicted": f"{s1[t]['label']} ({categories.taxonomy.get(s1[t]['label'], '')[:60]})",
                "true": f"{stream.truth[t]} ({categories.taxonomy[stream.truth[t]][:60]})"}
               for t in revealed if s1[t]["label"] != stream.truth[t]]
        if new:
            failures += new
            guidance, spent = models.guidance(guidance, failures[-40:])
            cost += spent
            prompts.append({"after_item": block.stop, "prompt": guidance})
    return {"s1": s1, "extra_cost": categories.cost + cost, "prompts": prompts}


class Router:
    """The closed-loop System 2/1/0 arm."""

    def __init__(self, models, stream, prepared, history, params):
        self.models, self.stream, self.params = models, stream, params
        self.categories = NewCategories(models, stream, prepared["taxonomy"])
        self.taxonomy = self.categories.taxonomy
        self.exemplars = history
        self.skills = Skills(theta_promote=params["theta_promote"], theta_s2=params["theta_s2"])
        self.rewritten = set()
        for row in prepared["calibration"]:
            self.skills.s2_score[row["label"]].append(row["label"] == row["truth"])
        self.calibration_cost = sum(row["cost"] for row in prepared["calibration"])
        self.memory = Memory()
        self.rules, self.tried = {}, {}
        self.labels = []          # (item, true label) revealed so far
        self.ambiguous = []       # (item, answer a, answer b) from System 2 self-disagreement
        self.accepted = collections.Counter()
        self.confused = collections.defaultdict(set)  # category -> ids wrongly given to it
        self.overhead = 0.0
        self.events = []

    def predict(self, t):
        item = self.stream.items[t]
        fired = [c for c, rule in self.rules.items() if self.skills.level[c] == 0 and rule["match"](item)]
        spot = t in self.stream.spot
        if len(fired) == 1 and not spot:
            return {"pred": fired[0], "level": 0, "cost": 0.0, "lower": fired[0]}
        corrections = self.memory.retrieve(item["title"])
        s1 = self.models.s1(item, self.taxonomy, corrections=corrections, full=self.rewritten)
        out = {"s1": s1["label"], "conf": s1["conf"], "cost": s1["cost"],
               "lower": fired[0] if len(fired) == 1 else s1["label"]}
        level = self.skills.level[s1["label"]]
        if not spot and level <= 1 and s1["conf"] >= self.params["tau_floor"]:
            return {**out, "pred": s1["label"], "level": 1}
        s2 = self.models.s2(item, self.taxonomy, corrections)
        out["cost"] += s2["cost"]
        out.update(s2=s2["label"], pred=s2["label"] or s1["label"], level=2)
        if spot:
            again = self.models.s2(item, self.taxonomy, corrections, sample=1)
            out["cost"] += again["cost"]
            out["disagree"] = again["label"] != s2["label"]
            out["again"] = again["label"]
        return out

    def log(self, t, kind, category, **more):
        self.events.append({"item": t, "event": kind, "category": category, **more})

    def observe(self, t, category, failed):
        was = self.skills.level[category]
        if self.skills.observe_lower(category, failed):
            if was == 0:
                self.rules.pop(category, None)
            self.log(t, "demote", category, to=was + 1)

    def score_labels(self, revealed):
        """Feed delayed true labels back; returns the categories they correct."""
        touched = set()

        def check(t):
            item = self.stream.items[t]
            corrections = self.memory.retrieve(item["title"])
            s2 = self.models.s2(item, self.taxonomy, corrections)
            again = self.models.s2(item, self.taxonomy, corrections, sample=1)
            s1 = self.models.s1(item, self.taxonomy, corrections=corrections, full=self.rewritten)
            return s1, s2, again
        checked = self.models.map(check, revealed)
        for t, (s1, s2, again) in zip(revealed, checked):
            item, truth, record = self.stream.items[t], self.stream.truth[t], self.records[t]
            self.overhead += s1["cost"] + s2["cost"] + again["cost"]
            self.labels.append((item, truth))
            consistent = s2["label"] == again["label"]
            if s2["label"]:
                self.skills.s2_score[s2["label"]].append(consistent and s2["label"] == truth)
            if record["level"] < 2:
                self.observe(t, record["pred"], record["pred"] != truth)
            wrong = {p for p in (record["pred"], record.get("s1"), s1["label"]) if p and p != truth}
            for category in wrong:
                self.confused[category].add(item["id"])
            if wrong or truth not in self.categories.base:
                self.memory.add(item["title"], truth)
                touched |= wrong | {truth}
        return touched

    def rewrite(self, t, touched):
        jobs = []
        for c in sorted(touched):
            labels = [{"title": i["title"], "true_category": y} for i, y in self.labels
                      if y == c or i["id"] in self.confused[c]][-20:]
            ambiguous = [{"title": i["title"], "answers": [a, b]} for i, a, b in self.ambiguous
                         if c in (a, b)][-5:]
            if c in self.taxonomy and (labels or ambiguous):
                mentions = sorted({x["true_category"] for x in labels} |
                                  {x for a in ambiguous for x in a["answers"] if x in self.taxonomy})
                jobs.append((c, {"labels": labels, "ambiguous": ambiguous, "mentions": mentions}))
        snapshot = dict(self.taxonomy)
        written = self.models.map(lambda j: self.models.rewrite(j[0], snapshot, j[1]), jobs)
        for (c, _), (text, cost) in zip(jobs, written):
            self.overhead += cost
            self.taxonomy[c] = text
            self.rewritten.add(c)
            self.log(t, "rewrite", c, description=text)

    def compile(self, t, c):
        """Generate a rule for c and keep it only if it passes the retest."""
        history = self.exemplars + self.labels
        positives = [i["title"] for i, y in history if y == c][-20:]
        negatives = [i["title"] for i, y in self.labels if y != c and i["id"] in self.confused[c]][-20:]
        others = [i["title"] for i, y in self.exemplars if y != c]
        negatives += random.Random(c).sample(others, min(20, len(others)))
        if not positives:
            return False
        code, cost = self.models.rule(c, self.taxonomy, positives, negatives)
        self.overhead += cost
        match = compile_rule(code)
        if not match:
            return False
        precision, recall = rule_quality(match, c, self.exemplars)
        false_fire = any(match(i) for i, y in self.labels if y != c)
        passed = precision >= self.params["rule_precision"] and recall >= 0.2 and not false_fire
        self.log(t, "rule", c, passed=passed, precision=precision, recall=recall,
                 false_fire=false_fire, code=code)
        if passed:
            self.rules[c] = {"match": match, "code": code}
        return passed

    def run(self):
        self.records = []
        for block in self.stream.blocks():
            self.memory.fit()
            results = self.models.map(self.predict, block)
            for t, r in zip(block, results):
                r = {"i": t, "truth": self.stream.truth[t], **r}
                self.records.append(r)
                if r["level"] > 0:
                    if r.get("disagree"):
                        self.ambiguous.append((self.stream.items[t], r["s2"], r["again"]))
                    elif "s2" in r:
                        self.skills.agree[r["s1"]].append(r["s2"] == r["s1"])
                        if t in self.stream.spot:
                            self.observe(t, r["lower"], r["lower"] != r["s2"])
                if r["level"] < 2:
                    self.accepted[r["pred"]] += 1
            revealed = self.stream.revealed_after(block)
            self.categories.add(revealed)
            touched = self.score_labels(revealed)
            touched |= {x for i, a, b in self.ambiguous for x in (a, b)
                        if x in self.taxonomy and any(i is self.stream.items[t] for t in block)}
            if self.params.get("rewrite", True):
                self.rewrite(block.stop, touched)
            for c in sorted(touched):
                if c in self.rules and not self.compile(block.stop, c):
                    del self.rules[c]
                    self.skills.level[c] = 1
                    self.log(block.stop, "demote", c, to=1)
            candidates = []
            for c in sorted(self.taxonomy):
                if self.skills.ready_for_s1(c):
                    self.skills.promote(c)
                    self.log(block.stop, "promote", c, to=1)
                elif (self.skills.level[c] == 1 and self.skills.s2_ok(c) and self.accepted[c] >= 5
                      and self.tried.get(c) != len(self.labels) // 25):
                    candidates.append(c)
            for c in candidates:
                self.tried[c] = len(self.labels) // 25
                if self.compile(block.stop, c):
                    self.skills.promote(c)
                    self.log(block.stop, "promote", c, to=0)
        return {"records": self.records, "events": self.events,
                "extra_cost": self.overhead + self.categories.cost,
                "calibration_cost": self.calibration_cost}


# ---------------------------------------------------------------- CLI

def load_stream(slice_, config, name):
    c = config[name]
    return Stream(slice_[name][:c.get("items")], c["shock"], c["group"])


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["prepare", "run"])
    parser.add_argument("--stream", choices=["dev", "test"], default="dev")
    parser.add_argument("--arms", nargs="*", default=["refresh", "evolving", "ours"])
    parser.add_argument("--cap", type=float, default=12.0)
    parser.add_argument("--params", help="JSON overrides for the router")
    parser.add_argument("--tag", default="")
    parser.add_argument("--s1-options", choices=["names", "descriptions"], default="names")
    args = parser.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    slice_path = STATE / "slice.json"
    slice_ = (json.loads(slice_path.read_text()) if slice_path.exists() else
              data.build(Path.home() / "data/aml2021/amazon dataset/amazon_train.csv", slice_path))
    client = Client(STATE / "cache.jsonl", cap=args.cap)
    models = Models(client, s1_options=args.s1_options)
    try:
        if args.stage == "prepare":
            dump(RESULTS / "prepared.json", prepare(models, slice_))
        else:
            config = json.loads((HERE / "config.json").read_text())
            prepared = json.loads((RESULTS / "prepared.json").read_text())
            stream = load_stream(slice_, config, args.stream)
            params = {**config["params"], **json.loads(args.params or "{}")}
            out = RESULTS / f"{args.stream}_{args.s1_options}"
            for arm in args.arms:
                if arm == "ours":
                    history = [(i, i["label"]) for i in slice_["exemplars"]]
                    result = Router(models, stream, prepared, history, params).run()
                    result["params"] = params
                else:
                    run = {"refresh": run_refresh, "evolving": run_evolving, "frozen": run_frozen,
                           "memory": run_memory}[arm]
                    result = run(models, stream, prepared["taxonomy"])
                dump(out / f"{arm}{args.tag}.json", result)
                print(f"{arm}{args.tag} done; total spend ${client.spent:.3f}", flush=True)
    except BudgetExceeded as error:
        raise SystemExit(f"BUDGET CAP: {error}")
    finally:
        print(f"total spend (list price) ${client.spent:.3f}", flush=True)


if __name__ == "__main__":
    main()
