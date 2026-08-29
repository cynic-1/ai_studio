from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import select

import ai_config

from .db import StudioConfigProfile, StudioProject, dumps, loads, new_id, now, session_scope


CREATIVE_DEFAULTS: dict[str, Any] = {
    "creative": {
        "default_aspect": "16:9",
        "default_resolution": "1152x640",
        "default_duration": 7.3,
        "default_style": "cinematic",
        "auto_optimize_prompt": True,
        "story_confirmation_gates": True,
    },
    "timeline": {
        "transition": "cut",
        "transition_seconds": 0.35,
        "original_audio_gain": 1.0,
        "subtitle_enabled": True,
        "subtitle_burn_in": True,
    },
    "export": {
        "container": "mp4",
        "video_codec": "libx264",
        "audio_codec": "aac",
        "crf": 18,
        "preview_height": 360,
    },
    "runtime": {
        "gpu_slots": 1,
        "task_lease_seconds": 60,
        "max_task_attempts": 3,
        "poll_seconds": 2,
    },
    "appearance": {"theme": "dark", "advanced_mode": False},
}


def _merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _drop_path(config: dict, dotted: str) -> bool:
    """Delete one dotted path from ``config``. Returns True when it existed."""
    parts = [part for part in str(dotted or "").split(".") if part]
    if not parts or len(parts) > 8:
        raise ValueError(f"非法的配置路径：{dotted!r}")
    node = config
    for part in parts[:-1]:
        if not isinstance(node, dict) or not isinstance(node.get(part), dict):
            return False
        node = node[part]
    if not isinstance(node, dict) or parts[-1] not in node:
        return False
    del node[parts[-1]]
    # Collapse containers the user no longer overrides at all.
    for index in range(len(parts) - 1, 0, -1):
        parent = config
        for part in parts[:index - 1]:
            parent = parent[part]
        if not parent[parts[index - 1]]:
            del parent[parts[index - 1]]
        else:
            break
    return True


def schema() -> dict:
    operation_groups = []
    for op in ai_config.OPERATIONS:
        fields = []
        for key, field in op.get("fields", {}).items():
            field_type = field.get("type", "string")
            help_text = field.get("help", "")
            fields.append({
                "key": key,
                "label": help_text.split("。")[0] or key.replace("_", " "),
                "type": field_type,
                "widget": {
                    "bool": "switch", "number": "number", "int_or_null": "number",
                    "array": "tags", "object": "key-value", "string": "text",
                }.get(field_type, "text"),
                "default": copy.deepcopy(field.get("default")),
                "help": help_text,
            })
        operation_groups.append({
            "key": op["key"], "name": op["name"], "group": op["group"],
            "description": op["description"], "fields": fields,
        })
    return {
        "version": 1,
        "groups": [
            {"key": "creative", "name": "创作默认值", "fields": [
                {"key": "default_resolution", "label": "默认分辨率", "widget": "select", "options": ["1920x1080", "1152x640", "864x480", "720x1280"]},
                {"key": "default_duration", "label": "默认镜头时长", "widget": "number", "min": 4, "max": 15, "unit": "秒"},
                {"key": "auto_optimize_prompt", "label": "自动优化提示词", "widget": "switch"},
                {"key": "story_confirmation_gates", "label": "故事阶段需要确认", "widget": "switch"},
            ]},
            {"key": "timeline", "name": "时间线与字幕", "fields": [
                {"key": "transition", "label": "默认转场", "widget": "select", "options": ["cut", "fade", "black"]},
                {"key": "transition_seconds", "label": "转场时长", "widget": "number", "min": 0, "max": 2, "unit": "秒"},
                {"key": "subtitle_enabled", "label": "启用字幕", "widget": "switch"},
                {"key": "subtitle_burn_in", "label": "字幕烧录", "widget": "switch"},
            ]},
            {"key": "export", "name": "导出", "fields": [
                {"key": "crf", "label": "画质 CRF", "widget": "number", "min": 14, "max": 30},
                {"key": "preview_height", "label": "代理预览高度", "widget": "number", "min": 240, "max": 720},
            ]},
        ],
        "operations": operation_groups,
        "precedence": ["builtin", "system", "user", "preset", "project", "task"],
    }


def _leaf_paths(config: dict, prefix: str = "") -> list[str]:
    """Dotted paths of every leaf a profile actually sets."""
    paths: list[str] = []
    for key, value in (config or {}).items():
        path = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            paths.extend(_leaf_paths(value, f"{path}."))
        else:
            paths.append(path)
    return paths


def effective(user: dict, project_id: str | None = None, task_override: dict | None = None) -> dict:
    config = copy.deepcopy(CREATIVE_DEFAULTS)
    config["operations"] = {op["key"]: ai_config.get(op["key"], user) for op in ai_config.OPERATIONS}
    sources = {"builtin": True}
    overrides: list[str] = []
    with session_scope() as session:
        profiles = list(session.scalars(select(StudioConfigProfile).where(
            (StudioConfigProfile.scope == "system") | (StudioConfigProfile.owner_id == user.get("id"))
        )).all())
        order = {"system": 0, "user": 1, "preset": 2, "project": 3}
        for profile in sorted(profiles, key=lambda p: order.get(p.scope, 99)):
            if profile.scope == "project" and profile.project_id != project_id:
                continue
            if profile.scope == "preset" and project_id:
                project = session.get(StudioProject, project_id)
                preset_id = loads(project.config_json, {}).get("preset_id") if project else None
                if preset_id != profile.id:
                    continue
            profile_config = loads(profile.config_json, {})
            config = _merge(config, profile_config)
            sources[profile.scope] = profile.id
            # ``sources.user`` only says a row exists — it may be empty. The UI
            # needs the precise per-field list to know what it can give back.
            if profile.scope == "user":
                overrides = _leaf_paths(profile_config)
        if project_id:
            project = session.get(StudioProject, project_id)
            if project:
                config = _merge(config, loads(project.config_json, {}))
                sources["project"] = project.id
    if task_override:
        config = _merge(config, task_override)
        sources["task"] = True
    return {"config": config, "sources": sources, "overrides": overrides}


def save_profile(user: dict, payload) -> dict:
    if payload.scope == "system" and user.get("role") != "admin":
        raise PermissionError("只有管理员可以修改系统配置")
    if payload.scope == "project" and not payload.project_id:
        raise ValueError("项目配置必须指定 project_id")
    with session_scope() as session:
        owner_id = None if payload.scope == "system" else user.get("id")
        query = select(StudioConfigProfile).where(
            StudioConfigProfile.scope == payload.scope,
            StudioConfigProfile.owner_id == owner_id,
            StudioConfigProfile.project_id == payload.project_id,
            StudioConfigProfile.name == payload.name,
        )
        profile = session.scalar(query)
        if profile and payload.version is not None and profile.version != payload.version:
            raise RuntimeError("配置已被其他页面更新，请刷新后重试")
        if not profile:
            profile = StudioConfigProfile(
                id=new_id("config"), owner_id=owner_id, scope=payload.scope,
                project_id=payload.project_id, name=payload.name, config_json="{}",
            )
            session.add(profile)
        stored = loads(profile.config_json, {})
        merged = _merge(stored, payload.config) if payload.merge else copy.deepcopy(payload.config)
        removed = [_drop_path(merged, path) for path in (payload.unset or [])]
        profile.config_json = dumps(merged)
        profile.version = int(profile.version or 0) + 1
        profile.updated_at = now()
        session.flush()
        final_config = loads(profile.config_json, {})
        result = {"id": profile.id, "name": profile.name, "scope": profile.scope,
                  "project_id": profile.project_id, "version": profile.version,
                  "config": final_config, "removed": removed.count(True)}
    # Keep the proven legacy adapters and the new schema-driven UI on one
    # source of truth while the domain algorithms are migrated incrementally.
    # Read from the freshly stored profile (not the request) so a partial
    # ``merge=True`` patch cannot shrink a legacy operation override down to the
    # keys that happened to change in this request.
    if payload.scope in ("system", "user"):
        scope = "global" if payload.scope == "system" else "user"
        for operation_key, operation_config in (final_config.get("operations") or {}).items():
            if operation_key in {item["key"] for item in ai_config.OPERATIONS}:
                ai_config.save(operation_key, operation_config, user, scope)
    return result
