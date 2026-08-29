from __future__ import annotations

import json
import math
import mimetypes
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .db import PROJECT_MEDIA_DIR, StudioAsset, StudioProject, StudioTimeline, loads, new_id, now, session_scope


def _safe_local_path(uri: str) -> Path:
    path = Path(uri)
    if not path.is_absolute():
        path = (PROJECT_MEDIA_DIR.parent / path).resolve()
    else:
        path = path.resolve()
    roots = [PROJECT_MEDIA_DIR.parent.resolve()]
    if not any(path == root or root in path.parents for root in roots):
        raise ValueError("时间线引用了工作区之外的文件")
    if not path.is_file():
        raise ValueError(f"镜头文件不存在：{path.name}")
    return path


def _run_ffmpeg(command: list[str], *, timeout: int = 1800) -> None:
    """Run ffmpeg and preserve its diagnostic output for the task center."""
    completed = subprocess.run(
        command, check=False, timeout=timeout, capture_output=True, text=True,
    )
    if completed.returncode:
        detail = (completed.stderr or completed.stdout or "ffmpeg 未返回诊断信息").strip()
        raise RuntimeError(f"ffmpeg 处理失败（退出码 {completed.returncode}）：{detail[-4000:]}")


# Values an <option> with an unset ``:value`` can leave behind in a stored
# timeline. Treated as "no selection" so an old project still renders instead of
# silently dropping its music/subtitles or crashing on a missing asset.
_EMPTY_SELECTIONS = {"", "null", "undefined", "None",
                     "不使用背景音乐", "请选择 SRT"}


def _asset_ref(section: dict | None) -> str | None:
    ref = (section or {}).get("asset_id")
    if ref is None:
        return None
    ref = str(ref)
    return None if ref in _EMPTY_SELECTIONS else ref


def _bounded(value, fallback: int | float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(number):
        return fallback
    return max(low, min(high, number))


def _render_settings(project_config: dict, timeline_data: dict) -> dict:
    """Resolve export/edit knobs from the project's config snapshot.

    Precedence is per-project timeline data, then the project's config snapshot
    (which ``create_project`` seeds from the effective user/system profile),
    then the built-in defaults. Without this the settings page wrote values that
    no renderer ever read.
    """
    timeline_cfg = project_config.get("timeline") or {}
    export_cfg = project_config.get("export") or {}
    subtitle_cfg = timeline_data.get("subtitle") or {}
    export_cfg_data = timeline_data.get("export") or {}
    return {
        "transition": timeline_cfg.get("transition") or "cut",
        "transition_seconds": _bounded(timeline_cfg.get("transition_seconds"), 0.35, 0.0, 2.0),
        "crf": int(_bounded(export_cfg_data.get("crf", export_cfg.get("crf")), 18, 14, 30)),
        "preview_height": int(_bounded(export_cfg.get("preview_height"), 360, 240, 720)),
        "subtitle_enabled": bool(subtitle_cfg.get("enabled", timeline_cfg.get("subtitle_enabled", True))),
        "subtitle_burn_in": bool(subtitle_cfg.get("burn_in", timeline_cfg.get("subtitle_burn_in", True))),
    }


def render_timeline(project_id: str, preview: bool = False, progress=None) -> dict:
    with session_scope() as session:
        project = session.get(StudioProject, project_id)
        timeline = session.query(StudioTimeline).filter_by(project_id=project_id).one_or_none()
        if not project or not timeline:
            raise ValueError("项目或时间线不存在")
        data = loads(timeline.timeline_json, {})
        settings = _render_settings(loads(project.config_json, {}), data)
        clips = data.get("clips") or []
        if not clips:
            raise ValueError("时间线上还没有镜头")
        assets = {a.id: a for a in session.query(StudioAsset).filter_by(project_id=project_id).all()}
        specs = []
        for clip in clips:
            asset = assets.get(clip.get("asset_id"))
            if not asset:
                raise ValueError("时间线包含已删除的素材")
            specs.append((clip, _safe_local_path(asset.file_uri)))
        subtitle_asset = assets.get(_asset_ref(data.get("subtitle")))
        if subtitle_asset is None and _asset_ref(data.get("subtitle")):
            raise ValueError("时间线字幕指向的素材已不存在，请重新选择或清除字幕")
        subtitle_path = (_safe_local_path(subtitle_asset.file_uri)
                         if subtitle_asset and settings["subtitle_enabled"] else None)
        bgm_asset = assets.get(_asset_ref(data.get("bgm")))
        if bgm_asset is None and _asset_ref(data.get("bgm")):
            raise ValueError("时间线背景音乐指向的素材已不存在，请重新选择或清除音乐")
        bgm_path = _safe_local_path(bgm_asset.file_uri) if bgm_asset else None

    out_dir = PROJECT_MEDIA_DIR / project_id / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix=("preview_" if preview else "final_"), dir=out_dir))
    try:
        normalized = []
        total = len(specs) + 1
        for index, (clip, source) in enumerate(specs, start=1):
            target = work_dir / f"clip_{index:04d}.mp4"
            try:
                start = float(clip.get("in", 0))
                end = float(clip["out"]) if clip.get("out") is not None else None
            except (TypeError, ValueError):
                raise ValueError("镜头时间必须是有限数字")
            if not math.isfinite(start) or (end is not None and not math.isfinite(end)):
                raise ValueError("镜头时间必须是有限数字")
            start = max(0.0, start)
            if end is not None and end <= start:
                raise ValueError("镜头结束时间必须晚于开始时间")
            duration_args = ["-t", str(end - start)] if end is not None else []
            try:
                gain = max(0.0, min(2.0, float(clip.get("gain", 1.0))))
            except (TypeError, ValueError):
                gain = 1.0
            transition = clip.get("transition") or settings["transition"]
            effective_duration = (end - start) if end is not None else None
            fade = settings["transition_seconds"] or 0.25
            video_filter = []
            if preview:
                video_filter.append(f"scale=-2:{settings['preview_height']}")
            if transition in ("fade", "black") and fade > 0:
                video_filter.append(f"fade=t=in:st=0:d={fade:.3f}")
                if effective_duration and effective_duration > fade * 2:
                    video_filter.append(
                        f"fade=t=out:st={effective_duration - fade:.3f}:d={fade:.3f}")
            cmd = ["ffmpeg", "-y", "-loglevel", "error", "-ss", str(start), "-i", str(source)] + duration_args
            if video_filter:
                cmd += ["-vf", ",".join(video_filter)]
            cmd += ["-af", f"volume={gain}", "-c:v", "libx264", "-preset", "veryfast" if preview else "medium",
                    "-crf", "28" if preview else str(settings["crf"]),
                    "-c:a", "aac", "-movflags", "+faststart", str(target)]
            _run_ffmpeg(cmd)
            normalized.append(target)
            if progress:
                progress(index, total, f"正在处理镜头 {index}/{len(specs)}")
        concat_file = work_dir / "concat.txt"
        concat_file.write_text("".join(f"file '{p.as_posix()}'\n" for p in normalized), encoding="utf-8")
        assembly = work_dir / "assembly.mp4"
        _run_ffmpeg([
            "ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
            "-i", str(concat_file), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-r", "30", "-ar", "48000", "-c:a", "aac", "-movflags", "+faststart", str(assembly),
        ])
        output = out_dir / ("preview.mp4" if preview else "final.mp4")
        temp_output = work_dir / (output.name + ".tmp")
        final_cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(assembly)]
        has_audio = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=index", "-of", "csv=p=0", str(assembly)], capture_output=True, text=True, check=False).stdout.strip()
        if bgm_path and has_audio:
            final_cmd += ["-stream_loop", "-1", "-i", str(bgm_path), "-filter_complex",
                          f"[0:a]volume=1.0[a0];[1:a]volume={float((data.get('bgm') or {}).get('gain', .25))}[a1];"
                          "[a0][a1]amix=inputs=2:duration=first:dropout_transition=2[aout]",
                          "-map", "0:v:0", "-map", "[aout]"]
        video_filters = []
        if preview:
            video_filters.append(f"scale=-2:{settings['preview_height']}")
        if subtitle_path and settings["subtitle_burn_in"]:
            escaped = str(subtitle_path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
            video_filters.append(f"subtitles='{escaped}'")
        if video_filters:
            final_cmd += ["-vf", ",".join(video_filters)]
        final_cmd += ["-c:v", "libx264", "-preset", "veryfast" if preview else "medium",
                      "-crf", "28" if preview else str(settings["crf"]),
                      "-c:a", "aac", "-ar", "48000", "-movflags", "+faststart", "-shortest",
                      "-f", "mp4", str(temp_output)]
        _run_ffmpeg(final_cmd)
        os.replace(temp_output, output)
        shutil.rmtree(work_dir, ignore_errors=True)
        if progress:
            progress(total, total, "成片已写入项目")
        # The export filename is fixed, so a browser that reopens the page would
        # otherwise replay its cached copy of the previous render.
        return {"file_uri": str(output),
                "url": f"/api/v2/projects/{project_id}/exports/{output.name}?v={int(output.stat().st_mtime)}",
                "preview": preview, "settings": settings,
                "subtitle_burned": bool(subtitle_path), "bgm_mixed": bool(bgm_path and has_audio)}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
