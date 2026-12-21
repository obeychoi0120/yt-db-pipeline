import json
import random

import numpy as np
import pytest

from evaluation.agreement import (
    compare_graphs, empty_agreement, label_metrics, link_f1, match_items,
)
from extraction.semantic_graph import parse_or_repair_graph
from extraction.semantic_graph.serialize import prompt_form, serialize_graph
from finetuning.dataset import build_record, scene_score
from finetuning.merge import find_best_checkpoint
from scoring.claims import FoilPool, foil_claims, graph_claims
from scoring.questions import claim_score, question, unit_scores
from scoring.report import bootstrap_interval
from tests.test_parser import PROMPTS, prompt_examples

ID_GRAPH = parse_or_repair_graph(
    "[Context]\nmedium: live_action\nformat: demonstration\ntopics: salmon sashimi; knife work\n"
    "[Entities]\nactor_1: woman; striped apron\ntarget_1: salmon fillet; raw\ntool_1: long knife\n"
    "[Actions]\nactor_1 - slicing thinly - target_1; tool_1; unknown\n"
    "actor_1 - plating - target_1; none; unknown"
).graph


@pytest.mark.parametrize("name,form", [
    ("scene_graph_v8_2.md", "id"), ("scene_graph_v9_base.md", "name"),
    ("scene_graph_v9_short.md", "name_fixed"), ("scene_graph_v10.md", "name_fixed"),
    ("scene_graph_v11.md", "name_fixed"),
])
def test_serialized_examples_parse_back_to_the_same_graph(name, form):
    assert prompt_form((PROMPTS / name).read_text(encoding="utf-8")) == form
    for text in prompt_examples(name):
        graph = parse_or_repair_graph(text).graph
        target = serialize_graph(graph, form)
        # The LoRA target is written the way the prompt's own examples are.
        assert target == text
        again = parse_or_repair_graph(target)
        assert again.parse_mode == "native" and again.graph == graph


def test_name_form_rejects_duplicate_names():
    graph = json.loads(json.dumps(ID_GRAPH))
    graph["entities"][1]["name"] = "woman"
    with pytest.raises(ValueError):
        serialize_graph(graph, "name")


def test_attributes_fold_into_entities_and_roles_are_claims_of_their_action():
    claims = {claim["id"]: claim for claim in graph_claims(ID_GRAPH)}
    # unknown (place of both actions) and an explicit none (tool of action 1) are not checked
    assert set(claims) == {"medium", "format", "topic:0", "topic:1", "entity:actor_1",
                           "entity:target_1", "entity:tool_1", "action:0", "action:1",
                           "role:0:target", "role:0:tool", "role:1:target"}
    assert {claim["unit"] for claim in claims.values()} == {"context", "entity", "action", "role"}
    assert claims["entity:actor_1"]["attributes"] == ["striped apron"]
    assert claims["action:0"] == {
        "id": "action:0", "unit": "action", "kind": "action", "value": "slicing thinly",
        "actor": "woman (striped apron)", "parent": "entity:actor_1"}
    assert claims["role:0:tool"] == {
        "id": "role:0:tool", "unit": "role", "kind": "tool", "value": "long knife",
        "actor": "woman (striped apron)", "action": "slicing thinly", "parent": "action:0"}
    assert claims["role:1:target"]["value"] == "salmon fillet (raw)"
    assert claims["role:1:target"]["parent"] == "action:1"


def test_format_alone_is_checked_as_the_medium():
    # From v11 the Context has format alone, and it holds a medium value.
    graph = {key: value for key, value in ID_GRAPH.items() if key != "medium"}
    graph["format"] = "live_action"
    claims = {claim["id"]: claim for claim in graph_claims(graph)}
    assert "medium" not in claims
    assert claims["format"] == {"id": "format", "unit": "context", "kind": "format",
                                "value": "live_action", "values": "medium"}
    asked = question(claims["format"])
    assert asked["instructions"] == "What is the medium of this segment?"
    assert "live_action" in asked["criteria"] and "demonstration" not in asked["criteria"]
    assert question({**claims["format"], "value": "demonstration"}) is None
    # Through v10 format is the presentation format, asked with its own list.
    old = {claim["id"]: claim for claim in graph_claims(ID_GRAPH)}
    assert "values" not in old["format"]
    assert "demonstration" in question(old["format"])["criteria"]
    assert serialize_graph(graph, "id").splitlines()[:3] == [
        "[Context]", "format: live_action", "topics: salmon sashimi; knife work"]


def test_v11_graphs_get_distinctiveness_claims_scored_apart():
    graph = {key: value for key, value in ID_GRAPH.items() if key != "medium"}
    claims = {claim["id"]: claim for claim in graph_claims(graph)}
    old = {claim["id"] for claim in graph_claims(ID_GRAPH)}
    # Graphs written before v11 keep exactly the claims they had.
    assert not any(claim_id.startswith("distinct:") for claim_id in old)
    assert set(claims) - old == {
        "distinct:entity:actor_1", "distinct:entity:target_1", "distinct:entity:tool_1",
        "distinct:action:0", "distinct:action:1"}
    entity, action = claims["distinct:entity:actor_1"], claims["distinct:action:0"]
    assert entity == {"id": "distinct:entity:actor_1", "unit": "entity_distinct",
                      "kind": "distinct_entity", "value": "woman", "attributes": ["striped apron"]}
    assert action == {"id": "distinct:action:0", "unit": "action_distinct",
                      "kind": "distinct_action", "value": "slicing thinly",
                      "actor": "woman (striped apron)", "target": "salmon fillet (raw)"}
    asked = question(entity)
    assert asked["instructions"].endswith("such as a wall, floor or table: woman (striped apron)?")
    assert set(asked["criteria"]) == {"distinctive", "background"}
    asked = question(action)
    assert asked["instructions"].endswith(
        "Actor: woman (striped apron)\nAction: \"slicing thinly\"\nTarget: salmon fillet (raw)")
    assert set(asked["criteria"]) == {"distinctive", "routine"}
    routine = {"type": "choice", "choice": "routine",
               "probabilities": {"distinctive": 0.2, "routine": 0.8}}
    assert claim_score(action, routine) == {"p": 0.2, "judge_choice": "routine"}
    # Distinctiveness is a unit of its own: the Entity and Action scores do not move.
    shown = {"type": "choice", "choice": "supported",
             "probabilities": {"supported": 1.0, "contradicted": 0.0, "cannot_tell": 0.0}}
    scored = []
    for claim in claims.values():
        answer = routine if claim["kind"].startswith("distinct_") else shown
        if claim["unit"] == "context":
            answer = {"type": "score", "score": 2.0}
            if claim["kind"] == "format":
                answer = {"type": "choice", "choice": claim["value"],
                          "probabilities": {claim["value"]: 1.0}}
        scored.append({**claim, **claim_score(claim, answer)})
    scores = unit_scores(scored)
    assert scores["entity"]["score"] == scores["action"]["score"] == 1.0
    assert scores["entity_distinct"] == {"score": pytest.approx(0.2), "claims": 3}
    assert scores["action_distinct"] == {"score": pytest.approx(0.2), "claims": 2}


def test_recall_reference_leaves_out_routine_entities_and_actions(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from scoring import coverage as module

    def claim(claim_id, kind, value, effective=0.9, **extra):
        return {"id": claim_id, "kind": kind, "value": value, "effective": effective, **extra}

    def distinct(claim_id, p):
        return {"id": f"distinct:{claim_id}", "kind": "distinct", "value": "", "p": p, "effective": p}

    rows = {
        # scored as a v11 graph: the routine action and the background entity are dropped
        "new": [claim("entity:e1", "entity", "chef"), claim("entity:e2", "entity", "wall"),
                claim("action:0", "action", "slicing", actor="chef"),
                claim("action:1", "action", "talking", actor="chef"),
                claim("topic:0", "topic", "sushi"),
                distinct("entity:e1", 0.9), distinct("entity:e2", 0.1),
                distinct("action:0", 0.8), distinct("action:1", 0.2)],
        # scored before v11: no distinctiveness claims, so everything stays
        "old": [claim("action:0", "action", "standing", actor="man")],
    }
    for model, claims in rows.items():
        for folder in ("graphs", "scores"):
            (tmp_path / folder / model).mkdir(parents=True)
        (tmp_path / "graphs" / model / "v1.jsonl").write_text(json.dumps(
            {"content_id": "v1", "scene_idx": 0, "warning": [], "scene_graph": ID_GRAPH}) + "\n")
        (tmp_path / "scores" / model / "v1.jsonl").write_text(json.dumps(
            {"content_id": "v1", "scene_idx": 0, "claims": claims}) + "\n")
    context = SimpleNamespace(
        config={}, run_root=tmp_path, scene_dir=lambda m: tmp_path / "graphs" / m,
        scoring_dir=lambda m: tmp_path / "scores" / m)

    class Pool:
        def run(self, tasks, receive):
            for task in tasks:
                receive({"task_id": task["task_id"], "answers": {
                    key: {"probabilities": {"covered": 1.0}} for key in task["questions"]}})

    @contextmanager
    def open_judge(*args, **kwargs):
        yield Pool()

    monkeypatch.setattr(module, "visual_rows", lambda *a, **k: [{"content_id": "v1"}])
    monkeypatch.setattr(module, "log_step_start", lambda *a, **k: None)
    monkeypatch.setattr(module, "judge_name", lambda *a, **k: "fake")
    monkeypatch.setattr(module, "judge_backend", lambda **k: "fake")
    monkeypatch.setattr(module, "open_judge", open_judge)
    assert module.coverage(context, targets=["new", "old"], judge="gemini") == {"failure_count": 0}
    stored = json.loads((tmp_path / "scoring" / "coverage" / "new" / "v1.jsonl").read_text())
    assert sorted(item["text"] for item in stored["items"]) == [
        "the action: chef slicing", "the action: man standing", "the entity: chef",
        "the topic: sushi"]
    summary = json.loads((tmp_path / "scoring" / "coverage" / "summary.json").read_text())
    assert summary["distinct_threshold"] == 0.5 and summary["recall"]["old"]["mean"] == 1.0


def test_questions_and_scores():
    by_id = {claim["id"]: claim for claim in graph_claims(ID_GRAPH)}
    assert question(by_id["entity:actor_1"])["instructions"] == (
        "Is this visible in at least one keyframe, matching the whole description: "
        "woman (striped apron)?")
    assert question(by_id["entity:tool_1"])["instructions"] == (
        "Is this visible in at least one keyframe: long knife?")
    assert question(by_id["action:0"])["instructions"] == (
        "Do the keyframes show this actor doing this action?\n"
        "Actor: woman (striped apron)\nAction: \"slicing thinly\"")
    context = ("The keyframes may show this action:\n"
               "Actor: woman (striped apron)\nAction: \"slicing thinly\"\n")
    assert question(by_id["role:0:target"])["instructions"] == (
        context + "Is this what the action is done to: salmon fillet (raw)?")
    assert question(by_id["role:0:tool"])["instructions"] == (
        context + "Is this the tool or means used for the action: long knife?")
    assert question({"kind": "place", "value": "kitchen", "actor": None, "action": "plating"})[
        "instructions"] == ("The keyframes may show this action:\nActor: someone or something\n"
                            "Action: \"plating\"\nIs this the place where the action happens: "
                            "kitchen?")
    for claim_id in ("action:0", "role:0:target"):
        assert set(question(by_id[claim_id])["criteria"]) == {
            "supported", "contradicted", "cannot_tell"}
    assert question({"kind": "format", "value": "news"}) is None
    assert claim_score({"kind": "format", "value": "news"}, None)["p"] == 0.0
    verdict = {"type": "choice", "choice": "supported",
               "probabilities": {"supported": 0.8, "contradicted": 0.1, "cannot_tell": 0.1}}
    assert claim_score(by_id["entity:actor_1"], verdict) == {"p": 0.8, "abstain": 0.1}
    assert claim_score(by_id["topic:0"], {"type": "score", "score": 1.0})["p"] == 0.5
    picked = {"type": "choice", "choice": "animation",
              "probabilities": {"live_action": 0.3, "animation": 0.7}}
    assert claim_score(by_id["medium"], picked) == {"p": 0.3, "judge_choice": "animation"}


def test_an_action_counts_no_more_than_its_actor():
    claims = [
        {"id": "entity:a", "unit": "entity", "p": 0.5},
        {"id": "action:0", "unit": "action", "p": 0.8, "parent": "entity:a"},
    ]
    scores = unit_scores(claims)
    assert scores["entity"]["score"] == pytest.approx(0.5)
    assert scores["action"]["score"] == pytest.approx(0.4)


def test_a_role_counts_no_more_than_its_action_and_actor():
    claims = [
        {"id": "entity:a", "unit": "entity", "p": 0.5},
        {"id": "action:0", "unit": "action", "p": 0.8, "parent": "entity:a"},
        {"id": "role:0:target", "unit": "role", "p": 0.5, "parent": "action:0"},
        {"id": "role:0:place", "unit": "role", "p": 1.0, "parent": "action:0"},
    ]
    scores = unit_scores(claims)
    assert scores["action"] == {"score": pytest.approx(0.4), "claims": 1}
    assert scores["role"] == {"score": pytest.approx(0.3), "claims": 2}
    assert claims[2]["effective"] == pytest.approx(0.2)


def test_report_shows_roles_one_by_one():
    from scoring.report import claim_text, scene_score, score_header

    assert score_header("모델") == [
        "| 모델 | Context | Entity | Action-Actor | Role | Target | Tool | Place | "
        "Entity-Distinct | Action-Distinct |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    scene = {"scores": {"role": {"score": 0.5}}, "claims": [
        {"unit": "role", "kind": "target", "effective": 0.2},
        {"unit": "role", "kind": "target", "effective": 0.6},
        {"unit": "role", "kind": "place", "effective": 0.9},
        {"unit": "action", "kind": "action", "effective": 1.0}]}
    assert scene_score(scene, "role") == 0.5
    assert scene_score(scene, "target") == pytest.approx(0.4)
    assert scene_score(scene, "place") == 0.9
    assert scene_score(scene, "tool") is None
    role = {"kind": "tool", "unit": "role", "value": "long knife", "actor": "woman",
            "action": "slicing thinly"}
    assert claim_text(role) == "woman / slicing thinly / tool: long knife"
    assert claim_text({"kind": "action", "value": "plating", "actor": None}) == "unknown / plating"


def test_report_names_the_judge_that_scored(tmp_path):
    from scoring.report import judge_label, saved_judge

    assert saved_judge(tmp_path) is None
    (tmp_path / "scoring_identity.json").write_text('{"judge": "gemini-decision-1"}')
    assert saved_judge(tmp_path) == "gemini-decision-1"
    assert judge_label(["gemini-decision-1", "gemini-decision-1", None]) == "gemini-decision-1"
    assert judge_label(["d3-mini", "gemini-decision-1"]) == "d3-mini, gemini-decision-1"
    assert judge_label([None]) == "Judge"


def test_coverage_summary_is_kept_per_split(tmp_path):
    from types import SimpleNamespace

    from scoring.coverage import summary_path

    context = SimpleNamespace(run_root=tmp_path)
    root = tmp_path / "scoring" / "coverage"
    assert summary_path(context) == root / "summary.json"
    assert summary_path(context, "val") == root / "summary_val.json"
    assert summary_path(context, "test") != summary_path(context, "val")


def test_foils_come_from_other_videos_only():
    pool = FoilPool({
        "other": {"entities": {"woman", "elephant", "tractor"},
                  "actions": {"slicing thinly", "plowing"}},
        # What only this video says is never a foil for it.
        "video": {"entities": {"woman", "unicycle"}, "actions": {"juggling"}},
    })
    foils = foil_claims(ID_GRAPH, pool, "video", seed="1:video:0", entities=2, actions=1)
    assert {f["value"] for f in foils if f["kind"] == "entity"} == {"elephant", "tractor"}
    assert [f["value"] for f in foils if f["kind"] == "action"] == ["plowing"]
    assert foils == foil_claims(ID_GRAPH, pool, "video", seed="1:video:0", entities=2, actions=1)


def test_foil_pool_picks_what_sorting_every_scene_picked():
    """The shared pool draws the same foils as the per-scene sorted list it replaced."""
    rng = random.Random(0)
    words = [f"{'Wd' if n % 7 == 0 else 'wd'}{n}" for n in range(60)]
    vocabulary = {
        f"v{video}": {"entities": set(rng.sample(words, 12)), "actions": set(rng.sample(words, 9))}
        for video in range(8)
    }
    pool = FoilPool(vocabulary)
    for cid, own in vocabulary.items():
        others = {key: set().union(*(v[key] for other, v in vocabulary.items() if other != cid))
                  for key in FoilPool.KEYS}
        for scene in range(5):
            graph = {
                "entities": [{"id": "a", "name": name.upper(), "attributes": []}
                             for name in rng.sample(sorted(own["entities"]), 3)],
                "actions": [{"action": phrase} for phrase in rng.sample(sorted(own["actions"]), 2)],
            }
            draws = random.Random(f"s:{cid}:{scene}")
            expected = []
            for key, field, count in (("entities", "name", 2), ("actions", "action", 3)):
                taken = {item[field].casefold() for item in graph[key]}
                rest = sorted(value for value in others[key] if value.casefold() not in taken)
                expected += draws.sample(rest, min(count, len(rest)))
            foils = foil_claims(graph, pool, cid, seed=f"s:{cid}:{scene}", entities=2, actions=3)
            assert [foil["value"] for foil in foils] == expected



def test_agreement_is_one_for_identical_graphs_and_zero_when_missing():
    vocabulary = {}

    def encode(texts):
        for text in texts:
            vocabulary.setdefault(text, len(vocabulary))
        vectors = np.zeros((len(texts), 64), dtype=np.float32)
        for row, text in enumerate(texts):
            vectors[row, vocabulary[text]] = 1.0
        return vectors

    same = compare_graphs(ID_GRAPH, ID_GRAPH, encode, threshold=0.8)
    assert same["medium"] == same["format"] == 1.0
    assert all(same[key]["f1"] == 1.0 for key in ("topics", "entities", "actions"))
    assert same["roles"] == {"agreement": 1.0, "links": 8}
    assert all(same[key]["f1"] == 1.0 for key in ("action_actor", "role", "target", "tool"))
    assert same["target"]["teacher"] == 2 and same["tool"]["teacher"] == 1
    assert link_f1(same["place"]) is None  # no place on either side
    other = json.loads(json.dumps(ID_GRAPH))
    other["actions"][0]["tool"] = None
    other["entities"][1]["name"] = "tuna steak"
    changed = compare_graphs(other, ID_GRAPH, encode, threshold=0.8)
    assert changed["entities"]["matched"] == 2
    assert changed["roles"]["agreement"] < 1.0
    # The renamed entity is the target of both actions, the tool was dropped.
    assert changed["actions"]["f1"] == changed["action_actor"]["f1"] == 1.0
    assert changed["target"]["matched"] == 0 and changed["target"]["f1"] == 0.0
    assert changed["tool"] == {"precision": 0.0, "recall": 0.0, "f1": 0.0,
                               "matched": 0, "student": 0, "teacher": 1}
    assert changed["role"]["teacher"] == 3
    actor = json.loads(json.dumps(ID_GRAPH))
    actor["actions"][1]["actor"] = "target_1"
    assert compare_graphs(actor, ID_GRAPH, encode, threshold=0.8)["action_actor"]["matched"] == 1
    missing = empty_agreement(ID_GRAPH)
    assert missing["action_actor"]["f1"] == missing["target"]["f1"] == 0.0
    assert missing["role"]["teacher"] == 3 and link_f1(missing["place"]) is None
    assert empty_agreement(ID_GRAPH)["entities"]["recall"] == 0.0
    bare = empty_agreement({**ID_GRAPH, "entities": [], "actions": [], "topics": []})
    assert bare["entities"]["f1"] == bare["actions"]["f1"] == bare["topics"]["f1"] == 0.0
    # A v11 graph has format alone; the labels compared are the teacher's.
    new = {key: value for key, value in ID_GRAPH.items() if key != "medium"}
    alone = compare_graphs(new, new, encode, threshold=0.8)
    assert alone["format"] == 1.0 and "medium" not in alone
    assert "medium" not in empty_agreement(new) and empty_agreement(new)["format"] == 0.0
    assert compare_graphs(new, ID_GRAPH, encode, threshold=0.8)["medium"] == 0.0


@pytest.mark.parametrize("labels", [("medium", "format"), ("format",)])
def test_agreement_report_follows_the_labels_of_the_teacher_graphs(tmp_path, monkeypatch, labels):
    from types import SimpleNamespace

    from evaluation import steps

    teacher = {key: value for key, value in ID_GRAPH.items() if key in labels or key not in
               ("medium", "format")}
    if labels == ("format",):
        teacher["format"] = "live_action"  # from v11 format holds a medium value
    student = {**teacher, "format": "gameplay"}
    for model, graph in (("teacher", teacher), ("student", student)):
        (tmp_path / model).mkdir()
        (tmp_path / model / "v1.jsonl").write_text(
            json.dumps({"content_id": "v1", "scene_idx": 0, "warning": [], "scene_graph": graph})
            + "\n", encoding="utf-8")
    context = SimpleNamespace(config={}, run_id="R", reports_dir=tmp_path / "reports",
                              scene_dir=lambda model: tmp_path / model)
    monkeypatch.setattr(steps, "visual_rows", lambda *a, **k: [{"content_id": "v1"}])
    monkeypatch.setattr(steps, "log_step_start", lambda *a, **k: None)
    monkeypatch.setattr(steps, "model_summary", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))

    class Encoder:
        def encode(self, texts):
            vectors = np.zeros((len(texts), 64), dtype=np.float32)
            for row, text in enumerate(texts):
                vectors[row, hash(text) % 64] = 1.0
            return vectors

    result = steps.compare(context, teacher="teacher", students=["student"], encoder=Encoder())
    fields = result["agreement"]["student"]["fields"]
    assert {key for key in fields if key in ("medium", "format")} == set(labels)
    assert fields["format"]["mean"] == 0.0
    assert set(result["agreement"]["student"]["labels"]) == set(labels)
    report = (tmp_path / "reports" / "evaluation_teacher__student.md").read_text(encoding="utf-8")
    assert f"## {'·'.join(labels)} 정확도" in report
    assert ("medium 일치" in report) == ("medium" in labels)
    wrong = "demonstration → gameplay 1" if "medium" in labels else "live_action → gameplay 1"
    assert wrong in report


def test_label_metrics_counts_missing_scenes_as_wrong():
    metrics = label_metrics([("vlog", "vlog"), ("vlog", "interview"), ("news", "news"), ("news", None)])
    assert metrics["accuracy"] == 0.5
    assert metrics["labels"]["vlog"]["recall"] == 0.5
    assert metrics["labels"]["news"]["precision"] == 1.0
    assert metrics["labels"]["interview"]["f1"] == 0.0
    assert "(none)" not in metrics["labels"]
    assert metrics["macro_f1"] == pytest.approx((2 / 3 + 2 / 3 + 0.0) / 3)
    assert {"teacher": "news", "student": "(none)", "count": 1} in metrics["confusions"]
    assert label_metrics([])["accuracy"] is None
    listed = label_metrics([("news", "news"), ("vlog", "travelogue")], allowed={"news": ""})
    assert listed["accuracy"] == 0.5
    assert set(listed["labels"]) == {"news", "(목록 밖)"}
    assert listed["macro_f1"] == 1.0


def test_match_items_is_one_to_one():
    similarity = np.array([[0.9, 0.85], [0.95, 0.1]])
    assert sorted(match_items(similarity, 0.8)) == [(0, 1), (1, 0)]
    assert match_items(similarity, 0.99) == []


def test_sft_record_and_scene_score():
    record = build_record("PROMPT", "TARGET", ["a.png", "b.png"], "video", 3)
    assert record["messages"][0]["content"] == "<image><image>PROMPT"
    assert record["messages"][1] == {"role": "assistant", "content": "TARGET"}
    row = {"scores": {"context": {"score": 0.9}, "entity": {"score": 0.5}}}
    assert scene_score(row, ["context", "entity", "action"]) == pytest.approx(0.7)


def test_best_checkpoint_has_the_lowest_eval_loss(tmp_path):
    run = tmp_path / "v0-20260101-000000"
    for step in (10, 20, 30):
        (run / f"checkpoint-{step}").mkdir(parents=True)
    history = [{"step": 10, "eval_loss": 0.5}, {"step": 20, "eval_loss": 0.2},
               {"step": 30, "eval_loss": 0.3}]
    (run / "checkpoint-30" / "trainer_state.json").write_text(json.dumps({"log_history": history}))
    checkpoint, loss = find_best_checkpoint(tmp_path)
    assert checkpoint.name == "checkpoint-20" and loss == 0.2


def test_bootstrap_interval_contains_the_mean():
    interval = bootstrap_interval([0.2, 0.4, 0.6, 0.8])
    assert interval["low"] <= interval["mean"] <= interval["high"] and interval["videos"] == 4
    assert bootstrap_interval([0.5])["low"] is None


def test_saved_scores_match_only_an_unchanged_graph():
    from scoring.steps import _claim_keys

    claim = {"id": "entity:e1", "unit": "entity", "kind": "entity", "value": "a dog",
             "attributes": ["brown"]}
    saved = [{**claim, "p": 0.9, "effective": 0.9}]
    assert _claim_keys(saved) == _claim_keys([claim])
    assert _claim_keys(saved) != _claim_keys([{**claim, "attributes": ["white"]}])


def test_changed_settings_remove_old_scores(tmp_path):
    import json

    from scoring.steps import _drop_stale_scores

    identity = {"version": 1, "judge": "d3", "state": "s", "foils": {"foil_seed": 42}}
    (tmp_path / "scoring_identity.json").write_text(json.dumps({**identity, "backend": "x"}))
    (tmp_path / "a.jsonl").write_text("{}\n")
    _drop_stale_scores(tmp_path, identity)
    assert (tmp_path / "a.jsonl").exists()

    _drop_stale_scores(tmp_path, {**identity, "foils": {"foil_seed": 7}})
    assert not (tmp_path / "a.jsonl").exists()
    assert not (tmp_path / "scoring_identity.json").exists()


def test_video_line_averages_unit_scores_over_scenes():
    from scoring.steps import video_line

    rows = [
        {"scores": {"context": {"score": 0.8}, "entity": {"score": 0.6}}, "foils": [{"p": 0.2}]},
        {"scores": {"context": {"score": 0.6}, "entity": {"score": 1.0},
                    "action": {"score": 0.5}}, "foils": [{"p": None}]},
    ]
    assert video_line("vid", rows, 3) == (
        "[SCORE] vid: scenes=2/3 context=0.700 entity=0.800 action=0.500 role=– foil=0.200")
