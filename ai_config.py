"""Unified AI-operation configuration for H3 Studio.

The goal of this module is to make every AI touchpoint in the application
visible, understandable and configurable from one place:

  * a human-readable operation manifest (name, group, description, fields)
  * typed defaults for every tunable value
  * global + per-user overrides stored in SQLite
  * runtime helpers that the rest of the application calls instead of reading
    scattered module constants

Prompt text itself remains editable in the existing ``ai_skill_configs`` /
``ai_skill_overrides`` system.  This module covers the *behaviour* around AI
calls: timeouts, retries, model files, sampler/scheduler, image sizes, drama
timing ranges, extension chapter sizes and similar operational parameters.

No third-party dependencies are used.
"""

from __future__ import annotations

import copy
import contextvars
import json
import os


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------

OPERATIONS = [
    {
        "key": "llm_client",
        "name": "通用 LLM 客户端",
        "group": "AI 请求参数",
        "description": "所有提示词改写、剧本生成、分镜生成、续写导演和中文导演稿调整共用同一个 LLM HTTP 客户端。这里配置请求超时、可选 max_tokens 和额外请求头。",
        "fields": {
            "timeout": {
                "type": "number",
                "default": 180,
                "help": "单次 LLM HTTP 请求超时秒数。",
            },
            "endpoint_path": {
                "type": "string",
                "default": "/v1/messages",
                "help": "追加到 Provider Base URL 后的 Anthropic Messages 端点路径。",
            },
            "max_tokens": {
                "type": "int_or_null",
                "default": None,
                "help": "可选的 max_tokens。留空/null 表示不发送，让模型自行决定输出长度。",
            },
            "extra_headers": {
                "type": "object",
                "default": {},
                "help": "附加到 Anthropic-compatible 请求中的 HTTP header，例如 {\"X-Custom\":\"v\"}。",
            },
        },
    },
    {
        "key": "prompt_rewrite",
        "name": "H3 提示词改写",
        "group": "通用 LLM",
        "description": "文生 / 图生 / 首尾帧 / 参考生视频的官方 Skill 提示词改写入口。提示词正文在“提示词 / Skill”页编辑，这里只配置是否使用 LLM 以及失败策略。",
        "fields": {
            "use_llm": {
                "type": "bool",
                "default": True,
                "help": "为 False 时始终使用规则模板，即使 LLM 已配置。",
            },
            "fallback_on_error": {
                "type": "bool",
                "default": True,
                "help": "LLM 调用失败时是否自动降级到规则模板。为 False 时会把错误返回给前端。",
            },
        },
    },
    {
        "key": "drama_bible",
        "name": "漫剧：小说 → Bible / 剧本",
        "group": "漫剧 LLM",
        "description": "调用 LLM 把小说原文转换为人物 / 场景 / 道具 Bible 和原子剧本。正文模板在“提示词 / Skill”页编辑。",
        "fields": {
            "use_llm": {
                "type": "bool",
                "default": True,
                "help": "为 False 时直接报错，避免在未配置 LLM 时误以为可以继续。",
            },
            "retries": {
                "type": "number",
                "default": 3,
                "help": "JSON 解析失败 / 空返回时的重试次数。",
            },
        },
    },
    {
        "key": "drama_shots",
        "name": "漫剧：剧本 → 分镜导演",
        "group": "漫剧 LLM",
        "description": "调用 LLM 为原子剧情节拍补充分镜导演信息（情节、画面、动作、机位、视线、心理、台词演绎、道具）。",
        "fields": {
            "use_llm": {
                "type": "bool",
                "default": True,
                "help": "为 False 时直接报错。",
            },
            "retries": {
                "type": "number",
                "default": 3,
                "help": "JSON 解析失败 / 空返回时的重试次数。",
            },
            "max_beats_per_call": {
                "type": "number",
                "default": 24,
                "help": "单次 AI 分镜请求的节拍上限。"
                        "节拍总数不超过它时仍是一次请求，行为与以前完全一致；超过时按场景边界切块"
                        "并发请求，总耗时约等于最慢的一块，长剧本可显著加速（代价是 system prompt "
                        "重复计入输入 token）。设为 0 表示永不切块。",
            },
            "concurrency": {
                "type": "number",
                "default": 4,
                "help": "AI 分镜并发请求数。仅在切块生效时决定同时发起多少个 LLM 请求。",
            },
        },
    },
    {
        "key": "extension_director",
        "name": "续写：AI 自动导演方向",
        "group": "续写 LLM",
        "description": "从已完成视频的提示词出发，自动设计下一章续写方向。",
        "fields": {
            "use_llm": {
                "type": "bool",
                "default": True,
                "help": "为 False 时使用内置节奏卡片作为导演方向。",
            },
        },
    },
    {
        "key": "zh_shot_improve",
        "name": "漫剧：单镜中文导演稿 AI 调整",
        "group": "漫剧 LLM",
        "description": "用户输入中文调整方向后，对单镜中文导演稿进行 LLM 改写。",
        "fields": {
            "use_llm": {
                "type": "bool",
                "default": True,
                "help": "为 False 时拒绝 AI 调整，保留确定性中文导演稿。",
            },
        },
    },
    {
        "key": "image_client",
        "name": "图像生成客户端",
        "group": "图像生成",
        "description": "漫剧资产出图使用的 OpenAI Images-compatible 客户端参数。Provider 本身在“AI API”页配置。",
        "fields": {
            "timeout": {
                "type": "number",
                "default": 240,
                "help": "单次图像请求超时秒数。",
            },
            "endpoint_path": {
                "type": "string",
                "default": "/v1/images/generations",
                "help": "追加到 Provider Base URL 后的 OpenAI Images 端点路径。",
            },
            "retries": {
                "type": "number",
                "default": 3,
                "help": "429 / 5xx / 网络错误的重试次数。",
            },
            "response_format": {
                "type": "string",
                "default": "b64_json",
                "help": "OpenAI Images 兼容接口的返回格式。",
            },
            "default_size": {
                "type": "string",
                "default": "1024x1024",
                "help": "未指定尺寸时的默认图像尺寸。",
            },
        },
    },
    {
        "key": "drama_asset_generation",
        "name": "漫剧资产生成参数",
        "group": "图像生成",
        "description": "人物候选短片、脸 + 服装融合定妆、各类资产生成时的分辨率、时长和采样步数。",
        "fields": {
            "concurrency": {
                "type": "number",
                "default": 3,
                "help": "一键资产生成的并发图像请求数；仅对互不依赖的人物、场景和道具生效。",
            },
            "bootstrap_width": {"type": "number", "default": 864, "help": "人物候选短片宽度。"},
            "bootstrap_height": {"type": "number", "default": 480, "help": "人物候选短片高度。"},
            "bootstrap_seconds": {"type": "number", "default": 5.0, "help": "人物候选短片时长。"},
            "bootstrap_steps": {"type": "number", "default": 15, "help": "人物候选短片采样步数。"},
            "fusion_width": {"type": "number", "default": 864, "help": "脸 + 服装融合定妆宽度。"},
            "fusion_height": {"type": "number", "default": 480, "help": "脸 + 服装融合定妆高度。"},
            "fusion_seconds": {"type": "number", "default": 5.0, "help": "脸 + 服装融合定妆时长。"},
            "fusion_steps": {"type": "number", "default": 15, "help": "脸 + 服装融合定妆采样步数。"},
            "asset_image_size": {
                "type": "object",
                "default": {
                    "char": "1024x1024",
                    "char_face": "1024x1024",
                    "char_outfit": "1024x1024",
                    "loc": "1536x1024",
                    "prop": "1024x1024",
                },
                "help": "各类资产生成图片的尺寸映射。",
            },
        },
    },
    {
        "key": "h3_generation",
        "name": "ComfyUI H3 推理参数",
        "group": "视频生成",
        "description": "T2VA / I2VA / L2VA / FL2VA / Ref2VA 共用模型文件、采样器、调度器、帧率和参考数量上限。改完模型名后需确认 ComfyUI 中对应文件已就位。",
        "fields": {
            "comfy_host": {
                "type": "string",
                "default": "",
                "help": "ComfyUI 服务地址，留空表示沿用 COMFY_HOST 环境变量。",
            },
            "comfy_port": {
                "type": "int_or_null",
                "default": None,
                "help": "ComfyUI 服务端口，留空表示沿用 COMFY_PORT 环境变量。",
            },
            "fl2va_model": {
                "type": "string",
                "default": "minimax_h3_fl2va_pruned_int8_convrot.safetensors",
                "help": "文生 / 图生 / 首尾帧 UNet 模型文件名。",
            },
            "ref2va_model": {
                "type": "string",
                "default": "minimax_h3_ref2va_pruned_int8_convrot.safetensors",
                "help": "参考生视频 UNet 模型文件名。",
            },
            "clip_model": {
                "type": "string",
                "default": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
                "help": "文本编码器模型文件名；当前本地文件是 4-bit NVFP4/AWQ 版本的 Qwen3-VL-32B。",
            },
            "video_vae": {
                "type": "string",
                "default": "minimax_h3_video_vae_fp16.safetensors",
                "help": "视频 VAE 文件名。",
            },
            "audio_vae": {
                "type": "string",
                "default": "minimax_h3_audio_vae_fp32.safetensors",
                "help": "音频 VAE 文件名。",
            },
            "fps": {"type": "number", "default": 24, "help": "生成视频帧率。"},
            "sampler": {"type": "string", "default": "res_multistep", "help": "ComfyUI 采样器名称。"},
            "scheduler": {"type": "string", "default": "beta", "help": "ComfyUI 调度器名称。"},
            "default_steps": {"type": "number", "default": 20, "help": "未显式传 steps 时使用的默认采样步数。"},
            "default_width": {"type": "number", "default": 1152, "help": "未显式传宽度时的默认宽度。"},
            "default_height": {"type": "number", "default": 640, "help": "未显式传高度时的默认高度。"},
            "default_duration": {"type": "number", "default": 7.3, "help": "未显式传时长时的默认时长（秒）。"},
            "use_turbo_lora": {"type": "bool", "default": False, "help": "I2V/FL2V 是否挂载 4-step LightX2V Turbo LoRA。"},
            "fl2va_lora": {"type": "string", "default": "minimax_h3_fl2v_lightx2v_turbo_4step_v1.0_768p_resized_avg_rank_31_bf16.safetensors", "help": "I2V/FL2V 使用的 LightX2V Turbo LoRA，放在 ComfyUI/models/loras。"},
            "fl2va_lora_strength": {"type": "number", "default": 1.0, "help": "FL2VA Turbo LoRA 强度。"},
            "use_sol_attn": {"type": "bool", "default": False, "help": "I2V/FL2V 是否启用 Sol-Attn；节点不满足 GPU/内核条件时会按插件策略回退。"},
            "sol_attn_tau": {"type": "number", "default": 1.3, "help": "Sol-Attn tau；分享配置使用 1.3。"},
            "sol_attn_thresh_type": {"type": "string", "default": "diag", "help": "Sol-Attn 阈值模式。"},
            "sol_attn_first_dense_steps": {"type": "number", "default": 0.2, "help": "Sol-Attn 前段保持 dense 的比例。"},
            "sol_attn_first_dense_layers": {"type": "number", "default": 2, "help": "Sol-Attn 前 N 个 DiT block 保持 dense。"},
            "sol_attn_sink_mode": {"type": "string", "default": "prefix", "help": "Sol-Attn exact sink 模式。"},
            "sol_attn_correctness_gate": {"type": "bool", "default": True, "help": "Sol-Attn 是否运行一次 correctness gate。"},
            "sol_attn_strict": {"type": "bool", "default": False, "help": "Sol-Attn 是否把所有 sparse decline 当作错误；日常生成建议关闭。"},
            "max_ref_images": {"type": "number", "default": 9, "help": "Ref2V 最多参考图数量。"},
            "max_ref_videos": {"type": "number", "default": 3, "help": "Ref2V 最多参考视频数量。"},
            "max_ref_audios": {"type": "number", "default": 3, "help": "Ref2V 最多独立参考音频数量。"},
        },
    },
    {
        "key": "drama_pipeline",
        "name": "漫剧流水线参数",
        "group": "视频生成",
        "description": "镜头时长区间、对白语速、安全余量、动作耗时和单镜视觉/对白上限。修改后新分镜会按新参数计算，已有分镜不会自动重排。",
        "fields": {
            "min_shot_seconds": {"type": "number", "default": 4.0, "help": "单镜最短时长；H3 官方下限为 4 秒。"},
            "max_shot_seconds": {"type": "number", "default": 15.0, "help": "单镜最长时长，需落在 H3 训练范围。"},
            "default_speech_cps": {"type": "number", "default": 3.2, "help": "默认中文对白语速（字/秒）。"},
            "min_speech_cps": {"type": "number", "default": 2.0, "help": "语速下限。"},
            "max_speech_cps": {"type": "number", "default": 5.0, "help": "语速上限。"},
            "edge_padding": {"type": "number", "default": 1.0, "help": "每镜起幅/收幅的安全余量秒数。"},
            "max_dialogue_segments": {"type": "number", "default": 2, "help": "单个镜头最多容纳的对白分段数。"},
            "max_visual_beats": {"type": "number", "default": 3, "help": "单个镜头最多合并的视觉节拍数。"},
            "action_seconds": {
                "type": "object",
                "default": {
                    "reaction": 1.0,
                    "simple": 1.4,
                    "movement": 2.0,
                    "complex": 2.8,
                },
                "help": "不同动作复杂度的确定性估时。",
            },
        },
    },
    {
        "key": "drama_visual_qa",
        "name": "漫剧：视觉一致性质检",
        "group": "漫剧 LLM",
        "description": "独立的多模态模型路由，用于审核人物、场景、首帧和成片抽帧。最终版必须配置支持图片输入的模型。",
        "fields": {
            "timeout": {"type": "number", "default": 120, "help": "单次视觉质检超时秒数。"},
            "max_images": {"type": "number", "default": 8, "help": "每次质检最多发送的图片数量。"},
            "max_image_edge": {"type": "number", "default": 768,
                               "help": "发送给视觉质检模型前，图片最长边压缩到此像素值；不影响原始资产与成片。"},
        },
    },
    {
        "key": "drama_consistency",
        "name": "漫剧：自动一致性控制",
        "group": "漫剧流水线参数",
        "description": "最终版的资产、首帧和成片自动质检门槛与重试预算。每一次质检判定都会写入项目「质检档案」，在网站可查。",
        "fields": {
            "strict_final": {"type": "bool", "default": True, "help": "最终版在视觉质检未通过时阻止继续生成。"},
            "asset_attempts": {"type": "number", "default": 3, "help": "单项资产最多自动生成候选次数。"},
            "anchor_attempts": {"type": "number", "default": 2, "help": "连续性首帧最多自动重建次数。"},
            "shot_attempts": {"type": "number", "default": 2, "help": "单镜最终成片最多自动尝试次数。"},
            "identity_threshold": {"type": "number", "default": 0.9, "help": "人物身份与服装最低分。"},
            "scene_threshold": {"type": "number", "default": 0.85, "help": "场景与连续性最低分。"},
            "max_qa_calls_per_run": {"type": "number", "default": 60,
                                     "help": "单次生成运行允许调用视觉质检模型的最大次数"
                                           "（镜头运行、资产批量、重新质检各计一次运行）。"
                                           "超出后不再调用模型，相关镜头直接阻断，防止质检误判时浪费资源。"},
            "qa_patch_max_chars": {"type": "number", "default": 300,
                                   "help": "镜头成片质检未通过时，追加到下一次生成的提示词校正段的最大字符数。"},
        },
    },
    {
        "key": "extension_pipeline",
        "name": "续写流水线参数",
        "group": "视频生成",
        "description": "续写章节的默认时长和允许的成片时长选项。",
        "fields": {
            "chapter_seconds": {"type": "number", "default": 15, "help": "每个续写章节的时长。"},
            "allowed_seconds": {
                "type": "array",
                "default": [15, 30, 45, 60],
                "help": "前端允许选择的成片总时长。",
            },
        },
    },
    {
        "key": "random_market",
        "name": "随机抽卡提示词模板",
        "group": "通用 LLM",
        "description": "随机抽卡不使用外部 LLM，但提示词仍按模板拼装。这里可覆盖模板；卡池内容在“随机卡池”页配置。",
        "fields": {
            "prompt_template": {
                "type": "string",
                "default": (
                    "integrated_multimodal_description: [Shot 1] Cinematic, richly detailed, ${scene}. "
                    "${event} ${camera} The action remains physically coherent and resolves by the "
                    "${duration}-second end point.\n\n"
                    "overall_soundscape: ${sound}\n\n"
                    "non_diegetic_music: ${music}"
                ),
                "help": "可用占位符：${scene} / ${event} / ${camera} / ${sound} / ${music} / ${duration}。",
            },
        },
    },
]


# Provider selection is intentionally part of the operation snapshot. This
# keeps a running task pinned to the provider/model chosen at submission time.
_ROUTABLE_OPERATIONS = {
    "prompt_rewrite", "drama_bible", "drama_shots", "zh_shot_improve",
    "extension_director", "image_client", "drama_visual_qa",
}
for _operation in OPERATIONS:
    if _operation["key"] in _ROUTABLE_OPERATIONS:
        _operation["fields"].update({
            "provider_id": {
                "type": "int_or_null", "default": None,
                "help": "指定 Provider ID；留空表示使用该类型当前启用的 Provider。",
            },
            "model": {
                "type": "string", "default": "",
                "help": "指定模型 ID；留空表示使用 Provider 默认模型。",
            },
            "content_mode": {
                "type": "string", "default": "normal",
                "help": "内容模式：normal（普通）或 adult（成人）。影响 provider 和模型选择。",
            },
            "adult_provider_id": {
                "type": "int_or_null", "default": None,
                "help": "成人模式下使用的 Provider ID；留空表示与普通模式相同。",
            },
            "adult_model": {
                "type": "string", "default": "",
                "help": "成人模式下使用的模型 ID；留空表示使用成人 Provider 默认模型。",
            },
        })



_runtime_overrides = contextvars.ContextVar("h3_ai_runtime_overrides", default={})


def set_runtime_overrides(overrides: dict | None):
    """Temporarily inject the immutable config snapshot of one durable task."""
    return _runtime_overrides.set(copy.deepcopy(overrides or {}))



def runtime_overrides() -> dict:
    """Return a copy suitable for propagating a task snapshot to a thread."""
    return copy.deepcopy(_runtime_overrides.get() or {})


def reset_runtime_overrides(token) -> None:
    _runtime_overrides.reset(token)


# ---------------------------------------------------------------------------
# SQLite integration
# ---------------------------------------------------------------------------

def _store():
    import studio_store

    return studio_store


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _validate_config(operation_key: str, config: dict) -> None:
    item = next((op for op in OPERATIONS if op["key"] == operation_key), None)
    if item is None:
        raise ValueError(f"未知 AI 操作：{operation_key}")
    fields = item.get("fields", {})
    for key, value in (config or {}).items():
        field = fields.get(key)
        if field is None:
            continue
        expected = field.get("type")
        if expected == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise ValueError(f"{key} 必须是数字")
        if expected == "int_or_null" and value is not None and (
            isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError(f"{key} 必须是整数或 null")
        if expected == "bool" and not isinstance(value, bool):
            raise ValueError(f"{key} 必须是 true/false")
        if expected == "string" and not isinstance(value, str):
            raise ValueError(f"{key} 必须是字符串")
        if expected == "object" and not isinstance(value, dict):
            raise ValueError(f"{key} 必须是 JSON 对象")
        if expected == "array" and not isinstance(value, list):
            raise ValueError(f"{key} 必须是 JSON 数组")


def defaults_for(operation_key: str) -> dict:
    """Return the default configuration for one operation."""
    item = next((op for op in OPERATIONS if op["key"] == operation_key), None)
    if item is None:
        return {}
    return {
        field_name: copy.deepcopy(field.get("default"))
        for field_name, field in item.get("fields", {}).items()
    }


def get(operation_key: str, user: dict | None = None) -> dict:
    """Resolve effective configuration: defaults <- global <- user override."""
    merged = defaults_for(operation_key)
    try:
        rows = _store().list_ai_operation_configs(user)
        if user is None:
            try:
                user = _store().current_user()
            except Exception:
                user = None
        if user and user.get("role") == "admin":
            own_id = user.get("id")
            rows = [r for r in rows
                    if r.get("user_id") is None or r.get("user_id") == own_id]
    except Exception:
        return merged
    # Global rows are applied before user rows so a user override wins.
    rows = sorted(rows, key=lambda row: row.get("user_id") is None)
    for row in rows:
        if row.get("operation_key") != operation_key or not row.get("is_active"):
            continue
        merged = _deep_merge(merged, row.get("config") or {})
    task_override = (_runtime_overrides.get() or {}).get(operation_key)
    if isinstance(task_override, dict):
        merged = _deep_merge(merged, task_override)
    return merged


def definitions(user: dict | None = None, include_effective: bool = True) -> list[dict]:
    """Return manifest entries annotated with effective/current values."""
    try:
        rows = _store().list_ai_operation_configs(user)
    except Exception:
        rows = []
    by_key: dict[str, list[dict]] = {}
    for row in rows:
        by_key.setdefault(row.get("operation_key", ""), []).append(row)

    out = []
    for item in OPERATIONS:
        op = copy.deepcopy(item)
        key = op["key"]
        op["defaults"] = defaults_for(key)
        op["current"] = get(key, user)
        op["overrides"] = [
            {
                "id": row.get("id"),
                "user_id": row.get("user_id"),
                "scope": "user" if row.get("user_id") is not None else "global",
                "config": row.get("config") or {},
                "is_active": bool(row.get("is_active")),
                "updated_at": row.get("updated_at"),
            }
            for row in by_key.get(key, [])
        ]
        op["has_override"] = bool(op["overrides"])
        if include_effective:
            op["effective"] = op["current"]
        else:
            op.pop("current", None)
        out.append(op)
    return out


def save(operation_key: str, config: dict, user: dict | None = None,
         scope: str | None = None) -> dict:
    """Persist an override for an operation."""
    if not isinstance(config, dict):
        try:
            config = json.loads(config)
        except (TypeError, ValueError):
            raise ValueError("AI 操作配置必须是 JSON 对象")
        if not isinstance(config, dict):
            raise ValueError("AI 操作配置必须是 JSON 对象")
    if operation_key not in {op["key"] for op in OPERATIONS}:
        raise ValueError(f"未知 AI 操作：{operation_key}")
    _validate_config(operation_key, config)
    return _store().upsert_ai_operation_config(
        {
            "operation_key": operation_key,
            "config": config,
            "scope": scope,
            "is_active": True,
        },
        user,
    )


def reset(operation_key: str, user: dict | None = None,
          scope: str | None = None) -> dict:
    _store().reset_ai_operation_config(operation_key, user, scope)
    return {"operation_key": operation_key, "config": defaults_for(operation_key)}


# Convenience wrappers used by runtime modules.

def llm_call_options(user: dict | None = None) -> dict:
    return get("llm_client", user)


def prompt_rewrite_options(user: dict | None = None) -> dict:
    return get("prompt_rewrite", user)


def h3_options(user: dict | None = None) -> dict:
    return get("h3_generation", user)


def drama_options(user: dict | None = None) -> dict:
    return get("drama_pipeline", user)


def asset_options(user: dict | None = None) -> dict:
    return get("drama_asset_generation", user)


def extension_options(user: dict | None = None) -> dict:
    return get("extension_pipeline", user)


def image_options(user: dict | None = None) -> dict:
    return get("image_client", user)


def random_market_options(user: dict | None = None) -> dict:
    return get("random_market", user)
