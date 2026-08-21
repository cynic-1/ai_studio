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


def render_timeline(project_id: str, preview: bool = False, progress=None) -> dict:
    with session_scope() as session:
        project = session.get(StudioProject, project_id)
        timeline = session.query(StudioTimeline).filter_by(project_id=project_id).one_or_none()
        if not project or not timeline:
            raise ValueError("项目或时间线不存在")
        data = loads(timeline.timeline_json, {})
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
        subtitle_asset = assets.get((data.get("subtitle") or {}).get("asset_id"))
        subtitle_path = _safe_local_path(subtitle_asset.file_uri) if subtitle_asset and (data.get("subtitle") or {}).get("enabled") else None
        bgm_asset = assets.get((data.get("bgm") or {}).get("asset_id"))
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
            transition = clip.get("transition", "cut")
            effective_duration = (end - start) if end is not None else None
            video_filter = []
            if preview:
                video_filter.append("scale=-2:360")
            if transition in ("fade", "black"):
                video_filter.append("fade=t=in:st=0:d=0.25")
                if effective_duration and effective_duration > 0.5:
                    video_filter.append(f"fade=t=out:st={effective_duration - 0.25:.3f}:d=0.25")
            cmd = ["ffmpeg", "-y", "-loglevel", "error", "-ss", str(start), "-i", str(source)] + duration_args
            if video_filter:
                cmd += ["-vf", ",".join(video_filter)]
            cmd += ["-af", f"volume={gain}", "-c:v", "libx264", "-preset", "veryfast" if preview else "medium",
                    "-crf", "28" if preview else "18", "-c:a", "aac", "-movflags", "+faststart", str(target)]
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
            video_filters.append("scale=-2:360")
        if subtitle_path and (data.get("subtitle") or {}).get("burn_in", True):
            escaped = str(subtitle_path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
            video_filters.append(f"subtitles='{escaped}'")
        if video_filters:
            final_cmd += ["-vf", ",".join(video_filters)]
        final_cmd += ["-c:v", "libx264", "-preset", "veryfast" if preview else "medium",
                      "-crf", "28" if preview else str((data.get("export") or {}).get("crf", 18)),
                      "-c:a", "aac", "-ar", "48000", "-movflags", "+faststart", "-shortest",
                      "-f", "mp4", str(temp_output)]
        _run_ffmpeg(final_cmd)
        os.replace(temp_output, output)
        shutil.rmtree(work_dir, ignore_errors=True)
        if progress:
            progress(total, total, "成片已写入项目")
        return {"file_uri": str(output), "url": f"/api/v2/projects/{project_id}/exports/{output.name}",
                "preview": preview, "subtitle_burned": bool(subtitle_path), "bgm_mixed": bool(bgm_path and has_audio)}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
