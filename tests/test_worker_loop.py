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


if __name__ == "__main__":
    unittest.main()
