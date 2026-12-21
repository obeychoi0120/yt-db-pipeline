"""Teacher agreement of one scene graph pair, on the embedded fields.

Topics, entities and actions are free text, so items are paired by embedding similarity:
the most similar pairs first, each item used once, pairs below the threshold left unmatched.
Role links are compared on the paired actions: a link agrees when both graphs leave it
empty in the same way or name entities that are paired with each other.

An action with its actor, and each target, tool and place link, also gets an F1 of its own.
There a student action is paired with a teacher action only when the wording is similar enough
and the two name paired entities in that role, so the same wording under another actor or
with another target is not a match.
"""

from __future__ import annotations

import numpy as np

from scoring.claims import label_options

ROLES = ("actor", "target", "tool", "place")
LINKS = ("target", "tool", "place")
EMPTY = (None, "unknown")


def entity_text(entity: dict) -> str:
    """The text the downstream encoder embeds for one entity."""
    return f"Name: {entity['name']}\nAttributes: {', '.join(sorted(entity['attributes']))}"


def match_items(similarity: np.ndarray, threshold: float) -> list[tuple[int, int]]:
    """Greedy one-to-one pairs (row, column) with similarity >= threshold, best first."""
    pairs, used_rows, used_columns = [], set(), set()
    if similarity.size == 0:
        return pairs
    order = np.dstack(np.unravel_index(np.argsort(-similarity, axis=None), similarity.shape))[0]
    for row, column in order:
        if similarity[row, column] < threshold:
            break
        if row not in used_rows and column not in used_columns:
            pairs.append((int(row), int(column)))
            used_rows.add(row)
            used_columns.add(column)
    return pairs


def _prf(matched: int, student: int, teacher: int) -> dict:
    precision = matched / student if student else (1.0 if not teacher else 0.0)
    recall = matched / teacher if teacher else (1.0 if not student else 0.0)
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"precision": precision, "recall": recall, "f1": f1,
            "matched": matched, "student": student, "teacher": teacher}


def _pairs(encode, student_texts, teacher_texts, threshold):
    if not student_texts or not teacher_texts:
        return []
    similarity = encode(student_texts) @ encode(teacher_texts).T
    return match_items(similarity, threshold)


def _linked(similarity, student_actions, teacher_actions, paired, role, threshold, *,
            both_empty=False) -> int:
    """Action pairs whose entities in the role are paired too (or, with both_empty, are
    left out by both graphs)."""
    if similarity is None:
        return 0
    mine = [action[role] for action in student_actions]
    theirs = [action[role] for action in teacher_actions]
    allowed = np.array([[(both_empty and a in EMPTY) if a in EMPTY or b in EMPTY
                         else paired.get(a) == b for b in theirs] for a in mine], dtype=bool)
    if both_empty:
        allowed &= np.array([[(a in EMPTY) == (b in EMPTY) for b in theirs] for a in mine])
    return len(match_items(np.where(allowed, similarity, -1.0), threshold))


def _link_prf(similarity, student_actions, teacher_actions, paired, role, threshold) -> dict:
    """F1 of one role link: actions pair only where both name paired entities in the role."""
    return _prf(_linked(similarity, student_actions, teacher_actions, paired, role, threshold),
                sum(action[role] not in EMPTY for action in student_actions),
                sum(action[role] not in EMPTY for action in teacher_actions))


def _sum_prf(items) -> dict:
    items = list(items)
    return _prf(*(sum(item[key] for item in items) for key in ("matched", "student", "teacher")))


def compare_graphs(student: dict, teacher: dict, encode, *, threshold: float) -> dict:
    """Agreement of one student graph with the teacher graph of the same scene."""
    # The teacher's labels: medium and format through v10, format alone from v11.
    result = {label: float(student.get(label) == teacher[label])
              for label in label_options(teacher)}
    topics = _pairs(encode, student["topics"], teacher["topics"], threshold)
    result["topics"] = _prf(len(topics), len(student["topics"]), len(teacher["topics"]))
    entities = _pairs(
        encode, [entity_text(e) for e in student["entities"]],
        [entity_text(e) for e in teacher["entities"]], threshold,
    )
    result["entities"] = _prf(len(entities), len(student["entities"]), len(teacher["entities"]))
    similarity = None
    if student["actions"] and teacher["actions"]:
        similarity = (encode([a["action"] for a in student["actions"]])
                      @ encode([a["action"] for a in teacher["actions"]]).T)
    actions = match_items(similarity, threshold) if similarity is not None else []
    result["actions"] = _prf(len(actions), len(student["actions"]), len(teacher["actions"]))
    paired = {
        student["entities"][row]["id"]: teacher["entities"][column]["id"]
        for row, column in entities
    }
    # Every action counts here; two actions that both name no actor agree on the actor.
    result["action_actor"] = _prf(
        _linked(similarity, student["actions"], teacher["actions"], paired, "actor", threshold,
                both_empty=True),
        len(student["actions"]), len(teacher["actions"]))
    for role in LINKS:
        result[role] = _link_prf(similarity, student["actions"], teacher["actions"], paired,
                                 role, threshold)
    result["role"] = _sum_prf(result[role] for role in LINKS)
    agree = total = 0
    for row, column in actions:
        for role in ROLES:
            mine, theirs = student["actions"][row][role], teacher["actions"][column][role]
            total += 1
            if mine in (None, "unknown") or theirs in (None, "unknown"):
                agree += mine == theirs
            else:
                agree += paired.get(mine) == theirs
    result["roles"] = {"agreement": agree / total if total else None, "links": total}
    return result


def empty_agreement(teacher: dict) -> dict:
    """A scene the student has no usable graph for: nothing of the teacher is recovered."""
    def zero(count):  # 0 even when the teacher lists nothing: a missing graph earns no credit
        return {"precision": 0.0, "recall": 0.0, "f1": 0.0,
                "matched": 0, "student": 0, "teacher": count}

    links = {role: zero(sum(action[role] not in EMPTY for action in teacher["actions"]))
             for role in LINKS}
    return {
        **{label: 0.0 for label in label_options(teacher)},
        "topics": zero(len(teacher["topics"])), "entities": zero(len(teacher["entities"])),
        "actions": zero(len(teacher["actions"])), "roles": {"agreement": None, "links": 0},
        "action_actor": zero(len(teacher["actions"])), **links,
        "role": zero(sum(item["teacher"] for item in links.values())),
        "missing": True,
    }


def link_f1(item: dict) -> float | None:
    """A scene's F1 for a role link; None when neither graph has that link, so a scene with
    no tool on either side does not count as a perfect tool score."""
    return item["f1"] if item["student"] or item["teacher"] else None


MISSING = "(none)"
OUTSIDE = "(목록 밖)"


def label_metrics(pairs, allowed=None) -> dict:
    """Accuracy, macro-F1 and per-label scores of (teacher, student) labels over scenes.

    Accuracy compares the raw values. A scene without a usable student graph has student
    None and counts as wrong. Per-label scores group values outside `allowed` (the prompt's
    list) into OUTSIDE, and macro-F1 averages only the allowed labels that occur.
    """
    pairs = [(teacher, MISSING if student is None else student) for teacher, student in pairs]
    if not pairs:
        return {"scenes": 0, "accuracy": None, "macro_f1": None, "labels": {}, "confusions": []}
    bucket = (lambda v: v) if allowed is None else (
        lambda v: v if v in allowed or v == MISSING else OUTSIDE)
    grouped = [(bucket(t), bucket(s)) for t, s in pairs]
    labels = sorted({t for t, _ in grouped} | {s for _, s in grouped if s != MISSING})
    per_label = {}
    for label in labels:
        hit = sum(t == s == label for t, s in grouped)
        predicted = sum(s == label for _, s in grouped)
        support = sum(t == label for t, _ in grouped)
        per_label[label] = {**_prf(hit, predicted, support), "support": support}
    averaged = [item["f1"] for label, item in per_label.items() if label != OUTSIDE]
    confusions: dict[tuple[str, str], int] = {}
    for teacher, student in pairs:
        if teacher != student:
            confusions[(teacher, student)] = confusions.get((teacher, student), 0) + 1
    return {
        "scenes": len(pairs),
        "accuracy": sum(t == s for t, s in pairs) / len(pairs),
        "macro_f1": sum(averaged) / len(averaged) if averaged else None,
        "labels": per_label,
        "confusions": [{"teacher": t, "student": s, "count": n}
                       for (t, s), n in sorted(confusions.items(), key=lambda kv: (-kv[1], kv[0]))],
    }
