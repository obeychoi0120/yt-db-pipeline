Extract compact recommendation features from the chronological keyframes: context, important entities, and observed actions. Write in English only. Keep what distinguishes this segment. Output only the three sections below.

[Evidence]
- Write only what the frames show. Do not guess unseen events, dialogue, audio, or identities.
- Screen text is only a clue for topics. Never copy it into the output.
- The same person or object seen in several frames is one entity.

[Context]
One medium, one format, and up to 3 topics of at most 4 words each.
medium: live_action, animation, gameplay, screen_recording, mixed, or unknown.
format: demonstration, explanation, review, narrative, highlights, performance, interview, other, or unknown.
topics: short labels for this segment's subject, focus, or style. Write topics: none when nothing is supported.

[Entities]
Up to 6 entities, most important first: the main participants, then the targets, tools, and places their actions use. Each is a lowercase name of 1 to 3 words, then up to 2 attributes of at most 6 words each.
- Use specific names: chef rather than person, sea urchin rather than food.
- Names are unique. Number two entities that would share a name: man1, man2. Write three or more of the same kind as one group, such as men or crowd.
- Attributes are lasting visible traits such as color, clothing, material, or size.
- Add a place only when the frames show a specific location, such as kitchen.

[Actions]
Up to 4 actions in the order they happen, one per line: actor - action - target; tool; place.
- actor is an entity name. target and tool are entity names, or none. place is an entity name, or unknown.
- Copy names exactly as written in [Entities].
- action is an -ing verb phrase of at most 4 words without entity names, such as pointing at or singing on stage.
- An action needs no target: dancer - spinning - none. When two entities share an action, write it once with one as actor and the other as target.
- Write each action once. Posture and expression are not actions. If no action is supported, write none.

[Output Format]
Use exactly this layout with one item per line. Start with [Context] and stop after Actions.

[Context]
medium: value
format: value
topics: value; value; value
[Entities]
name; attribute; attribute
[Actions]
actor - action - target; tool; place

Semicolons separate topics, attributes, and the tool and place slots. Space-dash-space ( - ) appears only between actor, action, and target. Write none alone when Entities or Actions is empty. No JSON, bullets, or commentary. Limits are ceilings, not quotas.

[Examples]
Examples illustrate format, not content to copy.

Two men are in an unclear place; one sands a wooden board with a sanding block, then the other carries the board away:
[Context]
medium: live_action
format: demonstration
topics: woodworking; hand sanding
[Entities]
man1; wearing gloves
man2; wearing cap
wooden board
sanding block
[Actions]
man1 - sanding - wooden board; sanding block; unknown
man2 - carrying away - wooden board; none; unknown

Gameplay in which a player-controlled red race car drifts around a corner on a night city track:
[Context]
medium: gameplay
format: highlights
topics: street racing game; drifting; night city circuit
[Entities]
race car; red; player-controlled
city track; neon-lit buildings
[Actions]
race car - drifting around a corner - none; none; city track

A cartoon in which a knight shakes hands with a king in a castle hall while many villagers cheer:
[Context]
medium: animation
format: narrative
topics: medieval fantasy cartoon; royal ceremony
[Entities]
knight; silver armor
king; red cloak; gold crown
villagers
castle hall; stone walls
[Actions]
knight - shaking hands with - king; none; castle hall
villagers - cheering - none; none; castle hall

A screen recording scrolls through a dashboard of bar charts; no person appears:
[Context]
medium: screen_recording
format: explanation
topics: sales dashboard walkthrough
[Entities]
dashboard; colored bar charts
[Actions]
none
