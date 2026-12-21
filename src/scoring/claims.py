"""Split one scene graph into atomic claims a decision model can check.

Units follow the fields that are embedded downstream: Context (its labels and topics),
Entity (one claim per entity, its attributes included), Action (one claim per action: its
actor doing it) and Role (one claim per target, tool or place an action names). A claim
counts for no more than its parent: an action's parent is its actor, a role's is its action.
Roles are claims of their own so that a wrong target does not hide a right action.

A v11 graph (format alone, no medium) also gets one distinctiveness claim per entity and per
action: whether it sets the segment apart or is found in almost any video. These are units of
their own, so they never change the Entity and Action scores.
"""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from collections.abc import Sequence

MEDIA = {
    "live_action": "Real people, objects or places filmed with a camera",
    "animation": "Animated, drawn or computer-generated imagery",
    "gameplay": "Footage of a video game being played",
    "screen_recording": "A recording of a computer or phone screen that is not a game",
    "mixed": "A mix of several of these media",
    "unknown": "Cannot be determined",
}
FORMATS = {
    "demonstration": "Showing how something is done or made",
    "explanation": "Explaining or presenting information",
    "review": "Evaluating or comparing a product, place or work",
    "narrative": "Telling a story or reporting events",
    "highlights": "A compilation of notable moments",
    "performance": "A performance such as music, dance, sport or eating",
    "interview": "An interview or conversation",
    "other": "Something else",
    "unknown": "Cannot be determined",
}
ROLES = ("target", "tool", "place")
UNITS = ("context", "entity", "action", "role")
# Scored beside the units above, for v11 graphs only.
EXTRA_UNITS = ("entity_distinct", "action_distinct")


def label_options(graph: dict) -> dict[str, dict]:
    """The Context labels of a graph, each with the values its prompt lists.

    Through v10 a graph has medium and a presentation format. From v11 its one label is
    format, which holds a medium value.
    """
    if "medium" in graph:
        return {"medium": MEDIA, "format": FORMATS}
    return {"format": MEDIA}


def describe(entity: dict) -> str:
    """An entity as it is named in questions: kind plus its distinguishing attributes."""
    if entity["attributes"]:
        return f"{entity['name']} ({'; '.join(entity['attributes'])})"
    return entity["name"]


def graph_claims(graph: dict) -> list[dict]:
    entities = {entity["id"]: entity for entity in graph["entities"]}
    claims = []
    for label, options in label_options(graph).items():
        claim = {"id": label, "unit": "context", "kind": label, "value": graph[label]}
        if label == "format" and options is MEDIA:
            claim["values"] = "medium"  # asked as the medium question (v11)
        claims.append(claim)
    for index, topic in enumerate(graph["topics"]):
        claims.append({"id": f"topic:{index}", "unit": "context", "kind": "topic", "value": topic})
    for entity in graph["entities"]:
        claims.append({
            "id": f"entity:{entity['id']}", "unit": "entity", "kind": "entity",
            "value": entity["name"], "attributes": list(entity["attributes"]),
        })
    for index, action in enumerate(graph["actions"]):
        actor = entities.get(action["actor"])
        actor_text = describe(actor) if actor else None
        claims.append({
            "id": f"action:{index}", "unit": "action", "kind": "action", "value": action["action"],
            "actor": actor_text, **({"parent": f"entity:{actor['id']}"} if actor else {}),
        })
        for role in ROLES:
            # A role the graph leaves unknown or states as none adds nothing to check.
            if action[role] in (None, "unknown"):
                continue
            claims.append({
                "id": f"role:{index}:{role}", "unit": "role", "kind": role,
                "value": describe(entities[action[role]]), "actor": actor_text,
                "action": action["action"], "parent": f"action:{index}",
            })
    if "medium" not in graph:  # v11: the prompt keeps only what sets the segment apart
        for entity in graph["entities"]:
            claims.append({
                "id": f"distinct:entity:{entity['id']}", "unit": "entity_distinct",
                "kind": "distinct_entity", "value": entity["name"],
                "attributes": list(entity["attributes"]),
            })
        for index, action in enumerate(graph["actions"]):
            actor, target = entities.get(action["actor"]), entities.get(action["target"])
            claims.append({
                "id": f"distinct:action:{index}", "unit": "action_distinct",
                "kind": "distinct_action", "value": action["action"],
                "actor": describe(actor) if actor else None,
                **({"target": describe(target)} if target else {}),
            })
    return claims


class _Without(Sequence):
    """A sorted list with some positions left out, without copying the list."""

    def __init__(self, items: list[str], skipped: set[int]) -> None:
        self.items, self.skipped = items, sorted(skipped)

    def __len__(self) -> int:
        return len(self.items) - len(self.skipped)

    def __getitem__(self, index: int) -> str:
        if not 0 <= index < len(self):
            raise IndexError(index)
        for position in self.skipped:
            if position > index:
                break
            index += 1
        return self.items[index]


class FoilPool:
    """Entity names and action phrases of every video, sorted once for the whole run.

    One scene's foil candidates are what the other videos say, minus what the scene itself
    says. Sorting that list again for each scene made a 1000-video run spend hours before the
    first request, so a scene only lists the positions to leave out of the shared list.
    """

    KEYS = ("entities", "actions")

    def __init__(self, vocabulary: dict[str, dict[str, set[str]]]) -> None:
        self.items, self.folded, self.only = {}, {}, {}
        for key in self.KEYS:
            videos = Counter(value for words in vocabulary.values() for value in set(words[key]))
            items = sorted(videos)
            position = {value: index for index, value in enumerate(items)}
            folded = defaultdict(list)
            for index, value in enumerate(items):
                folded[value.casefold()].append(index)
            self.items[key], self.folded[key] = items, folded
            # Values no other video has are not in that video's pool.
            self.only[key] = {
                cid: {position[value] for value in set(words[key]) if videos[value] == 1}
                for cid, words in vocabulary.items()
            }

    def candidates(self, cid: str, key: str, own: set[str]) -> Sequence[str]:
        """Sorted values of the videos other than cid whose casefolded form is not in own."""
        skipped = set(self.only[key].get(cid, ()))
        for value in own:
            skipped.update(self.folded[key].get(value, ()))
        return _Without(self.items[key], skipped)


def foil_claims(
    graph: dict, pool: FoilPool, cid: str, *, seed: str, entities: int = 1, actions: int = 0
):
    """Claims taken from other videos; a reliable judge rejects them.

    ``pool`` holds entity names and action phrases of every video; those of ``cid`` itself and
    names and phrases already in this graph are never used.
    """
    rng = random.Random(seed)
    own_names = {entity["name"].casefold() for entity in graph["entities"]}
    own_actions = {action["action"].casefold() for action in graph["actions"]}
    names = pool.candidates(cid, "entities", own_names)
    phrases = pool.candidates(cid, "actions", own_actions)
    foils = [
        {"id": f"foil:entity:{index}", "unit": "foil", "kind": "entity", "value": name,
         "attributes": []}
        for index, name in enumerate(rng.sample(names, min(entities, len(names))))
    ]
    actor = next((describe(entity) for entity in graph["entities"]), None)
    foils += [
        {"id": f"foil:action:{index}", "unit": "foil", "kind": "action", "value": phrase,
         "actor": actor}
        for index, phrase in enumerate(rng.sample(phrases, min(actions, len(phrases))))
    ]
    return foils
