"""Unit tests for the multimodal visual-QA loop: durable QA log, per-run
budget, prompt-correction on retry, and the read-only rescan.

Config reads are patched through ``drama._consistency_config`` so the tests
never depend on a studio database.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import drama


PASS_VERDICT = {"decision": "pass", "metrics": {"identity": 0.97, "wardrobe": 0.95,
                                                "scene": 0.92, "continuity": 0.9},
                "critical_violations": [], "repair_directives": []}
FAIL_VERDICT = {"decision": "fail", "metrics": {"identity": 0.4, "wardrobe": 0.9,
                                                "scene": 0.9, "continuity": 0.9},
                "critical_violations": ["wrong hair color"],
                "repair_directives": ["keep the black bob haircut from Picture 2"]}


class QaWorkspaceCase(unittest.TestCase):
    """Isolated drama.PROJECTS workspace + deterministic consistency config."""

    PID = "drama_a1b2c3d4"
    CONSISTENCY = {"max_qa_calls_per_run": 60, "qa_patch_max_chars": 300,
                   "identity_threshold": 0.9, "scene_threshold": 0.85}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name) / "projects"
        (root / self.PID).mkdir(parents=True)
        self.projects_patch = mock.patch.object(drama, "PROJECTS", str(root))
        self.projects_patch.start()
        self.addCleanup(self.projects_patch.stop)
        self.addCleanup(self.tmp.cleanup)
        workspace = root / self.PID
        (workspace / "meta.json").write_text(json.dumps({"id": self.PID}), encoding="utf-8")
        (workspace / "assets").mkdir(exist_ok=True)
        self.candidate = workspace / "assets" / "char_1.png"
        self.candidate.write_bytes(b"\x89PNG fake")
        self.config_patch = mock.patch.object(
            drama, "_consistency_config",
            side_effect=lambda: dict(self.CONSISTENCY))
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)

    def log_entries(self):
        return drama._qa_log_entries(self.PID)


class QaLogTests(QaWorkspaceCase):
    def test_append_read_and_filters(self):
        drama._qa_log_append(self.PID, {"action": "judge", "scope": "character",
                                        "target_id": "char_1", "status": "passed"})
        drama._qa_log_append(self.PID, {"action": "prompt_patch", "scope": "video",
                                        "target_id": "shot_1", "status": "failed"})
        with drama.qa_run_context("run_x"):
            drama._qa_log_append(self.PID, {"action": "judge", "scope": "video",
                                            "target_id": "shot_2", "status": "failed"})
        everything = drama.read_qa_log(self.PID, limit=100)
        self.assertEqual(everything["total"], 3)
        self.assertEqual(everything["counts"].get("passed"), 1)
        self.assertEqual(everything["counts"].get("failed"), 2)
        videos = drama.read_qa_log(self.PID, scope="video", limit=100)
        self.assertEqual([e["target_id"] for e in videos["entries"]], ["shot_1", "shot_2"])
        runs = drama.read_qa_log(self.PID, run_id="run_x", limit=100)
        self.assertEqual(len(runs["entries"]), 1)

    def test_run_context_marks_every_append(self):
        with drama.qa_run_context("run_ctx"):
            drama._qa_log_append(self.PID, {"action": "judge", "scope": "prop",
                                            "target_id": "p1", "status": "passed"})
        entries = self.log_entries()
        self.assertEqual(entries[-1]["run_id"], "run_ctx")
        self.assertEqual(drama._qa_judges_used(self.PID, "run_ctx"), 1)

    def test_compaction_keeps_the_newest_window(self):
        with mock.patch.object(drama, "QA_LOG_MAX_BYTES", 500), \
                mock.patch.object(drama, "QA_LOG_KEEP_LINES", 20):
            for i in range(60):
                drama._qa_log_append(self.PID, {"action": "judge", "scope": "video",
                                                "target_id": f"s{i}", "status": "passed"})
        entries = self.log_entries()
        self.assertLessEqual(len(entries), 21)
        self.assertEqual(entries[-1]["target_id"], "s59")

    def test_concurrent_appends_do_not_lose_or_interleave_lines(self):
        def writer(index):
            for i in range(20):
                drama._qa_log_append(self.PID, {"action": "judge", "scope": "video",
                                                "target_id": f"w{index}-{i}",
                                                "status": "passed"})
        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.log_entries()), 80)

    def test_missing_log_reads_as_empty(self):
        self.assertEqual(self.log_entries(), [])
        self.assertEqual(drama.read_qa_log(self.PID)["entries"], [])


class VisualQaJudgeTests(QaWorkspaceCase):
    def _call(self, verdict=None, raises=None, budget=60, repeat=1, **kwargs):
        self.CONSISTENCY["max_qa_calls_per_run"] = budget
        calls = []

        def fake_call(system, user, images, key):
            calls.append({"images": list(images), "user": user})
            if raises:
                raise raises
            return dict(verdict or PASS_VERDICT)

        with mock.patch.object(drama.pe, "vision_available", return_value=True), \
                mock.patch.object(drama.pe, "llm_config",
                                  return_value={"provider_id": 7, "model": "vl-judge"}), \
                mock.patch.object(drama.pe, "call_vision_json", side_effect=fake_call):
            results = []
            with drama.qa_run_context("run_j"):
                options = {"pid": self.PID, "target_kind": "char", "target_id": "char_1",
                           "attempt": 1, "prompt": "P" * 400}
                options.update(kwargs)
                for _ in range(repeat):
                    results.append(drama._visual_qa("character", {"kind": "character"},
                                                    str(self.candidate), **options))
        return results, calls

    def test_verdict_carries_model_identity_and_durable_record(self):
        (result,), calls = self._call()
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["model"], "vl-judge")
        self.assertEqual(result["provider_id"], 7)
        self.assertEqual(len(calls), 1)
        entry = self.log_entries()[-1]
        self.assertEqual(entry["action"], "judge")
        self.assertEqual(entry["run_id"], "run_j")
        self.assertEqual(entry["target_id"], "char_1")
        self.assertEqual(entry["model"], "vl-judge")
        self.assertEqual(entry["images"][0], os.path.join("assets", "char_1.png"))
        self.assertEqual(len(entry["prompt_excerpt"]), 300)

    def test_budget_stops_model_calls_and_fails_closed(self):
        results, calls = self._call(verdict=FAIL_VERDICT, budget=2, repeat=4)
        self.assertEqual(len(calls), 2)
        self.assertEqual(results[0]["status"], "failed")
        self.assertIn("wrong hair color", results[0]["critical_violations"])
        self.assertEqual(results[2]["critical_violations"], ["qa_budget_exhausted"])
        self.assertEqual(results[3]["critical_violations"], ["qa_budget_exhausted"])
        actions = [e["action"] for e in self.log_entries()]
        self.assertEqual(actions.count("judge"), 2)
        self.assertEqual(actions.count("budget_exhausted"), 2)

    def test_budget_is_per_run_id(self):
        self.CONSISTENCY["max_qa_calls_per_run"] = 1
        calls = []
        with mock.patch.object(drama.pe, "vision_available", return_value=True), \
                mock.patch.object(drama.pe, "llm_config", return_value={"model": "vl"}), \
                mock.patch.object(drama.pe, "call_vision_json",
                                  side_effect=lambda *a: calls.append(1) or dict(PASS_VERDICT)):
            with drama.qa_run_context("run_a"):
                drama._visual_qa("character", {}, str(self.candidate), pid=self.PID)
            with drama.qa_run_context("run_b"):
                drama._visual_qa("character", {}, str(self.candidate), pid=self.PID)
        self.assertEqual(len(calls), 2)

    def test_model_error_is_billed_and_logged(self):
        (result,), _ = self._call(raises=RuntimeError("provider timeout"))
        self.assertEqual(result["status"], "unavailable")
        entry = self.log_entries()[-1]
        self.assertEqual(entry["action"], "judge")
        self.assertIn("provider timeout", entry["error"])
        self.assertEqual(drama._qa_judges_used(self.PID, "run_j"), 1)

    def test_unconfigured_judge_is_logged_without_billing(self):
        with mock.patch.object(drama.pe, "vision_available", return_value=False):
            with drama.qa_run_context("run_n"):
                result = drama._visual_qa("character", {}, str(self.candidate),
                                          pid=self.PID, target_id="char_1")
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(drama._qa_judges_used(self.PID, "run_n"), 0)
        self.assertEqual(self.log_entries()[-1]["action"], "unavailable")

    def test_legacy_callers_without_pid_still_judge(self):
        # test_drama_timing pins prompt text through bare _visual_qa calls; the
        # new audit parameters must stay optional.
        with mock.patch.object(drama.pe, "vision_available", return_value=True), \
                mock.patch.object(drama.pe, "llm_config", return_value={}), \
                mock.patch.object(drama.pe, "call_vision_json",
                                  side_effect=lambda *a: dict(PASS_VERDICT)):
            result = drama._visual_qa("prop", {"kind": "prop"}, "/tmp/x.png")
        self.assertEqual(result["status"], "passed")


class VideoQaPatchTests(QaWorkspaceCase):
    def _shot(self, **extra):
        shot = {"id": "shot_9", "status": "qa_retry", "attempts": 1}
        shot.update(extra)
        return shot

    def test_failed_video_qa_produces_a_logged_prompt_correction(self):
        shot = self._shot()
        drama._record_video_qa_retry(self.PID, shot, {
            "status": "failed", "metrics": PASS_VERDICT["metrics"],
            "critical_violations": ["wrong hair color"],
            "repair_directives": ["keep the black bob haircut", "restore red scarf"]}, 1)
        self.assertIn("keep the black bob haircut", shot["qa_prompt_patch"])
        self.assertTrue(shot["qa_prompt_patch"].startswith("[QA-CORRECTION]"))
        self.assertEqual(len(shot["qa_patch_history"]), 1)
        entry = self.log_entries()[-1]
        self.assertEqual(entry["action"], "prompt_patch")
        self.assertEqual(entry["target_id"], "shot_9")
        self.assertEqual(entry["attempt"], 1)

    def test_locked_prompts_are_never_edited(self):
        shot = self._shot(prompt_locked=True)
        drama._record_video_qa_retry(self.PID, shot, {
            "status": "failed", "metrics": {}, "critical_violations": ["x"],
            "repair_directives": ["do something"]}, 1)
        self.assertIsNone(shot.get("qa_prompt_patch"))
        entry = self.log_entries()[-1]
        self.assertEqual(entry["action"], "prompt_patch_skipped")
        self.assertEqual(entry["reason"], "prompt_locked")

    def test_patch_length_is_bounded(self):
        self.CONSISTENCY["qa_patch_max_chars"] = 90
        shot = self._shot()
        drama._record_video_qa_retry(self.PID, shot, {
            "status": "failed", "metrics": {},
            "critical_violations": [], "repair_directives": ["rule " * 60]}, 1)
        self.assertLessEqual(len(shot["qa_prompt_patch"]), 90 + len("[QA-CORRECTION] "))

    def test_no_directives_no_patch(self):
        shot = self._shot()
        drama._record_video_qa_retry(self.PID, shot, {
            "status": "failed", "metrics": {}, "critical_violations": ["blank"],
            "repair_directives": []}, 1)
        self.assertIsNone(shot.get("qa_prompt_patch"))
        self.assertEqual(self.log_entries(), [])


class RescanTests(QaWorkspaceCase):
    def _seed_bible(self):
        bible = {
            "style": {"header": "2D anime"},
            "characters": [{"id": "char_1", "name": "甲", "appearance": "black bob",
                            "outfit": "red scarf",
                            "asset": {"file": "h3/char_1.png",
                                      "local": "assets/char_1.png",
                                      "spec_hash": "x"}}],
            "locations": [], "props": [],
        }
        (Path(drama.project_dir(self.PID)) / "bible.json").write_text(
            json.dumps(bible), encoding="utf-8")

    def test_rescan_requires_a_configured_judge(self):
        self._seed_bible()
        with mock.patch.object(drama.pe, "vision_available", return_value=False):
            with self.assertRaises(ValueError):
                drama.rescan_qa(self.PID)

    def test_rescan_updates_asset_qa_without_touching_files(self):
        self._seed_bible()
        seen = []

        def fake_qa(scope, contract, path, **kwargs):
            seen.append(kwargs)
            return {"status": "passed", "scope": scope, "metrics": {},
                    "critical_violations": [], "repair_directives": [],
                    "checked_at": 123.0}

        with mock.patch.object(drama.pe, "vision_available", return_value=True), \
                mock.patch.object(drama, "_visual_qa", side_effect=fake_qa):
            report = drama.rescan_qa(self.PID, include_shots=False)
        self.assertEqual(report["checked"], 1)
        self.assertTrue(report["ok"])
        self.assertEqual(seen[0]["target_id"], "char_1")
        saved = json.loads((Path(drama.project_dir(self.PID)) / "bible.json"
                            ).read_text(encoding="utf-8"))
        self.assertEqual(saved["characters"][0]["asset"]["qa"]["status"], "passed")
        self.assertTrue(self.candidate.exists())
        self.assertEqual(self.log_entries()[-1]["action"], "rescan")

    def test_rescan_failed_verdict_is_reported(self):
        self._seed_bible()
        with mock.patch.object(drama.pe, "vision_available", return_value=True), \
                mock.patch.object(drama, "_visual_qa", return_value={
                    "status": "failed", "scope": "character",
                    "metrics": {"identity": 0.2}, "critical_violations": ["wrong face"],
                    "repair_directives": [], "checked_at": 1.0}):
            report = drama.rescan_qa(self.PID, include_shots=False)
        self.assertEqual(report["failed"], 1)
        self.assertFalse(report["ok"])


class FileShaTests(QaWorkspaceCase):
    def test_file_sha256_hashes_and_survives_missing_files(self):
        import hashlib
        digest = drama._file_sha256(str(self.candidate))
        self.assertEqual(digest, hashlib.sha256(b"\x89PNG fake").hexdigest())
        self.assertIsNone(drama._file_sha256(str(self.candidate) + ".missing"))


PNG_HEX = ("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
           "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082")


class AssetQaLoopIntegrationTests(QaWorkspaceCase):
    """Drives the real ``generate_asset_image`` candidate loop with a scripted
    judge: rejected candidate → logged prompt correction → retry → mount, plus
    the attempt/budget caps."""

    def setUp(self):
        super().setUp()
        self.CONSISTENCY.update({"asset_attempts": 3, "max_qa_calls_per_run": 60})
        bible = {
            "style": {"header": "2D anime cel"},
            "characters": [{"id": "char_1", "name": "甲", "appearance": "black bob hair",
                            "outfit": "red scarf"}],
            "locations": [], "props": [],
        }
        (Path(drama.project_dir(self.PID)) / "bible.json").write_text(
            json.dumps(bible), encoding="utf-8")

    def _run(self, verdicts, budget=None):
        if budget is not None:
            self.CONSISTENCY["max_qa_calls_per_run"] = budget
        image_prompts, judge_calls = [], []
        scripted = list(verdicts)
        png = bytes.fromhex(PNG_HEX)

        def fake_generate(prompt, out_path, **kwargs):
            image_prompts.append(prompt)
            Path(out_path).write_bytes(png)

        def fake_judge(system, user, images, key):
            judge_calls.append(json.loads(user))
            if not scripted:
                raise AssertionError("judge called beyond scripted verdicts")
            return dict(scripted.pop(0))

        with mock.patch.object(drama.ig, "image_gen_available", return_value=True), \
                mock.patch.object(drama.ig, "image_config",
                                  return_value={"model": "img-model", "extra": {}}), \
                mock.patch.object(drama.ig, "generate_image", side_effect=fake_generate), \
                mock.patch.object(drama.cc, "upload_file_path",
                                  side_effect=lambda path, name, **kw: {
                                      "name": name, "subfolder": "h3_frontend"}), \
                mock.patch.object(drama.ai_config, "asset_options", return_value={}), \
                mock.patch.object(drama.ai_config, "image_options",
                                  return_value={"default_size": "1024x1024"}), \
                mock.patch.object(drama.pe, "vision_available", return_value=True), \
                mock.patch.object(drama.pe, "llm_config",
                                  return_value={"provider_id": 7, "model": "vl-judge"}), \
                mock.patch.object(drama.pe, "call_vision_json", side_effect=fake_judge):
            with drama.qa_run_context("run_asset"):
                try:
                    outcome = drama.generate_asset_image(self.PID, "char", "char_1")
                    error = None
                except RuntimeError as exc:
                    outcome, error = None, str(exc)
        return outcome, error, image_prompts, judge_calls

    def _bible(self):
        return json.loads((Path(drama.project_dir(self.PID)) / "bible.json"
                           ).read_text(encoding="utf-8"))

    def test_first_rejection_repairs_prompt_then_mounts_second_candidate(self):
        outcome, error, image_prompts, _ = self._run([FAIL_VERDICT, PASS_VERDICT])
        self.assertIsNone(error)
        self.assertEqual(len(image_prompts), 2)
        self.assertNotIn("Strict correction", image_prompts[0])
        self.assertIn("Strict correction for this retry: keep the black bob haircut",
                      image_prompts[1])
        mounted = self._bible()["characters"][0]["asset"]
        self.assertEqual(mounted["qa"]["status"], "passed")
        self.assertEqual(mounted["qa"]["model"], "vl-judge")
        self.assertEqual(len(mounted["candidate_history"]), 1)
        rejected = mounted["candidate_history"][0]
        self.assertEqual(rejected["status"], "rejected")
        self.assertTrue((Path(drama.project_dir(self.PID)) / rejected["local"]).is_file())
        actions = [e["action"] for e in self.log_entries()]
        self.assertEqual(actions, ["judge", "prompt_patch", "judge"])

    def test_attempts_cap_stops_loop_and_keeps_old_asset(self):
        self.CONSISTENCY["asset_attempts"] = 2
        outcome, error, image_prompts, _ = self._run([FAIL_VERDICT, FAIL_VERDICT])
        self.assertIsNone(outcome)
        self.assertIn("未通过视觉一致性质检", error)
        self.assertIn("wrong hair color", error)
        self.assertEqual(len(image_prompts), 2)
        self.assertEqual(drama._qa_judges_used(self.PID, "run_asset"), 2)

    def test_budget_exhaustion_stops_even_the_image_loop(self):
        # attempt budget is 5 but the vision budget is 1: after the single
        # allowed judgement fails, the next QA short-circuits (no model call)
        # and the loop aborts instead of burning four more image generations.
        self.CONSISTENCY["asset_attempts"] = 5
        outcome, error, image_prompts, judge_calls = self._run(
            [FAIL_VERDICT], budget=1)
        self.assertIsNone(outcome)
        self.assertIn("质检预算耗尽", error)
        self.assertEqual(len(judge_calls), 1)
        self.assertEqual(len(image_prompts), 2)
        actions = [e["action"] for e in self.log_entries()]
        self.assertEqual(actions.count("judge"), 1)
        self.assertEqual(actions.count("budget_exhausted"), 1)


if __name__ == "__main__":
    unittest.main()
