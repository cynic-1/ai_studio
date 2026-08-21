import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import studio_store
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


if __name__ == "__main__":
    unittest.main()
