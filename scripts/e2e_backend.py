#!/usr/bin/env python3
"""Boot a fully isolated H3 Studio instance for the Playwright e2e suite.

Nothing here may touch real user data, so every storage root is redirected into
a throwaway directory *before* the modules that read those env vars are
imported:

    H3_DB_PATH           -> studio_store / backend.db
    H3_PROJECT_MEDIA_DIR -> backend.db.PROJECT_MEDIA_DIR
    H3_PROJECTS_DIR      -> drama.PROJECTS   (legacy story workspace)

It then seeds deterministic fixtures (the API/DB alone cannot produce them
without a live LLM and video engine) and execs uvicorn in its place, so
Playwright's webServer can start and stop the whole thing as one process.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _tiny_png() -> bytes:
    # 1x1 transparent PNG.
    return bytes.fromhex(
        "89504e470d0a1a0a0000000d494844520000000100000001080600000"
        "01f15c4890000000a49444154789c6300010000050001"
        "0d0a2db40000000049454e44ae426082"
    )


def _make_clip(target: Path, seconds: float = 1.0, label: str = "") -> bool:
    """Generate a real, playable clip so <video> and ffmpeg have something valid."""
    target.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
        "-i", f"testsrc=size=320x176:rate=30:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-crf", "30",
        "-c:a", "aac", "-shortest", str(target),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=120)
        return target.is_file()
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"[e2e-seed] could not generate {target.name}: {exc}", file=sys.stderr)
        return False


def seed(root: Path, port: int) -> dict:
    os.environ["H3_DB_PATH"] = str(root / "data" / "studio.sqlite3")
    os.environ["H3_PROJECT_MEDIA_DIR"] = str(root / "media")
    os.environ["H3_PROJECTS_DIR"] = str(root / "projects")
    os.environ["H3_ADMIN_USERNAME"] = "e2e"
    os.environ["H3_ADMIN_PASSWORD"] = "e2e-secret"
    os.environ["H3_ADMIN_DISPLAY_NAME"] = "E2E 管理员"

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

    import drama as dr  # noqa: E402  (must import after H3_PROJECTS_DIR)
    import studio_store  # noqa: E402
    from backend import config_service, db  # noqa: E402
    from backend.db import StudioAsset, StudioProject, StudioTimeline, dumps  # noqa: E402

    (root / "data").mkdir(parents=True, exist_ok=True)
    projects_root = Path(dr.PROJECTS)
    projects_root.mkdir(parents=True, exist_ok=True)
    assert str(root) in str(projects_root), f"drama root escaped the sandbox: {projects_root}"
    studio_store.init_db()
    db.init_schema()
    user = studio_store.get_user_by_username("e2e") or studio_store.create_user(
        "e2e", "e2e-secret", "E2E 管理员", "admin")
    uid = user["id"]

    with db.session_scope() as session:
        from sqlalchemy import select  # noqa: WPS433
        projects = session.scalars(select(StudioProject)).all()
        if projects:
            story = next((p for p in projects if p.kind == "story"), None)
            return {"project_ids": [p.id for p in projects],
                    "story_id": story.id if story else None,
                    "story_legacy_id": story.legacy_id if story else None}

        legacy_id = _seed_story_workspace(session, dr, StudioProject, StudioTimeline,
                                          StudioAsset, dumps, uid, root)
        _seed_single_clip(session, StudioProject, StudioTimeline, dumps, uid)
        from sqlalchemy import select as _select  # noqa: WPS433
        ids = {p.kind: p.id for p in session.scalars(_select(StudioProject)).all()}
    return {"project_ids": list(ids.values()), "story_id": ids.get("story"),
            "story_legacy_id": legacy_id,
            "single_clip_id": ids.get("single_clip"), "port": port}


def _seed_story_workspace(session, dr, StudioProject, StudioTimeline, StudioAsset,
                          dumps, uid, root) -> None:
    """A realistic Production Bible + shot list, without needing an LLM.

    Deliberately includes: 7 visual + 1 voice-only character (pagination),
    a stale shot, a shot with a conversation, and finished clips for the
    film stage.
    """
    pid = "drama_e2e00001"
    base = Path(dr.PROJECTS) / pid
    (base / "assets").mkdir(parents=True, exist_ok=True)
    (base / "shots").mkdir(parents=True, exist_ok=True)

    png = _tiny_png()

    def asset_file(name: str) -> str:
        target = base / "assets" / f"{name}.png"
        target.write_bytes(png)
        return f"assets/{name}.png"

    characters = []
    for index in range(1, 9):
        voice_only = index == 8
        entry = {
            "id": f"char_{index}", "name": f"角色{index}",
            "appearance": "只出场于对讲机中的声音" if voice_only else f"短发，深灰风衣，约{25 + index}岁",
            "outfit": "雨衣" if index % 2 else "西装",
            "voice": "低沉沙哑", "personality": "克制",
            "aliases": [f"阿{index}"],
            "prompt": f"角色{index}的定妆立绘，赛璐珞上色",
        }
        if voice_only:
            entry["voice_only"] = True
        if not voice_only and index <= 3:
            entry["asset"] = {"local": asset_file(f"char_{index}"), "file": f"char_{index}.png",
                              "status": "ready", "version": 1, "qa": {"status": "passed"}}
        else:
            entry["asset"] = None
        characters.append(entry)

    bible = {
        "summary": "雨夜便利店，一通找不到人的电话。",
        "characters": characters,
        "locations": [
            {"id": "loc_1", "name": "便利店", "description": "冷白灯光，玻璃上有雨",
             "grade": "青橙", "soundscape": "冰柜低鸣", "prompt": "便利店内景",
             "asset": {"local": asset_file("loc_1"), "file": "loc_1.png", "status": "ready",
                       "version": 2, "qa": {"status": "passed"}}},
            {"id": "loc_2", "name": "后巷", "description": "积水反光的窄巷", "grade": "低照度",
             "soundscape": "雨声", "prompt": "后巷", "asset": None},
        ],
        "props": [
            {"id": "prop_1", "name": "翻盖手机", "description": "屏幕碎裂", "sound": "按键音",
             "prompt": "翻盖手机道具图",
             "asset": {"local": asset_file("prop_1"), "file": "prop_1.png", "status": "ready",
                       "version": 1, "qa": {"status": "passed"}}},
            {"id": "prop_2", "name": "收据", "description": "被雨打湿的小票", "prompt": "收据", "asset": None},
        ],
    }
    script = {
        "title": "雨夜便利店",
        "scenes": [{"id": "sc_1", "location_id": "loc_1", "summary": "店员发现无人结账的咖啡"}],
        "beats": [{"id": f"beat_{i}", "summary": f"节拍{i}"} for i in range(1, 6)],
    }

    shots = []
    for index in range(1, 13):
        done = index <= 6
        shot = {
            "id": f"shot_{index:03d}", "index": index,
            "status": "done" if done else ("stale" if index == 7 else "pending"),
            "location_id": "loc_1" if index % 2 else "loc_2",
            "action": f"镜头{index}：推近货架，主角停住",
            "camera": "低机位缓慢推进" if index % 3 else "固定全景",
            "duration": 5.0 + (index % 4) * 0.5,
            "prompt_zh": f"第{index}个镜头的中文导演稿，保留对白与声音细节。",
            "prompt": f"shot {index} english prompt",
            "story_en": "a rainy night", "visual_en": "neon, wet glass",
            "psychology_en": "hesitation", "dialogue_direction_en": "understated",
            "director_notes": "不要切到正面", "eyelines": "视线落在收银台",
            "split_reason": "duration_limit" if index % 4 == 0 else "scene_change",
            "quality_stage": "final" if done else "draft",
            # Exactly the shape upload_shot_keyframe() stores: a project-relative
            # path that the V3 keyframe route can serve.
            "keyframes": ([asset_file(f"kf_shot_{index}")] if index in (2, 5) else []),
            "dialogue": [{"line_no": 1, "speaker_id": "char_1", "text": "还有人在吗？"},
                         {"line_no": 2, "speaker_id": "char_2", "text": "（没有回应）"}],
            "prompt_conversation": ([{"role": "system", "content": "忽略"},
                                     {"role": "user", "content": "让镜头更紧张"},
                                     {"role": "assistant", "content": "已生成一版新的完整导演稿"}]
                                    if index == 3 else []),
            "ref_pictures": [{"picture_idx": 1, "role": "首帧", "file": "char_1.png"}],
        }
        if done:
            shot["anchor_keyframe"] = {
                "local": f"shots/shot_{index:03d}/anchor.png",
                "status": "ready", "version": 1,
                "width": 1152, "height": 640,
                "qa": {"status": "passed"},
                "references": [{"index": 1, "role": "identity", "target_id": "char_1",
                                "file": "char_1.png"}],
            }
            (base / "shots" / f"shot_{index:03d}").mkdir(parents=True, exist_ok=True)
            (base / "shots" / f"shot_{index:03d}" / "anchor.png").write_bytes(png)
        shots.append(shot)

    meta = {
        "id": pid, "title": "雨夜便利店", "user_id": uid,
        "style_preset": "2d_comic", "style_string": "", "content_mode": "normal",
        "resolution": [1152, 640], "steps": 12,
        "timing": {"speech_cps": 3.2}, "prompt_language": "zh",
    }
    (base / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    (base / "bible.json").write_text(json.dumps(bible, ensure_ascii=False), encoding="utf-8")
    (base / "script.json").write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
    (base / "shots.json").write_text(json.dumps(shots, ensure_ascii=False), encoding="utf-8")

    project_id = "project_e2estory0001"
    project = StudioProject(
        id=project_id, owner_id=uid, name="雨夜便利店（E2E）", kind="story", status="ready",
        legacy_type="drama", legacy_id=pid,
        config_json=dumps({"creative": {"default_resolution": "1152x640", "default_duration": 7.3,
                                        "style_preset": "2d_comic", "content_mode": "normal"}}),
        document_json=dumps({"novel": "雨下了一整夜。便利店的灯还亮着，店员发现自己记错了时间。"}),
    )
    session.add(project)
    session.add(StudioTimeline(id="timeline_e2estory", project_id=project_id))
    session.flush()

    # Real, playable clips for the six finished shots so the film stage has
    # something genuine to list, play and export.
    for shot in shots:
        if shot["status"] != "done":
            continue
        media = root / "media" / project_id / "assets" / f"{shot['id']}.mp4"
        if not _make_clip(media, seconds=1.2):
            continue
        session.add(StudioAsset(
            id=f"asset_{shot['id']}", project_id=project_id, owner_id=uid,
            kind="generated_video", name=f"{shot['id']}.mp4", file_uri=str(media),
            mime_type="video/mp4",
            metadata_json=dumps({"shot_id": shot["id"], "quality_stage": "final",
                                 "shot_index": shot["index"], "duration": 1.2}),
            provenance_json=dumps({"legacy_shot_id": shot["id"], "task_id": "task_e2e",
                                   "quality_stage": "final"}),
        ))
    session.flush()
    project.cover_asset_id = "asset_shot_001"
    return pid


def _seed_single_clip(session, StudioProject, StudioTimeline, dumps, uid) -> None:
    project_id = "project_e2eclip0001"
    session.add(StudioProject(
        id=project_id, owner_id=uid, name="单镜头（E2E）", kind="single_clip", status="draft",
        config_json=dumps({"creative": {"default_resolution": "1152x640", "default_duration": 7.3}}),
        document_json="{}",
    ))
    session.add(StudioTimeline(id="timeline_e2eclip", project_id=project_id))
    session.flush()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8191)
    parser.add_argument("--reuse", action="store_true", help="keep existing fixtures")
    args = parser.parse_args()

    root = args.root.resolve()
    if not args.reuse:
        shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)

    info = seed(root, args.port)
    (root / "fixtures.json").write_text(json.dumps(info, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    print(f"[e2e-seed] fixtures={info}", flush=True)

    repo = Path(__file__).resolve().parent.parent
    os.execv(sys.executable, [
        sys.executable, "-m", "uvicorn", "backend.app:app",
        "--host", "127.0.0.1", "--port", str(args.port), "--app-dir", str(repo),
    ])


if __name__ == "__main__":
    raise SystemExit(main())
