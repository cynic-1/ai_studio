from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import secrets
import shutil
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

import comfyui_client as cc
import drama as dr
import extensions as ext
import image_gen as image_provider
import h3_capabilities
import prompt_enhancer as prompt_provider
import studio_store as legacy_store

from . import __version__, config_service, provider_models, tasks
from .auth import AdminUser, User, csrf_guard
from .db import (
    PROJECT_MEDIA_DIR, StudioAsset, StudioProject, StudioTimeline, dumps, init_schema,
    loads, new_id, now, session_scope, visible_project,
)
from .schemas import (
    ConfigProfilePut, H3PromptValidateInput, ProjectCreate, ProjectPatch, TaskCreate,
    TimelinePatch,
)


FRONTEND_DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"
ALLOWED_KINDS = {"reference", "reference_audio", "first_frame", "last_frame", "character", "location", "prop", "audio", "generated_video", "subtitle"}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    legacy_store.init_db()
    init_schema()
    yield


app = FastAPI(
    title="H3 Studio API", version=__version__, lifespan=lifespan,
    description="项目制本地 AI 视频创作工作台",
)


@app.get("/api/v2/h3/capabilities")
def h3_model_capabilities(user: User):
    """Single source of truth for H3 UI guidance and integrations."""
    return h3_capabilities.public_capabilities()


@app.post("/api/v2/h3/validate")
def h3_prompt_validation(payload: H3PromptValidateInput, request: Request, user: User):
    csrf_guard(request)
    return h3_capabilities.validate_prompt(
        payload.prompt, mode=payload.mode, duration=payload.duration,
        ref_images=payload.ref_images, ref_videos=payload.ref_videos,
        ref_audios=payload.ref_audios,
    )


def problem(status: int, code: str, summary: str, detail=None, *, retryable=False, actions=None, trace_id=None):
    return JSONResponse(status_code=status, media_type="application/problem+json", content={
        "type": f"https://h3.studio/problems/{code}", "status": status, "code": code,
        "summary": summary, "detail": detail or summary, "field_errors": [],
        "retryable": retryable, "suggested_actions": actions or [],
        "trace_id": trace_id or secrets.token_hex(6),
    })


def ensure_csrf(request: Request, response: Response) -> str:
    """Return the current double-submit token, creating it for migrated sessions."""
    token = request.cookies.get("h3_csrf") or secrets.token_urlsafe(24)
    if not request.cookies.get("h3_csrf"):
        secure = os.environ.get("H3_COOKIE_SECURE", "0") == "1"
        response.set_cookie(
            "h3_csrf", token, httponly=False, samesite="lax", secure=secure,
            max_age=max(60, int(float(os.environ.get("H3_SESSION_DAYS", "7")) * 86400)), path="/",
        )
    return token


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError):
    body = problem(422, "validation_error", "输入内容不完整或格式不正确")
    body.body = json.dumps({**json.loads(body.body), "field_errors": [
        {"field": ".".join(str(x) for x in error["loc"]), "message": error["msg"]}
        for error in exc.errors()
    ]}, ensure_ascii=False).encode()
    body.headers["content-length"] = str(len(body.body))
    return body


@app.exception_handler(ValueError)
async def value_error(_request: Request, exc: ValueError):
    return problem(400, "invalid_operation", str(exc))


@app.exception_handler(PermissionError)
async def permission_error(_request: Request, exc: PermissionError):
    return problem(403, "forbidden", str(exc))


@app.exception_handler(HTTPException)
async def http_error(_request: Request, exc: HTTPException):
    return problem(exc.status_code, "http_error", str(exc.detail))


@app.exception_handler(Exception)
async def unexpected_error(_request: Request, exc: Exception):
    return problem(500, "internal_error", "系统处理失败", retryable=True,
                   actions=["稍后重试", "如持续失败，请在任务技术详情中查看追踪信息"])


def project_out(project: StudioProject, cover_asset: StudioAsset | None = None) -> dict:
    return {
        "id": project.id, "name": project.name, "kind": project.kind, "status": project.status,
        "cover_asset_id": project.cover_asset_id,
        "cover_url": f"/api/v2/assets/{project.cover_asset_id}/file" if project.cover_asset_id else None,
        "cover_mime_type": cover_asset.mime_type if cover_asset else None,
        "legacy_type": project.legacy_type,
        "legacy_id": project.legacy_id, "config": loads(project.config_json, {}),
        "document": loads(project.document_json, {}), "created_at": project.created_at,
        "updated_at": project.updated_at,
    }


def _match_asset_version(asset: dict, version_param: str) -> dict | None:
    try:
        target = float(version_param)
    except (TypeError, ValueError):
        return None
    for version in asset.get("versions", []):
        try:
            if abs(float(version.get("version", 0)) - target) < 1e-6:
                return version
        except (TypeError, ValueError):
            continue
    return None


def asset_out(asset: StudioAsset) -> dict:
    # A regenerated shot reuses the same StudioAsset row and file path.  Add
    # the local file mtime as a cache key so browsers do not keep showing the
    # previous video after a successful regeneration.
    cache_version = asset.created_at
    try:
        local_path = Path(asset.file_uri)
        if local_path.is_file():
            cache_version = local_path.stat().st_mtime_ns
    except (OSError, ValueError):
        pass
    return {
        "id": asset.id, "project_id": asset.project_id, "kind": asset.kind, "name": asset.name,
        "mime_type": asset.mime_type, "metadata": loads(asset.metadata_json, {}),
        "provenance": loads(asset.provenance_json, {}), "created_at": asset.created_at,
        "url": f"/api/v2/assets/{asset.id}/file?v={cache_version}",
    }


@app.get("/api/v2/health")
def health(response: Response):
    response.headers["X-H3-Studio-Version"] = __version__
    return {"ok": True, "version": __version__}


@app.get("/api/v2/readiness")
def readiness(user: User):
    llm = prompt_provider.llm_available()
    image = image_provider.image_gen_available()
    comfy = cc.server_alive()
    return {
        "ready": comfy,
        "services": {
            "video": {"ready": comfy, "label": "视频引擎", "message": "可以生成视频" if comfy else "ComfyUI 暂不可用"},
            "creative": {"ready": llm, "label": "创意助手", "message": "可以优化提示词与剧本" if llm else "未配置 LLM，将使用规则模板或禁用剧本功能"},
            "image": {"ready": image, "label": "资产绘制", "message": "可以生成人物与场景图" if image else "未配置图像 Provider，可改为上传素材"},
        },
    }


@app.post("/api/v2/auth/login")
def login(payload: dict, response: Response):
    user = legacy_store.verify_login(payload.get("username", ""), payload.get("password", ""))
    if not user:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    session = legacy_store.create_session(user["id"])
    csrf = secrets.token_urlsafe(24)
    secure = os.environ.get("H3_COOKIE_SECURE", "0") == "1"
    response.set_cookie("h3_session", session["token"], httponly=True, samesite="lax", secure=secure,
                        max_age=max(60, int(session["expires_at"] - now())), path="/")
    response.set_cookie("h3_csrf", csrf, httponly=False, samesite="lax", secure=secure,
                        max_age=max(60, int(session["expires_at"] - now())), path="/")
    return {"user": user, "csrf_token": csrf, "expires_at": session["expires_at"]}


@app.get("/api/v2/auth/me")
def me(request: Request, response: Response, user: User):
    return {"user": user, "csrf_token": ensure_csrf(request, response)}


@app.get("/api/v2/auth/csrf")
def refresh_csrf(request: Request, response: Response, user: User):
    return {"csrf_token": ensure_csrf(request, response)}


@app.post("/api/v2/auth/logout")
def logout(request: Request, response: Response, user: User):
    csrf_guard(request)
    token = request.cookies.get("h3_session") or request.cookies.get("h3_token") or ""
    if token:
        legacy_store.revoke_session(token)
    response.delete_cookie("h3_session", path="/")
    response.delete_cookie("h3_csrf", path="/")
    return {"ok": True}


@app.get("/api/v2/projects")
def list_projects(user: User, kind: str | None = None):
    with session_scope() as session:
        stmt = select(StudioProject).where(StudioProject.deleted_at.is_(None)).order_by(StudioProject.updated_at.desc())
        if user.get("role") != "admin":
            stmt = stmt.where(StudioProject.owner_id == user.get("id"))
        if kind:
            stmt = stmt.where(StudioProject.kind == kind)
        project_items = session.scalars(stmt).all()
        cover_ids = {item.cover_asset_id for item in project_items if item.cover_asset_id}
        covers = {asset.id: asset for asset in session.scalars(
            select(StudioAsset).where(StudioAsset.id.in_(cover_ids))
        ).all()} if cover_ids else {}
        projects = [project_out(item, covers.get(item.cover_asset_id)) for item in project_items]
    active = tasks.list_tasks(user, limit=200)
    by_project = {}
    for task in active:
        if task["status"] not in tasks.TERMINAL and task["project_id"] not in by_project:
            by_project[task["project_id"]] = task
    for item in projects:
        item["active_task"] = by_project.get(item["id"])
    return {"projects": projects}


@app.post("/api/v2/projects", status_code=201)
def create_project(payload: ProjectCreate, request: Request, user: User):
    csrf_guard(request)
    project_id = new_id("project")
    config = config_service.effective(user).get("config", {})
    config = config_service._merge(config, payload.config)
    if payload.template:
        config["template"] = payload.template
    with session_scope() as session:
        project = StudioProject(
            id=project_id, owner_id=user.get("id"), name=payload.name.strip(), kind=payload.kind,
            status="draft", config_json=dumps(config), document_json="{}",
        )
        session.add(project)
        session.add(StudioTimeline(id=new_id("timeline"), project_id=project_id))
        session.flush()
        return project_out(project)


@app.get("/api/v2/projects/{project_id}")
def get_project(project_id: str, user: User):
    with session_scope() as session:
        project = visible_project(session, project_id, user)
        if not project: raise HTTPException(404, "项目不存在")
        project_assets = session.scalars(select(StudioAsset).where(StudioAsset.project_id == project_id).order_by(StudioAsset.created_at.desc())).all()
        cover_asset = next((asset for asset in project_assets if asset.id == project.cover_asset_id), None)
        result = project_out(project, cover_asset)
        result["assets"] = [asset_out(x) for x in project_assets]
        timeline = session.scalar(select(StudioTimeline).where(StudioTimeline.project_id == project_id))
        result["timeline"] = {"version": timeline.version, **loads(timeline.timeline_json, {})} if timeline else None
    if result.get("legacy_type") == "drama" and result.get("legacy_id"):
        try:
            result["story"] = dr.get_project(result["legacy_id"], user)
            result["story"]["consistency_summary"] = dr.consistency_audit(
                result["legacy_id"], apply=False)
        except Exception as exc:
            result["story_error"] = str(exc)
    result["tasks"] = tasks.list_tasks(user, project_id, 50)
    return result


def _story_data(project_id: str, user: dict) -> tuple[StudioProject, dict]:
    with session_scope() as session:
        project = visible_project(session, project_id, user)
        if not project or project.kind != "story" or not project.legacy_id:
            raise HTTPException(404, "故事项目或分镜不存在")
    return project, dr.get_project(project.legacy_id, user)


def _story_media_response(legacy_id: str, engine_file: str, local_file: str | None = None):
    root = Path(dr.project_dir(legacy_id)).resolve()
    candidates = []
    if local_file:
        candidates.append((root / local_file).resolve())
    raw = Path(engine_file)
    if raw.is_absolute():
        candidates.append(raw.resolve())
    else:
        candidates.append((root / raw).resolve())
    for candidate in candidates:
        if (candidate == root or root in candidate.parents) and candidate.is_file():
            return FileResponse(candidate, media_type=mimetypes.guess_type(candidate.name)[0] or "application/octet-stream")

    normalized = str(engine_file).replace("\\", "/").lstrip("/")
    if not normalized or ".." in Path(normalized).parts:
        raise HTTPException(404, "参考素材不存在")
    parent = Path(normalized).parent.as_posix()
    remote = cc._url("/view?" + urllib.parse.urlencode({
        "filename": Path(normalized).name,
        "subfolder": "" if parent == "." else parent,
        "type": "input",
    }))

    def body():
        try:
            with urllib.request.urlopen(remote, timeout=60) as response:
                while chunk := response.read(1 << 16):
                    yield chunk
        except Exception as exc:
            raise RuntimeError(f"参考素材读取失败：{exc}") from exc

    return StreamingResponse(body(), media_type=mimetypes.guess_type(normalized)[0] or "application/octet-stream")


@app.get("/api/v2/projects/{project_id}/story-assets/{kind}/{target_id}/file")
def story_asset_file(project_id: str, kind: str, target_id: str, user: User,
                     v: float | None = Query(default=None, alias="v")):
    project, story = _story_data(project_id, user)
    groups = {"character": "characters", "location": "locations", "prop": "props"}
    group = groups.get(kind)
    if not group:
        raise HTTPException(404, "故事素材类型不存在")
    entry = next((item for item in (story.get("bible") or {}).get(group, []) if item.get("id") == target_id), None)
    asset = (entry or {}).get("asset") or {}
    if not entry or not (asset.get("file") or asset.get("local")):
        raise HTTPException(404, "故事素材不存在")
    if v is not None:
        for version in asset.get("versions", []):
            try:
                if abs(float(version.get("version", 0)) - v) < 1e-6:
                    asset = version
                    break
            except (TypeError, ValueError):
                continue
    if not (asset.get("file") or asset.get("local")):
        raise HTTPException(404, "故事素材版本不存在")
    return _story_media_response(project.legacy_id, asset.get("file", ""), asset.get("local"))


@app.get("/api/v2/projects/{project_id}/story-assets/{kind}/{target_id}/request")
def story_asset_request(project_id: str, kind: str, target_id: str, user: User):
    project, story = _story_data(project_id, user)
    groups = {"character": ("characters", "char"), "location": ("locations", "loc"),
              "prop": ("props", "prop")}
    mapping = groups.get(kind)
    if not mapping:
        raise HTTPException(404, "故事素材类型不存在")
    group, legacy_kind = mapping
    entry = next((item for item in (story.get("bible") or {}).get(group, [])
                  if item.get("id") == target_id), None)
    if not entry:
        raise HTTPException(404, "故事素材不存在")
    asset = entry.get("asset") or {}
    request_snapshot = asset.get("generation_request")
    if not request_snapshot:
        preview = dr.generate_asset_image(
            project.legacy_id, legacy_kind, target_id, preview_only=True)
        request_snapshot = preview["request"]
        request_snapshot["capture_source"] = "reconstructed_legacy"
        request_snapshot["capture_note"] = (
            "该资产生成时尚未保存原始请求；以下提示词根据角色/场景定义、风格和当前模板重建。"
        )
    candidates = []
    candidate_groups = {
        "character": ("characters", "角色"), "location": ("locations", "场景"),
        "prop": ("props", "道具"),
    }
    for candidate_kind, (candidate_group, label) in candidate_groups.items():
        for item in (story.get("bible") or {}).get(candidate_group, []):
            item_asset = item.get("asset") or {}
            if not (item_asset.get("file") or item_asset.get("local")):
                continue
            token = f"story:{candidate_kind}:{item.get('id')}"
            candidates.append({
                "id": token, "name": item.get("name") or item.get("id"),
                "kind": candidate_kind, "kind_label": label, "source": "story_asset",
                "is_current": candidate_kind == kind and item.get("id") == target_id,
                "url": (f"/api/v2/projects/{project_id}/story-assets/"
                        f"{candidate_kind}/{item.get('id')}/file?v={item_asset.get('version', 0)}"),
            })
    with session_scope() as session:
        project_images = session.scalars(
            select(StudioAsset).where(StudioAsset.project_id == project_id)
            .order_by(StudioAsset.created_at.desc())
        ).all()
        for image in project_images:
            if not image.mime_type.startswith("image/"):
                continue
            candidates.append({
                "id": f"project:{image.id}", "name": image.name,
                "kind": image.kind, "kind_label": "项目图片", "source": "project_asset",
                "is_current": False, "url": f"/api/v2/assets/{image.id}/file",
            })
    candidates.sort(key=lambda item: (not item["is_current"], item["kind_label"], item["name"]))
    # ``image_client`` route resolution may point at a non-active provider
    # (per-step routing in settings); the limit must come from the provider
    # that will actually receive the request, and matches the task-side check
    # in ``backend.tasks._resolve_asset_references``.
    provider_extra = (image_provider.image_config("image_client").get("extra") or {})
    try:
        max_reference_images = max(1, min(16, int(provider_extra.get("max_reference_images", 8))))
    except (TypeError, ValueError):
        max_reference_images = 8
    selected_reference_ids = [
        item.get("id") for item in (request_snapshot.get("references") or []) if item.get("id")
    ]
    versions = []
    for version in asset.get("versions", []):
        if not (version.get("file") or version.get("local")):
            continue
        versions.append({
            **version,
            "url": (f"/api/v2/projects/{project_id}/story-assets/{kind}/{target_id}/file"
                    f"?v={version.get('version', 0)}"),
        })
    return {
        "kind": kind, "target_id": target_id, "name": entry.get("name") or target_id,
        "prompt": (request_snapshot.get("body") or {}).get("prompt", ""),
        "request": request_snapshot,
        "request_history": asset.get("request_history", []),
        "last_failed_request": asset.get("last_failed_request"),
        "qa": asset.get("qa"),
        "candidate_history": asset.get("candidate_history", []),
        "spec_hash": asset.get("spec_hash"),
        "available_references": candidates,
        "selected_reference_ids": selected_reference_ids,
        "max_reference_images": max_reference_images,
        "image_url": (f"/api/v2/projects/{project_id}/story-assets/{kind}/{target_id}/file"
                      f"?v={asset.get('version', 0)}") if asset else None,
        "current_version": asset.get("version", 0),
        "versions": versions,
    }


@app.post("/api/v2/projects/{project_id}/story-assets/{kind}/{target_id}/versions/{version}/select")
def story_asset_select_version(project_id: str, kind: str, target_id: str, version: str,
                               request: Request, user: User):
    csrf_guard(request)
    project, story = _story_data(project_id, user)
    groups = {"character": "characters", "location": "locations", "prop": "props"}
    group = groups.get(kind)
    if not group:
        raise HTTPException(404, "故事素材类型不存在")
    entry = next((item for item in (story.get("bible") or {}).get(group, []) if item.get("id") == target_id), None)
    asset = (entry or {}).get("asset") or {}
    selected = _match_asset_version(asset, version)
    if not entry or not selected:
        raise HTTPException(404, "图片版本不存在")
    expected_hash = (entry.get("_consistency") or {}).get("spec_hash")
    if selected.get("spec_hash") != expected_hash or (selected.get("qa") or {}).get("status") != "passed":
        raise ValueError("该资产版本不匹配当前 Bible 或未通过视觉质检，不能挂载为正式参考图")
    entry["asset"] = {
        **asset,
        "file": selected.get("file"),
        "local": selected.get("local"),
        "version": selected.get("version"),
        "spec_hash": selected.get("spec_hash"),
        "qa": selected.get("qa"),
        "status": "ready",
    }
    dr._save_bible(project.legacy_id, story["bible"])
    return {"ok": True, "version": selected.get("version"), "asset": entry["asset"]}


@app.delete("/api/v2/projects/{project_id}/story-assets/{kind}/{target_id}/versions/{version}")
def story_asset_delete_version(project_id: str, kind: str, target_id: str, version: str,
                               request: Request, user: User):
    csrf_guard(request)
    project, story = _story_data(project_id, user)
    groups = {"character": "characters", "location": "locations", "prop": "props"}
    group = groups.get(kind)
    if not group:
        raise HTTPException(404, "故事素材类型不存在")
    entry = next((item for item in (story.get("bible") or {}).get(group, []) if item.get("id") == target_id), None)
    asset = (entry or {}).get("asset") or {}
    versions = list(asset.get("versions") or [])
    selected = _match_asset_version(asset, version)
    if not entry or not selected:
        raise HTTPException(404, "图片版本不存在")
    remaining = [item for item in versions if item is not selected]
    # 删除本地文件；ComfyUI input 中同名文件作为生成素材保留，不影响项目引用。
    local_rel = selected.get("local")
    if local_rel:
        try:
            local_path = Path(dr.safe_project_path(project.legacy_id, local_rel))
            if local_path.is_file():
                local_path.unlink()
        except (OSError, ValueError):
            pass
    selected_version = selected.get("version")
    current_version = asset.get("version")
    try:
        is_current = (
            selected_version is not None and current_version is not None and
            abs(float(selected_version) - float(current_version)) < 1e-6
        )
    except (ValueError, TypeError):
        is_current = False
    if is_current:
        if remaining:
            def _safe_version(item):
                try:
                    return float(item.get("version", 0))
                except (ValueError, TypeError):
                    return 0.0
            newest = max(remaining, key=_safe_version)
            asset.update({
                "file": newest.get("file"),
                "local": newest.get("local"),
                "version": newest.get("version"),
            })
        else:
            # 最后一个版本也被删除：恢复为“未生成图片”状态，用户可以重新生成。
            asset = {
                "source": "none", "file": None, "local": None,
                "last_failed_request": asset.get("last_failed_request"),
                "request_history": asset.get("request_history", []),
            }
    asset["versions"] = remaining
    entry["asset"] = asset
    dr._save_bible(project.legacy_id, story["bible"])
    return {"ok": True, "version": selected.get("version"),
            "current_version": asset.get("version"), "versions": remaining}


def _story_legacy_id(project_id: str, user: dict) -> str:
    with session_scope() as session:
        project = visible_project(session, project_id, user)
        if not project or project.kind != "story" or not project.legacy_id:
            raise HTTPException(404, "故事项目不存在")
        return project.legacy_id


@app.get("/api/v2/projects/{project_id}/qa-log")
def project_qa_log(project_id: str, user: User, scope: str | None = None,
                   target_id: str | None = None, status: str | None = None,
                   run_id: str | None = None, action: str | None = None,
                   limit: int = Query(default=200, ge=1, le=1000)):
    """Durable visual-QA trail: every judge call, prompt correction, budget
    stop and rescan, newest last. This is the primary bug-hunting surface."""
    legacy_id = _story_legacy_id(project_id, user)
    try:
        result = dr.read_qa_log(legacy_id, scope=scope, target_id=target_id,
                                status=status, run_id=run_id, action=action,
                                limit=limit)
    except ValueError:
        raise HTTPException(404, "故事项目不存在") from None
    result["budget"] = {"max_qa_calls_per_run": dr._qa_budget_limit()}
    try:
        result["attempts"] = {
            key: dr._consistency_attempts(key, default)
            for key, default in (("asset_attempts", 3), ("anchor_attempts", 2),
                                 ("shot_attempts", 2))
        }
    except Exception:
        result["attempts"] = {}
    return result


@app.get("/api/v2/projects/{project_id}/story-file")
def story_file(project_id: str, user: User, path: str = Query(min_length=1)):
    """Serve one file from inside the drama workspace (rejected candidates,
    QA video clips, frames). Strictly constrained to the project directory."""
    legacy_id = _story_legacy_id(project_id, user)
    try:
        full = dr.safe_project_path(legacy_id, path)
    except ValueError:
        raise HTTPException(404, "文件不存在") from None
    target = Path(full)
    if not target.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(target,
                        media_type=mimetypes.guess_type(target.name)[0]
                        or "application/octet-stream")


@app.get("/api/v2/projects/{project_id}/shots/{shot_id}/references/{picture_idx}")
def shot_reference_file(project_id: str, shot_id: str, picture_idx: int, user: User):
    project, story = _story_data(project_id, user)
    shot = next((item for item in story.get("shots", []) if item.get("id") == shot_id), None)
    def _match_picture_idx(item):
        try:
            return int(item.get("picture_idx", -1)) == picture_idx
        except (ValueError, TypeError):
            return False
    reference = next((item for item in (shot or {}).get("ref_pictures", [])
                      if _match_picture_idx(item)), None)
    if not reference or not reference.get("file"):
        raise HTTPException(404, "镜头参考图不存在")
    return _story_media_response(project.legacy_id, reference["file"])


@app.get("/api/v2/projects/{project_id}/shots/{shot_id}/anchor-references/{reference_idx}")
def shot_anchor_reference_file(project_id: str, shot_id: str, reference_idx: int, user: User):
    """Serve a Bible reference used to compose an I2V first-frame anchor."""
    project, story = _story_data(project_id, user)
    shot = next((item for item in story.get("shots", []) if item.get("id") == shot_id), None)
    if not shot:
        raise HTTPException(404, "镜头不存在")
    refs = (shot.get("anchor_keyframe") or {}).get("references") or []
    reference = next((item for item in refs
                      if int(item.get("index", -1)) == reference_idx), None)
    if not reference or not reference.get("file"):
        raise HTTPException(404, "锚点参考图不存在")
    return _story_media_response(project.legacy_id, reference["file"])


@app.get("/api/v2/projects/{project_id}/shots/{shot_id}/request")
def shot_request(project_id: str, shot_id: str, user: User):
    project, story = _story_data(project_id, user)
    shot = next((item for item in story.get("shots", []) if item.get("id") == shot_id), None)
    if not shot:
        raise HTTPException(404, "镜头不存在")
    references = [{
        **ref,
        "url": f"/api/v2/projects/{project_id}/shots/{shot_id}/references/{ref.get('picture_idx')}",
    } for ref in shot.get("ref_pictures", [])]
    anchor_references = [{
        **ref,
        "url": (f"/api/v2/projects/{project_id}/shots/{shot_id}/anchor-references/"
                f"{ref.get('index') or ref.get('picture_idx') or 0}"),
    } for ref in ((shot.get("anchor_keyframe") or {}).get("references") or [])]
    snapshot = shot.get("request_snapshot")
    if not snapshot:
        meta = story.get("meta") or {}
        width, height = meta.get("resolution", [1152, 640])
        seed = int(shot.get("seed") or 0)
        prompt = shot.get("prompt") or shot.get("prompt_zh") or ""
        if shot.get("first_frame_ref"):
            # Preserve the hybrid I2V contract when reconstructing an older
            # snapshot: Picture 1 is the hard first frame, while later pictures
            # are immutable identity/pose references accepted by H3.
            i2v_refs = [r.get("file") for r in references
                        if r.get("file") and int(r.get("picture_idx", 1) or 1) > 1]
            graph = cc.build_t2v_graph(
                prompt, int(width), int(height), float(shot.get("duration", 5)), seed,
                int(meta.get("steps", cc.default_steps())), first_frame=shot.get("first_frame_ref"),
                reference_images=i2v_refs,
                prefix=f"video/MiniMax_H3_{shot_id}",
            )
            snapshot = {
                "capture_source": "reconstructed_legacy",
                "capture_note": "该镜头生成时尚未保存原始请求图；以下内容由已保存的提示词、参数和首帧连续性参考重建。",
                "client_id": "drama-runner", "operation": "MiniMax H3 I2VA (first-frame continuity)",
                "parameters": {"width": width, "height": height, "duration": shot.get("duration"),
                               "steps": meta.get("steps", cc.default_steps()), "seed": seed,
                               "first_frame": shot.get("first_frame_ref")},
                "references": shot.get("ref_pictures", []), "prompt": prompt, "graph": graph,
                "anchor_references": anchor_references,
                "prompt_id": shot.get("prompt_id"),
            }
        else:
            graph = cc.build_r2v_graph(
                prompt, int(width), int(height), float(shot.get("duration", 5)), seed,
                int(meta.get("steps", cc.default_steps())), ref_images=[r.get("file") for r in references if r.get("file")],
                ref_image_size="match", prefix=f"video/MiniMax_H3_{shot_id}",
            )
            snapshot = {
                "capture_source": "reconstructed_legacy",
                "capture_note": "该镜头生成时尚未保存原始请求图；以下内容由已保存的提示词、参数和参考图重建。",
                "client_id": "drama-runner", "operation": "MiniMax H3 Ref2VA",
                "parameters": {"width": width, "height": height, "duration": shot.get("duration"),
                               "steps": meta.get("steps", cc.default_steps()), "seed": seed, "ref_image_size": "match"},
                "references": shot.get("ref_pictures", []), "prompt": prompt, "graph": graph,
                "anchor_references": anchor_references,
                "prompt_id": shot.get("prompt_id"),
            }
    # Snapshots written before anchor provenance was added remain readable and
    # are enriched from the durable keyframe metadata on the way out.  Exact
    # snapshots contain file metadata but not API URLs, so normalize both forms
    # for the audit panel.
    snapshot.setdefault("anchor_references", anchor_references)
    snapshot_anchor_references = [{
        **ref,
        "url": (f"/api/v2/projects/{project_id}/shots/{shot_id}/anchor-references/"
                f"{ref.get('index') or ref.get('picture_idx') or index}"),
    } for index, ref in enumerate(snapshot.get("anchor_references") or [], 1)]
    return {
        "shot_id": shot_id, "status": shot.get("status"),
        "prompt": snapshot.get("prompt") or shot.get("prompt") or "",
        "prompt_zh": shot.get("prompt_zh") or "",
        "request": snapshot, "references": references,
        "anchor_references": snapshot_anchor_references,
        "request_history": shot.get("request_history", []),
    }


def _shot_keyframe_path(entry: Any) -> str:
    """Keyframes are stored as project-relative paths.

    The UI round-trips whatever it renders, so a view-model shape may come back
    here; anything that is not a path inside the project is a 400, not the 500
    ``drama.edit_shot`` used to raise from ``os.path.join``.
    """
    if isinstance(entry, str) and entry.strip():
        return entry.strip()
    if isinstance(entry, dict):
        for key in ("local", "file", "path"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    raise ValueError("关键帧必须是项目内的图片路径")


@app.post("/api/v2/projects/{project_id}/shots/{shot_id}/edit")
def story_shot_edit(project_id: str, shot_id: str, payload: dict[str, Any],
                    request: Request, user: User):
    """Edit a shot through the V3 API without falling back to legacy routes."""
    csrf_guard(request)
    project, _story = _story_data(project_id, user)
    allowed = {
        "action", "action_en", "camera", "duration", "dialogue", "character_ids",
        "props", "director_notes", "eyelines", "seating", "keyframes", "story_en",
        "visual_en", "psychology_en", "dialogue_direction_en",
    }
    patch = {key: value for key, value in payload.items() if key in allowed}
    if "keyframes" in patch:
        patch["keyframes"] = [_shot_keyframe_path(item)
                              for item in (patch["keyframes"] or [])]
    if not patch:
        raise ValueError("没有可保存的镜头修改")
    return dr.edit_shot(project.legacy_id, shot_id, patch)


@app.post("/api/v2/projects/{project_id}/shots/{shot_id}/keyframes")
async def story_shot_keyframe(project_id: str, shot_id: str, request: Request,
                              user: User, file: UploadFile = File(...)):
    """Attach a keyframe image through the V3 API."""
    csrf_guard(request)
    project, _story = _story_data(project_id, user)
    data = await file.read()
    if not data:
        raise ValueError("关键帧图片为空")
    if len(data) > 30 * 1024 * 1024:
        raise ValueError("关键帧图片不能超过 30MB")
    return dr.upload_shot_keyframe(project.legacy_id, shot_id, data,
                                   file.filename or "keyframe.png")


@app.get("/api/v2/projects/{project_id}/shots/{shot_id}/keyframes/{index}/file")
def story_shot_keyframe_file(project_id: str, shot_id: str, index: int, user: User):
    """Serve one attached keyframe of a shot.

    The legacy runner stores keyframes as project-relative paths, which the
    browser cannot resolve from ``/projects/<id>``; without this route the
    reference tab showed nothing but broken images.
    """
    project, story = _story_data(project_id, user)
    shot = next((item for item in story.get("shots", []) if item.get("id") == shot_id), None)
    if not shot:
        raise HTTPException(404, "分镜不存在")
    frames = shot.get("keyframes") or []
    if not 0 <= index < len(frames):
        raise HTTPException(404, "关键帧不存在")
    entry = frames[index]
    relative = entry if isinstance(entry, str) else (entry or {}).get("local") or (entry or {}).get("file")
    if not relative:
        raise HTTPException(404, "关键帧没有可读取的文件")
    return _story_media_response(project.legacy_id, "", str(relative))


@app.get("/api/v2/projects/{project_id}/shots/{shot_id}/anchor-keyframe")
def story_shot_anchor_keyframe(project_id: str, shot_id: str, user: User,
                               version: str | None = Query(default=None)):
    """Serve the selected lossless anchor from inside the legacy project."""
    project, story = _story_data(project_id, user)
    shot = next((item for item in story.get("shots", []) if item.get("id") == shot_id), None)
    current = (shot or {}).get("anchor_keyframe") or {}
    candidates = [current, *((shot or {}).get("anchor_keyframe_versions") or [])]
    anchor = (next((item for item in candidates if item.get("cache_key") == version), None)
              if version else current) or {}
    local = anchor.get("local")
    if not local:
        raise HTTPException(404, "当前镜头还没有高清锚点")
    return _story_media_response(project.legacy_id, local, local)


@app.post("/api/v2/projects/{project_id}/shots/{shot_id}/anchor-keyframe/select")
def story_shot_anchor_select(project_id: str, shot_id: str, payload: dict[str, Any],
                             request: Request, user: User):
    csrf_guard(request)
    project, _story = _story_data(project_id, user)
    cache_key = str(payload.get("cache_key") or "")
    if not cache_key:
        raise ValueError("缺少锚点候选版本")
    return dr.select_shot_anchor_keyframe(project.legacy_id, shot_id, cache_key)


def _sync_story_render_settings(project: StudioProject, config: dict) -> None:
    """Mirror the project-level render choice into the legacy story runner."""
    if project.kind != "story" or not project.legacy_id:
        return
    creative = (config.get("creative") or {})
    resolution = creative.get("default_resolution")
    steps = creative.get("default_steps")
    if resolution or steps is not None:
        dr.update_project_render_settings(project.legacy_id, resolution, steps)


@app.post("/api/v2/projects/{project_id}/config/revert-defaults")
def revert_project_config(project_id: str, request: Request, user: User):
    """Re-snapshot a project's config from the user's *current* defaults.

    ``create_project`` freezes the effective config into the project, and the
    renderer reads that snapshot — so editing global settings never reached
    projects created earlier. This makes the re-adoption explicit rather than
    silently breaking the "history is immutable" promise.
    """
    csrf_guard(request)
    # Resolved outside the write session: intentionally WITHOUT project_id, so
    # the project layer cannot feed its own stale snapshot back in.
    fresh = config_service.effective(user).get("config", {})
    with session_scope() as session:
        project = visible_project(session, project_id, user)
        if not project: raise HTTPException(404, "项目不存在")
        project.config_json = dumps(fresh)
        _sync_story_render_settings(project, fresh)
        project.updated_at = now()
        session.flush()
        cover_asset = session.get(StudioAsset, project.cover_asset_id) if project.cover_asset_id else None
        return project_out(project, cover_asset)


@app.patch("/api/v2/projects/{project_id}")
def patch_project(project_id: str, payload: ProjectPatch, request: Request, user: User):
    csrf_guard(request)
    with session_scope() as session:
        project = visible_project(session, project_id, user)
        if not project: raise HTTPException(404, "项目不存在")
        if payload.name is not None: project.name = payload.name.strip()
        if payload.status is not None: project.status = payload.status
        if payload.config is not None:
            project.config_json = dumps(payload.config)
            # Keep the legacy story runner in sync with the project-level
            # render choice. This lets the story workspace change resolution
            # after analysis without rebuilding the Bible or script.
            _sync_story_render_settings(project, payload.config)
        if payload.document is not None: project.document_json = dumps(payload.document)
        project.updated_at = now()
        session.flush()
        cover_asset = session.get(StudioAsset, project.cover_asset_id) if project.cover_asset_id else None
        return project_out(project, cover_asset)


@app.delete("/api/v2/projects/{project_id}")
def delete_project(project_id: str, request: Request, user: User):
    csrf_guard(request)
    with session_scope() as session:
        project = visible_project(session, project_id, user)
        if not project: raise HTTPException(404, "项目不存在")
        if any(task["status"] not in tasks.TERMINAL for task in tasks.list_tasks(user, project_id)):
            raise ValueError("项目仍有后台任务，请先停止任务")
        project.deleted_at = project.updated_at = now()
    return {"ok": True, "recoverable": True}


@app.get("/api/v2/projects/{project_id}/assets")
def list_assets(project_id: str, user: User):
    with session_scope() as session:
        if not visible_project(session, project_id, user): raise HTTPException(404, "项目不存在")
        return {"assets": [asset_out(x) for x in session.scalars(select(StudioAsset).where(StudioAsset.project_id == project_id).order_by(StudioAsset.created_at.desc())).all()]}


@app.post("/api/v2/projects/{project_id}/assets", status_code=201)
async def upload_asset(project_id: str, request: Request, user: User,
                       file: UploadFile = File(...), kind: str = Form("reference")):
    csrf_guard(request)
    if kind not in ALLOWED_KINDS:
        raise ValueError("未知素材类型")
    with session_scope() as session:
        if not visible_project(session, project_id, user): raise HTTPException(404, "项目不存在")
    media_type = file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"
    if kind in {"first_frame", "last_frame"} and not media_type.startswith("image/"):
        raise ValueError("首帧和尾帧必须上传图片")
    if kind == "reference" and not media_type.startswith(("image/", "video/")):
        raise ValueError("H3 图片/视频参考只接受图片或视频；音频请选“H3 音频参考”")
    if kind in {"reference_audio", "audio"} and not media_type.startswith("audio/"):
        raise ValueError("该素材用途只接受音频文件")
    if kind == "subtitle" and not (
            Path(file.filename or "").suffix.lower() == ".srt"
            or media_type.startswith("text/")):
        # The renderer burns in SRT via ffmpeg's subtitles filter; anything
        # else selected on the timeline would fail at export time. Reject at
        # upload, where the user can still pick a different file.
        raise ValueError("字幕素材请上传 .srt 文件")
    suffix = Path(file.filename or "asset").suffix.lower()[:10]
    target_dir = PROJECT_MEDIA_DIR / project_id / "assets"
    target_dir.mkdir(parents=True, exist_ok=True)
    asset_id = new_id("asset")
    target = target_dir / f"{asset_id}{suffix}"
    size = 0
    with target.open("wb") as out:
        while chunk := await file.read(1 << 20):
            size += len(chunk)
            if size > 2 * 1024 * 1024 * 1024:
                target.unlink(missing_ok=True)
                raise ValueError("素材超过 2GB")
            out.write(chunk)
    if size == 0:
        target.unlink(missing_ok=True)
        raise ValueError("素材为空")
    metadata = {"size": size}
    if media_type.startswith(("image/", "video/", "audio/")):
        try:
            uploaded = cc.upload_file_path(target, target.name, subfolder=f"h3_studio_v3/{project_id}")
            metadata["comfy_ref"] = f"{uploaded.get('subfolder', '')}/{uploaded['name']}".lstrip("/")
        except Exception as exc:
            metadata["upload_warning"] = f"已保存到项目，但视频引擎暂未接收：{exc}"
    with session_scope() as session:
        asset = StudioAsset(
            id=asset_id, project_id=project_id, owner_id=user.get("id"), kind=kind,
            name=file.filename or target.name, file_uri=str(target),
            mime_type=media_type,
            metadata_json=dumps(metadata), provenance_json=dumps({"source": "upload"}),
        )
        session.add(asset)
        session.flush()
        return asset_out(asset)


def _media_roots() -> list[Path]:
    """The only directories an asset file may legitimately live in.

    The previous check anchored on ``Path(__file__).parents[2]``, i.e. whatever
    tree the app happens to be checked out into. That whitelisted far too much
    (``.venv``, ``data/studio.sqlite3``, any sibling project) *and* still refused
    to serve a deployment that uses the documented ``H3_PROJECT_MEDIA_DIR`` to
    keep media elsewhere. Three roots are genuinely in use — v3 project media,
    the legacy drama workspace, and the 续写 extensions store — so each is
    referenced through its owning module rather than guessed at.
    """
    return [Path(PROJECT_MEDIA_DIR).resolve(), Path(dr.PROJECTS).resolve(),
            Path(ext.ROOT).resolve()]


def _within_media_roots(path: Path) -> bool:
    return any(path == root or root in path.parents for root in _media_roots())


@app.get("/api/v2/assets/{asset_id}/file")
def asset_file(asset_id: str, user: User):
    with session_scope() as session:
        asset = session.get(StudioAsset, asset_id)
        if not asset: raise HTTPException(404, "素材不存在")
        project = visible_project(session, asset.project_id, user)
        if not project: raise HTTPException(404, "素材不存在")
        uri, name, media_type = asset.file_uri, asset.name, asset.mime_type
    if uri.startswith("comfy://"):
        remote = cc._url("/view?" + uri.removeprefix("comfy://"))
        def body():
            with urllib.request.urlopen(remote, timeout=60) as response:
                while chunk := response.read(1 << 16): yield chunk
        return StreamingResponse(body(), media_type=media_type)
    if uri.startswith("legacy-generation://"):
        raise HTTPException(404, "旧记录没有可用输出文件")
    path = Path(uri).resolve()
    if not _within_media_roots(path) or not path.is_file():
        raise HTTPException(404, "素材文件不存在")
    return FileResponse(path, media_type=media_type, filename=name, content_disposition_type="inline")


@app.get("/api/v2/projects/{project_id}/timeline")
def get_timeline(project_id: str, user: User):
    with session_scope() as session:
        if not visible_project(session, project_id, user): raise HTTPException(404, "项目不存在")
        timeline = session.scalar(select(StudioTimeline).where(StudioTimeline.project_id == project_id))
        if not timeline: raise HTTPException(404, "时间线不存在")
        return {"id": timeline.id, "version": timeline.version, **loads(timeline.timeline_json, {})}


@app.patch("/api/v2/projects/{project_id}/timeline")
def patch_timeline(project_id: str, payload: TimelinePatch, request: Request, user: User):
    csrf_guard(request)
    with session_scope() as session:
        if not visible_project(session, project_id, user): raise HTTPException(404, "项目不存在")
        timeline = session.scalar(select(StudioTimeline).where(StudioTimeline.project_id == project_id))
        if not timeline:
            raise HTTPException(404, "时间线不存在")
        if timeline.version != payload.version:
            raise HTTPException(409, "时间线已在其他页面修改，请刷新后重试")
        data = payload.model_dump(exclude={"version"})
        timeline.timeline_json = dumps(data)
        timeline.version += 1
        timeline.updated_at = now()
        return {"id": timeline.id, "version": timeline.version, **data}


@app.post("/api/v2/projects/{project_id}/tasks", status_code=202)
def create_project_task(project_id: str, payload: TaskCreate, request: Request, user: User):
    csrf_guard(request)
    return tasks.create_task(project_id, user, payload.operation, payload.inputs, payload.config_overrides)


@app.get("/api/v2/tasks")
def task_list(user: User, project_id: str | None = None, limit: int = 100):
    return {"tasks": tasks.list_tasks(user, project_id, limit)}


@app.get("/api/v2/tasks/{task_id}")
def task_detail(task_id: str, user: User):
    result = tasks.get_task(task_id, user)
    if not result: raise HTTPException(404, "任务不存在")
    return result


@app.post("/api/v2/tasks/{task_id}/cancel")
def task_cancel(task_id: str, request: Request, user: User):
    csrf_guard(request)
    return tasks.request_cancel(task_id, user)


@app.post("/api/v2/tasks/{task_id}/retry", status_code=202)
def task_retry(task_id: str, request: Request, user: User):
    csrf_guard(request)
    return tasks.retry_task(task_id, user)


@app.get("/api/v2/events")
async def task_events(request: Request, user: User, after: int = Query(0, ge=0)):
    # EventSource reconnects with the last delivered event in the
    # ``Last-Event-ID`` header. Ignoring it replayed the whole event log from
    # zero; a delayed old event could then overwrite a task's newer terminal
    # state in the task center.
    last_event_id = request.headers.get("last-event-id")
    try:
        header_cursor = max(0, int(last_event_id)) if last_event_id else 0
    except (TypeError, ValueError):
        header_cursor = 0
    initial_cursor = max(after, header_cursor)

    async def stream():
        cursor = initial_cursor
        while True:
            if await request.is_disconnected(): return
            events = tasks.events_after(user, cursor)
            if events:
                for event in events:
                    cursor = event["id"]
                    yield f"id: {cursor}\nevent: {event['type']}\ndata: {json.dumps(event['payload'], ensure_ascii=False)}\n\n"
            else:
                yield ": heartbeat\n\n"
            await asyncio.sleep(1)
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/v2/config/schema")
def config_schema(user: User):
    return config_service.schema()


@app.get("/api/v2/config/effective")
def config_effective(user: User, project_id: str | None = None):
    return config_service.effective(user, project_id)


@app.put("/api/v2/config/profiles")
def put_profile(payload: ConfigProfilePut, request: Request, user: User):
    csrf_guard(request)
    return config_service.save_profile(user, payload)


@app.get("/api/v2/providers")
def providers(user: User):
    return {"providers": legacy_store.list_providers(include_secrets=False, user=user)}


@app.put("/api/v2/providers")
def put_provider(payload: dict, request: Request, user: User):
    csrf_guard(request)
    return legacy_store.upsert_provider(payload, user)


@app.post("/api/v2/providers/models")
def provider_models_list(payload: dict, request: Request, user: User):
    """Fetch model IDs from a provider without storing or returning its key."""
    csrf_guard(request)
    provider = None
    provider_id = payload.get("provider_id")
    if provider_id:
        try:
            provider_id_int = int(provider_id)
        except (ValueError, TypeError):
            raise HTTPException(400, "provider_id 必须为整数")
        provider = legacy_store.get_provider(provider_id_int, include_secrets=True, user=user)
        if not provider:
            raise HTTPException(404, "Provider 不存在或无权访问")
    kind = (payload.get("kind") or (provider or {}).get("kind") or "llm").strip().lower()
    base_url = (payload.get("base_url") or (provider or {}).get("base_url") or "").strip()
    api_key = payload.get("api_key") or (provider or {}).get("api_key") or ""
    extra = (provider or {}).get("extra") or {}
    endpoint_path = payload.get("endpoint_path") or extra.get("models_endpoint_path") or "/v1/models"
    models = provider_models.discover_models(base_url, api_key, path=str(endpoint_path))
    return {"provider_id": provider.get("id") if provider else None,
            "kind": kind, "models": models, "endpoint_path": endpoint_path}



@app.get("/api/v2/skills")
def skills(user: User):
    return {"skills": legacy_store.list_skill_configs(user=user)}


@app.put("/api/v2/skills/{skill_key}")
def put_skill(skill_key: str, payload: dict, request: Request, user: User):
    csrf_guard(request)
    payload = dict(payload)
    payload["skill_key"] = skill_key
    payload.setdefault("source", "custom")
    payload.setdefault("is_active", True)
    return legacy_store.upsert_skill_config(payload, user)


@app.post("/api/v2/skills/{skill_key}/reset")
def reset_skill(skill_key: str, request: Request, user: User):
    csrf_guard(request)
    return legacy_store.reset_skill_config(skill_key, user)


@app.get("/api/v2/markets")
def markets(user: User):
    return {"markets": legacy_store.list_markets(user)}


@app.put("/api/v2/markets")
def put_market(payload: dict, request: Request, user: User):
    csrf_guard(request)
    return legacy_store.upsert_market(payload, user)


@app.delete("/api/v2/markets/{market_id}")
def delete_market(market_id: int, request: Request, user: User):
    csrf_guard(request)
    legacy_store.delete_market(market_id, user)
    return {"ok": True}


@app.get("/api/v2/projects/{project_id}/exports/{filename}")
def export_file(project_id: str, filename: str, user: User, v: int | None = Query(None, ge=0)):
    with session_scope() as session:
        if not visible_project(session, project_id, user): raise HTTPException(404, "项目不存在")
    if filename not in {"preview.mp4", "final.mp4"}: raise HTTPException(404, "导出文件不存在")
    path = PROJECT_MEDIA_DIR / project_id / "exports" / filename
    if not path.is_file(): raise HTTPException(404, "导出文件不存在")
    # Render results overwrite a fixed filename. When the caller supplied the
    # render's version token the URL is effectively immutable and can be cached
    # hard; otherwise always revalidate so a fresh render is never hidden behind
    # a stale browser cache.
    cache = ("private, max-age=31536000, immutable" if v is not None
             else "private, no-cache")
    return FileResponse(path, media_type="video/mp4", filename=filename,
                        content_disposition_type="inline",
                        headers={"Cache-Control": cache})


if (FRONTEND_DIST / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="frontend-assets")


@app.get("/{path:path}")
def frontend(path: str):
    if path == "api" or path.startswith("api/"):
        raise HTTPException(404, "接口不存在")
    candidate = (FRONTEND_DIST / path).resolve()
    if FRONTEND_DIST.resolve() in candidate.parents and candidate.is_file():
        return FileResponse(candidate, headers={"X-H3-Studio-Version": __version__})
    index = FRONTEND_DIST / "index.html"
    if index.is_file():
        return FileResponse(index, headers={
            "X-H3-Studio-Version": __version__,
            "Cache-Control": "no-store, max-age=0",
        })
    return problem(503, "frontend_not_built", "新版前端尚未构建", "请在 frontend 目录运行 npm install && npm run build")
