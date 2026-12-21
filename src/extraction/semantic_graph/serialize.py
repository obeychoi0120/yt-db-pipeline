"""Write a parsed graph back as prompt-format text (the LoRA target and d3 text input)."""

from __future__ import annotations

import re

from extraction.semantic_graph.parser import GraphTextError, _parse_context_actions

# id: ``id: kind`` entities (v8_2). name: entity names with labelled, optional role slots
# (v9_base: ``; tool: knife; place: kitchen``). name_fixed: entity names with both role slots
# always written, unlabelled (v9_short, v10, v11: ``; knife; kitchen``).
FORMS = ("id", "name", "name_fixed")
SLOT_LABELS = ("tool:", "place:")


def prompt_form(prompt_text: str) -> str:
    """The output form of a prompt, read from its examples.

    "id" when the first example with entities declares ``id: kind`` rows. A name-form prompt is
    "name_fixed" when its example actions write unlabelled role slots, else "name".
    """
    examples = prompt_text.split("[Examples]", 1)[-1]
    form = None
    unlabelled = False
    for block in examples.split("[Context]")[1:]:
        lines = ("[Context]" + block).rstrip().splitlines()
        if "[Actions]" not in lines:
            continue
        start = lines.index("[Actions]")
        end = next(
            (i for i, line in enumerate(lines) if not line.strip() and i > start),
            len(lines),
        )
        try:
            graph, named = _parse_context_actions("\n".join(lines[:end]), repair=False)
        except GraphTextError:
            continue
        if form is None and graph["entities"]:
            form = "name" if named else "id"
        for line in lines[start + 1:end]:
            slots = [slot.strip() for slot in line.split(";")[1:]]
            unlabelled = unlabelled or any(
                slot and not slot.startswith(SLOT_LABELS) for slot in slots
            )
    if form is None:
        raise ValueError("the prompt has no example with entities to tell its output form")
    return "name_fixed" if form == "name" and unlabelled else form


def _reference(value, names=None):
    if value is None:
        return "none"
    if value == "unknown":
        return "unknown"
    return names[value] if names is not None else value


def serialize_graph(graph: dict, form: str = "id") -> str:
    """Canonical text of one graph in ID form (v8_2), name form with labelled slots (v9_base)
    or name form with both slots always written (v9_short, v10, v11)."""
    if form not in FORMS:
        raise ValueError(f"form must be one of {', '.join(FORMS)}")
    lines = [
        "[Context]",
        # A graph has medium through v10 only.
        *(f"{label}: {graph[label]}" for label in ("medium", "format") if label in graph),
        "topics: " + ("; ".join(graph["topics"]) if graph["topics"] else "none"),
        "[Entities]",
    ]
    names = None
    named = form != "id"
    if named:
        names = {entity["id"]: entity["name"] for entity in graph["entities"]}
        if len(set(names.values())) != len(names):
            raise ValueError("name form needs unique entity names")
        if any(re.search(r"[;:]| - ", name) for name in names.values()):
            raise ValueError("name form cannot hold names with delimiters")
    for entity in graph["entities"]:
        head = entity["name"] if named else f"{entity['id']}: {entity['name']}"
        lines.append("; ".join([head, *entity["attributes"]]))
    if not graph["entities"]:
        lines.append("none")
    lines.append("[Actions]")
    for action in graph["actions"]:
        body = " - ".join(
            [_reference(action["actor"], names), action["action"], _reference(action["target"], names)]
        )
        tool, place = _reference(action["tool"], names), _reference(action["place"], names)
        if form != "name":
            lines.append(f"{body}; {tool}; {place}")
        else:
            # Omitted slots mean tool none and place unknown.
            slots = ([f"tool: {tool}"] if tool != "none" else []) + (
                [f"place: {place}"] if place != "unknown" else []
            )
            lines.append("; ".join([body, *slots]))
    if not graph["actions"]:
        lines.append("none")
    return "\n".join(lines)
