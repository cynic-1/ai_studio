"""Shot-planning speed work: chunked concurrent AI direction, lease heartbeat,
scoped config caching, and the linear packer.

These pin the *behaviour around* the AI call — how many requests are made, how
long a claim is held, and that none of the speed work changes the produced
storyboard.
"""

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

import ai_config
import drama
import drama_llm as dllm


def make_script(scene_count=4, beats_per_scene=6):
    return {"schema_version": 2, "title": "并发测试", "scenes": [{
        "id": f"scene_{s}", "location_id": f"loc_{s % 2}", "summary": "",
        "character_ids": ["char_a"],
        "beats": [{
            "id": f"beat_{s}_{b}", "action": f"甲做出第 {b} 个动作。",
            "character_ids": ["char_a"], "timing": "concurrent", "complexity": "simple",
            "dialogue": {"line_no": s * beats_per_scene + b + 1, "speaker_id": "char_a",
                         "text": f"场景 {s} 第 {b} 句台词。"},
        } for b in range(beats_per_scene)],
    } for s in range(scene_count)]}


BIBLE = {"style": {"preset": "2d_comic", "header": "2D anime style."},
         "characters": [{"id": "char_a", "name": "甲", "voice": "calm",
                         "appearance": "adult", "outfit": "coat", "asset": {"file": None}}],
         "locations": [{"id": "loc_0", "name": "厅", "description": "A hall.",
                        "grade": "", "soundscape": "room tone", "asset": {"file": None}},
                       {"id": "loc_1", "name": "街", "description": "A street.",
                        "grade": "", "soundscape": "traffic", "asset": {"file": None}}],
         "props": []}


def directed_beat(beat_id, shot_group=1):
    return {"beat_id": beat_id, "character_ids": ["char_a"],
            "action_en": "A acts.",
            "camera": "medium shot, locked static shot, no cuts",
            "shot_group": shot_group, "music_en": "", "props": [], "eyelines": "",
            "director_notes": "", "story_en": "", "visual_en": "",
            "psychology_en": "", "dialogue_direction_en": ""}


def directed_payload(beat_ids, shot_group=1):
    return json.dumps({"directed_beats": [directed_beat(bid, shot_group)
                                          for bid in beat_ids]})


def beats_from_user(user):
    body = user.split("EPISODE_SCRIPT:\n", 1)[1].split("\n\nPREVIOUS CHUNK")[0]
    return [beat["id"] for scene in json.loads(body)["scenes"] for beat in scene["beats"]]


class ChunkedShotPlanningTests(unittest.TestCase):
    """The AI direction step is the slow one: split it and overlap it."""

    def _route(self, **over):
        base = {"use_llm": True, "retries": 1, "max_beats_per_call": 0, "concurrency": 4}
        base.update(over)
        return mock.patch.object(dllm.ai_config, "get", return_value=base)

    def test_chunking_is_off_for_short_scripts(self):
        """A script under the budget must stay one request: no extra input tokens
        and no continuity note, i.e. exactly the historical behaviour."""
        calls = []

        def fake(system, user, retries=3, operation_key=None):
            calls.append((system, user))
            return directed_payload(beats_from_user(user))

        with self._route(max_beats_per_call=24), \
                mock.patch.object(dllm.pe, "_call_llm", side_effect=fake):
            out = dllm.generate_shots(BIBLE, make_script(2, 6))

        self.assertEqual(len(calls), 1)
        self.assertNotIn("CHUNKED PLANNING MODE", calls[0][0])
        self.assertNotIn("PREVIOUS CHUNK CONTEXT", calls[0][1])
        self.assertEqual(len(out["directed_beats"]), 12)

    def test_chunks_run_concurrently_and_keep_beat_order(self):
        script = make_script(6, 6)
        expected = [beat["id"] for scene in script["scenes"] for beat in scene["beats"]]
        active = []
        peak = []
        lock = threading.Lock()

        def fake(system, user, retries=3, operation_key=None):
            with lock:
                active.append(1)
                peak.append(len(active))
            time.sleep(0.05)
            with lock:
                active.pop()
            return directed_payload(beats_from_user(user))

        with self._route(max_beats_per_call=8, concurrency=4), \
                mock.patch.object(dllm.pe, "_call_llm", side_effect=fake):
            out = dllm.generate_shots(BIBLE, script)

        self.assertEqual([beat["beat_id"] for beat in out["directed_beats"]], expected)
        self.assertGreater(max(peak), 1, "chunks must overlap, not serialize")
        self.assertLessEqual(max(peak), 4, "concurrency must be honoured")

    def test_scenes_are_never_split_across_chunks(self):
        script = make_script(3, 5)
        seen = []

        def fake(system, user, retries=3, operation_key=None):
            body = user.split("EPISODE_SCRIPT:\n", 1)[1].split("\n\nPREVIOUS CHUNK")[0]
            seen.append([scene["id"] for scene in json.loads(body)["scenes"]])
            return directed_payload(beats_from_user(user))

        with self._route(max_beats_per_call=6, concurrency=3), \
                mock.patch.object(dllm.pe, "_call_llm", side_effect=fake):
            dllm.generate_shots(BIBLE, script)

        # A 5-beat scene cannot join another without busting the 6-beat budget,
        # so every chunk holds exactly one whole scene.
        self.assertEqual(seen, [["scene_0"], ["scene_1"], ["scene_2"]])

    def test_chunk_note_reaches_every_request(self):
        notes = []

        def fake(system, user, retries=3, operation_key=None):
            notes.append(("CHUNKED PLANNING MODE" in system,
                          "PREVIOUS CHUNK CONTEXT" in user))
            return directed_payload(beats_from_user(user))

        with self._route(max_beats_per_call=6, concurrency=3), \
                mock.patch.object(dllm.pe, "_call_llm", side_effect=fake):
            dllm.generate_shots(BIBLE, make_script(3, 5))

        self.assertEqual(notes[0], (True, False), "first chunk has no predecessor")
        self.assertTrue(all(has_note for has_note, _ in notes))
        self.assertTrue(all(context for _, context in notes[1:]),
                        "later chunks must be told how to continue")

    def test_progress_counts_chunks_in_finish_order(self):
        events = []

        def fake(system, user, retries=3, operation_key=None):
            ids = beats_from_user(user)
            # The first chunk is deliberately the slow one: progress must still
            # climb in finish order instead of stalling on chunk 1.
            time.sleep(0.12 if ids[0] == "beat_0_0" else 0.0)
            return directed_payload(ids)

        with self._route(max_beats_per_call=6, concurrency=3), \
                mock.patch.object(dllm.pe, "_call_llm", side_effect=fake):
            dllm.generate_shots(BIBLE, make_script(3, 5),
                                progress=lambda done, total, sizes=None:
                                events.append((done, total, sizes)))

        self.assertEqual(events[0][:2], (0, 3), "an opening 0/N publishes the total")
        self.assertEqual([e[0] for e in events[1:]], [1, 2, 3])
        self.assertTrue(all(total == 3 for _, total, _ in events))
        # every chunked report carries the balanced per-chunk beat counts so
        # the UI can show what the concurrent requests actually are
        self.assertTrue(all(e[2] == [5, 5, 5] for e in events),
                        "sizes published with every chunked report")

    def test_missing_beats_fail_loudly_instead_of_planning_a_subset(self):
        def fake(system, user, retries=3, operation_key=None):
            return directed_payload(beats_from_user(user)[:-1])

        with self._route(max_beats_per_call=6, concurrency=3), \
                mock.patch.object(dllm.pe, "_call_llm", side_effect=fake):
            with self.assertRaises(ValueError) as ctx:
                dllm.generate_shots(BIBLE, make_script(3, 5))
        self.assertIn("不一致", str(ctx.exception))

    def test_template_that_ignores_chunks_cannot_silently_plan_the_whole_episode(self):
        """A hand-written skill template that renders ${script_json} keeps seeing
        the whole episode (compat), while the chunk note asks for a slice — so
        every chunk returns every beat. That must be an error, not a plan."""
        import string
        script = make_script(3, 5)
        # Patching the skill lookup (not _skill_prompts) keeps ${script_json}
        # bound to the full episode exactly as it is for a single request.
        template = "PLAN THIS EPISODE:\n${script_json}"

        def fake_user_message(skill_key, default, values=None, user=None):
            return string.Template(template).safe_substitute(values or {})

        def fake(system, user, retries=3, operation_key=None):
            body = user.split("PLAN THIS EPISODE:\n", 1)[1]
            return directed_payload(
                [beat["id"] for scene in json.loads(body)["scenes"]
                 for beat in scene["beats"]])

        with self._route(max_beats_per_call=6, concurrency=3), \
                mock.patch.object(dllm.pe, "_call_llm", side_effect=fake), \
                mock.patch("studio_store.skill_user_message",
                           side_effect=fake_user_message):
            with self.assertRaises(ValueError) as ctx:
                dllm.generate_shots(BIBLE, script)
        # The message must name the fix, not just the symptom.
        text = str(ctx.exception)
        self.assertIn("user_template", text)
        self.assertIn("${chunk_script_json}", text)
        self.assertIn("max_beats_per_call", text)

    def test_same_template_still_works_while_the_episode_fits_one_request(self):
        """The compat promise: a ${script_json} template is unaffected as long as
        chunking does not engage — which is what a short script always gets."""
        import string
        script = make_script(2, 5)
        template = "PLAN THIS EPISODE:\n${script_json}"

        def fake_user_message(skill_key, default, values=None, user=None):
            return string.Template(template).safe_substitute(values or {})

        def fake(system, user, retries=3, operation_key=None):
            body = user.split("PLAN THIS EPISODE:\n", 1)[1]
            return directed_payload(
                [beat["id"] for scene in json.loads(body)["scenes"]
                 for beat in scene["beats"]])

        with self._route(max_beats_per_call=24, concurrency=4), \
                mock.patch.object(dllm.pe, "_call_llm", side_effect=fake), \
                mock.patch("studio_store.skill_user_message",
                           side_effect=fake_user_message):
            out = dllm.generate_shots(BIBLE, script)
        self.assertEqual(len(out["directed_beats"]), 10)

    def test_policy_refusal_still_surfaces_as_is(self):
        """A refusal arrives as reply text, not an exception: the chunk path must
        not fold it into the generic "requests failed" ValueError."""
        def fake(system, user, retries=3, operation_key=None):
            return "I will not help with this content per our content policy."

        with self._route(max_beats_per_call=6, concurrency=3), \
                mock.patch.object(dllm.pe, "_call_llm", side_effect=fake):
            with self.assertRaises(dllm.ProviderContentPolicyError):
                dllm.generate_shots(BIBLE, make_script(3, 5))

    def test_config_snapshot_and_user_reach_worker_threads(self):
        """ContextVars do not cross threads; a chunk must still see the task's
        routing snapshot, or it would call a different model than configured."""
        observed = {}

        def route_get(key, user=None):
            if key != "drama_shots":
                return {}
            snapshot = ai_config.runtime_overrides()   # thread-local on purpose
            return {"use_llm": True, "retries": 1, "max_beats_per_call": 6,
                    "concurrency": 3,
                    "model": (snapshot.get("drama_shots") or {}).get("model")}

        def fake(system, user, retries=3, operation_key=None):
            time.sleep(0.05)   # keep the chunks in flight together
            observed[threading.current_thread().name] = \
                ai_config.runtime_overrides().get("drama_shots", {}).get("model")
            return directed_payload(beats_from_user(user))

        token = ai_config.set_runtime_overrides({"drama_shots": {"model": "snapshot-model"}})
        try:
            with mock.patch.object(dllm.ai_config, "get", side_effect=route_get), \
                    mock.patch.object(dllm.pe, "_call_llm", side_effect=fake):
                dllm.generate_shots(BIBLE, make_script(3, 5))
        finally:
            ai_config.reset_runtime_overrides(token)

        self.assertEqual(len(observed), 3, "one observation per chunk thread")
        self.assertEqual(set(observed.values()), {"snapshot-model"},
                         "every chunk must carry the task's config snapshot")


class PlanShotsPipelineTests(unittest.TestCase):
    """Deterministic work around the AI call: same storyboard, less wall time."""

    def _project(self, script):
        pid = drama.create_project("并发测试", "2d_comic", "", speech_cps=3.2)["id"]
        drama._save_bible(pid, copy.deepcopy(BIBLE))
        drama._write_json(os.path.join(drama.project_dir(pid), "script.json"), script)
        return pid

    def test_plan_shots_is_identical_with_and_without_progress_and_reports_stages(self):
        script = make_script(4, 6)
        directed = {"directed_beats": [
            directed_beat(beat["id"])
            for scene in script["scenes"] for beat in scene["beats"]]}
        stages = []

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(drama, "PROJECTS", tmp):
            pid = self._project(copy.deepcopy(script))
            with mock.patch.object(drama.dllm, "generate_shots",
                                   side_effect=lambda b, s, progress=None:
                                   (progress(1, 1) if progress else None) or directed):
                out = drama.plan_shots(
                    pid, progress=lambda stage, msg, done=None, total=None:
                    stages.append((stage, done, total)))
                planned = json.dumps(drama._load_shots(pid), ensure_ascii=False,
                                     sort_keys=True)

            # Same fixed AI answer, no progress hook: byte-identical storyboard.
            pid2 = self._project(copy.deepcopy(script))
            with mock.patch.object(drama.dllm, "generate_shots", return_value=directed):
                drama.plan_shots(pid2)
            self.assertEqual(json.dumps(drama._load_shots(pid2), ensure_ascii=False,
                                        sort_keys=True), planned)

        self.assertTrue(out["shots"])
        names = [stage for stage, _, _ in stages]
        self.assertEqual(names,
                         ["shot_script", "shot_directing", "shot_packing", "shot_audit"])
        directing = [entry for entry in stages if entry[0] == "shot_directing"][0]
        self.assertEqual(directing[1:], (1, 1), "chunk phase carries determinate counts")
        self.assertTrue(all(stage != "shot_directing" or done is not None
                            for stage, done, _ in stages))

    def test_packer_is_linear_in_beat_count(self):
        """The old packer recomputed the running requirement per unit; a big
        episode made that the dominant CPU cost after the AI call."""
        units = []
        for i in range(2000):
            units.append({"scene_id": "scene_1", "location_id": "loc_0",
                          "beat_id": f"beat_{i}", "shot_group": "scene_1:1",
                          "character_ids": ["char_a"], "props": [], "seating": {},
                          "eyelines": "", "director_notes": "", "story_en": "",
                          "visual_en": "", "psychology_en": "",
                          "dialogue_direction_en": "", "action": "甲点头。",
                          "action_en": "A nods.", "camera": "medium shot",
                          "music_en": "", "timing": "concurrent", "complexity": "simple",
                          "dialogue": {"text": "短句。", "line_no": i + 1},
                          "warnings": []})
        reads = {"n": 0}
        original = drama._drama_config

        def counting():
            reads["n"] += 1
            return original()

        st = time.perf_counter()
        with mock.patch.object(drama, "_drama_config", side_effect=counting), \
                drama._config_cache():
            small = drama._pack_units(units[:200], 3.2)
            small_cost = reads["n"]
            reads["n"] = 0
            big = drama._pack_units(units, 3.2)
            big_cost = reads["n"]
        elapsed = time.perf_counter() - st

        self.assertTrue(small and big)
        # 10x the input must not cost 100x the config reads.
        self.assertLess(big_cost, small_cost * 20)
        self.assertLess(elapsed, 5.0)

    def test_config_cache_collapses_repeated_lookups(self):
        """The scope is what stops the timing helpers hitting SQLite per unit."""
        counts = {"get": 0}
        real_get = ai_config.get

        def counting_get(key, user=None):
            counts["get"] += 1
            return real_get(key, user)

        with mock.patch.object(ai_config, "get", side_effect=counting_get):
            counts["get"] = 0
            for _ in range(500):
                drama._cached_ai_get("drama_pipeline")
            uncached = counts["get"]

            counts["get"] = 0
            with drama._config_cache():
                for _ in range(500):
                    drama._cached_ai_get("drama_pipeline")
            cached = counts["get"]

        self.assertEqual(uncached, 500, "outside a scope every lookup resolves")
        self.assertEqual(cached, 1, "inside one scope it resolves exactly once")

    def test_config_cache_is_per_pass_not_process_global(self):
        """A second pass must see a settings edit made in between."""
        with drama._config_cache():
            first = drama._cached_ai_get("drama_pipeline")
        edited = dict(first)
        edited["max_shot_seconds"] = 9.5
        with mock.patch.object(ai_config, "get", return_value=edited):
            with drama._config_cache():
                self.assertEqual(
                    drama._cached_ai_get("drama_pipeline")["max_shot_seconds"], 9.5,
                    "the next pass must not inherit the previous snapshot")

    def test_effective_duration_follows_the_configured_fps(self):
        """`duration_to_frames` snaps with h3_generation.fps, so the seconds
        conversion must use the same number or planned durations drift from the
        real clip length."""
        import comfyui_client as cc

        def frames_at(fps):
            return cc.align_frame_count(round(max(0.3, 10.0 * fps))) / fps

        with mock.patch.object(drama, "_cached_ai_get",
                               side_effect=lambda key: {"h3_generation": {"fps": 30}}[key]):
            self.assertEqual(drama._effective_duration(10.0), frames_at(30))
            self.assertNotEqual(drama._effective_duration(10.0), frames_at(24),
                                "a non-default fps must actually change the answer")
        with mock.patch.object(drama, "_cached_ai_get",
                               side_effect=lambda key: {"h3_generation": {}}[key]):
            self.assertEqual(drama._effective_duration(10.0), cc.duration_to_frames(10.0) / cc.FPS)

    def test_plan_shots_config_lookups_do_not_scale_with_beats(self):
        """The regression this exists for: a 69-beat episode used to cost ~2600
        config resolutions, i.e. the packer's SQLite traffic dominated CPU."""
        def counts_for(scene_count, beats_per_scene):
            script = make_script(scene_count, beats_per_scene)
            directed = {"directed_beats": [
                directed_beat(beat["id"])
                for scene in script["scenes"] for beat in scene["beats"]]}
            tally = {"get": 0}
            real_get = ai_config.get

            def counting_get(key, user=None):
                tally["get"] += 1
                return real_get(key, user)

            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(drama, "PROJECTS", tmp), \
                    mock.patch.object(ai_config, "get", side_effect=counting_get), \
                    mock.patch.object(drama.dllm, "generate_shots", return_value=directed):
                drama.plan_shots(self._project(copy.deepcopy(script)))
            return tally["get"]

        small = counts_for(4, 8)      # 32 beats
        big = counts_for(8, 16)       # 128 beats, 4x the work
        self.assertLessEqual(big, small + 20,
                             f"lookups must stay flat: 32 beats -> {small}, "
                             f"128 beats -> {big}")
        self.assertLess(big, 100, f"one plan pass should not cost {big} resolutions")

class TaskLeaseTests(unittest.TestCase):
    """A long AI step must not be re-queued and paid for twice."""

    class _FakeTask:
        def __init__(self, status="running", lease_owner=None, lease_expires_at=0.0):
            self.status = status
            self.lease_owner = lease_owner
            self.lease_expires_at = lease_expires_at

    def _session_for(self, task):
        from backend import tasks

        class FakeSession:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get(self, _model, _pk):
                return task

        return mock.patch.object(tasks, "session_scope", lambda: FakeSession())

    def test_heartbeat_renews_lease_and_stops_when_asked(self):
        from backend import tasks

        task = self._FakeTask(lease_owner=tasks.WORKER_ID, lease_expires_at=time.time() - 10)
        with self._session_for(task):
            stop = tasks._start_lease_heartbeat("task-test", interval_seconds=0.05)
            time.sleep(0.2)
            self.assertGreater(task.lease_expires_at, time.time(),
                               "lease must be pushed into the future while the step runs")
            stop.set()
            time.sleep(0.2)
            renewed = task.lease_expires_at
            time.sleep(0.2)
            self.assertEqual(task.lease_expires_at, renewed,
                             "the heartbeat must stop once the task is finished")

    def test_heartbeat_stops_at_a_terminal_status(self):
        """A finished task must not be kept 'running' by a lingering thread."""
        from backend import tasks

        task = self._FakeTask(status="succeeded", lease_owner=tasks.WORKER_ID,
                              lease_expires_at=time.time() - 10)
        with self._session_for(task):
            stop = tasks._start_lease_heartbeat("task-test", interval_seconds=0.05)
            time.sleep(0.2)
            stop.set()
        self.assertLess(task.lease_expires_at, time.time())

    def test_heartbeat_defers_to_a_new_owner(self):
        """If recovery already handed the task over, renewing would steal it back."""
        from backend import tasks

        task = self._FakeTask(lease_owner="someone-else", lease_expires_at=0)
        with self._session_for(task):
            stop = tasks._start_lease_heartbeat("task-test", interval_seconds=0.05)
            time.sleep(0.2)
            stop.set()
        self.assertEqual(task.lease_owner, "someone-else")
        self.assertEqual(task.lease_expires_at, 0)

    def test_shots_plan_reports_chunk_progress_and_elapsed_time(self):
        from backend import tasks

        messages = []
        project = mock.Mock(legacy_id="drama_test")
        task = mock.Mock(id="task-test")
        with mock.patch.object(tasks, "_update",
                               side_effect=lambda _id, **kw: messages.append(kw)), \
                mock.patch.object(tasks.dr, "plan_shots",
                                  side_effect=lambda pid, progress=None:
                                  (progress("shot_directing",
                                            "AI 导演进行中：已完成 2/4 个分块", 2, 4)
                                   if progress else None) or
                                  {"shots": [], "audit": {}}):
            tasks._shots_plan(task, project, {})

        stages = [m.get("stage") for m in messages]
        self.assertIn("shot_directing", stages)
        detail = [m for m in messages if m.get("stage") == "shot_directing"][0]["message"]
        self.assertIn("2/4", detail)
        self.assertRegex(detail, r"已用 \d+ 秒")

    def test_shots_plan_marks_chunk_counts_determinate(self):
        """current/total on the task row is what lets the UI draw a real bar."""
        from backend import tasks

        messages = []
        with mock.patch.object(tasks, "_update",
                               side_effect=lambda _id, **kw: messages.append(kw)), \
                mock.patch.object(tasks.dr, "plan_shots",
                                  side_effect=lambda pid, progress=None:
                                  progress("shot_directing", "x", 1, 4) or
                                  {"shots": [], "audit": {}}):
            tasks._shots_plan(mock.Mock(id="t"), mock.Mock(legacy_id="p"), {})

        update = [m for m in messages if m.get("stage") == "shot_directing"][0]
        self.assertEqual((update["current"], update["total"]), (1, 4))
        # A phase with no countable sub-steps stays indeterminate rather than
        # claiming zero progress forever.
        opening = messages[0]
        self.assertNotIn("current", opening)
        self.assertNotIn("total", opening)


if __name__ == "__main__":
    unittest.main()
