from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import shutil
import sqlite3
import time
from pathlib import Path

from sqlalchemy import select, text

from .db import (
    DB_PATH, ROOT, LegacyImport, StudioAsset, StudioProject, StudioTimeline,
    dumps, ensure_library, init_schema, loads, new_id, now, session_scope,
)


MEDIA_SUFFIXES = {".mp4", ".webm", ".mkv", ".png", ".jpg", ".jpeg", ".webp", ".srt", ".wav", ".mp3"}


def backup_database(destination: Path | None = None) -> Path:
    destination = destination or DB_PATH.with_name(f"studio.before-v3.{time.strftime('%Y%m%d-%H%M%S')}.sqlite3")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(DB_PATH)
    target = sqlite3.connect(destination)
    try:
        source.backup(target)
    finally:
        source.close()
        target.close()
    return destination


def inventory() -> dict:
    drama_dirs = sorted((ROOT / "projects").glob("drama_*")) if (ROOT / "projects").is_dir() else []
    extension_dirs = sorted((ROOT / "extensions").glob("extend_*")) if (ROOT / "extensions").is_dir() else []
    with sqlite3.connect(DB_PATH) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        generations = conn.execute("SELECT COUNT(*) FROM generation_records").fetchone()[0] if "generation_records" in tables else 0
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] if "users" in tables else 0
    media = [p for root in drama_dirs + extension_dirs for p in root.rglob("*") if p.is_file() and p.suffix.lower() in MEDIA_SUFFIXES]
    return {"users": users, "generation_records": generations, "drama_projects": len(drama_dirs),
            "extensions": len(extension_dirs), "media_files": len(media),
            "media_bytes": sum(p.stat().st_size for p in media)}


def _admin_id(session) -> int | None:
    row = session.execute(text("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1")).first()
    return int(row[0]) if row else None


def _import_dir_project(session, source_type: str, directory: Path, admin_id: int | None) -> bool:
    source_id = directory.name
    if session.get(LegacyImport, {"source_type": source_type, "source_id": source_id}):
        return False
    meta_file = directory / "meta.json"
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
    except (OSError, ValueError):
        meta = {}
    owner_id = meta.get("user_id") or admin_id
    kind = "story" if source_type == "drama" else "continuation"
    project = StudioProject(
        id=new_id("project"), owner_id=owner_id,
        name=meta.get("title") or meta.get("name") or source_id,
        kind=kind, status="ready" if (directory / "final.mp4").is_file() else meta.get("stage", "draft"),
        legacy_type=source_type, legacy_id=source_id,
        config_json=dumps({"migrated": True}), document_json=dumps({"legacy_meta": meta}),
        created_at=float(meta.get("created") or now()), updated_at=float(meta.get("updated") or now()),
    )
    session.add(project)
    session.flush()
    timeline = StudioTimeline(id=new_id("timeline"), project_id=project.id)
    session.add(timeline)
    clips = []
    subtitle_asset_id = None
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in MEDIA_SUFFIXES:
            continue
        kind_name = "generated_video" if path.suffix.lower() in {".mp4", ".webm", ".mkv"} else "image"
        if path.suffix.lower() == ".srt": kind_name = "subtitle"
        asset = StudioAsset(
            id=new_id("asset"), project_id=project.id, owner_id=owner_id, kind=kind_name,
            name=path.name, file_uri=str(path.resolve()),
            mime_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            metadata_json="{}", provenance_json=dumps({"legacy_type": source_type, "relative_path": str(path.relative_to(directory))}),
        )
        session.add(asset)
        session.flush()
        if path.name == "final.mp4": project.cover_asset_id = asset.id
        if path.name == "final.srt": subtitle_asset_id = asset.id
        if path.name == "clip.mp4":
            clips.append({"id": new_id("clip"), "asset_id": asset.id, "name": path.parent.name,
                          "in": 0, "out": None, "gain": 1.0, "transition": "cut"})
    timeline.timeline_json = dumps({"clips": clips,
                                    "subtitle": {"enabled": bool(subtitle_asset_id), "burn_in": True,
                                                 "asset_id": subtitle_asset_id},
                                    "bgm": {}, "export": {"resolution": "source", "crf": 18}})
    session.add(LegacyImport(source_type=source_type, source_id=source_id,
                             target_type="project", target_id=project.id))
    return True


def import_legacy(dry_run: bool = False) -> dict:
    report = {"inventory": inventory(), "imported": {"drama": 0, "extension": 0, "generation": 0}}
    if dry_run:
        return report
    init_schema()
    with session_scope() as session:
        admin_id = _admin_id(session)
        for directory in sorted((ROOT / "projects").glob("drama_*")):
            report["imported"]["drama"] += int(_import_dir_project(session, "drama", directory, admin_id))
        for directory in sorted((ROOT / "extensions").glob("extend_*")):
            report["imported"]["extension"] += int(_import_dir_project(session, "extension", directory, admin_id))
        rows = session.execute(text("SELECT id,user_id,title,prompt_short,video_json,created_at FROM generation_records WHERE deleted_at IS NULL")).mappings().all()
        for row in rows:
            if session.get(LegacyImport, {"source_type": "generation", "source_id": row["id"]}):
                continue
            library = ensure_library(session, row["user_id"] or admin_id)
            video = loads(row["video_json"], {})
            uri = "comfy://" + urllib_query(video) if video else f"legacy-generation://{row['id']}"
            asset = StudioAsset(
                id=new_id("asset"), project_id=library.id, owner_id=library.owner_id,
                kind="generated_video", name=row["title"] or row["prompt_short"] or row["id"],
                file_uri=uri, mime_type="video/mp4", metadata_json=dumps({"legacy_record_id": row["id"], "video": video}),
                provenance_json=dumps({"legacy_type": "generation", "legacy_id": row["id"]}),
                created_at=float(row["created_at"] or now()),
            )
            session.add(asset)
            session.add(LegacyImport(source_type="generation", source_id=row["id"],
                                     target_type="asset", target_id=asset.id))
            report["imported"]["generation"] += 1
    return report


def urllib_query(video: dict) -> str:
    from urllib.parse import urlencode
    return urlencode({"filename": video.get("filename", ""), "subfolder": video.get("subfolder", ""),
                      "type": video.get("type", "output")})


def write_manifest(path: Path, include_hashes: bool = False) -> dict:
    report = inventory()
    files = []
    for base in (ROOT / "projects", ROOT / "extensions"):
        if not base.is_dir(): continue
        for item in base.rglob("*"):
            if not item.is_file() or item.suffix.lower() not in MEDIA_SUFFIXES: continue
            entry = {"path": str(item.relative_to(ROOT)), "size": item.stat().st_size}
            if include_hashes:
                digest = hashlib.sha256()
                with open(item, "rb") as handle:
                    while chunk := handle.read(1 << 20): digest.update(chunk)
                entry["sha256"] = digest.hexdigest()
            files.append(entry)
    payload = {"created_at": now(), "inventory": report, "files": files}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="H3 Studio 3.0 safe migration")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-backup", action="store_true")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--hashes", action="store_true")
    args = parser.parse_args()
    print(json.dumps(import_legacy(dry_run=True), ensure_ascii=False, indent=2))
    if args.dry_run:
        return
    if not args.no_backup:
        print(f"backup={backup_database()}")
    if args.manifest:
        write_manifest(args.manifest, args.hashes)
    print(json.dumps(import_legacy(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
