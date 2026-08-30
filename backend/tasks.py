from __future__ import annotations

import json
import mimetypes
import os
import secrets
import socket
import sqlite3
import threading
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path

from sqlalchemy import select

import comfyui_client as cc
import drama as dr
import ai_config
import image_gen as ig
import prompt_enhancer as pe
import studio_store as legacy_store

from . import config_service
from . import db as db_module
from .db import (
    PROJECT_MEDIA_DIR, StudioAsset, StudioProject, StudioTask, StudioTaskEvent,
    StudioTimeline, dumps, loads, new_id, now, session_scope,
)
from .render import render_timeline


TERMINAL = {"succeeded", "failed", "cancelled"}
ACTIVE = {"preparing", "waiting_engine", "running", "postprocessing", "cancel_requested"}
WORKER_ID = f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"

# Story analysis replaces the Bible and therefore must not run concurrently
# with any operation that reads or writes the story pipeline.  Without this
# dependency, an asset task can generate files from an intermediate Bible and
# then have the slower analysis task overwrite the final Bible, leaving those
# files orphaned and invisible to the UI.
STORY_PIPELINE_OPERATIONS = {
    "asset.generate", "shots.plan", "shots.anchors", "shots.generate",
    "shot.prompt.adjust", "shot.regenerate", "shot.keyframe.generate",
    "timeline.render", "story.consistency.audit", "story.consistency.repair",
    "story.qa.rescan",
}

# Map user-facing asset kinds from the v3 UI/API to the internal drama kinds.
_ASSET_KIND_ALIASES = {
    "character": "char",
    "characters": "char",
    "location": "loc",
    "locations": "loc",
    "prop": "prop",
    "props": "prop",
}


def task_dict(task: StudioTask) -> dict:
    determinate = task.progress_current is not None and task.progress_total not in (None, 0)
    error = loads(task.error_json, {})
    return {
        "id": task.id, "project_id": task.project_id, "operation": task.operation,
        "status": task.status, "stage": task.stage, "message": task.message,
        "progress": {
            "determinate": determinate,
            "current": task.progress_current,
            "total": task.progress_total,
        },
        "inputs": loads(task.input_json, {}), "config_snapshot": loads(task.config_snapshot_json, {}),
        "result": loads(task.result_json, {}), "error": error,
        "external_id": task.external_id, "attempt": task.attempt,
        "created_at": task.created_at, "updated_at": task.updated_at,
        "started_at": task.started_at, "finished_at": task.finished_at,
        "can_cancel": task.status not in TERMINAL,
        "can_retry": task.status == "failed" and error.get("retryable", True),
        "safe_to_leave": task.status not in {"needs_input"},
    }


def _event(session, task: StudioTask, event_type: str = "task.updated") -> None:
    session.add(StudioTaskEvent(
        task_id=task.id, owner_id=task.owner_id, event_type=event_type,
        payload_json=dumps(task_dict(task)),
    ))


def create_task(project_id: str, user: dict, operation: str, inputs: dict,
                overrides: dict | None = None) -> dict:
    snapshot = config_service.effective(user, project_id, overrides).get("config", {})
    with session_scope() as session:
        project = session.get(StudioProject, project_id)
        if not project or project.deleted_at is not None or (
            user.get("role") != "admin" and project.owner_id != user.get("id")
        ):
            raise ValueError("项目不存在或无权访问")
        task = StudioTask(
            id=new_id("task"), project_id=project_id, owner_id=user.get("id"),
            operation=operation, status="queued", stage="queued",
            message="任务已进入队列，可离开此页面，后台会继续处理",
            input_json=dumps(inputs), config_snapshot_json=dumps(snapshot),
        )
        session.add(task)
        session.flush()
        _event(session, task, "task.created")
        return task_dict(task)


def list_tasks(user: dict, project_id: str | None = None, limit: int = 100) -> list[dict]:
    with session_scope() as session:
        stmt = select(StudioTask).order_by(StudioTask.created_at.desc()).limit(max(1, min(limit, 500)))
        if user.get("role") != "admin":
            stmt = stmt.where(StudioTask.owner_id == user.get("id"))
        if project_id:
            stmt = stmt.where(StudioTask.project_id == project_id)
        return [task_dict(x) for x in session.scalars(stmt).all()]


def get_task(task_id: str, user: dict | None = None) -> dict | None:
    with session_scope() as session:
        task = session.get(StudioTask, task_id)
        if not task:
            return None
        if user and user.get("role") != "admin" and task.owner_id != user.get("id"):
            return None
        return task_dict(task)


def _try_cancel_comfy(task: StudioTask) -> str | None:
    """Try to cancel a ComfyUI prompt by deleting or interrupting it.

    Returns ``"deleted"`` when the prompt was still queued and has been removed,
    ``"interrupted"`` when it was running and ComfyUI was told to stop, or
    ``None`` when there is nothing useful to do.
    """
    if not task.external_id:
        return None
    try:
        queue = cc.get_queue()
        pending = [item[1] for item in queue.get("queue_pending", [])]
        running = [item[1] for item in queue.get("queue_running", [])]
        if task.external_id in pending:
            cc._post_json("/queue", {"delete": [task.external_id]}, timeout=15)
            return "deleted"
        if task.external_id in running:
            cc.interrupt()
            return "interrupted"
    except Exception:
        pass
    return None


def request_cancel(task_id: str, user: dict) -> dict:
    with session_scope() as session:
        task = session.get(StudioTask, task_id)
        if not task or (user.get("role") != "admin" and task.owner_id != user.get("id")):
            raise ValueError("任务不存在或无权操作")
        if task.status in TERMINAL:
            return task_dict(task)
        if task.status == "queued":
            task.status, task.stage = "cancelled", "cancelled"
            task.message = "任务尚未开始，已取消"
            task.finished_at = task.updated_at = now()
        else:
            task.status, task.stage = "cancel_requested", "stopping"
            task.message = "已停止后续步骤；如果视频推理已开始，会立即向引擎发送停止信号"
            task.updated_at = now()
            result = _try_cancel_comfy(task)
            if result == "deleted":
                task.status, task.stage = "cancelled", "cancelled"
                task.message = "排队任务已从视频引擎移除"
                task.finished_at = now()
            elif result == "interrupted":
                task.message = "已向视频引擎发送停止信号，正在结束当前推理"
            else:
                # Non-engine tasks (or tasks whose ComfyUI prompt is no longer
                # pending/running) can be marked cancelled immediately; the
                # worker will observe the terminal state and stop soon.
                task.status, task.stage = "cancelled", "cancelled"
                task.message = "任务已取消"
                task.finished_at = now()
        _event(session, task)
        return task_dict(task)


def retry_task(task_id: str, user: dict) -> dict:
    with session_scope() as session:
        old = session.get(StudioTask, task_id)
        if not old or (user.get("role") != "admin" and old.owner_id != user.get("id")):
            raise ValueError("任务不存在或无权操作")
        if old.status != "failed":
            raise ValueError("只有失败任务可以重试")
        inputs = loads(old.input_json, {})
        snapshot = loads(old.config_snapshot_json, {})
        # Extract the actual config from the snapshot; avoid double-nesting
        overrides = snapshot.get("config", snapshot) if isinstance(snapshot, dict) else {}
        project_id, operation = old.project_id, old.operation
    return create_task(project_id, user, operation, inputs, overrides)


def events_after(user: dict, after: int = 0, limit: int = 100) -> list[dict]:
    with session_scope() as session:
        stmt = select(StudioTaskEvent).where(StudioTaskEvent.id > after).order_by(StudioTaskEvent.id).limit(limit)
        if user.get("role") != "admin":
            stmt = stmt.where(StudioTaskEvent.owner_id == user.get("id"))
        return [{
            "id": event.id, "task_id": event.task_id, "type": event.event_type,
            "payload": loads(event.payload_json, {}), "created_at": event.created_at,
        } for event in session.scalars(stmt).all()]


def recover_expired() -> int:
    """Re-queue or cancel tasks whose lease expired.

    Uses ``BEGIN IMMEDIATE`` so concurrent recovery attempts from multiple
    worker processes cannot double-reset or corrupt the same rows.
    """
    cutoff = now()
    statuses = sorted(ACTIVE)
    placeholders = ",".join("?" for _ in statuses)
    conn = sqlite3.connect(str(db_module.DB_PATH), timeout=30)
    task_ids = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            f"SELECT id, status FROM studio_tasks "
            f"WHERE status IN ({placeholders}) "
            f"AND (lease_expires_at IS NULL OR lease_expires_at < ?)",
            (*statuses, cutoff),
        ).fetchall()
        for task_id, status in rows:
            if status == "cancel_requested":
                conn.execute(
                    """
                    UPDATE studio_tasks
                       SET status = 'cancelled',
                           stage = 'cancelled',
                           message = '服务恢复时完成了取消',
                           finished_at = ?,
                           updated_at = ?,
                           lease_owner = NULL,
                           lease_expires_at = NULL
                     WHERE id = ?
                    """,
                    (cutoff, cutoff, task_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE studio_tasks
                       SET status = 'queued',
                           stage = 'recovering',
                           message = '服务已恢复，正在重新核对任务状态',
                           updated_at = ?,
                           lease_owner = NULL,
                           lease_expires_at = NULL
                     WHERE id = ?
                    """,
                    (cutoff, task_id),
                )
            task_ids.append(task_id)
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    for task_id in task_ids:
        with session_scope() as session:
            task = session.get(StudioTask, task_id)
            if task:
                _event(session, task, "task.recovered")
    return len(task_ids)


def claim_next(lease_seconds: int = 60) -> str | None:
    """Atomically claim the next queued task.

    ``BEGIN IMMEDIATE`` on a raw SQLite connection serialises claim attempts, so
    starting more than one worker process can no longer cause two workers to
    execute the same task.  The SQLAlchemy session is used only afterwards for
    the SSE event; if that event is ever lost, the frontend polling fallback
    still converges.
    """
    conn = sqlite3.connect(str(db_module.DB_PATH), timeout=30)
    task_id = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        active_placeholders = ",".join("?" for _ in ACTIVE)
        row = conn.execute(
            f"""
            SELECT queued.id
              FROM studio_tasks AS queued
             WHERE queued.status = ?
               AND NOT EXISTS (
                   SELECT 1
                     FROM studio_tasks AS active
                    WHERE active.project_id = queued.project_id
                      AND active.status IN ({active_placeholders})
                      AND (
                          (active.operation = 'story.analyze'
                           AND queued.operation IN ({','.join('?' for _ in STORY_PIPELINE_OPERATIONS)}))
                          OR
                          (queued.operation = 'story.analyze'
                           AND active.operation IN ({','.join('?' for _ in STORY_PIPELINE_OPERATIONS)}))
                      )
               )
             ORDER BY queued.created_at
             LIMIT 1
            """,
            ("queued", *sorted(ACTIVE), *sorted(STORY_PIPELINE_OPERATIONS),
             *sorted(STORY_PIPELINE_OPERATIONS)),
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return None
        task_id = row[0]
        timestamp = now()
        conn.execute(
            """
            UPDATE studio_tasks
               SET status = 'preparing',
                   stage = 'preflight',
                   message = '正在核对输入、素材和运行参数',
                   attempt = attempt + 1,
                   started_at = COALESCE(started_at, ?),
                   updated_at = ?,
                   lease_owner = ?,
                   lease_expires_at = ?
             WHERE id = ?
            """,
            (timestamp, timestamp, WORKER_ID, timestamp + lease_seconds, task_id),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()
    if task_id:
        with session_scope() as session:
            task = session.get(StudioTask, task_id)
            if task:
                _event(session, task)
    return task_id


def _update(task_id: str, *, status: str | None = None, stage: str | None = None,
            message: str | None = None, current: int | None = None, total: int | None = None,
            result: dict | None = None, error: dict | None = None, external_id: str | None = None,
            finished: bool = False) -> None:
    with session_scope() as session:
        task = session.get(StudioTask, task_id)
        if not task:
            return
        # Prevent stale workers from overwriting newer worker's state.
        # If another worker has claimed this task, skip the update.
        if task.lease_owner is not None and task.lease_owner != WORKER_ID:
            return
        # Once a user asks to stop (or the task has already been cancelled),
        # do not let a late update move it back to an active state or replace
        # the terminal cancellation with success/failure.
        if status is not None:
            if task.status == "cancelled":
                status = None
            elif task.status == "cancel_requested" and status not in {"cancel_requested", "cancelled"}:
                status = None
        if status is not None: task.status = status
        if stage is not None: task.stage = stage
        if message is not None: task.message = message
        if current is not None: task.progress_current = current
        if total is not None: task.progress_total = total
        if result is not None: task.result_json = dumps(result)
        if error is not None: task.error_json = dumps(error)
        if external_id is not None: task.external_id = external_id
        task.updated_at = now()
        task.lease_owner = WORKER_ID if task.status not in TERMINAL else None
        task.lease_expires_at = now() + 60 if task.status not in TERMINAL else None
        if finished:
            task.finished_at = now()
        _event(session, task)


def _start_lease_heartbeat(task_id: str,
                           interval_seconds: float = 20.0) -> threading.Event:
    """Keep this worker's claim alive for the duration of one long step.

    A single shot-planning LLM call can outlive the 60-second lease, and then
    ``recover_expired`` re-queues a task that is still executing: a second
    worker repeats the same expensive request. Touching only the lease columns
    (no status/message change, no SSE event) keeps the UI quiet while the claim
    stays exclusive. The thread dies with the process, so a real crash still
    expires the lease and recovery works as designed.
    """
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval_seconds):
            try:
                with session_scope() as session:
                    task = session.get(StudioTask, task_id)
                    if not task or task.status in TERMINAL:
                        return
                    # Another worker claimed it: stop renewing someone else's.
                    if task.lease_owner is not None and task.lease_owner != WORKER_ID:
                        return
                    task.lease_owner = WORKER_ID
                    task.lease_expires_at = now() + 60
            except Exception:
                return

    threading.Thread(target=loop, daemon=True,
                     name=f"h3-lease-{task_id[:12]}").start()
    return stop


def _cancel_requested(task_id: str) -> bool:
    """Return True when the worker should stop this task soon.

    ``cancelled`` is included because the API may already have moved a task to
    the terminal state after removing it from the engine queue; the worker must
    still notice and stop polling instead of resurrecting it.
    """
    with session_scope() as session:
        task = session.get(StudioTask, task_id)
        return bool(task and task.status in {"cancel_requested", "cancelled"})


def _project_and_user(task: StudioTask) -> tuple[StudioProject, dict | None]:
    with session_scope() as session:
        project = session.get(StudioProject, task.project_id)
    return project, legacy_store.get_user_by_id(task.owner_id) if task.owner_id else None


def _save_generated_asset(task: StudioTask, item: dict) -> dict:
    target_dir = PROJECT_MEDIA_DIR / task.project_id / "assets"
    target_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(item.get("filename", "video.mp4")).suffix or ".mp4"
    target = target_dir / f"{task.id}{suffix}"
    url = cc.view_url(item["filename"], item.get("subfolder", ""), item.get("type", "output"))
    with urllib.request.urlopen(url, timeout=600) as response, open(target, "wb") as out:
        while chunk := response.read(1 << 20):
            out.write(chunk)
    asset_id = new_id("asset")
    with session_scope() as session:
        session.add(StudioAsset(
            id=asset_id, project_id=task.project_id, owner_id=task.owner_id,
            kind="generated_video", name=target.name, file_uri=str(target), mime_type="video/mp4",
            metadata_json=dumps({"comfy": item}), provenance_json=dumps({"task_id": task.id}),
        ))
        project = session.get(StudioProject, task.project_id)
        if project:
            project.cover_asset_id = asset_id
            project.status = "ready"
            project.updated_at = now()
    return {"asset_id": asset_id, "url": f"/api/v2/assets/{asset_id}/file", "filename": target.name}


def _video_generate(task: StudioTask, inputs: dict) -> dict:
    seed = inputs.get("seed")
    seed = secrets.randbits(48) if seed in (None, "", "random") else int(seed)
    mode = inputs.get("mode", "t2v")
    common = (inputs["prompt"], int(inputs.get("width", cc.default_width())),
              int(inputs.get("height", cc.default_height())),
              float(inputs.get("duration", cc.default_duration())), seed,
              int(inputs.get("steps", cc.default_steps())))
    if mode in ("t2v", "i2v", "i2v_ref", "l2v", "fl2v", "fl2v_ref"):
        graph = cc.build_t2v_graph(
            *common,
            first_frame=inputs.get("first_frame"),
            last_frame=inputs.get("last_frame"),
            reference_images=inputs.get("ref_images"),
            prefix=f"video/H3Studio3_{task.id}")
    else:
        graph = cc.build_r2v_graph(*common, ref_images=inputs.get("ref_images"),
                                   ref_videos=inputs.get("ref_videos"),
                                   ref_audios=inputs.get("ref_audios"),
                                   ref_image_size=inputs.get("ref_image_size", "match"),
                                   prefix=f"video/H3Studio3_{task.id}")
    if _cancel_requested(task.id):
        raise InterruptedError("任务已取消")
    _update(task.id, status="waiting_engine", stage="waiting_engine", message="已提交视频引擎，正在等待 GPU", total=None)
    prompt_id = cc.queue_prompt(graph, f"h3-studio-v3-{task.id}")
    _update(task.id, external_id=prompt_id)
    task.external_id = prompt_id
    if _cancel_requested(task.id):
        _try_cancel_comfy(task)
        raise InterruptedError("任务已取消")
    deadline = time.time() + 45 * 60
    while time.time() < deadline:
        if _cancel_requested(task.id):
            _try_cancel_comfy(task)
            raise InterruptedError("任务已取消")
        history = cc.get_history(prompt_id)
        if history:
            item = cc.find_output_video(history)
            if item:
                _update(task.id, status="postprocessing", stage="saving", message="视频生成完成，正在保存到项目素材库")
                return _save_generated_asset(task, item)
            status = history.get("status", {})
            if status.get("status_str") == "error" or status.get("completed") is False:
                raise RuntimeError("视频引擎执行失败，请展开技术详情查看 ComfyUI 日志")
        try:
            queue = cc.get_queue()
            pending = [x[1] for x in queue.get("queue_pending", [])]
            running = [x[1] for x in queue.get("queue_running", [])]
            if prompt_id in pending:
                _update(task.id, status="waiting_engine", stage="waiting_engine",
                        message=f"正在等待 GPU，当前队列第 {pending.index(prompt_id) + 1} 位")
            elif prompt_id in running:
                _update(task.id, status="running", stage="sampling",
                        message="视频引擎正在采样画面与声音；此阶段可以离开页面")
        except Exception:
            pass
        time.sleep(2)
    raise TimeoutError("视频生成超过 45 分钟，任务已停止等待")


def _story_analyze(task: StudioTask, project: StudioProject, inputs: dict) -> dict:
    legacy_id = project.legacy_id
    style_preset = inputs["style_preset"]
    style_string = inputs.get("style_string", "")
    content_mode = inputs.get("content_mode", "normal")
    if not legacy_id:
        meta = dr.create_project(
            project.name, style_preset, style_string,
            inputs.get("resolution", [1152, 640]), inputs.get("steps", cc.default_steps()),
            inputs.get("speech_cps", 3.2), user_id=task.owner_id,
            content_mode=content_mode,
        )
        legacy_id = meta["id"]
    else:
        dr.update_project_preferences(
            legacy_id, style_preset, style_string, content_mode,
            resolution=inputs.get("resolution"),
            steps=inputs.get("steps"),
        )
    with session_scope() as session:
        current = session.get(StudioProject, project.id)
        config = loads(current.config_json, {})
        creative = config.setdefault("creative", {})
        creative.update({
            "style_preset": style_preset,
            "style_string": style_string,
            "content_mode": content_mode,
            "default_resolution": "x".join(str(x) for x in inputs.get("resolution", [1152, 640])),
            "default_steps": int(inputs.get("steps", cc.default_steps())),
        })
        current.legacy_type, current.legacy_id = "drama", legacy_id
        current.config_json = dumps(config)
        current.updated_at = now()
    _update(task.id, status="running", stage="story_analysis", message="AI 正在识别人物、场景、道具和原子剧情节拍")
    out = dr.run_bible(legacy_id, inputs["novel"])
    with session_scope() as session:
        current = session.get(StudioProject, project.id)
        current.status = "needs_assets"
        current.document_json = dumps({"bible": out.get("bible"), "script": out.get("script"), "novel": inputs["novel"]})
        current.updated_at = now()
    return {"legacy_id": legacy_id, "stage": "assets", "bible": out.get("bible"), "script": out.get("script")}


# How often the shot-planning heartbeat re-emits the task message so the
# displayed "已用 N 秒" advances even while a long LLM chunk is still running.
_PLAN_HEARTBEAT_SECONDS = 15.0


def _shots_plan(task: StudioTask, project: StudioProject, _inputs: dict) -> dict:
    if not project.legacy_id:
        raise ValueError("请先完成故事解析")
    started = time.time()
    initial = "AI 正在按对白时长、动作复杂度和连续性规划镜头"
    _update(task.id, status="running", stage="shot_planning", message=initial)
    state = {"stage": "shot_planning", "message": initial,
             "current": None, "total": None}

    def publish() -> None:
        _update(task.id, stage=state["stage"],
                message=f"{state['message']}（已用 {int(time.time() - started)} 秒）",
                current=state["current"], total=state["total"])

    def report(stage: str, message: str, done=None, total=None) -> None:
        state.update(stage=stage, message=message)
        if done is not None:
            state["current"] = done
        if total is not None:
            state["total"] = total
        publish()

    stop_hb = threading.Event()

    def heartbeat() -> None:
        # One directing chunk is a single LLM request that can run for minutes;
        # progress() only fires when a chunk settles. Re-emit the latest state
        # periodically so the elapsed timer ticks instead of freezing at 0 秒.
        while not stop_hb.wait(_PLAN_HEARTBEAT_SECONDS):
            try:
                publish()
            except Exception:
                return

    hb = threading.Thread(target=heartbeat, name=f"plan-hb-{task.id}", daemon=True)
    hb.start()
    try:
        out = dr.plan_shots(project.legacy_id, progress=report)
    finally:
        stop_hb.set()
    return {"shots": out["shots"], "audit": out["audit"]}


def _ensure_story_anchors(task: StudioTask, legacy_id: str,
                          shot_ids: list[str] | None = None) -> dict:
    """Generate missing story first-frame anchors before any H3 video work."""
    shots = sorted(dr._load_shots(legacy_id), key=lambda item: item.get("index", 0))
    wanted_ids = set(shot_ids or [])
    wanted = [shot for shot in shots if not wanted_ids or shot.get("id") in wanted_ids]
    if not wanted:
        raise ValueError("没有可生成首帧的分镜")
    missing = [shot for shot in wanted
               if not ((shot.get("anchor_keyframe") or {}).get("local") and
                       (shot.get("anchor_keyframe") or {}).get("status", "ready") == "ready" and
                       ((shot.get("anchor_keyframe") or {}).get("qa") or {}).get("status") == "passed")]
    if not missing:
        return {"generated": 0, "reused": len(wanted), "total": len(wanted)}
    _update(task.id, stage="anchor_keyframe",
            message=f"正在为 {len(missing)} 个分镜生成首帧锚点")
    generated = 0
    for index, shot in enumerate(missing, 1):
        if _cancel_requested(task.id):
            raise InterruptedError("首帧锚点生成已停止")
        _update(task.id, current=index, total=len(missing),
                message=f"正在生成首帧锚点：{index}/{len(missing)}")
        dr.generate_shot_anchor_keyframe(legacy_id, shot["id"], force=False)
        generated += 1
    return {"generated": generated, "reused": len(wanted) - generated,
            "total": len(wanted)}


def _shots_anchors(task: StudioTask, project: StudioProject, inputs: dict) -> dict:
    if not project.legacy_id:
        raise ValueError("请先完成分镜规划")
    shot_ids = inputs.get("shot_ids") or None
    if inputs.get("force"):
        shots = dr._load_shots(project.legacy_id)
        wanted_ids = set(shot_ids or [])
        for shot in shots:
            if not wanted_ids or shot.get("id") in wanted_ids:
                shot["anchor_keyframe"] = None
        dr._save_shots(project.legacy_id, shots)
    return _ensure_story_anchors(task, project.legacy_id, shot_ids)


def _repair_story_consistency(task: StudioTask, project: StudioProject) -> dict:
    """Repair stale contracts automatically before a strict final render."""
    if not project.legacy_id:
        raise ValueError("请先完成故事解析")
    if not pe.vision_available("drama_visual_qa"):
        raise ValueError("最终版一致性质检模型未配置：请为 drama_visual_qa 配置支持图片输入的模型")
    _update(task.id, status="running", stage="consistency_audit",
            message="正在审计 Bible、资产和镜头连续性依赖")
    audit = dr.consistency_audit(project.legacy_id, apply=True)
    stale_ids = list(audit.get("stale_shot_ids") or [])
    if audit.get("stale_assets"):
        _update(task.id, stage="consistency_asset_repair",
                message=f"正在自动重建 {len(audit['stale_assets'])} 个失效视觉资产")
        job = dr.generate_all_assets(project.legacy_id, ["char", "loc", "prop"], force=False,
                                     runtime_snapshot=ai_config.runtime_overrides())
        job_id = job.get("job_id")
        while True:
            status = dr.asset_batch_status(job_id)
            _update(task.id, current=status.get("done", 0), total=status.get("total", 0),
                    message=status.get("message") or "正在自动修复视觉资产")
            if status.get("status") == "done":
                break
            if status.get("status") == "error":
                raise RuntimeError(status.get("error") or "自动资产修复失败")
            if _cancel_requested(task.id):
                dr.cancel_asset_batch(job_id)
                raise InterruptedError("已停止自动一致性修复")
            time.sleep(2)
        audit = dr.consistency_audit(project.legacy_id, apply=True)
    if audit.get("stale_assets"):
        raise RuntimeError("仍有未通过视觉质检的资产，已停止最终生成")
    if stale_ids:
        dr.reset_shots(project.legacy_id, stale_ids)
    return {**audit, "reset_shot_ids": stale_ids}


def _shots_generate(task: StudioTask, project: StudioProject, inputs: dict) -> dict:
    if not project.legacy_id:
        raise ValueError("项目还没有可生成的分镜")
    shot_ids = inputs.get("shot_ids") or None
    quality = inputs.get("quality", "final") if inputs.get("quality") in ("draft", "final") else "final"
    repair = _repair_story_consistency(task, project) if quality == "final" else None
    if inputs.get("force"):
        dr.reset_shots(project.legacy_id, shot_ids)
    preflight = dr.preflight_shots(project.legacy_id, shot_ids, quality=quality)
    # Final anchors are intentionally deferred to the sequential runner. Shot N
    # must see the *accepted* tail of shot N-1; prebuilding every anchor before
    # any video exists would recreate the independent-cut failure mode.
    anchor_result = {"deferred": quality == "final", "generated": 0,
                     "message": "正式版在上一镜通过质检后即时构建过桥首帧"}
    if quality == "draft":
        anchor_result = _ensure_story_anchors(task, project.legacy_id, shot_ids)
    if not shot_ids and not inputs.get("force"):
        current_shots = dr._load_shots(project.legacy_id)
        if current_shots and all(
            shot.get("status") == "done" and
            (shot.get("quality_stage") or "final") == quality
            for shot in current_shots
        ):
            stage_label = "低清调试版" if quality == "draft" else "高清正式版"
            _update(task.id, stage="complete",
                    message=f"所有镜头已经是{stage_label}，未重复提交生成")
            return {"done": len(current_shots), "total": len(current_shots),
                    "quality": quality, "skipped": True,
                    "message": f"所有镜头已经是{stage_label}，未重复提交生成",
                    "preflight": preflight, "repair": repair}
    message = "正在快速生成低清调试版" if quality == "draft" else "正在生成高清正式版"
    _update(task.id, status="running", stage="shot_generation", message=message)
    dr.RUNNER.start(project.legacy_id, shot_ids, quality=quality)
    # Validate shot_ids against actual shots to prevent infinite loop on unknown IDs
    all_shot_ids = {s.get("id") for s in dr._load_shots(project.legacy_id)}
    if shot_ids:
        unknown = set(shot_ids) - all_shot_ids
        if unknown:
            raise ValueError(f"未知的镜头 ID: {unknown}")
    max_iterations = 10000  # Safety bound (~8 hours at 3s intervals)
    iteration = 0
    qa_cursor = 0.0
    while iteration < max_iterations:
        iteration += 1
        shots = dr._load_shots(project.legacy_id)
        wanted = [s for s in shots if not shot_ids or s.get("id") in shot_ids]
        if not wanted:
            break
        done = sum(s.get("status") == "done" for s in wanted)
        failed = [s for s in wanted if s.get("status") in {"error", "blocked"}]
        stage_label = "低清调试版" if quality == "draft" else "高清正式版"
        message = f"正在生成{stage_label}：已完成 {done}/{len(wanted)}"
        # Surface the newest 质检 step in the task row itself: which target was
        # judged, what the multimodal model decided, and whether the pipeline
        # is auto-retrying. Detailed per-attempt data lives in the QA 档案.
        try:
            recent = [entry for entry in dr._qa_log_entries(project.legacy_id, limit=25)
                      if float(entry.get("ts") or 0) > qa_cursor
                      and entry.get("action") in ("judge", "prompt_patch", "budget_exhausted")]
            if recent:
                qa_cursor = max(float(entry.get("ts") or 0) for entry in recent)
                latest = recent[-1]
                if latest.get("action") == "prompt_patch":
                    message += f"｜质检修正：{latest.get('target_id') or latest.get('scope')} 提示词已按质检意见调整"
                elif latest.get("action") == "budget_exhausted":
                    message += f"｜质检预算耗尽：{latest.get('target_id') or latest.get('scope')}"
                else:
                    verdict = {"passed": "通过", "failed": "未通过"}.get(
                        str(latest.get("status")), str(latest.get("status") or "未知"))
                    message += (f"｜质检 {latest.get('target_id') or latest.get('scope')}"
                                f"：{verdict}")
        except Exception:
            pass
        _update(task.id, current=done, total=len(wanted), message=message)
        if _cancel_requested(task.id):
            dr.RUNNER.stop(project.legacy_id)
            raise InterruptedError("已停止后续镜头；当前镜头完成后流程结束")
        if failed:
            dr.RUNNER.stop(project.legacy_id)
            raise RuntimeError(f"{len(failed)} 个镜头生成失败：{failed[0].get('error') or '未知错误'}")
        if done == len(wanted):
            # A regenerated shot changes its extracted last frame.  Mark any
            # downstream continuity consumers stale so they cannot keep showing
            # a clip rendered against the old frame.  For a batch run, every
            # targeted shot is already being regenerated, so none of those
            # targets should be invalidated again.
            regenerated_ids = [s.get("id") for s in wanted if s.get("status") == "done"]
            invalidated = (dr.invalidate_downstream_continuity(
                project.legacy_id, regenerated_ids) if quality == "final" else [])
            # Keep all completed clips in the timeline.  The old implementation
            # synced only `wanted`, which made a single-shot regeneration replace
            # the timeline with one clip.
            all_shots = dr._load_shots(project.legacy_id)
            synced = _sync_drama_timeline(task, project, all_shots)
            return {"done": done, "total": len(wanted), "quality": quality,
                    "preflight": preflight, "repair": repair,
                    "anchors": anchor_result,
                    "timeline": synced, "invalidated_shots": invalidated}
        time.sleep(3)
    else:
        raise RuntimeError("镜头生成超时：超过最大迭代次数")


def _sync_drama_timeline(task: StudioTask, project: StudioProject, shots: list[dict]) -> dict:
    clips = []
    with session_scope() as session:
        timeline = session.scalar(select(StudioTimeline).where(StudioTimeline.project_id == project.id))
        if not timeline:
            timeline = StudioTimeline(id=new_id("timeline"), project_id=project.id)
            session.add(timeline)
        project_assets = session.query(StudioAsset).filter_by(project_id=project.id).all()
        for shot in sorted(shots, key=lambda item: item.get("index", 0)):
            # A stale/error shot may still have an old clip on disk.  It must not
            # leak back into the V3 timeline or appear as a playable result.
            if shot.get("status") != "done" or not shot.get("output_video"):
                continue
            quality_stage = shot.get("quality_stage") or "final"
            clip_name = "clip_draft.mp4" if quality_stage == "draft" else "clip.mp4"
            path = Path(dr.project_dir(project.legacy_id)) / "shots" / shot["id"] / clip_name
            if not path.is_file():
                continue
            asset_kind = "shot_preview" if quality_stage == "draft" else "generated_video"
            existing = next((asset for asset in project_assets
                             if asset.kind == asset_kind and
                             loads(asset.provenance_json, {}).get("legacy_shot_id") == shot["id"]), None)
            if not existing:
                existing = StudioAsset(
                    id=new_id("asset"), project_id=project.id, owner_id=task.owner_id,
                    kind=asset_kind, name=f"{shot['id']}_{quality_stage}.mp4", file_uri=str(path),
                    mime_type="video/mp4", metadata_json=dumps({
                        "duration": shot.get("actual_duration") or shot.get("duration"),
                        "quality_stage": quality_stage,
                        "resolution": shot.get("generation_resolution"),
                        "steps": shot.get("generation_steps"),
                    }),
                    provenance_json=dumps({"legacy_shot_id": shot["id"],
                                           "task_id": task.id,
                                           "quality_stage": quality_stage}),
                )
                session.add(existing)
                session.flush()
                project_assets.append(existing)
            else:
                existing.file_uri = str(path)
                existing.name = f"{shot['id']}_{quality_stage}.mp4"
                existing.metadata_json = dumps({
                    "duration": shot.get("actual_duration") or shot.get("duration"),
                    "quality_stage": quality_stage,
                    "resolution": shot.get("generation_resolution"),
                    "steps": shot.get("generation_steps"),
                })
        # Build the final timeline from durable final assets, not from the
        # shot's current quality stage. This preserves an already-approved HD
        # clip when the same shot is later rendered as a draft for prompt QA.
        final_assets = {
            loads(asset.provenance_json, {}).get("legacy_shot_id"): asset
            for asset in project_assets if asset.kind == "generated_video"
        }
        for shot in sorted(shots, key=lambda item: item.get("index", 0)):
            asset = final_assets.get(shot.get("id"))
            if not asset or not Path(asset.file_uri).is_file():
                continue
            clips.append({
                "id": f"clip_{shot['id']}", "asset_id": asset.id,
                "name": shot.get("action") or shot["id"], "in": 0,
                "out": shot.get("actual_duration") or shot.get("duration"),
                "gain": 1.0, "transition": "cut", "shot_id": shot["id"],
            })
        data = loads(timeline.timeline_json, {})
        data["clips"] = clips
        data.setdefault("subtitle", {"enabled": True, "burn_in": True})
        data.setdefault("export", {"resolution": "source", "crf": 18})
        timeline.timeline_json = dumps(data)
        timeline.version += 1
        timeline.updated_at = now()
        return {"version": timeline.version, **data}


def _read_reference_bytes(path_or_url: str, *, remote: bool = False) -> bytes:
    limit = 30 * 1024 * 1024
    if remote:
        with urllib.request.urlopen(path_or_url, timeout=60) as response:
            data = response.read(limit + 1)
    else:
        with open(path_or_url, "rb") as source:
            data = source.read(limit + 1)
    if not data:
        raise ValueError("参考图片为空")
    if len(data) > limit:
        raise ValueError("单张参考图片不能超过 30MB")
    return data


def _story_reference(project: StudioProject, token: str) -> dict:
    parts = token.split(":", 2)
    if len(parts) != 3:
        raise ValueError("参考图片标识无效")
    _, kind, target_id = parts
    groups = {"character": "characters", "location": "locations", "prop": "props"}
    group = groups.get(kind)
    if not group or not project.legacy_id:
        raise ValueError("故事参考图片标识无效")
    bible = dr._load_bible(project.legacy_id)
    entry = next((item for item in bible.get(group, []) if item.get("id") == target_id), None)
    asset = (entry or {}).get("asset") or {}
    if not entry or not (asset.get("local") or asset.get("file")):
        raise ValueError(f"参考图片已不存在：{target_id}")

    name = Path(asset.get("local") or asset.get("file") or f"{target_id}.png").name
    engine_file = str(asset.get("file") or "")
    local_candidates = [asset.get("local"), f"assets/{Path(engine_file).name}", f"assets/{target_id}.png"]
    for local in dict.fromkeys(item for item in local_candidates if item):
        candidate = dr.safe_project_path(project.legacy_id, local)
        if os.path.isfile(candidate):
            data = _read_reference_bytes(candidate)
            return {"id": token, "name": name, "mime_type": mimetypes.guess_type(name)[0] or "image/png",
                    "data": data, "source": "story_asset", "source_kind": kind, "source_id": target_id}
    raw = Path(engine_file)
    if raw.is_absolute() and raw.is_file():
        data = _read_reference_bytes(str(raw))
    else:
        normalized = engine_file.replace("\\", "/").lstrip("/")
        if not normalized or ".." in Path(normalized).parts:
            raise ValueError(f"参考图片路径无效：{target_id}")
        parent = Path(normalized).parent.as_posix()
        data = _read_reference_bytes(
            cc.view_url(Path(normalized).name, "" if parent == "." else parent, "input"), remote=True)
    return {"id": token, "name": name, "mime_type": mimetypes.guess_type(name)[0] or "image/png",
            "data": data, "source": "story_asset", "source_kind": kind, "source_id": target_id}


def _project_reference(project: StudioProject, token: str) -> dict:
    asset_id = token.removeprefix("project:")
    with session_scope() as session:
        asset = session.get(StudioAsset, asset_id)
        if not asset or asset.project_id != project.id or not asset.mime_type.startswith("image/"):
            raise ValueError(f"项目参考图片已不存在：{asset_id}")
        uri, name, mime_type, source_kind = asset.file_uri, asset.name, asset.mime_type, asset.kind
    if uri.startswith("comfy://"):
        data = _read_reference_bytes(cc._url("/view?" + uri.removeprefix("comfy://")), remote=True)
    elif uri.startswith("legacy-generation://"):
        raise ValueError(f"旧记录没有可用参考图片：{name}")
    else:
        path = Path(uri).resolve()
        if not path.is_file():
            raise ValueError(f"项目参考图片文件不存在：{name}")
        data = _read_reference_bytes(str(path))
    return {"id": token, "name": name, "mime_type": mime_type, "data": data,
            "source": "project_asset", "source_kind": source_kind, "source_id": asset_id}


def _asset_image_route() -> dict:
    """The ``image_client`` route as this task will resolve it.

    Asset generation honours a per-task model choice injected through
    ``config_overrides.operations.image_client`` (see StoryWorkspace's world
    panel); ``execute`` has already published the task's config snapshot as
    runtime overrides, so ``ai_config.get`` returns the merged route.
    """
    route = ai_config.get("image_client") or {}
    mode = route.get("content_mode") or "normal"
    if mode == "adult":
        provider_id = route.get("adult_provider_id") or route.get("provider_id")
        model = route.get("adult_model") or route.get("model")
    else:
        provider_id = route.get("provider_id")
        model = route.get("model")
    return {"mode": mode, "provider_id": provider_id, "model": model}


def _validated_asset_image_provider() -> dict | None:
    """Resolve the explicitly selected image provider, failing fast.

    Without the task-level snapshot ``image_gen.image_config`` would silently
    fall back to the legacy .env provider when a chosen provider was deleted,
    so the user would get images from a model they never picked.
    """
    provider_id = _asset_image_route().get("provider_id")
    if provider_id in (None, ""):
        return None
    try:
        provider_id = int(provider_id)
    except (TypeError, ValueError):
        raise ValueError("指定的生图 Provider 无效，请在「角色 · 场景 · 道具」面板重新选择生图模型")
    provider = legacy_store.active_provider("image", provider_id=provider_id)
    if not provider:
        raise ValueError(
            f"所选生图 Provider（#{provider_id}）不存在、已删除或无权访问，"
            "请在「角色 · 场景 · 道具」面板重新选择生图模型")
    if not provider.get("base_url") or not provider.get("api_key"):
        raise ValueError(
            f"所选生图 Provider「{provider.get('name') or provider_id}」缺少 Base URL 或 API Key，"
            "请先到系统配置补全，或改用其他模型")
    return provider


def _resolve_asset_references(project: StudioProject, reference_ids: list[str]) -> list[dict]:
    requested = list(dict.fromkeys(reference_ids or []))
    # Resolve through the task's effective route so the limit matches the
    # provider that will actually receive the images — not just the globally
    # active one.
    provider = ig.image_config("image_client") or {}
    extra = provider.get("extra") or {}
    try:
        maximum = max(1, min(16, int(extra.get("max_reference_images", 8))))
    except (TypeError, ValueError):
        maximum = 8
    if len(requested) > maximum:
        raise ValueError(f"当前生图 Provider 最多允许 {maximum} 张参考图")
    resolved = []
    for token in requested:
        if token.startswith("story:"):
            resolved.append(_story_reference(project, token))
        elif token.startswith("project:"):
            resolved.append(_project_reference(project, token))
        else:
            raise ValueError("参考图片标识无效")
    return resolved


def _asset_generate(task: StudioTask, project: StudioProject, inputs: dict) -> dict:
    if not project.legacy_id:
        raise ValueError("请先完成故事解析")
    chosen_provider = _validated_asset_image_provider()
    route = _asset_image_route()
    model_note = ""
    if route.get("provider_id") not in (None, "") or route.get("model"):
        label = route.get("model") or (chosen_provider or {}).get("name") or "所选 Provider 默认模型"
        model_note = f"，生图模型：{label}"
    kind = inputs.get("kind", "all")
    if kind == "all":
        _update(task.id, status="running", stage="asset_generation",
                message=f"正在逐项生成人物、场景和道具资产{model_note}")
        batch_kinds = inputs.get("kinds") or None
        if batch_kinds:
            batch_kinds = [_ASSET_KIND_ALIASES.get(k, k) for k in batch_kinds]
        job = dr.generate_all_assets(
            project.legacy_id, batch_kinds, bool(inputs.get("force")),
            runtime_snapshot=ai_config.runtime_overrides())
        job_id = job.get("job_id")
        while True:
            status = dr.asset_batch_status(job_id)
            _update(task.id, current=status.get("done", 0), total=status.get("total", 0),
                    message=status.get("message") or "正在生成世界资产")
            if status.get("status") in ("done", "error"):
                if status.get("status") == "error":
                    raise RuntimeError(status.get("error") or "资产批量生成失败")
                return status
            if _cancel_requested(task.id):
                dr.cancel_asset_batch(job_id)
                raise InterruptedError("已停止后续资产生成；当前请求完成后流程结束")
            time.sleep(2)
    if not inputs.get("target_id"):
        raise ValueError("单项资产生成需要 target_id")
    legacy_kind = _ASSET_KIND_ALIASES.get(kind, kind)
    references = _resolve_asset_references(project, inputs.get("reference_ids") or [])
    ref_note = f"，使用 {len(references)} 张参考图" if references else ""
    _update(task.id, status="running", stage="asset_generation",
            message=f"正在生成 {kind} 资产{ref_note}{model_note}")
    return dr.generate_asset_image(
        project.legacy_id, legacy_kind, inputs["target_id"], inputs.get("extra", ""),
        prompt_override=inputs.get("prompt_override", ""), reference_images=references,
    )


def _apply_story_content_mode(project: StudioProject, operations: dict,
                              requested_mode: str | None = None) -> dict:
    """Apply the project's mode to every routed AI operation for story work."""
    mode = requested_mode
    if mode not in ("normal", "adult") and project and project.legacy_id:
        meta = dr._load_meta(project.legacy_id) or {}
        mode = meta.get("content_mode", "normal")
    if mode not in ("normal", "adult"):
        mode = "normal"
    for operation_key in ("prompt_rewrite", "drama_bible", "drama_shots",
                          "zh_shot_improve", "image_client", "drama_visual_qa"):
        route = operations.get(operation_key)
        if isinstance(route, dict):
            route["content_mode"] = mode
    return operations


def execute(task_id: str) -> None:
    with session_scope() as session:
        task = session.get(StudioTask, task_id)
        if not task:
            return
        inputs = loads(task.input_json, {})
        project = session.get(StudioProject, task.project_id)
        owner_id = task.owner_id
        config_snapshot = loads(task.config_snapshot_json, {})
    user = legacy_store.get_user_by_id(owner_id) if owner_id else None
    token = legacy_store.set_current_user(user)
    runtime_operations = _apply_story_content_mode(
        project, config_snapshot.get("operations", {}), inputs.get("content_mode"))
    config_token = ai_config.set_runtime_overrides(runtime_operations)
    # A single LLM or video step can outlive the 60s claim lease. Without a
    # heartbeat the recovery sweep re-queues the task mid-flight and a second
    # worker pays for the same expensive AI call again.
    lease_stop = _start_lease_heartbeat(task.id)
    # Every vision-judge call made by this task (directly or by handlers it
    # invokes) is billed to the task id, so the QA log records *which* durable
    # request performed each judgement and the per-run budget is airtight.
    qa_run_token = dr._QA_RUN_ID.set(task.id)
    try:
        if not project:
            raise ValueError("项目已不存在")
        if _cancel_requested(task.id):
            raise InterruptedError("任务已取消")
        if task.operation == "prompt.optimize":
            _update(task.id, status="running", stage="prompt_optimization", message="AI 正在把创意整理为 H3 可执行镜头描述")
            result = pe.enhance(
                mode=inputs.get("mode", "t2v"), user_prompt=inputs["prompt"],
                duration=float(inputs.get("duration", cc.default_duration())), ref_images=inputs.get("ref_images", []),
                ref_videos=inputs.get("ref_videos", []), ref_audios=inputs.get("ref_audios", []),
                extra="", use_llm=True,
            )
        elif task.operation == "video.generate":
            result = _video_generate(task, inputs)
        elif task.operation == "story.analyze":
            result = _story_analyze(task, project, inputs)
        elif task.operation == "shots.plan":
            result = _shots_plan(task, project, inputs)
        elif task.operation == "shots.anchors":
            result = _shots_anchors(task, project, inputs)
        elif task.operation == "shots.generate":
            result = _shots_generate(task, project, inputs)
        elif task.operation == "story.consistency.audit":
            if not project.legacy_id:
                raise ValueError("请先完成故事解析")
            _update(task.id, status="running", stage="consistency_audit",
                    message="正在审计故事一致性依赖")
            result = dr.consistency_audit(project.legacy_id, apply=True)
        elif task.operation == "story.consistency.repair":
            result = _repair_story_consistency(task, project)
        elif task.operation == "story.qa.rescan":
            if not project.legacy_id:
                raise ValueError("请先完成故事解析")
            _update(task.id, status="running", stage="qa_rescan",
                    message="正在用多模态质检模型复检已挂载的图片与已批准的镜头成片")
            result = dr.rescan_qa(project.legacy_id,
                                  include_shots=bool(inputs.get("include_shots", True)))
        elif task.operation == "shot.prompt.adjust":
            if not project.legacy_id:
                raise ValueError("项目还没有可调整的分镜")
            _update(task.id, status="running", stage="prompt_conversation",
                    message="AI 导演正在理解修改方向并重写当前镜头提示词")
            result = dr.adjust_shot_prompt(
                project.legacy_id, inputs["shot_id"], inputs["instruction"])
        elif task.operation == "shot.regenerate":
            if not project.legacy_id:
                raise ValueError("项目还没有可重新生成的分镜")
            _update(task.id, status="running", stage="prompt_translation",
                    message="正在锁定提示词、参考图和对白，准备重新生成当前镜头")
            dr.regenerate_shot_prompt(
                project.legacy_id, inputs["shot_id"], inputs["prompt_zh"], start=False)
            result = _shots_generate(task, project, {
                "shot_ids": [inputs["shot_id"]], "force": False,
                "quality": inputs.get("quality", "final"),
            })
        elif task.operation == "shot.keyframe.generate":
            if not project.legacy_id:
                raise ValueError("项目还没有可生成锚点的分镜")
            _update(task.id, status="running", stage="anchor_keyframe",
                    message="正在用上一镜构图和 Production Bible 固定参考图重建高清锚点")
            result = dr.generate_shot_anchor_keyframe(
                project.legacy_id, inputs["shot_id"], bool(inputs.get("force", True)))
        elif task.operation == "asset.generate":
            result = _asset_generate(task, project, inputs)
        elif task.operation == "timeline.render":
            _update(task.id, status="postprocessing", stage="timeline_render", message="正在按时间线合成画面、原声和字幕")
            result = render_timeline(project.id, bool(inputs.get("preview")),
                                     lambda current, total, message: _update(task.id, current=current, total=total, message=message))
        else:
            raise ValueError(f"暂不支持任务类型：{task.operation}")
        if _cancel_requested(task.id):
            _update(task.id, status="cancelled", stage="cancelled", message="当前步骤已结束，任务已停止", result=result, finished=True)
        else:
            _update(task.id, status="succeeded", stage="complete", message="处理完成，可以预览或继续下一步", result=result, finished=True)
    except InterruptedError as exc:
        _update(task_id, status="cancelled", stage="cancelled", message=str(exc), finished=True)
    except dr.dllm.ProviderContentPolicyError as exc:
        _update(task_id, status="failed", stage="needs_input",
                message="Provider 拒绝处理当前故事内容，请修改原始故事后再试",
                error={"code": "content_policy_refusal", "summary": str(exc),
                       "detail": traceback.format_exc(limit=8), "retryable": False,
                       "suggested_actions": ["移除露骨性内容、偷拍或胁迫细节",
                                              "改写为非露骨的悬疑冲突", "修改原始故事后重新提交"]},
                finished=True)
    except Exception as exc:
        _update(task_id, status="failed", stage="failed", message="处理失败，检查建议后可以重试",
                error={"code": exc.__class__.__name__, "summary": str(exc),
                       "detail": traceback.format_exc(limit=8), "retryable": True,
                       "suggested_actions": ["检查系统就绪状态", "确认素材仍然可访问", "重试任务"]}, finished=True)
    finally:
        # Stop renewing only after the terminal update above has landed, so the
        # row can never be left active-but-unleased mid-transition.
        lease_stop.set()
        dr._QA_RUN_ID.reset(qa_run_token)
        ai_config.reset_runtime_overrides(config_token)
        legacy_store.reset_current_user(token)


def _single_worker_loop(stop: threading.Event, idle_seconds: float) -> None:
    """Claim and run tasks until the shared stop event is set."""
    recover_expired()
    last_recovery = now()
    while not stop.is_set():
        # In multi-worker deployments this lets the surviving worker re-queue
        # tasks whose lease expired after another worker crashed.  Each worker
        # thread also runs recovery so a crashed thread/process is not required
        # for expired leases to be picked up.
        if now() - last_recovery >= 30:
            recover_expired()
            last_recovery = now()
        task_id = claim_next()
        if task_id:
            try:
                execute(task_id)
            except Exception:
                # One task must never silently kill a worker thread.
                traceback.print_exc()
        else:
            stop.wait(idle_seconds)


def worker_loop(stop: threading.Event | None = None, idle_seconds: float = 1.0,
                concurrency: int | None = None) -> None:
    """Run a pool of durable worker threads.

    The default is 2 concurrent workers.  Set ``H3_WORKER_CONCURRENCY`` (or pass
    ``concurrency`` explicitly) to control how many tasks may run at once, e.g.
    generating several asset images in parallel.
    """
    stop = stop or threading.Event()
    if concurrency is None:
        try:
            concurrency = int(os.environ.get("H3_WORKER_CONCURRENCY", "2"))
        except (TypeError, ValueError):
            concurrency = 2
    concurrency = max(1, concurrency)
    threads = [
        threading.Thread(target=_single_worker_loop, args=(stop, idle_seconds),
                         daemon=True, name=f"h3-worker-{i}")
        for i in range(concurrency)
    ]
    for thread in threads:
        thread.start()
    try:
        # Keep the process alive while its worker threads are healthy.  The
        # previous join loop returned after one timeout round whenever no stop
        # had been requested, which killed the daemon threads (and therefore
        # the whole worker process) after 10 seconds per thread.
        while not stop.wait(0.5):
            if not any(thread.is_alive() for thread in threads):
                break
    except KeyboardInterrupt:
        stop.set()
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=10.0)
