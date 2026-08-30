import threading
import time
import unittest
from unittest import mock

from backend import tasks


class WorkerLoopTests(unittest.TestCase):
    def test_story_content_mode_applies_to_all_story_routes(self):
        project = mock.Mock(legacy_id="drama-test")
        operations = {
            "drama_bible": {"content_mode": "normal"},
            "drama_shots": {"content_mode": "normal"},
            "image_client": {"content_mode": "normal"},
            "unrelated": {"content_mode": "normal"},
        }
        with mock.patch("backend.tasks.dr._load_meta", return_value={"content_mode": "adult"}):
            result = tasks._apply_story_content_mode(project, operations)

        self.assertIs(result, operations)
        self.assertEqual(result["drama_bible"]["content_mode"], "adult")
        self.assertEqual(result["drama_shots"]["content_mode"], "adult")
        self.assertEqual(result["image_client"]["content_mode"], "adult")
        self.assertEqual(result["unrelated"]["content_mode"], "normal")

    def test_story_content_mode_uses_analyze_request_before_project_exists(self):
        operations = {"drama_bible": {"content_mode": "normal"}}
        with mock.patch("backend.tasks.dr._load_meta") as load_meta:
            result = tasks._apply_story_content_mode(
                mock.Mock(legacy_id=None), operations, requested_mode="adult")

        load_meta.assert_not_called()
        self.assertEqual(result["drama_bible"]["content_mode"], "adult")

    def test_worker_pool_stays_alive_until_stop_is_requested(self):
        """An idle healthy worker pool must not return without a stop request."""
        stop = threading.Event()
        workers_started = threading.Event()

        def idle_worker(shared_stop, _idle_seconds):
            workers_started.set()
            shared_stop.wait()

        with mock.patch("backend.tasks._single_worker_loop", side_effect=idle_worker):
            supervisor = threading.Thread(
                target=tasks.worker_loop,
                kwargs={"stop": stop, "idle_seconds": 0.01, "concurrency": 2},
            )
            supervisor.start()
            self.assertTrue(workers_started.wait(timeout=1))
            time.sleep(0.6)  # Longer than the supervisor's 0.5-second health interval.
            self.assertTrue(supervisor.is_alive())
            stop.set()
            supervisor.join(timeout=2)
            self.assertFalse(supervisor.is_alive())


class ShotsPlanProgressTests(unittest.TestCase):
    def test_shots_plan_message_reports_elapsed_once_and_heartbeats(self):
        """The 已用 N 秒 suffix must appear exactly once per message, and the
        heartbeat must keep re-emitting it while a slow LLM chunk is running
        (previously the UI froze on 「0/2 个分块（已用 0 秒）」 twice)."""
        updates = []

        def fake_update(task_id, **kwargs):
            updates.append(kwargs)

        def fake_plan(_pid, progress=None):
            # Simulate the chunked directing pass: one early report, then a
            # long silence inside the LLM call, then the packing report.
            progress("shot_directing", "AI 导演进行中：已完成 0/2 个分块", 0, 2)
            time.sleep(0.4)
            progress("shot_packing", "AI 导演完成，开始排布镜头")
            return {"shots": [{"id": "shot_001"}], "audit": {"ok": True}}

        task = mock.Mock(id="task_plan")
        project = mock.Mock(legacy_id="drama_abcd1234")
        with mock.patch("backend.tasks._update", side_effect=fake_update), \
             mock.patch("backend.tasks.dr.plan_shots", side_effect=fake_plan), \
             mock.patch("backend.tasks._PLAN_HEARTBEAT_SECONDS", 0.05):
            out = tasks._shots_plan(task, project, {})

        self.assertEqual(out["audit"], {"ok": True})
        messages = [u["message"] for u in updates if u.get("message")]
        directing = [m for m in messages if "进行中" in m]
        self.assertTrue(directing)
        # never the old double-suffix, and exactly one suffix on every
        # publish()-generated progress line
        self.assertTrue(all(m.count("（已用") <= 1 for m in messages), messages)
        self.assertTrue(all("（已用" in m for m in directing), directing)
        # The heartbeat re-emitted the directing status even though progress()
        # only reported it once — the elapsed timer keeps moving on its own.
        self.assertGreater(len(directing), 1)
        # Progress counters survive the heartbeat re-emits.
        self.assertTrue(any(u.get("current") == 0 and u.get("total") == 2
                            for u in updates
                            if "进行中" in (u.get("message") or "")))
        # After the step returns, the heartbeat thread must stop publishing.
        count_after = len(updates)
        time.sleep(0.25)
        self.assertEqual(len(updates), count_after)


if __name__ == "__main__":
    unittest.main()
