import copy
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import drama


class DramaTimingTests(unittest.TestCase):
    def test_generation_profile_separates_fast_debug_from_final(self):
        draft_resolution, draft_steps = drama._generation_profile(
            {"resolution": [864, 480], "steps": 15}, "draft")
        self.assertEqual(draft_resolution, [576, 320])
        self.assertEqual(draft_steps, 8)

        final_resolution, final_steps = drama._generation_profile(
            {"resolution": [1152, 640], "steps": 22}, "final")
        self.assertEqual(final_resolution, [1152, 640])
        self.assertEqual(final_steps, 22)

    def test_generation_profile_preserves_vertical_aspect_ratio(self):
        resolution, steps = drama._generation_profile(
            {"resolution": [640, 1152], "steps": 12}, "draft")
        self.assertEqual(resolution, [320, 576])
        self.assertEqual(steps, 8)

    def test_long_dialogue_split_is_lossless_and_fits(self):
        text = ("所以说你还小嘛，你不懂。等你将来自己有孩子你就明白了，"
                "生孩子就像是把自己的一半给了这个小孩一样。你好像能感觉到他在哪里，"
                "就跟心灵感应似的。你肯定会经常关心他想着他，好像就是天然的，根本不为什么。")
        parts = drama.split_dialogue_text(text, 11.2, 3.2)
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(drama.estimate_speech_seconds(p, 3.2) <= 11.2 for p in parts))

    def test_legacy_script_becomes_ordered_atomic_beats(self):
        script = {
            "title": "测试",
            "scenes": [{
                "id": "scene_1", "location_id": "loc_a", "summary": "甲走进房间。",
                "character_ids": ["char_a"],
                "dialogue": [
                    {"line_no": 8, "speaker_id": "char_a", "text": "第一句。"},
                    {"line_no": 9, "speaker_id": "char_a", "text": "第二句。"},
                ],
            }],
        }
        normalized = drama.normalize_script(copy.deepcopy(script))
        beats = normalized["scenes"][0]["beats"]
        self.assertEqual(normalized["schema_version"], 2)
        self.assertEqual([b["id"] for b in beats], ["beat_0001", "beat_0002"])
        self.assertEqual([b["dialogue"]["line_no"] for b in beats], [1, 2])
        self.assertEqual([b["dialogue"]["text"] for b in beats], ["第一句。", "第二句。"])

    def test_overloaded_legacy_shot_is_repaired_without_tail_dump(self):
        lines = [{"line_no": i + 1, "speaker_id": "char_a",
                  "text": f"第{i + 1}句短对白。"} for i in range(69)]
        shot = {
            "id": "shot_001", "scene_id": "scene_1", "location_id": "loc_a",
            "character_ids": ["char_a"], "action": "角色持续交谈。",
            "action_en": "The character continues the conversation.",
            "camera": "medium shot, locked static shot, no cuts",
            "duration": 10, "dialogue": lines, "music_en": "",
        }
        repaired, _ = drama._repair_existing_shot(shot, 3.2, 2)
        self.assertGreater(len(repaired), 8)
        self.assertEqual(
            "".join(l["text"] for s in repaired for l in s["dialogue"]),
            "".join(l["text"] for l in lines),
        )
        self.assertTrue(all(s["duration"] <= drama.MAX_SHOT_SECONDS for s in repaired))
        self.assertTrue(all(s["capacity"]["status"] == "safe" for s in repaired))
        self.assertTrue(all(len(s["dialogue"]) <= drama.MAX_DIALOGUE_SEGMENTS
                            for s in repaired))
        self.assertLessEqual(len(repaired[-1]["dialogue"]), 2)

    def test_packer_respects_scene_and_capacity_boundaries(self):
        base = {
            "location_id": "loc_a", "shot_group": "g1", "character_ids": ["char_a"],
            "action": "人物点头。", "action_en": "The character nods once.",
            "camera": "medium shot, pushes in with small amplitude at slow speed",
            "music_en": "", "timing": "concurrent", "complexity": "reaction",
            "warnings": [],
        }
        units = []
        for i in range(4):
            unit = dict(base, scene_id="scene_1", beat_id=f"beat_{i}")
            unit["dialogue"] = {"line_no": i + 1, "speaker_id": "char_a",
                                "text": "这是一句需要完整呈现的对白。"}
            units.append(unit)
        units.append(dict(base, scene_id="scene_2", beat_id="beat_5", dialogue=None))
        shots = drama._pack_units(units, 3.2)
        self.assertGreaterEqual(len(shots), 3)
        self.assertTrue(all(len(s["dialogue"]) <= 2 for s in shots))
        self.assertTrue(all(s["capacity"]["required"] <= 15 for s in shots))
        self.assertNotEqual(shots[-2]["scene_id"], shots[-1]["scene_id"])

    def test_ref_prompt_uses_timeline_and_stable_speaker_id(self):
        bible = {
            "style": {"preset": "2d_comic", "header": "2D animated cinematic style."},
            "characters": [{"id": "char_a", "name": "小雨", "voice": "quiet natural"}],
            "locations": [{"id": "loc_a", "name": "便利店",
                           "description": "A compact convenience store.",
                           "soundscape": "Soft refrigerator hum."}],
        }
        unit = {
            "scene_id": "scene_1", "location_id": "loc_a", "beat_id": "beat_1",
            "shot_group": "g1", "character_ids": ["char_a"], "action": "小雨抬头。",
            "action_en": "Xiaoyu raises her gaze.",
            "camera": "medium shot, pushes in with small amplitude at slow speed",
            "music_en": "", "timing": "concurrent", "complexity": "simple",
            "dialogue": {"line_no": 1, "speaker_id": "char_a", "text": "我知道了。"},
            "warnings": [],
        }
        shot = drama._build_shot([unit], "shot_001", 0, 3.2)
        prompt, _ = drama.build_shot_prompt(bible, shot, None)
        for field in ("subject_definitions:", "summary:", "retention_analysis:",
                      "detailed_description:", "overall_soundscape:",
                      "non_diegetic_music:"):
            self.assertIn(field, prompt)
        self.assertIn("小雨 (S1)", prompt)
        self.assertIn("<d>[Chinese] 我知道了。</d>", prompt)
        self.assertRegex(prompt, r"\d+\.\d\ds-\d+\.\d\ds: DIALOGUE")

    def test_car_seating_keeps_driver_and_moves_passenger(self):
        bible = {
            "characters": [
                {"id": "char_father", "name": "老爹",
                 "aliases": ["the father", "father", "man"]},
                {"id": "char_chu", "name": "楚子航",
                 "aliases": ["the boy", "boy", "Chu"]},
                {"id": "char_shadow", "name": "黑影们",
                 "aliases": ["shadow", "shadows", "silhouette"]},
            ],
            "locations": [{
                "id": "loc_car", "name": "车内",
                "description": "Inside a cabin with front seats.",
                "cast_positions": {
                    "char_father": "DRIVER in the left front seat, both hands on the wheel",
                    "char_chu": "PASSENGER on the right side (RIGHT REAR in the opening, "
                               "RIGHT FRONT after he is pulled forward), never at the wheel",
                    "char_shadow": "OUTSIDE the glass, never inside the cabin",
                },
            }],
        }
        shots = [
            {"id": "shot_001", "index": 0, "location_id": "loc_car",
             "character_ids": ["char_chu", "char_father"], "action_en": ""},
            {"id": "shot_005", "index": 1, "location_id": "loc_car",
             "character_ids": ["char_chu", "char_father"],
             "action_en": "the father hauls the boy into the front passenger seat."},
            {"id": "shot_043", "index": 2, "location_id": "loc_car",
             "character_ids": ["char_chu"],
             "action_en": "the boy shakes in the driver's seat."},
        ]
        drama._repair_shot_seating(bible, {}, shots)
        self.assertEqual(shots[0]["seating"],
                         {"char_chu": "rear", "char_father": "driver"})
        self.assertEqual(shots[1]["seating"],
                         {"char_chu": "front", "char_father": "driver"})
        self.assertEqual(shots[2]["seating"], {"char_chu": "driver"})

    def test_plan_shots_uses_all_beats_and_backend_duration(self):
        bible = {
            "style": {"preset": "2d_comic", "header": "2D animated cinematic style."},
            "characters": [{"id": "char_a", "name": "甲", "voice": "natural",
                            "asset": {"file": None}}],
            "locations": [{"id": "loc_a", "name": "房间", "description": "A room.",
                           "soundscape": "Quiet room tone.", "asset": {"file": None}}],
        }
        script = {
            "schema_version": 2, "title": "测试", "scenes": [{
                "id": "scene_1", "location_id": "loc_a", "summary": "甲连续说明情况。",
                "character_ids": ["char_a"],
                "beats": [
                    {"id": "beat_0001", "action": "甲抬头。", "character_ids": ["char_a"],
                     "timing": "concurrent", "complexity": "simple",
                     "dialogue": {"line_no": 1, "speaker_id": "char_a",
                                  "text": "这是一段会被准确估算的对白。"}},
                    {"id": "beat_0002", "action": "甲走到窗边。", "character_ids": ["char_a"],
                     "timing": "sequential", "complexity": "movement", "dialogue": None},
                ],
            }],
        }
        directed = {"directed_beats": [
            {"beat_id": "beat_0001", "character_ids": ["char_a"],
             "action_en": "A raises their gaze.",
             "camera": "medium shot, pushes in with small amplitude at slow speed",
             "shot_group": 1, "music_en": ""},
            {"beat_id": "beat_0002", "character_ids": ["char_a"],
             "action_en": "A walks to the window.",
             "camera": "medium shot, pushes in with small amplitude at slow speed",
             "shot_group": 1, "music_en": ""},
        ]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(drama, "PROJECTS", tmp):
            meta = drama.create_project("测试", "2d_comic", "", speech_cps=3.2)
            pid = meta["id"]
            drama._save_bible(pid, bible)
            drama._write_json(os.path.join(drama.project_dir(pid), "script.json"), script)
            with mock.patch.object(drama.dllm, "generate_shots", return_value=directed):
                shots = drama.plan_shots(pid)["shots"]
        self.assertEqual([bid for s in shots for bid in s["beat_ids"]],
                         ["beat_0001", "beat_0002"])
        self.assertTrue(all(s["capacity"]["status"] == "safe" for s in shots))
        self.assertTrue(all(4 <= s["duration"] <= 15 for s in shots))
        self.assertNotIn("duration", directed["directed_beats"][0])

    def test_srt_scales_timeline_to_actual_duration(self):
        shot = {
            "duration": 10.0, "effective_duration": 10.125, "actual_duration": 12.0,
            "dialogue": [{"line_no": 1, "text": "第一句。"},
                         {"line_no": 2, "text": "第二句。"}],
            "timeline": [{"type": "dialogue", "start": 0.5, "end": 2.5},
                         {"type": "dialogue", "start": 3.0, "end": 5.0}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out.srt")
            drama._write_srt("ignored", [shot], path)
            with open(path, encoding="utf-8") as f:
                srt = f.read()
        self.assertIn("第一句。", srt)
        self.assertIn("第二句。", srt)
        self.assertIn("00:00:00,593", srt)

    def test_packer_stamps_duration_limit_vs_scene_change(self):
        base = {
            "location_id": "loc_a", "shot_group": "scene_1:1",
            "character_ids": ["char_a"], "action": "人物点头。",
            "action_en": "The character nods once.",
            "camera": "medium shot, locked static shot, no cuts",
            "music_en": "", "timing": "concurrent", "complexity": "simple",
            "warnings": [],
        }
        units = []
        for i in range(6):
            unit = dict(base, scene_id="scene_1", beat_id=f"beat_{i}")
            unit["dialogue"] = {"line_no": i + 1, "speaker_id": "char_a",
                                "text": "这是一句需要完整呈现的对白。"}
            units.append(unit)
        units.append(dict(base, scene_id="scene_2", shot_group="scene_2:1",
                          beat_id="beat_6", dialogue=None))
        shots = drama._pack_units(units, 3.2)
        self.assertEqual(shots[0]["split_reason"], "start")
        self.assertTrue(all(s["split_reason"] == "duration_limit"
                            for s in shots[1:-1]))
        self.assertEqual(shots[-1]["split_reason"], "scene_change")
        self.assertTrue(all(s.get("shot_group") for s in shots))

    def test_i2v_continuation_prompt_matches_official_contract(self):
        from h3_capabilities import validate_prompt
        bible = {
            "style": {"preset": "2d_comic", "header": "2D animated cinematic style."},
            "characters": [{"id": "char_a", "name": "甲", "voice": "natural"}],
            "locations": [{"id": "loc_a", "name": "房间",
                           "description": "A room.", "soundscape": "Quiet room tone."}],
        }
        unit = {
            "scene_id": "scene_1", "location_id": "loc_a", "beat_id": "beat_1",
            "shot_group": "scene_1:1", "character_ids": ["char_a"],
            "action": "甲说话。", "action_en": "A speaks.",
            "camera": "medium shot, locked static shot, no cuts",
            "music_en": "", "timing": "concurrent", "complexity": "simple",
            "dialogue": {"line_no": 1, "speaker_id": "char_a", "text": "你好。"},
            "warnings": [],
        }
        shot = drama._build_shot([unit], "shot_002", 1, 3.2,
                                 split_reason="duration_limit")
        prompt = drama.build_shot_prompt_i2v(bible, shot)
        self.assertTrue(prompt.startswith("For the target video, at 0.00 seconds"))
        self.assertIn("integrated_multimodal_description:", prompt)
        self.assertIn("overall_soundscape:", prompt)
        self.assertIn("non_diegetic_music:", prompt)
        self.assertIn("<Picture 1>", prompt)
        self.assertNotIn("<Picture 2>", prompt)
        validation = validate_prompt(prompt, mode="i2v", duration=shot["duration"],
                                     ref_images=1)
        self.assertTrue(validation["valid"], validation["errors"])

    def test_adaptive_tail_resets_after_two_direct_generations(self):
        base = {"scene_id": "scene_1", "location_id": "loc_a",
                "camera": "medium shot", "last_frame": "last_frame.png"}
        self.assertEqual(
            drama._continuity_boundary_mode({**base, "continuity_depth": 0}, base),
            "direct")
        self.assertEqual(
            drama._continuity_boundary_mode({**base, "continuity_depth": 1}, base),
            "direct")
        self.assertEqual(
            drama._continuity_boundary_mode({**base, "continuity_depth": 2}, base),
            "reframe")

    def test_adaptive_tail_reframes_camera_change_and_resets_scene(self):
        prev = {"scene_id": "scene_1", "location_id": "loc_a",
                "camera": "close-up", "last_frame": "last_frame.png"}
        medium = {**prev, "camera": "medium shot"}
        other_scene = {**medium, "scene_id": "scene_2"}
        self.assertEqual(drama._continuity_boundary_mode(prev, medium), "reframe")
        self.assertEqual(drama._continuity_boundary_mode(prev, other_scene), "independent")

    def test_adaptive_tail_reframes_when_cast_changes(self):
        prev = {"scene_id": "scene_1", "location_id": "loc_a",
                "camera": "medium shot", "last_frame": "last_frame.png",
                "character_ids": ["char_man"], "props": []}
        shot = {**prev, "character_ids": ["char_woman"]}
        self.assertEqual(drama._continuity_boundary_mode(prev, shot), "reframe")
        # Coverage changes are not physical exits: they require a bridge anchor,
        # not a new independent world.
        self.assertFalse(drama._continuity_identity_boundary(prev, shot))
        self.assertFalse(drama._can_reuse_previous_tail(prev, shot))

    def test_adaptive_tail_reuse_requires_same_identity_contract(self):
        prev = {"scene_id": "scene_1", "location_id": "loc_a",
                "camera": "medium shot", "last_frame": "last_frame.png",
                "character_ids": ["char_driver", "char_woman"],
                "props": []}
        same = {**prev, "continuity_depth": 0}
        changed_prop = {**prev, "props": ["prop_phone"]}
        changed_scene = {**prev, "scene_id": "scene_2"}
        self.assertTrue(drama._can_reuse_previous_tail(prev, same))
        self.assertFalse(drama._can_reuse_previous_tail(prev, changed_prop))
        self.assertFalse(drama._can_reuse_previous_tail(prev, changed_scene))

    def test_asset_batch_overlaps_independent_targets(self):
        job_id = "asset_batch_test"
        targets = [
            {"kind": "char", "target_id": f"char_{i}", "label": f"角色{i}"}
            for i in range(4)
        ]
        active = [0]
        peak = [0]
        active_lock = threading.Lock()

        def fake_step(_pid, _kind, _target_id):
            with active_lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with active_lock:
                active[0] -= 1
            return {"path": "asset.png", "ref": "asset.png"}

        drama._ASSET_BATCH_JOBS[job_id] = {
            "job_id": job_id, "pid": "drama_00000000", "status": "queued",
            "total": 0, "done": 0, "current": "", "message": "",
            "results": [], "error": None, "cancel_requested": False,
        }
        try:
            with mock.patch.object(drama, "_load_bible", return_value={}), \
                    mock.patch.object(drama, "_load_meta", return_value={"user_id": None}), \
                    mock.patch.object(drama, "_asset_batch_targets", return_value=targets), \
                    mock.patch.object(drama, "_asset_step", side_effect=fake_step), \
                    mock.patch.object(drama.ai_config, "asset_options", return_value={"concurrency": 2}):
                drama._asset_batch_worker(job_id, "drama_00000000", ["char"], False, {})
            job = drama._ASSET_BATCH_JOBS[job_id]
            self.assertEqual(job["status"], "done")
            self.assertEqual(job["done"], 4)
            self.assertGreaterEqual(peak[0], 2)
        finally:
            drama._ASSET_BATCH_JOBS.pop(job_id, None)

    def test_story_analysis_marks_legacy_parallel_assets_unverified(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(drama, "PROJECTS", tmp):
            meta = drama.create_project("并发测试", "2d_comic", "")
            pid = meta["id"]
            generated_asset = {
                "source": "gpt-image-2",
                "file": "h3_frontend/drama_test/char_a.png",
                "local": "assets/char_a.png",
                "version": 123.0,
            }
            drama._save_bible(pid, {
                "style": {"preset": "2d_comic", "header": "old"},
                "characters": [{"id": "char_a", "name": "甲",
                                "asset": generated_asset}],
                "locations": [], "props": [],
            })
            fresh = {
                "bible": {
                    "style": {},
                    "characters": [{"id": "char_a", "name": "甲",
                                    "appearance": "adult person",
                                    "outfit": "plain clothes"}],
                    "locations": [], "props": [],
                },
                "script": {"scenes": [{"id": "scene_1", "location_id": "loc_a",
                                        "character_ids": ["char_a"], "beats": []}]},
            }
            with mock.patch.object(drama.dllm, "generate_bible", return_value=fresh):
                drama.run_bible(pid, "甲的故事")
            saved = drama._load_bible(pid)
            asset = saved["characters"][0]["asset"]
            self.assertEqual(asset["file"], generated_asset["file"])
            self.assertEqual(asset["qa"]["status"], "stale")

    def test_contract_hash_keeps_only_matching_asset(self):
        bible = {
            "style": {"header": "2D comic."},
            "characters": [{"id": "char_a", "name": "甲", "appearance": "short black hair",
                            "outfit": "blue jacket", "asset": {"file": "a.png"}}],
            "locations": [], "props": [],
        }
        drama._ensure_bible_contracts(bible)
        entry = bible["characters"][0]
        entry["asset"].update({"spec_hash": entry["_consistency"]["spec_hash"],
                                "qa": {"status": "passed"}})
        self.assertTrue(drama._asset_ready_for_contract(entry))
        entry["outfit"] = "white shirt"
        drama._ensure_bible_contracts(bible)
        self.assertFalse(drama._asset_ready_for_contract(entry))
        self.assertEqual(entry["asset"]["qa"]["status"], "stale")

    def test_scene_state_treats_coverage_change_as_continuous(self):
        bible = {"characters": [{"id": "char_a", "name": "甲"},
                                {"id": "char_b", "name": "乙"}]}
        script = {"scenes": [{"id": "scene_1", "location_id": "loc_a",
                               "character_ids": ["char_a", "char_b"]}]}
        shots = [
            {"id": "shot_001", "index": 0, "scene_id": "scene_1", "location_id": "loc_a",
             "character_ids": ["char_a", "char_b"], "props": [], "camera": "medium shot"},
            {"id": "shot_002", "index": 1, "scene_id": "scene_1", "location_id": "loc_a",
             "character_ids": ["char_b"], "props": [], "camera": "close-up"},
        ]
        drama._scene_states(bible, script, shots)
        self.assertEqual(shots[0]["scene_state_after"]["present_character_ids"], ["char_a", "char_b"])
        self.assertEqual(shots[1]["scene_state_before"]["present_character_ids"], ["char_a", "char_b"])
        self.assertEqual(drama._continuity_boundary_mode(
            {**shots[0], "last_frame": "last.png"}, shots[1]), "reframe")

    def test_prompt_guard_rejects_invented_wardrobe(self):
        bible = {"characters": [{"id": "char_a", "appearance": "adult woman",
                                "outfit": "white blouse and grey skirt"}]}
        shot = {"character_ids": ["char_a"]}
        self.assertFalse(drama._prompt_identity_safe(bible, shot, "She wears a blue hoodie."))
        self.assertTrue(drama._prompt_identity_safe(bible, shot, "She turns toward the door."))

    def test_voice_only_character_is_not_a_visual_asset_target(self):
        voice = {
            "id": "char_command", "name": "指挥",
            "aliases": ["对讲机声音"], "appearance": "voice only, no visual",
            "voice": "clear, authoritative, from a radio",
            "asset": {"source": "none", "file": None},
        }
        visible = {
            "id": "char_guard", "name": "保安",
            "appearance": "adult man in a hotel security uniform",
            "asset": {"source": "none", "file": None},
        }
        self.assertFalse(drama._character_requires_visual_asset(voice))
        self.assertTrue(drama._character_requires_visual_asset(visible))
        targets = drama._asset_batch_targets(
            {"characters": [voice, visible]}, ["char"], False)
        self.assertEqual([target["target_id"] for target in targets], ["char_guard"])

        blockers, _warnings = drama._asset_preflight(
            {"characters": [voice], "locations": [], "props": []},
            [{"id": "shot_voice", "status": "pending",
              "character_ids": ["char_command"], "props": [],
              "location_id": "loc_empty"}],
            ["shot_voice"],
        )
        self.assertEqual(blockers, [])


class VisualQaContractTextTests(unittest.TestCase):
    """Regression for the medicine-box prop that could never pass.

    The Bible contract described the prop as a box printed with the text
    '小儿退热口服液'.  The old prop rule said "zero text or logo", so every
    faithful candidate was rejected for the required lettering, while the
    "remove the text" repair made the next candidate contradict the contract.
    The rules are now contract-aware; unrequested text and watermarks stay
    forbidden.  ``_visual_qa`` is deterministic up to the judge call, so these
    tests pin the instructions that reach the judge and the scoring of its
    verdict, never the model itself.
    """

    def _captured_prompts(self, scope="prop", contract=None):
        captured = {}

        def fake_call(system, user, images, operation_key):
            captured.update(system=system, user=user, images=images)
            return {"decision": "pass", "metrics": {"identity": 1.0, "wardrobe": 1.0,
                                                    "scene": 1.0, "continuity": 1.0}}

        with mock.patch.object(drama.pe, "vision_available", return_value=True), \
             mock.patch.object(drama.pe, "call_vision_json", side_effect=fake_call):
            result = drama._visual_qa(scope, contract or {"kind": scope},
                                      "/tmp/h3-test-candidate.png")
        return captured, result

    def test_contract_text_is_never_a_violation_and_watermarks_stay_banned(self):
        captured, result = self._captured_prompts("prop", {"kind": "prop", "fields": {
            "description": "A small white cardboard box with a red cross, "
                           "text '小儿退热口服液', sealed in plastic"}})
        system = captured["system"]
        self.assertIn("judged ONLY against the contract", system)
        self.assertIn("required features", system)
        self.assertIn("demanding their removal is forbidden", system)
        self.assertIn("Never oscillate", system)
        # The ban still covers anything the contract did not ask for.
        self.assertIn("NOT present in the contract remains forbidden", system)
        self.assertIn("watermark", system)
        self.assertEqual(result["status"], "passed")

    def test_scope_rules_are_contract_aware(self):
        for scope, needle in (
            ("prop", "required by the contract are mandatory"),
            ("character", "except those the contract specifies"),
            ("location", "only where the contract specifies them"),
        ):
            with self.subTest(scope=scope):
                captured, _ = self._captured_prompts(scope)
                # `rules` is already the single rule string selected for scope.
                rule = json.loads(captured["user"])["rules"]
                self.assertIn(needle, rule)
                self.assertNotIn("zero text or logo", rule)

    def test_the_contract_reaches_the_judge_verbatim(self):
        contract = {"kind": "prop", "fields": {"description": "text '小儿退热口服液'"}}
        captured, _ = self._captured_prompts("prop", contract)
        self.assertEqual(json.loads(captured["user"])["contract"], contract)

    def test_a_rejected_verdict_still_fails_closed(self):
        # Whatever the prompt says, the judge's no stays a no: candidates are
        # never mounted on its word alone.
        def fake_call(system, user, images, operation_key):
            return {"decision": "fail", "critical_violations": ["'AI generated' watermark"],
                    "metrics": {"identity": 1.0, "wardrobe": 1.0,
                                "scene": 1.0, "continuity": 1.0},
                    "repair_directives": ["Remove the watermark."]}
        with mock.patch.object(drama.pe, "vision_available", return_value=True), \
             mock.patch.object(drama.pe, "call_vision_json", side_effect=fake_call):
            result = drama._visual_qa("prop", {"kind": "prop"}, "/tmp/h3-test-candidate.png")
        self.assertEqual(result["status"], "failed")
        self.assertIn("'AI generated' watermark", result["critical_violations"])
        self.assertEqual(result["repair_directives"], ["Remove the watermark."])

    def test_pass_with_a_cited_text_violation_still_fails(self):
        # Guards the "passed and not critical" short-circuit: an inconsistent
        # pass verdict with a listed violation must not mount the candidate.
        raw = {"decision": "pass", "metrics": {"identity": 1.0},
               "critical_violations": ["readable text"]}
        scored = drama._qa_result(raw, scope="prop")
        self.assertEqual(scored["status"], "failed")


class BibleEntityIdTests(unittest.TestCase):
    """story.analyze must not die with KeyError: 'id' when the model returns
    entities that only carry a name (observed live with id-less locations)."""

    def test_run_bible_backfills_missing_entity_ids(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(drama, "PROJECTS", tmp):
            meta = drama.create_project("缺失ID", "2d_comic", "")
            pid = meta["id"]
            fresh = {
                "bible": {
                    "style": {},
                    "characters": [{"name": "甲", "appearance": "adult person",
                                    "outfit": "plain clothes"}],
                    "locations": [{"name": "咖啡馆", "description": "warm cafe interior"}],
                    "props": [{"name": "红伞", "description": "red umbrella"}],
                },
                "script": {"scenes": [{"id": "scene_1", "location_id": "loc_01",
                                        "character_ids": ["char_01"], "beats": []}]},
            }
            with mock.patch.object(drama.dllm, "generate_bible", return_value=fresh):
                drama.run_bible(pid, "甲在咖啡馆的故事")
            saved = drama._load_bible(pid)
            for group in ("characters", "locations", "props"):
                self.assertTrue(all(str(e.get("id") or "").strip()
                                    for e in saved[group]), group)
            # the location map still works after backfill (this is where the
            # original crash happened, in _complete_cast_positions)
            self.assertTrue(saved["locations"][0]["cast_positions"].get("char_01"))

    def test_ensure_entity_ids_dedupes_and_skips_junk(self):
        bible = {"characters": [{"name": "A"}, "junk", {"id": "   ", "name": "B"},
                                {"id": "char_01", "name": "C"}],
                 "locations": None, "props": "not-a-list"}
        drama._ensure_entity_ids(bible)
        ids = [c["id"] for c in bible["characters"]]
        self.assertEqual(len(ids), 3)          # the string row was dropped
        self.assertEqual(len(set(ids)), 3)     # every id unique
        self.assertIn("char_01", ids)          # provided ids preserved
        self.assertEqual(bible["locations"], [])
        self.assertEqual(bible["props"], [])

    def test_coerce_bible_contract_assigns_ids_to_locations_and_props(self):
        import drama_llm
        raw = {
            "characters": [{"id": "char_a", "name": "甲"}],
            "locations": [{"name": "Street", "notes": "rainy street"},
                          {"id": "loc_x", "name": "Bar"}],
            "props": [{"name": "Lantern"}],
            "scenes": [{"id": "scene_1", "location": "Street", "characters": ["char_a"],
                        "beats": [{"action": "甲 walks home"}]}],
        }
        out = drama_llm._coerce_bible_contract(raw, "2d_comic")
        locations = out["bible"]["locations"]
        self.assertTrue(all(str(loc.get("id") or "").strip() for loc in locations))
        self.assertIn("loc_x", {loc["id"] for loc in locations})
        self.assertTrue(str(out["bible"]["props"][0]["id"]).startswith("prop_"))
        self.assertEqual(out["script"]["scenes"][0]["location_id"],
                         locations[0]["id"])


class ShotPlanChunkBalanceTests(unittest.TestCase):
    """Chunks are directed concurrently, so the LARGEST chunk sets the wall
    time. Greedy fill used to produce 19+8 for a 27-beat script at max 24 —
    one oversized request that relay gateways kill with HTTP 408."""

    @staticmethod
    def _script(*sizes):
        return {"scenes": [{"id": f"scene_{i}", "beats": [{}] * n}
                           for i, n in enumerate(sizes)]}

    def test_balances_two_chunks_of_a_27_beat_script(self):
        import drama_llm
        chunks = drama_llm._plan_chunks(self._script(6, 6, 7, 8), 24)
        sizes = [sum(len(s["beats"]) for s in c) for c in chunks]
        self.assertEqual(sizes, [12, 15])          # not the old [19, 8]
        self.assertLessEqual(max(sizes), 24)       # never over the cap

    def test_keeps_scene_order_and_never_splits_a_scene(self):
        import drama_llm
        chunks = drama_llm._plan_chunks(self._script(3, 4, 5, 6, 7, 8), 13)
        flat = [s["id"] for c in chunks for s in c]
        self.assertEqual(flat, [f"scene_{i}" for i in range(6)])
        self.assertTrue(all(sum(len(s["beats"]) for s in c) <= 13 for c in chunks))

    def test_oversized_scene_stays_its_own_chunk(self):
        import drama_llm
        chunks = drama_llm._plan_chunks(self._script(25, 5), 24)
        self.assertEqual([sum(len(s["beats"]) for s in c) for c in chunks], [25, 5])

    def test_single_small_script_stays_one_chunk(self):
        import drama_llm
        chunks = drama_llm._plan_chunks(self._script(5), 24)
        self.assertEqual([sum(len(s["beats"]) for s in c) for c in chunks], [5])


if __name__ == "__main__":
    unittest.main()
