"""IAB Content Taxonomy labels of each scene, chosen by the Gemini Decisions API.

A scene's keyframes are classified one tier at a time: first among the Tier 1 categories, then
among the children of the chosen category, until a leaf is reached or the model answers that no
child fits. Every question stays far below the API's 255-option limit.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from artifact_io import file_fingerprint
from extraction.decision_model_api import (
    MAX_OPTIONS, NONE, DecisionClient, decision_settings, drop_stale_labels, label_scenes,
    table_path,
)
from pipeline_logging import log_step_start

STAGE = "extract-iab-gt"
IAB_VERSION = "iab-decision/v1"
TOP_PROBABILITIES = 3
ROOT_INSTRUCTIONS = (
    "The images are keyframes sampled in order from one scene of a video. Choose the IAB "
    "Content Taxonomy category that best describes what this scene is mainly about."
)
CHILD_INSTRUCTIONS = (
    "The images are keyframes sampled in order from one scene of a video. The scene is about "
    "\"{path}\". Choose the subcategory that best describes it. Choose \"" + NONE + "\" only "
    "when no listed subcategory fits the scene."
)
NONE_DESCRIPTION = "No listed subcategory fits; the scene is only generally about {name}."


@dataclass(frozen=True)
class Taxonomy:
    names: dict[str, str]
    parents: dict[str, str | None]
    children: dict[str | None, tuple[str, ...]]

    def path(self, node_id: str) -> list[str]:
        names = []
        current: str | None = node_id
        while current is not None:
            names.append(self.names[current])
            current = self.parents[current]
        return names[::-1]


def load_taxonomy(path: str | Path) -> Taxonomy:
    """Read the tab-separated IAB table: Unique ID, Parent, Name after a group header row."""
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle, delimiter="\t"))
    start = next(
        (index for index, row in enumerate(rows) if row and row[0].strip() == "Unique ID"), None
    )
    if start is None or [cell.strip() for cell in rows[start][:3]] != [
        "Unique ID", "Parent", "Name"
    ]:
        raise ValueError(f"{path}: no 'Unique ID / Parent / Name' header row (tab-separated)")
    names: dict[str, str] = {}
    parents: dict[str, str | None] = {}
    children: dict[str | None, list[str]] = {}
    for row in rows[start + 1:]:
        cells = [cell.strip() for cell in row[:3]] + [""] * (3 - len(row[:3]))
        node_id, parent, name = cells
        if not node_id:
            continue
        if not name:
            raise ValueError(f"{path}: category {node_id} has no name")
        if node_id in names or node_id == NONE:
            raise ValueError(f"{path}: duplicate or reserved category id {node_id}")
        names[node_id] = name
        parents[node_id] = parent or None
        children.setdefault(parent or None, []).append(node_id)
    for parent, ids in children.items():
        if parent is not None and parent not in names:
            raise ValueError(f"{path}: category {ids[0]} names a missing parent {parent}")
        if len(ids) + 1 > MAX_OPTIONS:
            raise ValueError(f"{path}: {len(ids)} categories under one parent exceed the limit")
    if len(children.get(None, ())) < 2:
        raise ValueError(f"{path}: fewer than two top-level categories")
    return Taxonomy(names, parents, {key: tuple(ids) for key, ids in children.items()})

def _top(probabilities: dict[str, float]) -> dict[str, float]:
    ranked = sorted(probabilities.items(), key=lambda item: item[1], reverse=True)
    return {key: round(value, 4) for key, value in ranked[:TOP_PROBABILITIES]}


def classify_scene(client, images: Sequence[dict[str, str]], taxonomy: Taxonomy) -> dict:
    """Descend from Tier 1 until a leaf or a "none" answer; the fields of one scene's label."""
    tiers: list[dict[str, Any]] = []
    stop_confidence = None
    current: str | None = None
    while taxonomy.children.get(current):
        options = {child: taxonomy.names[child] for child in taxonomy.children[current]}
        if current is None:
            instructions = ROOT_INSTRUCTIONS
        else:
            instructions = CHILD_INSTRUCTIONS.format(path=" > ".join(taxonomy.path(current)))
            options[NONE] = NONE_DESCRIPTION.format(name=taxonomy.names[current])
        choice, confidence, probabilities = client.choose(images, instructions, options)
        if choice == NONE:
            stop_confidence = round(confidence, 4)
            break
        tiers.append(
            {
                "tier": len(tiers) + 1, "id": choice, "name": taxonomy.names[choice],
                "confidence": round(confidence, 4), "top": _top(probabilities),
            }
        )
        current = choice
    label = {
        "iab_id": current, "iab_name": taxonomy.names[current],
        "iab_path": taxonomy.path(current), "confidence": tiers[-1]["confidence"],
        "tiers": tiers,
    }
    if stop_confidence is not None:
        label["stop_confidence"] = stop_confidence
    return label

def extract_iab_gt(
    context, *, taxonomy, split=None, limit=None, force=False, client_factory=DecisionClient,
):
    settings = decision_settings(context)
    path = table_path(context, taxonomy, flag="--taxonomy")
    output_dir = context.iab_dir
    log_step_start(
        context, STAGE, taxonomy=path, model_id=settings["model_id"],
        threads=settings["threads"], output_dir=output_dir, force=force,
        **({"split": split} if split else {}),
        **({"limit": limit} if limit else {}),
    )
    tree = load_taxonomy(path)
    identity = {
        "version": IAB_VERSION, "model_id": settings["model_id"],
        "taxonomy": {"name": path.name, "sha256": file_fingerprint(path)},
    }
    drop_stale_labels(
        output_dir, identity, force=force, name="iab_identity.json", tag="IAB",
        what="taxonomy",
    )
    return label_scenes(
        context, stage=STAGE, tag="IAB", output_dir=output_dir, settings=settings,
        classify=lambda client, images: classify_scene(client, images, tree),
        split=split, limit=limit, client_factory=client_factory,
    )
