"""Executable MiniMax H3 capability contract.

The values in this module come from the MiniMax H3 official documentation
provided by the project owner (page marked updated on August 11) and the
official open-source H3/ComfyUI node contract.  Product code should import
this module instead of duplicating model limits in UI or task code.
"""

from __future__ import annotations

import math
import re
from typing import Any


CONTRACT_VERSION = "2026-08-11.1"
SOURCE_URL = "https://vrfi1sk8a0.feishu.cn/wiki/Z3lnwuGkhiwsiEkcQiYccP8nnKe"
OPEN_SOURCE_URL = "https://github.com/MiniMax-AI/MiniMax-H3"

MIN_DURATION = 4.0
MAX_DURATION = 15.0
FPS = 24
MAX_REF_IMAGES = 9
MAX_REF_VIDEOS = 3
MAX_REF_AUDIOS = 3
MAX_REF_FILES = 12

MODES = {
    "t2v": {"official_name": "T2VA", "label": "文字生成", "requires": "text"},
    "i2v": {"official_name": "I2VA", "label": "首帧引导", "requires": "first_frame"},
    "i2v_ref": {"official_name": "I2VA+Ref", "label": "首帧 + 身份参考", "requires": "first_frame_and_reference_images"},
    "l2v": {"official_name": "L2VA", "label": "尾帧收束", "requires": "last_frame"},
    "fl2v": {"official_name": "FL2VA", "label": "首尾帧控制", "requires": "first_and_last_frame"},
    "fl2v_ref": {"official_name": "FL2VA+Ref", "label": "首尾帧 + 身份参考", "requires": "keyframes_and_reference_images"},
    "r2v": {"official_name": "Ref2VA", "label": "全能参考", "requires": "reference_visual"},
}

BASE_SECTIONS = (
    "integrated_multimodal_description",
    "overall_soundscape",
    "non_diegetic_music",
)
REFERENCE_SECTIONS = (
    "subject_definitions",
    "summary",
    "retention_analysis",
    "detailed_description",
    "overall_soundscape",
    "non_diegetic_music",
)


def infer_mode(*, first_frame: bool = False, last_frame: bool = False,
               ref_images: int = 0, ref_videos: int = 0, ref_audios: int = 0) -> str:
    """Infer the official H3 mode without silently mixing incompatible inputs."""
    if first_frame and last_frame:
        return "fl2v_ref" if ref_images else "fl2v"
    if first_frame:
        return "i2v_ref" if ref_images else "i2v"
    if last_frame:
        return "l2v"
    if ref_images or ref_videos or ref_audios:
        return "r2v"
    return "t2v"


def _issue(code: str, message: str, field: str = "") -> dict[str, str]:
    return {"code": code, "message": message, "field": field}


def validate_request(*, mode: str, duration: float, first_frame: bool = False,
                     last_frame: bool = False, ref_images: int = 0,
                     ref_videos: int = 0, ref_audios: int = 0) -> dict[str, Any]:
    """Validate an H3 request against official mode and input constraints."""
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    if mode not in MODES:
        errors.append(_issue("unsupported_mode", "不支持的 H3 生成模式", "mode"))
    duration_value = float(duration)
    if not math.isfinite(duration_value) or not MIN_DURATION <= duration_value <= MAX_DURATION:
        errors.append(_issue(
            "duration_out_of_range",
            f"H3 输出时长必须在 {MIN_DURATION:g}–{MAX_DURATION:g} 秒之间",
            "duration",
        ))
    for count, maximum, field, label in (
        (ref_images, MAX_REF_IMAGES, "ref_images", "参考图片"),
        (ref_videos, MAX_REF_VIDEOS, "ref_videos", "参考视频"),
        (ref_audios, MAX_REF_AUDIOS, "ref_audios", "参考音频"),
    ):
        if count > maximum:
            errors.append(_issue("too_many_references", f"{label}最多 {maximum} 个", field))
        if count < 0:
            errors.append(_issue("invalid_reference_count", f"{label}数量不能为负数", field))
    total_refs = ref_images + ref_videos + ref_audios
    if total_refs > MAX_REF_FILES:
        errors.append(_issue(
            "too_many_reference_files", f"全能参考模式最多 {MAX_REF_FILES} 个输入文件", "references"))

    has_refs = total_refs > 0
    has_visual_ref = ref_images > 0 or ref_videos > 0
    has_keyframe = first_frame or last_frame
    if mode == "r2v":
        if has_keyframe:
            errors.append(_issue(
                "mixed_input_modes", "全能参考素材不能与首帧或尾帧混用", "references"))
        if not has_visual_ref:
            errors.append(_issue(
                "audio_only_reference", "全能参考不可只输入音频，请至少加入一张参考图或一个参考视频", "references"))
    elif mode in {"i2v_ref", "fl2v_ref"}:
        if ref_videos or ref_audios:
            errors.append(_issue(
                "hybrid_images_only", "I2V+参考模式目前只接受参考图片，不接受参考视频或参考音频", "references"))
        if not ref_images:
            errors.append(_issue(
                "missing_reference_images", "I2V+参考模式至少需要一张身份参考图片", "references"))
        requirements = {
            "i2v_ref": (first_frame and not last_frame, "I2V+参考模式需要首帧且不能提供尾帧"),
            "fl2v_ref": (first_frame and last_frame, "FL2V+参考模式必须同时提供首帧和尾帧"),
        }
        if mode in requirements and not requirements[mode][0]:
            errors.append(_issue("mode_input_mismatch", requirements[mode][1], "mode"))
    else:
        if has_refs:
            errors.append(_issue(
                "mixed_input_modes", "首尾帧模式与全能参考模式互斥，请只保留一种素材类型", "references"))
        requirements = {
            "t2v": (not has_keyframe, "文字生成不能携带首帧或尾帧"),
            "i2v": (first_frame and not last_frame, "首帧模式需要且只能使用首帧"),
            "l2v": (last_frame and not first_frame, "尾帧模式需要且只能使用尾帧"),
            "fl2v": (first_frame and last_frame, "首尾帧模式必须同时提供首帧和尾帧"),
        }
        if mode in requirements and not requirements[mode][0]:
            errors.append(_issue("mode_input_mismatch", requirements[mode][1], "mode"))

    return {
        "valid": not errors,
        "mode": mode,
        "official_mode": MODES.get(mode, {}).get("official_name", mode),
        "errors": errors,
        "warnings": warnings,
        "counts": {
            "ref_images": ref_images, "ref_videos": ref_videos,
            "ref_audios": ref_audios, "total_reference_files": total_refs,
        },
    }


def _section_positions(prompt: str, names: tuple[str, ...]) -> tuple[list[str], list[int]]:
    present, positions = [], []
    for name in names:
        match = re.search(rf"(?m)^\s*{re.escape(name)}\s*:", prompt)
        if match:
            present.append(name)
            positions.append(match.start())
    return present, positions


def validate_prompt(prompt: str, *, mode: str, duration: float,
                    ref_images: int = 0, ref_videos: int = 0,
                    ref_audios: int = 0) -> dict[str, Any]:
    """Validate structural H3 prompt rules without changing creative content."""
    text = (prompt or "").strip()
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    expected = REFERENCE_SECTIONS if mode == "r2v" else BASE_SECTIONS
    present, positions = _section_positions(text, expected)
    missing = [name for name in expected if name not in present]
    if missing:
        errors.append(_issue(
            "missing_sections", "缺少 H3 规范段落：" + "、".join(missing), "prompt"))
    if len(positions) == len(expected) and positions != sorted(positions):
        errors.append(_issue("section_order", "H3 提示词段落顺序不符合官方规范", "prompt"))

    first_line = text.splitlines()[0].strip() if text else ""
    if mode in {"i2v", "i2v_ref"} and not first_line.startswith("For the target video, at 0.00 seconds"):
        errors.append(_issue("missing_first_frame_alignment", "首帧提示词缺少 0.00 秒对齐声明", "prompt"))
    if mode in {"fl2v", "fl2v_ref", "l2v"}:
        if not first_line.startswith("How the reference pictures align with the target video"):
            errors.append(_issue("missing_keyframe_alignment", "关键帧提示词缺少首行对齐声明", "prompt"))
        duration_mark = f"{float(duration):.2f}-second mark"
        if duration_mark not in first_line:
            errors.append(_issue(
                "wrong_final_alignment", f"尾帧应对齐到 {float(duration):.2f} 秒", "prompt"))

    if re.search(r"\[Shot 1\]\s+At\s+\d", text):
        errors.append(_issue("shot1_timestamp", "[Shot 1] 不应带切点时间戳", "prompt"))
    cut_times = []
    for minute, second in re.findall(r"\[Shot (?:[2-9]|[1-9]\d+)\]\s+At\s+(\d{2}):(\d{2}(?:\.\d+)?)", text):
        cut_times.append(int(minute) * 60 + float(second))
    if cut_times != sorted(set(cut_times)):
        errors.append(_issue("shot_timeline_order", "镜头切点必须严格递增", "prompt"))
    if any(value <= 0 or value >= float(duration) for value in cut_times):
        errors.append(_issue("shot_timeline_range", "镜头切点必须位于生成时长以内", "prompt"))

    supplied = {"Picture": ref_images, "Video": ref_videos, "Audio": ref_audios}
    for label, index in re.findall(r"<(Picture|Video|Audio)\s+(\d+)>", text):
        if int(index) > supplied[label]:
            errors.append(_issue(
                "unknown_reference_label", f"提示词使用了未提供的 <{label} {index}>", "prompt"))
    if mode == "r2v":
        for label, count in supplied.items():
            for index in range(1, count + 1):
                if f"<{label} {index}>" not in text:
                    warnings.append(_issue(
                        "unused_reference", f"已提供的 <{label} {index}> 未出现在提示词中", "prompt"))
    if mode == "r2v" and "[" not in text.partition("summary:")[2].split("retention_analysis:", 1)[0]:
        warnings.append(_issue("missing_task_type", "summary 建议包含方括号任务类型", "prompt"))

    return {
        "valid": not errors,
        "contract_version": CONTRACT_VERSION,
        "mode": mode,
        "errors": errors,
        "warnings": warnings,
        "sections": {"expected": list(expected), "present": present},
        "shot_cut_seconds": cut_times,
    }


def public_capabilities() -> dict[str, Any]:
    """Return the contract consumed by UI, tests, and API clients."""
    return {
        "contract_version": CONTRACT_VERSION,
        "sources": [
            {"title": "MiniMax H3 官方飞书文档", "url": SOURCE_URL, "page_marked_updated": "8月11日"},
            {"title": "MiniMax H3 官方开源仓库", "url": OPEN_SOURCE_URL},
        ],
        "model": "MiniMax-H3",
        "duration": {"min_seconds": MIN_DURATION, "max_seconds": MAX_DURATION},
        "fps": FPS,
        "ratios": ["adaptive", "21:9", "16:9", "4:3", "1:1", "3:4", "9:16"],
        "resolutions": {
            "api_values": ["768P", "2K"],
            "recommended": "2K",
            "display_mapping": {"768P": "短边 768px", "2K": "短边 1440px（官方推荐）"},
        },
        "modes": MODES,
        "reference_limits": {
            "max_images": MAX_REF_IMAGES, "max_videos": MAX_REF_VIDEOS,
            "max_audios": MAX_REF_AUDIOS, "max_files": MAX_REF_FILES,
            "audio_only_allowed": False,
            "keyframes_and_references_mutually_exclusive": False,
            "hybrid_keyframe_reference_images": True,
        },
        "prompt_sections": {"base": list(BASE_SECTIONS), "reference": list(REFERENCE_SECTIONS)},
        "local_runtime_note": "当前 Studio 使用本地 ComfyUI 推理；官方云 API 刊例价不等于本地生成费用。",
    }
