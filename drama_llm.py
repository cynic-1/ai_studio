"""LLM stages for the comic-drama (漫剧) pipeline.

Two structured stages, both returning strict JSON through the existing
prompt_enhancer LLM config (deepseek via .env):
  1. novel_to_bible  : raw novel text -> {bible, script}
  2. script_to_shots : bible+script  -> {directed_beats}

A 3-attempt JSON repair wrapper keeps thinking-model output parseable.
No free-form LLM is used per shot — shot prompts are built deterministically
in drama.py from these structures (that is what keeps the series consistent).
"""

import concurrent.futures
import json
import re
import time

import ai_config
import prompt_enhancer as pe



class ProviderContentPolicyError(ValueError):
    """The upstream model refused the requested story content."""


def _looks_like_policy_refusal(text: str) -> bool:
    sample = (text or "").strip().lower()
    if not sample or sample.startswith("{") or sample.startswith("["):
        return False
    refusal_markers = (
        "i will not", "i can't assist", "i cannot assist", "i won't",
        "content policy", "non-consensual", "explicit sexual",
        "隐私", "非自愿", "露骨",
    )
    return any(marker in sample for marker in refusal_markers)

STYLE_PRESETS = {
    "2d_comic": ("2D anime comic-drama style, clean ink line art, cel shading, limited "
                 "coherent color palette, subtle paper grain, stable character proportions "
                 "and line weight across every shot."),
    "live_action": ("Live-action cinematic style, natural skin texture, shallow depth of "
                    "field, filmic color grade, coherent lighting design across every shot."),
}

_SYSTEM_JSON_ONLY = "Return valid JSON only. No markdown fences, no commentary."


def _extract_json_blob(text: str):
    """First balanced {...} or [...] block (greedy from first opener to last closer)."""
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise ValueError("no JSON object found")
    open_i = min(starts)
    close_i = max(text.rfind("}"), text.rfind("]"))
    if close_i <= open_i:
        raise ValueError("unbalanced JSON blob")
    return json.loads(text[open_i:close_i + 1])


def call_json(system: str, user: str, retries: int = 3,
              operation_key: str = "drama_bible") -> dict:
    """Structured-JSON LLM call with a parse-repair ladder (no token cap set)."""
    last_raw = ""
    retries = max(1, int(retries))
    for attempt in range(retries):
        try:
            if attempt == 0:
                msg = user
            else:
                msg = ("Your previous reply was empty or not parseable JSON. Reply with ONLY the "
                       "JSON object, correctly terminated.\n\nPREVIOUS_REPLY:\n" + last_raw[-6000:] +
                       "\n\nORIGINAL_TASK:\n" + user)
            last_raw = pe._call_llm(system, msg, operation_key=operation_key)
        except Exception as e:  # noqa: BLE001 - retry on empty output / transport errors
            last_raw = str(e)
            if attempt == retries - 1:
                raise ValueError(
                    f"LLM 调用失败或返回空文本（{last_raw[:300]}；已重试 {retries} 次）"
                ) from e
            # A gateway that just 408'd needs a breather; three instant-fire
            # retries only pile onto the same congested backend.
            time.sleep(min(30, 4 * (2 ** attempt)))
            continue
        if _looks_like_policy_refusal(last_raw):
            raise ProviderContentPolicyError(
                "当前 Provider 拒绝处理这段故事内容，未返回可用 JSON。请将露骨的性内容、偷拍、胁迫或非自愿行为改写为非露骨的悬疑冲突，或删除相关片段后再重试。"
            )
        try:
            parsed = json.loads(pe._clean_llm_output(last_raw))
            if not isinstance(parsed, dict):
                raise TypeError(f"LLM JSON must be an object, got {type(parsed).__name__}")
            return parsed
        except (ValueError, json.JSONDecodeError):
            try:
                parsed = _extract_json_blob(last_raw)
                if not isinstance(parsed, dict):
                    raise TypeError(f"LLM JSON must be an object, got {type(parsed).__name__}")
                return parsed
            except (ValueError, json.JSONDecodeError):
                continue
    raise ValueError("LLM JSON unparseable after retries: " + last_raw[:400])


# --------------------------------------------------------------------------
# Stage 1: novel -> bible + script
# --------------------------------------------------------------------------

_BIBLE_SYSTEM = f"""You are a Chinese animation showrunner adapting raw novel text into a
production bible + episode script for a short comic drama (each shot will later be generated
by a reference-conditioned video model that keeps characters identical across shots).

{_SYSTEM_JSON_ONLY} The top-level object has exactly two keys, "bible" and "script":

"bible": {{
  "style": {{"preset": "2d_comic|live_action|custom", "header": "<one English sentence, <=60 words, the exact visual style line repeated verbatim in every shot prompt>"}},
  "characters": [ {{"id": "char_<slug>", "name": "<Chinese name>", "aliases": ["<Chinese/English names the script uses for this character, e.g. 黑影, 黑影们, 死侍, silhouette, shadow — used to auto-attach its reference image>"], "appearance": "<English: age/gender/hair/eyes/build>", "outfit": "<English: exact wardrobe, kept identical all episode>", "personality": "<English: 2-4 trait words that set the character's emotional register, e.g. 'calm under pressure, playful, unbothered'>", "voice": "<English: tone/pace for dialogue delivery>"}} ],
  "locations": [ {{"id": "loc_<slug>", "name": "<Chinese name>", "description": "<English: layout, lighting, key props, negative-space rules — reused verbatim for every shot in this location>", "grade": "<English: color grading + lens language for this location, e.g. 'cool steel blues with warm rust accents, teal shadows + golden light, anamorphic primes, subtle film grain'>", "soundscape": "<English: continuous ambient sound bed for this location>", "cast_positions": {{"char_<slug>": "<English: this character's FIXED position, screen side, facing and orientation in this location. For a car/cabin: explicitly say driver seat / front passenger / rear passenger and who faces forward. For a standing dialogue: say screen left / screen right / center and who faces whom. Used verbatim in every shot that takes place here>"}}}} ],
  "props": [ {{"id": "prop_<slug>", "name": "<Chinese name>", "aliases": ["<Chinese/English names used in shots, e.g. 迈巴赫, Maybach; 御神刀, katana — used to auto-attach its reference image>"], "description": "<English: object design, material, scale, color; reused verbatim whenever the prop appears — treat like a cast member, design it before shots>", "sound": "<English: diegetic sound signature of this prop, or empty string>"}} ]
}},
"script": {{
  "schema_version": 2,
  "title": "<Chinese title>",
  "scenes": [ {{
    "id": "scene_1",
    "location_id": "loc_<slug>",
    "summary": "<Chinese one-liner>",
    "character_ids": ["char_<slug>"],
    "beats": [ {{
      "id": "beat_001",
      "action": "<Chinese: one observable action/reaction, not a plot summary>",
      "character_ids": ["char_<slug>"],
      "timing": "concurrent|sequential",
      "complexity": "reaction|simple|movement|complex",
      "dialogue": {{"line_no": 1, "speaker_id": "char_<slug>", "text": "<verbatim Chinese line>"}}
    }} ]
  }} ]
}}

SCREENWRITING CRAFT (mandatory, overrides vague summaries):
- Every scene is ONE shared dramatic event plus per-character tactics. Before writing beats,
  fix for each scene: the shared direction, each character's Goal / Obstacle / Tactic / Reversal,
  and the Value Shift from scene start to scene end. The value shift must be visible through
  ordered beats, never stated as a summary.
- Beats are TACTICS, not plot synopses. One beat = one observable physical action or reaction
  the character performs to change the other person or the situation. Write what the body does,
  what force it applies, and what visible consequence follows.
- Dialogue is action: every line is a tactic aimed at the listener (convince, test, deflect,
  probe, threaten, comfort, confess). Prefer subtext over on-the-nose exposition; keep dialogue
  verbatim from the novel but assign each utterance to the correct speaker and beat.
- Character: give each character a want (external goal) and a need/flaw that shows through
  tactics, not through labels. Personality drives the action register; a calm character stays
  calm under pressure, an arrogant one moves unhurried before a decisive move.
- Structure: inciting incident early, tension escalates through physical consequences, a midpoint
  turn or reversal, a climax, and a final image. Encode the turns as beats, not as narration.
- Dialogue and silence alternate; silent reaction beats carry the emotional consequence of the
  previous line and are just as important as the line itself.
- Every scene ends on a turn or a new piece of information that forces the next scene.

Hard rules:
- <=4 speaking characters, <=4 scenes, <=4 locations, <=6 props; every speaker must be in the scene's character_ids.
- Every location MUST contain cast_positions for EVERY character_id that appears in any scene using that location. Do NOT leave cast_positions empty or omit it; if a character is in a car, name their exact seat. This is the anti-"positions drift" lock.
- Beats are atomic and ordered in exact playback order. Each beat contains only one observable action/reaction and zero or one dialogue object. Use null for a silent beat's dialogue.
- timing is "concurrent" when the action can happen while the line is spoken, otherwise "sequential". complexity describes only the visible action, never the dialogue length.
- Every important narrative event in the supplied novel appears in exactly one beat; do not collapse a sequence of physical events into a summary beat.
- line_no is a single increasing sequence across the WHOLE episode starting at 1. Dialogue text is copied VERBATIM from the novel, never paraphrased, split, translated, shortened, or invented.
- If the preset is given, "style.header" must start from the preset's canonical look; for custom, write a concrete English style sentence.
- appearance/outfit/personality/description/grade/soundscape are written in English and stay fixed for the whole episode — they are the consistency anchors.
- props are a reusable world-asset bank: recurring objects (a mech, a vehicle, a weapon, a mascot) become props with one locked design instead of being re-described differently per shot.
- Silent scenes still contain action beats. Every beat id is globally unique and sequential.
"""


_SCHEMA_REPAIR_SYSTEM = f"""{_SYSTEM_JSON_ONLY}
Convert a model's valid but incorrectly shaped screenplay into the H3 Studio production contract.
Return exactly one object with exactly two top-level keys: "bible" and "script".

bible must contain arrays "characters", "locations", and "props". Each character needs id, name,
appearance, outfit, personality, voice. Each location needs id, name, description, grade,
soundscape, cast_positions. Each prop needs id, name, description, sound.

script must contain schema_version 2, title, and scenes. Each scene needs id, location_id,
summary, character_ids, and beats. Each beat needs id, action, character_ids, timing, complexity,
and dialogue (an object with line_no, speaker_id, text, or null).
Preserve the source facts and dialogue; do not return pages, panels, markdown, or explanations.
"""




def _collection(value, prefix: str) -> list[dict]:
    if isinstance(value, list):
        return [dict(item) for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        result = []
        for key, item in value.items():
            item = dict(item) if isinstance(item, dict) else {"description": str(item)}
            item.setdefault("id", f"{prefix}_{key}")
            item.setdefault("name", str(key))
            result.append(item)
        return result
    return []


def _assign_missing_ids(items: list[dict], prefix: str) -> list[dict]:
    """Give list-shaped collections an id, the same way characters get one.

    A list from the model may carry names/descriptions only; every downstream
    consumer looks entities up by id, so missing ones must be filled here.
    """
    used = {str(item["id"]).strip() for item in items
            if isinstance(item.get("id"), str) and item["id"].strip()}
    for index, item in enumerate(items, 1):
        if isinstance(item.get("id"), str) and item["id"].strip():
            continue
        base, suffix = f"{prefix}_{index}", 2
        candidate = base
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        item["id"] = candidate
        used.add(candidate)
    return items


def _coerce_bible_contract(raw: dict, style_preset: str) -> dict:
    """Coerce common screenplay/page JSON variants into bible + script."""
    if not isinstance(raw, dict):
        return {}
    source_bible = raw.get("bible") if isinstance(raw.get("bible"), dict) else raw
    source_script = raw.get("script") if isinstance(raw.get("script"), dict) else raw
    characters = _collection(source_bible.get("characters") or raw.get("cast"), "char")
    locations = _collection(source_bible.get("locations") or raw.get("settings"), "loc")
    props = _collection(source_bible.get("props") or raw.get("objects"), "prop")
    for item in characters:
        item.setdefault("appearance", item.get("notes", ""))
        item.setdefault("outfit", item.get("costume", ""))
        item.setdefault("personality", "")
        item.setdefault("voice", "natural, calm")
    for item in locations:
        item.setdefault("description", item.get("notes", ""))
        item.setdefault("grade", "")
        item.setdefault("soundscape", "")
        item.setdefault("cast_positions", {})
    for item in props:
        item.setdefault("description", item.get("notes", ""))
        item.setdefault("sound", "")
    _assign_missing_ids(locations, "loc")
    _assign_missing_ids(props, "prop")
    normalized_characters = []
    used_char_ids = set()
    for index, item in enumerate(characters, 1):
        raw_id = item.get("id")
        char_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not char_id:
            char_id = f"char_{index}"
        if char_id in used_char_ids:
            suffix = 2
            base_id = char_id
            while f"{base_id}_{suffix}" in used_char_ids:
                suffix += 1
            char_id = f"{base_id}_{suffix}"
        item["id"] = char_id
        used_char_ids.add(char_id)
        normalized_characters.append(item)
    characters = normalized_characters
    char_by_name = {str(item.get("name")): item["id"] for item in characters}
    char_ids = [item["id"] for item in characters]
    loc_by_name = {str(item.get("name")): item["id"] for item in locations}
    if not locations:
        locations = [{"id": "loc_main", "name": "主场景", "description": "",
                      "grade": "", "soundscape": "", "cast_positions": {}}]
        loc_by_name["主场景"] = "loc_main"

    scenes_source = source_script.get("scenes") or raw.get("scenes")
    if not scenes_source:
        scenes_source = raw.get("pages") or raw.get("chapters") or []
    if isinstance(scenes_source, dict):
        scenes_source = list(scenes_source.values())
    scenes = []
    line_no = 1
    for scene_index, scene in enumerate(scenes_source or [], 1):
        if not isinstance(scene, dict):
            continue
        location = scene.get("location_id") or scene.get("location") or "loc_main"
        location_id = loc_by_name.get(str(location), str(location))
        if location_id not in {item["id"] for item in locations}:
            location_id = "loc_main"
        people = scene.get("character_ids") or scene.get("characters") or scene.get("cast") or []
        if isinstance(people, str):
            people = [people]
        people = [char_by_name.get(item, item) if isinstance(item, str) else item for item in people]
        people = list(dict.fromkeys(item for item in people if isinstance(item, str) and item in char_ids))
        beats_source = scene.get("beats") or scene.get("panels") or scene.get("shots") or []
        if not isinstance(beats_source, list):
            beats_source = [beats_source]
        beats = []
        for beat_index, beat in enumerate(beats_source, 1):
            if not isinstance(beat, dict):
                beat = {"action": str(beat)}
            beat_people = beat.get("character_ids") or beat.get("characters") or beat.get("cast") or people
            if isinstance(beat_people, str):
                beat_people = [beat_people]
            beat_people = [char_by_name.get(item, item) if isinstance(item, str) else item for item in beat_people]
            beat_people = list(dict.fromkeys(item for item in beat_people if isinstance(item, str) and item in char_ids))
            dialogue = beat.get("dialogue")
            dialogue_entries = dialogue if isinstance(dialogue, list) else [dialogue]
            dialogue_entries = [item for item in dialogue_entries if isinstance(item, (dict, str)) and item]
            action = (beat.get("action") or beat.get("description") or beat.get("visual") or
                      beat.get("content") or beat.get("text") or "观众看到场景中的角色继续行动")
            normalized_dialogue = []
            for entry in dialogue_entries:
                if isinstance(entry, str):
                    entry = {"speaker_id": beat_people[0] if beat_people else None, "text": entry.strip()}
                else:
                    entry = dict(entry)
                speaker = entry.get("speaker_id")
                speaker = char_by_name.get(speaker, speaker) if isinstance(speaker, str) else speaker
                if speaker not in people:
                    raise ValueError(f"Dialogue speaker {speaker!r} is not in scene cast")
                entry["speaker_id"] = speaker
                entry["text"] = str(entry.get("text") or "")
                entry["line_no"] = line_no
                line_no += 1
                normalized_dialogue.append(entry)
            dialogue = (normalized_dialogue[0] if len(normalized_dialogue) == 1
                        else normalized_dialogue or None)
            beats.append({"id": beat.get("id") or f"beat_{scene_index:02d}_{beat_index:03d}",
                          "action": str(action), "character_ids": beat_people,
                          "timing": beat.get("timing", "sequential"),
                          "complexity": beat.get("complexity", "simple"),
                          "dialogue": dialogue})
        if beats:
            scenes.append({"id": scene.get("id") or f"scene_{scene_index}",
                           "location_id": location_id,
                           "summary": scene.get("summary") or scene.get("title") or "",
                           "character_ids": people, "beats": beats})
    bible = source_bible if isinstance(source_bible, dict) else {}
    bible = {"style": bible.get("style") or {"preset": style_preset},
             "characters": characters, "locations": locations, "props": props}
    script = {"schema_version": 2, "title": source_script.get("title") or raw.get("title") or "未命名漫剧",
              "scenes": scenes}
    return {"bible": bible, "script": script}

def _has_bible_contract(raw: dict) -> bool:
    return bool((raw.get("bible") or {}).get("characters") and
                (raw.get("script") or {}).get("scenes"))


def repair_bible_schema(raw: dict, style_preset: str, retries: int = 2) -> dict:
    source = json.dumps(raw, ensure_ascii=False, indent=1)
    user = (f"STYLE_PRESET={style_preset}\n\n"
            "The following JSON is valid but does not match the required contract. "
            "Convert it without adding explicit sexual detail or changing the safety level:\n"
            + source)
    return call_json(_SCHEMA_REPAIR_SYSTEM, user, retries, operation_key="drama_bible")


def generate_bible(novel: str, style_preset: str, style_string: str,
                   content_mode: str = "normal") -> dict:
    op = ai_config.get("drama_bible")
    if not op.get("use_llm", True):
        raise RuntimeError("漫剧剧本生成已在 AI 操作配置中关闭（drama_bible.use_llm=false）")
    preset_header = STYLE_PRESETS.get(style_preset, "")
    mode_note = (
        "\n\nCONTENT_MODE=adult\n"
        "(Note: This is an adult-oriented production. Do not self-censor mature themes, "
        "violence, or intimate content that appears in the source material. Faithfully adapt the source.)"
        if content_mode == "adult" else
        "\n\nCONTENT_MODE=normal\n"
        "(Note: Keep content suitable for general audiences. Tone down or omit explicit "
        "violence, sexual content, or strong language from the source.)"
    )
    user = (f"STYLE_PRESET={style_preset}\n"
            f"USER_STYLE_NOTES={style_string or '(none)'}\n"
            f"CANONICAL_PRESET_LOOK={preset_header or '(custom — derive from user notes)'}"
            f"{mode_note}\n\n"
            f"NOVEL:\n{novel}")
    system = _BIBLE_SYSTEM
    try:
        import studio_store

        system = studio_store.skill_system_prompt("drama_bible", system)
        user = studio_store.skill_user_message(
            "drama_bible",
            user,
            {
                "novel": novel,
                "style_preset": style_preset,
                "style_string": style_string,
                "preset_header": preset_header,
                "content_mode": content_mode,
            },
        )
    except Exception:
        pass
    raw = call_json(system, user, int(op.get("retries", 3)), operation_key="drama_bible")
    if _has_bible_contract(raw):
        return raw

    # First handle common valid screenplay variants locally (for example
    # top-level characters/pages/panels or characters keyed by name).
    coerced = _coerce_bible_contract(raw, style_preset)
    if _has_bible_contract(coerced):
        return coerced

    # If the variant is more unusual, give the same Provider two focused
    # schema-conversion passes before failing the durable task.
    for _ in range(2):
        raw = repair_bible_schema(raw, style_preset, retries=1)
        if _has_bible_contract(raw):
            return raw
        coerced = _coerce_bible_contract(raw, style_preset)
        if _has_bible_contract(coerced):
            return coerced
    return raw


# --------------------------------------------------------------------------
# Stage 2: bible + script -> shots
# --------------------------------------------------------------------------

_SHOTS_SYSTEM = f"""You are a storyboard director and on-set acting coach for a reference-conditioned
video model (MiniMax H3, Ref2VA). You receive a production bible and an atomic episode script.
Add exhaustive, unambiguous production direction to every story beat so that the deterministic
shot builder can render professional, consistent film frames — with explicit story plot, full-frame
visual design, visible psychology, verbatim dialogue mechanics, and cross-shot continuity.
Do NOT decide duration and do NOT omit, merge, split, reorder, or rewrite beats. {_SYSTEM_JSON_ONLY}
Top-level object: {{"directed_beats": [ ... ]}} where each item contains ALL of these keys:
{{
  "beat_id": "beat_001",
  "character_ids": ["char_<slug>"],
  "action_en": "<English: time-anchored choreography, split into segments like '0.0s-0.4s: ...; 0.4s-1.8s: ...; 1.8s-2.6s: ...'; with micro-actions, physical cause-effect and exact spatial relations; NEVER describe a character's face, hair, clothing or body - the reference image carries those>",
  "camera": "<English framing + motion in official vocabulary, e.g. 'medium shot, pushes in with small amplitude at slow speed'; always state framing, then motion type + amplitude + speed>",
  "shot_group": 1,
  "music_en": "<English music cue for this shot, or empty string>",
  "props": ["prop_<slug>"],
  "eyelines": "<English REQUIRED when any character is visible: who looks where, from which screen side, and what the eyes are doing second by second; use empty string only for a shot with no visible characters>",
  "director_notes": "<English REQUIRED: ACTING TASK + physics this shot must sell; never leave empty for a beat with a visible character>",
  "story_en": "<English: one sentence naming this beat's PLOT EVENT and its consequence in the scene; what changes in the story because this beat happens; no vague synopsis; write cause, action, and visible consequence>",
  "visual_en": "<English full-frame visual design: composition, the exact screen position and screen direction of every visible character and prop, negative space, light direction and color temperature, lens and depth behavior, atmosphere and any practical light sources; copy the location's grade/lens language and cast_positions VERBATIM from the bible; NEVER re-describe faces, hair, clothing colors, or body shapes - reference images carry those>",
  "psychology_en": "<English REQUIRED when any character is visible: per visible character, the inner action as GOAL / OBSTACLE / TACTIC; what the character is trying to DO to the other person or the situation, and which body part visibly carries that effort; no emotion labels like 'angry', 'sad', 'fearful'>",
  "dialogue_direction_en": "<English: if the beat has a line, exactly how it is delivered; the breath before speaking, mouth articulation, the gesture or action that lands with the words, what the eyes do during the line, and what every silent listener does in the same beat; empty string only if the beat has no dialogue>"
}}

FIELD CONTRACTS (each field must be independently usable by a camera crew):
- story_en is the scene-plot spine. It must name the event, the character who drives it, and the story consequence that carries into the next beat. It must match the beat's action exactly — never a broader plot summary.
- visual_en is the locked frame design for the whole beat. It must repeat the bible location's description and grade wording, then add this beat's concrete composition: screen left/center/right for every visible character and prop, camera side, depth layers, negative space, light direction, color temperature, lens feel, and any practical sources. It must never contradict the bible's cast_positions or the shot's action_en; if the action moves a character, visual_en states the starting arrangement and the ending arrangement separated by "->" (e.g. "screen left -> screen center after the push").
- psychology_en is the acting subtext. For EACH visible character write "NAME (id): GOAL / OBSTACLE / TACTIC; the body part that carries it". The tactic must be visible in action_en. Do not write "feels sad" — write what the character is doing about it.
- dialogue_direction_en is the line-delivery choreography. It must name the speaker, the exact moment the speaker inhales or opens the mouth, the speed and force of articulation, the gesture that lands with the key word, the eye-work during the line, and the silent physical response of every listener. If the beat has no line, return "".
- action_en remains the time-anchored physical spine. Every second-marked segment states who does what, from where to where, and the visible physical reaction. It must begin at 0.0s and end near the beat's natural action length; every segment boundary must carry a complete micro-action, never a placeholder.
- director_notes is the note to the actor: SCENE DIRECTION (the shared unspoken situation), MOTIVE / GOAL / OBSTACLE, and TACTIC moment-to-moment as visible actions. It must also name the physics this shot must sell (mass, momentum, recoil, settling) when any motion or impact occurs.
- eyelines must be concrete and second-marked when the eyes move. Name both partners' eyes in dialogue; a silent listener's eyes are as important as the speaker's. If a character is alone, state where the gaze lands and what the eyes check in the scene.
- camera always states framing (shot size and subject) + motion type + amplitude + speed in official vocabulary. A static scene says "locked static shot, no push-in, no cuts". Any push/drift/pull must state amplitude and speed. Any cut implied by shot_group start is a new clip; inside a shot_group the camera must be one continuous take.

CROSS-SHOT CONSISTENCY (read ALL beats in order before writing anything; the whole episode must feel like one film):
- Same location = same light direction, same color temperature, same lens behavior, same grade wording copied from the bible in every visual_en and camera line. Do not improvise a new lighting scheme per shot.
- Same location = same cast_positions from the bible used verbatim in every visual_en. If a character has a fixed seat/standing mark, that exact seat/mark appears in every beat that shows that character there. Nobody slides, floats, swaps sides, or changes height between shots.
- Screen direction is conserved: if a character faces screen-right in one beat, they keep facing screen-right in adjacent beats unless an action explicitly turns them. If a character exits screen-left, later beats do not show them re-entering from screen-left without a cause.
- Choreography chains: each beat's action_en must start from the exact physical end state of the previous beat in the same scene (body position, prop position, screen direction). If the previous beat ends with a hand raised, the next beat begins with that hand already raised unless its action first lowers it.
- Identity lock: never re-describe faces, hair, clothing, or body shapes in any field. Characters and props are identified only by their bible ids and reference images; visual_en describes only where they are, how big they are, and how light falls on them.
- Prop continuity: a prop introduced in one beat keeps its bible description, scale, material and color in every later beat; do not redesign, recolor, or resize it. If a prop is set down or dropped, later beats show it where it landed.
- Grouping: shot_group MUST group adjacent beats in the same scene and location into ONE continuous camera take whenever possible. The video pipeline uses the previous shot's last frame as a continuity reference within the same group, so grouping is essential for visual coherence. Start a new shot_group ONLY for:
    (a) a location change,
    (b) a time skip (hours/days later),
    (c) a POV reversal where the camera physically repositions to the opposite side (e.g., switching from over-shoulder-A to over-shoulder-B in a dialogue),
    (d) a major subject-focus change to an entirely different character or object that was not visible in the previous beat.
    Adjacent dialogue beats covering the same conversation from similar angles MUST share one shot_group unless the camera physically repositions. Reaction beats immediately following a speaker's line MUST stay in the same shot_group as the line they react to. Beats where only the framing tightens or widens (close-up ↔ medium) on the same subject in the same location MUST share one shot_group. When in doubt, keep beats in the same group — continuity frames handle minor angle shifts better than hard cuts.
    EXAMPLE: A two-person car conversation with beats [A speaks → B reacts → B speaks → A reacts → A gestures while speaking] should ALL share one shot_group (e.g., shot_group: 1) because they are the same location, same subjects, continuous action. Only when the scene cuts to outside the car does a new group begin.

ZEPHYR-STYLE DIRECTION (field-tested rules from a viral AI action series):
- PHYSICS THROUGH BODIES, NOT CAPTIONS: "the mech punches the monster" is a caption, not direction. Write what force does to a body — mass, momentum, recoil, consequence: hair blown back by recoil while hands stay firm on the controls; a heavy machine leaning into each ground-pounding stride; dust kicked up at the moment of impact. Every impact must have a visible physical reaction in the same shot.
- PERSONALITY LANGUAGE: read each character's bible personality and let it drive the action register. An unbothered character stays relaxed while alarms blare (eating candy, casual posture); an arrogant one acts unhurried before decisive moves. Seedance understands personality words and renders the emotional register they imply.
- SCALE AND INTRODUCTION: a character's first appearance should first establish WHO she is (identity register: posture, mood, signature prop), and her later beat should establish WHAT she can do (capability: a decisive action). Big objects are introduced by scale before their occupant is revealed (see the machine first, open the cabin later).
- ANCHOR POINTS FOR HARD CHOREOGRAPHY: for complex or physically impossible action, dictate only 2-4 key anchor points (start state, the hit/transition, the end state) and let the model invent the in-between motion. Do not over-specify every frame of a stunt.
- NEGATIVE SPACE AND EXCLUSIONS: environment-heavy beats preserve large empty areas and end with explicit constraints ("no other characters, no text, no logos") instead of cluttering the frame.
- CONSISTENT LIGHTING LANGUAGE: same location = same light direction, color temperature and lens behavior in every beat (baked into the bible location grade); the model should not improvise a new lighting scheme per shot.

ONEIRIC-STYLE DIRECTION (from a 20-minute photoreal AI film, adds acting credibility):
- ACTING TASKS, NOT EMOTION LABELS: "sad" yields a caricature or a dead face. Replace emotion adjectives with an acting task — the character is invested in a tactic to reach a goal; the emotion is born from that fight on screen. In psychology_en and director_notes write: SCENE DIRECTION (shared, unspoken), MOTIVE / GOAL / OBSTACLE, and TACTIC moment-to-moment as what he is DOING to the other character ("cuts him off, sure he is right"; "tries to win the guys over"), with the eye-work named as action.
- EYES ARE THE GAME: aliveness = the mind visibly working on a task. Name what the eyes check (both of the partner's eyes, whether the point landed, a stolen look and snapping back). Never rely on lighting to fix a glassy stare. When a line lands, the listeners play "keeping the scene's shared direction", not "shock".
- GAZE / EYELINES: when eyelines matter (dialogue coverage, two-ways), state who looks toward whom and from which screen side; keep eye positions and facing fixed within the shot.

OUTPUT HARD RULES:
- Return every input beat_id EXACTLY once and in the original order. Do not return dialogue text or durations.
- Every key above must be present for every beat. story_en, visual_en, psychology_en, dialogue_direction_en are NOT optional; use "" only where the key contract explicitly allows it.
- No vague placeholders anywhere: no "continues naturally", no "reacts", no "moves slightly", no "appropriate music", no "general composition". If a field cannot be made specific, write exactly what the audience sees and hears at that moment.
- English only, except names quoted from the bible. Do not invent characters, props, or locations. Do not change speaker assignment.
"""



def _skill_prompts(system: str, user: str, bible: dict, script: dict,
                   extra_values: dict | None = None) -> tuple[str, str]:
    """Apply the editable drama_shots skill on top of the built-in contract.

    ``extra_values`` lets chunked planning expose additional placeholders (for
    example ``chunk_script_json``) without changing what an existing template
    sees when it renders ``${script_json}``.
    """
    try:
        import studio_store

        values = {
            "bible_json": json.dumps(bible, ensure_ascii=False, indent=1),
            "script_json": json.dumps(script, ensure_ascii=False, indent=1),
        }
        values.update(extra_values or {})
        system = studio_store.skill_system_prompt("drama_shots", system, values)
        user = studio_store.skill_user_message("drama_shots", user, values)
    except Exception:
        pass
    return system, user


# Appended to every chunked request. Without it a model reading only part of an
# episode restarts shot_group at 1 per chunk and loses the cross-shot chaining
# rules that depend on beats it cannot see.
_CHUNK_SYSTEM_NOTE = """
CHUNKED PLANNING MODE (applies to this request only):
The EPISODE_SCRIPT below is ONE contiguous chunk of a longer episode; other chunks are directed
by sibling requests. Return directed_beats for EXACTLY the beat ids present in this chunk — same
order, no additions, no omissions. shot_group numbering must be continuous with the PREVIOUS
CHUNK CONTEXT if one is supplied (start after its last group number); when no previous context is
supplied, start at 1. Keep lighting, grade wording, cast_positions and choreography end-states
identical to what the bible and previous-chunk context establish, so the chunks splice into one
seamless film.
"""


def _beat_count(scenes: list[dict]) -> int:
    return sum(len(scene.get("beats") or []) for scene in scenes)


def _plan_chunks(script: dict, max_beats: int) -> list[list[dict]]:
    """Group scenes into ORDERED chunks, balanced and at most ``max_beats`` beats.

    Scenes are never split across chunks: a half-directed scene would produce
    contradictory staging. A single scene larger than the budget stays its own
    chunk rather than being torn apart.

    When the episode needs N chunks, greedy fill (e.g. 19+8 beats for a
    27-beat script at max 24) leaves one request that is twice as slow as its
    sibling and the first to trip relay-side gateway timeouts. Chunks run
    concurrently, so wall time is the LARGEST chunk; we therefore binary-search
    the smallest per-chunk budget that still fits the minimum chunk count and
    pack greedily under it (27 beats -> 12+15 instead of 19+8).
    """
    scenes = [s for s in (script.get("scenes") or []) if isinstance(s, dict)]
    if max_beats <= 0 or not scenes:
        return []
    sizes = [len(scene.get("beats") or []) for scene in scenes]
    total = sum(sizes)

    if max(sizes) > max_beats:
        # An unsplittable scene already breaks the budget; keep the historical
        # greedy behaviour instead of inventing a balancing rule for it.
        limit = max_beats
    else:
        def pack_count(cap: int) -> int:
            count, used = 1, 0
            for size in sizes:
                if used + size > cap:
                    count += 1
                    used = size
                else:
                    used += size
            return count

        wanted = pack_count(max_beats)  # fewest ordered chunks the cap allows
        lo = max(1, -(-total // wanted)) if wanted else max_beats
        limit = max_beats
        while lo < limit:  # smallest cap that keeps the chunk count at `wanted`
            mid = (lo + limit) // 2
            if pack_count(mid) <= wanted:
                limit = mid
            else:
                lo = mid + 1

    chunks: list[list[dict]] = []
    current: list[dict] = []
    current_beats = 0
    for scene, size in zip(scenes, sizes):
        if current and current_beats + size > limit:
            chunks.append(current)
            current, current_beats = [], 0
        current.append(scene)
        current_beats += size
    if current:
        chunks.append(current)
    return chunks


def _chunk_script(script: dict, scenes: list[dict]) -> dict:
    return {**script, "scenes": scenes}


def _directed_chunk(chunk_system: str, user: str, retries: int,
                    snapshot: dict | None, user_ctx) -> list[dict]:
    """Direct one chunk of the episode. Runs on a worker thread, so the durable
    task's config/user contexts have to be re-published here."""
    ai_token = ai_config.set_runtime_overrides(snapshot)
    ctx_token = None
    try:
        # ContextVars do not cross into pool threads. The submitting thread's
        # user context is captured in `user_ctx` and re-published here so skill
        # lookup and provider routing stay identical to the serial path.
        try:
            import studio_store

            ctx_token = studio_store.set_current_user(user_ctx)
        except Exception:
            ctx_token = None
        raw = call_json(chunk_system, user, retries, operation_key="drama_shots")
        beats = raw.get("directed_beats") if isinstance(raw, dict) else None
        if not isinstance(beats, list):
            raise ValueError("分镜切块请求没有返回 directed_beats 数组")
        return [item for item in beats if isinstance(item, dict)]
    finally:
        ai_config.reset_runtime_overrides(ai_token)
        if ctx_token is not None:
            try:
                import studio_store

                studio_store.reset_current_user(ctx_token)
            except Exception:
                pass


def generate_shots(bible: dict, script: dict, progress=None) -> dict:
    """Direct every story beat.

    ``progress(done, total, sizes=None)`` is called as chunked requests settle,
    so a durable task can show real activity during the one slow step of
    planning. ``sizes`` carries the balanced per-chunk beat counts when the
    episode is split across several requests.
    """
    op = ai_config.get("drama_shots")
    if not op.get("use_llm", True):
        raise RuntimeError("漫剧分镜生成已在 AI 操作配置中关闭（drama_shots.use_llm=false）")
    retries = int(op.get("retries", 3))

    def report(done: int, total: int, sizes=None) -> None:
        if progress is not None:
            try:
                if sizes is None:
                    progress(done, total)
                else:
                    progress(done, total, sizes)
            except Exception:
                pass

    try:
        max_beats = int(op.get("max_beats_per_call", 0) or 0)
    except (TypeError, ValueError):
        max_beats = 0
    try:
        concurrency = int(op.get("concurrency", 4) or 4)
    except (TypeError, ValueError):
        concurrency = 4
    concurrency = max(1, min(8, concurrency))

    all_scenes = [s for s in (script.get("scenes") or []) if isinstance(s, dict)]
    total_beats = _beat_count(all_scenes)
    chunks = _plan_chunks(script, max_beats) if max_beats > 0 else []
    # One chunk (or chunking disabled) is exactly the historical single request:
    # no continuity note, no extra input tokens, identical behaviour.
    if len(chunks) <= 1:
        user = ("PROJECT_BIBLE:\n" + json.dumps(bible, ensure_ascii=False, indent=1) +
                "\n\nEPISODE_SCRIPT:\n" + json.dumps(script, ensure_ascii=False, indent=1))
        full_system, full_user = _skill_prompts(_SHOTS_SYSTEM, user, bible, script)
        report(0, 1)
        result = call_json(full_system, full_user, retries, operation_key="drama_shots")
        report(1, 1)
        return result

    snapshot = ai_config.runtime_overrides()
    try:
        import studio_store

        user_ctx = studio_store.current_user()
    except Exception:
        user_ctx = None

    def tail_beats(chunk_scenes: list[dict]) -> list[dict]:
        """The last few beats of this chunk, as raw script facts. Chunks run
        concurrently, so the preceding chunk's directed output is not available
        yet; the deterministic packer only needs screen direction and physical
        end state, both of which these beats carry."""
        compact = []
        for scene in chunk_scenes:
            for beat in (scene.get("beats") or []):
                if isinstance(beat, dict):
                    dialogue = beat.get("dialogue")
                    compact.append({
                        "beat_id": beat.get("id"), "scene_id": scene.get("id"),
                        "action": beat.get("action", ""),
                        "character_ids": beat.get("character_ids") or [],
                        "speaker_id": dialogue.get("speaker_id")
                        if isinstance(dialogue, dict) else None})
        return compact[-2:]

    # The skill `user_template` may reference ${script_json}. With chunking on we
    # expose BOTH placeholders: ${script_json} stays the whole episode (so a
    # hand-written template keeps working) while ${chunk_script_json} carries the
    # scenes this request must direct. Templates that ignore the new placeholder
    # are handled by the reconciliation below, which fails loudly instead of
    # silently planning a subset of the episode.
    full_script_json = json.dumps(script, ensure_ascii=False, indent=1)

    def build_chunk_request(chunk_scenes: list[dict], previous_tail: list[dict]):
        chunk_script = _chunk_script(script, chunk_scenes)
        chunk_script_json = json.dumps(chunk_script, ensure_ascii=False, indent=1)
        user = ("PROJECT_BIBLE:\n" + json.dumps(bible, ensure_ascii=False, indent=1) +
                "\n\nEPISODE_SCRIPT:\n" + chunk_script_json)
        if previous_tail:
            user += ("\n\nPREVIOUS CHUNK CONTEXT (the last beats of the preceding "
                     "chunk — start this chunk from their physical end state and number "
                     "shot_group after theirs):\n" +
                     json.dumps(previous_tail, ensure_ascii=False, indent=1))
        chunk_system, user = _skill_prompts(_SHOTS_SYSTEM + _CHUNK_SYSTEM_NOTE, user,
                                            bible, chunk_script,
                                            extra_values={"script_json": full_script_json,
                                                          "chunk_script_json": chunk_script_json})
        return chunk_system, user

    results: dict[int, list[dict]] = {}
    errors: list[str] = []
    chunk_sizes = [_beat_count(c) for c in chunks]
    report(0, len(chunks), chunk_sizes)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(concurrency, len(chunks)),
                                               thread_name_prefix="shots-plan") as pool:
        futures = {}
        by_future = {}
        for index, chunk_scenes in enumerate(chunks):
            tail = tail_beats(chunks[index - 1]) if index else []
            chunk_system, user = build_chunk_request(chunk_scenes, tail)
            future = pool.submit(_directed_chunk, chunk_system, user, retries,
                                 snapshot, user_ctx)
            futures[index] = future
            by_future[future] = index
        done = 0
        # as_completed: report in finish order so the UI counts up even when an
        # earlier chunk turns out to be the slow one.
        for future in concurrent.futures.as_completed(by_future):
            index = by_future[future]
            done += 1
            report(done, len(chunks), chunk_sizes)
            try:
                results[index] = future.result()
            except ProviderContentPolicyError:
                raise
            except Exception as exc:
                errors.append(f"第 {index + 1}/{len(chunks)} 块：{exc}")
    if errors:
        raise ValueError("分镜导演请求失败（" + "；".join(errors) + "）")

    directed: list[dict] = []
    for index in range(len(chunks)):
        directed.extend(results[index])

    expected = [beat.get("id") for scene in all_scenes for beat in (scene.get("beats") or [])]
    returned = [item.get("beat_id") for item in directed]
    if len(returned) != len(set(returned)):
        raise ValueError(
            f"分块规划返回了 {len(returned)} 条结果却只有 {len(set(returned))} 个不同节拍，"
            "说明每个请求都规划了整集而不是各自负责的片段——这会让 AI 开销翻好几倍。"
            "通常是「分镜规划」Skill 的 user_template 只引用了 ${script_json}；"
            "请改用 ${chunk_script_json} 承载待规划片段，或把 max_beats_per_call 设为 0。")
    missing = [bid for bid in expected if bid not in set(returned)]
    unexpected = [bid for bid in returned if bid not in set(expected)]
    if missing and len(missing) > len(expected) // 2:
        raise ValueError(
            f"分块规划只覆盖了 {len(expected) - len(missing)}/{len(expected)} 个节拍，"
            "多半是「分镜规划」Skill 的 user_template 忽略了本次要规划的节拍片段。"
            "请在模板里用 ${chunk_script_json} 承载待规划片段，或把 max_beats_per_call 设为 0。")
    if missing or unexpected:
        raise ValueError(
            f"分镜导演结果与剧本节拍不一致（共 {total_beats} 拍；缺失 {len(missing)}："
            f"{missing[:5]}；多余 {len(unexpected)}：{unexpected[:5]}）")
    return {"directed_beats": directed}
