"""Turn claims into d3 questions and d3 answers into claim scores."""

from __future__ import annotations

from scoring.claims import FORMATS, MEDIA, ROLES

STATE = (
    "The images are chronological keyframes sampled from one 30-second segment of a video. "
    "Judge only what is visible in these keyframes."
)
VERDICT = {
    "supported": "Yes, the keyframes show this",
    "contradicted": "No, the keyframes show this is wrong or absent",
    "cannot_tell": "The keyframes do not show enough to decide",
}
ROLE_QUESTIONS = {
    "target": "Is this what the action is done to",
    "tool": "Is this the tool or means used for the action",
    "place": "Is this the place where the action happens",
}
assert tuple(ROLE_QUESTIONS) == ROLES
CENTRALITY = ["Not shown in the segment", "Shown but incidental", "A main subject of the segment"]
# Distinctiveness (v11): the first option of each is the one a claim's score is the probability of.
DISTINCT = "distinctive"
DISTINCT_ENTITY = {
    DISTINCT: "It takes part in what happens or sets this segment apart",
    "background": "It is a background item seen in almost any video",
}
DISTINCT_ACTION = {
    DISTINCT: "It tells what this segment is about",
    "routine": "It is a routine act seen in almost any video",
}


def _verdict(instructions):
    return {"type": "choice", "instructions": instructions, "criteria": dict(VERDICT)}


def question(claim: dict) -> dict | None:
    """The d3 question of one claim; None when the claim scores without a question."""
    kind, value = claim["kind"], claim["value"]
    if kind in ("medium", "format"):
        # A v11 graph writes the medium under format; such a claim says so in "values".
        medium = kind == "medium" or claim.get("values") == "medium"
        options = MEDIA if medium else FORMATS
        if value not in options:
            return None  # a label outside the prompt's list is wrong by definition
        text = ("What is the medium of this segment?" if medium
                else "What is the presentation format of this segment?")
        return {"type": "choice", "instructions": text, "criteria": dict(options)}
    if kind == "topic":
        return {
            "type": "score",
            "instructions": f"How central is this topic to the segment: \"{value}\"?",
            "criteria": list(CENTRALITY),
        }
    if kind == "distinct_entity":
        described = value + (f" ({'; '.join(claim['attributes'])})" if claim["attributes"] else "")
        return {"type": "choice", "criteria": dict(DISTINCT_ENTITY),
                "instructions": "Does this take part in what happens or set this segment apart, "
                                "or is it a background item seen in almost any video, such as "
                                f"a wall, floor or table: {described}?"}
    if kind == "distinct_action":
        lines = [f"Actor: {claim.get('actor') or 'someone or something'}", f"Action: \"{value}\""]
        if claim.get("target"):
            lines.append(f"Target: {claim['target']}")
        return {"type": "choice", "criteria": dict(DISTINCT_ACTION),
                "instructions": "Does this action tell what this segment is about, or is it a "
                                "routine act seen in almost any video, such as talking, looking, "
                                "gesturing, holding or walking?\n" + "\n".join(lines)}
    if kind == "entity":
        if claim["attributes"]:
            return _verdict("Is this visible in at least one keyframe, matching the whole "
                            f"description: {value} ({'; '.join(claim['attributes'])})?")
        return _verdict(f"Is this visible in at least one keyframe: {value}?")
    actor = f"Actor: {claim.get('actor') or 'someone or something'}"
    if kind in ROLE_QUESTIONS:
        return _verdict("The keyframes may show this action:\n"
                        f"{actor}\nAction: \"{claim['action']}\"\n"
                        f"{ROLE_QUESTIONS[kind]}: {value}?")
    return _verdict(f"Do the keyframes show this actor doing this action?\n{actor}\n"
                    f"Action: \"{value}\"")


def claim_score(claim: dict, answer: dict | None) -> dict:
    """Probability that the claim holds, and the judge's abstention where it has one."""
    if answer is None:
        return {"p": 0.0, "note": "label outside the allowed list"}
    if "error" in answer:
        return {"p": None, "note": f"{answer['error']}: {answer.get('message', '')}".strip()}
    if answer["type"] == "score":
        return {"p": answer["score"] / (len(CENTRALITY) - 1)}
    probabilities = answer["probabilities"]
    if claim["kind"] in ("distinct_entity", "distinct_action"):
        return {"p": probabilities.get(DISTINCT, 0.0), "judge_choice": answer["choice"]}
    if "cannot_tell" in probabilities and "supported" in probabilities:
        return {"p": probabilities["supported"], "abstain": probabilities["cannot_tell"]}
    return {"p": probabilities.get(claim["value"], 0.0), "judge_choice": answer["choice"]}


def unit_scores(claims: list[dict]) -> dict:
    """Mean effective score per unit; a claim counts for no more than its parent."""
    by_id = {claim["id"]: claim for claim in claims}

    def effective(claim):
        if "effective" not in claim:
            parent = by_id.get(claim.get("parent"))
            base = claim["p"]
            claim["effective"] = (
                None if base is None
                else base if parent is None
                else None if effective(parent) is None else base * effective(parent)
            )
        return claim["effective"]

    totals: dict[str, list[float]] = {}
    for claim in claims:
        value = effective(claim)
        if value is not None:
            totals.setdefault(claim["unit"], []).append(value)
    return {unit: {"score": sum(values) / len(values), "claims": len(values)}
            for unit, values in totals.items()}
