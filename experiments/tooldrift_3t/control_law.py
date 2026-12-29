"""Sequential promotion bounds, two-channel demotion, and executable S0 rules."""
from dataclasses import dataclass, field
import math
import re

from .benchmark import TOOL_SLICE

ALPHA = .05
EPSILON = .02
AUDIT_MIN = .03
AUDIT_POST = .15
BOOST = 50
COOLDOWN = 50
THRESHOLD = 4.0
A_MIN = .75
HORIZON = 500


@dataclass(frozen=True)
class GateProfile:
    teacher_gold_min: float = A_MIN
    rule_alpha: float = ALPHA
    rule_precision_min: float = .97
    rule_false_positive_max: float = .01
    rule_min_fires: int = 0


PREREGISTERED = GateProfile()
CALIBRATED_V2 = GateProfile(.60, .10, .90, .02, 20)


@dataclass
class Bernoulli:
    positive: int = 0
    total: int = 0

    def add(self, outcome):
        self.positive += bool(outcome)
        self.total += 1

    @property
    def mean(self):
        return self.positive / self.total if self.total else 0.

    def lower(self, alpha=ALPHA):
        # A mixture of five test supermartingales for H0: mean <= p.
        # Each bet is (1-f) + f*x/p, 0 < f <= 1, on a Bernoulli observation.
        if not self.positive:
            return 0.
        lo, hi = 0., self.mean
        boundary = -math.log(alpha)
        failures = self.total - self.positive
        for _ in range(24):
            p = (lo + hi) / 2
            logs = [math.log(weight) + self.positive * math.log1p(f * (1 / p - 1))
                    + (failures * math.log1p(-f) if failures and f < 1 else 0)
                    for f, weight in zip((.0625, .125, .25, .5, 1.), (.05, .05, .05, .05, .8))
                    if f < 1 or not failures]
            largest = max(logs)
            if largest + math.log(sum(math.exp(x - largest) for x in logs)) >= boundary:
                lo = p
            else:
                hi = p
        return lo

    def upper(self, alpha=ALPHA):
        return 1 - Bernoulli(self.total - self.positive, self.total).lower(alpha)


@dataclass
class Cusum:
    baseline: float = .02
    score: float = 0.

    def update(self, error):
        p = min(.899, max(.001, self.baseline))
        q = p + .10
        self.score = max(0., self.score + (math.log(q / p) if error else math.log((1 - q) / (1 - p))))
        return self.score > THRESHOLD


SCHEMA_KEYS = ("payload_schema", "auth_scope", "region", "latency_tier", "authorized", "verified")
ID_KEYS = ("record_id", "reference")
ID_PATTERN = re.compile(r"([a-z]+)-[0-9]{5}")


@dataclass(frozen=True)
class Rule:
    label: str
    guards: tuple
    id_key: str | None = None
    prefix: str | None = None

    def matches(self, request):
        meta = request.metadata
        if any(meta.get(key) != value for key, value in self.guards):
            return False
        return self.id_key is None or re.fullmatch(re.escape(self.prefix) + r"-[0-9]{5}",
                                                   str(meta.get(self.id_key, ""))) is not None

    def violation(self, request):
        meta = request.metadata
        guards = dict(self.guards)
        if meta.get("auth_scope") != guards["auth_scope"]:
            return False
        schema = str(meta.get("payload_schema", ""))
        if schema.split(".")[0] != guards["payload_schema"].split(".")[0]:
            return False
        if schema != guards["payload_schema"]:
            return True
        if self.id_key is None:
            return not self.matches(request)
        return str(meta.get(self.id_key, "")).startswith(self.prefix + "-") and not self.matches(request)


def synthesize(label, requests):
    if len(requests) < 3:
        return None
    first = requests[0].metadata
    if first.get("payload_schema") in ("freeform", None):
        return None
    for key in ID_KEYS:
        match = ID_PATTERN.fullmatch(str(first.get(key, "")))
        if match:
            guards = tuple((k, first[k]) for k in SCHEMA_KEYS[:2] if k in first)
            rule = Rule(label, guards, key, match[1])
            break
    else:
        if not (first.get("authorized") is True or first.get("verified") is True):
            return None
        guards = tuple((k, first[k]) for k in SCHEMA_KEYS if k in first)
        rule = Rule(label, guards)
    return rule if all(rule.matches(req) for req in requests) else None


@dataclass
class Candidate:
    slice_id: int
    rules: tuple[Rule, ...]
    frozen_at: int
    precision: Bernoulli = field(default_factory=Bernoulli)
    recall: Bernoulli = field(default_factory=Bernoulli)
    false_positive: Bernoulli = field(default_factory=Bernoulli)

    def observe(self, t, req, reference):
        if t <= self.frozen_at or reference is None:
            return
        matches = [r.label for r in self.rules if r.matches(req)]
        fired = len(matches) == 1
        correct = fired and matches[0] == reference
        own = TOOL_SLICE[reference] == self.slice_id
        if fired:
            self.precision.add(correct)
        if own:
            self.recall.add(correct)
        else:
            self.false_positive.add(fired)

    def passes(self, alpha=ALPHA, profile=PREREGISTERED):
        return (self.precision.total >= profile.rule_min_fires
                and self.precision.lower(alpha) >= profile.rule_precision_min and self.recall.mean >= .15
                and self.false_positive.upper(alpha) <= profile.rule_false_positive_max)


@dataclass
class Slice:
    tier: int = 2
    cooldown: int = 0
    boost: int = 0
    revision: int = 0
    episode: int = 1
    rule_episode: int = 1
    teacher_errors: Bernoulli = field(default_factory=Bernoulli)
    acceptance: Bernoulli = field(default_factory=Bernoulli)
    student_errors: Bernoulli = field(default_factory=Bernoulli)
    gold_detector: Cusum = field(default_factory=Cusum)
    audit_detector: Cusum = field(default_factory=Cusum)
    synthesis: list = field(default_factory=list)
    candidate: Candidate | None = None
    rules: tuple[Rule, ...] = ()
    quarantined: list = field(default_factory=list)

    @property
    def audit_rate(self):
        return AUDIT_POST if self.boost else AUDIT_MIN

    @property
    def alpha(self):
        return ALPHA / (self.episode * (self.episode + 1))

    def rule_alpha(self, profile=PREREGISTERED):
        return profile.rule_alpha / (self.rule_episode * (self.rule_episode + 1))

    def can_promote_s1(self, teacher_gold_pass, c2, c1, maintenance):
        return (self.tier == 2 and not self.cooldown and self.student_errors.total >= 15
                and teacher_gold_pass
                and self.student_errors.upper(self.alpha) <= self.teacher_errors.mean + EPSILON
                and self.acceptance.mean * (c2 - c1) > self.audit_rate * c2 + maintenance / HORIZON)

    def promote(self, tier, gold_error, audit_error):
        self.tier = tier
        self.revision += 1
        self.boost = BOOST
        self.gold_detector = Cusum(gold_error)
        self.audit_detector = Cusum(audit_error)
        if tier == 0:
            self.rules = self.candidate.rules
        self.candidate = None

    def demote(self):
        if self.tier == 0:
            self.quarantined.extend(self.rules)
            self.rule_episode += 1
        self.tier += 1
        self.cooldown = COOLDOWN
        self.rules = ()
        if self.candidate is not None:
            self.rule_episode += 1
            self.candidate = None
        self.synthesis.clear()
        self.revision += 1
        self.reset_evidence()
        self.gold_detector = Cusum()
        self.audit_detector = Cusum()

    def reset_evidence(self):
        self.episode += 1
        self.teacher_errors = Bernoulli()
        self.acceptance = Bernoulli()
        self.student_errors = Bernoulli()

    def observe_drift(self, source, error):
        detector = self.gold_detector if source == "gold" else self.audit_detector
        if self.tier < 2 and detector.update(error):
            self.demote()
            return True
        return False
