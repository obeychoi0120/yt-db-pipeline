"""The supported prompts' own examples must parse without repair."""

from pathlib import Path

import pytest

from extraction.semantic_graph import parse_or_repair_graph

PROMPTS = Path(__file__).resolve().parents[1] / "prompts"


def prompt_examples(name):
    text = (PROMPTS / name).read_text(encoding="utf-8")
    examples = text.split("[Examples]", 1)[1]
    blocks = examples.split("[Context]")[1:]
    graphs = []
    for block in blocks:
        lines = ("[Context]" + block).rstrip().splitlines()
        # The line after a graph's last action introduces the next example.
        end = len(lines)
        for index, line in enumerate(lines):
            if line.strip() == "" and index > lines.index("[Actions]"):
                end = index
                break
        graphs.append("\n".join(lines[:end]))
    return graphs


@pytest.mark.parametrize(
    ("name", "count", "labels"),
    [("scene_graph_v8_2.md", 3, {"medium", "format"}),
     ("scene_graph_v9_base.md", 3, {"medium", "format"}),
     ("scene_graph_v10.md", 4, {"medium", "format"}),
     ("scene_graph_v11.md", 4, {"format"})],
)
def test_prompt_examples_parse_natively(name, count, labels):
    graphs = prompt_examples(name)
    assert len(graphs) == count
    for text in graphs:
        parsed = parse_or_repair_graph(text)
        assert parsed.error is None, (text, parsed.error)
        assert parsed.parse_mode == "native", text
        assert set(parsed.graph) == labels | {"topics", "entities", "actions"}


def test_context_needs_format_and_topics_and_takes_medium_only_before_v11():
    body = "[Entities]\nchampion\n[Actions]\nchampion - attacking - none; none; unknown"
    parsed = parse_or_repair_graph(f"[Context]\nformat: gameplay\ntopics: League of Legends\n{body}")
    assert parsed.parse_mode == "native"
    assert parsed.graph["format"] == "gameplay" and "medium" not in parsed.graph
    assert parsed.graph["topics"] == ["League of Legends"]
    for context in ("medium: gameplay\ntopics: dragon fight", "format: gameplay",
                    "format: gameplay\nformat: gameplay\ntopics: dragon fight"):
        failed = parse_or_repair_graph(f"[Context]\n{context}\n{body}")
        assert failed.graph is None and failed.warning == ("PARSE_FAILED",)


def test_id_form_roles_reference_declared_ids():
    parsed = parse_or_repair_graph(
        "[Context]\nmedium: live_action\nformat: demonstration\ntopics: salmon sashimi\n"
        "[Entities]\nactor_1: woman; striped apron\ntarget_1: salmon fillet\ntool_1: knife\n"
        "[Actions]\nactor_1 - slicing thinly - target_1; tool_1; unknown"
    )
    assert parsed.graph["actions"] == [
        {"actor": "actor_1", "action": "slicing thinly", "target": "target_1",
         "tool": "tool_1", "place": "unknown"}
    ]
    assert parsed.graph["entities"][0] == {
        "id": "actor_1", "name": "woman", "attributes": ["striped apron"]
    }


def test_name_form_labelled_slots_take_defaults():
    parsed = parse_or_repair_graph(
        "[Context]\nmedium: live_action\nformat: demonstration\ntopics: woodworking\n"
        "[Entities]\nman1; wearing gloves\nwooden board\nsanding block\n"
        "[Actions]\nman1 - sanding - wooden board; tool: sanding block"
    )
    assert parsed.parse_mode == "native"
    names = {entity["id"]: entity["name"] for entity in parsed.graph["entities"]}
    action = parsed.graph["actions"][0]
    assert (names[action["actor"]], names[action["target"]], names[action["tool"]]) == (
        "man1", "wooden board", "sanding block"
    )
    assert action["place"] == "unknown"


def test_broken_output_fails_instead_of_guessing():
    parsed = parse_or_repair_graph('{"medium": "live_action"}')
    assert parsed.graph is None and parsed.warning == ("PARSE_FAILED",)


def test_stored_scene_rows_accept_graphs_with_and_without_medium(tmp_path):
    from extraction.scene_storage import UnsupportedArtifactError, validate_scene_payload

    text = "[Context]\n{}format: gameplay\ntopics: dragon fight\n[Entities]\nchampion\n[Actions]\nnone"
    path = tmp_path / "v1.jsonl"
    for medium in ("", "medium: gameplay\n"):
        graph = parse_or_repair_graph(text.format(medium)).graph
        row = {"content_id": "v1", "scene_idx": 0, "tokens": 10, "warning": [], "scene_graph": graph}
        validate_scene_payload(path, row)
    del graph["topics"]
    with pytest.raises(UnsupportedArtifactError):
        validate_scene_payload(path, row)
