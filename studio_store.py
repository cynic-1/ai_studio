"""System-of-record persistence and configuration for H3 Studio.

This module is intentionally dependency-free (standard library only).  It owns
the durable pieces of the workstation that used to be scattered across .env,
generation_history.json, in-memory dictionaries and hard-coded prompts:

  * users, password hashes and sessions
  * generation records (text-to-video / reference-to-video / forks)
  * AI providers (LLM + image)
  * editable prompt/skill overrides
  * random-card markets and their default resolutions

Files are stored under ``h3_frontend/data/`` in SQLite (WAL mode).  The legacy
``generation_history.json`` file is migrated into SQLite on first start but is
not modified, so an administrator can still inspect it if desired.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import string
import contextvars
import time

import ai_config
import random_prompts as rp


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("H3_DB_PATH", os.path.join(BASE_DIR, "data", "studio.sqlite3"))
DATA_DIR = os.path.dirname(DB_PATH)
LEGACY_HISTORY_FILE = os.path.join(BASE_DIR, "generation_history.json")

DEFAULT_HISTORY_LIMIT = 1000
SESSION_DAYS = float(os.environ.get("H3_SESSION_DAYS", "7"))

_current_user = contextvars.ContextVar("h3_current_user", default=None)


def now() -> float:
    return time.time()


def set_current_user(user: dict | None):
    """Set the user used by config resolution on the current request/thread."""
    return _current_user.set(user)


def reset_current_user(token) -> None:
    _current_user.reset(token)


def set_current_user_id(user_id: int | None):
    user = get_user_by_id(user_id) if user_id is not None else None
    return _current_user.set(user)


def current_user() -> dict | None:
    return _current_user.get()


def _connect() -> sqlite3.Connection:
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), 210_000
    ).hex()
    return digest, salt


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _json_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_loads(value, default):
    if value in (None, ""):
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _clean_username(username: str) -> str:
    username = (username or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_.-]{2,64}", username):
        raise ValueError("用户名需为 2-64 位字母、数字、点、下划线或短横线")
    return username


def _validate_password(password: str) -> str:
    if not isinstance(password, str) or len(password) < 4:
        raise ValueError("密码至少 4 个字符")
    return password


def _validate_role(role: str) -> str:
    role = (role or "user").strip().lower()
    if role not in ("admin", "user"):
        raise ValueError("角色只能是 admin 或 user")
    return role


def _validate_kind(kind: str) -> str:
    kind = (kind or "").strip().lower()
    if kind not in ("llm", "image"):
        raise ValueError("AI provider kind 只能是 llm 或 image")
    return kind


def _template(template: str, values: dict) -> str:
    """Safe template renderer.

    ``${name}`` placeholders are replaced; unknown placeholders are left
    unchanged so a partially edited template never crashes the pipeline.
    """
    return string.Template(template or "").safe_substitute(values)


def _row_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# schema + seed
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    salt TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'user',
    is_disabled INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_login_at REAL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS generation_records (
    id TEXT PRIMARY KEY,
    user_id INTEGER,
    title TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 't2v',
    prompt TEXT NOT NULL DEFAULT '',
    prompt_short TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL DEFAULT '{}',
    request_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    error TEXT,
    video_json TEXT,
    parent_id TEXT,
    forked_from TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    deleted_at REAL,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_generation_user_created
    ON generation_records(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_generation_deleted
    ON generation_records(deleted_at);

CREATE TABLE IF NOT EXISTS ai_providers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    base_url TEXT NOT NULL DEFAULT '',
    api_key TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    extra_json TEXT NOT NULL DEFAULT '{}',
    is_active INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_skill_configs (
    skill_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    user_template TEXT NOT NULL DEFAULT '',
    guide_text TEXT NOT NULL DEFAULT '',
    shared_guide TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'builtin',
    is_active INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_skill_overrides (
    user_id INTEGER NOT NULL,
    skill_key TEXT NOT NULL,
    name TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    user_template TEXT NOT NULL DEFAULT '',
    guide_text TEXT NOT NULL DEFAULT '',
    shared_guide TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'custom',
    is_active INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    PRIMARY KEY (user_id, skill_key),
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ai_operation_configs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    operation_key TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT 'custom',
    is_active INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_op_global_key
    ON ai_operation_configs(operation_key) WHERE user_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_op_user_key
    ON ai_operation_configs(user_id, operation_key) WHERE user_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS random_markets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    config_json TEXT NOT NULL DEFAULT '{}',
    default_resolution TEXT NOT NULL DEFAULT '1152x640',
    is_enabled INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY(created_by) REFERENCES users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


SKILL_DEFINITIONS = [
    {
        "skill_key": "t2v",
        "name": "文生 / 图生 / 首尾帧提示词优化",
        "mode": "h3_prompt",
    },
    {
        "skill_key": "r2v",
        "name": "参考生视频 Ref2VA 提示词优化",
        "mode": "h3_prompt",
    },
    {
        "skill_key": "drama_bible",
        "name": "漫剧：小说 → Bible / 剧本",
        "mode": "drama_llm",
    },
    {
        "skill_key": "drama_shots",
        "name": "漫剧：剧本 → 分镜导演",
        "mode": "drama_llm",
    },
    {
        "skill_key": "extension_direction",
        "name": "续写：AI 自动导演方向",
        "mode": "extension_llm",
    },
    {
        "skill_key": "zh_shot_improve",
        "name": "漫剧：单镜中文导演稿 AI 调整",
        "mode": "drama_llm",
    },
    {
        "skill_key": "asset_char",
        "name": "资产生成：角色整图",
        "mode": "image_asset",
    },
    {
        "skill_key": "asset_face",
        "name": "资产生成：角色脸部",
        "mode": "image_asset",
    },
    {
        "skill_key": "asset_outfit",
        "name": "资产生成：角色服装",
        "mode": "image_asset",
    },
    {
        "skill_key": "asset_location",
        "name": "资产生成：场景",
        "mode": "image_asset",
    },
    {
        "skill_key": "asset_prop",
        "name": "资产生成：道具",
        "mode": "image_asset",
    },
    {
        "skill_key": "asset_fusion",
        "name": "资产生成：脸 + 服装融合定妆",
        "mode": "h3_prompt",
    },
]


def _read_skill_file(name: str) -> str:
    path = os.path.join(BASE_DIR, "official_skill", name)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _r2v_shared_guide() -> str:
    base_full = _read_skill_file("base-en.txt")
    if "### 4.2" in base_full:
        return "### 4.2" + base_full.split("### 4.2", 1)[1]
    return base_full


def _builtin_system_prompt(skill_key: str) -> str:
    """The code's current built-in system prompt for a skill, when known."""
    if skill_key in ("t2v", "r2v"):
        try:
            import prompt_enhancer

            return prompt_enhancer._system_for_mode("r2v" if skill_key == "r2v" else "t2v")
        except Exception:
            return ""
    if skill_key == "drama_bible":
        try:
            import drama_llm

            return drama_llm._BIBLE_SYSTEM
        except Exception:
            return ""
    if skill_key == "drama_shots":
        try:
            import drama_llm

            return drama_llm._SHOTS_SYSTEM
        except Exception:
            return ""
    if skill_key == "extension_direction":
        return (
            "You are an imaginative short-film director. Create exactly one vivid continuation direction "
            "for a 15-second video chapter. It must continue the source rather than restart it, preserve its "
            "recognizable visual world, introduce one concrete new visual event, and end on a clean image that "
            "can start the next chapter. Across chapters, escalate the discovery or transformation. Output only "
            "a 70-120 word English production direction, with no headings, no markdown, no reference labels."
        )
    if skill_key == "zh_shot_improve":
        try:
            import drama

            return drama._ZH_IMPROVE_SYSTEM
        except Exception:
            return ""
    return ""


def _builtin_user_template(skill_key: str) -> str:
    """The code's current built-in user-message template, when known."""
    if skill_key == "t2v":
        return (
            "Requested video duration: ${duration} seconds.\n"
            "${ref_assets}\n\n"
            "User's raw request (may be in Chinese; rewrite descriptive parts into English, keep dialogue/lyrics/"
            "visible text in the original language):\n"
            '"""\n${user_prompt}\n"""\n'
            "This raw request is intentionally sparse. EXPAND it into a full, vivid, detail-rich prompt "
            "following the expansion directives and length targets — the user explicitly wants enrichment, "
            "not a reformatting of their own words.\n"
            "${extra}"
        )
    if skill_key == "r2v":
        return (
            "Requested video duration: ${duration} seconds.\n"
            "Reference assets provided by the user (labels are fixed by connection order):\n"
            "${ref_assets}\n\n"
            "User's raw request (may be in Chinese; rewrite descriptive parts into English, keep dialogue/lyrics/"
            "visible text in the original language):\n"
            '"""\n${user_prompt}\n"""\n'
            "This raw request is intentionally sparse. EXPAND it into a full, vivid, detail-rich prompt "
            "following the expansion directives and length targets — the user explicitly wants enrichment, "
            "not a reformatting of their own words.\n"
            "${extra}"
        )
    if skill_key == "drama_bible":
        return (
            "STYLE_PRESET=${style_preset}\n"
            "USER_STYLE_NOTES=${style_string}\n"
            "CANONICAL_PRESET_LOOK=${preset_header}\n\n"
            "NOVEL:\n${novel}"
        )
    if skill_key == "drama_shots":
        return "PROJECT_BIBLE:\n${bible_json}\n\nEPISODE_SCRIPT:\n${script_json}"
    if skill_key == "extension_direction":
        return (
            "Source prompt / source context:\n${source}\n\n"
            "Optional user preference: ${constraint}\n"
            "Write chapter ${chapter} of ${total}.\n"
            "Make the continuation surprising but visually coherent."
        )
    if skill_key == "zh_shot_improve":
        return '用户调整方向：${instruction}\n\n当前中文导演稿：\n"""\n${prompt_zh}\n"""'
    if skill_key == "asset_char":
        return (
            "${style_header}\n"
            "[Shot 1] A single character portrait: ${appearance}, wearing ${outfit}, standing in a neutral "
            "soft-lit studio, facing camera, chest-up framing, subtle idle motion (breathing, blinking). "
            "Personality register: ${personality}. Locked static medium-close shot, no cuts, no other "
            "characters. overall_soundscape: soft studio room tone.\nnon_diegetic_music: N/A ${extra}"
        )
    if skill_key == "asset_face":
        return (
            "${style_header}. Head-and-shoulders portrait: ${appearance}. Facing camera, neutral studio "
            "background, soft cinematic lighting, hyper-detailed facial features. Personality register: "
            "${personality}.${extra}"
        )
    if skill_key == "asset_outfit":
        return (
            "${style_header}. Outfit design sheet: ${outfit}. Full garment displayed on a plain neutral "
            "silhouette, studio background, high-fashion detail, exact materials and accessories.${extra}"
        )
    if skill_key == "asset_location":
        return (
            "${style_header}. ${description} ${grade} No people, no text, no signage, no logos.${extra}"
        )
    if skill_key == "asset_prop":
        return (
            "${style_header}. ${description}. Product-render style, white studio background, soft shadow "
            "beneath, hyper-detailed, consistent design.${extra}"
        )
    if skill_key == "asset_fusion":
        return (
            "subject_definitions:\n"
            "<Subject 1> is the face and identity shown in <Picture 1> - ${character_name}; facial features, "
            "hairstyle and expression come from the picture, never from new words.\n"
            "<Subject 2> is the outfit shown in <Picture 2> - exact wardrobe, materials, fit and accessories; "
            "do not invent clothing.\n\n"
            "summary:\n[reference generation] The target video shows <Subject 1> wearing <Subject 2> as a "
            "full-body character sheet: the character from <Picture 1> wearing the outfit from <Picture 2>, "
            "standing in a neutral soft-lit studio, facing camera.\n\n"
            "retention_analysis:\n"
            "<Subject 1> (appears in [Shot 1]): fully_preserved - facial features, hairstyle and expression "
            "exactly as in <Picture 1>.\n"
            "<Subject 2> (appears in [Shot 1]): fully_preserved - outfit, materials and accessories exactly "
            "as in <Picture 2>.\n\n"
            "detailed_description:\n${style_header}\n"
            "[Shot 1] Full-body view of <Subject 1> wearing <Subject 2>, standing centered in a neutral "
            "soft-lit studio, facing camera, subtle idle motion (breathing, blinking, weight shift). Locked "
            "static shot, no cuts, no other characters, no text, no logos, no watermarks.\n\n"
            "overall_soundscape:\nSoft studio room tone.\n\nnon_diegetic_music:\nN/A ${extra}"
        )
    return ""


def _builtin_guide_text(skill_key: str) -> str:
    if skill_key == "t2v":
        return _read_skill_file("base-en.txt")
    if skill_key == "r2v":
        return _read_skill_file("ref-en.txt")
    return ""


def _builtin_shared_guide(skill_key: str) -> str:
    if skill_key == "r2v":
        return _r2v_shared_guide()
    return ""


def _default_market() -> dict:
    return {
        "name": "官方默认奇幻卡池",
        "description": "系统内置的 H3 随机抽卡市场，包含场景、事件、运镜、环境声和音乐卡池。",
        "default_resolution": "1152x640",
        "is_enabled": 1,
        "config": {
            "scenes": list(rp.SCENES),
            "events": list(rp.EVENTS),
            "cameras": list(rp.CAMERAS),
            "sounds": list(rp.SOUNDS),
            "music": list(rp.MUSIC),
        },
    }


def _seed_skill_configs(conn: sqlite3.Connection):
    for item in SKILL_DEFINITIONS:
        conn.execute(
            """
            INSERT INTO ai_skill_configs
                (skill_key, name, mode, system_prompt, user_template, guide_text,
                 shared_guide, source, is_active, updated_at)
            VALUES (?, ?, ?, '', '', '', '', 'builtin', 1, ?)
            ON CONFLICT(skill_key) DO UPDATE SET
                name = excluded.name,
                mode = excluded.mode
            """,
            (item["skill_key"], item["name"], item["mode"], now()),
        )


def _seed_default_market(conn: sqlite3.Connection):
    row = conn.execute(
        "SELECT id FROM random_markets WHERE name = ?",
        ("官方默认奇幻卡池",),
    ).fetchone()
    if row is None:
        market = _default_market()
        conn.execute(
            """
            INSERT INTO random_markets
                (name, description, config_json, default_resolution, is_enabled,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                market["name"],
                market["description"],
                _json_dumps(market["config"]),
                market["default_resolution"],
                market["is_enabled"],
                now(),
                now(),
            ),
        )


def init_db() -> None:
    """Create the database and perform idempotent migrations/seeds."""
    with _connect() as conn:
        conn.executescript(SCHEMA)
        _ensure_column(conn, "ai_providers", "user_id", "INTEGER")
        _ensure_column(conn, "random_markets", "user_id", "INTEGER")
        _seed_skill_configs(conn)
        _seed_default_market(conn)
    created = ensure_default_admin()
    migrate_legacy_history()
    return created


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


# ---------------------------------------------------------------------------
# users
# ---------------------------------------------------------------------------

def ensure_default_admin() -> bool:
    """Create the first account only when the users table is empty.

    Credentials come from H3_ADMIN_USERNAME / H3_ADMIN_PASSWORD (or sensible
    local defaults).  The caller should print the resulting default so a LAN
    user can log in on first run.
    """
    username = os.environ.get("H3_ADMIN_USERNAME", "admin")
    password = os.environ.get("H3_ADMIN_PASSWORD", "admin")
    display_name = os.environ.get("H3_ADMIN_DISPLAY_NAME", "管理员")
    with _connect() as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        if count:
            return False
        create_user(username, password, display_name, "admin")
        return True


def create_user(username: str, password: str, display_name: str = "", role: str = "user") -> dict:
    username = _clean_username(username)
    password = _validate_password(password)
    role = _validate_role(role)
    digest, salt = _hash_password(password)
    ts = now()
    with _connect() as conn:
        try:
            cur = conn.execute(
                """
                INSERT INTO users
                    (username, password_hash, salt, display_name, role, is_disabled,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (username, digest, salt, display_name.strip(), role, ts, ts),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("用户名已存在") from exc
    user = get_user_by_id(cur.lastrowid)  # type: ignore[arg-type]
    return _public_user(user)


def get_user_by_id(user_id: int) -> dict | None:
    with _connect() as conn:
        return _row_dict(
            conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
        )


def get_user_by_username(username: str) -> dict | None:
    username = _clean_username(username)
    with _connect() as conn:
        return _row_dict(
            conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        )


def list_users() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM users ORDER BY created_at ASC, id ASC"
        ).fetchall()
    return [_public_user(dict(r)) for r in rows]


def update_user(user_id: int, patch: dict) -> dict:
    fields = []
    values: list = []
    if "display_name" in patch:
        fields.append("display_name = ?")
        values.append(str(patch.get("display_name") or "").strip())
    if "role" in patch:
        fields.append("role = ?")
        values.append(_validate_role(patch.get("role")))
    if "is_disabled" in patch:
        fields.append("is_disabled = ?")
        values.append(1 if patch.get("is_disabled") else 0)
    if not fields:
        user = get_user_by_id(user_id)
        if user is None:
            raise ValueError("用户不存在")
        return _public_user(user)
    fields.append("updated_at = ?")
    values.append(now())
    values.append(int(user_id))
    with _connect() as conn:
        conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", values)
    user = get_user_by_id(user_id)
    if user is None:
        raise ValueError("用户不存在")
    return _public_user(user)


def set_password(user_id: int, password: str) -> dict:
    password = _validate_password(password)
    digest, salt = _hash_password(password)
    with _connect() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, salt = ?, updated_at = ? WHERE id = ?",
            (digest, salt, now(), int(user_id)),
        )
        # Changing a password invalidates all other sessions for that account.
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))
    user = get_user_by_id(user_id)
    if user is None:
        raise ValueError("用户不存在")
    return _public_user(user)


def delete_user(user_id: int, actor_id: int) -> None:
    user = get_user_by_id(user_id)
    if user is None:
        raise ValueError("用户不存在")
    if user["id"] == actor_id:
        raise ValueError("不能删除当前登录账号")
    if user["role"] == "admin":
        with _connect() as conn:
            admins = conn.execute(
                "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND is_disabled = 0"
            ).fetchone()["n"]
        if admins <= 1:
            raise ValueError("系统必须保留至少一个可用管理员")
    with _connect() as conn:
        conn.execute("DELETE FROM users WHERE id = ?", (int(user_id),))


def _public_user(user: dict) -> dict:
    return {
        "id": user["id"],
        "username": user["username"],
        "display_name": user["display_name"],
        "role": user["role"],
        "is_disabled": bool(user["is_disabled"]),
        "created_at": user["created_at"],
        "updated_at": user["updated_at"],
        "last_login_at": user["last_login_at"],
    }


def verify_login(username: str, password: str) -> dict | None:
    user = get_user_by_username(username)
    if not user or user["is_disabled"]:
        return None
    digest, _ = _hash_password(password, user["salt"])
    if not secrets.compare_digest(digest, user["password_hash"]):
        return None
    with _connect() as conn:
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now(), user["id"]))
    user["last_login_at"] = now()
    return _public_user(user)


def create_session(user_id: int) -> dict:
    token = secrets.token_urlsafe(32)
    created = now()
    expires = created + SESSION_DAYS * 86400
    with _connect() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (created,))
        conn.execute(
            "INSERT INTO sessions(token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (_token_hash(token), int(user_id), created, expires),
        )
    return {"token": token, "expires_at": expires}


def resolve_session(token: str | None) -> dict | None:
    if not token:
        return None
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT u.*, s.expires_at AS session_expires_at
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ? AND s.expires_at > ?
            """,
            (_token_hash(token), now()),
        ).fetchone()
    if row is None:
        return None
    user = dict(row)
    if user.get("is_disabled"):
        return None
    return _public_user(user)


def revoke_session(token: str | None) -> None:
    if not token:
        return
    with _connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))


def is_admin(user: dict | None) -> bool:
    return bool(user and user.get("role") == "admin")


# ---------------------------------------------------------------------------
# generation records
# ---------------------------------------------------------------------------

def _record_visible_where(user: dict | None, deleted: bool = False) -> tuple[str, list]:
    if is_admin(user):
        where = "deleted_at IS NOT NULL" if deleted else "deleted_at IS NULL"
        return where, []
    if not user:
        return "0", []
    where = "deleted_at IS NOT NULL" if deleted else "deleted_at IS NULL"
    return f"({where}) AND user_id = ?", [int(user["id"])]


def _record_from_row(row: sqlite3.Row) -> dict:
    record = dict(row)
    record["params"] = _json_loads(record.pop("params_json", None), {})
    record["request"] = _json_loads(record.pop("request_json", None), {})
    record["video"] = _json_loads(record.pop("video_json", None), None)
    record["deleted"] = record.get("deleted_at") is not None
    return record


def insert_generation_record(record: dict) -> dict:
    ts = now()
    record.setdefault("id", secrets.token_hex(12))
    record.setdefault("title", "")
    record.setdefault("mode", "t2v")
    record.setdefault("prompt", "")
    record.setdefault("prompt_short", record["title"] or record["prompt"][:120])
    record.setdefault("params", {})
    record.setdefault("request", {})
    record.setdefault("status", "queued")
    record.setdefault("created_at", ts)
    record.setdefault("updated_at", ts)
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO generation_records
                (id, user_id, title, mode, prompt, prompt_short, params_json,
                 request_json, status, error, video_json, parent_id, forked_from,
                 created_at, updated_at, deleted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                prompt = excluded.prompt,
                prompt_short = excluded.prompt_short,
                params_json = excluded.params_json,
                request_json = excluded.request_json,
                updated_at = excluded.updated_at
            """,
            (
                record["id"],
                record.get("user_id"),
                record["title"],
                record["mode"],
                record["prompt"],
                record["prompt_short"],
                _json_dumps(record["params"]),
                _json_dumps(record["request"]),
                record["status"],
                record.get("error"),
                _json_dumps(record.get("video")) if record.get("video") else None,
                record.get("parent_id"),
                record.get("forked_from"),
                record["created_at"],
                record["updated_at"],
            ),
        )
    return get_generation_record(record["id"], user_id_override=record.get("user_id"))


def update_generation_record(record_id: str, patch: dict, user: dict | None = None) -> dict:
    if user is not None:
        record = get_generation_record(record_id, user)
        if record is None:
            raise ValueError("记录不存在或无权访问")
    fields = []
    values: list = []
    for key in ("title", "prompt", "prompt_short", "status", "error", "parent_id", "forked_from"):
        if key in patch:
            fields.append(f"{key} = ?")
            values.append(patch[key])
    if "params" in patch:
        fields.append("params_json = ?")
        values.append(_json_dumps(patch["params"]))
    if "request" in patch:
        fields.append("request_json = ?")
        values.append(_json_dumps(patch["request"]))
    if "video" in patch:
        fields.append("video_json = ?")
        values.append(_json_dumps(patch["video"]) if patch["video"] is not None else None)
    fields.append("updated_at = ?")
    values.append(now())
    values.append(record_id)
    with _connect() as conn:
        conn.execute(
            f"UPDATE generation_records SET {', '.join(fields)} WHERE id = ?", values
        )
    return get_generation_record(record_id, user)


def list_generation_records(user: dict | None, limit: int = DEFAULT_HISTORY_LIMIT) -> list[dict]:
    where, args = _record_visible_where(user)
    args = list(args)
    args.append(max(1, min(int(limit), 5000)))
    with _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM generation_records
            WHERE {where}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            args,
        ).fetchall()
    return [_record_from_row(r) for r in rows]


def get_generation_record(
    record_id: str, user: dict | None = None, user_id_override: int | None = None
) -> dict | None:
    with _connect() as conn:
        if user_id_override is not None:
            row = conn.execute(
                "SELECT * FROM generation_records WHERE id = ?", (record_id,)
            ).fetchone()
        else:
            where, args = _record_visible_where(user)
            args = list(args)
            args.append(record_id)
            row = conn.execute(
                f"SELECT * FROM generation_records WHERE {where} AND id = ?", args
            ).fetchone()
    return _record_from_row(row) if row else None


def delete_generation_record(record_id: str, user: dict) -> None:
    record = get_generation_record(record_id, user)
    if record is None:
        raise ValueError("记录不存在或无权删除")
    with _connect() as conn:
        conn.execute(
            "UPDATE generation_records SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now(), now(), record_id),
        )


def count_generation_records(user: dict | None = None) -> int:
    where, args = _record_visible_where(user)
    with _connect() as conn:
        return conn.execute(
            f"SELECT COUNT(*) AS n FROM generation_records WHERE {where}", args
        ).fetchone()["n"]


def migrate_legacy_history() -> None:
    """Backfill old generation_history.json into SQLite without deleting it."""
    if not os.path.isfile(LEGACY_HISTORY_FILE):
        return
    try:
        with open(LEGACY_HISTORY_FILE, "r", encoding="utf-8") as f:
            legacy = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(legacy, list):
        return
    with _connect() as conn:
        admin = conn.execute(
            "SELECT id FROM users WHERE role = 'admin' AND is_disabled = 0 ORDER BY id LIMIT 1"
        ).fetchone()
        admin_id = admin["id"] if admin else None
        known_ids = {
            row["id"]
            for row in conn.execute("SELECT id FROM generation_records").fetchall()
        }
        inserted = 0
        for item in legacy:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if item["id"] in known_ids:
                continue
            conn.execute(
                """
                INSERT OR IGNORE INTO generation_records
                    (id, user_id, title, mode, prompt, prompt_short, params_json,
                     request_json, status, error, video_json, created_at, updated_at,
                     deleted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    item["id"],
                    admin_id,
                    item.get("title") or item.get("prompt_short") or "",
                    item.get("mode", "t2v"),
                    item.get("prompt") or item.get("prompt_short") or "",
                    item.get("prompt_short") or item.get("prompt", "")[:120],
                    _json_dumps(item.get("params", {})),
                    _json_dumps(item.get("request", {})),
                    item.get("status", "queued"),
                    item.get("error"),
                    _json_dumps(item.get("video")) if item.get("video") else None,
                    item.get("created") or now(),
                    item.get("updated") or item.get("created") or now(),
                ),
            )
            known_ids.add(item["id"])
            inserted += 1


# ---------------------------------------------------------------------------
# AI providers
# ---------------------------------------------------------------------------

def _provider_dict(row: sqlite3.Row, include_secrets: bool = False,
                   user: dict | None = None) -> dict:
    provider = dict(row)
    provider["extra"] = _json_loads(provider.pop("extra_json", None), {})
    provider["is_active"] = bool(provider["is_active"])
    provider["scope"] = "user" if provider.get("user_id") is not None else "global"
    flag = provider.pop("_api_key_flag", False)
    if not include_secrets:
        provider["api_key"] = ""
        provider["has_api_key"] = bool(flag)
    else:
        provider["has_api_key"] = bool(provider["api_key"])
        if user and user.get("role") != "admin" and provider.get("user_id") is None:
            provider["api_key"] = ""
    return provider


def _provider_access(user: dict | None) -> tuple[str, list]:
    if user is None:
        user = current_user()
    if not user:
        return "0", []
    if user.get("role") == "admin":
        return "1", []
    return "(user_id IS NULL OR user_id = ?)", [int(user["id"])]


def list_providers(include_secrets: bool = False, user: dict | None = None) -> list[dict]:
    user = user or current_user()
    where, args = _provider_access(user)
    with _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT *, (api_key <> '') AS _api_key_flag
            FROM ai_providers
            WHERE {where}
            ORDER BY kind, is_active DESC, user_id NULLS LAST, id
            """,
            args,
        ).fetchall()
    return [_provider_dict(r, include_secrets, user) for r in rows]


def active_provider(kind: str, user: dict | None = None,
                    provider_id: int | None = None) -> dict | None:
    kind = _validate_kind(kind)
    user = user or current_user()
    with _connect() as conn:
        if provider_id is not None:
            if user:
                row = conn.execute(
                    """
                    SELECT * FROM ai_providers
                    WHERE id = ? AND kind = ? AND (user_id IS NULL OR user_id = ?)
                    """,
                    (int(provider_id), kind, int(user["id"])),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM ai_providers WHERE id = ? AND kind = ? AND user_id IS NULL",
                    (int(provider_id), kind),
                ).fetchone()
        elif user:
            row = conn.execute(
                """
                SELECT * FROM ai_providers
                WHERE kind = ? AND is_active = 1 AND user_id = ?
                ORDER BY updated_at DESC, id DESC LIMIT 1
                """,
                (kind, int(user["id"])),
            ).fetchone()
        else:
            row = None
        if provider_id is None and row is None:
            row = conn.execute(
                """
                SELECT * FROM ai_providers
                WHERE kind = ? AND is_active = 1 AND user_id IS NULL
                ORDER BY updated_at DESC, id DESC LIMIT 1
                """,
                (kind,),
            ).fetchone()
    if row is None:
        return None
    provider = dict(row)
    provider["extra"] = _json_loads(provider.pop("extra_json", None), {})
    provider["provider_id"] = provider["id"]
    provider["scope"] = "user" if provider.get("user_id") is not None else "global"
    return provider


def seed_provider_from_legacy(kind: str, base_url: str, api_key: str, model: str) -> bool:
    """Create a global provider from .env only if none exists for that kind."""
    if not base_url or not api_key:
        return False
    with _connect() as conn:
        existing = conn.execute(
            "SELECT COUNT(*) AS n FROM ai_providers WHERE kind = ?", (kind,)
        ).fetchone()["n"]
        if existing:
            return False
        name = "LLM (.env)" if kind == "llm" else "Image (.env)"
        conn.execute(
            """
            INSERT INTO ai_providers
                (user_id, name, kind, base_url, api_key, model, extra_json, is_active,
                 created_at, updated_at)
            VALUES (NULL, ?, ?, ?, ?, ?, '{}', 1, ?, ?)
            """,
            (name, kind, base_url.rstrip("/"), api_key, model, now(), now()),
        )
    return True


def upsert_provider(data: dict, user: dict | None = None) -> dict:
    user = user or current_user()
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError("Provider 名称不能为空")
    kind = _validate_kind(data.get("kind"))
    base_url = (data.get("base_url") or "").strip().rstrip("/")
    api_key = data.get("api_key") or ""
    model = (data.get("model") or "").strip()
    extra = data.get("extra") or {}
    if not isinstance(extra, dict):
        try:
            extra = json.loads(extra)
        except (TypeError, ValueError):
            raise ValueError("extra 必须是 JSON 对象")
    ts = now()
    provider_id = data.get("id")
    with _connect() as conn:
        if provider_id:
            existing = conn.execute(
                "SELECT id, user_id, api_key FROM ai_providers WHERE id = ?", (int(provider_id),)
            ).fetchone()
            if existing is None:
                raise ValueError("Provider 不存在")
            if user is None or (user.get("role") != "admin" and existing["user_id"] != user.get("id")):
                raise ValueError("无权修改该 Provider")
            target_user_id = existing["user_id"]
            conn.execute(
                """
                UPDATE ai_providers
                SET name = ?, kind = ?, base_url = ?, api_key = ?, user_id = ?,
                    model = ?, extra_json = ?, is_active = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    kind,
                    base_url,
                    api_key or existing["api_key"],
                    target_user_id,
                    model,
                    _json_dumps(extra),
                    1 if data.get("is_active", True) else 0,
                    ts,
                    int(provider_id),
                ),
            )
            row = conn.execute(
                "SELECT id FROM ai_providers WHERE id = ?", (int(provider_id),)
            ).fetchone()
        else:
            if user is None:
                target_user_id = None
            elif user.get("role") == "admin":
                target_user_id = data.get("user_id")
            else:
                target_user_id = int(user["id"])
            conn.execute(
                """
                INSERT INTO ai_providers
                    (user_id, name, kind, base_url, api_key, model, extra_json, is_active,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_user_id,
                    name,
                    kind,
                    base_url,
                    api_key,
                    model,
                    _json_dumps(extra),
                    1 if data.get("is_active", True) else 0,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT id FROM ai_providers WHERE name = ? AND user_id IS ?", (name, target_user_id)
            ).fetchone()
    provider = get_provider(row["id"], include_secrets=True, user=user)
    if provider is None:
        raise ValueError("Provider 保存失败")
    if provider["is_active"]:
        _deactivate_other_providers(kind, provider["id"], provider.get("user_id"))
    return provider


def get_provider(provider_id: int, include_secrets: bool = False,
                 user: dict | None = None) -> dict | None:
    user = user or current_user()
    where, args = _provider_access(user)
    args = list(args)
    args.append(int(provider_id))
    with _connect() as conn:
        row = conn.execute(
            f"""
            SELECT *, (api_key <> '') AS _api_key_flag
            FROM ai_providers
            WHERE {where} AND id = ?
            """,
            args,
        ).fetchone()
    return _provider_dict(row, include_secrets, user) if row else None


def set_provider_active(provider_id: int, active: bool, user: dict | None = None) -> dict:
    user = user or current_user()
    provider = get_provider(provider_id, user=user)
    if provider is None:
        raise ValueError("Provider 不存在或无权访问")
    with _connect() as conn:
        conn.execute(
            "UPDATE ai_providers SET is_active = ?, updated_at = ? WHERE id = ?",
            (1 if active else 0, now(), int(provider_id)),
        )
        if active:
            _deactivate_other_providers(provider["kind"], int(provider_id), provider.get("user_id"))
    return get_provider(provider_id, user=user)


def delete_provider(provider_id: int, user: dict | None = None) -> None:
    user = user or current_user()
    provider = get_provider(provider_id, user=user)
    if provider is None:
        raise ValueError("Provider 不存在或无权访问")
    if user.get("role") != "admin" and provider.get("scope") == "global":
        raise ValueError("普通用户不能删除全局 Provider")
    with _connect() as conn:
        conn.execute("DELETE FROM ai_providers WHERE id = ?", (int(provider_id),))


def _deactivate_other_providers(kind: str, provider_id: int, user_id: int | None) -> None:
    with _connect() as conn:
        if user_id is None:
            conn.execute(
                "UPDATE ai_providers SET is_active = 0, updated_at = ? "
                "WHERE kind = ? AND id <> ? AND user_id IS NULL",
                (now(), kind, int(provider_id)),
            )
        else:
            conn.execute(
                "UPDATE ai_providers SET is_active = 0, updated_at = ? "
                "WHERE kind = ? AND id <> ? AND user_id = ?",
                (now(), kind, int(provider_id), int(user_id)),
            )


# ---------------------------------------------------------------------------
# AI skill / prompt overrides
# ---------------------------------------------------------------------------

def _merge_skill(base: dict | None, override: dict | None) -> dict:
    merged = dict(base or {})
    merged["skill_key"] = (override or base or {}).get("skill_key", "")
    if override:
        for key in ("name", "mode", "system_prompt", "user_template", "guide_text",
                    "shared_guide", "source", "is_active", "updated_at"):
            if key in override and override.get(key) not in (None, ""):
                merged[key] = override[key]
        merged["user_override"] = True
    return merged


def list_skill_configs(include_effective: bool = True,
                       user: dict | None = None) -> list[dict]:
    user = user or current_user()
    with _connect() as conn:
        base_rows = conn.execute(
            "SELECT * FROM ai_skill_configs ORDER BY skill_key"
        ).fetchall()
        override_rows = []
        if user:
            override_rows = conn.execute(
                "SELECT * FROM ai_skill_overrides WHERE user_id = ? ORDER BY skill_key",
                (int(user["id"]),),
            ).fetchall()
    bases = {r["skill_key"]: dict(r) for r in base_rows}
    overrides = {r["skill_key"]: dict(r) for r in override_rows}
    keys = sorted(set(bases) | set(overrides))
    out = [_merge_skill(bases.get(k), overrides.get(k)) for k in keys]
    if not include_effective:
        return out
    for cfg in out:
        key = cfg["skill_key"]
        if not cfg.get("system_prompt"):
            cfg["system_prompt"] = _builtin_system_prompt(key)
        if not cfg.get("user_template"):
            cfg["user_template"] = _builtin_user_template(key)
        if not cfg.get("guide_text"):
            cfg["guide_text"] = _builtin_guide_text(key)
        if not cfg.get("shared_guide"):
            cfg["shared_guide"] = _builtin_shared_guide(key)
        cfg["effective"] = True
    return out


def get_skill_config(skill_key: str, user: dict | None = None) -> dict | None:
    user = user or current_user()
    with _connect() as conn:
        base = conn.execute(
            "SELECT * FROM ai_skill_configs WHERE skill_key = ?", (skill_key,)
        ).fetchone()
        override = None
        if user:
            override = conn.execute(
                "SELECT * FROM ai_skill_overrides WHERE user_id = ? AND skill_key = ?",
                (int(user["id"]), skill_key),
            ).fetchone()
    base_d = dict(base) if base else None
    override_d = dict(override) if override else None
    return _merge_skill(base_d, override_d) if (base_d or override_d) else None


def upsert_skill_config(data: dict, user: dict | None = None) -> dict:
    user = user or current_user()
    skill_key = (data.get("skill_key") or "").strip()
    if not re.fullmatch(r"[a-z0-9_]{2,64}", skill_key):
        raise ValueError("skill_key 只能包含小写字母、数字和下划线")
    name = (data.get("name") or skill_key).strip()
    values = (
        skill_key,
        name,
        (data.get("mode") or "").strip(),
        data.get("system_prompt") or "",
        data.get("user_template") or "",
        data.get("guide_text") or "",
        data.get("shared_guide") or "",
        (data.get("source") or "custom").strip(),
        1 if data.get("is_active", True) else 0,
        now(),
    )
    with _connect() as conn:
        if user and user.get("role") != "admin":
            conn.execute(
                """
                INSERT INTO ai_skill_overrides
                    (user_id, skill_key, name, mode, system_prompt, user_template,
                     guide_text, shared_guide, source, is_active, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, skill_key) DO UPDATE SET
                    name = excluded.name,
                    mode = excluded.mode,
                    system_prompt = excluded.system_prompt,
                    user_template = excluded.user_template,
                    guide_text = excluded.guide_text,
                    shared_guide = excluded.shared_guide,
                    source = excluded.source,
                    is_active = excluded.is_active,
                    updated_at = excluded.updated_at
                """,
                (int(user["id"]),) + values,
            )
        else:
            conn.execute(
                """
                INSERT INTO ai_skill_configs
                    (skill_key, name, mode, system_prompt, user_template, guide_text,
                     shared_guide, source, is_active, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(skill_key) DO UPDATE SET
                    name = excluded.name,
                    mode = excluded.mode,
                    system_prompt = excluded.system_prompt,
                    user_template = excluded.user_template,
                    guide_text = excluded.guide_text,
                    shared_guide = excluded.shared_guide,
                    source = excluded.source,
                    is_active = excluded.is_active,
                    updated_at = excluded.updated_at
                """,
                values,
            )
    return get_skill_config(skill_key, user)


def reset_skill_config(skill_key: str, user: dict | None = None) -> dict:
    user = user or current_user()
    if user and user.get("role") != "admin":
        with _connect() as conn:
            conn.execute(
                "DELETE FROM ai_skill_overrides WHERE user_id = ? AND skill_key = ?",
                (int(user["id"]), skill_key),
            )
        return get_skill_config(skill_key, user) or {}
    default = next(
        (s for s in SKILL_DEFINITIONS if s["skill_key"] == skill_key),
        {"skill_key": skill_key, "name": skill_key, "mode": ""},
    )
    return upsert_skill_config(
        {
            "skill_key": skill_key,
            "name": default["name"],
            "mode": default["mode"],
            "system_prompt": "",
            "user_template": "",
            "guide_text": "",
            "shared_guide": "",
            "source": "builtin",
            "is_active": True,
        },
        user,
    )


def skill_system_prompt(skill_key: str, default: str, values: dict | None = None,
                        user: dict | None = None) -> str:
    """Return the editable system prompt for a skill, or ``default``."""
    cfg = get_skill_config(skill_key, user)
    if not cfg or not cfg.get("is_active"):
        return default
    text = (cfg.get("system_prompt") or "").strip()
    if not text:
        return default
    return _template(text, values or {})


def skill_user_message(skill_key: str, default: str, values: dict | None = None,
                       user: dict | None = None) -> str:
    cfg = get_skill_config(skill_key, user)
    if not cfg or not cfg.get("is_active"):
        return default
    text = (cfg.get("user_template") or "").strip()
    if not text:
        return default
    return _template(text, values or {})


def skill_guide(skill_key: str, default: str, user: dict | None = None) -> str:
    cfg = get_skill_config(skill_key, user)
    if not cfg or not cfg.get("is_active"):
        return default
    return (cfg.get("guide_text") or "").strip() or default


def skill_shared_guide(skill_key: str, default: str, user: dict | None = None) -> str:
    cfg = get_skill_config(skill_key, user)
    if not cfg or not cfg.get("is_active"):
        return default
    return (cfg.get("shared_guide") or "").strip() or default


# ---------------------------------------------------------------------------
# AI operation configs (global defaults + per-user overrides)
# ---------------------------------------------------------------------------

def _ai_operation_dict(row: sqlite3.Row) -> dict:
    out = dict(row)
    out["config"] = _json_loads(out.pop("config_json", None), {})
    out["is_active"] = bool(out["is_active"])
    out["scope"] = "user" if out.get("user_id") is not None else "global"
    return out


def _ai_operation_access(user: dict | None) -> tuple[str, list]:
    if user is None:
        user = current_user()
    if not user:
        return "user_id IS NULL", []
    if user.get("role") == "admin":
        return "1", []
    return "(user_id IS NULL OR user_id = ?)", [int(user["id"])]


def list_ai_operation_configs(user: dict | None = None) -> list[dict]:
    user = user or current_user()
    where, args = _ai_operation_access(user)
    with _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM ai_operation_configs
            WHERE {where}
            ORDER BY operation_key, user_id NULLS LAST, updated_at DESC
            """,
            args,
        ).fetchall()
    return [_ai_operation_dict(r) for r in rows]


def upsert_ai_operation_config(data: dict, user: dict | None = None) -> dict:
    user = user or current_user()
    operation_key = (data.get("operation_key") or "").strip()
    if not re.fullmatch(r"[a-z0-9_]{2,64}", operation_key):
        raise ValueError("operation_key 只能包含小写字母、数字和下划线")
    config = data.get("config") or {}
    if not isinstance(config, dict):
        try:
            config = json.loads(config)
        except (TypeError, ValueError):
            raise ValueError("AI 操作配置必须是 JSON 对象")
        if not isinstance(config, dict):
            raise ValueError("AI 操作配置必须是 JSON 对象")

    if user is None:
        target_user_id = None
    elif user.get("role") == "admin" and (data.get("scope") or "global") == "global":
        target_user_id = None
    else:
        target_user_id = int(user["id"])

    ts = now()
    with _connect() as conn:
        existing = conn.execute(
            """
            SELECT id, user_id FROM ai_operation_configs
            WHERE operation_key = ? AND (user_id IS ? OR user_id = ?)
            ORDER BY user_id NULLS LAST
            """,
            (operation_key, target_user_id, target_user_id),
        ).fetchone()
        # The SQL above can match either a global row or a user row. Prefer an
        # exact scope match before falling back to the first existing row.
        rows = conn.execute(
            """
            SELECT id, user_id FROM ai_operation_configs
            WHERE operation_key = ?
            ORDER BY user_id NULLS LAST, id
            """,
            (operation_key,),
        ).fetchall()
        exact = next((r for r in rows if r["user_id"] == target_user_id), None)
        existing = exact or (existing if existing else None)
        if existing is None:
            cur = conn.execute(
                """
                INSERT INTO ai_operation_configs
                    (user_id, operation_key, config_json, source, is_active, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    target_user_id,
                    operation_key,
                    _json_dumps(config),
                    (data.get("source") or "custom"),
                    1 if data.get("is_active", True) else 0,
                    ts,
                ),
            )
            row_id = cur.lastrowid
        else:
            row_id = existing["id"]
            if user is not None and user.get("role") != "admin" and existing["user_id"] != user.get("id"):
                raise ValueError("无权修改该 AI 操作配置")
            conn.execute(
                """
                UPDATE ai_operation_configs
                SET user_id = ?, config_json = ?, source = ?, is_active = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    target_user_id,
                    _json_dumps(config),
                    (data.get("source") or "custom"),
                    1 if data.get("is_active", True) else 0,
                    ts,
                    int(row_id),
                ),
            )
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM ai_operation_configs WHERE id = ?", (int(row_id),)
        ).fetchone()
    return _ai_operation_dict(row) if row else {}


def reset_ai_operation_config(operation_key: str, user: dict | None = None,
                              scope: str | None = None) -> None:
    user = user or current_user()
    if user is None:
        target_user_id = None
    elif user.get("role") == "admin" and (scope or "global") == "global":
        target_user_id = None
    else:
        target_user_id = int(user["id"])
    with _connect() as conn:
        conn.execute(
            """
            DELETE FROM ai_operation_configs
            WHERE operation_key = ? AND user_id IS ?
            """,
            (operation_key, target_user_id),
        )


# ---------------------------------------------------------------------------
# random markets
# ---------------------------------------------------------------------------

def _market_dict(row: sqlite3.Row) -> dict:
    market = dict(row)
    market["config"] = _json_loads(market.pop("config_json", None), {})
    market["is_enabled"] = bool(market["is_enabled"])
    market["scope"] = "user" if market.get("user_id") is not None else "global"
    return market


def _market_access(user: dict | None) -> tuple[str, list]:
    if user is None:
        user = current_user()
    if not user:
        return "0", []
    if user.get("role") == "admin":
        return "1", []
    return "(user_id IS NULL OR user_id = ?)", [int(user["id"])]


def list_markets(user: dict | None = None) -> list[dict]:
    user = user or current_user()
    where, args = _market_access(user)
    with _connect() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM random_markets
            WHERE {where}
            ORDER BY is_enabled DESC, updated_at DESC, id
            """,
            args,
        ).fetchall()
    return [_market_dict(r) for r in rows]


def get_market(market_id: int | str | None, user: dict | None = None) -> dict | None:
    user = user or current_user()
    if market_id is None:
        return default_market(user)
    try:
        market_id = int(market_id)
    except (TypeError, ValueError):
        return None
    where, args = _market_access(user)
    args = list(args)
    args.append(market_id)
    with _connect() as conn:
        row = conn.execute(
            f"SELECT * FROM random_markets WHERE {where} AND id = ?", args
        ).fetchone()
    return _market_dict(row) if row else None


def default_market(user: dict | None = None) -> dict | None:
    user = user or current_user()
    with _connect() as conn:
        if user:
            row = conn.execute(
                "SELECT * FROM random_markets WHERE is_enabled = 1 AND user_id = ? "
                "ORDER BY updated_at DESC, id LIMIT 1",
                (int(user["id"]),),
            ).fetchone()
        else:
            row = None
        if row is None:
            row = conn.execute(
                "SELECT * FROM random_markets WHERE is_enabled = 1 AND user_id IS NULL "
                "ORDER BY updated_at DESC, id LIMIT 1"
            ).fetchone()
    return _market_dict(row) if row else None


def upsert_market(data: dict, user: dict | None = None) -> dict:
    user = user or current_user()
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError("卡池名称不能为空")
    config = data.get("config") or {}
    if not isinstance(config, dict):
        try:
            config = json.loads(config)
        except (TypeError, ValueError):
            raise ValueError("卡池配置必须是 JSON 对象")
    resolution = str(data.get("default_resolution") or "1152x640").strip()
    if not re.fullmatch(r"\d{2,4}x\d{2,4}", resolution):
        raise ValueError("默认分辨率格式应为 WxH，例如 1152x640")
    ts = now()
    market_id = data.get("id")
    with _connect() as conn:
        if market_id:
            existing = conn.execute(
                "SELECT id, user_id FROM random_markets WHERE id = ?", (int(market_id),)
            ).fetchone()
            if existing is None:
                raise ValueError("卡池不存在")
            if user is None or (user.get("role") != "admin" and existing["user_id"] != user.get("id")):
                raise ValueError("无权修改该卡池")
            target_user_id = existing["user_id"]
            conn.execute(
                """
                UPDATE random_markets
                SET name = ?, description = ?, config_json = ?, default_resolution = ?,
                    is_enabled = ?, updated_at = ?, user_id = ?
                WHERE id = ?
                """,
                (
                    name,
                    (data.get("description") or "").strip(),
                    _json_dumps(config),
                    resolution,
                    1 if data.get("is_enabled", True) else 0,
                    ts,
                    target_user_id,
                    int(market_id),
                ),
            )
            row = conn.execute(
                "SELECT id FROM random_markets WHERE id = ?", (int(market_id),)
            ).fetchone()
        else:
            if user is None:
                target_user_id = None
            elif user.get("role") == "admin":
                target_user_id = data.get("user_id")
            else:
                target_user_id = int(user["id"])
            conn.execute(
                """
                INSERT INTO random_markets
                    (user_id, name, description, config_json, default_resolution, is_enabled,
                     created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_user_id,
                    name,
                    (data.get("description") or "").strip(),
                    _json_dumps(config),
                    resolution,
                    1 if data.get("is_enabled", True) else 0,
                    user.get("id") if user else None,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT id FROM random_markets WHERE name = ? AND user_id IS ?",
                (name, target_user_id),
            ).fetchone()
    return get_market(row["id"], user)


def delete_market(market_id: int, user: dict | None = None) -> None:
    user = user or current_user()
    market = get_market(market_id, user)
    if market is None:
        raise ValueError("卡池不存在或无权访问")
    if user.get("role") != "admin" and market.get("scope") == "global":
        raise ValueError("普通用户不能删除全局卡池")
    with _connect() as conn:
        conn.execute("DELETE FROM random_markets WHERE id = ?", (int(market_id),))


def draw_market_cards(market_id: int | str | None, count: int, duration: float,
                      user: dict | None = None) -> list[dict]:
    market = get_market(market_id, user)
    if market is None:
        raise ValueError("随机卡池不存在")
    cfg = market.get("config") or {}
    scenes = cfg.get("scenes") or list(rp.SCENES)
    events = cfg.get("events") or list(rp.EVENTS)
    cameras = cfg.get("cameras") or list(rp.CAMERAS)
    sounds = cfg.get("sounds") or list(rp.SOUNDS)
    music = cfg.get("music") or list(rp.MUSIC)
    if not scenes or not events or not cameras or not sounds or not music:
        raise ValueError("卡池配置不完整，需要 scenes/events/cameras/sounds/music 五类内容")

    cfg = ai_config.random_market_options(user)
    template = cfg.get("prompt_template") or (
        "integrated_multimodal_description: [Shot 1] Cinematic, richly detailed, ${scene}. "
        "${event} ${camera} The action remains physically coherent and resolves by the "
        "${duration}-second end point.\n\n"
        "overall_soundscape: ${sound}\n\n"
        "non_diegetic_music: ${music}"
    )

    def choice_pair(pool):
        item = secrets.choice(pool)
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            return str(item[0]), str(item[1])
        return str(item), str(item)

    out = []
    for _ in range(max(1, min(30, int(count)))):
        title, scene = choice_pair(scenes)
        event, camera = secrets.choice(events), secrets.choice(cameras)
        prompt = _template(template, {
            "scene": scene,
            "event": event,
            "camera": camera,
            "sound": secrets.choice(sounds),
            "music": secrets.choice(music),
            "duration": f"{float(duration):.2f}",
        })
        out.append({"title": title, "prompt": prompt})
    return out


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------

def get_setting(key: str, default: str | None = None) -> str | None:
    with _connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO settings(key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now()),
        )
