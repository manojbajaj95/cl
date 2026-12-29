import collections
from dataclasses import replace
import json

import pytest

from . import benchmark as bench
from .analyze import analyze, decide, recover, wilson
from .client import BudgetExceeded, CacheMiss, Client, encode, obj
from .control_law import CALIBRATED_V2, Bernoulli, Candidate, Cusum, Slice, synthesize
from .run import ARMS, PRIMARY, Arm, MAINTAIN, run, warmup, worst_case


def test_benchmark_distribution_lifecycle_and_labels():
    rows = list(bench.generate())
    assert rows == list(bench.generate())
    assert bench.shocks(len(rows)) == (500, 875, 1200)
    assert bench.shocks(3000) == (1000, 1750, 2400)
    proportions = collections.Counter(i.difficulty for i in rows)
    assert 525 <= proportions[0] <= 675 and 525 <= proportions[1] <= 675
    assert 225 <= proportions[2] <= 375
    assert set(i.gold for i in rows) == set(bench.TOOLS)
    assert [len(group) for group in bench.INITIAL_WORKFLOWS] == [6, 6, 6, 6]
    assert set(bench.TOOL_SLICE) == set(bench.TOOLS)
    by_slice = collections.Counter(bench.TOOL_SLICE[i.gold] for i in rows)
    assert all(325 <= by_slice[k] <= 425 for k in range(4))
    assert len(bench.active_tools(0)) == 24
    assert len(bench.active_tools(3)) == 25
    assert set(bench.active_tools(0)) - set(bench.active_tools(3)) == set(bench.LEGACY)
    assert set(bench.active_tools(3)) - set(bench.active_tools(0)) == set(bench.NEW)
    for row in rows:
        assert bench.execute(row.gold, row.request, row.phase)["workflow"] == row.gold
        if row.difficulty == 0:
            assert row.request.metadata["payload_schema"].endswith(".v1" if row.phase == 0 else ".v2")
        if row.phase >= 2:
            assert row.gold not in ("refund_request", "account_change")
        if row.gold_at is not None:
            assert row.gold_at == row.t + 25
    released = collections.Counter(r.gold for r in rows if r.gold_at is not None and r.gold_at < len(rows))
    assert 60 <= sum(released.values()) <= 90
    assert sum(i.gold_at is not None and i.gold_at < 300 for i in rows) == 14
    with pytest.raises(ValueError, match="unavailable"):
        bench.execute(bench.LEGACY[0], rows[-1].request, 3)
    with pytest.raises(ValueError, match="at least 12"):
        list(bench.generate(0))


def test_time_uniform_betting_bounds_and_cost_gate():
    empty = Bernoulli()
    assert empty.lower() == 0 and empty.upper() == 1
    assert Bernoulli(300, 300).lower() > Bernoulli(30, 30).lower()
    assert Bernoulli(300, 300).lower(.001) < Bernoulli(300, 300).lower(.05)
    assert Bernoulli(10, 10).lower() < .8
    assert Bernoulli(0, 500).upper() < .02
    assert Bernoulli(14, 14).lower() >= .75
    state = Slice(student_errors=Bernoulli(0, 500), acceptance=Bernoulli(400, 500))
    assert state.can_promote_s1(True, .002, .0001, .01)
    assert not state.can_promote_s1(False, .002, .0001, .01)
    assert not state.can_promote_s1(True, .0001, .0001, .01)
    state.cooldown = 1
    assert not state.can_promote_s1(True, .002, .0001, .01)
    # Exact finite-horizon ever-crossed probability under a fixed null.
    live, crossed = {0: 1.}, 0.
    for t in range(1, 51):
        following = collections.defaultdict(float)
        for wins, probability in live.items():
            for hit, weight in ((True, .2), (False, .8)):
                k = wins + hit
                if Bernoulli(k, t).lower() > .2:
                    crossed += probability * weight
                else:
                    following[k] += probability * weight
        live = following
    assert crossed <= .05


def test_cusum_channels_are_separate_and_rule_is_quarantined():
    req = bench.Request("x", {"payload_schema": "event.v1", "record_id": "inv-12345", "auth_scope": "write"})
    rule = synthesize("invoice_ingest", [req] * 3)
    assert rule is not None
    state = Slice(tier=1, candidate=Candidate(0, (rule,), 0))
    state.promote(0, .02, .02)
    assert state.audit_rate == .15
    for source in ("gold", "audit", "gold", "audit"):
        assert not state.observe_drift(source, True)
    assert state.observe_drift("gold", True)
    assert state.tier == 1 and state.rules == () and state.quarantined == [rule]
    assert state.cooldown == 50 and state.audit_detector.score == state.gold_detector.score == 0
    detector = Cusum()
    for _ in range(10):
        assert not detector.update(False)
    assert detector.score == 0


def test_rule_uses_only_post_freeze_evidence_and_guarded_fields():
    rows = list(bench.generate())
    good = [i.request for i in rows if i.gold == "invoice_ingest" and i.phase == 0]
    migrated = next(i.request for i in rows if i.gold == "invoice_ingest" and i.phase == 1)
    other = next(i.request for i in rows if i.gold == "shipment_ingest" and i.phase == 0)
    rule = synthesize("invoice_ingest", good[:3])
    assert rule and rule.matches(good[0]) and not rule.matches(other) and rule.violation(migrated)
    assert not rule.matches(bench.Request("x", good[0].metadata | {"record_id": "inv-12345 extra"}))
    assert not rule.matches(bench.Request("x", good[0].metadata | {"auth_scope": "read"}))
    assert synthesize("invoice_ingest", good[:2]) is None
    assert synthesize("invoice_ingest", good[:2] + [migrated]) is None
    candidate = Candidate(0, (rule,), 100)
    for t in range(101):
        candidate.observe(t, good[0], rule.label)
    candidate.observe(101, good[0], None)
    assert candidate.precision.total == 0 and not candidate.passes()
    for t in range(102, 702, 2):
        candidate.observe(t, good[0], rule.label)
        candidate.observe(t + 1, other, "shipment_ingest")
    assert candidate.precision.lower() >= .97
    assert not candidate.passes()  # too few cross-slice negatives
    for t in range(702, 1002):
        candidate.observe(t, other, "shipment_ingest")
    assert candidate.passes()
    candidate.observe(1002, good[0], "refund_request")  # wrong endpoint in the same slice
    assert candidate.precision.positive == 300 and candidate.precision.total == 301


def test_calibrated_gate_keeps_validation_held_out():
    rows = list(bench.generate(500))
    good = next(i.request for i in rows if i.gold == "invoice_ingest")
    other = next(i.request for i in rows if i.gold == "shipment_ingest")
    rule = synthesize("invoice_ingest", [good] * 3)
    candidate = Candidate(0, (rule,), 100)
    alpha = Slice().rule_alpha(CALIBRATED_V2)
    for t in range(101):
        candidate.observe(t, good, "invoice_ingest")
    assert not candidate.passes(alpha, CALIBRATED_V2)
    for t in range(101, 141):
        candidate.observe(t, good, "invoice_ingest")
    for t in range(141, 341):
        candidate.observe(t, other, "shipment_ingest")
    assert candidate.passes(alpha, CALIBRATED_V2)
    assert not candidate.passes()


def response(data):
    return {"usage": {"prompt_tokens": 410, "completion_tokens": 20},
            "choices": [{"message": {"content": json.dumps(data)}}]}


def test_client_charges_list_price_caches_and_fails_closed(tmp_path):
    calls = []

    def transport(endpoint, body):
        calls.append((endpoint, body))
        return response({"x": "ok"})

    p = tmp_path / "ledger.jsonl"
    args = ("system", "request", obj(x={"type": "string"}))
    with pytest.raises(ValueError, match="between"):
        Client(p, cap=5.51)
    with Client(p, cap=.002, transport=transport) as client:
        result, cost = client.savant(*args)
        assert result == {"x": "ok"} and cost == .000051
        assert client.savant(*args) == (result, cost)
        assert not client.pending
    with Client(p, cap=.002, transport=transport) as client:
        assert client.savant(*args) == (result, cost)
    assert len(calls) == 1
    cached_bytes = p.read_bytes()
    with Client(p, cap=cost, transport=transport, cache_only=True) as client:
        assert client.savant(*args) == (result, cost)
        with pytest.raises(CacheMiss, match="no call made"):
            client.savant("system", "uncached", args[2])
    assert p.read_bytes() == cached_bytes and len(calls) == 1
    with Client(tmp_path / "zero.jsonl", cap=0, transport=transport) as client:
        with pytest.raises(BudgetExceeded, match="exceed"):
            client.savant(*args)
    assert len(calls) == 1

    def drops(*_args):
        raise TimeoutError

    with Client(tmp_path / "pending.jsonl", transport=drops) as client:
        with pytest.raises(TimeoutError):
            client.savant(*args)
    with Client(tmp_path / "pending.jsonl", transport=transport) as client:
        with pytest.raises(BudgetExceeded, match="unsettled"):
            client.savant(*args)
    assert len(calls) == 1
    with Client(tmp_path / "pending.jsonl", transport=transport) as client:
        prior_reserve = client.reserved
        client.hold_unsettled()
        assert not client.pending and client.held == prior_reserve
        assert client.savant(*args) == (result, cost)
    with Client(tmp_path / "pending.jsonl", transport=transport) as client:
        assert client.spent / 10**9 == cost and client.reserved == prior_reserve


def test_default_preflight_and_five_arm_offline_run(tmp_path):
    n = 600
    rows = list(bench.generate(n))
    mapping = {}
    for item in rows:
        mapping.setdefault(encode(vars(item.request)), item.gold)
    calls = []

    def transport(endpoint, body):
        calls.append(endpoint)
        if endpoint == "/systemone":
            key = encode(body["state"])
            label = mapping[key]
            conf = .45 if "context" in key or label.endswith("_review") else .95
            return {"usage": {"input_tokens": 410}, "answers": {"category": {"choice": label, "confidence": conf}}}
        if body["max_tokens"] == 2500:
            return response({"guidance": "Use risk and verify all constraints first."})
        return response({"label": mapping[encode(json.loads(body["messages"][-1]["content"])["request"])]})

    target = tmp_path / "output"
    cache = target / "subq.jsonl"
    plan = run(1500, 5.5, PRIMARY, target, cache, dry_run=True, transport=transport)
    assert plan["worst_case_usd"] <= 5.50
    assert not calls and not target.exists()
    with pytest.raises(ValueError, match="planned ceiling"):
        run(n, .0001, ARMS, target, cache, transport=transport)
    assert not calls and not target.exists()
    assert worst_case(rows, ARMS) <= 5.50
    first = run(n, 5.5, PRIMARY, target, cache, transport=transport, workers=4)
    primary_rows = (target / "full_s210.jsonl").read_bytes()
    plan = run(n, 5.5, ARMS[3:], target, cache, transport=transport, workers=4)
    assert plan["arms"] == list(ARMS) and plan["spend_usd"] >= first["spend_usd"]
    assert (target / "full_s210.jsonl").read_bytes() == primary_rows
    assert 0 < plan["spend_usd"] <= plan["worst_case_usd"]
    report = analyze(target)
    assert report["verdict"]["status"] == "NO-GO"
    assert report["arms"]["full_s210"]["tier_load"] == [0, 0, 1]
    assert report["arms"]["static_3tier"]["tier_load"][0] > 0
    assert report["arms"]["no_s0"]["tier_load"][1] > 0
    assert report["arms"]["top_down_s210"]["cost_per_1k"] > 0
    assert all(len(x["recovery_items"]) == 3 for x in report["arms"].values())
    assert (target / "plot.png").read_bytes().startswith(b"\x89PNG")
    assert (target / "plot.pdf").read_bytes().startswith(b"%PDF")
    assert (target / "summary.json").exists()
    count = len(calls)
    assert run(n, 5.5, ARMS, target, cache, transport=transport)["spend_usd"] == plan["spend_usd"]
    assert len(calls) == count
    v2_dir = tmp_path / "v2"
    with pytest.raises(ValueError, match="at most"):
        run(n, 5.5, ARMS, v2_dir, cache, calibrated_v2=True, cache_only=True)
    v2 = run(n, plan["spend_usd"], ARMS, v2_dir, cache, calibrated_v2=True, cache_only=True)
    assert v2["additional_subq_spend_usd"] == 0 and v2["profile"] == "calibrated_v2"
    assert analyze(v2_dir, draw=False)["plan"]["cache_only"]
    assert len(calls) == count
    (target / "full_s210.jsonl").write_text("")
    with pytest.raises(ValueError, match="incomplete"):
        analyze(target, draw=False)


def test_powered_full_mock_serves_all_tiers_and_demotes_after_shocks():
    n = 16000
    trace = []

    class Models:
        item = None

        def __init__(self):
            self.seen = {}

        def savant(self, system, user, _schema, _max_tokens=0):
            if system == MAINTAIN:
                return {"guidance": "Match protected metadata before handling a freeform intent."}, .0001
            request = json.loads(user)["request"]
            return {"label": self.seen[encode(request)]}, .0001

        def snap(self, request, _instruction, _criteria):
            label = self.seen[encode(request)]
            if self.item.phase >= 2 and label in ("auto_refund", "fraud_review_refund"):
                label = "refund_request"
            return label, (.4 if self.item.difficulty == 2 else .95), .00001

    models = Models()
    arm = Arm("full_s210", models, warmup(n), 42, trace.append)
    counts = collections.Counter()
    for item in bench.generate(n):
        # Keep billing on S1 so the policy shock exercises its audit detector.
        if item.gold == "invoice_ingest":
            meta = item.request.metadata
            key = "record_id" if "record_id" in meta else "reference"
            item = replace(item, request=replace(item.request, metadata=meta | {key: "opaque!" + meta[key]}))
        models.item = item
        models.seen[encode(vars(item.request))] = item.gold
        counts[arm.step(item)["tier"]] += 1

    cut, policy, _ = bench.shocks(n)
    promoted = {(event["slice"], event["tier"]) for event in trace
                if event["event"] == "promote" and event["t"] < cut}
    assert any((name, 1) in promoted and (name, 0) in promoted for name in bench.SLICES), trace[:20]
    assert all(counts[tier] / n >= .15 for tier in (0, 1, 2)), (counts, trace[:20])
    assert any(e["event"] == "demote" and e["source"] == "guard" and cut <= e["t"] < cut + 100
               for e in trace)
    assert any(e["event"] == "demote" and e["source"] in ("gold", "audit") and e["slice"] == "billing"
               and e["tier"] == 2 and policy <= e["t"] < policy + 300 for e in trace)


def test_recovery_and_verdict_edge_cases():
    good, bad = {"correct": True}, {"correct": False}
    assert recover([good] * 60 + [bad] * 60 + [good] * 60, [60, 120]) == [None, 50]
    assert wilson(0, 0) is None
    assert decide({})["status"] == "INCOMPLETE"
    base = {"accuracy": .8, "cost_per_1k": .50, "tier_load": [.33, .33, .34]}
    for full in (base | {"accuracy": .82}, base | {"cost_per_1k": .35, "accuracy": .795}):
        assert decide(dict(zip(PRIMARY, (full, base, base))))["status"] == "GO"
    assert decide(dict(zip(PRIMARY, (base | {"accuracy": .9, "tier_load": [0, .5, .5]}, base, base))))[
        "status"] == "NO-GO"
