"""Regression coverage for the settings/render contract fixes."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import studio_store
from fastapi.testclient import TestClient

from backend import config_service, db, render
from backend.app import app
from backend.schemas import ConfigProfilePut


class _TempDatabase(unittest.TestCase):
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
        self.user = {"id": 1, "username": "admin", "role": "admin"}

    def tearDown(self):
        self.media_patch.stop()
        db.engine.dispose()
        studio_store.DB_PATH = self.old_db_path
        studio_store.DATA_DIR = self.old_data_dir
        self.tmp.cleanup()


class RenderSettingsTests(unittest.TestCase):
    """The settings page used to write values that no renderer ever read."""

    def test_project_config_snapshot_drives_export_and_edit_defaults(self):
        project_config = {
            "timeline": {"transition": "fade", "transition_seconds": 0.8,
                         "subtitle_enabled": False, "subtitle_burn_in": True},
            "export": {"crf": 24, "preview_height": 480},
        }
        settings = render._render_settings(project_config, {})
        self.assertEqual(settings["transition"], "fade")
        self.assertEqual(settings["transition_seconds"], 0.8)
        self.assertEqual(settings["crf"], 24)
        self.assertEqual(settings["preview_height"], 480)
        self.assertFalse(settings["subtitle_enabled"])

    def test_timeline_data_overrides_the_snapshot_for_per_project_edits(self):
        settings = render._render_settings(
            {"export": {"crf": 24}}, {"export": {"crf": 16}})
        self.assertEqual(settings["crf"], 16)

    def test_explicit_subtitle_flag_beats_the_config_default(self):
        settings = render._render_settings(
            {"timeline": {"subtitle_enabled": True}}, {"subtitle": {"enabled": False}})
        self.assertFalse(settings["subtitle_enabled"])

    def test_builtin_defaults_when_nothing_is_configured(self):
        settings = render._render_settings({}, {})
        self.assertEqual(settings["crf"], 18)
        self.assertEqual(settings["preview_height"], 360)
        self.assertEqual(settings["transition"], "cut")
        self.assertTrue(settings["subtitle_burn_in"])

    def test_garbage_values_are_clamped_instead_of_reaching_ffmpeg(self):
        settings = render._render_settings(
            {"export": {"crf": "not-a-number", "preview_height": 99999},
             "timeline": {"transition_seconds": -5}}, {})
        self.assertEqual(settings["crf"], 18)
        self.assertEqual(settings["preview_height"], 720)
        self.assertEqual(settings["transition_seconds"], 0.0)


class EmptySelectionTests(unittest.TestCase):
    """An <option :value="undefined"> persisted its label as an asset id."""

    def test_legacy_labels_are_treated_as_no_selection(self):
        for value in ["不使用背景音乐", "请选择 SRT", "undefined", "null", "", None]:
            self.assertIsNone(render._asset_ref({"asset_id": value}), value)

    def test_a_real_asset_id_survives(self):
        self.assertEqual(render._asset_ref({"asset_id": "asset_7f3a"}), "asset_7f3a")

    def test_missing_section_is_not_an_selection(self):
        self.assertIsNone(render._asset_ref(None))
        self.assertIsNone(render._asset_ref({}))


class DropPathTests(unittest.TestCase):
    def test_removes_a_leaf_and_collapses_the_empty_parent(self):
        config = {"export": {"crf": 21}, "creative": {"default_duration": 9}}
        self.assertTrue(config_service._drop_path(config, "export.crf"))
        self.assertEqual(config, {"creative": {"default_duration": 9}})

    def test_removes_an_operation_field_without_touching_its_siblings(self):
        config = {"operations": {"prompt_rewrite": {"model": "m", "temperature": 0.4},
                                 "drama_shots": {"model": "other"}}}
        self.assertTrue(config_service._drop_path(config, "operations.prompt_rewrite.model"))
        self.assertEqual(config["operations"]["prompt_rewrite"], {"temperature": 0.4})
        self.assertEqual(config["operations"]["drama_shots"], {"model": "other"})

    def test_missing_paths_are_reported_and_harmless(self):
        config = {"export": {"crf": 21}}
        self.assertFalse(config_service._drop_path(config, "export.nope"))
        self.assertFalse(config_service._drop_path(config, "nothing.at.all"))
        self.assertEqual(config, {"export": {"crf": 21}})

    def test_rejects_absurd_or_empty_paths(self):
        for path in ["", ".", "a.b.c.d.e.f.g.h.i"]:
            with self.assertRaises(ValueError, msg=path):
                config_service._drop_path({}, path)

    def test_a_non_dict_intermediate_does_not_raise(self):
        self.assertFalse(config_service._drop_path({"export": 18}, "export.crf"))


class ConfigProfileMergeTests(_TempDatabase):
    def _put(self, config, merge):
        return config_service.save_profile(
            self.user, ConfigProfilePut(name="个人创作默认值", scope="user",
                                        config=config, merge=merge))

    def test_merge_patch_preserves_earlier_personal_keys(self):
        self._put({"creative": {"default_resolution": "1920x1080",
                                "default_duration": 9}}, merge=True)
        result = self._put({"creative": {"default_resolution": "864x480"}}, merge=True)
        self.assertEqual(result["config"]["creative"]["default_resolution"], "864x480")
        self.assertEqual(result["config"]["creative"]["default_duration"], 9)

    def test_a_patch_stays_a_patch_and_does_not_bake_in_inherited_defaults(self):
        stored = self._put({"export": {"crf": 21}}, merge=True)
        # The profile must hold ONLY what the user changed...
        self.assertEqual(stored["config"], {"export": {"crf": 21}})
        # ...while the built-in still resolves for everyone through the merge.
        effective = config_service.effective(self.user)
        self.assertEqual(effective["config"]["export"]["crf"], 21)
        self.assertEqual(effective["config"]["export"]["preview_height"], 360)

    def test_a_later_system_default_reaches_a_user_who_only_patched_one_key(self):
        # This is the regression the old full-snapshot PUT caused: a system-wide
        # change could never reach a user whose profile had frozen the old value.
        self._put({"export": {"crf": 21}}, merge=True)
        config_service.save_profile(
            self.user, ConfigProfilePut(name="系统默认", scope="system",
                                        config={"export": {"preview_height": 540}}))
        effective = config_service.effective(self.user)
        self.assertEqual(effective["config"]["export"]["preview_height"], 540)
        self.assertEqual(effective["config"]["export"]["crf"], 21)

    def test_replace_mode_still_wipes_omitted_keys(self):
        self._put({"creative": {"default_duration": 9}}, merge=True)
        result = self._put({"creative": {"default_resolution": "1152x640"}}, merge=False)
        self.assertNotIn("default_duration", result["config"].get("creative", {}))

    def _put_with_unset(self, config, unset):
        return config_service.save_profile(
            self.user, ConfigProfilePut(name="个人创作默认值", scope="user",
                                        config=config, merge=True, unset=unset))

    def test_unset_restores_inheritance_for_that_key_only(self):
        config_service.save_profile(
            self.user, ConfigProfilePut(name="系统", scope="system",
                                        config={"export": {"crf": 20, "preview_height": 480}}))
        self._put_with_unset({"export": {"crf": 26}}, [])
        self.assertEqual(config_service.effective(self.user)["config"]["export"]["crf"], 26)

        result = self._put_with_unset({}, ["export.crf"])
        self.assertNotIn("crf", result["config"].get("export", {}))
        effective = config_service.effective(self.user)["config"]["export"]
        # The un-set key falls back to the system value...
        self.assertEqual(effective["crf"], 20)
        # ...while an override the user kept is untouched.
        self.assertEqual(effective["preview_height"], 480)

    def test_unset_can_clear_a_whole_group(self):
        self._put_with_unset({"creative": {"default_duration": 12, "default_resolution": "864x480"}}, [])
        result = self._put_with_unset({}, ["creative"])
        self.assertNotIn("creative", result["config"])
        self.assertEqual(config_service.effective(self.user)["config"]["creative"]["default_duration"],
                         config_service.CREATIVE_DEFAULTS["creative"]["default_duration"])

    def test_unset_of_something_never_overridden_is_a_noop(self):
        result = self._put_with_unset({"export": {"crf": 22}}, ["timeline.transition"])
        self.assertEqual(result["removed"], 0)
        self.assertEqual(result["config"], {"export": {"crf": 22}})

    def test_effective_lists_exactly_the_overridden_leaves(self):
        # sources.user only proves a row exists; the UI needs the real key list.
        self._put({"creative": {"default_duration": 12},
                   "operations": {"prompt_rewrite": {"model": "m1"}}}, merge=True)
        self.assertEqual(sorted(config_service.effective(self.user)["overrides"]),
                         ["creative.default_duration", "operations.prompt_rewrite.model"])

    def test_an_empty_profile_reports_no_overrides(self):
        self._put({"export": {"crf": 20}}, merge=True)
        self.assertEqual(config_service.effective(self.user)["overrides"], ["export.crf"])
        self._put_with_unset({}, ["export.crf"])
        self.assertEqual(config_service.effective(self.user)["overrides"], [])

    def test_system_only_edits_are_not_reported_as_personal_overrides(self):
        config_service.save_profile(self.user, ConfigProfilePut(
            name="系统默认", scope="system", config={"export": {"crf": 22}}))
        self.assertEqual(config_service.effective(self.user)["overrides"], [])
        self.assertEqual(config_service.effective(self.user)["config"]["export"]["crf"], 22)

    def test_system_profile_editing_still_requires_admin(self):
        with self.assertRaises(PermissionError):
            config_service.save_profile(
                {"id": 2, "username": "viewer", "role": "user"},
                ConfigProfilePut(name="系统", scope="system", config={}))


class AssetMediaRootTests(unittest.TestCase):
    """``asset_file`` used to whitelist Path(__file__).parents[2] — the whole
    checkout tree, including .venv and the sqlite file itself."""

    def setUp(self):
        import drama as dr_mod
        from backend import app as app_module
        self.app = app_module
        self.dr = dr_mod

    def _roots(self):
        return [str(p) for p in self.app._media_roots()]

    def test_every_root_in_actually_in_use_is_listed(self):
        """v3 media, the legacy drama workspace and the 续写 store are all real
        homes for asset files; leaving one out silently 404s existing work."""
        from pathlib import Path
        import extensions as ext
        roots = set(self._roots())
        self.assertEqual(roots, {
            str(Path(str(self.app.PROJECT_MEDIA_DIR)).resolve()),
            str(Path(self.dr.PROJECTS).resolve()),
            str(Path(ext.ROOT).resolve()),
        })

    def test_extension_media_resolves(self):
        from pathlib import Path
        import extensions as ext
        clip = Path(ext.ROOT) / "extend_05b0f646" / "source.mp4"
        self.assertTrue(self.app._within_media_roots(clip.resolve()))

    def test_legacy_drama_asset_still_resolves(self):
        from pathlib import Path
        legacy = Path(self.dr.PROJECTS) / "drama_2eed341e" / "assets" / "char_x.png"
        self.assertTrue(self.app._within_media_roots(legacy.resolve()))

    def test_v3_project_asset_resolves(self):
        from pathlib import Path
        media = Path(str(self.app.PROJECT_MEDIA_DIR)) / "project_abc" / "assets" / "a.mp4"
        self.assertTrue(self.app._within_media_roots(media.resolve()))

    def test_the_database_file_itself_is_no_longer_servable(self):
        from pathlib import Path
        repo = Path(self.app.__file__).resolve().parents[1]
        for sensitive in [repo / "data" / "studio.sqlite3", repo / ".venv" / "pyvenv.cfg",
                          repo / ".env", Path(self.app.__file__)]:
            self.assertFalse(self.app._within_media_roots(sensitive.resolve()),
                             f"{sensitive} must be outside the media roots")

    def test_traversal_out_of_a_root_is_rejected(self):
        from pathlib import Path
        sneaky = Path(str(self.app.PROJECT_MEDIA_DIR)) / ".." / ".." / "etc" / "passwd"
        self.assertFalse(self.app._within_media_roots(sneaky.resolve()))


class RevertProjectDefaultsTests(_TempDatabase):
    """A2: a project freezes its config at creation, so give it an explicit
    opt-in to re-adopt the user's current global defaults."""

    def setUp(self):
        super().setUp()
        self.ctx = TestClient(app)
        self.client = self.ctx.__enter__()
        login = self.client.post("/api/v2/auth/login",
                                 json={"username": "admin", "password": "admin"})
        self.assertEqual(login.status_code, 200, login.text)
        self.headers = {"X-CSRF-Token": login.json()["csrf_token"]}

    def tearDown(self):
        self.ctx.__exit__(None, None, None)
        super().tearDown()

    def _system(self, config):
        config_service.save_profile(self.user, ConfigProfilePut(
            name="系统默认", scope="system", config=config))

    def test_existing_project_picks_up_a_later_system_default(self):
        self._system({"export": {"crf": 18}})
        created = self.client.post("/api/v2/projects", headers=self.headers,
                                   json={"name": "旧作品", "kind": "single_clip"})
        self.assertEqual(created.status_code, 201, created.text)
        project_id = created.json()["id"]

        # The system default moves *after* the project was created.
        self._system({"export": {"crf": 25}})
        frozen = self.client.get(f"/api/v2/projects/{project_id}").json()["config"]
        self.assertEqual(frozen["export"]["crf"], 18, "project config must stay frozen")

        reverted = self.client.post(f"/api/v2/projects/{project_id}/config/revert-defaults",
                                    headers=self.headers)
        self.assertEqual(reverted.status_code, 200, reverted.text)
        self.assertEqual(reverted.json()["config"]["export"]["crf"], 25)
        # and it really persisted
        detail = self.client.get(f"/api/v2/projects/{project_id}").json()
        self.assertEqual(detail["config"]["export"]["crf"], 25)

    def test_revert_uses_the_personal_profile_over_the_system_one(self):
        self._system({"export": {"crf": 18}})
        project = self.client.post("/api/v2/projects", headers=self.headers,
                                   json={"name": "旧作品", "kind": "single_clip"}).json()
        config_service.save_profile(self.user, ConfigProfilePut(
            name="个人创作默认值", scope="user",
            config={"export": {"crf": 27}}, merge=True))
        reverted = self.client.post(f"/api/v2/projects/{project['id']}/config/revert-defaults",
                                    headers=self.headers).json()
        self.assertEqual(reverted["config"]["export"]["crf"], 27)

    def test_revert_requires_csrf_and_an_existing_project(self):
        project = self.client.post("/api/v2/projects", headers=self.headers,
                                   json={"name": "x", "kind": "single_clip"}).json()
        bare = self.client.post(f"/api/v2/projects/{project['id']}/config/revert-defaults")
        self.assertEqual(bare.status_code, 403)
        missing = self.client.post("/api/v2/projects/project_nope/config/revert-defaults",
                                   headers=self.headers)
        self.assertEqual(missing.status_code, 404)


if __name__ == "__main__":
    unittest.main()
