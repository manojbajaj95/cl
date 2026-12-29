"""Run paired ToolDrift arms using a shared list-price request ledger."""
import argparse
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import random

from . import benchmark as bench
from .client import (Client, MAX_CAP, SAVANT_MAX_TOKENS, SYNTHESIS_MAX_TOKENS,
                     encode, obj, request_key, reservation, savant_body, snap_body)
from .control_law import (ALPHA, BOOST, CALIBRATED_V2, PREREGISTERED, Bernoulli, Candidate,
                          Cusum, Slice, synthesize)

ARMS = ("full_s210", "static_3tier", "no_s0", "top_down_s210", "plain_fallback")
PRIMARY = ARMS[:3]
CONFIDENCE = .75
LAG = 25
MAINTENANCE_PERIOD = 100
GUIDANCE_BYTES = 240
TRAINING_BYTES = 1000
TEACHER = ("Route one enterprise request. Choose the best endpoint from the supplied catalog. "
           "Use exact metadata for automations, and prioritize explicit constraints over implied intent.")
STUDENT = "Choose one endpoint. Match identifiers, access scope and explicit constraints before general intent."
MAINTAIN = ("Write a short routing instruction for Snap, using only these observed corrections. "
            "Do not change available endpoint names. Return only the instruction (at most 200 characters).")
LABEL_SCHEMA = obj(label={"type": "string", "enum": list(bench.TOOLS)})
PROMPT_SCHEMA = obj(guidance={"type": "string"})


def warmup(n):
    return min(200, n // 6)


def request_state(req):
    return asdict(req)


def teacher_input(req):
    return encode({"tools": bench.DESCRIPTIONS, "request": request_state(req)})


def student_instruction(guidance):
    return STUDENT + (" " + guidance if guidance else "")


def clipped(value, size):
    # Bound the size on the wire as well as keeping the instruction short.
    return "".join(c for c in value if c.isascii() and (c.isalnum() or c in " .,:;-_!?"))[:size]


def prompt_input(examples):
    rows = []
    for example in examples:
        if len(encode(rows + [example])) > TRAINING_BYTES:
            break
        rows.append(example)
    return encode(rows)


def teacher_call(item):
    return "/chat/completions", savant_body(
        TEACHER, teacher_input(item.request), LABEL_SCHEMA, SAVANT_MAX_TOKENS)


def student_call(item, guidance):
    return "/systemone", snap_body(
        request_state(item.request), student_instruction(guidance), bench.DESCRIPTIONS)


def worst_case(items, arms, cached=()):
    # One common Savant classification per item, at most one Snap decision
    # per arm/item, plus all scheduled prompt maintenance (no cache savings).
    teacher = sum(reservation(*call) for i in items
                  if request_key(*(call := teacher_call(i))) not in cached)
    student = len(arms) * sum(reservation(*student_call(i, "x" * GUIDANCE_BYTES)) for i in items)
    maintained = len(set(arms) & {"full_s210", "static_3tier", "no_s0", "top_down_s210"})
    calls = len(range(MAINTENANCE_PERIOD, len(items), MAINTENANCE_PERIOD)) + 1
    # Maintenance input is itself a JSON string embedded in the message.
    synthesis = maintained * calls * reservation("/chat/completions", savant_body(
        MAINTAIN, '"' * TRAINING_BYTES, PROMPT_SCHEMA, SYNTHESIS_MAX_TOKENS))
    return (teacher + student + synthesis) / 10**9


@dataclass
class Observation:
    item: bench.Item
    prediction: str | None
    tier: int
    owner: int | None
    revision: int
    student: str | None
    accepted: bool
    teacher: str | None
    teacher_queried: bool
    audit: bool
    prompt_revision: int


class Arm:
    def __init__(self, name, client, prep, seed, event, profile=PREREGISTERED):
        self.name = name
        self.client = client
        self.prep = prep
        self.event = event
        self.profile = profile
        self.adaptive = name in ("full_s210", "top_down_s210")
        self.static = name == "static_3tier"
        self.top = name == "top_down_s210"
        self.slices = [Slice() for _ in bench.SLICES]
        self.rng = random.Random(seed + 2)
        self.pending = deque()
        self.examples = deque(maxlen=4)
        self.guidance = ""
        self.prompt_revision = 0
        self.static_rules = []
        self.global_detector = Cusum()
        self.teacher_gold = Bernoulli()
        self.teacher_gold_pass = False
        self.teacher_costs = []
        self.student_costs = []
        self.maintenance_cost = 0.
        self.refresh_needed = True
        self.tick = -1

    def state_for(self, label):
        k = bench.TOOL_SLICE.get(label)
        return self.slices[k] if k is not None else None

    def log(self, event, **fields):
        self.event({"t": self.tick, "event": event, **fields})

    def demotion(self, k, source):
        self.refresh_needed = True
        self.log("demote", slice=bench.SLICES[k], source=source, tier=self.slices[k].tier)

    def global_signal(self, error):
        if self.global_detector.update(error):
            self.global_detector = Cusum()
            for state in self.slices:
                state.boost = BOOST
            self.log("global_audit_boost")

    def classify(self, request):
        answer, cost = self.client.savant(TEACHER, teacher_input(request), LABEL_SCHEMA)
        label = answer.get("label") if isinstance(answer, dict) else None
        self.teacher_costs.append(cost)
        return (label if isinstance(label, str) and label in bench.TOOLS else None), cost

    def observe(self, obs, costs):
        item = obs.item
        gold = item.gold if item.gold_at is not None else None
        if self.adaptive and gold is not None:
            if not obs.teacher_queried:
                obs.teacher, cost = self.classify(item.request)
                costs["gold_screen_s2"] += cost
            self.teacher_gold.add(obs.teacher == gold)
            self.teacher_gold_pass = self.teacher_gold.lower(ALPHA) >= self.profile.teacher_gold_min
        reference = gold or obs.teacher
        if reference is not None:
            wrong = [x for x in (obs.student, obs.teacher) if x is not None and x != reference]
            if wrong:
                self.examples.append({"request": request_state(item.request), "wrong": wrong, "correct": reference})

        if self.static and self.tick < self.prep and reference:
            if item.request.metadata["payload_schema"] != "freeform":
                self.state_for(reference).synthesis.append((reference, item.request))
        if not self.adaptive:
            return

        owner = self.slices[obs.owner] if obs.owner is not None else None
        if owner is not None and obs.tier == owner.tier < 2 and owner.revision == obs.revision:
            if gold is not None:
                error = obs.prediction != gold
                self.global_signal(error)
                if owner.observe_drift("gold", error):
                    self.demotion(obs.owner, "gold")
            if (obs.audit and obs.teacher is not None and owner.revision == obs.revision):
                error = obs.prediction != obs.teacher
                if gold is None:
                    self.global_signal(error)
                if owner.observe_drift("audit", error):
                    self.demotion(obs.owner, "audit")

        if reference is None:
            return
        for state in self.slices:
            if state.candidate is not None:
                state.candidate.observe(item.t, item.request, reference)
        k = bench.TOOL_SLICE[reference]
        state = self.slices[k]
        selected = self.state_for(obs.student)
        if obs.prompt_revision == self.prompt_revision and obs.teacher is not None:
            if state.tier == 2:
                state.acceptance.add(obs.accepted and selected is state)
            if obs.accepted and selected.tier == 2:
                selected.student_errors.add(obs.student != reference)
                if gold is not None:
                    selected.teacher_errors.add(obs.teacher != gold)
        if state.tier == 1 and not state.cooldown and state.candidate is None:
            if item.request.metadata["payload_schema"] == "freeform":
                return
            state.synthesis.append((reference, item.request))
            if len(state.synthesis) >= 12 and (rules := self.compile_rules(state.synthesis, tail=3)):
                state.candidate = Candidate(k, rules, self.tick)
                self.log("freeze_rule", slice=bench.SLICES[k], rules=[asdict(r) for r in rules])

    @staticmethod
    def compile_rules(examples, tail=None):
        by_label = defaultdict(list)
        for label, request in examples:
            by_label[label].append(request)
        return tuple(rule for label, requests in by_label.items()
                     if (rule := synthesize(label, requests[-tail:] if tail else requests)) is not None)

    def maintenance(self):
        if self.adaptive and (not self.refresh_needed or any(s.tier < 2 for s in self.slices)):
            return 0.
        self.refresh_needed = False
        if not self.examples:
            return 0.
        answer, cost = self.client.savant(MAINTAIN, prompt_input(list(self.examples)),
                                        PROMPT_SCHEMA, SYNTHESIS_MAX_TOKENS)
        self.examples.clear()
        self.maintenance_cost += cost
        candidate = answer.get("guidance") if isinstance(answer, dict) else None
        if isinstance(candidate, str) and clipped(candidate, GUIDANCE_BYTES):
            guidance = clipped(candidate, GUIDANCE_BYTES)
            if guidance != self.guidance:
                self.guidance = guidance
                self.prompt_revision += 1
                if self.adaptive:
                    for state in self.slices:
                        state.reset_evidence()
                self.log("prompt_update", revision=self.prompt_revision, guidance=self.guidance)
        return cost

    def promote(self):
        if not self.adaptive or not self.teacher_costs or not self.student_costs:
            return
        c2 = sum(self.teacher_costs) / len(self.teacher_costs)
        c1 = sum(self.student_costs) / len(self.student_costs)
        for k, state in enumerate(self.slices):
            if state.can_promote_s1(self.teacher_gold_pass, c2, c1, self.maintenance_cost):
                state.promote(1, state.student_errors.mean, state.student_errors.mean)
                self.log("promote", tier=1, slice=bench.SLICES[k])
            if state.tier == 1 and not state.cooldown and state.candidate is not None:
                if state.candidate.passes(state.rule_alpha(self.profile), self.profile):
                    error = 1 - state.candidate.precision.mean
                    state.promote(0, error, error)
                    self.log("promote", tier=0, slice=bench.SLICES[k],
                             rules=[asdict(r) for r in state.rules])

    def begin_item(self, item):
        self.tick = item.t
        costs = defaultdict(float)
        while self.pending and self.pending[0].item.t + LAG <= item.t:
            self.observe(self.pending.popleft(), costs)
        if self.static and item.t == self.prep:
            self.static_rules = self.compile_rules(pair for s in self.slices for pair in s.synthesis)
            self.log("static_freeze", rules=[asdict(rule) for rule in self.static_rules])
            costs["maintenance"] += self.maintenance()
        elif (item.t and item.t % MAINTENANCE_PERIOD == 0 and
              self.name in ("full_s210", "no_s0", "top_down_s210")):
            costs["maintenance"] += self.maintenance()
        self.promote()
        return costs

    def step(self, item, costs=None):
        if costs is None:
            costs = self.begin_item(item)
        teacher = student = prediction = owner = None
        accepted = queried = snap_queried = False
        tier = 2

        def get_teacher(purpose):
            nonlocal teacher, queried
            if not queried:
                teacher, cost = self.classify(item.request)
                costs[purpose] += cost
                queried = True
            return teacher

        if self.top:
            get_teacher("gate")
        if self.adaptive:
            rules = []
            for k, s in enumerate(self.slices):
                if s.candidate is not None and any(r.violation(item.request) for r in s.candidate.rules):
                    s.candidate = None
                    s.rule_episode += 1
                    s.synthesis.clear()
                if any(r.violation(item.request) for r in s.rules):
                    s.demote()
                    self.demotion(k, "guard")
                elif not self.top or self.state_for(teacher) is s:
                    rules.extend(s.rules)
        else:
            rules = self.static_rules
        matches = [rule.label for rule in rules if rule.matches(item.request)]
        if len(matches) == 1:
            prediction = matches[0]
            owner = bench.TOOL_SLICE[prediction]
            tier = 0
        elif not self.top or (teacher is not None and self.state_for(teacher).tier <= 1):
            student, confidence, cost = self.client.snap(
                request_state(item.request), student_instruction(self.guidance), bench.DESCRIPTIONS)
            snap_queried = True
            self.student_costs.append(cost)
            if student not in bench.TOOLS:
                student = None
            accepted = (student is not None and isinstance(confidence, (int, float))
                        and CONFIDENCE <= confidence <= 1)
            active = not self.adaptive or (student is not None and self.state_for(student).tier <= 1)
            during_warmup = self.static and item.t < self.prep
            if accepted and active and not during_warmup and (not self.top or student == teacher):
                prediction = student
                owner = bench.TOOL_SLICE[student]
                tier = 1
                costs["serving_s1"] += cost
            else:
                costs["shadow_s1" if self.adaptive or during_warmup else "fallback_s1"] += cost
        if tier == 2:
            prediction = get_teacher("serving_s2")
        detected = self.slices[owner] if owner is not None else None
        audit = self.adaptive and detected is not None and self.rng.random() < detected.audit_rate
        if audit:
            get_teacher("audit_s2")
        if self.adaptive and any(s.candidate is not None for s in self.slices):
            get_teacher("validation_s2")
        if self.name == "no_s0" and tier == 1 and self.rng.random() < .03:
            get_teacher("audit_s2")
        # Top-down still needs paired shadow observations when the higher tier owns a slice.
        if self.top and tier == 2 and not snap_queried and teacher is not None and self.state_for(teacher).tier == 2:
            student, confidence, cost = self.client.snap(
                request_state(item.request), student_instruction(self.guidance), bench.DESCRIPTIONS)
            self.student_costs.append(cost)
            costs["shadow_s1"] += cost
            student = student if student in bench.TOOLS else None
            accepted = student is not None and isinstance(confidence, (int, float)) and CONFIDENCE <= confidence <= 1

        self.pending.append(Observation(item, prediction, tier, owner, detected.revision if detected else -1,
                                        student, accepted, teacher, queried, audit, self.prompt_revision))
        touched = self.state_for(teacher or prediction)
        if touched is not None:
            touched.cooldown = max(0, touched.cooldown - 1)
        for state in self.slices:
            state.boost = max(0, state.boost - 1)
        executable = prediction in bench.active_tools(item.phase)
        return {"t": item.t, "phase": item.phase, "gold": item.gold, "gold_at": item.gold_at,
                "prediction": prediction, "tier": tier, "correct": executable and prediction == item.gold,
                "executable": executable, "cost": sum(costs.values()), "costs": dict(costs)}


def run(n, cap, arms, out_dir, cache, seed=42, dry_run=False, transport=None, workers=1,
        hold_unsettled=False, calibrated_v2=False, cache_only=False):
    if not 0 <= cap <= MAX_CAP:
        raise ValueError("invalid cap")
    if not arms or len(set(arms)) != len(arms) or set(arms) - set(ARMS):
        raise ValueError("supply distinct, known arms")
    if workers < 1:
        raise ValueError("workers must be positive")
    if cache_only and hold_unsettled:
        raise ValueError("a cache-only ledger must remain read-only")
    profile = CALIBRATED_V2 if calibrated_v2 else PREREGISTERED
    items = list(bench.generate(n, seed, LAG))
    ceiling = worst_case(items, arms)
    if not cache_only and (dry_run or not Path(cache).exists()) and ceiling > cap:
        raise ValueError(f"planned ceiling ${ceiling:.3f} exceeds cap ${cap:.2f}; reduce --n-items or arms")
    plan = {"n": n, "seed": seed, "lag": LAG, "shocks": bench.shocks(n), "arms": list(arms),
            "cap": cap, "worst_case_usd": ceiling, "warmup": warmup(n), "slices": bench.SLICES}
    if calibrated_v2:
        plan["profile"] = "calibrated_v2"
        plan["gate"] = asdict(profile)
    if dry_run and not cache_only:
        return plan
    out_dir = Path(out_dir)
    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
    with Client(cache, cap, transport, cache_only=cache_only) as client, ThreadPoolExecutor(max_workers=workers) as pool:
        if client.pending:
            if not hold_unsettled:
                raise ValueError("unsettled cache ledger; reconcile before more calls")
            client.hold_unsettled()
        manifest = out_dir / "plan.json"
        prior = json.loads(manifest.read_text()) if manifest.exists() else {}
        identity = ("n", "seed", "lag", "shocks", "warmup", "slices", "profile", "gate")
        if prior and any(encode(prior.get(key)) != encode(plan.get(key)) for key in identity):
            raise ValueError("existing results use a different benchmark stream or gate profile")
        prior_arms = prior["arms"] if "spend_usd" in prior else []
        appending = bool(prior_arms and set(prior_arms).isdisjoint(arms))
        if appending:
            plan["arms"] = prior_arms + list(arms)
        elif prior_arms and set(prior_arms) != set(arms):
            raise ValueError("append disjoint arms or replay all existing arms")
        baseline = client.spent
        if calibrated_v2:
            baseline = round(prior.get("cache_spend_before_usd", client.spent / 10**9) * 10**9)
            if client.cap > baseline + 10**9:
                raise ValueError("calibrated replay may reserve at most $1.00 above its initial settled ledger")
            plan["cache_spend_before_usd"] = baseline / 10**9
        if cache_only:
            plan["cache_only"] = True
        reserve = 0. if cache_only else worst_case(items, arms, client.cache)
        plan["worst_case_usd"] = (client.spent + client.held) / 10**9 + reserve
        if plan["worst_case_usd"] > cap:
            raise ValueError(f"planned ceiling ${plan['worst_case_usd']:.3f} exceeds cap ${cap:.2f}; reduce --n-items or arms")
        if dry_run:
            return plan
        if not appending:
            manifest.write_text(encode(plan) + "\n")
        if workers > 1:
            client.prefetch(pool, (teacher_call(item) for item in items))
        for name in arms:
            with (out_dir / f"{name}.jsonl").open("w") as rows, (out_dir / f"{name}.events.jsonl").open("w") as events:
                arm = Arm(name, client, warmup(n), seed, lambda row: events.write(encode(row) + "\n"), profile)
                next_batch = 0
                for item in items:
                    costs = None
                    if workers > 1 and item.t == next_batch:
                        costs = arm.begin_item(item)
                        next_batch = min(n, item.t + MAINTENANCE_PERIOD - item.t % MAINTENANCE_PERIOD,
                                         arm.prep if arm.static and item.t < arm.prep else n)
                        client.prefetch(pool, (student_call(row, arm.guidance) for row in items[item.t:next_batch]))
                    rows.write(encode(arm.step(item, costs)) + "\n")
        plan["spend_usd"] = client.spent / 10**9
        plan["unreconciled_reservations_usd"] = client.held / 10**9
        if calibrated_v2:
            plan["additional_subq_spend_usd"] = (client.spent - baseline) / 10**9
        manifest.write_text(encode(plan) + "\n")
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n-items", type=int, default=1500)
    parser.add_argument("--cap", type=float, default=MAX_CAP)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--arms", nargs="+", choices=ARMS, default=ARMS)
    parser.add_argument("--out-dir", type=Path, default=Path("tooldrift-3t-results"))
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--calibrated-v2", action="store_true", help="use the exploratory calibrated gate profile")
    parser.add_argument("--cache-only", action="store_true", help="reject cache misses without contacting SubQ")
    parser.add_argument("--hold-unsettled", action="store_true",
                        help="permanently retain unresolved previous reservations before a deliberate replay")
    args = parser.parse_args()
    print(encode(run(args.n_items, args.cap, args.arms, args.out_dir,
                     args.cache or args.out_dir / "subq-cache.jsonl", args.seed, args.dry_run,
                     workers=args.workers, hold_unsettled=args.hold_unsettled,
                     calibrated_v2=args.calibrated_v2, cache_only=args.cache_only)))


if __name__ == "__main__":
    main()
