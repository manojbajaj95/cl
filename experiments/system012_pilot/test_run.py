"""Offline tests with a mocked SubQ transport."""
import json

import pytest

import analyze
import data
import run
import v2
from client import BudgetExceeded, Client, price, SAVANT, SNAP
from skills import Memory, Skills, compile_rule, wilson_lower

WORDS = {"nA": "apple", "nB": "banana", "nC": "cherry"}


def fake(endpoint, body):
    """Models that read the fruit word, and follow past_corrections (nB was merged away)."""
    if endpoint == "/systemone":
        state, options = body["state"], sorted(body["questions"]["category"]["criteria"])
    else:
        system, user = (m["content"] for m in body["messages"])
        properties = body["response_format"]["json_schema"]["schema"]["properties"]
        if "category" not in properties:
            answer = {k: "x" for k in properties}
            if "code" in answer:
                word = json.loads(user)["category"].split(":")[0]
                answer["code"] = f"def match(title, brand, bullets):\n    return '{word}' in title"
            if "name" in answer:
                answer["name"] = json.loads(user)[0].split()[0]
            return completion(answer)
        state, options = json.loads(user), properties["category"]["enum"]
    title = state["product"]["title"]
    past = state.get("past_corrections") or state.get("past_examples") or []
    seen = [c.get("category") or c["correct_category"] for c in past
            if c["title"].split()[0] == title.split()[0]]
    guess = next((k for k, w in WORDS.items() if w in title), "nA")
    guess = seen[-1] if seen and seen[-1] in options else guess
    if endpoint == "/systemone":
        return {"answers": {"category": {"choice": guess, "confidence": 0.9}},
                "usage": {"input_tokens": 100, "output_tokens": 0}}
    return completion({"category": guess})


def completion(answer):
    return {"choices": [{"message": {"content": json.dumps(answer)}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 100}}


def items(n, start=0):
    return [{"id": start + i, "title": f"{WORDS[k]} item {start + i}", "brand": "", "bullets": "",
             "label": k} for i, k in ((i, "nABC".replace("n", "")[i % 3]) for i in range(n))
            for k in ["n" + k]]


@pytest.fixture
def setup(tmp_path):
    models = run.Models(Client(tmp_path / "cache.jsonl", transport=fake), workers=4)
    slice_ = {"exemplars": items(60, 10000), "calibration": items(30, 20000)}
    prepared = run.prepare(models, slice_)
    stream = run.Stream(items(600), shock=300, group=["nB"])
    history = [(i, i["label"]) for i in slice_["exemplars"]]
    return models, stream, prepared, history


PARAMS = {"theta_promote": 0.7, "theta_s2": 0.6, "tau_floor": 0.5, "rule_precision": 0.9}


def test_stream_relabels_only_after_the_shock():
    stream = run.Stream(items(10), shock=5, group=["nB"])
    assert stream.truth[1] == "nB" and stream.truth[7] == "n_new" and stream.truth[6] == "nA"
    assert list(stream.blocks()) == [range(0, 10)]
    assert stream.revealed_after(range(0, 50)) == []


def test_router_promotes_then_recovers_from_merge(setup):
    models, stream, prepared, history = setup
    result = run.Router(models, stream, prepared, history, PARAMS).run()
    records, events = result["records"], result["events"]
    assert len(records) == 600
    assert all(r["level"] == 2 for r in records[:50])
    assert {e["to"] for e in events if e["event"] == "promote"} == {0, 1}
    assert any(e["event"] == "demote" for e in events)
    assert all(r["cost"] == 0 for r in records if r["level"] == 0)
    late = [r for r in records[450:] if r["truth"] == "n_new"]
    assert sum(r["pred"] == "n_new" for r in late) / len(late) > 0.8


def test_baselines_and_analysis(setup, tmp_path):
    models, stream, prepared, history = setup
    frozen = run.run_frozen(models, stream, prepared["taxonomy"])
    refresh = run.run_refresh(models, stream, prepared["taxonomy"])
    evolving = run.run_evolving(models, stream, prepared["taxonomy"])
    ours = run.Router(models, stream, prepared, history, PARAMS).run()
    assert not any(p["label"] == "n_new" for p in frozen["s2"])
    assert "n_new" not in prepared["taxonomy"]
    assert evolving["prompts"]
    memory = run.run_memory(models, stream, prepared["taxonomy"])
    late = [t for t in range(450, 600) if stream.truth[t] == "n_new"]
    assert sum(memory["s2"][t]["label"] == "n_new" for t in late) / len(late) > 0.8
    summary = analyze.summarize(stream, prepared, {
        "frozen": frozen, "refresh": refresh, "evolving": evolving, "ours": ours, "memory": memory})
    assert "fallback_memory" in summary["kill_line"]["comparisons"]
    assert set(summary["arms"]) >= {"ours", "s2_only", "s1_only", "s0_only", "fallback_plain",
                                    "fallback_refresh", "hindsight_fixed", "evolving_prompt"}
    assert summary["verdict"] in ("GO", "NO-GO")
    analyze.plot(summary, tmp_path / "plot.png")
    assert (tmp_path / "plot.png").stat().st_size > 0


def test_s1_names_only_keeps_rewritten_descriptions(tmp_path):
    seen = []

    def spy(endpoint, body):
        seen.append(body["questions"]["category"]["criteria"])
        return fake(endpoint, body)
    models = run.Models(Client(tmp_path / "c.jsonl", transport=spy), workers=1)
    taxonomy = {"nA": "apple: fruit", "nB": "banana: fruit"}
    models.s1(items(1)[0], taxonomy, full={"nB"})
    assert seen == [{"nA": "apple", "nB": "banana: fruit"}]


def test_fallback_frontier_uses_mixtures():
    points = [(1.0, 0.5), (2.0, 0.6), (3.0, 0.9)]
    assert analyze.best_at_cost(points, 2.0)[0] == pytest.approx(0.7)
    assert analyze.best_at_cost(points, 9.0)[0] == 0.9


def test_client_caches_and_enforces_cap(tmp_path):
    client = Client(tmp_path / "c.jsonl", cap=0.0011, transport=fake)
    first = client.snap({"product": {"title": "apple"}}, "q", {"nA": "a", "nB": "b"})
    assert client.snap({"product": {"title": "apple"}}, "q", {"nA": "a", "nB": "b"}) == first
    assert client.spent == pytest.approx(100 * 0.04e-6)
    assert Client(tmp_path / "c.jsonl").spent == pytest.approx(client.spent)
    with pytest.raises(BudgetExceeded):
        client.savant("s", "{}", {"properties": {}})


def test_prices():
    assert price(SNAP, {"input_tokens": 10 ** 6, "output_tokens": 0}) == pytest.approx(0.04)
    usage = {"prompt_tokens": 10 ** 6, "completion_tokens": 10 ** 6,
             "prompt_tokens_details": {"cached_tokens": 10 ** 6}}
    assert price(SAVANT, usage) == pytest.approx(0.51)


def test_skill_promotion_and_cusum_demotion():
    skills = Skills()
    skills.agree["a"].extend([True] * 8)
    assert not skills.ready_for_s1("a")
    skills.s2_score["a"] = [True, True]
    assert skills.ready_for_s1("a")
    skills.promote("a")
    assert not skills.observe_lower("a", True)
    assert skills.observe_lower("a", True) and skills.level["a"] == 2
    assert wilson_lower(0, 0) == 0 and wilson_lower(5, 5) < 1


def test_memory_retrieves_similar_titles():
    memory = Memory()
    memory.add("red apple juice", "n1")
    memory.add("steel hammer", "n2")
    assert [r["correct_category"] for r in memory.retrieve("green apple juice")] == ["n1"]


@pytest.mark.parametrize("code", [
    "import os\ndef match(title, brand, bullets): return True",
    "def match(title, brand, bullets): return title.__class__",
    "def match(title, brand, bullets):\n    while True: pass",
    "def match(title, brand, bullets): return '{0.x}'.format(title)",
    "not python (",
])
def test_unsafe_rules_are_rejected(code):
    assert compile_rule(code) is None


def test_safe_rule_runs():
    rule = compile_rule("import re\ndef match(title, brand, bullets):\n"
                        "    return any(re.search(w, title) for w in ['mug'])")
    assert rule({"title": "blue mug", "brand": "", "bullets": ""})


def test_slice_is_disjoint_and_top_k():
    rows = [(i, {"TITLE": f"t{i}", "BRAND": "", "BULLET_POINTS": "", "BROWSE_NODE_ID": str(i % 3 if i % 10 else 9)})
            for i in range(300)]
    out = data.split(rows, top=3, exemplars=5, calibration=2, dev=10, test=20)
    ids = [i["id"] for part in out.values() for i in part]
    assert len(ids) == len(set(ids)) == 15 + 6 + 30
    assert "n9" not in {i["label"] for i in out["exemplars"]}


V2 = {"rules": True, "tau": 0.5, "drift": True, "theta_s2": 0.6, "theta_promote": 0.6, "n_min": 3, "min_hits": 1, "min_traffic": 5,
      "rule_precision": 0.7}


def test_v2_rules_save_cost_and_are_demoted_by_the_merge(setup):
    models, stream, prepared, history = setup
    base = v2.run_base(models, stream, prepared["taxonomy"])
    evolving = run.run_evolving(models, stream, prepared["taxonomy"])
    answers = v2.ours_answers(evolving, base)
    assert answers["s1"] is evolving["s1"] and answers["s2"] is base["s2"]
    ours = v2.route(models, stream, answers, prepared, history, V2)
    no_s0 = v2.route(models, stream, answers, prepared, history, {**V2, "rules": False})
    assert any(r["level"] == 0 for r in ours["records"][:300])
    assert all(r["level"] > 0 for r in no_s0["records"]) and no_s0["calibration_cost"] == 0
    assert any(e["event"] == "demote" and e["category"] == "nB" for e in ours["events"])
    assert sum(r["cost"] for r in ours["records"]) < sum(r["cost"] for r in no_s0["records"])
    late = [r for r in ours["records"][450:] if r["truth"] == "n_new"]
    assert sum(r["pred"] == "n_new" for r in late) / len(late) > 0.8
    frozen = run.run_frozen(models, stream, prepared["taxonomy"])
    refresh = run.run_refresh(models, stream, prepared["taxonomy"])
    summary = v2.summarize(stream, prepared, frozen, refresh, evolving, ours, no_s0, ours)
    assert set(summary["kill_line"]["comparisons"]) == set(v2.BASELINES)
    assert summary["verdict"] in ("GO", "NO-GO")


def test_v2_memory_keeps_all_labels_oldest_first():
    memory = v2.LabelMemory()
    memory.add("red phone case", "n1")
    memory.add("red phone case cover", "n2")
    assert [r["category"] for r in memory.retrieve("red phone case cover")] == ["n1", "n2"]


def test_v2_fresh_split_excludes_used_titles():
    rows = [(i, {"TITLE": f"T{i}", "BRAND": "", "BULLET_POINTS": "", "BROWSE_NODE_ID": str(i % 3)})
            for i in range(90)]
    used = {f"t{i}" for i in range(60)}
    fresh = v2.fresh_split(rows, used, {"n0", "n1"}, size=20)
    assert {i["label"] for i in fresh} <= {"n0", "n1"}
    assert len(fresh) == 20 and not {i["title"].lower() for i in fresh} & used
