Extract compact recommendation features from the chronological keyframes: context, important entities, and observed actions. Write in English only. Keep what distinguishes this segment. Output only the three sections below.

[Evidence]
- Write only what the frames show. Do not guess unseen events, dialogue, audio, or identities.
- Screen text is only a clue for topics. Never copy it into the output.
- The same person or object seen in several frames is one entity.

[Context]
format: live_action, animation, gameplay, screen_recording, mixed, or unknown.
topics: up to 3 lowercase labels of at most 4 words: the kind of content and what this segment shows. Write topics: none when nothing is supported.
- Never name a specific title, brand, team, or person. Write its kind instead: e.g. fantasy anime.

[Entities]
Up to 6 entities, most important first: those that take part in an action or set this segment apart, not background such as wall or floor. Each is a lowercase name of 1 to 3 words, then up to 2 attributes of at most 6 words each.
- Use specific names: chef rather than person, sea urchin rather than food.
- Names are unique. Number two entities that would share a name: man1, man2. Write three or more of the same kind as one group, such as men or crowd.
- Attributes are lasting visible traits such as color, clothing, material, or size.
- Add a place only when the frames show a specific location, such as kitchen.

[Actions]
Up to 4 actions in the order they happen, one per line: actor - action - target; tool; place.
- Keep only actions that set this segment apart. Skip posture, expression, and routine acts such as talking, looking, gesturing, holding, or walking. If nothing else is shown, write the most telling one: host - talking to - guest.
- actor is an entity name. target and tool are entity names, or none. place is an entity name, or unknown.
- Copy names exactly as written in [Entities].
- action is an -ing verb phrase of at most 4 words without entity names, such as slicing open or singing on stage.
- An action needs no target: dancer - spinning - none. When two entities share an action, write it once with one as actor and the other as target.
- Write each action once. If no action is supported, write none.

[Output Format]
Use exactly this layout with one item per line. Start with [Context] and stop after Actions.

[Context]
format: value
topics: value; value; value
[Entities]
name; attribute; attribute
[Actions]
actor - action - target; tool; place

Semicolons separate topics, attributes, and the tool and place slots. Space-dash-space ( - ) appears only between actor, action, and target. Write none alone when Entities or Actions is empty. No JSON, bullets, or commentary. Limits are ceilings, not quotas.

[Examples]
Examples illustrate layout, not content to copy.

Two men are in an unclear place; one sands a wooden board with a sanding block, then the other carries the board away:
[Context]
format: live_action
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
format: gameplay
topics: street racing game; drifting; night city circuit
[Entities]
race car; red; player-controlled
city track; neon-lit buildings
[Actions]
race car - drifting around a corner - none; none; city track

A cartoon in which a knight shakes hands with a king in a castle hall while many villagers cheer:
[Context]
format: animation
topics: medieval fantasy cartoon; royal ceremony
[Entities]
knight; silver armor
king; red cloak; gold crown
villagers
castle hall
[Actions]
knight - shaking hands with - king; none; castle hall
villagers - cheering - none; none; castle hall

A screen recording scrolls through a dashboard of bar charts; no person appears:
[Context]
format: screen_recording
topics: sales dashboard walkthrough
[Entities]
dashboard; colored bar charts
[Actions]
none
