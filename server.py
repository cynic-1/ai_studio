#!/usr/bin/env python3
"""MiniMax H3 Studio — a multi-user, system-of-record web frontend.

The HTTP layer is intentionally standard-library-only.  Durable state is owned
by :mod:`studio_store` (SQLite).  ComfyUI remains the execution backend.

Authentication is bearer-token based; the browser stores the token in
``localStorage`` and the static bundle attaches it to every fetch.
"""

import json
import mimetypes
import os
import re
import secrets
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ai_config
import comfyui_client as cc
import drama as dr
import extensions as ext
import image_gen as ig
import prompt_enhancer as pe
import studio_store as store


PORT = int(os.environ.get("H3_FRONT_PORT", "8190"))
BIND_HOST = os.environ.get("H3_FRONT_HOST", "0.0.0.0")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
CLIENT_ID = "h3-studio-" + uuid.uuid4().hex[:8]
HISTORY_LIMIT = 1000

JOBS: dict = {}
JOBS_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _parse_resolution(value) -> tuple[int, int]:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return int(value[0]), int(value[1])
    m = re.fullmatch(r"\s*(\d{2,4})\s*[xX*]\s*(\d{2,4})\s*", str(value or ""))
    if not m:
        raise ValueError("分辨率格式应为 WxH，例如 1152x640")
    return int(m.group(1)), int(m.group(2))


def _queue_generation(payload: dict, prefix: str | None = None) -> str:
    mode = payload.get("mode", "t2v")
    prompt = (payload.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt is empty")
    width = int(payload.get("width", cc.default_width()))
    height = int(payload.get("height", cc.default_height()))
    seconds = float(payload.get("duration", cc.default_duration()))
    steps = int(payload.get("steps", cc.default_steps()))
    seed = payload.get("seed")
    seed = int(seed) if seed not in (None, "", "random") else secrets.randbits(48)
    if mode in ("t2v", "i2v", "i2v_ref", "l2v", "fl2v", "fl2v_ref"):
        graph = cc.build_t2v_graph(
            prompt, width, height, seconds, seed, steps,
            first_frame=payload.get("first_frame") or None,
            last_frame=payload.get("last_frame") or None,
            reference_images=payload.get("ref_images") or None,
            prefix=prefix or "video/MiniMax_H3_t2v")
    elif mode == "r2v":
        graph = cc.build_r2v_graph(
            prompt, width, height, seconds, seed, steps,
            ref_images=payload.get("ref_images") or None,
            ref_videos=payload.get("ref_videos") or None,
            ref_audios=payload.get("ref_audios") or None,
            ref_image_size=payload.get("ref_image_size", "match"),
            prefix=prefix or "video/MiniMax_H3_r2v")
    else:
        raise ValueError("invalid mode")
    return cc.queue_prompt(graph, CLIENT_ID)


def _record_payload(data: dict, user: dict | None = None, title: str | None = None) -> dict:
    params = dict(data.get("params") or {})
    params.setdefault("width", data.get("width"))
    params.setdefault("height", data.get("height"))
    params.setdefault("duration", data.get("duration"))
    params.setdefault("steps", data.get("steps"))
    params.setdefault("seed", data.get("seed"))
    params = {k: v for k, v in params.items() if v is not None}
    payload = {
        "id": secrets.token_hex(12),
        "user_id": user.get("id") if user else None,
        "title": title or (data.get("title") or ""),
        "mode": data.get("mode", "t2v"),
        "prompt": data.get("prompt", ""),
        "prompt_short": data.get("prompt", "")[:120],
        "params": params,
        "request": data,
        "status": "queued",
        "created_at": time.time(),
        "updated_at": time.time(),
    }
    if payload["title"]:
        payload["prompt_short"] = payload["title"]
    return payload


# ---------------------------------------------------------------------------
# job status (SQLite record + ComfyUI live state)
# ---------------------------------------------------------------------------

def job_snapshot(prompt_id: str, user: dict | None = None) -> dict:
    with JOBS_LOCK:
        job = {k: v for k, v in JOBS.get(prompt_id, {}).items() if not k.startswith("__")}
    record = store.get_generation_record(prompt_id, user)
    if record is None and not job:
        return {"id": prompt_id, "status": "unknown"}
    out = dict(record or {})
    out.setdefault("id", prompt_id)
    out.update(job)

    try:
        h = cc.get_history(prompt_id)
    except Exception:
        h = None
    if h:
        item = cc.find_output_video(h)
        if item:
            out["video"] = {
                "filename": item["filename"],
                "subfolder": item.get("subfolder", ""),
                "type": item.get("type", "output"),
                "url": f"/view?filename={urllib.parse.quote(item['filename'])}"
                       f"&subfolder={urllib.parse.quote(item.get('subfolder',''))}"
                       f"&type={urllib.parse.quote(item.get('type','output'))}",
            }
        status = h.get("status", {})
        if status.get("status_str") == "error" or status.get("completed") is False:
            out["status"] = "error"
            msgs = status.get("messages", [])
            err = ""
            for m in msgs:
                if isinstance(m, list) and m and m[0] == "execution_error":
                    err = (m[1] or {}).get("exception_message", "")
            out["error"] = err or "execution failed (see ComfyUI log)"
        elif "video" in out:
            out["status"] = "done"
            out["progress"] = out.get("progress_max") or out.get("progress")
        if record is not None:
            patch = {}
            for key in ("video", "status", "error"):
                if key in out and record.get(key) != out[key]:
                    patch[key] = out[key]
            if patch:
                try:
                    store.update_generation_record(prompt_id, patch, user)
                except ValueError:
                    pass

    if out.get("status") in (None, "waiting", "running"):
        try:
            q = cc.get_queue()
            running_ids = [i[1] for i in q.get("queue_running", [])]
            pending_ids = [i[1] for i in q.get("queue_pending", [])]
            if prompt_id in pending_ids:
                out["status"] = "queued"
                out["queue_position"] = pending_ids.index(prompt_id) + 1
            elif prompt_id in running_ids:
                out["status"] = "running"
            elif h is None:
                out["status"] = "queued"
        except Exception:
            pass
    out.setdefault("status", "queued")
    return out


def _submit_generation(data: dict, user: dict, title: str | None = None,
                       prefix: str | None = None) -> dict:
    prompt_id = _queue_generation(data, prefix)
    data = dict(data)
    data["seed"] = data.get("seed")
    record = _record_payload(data, user, title)
    record["id"] = prompt_id
    with JOBS_LOCK:
        JOBS[prompt_id] = {"status": "queued"}
    store.insert_generation_record(record)
    return {"prompt_id": prompt_id}


def _fork_generation(record_id: str, user: dict) -> dict:
    record = store.get_generation_record(record_id, user)
    if record is None:
        raise ValueError("记录不存在或无权访问")
    request = dict(record.get("request") or {})
    request.setdefault("mode", record.get("mode", "t2v"))
    request.setdefault("prompt", record.get("prompt", ""))
    request.setdefault("width", (record.get("params") or {}).get("width", cc.default_width()))
    request.setdefault("height", (record.get("params") or {}).get("height", cc.default_height()))
    request.setdefault("duration", (record.get("params") or {}).get("duration", cc.default_duration()))
    request.setdefault("steps", (record.get("params") or {}).get("steps", cc.default_steps()))
    request["seed"] = "random"
    title = (record.get("title") or record.get("prompt_short") or "Fork") + " (Fork)"
    prompt_id = _queue_generation(request, prefix=f"video/MiniMax_H3_{request.get('mode','t2v')}_fork")
    new_record = _record_payload(request, user, title)
    new_record.update({"id": prompt_id, "parent_id": record_id, "forked_from": record_id})
    with JOBS_LOCK:
        JOBS[prompt_id] = {"status": "queued"}
    store.insert_generation_record(new_record)
    return {"prompt_id": prompt_id}


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "H3Studio/2.0"

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code=200):
        self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _err(self, msg: str, code=400):
        self._json({"error": msg}, code)

    def _body_json(self) -> dict:
        n = int(self.headers.get("Content-Length", 0))
        if n <= 0:
            return {}
        if n > 16 * 1024 * 1024:
            raise ValueError("JSON body too large")
        raw = self.rfile.read(n)
        return json.loads(raw or b"{}")

    def _auth_user(self) -> dict | None:
        value = self.headers.get("Authorization", "")
        if not value.lower().startswith("bearer "):
            value = ""
        if value:
            user = store.resolve_session(value[7:].strip())
        else:
            cookie = self.headers.get("Cookie", "")
            m = re.search(r"(?:^|;\s*)h3_token=([^;]+)", cookie)
            user = store.resolve_session(m.group(1).strip() if m else None)
        store.set_current_user(user)
        return user

    def _require_user(self, admin: bool = False) -> dict | None:
        user = getattr(self, "user", None)
        if not user:
            self._err("unauthorized", 401)
            return None
        if admin and user.get("role") != "admin":
            self._err("admin required", 403)
            return None
        return user

    def _ensure_drama_access(self, pid: str) -> None:
        if not pid:
            raise ValueError("missing project_id")
        if not dr.can_access(self.user, pid):
            raise ValueError("项目不存在或无权访问")

    def log_message(self, fmt, *args):
        print(f"[h3-studio] {self.address_string()} {fmt % args}", flush=True)

    # ------------------------------- GET -------------------------------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        self.user = self._auth_user()
        try:
            if path == "/health":
                cfg = pe.llm_config()
                return self._json({
                    "comfyui": cc.server_alive(),
                    "llm": pe.llm_available(),
                    "llm_model": cfg.get("model") if pe.llm_available() else None,
                    "image": ig.image_gen_available(),
                    "authenticated": bool(self.user),
                    "user": self.user,
                })
            if path.startswith("/api/"):
                if path == "/api/auth/status":
                    return self._json({"authenticated": bool(self.user), "user": self.user})
                if not self._require_user():
                    return
                if path == "/api/auth/me":
                    return self._json({"user": self.user})
                if path == "/api/job":
                    qs = urllib.parse.parse_qs(parsed.query)
                    pid = (qs.get("id") or [""])[0]
                    if not pid:
                        return self._err("missing id")
                    return self._json(job_snapshot(pid, self.user))
                if path == "/api/recent":
                    return self._json({"jobs": store.list_generation_records(self.user, HISTORY_LIMIT)})
                if path == "/api/extension/list":
                    return self._json({"extensions": ext.list_extensions(self.user)})
                if path == "/api/extension/status":
                    eid = (urllib.parse.parse_qs(parsed.query).get("id") or [""])[0]
                    if not ext.can_access(self.user, eid):
                        return self._err("续写记录不存在或无权访问", 404)
                    return self._json(ext.public_status(eid))
                if path == "/api/extension/file":
                    qs = urllib.parse.parse_qs(parsed.query)
                    eid, name = (qs.get("id") or [""])[0], (qs.get("path") or [""])[0]
                    if not ext.can_access(self.user, eid):
                        return self._err("续写记录不存在或无权访问", 404)
                    return self._send_file(ext.file_path(eid, name))
                if path == "/api/random/markets":
                    return self._json({
                        "markets": [
                            {k: m.get(k) for k in ("id", "name", "description", "default_resolution", "is_enabled")}
                            for m in store.list_markets(self.user)
                        ]
                    })
                if path == "/api/admin/users":
                    if not self._require_user(admin=True):
                        return
                    return self._json({"users": store.list_users()})
                if path == "/api/admin/providers":
                    return self._json({"providers": store.list_providers(include_secrets=True, user=self.user)})
                if path == "/api/admin/skills":
                    return self._json({"skills": store.list_skill_configs(user=self.user)})
                if path == "/api/admin/markets":
                    return self._json({"markets": store.list_markets(self.user)})
                if path == "/api/admin/operations":
                    return self._json({"operations": ai_config.definitions(self.user)})
                if path.startswith("/api/drama/"):
                    return self._drama_get(parsed)
                return self._err("unknown endpoint", 404)
            if path == "/view":
                if not self._require_user():
                    return
                return self._proxy_view(parsed.query)
            # static files are public so the login page itself can load
            rel = path.lstrip("/") or "index.html"
            fpath = os.path.realpath(os.path.join(STATIC_DIR, rel))
            static_root = os.path.realpath(STATIC_DIR)
            if not fpath.startswith(static_root + os.sep) and fpath != static_root:
                return self._send(404, b"not found", "text/plain")
            if not os.path.isfile(fpath):
                return self._send(404, b"not found", "text/plain")
            ctype = mimetypes.guess_type(fpath)[0] or "application/octet-stream"
            with open(fpath, "rb") as f:
                data = f.read()
            return self._send(200, data, ctype)
        except urllib.error.HTTPError as e:
            return self._err(f"上游服务返回 {e.code}：{e.reason}", 502 if e.code >= 500 else 400)
        except urllib.error.URLError as e:
            return self._err(f"网络错误：{getattr(e, 'reason', e)}", 503)
        except Exception:
            traceback.print_exc()
            return self._err("internal error", 500)

    def _send_file(self, fpath: str, cache: bool = False):
        if not os.path.isfile(fpath):
            return self._send(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(fpath)[0] or "application/octet-stream"
        size = os.path.getsize(fpath)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "public, max-age=3600" if cache else "no-store")
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        with open(fpath, "rb") as f:
            while True:
                chunk = f.read(1 << 16)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _proxy_view(self, query: str):
        url = cc._url(f"/view?{query}")
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                ctype = r.headers.get("Content-Type", "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("Accept-Ranges", "none")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                while True:
                    chunk = r.read(1 << 16)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception:
            self._send(404, b"file not found", "text/plain")

    # ------------------------------ POST -------------------------------
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        self.user = self._auth_user()
        try:
            if path == "/api/auth/login":
                return self._auth_login()
            if not self._require_user():
                return
            if path == "/api/auth/logout":
                auth_header = self.headers.get("Authorization", "")
                token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
                if token:
                    store.revoke_session(token)
                # Also revoke cookie-based session
                cookie_header = self.headers.get("Cookie", "")
                for part in cookie_header.split(";"):
                    part = part.strip()
                    if part.startswith("session="):
                        session_token = part[len("session="):]
                        if session_token:
                            store.revoke_session(session_token)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
                return
            if path == "/api/auth/password":
                data = self._body_json()
                store.set_password(self.user["id"], data.get("password", ""))
                return self._json({"ok": True})
            if path == "/api/upload":
                return self._upload()
            if path == "/api/enhance":
                return self._enhance()
            if path == "/api/generate":
                return self._generate()
            if path == "/api/random-batch":
                return self._random_batch()
            if path == "/api/job/delete":
                data = self._body_json()
                store.delete_generation_record((data.get("id") or "").strip(), self.user)
                return self._json({"ok": True})
            if path == "/api/job/fork":
                data = self._body_json()
                return self._json(_fork_generation((data.get("id") or "").strip(), self.user))
            if path == "/api/extension/create":
                return self._extension_create()
            if path == "/api/extension/delete":
                data = self._body_json()
                eid = (data.get("id") or "").strip()
                if not ext.can_access(self.user, eid):
                    return self._err("续写记录不存在或无权访问", 404)
                ext.delete_extension(eid)
                return self._json({"ok": True})
            if path == "/api/extension/fork":
                data = self._body_json()
                return self._json(ext.fork_extension((data.get("id") or "").strip(), self.user))
            if path.startswith("/api/admin/users"):
                if not self._require_user(admin=True):
                    return
                return self._admin_post(path)
            if path.startswith("/api/admin/"):
                if not self._require_user():
                    return
                return self._admin_post(path)
            if path.startswith("/api/drama/"):
                return self._drama_post(path)
            return self._err("unknown endpoint", 404)
        except ValueError as e:
            return self._err(str(e))
        except urllib.error.HTTPError as e:
            return self._err(f"上游服务返回 {e.code}：{e.reason}", 502 if e.code >= 500 else 400)
        except urllib.error.URLError as e:
            return self._err(f"网络错误：{getattr(e, 'reason', e)}", 503)
        except Exception:
            traceback.print_exc()
            return self._err("internal error", 500)

    def _auth_login(self):
        data = self._body_json()
        user = store.verify_login(data.get("username", ""), data.get("password", ""))
        if not user:
            return self._err("用户名或密码错误", 401)
        session = store.create_session(user["id"])
        return self._json({"token": session["token"], "expires_at": session["expires_at"], "user": user})

    def _admin_post(self, path):
        data = self._body_json()
        if path == "/api/admin/users/create":
            return self._json(store.create_user(
                data.get("username", ""), data.get("password", ""),
                data.get("display_name", ""), data.get("role", "user")))
        if path == "/api/admin/users/update":
            return self._json(store.update_user(int(data.get("id")), data))
        if path == "/api/admin/users/password":
            return self._json(store.set_password(int(data.get("id")), data.get("password", "")))
        if path == "/api/admin/users/delete":
            store.delete_user(int(data.get("id")), self.user["id"])
            return self._json({"ok": True})
        if path == "/api/admin/providers/save":
            return self._json(store.upsert_provider(data, self.user))
        if path == "/api/admin/providers/active":
            return self._json(store.set_provider_active(
                int(data.get("id")), bool(data.get("active", True)), self.user))
        if path == "/api/admin/providers/delete":
            store.delete_provider(int(data.get("id")), self.user)
            return self._json({"ok": True})
        if path == "/api/admin/skills/save":
            return self._json(store.upsert_skill_config(data, self.user))
        if path == "/api/admin/skills/reset":
            return self._json(store.reset_skill_config(data.get("skill_key", ""), self.user))
        if path == "/api/admin/markets/save":
            return self._json(store.upsert_market(data, self.user))
        if path == "/api/admin/markets/delete":
            store.delete_market(int(data.get("id")), self.user)
            return self._json({"ok": True})
        if path == "/api/admin/operations/save":
            return self._json(ai_config.save(
                data.get("operation_key", ""), data.get("config") or {}, self.user,
                data.get("scope")))
        if path == "/api/admin/operations/reset":
            return self._json(ai_config.reset(
                data.get("operation_key", ""), self.user, data.get("scope")))
        return self._err("unknown admin endpoint", 404)

    def _upload(self):
        n = int(self.headers.get("Content-Length", 0))
        if n <= 0 or n > 2 * 1024 * 1024 * 1024:
            return self._err("bad upload size")
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._err("expected multipart/form-data")
        req = urllib.request.Request(
            cc._url("/upload/image"), data=self.rfile.read(n),
            headers={"Content-Type": ctype})
        with urllib.request.urlopen(req, timeout=600) as r:
            result = json.loads(r.read())
        name, subfolder = result.get("name", ""), result.get("subfolder", "")
        ref = f"{subfolder}/{name}" if subfolder else name
        return self._json({"name": name, "subfolder": subfolder, "ref": ref})

    def _enhance(self):
        data = self._body_json()
        mode = data.get("mode", "t2v")
        if mode not in ("t2v", "i2v", "i2v_ref", "l2v", "fl2v", "fl2v_ref", "r2v"):
            return self._err("invalid mode")
        out = pe.enhance(
            mode=mode,
            user_prompt=data.get("prompt", ""),
            duration=float(data.get("duration", 5)),
            ref_images=data.get("ref_images") or [],
            ref_videos=data.get("ref_videos") or [],
            ref_audios=data.get("ref_audios") or [],
            extra=data.get("extra", ""),
            use_llm=bool(data.get("use_llm", True)),
        )
        return self._json(out)

    def _generate(self):
        data = self._body_json()
        data.setdefault("mode", "t2v")
        data.setdefault("width", cc.default_width())
        data.setdefault("height", cc.default_height())
        data.setdefault("duration", cc.default_duration())
        data.setdefault("steps", cc.default_steps())
        data.setdefault("seed", "random")
        data["prompt"] = (data.get("prompt") or "").strip()
        if not data["prompt"]:
            return self._err("prompt is empty")
        return self._json(_submit_generation(data, self.user))

    def _random_batch(self):
        data = self._body_json()
        count = max(1, min(30, int(data.get("count", 4))))
        duration = float(data.get("duration", cc.default_duration()))
        steps = int(data.get("steps", cc.default_steps()))
        batch_seed = data.get("seed")
        market_id = data.get("market_id") or data.get("market")
        market = store.get_market(market_id, self.user)
        if market is None:
            return self._err("随机卡池不存在")
        width = data.get("width")
        height = data.get("height")
        if not width or not height:
            width, height = _parse_resolution(data.get("resolution") or market.get("default_resolution", "1152x640"))
        else:
            width, height = int(width), int(height)
        cards = store.draw_market_cards(market.get("id"), count, duration, self.user)
        jobs = []
        for card in cards:
            payload = {
                "mode": "t2v", "prompt": card["prompt"], "width": width, "height": height,
                "duration": duration, "steps": steps,
                "seed": batch_seed if batch_seed not in (None, "") else "random",
            }
            out = _submit_generation(payload, self.user, title="🎲 " + card["title"],
                                     prefix="video/MiniMax_H3_random")
            jobs.append({"id": out["prompt_id"], "title": "🎲 " + card["title"]})
        return self._json({"jobs": jobs, "market": market.get("name")})

    def _extension_create(self):
        data = self._body_json()
        parent_id = (data.get("parent_id") or "").strip()
        if not parent_id:
            return self._err("missing parent_id")
        parent = job_snapshot(parent_id, self.user)
        if not parent.get("prompt") and not parent.get("prompt_short"):
            return self._err("所选任务没有可用提示词")
        width, height = int(data.get("width", 1152)), int(data.get("height", 640))
        result = ext.create(parent, int(data.get("seconds", 15)), data.get("direction", ""),
                            width, height, int(data.get("steps", cc.default_steps())),
                            user_id=self.user.get("id"))
        return self._json(result)

    # --------------------------- comic drama ---------------------------
    def _drama_get(self, parsed):
        qs = urllib.parse.parse_qs(parsed.query)
        pid = (qs.get("id") or [""])[0]
        path = parsed.path
        if path == "/api/drama/list":
            return self._json({"projects": dr.list_projects(self.user)})
        if path == "/api/drama/project":
            return self._json(dr.get_project(pid, self.user))
        self._ensure_drama_access(pid)
        if path == "/api/drama/status":
            shots = dr._load_shots(pid)
            out, current = [], None
            for s in shots:
                info = {k: s.get(k) for k in
                        ("id", "index", "status", "error", "action", "duration",
                         "estimated_duration", "effective_duration", "actual_duration",
                         "capacity", "warnings", "dialogue", "timeline",
                         "output_video", "attempts", "prompt", "ref_pictures")}
                info["prompt_zh"] = s.get("prompt_zh") or ""
                info["prompt_locked"] = bool(s.get("prompt_locked"))
                info["keyframes"] = s.get("keyframes") or []
                info["split_reason"] = s.get("split_reason") or "scene_change"
                info["mode"] = s.get("generation_mode") or "r2v"
                info["first_last_frame"] = (s.get("first_frame_ref") and "i2v_first_frame"
                                            or "none")
                if s.get("prompt_id"):
                    with JOBS_LOCK:
                        j = {k: v for k, v in JOBS.get(s["prompt_id"], {}).items()
                             if not k.startswith("__")}
                    info["progress"] = j.get("progress", 0)
                    info["progress_max"] = j.get("progress_max", 0)
                if s["status"] in ("queued", "running"):
                    current = s["id"]
                out.append(info)
            return self._json({"current": current, "shots": out,
                               "done": sum(1 for s in shots if s["status"] == "done"),
                               "total": len(shots), "summary": dr.shot_plan_summary(shots)})
        if path == "/api/drama/asset/bootstrap/frames":
            return self._json(dr.bootstrap_frames(pid))
        if path == "/api/drama/asset/generate_all/status":
            return self._json(dr.asset_batch_status((qs.get("job_id") or [""])[0]))
        if path == "/api/drama/shots/ai-adjust/status":
            return self._json(dr.ai_adjust_shot_prompt_status((qs.get("job_id") or [""])[0]))
        if path == "/api/drama/compose/status":
            return self._json(dr.compose_status(pid))
        if path == "/api/drama/file":
            rel = (qs.get("path") or [""])[0]
            if not rel:
                return self._err("missing path")
            fpath = dr.safe_project_path(pid, rel)
            return self._send_file(fpath, cache=True)
        return self._err("unknown endpoint", 404)

    def _drama_post(self, path):
        if path == "/api/drama/asset/upload":
            fields, files = self._parse_multipart()
            if not files:
                return self._err("missing file")
            pid = fields.get("project_id", "")
            self._ensure_drama_access(pid)
            name, filename, data = files[0]
            return self._json(dr.upload_asset(
                pid, fields.get("kind", "char"), fields.get("target_id", ""), data, filename))
        if path == "/api/drama/shots/keyframe":
            fields, files = self._parse_multipart()
            if not files:
                return self._err("missing file")
            pid = fields.get("project_id", "")
            self._ensure_drama_access(pid)
            name, filename, data = files[0]
            return self._json(dr.upload_shot_keyframe(
                pid, fields.get("shot_id", ""), data, filename))
        data = self._body_json()
        if path == "/api/drama/create":
            return self._json(dr.create_project(
                data.get("title", ""), data.get("style_preset", "2d_comic"),
                data.get("style_string", ""), data.get("resolution"),
                data.get("steps", 15), data.get("speech_cps", dr.DEFAULT_SPEECH_CPS),
                user_id=self.user.get("id")))
        pid = data.get("project_id") or data.get("id") or ""
        self._ensure_drama_access(pid)
        if path == "/api/drama/bible":
            return self._json(dr.run_bible(pid, data.get("novel", "")))
        if path == "/api/drama/asset/bootstrap":
            return self._json(dr.bootstrap_start(pid, data.get("character_id", ""),
                                                 data.get("extra", ""),
                                                 data.get("variants", 1)))
        if path == "/api/drama/asset/fusion":
            return self._json(dr.fusion_start(
                pid, data.get("character_id", ""),
                data.get("face_ref", ""), data.get("outfit_ref", ""),
                data.get("extra", "")))
        if path == "/api/drama/asset/generate":
            return self._json(dr.generate_asset_image(
                pid, data.get("kind", ""), data.get("target_id", ""),
                data.get("extra", "")))
        if path == "/api/drama/asset/generate_all":
            return self._json(dr.generate_all_assets(
                pid, data.get("kinds"), bool(data.get("force", False))))
        if path == "/api/drama/asset/bootstrap/pick":
            return self._json(dr.bootstrap_pick(data.get("job_id", ""),
                                                data.get("frame", "")))
        if path == "/api/drama/shots/plan":
            out = dr.plan_shots(pid, data.get("speech_cps"))
            return self._json({"shots": out["shots"], "summary": out["audit"]["summary"],
                               "audit": out["audit"]})
        if path == "/api/drama/shots/validate":
            return self._json(dr.validate_shots(pid))
        if path == "/api/drama/shots/edit":
            return self._json(dr.edit_shot(pid, data.get("shot_id", ""),
                                           data.get("patch", {})))
        if path == "/api/drama/shots/prompt-zh":
            return self._json(dr.generate_shot_prompt_zh(pid, data.get("shot_id", "")))
        if path == "/api/drama/shots/ai-adjust":
            return self._json(dr.ai_adjust_shot_prompt_start(
                pid, data.get("shot_id", ""), data.get("instruction", ""),
                user_id=self.user.get("id")))
        if path == "/api/drama/shots/regenerate":
            return self._json(dr.regenerate_shot_prompt(
                pid, data.get("shot_id", ""), data.get("prompt_zh", "")))
        if path == "/api/drama/run":
            quality = data.get("quality", "final") if data.get("quality") in ("draft", "final") else "final"
            if data.get("force"):
                dr.reset_shots(pid, data.get("shot_ids"))
            preflight = dr.preflight_shots(pid, data.get("shot_ids"), quality=quality)
            return self._json({"status": dr.RUNNER.start(pid, data.get("shot_ids"), quality=quality),
                               "repair": {"changed": preflight["changed"]},
                               "quality": quality,
                               "asset_warnings": preflight.get("asset_warnings", []),
                               "shots": preflight["shots"],
                               "summary": preflight["summary"]})
        if path == "/api/drama/run/stop":
            return self._json({"status": dr.RUNNER.stop(pid)})
        if path == "/api/drama/shots/retry":
            return self._json({"status": dr.RUNNER.retry(pid, data.get("shot_id", ""))})
        if path == "/api/drama/shots/rerun":
            return self._json({"status": dr.rerun_shot(pid, data.get("shot_id", ""))})
        if path == "/api/drama/compose":
            return self._json(dr.compose_project(
                pid, bool(data.get("subtitles", True)), bool(data.get("burn_in", True))))
        if path == "/api/drama/delete":
            dr.delete_project(pid)
            return self._json({"ok": True})
        if path == "/api/drama/fork":
            return self._json(dr.fork_project(pid, self.user))
        return self._err("unknown endpoint", 404)

    def _parse_multipart(self):
        n = int(self.headers.get("Content-Length", 0))
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r'boundary="?([^";]+)"?', ctype)
        if not m:
            raise ValueError("not multipart")
        boundary = ("--" + m.group(1)).encode()
        body = self.rfile.read(n)
        fields, files = {}, []
        for part in body.split(boundary)[1:]:
            part = part.strip(b"\r\n")
            if part in (b"--", b""):
                continue
            head, _, content = part.partition(b"\r\n\r\n")
            dm = re.search(rb'name="([^"]*)"', head)
            fm = re.search(rb'filename="([^"]*)"', head)
            key = dm.group(1).decode() if dm else ""
            if fm:
                files.append((key, fm.group(1).decode(), content))
            else:
                fields[key] = content.decode("utf-8", "replace")
        return fields, files


def main():
    created_default = store.init_db()
    store.seed_provider_from_legacy("llm", *pe.legacy_llm_config().values())
    legacy_image = ig.legacy_image_config()
    store.seed_provider_from_legacy("image", legacy_image["base_url"],
                                    legacy_image["api_key"], legacy_image["model"])
    pidfile = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.pid")
    try:
        with open(pidfile, "w") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    dr.RUNNER.recover()
    server = ThreadingHTTPServer((BIND_HOST, PORT), Handler)
    server.daemon_threads = True
    llm_cfg = pe.llm_config()
    print(f"[h3-studio] MiniMax H3 Studio on http://{BIND_HOST}:{PORT}  "
          f"(ComfyUI {cc.comfy_host()}:{cc.comfy_port()})")
    print(f"[h3-studio] ComfyUI alive: {cc.server_alive()} | LLM rewrite: {pe.llm_available()} "
          f"({llm_cfg.get('model') if pe.llm_available() else 'not configured'})")
    if created_default:
        print("[h3-studio] No users found; created default admin "
              f"'{os.environ.get('H3_ADMIN_USERNAME', 'admin')}' / "
              f"'{os.environ.get('H3_ADMIN_PASSWORD', 'admin')}'")
        print("[h3-studio] Change this password immediately from the account-management UI.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ws_thread.stop()


ws_thread = cc.ComfyWebSocket(CLIENT_ID, JOBS, JOBS_LOCK)
ws_thread.start()


if __name__ == "__main__":
    main()
