import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import drama
import studio_store
import ai_config
import image_gen
from backend import db
from backend.app import app
from backend import config_service, tasks


class StudioV3ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.old_db_path = studio_store.DB_PATH
        self.old_data_dir = studio_store.DATA_DIR
        studio_store.DATA_DIR = str(root / "data")
        studio_store.DB_PATH = str(root / "data" / "studio.sqlite3")
        db.configure_database(studio_store.DB_PATH)
        self.media_patch = mock.patch.multiple(
            db, DATA_DIR=root / "data", PROJECT_MEDIA_DIR=root / "media")
        self.media_patch.start()
        studio_store.init_db()
        db.init_schema()
        self.client_context = TestClient(app)
        self.client = self.client_context.__enter__()
        response = self.client.post("/api/v2/auth/login", json={"username": "admin", "password": "admin"})
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf_token"]
        self.headers = {"X-CSRF-Token": self.csrf}
        self.user_id = response.json()["user"]["id"]

    def tearDown(self):
        self.client_context.__exit__(None, None, None)
        self.media_patch.stop()
        db.engine.dispose()
        studio_store.DB_PATH = self.old_db_path
        studio_store.DATA_DIR = self.old_data_dir
        self.tmp.cleanup()

    def create_project(self):
        response = self.client.post(
            "/api/v2/projects", headers=self.headers,
            json={"name": "雨夜短片", "kind": "single_clip", "template": "single_clip"},
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_guided_project_and_timeline_flow(self):
        project = self.create_project()
        detail = self.client.get(f"/api/v2/projects/{project['id']}")
        self.assertEqual(detail.status_code, 200)
        timeline = detail.json()["timeline"]
        updated = self.client.patch(
            f"/api/v2/projects/{project['id']}/timeline", headers=self.headers,
            json={"version": timeline["version"], "clips": [], "subtitle": {"enabled": True},
                  "bgm": {}, "export": {"crf": 18}},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        conflict = self.client.patch(
            f"/api/v2/projects/{project['id']}/timeline", headers=self.headers,
            json={"version": timeline["version"], "clips": [], "subtitle": {}, "bgm": {}, "export": {}},
        )
        self.assertEqual(conflict.status_code, 409)

    def test_task_is_durable_and_queued_cancel_is_immediate(self):
        project = self.create_project()
        response = self.client.post(
            f"/api/v2/projects/{project['id']}/tasks", headers=self.headers,
            json={"operation": "prompt.optimize", "inputs": {"prompt": "女孩走进雨夜便利店", "duration": 5}},
        )
        self.assertEqual(response.status_code, 202, response.text)
        task = response.json()
        self.assertEqual(task["status"], "queued")
        cancelled = self.client.post(f"/api/v2/tasks/{task['id']}/cancel", headers=self.headers)
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["status"], "cancelled")

    def test_active_non_engine_task_cancel_is_immediate(self):
        project = self.create_project()
        response = self.client.post(
            f"/api/v2/projects/{project['id']}/tasks", headers=self.headers,
            json={"operation": "prompt.optimize", "inputs": {"prompt": "雨夜", "duration": 5}},
        )
        task = response.json()
        claimed = tasks.claim_next()
        self.assertEqual(claimed, task["id"])
        self.assertEqual(tasks.get_task(task["id"], {"id": 1, "role": "admin"})["status"], "preparing")
        cancelled = self.client.post(f"/api/v2/tasks/{task['id']}/cancel", headers=self.headers)
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["status"], "cancelled")

    def test_worker_executes_prompt_task_and_persists_result(self):
        project = self.create_project()
        response = self.client.post(
            f"/api/v2/projects/{project['id']}/tasks", headers=self.headers,
            json={"operation": "prompt.optimize", "inputs": {"prompt": "女孩走进雨夜便利店", "duration": 5}},
        )
        task = response.json()
        claimed = tasks.claim_next()
        self.assertEqual(claimed, task["id"])
        with mock.patch("backend.tasks.pe.enhance", return_value={
            "enhanced": "integrated_multimodal_description: cinematic rain",
            "engine": "llm", "model": "test-model",
        }):
            tasks.execute(task["id"])
        completed = tasks.get_task(task["id"], {"id": 1, "role": "admin"})
        self.assertEqual(completed["status"], "succeeded")
        self.assertIn("integrated_multimodal_description", completed["result"]["enhanced"])


    def test_provider_model_discovery_endpoint(self):
        models = [{"id": "model-z", "name": "model-z"}, {"id": "model-a", "name": "model-a"}]
        with mock.patch("backend.app.provider_models.discover_models", return_value=models) as discover:
            response = self.client.post(
                "/api/v2/providers/models", headers=self.headers,
                json={"kind": "llm", "base_url": "https://example.test/v1", "api_key": "secret"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["models"], models)
        discover.assert_called_once_with("https://example.test/v1", "secret", path="/v1/models")

    def test_claim_next_is_atomic_across_workers(self):
        """Multiple worker processes/threads must never claim the same task."""
        project = self.create_project()
        for _ in range(6):
            response = self.client.post(
                f"/api/v2/projects/{project['id']}/tasks", headers=self.headers,
                json={"operation": "prompt.optimize", "inputs": {"prompt": "雨夜", "duration": 5}},
            )
            self.assertEqual(response.status_code, 202, response.text)
        barrier = threading.Barrier(6)
        claimed = []

        def claim():
            barrier.wait()
            claimed.append(tasks.claim_next())

        threads = [threading.Thread(target=claim) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        task_ids = [item for item in claimed if item]
        self.assertEqual(len(task_ids), 6)
        self.assertEqual(len(set(task_ids)), 6)

    def test_csrf_and_config_precedence(self):
        rejected = self.client.post("/api/v2/projects", json={"name": "x", "kind": "single_clip"})
        self.assertEqual(rejected.status_code, 403)
        saved = self.client.put(
            "/api/v2/config/profiles", headers=self.headers,
            json={"name": "个人创作默认值", "scope": "user",
                  "config": {"creative": {"default_duration": 9}}},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        effective = self.client.get("/api/v2/config/effective").json()
        self.assertEqual(effective["config"]["creative"]["default_duration"], 9)
        self.assertIn("user", effective["sources"])

    def test_h3_capability_endpoint_exposes_official_contract(self):
        response = self.client.get("/api/v2/h3/capabilities")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["duration"], {"min_seconds": 4.0, "max_seconds": 15.0})
        self.assertEqual(data["modes"]["l2v"]["official_name"], "L2VA")
        self.assertFalse(data["reference_limits"]["audio_only_allowed"])

    def test_timeline_render_fails_loudly_on_a_deleted_subtitle_asset(self):
        # A3, decided: a dangling subtitle/BGM reference must not quietly produce
        # a film without them. The renderer refuses and says which part is gone.
        from backend import render
        project = self.create_project()
        uploaded = self.client.post(
            f"/api/v2/projects/{project['id']}/assets", headers=self.headers,
            files={"file": ("clip.mp4", b"not really a video", "video/mp4")},
            data={"kind": "generated_video"},
        )
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        clip_asset = uploaded.json()["id"]
        detail = self.client.get(f"/api/v2/projects/{project['id']}").json()
        patched = self.client.patch(
            f"/api/v2/projects/{project['id']}/timeline", headers=self.headers,
            json={"version": detail["timeline"]["version"],
                  "clips": [{"id": "c1", "asset_id": clip_asset, "name": "镜头一",
                             "in": 0, "out": 2}],
                  "subtitle": {"enabled": True, "asset_id": "asset_deleted",
                               "burn_in": True},
                  "bgm": {"asset_id": None}, "export": {}},
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        with self.assertRaises(ValueError) as raised:
            render.render_timeline(project["id"])
        self.assertIn("字幕", str(raised.exception))

    def test_subtitle_assets_accept_srt_and_reject_other_kinds(self):
        # The timeline offers a subtitle picker and the renderer burns SRT in,
        # so the upload endpoint is the last place that can keep a wrong file
        # out — otherwise the failure only surfaces minutes later in an
        # ffmpeg export error.
        project = self.create_project()
        good = self.client.post(
            f"/api/v2/projects/{project['id']}/assets", headers=self.headers,
            files={"file": ("subs.srt",
                            "1\n00:00:01,000 --> 00:00:02,000\n你好\n".encode("utf-8"), None)},
            data={"kind": "subtitle"},
        )
        self.assertEqual(good.status_code, 201, good.text)
        self.assertEqual(good.json()["kind"], "subtitle")
        bad = self.client.post(
            f"/api/v2/projects/{project['id']}/assets", headers=self.headers,
            files={"file": ("clip.mp4", b"not a subtitle", "video/mp4")},
            data={"kind": "subtitle"},
        )
        self.assertEqual(bad.status_code, 400, bad.text)
        self.assertIn("srt", bad.json()["summary"])

    # ---- story workspace read failures (P0#4) -------------------------------
    #
    # "I could not read this" and "there is nothing here yet" look identical to
    # the browser unless the backend keeps them apart.  A corrupt Bible used to
    # come back as ``bible: {}``, which the workspace rendered as a confident
    # empty state inviting the user to re-analyse and overwrite real work.

    LEGACY_ID = "drama_abcd1234"

    def seed_story_workspace(self, bible_text: str | None = None,
                             remove_bible: bool = False) -> tuple[str, Path]:
        """Create a story row plus its on-disk workspace, without an LLM."""
        root = Path(self.tmp.name) / "legacy-projects"
        workspace = root / self.LEGACY_ID
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "meta.json").write_text(json.dumps({
            "id": self.LEGACY_ID, "title": "雨夜便利店", "user_id": self.user_id,
            "prompt_language": "en", "resolution": [1152, 640], "steps": 12,
        }), encoding="utf-8")
        if not remove_bible:
            (workspace / "bible.json").write_text(
                bible_text if bible_text is not None else json.dumps(
                    {"summary": "s", "characters": [{"id": "char_1", "name": "甲"}],
                     "locations": [], "props": []}),
                encoding="utf-8")
        (workspace / "script.json").write_text(
            json.dumps({"title": "雨夜便利店", "scenes": [], "beats": []}), encoding="utf-8")
        (workspace / "shots.json").write_text(json.dumps([
            {"id": "shot_001", "index": 1, "status": "pending", "action": "推近货架"},
        ]), encoding="utf-8")
        patch = mock.patch.object(drama, "PROJECTS", str(root))
        patch.start()
        self.addCleanup(patch.stop)

        with db.session_scope() as session:
            session.add(db.StudioProject(
                id="project_story_read", owner_id=self.user_id, name="雨夜便利店",
                kind="story", status="ready", legacy_type="drama",
                legacy_id=self.LEGACY_ID, config_json=db.dumps({}),
                document_json=db.dumps({"novel": "雨下了一整夜。"})))
        return "project_story_read", workspace

    def test_unreadable_bible_is_reported_as_a_read_failure(self):
        project_id, workspace = self.seed_story_workspace(bible_text="{ not json")
        detail = self.client.get(f"/api/v2/projects/{project_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        body = detail.json()
        self.assertNotIn("story", body)
        self.assertIn("story_error", body)
        self.assertIn("bible.json", body["story_error"])

    def test_missing_bible_is_still_a_legitimately_empty_story(self):
        project_id, workspace = self.seed_story_workspace(remove_bible=True)
        body = self.client.get(f"/api/v2/projects/{project_id}").json()
        self.assertNotIn("story_error", body)
        self.assertEqual(body["story"]["bible"], {})
        self.assertEqual(len(body["story"]["shots"]), 1)

    def test_lost_workspace_directory_is_a_read_failure_not_an_empty_project(self):
        project_id, _workspace = self.seed_story_workspace()
        patch = mock.patch.object(drama, "PROJECTS",
                                  str(Path(self.tmp.name) / "nowhere"))
        patch.start()
        self.addCleanup(patch.stop)
        body = self.client.get(f"/api/v2/projects/{project_id}").json()
        self.assertNotIn("story", body)
        self.assertIn("故事工作区目录不存在", body["story_error"])

    def test_shot_edit_refuses_to_write_over_an_unreadable_story(self):
        # The old loaders returned defaults on parse errors, so a write could
        # silently replace a corrupt-but-recoverable shots.json.
        project_id, workspace = self.seed_story_workspace(bible_text="{ not json")
        response = self.client.post(
            f"/api/v2/projects/{project_id}/shots/shot_001/edit", headers=self.headers,
            json={"action": "改写后的动作"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("bible.json", response.json()["summary"])
        # The untouched shot list must survive the refused write.
        shots = json.loads((workspace / "shots.json").read_text(encoding="utf-8"))
        self.assertEqual(shots[0]["action"], "推近货架")

    # ---- 多模态质检档案 / 复检 API ----------------------------------------

    def test_qa_log_endpoint_serves_durable_records_with_budget(self):
        project_id, _workspace = self.seed_story_workspace()
        drama._qa_log_append(self.LEGACY_ID, {"action": "judge", "scope": "video",
                                              "target_id": "shot_001", "attempt": 1,
                                              "status": "failed", "run_id": "run_a",
                                              "model": "vl-judge",
                                              "critical_violations": ["wrong hair"]})
        drama._qa_log_append(self.LEGACY_ID, {"action": "prompt_patch", "scope": "video",
                                              "target_id": "shot_001", "attempt": 1,
                                              "status": "failed", "run_id": "run_a",
                                              "patch": "[QA-CORRECTION] keep bob"})
        body = self.client.get(f"/api/v2/projects/{project_id}/qa-log").json()
        self.assertEqual(body["total"], 2)
        self.assertEqual([e["action"] for e in body["entries"]],
                         ["judge", "prompt_patch"])
        self.assertGreaterEqual(body["budget"]["max_qa_calls_per_run"], 1)
        self.assertIn("shot_attempts", body["attempts"])
        filtered = self.client.get(
            f"/api/v2/projects/{project_id}/qa-log", params={"action": "prompt_patch"}
        ).json()
        self.assertEqual([e["action"] for e in filtered["entries"]], ["prompt_patch"])

    def test_qa_log_requires_a_story_project(self):
        project = self.create_project()
        response = self.client.get(f"/api/v2/projects/{project['id']}/qa-log")
        self.assertEqual(response.status_code, 404)

    def test_story_file_serves_candidate_media_and_blocks_traversal(self):
        project_id, workspace = self.seed_story_workspace()
        png = bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
            "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082")
        (workspace / "assets").mkdir(exist_ok=True)
        (workspace / "assets" / "char_1.rejected_1.png").write_bytes(png)
        served = self.client.get(
            f"/api/v2/projects/{project_id}/story-file",
            params={"path": "assets/char_1.rejected_1.png"})
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.content, png)
        for attempt in ("../secrets.env", "shots/../../bible.json/..",
                        "/etc/passwd"):
            blocked = self.client.get(f"/api/v2/projects/{project_id}/story-file",
                                      params={"path": attempt})
            self.assertEqual(blocked.status_code, 404, attempt)

    def test_qa_rescan_task_is_registered_and_queued(self):
        project_id, _workspace = self.seed_story_workspace()
        response = self.client.post(
            f"/api/v2/projects/{project_id}/tasks", headers=self.headers,
            json={"operation": "story.qa.rescan", "inputs": {}})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["operation"], "story.qa.rescan")
        self.assertEqual(response.json()["status"], "queued")
        bad = self.client.post(
            f"/api/v2/projects/{project_id}/tasks", headers=self.headers,
            json={"operation": "story.qa.rescanx", "inputs": {}})
        self.assertEqual(bad.status_code, 422)

    def test_shot_keyframes_are_paths_and_are_served_by_index(self):
        # The legacy runner stores keyframes as project-relative strings, which a
        # browser cannot resolve from /projects/<id>; the V3 route is the only way
        # the reference tab can show one. And a view-model shape coming back must
        # be a 400, not the TypeError os.path.join used to raise.
        png = bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
            "890000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082")
        project_id, workspace = self.seed_story_workspace()
        (workspace / "assets").mkdir(exist_ok=True)
        (workspace / "assets" / "kf_shot_001.png").write_bytes(png)

        saved = self.client.post(
            f"/api/v2/projects/{project_id}/shots/shot_001/edit", headers=self.headers,
            json={"keyframes": ["assets/kf_shot_001.png"]})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(
            json.loads((workspace / "shots.json").read_text(encoding="utf-8"))[0]["keyframes"],
            ["assets/kf_shot_001.png"])

        served = self.client.get(
            f"/api/v2/projects/{project_id}/shots/shot_001/keyframes/0/file")
        self.assertEqual(served.status_code, 200, served.text)
        self.assertEqual(served.content, png)
        self.assertEqual(self.client.get(
            f"/api/v2/projects/{project_id}/shots/shot_001/keyframes/7/file").status_code, 404)

        # A structural edit to some *other* field must not discard the frames:
        # the repair pass rebuilds the shot from script units.
        renumbered = self.client.post(
            f"/api/v2/projects/{project_id}/shots/shot_001/edit", headers=self.headers,
            json={"action": "改成另一个动作"})
        self.assertEqual(renumbered.status_code, 200, renumbered.text)
        self.assertEqual(renumbered.json()["shot"]["keyframes"], ["assets/kf_shot_001.png"])

        rejected = self.client.post(
            f"/api/v2/projects/{project_id}/shots/shot_001/edit", headers=self.headers,
            json={"keyframes": [{"url": "/api/v2/projects/x/assets/y"}]})
        self.assertEqual(rejected.status_code, 400, rejected.text)
        self.assertIn("关键帧", rejected.json()["summary"])
        # The refused write must not have touched the stored paths.
        self.assertEqual(
            json.loads((workspace / "shots.json").read_text(encoding="utf-8"))[0]["keyframes"],
            ["assets/kf_shot_001.png"])

    def test_healthy_story_workspace_still_reads_and_writes(self):
        project_id, workspace = self.seed_story_workspace()
        body = self.client.get(f"/api/v2/projects/{project_id}").json()
        self.assertNotIn("story_error", body)
        self.assertEqual(len(body["story"]["bible"]["characters"]), 1)
        edited = self.client.post(
            f"/api/v2/projects/{project_id}/shots/shot_001/edit", headers=self.headers,
            json={"action": "改写后的动作"})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertIn("改写后的动作", (workspace / "shots.json").read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # 世界面板（角色 · 场景 · 道具）的可选生图模型：per-task image_client 路由
    # ------------------------------------------------------------------

    def seed_image_provider(self, name: str, model: str, *, active: bool = True,
                            **extra) -> dict:
        # Direct store calls resolve the owner via the contextvar the HTTP
        # layer normally sets; without it a freshly inserted row would not be
        # visible to get_provider.
        token = studio_store.set_current_user({"id": self.user_id, "role": "admin"})
        try:
            return studio_store.upsert_provider({
                "name": name, "kind": "image", "base_url": f"https://{name}.example",
                "api_key": "sk-test", "model": model, "is_active": active,
                "extra": extra,
            })
        finally:
            studio_store.reset_current_user(token)

    def test_asset_task_snapshot_carries_chosen_image_model(self):
        provider = self.seed_image_provider("default-a", "seedream-4")
        project = self.create_project()
        response = self.client.post(
            f"/api/v2/projects/{project['id']}/tasks", headers=self.headers,
            json={
                "operation": "asset.generate",
                "inputs": {"kind": "character", "target_id": "char_1"},
                "config_overrides": {"operations": {"image_client": {
                    "provider_id": provider["id"], "model": "flux-krea",
                    "adult_provider_id": provider["id"], "adult_model": "flux-krea",
                }}},
            })
        self.assertEqual(response.status_code, 202, response.text)
        route = response.json()["config_snapshot"]["operations"]["image_client"]
        self.assertEqual(route["provider_id"], provider["id"])
        self.assertEqual(route["model"], "flux-krea")
        self.assertEqual(route["adult_model"], "flux-krea")

    def test_runtime_route_override_changes_image_resolution(self):
        active = self.seed_image_provider("route-active", "seedream-4")
        chosen = self.seed_image_provider("route-alt", "alt-default", active=False,
                                          max_reference_images=2)
        base = image_gen.image_config("image_client")
        self.assertEqual(base["provider_id"], active["id"])
        self.assertEqual(base["model"], "seedream-4")
        token = ai_config.set_runtime_overrides({"image_client": {
            "provider_id": chosen["id"], "model": "flux-krea"}})
        try:
            cfg = image_gen.image_config("image_client")
            self.assertEqual(cfg["provider_id"], chosen["id"])
            self.assertEqual(cfg["model"], "flux-krea")
            self.assertEqual(cfg["base_url"], "https://route-alt.example")
        finally:
            ai_config.reset_runtime_overrides(token)

    def test_asset_image_route_respects_content_mode_fallback(self):
        token = ai_config.set_runtime_overrides({"image_client": {
            "provider_id": 7, "model": "normal-m",
            "adult_provider_id": 8, "adult_model": "",
            "content_mode": "adult",
        }})
        try:
            route = tasks._asset_image_route()
            self.assertEqual(route["mode"], "adult")
            # adult_model 留空 → 回退 model；成人 Provider 用 adult_provider_id
            self.assertEqual(route["provider_id"], 8)
            self.assertEqual(route["model"], "normal-m")
        finally:
            ai_config.reset_runtime_overrides(token)

    def test_deleted_provider_selection_fails_fast(self):
        self.seed_image_provider("guard-active", "seedream-4")
        # 没有显式选择：不校验、不抛错，走系统默认链路。
        self.assertIsNone(tasks._validated_asset_image_provider())
        token = ai_config.set_runtime_overrides(
            {"image_client": {"provider_id": 987654}})
        try:
            with self.assertRaises(ValueError) as ctx:
                tasks._validated_asset_image_provider()
            self.assertIn("987654", str(ctx.exception))
        finally:
            ai_config.reset_runtime_overrides(token)

    def test_reference_limit_follows_the_selected_provider(self):
        self.seed_image_provider("limit-active", "seedream-4")
        small = self.seed_image_provider("limit-small", "small-m", active=False,
                                         max_reference_images=2)
        token = ai_config.set_runtime_overrides(
            {"image_client": {"provider_id": small["id"]}})
        try:
            with self.assertRaises(ValueError) as ctx:
                tasks._resolve_asset_references(None, ["project:a", "project:b", "project:c"])
            self.assertIn("最多允许 2 张", str(ctx.exception))
            # 刚好在上限内则不因数量被拒绝（找不到素材是另一类错误）。
            with self.assertRaises(Exception) as missing:
                tasks._resolve_asset_references(None, ["bad-token"])
            self.assertNotIn("最多允许", str(missing.exception))
        finally:
            ai_config.reset_runtime_overrides(token)


if __name__ == "__main__":
    unittest.main()
