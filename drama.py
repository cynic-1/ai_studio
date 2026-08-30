"""Comic-drama (漫剧) pipeline: novel -> bible/script -> assets -> shots -> compose.

Everything runs on the tuned t2v / r2v capabilities of comfyui_client; series
consistency comes from:
  * character anchor images referenced in EVERY shot (stable <Picture 1..N> order),
  * a verbatim style header + location description block repeated per shot,
  * verbatim <d>[Chinese] dialogue from the script,
  * the previous shot's last frame as a soft continuity reference (same location).

State lives under projects/<id>/ and survives server restarts.
Stdlib only.
"""

import json
import hashlib
import math
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import contextvars
import functools
from concurrent.futures import ThreadPoolExecutor, as_completed

import ai_config
import comfyui_client as cc
import drama_llm as dllm
import image_gen as ig
import prompt_enhancer as pe

BASE = os.path.dirname(os.path.abspath(__file__))
# Overridable for the same reason H3_DB_PATH and H3_PROJECT_MEDIA_DIR already
# are: the e2e suite must run against a throwaway workspace instead of writing
# into the real projects/ directory. ``mock.patch.object(drama, "PROJECTS", tmp)``
# in the unit tests keeps working, because the default is still this constant.
PROJECTS = os.environ.get("H3_PROJECTS_DIR") or os.path.join(BASE, "projects")

MAX_REFS = 9          # ref2va autogrow cap
MIN_SHOT_SECONDS = 4.0
MAX_SHOT_SECONDS = 15.0       # MiniMax H3 official output range is 4-15 seconds
DEFAULT_SPEECH_CPS = 3.2
MIN_SPEECH_CPS = 2.0
MAX_SPEECH_CPS = 5.0
SHOT_EDGE_PADDING = 1.0       # 0.5s to establish + 0.5s to settle
MAX_DIALOGUE_SEGMENTS = 2
MAX_VISUAL_BEATS = 3
ACTION_SECONDS = {"reaction": 1.0, "simple": 1.4, "movement": 2.0, "complex": 2.8}
DEBUG_MAX_EDGE = 576
DEBUG_STEPS = 8
FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
]
CONSISTENCY_SCHEMA_VERSION = 2

# ---------------------------------------------------------------------------
# durable visual-QA audit trail ("质检档案")
#
# Every vision-judge call, every automatic prompt correction and every budget
# stop is appended to projects/<id>/qa_log.jsonl so a bug report can be
# reconstructed from the website alone: who judged what, with which model,
# which verdict, which images, and what was patched for the next attempt.
# ---------------------------------------------------------------------------
QA_LOG_NAME = "qa_log.jsonl"
QA_LOG_MAX_BYTES = 2 * 1024 * 1024   # compaction trigger
QA_LOG_KEEP_LINES = 1500             # newest records kept on rewrite
_QA_LOG_LOCK = threading.Lock()
_QA_RUN_ID: "contextvars.ContextVar[str | None]" = contextvars.ContextVar(
    "h3_qa_run_id", default=None)


class qa_run_context:
    """Bind every vision-judge call made inside to one budgeted run id.

    The budget (drama_consistency.max_qa_calls_per_run) counts judge records
    sharing this run id, so a single user action can never issue an unbounded
    number of vision-model calls even across the runner / batch / rescan
    threads that cooperate on one request.
    """

    def __init__(self, run_id: str):
        self.run_id = str(run_id)
        self._token = None

    def __enter__(self) -> str:
        self._token = _QA_RUN_ID.set(self.run_id)
        return self.run_id

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._token is not None:
            _QA_RUN_ID.reset(self._token)
            self._token = None
        return False


def current_qa_run_id() -> str | None:
    return _QA_RUN_ID.get()


def _qa_log_file(pid: str) -> str:
    return os.path.join(project_dir(pid), QA_LOG_NAME)


def _qa_log_append(pid: str, entry: dict) -> None:
    """Append one QA record. Never raises: a logging problem must not change
    the QA verdict that the pipeline is about to act on."""
    entry = dict(entry)
    entry.setdefault("ts", time.time())
    entry.setdefault("run_id", _QA_RUN_ID.get())
    line = json.dumps(entry, ensure_ascii=False, default=str)
    try:
        with _QA_LOG_LOCK:
            path = _qa_log_file(pid)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            if os.path.getsize(path) > QA_LOG_MAX_BYTES:
                with open(path, "r", encoding="utf-8") as handle:
                    lines = handle.readlines()
                tmp = path + ".compact.tmp"
                with open(tmp, "w", encoding="utf-8") as handle:
                    handle.writelines(lines[-QA_LOG_KEEP_LINES:])
                os.replace(tmp, path)
    except OSError:
        pass


def _qa_log_entries(pid: str, limit: int = 2000) -> list[dict]:
    """Read the newest QA records (oldest → newest). Corrupt lines are skipped."""
    path = _qa_log_file(pid)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()[-max(1, int(limit)):]
    except OSError:
        return []
    entries: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            entries.append(item)
    return entries


def read_qa_log(pid: str, scope: str | None = None, target_id: str | None = None,
                status: str | None = None, run_id: str | None = None,
                action: str | None = None, limit: int = 200) -> dict:
    """Filter the durable QA trail for the website 「质检档案」 panel."""
    entries = _qa_log_entries(pid)
    counts: dict[str, int] = {}
    for item in entries:
        key = str(item.get("status") or item.get("action") or "unknown")
        counts[key] = counts.get(key, 0) + 1
    filtered = []
    for item in entries:
        if scope and item.get("scope") != scope:
            continue
        if target_id and str(item.get("target_id") or "") != str(target_id):
            continue
        if status and item.get("status") != status:
            continue
        if run_id and item.get("run_id") != run_id:
            continue
        if action and item.get("action") != action:
            continue
        filtered.append(item)
    try:
        window = max(1, min(int(limit or 200), 1000))
    except (TypeError, ValueError):
        window = 200
    return {"entries": filtered[-window:], "counts": counts, "total": len(filtered),
            "window": len(entries)}


def _qa_judges_used(pid: str, run_id: str) -> int:
    """Vision-model calls already billed to this run."""
    return sum(1 for item in _qa_log_entries(pid)
               if item.get("run_id") == run_id and item.get("action") == "judge")


def _qa_relative_images(pid: str | None, paths: list[str]) -> list[str]:
    out = []
    if not pid:
        return out
    root = project_dir(pid)
    for path in paths:
        if not path:
            continue
        try:
            out.append(os.path.relpath(path, root))
        except ValueError:
            continue
    return out


def _qa_budget_limit() -> int:
    return max(1, int(_consistency_number("max_qa_calls_per_run", 60)))


def _consistency_config() -> dict:
    try:
        return _cached_ai_get("drama_consistency")
    except Exception:
        return {}


def _consistency_number(key: str, default: float) -> float:
    try:
        return float(_consistency_config().get(key, default))
    except (TypeError, ValueError):
        return default


def _consistency_attempts(key: str, default: int) -> int:
    try:
        return max(1, int(_consistency_config().get(key, default)))
    except (TypeError, ValueError):
        return default


def _strict_final_consistency() -> bool:
    return bool(_consistency_config().get("strict_final", True))


def _entity_contract(bible: dict, kind: str, entry: dict) -> dict:
    """The only visual facts an asset is allowed to represent."""
    style = (bible.get("style") or {}).get("header", "")
    if kind == "character":
        fields = {"appearance": entry.get("appearance", ""),
                  "outfit": entry.get("outfit", "")}
    elif kind == "location":
        # cast_positions intentionally does not belong to an empty background.
        fields = {"description": entry.get("description", ""),
                  "grade": entry.get("grade", "")}
    else:
        fields = {"description": entry.get("description", "")}
    return {"schema_version": CONSISTENCY_SCHEMA_VERSION, "kind": kind,
            "style": style, "fields": fields}


def _stable_hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _file_sha256(path: str) -> str | None:
    """Content fingerprint for asset versions/candidates. The QA candidate
    loop references it while recording rejected files, so a missing helper
    here would turn every rejection into a spurious generation failure."""
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return None


# Entity visual contracts are re-derived on every preflight, audit and asset
# step. The hash only depends on (schema, kind, style header, the two or three
# descriptive fields), so memoizing on those scalars removes thousands of
# sha256+json dumps per plan without weakening invalidation: a changed field is
# a different key.
_CONTRACT_HASH_CACHE: "dict[tuple, str]" = {}
_CONTRACT_HASH_CACHE_LIMIT = 4096


def _entity_contract_hash(bible: dict, kind: str, entry: dict) -> str:
    style = (bible.get("style") or {}).get("header", "")
    if kind == "character":
        facts = (entry.get("appearance", ""), entry.get("outfit", ""))
    elif kind == "location":
        facts = (entry.get("description", ""), entry.get("grade", ""))
    else:
        facts = (entry.get("description", ""),)
    key = (CONSISTENCY_SCHEMA_VERSION, kind, style) + facts
    cached = _CONTRACT_HASH_CACHE.get(key)
    if cached is not None:
        return cached
    digest = _stable_hash(_entity_contract(bible, kind, entry))
    if len(_CONTRACT_HASH_CACHE) >= _CONTRACT_HASH_CACHE_LIMIT:
        _CONTRACT_HASH_CACHE.clear()
    _CONTRACT_HASH_CACHE[key] = digest
    return digest


def _ensure_bible_contracts(bible: dict) -> bool:
    """Version visual contracts and mark legacy/mismatched active assets stale.

    No file is removed. A stale asset remains in its version history, but cannot
    silently become a reference for a later render.
    """
    changed = False
    group_specs = (("characters", "character"), ("locations", "location"),
                   ("props", "prop"))
    root = {"style": (bible.get("style") or {}).get("header", ""), "entities": []}
    for group, kind in group_specs:
        for entry in bible.get(group, []) or []:
            spec_hash = _entity_contract_hash(bible, kind, entry)
            contract = None
            root["entities"].append({"kind": kind, "id": entry.get("id"),
                                     "spec_hash": spec_hash})
            consistency = entry.get("_consistency") or {}
            if consistency.get("spec_hash") != spec_hash:
                if contract is None:
                    contract = _entity_contract(bible, kind, entry)
                entry["_consistency"] = {"schema_version": CONSISTENCY_SCHEMA_VERSION,
                                         "spec_hash": spec_hash, "contract": contract}
                changed = True
            asset = entry.get("asset") or {}
            if asset.get("file") or asset.get("local"):
                if asset.get("spec_hash") != spec_hash:
                    asset["qa"] = {**(asset.get("qa") or {}), "status": "stale",
                                   "reason": "Bible visual contract changed or legacy asset is unverified"}
                    asset["status"] = "stale"
                    entry["asset"] = asset
                    changed = True
    root_hash = _stable_hash(root)
    previous = bible.get("consistency") or {}
    if previous.get("contract_hash") != root_hash or previous.get("schema_version") != CONSISTENCY_SCHEMA_VERSION:
        bible["consistency"] = {
            "schema_version": CONSISTENCY_SCHEMA_VERSION,
            "contract_hash": root_hash,
            "revision": int(previous.get("revision") or 0) + 1,
            "updated_at": time.time(),
        }
        changed = True
    return changed


def _asset_ready_for_contract(entry: dict, spec_hash: str | None = None) -> bool:
    asset = entry.get("asset") or {}
    wanted = spec_hash or (entry.get("_consistency") or {}).get("spec_hash")
    qa = asset.get("qa") or {}
    return bool(asset.get("file") and asset.get("spec_hash") == wanted and
                qa.get("status") == "passed")


def _qa_result(raw: dict | None, *, scope: str) -> dict:
    """Normalize a model judgment into a durable, fail-closed QA record."""
    raw = raw if isinstance(raw, dict) else {}
    metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
    def score(name: str, fallback: float = 0.0) -> float:
        try:
            return max(0.0, min(1.0, float(metrics.get(name, raw.get(name, fallback)))))
        except (TypeError, ValueError):
            return fallback
    critical = raw.get("critical_violations") or raw.get("violations") or []
    if not isinstance(critical, list):
        critical = [str(critical)]
    identity = score("identity", 1.0 if scope == "location" else 0.0)
    wardrobe = score("wardrobe", 1.0 if scope != "character" else 0.0)
    scene = score("scene", 1.0 if scope != "location" else 0.0)
    continuity = score("continuity", 1.0 if scope in ("character", "prop") else 0.0)
    threshold_identity = _consistency_number("identity_threshold", 0.90)
    threshold_scene = _consistency_number("scene_threshold", 0.85)
    decision = str(raw.get("decision") or raw.get("status") or "").lower()
    passed = decision in {"pass", "passed", "approve", "approved"}
    if scope == "character":
        passed = passed and identity >= threshold_identity and wardrobe >= threshold_identity
    elif scope == "location":
        passed = passed and scene >= threshold_scene
    elif scope in {"anchor", "video"}:
        passed = passed and identity >= threshold_identity and wardrobe >= threshold_identity and \
            scene >= threshold_scene and continuity >= threshold_scene
    else:
        passed = passed and identity >= threshold_identity
    passed = passed and not critical
    return {
        "status": "passed" if passed else "failed", "scope": scope,
        "metrics": {"identity": identity, "wardrobe": wardrobe, "scene": scene,
                    "continuity": continuity},
        "critical_violations": [str(item) for item in critical],
        "repair_directives": [str(item) for item in (raw.get("repair_directives") or [])],
        "raw": raw, "checked_at": time.time(),
    }


def _qa_judge_identity() -> dict:
    """Which provider/model is actually judging. Recorded with every verdict so
    a wrong-model misjudgement is traceable from the website alone."""
    try:
        cfg = pe.llm_config("drama_visual_qa") or {}
        return {"provider_id": cfg.get("provider_id"), "model": cfg.get("model")}
    except Exception:
        return {}


def _visual_qa(scope: str, contract: dict, candidate_path: str,
               reference_paths: list[str | dict] | None = None, *,
               pid: str | None = None, target_kind: str = "", target_id: str = "",
               attempt: int | None = None, prompt: str | None = None) -> dict:
    """Judge a candidate against canonical facts; missing judge fails closed.

    Every call — including budget stops and transport errors — leaves one
    append-only record in the project QA log, and the run-level vision-call
    budget makes the loop self-limiting.
    """
    run_id = _QA_RUN_ID.get()
    identity = _qa_judge_identity()
    base_record = {
        "action": "judge", "scope": scope, "target_kind": target_kind or scope,
        "target_id": target_id, "attempt": attempt,
        "images": _qa_relative_images(pid, [candidate_path] + [
            (item.get("path") or item.get("file") or "") if isinstance(item, dict) else item
            for item in (reference_paths or [])]),
        "prompt_excerpt": (str(prompt or "")[:300] or None),
        "provider_id": identity.get("provider_id"), "model": identity.get("model"),
    }
    if pid and run_id and _qa_judges_used(pid, run_id) >= _qa_budget_limit():
        # Budget first: a spinning judge must never burn more calls just to
        # say "no". The caller's fail-closed rules then block the pipeline.
        _qa_log_append(pid, {**base_record, "action": "budget_exhausted",
                             "status": "failed",
                             "critical_violations": ["qa_budget_exhausted"],
                             "budget": _qa_budget_limit()})
        return {"status": "failed", "scope": scope, "metrics": {},
                "critical_violations": ["qa_budget_exhausted"],
                "repair_directives": [],
                "budget": _qa_budget_limit(), **identity, "checked_at": time.time()}
    if not pe.vision_available("drama_visual_qa"):
        if pid:
            _qa_log_append(pid, {**base_record, "action": "unavailable",
                                 "status": "unavailable",
                                 "critical_violations": ["drama_visual_qa_not_configured"]})
        return {"status": "unavailable", "scope": scope,
                "critical_violations": ["drama_visual_qa_not_configured"],
                "checked_at": time.time()}
    # A Production Bible asset is a *typed* reference, not a second version of
    # the shot.  Keeping the role here prevents a vision judge from rejecting a
    # cinematic frame simply because a character sheet has a gray backdrop.
    refs = []
    for item in reference_paths or []:
        if isinstance(item, dict):
            path = item.get("path") or item.get("file")
            role = str(item.get("role") or "reference")
            target_id_ref = str(item.get("target_id") or "")
        else:
            path, role, target_id_ref = item, "reference", ""
        if path and os.path.isfile(path):
            refs.append({"path": path, "role": role, "target_id": target_id_ref})
    images = [candidate_path, *[ref["path"] for ref in refs]]
    system = (
        "You are a strict visual continuity inspector. Return JSON only with keys: "
        "decision (pass|fail), metrics (identity, wardrobe, scene, continuity each 0..1), "
        "critical_violations (array), repair_directives (array). Picture 1 is the candidate. "
        "Read the typed reference manifest in the user message before judging. A character "
        "sheet is only evidence of identity, face, hair and required wardrobe; never compare "
        "its studio backdrop, pose, crop, lighting or composition to the candidate. A location "
        "reference is only evidence of persistent architecture/materials/props; camera angle, "
        "crop, lighting and actor presence may differ. A prop reference is only evidence of "
        "the prop's recognizable design. Only previous_tail or video_sample references establish "
        "temporal scene continuity. Do not invent a violation from a reference's intentional "
        "difference in background, pose, framing or lighting. Reject only an actual contradiction "
        "of the applicable typed contract, missing/extra required people, a wrong identity or "
        "wardrobe, forbidden readable text/logo, or an impossible temporal state jump. "
        "Readable text is judged ONLY against the contract: text, labels or signage that the "
        "contract description itself specifies (e.g. a product name printed on a package) are "
        "required features - their faithful presence is never a violation, and demanding their "
        "removal is forbidden; if such text is missing or garbled beyond recognition, that is the "
        "contract contradiction. Any readable text, logo, watermark, timestamp or 'AI generated' "
        "badge NOT present in the contract remains forbidden, for every scope. Never oscillate: "
        "check the contract before citing a text rule, and cite it one way per candidate. "
        "story_characters are allowed participants, not a requirement that each be fully visible; "
        "only required_visible_characters require a clear on-screen match. Silhouettes, reflections, "
        "off-screen voices and obscured figures are valid when not explicitly required to be visible. "
        "When intentional_blackout is true, pass a genuinely full-black candidate with all metrics "
        "1.0 and no violations; do not demand characters, props or a scene in that end-card frame."
    )
    user = json.dumps({
        "scope": scope, "contract": contract,
        "picture_manifest": [
            {"picture": index + 2, "role": ref["role"], "target_id": ref["target_id"]}
            for index, ref in enumerate(refs)
        ],
        "rules": {
            "character": "exactly one intended character; no added text, labels or logos except those the contract specifies",
            "location": "empty environment: zero people; readable text or logos only where the contract specifies them",
            "prop": "one intended object; zero people; printed text/logos required by the contract are mandatory, all other text, watermarks or badges are violations",
            "anchor": "match canonical cast/world. Require a natural bridge only when the manifest contains previous_tail and continuity_mode is not a fresh identity/scene boundary",
            "video": "all sampled frames preserve identity, wardrobe, scene and continuous physical state",
        }.get(scope, "match the canonical contract"),
    }, ensure_ascii=False)
    started = time.time()
    verdict: dict
    try:
        verdict = _qa_result(pe.call_vision_json(system, user, images, "drama_visual_qa"),
                             scope=scope)
    except Exception as exc:
        verdict = {"status": "unavailable", "scope": scope,
                   "critical_violations": [f"visual_qa_error:{exc}"],
                   "checked_at": time.time()}
    verdict.update(identity)
    if pid:
        _qa_log_append(pid, {
            **base_record,
            "status": verdict.get("status"),
            "metrics": verdict.get("metrics") or {},
            "critical_violations": (verdict.get("critical_violations") or [])[:8],
            "repair_directives": (verdict.get("repair_directives") or [])[:8],
            "duration_ms": int((time.time() - started) * 1000),
            "error": (str((verdict.get("critical_violations") or [""])[0])[:300]
                      if verdict.get("status") == "unavailable" else None),
        })
    return verdict


def _anchor_qa_contract(shot: dict, *, continuity_mode: str | None = None,
                        source: str | None = None) -> dict:
    """Build the semantic contract for a still anchor.

    ``character_ids`` describe story participation and often include an unseen
    speaker or a silhouette.  They must not be treated as a hard demand for two
    unobscured faces in every first frame.
    """
    text = "\n".join(str(shot.get(key) or "") for key in
                     ("auto_prompt_zh", "prompt_zh", "prompt", "story"))
    intentional_blackout = any(token in text.lower() for token in
                               ("full black screen", "black screen", "黑屏", "全黑"))
    contract = {
        "shot_id": shot.get("id"),
        "scene_state_before": shot.get("scene_state_before") or {},
        "story_characters": shot.get("character_ids") or [],
        "required_visible_characters": shot.get("required_visible_characters") or [],
        "visible_props": shot.get("props") or [],
        "location_id": shot.get("location_id"),
        "intentional_blackout": intentional_blackout,
    }
    if continuity_mode:
        contract["continuity_mode"] = continuity_mode
    if source:
        contract["source"] = source
    return contract


# ``ai_config.get`` hits SQLite on every call and the timing helpers below are
# invoked once per unit segment (thousands of times while packing an episode).
# A deterministic pipeline pass wraps its work in ``with _config_cache():`` so
# each operation key resolves at most once. The snapshot is only valid inside
# the block — durable tasks have already published their immutable config
# overrides before entering it — so a settings change can never be observed
# half-applied mid-plan, and nothing outside the block sees cached values.
_CONFIG_CACHE: contextvars.ContextVar = contextvars.ContextVar(
    "h3_drama_config_cache", default=None)


class _ConfigCacheScope:
    def __init__(self) -> None:
        self._values: dict[str, dict] | None = None
        self._token = None

    def __enter__(self):
        # A nested pass joins the outer snapshot rather than starting a second
        # one: plan_shots -> validate_shots must see the exact same config, and
        # re-resolving in the child would silently double the cache lifetime.
        outer = _CONFIG_CACHE.get()
        if outer is not None:
            self._values = None
            return self
        self._values = {}
        self._token = _CONFIG_CACHE.set(self._values)
        return self

    def __exit__(self, *_exc):
        if self._token is not None:
            _CONFIG_CACHE.reset(self._token)
            self._token = None
        return False


def _config_cache() -> _ConfigCacheScope:
    return _ConfigCacheScope()


def _with_config_cache(function):
    """Run one deterministic pipeline pass against a single config snapshot.

    Applied to the whole-episode passes (planning, audit, preflight) so their
    many per-unit timing lookups collapse to one SQLite read per operation.
    """

    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        with _config_cache():
            return function(*args, **kwargs)

    return wrapped


def _cached_ai_get(operation_key: str) -> dict:
    cache = _CONFIG_CACHE.get()
    if cache is None:
        return ai_config.get(operation_key)
    if operation_key not in cache:
        cache[operation_key] = ai_config.get(operation_key)
    return cache[operation_key]


def _drama_config() -> dict:
    try:
        return _cached_ai_get("drama_pipeline")
    except Exception:
        return {}


# estimate_speech_seconds runs once per dialogue prefix inside the lossless
# splitter; pre-compiling its patterns and hoisting the punctuation set out of
# the loop removes a regex compile-check per token.
_SPEECH_TOKEN_RE = re.compile(r"[\u3400-\u9fff]|[A-Za-z0-9]+|[^\s]")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_SILENT_PUNCTUATION = "，,、；;：:。.!！?？…—-\"'“”‘’（）()《》<>【】[]"


def _edge_padding() -> float:
    try:
        return float(_drama_config().get("edge_padding", SHOT_EDGE_PADDING))
    except (TypeError, ValueError):
        return SHOT_EDGE_PADDING


def _min_shot_seconds() -> float:
    try:
        return float(_drama_config().get("min_shot_seconds", MIN_SHOT_SECONDS))
    except (TypeError, ValueError):
        return MIN_SHOT_SECONDS


def _max_shot_seconds() -> float:
    try:
        return float(_drama_config().get("max_shot_seconds", MAX_SHOT_SECONDS))
    except (TypeError, ValueError):
        return MAX_SHOT_SECONDS


def _max_dialogue_segments() -> int:
    try:
        return max(1, int(_drama_config().get("max_dialogue_segments", MAX_DIALOGUE_SEGMENTS)))
    except (TypeError, ValueError):
        return MAX_DIALOGUE_SEGMENTS


def _max_visual_beats() -> int:
    try:
        return max(1, int(_drama_config().get("max_visual_beats", MAX_VISUAL_BEATS)))
    except (TypeError, ValueError):
        return MAX_VISUAL_BEATS


def _generation_profile(meta: dict, quality: str = "final") -> tuple[list[int], int]:
    """Resolve the render profile without changing the project's final settings."""
    final = meta.get("resolution") or [1152, 640]
    try:
        fw, fh = max(256, int(final[0])), max(256, int(final[1]))
    except (TypeError, ValueError, IndexError):
        fw, fh = 1152, 640
    try:
        final_steps = max(1, int(meta.get("steps", cc.default_steps())))
    except (TypeError, ValueError):
        final_steps = cc.default_steps()
    if quality != "draft":
        return [fw, fh], final_steps
    scale = min(1.0, DEBUG_MAX_EDGE / float(max(fw, fh)))
    # H3 latent dimensions are safest on multiples of 16. Preserve aspect ratio
    # while keeping the debug request materially cheaper than the final render.
    dw = max(256, int(round(fw * scale / 16.0)) * 16)
    dh = max(256, int(round(fh * scale / 16.0)) * 16)
    return [dw, dh], min(final_steps, DEBUG_STEPS)


# --------------------------------------------------------------------------
# storage helpers
# --------------------------------------------------------------------------

def _safe_pid(pid: str) -> str:
    if not re.fullmatch(r"drama_[0-9a-f]{8}", pid or ""):
        raise ValueError("invalid project id")
    return pid


def project_dir(pid: str) -> str:
    return os.path.join(PROJECTS, _safe_pid(pid))


class StoryDataError(ValueError):
    """A legacy story file exists but cannot be read.

    This is deliberately different from "the file is not there yet": a project
    that is still being analysed legitimately has no ``bible.json``, while a
    corrupt one must never be reported as an empty Bible.  The workspace used to
    render that case as "还没有角色和场景" and invite the user to re-analyse the
    story, which overwrote work that was merely unreadable.
    """


def _read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _read_json_or_report(path: str, default, problems: list) -> object:
    """``_read_json`` that separates a missing file from an unreadable one.

    A missing file is normal (early lifecycle stages) and yields ``default``.  A
    file that exists but fails to parse, or that cannot be opened, is recorded in
    ``problems`` so the caller can refuse to pretend the project is empty.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except NotADirectoryError:
        # ``projects/<pid>`` exists but is not a directory.
        problems.append(f"{os.path.basename(path)}: 路径不是文件")
        return default
    except OSError as exc:
        problems.append(f"{os.path.basename(path)}: {exc}")
        return default
    except ValueError as exc:
        problems.append(f"{os.path.basename(path)}: JSON 解析失败（{exc}）")
        return default


def _write_json(path: str, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _load_meta(pid):  return _read_json(os.path.join(project_dir(pid), "meta.json"))
def _load_bible(pid): return _read_json(os.path.join(project_dir(pid), "bible.json"), {})
def _load_script(pid): return _read_json(os.path.join(project_dir(pid), "script.json"), {})
def _load_shots(pid): return _read_json(os.path.join(project_dir(pid), "shots.json"), [])


def _save_meta(pid, meta):
    meta["updated"] = time.time()
    _write_json(os.path.join(project_dir(pid), "meta.json"), meta)


def _save_bible(pid, bible): _write_json(os.path.join(project_dir(pid), "bible.json"), bible)
def _save_shots(pid, shots): _write_json(os.path.join(project_dir(pid), "shots.json"), shots)


_ASSET_BIBLE_LOCK = threading.Lock()


def _asset_entry_and_key(bible: dict, kind: str, target_id: str) -> tuple[dict | None, str | None]:
    """Return the bible entry and the asset key for one asset generation."""
    if kind in ("char", "char_face", "char_outfit"):
        entry = next((c for c in bible.get("characters", []) if c["id"] == target_id), None)
        if entry is None:
            return None, None
        if kind == "char":
            return entry, "asset"
        return entry, "face_asset" if kind == "char_face" else "outfit_asset"
    if kind in ("loc", "location"):
        entry = next((l for l in bible.get("locations", []) if l["id"] == target_id), None)
        return (entry, "asset") if entry else (None, None)
    if kind == "prop":
        entry = next((p for p in bible.get("props", []) if p["id"] == target_id), None)
        return (entry, "asset") if entry else (None, None)
    return None, None


def _set_asset_value(pid: str, kind: str, target_id: str, value: dict) -> bool:
    """Update one asset entry using a fresh bible read.

    This avoids lost updates when several asset-generation tasks run in
    parallel: each task only rewrites its own character/location/prop field
    instead of saving the whole stale in-memory bible it loaded earlier.  The
    lock only guards the final read-modify-write, not the image generation.
    """
    with _ASSET_BIBLE_LOCK:
        bible = _load_bible(pid)
        entry, key = _asset_entry_and_key(bible, kind, target_id)
        if entry is None or key is None:
            return False
        entry[key] = value
        _save_bible(pid, bible)
        return True


def _merge_persisted_asset_values(pid: str, bible: dict) -> None:
    """Keep assets written by a concurrent generation task.

    Story analysis can take long enough for the user to start asset generation
    before ``run_bible`` writes its freshly-normalized Bible. The analyzer's
    snapshot normally contains empty asset fields, so a plain save would erase
    images that have already been generated. Callers must hold
    ``_ASSET_BIBLE_LOCK`` while using this helper and saving ``bible``.
    """
    persisted = _load_bible(pid)
    groups = (
        ("characters", ("asset", "face_asset", "outfit_asset")),
        ("locations", ("asset",)),
        ("props", ("asset",)),
    )
    for group, fields in groups:
        persisted_by_id = {
            item.get("id"): item for item in persisted.get(group, [])
            if item.get("id")
        }
        for item in bible.get(group, []):
            old = persisted_by_id.get(item.get("id"))
            if not old:
                continue
            for field in fields:
                old_value = old.get(field) or {}
                # A concurrent generator may finish while Bible analysis is still
                # running. Preserve it only when it was generated for the exact
                # same visual contract; a matching id/name is not enough.
                expected = (item.get("_consistency") or {}).get("spec_hash")
                if (old_value.get("file") or old_value.get("local")) and \
                        old_value.get("spec_hash") == expected:
                    item[field] = old_value
                elif old_value.get("file") or old_value.get("local"):
                    # Preserve legacy bytes/version history for audit and
                    # possible rollback, while making the active reference
                    # ineligible for generation until it is regenerated.
                    stale = dict(old_value)
                    stale["status"] = "stale"
                    stale["qa"] = {**(stale.get("qa") or {}), "status": "stale",
                                   "reason": "visual contract changed or legacy asset has no spec hash"}
                    item[field] = stale


def safe_project_path(pid: str, rel: str) -> str:
    """Resolve a path inside the project dir only (no traversal)."""
    root = os.path.realpath(project_dir(pid))
    path = os.path.realpath(os.path.join(root, rel))
    if not path.startswith(root + os.sep):
        raise ValueError("path escapes project dir")
    return path


# --------------------------------------------------------------------------
# deterministic content timing / script normalization
# --------------------------------------------------------------------------

def _speech_cps(meta: dict | None) -> float:
    cfg = _drama_config()
    default_cps = cfg.get("default_speech_cps", DEFAULT_SPEECH_CPS)
    min_cps = cfg.get("min_speech_cps", MIN_SPEECH_CPS)
    max_cps = cfg.get("max_speech_cps", MAX_SPEECH_CPS)
    raw = ((meta or {}).get("timing") or {}).get("speech_cps", default_cps)
    try:
        return max(float(min_cps), min(float(max_cps), float(raw)))
    except (TypeError, ValueError):
        return float(default_cps)


def _round_half_up(seconds: float) -> float:
    return math.ceil(float(seconds) * 2.0 - 1e-9) / 2.0


def _render_fps() -> float:
    """The frame rate H3 clips are actually snapped to.

    ``_effective_duration`` rounds to whole frames with this number, matching
    what the engine does to the rendered clip. It must not fall back to the
    ``cc.FPS`` constant: whenever ``h3_generation.fps`` is not 24, planned
    ``effective_duration`` values silently drift from real clip length and the
    subtitle timeline scales with them. Cached per pipeline pass because this
    ran for every shot while planning.
    """
    try:
        return float(_cached_ai_get("h3_generation").get("fps") or cc.FPS)
    except Exception:
        return float(cc.FPS)


def _effective_duration(seconds: float) -> float:
    # Same maths as cc.duration_to_frames, but with the already-cached fps: that
    # helper re-reads h3_generation from SQLite on every call, which cost one
    # query per shot while planning.
    fps = _render_fps()
    return cc.align_frame_count(
        round(max(0.3, float(seconds) * fps))) / fps


def estimate_speech_seconds(text: str, cps: float | None = None) -> float:
    """Conservative, deterministic Chinese-dialogue duration estimate.

    CJK characters are one speaking unit; Latin/digit words are 1.5 units. Punctuation
    contributes pauses separately. The fixed 0.25s covers breath/onset per utterance.
    """
    text = str(text or "")
    cfg = _drama_config()
    if cps is None:
        cps = cfg.get("default_speech_cps", DEFAULT_SPEECH_CPS)
    min_cps = cfg.get("min_speech_cps", MIN_SPEECH_CPS)
    max_cps = cfg.get("max_speech_cps", MAX_SPEECH_CPS)
    units = 0.0
    for token in _SPEECH_TOKEN_RE.findall(text):
        if _CJK_RE.fullmatch(token):
            units += 1.0
        elif _LATIN_WORD_RE.fullmatch(token):
            units += 1.5
        elif token not in _SILENT_PUNCTUATION:
            units += 0.7
    pauses = sum(text.count(c) for c in "，,、；;：:") * 0.18
    pauses += sum(text.count(c) for c in "。.!！?？") * 0.35
    pauses += text.count("…") * 0.30
    return round(units / max(float(min_cps), min(float(max_cps), float(cps))) + pauses + 0.25, 3)


def split_dialogue_text(text: str, max_seconds: float,
                        cps: float | None = None) -> list[str]:
    """Split without changing a character; prefer semantic punctuation boundaries."""
    text = str(text or "")
    if cps is None:
        cps = _drama_config().get("default_speech_cps", DEFAULT_SPEECH_CPS)
    if not text or estimate_speech_seconds(text, cps) <= max_seconds:
        return [text] if text else []
    strong, weak = set("。！？!?；;…"), set("，,、：:")
    parts, start, n = [], 0, len(text)
    while start < n:
        last_good = start
        strong_breaks, weak_breaks = [], []
        for end in range(start + 1, n + 1):
            if estimate_speech_seconds(text[start:end], cps) > max_seconds:
                break
            last_good = end
            ch = text[end - 1]
            if ch in strong:
                strong_breaks.append(end)
            elif ch in weak:
                weak_breaks.append(end)
        if last_good <= start:  # even one glyph exceeded: guarantee progress
            last_good = start + 1
        semantic_floor = start + max(1, int((last_good - start) * 0.4))
        candidates = [p for p in strong_breaks if semantic_floor <= p <= last_good]
        if not candidates:
            candidates = [p for p in weak_breaks if semantic_floor <= p <= last_good]
        cut = candidates[-1] if candidates else last_good
        parts.append(text[start:cut])
        start = cut
    if "".join(parts) != text:
        raise ValueError("dialogue splitter changed source text")
    return parts


def normalize_script(script: dict) -> dict:
    """Normalize LLM/legacy scripts to schema v2 atomic beats in place."""
    script = script or {}
    beat_no = line_no = 0
    legacy = False
    for scene_no, scene in enumerate(script.get("scenes", []), 1):
        scene["id"] = str(scene.get("id") or f"scene_{scene_no}")
        raw_beats = scene.get("beats")
        if not isinstance(raw_beats, list) or not raw_beats:
            legacy = True
            raw_lines = scene.get("dialogue") or []
            raw_beats = []
            if raw_lines:
                for i, line in enumerate(raw_lines):
                    raw_beats.append({
                        "action": scene.get("summary", "") if i == 0 else "角色在当前场景中继续对话。",
                        "character_ids": scene.get("character_ids", []),
                        "timing": "concurrent", "complexity": "simple",
                        "dialogue": line,
                    })
            else:
                raw_beats.append({
                    "action": scene.get("summary", "场景中的动作继续。"),
                    "character_ids": scene.get("character_ids", []),
                    "timing": "sequential", "complexity": "simple", "dialogue": None,
                })

        normalized = []
        for raw in raw_beats:
            dialogues = raw.get("dialogue")
            if isinstance(dialogues, list):
                dialogues = dialogues or [None]
            else:
                dialogues = [dialogues]
            for part_index, dialogue in enumerate(dialogues):
                beat_no += 1
                beat = {
                    "id": f"beat_{beat_no:04d}",
                    "action": str(raw.get("action") or (scene.get("summary", "") if part_index == 0
                                                         else "角色在当前场景中继续对话。")),
                    "character_ids": list(dict.fromkeys(raw.get("character_ids")
                                                         or scene.get("character_ids", [])))[:3],
                    "timing": raw.get("timing") if raw.get("timing") in ("concurrent", "sequential")
                              else "concurrent",
                    "complexity": raw.get("complexity") if raw.get("complexity") in ACTION_SECONDS
                                  else "simple",
                    "dialogue": None,
                }
                if isinstance(dialogue, dict) and str(dialogue.get("text", "")):
                    line_no += 1
                    beat["dialogue"] = {
                        "line_no": line_no,
                        "speaker_id": str(dialogue.get("speaker_id", "")),
                        "text": str(dialogue.get("text", "")),
                    }
                    if beat["dialogue"]["speaker_id"] not in beat["character_ids"]:
                        beat["character_ids"].append(beat["dialogue"]["speaker_id"])
                        beat["character_ids"] = [c for c in beat["character_ids"] if c][:3]
                normalized.append(beat)
        scene["beats"] = normalized
        scene["dialogue"] = [dict(b["dialogue"]) for b in normalized if b.get("dialogue")]
    script["schema_version"] = 2
    if legacy:
        script["legacy_adapted"] = True
    return script


def _ensure_speaker_ids(bible: dict, script: dict):
    order = []
    for scene in script.get("scenes", []):
        for beat in scene.get("beats", []):
            speaker = (beat.get("dialogue") or {}).get("speaker_id")
            if speaker and speaker not in order:
                order.append(speaker)
    bible["speaker_ids"] = {speaker: f"S{i + 1}" for i, speaker in enumerate(order)}


# --------------------------------------------------------------------------
# continuity / staging helpers (the "shooting bible" layer)
# --------------------------------------------------------------------------

_DRIVER_KEYWORDS = (
    "驾驶座", "坐上驾驶座", "坐进驾驶座", "坐到驾驶座", "扑进驾驶座", "在驾驶座",
    "驾车", "开车", "方向盘", "踩油门", "握方向盘", "take the wheel", "grips the key",
    "driver seat", "driver's seat",
)
_FRONT_PASSENGER_KEYWORDS = (
    "副驾驶", "副驾", "前排", "前座", "拉到前座", "拉向前座", "扔在副驾驶",
    "front passenger",
)
_REAR_KEYWORDS = ("后排", "后座", "rear seat", "back seat")


def _is_car_location(loc: dict | None) -> bool:
    if not loc:
        return False
    text = " ".join(filter(None, [
        str(loc.get("id", "")), str(loc.get("name", "")),
        str(loc.get("description", "")),
    ])).lower()
    return any(h in text for h in (
        "cabin", "座舱", "车内", "inside a", "驾驶座", "方向盘",
        "front seat", "rear seat", "passenger seat", "seat",
    ))


def _char_matched(char: dict, text: str) -> bool:
    text = (text or "").lower()
    aliases = [char.get("name", ""), char.get("id", "")] + list(char.get("aliases") or [])
    return any(a and str(a).lower() in text for a in aliases)


def _seat_assignments(action: str, chars: list[dict]) -> dict:
    """Associate each seat keyword with the nearest preceding character mention,
    so '父亲驾车，儿子在后排' assigns driver to 父亲 and rear to 儿子."""
    action = str(action or "")
    hits = []
    for seat, keywords in (("front", _FRONT_PASSENGER_KEYWORDS),
                           ("rear", _REAR_KEYWORDS),
                           ("driver", _DRIVER_KEYWORDS)):
        for kw in keywords:
            for m in re.finditer(re.escape(kw), action):
                if seat == "driver" and action[m.start() - 1:m.start()] == "副":
                    continue   # "副驾驶座" is the front passenger seat, not driver
                if seat == "driver":
                    before = action[max(0, m.start() - 12):m.start()].lower()
                    if any(n in before for n in ("never at the", "not at the",
                                                 "never the", "not the", "won't",
                                                 "cannot", "can't")):
                        continue
                hits.append((m.start(), seat))
    hits.sort()
    spans = []
    for ch in chars:
        for alias in [ch.get("name", ""), ch.get("id", "")] + list(ch.get("aliases") or []):
            if not alias:
                continue
            for m in re.finditer(re.escape(str(alias)), action):
                spans.append((m.start(), m.end(), ch["id"]))
    spans.sort()
    out = {}
    for pos, seat in hits:
        for start, end, cid in reversed(spans):
            if start < pos and pos - end <= 80 and \
                    not re.search(r"[，,、；;。.!！?？…]", action[end:pos]):
                out[cid] = seat
                break
    return out


def _seat_from_position(text: str) -> str | None:
    """Classify a cast_positions phrase as driver/front/rear/outside."""
    t = (text or "").lower()
    t = re.sub(r"never\s+at\s+the\s+wheel", "", t)
    t = re.sub(r"never\s+the\s+driver", "", t)
    t = re.sub(r"not\s+the\s+driver", "", t)
    outside = ("outside", "never inside", "never on the horse", "never ahead",
               "never blocking", "surrounding", "车外", "窗外", "外面")
    if any(k in t for k in outside):
        return "outside"
    if any(k in t for k in ("driver", "wheel", "驾驶", "方向盘", "司机", "chauffeur")):
        return "driver"
    if any(k in t for k in ("right rear", "rear", "back seat", "后排", "后座")):
        return "rear"
    if any(k in t for k in ("front passenger", "right front", "副驾驶", "副驾",
                            "前排", "前座")):
        return "front"
    if "passenger" in t:
        return "front"
    return None


def _car_role_map(loc: dict) -> dict:
    """Identify the driver and the one movable passenger from cast_positions."""
    driver_id = None
    for cid, pos in (loc.get("cast_positions") or {}).items():
        if _seat_from_position(pos) == "driver":
            driver_id = cid
            break
    movable_id = None
    for cid, pos in (loc.get("cast_positions") or {}).items():
        if cid != driver_id and _seat_from_position(pos) in ("front", "rear"):
            movable_id = cid
            break
    return {"driver": driver_id, "movable": movable_id}


def _has_driver_hint(text: str) -> bool:
    t = (text or "").lower()
    t = re.sub(r"never\s+at\s+the\s+wheel", "", t)
    t = re.sub(r"not\s+at\s+the\s+wheel", "", t)
    return any(k in t for k in _DRIVER_KEYWORDS)


def _apply_car_seat(state: dict, roles: dict, text: str, present: set) -> dict:
    """Update the running seat state for one car shot without alias matching."""
    t = (text or "").lower()
    mov, drv = roles.get("movable"), roles.get("driver")
    if mov:
        if any(k in t for k in _REAR_KEYWORDS):
            state[mov] = "rear"
        if any(k in t for k in _FRONT_PASSENGER_KEYWORDS):
            state[mov] = "front"
    if _has_driver_hint(t):
        if drv and drv in present:
            state[drv] = "driver"
        elif mov and mov in present:
            state[mov] = "driver"
    return state


def _car_driver_id(bible: dict, script: dict | None = None) -> str | None:
    chars = bible.get("characters", [])
    for ch in chars:
        text = " ".join(filter(None, [
            str(ch.get("id", "")), str(ch.get("name", "")),
            str(ch.get("outfit", "")), str(ch.get("appearance", "")),
        ] + [str(a) for a in (ch.get("aliases") or [])])).lower()
        if any(h in text for h in ("chauffeur", "driver", "driving", "司机", "驾驶")):
            return ch["id"]
    if script:
        car_locs = {l["id"] for l in bible.get("locations", []) if _is_car_location(l)}
        for scene in script.get("scenes", []):
            if scene.get("location_id") not in car_locs:
                continue
            for beat in scene.get("beats", []):
                action = str(beat.get("action", ""))
                assigned = _seat_assignments(action, chars)
                for cid, seat in assigned.items():
                    if seat == "driver":
                        return cid
    return None

def _repair_shot_seating(bible: dict, script: dict, shots: list[dict]) -> bool:
    """Overwrite legacy/buggy single-seat strings with the script-derived
    per-character seat map, so a car shot can never carry a stale 'driver' label."""
    infos = {}
    for loc in bible.get("locations", []):
        if not _is_car_location(loc):
            continue
        roles = _car_role_map(loc)
        state = {}
        if roles["driver"]:
            state[roles["driver"]] = "driver"
        if roles["movable"]:
            state[roles["movable"]] = "rear"
        infos[loc["id"]] = {"state": state, "roles": roles}
    changed = False
    for s in sorted(shots, key=lambda x: x.get("index", 0)):
        info = infos.get(s.get("location_id"))
        if not info:
            continue
        present = set(s.get("character_ids") or [])
        _apply_car_seat(info["state"], info["roles"],
                        str(s.get("action_en") or ""), present)
        merged = {cid: info["state"][cid] for cid in present
                  if cid in info["state"]}
        current = s.get("seating") if isinstance(s.get("seating"), dict) else {}
        if merged != current:
            s["seating"] = merged
            changed = True
    return changed


def _car_seat_position(state: str) -> str:
    return {
        "driver": "the DRIVER in the LEFT FRONT seat, both hands on the wheel, facing forward",
        "front": "the RIGHT FRONT passenger seat, facing forward toward the windshield, "
                 "never at the wheel",
        "rear": "the RIGHT REAR passenger seat behind the front seats, facing forward "
                "toward the windshield, never at the wheel",
    }.get(state, "the RIGHT REAR passenger seat, facing forward toward the windshield, "
                "never at the wheel")


def _coerce_seating(shot: dict, bible: dict) -> dict:
    """Accept both the legacy single-seat string and the new per-character map."""
    seating = shot.get("seating") or {}
    if isinstance(seating, dict):
        return seating
    if isinstance(seating, str) and seating.strip():
        driver_id = _car_driver_id(bible)
        target = next((cid for cid in (shot.get("character_ids") or [])
                       if cid != driver_id), None)
        if target:
            return {target: seating.strip()}
    return {}


def _default_cast_position(bible: dict, loc: dict, char_id: str,
                           script: dict | None = None) -> str:
    if _is_car_location(loc):
        driver_id = _car_driver_id(bible, script)
        return _car_seat_position("driver" if char_id == driver_id else "rear")
    return (f"standing or seated at a fixed mark, facing camera, at a stable distance "
            f"from the camera and from the other characters")


def _ensure_entity_ids(bible: dict) -> dict:
    """Guarantee every bible entity carries a usable ``id``.

    Some LLM variants return characters/locations/props keyed only by name,
    which used to kill ``story.analyze`` with a KeyError deep inside the
    pipeline. Drop non-dict rows and assign deterministic ids (derived from
    the entity name when possible) so every downstream lookup-by-id works.
    """
    for prefix, key in (("char", "characters"), ("loc", "locations"),
                        ("prop", "props")):
        items = bible.get(key)
        if not isinstance(items, list):
            items = []
        bible[key] = items
        items[:] = [item for item in items if isinstance(item, dict)]
        used = {str(item.get("id")).strip() for item in items
                if isinstance(item.get("id"), str) and str(item.get("id")).strip()}
        for index, item in enumerate(items, 1):
            if isinstance(item.get("id"), str) and item["id"].strip():
                continue
            name = str(item.get("name") or "")
            slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:24]
            base = f"{prefix}_{slug}" if slug else f"{prefix}_{index:02d}"
            candidate, suffix = base, 2
            while candidate in used:
                candidate = f"{base}_{suffix}"
                suffix += 1
            item["id"] = candidate
            used.add(candidate)
    return bible


def _complete_cast_positions(bible: dict, script: dict) -> dict:
    """Guarantee every scene participant has a locked position in its location.

    The LLM often omits cast_positions, which silently removes the LOCATION MAP
    from every shot and is the root cause of position drift. Missing entries are
    filled deterministically here so staging never depends on an optional field.
    """
    locs = {l["id"]: l for l in bible.get("locations", [])
            if isinstance(l, dict) and l.get("id")}
    for scene in script.get("scenes", []):
        loc = locs.get(scene.get("location_id"))
        if not loc:
            continue
        positions = loc.setdefault("cast_positions", {})
        for cid in scene.get("character_ids", []):
            if cid and str(positions.get(cid, "")).strip():
                continue
            positions[cid] = _default_cast_position(bible, loc, cid, script)
    return bible


def _action_seconds(complexity: str) -> float:
    cfg = _drama_config().get("action_seconds") or ACTION_SECONDS
    return float(cfg.get(complexity, cfg.get("simple", ACTION_SECONDS["simple"])))


def _unit_seconds(unit: dict, cps: float) -> tuple[float, float, float]:
    action_s = _action_seconds(unit.get("complexity", "simple"))
    dialogue_s = estimate_speech_seconds((unit.get("dialogue") or {}).get("text", ""), cps) \
        if unit.get("dialogue") else 0.0
    total = (action_s + dialogue_s) if unit.get("timing") == "sequential" \
        else max(action_s, dialogue_s)
    return action_s, dialogue_s, total


def _required_seconds(units: list[dict], cps: float) -> float:
    return _edge_padding() + sum(_unit_seconds(unit, cps)[2] for unit in units)


def _shift_time_anchors(text: str, offset: float) -> str:
    """Shift every 'X.Xs-Y.Ys:' time anchor in an action_en block by a fixed
    offset, so beats merged into one shot keep one continuous timeline instead
    of each restarting at 0.0s (which reads as separate panels to the model)."""
    if not text or offset <= 0:
        return text

    def _shift(m):
        a = float(m.group(1)) + offset
        b = float(m.group(2)) + offset
        return f"{a:.1f}s-{b:.1f}s"

    return re.sub(r"(\d+(?:\.\d+)?)s\s*[-–—]\s*(\d+(?:\.\d+)?)s", _shift, text)


def _renormalize_timeline(text: str) -> str:
    """Safety net for joined action_en: whenever an anchor restarts before the
    previous one ended (a beat that began at 0.0s after an earlier beat), splice
    it onto the end of the previous segment so the shot reads as ONE continuous
    timeline instead of overlapping fragments (which the model draws as panels)."""
    if not text:
        return text
    pat = re.compile(r"(\d+(?:\.\d+)?)s\s*[-–—]\s*(\d+(?:\.\d+)?)s")
    out = []
    pos, last_end = 0, 0.0
    for m in pat.finditer(text):
        a, b = float(m.group(1)), float(m.group(2))
        out.append(text[pos:m.start()])
        pos = m.end()
        dur = max(0.0, b - a)
        a2 = last_end if a < last_end - 0.05 else a
        out.append(f"{a2:.1f}s-{a2 + dur:.1f}s")
        last_end = max(last_end, a2 + dur)
    out.append(text[pos:])
    return "".join(out)


def _strip_time_anchors(text: str) -> str:
    """Remove second-marked anchors from prose so exact timing lives in one
    place (SEGMENTS) instead of being repeated in two different clock formats."""
    return re.sub(r"\d+(?:\.\d+)?s\s*[-–—]\s*\d+(?:\.\d+)?s\s*[:：]\s*",
                  "", text or "")


def _strip_quoted_dialogue(text: str) -> str:
    """Remove dialogue embedded inside action text so spoken lines appear only
    once, in the official <d>[Chinese] ...</d> dialogue block."""
    text = re.sub(r"[“「][^”」]*[”」]", "", text or "")
    text = re.sub(r"[：:]\s*$", "", text)
    return " ".join(text.split())


def _join_shot_field(units: list[dict], key: str) -> str:
    """Aggregate a per-beat direction field across the units that were packed
    into one continuous shot, preserving beat order and dropping duplicates."""
    parts: list[str] = []
    seen = set()
    for u in units:
        value = " ".join(str(u.get(key, "") or "").split())
        if value and value not in seen:
            seen.add(value)
            parts.append(value)
    return " | ".join(parts)


def _build_shot(units: list[dict], shot_id: str, index: int, cps: float,
                duration_override: float | None = None,
                split_reason: str = "scene_change") -> dict:
    if not units:
        raise ValueError("cannot build an empty shot")
    min_shot = _min_shot_seconds()
    max_shot = _max_shot_seconds()
    required = _required_seconds(units, cps)
    natural_duration = max(min_shot, _round_half_up(required))
    duration = max(natural_duration, float(duration_override or 0.0))
    duration = min(max_shot, _round_half_up(duration))
    if required > max_shot + 1e-6:
        raise ValueError(f"atomic content needs {required:.1f}s, above {max_shot:.0f}s")

    cursor = _edge_padding() / 2.0
    timeline, dialogue_s, action_s = [], 0.0, 0.0
    shifted_actions = []
    first_unit_anchor = _edge_padding() / 2.0
    for unit in units:
        act_s, speech_s, total_s = _unit_seconds(unit, cps)
        offset = max(0.0, cursor - first_unit_anchor)
        if unit.get("action_en", "").strip():
            shifted_actions.append(_shift_time_anchors(unit["action_en"], offset))
        action_s += act_s
        dialogue_s += speech_s
        if unit.get("action"):
            timeline.append({"type": "action", "start": round(cursor, 3),
                             "end": round(cursor + act_s, 3), "text": unit["action"],
                             "beat_id": unit.get("beat_id")})
        if unit.get("dialogue"):
            start = cursor + act_s if unit.get("timing") == "sequential" else cursor
            timeline.append({"type": "dialogue", "start": round(start, 3),
                             "end": round(start + speech_s, 3),
                             "line_no": unit["dialogue"].get("line_no"),
                             "segment_index": unit["dialogue"].get("segment_index", 1),
                             "text": unit["dialogue"].get("text", "")})
        cursor += total_s

    beat_ids = list(dict.fromkeys(u.get("beat_id") for u in units if u.get("beat_id")))
    dialogues = [dict(u["dialogue"]) for u in units if u.get("dialogue")]
    chars = list(dict.fromkeys(c for u in units for c in u.get("character_ids", []) if c))[:3]
    props = list(dict.fromkeys(p for u in units for p in (u.get("props") or []) if p))[:2]
    director_notes = next((u.get("director_notes", "") for u in units
                           if u.get("director_notes", "").strip()), "")
    eyelines = next((u.get("eyelines", "") for u in units
                     if u.get("eyelines", "").strip()), "")
    story_en = _join_shot_field(units, "story_en")
    visual_en = _join_shot_field(units, "visual_en")
    psychology_en = _join_shot_field(units, "psychology_en")
    dialogue_direction_en = _join_shot_field(units, "dialogue_direction_en")
    seating = next((u.get("seating") for u in units if u.get("seating")), {})
    remaining = round(duration - required, 3)
    warnings = list(dict.fromkeys(w for u in units for w in (u.get("warnings") or [])))
    if remaining < 0:
        warnings.append("over_capacity")
    return {
        "id": shot_id, "index": index,
        "scene_id": units[0]["scene_id"], "location_id": units[0].get("location_id"),
        "shot_group": units[0].get("shot_group"),
        "split_reason": split_reason,
        "beat_ids": beat_ids, "character_ids": chars,
        "props": props, "director_notes": director_notes, "keyframes": [],
        "eyelines": eyelines, "seating": seating,
        "story_en": story_en, "visual_en": visual_en,
        "psychology_en": psychology_en, "dialogue_direction_en": dialogue_direction_en,
        "action": " ".join(u.get("action", "").strip() for u in units if u.get("action", "").strip()),
        "action_en": " ".join(shifted_actions),
        "camera": units[0].get("camera") or "medium shot, locked static shot, no cuts",
        "duration": duration, "estimated_duration": round(required, 3),
        "effective_duration": round(_effective_duration(duration), 3),
        "actual_duration": None,
        "dialogue": dialogues, "music_en": units[0].get("music_en", ""),
        "timeline": timeline,
        "capacity": {"required": round(required, 3), "allocated": duration,
                     "remaining": remaining, "dialogue_seconds": round(dialogue_s, 3),
                     "action_seconds": round(action_s, 3),
                     "status": "safe" if remaining >= 0 else "over"},
        "warnings": warnings,
        "prompt": None, "ref_pictures": [], "status": "pending",
        "prompt_id": None, "error": None, "output_video": None,
        "last_frame": None, "attempts": 0, "seed": None,
    }


def _pack_units(units: list[dict], cps: float) -> list[dict]:
    groups, current = [], []
    max_shot = _max_shot_seconds()
    max_visual = _max_visual_beats()
    max_dialogue = _max_dialogue_segments()
    padding = _edge_padding()
    # The old form called _required_seconds(proposed) per unit — O(n²) over the
    # episode and ~14 SQLite-backed config reads each time. Totals are additive
    # here because a group only ever closes on a boundary or a new shot_group.
    running = 0.0
    dialogue_count = 0
    for unit in units:
        same_group = bool(current and
                          current[0]["scene_id"] == unit["scene_id"] and
                          current[0].get("location_id") == unit.get("location_id") and
                          current[0].get("shot_group") == unit.get("shot_group"))
        total = _unit_seconds(unit, cps)[2]
        proposed_running = running + total
        proposed_dialogues = dialogue_count + (1 if unit.get("dialogue") else 0)
        if current and (not same_group or len(current) + 1 > max_visual or
                        proposed_dialogues > max_dialogue or
                        padding + proposed_running > max_shot):
            groups.append(current)
            current, running, dialogue_count = [unit], total, \
                1 if unit.get("dialogue") else 0
        else:
            current.append(unit)
            running, dialogue_count = proposed_running, proposed_dialogues
        if padding + running > max_shot + 1e-6:
            raise ValueError(f"beat {unit.get('beat_id')} cannot fit in a trained-range clip")
    if current:
        groups.append(current)
    return [_build_shot(group, f"shot_{i + 1:03d}", i, cps,
                        split_reason=("start" if i == 0 else
                                      _split_reason_between_units(groups[i - 1], group)))
            for i, group in enumerate(groups)]


def _split_reason_between_units(prev_units: list[dict], units: list[dict]) -> str:
    """Return the reason a shot boundary exists between two packed unit groups.

    A boundary caused by scene/location/shot_group change is a directorial cut;
    a boundary inside the same shot_group is caused by video-duration/capacity
    limits and therefore needs first-frame continuity."""
    prev = prev_units[-1]
    cur = units[0]
    if (prev.get("scene_id") == cur.get("scene_id") and
            prev.get("location_id") == cur.get("location_id") and
            prev.get("shot_group") == cur.get("shot_group")):
        return "duration_limit"
    return "scene_change"


def _split_reason_between_shots(prev: dict, shot: dict) -> str:
    """Infer the reason for a boundary between two already-built shots.

    New shots carry shot_group, so a boundary inside the same group is a
    duration/capacity split. Legacy shots predate shot_group; for them the old
    runner already treated same scene+location as a continuity boundary, so we
    keep that behaviour."""
    if not prev.get("scene_id") or not shot.get("scene_id") or \
            not prev.get("location_id") or not shot.get("location_id"):
        return "scene_change"
    if (prev.get("scene_id") != shot.get("scene_id") or
            prev.get("location_id") != shot.get("location_id")):
        return "scene_change"
    prev_group = prev.get("shot_group")
    shot_group = shot.get("shot_group")
    if prev_group is not None and shot_group is not None:
        return "duration_limit" if prev_group == shot_group else "scene_change"
    return "duration_limit"


def _stamp_split_reasons(shots: list[dict]) -> None:
    """Ensure every shot knows why the cut before it exists.

    The first shot is the episode opener; subsequent shots are either a
    duration-limit continuation of the previous shot group or a directorial cut
    (scene/location/shot_group change)."""
    for i, shot in enumerate(shots):
        if i == 0:
            shot["split_reason"] = "start"
        else:
            shot["split_reason"] = _split_reason_between_shots(shots[i - 1], shot)


def shot_plan_summary(shots: list[dict]) -> dict:
    return {
        "shot_count": len(shots),
        "estimated_runtime": round(sum(float(s.get("effective_duration") or
                                             s.get("duration", MIN_SHOT_SECONDS)) for s in shots), 3),
        "overloaded": sum(1 for s in shots if (s.get("capacity") or {}).get("status") == "over"),
        "legacy_unestimated": sum(1 for s in shots if not s.get("capacity")),
        "duration_limit_splits": sum(1 for s in shots if s.get("split_reason") == "duration_limit"),
        "scene_change_splits": sum(1 for s in shots if s.get("split_reason") == "scene_change"),
        "warnings": sorted({w for s in shots for w in (s.get("warnings") or [])}),
    }


# --------------------------------------------------------------------------
# project lifecycle
# --------------------------------------------------------------------------

def create_project(title: str, style_preset: str, style_string: str,
                   resolution=None, steps: int = 12,
                   speech_cps: float = DEFAULT_SPEECH_CPS,
                   user_id: int | None = None,
                   content_mode: str = "normal") -> dict:
    cfg = _drama_config()
    default_cps = cfg.get("default_speech_cps", DEFAULT_SPEECH_CPS)
    min_cps = cfg.get("min_speech_cps", MIN_SPEECH_CPS)
    max_cps = cfg.get("max_speech_cps", MAX_SPEECH_CPS)
    pid = "drama_" + secrets.token_hex(4)
    os.makedirs(os.path.join(project_dir(pid), "assets"), exist_ok=True)
    os.makedirs(os.path.join(project_dir(pid), "shots"), exist_ok=True)
    if style_preset not in dllm.STYLE_PRESETS:
        style_preset = "custom"
    meta = {
        "id": pid, "title": (title or "未命名漫剧").strip(),
        "user_id": user_id,
        "style_preset": style_preset,
        "style_string": (style_string or "").strip(),
        "content_mode": content_mode if content_mode in ("normal", "adult") else "normal",
        "resolution": [int(resolution[0]), int(resolution[1])] if resolution else [1152, 640],
        "steps": int(steps),
        "timing": {"speech_cps": max(float(min_cps),
                                      min(float(max_cps), float(speech_cps or default_cps)))},
        "prompt_language": "zh",
        "stage": "bible",
        "compose": {"subtitles": True, "burn_in": True},
        "continuity": {"strategy": "adaptive_tail", "anchor_keyframes": True,
                       "direct_tail_limit": 2},
        "created": time.time(), "updated": time.time(),
    }
    _write_json(os.path.join(project_dir(pid), "meta.json"), meta)
    return meta


def update_project_preferences(pid: str, style_preset: str,
                               style_string: str = "",
                               content_mode: str = "normal",
                               resolution=None, steps: int | None = None) -> dict:
    """Persist story creation choices for an existing legacy drama project."""
    meta = _load_meta(pid)
    if not meta:
        raise ValueError("故事项目不存在")
    if style_preset not in dllm.STYLE_PRESETS:
        style_preset = "custom"
    meta["style_preset"] = style_preset
    meta["style_string"] = (style_string or "").strip()
    meta["content_mode"] = content_mode if content_mode in ("normal", "adult") else "normal"
    if resolution is not None:
        meta["resolution"] = _normalize_resolution(resolution)
    if steps is not None:
        meta["steps"] = max(1, min(100, int(steps)))
    _save_meta(pid, meta)
    return meta


def _normalize_resolution(value) -> list[int]:
    """Normalize a user-selected story output resolution."""
    if isinstance(value, str):
        parts = value.lower().replace("×", "x").split("x", 1)
        value = parts if len(parts) == 2 else None
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("分辨率格式应为宽x高")
    try:
        width, height = int(value[0]), int(value[1])
    except (TypeError, ValueError):
        raise ValueError("分辨率必须是数字") from None
    if not (256 <= width <= 4096 and 256 <= height <= 4096):
        raise ValueError("分辨率必须在 256–4096 像素之间")
    return [width, height]


def update_project_render_settings(pid: str, resolution=None, steps: int | None = None) -> dict:
    """Update render settings without re-running story analysis."""
    meta = _load_meta(pid)
    if not meta:
        raise ValueError("故事项目不存在")
    if resolution is not None:
        meta["resolution"] = _normalize_resolution(resolution)
    if steps is not None:
        meta["steps"] = max(1, min(100, int(steps)))
    _save_meta(pid, meta)
    return meta


def can_access(user: dict | None, pid: str) -> bool:
    """Owner-only access for drama projects.  Admins can access any project."""
    if not user:
        return False
    meta = _load_meta(pid)
    if meta is None:
        return False
    if user.get("role") == "admin":
        return True
    # Legacy projects created before multi-user have no owner; only admins see them.
    return meta.get("user_id") == user.get("id")


def list_projects(user: dict | None = None) -> list:
    out = []
    if not os.path.isdir(PROJECTS):
        return out
    for name in sorted(os.listdir(PROJECTS)):
        if not re.fullmatch(r"drama_[0-9a-f]{8}", name):
            continue
        if user is not None and not can_access(user, name):
            continue
        meta = _read_json(os.path.join(PROJECTS, name, "meta.json"))
        if meta:
            out.append({k: meta.get(k) for k in ("id", "title", "stage", "updated")})
    return sorted(out, key=lambda m: m.get("updated") or 0, reverse=True)


def get_project(pid: str, user: dict | None = None) -> dict:
    root = project_dir(pid)
    if not os.path.isdir(root):
        # Checked before the ownership probe: can_access() cannot see a project
        # whose workspace is gone, and "无权访问" would be the wrong diagnosis
        # for a workspace that simply no longer exists on disk.
        raise StoryDataError(f"故事工作区目录不存在：{root}")
    if user is not None and not can_access(user, pid):
        raise ValueError("项目不存在或无权访问")
    problems: list = []
    meta = _read_json_or_report(os.path.join(root, "meta.json"), None, problems)
    bible = _read_json_or_report(os.path.join(root, "bible.json"), {}, problems)
    script = _read_json_or_report(os.path.join(root, "script.json"), {}, problems)
    shots = _read_json_or_report(os.path.join(root, "shots.json"), [], problems)
    if problems:
        raise StoryDataError("故事数据无法读取：" + "；".join(problems))
    if meta is not None:
        meta.setdefault("timing", {"speech_cps": _drama_config().get(
            "default_speech_cps", DEFAULT_SPEECH_CPS)})
        meta.setdefault("prompt_language", "zh")
    if (meta or {}).get("prompt_language", "zh") == "zh" and bible and shots:
        if _migrate_shots_to_chinese(bible, shots):
            _save_shots(pid, shots)
    if shots and any("split_reason" not in s for s in shots):
        _stamp_split_reasons(shots)
        _save_shots(pid, shots)
    summary = shot_plan_summary(shots)
    summary["legacy_script"] = any(not isinstance(sc.get("beats"), list)
                                   for sc in script.get("scenes", []))
    return {"meta": meta, "bible": bible,
            "script": script, "shots": shots, "timing_summary": summary}


def delete_project(pid: str) -> None:
    target = project_dir(pid)
    if os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)


def fork_project(pid: str, user: dict) -> dict:
    """Clone a drama project into a new project owned by the requesting user.

    Generated shot videos are kept as best-effort copies so the fork is a real
    working project rather than a metadata-only pointer.
    """
    if not can_access(user, pid):
        raise ValueError("项目不存在或无权访问")
    new_id = "drama_" + secrets.token_hex(4)
    shutil.copytree(project_dir(pid), project_dir(new_id))
    meta = _load_meta(new_id) or {}
    meta.update({
        "id": new_id,
        "title": (meta.get("title") or "未命名漫剧") + " (Fork)",
        "user_id": user.get("id"),
        "created": time.time(),
        "updated": time.time(),
    })
    _save_meta(new_id, meta)
    return get_project(new_id, user)


def _migrate_shots_to_chinese(bible: dict, shots: list[dict]) -> bool:
    """Backfill Chinese prompts for shots created before the Chinese-prompt mode."""
    changed = False
    for s in shots:
        if s.get("prompt_lang") == "zh" or s.get("prompt_locked"):
            continue
        try:
            en, refs = build_shot_prompt(bible, s)
            zh, _ = build_shot_prompt_zh(bible, s)
        except Exception:
            continue
        s["prompt"] = en
        s["prompt_zh"] = zh
        s["ref_pictures"] = refs
        s["prompt_lang"] = "zh"
        changed = True
    return changed


# --------------------------------------------------------------------------
# stage 1: novel -> bible + script
# --------------------------------------------------------------------------

def run_bible(pid: str, novel: str) -> dict:
    meta = _load_meta(pid)
    raw = dllm.generate_bible(novel, meta["style_preset"], meta.get("style_string", ""),
                              content_mode=meta.get("content_mode", "normal"))
    bible = raw.get("bible") or {}
    script = raw.get("script") or {}
    _ensure_entity_ids(bible)
    if not bible.get("characters") or not script.get("scenes"):
        raise ValueError("LLM bible/script incomplete: " + json.dumps(raw, ensure_ascii=False)[:400])

    # normalize + enforce consistency anchors
    preset_header = dllm.STYLE_PRESETS.get(meta["style_preset"], "")
    style = bible.get("style") or {}
    header = (style.get("header") or "").strip()
    if meta["style_preset"] in dllm.STYLE_PRESETS:
        header = preset_header if not header else header  # LLM may refine; preset look leads
    bible["style"] = {"preset": meta["style_preset"],
                      "header": header or preset_header or (meta.get("style_string") or "Cinematic style.")}
    for ch in bible["characters"]:
        ch.setdefault("personality", "")
        ch.setdefault("voice", "natural, calm")
        ch.setdefault("aliases", [ch.get("name", ch["id"]), ch["id"]])
        ch["asset"] = ch.get("asset") or {"source": "none", "file": None}
    for loc in bible.get("locations", []):
        loc.setdefault("grade", "")
        loc.setdefault("soundscape", "Natural ambient sound matching the scene.")
        loc.setdefault("cast_positions", {})
        loc["asset"] = loc.get("asset") or {"file": None}
    props = []
    for prop in bible.get("props") or []:
        if not prop.get("id"):
            continue
        prop.setdefault("aliases", [prop.get("name", prop["id"]), prop["id"]])
        prop["asset"] = prop.get("asset") or {"file": None}
        prop.setdefault("sound", "")
        props.append(prop)
    bible["props"] = props
    # Canonical v2 script keeps every narrative event and utterance in ordered atomic beats.
    normalize_script(script)
    _ensure_speaker_ids(bible, script)
    _complete_cast_positions(bible, script)
    _ensure_bible_contracts(bible)

    # Asset generation runs in parallel with long-running story analysis. A
    # generation may have completed while this fresh Bible was being built;
    # merge those durable asset fields before replacing the file.
    with _ASSET_BIBLE_LOCK:
        _merge_persisted_asset_values(pid, bible)
        _ensure_bible_contracts(bible)
        _save_bible(pid, bible)
    _write_json(os.path.join(project_dir(pid), "script.json"), script)
    meta["stage"] = "assets"
    _save_meta(pid, meta)
    return {"bible": bible, "script": script}


# --------------------------------------------------------------------------
# stage 2: assets (upload / bootstrap)
# --------------------------------------------------------------------------

def upload_asset(pid: str, kind: str, target_id: str, data: bytes, filename: str) -> dict:
    bible = _load_bible(pid)
    meta = _load_meta(pid)
    if kind == "prop":
        entries = bible.get("props", [])
    elif kind == "char":
        entries = bible.get("characters", [])
    elif kind in ("loc", "location"):
        entries = bible.get("locations", [])
    else:
        raise ValueError(f"unknown asset kind: {kind}")
    entry = next((e for e in entries if e["id"] == target_id), None)
    if entry is None:
        raise ValueError(f"unknown {kind} id: {target_id}")
    local = os.path.join(project_dir(pid), "assets", f"{target_id}.png")
    os.makedirs(os.path.dirname(local), exist_ok=True)
    with open(local, "wb") as f:
        f.write(data)
    up = cc.upload_file_path(local, filename or f"{target_id}.png", subfolder=f"h3_frontend/{pid}")
    ref = f"{up.get('subfolder', '')}/{up['name']}" if up.get("subfolder") else up["name"]
    entry["asset"] = {"source": "upload", "file": ref}
    _save_bible(pid, bible)
    return {"ref": ref}


_BOOTSTRAP_LOCK = threading.Lock()
_BOOTSTRAP_JOBS: dict = {}    # job_id -> {pid, char_id, kind, prompts:[{prompt_id,seed,variant}]}


def _bootstrap_prompt(pid: str, char_id: str, extra: str = "") -> str:
    bible = _load_bible(pid)
    if not bible.get("characters"):
        raise ValueError("unknown project id or empty bible")
    ch = next((c for c in bible["characters"] if c["id"] == char_id), None)
    if ch is None:
        raise ValueError("unknown character id")
    header = bible.get("style", {}).get("header", "")
    personality = (ch.get("personality") or "").strip()
    register = f" Personality register: {personality}." if personality else ""
    prompt = (f"{header}\n[Shot 1] A single character portrait: {ch.get('appearance', '')}, "
              f"wearing {ch.get('outfit', '')}, standing in a neutral soft-lit studio, facing "
              f"camera, chest-up framing, subtle idle motion (breathing, blinking).{register} "
              f"Locked static medium-close shot, no cuts, no other characters. "
              f"overall_soundscape: soft studio room tone.\nnon_diegetic_music: N/A"
              + (f" {extra}" if extra else ""))
    try:
        import studio_store

        prompt = studio_store.skill_user_message(
            "asset_char",
            prompt,
            {
                "style_header": header,
                "appearance": ch.get("appearance", ""),
                "outfit": ch.get("outfit", ""),
                "personality": personality,
                "name": ch.get("name", ""),
                "extra": extra,
            },
        )
    except Exception:
        pass
    return prompt


def bootstrap_start(pid: str, char_id: str, extra: str = "", variants: int = 1) -> dict:
    """Run the SAME portrait prompt N times with different seeds — the Zephyr method
    of iterating generations until the right bone structure / eyes / presence is found."""
    cfg = ai_config.asset_options()
    variants = max(1, min(4, int(variants)))
    prompts = []
    for v in range(variants):
        seed = secrets.randbits(48)
        graph = cc.build_t2v_graph(
            _bootstrap_prompt(pid, char_id, extra),
            int(cfg.get("bootstrap_width", 864)),
            int(cfg.get("bootstrap_height", 480)),
            float(cfg.get("bootstrap_seconds", 5.0)),
            seed,
            int(cfg.get("bootstrap_steps", 15)),
            prefix=f"video/MiniMax_H3_drama_{char_id}_v{v}",
        )
        prompt_id = cc.queue_prompt(graph, "drama-bootstrap")
        prompts.append({"prompt_id": prompt_id, "seed": seed, "variant": v})
    job_id = "boot_" + secrets.token_hex(4)
    with _BOOTSTRAP_LOCK:
        _BOOTSTRAP_JOBS[job_id] = {"pid": pid, "char_id": char_id, "kind": "bootstrap",
                                   "prompts": prompts, "prompt_id": prompts[0]["prompt_id"]}
    return {"job_id": job_id, "prompt_id": prompts[0]["prompt_id"],
            "prompt_ids": [p["prompt_id"] for p in prompts], "variants": len(prompts)}


def fusion_start(pid: str, char_id: str, face_ref: str, outfit_ref: str,
                 extra: str = "") -> dict:
    """Face + outfit -> one production-ready master asset via Ref2VA. Mirrors the
    Zephyr fusion step: 'the character from image 1 wearing this outfit from image 2'."""
    bible = _load_bible(pid)
    if not bible.get("characters"):
        raise ValueError("unknown project id or empty bible")
    ch = next((c for c in bible["characters"] if c["id"] == char_id), None)
    if ch is None:
        raise ValueError("unknown character id")
    header = bible.get("style", {}).get("header", "")
    prompt = (
        "subject_definitions:\n"
        f"<Subject 1> is the face and identity shown in <Picture 1> - {ch.get('name', 'the character')}; "
        f"facial features, hairstyle and expression come from the picture, never from new words.\n"
        f"<Subject 2> is the outfit shown in <Picture 2> - exact wardrobe, materials, fit and "
        f"accessories; do not invent clothing.\n\n"
        "summary:\n[reference generation] The target video shows <Subject 1> wearing <Subject 2> "
        "as a full-body character sheet: the character from <Picture 1> wearing the outfit from "
        "<Picture 2>, standing in a neutral soft-lit studio, facing camera.\n\n"
        "retention_analysis:\n"
        "<Subject 1> (appears in [Shot 1]): fully_preserved - facial features, hairstyle and "
        "expression exactly as in <Picture 1>.\n"
        "<Subject 2> (appears in [Shot 1]): fully_preserved - outfit, materials and accessories "
        "exactly as in <Picture 2>.\n\n"
        f"detailed_description:\n{header}\n"
        "[Shot 1] Full-body view of <Subject 1> wearing <Subject 2>, standing centered in a "
        "neutral soft-lit studio, facing camera, subtle idle motion (breathing, blinking, weight "
        "shift). Locked static shot, no cuts, no other characters, no text, no logos, no "
        "watermarks.\n\n"
        "overall_soundscape:\nSoft studio room tone.\n\n"
        "non_diegetic_music:\nN/A" + (f" {extra}" if extra else ""))
    try:
        import studio_store

        prompt = studio_store.skill_user_message(
            "asset_fusion",
            prompt,
            {
                "style_header": header,
                "character_name": ch.get("name", "the character"),
                "extra": extra,
            },
        )
    except Exception:
        pass
    cfg = ai_config.asset_options()
    seed = secrets.randbits(48)
    graph = cc.build_r2v_graph(
        prompt,
        int(cfg.get("fusion_width", 864)),
        int(cfg.get("fusion_height", 480)),
        float(cfg.get("fusion_seconds", 5.0)),
        seed,
        int(cfg.get("fusion_steps", 15)),
        ref_images=[face_ref, outfit_ref],
        prefix=f"video/MiniMax_H3_drama_{char_id}_fusion",
    )
    prompt_id = cc.queue_prompt(graph, "drama-bootstrap")
    job_id = "boot_" + secrets.token_hex(4)
    with _BOOTSTRAP_LOCK:
        _BOOTSTRAP_JOBS[job_id] = {"pid": pid, "char_id": char_id, "kind": "fusion",
                                   "prompts": [{"prompt_id": prompt_id, "seed": seed, "variant": 0}],
                                   "prompt_id": prompt_id}
    return {"job_id": job_id, "prompt_id": prompt_id, "prompt_ids": [prompt_id], "variants": 1}


def bootstrap_frames(job_id: str) -> dict:
    with _BOOTSTRAP_LOCK:
        job = _BOOTSTRAP_JOBS.get(job_id)
    if not job:
        raise ValueError("unknown bootstrap job")
    pid, char_id = job["pid"], job["char_id"]
    assets = os.path.join(project_dir(pid), "assets")
    os.makedirs(assets, exist_ok=True)
    prompts = job.get("prompts") or [{"prompt_id": job.get("prompt_id"), "variant": 0}]
    frames = []
    for p in prompts:
        prompt_id = p.get("prompt_id")
        if not prompt_id:
            continue
        h = cc.get_history(prompt_id)
        item = cc.find_output_video(h) if h else None
        if not item:
            continue                       # this variant still rendering; others may be ready
        video_url = cc.view_url(item["filename"], item.get("subfolder", ""),
                                item.get("type", "output"))
        variant = int(p.get("variant", 0))
        src = os.path.join(assets, f"bootstrap_{char_id}_v{variant}_src.mp4")
        if not os.path.isfile(src):
            with urllib.request.urlopen(video_url, timeout=120) as r, open(src, "wb") as f:
                f.write(r.read())
        for i in range(16):
            name = f"bootstrap_{char_id}_v{variant:02d}_{i:02d}.jpg"
            frames.append(name)
            out = os.path.join(assets, name)
            if os.path.exists(out):
                continue
            ts = 0.3 + i * 0.28           # ~0.5s spacing inside the 5s clip, skip edges
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{ts:.2f}",
                            "-i", src, "-frames:v", "1", "-vf", "scale=432:-2", out],
                           check=True, timeout=60)
    if not frames:
        raise ValueError("bootstrap video not ready")
    return {"job_id": job_id, "frames": frames}


def bootstrap_pick(job_id: str, frame: str) -> dict:
    with _BOOTSTRAP_LOCK:
        job = _BOOTSTRAP_JOBS.get(job_id)
    if not job:
        raise ValueError("unknown bootstrap job")
    pid, char_id = job["pid"], job["char_id"]
    src = safe_project_path(pid, os.path.join("assets", frame))
    if not os.path.isfile(src):
        raise ValueError("frame not found")
    cropped = os.path.join(project_dir(pid), "assets", f"{char_id}.png")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src,
                    "-vf", "crop=ih*0.78:ih*0.78:(iw-ih*0.78)/2:(ih*0.78)/2,scale=768:-2",
                    cropped], check=True, timeout=60)
    up = cc.upload_file_path(cropped, f"{char_id}.png", subfolder=f"h3_frontend/{pid}")
    ref = f"{up.get('subfolder', '')}/{up['name']}" if up.get("subfolder") else up["name"]
    bible = _load_bible(pid)
    ch = next(c for c in bible["characters"] if c["id"] == char_id)
    ch["asset"] = {"source": "bootstrap", "file": ref}
    _save_bible(pid, bible)
    return {"ref": ref}


def upload_shot_keyframe(pid: str, shot_id: str, data: bytes, filename: str) -> dict:
    """Attach a pose/keyframe reference image to one shot. This is the anchor-point
    method for physically impossible shots: bake the difficult pose into the input
    stage (reference images) and let the prompt stay casual."""
    shots = _load_shots(pid)
    pos = next((i for i, s in enumerate(shots) if s["id"] == shot_id), None)
    if pos is None:
        raise ValueError("unknown shot")
    n = len(shots[pos].get("keyframes") or [])
    name = f"keyframe_{shot_id}_{n}.png"
    path = safe_project_path(pid, os.path.join("assets", name))
    with open(path, "wb") as f:
        f.write(data)
    shots[pos].setdefault("keyframes", []).append(os.path.join("assets", name))
    _save_shots(pid, shots)
    return {"keyframes": shots[pos]["keyframes"]}


def _asset_prompt(skill_key: str, default: str, **values) -> str:
    try:
        import studio_store

        return studio_store.skill_user_message(skill_key, default, values)
    except Exception:
        return default


def generate_asset_image(pid: str, kind: str, target_id: str, extra: str = "",
                         prompt_override: str = "", preview_only: bool = False,
                         reference_images: list[dict] | None = None) -> dict:
    """gpt-image-2 asset generation: char (full sheet), char_face, char_outfit,
    loc (scene), prop (world asset). PNG is saved into assets/, uploaded to ComfyUI,
    and wired into the bible so shots can reference it."""
    bible = _load_bible(pid)
    header = (bible.get("style", {}).get("header", "") or "Cinematic style.").rstrip(".")
    extra_s = f" {extra.strip()}" if (extra or "").strip() else ""
    assets = os.path.join(project_dir(pid), "assets")
    os.makedirs(assets, exist_ok=True)

    prompt, save_name, entry, char_obj = "", None, None, None
    if kind in ("char", "char_face", "char_outfit"):
        char_obj = next((c for c in bible.get("characters", []) if c["id"] == target_id), None)
        if char_obj is None:
            raise ValueError("unknown character id")
        if not _character_requires_visual_asset(char_obj):
            raise ValueError(f"角色 {char_obj.get('name', target_id)} 是声音角色，不需要生成视觉资产")
        personality = (char_obj.get("personality") or "").strip()
        reg = f" Personality register: {personality}." if personality else ""
        if kind == "char":
            prompt = (f"{header}. Full-body character sheet: {char_obj.get('appearance', '')}, "
                      f"wearing {char_obj.get('outfit', '')}. Standing centered, facing camera, "
                      f"neutral soft-lit studio background, cinematic lighting, hyper-detailed, "
                      f"consistent design.{reg}{extra_s}")
            prompt = _asset_prompt("asset_char", prompt, style_header=header,
                                   appearance=char_obj.get("appearance", ""),
                                   outfit=char_obj.get("outfit", ""),
                                   personality=personality, name=char_obj.get("name", ""),
                                   extra=extra_s.strip())
            save_name, entry = f"{target_id}.png", char_obj
        elif kind == "char_face":
            prompt = (f"{header}. Head-and-shoulders portrait: {char_obj.get('appearance', '')}. "
                      f"Facing camera, neutral studio background, soft cinematic lighting, "
                      f"hyper-detailed facial features.{reg}{extra_s}")
            prompt = _asset_prompt("asset_face", prompt, style_header=header,
                                   appearance=char_obj.get("appearance", ""),
                                   personality=personality, name=char_obj.get("name", ""),
                                   extra=extra_s.strip())
            save_name = f"face_{target_id}.png"
        else:
            prompt = (f"{header}. Outfit design sheet: {char_obj.get('outfit', '')}. Full garment "
                      f"displayed on a plain neutral silhouette, studio background, high-fashion "
                      f"detail, exact materials and accessories.{extra_s}")
            prompt = _asset_prompt("asset_outfit", prompt, style_header=header,
                                   outfit=char_obj.get("outfit", ""),
                                   name=char_obj.get("name", ""), extra=extra_s.strip())
            save_name = f"outfit_{target_id}.png"
    elif kind in ("loc", "location"):
        loc = next((l for l in bible.get("locations", []) if l["id"] == target_id), None)
        if loc is None:
            raise ValueError("unknown location id")
        grade = (loc.get("grade") or "").strip()
        grade_s = f" {grade}." if grade else ""
        prompt = (f"{header}. {loc.get('description', '')}{grade_s} "
                  f"No people, no text, no signage, no logos.{extra_s}")
        prompt = _asset_prompt("asset_location", prompt, style_header=header,
                               description=loc.get("description", ""),
                               grade=loc.get("grade", ""), name=loc.get("name", ""),
                               extra=extra_s.strip())
        save_name, entry = f"{target_id}.png", loc
    elif kind == "prop":
        prop = next((p for p in bible.get("props", []) if p["id"] == target_id), None)
        if prop is None:
            raise ValueError("unknown prop id")
        prompt = (f"{header}. {prop.get('description', '')}. Product-render style, white "
                  f"studio background, soft shadow beneath, hyper-detailed, consistent design."
                  f"{extra_s}")
        prompt = _asset_prompt("asset_prop", prompt, style_header=header,
                               description=prop.get("description", ""),
                               name=prop.get("name", ""), extra=extra_s.strip())
        save_name, entry = f"{target_id}.png", prop
    else:
        raise ValueError(f"unknown asset kind: {kind}")

    local = os.path.join(assets, save_name)
    size_map = (ai_config.asset_options().get("asset_image_size") or {})
    image_size = size_map.get(kind, size_map.get(
        {"char_face": "char", "char_outfit": "char", "location": "loc"}.get(kind),
        ai_config.image_options().get("default_size", "1024x1024")))
    if (prompt_override or "").strip():
        prompt = prompt_override.strip()

    target = entry if entry is not None else char_obj
    asset_key = "asset" if entry is not None else ("face_asset" if kind == "char_face" else "outfit_asset")
    previous_asset = dict((target or {}).get(asset_key) or {})
    provider = ig.image_config("image_client")
    image_opts = ai_config.image_options()
    provider_extra = provider.get("extra") or {}
    references = list(reference_images or [])
    reference_meta = []
    for index, reference in enumerate(references, start=1):
        raw = reference.get("data") or b""
        reference_meta.append({
            "index": index,
            "id": reference.get("id") or f"reference:{index}",
            "name": reference.get("name") or f"reference_{index}.png",
            "mime_type": reference.get("mime_type") or "image/png",
            "source": reference.get("source") or "project",
            "source_kind": reference.get("source_kind"),
            "source_id": reference.get("source_id"),
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest() if raw else None,
        })
    endpoint_key = "reference_endpoint_path" if references else "endpoint_path"
    endpoint_default = "/v1/images/edits" if references else "/v1/images/generations"
    endpoint_path = str(provider_extra.get(
        endpoint_key, image_opts.get(endpoint_key, endpoint_default)) or endpoint_default)
    if not endpoint_path.startswith("/"):
        endpoint_path = "/" + endpoint_path
    reference_field = str(provider_extra.get(
        "reference_field", image_opts.get("reference_field", "image[]")) or "image[]")
    request_body = {
        "model": provider.get("model"), "prompt": prompt, "n": 1,
        "size": image_size,
        "response_format": str(provider_extra.get(
            "response_format", image_opts.get("response_format", "b64_json")) or "b64_json"),
    }
    if references:
        request_body[reference_field] = reference_meta
    generation_request = {
        "captured_at": time.time(), "capture_source": "exact_submission",
        "operation": "image.generate", "kind": kind, "target_id": target_id,
        "provider": {"id": provider.get("provider_id"), "model": provider.get("model")},
        "endpoint_path": endpoint_path,
        "encoding": "multipart/form-data" if references else "application/json",
        "body": request_body,
        "references": reference_meta,
        "runtime": {
            "timeout": provider_extra.get("timeout", image_opts.get("timeout", 240)),
            "retries": provider_extra.get("retries", image_opts.get("retries", 3)),
        },
    }
    if preview_only:
        return {
            "kind": kind, "target_id": target_id, "prompt": prompt,
            "request": generation_request, "asset": previous_asset,
        }
    if not ig.image_gen_available("image_client"):
        raise ValueError("GPT_IMAGE_* 未配置，请在系统配置中填写图像生成 Provider")

    temp_local = os.path.join(assets, f".{save_name}.{secrets.token_hex(4)}.tmp.png")
    visual_kind = "character" if kind in ("char", "char_face", "char_outfit") else \
        "location" if kind in ("loc", "location") else "prop"
    spec_hash = (target.get("_consistency") or {}).get("spec_hash") or \
        _entity_contract_hash(bible, visual_kind, target)
    contract = _entity_contract(bible, visual_kind, target)
    candidate_history = list(previous_asset.get("candidate_history") or [])
    try:
        # Candidates are never mounted before the independent visual judge
        # approves them. This is what prevents a polluted location or a wrong
        # wardrobe from becoming a production reference.
        attempts = _consistency_attempts("asset_attempts", 3)
        for attempt in range(1, attempts + 1):
            if references:
                ig.generate_image(prompt, temp_local, size=image_size,
                                  reference_images=references, operation_key="image_client")
            else:
                ig.generate_image(prompt, temp_local, size=image_size, operation_key="image_client")
            qa = _visual_qa(visual_kind, contract, temp_local,
                            pid=pid, target_kind=kind, target_id=target_id,
                            attempt=attempt, prompt=prompt)
            version = time.time()
            version_slug = f"{version:.6f}".replace(".", "_")
            stem, ext = os.path.splitext(save_name)
            if qa.get("status") != "passed":
                rejected_name = f"{stem}.rejected_{attempt}.{version_slug}{ext}"
                rejected_local = os.path.join(assets, rejected_name)
                os.replace(temp_local, rejected_local)
                candidate_history.append({
                    "version": version, "local": f"assets/{rejected_name}", "attempt": attempt,
                    "prompt": prompt, "spec_hash": spec_hash, "qa": qa,
                    "content_sha256": _file_sha256(rejected_local), "status": "rejected",
                })
                if "qa_budget_exhausted" in [str(v) for v in (qa.get("critical_violations") or [])]:
                    raise RuntimeError("质检预算耗尽（max_qa_calls_per_run），已停止本资产的生成与重试")
                # Keep repair instructions factual and bounded; do not let a
                # failing judge rewrite the canonical asset definition.
                directives = "; ".join(qa.get("repair_directives") or [])
                if directives:
                    try:
                        patch_limit = max(60, int(_consistency_number("qa_patch_max_chars", 300)))
                    except (TypeError, ValueError):
                        patch_limit = 300
                    text = f"Strict correction for this retry: {directives}."
                    if len(text) > patch_limit:
                        text = text[:patch_limit].rstrip(" ,;") + "."
                    prompt = prompt + " " + text
                    request_body["prompt"] = prompt
                    _qa_log_append(pid, {"action": "prompt_patch", "scope": visual_kind,
                                         "target_kind": kind, "target_id": target_id,
                                         "attempt": attempt, "status": qa.get("status"),
                                         "metrics": qa.get("metrics") or {},
                                         "patch": text[:400],
                                         "critical_violations": (qa.get("critical_violations") or [])[:8],
                                         "repair_directives": (qa.get("repair_directives") or [])[:8]})
                continue
            versioned_name = f"{stem}.{version_slug}{ext}"
            versioned_local = os.path.join(assets, versioned_name)
            up = cc.upload_file_path(temp_local, versioned_name, subfolder=f"h3_frontend/{pid}")
            ref = f"{up.get('subfolder', '')}/{up['name']}" if up.get("subfolder") else up["name"]
            os.replace(temp_local, versioned_local)
            history = list(previous_asset.get("request_history") or [])
            if previous_asset.get("generation_request"):
                history.append(previous_asset["generation_request"])
            previous_versions = list(previous_asset.get("versions") or [])
            if not previous_versions and (previous_asset.get("file") or previous_asset.get("local")):
                previous_versions.append({
                    "version": previous_asset.get("version", 0), "file": previous_asset.get("file"),
                    "local": previous_asset.get("local"), "created_at": previous_asset.get("version", 0),
                    "prompt": (previous_asset.get("generation_request") or {}).get("body", {}).get("prompt", ""),
                    "spec_hash": previous_asset.get("spec_hash"), "qa": previous_asset.get("qa"),
                })
            new_version = {
                "version": version, "file": ref, "local": f"assets/{versioned_name}",
                "created_at": version, "prompt": prompt, "spec_hash": spec_hash, "qa": qa,
                "content_sha256": _file_sha256(versioned_local), "status": "passed",
            }
            new_asset = {
                "source": provider.get("model") or "image-provider", "file": ref,
                "local": f"assets/{versioned_name}", "version": version,
                "generation_request": generation_request, "request_history": history[-10:],
                "versions": (previous_versions + [new_version])[-10:],
                "candidate_history": candidate_history[-20:], "spec_hash": spec_hash,
                "contract": contract, "content_sha256": new_version["content_sha256"],
                "qa": qa, "status": "ready",
            }
            if not _set_asset_value(pid, kind, target_id, new_asset):
                raise RuntimeError(
                    f"Production Bible 中不存在资产目标 {kind}:{target_id}，图片已保存但未挂载。"
                )
            return {"path": f"assets/{versioned_name}", "ref": ref, "kind": kind,
                    "target_id": target_id, "prompt": prompt, "request": generation_request,
                    "references": reference_meta, "version": version,
                    "qa": qa, "versions": (previous_versions + [new_version])[-10:]}
        last_violations = ((candidate_history[-1].get("qa") or {}).get("critical_violations")
                           if candidate_history else None) or []
        raise RuntimeError("资产候选未通过视觉一致性质检（详见质检档案与候选历史）"
                           + (f"：{str(last_violations[0])[:120]}" if last_violations else ""))
    except Exception as e:
        failed = dict(generation_request)
        failed.update({"failed_at": time.time(), "error": str(e),
                       "candidate_history": candidate_history[-20:]})
        previous_asset["last_failed_request"] = failed
        previous_asset["candidate_history"] = candidate_history[-20:]
        _set_asset_value(pid, kind, target_id, previous_asset)
        raise RuntimeError(f"新图片生成失败，旧图片已保留：{e}")
    finally:
        try:
            if os.path.isfile(temp_local):
                os.unlink(temp_local)
        except OSError:
            pass


# --------------------------------------------------------------------------
# one-click asset batch (一键生成全部资产)
# --------------------------------------------------------------------------

_ASSET_BATCH_JOBS: dict = {}
_ASSET_BATCH_LOCK = threading.Lock()


def _asset_batch_targets(bible: dict, kinds: list[str], force: bool) -> list[dict]:
    """Build the ordered target list for one-click generation.

    Zephyr order: lock cast first (char full sheet, then face/outfit if requested),
    then world assets (locations, props). Existing assets are skipped unless force.
    """
    targets = []
    for ch in bible.get("characters", []):
        if not _character_requires_visual_asset(ch):
            continue
        if "char" in kinds:
            has = _asset_ready_for_contract(ch)
            if force or not has:
                targets.append({"kind": "char", "target_id": ch["id"],
                                "label": f"角色·{ch.get('name', ch['id'])}"})
        if "char_face" in kinds:
            if force or not (ch.get("face_asset") or {}).get("file"):
                targets.append({"kind": "char_face", "target_id": ch["id"],
                                "label": f"脸·{ch.get('name', ch['id'])}"})
        if "char_outfit" in kinds:
            if force or not (ch.get("outfit_asset") or {}).get("file"):
                targets.append({"kind": "char_outfit", "target_id": ch["id"],
                                "label": f"服装·{ch.get('name', ch['id'])}"})
    for loc in bible.get("locations", []):
        if "loc" in kinds:
            has = _asset_ready_for_contract(loc)
            if force or not has:
                targets.append({"kind": "loc", "target_id": loc["id"],
                                "label": f"场景·{loc.get('name', loc['id'])}"})
    for prop in bible.get("props", []):
        if "prop" in kinds:
            has = _asset_ready_for_contract(prop)
            if force or not has:
                targets.append({"kind": "prop", "target_id": prop["id"],
                                "label": f"道具·{prop.get('name', prop['id'])}"})
    return targets


def _asset_batch_worker(job_id: str, pid: str, kinds: list[str], force: bool,
                        runtime_snapshot: dict | None = None):
    """Drive independent asset requests concurrently with ordered bookkeeping.

    Asset requests do not depend on one another.  The image API and ComfyUI
    uploads are therefore overlapped, while each worker gets its own runtime
    config/user context and the final Bible read-modify-write remains guarded by
    ``_ASSET_BIBLE_LOCK``.
    """
    ctx_token = None
    ai_token = ai_config.set_runtime_overrides(runtime_snapshot or {})
    # The whole batch counts as one QA budget run; child threads re-set this
    # below because contextvars do not cross ThreadPoolExecutor boundaries.
    qa_token = _QA_RUN_ID.set(job_id)
    try:
        bible = _load_bible(pid)
        meta = _load_meta(pid) or {}
        try:
            import studio_store

            ctx_token = studio_store.set_current_user_id(meta.get("user_id"))
        except Exception:
            pass
        targets = _asset_batch_targets(bible, kinds, force)
        with _ASSET_BATCH_LOCK:
            job = _ASSET_BATCH_JOBS[job_id]
            job["total"] = len(targets)
            job["status"] = "running"
        if not targets:
            with _ASSET_BATCH_LOCK:
                _ASSET_BATCH_JOBS[job_id].update(status="done", done=0,
                                                 message="没有需要生成的资产（都已存在，可勾选“重新生成”）")
            return
        configured = ai_config.asset_options().get("concurrency", 3)
        override = os.environ.get("H3_ASSET_CONCURRENCY")
        try:
            concurrency = int(override if override is not None else configured)
        except (TypeError, ValueError):
            concurrency = 3
        concurrency = max(1, min(8, concurrency))
        max_workers = min(concurrency, len(targets))
        ordered_results: list[dict | None] = [None] * len(targets)

        def run_target(index: int, target: dict) -> tuple[int, dict]:
            # ContextVars do not automatically cross ThreadPoolExecutor worker
            # threads. Propagate both the durable task's routing snapshot and the
            # project's current user so adult/provider overrides remain correct.
            child_ai_token = ai_config.set_runtime_overrides(runtime_snapshot or {})
            child_ctx_token = None
            child_qa_token = _QA_RUN_ID.set(job_id)
            try:
                try:
                    import studio_store

                    child_ctx_token = studio_store.set_current_user_id(meta.get("user_id"))
                except Exception:
                    pass
                try:
                    res = _asset_step(pid, target["kind"], target["target_id"])
                    result = {"target_id": target["target_id"], "kind": target["kind"],
                              "label": target["label"], "status": "ok",
                              "path": res.get("path"), "ref": res.get("ref")}
                except Exception as exc:
                    result = {"target_id": target["target_id"], "kind": target["kind"],
                              "label": target["label"], "status": "error", "error": str(exc)}
                return index, result
            finally:
                if child_ctx_token is not None:
                    try:
                        import studio_store

                        studio_store.reset_current_user(child_ctx_token)
                    except Exception:
                        pass
                _QA_RUN_ID.reset(child_qa_token)
                ai_config.reset_runtime_overrides(child_ai_token)

        with ThreadPoolExecutor(max_workers=max_workers,
                                thread_name_prefix=f"asset-{job_id[:12]}") as executor:
            futures = {
                executor.submit(run_target, index, target): index
                for index, target in enumerate(targets)
            }
            for future in as_completed(futures):
                index = futures[future]
                try:
                    result_index, result = future.result()
                except Exception as exc:  # defensive: run_target normally captures errors
                    target = targets[index]
                    result_index, result = index, {
                        "target_id": target["target_id"], "kind": target["kind"],
                        "label": target["label"], "status": "error", "error": str(exc),
                    }
                ordered_results[result_index] = result
                with _ASSET_BATCH_LOCK:
                    job = _ASSET_BATCH_JOBS[job_id]
                    job["done"] = sum(item is not None for item in ordered_results)
                    job["current"] = result.get("label", "")
                    job["message"] = (
                        f"并行生成中：已完成 {job['done']}/{len(targets)}"
                        f"（并发 {max_workers}）")
                    job["results"] = [item for item in ordered_results if item is not None]
                    if job.get("cancel_requested"):
                        for pending in futures:
                            pending.cancel()
                        job["status"] = "cancelled"
                        job["message"] = "已取消，已停止尚未开始的资产请求"
                        break
        with _ASSET_BATCH_LOCK:
            job = _ASSET_BATCH_JOBS[job_id]
            errors = [r for r in job.get("results", []) if r["status"] == "error"]
            if job.get("status") != "cancelled":
                job["status"] = "done"
                job["message"] = f"完成 {job['done']}/{job['total']}" + \
                    (f"，失败 {len(errors)} 项" if errors else "")
    except Exception as e:
        with _ASSET_BATCH_LOCK:
            if job_id in _ASSET_BATCH_JOBS:
                _ASSET_BATCH_JOBS[job_id].update(status="error", error=str(e))
    finally:
        _QA_RUN_ID.reset(qa_token)
        if ctx_token is not None:
            try:
                import studio_store

                studio_store.reset_current_user(ctx_token)
            except Exception:
                pass
        try:
            ai_config.reset_runtime_overrides(ai_token)
        except Exception:
            pass



def _asset_step(pid: str, kind: str, target_id: str) -> dict:
    """Generate one asset, or upload an already-generated local PNG if present.

    If a previous run generated the image but the ComfyUI upload failed, the
    local PNG is reused and only uploaded — no wasted image-API credits.
    """
    bible = _load_bible(pid)
    local_file = None
    asset_value = {}
    if kind == "char":
        ch = next((c for c in bible.get("characters", []) if c["id"] == target_id), None)
        if ch:
            asset_value = ch.get("asset") or {}
            local_file = asset_value.get("local")
    elif kind == "char_face":
        ch = next((c for c in bible.get("characters", []) if c["id"] == target_id), None)
        if ch:
            asset_value = ch.get("face_asset") or {}
            local_file = asset_value.get("local")
    elif kind == "char_outfit":
        ch = next((c for c in bible.get("characters", []) if c["id"] == target_id), None)
        if ch:
            asset_value = ch.get("outfit_asset") or {}
            local_file = asset_value.get("local")
    elif kind == "loc":
        loc = next((l for l in bible.get("locations", []) if l["id"] == target_id), None)
        if loc:
            asset_value = loc.get("asset") or {}
            local_file = asset_value.get("local")
    elif kind == "prop":
        prop = next((p for p in bible.get("props", []) if p["id"] == target_id), None)
        if prop:
            asset_value = prop.get("asset") or {}
            local_file = asset_value.get("local")
    # A stale locally cached image is evidence, not a valid shortcut. Reusing
    # it here would bypass the new contract and visual QA gates.
    if local_file and not asset_value.get("file") and asset_value.get("spec_hash") and \
            (asset_value.get("qa") or {}).get("status") == "passed":
        path = safe_project_path(pid, local_file)
        if os.path.isfile(path):
            return _upload_local_asset(pid, kind, target_id, local_file)
    return generate_asset_image(pid, kind, target_id)


def _upload_local_asset(pid: str, kind: str, target_id: str, local_rel: str) -> dict:
    """Upload an existing local PNG into ComfyUI and wire it into the bible."""
    path = safe_project_path(pid, local_rel)
    filename = os.path.basename(path)
    up = cc.upload_file_path(path, filename, subfolder=f"h3_frontend/{pid}")
    ref = f"{up.get('subfolder', '')}/{up['name']}" if up.get("subfolder") else up["name"]
    asset_value = {"source": "existing-local-image", "file": ref, "local": local_rel}
    if not _set_asset_value(pid, kind, target_id, asset_value):
        raise RuntimeError(
            f"Production Bible 中不存在资产目标 {kind}:{target_id}，"
            "本地图片已保留但未挂载；请刷新故事分析后重试。"
        )
    return {"path": local_rel, "ref": ref, "kind": kind, "target_id": target_id}


_ASSET_KIND_ALIASES = {
    "character": "char",
    "characters": "char",
    "location": "loc",
    "locations": "loc",
    "prop": "prop",
    "props": "prop",
}


def generate_all_assets(pid: str, kinds: list[str] | None = None,
                        force: bool = False, runtime_snapshot: dict | None = None) -> dict:
    """Start a background job that generates all missing assets in one click.

    kinds: subset of ["char", "char_face", "char_outfit", "loc", "prop"];
    user-facing aliases "character"/"characters", "location"/"locations" and
    "prop"/"props" are also accepted. Defaults to ["char", "loc", "prop"]
    (Zephyr minimum: cast + world).
    """
    if not ig.image_gen_available("image_client"):
        raise ValueError("GPT_IMAGE_* 未配置，请在 .env 填写中转站地址与 key")
    kinds = [_ASSET_KIND_ALIASES.get(k, k) for k in (kinds or ["char", "loc", "prop"])]
    kinds = [k for k in kinds
             if k in ("char", "char_face", "char_outfit", "loc", "prop")]
    if not kinds:
        raise ValueError("no valid asset kinds")
    job_id = "asset_batch_" + secrets.token_hex(6)
    with _ASSET_BATCH_LOCK:
        _ASSET_BATCH_JOBS[job_id] = {
            "job_id": job_id, "pid": pid, "status": "queued",
            "total": 0, "done": 0, "current": "", "message": "",
            "results": [], "error": None, "cancel_requested": False,
        }
    threading.Thread(target=_asset_batch_worker,
                     args=(job_id, pid, kinds, bool(force), runtime_snapshot),
                     daemon=True, name=f"asset-batch-{job_id}").start()
    return {"job_id": job_id}


def asset_batch_status(job_id: str) -> dict:
    with _ASSET_BATCH_LOCK:
        job = _ASSET_BATCH_JOBS.get(job_id)
        return dict(job) if job else {"status": "not_found"}


def cancel_asset_batch(job_id: str) -> None:
    """Ask a running one-click asset batch to stop after the current image."""
    with _ASSET_BATCH_LOCK:
        job = _ASSET_BATCH_JOBS.get(job_id)
        if job:
            job["cancel_requested"] = True


# --------------------------------------------------------------------------
# stage 3: script -> shots (LLM plan + validation)
# --------------------------------------------------------------------------

def _archive_shots(pid: str, shots: list[dict]):
    if not shots:
        return
    stamp = int(time.time() * 1000)
    _write_json(os.path.join(project_dir(pid), f"shots.archive_{stamp}.json"), shots)


def _directed_units(bible: dict, script: dict, raw: dict, cps: float) -> list[dict]:
    char_ids = {c["id"] for c in bible.get("characters", [])}
    directed = {}
    for item in raw.get("directed_beats") or []:
        beat_id = item.get("beat_id")
        if beat_id and beat_id not in directed:
            directed[beat_id] = item

    units = []
    car_infos = {}
    for loc in bible.get("locations", []):
        if _is_car_location(loc):
            roles = _car_role_map(loc)
            state = {}
            if roles["driver"]:
                state[roles["driver"]] = "driver"
            if roles["movable"]:
                state[roles["movable"]] = "rear"
            car_infos[loc["id"]] = {"state": state, "roles": roles}
    for scene in script.get("scenes", []):
        for beat in scene.get("beats", []):
            direction = directed.get(beat["id"], {})
            dialogue = beat.get("dialogue")
            action_s = _action_seconds(beat.get("complexity", "simple"))
            max_speech = _max_shot_seconds() - _edge_padding()
            if beat.get("timing") == "sequential":
                max_speech -= action_s
            parts = split_dialogue_text(dialogue.get("text", ""), max(1.0, max_speech), cps) \
                if dialogue else [None]
            for segment_index, part in enumerate(parts, 1):
                first = segment_index == 1
                line = None
                if dialogue:
                    line = dict(dialogue)
                    line.update({
                        "text": part, "source_line_no": dialogue.get("line_no"),
                        "segment_index": segment_index, "segment_count": len(parts),
                        "continues_from_previous": segment_index > 1,
                        "continues_to_next": segment_index < len(parts),
                    })
                chars = [c for c in direction.get("character_ids", []) if c in char_ids]
                if not chars:
                    chars = [c for c in beat.get("character_ids", []) if c in char_ids]
                if dialogue and dialogue.get("speaker_id") in char_ids:
                    speaker = dialogue["speaker_id"]
                    chars = [speaker] + [c for c in chars if c != speaker]
                props = [p for p in (direction.get("props") or beat.get("props") or [])
                         if isinstance(p, str) and p]
                missing_direction = not bool(direction)
                warnings = ["missing_llm_direction"] if missing_direction else []
                if script.get("legacy_adapted"):
                    warnings.append("legacy_script_source_limited")
                info = car_infos.get(scene.get("location_id"))
                if info:
                    if first:
                        _apply_car_seat(info["state"], info["roles"],
                                        str(direction.get("action_en") or beat.get("action", "")),
                                        set(chars[:3]))
                    seating = {cid: info["state"][cid] for cid in chars[:3]
                               if cid in info["state"]}
                else:
                    seating = {}
                units.append({
                    "scene_id": scene["id"], "location_id": scene.get("location_id"),
                    "beat_id": beat["id"],
                    "shot_group": f"{scene['id']}:{direction.get('shot_group', beat['id'])}",
                    "character_ids": chars[:3],
                    "props": props[:2],
                    "seating": seating,
                    "eyelines": str(direction.get("eyelines") or ""),
                    "director_notes": str(direction.get("director_notes") or ""),
                    "story_en": str(direction.get("story_en") or "") if first else "",
                    "visual_en": str(direction.get("visual_en") or "") if first else "",
                    "psychology_en": str(direction.get("psychology_en") or "") if first else "",
                    "dialogue_direction_en": (str(direction.get("dialogue_direction_en") or "")
                                              if first else ""),
                    "action": beat.get("action", "") if first else "说话者保持上一镜的姿态与口型状态，继续说完这一句话。",
                    "action_en": str(direction.get("action_en") or beat.get("action", "")) if first
                                 else ("The speaker keeps the same position and face angle from the "
                                       "previous segment; the mouth stays open for the continuing "
                                       "syllables while the rest of the body remains still, only "
                                       "the jaw and tongue moving. The line continues without a "
                                       "visible cut in lip motion."),
                    "camera": str(direction.get("camera") or
                                  "medium shot, locked static shot, no push-in, no cuts"),
                    "music_en": str(direction.get("music_en") or ""),
                    "timing": beat.get("timing", "concurrent") if first else "concurrent",
                    "complexity": beat.get("complexity", "simple") if first else "reaction",
                    "dialogue": line,
                    "warnings": warnings,
                })
    return units


@_with_config_cache
def plan_shots(pid: str, speech_cps: float | None = None,
               progress=None) -> dict:
    """Plan every shot for a project: one AI direction pass plus deterministic
    packing, prompt building and audit.

    ``progress(stage, message, done, total)`` is called at each phase boundary
    (and per finished AI chunk) so a durable task can show where the slow AI
    time is going instead of looking frozen on one message for the whole run.
    ``done``/``total`` are omitted for phases with no countable sub-steps.
    """
    def report(stage: str, message: str, done: int | None = None,
               total: int | None = None):
        if progress is not None:
            try:
                progress(stage, message, done, total)
            except Exception:
                pass

    bible, script, meta = _load_bible(pid), _load_script(pid), _load_meta(pid)
    if speech_cps is not None:
        cfg = _drama_config()
        meta["timing"] = {
            "speech_cps": max(float(cfg.get("min_speech_cps", MIN_SPEECH_CPS)),
                              min(float(cfg.get("max_speech_cps", MAX_SPEECH_CPS)),
                                  float(speech_cps)))
        }
    # The whole pass runs against one config snapshot (see _with_config_cache):
    # the per-unit timing helpers stop hitting SQLite, and a settings edit
    # can never be applied to half of an episode.
    cps = _speech_cps(meta)
    beats = sum(len(s.get("beats") or []) for s in script.get("scenes", []))
    report("shot_script", f"已加载剧本：{beats} 个剧情节拍，开始 AI 分镜导演")
    normalize_script(script)
    _ensure_speaker_ids(bible, script)
    _complete_cast_positions(bible, script)
    raw = dllm.generate_shots(
        bible, script,
        progress=lambda done, total, sizes=None: report(
            "shot_directing",
            f"AI 导演进行中：已完成 {done}/{total} 个分块"
            + (f"（节拍 {'+'.join(str(n) for n in sizes)}）" if sizes else ""),
            done, total))
    report("shot_packing", "AI 导演完成，开始排布镜头")
    units = _directed_units(bible, script, raw, cps)
    if not units:
        raise ValueError("script contains no plannable story beats")
    shots = _pack_units(units, cps)
    for s in shots:
        en, refs = build_shot_prompt(bible, s)
        s["prompt"] = en
        s["ref_pictures"] = refs
        s["prompt_zh"] = build_shot_prompt_zh(bible, s)[0]

    source_segments = [u["dialogue"]["text"] for u in units if u.get("dialogue")]
    shot_segments = [l["text"] for s in shots for l in s.get("dialogue", [])]
    if source_segments != shot_segments:
        raise ValueError("dialogue conservation failed while planning shots")

    old = _load_shots(pid)
    _archive_shots(pid, old)
    _scene_states(bible, script, shots)
    _save_bible(pid, bible)
    _write_json(os.path.join(project_dir(pid), "script.json"), script)
    _save_shots(pid, shots)
    meta["stage"] = "shots"
    _save_meta(pid, meta)
    report("shot_audit", f"{len(shots)} 个镜头已生成，正在审计一致性与台词守恒")
    audit = validate_shots(pid)
    return {"shots": shots, "audit": audit}


@_with_config_cache
def validate_shots(pid: str) -> dict:
    """Systematic shot-plan audit: staging facts, seat state machine, reference
    completeness, dialogue conservation, and timing. Returns issues instead of
    letting broken prompts reach the generator."""
    bible, script = _load_bible(pid), _load_script(pid)
    shots = _load_shots(pid)
    _complete_cast_positions(bible, script)
    _save_bible(pid, bible)
    issues = []
    locs = {l["id"]: l for l in bible.get("locations", [])}
    char_names = {c["id"]: c.get("name", c["id"]) for c in bible.get("characters", [])}
    _repair_shot_seating(bible, script, shots)
    _scene_states(bible, script, shots)
    for s in shots:
        sid, loc_id = s.get("id"), s.get("location_id")
        # 1. reference completeness
        if s.get("status") not in ("done",) and not s.get("ref_pictures"):
            issues.append(f"{sid}: 无参考图")
        # 1b. auto-register shadow crowd when the shot text mentions it
        text_hint = f"{s.get('action_en') or ''} {s.get('director_notes') or ''} {s.get('action') or ''} {s.get('story_en') or ''} {s.get('visual_en') or ''} {s.get('psychology_en') or ''} {s.get('dialogue_direction_en') or ''}"
        if "char_shadow" in {c["id"] for c in bible.get("characters", [])} and \
                re.search(r"silhouette|shadow|死侍|黑影", text_hint, re.I):
            cids = list(s.get("character_ids") or [])
            if "char_shadow" not in cids:
                cids.append("char_shadow")
                s["character_ids"] = cids[:3]
        # 3. staging facts
        positions = (locs.get(loc_id) or {}).get("cast_positions") or {}
        for cid in (s.get("character_ids") or []):
            if cid in positions:
                continue
            if cid != "char_shadow":
                issues.append(f"{sid}: 角色 {char_names.get(cid, cid)} 缺少站位事实")
    # 5. dialogue conservation
    src = [b.get("dialogue", {}).get("text") for sc in script.get("scenes", [])
           for b in sc.get("beats", []) if b.get("dialogue")]
    got = [l.get("text") for s in shots for l in (s.get("dialogue") or [])]
    if "".join(str(x) for x in src) != "".join(str(x) for x in got):
        issues.append("台词未守恒")
    # 6. timing
    _stamp_split_reasons(shots)
    summary = shot_plan_summary(shots)
    if summary["overloaded"]:
        issues.append(f"{summary['overloaded']} 镜超载")
    _save_shots(pid, shots)
    return {"ok": not issues, "issues": issues, "summary": summary, "shot_count": len(shots)}


def _scene_states(bible: dict, script: dict, shots: list[dict]) -> bool:
    """Compile a durable scene-state ledger without changing shot visibility.

    `character_ids` describes who the camera sees, not who has magically left
    the room. Keeping these concepts separate turns coverage cuts into bridge
    anchors instead of independent worlds.
    """
    scene_defs = {scene.get("id"): scene for scene in (script.get("scenes") or [])}
    ledgers: dict[str, dict] = {}
    changed = False
    for shot in sorted(shots, key=lambda item: item.get("index", 0)):
        scene_id = shot.get("scene_id")
        scene = scene_defs.get(scene_id) or {}
        key = f"{scene_id}:{shot.get('location_id')}"
        previous = ledgers.get(key)
        initial_people = list(scene.get("character_ids") or shot.get("character_ids") or [])
        before = dict(previous or {
            "present_character_ids": initial_people,
            "present_prop_ids": [], "environment": {},
        })
        visible = list(shot.get("character_ids") or [])
        visible_props = list(shot.get("props") or [])
        after = {
            "present_character_ids": list(dict.fromkeys(
                [*before.get("present_character_ids", []), *visible])),
            "present_prop_ids": list(dict.fromkeys(
                [*before.get("present_prop_ids", []), *visible_props])),
            "environment": dict(before.get("environment") or {}),
        }
        # Explicit entry/exit verbs are the only v1 cause of a physical cast
        # update. Speaker or coverage changes are deliberately not inferred as
        # exits.
        text = " ".join(str(shot.get(field) or "") for field in ("action", "action_en", "director_notes"))
        lower = text.lower()
        for cid in list(after["present_character_ids"]):
            aliases = [cid]
            char = next((item for item in bible.get("characters", []) if item.get("id") == cid), {})
            aliases.append(str(char.get("name") or ""))
            if any(alias and alias.lower() in lower for alias in aliases):
                if re.search(r"\b(leaves?|exits?|walks out)\b|离开|走出|退出", lower):
                    after["present_character_ids"].remove(cid)
        state_before = {
            **before, "visible_character_ids": visible, "visible_prop_ids": visible_props,
            "camera_scale": _camera_scale(shot.get("camera")),
            "shot_group": shot.get("shot_group"),
        }
        state_after = {**after, "visible_character_ids": visible,
                       "visible_prop_ids": visible_props,
                       "camera_scale": _camera_scale(shot.get("camera"))}
        state_before["hash"] = _stable_hash(state_before)
        state_after["hash"] = _stable_hash(state_after)
        if shot.get("scene_state_before") != state_before or shot.get("scene_state_after") != state_after:
            shot["scene_state_before"] = state_before
            shot["scene_state_after"] = state_after
            shot["continuity_group"] = key
            changed = True
        ledgers[key] = after
    return changed


def _manual_complexity(action: str) -> str:
    clauses = len([p for p in re.split(r"[，,；;。.!！？?]+", str(action or "")) if p.strip()])
    if clauses >= 5:
        return "complex"
    if clauses >= 3:
        return "movement"
    return "simple"


def _existing_shot_units(shot: dict, cps: float) -> list[dict]:
    lines = shot.get("dialogue") or [None]
    units = []
    max_speech = _max_shot_seconds() - _edge_padding()
    for line_index, source_line in enumerate(lines):
        dialogue = dict(source_line) if isinstance(source_line, dict) else None
        complexity = _manual_complexity(shot.get("action", "")) if line_index == 0 else "reaction"
        parts = split_dialogue_text(dialogue.get("text", ""), max_speech, cps) if dialogue else [None]
        for segment_index, part in enumerate(parts, 1):
            first = line_index == 0 and segment_index == 1
            line = None
            if dialogue:
                line = dict(dialogue)
                line.update({
                    "text": part, "source_line_no": dialogue.get("source_line_no",
                                                                  dialogue.get("line_no")),
                    "segment_index": segment_index,
                    "segment_count": len(parts),
                    "continues_from_previous": segment_index > 1,
                    "continues_to_next": segment_index < len(parts),
                })
            units.append({
                "scene_id": shot.get("scene_id"), "location_id": shot.get("location_id"),
                "beat_id": (shot.get("beat_ids") or [shot.get("id")])[0],
                "shot_group": shot.get("id"),
                "character_ids": shot.get("character_ids", []),
                "props": shot.get("props", []),
                "seating": shot.get("seating", ""),
                "eyelines": shot.get("eyelines", "") if first else "",
                "director_notes": shot.get("director_notes", "") if first else "",
                "story_en": shot.get("story_en", "") if first else "",
                "visual_en": shot.get("visual_en", "") if first else "",
                "psychology_en": shot.get("psychology_en", "") if first else "",
                "dialogue_direction_en": shot.get("dialogue_direction_en", "") if first else "",
                "action": shot.get("action", "") if first else "说话者保持连续状态，继续当前对白。",
                "action_en": shot.get("action_en", "") if first else
                             ("The speaker keeps the same position and face angle from the previous "
                              "segment; the mouth stays open for the continuing syllables while the "
                              "rest of the body remains still, only the jaw and tongue moving. The "
                              "line continues without a visible cut in lip motion."),
                "camera": shot.get("camera", "medium shot, locked static shot, no cuts"),
                "music_en": shot.get("music_en", ""),
                "timing": "sequential" if first and not dialogue else "concurrent",
                "complexity": complexity if first else "reaction",
                "dialogue": line, "warnings": ["legacy_timing_repaired"],
            })
    return units


def _next_shot_number(shots: list[dict]) -> int:
    nums = [int(m.group(1)) for s in shots
            if (m := re.fullmatch(r"shot_(\d+)", str(s.get("id", ""))))]
    return max(nums or [0]) + 1


def _repair_existing_shot(shot: dict, cps: float, next_number: int,
                          requested_duration: float | None = None) -> tuple[list[dict], int]:
    groups = _pack_units(_existing_shot_units(shot, cps), cps)
    replacements = []
    for i, planned in enumerate(groups):
        if i == 0:
            planned["id"] = shot["id"]
            if requested_duration is not None:
                desired = min(_max_shot_seconds(),
                              max(float(planned["duration"]), _round_half_up(requested_duration)))
                planned["duration"] = desired
                planned["effective_duration"] = round(_effective_duration(desired), 3)
                planned["capacity"]["allocated"] = desired
                planned["capacity"]["remaining"] = round(
                    desired - float(planned["capacity"]["required"]), 3)
        else:
            planned["id"] = f"shot_{next_number:03d}"
            next_number += 1
        replacements.append(planned)
    return replacements, next_number


def edit_shot(pid: str, shot_id: str, patch: dict) -> dict:
    shots, meta = _load_shots(pid), _load_meta(pid)
    pos = next((i for i, s in enumerate(shots) if s["id"] == shot_id), None)
    if pos is None:
        raise ValueError("unknown shot")
    edited = dict(shots[pos])
    structural = False
    for key in ("action", "action_en", "camera", "duration", "dialogue", "character_ids",
                "props", "director_notes", "eyelines", "seating", "keyframes",
                "story_en", "visual_en", "psychology_en", "dialogue_direction_en"):
        if key in patch:
            edited[key] = patch[key]
            structural = True
    if structural:
        # structural edits invalidate a user-locked prompt: let the deterministic
        # builder (or a fresh 保存并重新生成) pick up the new fields
        edited["prompt_locked"] = False
        edited.pop("auto_prompt", None)
        edited.pop("auto_prompt_zh", None)
        edited.pop("auto_prompt_hash", None)
        edited.pop("auto_prompt_engine", None)
        if edited.get("anchor_keyframe"):
            edited["anchor_keyframe"] = {
                **edited["anchor_keyframe"], "status": "stale", "confirmed": False,
            }
    for kf in edited.get("keyframes") or []:          # keyframes must stay inside the project
        if kf:
            safe_project_path(pid, kf)
    requested = max(_min_shot_seconds(),
                    min(_max_shot_seconds(),
                        float(edited.get("duration", _min_shot_seconds()))))
    kept_keyframes = list(edited.get("keyframes") or [])
    replacements, _ = _repair_existing_shot(edited, _speech_cps(meta),
                                             _next_shot_number(shots), requested)
    if kept_keyframes:
        # _repair_existing_shot rebuilds the record from packed script units, and
        # that template starts from "keyframes": []. Without this, editing the
        # action or duration of a shot silently discarded every reference frame
        # the user had attached. If the shot had to be re-split, the frames stay
        # with the first replacement — the one that keeps the original id.
        replacements[0]["keyframes"] = kept_keyframes
    shots[pos:pos + 1] = replacements
    for i, shot in enumerate(shots):
        shot["index"] = i
    _stamp_split_reasons(shots)
    _save_shots(pid, shots)
    return {"shot": shots[pos], "shots": shots, "summary": shot_plan_summary(shots),
            "repair": {"changed": len(replacements) != 1 or
                                   float(shots[pos]["duration"]) != float(requested),
                       "replacement_count": len(replacements)}}


def _local_asset_present(pid: str, entry: dict, target_id: str) -> bool:
    local = (entry.get("asset") or {}).get("local")
    if local:
        try:
            return os.path.isfile(safe_project_path(pid, local))
        except ValueError:
            return False
    return os.path.isfile(os.path.join(project_dir(pid), "assets", f"{target_id}.png"))


def _character_requires_visual_asset(character: dict) -> bool:
    """Return whether a Bible character needs a generated visual reference.

    A screenplay may contain off-screen voices (radio dispatch, narration,
    intercom, etc.). They remain valid speakers in the script, but asking the
    image provider for a character sheet for them is both wasteful and
    misleading.
    """
    if character.get("visual_required") is False or character.get("voice_only") is True:
        return False
    fields = [
        character.get("appearance"), character.get("visual_role"),
        character.get("role"), character.get("notes"),
        " ".join(str(alias) for alias in (character.get("aliases") or [])),
    ]
    marker = " ".join(str(value or "") for value in fields).strip().lower()
    return not bool(re.search(
        r"voice\s*[-_]?(?:only|over)|no\s+visual|audio\s*[-_]?only|"
        r"仅声音|只有声音|无视觉|画外音|旁白|对讲机声音|不出镜",
        marker,
        flags=re.IGNORECASE,
    ))


def _asset_preflight(bible: dict, shots: list[dict], shot_ids: list[str] | None = None,
                     pid: str | None = None, strict: bool = False) -> tuple[list[str], list[str]]:
    """Check that every shot about to render has its identity/world assets ready.

    Missing character/prop images are hard blockers (they are the direct cause of
    character/prop confusion). Missing location images are warnings: a text
    description can still hold the scene, but an image locks layout and lighting.
    """
    chars = {c["id"]: c for c in bible.get("characters", [])}
    props = {p["id"]: p for p in bible.get("props", [])}
    locs = {l["id"]: l for l in bible.get("locations", [])}
    wanted = set(shot_ids) if shot_ids else None
    blockers, warnings = [], []
    for s in shots:
        if wanted and s["id"] not in wanted:
            continue
        if not wanted and s.get("status") == "done":
            continue
        for cid in (s.get("character_ids") or []):
            ch = chars.get(cid)
            if ch and not _character_requires_visual_asset(ch):
                continue
            if ch and not (ch.get("asset") or {}).get("file"):
                blockers.append(f"{s['id']}: 角色 {ch.get('name', cid)} 缺少人物参考图")
            elif ch and strict and not _asset_ready_for_contract(ch):
                blockers.append(f"{s['id']}: 角色 {ch.get('name', cid)} 的参考图已失效或未通过视觉质检")
            elif ch and pid and not _local_asset_present(pid, ch, cid):
                blockers.append(f"{s['id']}: 角色 {ch.get('name', cid)} 的本地参考图缺失，请重新上传或生成")
        for prop_id in (s.get("props") or []):
            prop = props.get(prop_id)
            if prop and not (prop.get("asset") or {}).get("file"):
                blockers.append(f"{s['id']}: 道具 {prop.get('name', prop_id)} 缺少参考图")
            elif prop and strict and not _asset_ready_for_contract(prop):
                blockers.append(f"{s['id']}: 道具 {prop.get('name', prop_id)} 的参考图已失效或未通过视觉质检")
            elif prop and pid and not _local_asset_present(pid, prop, prop_id):
                blockers.append(f"{s['id']}: 道具 {prop.get('name', prop_id)} 的本地参考图缺失，请重新上传或生成")
        loc = locs.get(s.get("location_id"))
        if loc and not (loc.get("asset") or {}).get("file"):
            warnings.append(f"{s['id']}: 场景 {loc.get('name', s.get('location_id'))} 缺少场景图")
        elif loc and strict and not _asset_ready_for_contract(loc):
            blockers.append(f"{s['id']}: 场景 {loc.get('name', s.get('location_id'))} 已失效或未通过空场景质检")
    return list(dict.fromkeys(blockers)), list(dict.fromkeys(warnings))


@_with_config_cache
def preflight_shots(pid: str, shot_ids: list[str] | None = None,
                    quality: str = "final") -> dict:
    shots, meta = _load_shots(pid), _load_meta(pid)
    cps, changed, out = _speech_cps(meta), False, []
    next_number = _next_shot_number(shots)
    bible = _load_bible(pid)
    script = _load_script(pid)
    contracts_changed = _ensure_bible_contracts(bible)
    if bible and script:
        _complete_cast_positions(bible, script)
        _save_bible(pid, bible)
    seating_changed = _repair_shot_seating(bible, script, shots) if bible and script else False
    state_changed = _scene_states(bible, script, shots) if bible and script else False
    for shot in shots:
        capacity = shot.get("capacity") or {}
        if not capacity or capacity.get("status") == "over" or \
                float(capacity.get("required", 0)) > float(shot.get("duration", 0)):
            repaired, next_number = _repair_existing_shot(shot, cps, next_number)
            out.extend(repaired)
            changed = True
        else:
            out.append(shot)
    for i, shot in enumerate(out):
        shot["index"] = i
    _stamp_split_reasons(out)
    if bible and script:
        state_changed = _scene_states(bible, script, out) or state_changed
    if any((s.get("capacity") or {}).get("status") != "safe" for s in out):
        raise ValueError("shot timing preflight found content that cannot fit safely")
    strict = quality == "final" and _strict_final_consistency()
    if strict and not pe.vision_available("drama_visual_qa"):
        raise ValueError("最终版一致性质检模型未配置：请在 AI API 中为 drama_visual_qa 选择支持图片输入的模型")
    blockers, warnings = _asset_preflight(bible, out, shot_ids, pid, strict=strict)
    if blockers:
        raise ValueError("资产未就绪，已阻止生成：\n" + "\n".join(blockers))
    if changed:
        _archive_shots(pid, shots)
    if changed or seating_changed or state_changed:
        _save_shots(pid, out)
    if contracts_changed:
        _save_bible(pid, bible)
    return {"changed": changed, "shots": out, "summary": shot_plan_summary(out),
            "asset_warnings": warnings}


def consistency_audit(pid: str, apply: bool = True) -> dict:
    """Audit all durable visual dependencies and optionally mark stale outputs."""
    bible, script, shots = _load_bible(pid), _load_script(pid), _load_shots(pid)
    bible_changed = _ensure_bible_contracts(bible)
    state_changed = _scene_states(bible, script, shots) if bible and script else False
    entities = []
    by_kind = (("characters", "character"), ("locations", "location"), ("props", "prop"))
    for group, kind in by_kind:
        for entry in bible.get(group, []) or []:
            ready = _asset_ready_for_contract(entry)
            entities.append({"kind": kind, "id": entry.get("id"), "ready": ready,
                             "spec_hash": (entry.get("_consistency") or {}).get("spec_hash"),
                             "qa": (entry.get("asset") or {}).get("qa")})
    chars = {item.get("id"): item for item in bible.get("characters", [])}
    locs = {item.get("id"): item for item in bible.get("locations", [])}
    props = {item.get("id"): item for item in bible.get("props", [])}
    stale_shots = []
    for shot in shots:
        dependency_hashes = {
            "bible": (bible.get("consistency") or {}).get("contract_hash"),
            "characters": {cid: (chars.get(cid, {}).get("_consistency") or {}).get("spec_hash")
                           for cid in (shot.get("character_ids") or [])},
            "location": (locs.get(shot.get("location_id"), {}).get("_consistency") or {}).get("spec_hash"),
            "props": {prop_id: (props.get(prop_id, {}).get("_consistency") or {}).get("spec_hash")
                      for prop_id in (shot.get("props") or [])},
            "scene_state": (shot.get("scene_state_before") or {}).get("hash"),
        }
        refs_ready = all(_asset_ready_for_contract(chars[cid]) for cid in (shot.get("character_ids") or [])
                         if cid in chars and _character_requires_visual_asset(chars[cid])) and \
            all(_asset_ready_for_contract(props[prop_id]) for prop_id in (shot.get("props") or []) if prop_id in props) and \
            (not shot.get("location_id") or (shot.get("location_id") in locs and
             _asset_ready_for_contract(locs[shot["location_id"]])))
        changed_dependency = shot.get("dependency_hashes") not in (None, dependency_hashes)
        if apply:
            shot["dependency_hashes"] = dependency_hashes
        if not refs_ready or changed_dependency:
            stale_shots.append(shot.get("id"))
            if apply and shot.get("status") == "done":
                shot["status"] = "stale"
                shot["error"] = "Production Bible 或视觉资产已变化，需自动重建"
                shot["output_video"] = None
                shot["last_frame"] = None
                shot["first_frame_ref"] = None
                shot["request_snapshot"] = None
                if shot.get("anchor_keyframe"):
                    shot["anchor_keyframe"] = {**shot["anchor_keyframe"],
                                                "status": "stale", "confirmed": False}
    stale_assets = [item for item in entities if not item["ready"]]
    if apply and (bible_changed or state_changed):
        _save_bible(pid, bible)
    if apply and (state_changed or stale_shots):
        _save_shots(pid, shots)
    return {"schema_version": CONSISTENCY_SCHEMA_VERSION,
            "bible_revision": (bible.get("consistency") or {}).get("revision"),
            "assets": entities, "stale_assets": stale_assets,
            "stale_shot_ids": stale_shots, "ok": not stale_assets and not stale_shots}


def reset_shots(pid: str, shot_ids: list[str] | None = None) -> dict:
    """Mark shots pending again so the runner regenerates them with the current
    prompt builder. Old last-frame files are kept on disk as continuity anchors
    (the runner now uses them even while the previous shot is pending)."""
    shots = _load_shots(pid)
    wanted = set(shot_ids or [])
    changed = 0
    for s in shots:
        if wanted and s["id"] not in wanted:
            continue
        s["status"] = "pending"
        s["error"] = None
        s["prompt_id"] = None
        s["output_video"] = None
        s["attempts"] = 0
        s["last_frame"] = None
        s["first_frame_ref"] = None
        s["request_snapshot"] = None
        s["ref_pictures"] = []
        # A manual reset starts a fresh correction cycle; the audit trail keeps
        # qa_patch_history / video_candidates for debugging.
        s["qa_prompt_patch"] = None
        if s.get("anchor_keyframe"):
            s["anchor_keyframe"] = {**s["anchor_keyframe"], "status": "stale", "confirmed": False}
        changed += 1
    if changed:
        _save_shots(pid, shots)
    return {"reset": changed, "shots": shots, "summary": shot_plan_summary(shots)}


def rerun_shot(pid: str, shot_id: str) -> str:
    """Reset one shot and regenerate it with the current deterministic prompt
    builder. Clears a user-locked prompt so a re-planned shot is rebuilt from the
    latest bible instead of reusing a stale generated prompt."""
    shots = _load_shots(pid)
    shot = next((s for s in shots if s["id"] == shot_id), None)
    if shot is None:
        raise ValueError("unknown shot")
    shot["status"] = "pending"
    shot["error"] = None
    shot["prompt_id"] = None
    shot["output_video"] = None
    shot["attempts"] = 0
    shot["prompt_locked"] = False
    _save_shots(pid, shots)
    return RUNNER.start(pid, [shot_id])


# --------------------------------------------------------------------------
# per-shot prompt editing: Chinese director prompt -> English Ref2VA prompt
# --------------------------------------------------------------------------

_ZH_BRIEF_SYSTEM = """You are a Chinese storyboard director. Convert a shot's English Ref2VA
prompt into a Chinese director prompt (中文导演稿) that a human can read and edit.

Output ONLY the Chinese director prompt, with these labelled sections in this order:
【风格·锁定】  (keep the style header in its original English, verbatim)
【场景/调色·锁定】  (keep the location grade/lens line in its original English, verbatim)
【故事情节】
【构图锚点】
【画面构成】
【动作】
【机位】
【心理/内在动作】
【导演注记】
【台词演绎】
【道具】
【台词】
【音景】
【音乐】
【参考图】

Hard rules:
- The two 锁定 sections must keep the original English verbatim, because they are the
  series-consistency anchors.
- 故事情节 must state the beat's plot event and its consequence, not a plot synopsis.
- 画面构成 must fix composition, screen positions, negative space, light direction,
  color temperature, lens behavior and practical light sources, consistent with the
  location grade and cast_positions.
- 心理/内在动作 must be written as GOAL / OBSTACLE / TACTIC per character, visible
  through the body; no emotion labels like 悲伤、愤怒、恐惧.
- 台词演绎 must describe the physical delivery of the line: breath, mouth, gesture,
  eye-work, and every silent listener's reaction; dialogue text itself goes in 【台词】.
- Dialogue must be kept verbatim in Chinese, with the speaker name and (Sx) id, e.g.
  「楚子航(S1)：那么大的雨，谁在外面？」
- Keep every reference label exactly as given (<Subject N>, <Picture N>, <Video k>, <Audio j>).
- The Chinese content must cover everything a shot needs: plot, composition, blocking,
  action, psychology, camera, sound, music, and the exact points where referenced content
  appears. No vague placeholders anywhere.
- No meta commentary, no extra sections, no markdown fences.
"""


_ZH_IMPROVE_SYSTEM = """You are a Chinese storyboard director for a reference-conditioned
video model. Improve the Chinese director prompt (中文导演稿) below according to the user's
instruction, using field-tested cinematic techniques:
- Physics through bodies, not captions: write what force does to a body (mass, momentum,
  recoil, consequence) instead of "the mech punches the monster".
- Personality language drives the action register.
- Scale and reveal: establish identity first, capability second; big objects first, occupant later.
- Hard choreography: only 2-4 anchor states; let the model invent the in-between motion.
- Negative space + explicit exclusions (no text, no logos, no extra characters).
- Cross-shot consistency: same scene = same light direction, color temperature, lens, and
  cast positions; screen direction and prop placement carry over from the previous shot.
- Plot and psychology must be explicit: every shot states the plot event it advances, and
  every visible character's inner action is written as a visible GOAL / OBSTACLE / TACTIC —
  never an emotion label.
- Dialogue delivery must be choreographed: who speaks, when the breath is taken, how the
  mouth articulates, which gesture lands with the key word, what the eyes do, and what
  silent listeners do.
- Remove every vague phrase; replace with exact second-marked, body-specific, screen-side
  specific direction. If a section is missing or too thin, expand it to the level of the
  other sections instead of leaving it ambiguous.
- Keep the `## 风格` and `## 场景 / 调色` sections verbatim; keep dialogue verbatim;
  keep all reference labels (<Picture N>, <Subject N>) and the Markdown structure.
Output ONLY the improved Chinese Markdown director prompt with the same section structure.
No commentary, no markdown fences."""


def _shot_ref_labels(bible: dict, shot: dict, ref_pictures: list[dict] | None = None) -> list[str]:
    """Human-readable reference labels for a shot: <Picture N>: 人物·楚子航 / 道具·迈巴赫 / …"""
    chars = {c["id"]: c.get("name", c["id"]) for c in bible.get("characters", [])}
    props = {p["id"]: p.get("name", p["id"]) for p in bible.get("props", [])}
    locs = {l["id"]: l.get("name", l["id"]) for l in bible.get("locations", [])}
    refs = ref_pictures or shot.get("ref_pictures") or []
    out = []
    for r in sorted(refs, key=lambda x: x.get("picture_idx", 0)):
        role = r.get("role", "")
        idx = r.get("picture_idx", 0)
        if role.startswith("character:"):
            label = f"人物·{chars.get(role.split(':', 1)[1], role)}"
        elif role.startswith("prop:"):
            label = f"道具·{props.get(role.split(':', 1)[1], role)}"
        elif role.startswith("location:"):
            label = f"场景·{locs.get(role.split(':', 1)[1], role)}"
        elif role == "continuity":
            label = "连续性·上一镜尾帧"
        elif role == "anchor":
            label = "关键帧锚点"
        else:
            label = role
        out.append(f"<Picture {idx}>: {label}")
    return out


def _shot_zh_context(bible: dict, shot: dict) -> str:
    """Structured context handed to the LLM when editing a shot prompt."""
    loc = next((l for l in bible.get("locations", [])
                if l["id"] == shot.get("location_id")), {})
    props = {p["id"]: p.get("name", p["id"]) for p in bible.get("props", [])}
    prop_names = "、".join(props.get(p, p) for p in (shot.get("props") or []))
    dialogue = []
    for line in shot.get("dialogue", []):
        sp = line.get("speaker_id")
        ch = next((c for c in bible.get("characters", []) if c["id"] == sp), {})
        sid = (bible.get("speaker_ids") or {}).get(sp, "S?")
        dialogue.append(f"{ch.get('name', sp)}({sid})：{line.get('text', '')}")
    refs = _shot_ref_labels(bible, shot)
    return "\n".join([
        f"镜头：{shot.get('id')}（约 {shot.get('effective_duration') or shot.get('duration')} 秒）",
        f"场景：{loc.get('name', shot.get('location_id'))}",
        f"故事情节：{shot.get('story_en', '') or '（未指定）'}",
        f"画面构成：{shot.get('visual_en', '') or '（未指定）'}",
        f"动作（中文）：{shot.get('action', '')}",
        f"动作（英文入稿）：{shot.get('action_en', '')}",
        f"机位：{shot.get('camera', '')}",
        f"视线/眼神（eyelines）：{shot.get('eyelines', '') or '（未指定）'}",
        f"导演注记：{shot.get('director_notes', '')}",
        f"心理/内在动作：{shot.get('psychology_en', '') or '（未指定）'}",
        f"台词演绎：{shot.get('dialogue_direction_en', '') or '（未指定）'}",
        f"道具：{prop_names or '无'}",
        f"台词：{'；'.join(dialogue) if dialogue else '（本镜无台词）'}",
        f"参考图：{'；'.join(refs) if refs else '无'}",
    ])


def _call_llm_text(system: str, user: str) -> str:
    """Direct LLM text call using the configured shot-editing model."""
    operation_key = "zh_shot_improve"
    if not ai_config.get(operation_key).get("use_llm", True):
        raise RuntimeError("单镜中文导演稿 AI 调整已在 AI 操作配置中关闭")
    if not dllm.pe.llm_available(operation_key):
        raise RuntimeError("LLM 未配置，无法调整提示词")
    return dllm.pe._clean_llm_output(
        dllm.pe._call_llm(system, user, operation_key=operation_key))


def _zh_improve_system() -> str:
    try:
        import studio_store

        return studio_store.skill_system_prompt("zh_shot_improve", _ZH_IMPROVE_SYSTEM)
    except Exception:
        return _ZH_IMPROVE_SYSTEM


def generate_shot_prompt_zh(pid: str, shot_id: str, instruction: str = "") -> dict:
    """Generate (or regenerate) the Chinese director prompt for one shot.

    Uses the deterministic Chinese builder so the storyboard always has a
    complete, readable Chinese prompt without an extra slow LLM round trip."""
    shots = _load_shots(pid)
    shot = next((s for s in shots if s["id"] == shot_id), None)
    if shot is None:
        raise ValueError("unknown shot")
    bible = _load_bible(pid)
    zh, ref_pictures = build_shot_prompt_zh(bible, shot)
    if (instruction or "").strip():
        zh = _call_llm_text(
            _zh_improve_system(),
            f"用户调整方向：{instruction.strip()}\n\n当前中文导演稿：\n\"\"\"\n{zh}\n\"\"\"")
    shot["prompt_zh"] = zh
    shot["prompt"] = zh
    shot["ref_pictures"] = ref_pictures
    _save_shots(pid, shots)
    return {"shot_id": shot_id, "prompt_zh": zh}


def adjust_shot_prompt(pid: str, shot_id: str, instruction: str) -> dict:
    """Apply one conversational AI revision and persist the visible dialogue."""
    instruction = (instruction or "").strip()
    if not instruction:
        raise ValueError("请告诉 AI 这个镜头需要怎样修改")
    shots = _load_shots(pid)
    shot = next((s for s in shots if s["id"] == shot_id), None)
    if shot is None:
        raise ValueError("镜头不存在")
    bible = _load_bible(pid)
    current = (shot.get("prompt_zh") or "").strip()
    if not current:
        current, refs = build_shot_prompt_zh(bible, shot)
        shot["ref_pictures"] = refs
    user_message = (
        f"用户调整方向：{instruction}\n\n"
        f"当前中文导演稿：\n\"\"\"\n{current}\n\"\"\""
    )
    revised = _call_llm_text(_zh_improve_system(), user_message)
    shot["prompt_zh"] = revised
    conversation = shot.setdefault("prompt_conversation", [])
    conversation.extend([
        {"role": "user", "content": instruction, "created_at": time.time()},
        {"role": "assistant", "content": revised, "created_at": time.time()},
    ])
    shot["prompt_conversation"] = conversation[-30:]
    _save_shots(pid, shots)
    return {
        "shot_id": shot_id, "prompt_zh": revised,
        "conversation": shot["prompt_conversation"],
    }


_AI_ADJUST_JOBS: dict = {}
_AI_ADJUST_LOCK = threading.Lock()


def _ai_adjust_worker(job_id: str, pid: str, shot_id: str, instruction: str,
                      user_id: int | None = None):
    def _set(status: str, message: str, **extra):
        with _AI_ADJUST_LOCK:
            job = _AI_ADJUST_JOBS[job_id]
            job.update(status=status, message=message, **extra)

    ctx_token = None
    try:
        try:
            import studio_store

            ctx_token = studio_store.set_current_user_id(user_id)
        except Exception:
            pass
        _set("preparing", "正在准备镜头数据…")
        shots = _load_shots(pid)
        shot = next((s for s in shots if s["id"] == shot_id), None)
        if shot is None:
            raise ValueError("unknown shot")
        bible = _load_bible(pid)

        if not shot.get("prompt_zh"):
            _set("llm", "正在生成中文导演稿…")
            zh, refs = build_shot_prompt_zh(bible, shot)
            shot["prompt_zh"] = zh
            shot["prompt"] = zh
            shot["ref_pictures"] = refs
            if (instruction or "").strip():
                _set("llm", "正在按你的方向调整…")
                zh = _call_llm_text(
                    _zh_improve_system(),
                    f"用户调整方向：{instruction.strip()}\n\n当前中文导演稿：\n\"\"\"\n{zh}\n\"\"\"")
                shot["prompt_zh"] = zh
        else:
            _set("llm", "正在按你的方向调整…")
            user = (f"用户调整方向：{instruction.strip() or '（无具体方向，按电影技法整体强化）'}\n\n"
                    f"当前中文导演稿：\n\"\"\"\n{shot.get('prompt_zh', '')}\n\"\"\"")
            shot["prompt_zh"] = _call_llm_text(_zh_improve_system(), user)

        _set("saving", "正在保存…")
        _save_shots(pid, shots)
        _set("done", "已完成", prompt_zh=shot["prompt_zh"])
    except Exception as e:  # noqa: BLE001
        _set("error", f"出错了：{e}", error=str(e))
    finally:
        if ctx_token is not None:
            try:
                import studio_store

                studio_store.reset_current_user(ctx_token)
            except Exception:
                pass


def ai_adjust_shot_prompt_start(pid: str, shot_id: str, instruction: str = "",
                                user_id: int | None = None) -> dict:
    """Start an asynchronous AI-adjust job and return its job_id for polling."""
    job_id = "ai_adj_" + secrets.token_hex(6)
    with _AI_ADJUST_LOCK:
        _AI_ADJUST_JOBS[job_id] = {"job_id": job_id, "status": "queued",
                                   "message": "已排队", "prompt_zh": None,
                                   "error": None}
    threading.Thread(target=_ai_adjust_worker,
                     args=(job_id, pid, shot_id, instruction, user_id),
                     daemon=True, name=f"ai-adj-{job_id}").start()
    return {"job_id": job_id, "status": "queued"}


def ai_adjust_shot_prompt_status(job_id: str) -> dict:
    with _AI_ADJUST_LOCK:
        job = _AI_ADJUST_JOBS.get(job_id)
        return dict(job) if job else {"status": "not_found"}


def regenerate_shot_prompt(pid: str, shot_id: str, prompt_zh: str = "",
                           start: bool = True) -> dict:
    """Save an edited Chinese prompt, convert it for the shot's actual mode,
    mark the shot pending, and start the runner for this shot only."""
    shots = _load_shots(pid)
    shot = next((s for s in shots if s["id"] == shot_id), None)
    if shot is None:
        raise ValueError("unknown shot")
    bible = _load_bible(pid)
    zh = (prompt_zh or "").strip()
    if not zh:
        if not shot.get("prompt_zh"):
            generate_shot_prompt_zh(pid, shot_id)
            shot = next(s for s in _load_shots(pid) if s["id"] == shot_id)
        zh = shot.get("prompt_zh", "")

    # The UI sends the currently displayed Chinese prompt for both an explicit
    # user edit and a plain "regenerate" click.  Legacy projects have a short
    # deterministic prompt in that field, so treating an unchanged value as a
    # confirmed lock would bypass the default quality pass forever.  Only keep
    # the locked/translated path when the text was actually edited or an AI
    # conversation exists; an unchanged legacy draft goes through the same
    # quality pipeline as normal generation.
    previous_zh = (shot.get("prompt_zh") or "").strip()
    same_as_current = bool(previous_zh) and zh == previous_zh
    has_prompt_revision = any(
        isinstance(message, dict) and message.get("role") in {"user", "assistant"}
        for message in (shot.get("prompt_conversation") or [])
    )
    use_default_quality = same_as_current and not has_prompt_revision

    shot["prompt_zh"] = zh

    ref_pictures = shot.get("ref_pictures") or []
    if not shot.get("ref_pictures"):
        _, refs = build_shot_prompt(bible, shot)
        shot["ref_pictures"] = refs
        ref_pictures = refs
    ctx = _shot_zh_context(bible, shot)
    generation_mode = str(shot.get("generation_mode") or "")
    locked_mode = "i2v" if (
        generation_mode.startswith("i2v") or shot.get("first_frame_ref") or
        shot.get("split_reason") == "duration_limit"
    ) else "r2v"
    refs = (["<Picture 1>: 本镜实际首帧，0.00 秒构图与身份锁定"]
            if locked_mode == "i2v" else _shot_ref_labels(bible, shot))
    duration = float(shot.get("effective_duration") or shot.get("duration", 5))
    if use_default_quality:
        if locked_mode == "i2v":
            draft = build_shot_prompt_i2v(bible, shot)
            draft_zh = build_shot_prompt_zh_i2v(bible, shot)
        else:
            draft, ref_pictures = build_shot_prompt(bible, shot)
            draft_zh, _ = build_shot_prompt_zh(bible, shot)
        shot.pop("prompt_locked", None)
        shot.pop("locked_prompt_mode", None)
        shot.pop("confirmed_prompt_zh", None)
        shot["prompt"] = _enhance_default_shot_prompt(
            pid, bible, shot, draft, locked_mode, ref_pictures, draft_zh)
        shot["prompt_zh"] = shot.get("auto_prompt_zh") or draft_zh
    else:
        user = (
            f"Requested video duration: {duration} seconds.\n"
            "Fixed reference labels (connection order):\n"
            + ("\n".join(f"- {r}" for r in refs) if refs else "- (none)\n")
            + "\n\nChinese director prompt (translate descriptive parts into English; "
              "keep dialogue, lyrics and visible text in the original language):\n\"\"\"\n"
            + zh + "\n\"\"\"\n\n"
            + "Structured shot data (for reference only):\n" + ctx
        )
        shot["prompt"] = _call_llm_text(dllm.pe._system_for_mode(locked_mode), user)
        shot["prompt_locked"] = True          # runner must not overwrite with the deterministic builder
        shot["locked_prompt_mode"] = locked_mode
        shot["confirmed_prompt_zh"] = zh
    if shot.get("request_snapshot"):
        history = shot.setdefault("request_history", [])
        history.append(shot["request_snapshot"])
        shot["request_history"] = history[-10:]
    shot["request_snapshot"] = None
    shot["status"] = "pending"
    shot["error"] = None
    shot["prompt_id"] = None
    shot["output_video"] = None
    shot["attempts"] = 0
    shot.setdefault("prompt_conversation", []).append({
        "role": "system", "content": "已确认当前提示词，准备重新生成该镜头",
        "created_at": time.time(),
    })
    _save_shots(pid, shots)
    status = RUNNER.start(pid, [shot_id]) if start else "prepared"
    return {"shot_id": shot_id, "status": status, "prompt": shot["prompt"], "prompt_zh": zh}


def invalidate_downstream_continuity(pid: str, source_shot_ids: list[str]) -> list[str]:
    """Invalidate completed downstream shots whose first frame came from a regenerated shot.

    A regenerated upstream clip changes its extracted last frame.  Any later
    shot that was built from that frame must be rendered again; otherwise its
    saved request still points at the old ComfyUI input image.
    """
    source_ids = set(source_shot_ids or [])
    if not source_ids:
        return []
    shots = sorted(_load_shots(pid), key=lambda item: item.get("index", 0))
    invalidated: set[str] = set()
    for shot in shots:
        if shot.get("id") in source_ids:
            invalidated.add(shot["id"])
            continue
        if not invalidated or shot.get("status") != "done":
            continue
        first_ref = str(shot.get("first_frame_ref") or "")
        references = shot.get("ref_pictures") or []
        anchor_refs = (shot.get("anchor_keyframe") or {}).get("references") or []
        depends = any(
            source_id in first_ref or source_id in str(ref.get("file") or "")
            for source_id in invalidated for ref in (references + anchor_refs)
        ) or any(source_id in first_ref for source_id in invalidated)
        if not depends:
            continue
        shot["status"] = "stale"
        shot["error"] = "上游镜头已重新生成，连续性首帧已失效，请重新生成本镜头"
        shot["prompt_id"] = None
        shot["output_video"] = None
        shot["last_frame"] = None
        shot["first_frame_ref"] = None
        shot["ref_pictures"] = []
        shot["request_snapshot"] = None
        shot["attempts"] = 0
        if shot.get("anchor_keyframe"):
            shot["anchor_keyframe"] = {
                **shot["anchor_keyframe"], "status": "stale", "confirmed": False,
            }
        invalidated.add(shot["id"])
    if invalidated - source_ids:
        _save_shots(pid, shots)
    return sorted(invalidated - source_ids,
                  key=lambda shot_id: next(
                      item.get("index", 0) for item in shots if item.get("id") == shot_id))


# --------------------------------------------------------------------------
# deterministic shot prompt builder (the consistency core)
# --------------------------------------------------------------------------

_BLOCKING_TEMPLATES = {
    "loc_car": ("Blocking anchors (locked for the whole shot): the Maybach cabin is a fixed space — "
                "driver's seat on the left, passenger positions on the right, windshield ahead, "
                "rain-streaked windows all around. Every character in frame stays in their seat "
                "position at a fixed height and fixed distance to the camera; nobody slides, "
                "floats, grows, shrinks, swaps sides, or moves through the dashboard. The shadow "
                "crowd stays outside the rain-streaked glass, pressing against the windows, never "
                "inside the cabin. The camera side and subject scale stay fixed; left/right are "
                "never mirrored."),
    "loc_elevated_road": ("Blocking anchors (locked for the whole shot): the Maybach remains on the "
                          "wet asphalt between the guardrails; every character in frame stays in "
                          "place at a fixed height and fixed distance to the camera — people inside "
                          "stay at the wheel or passenger position, the shadow crowd stays outside "
                          "the vehicle on the road or at the windows, never inside the cabin. The "
                          "car body, road, and guardrails keep a fixed spatial relationship; nobody "
                          "slides, floats, grows, shrinks, swaps sides, or teleports. The camera "
                          "side and subject scale stay fixed; left/right are never mirrored."),
    "loc_tollgate": ("Blocking anchors (locked for the whole shot): the toll plaza is a fixed space "
                     "with the Maybach near the foreground, the eight-legged horse and Odin far "
                     "ahead in the white light at giant scale, and wet asphalt between them. If "
                     "Odin appears, he stays mounted on the horse in the light; if the father "
                     "appears, he stands on the asphalt between Odin and the Maybach; if Chu "
                     "appears, he stays near the car; the shadow crowd, when present, surrounds "
                     "them on the asphalt and never climbs onto the horse. All characters keep a "
                     "fixed position, height, and distance to the camera; nobody slides, floats, "
                     "grows, shrinks, swaps sides, or teleports. The camera side and subject scale "
                     "stay fixed; left/right are never mirrored."),
}


def _blocking_anchor(location_id: str, shot: dict, bible: dict,
                     ref_chars: set[str] | None = None) -> str:
    """Single source of truth for staging: the bible's cast_positions map drives
    every shot's LOCATION MAP, so character placement never has to be re-invented
    per shot (the root cause of "positions drift / wrong driver" bugs)."""
    loc = next((l for l in bible.get("locations", [])
                if l["id"] == location_id), {})
    positions = dict(loc.get("cast_positions") or {})
    template = _BLOCKING_TEMPLATES.get(location_id or "")
    candidate_ids = list(ref_chars) if ref_chars is not None else list(shot.get("character_ids") or [])
    visual_ids = {
        c.get("id") for c in bible.get("characters", [])
        if c.get("id") in candidate_ids and _character_requires_visual_asset(c)
    }
    if _is_car_location(loc):
        seating = _coerce_seating(shot, bible)
        # The bible's cast_positions are the primary staging facts. The shot's
        # seating map only refines the seat of the moving character(s), so the
        # driver and the outside crowd never get wrongly moved to a passenger seat.
        for cid, state in seating.items():
            positions[cid] = _car_seat_position(state)
        for cid in visual_ids:
            if cid not in positions:
                positions[cid] = _car_seat_position("rear")
    if positions:
        in_shot = [c["id"] for c in bible.get("characters", [])
                   if c["id"] in visual_ids]
        locked = [f"{next((c['name'] for c in bible['characters'] if c['id'] == cid), cid)} "
                  f"= {positions[cid]}" for cid in in_shot if cid in positions]
        if locked:
            template = ("LOCATION MAP / staging (single source of truth, locked for the whole "
                        "shot): " + "; ".join(locked) + ".")
    if not template:
        template = ("Blocking anchors (locked for the whole shot): all characters keep a fixed "
                    "position, height, facing, and distance to the camera and to each other; the "
                    "camera side and subject scale stay fixed; left/right are never mirrored.")
    chars = bible.get("characters", [])
    by_id = {c["id"]: c.get("name", c["id"]) for c in chars}
    present = [by_id.get(cid, cid) for cid in visual_ids]
    if present:
        template += f" Characters in frame: {', '.join(present)}."
    elif not shot.get("props"):
        template += " No characters appear in this shot."
    if _is_car_location(loc):
        template += (" Every seated character faces FORWARD toward the windshield in a normal "
                     "car posture; nobody sits facing backward, nobody is turned away from the "
                     "direction of travel.")
    return template


def _speaker_exclusivity(shot: dict, refs: list[dict], chars: list[dict],
                         speaker_ids: dict, speaker_id: str, who: str) -> str:
    """Official H3 speaker rule: exactly one visible speaker per line; every other
    on-screen character keeps lips closed and silent (kills dialogue stealing)."""
    by_id = {c.get("id"): c for c in chars}
    others = [c for c in (shot.get("character_ids") or [])
              if c != speaker_id and _character_requires_visual_asset(by_id.get(c, {}))]
    if not others:
        return (f" Only {who} speaks; no other on-screen character speaks or moves lips.")
    lip_labels, crowd = [], []
    for cid in others:
        ch = next((c for c in chars if c.get("id") == cid), {})
        if cid == "char_shadow":
            crowd.append(ch.get("name", "the shadow crowd"))
            continue
        r = next((r for r in refs if "char" in r and r["char"]["id"] == cid), None)
        if r:
            sid = speaker_ids.get(cid)
            lip_labels.append(f"<Subject {r['picture_idx']}> ({sid})" if sid else
                              f"<Subject {r['picture_idx']}>")
        else:
            lip_labels.append(ch.get("name", cid))
    parts = []
    if lip_labels:
        if len(lip_labels) > 1:
            parts.append(" and ".join(lip_labels) +
                         " keep their lips completely closed and remain silent")
        else:
            parts.append(lip_labels[0] +
                         " keeps the lips completely closed and remains silent")
    if crowd:
        parts.append(" and ".join(crowd) + " remain silent with no voices and no open mouths")
    return (f" Only {who} speaks with visible lip movement; " + "; ".join(parts) + ".")


def _eyelines_block(shot: dict, chars: list[dict]) -> str:
    """Oneiric GAZE / EYELINES block: who looks where, with the eyes working on
    the task instead of staring blankly. Uses the shot's eyelines field when set,
    otherwise derives a stable rule from the dialogue."""
    custom = (shot.get("eyelines") or "").strip()
    if custom:
        return f"GAZE / EYELINES: {custom}"
    by_id = {c["id"]: c for c in chars}
    speakers = [l.get("speaker_id") for l in shot.get("dialogue", [])
                if l.get("speaker_id") and
                _character_requires_visual_asset(by_id.get(l.get("speaker_id"), {}))]
    names_by_id = {c["id"]: c.get("name", c["id"]) for c in chars}
    if speakers:
        names = " and ".join(dict.fromkeys(names_by_id.get(s, s) for s in speakers))
        return (f"GAZE / EYELINES: while {names} speak, each speaker's eyes work on the task — "
                f"checking the listener's reaction, registering whether the point landed — never "
                f"blank or glassy. Listeners hold the speaker's gaze with natural blinking. "
                f"Eye positions and facing stay fixed throughout the shot.")
    return "GAZE / EYELINES: all on-screen characters keep their gaze engaged in the scene task with natural blinking; no blank, glassy stares."


def _segments_block(shot: dict, chars: list[dict], speaker_ids: dict) -> str:
    """Oneiric CINEDANCE SEGMENTS: the whole shot split into second-marked
    timed beats (action + dialogue), so nothing is left to the model's guess."""
    tl = shot.get("timeline") or []
    by_id = {c["id"]: c.get("name", c["id"]) for c in chars}
    lines = []
    action_anchors = re.findall(
        r"(\d+(?:\.\d+)?)s\s*[-–—]\s*(\d+(?:\.\d+)?)s\s*[:：]\s*([^;。]+)",
        _renormalize_timeline(str(shot.get("action_en", ""))))
    for ev in tl:
        start = float(ev.get("start", 0.0))
        end = float(ev.get("end", start))
        stamp = f"{start:.2f}s-{end:.2f}s"
        if ev.get("type") == "dialogue":
            line_no = ev.get("line_no")
            line = next((l for l in shot.get("dialogue", []) if l.get("line_no") == line_no), None)
            speaker = (line or {}).get("speaker_id")
            sid = speaker_ids.get(speaker, "S?")
            name = by_id.get(speaker, speaker or "?")
            seg = (ev.get("segment_index") or 1)
            seg_note = f" (segment {seg} of the line)" if (ev.get("segment_count") or 1) > 1 else ""
            lines.append(f"- {stamp}: DIALOGUE — {name}({sid}){seg_note}")
        elif action_anchors:
            # reuse the exact time-anchored action phrase from FIRST FRAME AND BLOCKING
            best = min(action_anchors, key=lambda a: abs(float(a[0]) - start), default=None)
            if best and abs(float(best[0]) - start) < 0.75:
                lines.append(f"- {stamp}: ACTION — {best[2].strip()}")
    if not lines:
        return ""
    return "SEGMENTS (timed beats, locked):\n" + "\n".join(lines)


def _dialogue_block(shot: dict, refs: list[dict], chars: list[dict],
                    speaker_ids: dict) -> str:
    """Verbatim spoken lines with speaker/voice/exclusivity locks. Timing lives
    only in SEGMENTS so the prompt never carries two competing clock systems."""
    lines = []
    for line in shot.get("dialogue", []):
        sp = next((r for r in refs if "char" in r and r["char"]["id"] == line.get("speaker_id")), None)
        bible_ch = next((c for c in chars if c.get("id") == line.get("speaker_id")), {})
        sid = speaker_ids.get(line.get("speaker_id"), "S1")
        who = (f"<Subject {sp['picture_idx']}> ({sid})" if sp else
               f"{bible_ch.get('name', 'A character')} ({sid})")
        voice = (sp["char"] if sp else bible_ch).get("voice", "natural")
        spoken = str(line.get("text", ""))
        if line.get("continues_from_previous"):
            spoken = "<scenetrans>" + spoken
        if line.get("continues_to_next"):
            spoken += "<scenetrans>"
        continuity = " The same utterance continues across the cut." \
            if line.get("continues_from_previous") or line.get("continues_to_next") else ""
        exclusivity = _speaker_exclusivity(shot, refs, chars, speaker_ids,
                                           line.get("speaker_id"), who)
        lines.append(f"- {who} speaks with the locked AUDIO LOCK voice ({voice}): "
                     f"<d>[Chinese] {spoken}</d>.{continuity}{exclusivity}")
    if not lines:
        return ""
    return ("SPOKEN LINES (locked, at the DIALOGUE timestamps listed in SEGMENTS):\n"
            + "\n".join(lines))


def _resolve_shot_refs(bible: dict, shot: dict,
                       prev_last_frame_ref: str | None = None,
                       extra_refs: list[dict] | None = None) -> list[dict]:
    """Single reference resolver for every shot. Merges three sources so the
    model always gets the right anchor images:
      1. explicit registration  — shot.character_ids + shot.props
      2. scene facts           — bible location cast_positions (always present)
      3. text aliases          — character/prop aliases mentioned in the shot text
    Returns refs sorted with picture_idx and a `source` tag for the UI.
    """
    chars = bible.get("characters", [])
    locs = {l["id"]: l for l in bible.get("locations", [])}
    loc = locs.get(shot.get("location_id")) or {}
    props = {p["id"]: p for p in bible.get("props", [])}
    speakers = {l.get("speaker_id") for l in shot.get("dialogue", [])}

    char_by_id = {c["id"]: c for c in chars}
    # -- collect candidates: char_id -> source
    char_sources: dict[str, str] = {}
    for cid in (shot.get("character_ids") or []):
        if cid in char_by_id and _character_requires_visual_asset(char_by_id[cid]):
            char_sources[cid] = "registered"
    for cid in speakers:
        if (cid in char_by_id and _character_requires_visual_asset(char_by_id[cid])
                and cid not in char_sources):
            char_sources[cid] = "registered"
    text_hint = " ".join(filter(None, [
        str(shot.get("action_en") or ""), str(shot.get("director_notes") or ""),
        str(shot.get("action") or ""),
        str(shot.get("story_en") or ""), str(shot.get("visual_en") or ""),
        str(shot.get("psychology_en") or ""), str(shot.get("dialogue_direction_en") or ""),
        " ".join(str(l.get("text") or "") for l in (shot.get("dialogue") or [])),
    ])).lower()
    has_registered = bool(char_sources)
    for c in chars:
        if not _character_requires_visual_asset(c):
            continue
        if c["id"] in char_sources:
            continue
        is_crowd = ("shadow" in c["id"] or "crowd" in c["id"] or "silhouette" in c["id"]
                    or "群" in c.get("name", "") or "们" in c.get("name", ""))
        if has_registered and not is_crowd:
            continue
        aliases = [c.get("name", ""), c["id"]] + list(c.get("aliases") or [])
        if any(a and str(a).lower() in text_hint for a in aliases if len(str(a)) >= 2):
            char_sources[c["id"]] = "text_match"
    # -- props: explicit + text aliases
    prop_sources: dict[str, str] = {}
    for pid in (shot.get("props") or []):
        if pid in props:
            prop_sources[pid] = "registered"
    for p in props.values():
        if p["id"] in prop_sources:
            continue
        aliases = [p.get("name", ""), p["id"]] + list(p.get("aliases") or [])
        if any(a and str(a).lower() in text_hint for a in aliases if len(str(a)) >= 2):
            prop_sources[p["id"]] = "text_match"

    refs = []
    for cid, source in char_sources.items():
        ch = char_by_id[cid]
        if not (ch.get("asset") or {}).get("file"):
            continue
        drop = 0 if cid in speakers else 2
        if cid == "char_shadow":
            drop = min(drop, 1)          # recurring crowd: keep over plain props
        refs.append({"role": f"character:{cid}", "file": ch["asset"]["file"],
                     "char": ch, "drop": drop, "source": source})
    for pid, source in prop_sources.items():
        prop = props[pid]
        if not (prop.get("asset") or {}).get("file"):
            continue
        refs.append({"role": f"prop:{pid}", "file": prop["asset"]["file"],
                     "prop": prop, "drop": 2, "source": source})
    for anchor in (extra_refs or []):                  # keyframe anchors: keep always
        if anchor.get("file"):
            refs.append({"role": "anchor", "file": anchor["file"],
                         "anchor": anchor, "drop": 0, "source": "anchor"})
    if (loc.get("asset") or {}).get("file"):
        refs.append({"role": f"location:{loc['id']}", "file": loc["asset"]["file"],
                     "loc": loc, "drop": 3, "source": "registered"})
    if prev_last_frame_ref:
        refs.append({"role": "continuity", "file": prev_last_frame_ref,
                     "drop": 1, "source": "continuity"})

    if len(refs) > MAX_REFS:
        for prio in (1, 2, 3):
            while len(refs) > MAX_REFS:
                victim = next((r for r in reversed(refs) if r["drop"] == prio), None)
                if victim is None:
                    break
                refs.remove(victim)
        del refs[MAX_REFS:]
    for i, r in enumerate(refs, 1):
        r["picture_idx"] = i
    return refs


def build_shot_prompt(bible: dict, shot: dict, prev_last_frame_ref: str | None = None,
                      extra_refs: list[dict] | None = None):
    """Returns (prompt_text, ref_pictures). Ref order -> <Picture i> (1-based):
    characters (bible order) -> visible props (world-asset bank) -> per-shot keyframe
    anchors -> location image -> continuity frame; cap 9."""
    chars = bible.get("characters", [])
    locs = {l["id"]: l for l in bible.get("locations", [])}
    loc = locs.get(shot.get("location_id")) or {}
    props = {p["id"]: p for p in bible.get("props", [])}
    speaker_ids = bible.get("speaker_ids") or {
        ch.get("id"): f"S{i + 1}" for i, ch in enumerate(chars)
    }

    refs = _resolve_shot_refs(bible, shot, prev_last_frame_ref, extra_refs)
    in_shot = set(shot.get("character_ids", [])) | \
        {r["char"]["id"] for r in refs if "char" in r}
    in_shot_props = [r["prop"]["id"] for r in refs if "prop" in r] or \
                    [pid for pid in (shot.get("props") or []) if pid in props]

    subj, retain = [], []
    for r in refs:
        i = r["picture_idx"]
        if "char" in r:
            personality = (r["char"].get("personality") or "").strip()
            personality_s = f", personality: {personality}" if personality else ""
            subj.append(f"<Subject {i}> is the person shown in <Picture {i}> - "
                        f"{r['char'].get('name')}{personality_s}, "
                        f"{r['char'].get('voice', 'natural')} voice.")
            retain.append(f"<Subject {i}> (appears in [Shot 1]): fully_preserved - appearance, "
                          f"hairstyle and clothing exactly as in <Picture {i}>, no wardrobe change.")
        elif "prop" in r:
            subj.append(f"<Subject {i}> is the prop shown in <Picture {i}> - "
                        f"{r['prop'].get('name')} ({r['prop'].get('description', '')}).")
            retain.append(f"<Subject {i}> (appears in [Shot 1]): fully_preserved - design, "
                          f"materials, scale and color exactly as in <Picture {i}>, no redesign.")
        elif "anchor" in r:
            subj.append(f"<Subject {i}> is the anchor keyframe shown in <Picture {i}> - the shot's "
                        f"key pose/composition anchor; do not re-describe its contents.")
            retain.append(f"<Subject {i}> (appears in [Shot 1]): fully_preserved - the shot opens "
                          f"from <Picture {i}> exact pose and composition, then continues the motion.")
        elif "loc" in r:
            subj.append(f"<Subject {i}> is the environment shown in <Picture {i}> - "
                        f"{r['loc'].get('name')}.")
            retain.append(f"<Subject {i}> (environment): fully_preserved - the location matches "
                          f"<Picture {i}> layout and lighting.")
        else:
            subj.append(f"<Subject {i}> is the scene continuation shown in <Picture {i}> "
                        f"(continuity reference - the camera picks up from its composition and "
                        f"character positions, do not re-describe its contents).")
            retain.append(f"<Subject {i}> (continuity): fully_preserved - the camera picks up "
                          f"from <Picture {i}> exact composition and character positions.")

    header = bible.get("style", {}).get("header", "")
    names = " and ".join(r["char"].get("name", "?") for r in refs if "char" in r) or "the cast"
    prop_names = " and ".join(r["prop"].get("name", "?") for r in refs if "prop" in r)
    action_en = _renormalize_timeline(shot.get("action_en") or shot.get("action", ""))
    summary_action = re.sub(r"\d+(?:\.\d+)?s\s*[-–—]\s*\d+(?:\.\d+)?s\s*[:：]\s*",
                            "", action_en)
    summary_action = " ".join((summary_action or "").split())
    if len(summary_action) > 240:
        summary_action = summary_action[:237].rsplit(" ", 1)[0] + "…"
    if len(refs) >= 7:
        words = action_en.split()
        if len(words) > 120:
            action_en = " ".join(words[:120])

    duration = float(shot.get("effective_duration") or _effective_duration(shot.get("duration", 5)))
    scene_names = " and ".join(r["char"].get("name", "?") for r in refs if "char" in r) or "the cast"
    loc_name = loc.get("name", "the scene")
    detail = [header]
    detail.append(f"SCENE CONTEXT: a {duration:.2f}-second single-take shot in {loc_name} — "
                  f"{scene_names}; the scene event and mood come from the action below.")
    story_en = " ".join(str(shot.get("story_en") or "").split())
    if story_en:
        detail.append(f"STORY BEAT(S) (what this shot advances in the plot): {story_en}")
    grade = (loc.get("grade") or "").strip()
    if grade:
        detail.append(f"LIGHTING / LENS (locked): {grade}.")
    ref_chars = {r["char"]["id"] for r in refs if "char" in r}
    blocking = _blocking_anchor(loc.get("id"), shot, bible, ref_chars)
    if blocking:
        detail.append(blocking)
    visual_en = " ".join(str(shot.get("visual_en") or "").split())
    if visual_en:
        detail.append(f"VISUAL FIELD / FRAME DESIGN (locked for this shot): {visual_en}")
    char_refs = [r for r in refs if "char" in r]
    if char_refs:
        identity_lines = [
            f"{r['char'].get('name')} = <Subject {r['picture_idx']}> "
            f"(from <Picture {r['picture_idx']}>)"
            for r in char_refs
        ]
        detail.append("CHARACTER IDENTITY LOCK (never swap, merge, or duplicate one character "
                      "into another): " + "; ".join(identity_lines) + ".")
    detail.append(_eyelines_block(shot, chars))
    if prev_last_frame_ref:
        cont_idx = next((r["picture_idx"] for r in refs if r.get("role") == "continuity"), None)
        if cont_idx:
            detail.append(f"FIRST FRAME: the shot opens from the final frame of the previous shot "
                          f"(<Picture {cont_idx}>): the same camera angle, the same character "
                          f"positions and scale, the same framing side. Only the described "
                          f"motion changes; nothing slides, floats, resizes, or swaps sides.")
    blocking_action = " ".join(_strip_time_anchors(action_en).split()) or action_en
    detail.append(f"[Shot 1] FIRST FRAME AND BLOCKING: {blocking_action} "
                  f"The camera: {shot.get('camera', '')}.")
    director_notes = (shot.get("director_notes") or "").strip()
    if director_notes:
        detail.append(f"ACTING TASK (the work happens in the eyes, not in emotion labels): "
                      f"{director_notes}")
    psychology_en = " ".join(str(shot.get("psychology_en") or "").split())
    if psychology_en:
        detail.append(f"PSYCHOLOGY / INNER ACTION (visible through the body, never as an "
                      f"emotion label): {psychology_en}")
    segments = _segments_block(shot, chars, speaker_ids)
    if segments:
        detail.append(segments)
    for prop_id in in_shot_props:                      # unreferenced props still get a locked design line
        if not (props[prop_id].get("asset") or {}).get("file"):
            detail.append(f"Prop present: {props[prop_id].get('name')} "
                          f"({props[prop_id].get('description', '')}).")
    dialogue_direction_en = " ".join(str(shot.get("dialogue_direction_en") or "").split())
    if dialogue_direction_en:
        detail.append(f"DIALOGUE DELIVERY (physical delivery of the line, not the words): "
                      f"{dialogue_direction_en}")
    dialogue_block = _dialogue_block(shot, refs, chars, speaker_ids)
    if dialogue_block:
        detail.append(dialogue_block)
    loc_ref = next((r for r in refs if "loc" in r), None)
    if loc_ref:
        detail.append(f"The setting matches <Picture {loc_ref['picture_idx']}> throughout the shot.")
    elif loc.get("description"):
        detail.append(f"Setting (consistent across this scene): {loc['description']}")
    detail.append("PHYSICS (visible weight, momentum, consequence): every impact, pull, or motion "
                  "in the shot must read through the body — mass shifts, recoil, cloth and hair "
                  "settling, the car body trembling under a knock; no weightless or floating motion.")
    detail.append("POSITIVE LOCKS: the frame stays clean and steady; every on-screen character "
                  "keeps the identity, wardrobe, position, and voice of their reference; "
                  "dialogue is delivered verbatim by its assigned speaker only at the locked "
                  "timestamps; all light sources render as soft, contained glows; the camera "
                  "keeps the described framing with no drift, no extra characters, and no "
                  "rendered text or logos appearing in the image. The shot is ONE continuous "
                  "single frame: no split screen, no panel grid, no multi-frame collage, no "
                  "comic panels, no borders or frames between scenes, no picture-in-picture.")

    soundscape = (loc.get("soundscape") or "Natural ambient sound matching the scene.") + \
        " Diegetic sound fires at the exact moment its visible cause happens."
    music = shot.get("music_en") or "N/A"

    prompt = (
        "subject_definitions:\n" + "\n".join(subj) + "\n\n"
        f"summary:\n[reference generation] {names} in {loc.get('name', 'the scene')}; "
        f"{('featuring ' + prop_names + '; ') if prop_names else ''}"
        f"a {float(shot.get('effective_duration') or _effective_duration(shot.get('duration', 5))):.2f}-second "
        f"{bible.get('style', {}).get('preset', '')} shot. "
        f"A single continuous take: {summary_action}\n\n"
        "retention_analysis:\n" + "\n".join(retain) + "\n\n"
        "detailed_description:\n" + "\n".join(detail) + "\n\n"
        "overall_soundscape:\n" + soundscape + "\n\n"
        "non_diegetic_music:\n" + music)
    return prompt, [{"picture_idx": r["picture_idx"], "role": r["role"], "file": r["file"],
                     "source": r.get("source", "")}
                    for r in sorted(refs, key=lambda r: r["picture_idx"])]


def build_shot_prompt_zh(bible: dict, shot: dict, prev_last_frame_ref: str | None = None,
                         extra_refs: list[dict] | None = None):
    """One complete Markdown Chinese prompt for display and generation.

    All shot facts (blocking, identity, action, camera, dialogue, sound, music)
    are folded into a single readable document instead of separate UI fields."""
    refs = _resolve_shot_refs(bible, shot, prev_last_frame_ref, extra_refs)
    chars = bible.get("characters", [])
    by_id = {c["id"]: c for c in chars}
    locs = {l["id"]: l for l in bible.get("locations", [])}
    loc = locs.get(shot.get("location_id")) or {}
    speaker_ids = bible.get("speaker_ids") or {
        c.get("id"): f"S{i + 1}" for i, c in enumerate(chars)
    }

    lines = []
    loc_name = loc.get("name", shot.get("location_id", "场景"))
    lines.append(f"# {shot.get('id', '镜头')} · {loc_name}")
    header = (bible.get("style", {}).get("header", "") or "").strip()
    duration = float(shot.get("effective_duration") or shot.get("duration", 5))
    lines.append("## 分镜原因")
    split_reason = shot.get("split_reason", "scene_change")
    if split_reason == "duration_limit":
        lines.append("本镜与上一镜属于同一条连续镜头，仅因单镜时长/容量上限被拆开；"
                     "必须使用上一镜尾帧作为本镜首帧生成，保证画面连续。")
    elif split_reason == "scene_change":
        lines.append("本镜是场景/机位/镜头组切换后的新镜头，不需要承接上一镜尾帧。")
    else:
        lines.append("本镜是开场镜头，不需要承接上一镜尾帧。")
    lines.append("## 场景上下文")
    lines.append(f"这是一个约 {duration:.2f} 秒的单镜头，发生在「{loc_name}」。")

    story_en = " ".join(str(shot.get("story_en") or "").split())
    if story_en:
        lines.append("## 故事情节")
        lines.append(f"本镜推进的情节：{story_en}")

    lines.append("## 风格")
    lines.append(header or "（未设置）")

    lines.append("## 场景 / 调色")
    lines.append(f"场景：{loc_name}。{loc.get('description', '')}")
    grade = (loc.get("grade") or "").strip()
    if grade:
        lines.append(f"调色 / 镜头语言：{grade}")

    positions = loc.get("cast_positions") or {}
    present = [r["char"]["id"] for r in refs if "char" in r] or shot.get("character_ids", [])
    if positions and present:
        lines.append("## 站位锁定")
        for cid in present:
            ch = by_id.get(cid, {})
            pos = positions.get(cid)
            if pos:
                lines.append(f"- {ch.get('name', cid)}：{pos}")

    char_refs = [r for r in refs if "char" in r]
    if char_refs:
        lines.append("## 身份锁定")
        for r in char_refs:
            lines.append(f"- {r['char'].get('name')} = <Picture {r['picture_idx']}>")

    visual_en = " ".join(str(shot.get("visual_en") or "").split())
    if visual_en:
        lines.append("## 画面构成")
        lines.append(f"画面设计（锁定）：{visual_en}")

    if prev_last_frame_ref:
        cont_idx = next((r["picture_idx"] for r in refs if r.get("role") == "continuity"), None)
        if cont_idx:
            lines.append("## 首帧 / 连续性")
            lines.append(f"本镜从上一镜尾帧（<Picture {cont_idx}>）的构图、机位、角色位置与比例"
                         f"直接接续；只有所述动作继续，不发生滑移、漂浮、缩放或左右镜像。")

    action = _strip_quoted_dialogue(shot.get("action") or "")
    if action:
        lines.append("## 动作")
        lines.append(action)

    camera = (shot.get("camera") or "").strip()
    if camera:
        lines.append("## 机位")
        lines.append(camera)

    if (shot.get("eyelines") or "").strip():
        lines.append("## 视线 / 眼神")
        lines.append(shot["eyelines"])
    if (shot.get("director_notes") or "").strip():
        lines.append("## 导演注记")
        lines.append(shot["director_notes"])
    psychology_en = " ".join(str(shot.get("psychology_en") or "").split())
    if psychology_en:
        lines.append("## 心理 / 内在动作")
        lines.append(f"以身体可见的方式呈现，不使用情绪标签：{psychology_en}")

    line_by_no = {l.get("line_no"): l for l in shot.get("dialogue", [])}
    timeline = shot.get("timeline") or []
    if timeline:
        lines.append("## 分段时间轴")
        for ev in timeline:
            start = float(ev.get("start", 0.0))
            end = float(ev.get("end", start))
            stamp = f"{start:.2f}s–{end:.2f}s"
            if ev.get("type") == "dialogue":
                line = line_by_no.get(ev.get("line_no"))
                speaker = line.get("speaker_id") if line else None
                name = by_id.get(speaker, {}).get("name", speaker or "角色")
                sid = speaker_ids.get(speaker, "S?")
                lines.append(f"- {stamp}：对白 — {name}({sid})")
            else:
                lines.append(f"- {stamp}：动作 — {_strip_quoted_dialogue(ev.get('text', ''))}")

    dialogue_direction_en = " ".join(str(shot.get("dialogue_direction_en") or "").split())
    if dialogue_direction_en:
        lines.append("## 台词演绎")
        lines.append(f"台词的身体演绎（非台词文本）：{dialogue_direction_en}")

    if shot.get("dialogue"):
        lines.append("## 台词")
        for line in shot.get("dialogue", []):
            ch = by_id.get(line.get("speaker_id"), {})
            sid = speaker_ids.get(line.get("speaker_id"), "S?")
            lines.append(f"- {ch.get('name', line.get('speaker_id', '角色'))}({sid})："
                         f"<d>[Chinese] {line.get('text', '')}</d>")

    speakers_in_shot = [l.get("speaker_id") for l in shot.get("dialogue", [])
                        if l.get("speaker_id")]
    if speakers_in_shot:
        lines.append("## 声音锁")
        for cid in dict.fromkeys(speakers_in_shot):
            ch = by_id.get(cid, {})
            sid = speaker_ids.get(cid, "S?")
            lines.append(f"- {ch.get('name', cid)}({sid})：{ch.get('voice', '自然')}")

    ref_labels = _shot_ref_labels(bible, shot, refs)
    if ref_labels:
        lines.append("## 参考图")
        for label in ref_labels:
            lines.append(f"- {label}")

    lines.append("## 音景")
    lines.append((loc.get("soundscape") or "自然环境音").strip())
    lines.append("## 音乐")
    lines.append((shot.get("music_en") or "无").strip())
    lines.append("## 物理")
    lines.append("- 所有撞击、拉扯、移动都要透过身体显现：质量转移、反冲、衣料与头发沉降、"
                 "车身/地面震动；动作有重量，不漂浮。")
    lines.append("## 正向锁定")
    lines.append("- 单镜头连续拍摄，画面稳定干净；角色保持各自参考图的身份、服装、站位与声音；"
                 "台词只由指定说话人在锁定时间点逐字说出；所有光源呈现为柔和受控光斑；"
                 "镜头保持既定构图，不漂移，不新增角色。")
    lines.append("- 画面只包含既定角色、道具与场景；文字、标志、水印、漫画格、分屏、画中画不出现。")

    prompt = "\n".join(lines)
    ref_pictures = [{"picture_idx": r["picture_idx"], "role": r["role"],
                     "file": r["file"], "source": r.get("source", "")}
                    for r in sorted(refs, key=lambda r: r["picture_idx"])]
    return prompt, ref_pictures


def build_shot_prompt_i2v(bible: dict, shot: dict) -> str:
    """Build an official I2VA prompt for a shot using a first-frame anchor.

    <Picture 1> is either the previous shot's extracted final frame (continuity)
    or a composed keyframe generated by the image model. It becomes the actual
    first frame of this video, providing the strongest visual lock available."""
    chars = bible.get("characters", [])
    by_id = {c["id"]: c for c in chars}
    locs = {l["id"]: l for l in bible.get("locations", [])}
    loc = locs.get(shot.get("location_id")) or {}
    speaker_ids = bible.get("speaker_ids") or {
        c.get("id"): f"S{i + 1}" for i, c in enumerate(chars)
    }
    duration = float(shot.get("effective_duration") or
                     _effective_duration(shot.get("duration", 5)))
    style = (bible.get("style", {}).get("header", "") or "Cinematic").strip()
    action_en = _renormalize_timeline(shot.get("action_en") or shot.get("action", ""))
    action_prose = " ".join(_strip_time_anchors(action_en).split()) or action_en
    action_prose = " ".join(action_prose.split())

    shot_chars = [c for c in chars
                  if c["id"] in (shot.get("character_ids") or [])
                  and _character_requires_visual_asset(c)]
    names = " and ".join(c.get("name", c["id"]) for c in shot_chars) or "the cast"

    parts: list[str] = []
    parts.append(
        f"[Shot 1] {style} The shot opens exactly matching the composition shown in "
        f"<Picture 1>, preserving the same camera angle, framing, character positions, "
        f"scale, wardrobe, lighting and background layout. Only the described motion "
        f"continues forward; nothing slides, floats, resizes, swaps sides, or changes "
        f"identity.")
    parts.append(f"A single continuous {duration:.2f}-second take in "
                 f"{loc.get('name', 'the scene')}.")
    if shot_chars:
        parts.append(f"On-screen: {names}.")
    story_en = " ".join(str(shot.get("story_en") or "").split())
    if story_en:
        parts.append(f"Story beat: {story_en}")
    visual_en = " ".join(str(shot.get("visual_en") or "").split())
    if visual_en:
        parts.append(f"Visual design: {visual_en}")
    grade = (loc.get("grade") or "").strip()
    if grade:
        parts.append(f"Lighting / lens: {grade}.")
    blocking = _blocking_anchor(loc.get("id"), shot, bible, {c["id"] for c in shot_chars})
    if blocking:
        parts.append(blocking)
    parts.append(_eyelines_block(shot, chars))
    parts.append(f"Camera: {shot.get('camera') or 'locked static shot, no cuts'}.")
    parts.append(f"Action: {action_prose}")
    director_notes = (shot.get("director_notes") or "").strip()
    if director_notes:
        parts.append(f"Acting task: {director_notes}")
    psychology_en = " ".join(str(shot.get("psychology_en") or "").split())
    if psychology_en:
        parts.append(f"Inner action visible through the body: {psychology_en}")
    segments = _segments_block(shot, chars, speaker_ids)
    if segments:
        parts.append(segments)
    dialogue_direction_en = " ".join(str(shot.get("dialogue_direction_en") or "").split())
    if dialogue_direction_en:
        parts.append(f"Dialogue delivery: {dialogue_direction_en}")
    for line in shot.get("dialogue", []):
        ch = by_id.get(line.get("speaker_id"), {})
        sid = speaker_ids.get(line.get("speaker_id"), "S1")
        name = ch.get("name", line.get("speaker_id", "A character"))
        voice = ch.get("voice", "natural")
        spoken = str(line.get("text", ""))
        if line.get("continues_from_previous"):
            spoken = "<scenetrans>" + spoken
        if line.get("continues_to_next"):
            spoken += "<scenetrans>"
        parts.append(f"{name} ({sid}) speaks with the locked voice ({voice}): "
                     f"<d>[Chinese] {spoken}</d>.")
    parts.append("Physics: every impact, pull, or motion in the shot must read through "
                 "the body — mass shifts, recoil, cloth and hair settling, the car body "
                 "trembling under a knock; no weightless or floating motion.")
    parts.append("Positive locks: the frame stays clean and steady; every on-screen "
                 "character keeps the identity, wardrobe, position, and voice established "
                 "by <Picture 1>; dialogue is delivered verbatim by its assigned speaker "
                 "only at the locked timestamps; all light sources render as soft, "
                 "contained glows; the camera keeps the described framing with no drift, "
                 "no extra characters, and no rendered text or logos. The shot is ONE "
                 "continuous single frame: no split screen, no panel grid, no multi-frame "
                 "collage, no comic panels, no borders or frames between scenes, no "
                 "picture-in-picture.")

    integrated = " ".join(parts)
    soundscape = (loc.get("soundscape") or "Natural ambient sound matching the scene.") + \
        " Diegetic sound fires at the exact moment its visible cause happens."
    music = shot.get("music_en") or "N/A"
    return (
        "For the target video, at 0.00 seconds into the target video, <Picture 1> "
        "(from [Shot 1]) is fully referenced.\n\n"
        f"integrated_multimodal_description: {integrated}\n\n"
        f"overall_soundscape: {soundscape}\n\n"
        f"non_diegetic_music: {music}")


_IDENTITY_RISK_TOKENS = (
    "hoodie", "jacket", "coat", "sweater", "t-shirt", "tshirt", "uniform",
    "dress", "skirt", "jeans", "suit", "tie", "ponytail", "beard", "glasses",
    "冬季夹克", "卫衣", "外套", "连衣裙", "西装", "领带", "马尾", "眼镜",
)


def _prompt_identity_safe(bible: dict, shot: dict, prompt: str) -> bool:
    """Reject polish that introduces visual identity facts outside the Bible."""
    profile = " ".join(
        f"{item.get('appearance', '')} {item.get('outfit', '')}".lower()
        for item in bible.get("characters", []) if item.get("id") in (shot.get("character_ids") or [])
    )
    text = str(prompt or "").lower()
    return not any(token in text and token not in profile for token in _IDENTITY_RISK_TOKENS)


def _append_identity_contract(pid: str, bible: dict, shot: dict, prompt: str,
                              mode: str) -> str:
    """Append immutable references after any optional prose enhancement."""
    if "CHARACTER IDENTITY LOCK:" in prompt:
        return prompt
    refs = [ref for ref in _keyframe_reference_paths(pid, bible, shot)
            if ref.get("role") == "character"]
    if not refs:
        return prompt
    labels = "; ".join(
        f"<Picture {index + (2 if mode == 'i2v' else 1)}> is {ref['target_id']}: preserve face, hairstyle, "
        "body proportions and wardrobe exactly; no redesign, replacement or wardrobe change"
        for index, ref in enumerate(refs)
    )
    return prompt + "\n\nCHARACTER IDENTITY LOCK: " + labels + "."


def _enhance_default_shot_prompt(pid: str, bible: dict, shot: dict, draft: str,
                                 mode: str, ref_pictures: list[dict] | None = None,
                                 draft_zh: str | None = None) -> str:
    """Use the same official H3 rewrite quality bar as AI-dialogue editing.

    The deterministic builder remains the safe fallback, but normal generation now
    gets one cached LLM polish pass so users do not have to open AI dialogue just to
    obtain the detailed choreography, timing and physical acting instructions.
    """
    if shot.get("prompt_locked"):
        return draft
    refs: list[str]
    if mode == "i2v":
        refs = ["<Picture 1>: 本镜实际首帧，0.00 秒构图与身份锁定"]
        identity_refs = [r for r in _keyframe_reference_paths(pid, bible, shot)
                         if r.get("role") == "character"]
        refs.extend(
            f"<Picture {i + 2}>: 人物·{next((c.get('name', r['target_id']) for c in bible.get('characters', []) if c.get('id') == r['target_id']), r['target_id'])}"
            for i, r in enumerate(identity_refs)
        )
    else:
        refs = _shot_ref_labels(bible, shot, ref_pictures)
    duration = float(shot.get("effective_duration") or shot.get("duration", 5))
    source = json.dumps({
        "mode": mode, "duration": duration, "draft": draft,
        "draft_zh": draft_zh or "", "context": _shot_zh_context(bible, shot), "refs": refs,
    }, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]
    if (shot.get("auto_prompt_hash") == digest and shot.get("auto_prompt")
            and (not draft_zh or shot.get("auto_prompt_zh"))):
        return _append_identity_contract(pid, bible, shot, shot["auto_prompt"], mode)
    improved_zh = draft_zh
    if draft_zh:
        try:
            zh_user = (
                "这是默认提示词质量增强，不改变结构化事实。请把下面的中文导演稿扩写到可直接拍摄的专业版本，"
                "补足按秒动作节拍、身体物理、机位行为、视线、对白演绎、声音触发、连续性和明确排除项；"
                "不得新增剧情、角色、道具或台词，台词必须逐字保留，参考图标签必须保留。\n\n"
                f"当前中文导演稿：\n\"\"\"\n{draft_zh}\n\"\"\"\n\n"
                f"结构化事实：\n{_shot_zh_context(bible, shot)}"
            )
            candidate_zh = _call_llm_text(_zh_improve_system(), zh_user)
            if candidate_zh and candidate_zh.startswith("#") and len(candidate_zh) >= len(draft_zh):
                improved_zh = candidate_zh
        except Exception as exc:
            print(f"[drama] default zh prompt quality pass failed for {shot.get('id')}: {exc}", flush=True)
    if improved_zh:
        shot["auto_prompt_zh"] = improved_zh
    user = (
        f"Requested video duration: {duration:g} seconds.\n"
        "Fixed reference labels (connection order):\n"
        + ("\n".join(f"- {r}" for r in refs) if refs else "- (none)")
        + "\n\nUse the following deterministic draft and structured shot facts as the source of truth. "
        "Rewrite it into the most detailed production-ready prompt possible: expand visible "
        "blocking, second-marked action beats, camera behavior, physical consequences, "
        "eyelines, dialogue delivery, sound cues, exclusions and cross-shot continuity. "
        "Do not invent plot events, characters, props, dialogue or visual facts absent from "
        "the structured data. Keep every reference label and all dialogue verbatim.\n\n"
        f"Deterministic draft:\n\"\"\"\n{draft}\n\"\"\"\n\n"
        f"Structured shot facts:\n{_shot_zh_context(bible, shot)}"
    )
    try:
        enhanced = _call_llm_text(dllm.pe._system_for_mode(mode), user)
        required = ("integrated_multimodal_description:", "overall_soundscape:",
                    "non_diegetic_music:")
        if (enhanced and all(section in enhanced for section in required)
                and (mode != "i2v" or enhanced.startswith("For the target video"))
                and _prompt_identity_safe(bible, shot, enhanced)):
            shot["auto_prompt_hash"] = digest
            shot["auto_prompt"] = enhanced
            shot["auto_prompt_engine"] = "llm_h3_quality_pass"
            shot["prompt_zh"] = improved_zh or shot.get("prompt_zh") or ""
            return _append_identity_contract(pid, bible, shot, enhanced, mode)
    except Exception as exc:
        print(f"[drama] default {mode} prompt quality pass failed for {shot.get('id')}: {exc}", flush=True)
    shot["auto_prompt_hash"] = digest
    shot["auto_prompt"] = draft
    shot["auto_prompt_engine"] = "deterministic_fallback"
    shot["prompt_zh"] = improved_zh or shot.get("prompt_zh") or ""
    return _append_identity_contract(pid, bible, shot, draft, mode)


def build_shot_prompt_zh_i2v(bible: dict, shot: dict) -> str:
    """Chinese director's prompt for an I2V shot with a first-frame anchor."""
    chars = bible.get("characters", [])
    by_id = {c["id"]: c for c in chars}
    locs = {l["id"]: l for l in bible.get("locations", [])}
    loc = locs.get(shot.get("location_id")) or {}
    speaker_ids = bible.get("speaker_ids") or {
        c.get("id"): f"S{i + 1}" for i, c in enumerate(chars)
    }
    lines: list[str] = []
    duration = float(shot.get("effective_duration") or shot.get("duration", 5))
    split_reason = shot.get("split_reason", "scene_change")
    if split_reason == "duration_limit":
        header_label = "时长限制续接镜"
        reason_text = ("本镜与上一镜属于同一条连续镜头，仅因单镜时长/容量上限被拆开；"
                       "必须使用上一镜尾帧作为本镜首帧生成，保证画面连续。")
    else:
        header_label = "首帧锚定镜"
        reason_text = ("本镜使用预生成的构图关键帧或上一镜尾帧作为首帧锚点，"
                       "通过 I2V 模式确保角色身份、场景布局与画面一致性。")
    lines.append(f"# {shot.get('id', '镜头')} · {loc.get('name', '场景')}（{header_label}）")
    lines.append("## 分镜原因")
    lines.append(reason_text)
    lines.append("## 场景上下文")
    lines.append(f"这是一个约 {duration:.2f} 秒的单镜头续接，发生在「{loc.get('name', '场景')}」。")
    header = (bible.get("style", {}).get("header", "") or "").strip()
    if header:
        lines.append("## 风格")
        lines.append(header)
    lines.append("## 首帧 / 连续性")
    lines.append("本镜从 <Picture 1> 的构图、机位、角色位置、比例、服装与光线"
                 "直接接续；只有所述动作继续，不发生滑移、漂浮、缩放或左右镜像。")
    story_en = " ".join(str(shot.get("story_en") or "").split())
    if story_en:
        lines.append("## 故事情节")
        lines.append(f"本镜推进的情节：{story_en}")
    visual_en = " ".join(str(shot.get("visual_en") or "").split())
    if visual_en:
        lines.append("## 画面构成")
        lines.append(f"画面设计（锁定）：{visual_en}")
    action = _strip_quoted_dialogue(shot.get("action") or "")
    if action:
        lines.append("## 动作")
        lines.append(action)
    camera = (shot.get("camera") or "").strip()
    if camera:
        lines.append("## 机位")
        lines.append(camera)
    if (shot.get("eyelines") or "").strip():
        lines.append("## 视线 / 眼神")
        lines.append(shot["eyelines"])
    if (shot.get("director_notes") or "").strip():
        lines.append("## 导演注记")
        lines.append(shot["director_notes"])
    psychology_en = " ".join(str(shot.get("psychology_en") or "").split())
    if psychology_en:
        lines.append("## 心理 / 内在动作")
        lines.append(f"以身体可见的方式呈现，不使用情绪标签：{psychology_en}")
    if shot.get("dialogue"):
        lines.append("## 台词")
        for line in shot.get("dialogue", []):
            ch = by_id.get(line.get("speaker_id"), {})
            sid = speaker_ids.get(line.get("speaker_id"), "S?")
            lines.append(f"- {ch.get('name', line.get('speaker_id', '角色'))}({sid})："
                         f"<d>[Chinese] {line.get('text', '')}</d>")
    lines.append("## 音景")
    lines.append((loc.get("soundscape") or "自然环境音").strip())
    lines.append("## 音乐")
    lines.append((shot.get("music_en") or "无").strip())
    lines.append("## 正向锁定")
    lines.append("- 单镜头连续拍摄，画面稳定干净；角色保持 <Picture 1> 中的身份、服装、站位与声音；"
                 "台词只由指定说话人在锁定时间点逐字说出；不出现文字、水印、漫画格、分屏。")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# composed keyframe pre-generation (image model → precise first frame)
# --------------------------------------------------------------------------

def _build_keyframe_prompt(bible: dict, shot: dict,
                           prev_last_frame_path: str | None = None,
                           continuity_mode: str = "independent",
                           visual_safe: bool = False) -> str:
    """Build a static-image prompt for generating a composed keyframe.

    This describes the FIRST FRAME of the shot as a still image: exact character
    positions, expressions, lighting, and camera framing — no motion or timeline.
    The resulting image becomes the I2V first-frame anchor for video generation.
    """
    chars = bible.get("characters", [])
    by_id = {c["id"]: c for c in chars}
    locs = {l["id"]: l for l in bible.get("locations", [])}
    loc = locs.get(shot.get("location_id")) or {}
    style = (bible.get("style", {}).get("header", "") or "Cinematic").strip()
    shot_chars = [by_id[cid] for cid in (shot.get("character_ids") or [])
                  if cid in by_id and _character_requires_visual_asset(by_id[cid])]

    parts: list[str] = []
    parts.append(f"{style}")
    if visual_safe:
        parts.append(
            "Create a fully clothed, non-explicit continuity plate. Show only neutral "
            "cinematic blocking, identity, wardrobe, lighting and environment; no sexual "
            "activity, nudity or intimate anatomy is visible."
        )
    if prev_last_frame_path:
        if continuity_mode == "restore":
            parts.append(
                "Reference 1 is the previous shot's final frame. Preserve its camera angle, "
                "framing, character positions, body pose, gaze and spatial layout exactly, "
                "but reconstruct it as a clean high-detail production still. Do not copy "
                "compression artifacts, softness, motion blur or decoded-video noise."
            )
        else:
            parts.append(
                "Reference 1 is the previous shot's final frame. Preserve the current action "
                "state, character orientation, gaze direction and physical contact, but DO NOT "
                "inherit its crop, zoom or shot size. Recompose strictly for the target camera "
                "framing below and recover the full spatial context required by that framing."
            )
        parts.append(
            "The remaining references are immutable Production Bible identity and world "
            "references. They override Reference 1 for faces, hair, wardrobe, materials, "
            "props and location design."
        )
    parts.append(f"A single still frame set in {loc.get('name', 'the scene')}.")

    # Location description
    loc_desc = "" if visual_safe else (loc.get("description") or "").strip()
    if loc_desc:
        parts.append(f"Environment: {loc_desc}")
    grade = (loc.get("grade") or "").strip()
    if grade:
        parts.append(f"Lighting and lens: {grade}.")

    # Character descriptions with positions
    cast_positions = loc.get("cast_positions") or {}
    for ch in shot_chars:
        appearance = (ch.get("appearance") or "").strip()
        outfit = (ch.get("outfit") or "").strip()
        position = "" if visual_safe else cast_positions.get(ch["id"], "").strip()
        desc_parts = []
        if appearance:
            desc_parts.append(appearance)
        if outfit:
            desc_parts.append(f"Wearing: {outfit}")
        if position:
            desc_parts.append(f"Position: {position}")
        parts.append(f"{ch.get('name', ch['id'])}: {'; '.join(desc_parts)}.")

    # First beat / opening pose (static interpretation)
    action_en = "" if visual_safe else (shot.get("action_en") or shot.get("action") or "")
    # Extract just the first time segment's description for the opening pose
    first_beat = ""
    if action_en:
        # Take the first sentence or first time-anchored segment
        sentences = re.split(r'(?<=\.)\s+', action_en.strip())
        first_beat = sentences[0] if sentences else action_en
        # Remove time anchors for static description
        first_beat = re.sub(r'\d+\.\d+s[-–]\d+\.\d+s:\s*', '', first_beat).strip()
    if first_beat:
        parts.append(f"Opening pose: {first_beat}")
    elif visual_safe:
        parts.append(
            "Opening pose: retain only the non-explicit body orientation and gaze from "
            "Reference 1 when present; otherwise use a natural neutral standing or seated pose."
        )

    # Eyelines
    eyelines = (shot.get("eyelines") or "").strip()
    if eyelines:
        parts.append(f"Gaze: {eyelines}")

    # Camera framing
    camera = (shot.get("camera") or "medium shot, locked static").strip()
    parts.append(f"Camera framing: {camera}.")
    camera_lower = camera.lower()
    if "wide" in camera_lower or "establish" in camera_lower:
        parts.append(
            "Framing lock: show the full environment, furniture layout and complete "
            "spatial relationship between the characters; do not crop into a close-up."
        )
    elif "medium" in camera_lower:
        parts.append(
            "Framing lock: this is a true medium composition, not a close-up or detail "
            "insert. Show enough of the characters' bodies, the desk/furniture and the "
            "surrounding room to make their global positions unambiguous."
        )

    # Director notes (acting state for the still)
    director_notes = "" if visual_safe else (shot.get("director_notes") or "").strip()
    if director_notes:
        parts.append(f"Acting state: {director_notes}")

    parts.append("This is a SINGLE STILL IMAGE, not a video or sequence. No motion blur, "
                 "no multiple exposures, no panel grid. Sharp focus, clean composition.")

    return " ".join(parts)


def _keyframe_reference_paths(pid: str, bible: dict, shot: dict,
                              prev_last_frame_path: str | None = None) -> list[dict]:
    """Resolve ordered continuity + immutable Bible references (provider max 8)."""
    refs: list[dict] = []

    def add(role: str, target_id: str, asset_file: str | None):
        if not asset_file or len(refs) >= 8:
            return
        try:
            path = safe_project_path(pid, asset_file)
            if not os.path.isfile(path):
                path = safe_project_path(pid, os.path.join("assets", os.path.basename(asset_file)))
        except ValueError:
            return
        if os.path.isfile(path):
            refs.append({"role": role, "target_id": target_id, "path": path})

    # Reference 1 owns pose/composition. Bible references own identity/detail.
    if prev_last_frame_path and os.path.isfile(prev_last_frame_path):
        refs.append({"role": "previous_tail", "target_id": "previous_shot",
                     "path": prev_last_frame_path})
    chars = {c.get("id"): c for c in bible.get("characters", [])}
    locs = {l.get("id"): l for l in bible.get("locations", [])}
    props = {p.get("id"): p for p in bible.get("props", [])}
    for cid in shot.get("character_ids") or []:
        item = chars.get(cid) or {}
        asset = item.get("asset") or {}
        add("character", str(cid), asset.get("file") or asset.get("local"))
    loc_id = shot.get("location_id")
    item = locs.get(loc_id) or {}
    asset = item.get("asset") or {}
    add("location", str(loc_id or ""), asset.get("file") or asset.get("local"))
    for prop_id in shot.get("props") or []:
        item = props.get(prop_id) or {}
        asset = item.get("asset") or {}
        add("prop", str(prop_id), asset.get("file") or asset.get("local"))
    return refs[:8]


def _anchor_cache_key(prompt: str, refs: list[dict], w: int, h: int) -> str:
    signature: list[object] = [prompt, int(w), int(h), "anchor-v2"]
    try:
        cfg = ig.image_config("image_client")
        signature.extend([cfg.get("base_url"), cfg.get("model")])
    except Exception:
        pass
    for ref in refs:
        stat = os.stat(ref["path"])
        signature.append([ref["role"], ref["target_id"], stat.st_size, stat.st_mtime_ns])
    return hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode()).hexdigest()[:16]


def _tail_enhancement_prompt() -> str:
    """Prompt for faithful restoration of an already-correct video tail frame."""
    return (
        "Faithfully restore and enhance the supplied production video frame. "
        "This is restoration, not a new image or a re-composition. Preserve exactly "
        "the original camera angle, crop, framing, perspective, character count, "
        "identity, face, hair, wardrobe, pose, gaze, action, props, background and "
        "lighting. Do not add, remove, replace, redesign or reposition anything. "
        "Do not change age, gender, expression, body shape or scene content. Only "
        "recover fine detail, edge definition, texture and compression clarity. "
        "Return one clean cinematic still with the same composition and aspect ratio."
    )


def _tail_similarity(source_path: str, enhanced_path: str) -> float:
    """Return a conservative visual similarity score for an enhancement candidate."""
    try:
        from PIL import Image
        import numpy as np

        size = (256, 144)
        source = np.asarray(Image.open(source_path).convert("RGB").resize(size), dtype=np.float32) / 255.0
        enhanced = np.asarray(Image.open(enhanced_path).convert("RGB").resize(size), dtype=np.float32) / 255.0
        mae = float(np.mean(np.abs(source - enhanced)))
        a = source.mean(axis=2).reshape(-1)
        b = enhanced.mean(axis=2).reshape(-1)
        corr = float(np.corrcoef(a, b)[0, 1]) if np.std(a) > 1e-6 and np.std(b) > 1e-6 else 1.0
        if not np.isfinite(corr):
            corr = 0.0
        return max(0.0, min(1.0, 0.55 * corr + 0.45 * (1.0 - mae)))
    except Exception:
        # The visual gate is defensive; generation must remain available if an
        # optional image-analysis dependency is absent.
        return 1.0


def _camera_scale(camera: str | None) -> str:
    text = str(camera or "").lower()
    for scale, tokens in (
        ("extreme_close", ("extreme close", "detail shot", "insert")),
        ("close", ("close-up", "close up", "closeup")),
        ("wide", ("wide", "establish", "full shot", "long shot")),
        ("medium", ("medium",)),
    ):
        if any(token in text for token in tokens):
            return scale
    return "unspecified"


def _continuity_boundary_mode(prev: dict | None, shot: dict,
                              direct_limit: int = 2) -> str:
    """Choose direct tail reuse, a clean reframe, or an independent scene start."""
    # Draft and final stages persist their tails under different names.  The
    # continuity classifier must inspect the tail belonging to the same stage;
    # otherwise every draft shot is incorrectly treated as an independent start
    # and loses the cheap H3 I2V hand-off.
    if not prev or not (prev.get("last_frame") or prev.get("last_frame_draft")):
        return "independent"
    if (prev.get("scene_id") != shot.get("scene_id") or
            prev.get("location_id") != shot.get("location_id")):
        return "independent"
    # Camera visibility is not physical presence. A dialogue cut from a two-shot
    # to a close-up must remain in the same world through a bridge anchor.
    if set(prev.get("character_ids") or []) != set(shot.get("character_ids") or []):
        return "reframe"
    if set(prev.get("props") or []) != set(shot.get("props") or []):
        return "reframe"
    if _camera_scale(prev.get("camera")) != _camera_scale(shot.get("camera")):
        return "reframe"
    depth = max(0, int(prev.get("continuity_depth") or 0))
    return "direct" if depth < max(1, int(direct_limit)) else "reframe"


def _continuity_identity_boundary(prev: dict | None, shot: dict) -> bool:
    """Whether the target frame has a different cast/prop identity contract.

    A video tail is a hard spatial condition for I2V.  Identity references can
    preserve a face or wardrobe, but they cannot reliably add a missing person,
    remove an old person, or move either one to another seat.  Such transitions
    therefore need a fresh target composition instead of tail reuse.
    """
    if not prev:
        return False
    if prev.get("scene_id") != shot.get("scene_id") or prev.get("location_id") != shot.get("location_id"):
        return True
    before = (prev.get("scene_state_after") or {}).get("present_character_ids") or []
    after = (shot.get("scene_state_before") or {}).get("present_character_ids") or []
    # A genuine explicit entrance/exit needs a bridge composition, but not an
    # independent world reset. The caller uses this only as audit information.
    return set(before) != set(after)


def _can_reuse_previous_tail(prev: dict | None, shot: dict,
                             boundary_mode: str | None = None) -> bool:
    """Return True only for a spatially compatible direct-tail transition."""
    if not prev or not (prev.get("last_frame") or prev.get("last_frame_draft")):
        return False
    mode = boundary_mode or _continuity_boundary_mode(prev, shot)
    return mode == "direct"


def generate_composed_keyframe(pid: str, bible: dict, shot: dict,
                                w: int, h: int,
                                prev_last_frame_path: str | None = None,
                                force: bool = False,
                                continuity_mode: str = "independent") -> str | None:
    """Generate a versioned, lossless first-frame anchor through the image model."""
    shotdir = os.path.join(project_dir(pid), "shots", shot["id"])
    os.makedirs(shotdir, exist_ok=True)
    visual_safe = (_load_meta(pid) or {}).get("content_mode") == "adult"
    enhancement_only = bool(prev_last_frame_path and os.path.isfile(prev_last_frame_path) and
                            continuity_mode in ("restore", "tail_restore"))
    if enhancement_only:
        # The real decoded tail is already the correct composition.  Passing Bible
        # images here would turn restoration into a fresh scene composition and can
        # change the story.  Character refs are supplied separately to H3.
        prompt = _tail_enhancement_prompt()
        refs = [{"role": "previous_tail", "target_id": "previous_shot",
                 "path": prev_last_frame_path}]
    else:
        prompt = _build_keyframe_prompt(
            bible, shot, prev_last_frame_path, continuity_mode=continuity_mode,
            visual_safe=visual_safe)
        refs = _keyframe_reference_paths(pid, bible, shot, prev_last_frame_path)
    base_cache_key = _anchor_cache_key(prompt, refs, w, h)
    cache_key = base_cache_key
    if force:
        cache_key = hashlib.sha256(
            f"{cache_key}:{time.time_ns()}".encode()).hexdigest()[:16]
    out_path = os.path.join(shotdir, f"keyframe_anchor_{cache_key}.png")
    source_path = os.path.join(shotdir, f"keyframe_anchor_{cache_key}_source.png")
    current = shot.get("anchor_keyframe") or {}
    if not force and current.get("base_cache_key", current.get("cache_key")) == base_cache_key and \
            (current.get("qa") or {}).get("status") == "passed":
        current_path = current.get("local")
        if current_path:
            cached = safe_project_path(pid, current_path)
            if os.path.isfile(cached) and os.path.getsize(cached) > 1000:
                return cached

    ref_images: list[dict] = []
    for index, ref in enumerate(refs, 1):
        with open(ref["path"], "rb") as handle:
            ref_images.append({"data": handle.read(),
                               "name": f"reference_{index}_{ref['role']}.png"})
    ratio = w / h
    # 1344x768 closely matches the existing 864x480 H3 aspect ratio. The image
    # provider does the detail reconstruction; H3 dimensions remain untouched.
    size_str = "1344x768" if ratio > 1.2 else ("768x1344" if ratio < 0.8 else "1024x1024")
    try:
        ig.generate_image(prompt=prompt, out_path=source_path, size=size_str,
                          reference_images=ref_images or None,
                          operation_key="image_client")
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error", "-i", source_path,
            "-vf", f"scale={int(w)}:{int(h)}:force_original_aspect_ratio=increase,crop={int(w)}:{int(h)}",
            "-frames:v", "1", out_path,
        ], check=True, timeout=90, capture_output=True)
        if not os.path.isfile(out_path) or os.path.getsize(out_path) <= 1000:
            return None
        if enhancement_only:
            similarity = _tail_similarity(prev_last_frame_path, out_path)
            # A restoration candidate that changes composition or identity is worse
            # than the original tail; reject it and let the caller use its safe
            # local repair/raw-tail fallback.
            if similarity < 0.88:
                print(f"[drama] tail enhancement rejected for {shot['id']}: similarity={similarity:.3f}", flush=True)
                return None
        anchor_contract = _anchor_qa_contract(shot, continuity_mode=continuity_mode)
        qa_refs = ([{"path": prev_last_frame_path, "role": "previous_tail",
                    "target_id": "previous_shot"}] if prev_last_frame_path else []) + [
            ref for ref in refs if ref.get("path") != prev_last_frame_path]
        qa = _visual_qa("anchor", anchor_contract, out_path, qa_refs,
                        pid=pid, target_kind="anchor", target_id=shot.get("id"),
                        attempt=int(shot.get("attempts") or 0) or None,
                        prompt=prompt)
        if qa.get("status") != "passed":
            candidates = list(shot.get("anchor_keyframe_candidates") or [])
            candidates.append({"local": os.path.relpath(out_path, project_dir(pid)),
                               "source_local": os.path.relpath(source_path, project_dir(pid)),
                               "cache_key": cache_key, "qa": qa, "status": "rejected",
                               "created_at": time.time()})
            shot["anchor_keyframe_candidates"] = candidates[-10:]
            return None
        previous = dict(current) if current else None
        versions = list(shot.get("anchor_keyframe_versions") or [])
        relative = os.path.relpath(out_path, project_dir(pid))
        if previous and previous.get("local") != relative:
            versions.append(previous)
        shot["anchor_keyframe_versions"] = versions[-10:]
        shot["anchor_keyframe"] = {
            "local": relative,
            "source_local": os.path.relpath(source_path, project_dir(pid)),
            "cache_key": cache_key, "base_cache_key": base_cache_key,
            "version": time.time_ns(),
            "status": "ready", "confirmed": True,
            "width": int(w), "height": int(h), "created_at": time.time(),
            "prompt": prompt,
            "source": "tail_enhancement" if enhancement_only else "composed_anchor",
            "references": [{"index": i + 1, "role": ref["role"],
                            "target_id": ref["target_id"],
                            "file": os.path.relpath(ref["path"], project_dir(pid))}
                           for i, ref in enumerate(refs)],
            "quality_check": {"dimensions_match": True,
                              "file_size": os.path.getsize(out_path)},
            "qa": qa,
        }
        return out_path
    except Exception as exc:
        print(f"[drama] keyframe compose failed for {shot['id']}: {exc}", flush=True)
        return None


def _generate_local_tail_repair(pid: str, shot: dict, w: int, h: int,
                                prev_last_frame_path: str) -> str | None:
    """Provider-independent conservative cleanup that never invents new content.

    This is an outage/policy fallback, not a semantic reframe: it retains the
    exact boundary pose while denoising and restoring edge contrast in a 2x
    working space before returning to the unchanged H3 dimensions.
    """
    if not prev_last_frame_path or not os.path.isfile(prev_last_frame_path):
        return None
    stat = os.stat(prev_last_frame_path)
    key = hashlib.sha256(
        f"local-tail-v1:{stat.st_size}:{stat.st_mtime_ns}:{w}:{h}".encode()
    ).hexdigest()[:16]
    shotdir = os.path.join(project_dir(pid), "shots", shot["id"])
    os.makedirs(shotdir, exist_ok=True)
    out_path = os.path.join(shotdir, f"keyframe_local_repair_{key}.png")
    try:
        subprocess.run([
            "ffmpeg", "-y", "-loglevel", "error", "-i", prev_last_frame_path,
            "-vf", (f"scale={int(w) * 2}:{int(h) * 2}:flags=lanczos,"
                    "hqdn3d=0.8:0.8:1.5:1.5,unsharp=5:5:0.45:3:3:0.15,"
                    f"scale={int(w)}:{int(h)}:flags=lanczos"),
            "-frames:v", "1", out_path,
        ], check=True, timeout=90, capture_output=True)
        if not os.path.isfile(out_path) or os.path.getsize(out_path) <= 1000:
            return None
        qa = _visual_qa("anchor", _anchor_qa_contract(
            shot, source="local_tail_repair"), out_path,
            [{"path": prev_last_frame_path, "role": "previous_tail",
                       "target_id": "previous_shot"}],
            pid=pid, target_kind="anchor_repair", target_id=shot.get("id"))
        if qa.get("status") != "passed":
            return None
        previous = dict(shot.get("anchor_keyframe") or {}) or None
        versions = list(shot.get("anchor_keyframe_versions") or [])
        if previous:
            versions.append(previous)
        shot["anchor_keyframe_versions"] = versions[-10:]
        shot["anchor_keyframe"] = {
            "local": os.path.relpath(out_path, project_dir(pid)),
            "cache_key": key, "base_cache_key": key,
            "version": time.time_ns(), "status": "ready", "confirmed": True,
            "width": int(w), "height": int(h), "created_at": time.time(),
            "source": "local_tail_repair",
            "references": [{"index": 1, "role": "previous_tail",
                            "target_id": "previous_shot",
                            "file": os.path.relpath(prev_last_frame_path, project_dir(pid))}],
            "quality_check": {"dimensions_match": True,
                              "file_size": os.path.getsize(out_path),
                              "provider_fallback": True},
            "qa": qa,
        }
        return out_path
    except Exception as exc:
        print(f"[drama] local tail repair failed for {shot['id']}: {exc}", flush=True)
        return None


def generate_shot_anchor_keyframe(pid: str, shot_id: str,
                                  force: bool = False) -> dict:
    """Generate/refresh one anchor candidate without starting H3 video."""
    meta, bible, shots = _load_meta(pid), _load_bible(pid), _load_shots(pid)
    pos = next((i for i, item in enumerate(shots) if item.get("id") == shot_id), None)
    if pos is None:
        raise ValueError("unknown shot")
    shot = shots[pos]
    prev = shots[pos - 1] if pos > 0 else None
    prev_path = None
    mode = _continuity_boundary_mode(prev, shot)
    # The explicit UI action always asks for a clean image-model candidate; a
    # boundary that would normally be direct is therefore restored in place.
    anchor_mode = "restore" if mode == "direct" else mode
    if prev and prev.get("last_frame") and anchor_mode in ("restore", "reframe"):
        candidate = safe_project_path(pid, os.path.join(
            "shots", prev["id"], prev["last_frame"]))
        if os.path.isfile(candidate):
            prev_path = candidate
    w, h = (meta or {}).get("resolution", [1152, 640])
    # The explicit anchor action is also a recovery operation.  A rejected
    # candidate is preserved below and the image model gets the configured
    # retry budget before the UI is asked to intervene.
    path = None
    attempts = _consistency_attempts("anchor_attempts", 2)
    for _attempt in range(attempts):
        path = generate_composed_keyframe(
            pid, bible, shot, int(w), int(h), prev_path, force=force or _attempt > 0,
            continuity_mode=anchor_mode)
        if path:
            break
    if not path and prev_path and not _strict_final_consistency():
        path = _generate_local_tail_repair(pid, shot, int(w), int(h), prev_path)
    if not path:
        # Keep rejected candidates and their QA repair directions visible to the
        # user and to a later automated repair task instead of dropping them.
        # Reload first: a slow failed task must never overwrite a newer QA pass
        # written by another worker while this image request was in flight.
        latest_shots = _load_shots(pid)
        latest = next((item for item in latest_shots if item.get("id") == shot_id), None)
        if latest is not None:
            existing = list(latest.get("anchor_keyframe_candidates") or [])
            known = {str(item.get("local") or "") for item in existing}
            for candidate in shot.get("anchor_keyframe_candidates") or []:
                if str(candidate.get("local") or "") not in known:
                    existing.append(candidate)
            latest["anchor_keyframe_candidates"] = existing[-10:]
            _save_shots(pid, latest_shots)
        raise RuntimeError("高清锚点候选未通过视觉一致性质检；已保留候选与修复建议")
    _save_shots(pid, shots)
    return {"shot_id": shot_id, "anchor_keyframe": shot["anchor_keyframe"],
            "anchor_keyframe_versions": shot.get("anchor_keyframe_versions") or [],
            "video_resolution": [int(w), int(h)],
            "video_steps": int((meta or {}).get("steps", cc.default_steps()))}


def select_shot_anchor_keyframe(pid: str, shot_id: str, cache_key: str) -> dict:
    """Select a preserved anchor candidate as the next H3 first frame."""
    shots = _load_shots(pid)
    shot = next((item for item in shots if item.get("id") == shot_id), None)
    if shot is None:
        raise ValueError("unknown shot")
    current = shot.get("anchor_keyframe") or {}
    versions = list(shot.get("anchor_keyframe_versions") or [])
    chosen = next((item for item in [current, *versions]
                   if item.get("cache_key") == cache_key), None)
    if not chosen:
        raise ValueError("锚点候选不存在")
    if (chosen.get("qa") or {}).get("status") != "passed":
        raise ValueError("锚点候选未通过视觉一致性质检，不能用于正式生成")
    local = chosen.get("local")
    if not local or not os.path.isfile(safe_project_path(pid, local)):
        raise ValueError("锚点候选文件不存在")
    if current.get("cache_key") != cache_key:
        versions = [item for item in versions if item.get("cache_key") != cache_key]
        if current:
            versions.append(current)
    shot["anchor_keyframe_versions"] = versions[-10:]
    shot["anchor_keyframe"] = {**chosen, "confirmed": True, "status": "ready",
                               "version": time.time_ns()}
    _save_shots(pid, shots)
    return {"shot_id": shot_id, "anchor_keyframe": shot["anchor_keyframe"],
            "anchor_keyframe_versions": shot["anchor_keyframe_versions"]}


# --------------------------------------------------------------------------
# stage 4: runner
# --------------------------------------------------------------------------

def _audit_video_candidate(pid: str, bible: dict, shot: dict, clip_path: str,
                           previous_tail: str | None = None) -> dict:
    """Sample a final video before it can publish a continuity tail."""
    shotdir = os.path.dirname(clip_path)
    sample_dir = os.path.join(shotdir, f"qa_{secrets.token_hex(4)}")
    os.makedirs(sample_dir, exist_ok=True)
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", clip_path],
            check=True, timeout=30, capture_output=True, text=True)
        duration = max(0.1, float(probe.stdout.strip()))
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", clip_path,
                        "-vf", f"fps={5.0 / duration:.8f}", "-frames:v", "5",
                        os.path.join(sample_dir, "frame_%02d.png")],
                       check=True, timeout=90, capture_output=True)
        samples = [os.path.join(sample_dir, name) for name in sorted(os.listdir(sample_dir))
                   if name.endswith(".png")]
        if not samples:
            _qa_log_append(pid, {"action": "extract_error", "scope": "video",
                                 "target_kind": "shot", "target_id": shot.get("id"),
                                 "status": "failed",
                                 "critical_violations": ["no_video_frames_extracted"]})
            return {"status": "failed", "scope": "video",
                    "critical_violations": ["no_video_frames_extracted"], "checked_at": time.time()}
        refs = ([{"path": previous_tail, "role": "previous_tail", "target_id": "previous_shot"}]
                if previous_tail and os.path.isfile(previous_tail) else [])
        refs.extend(ref for ref in _keyframe_reference_paths(pid, bible, shot)
                    if ref.get("role") in {"character", "location"})
        contract = {"shot_id": shot.get("id"), "scene_state_before": shot.get("scene_state_before") or {},
                    "scene_state_after": shot.get("scene_state_after") or {},
                    "characters": shot.get("character_ids") or [], "props": shot.get("props") or [],
                    "location_id": shot.get("location_id"), "sample_count": len(samples)}
        return _visual_qa("video", contract, samples[0], [*samples[1:], *refs],
                          pid=pid, target_kind="shot", target_id=shot.get("id"),
                          attempt=int(shot.get("attempts") or 0) or None,
                          prompt=shot.get("prompt"))
    except Exception as exc:
        _qa_log_append(pid, {"action": "extract_error", "scope": "video",
                             "target_kind": "shot", "target_id": shot.get("id"),
                             "status": "failed",
                             "critical_violations": [f"video_qa_error:{exc}"]})
        return {"status": "failed", "scope": "video",
                "critical_violations": [f"video_qa_error:{exc}"], "checked_at": time.time()}
    finally:
        shutil.rmtree(sample_dir, ignore_errors=True)


def _record_video_qa_retry(pid: str, shot: dict, qa: dict, attempt: int) -> None:
    """Turn a failed video verdict into a bounded prompt correction for the
    next attempt, or record why the correction was intentionally skipped.

    Mirrors the asset-candidate loop (repair directives are advice for THIS
    regeneration only, never a rewrite of the canonical Bible fields).  A
    user-locked director prompt is never silently edited: the retry then only
    changes seed / rebuilds the bridge anchor, and the skip is visible in the
    QA log.
    """
    directives = [str(item) for item in (qa.get("repair_directives") or []) if str(item).strip()][:6]
    summary = {key: (qa.get("metrics") or {}).get(key)
               for key in ("identity", "wardrobe", "scene", "continuity")}
    violations = [str(item) for item in (qa.get("critical_violations") or [])][:8]
    if shot.get("prompt_locked"):
        _qa_log_append(pid, {"action": "prompt_patch_skipped", "scope": "video",
                             "target_kind": "shot", "target_id": shot.get("id"),
                             "attempt": attempt, "status": qa.get("status"),
                             "reason": "prompt_locked", "metrics": summary,
                             "critical_violations": violations,
                             "repair_directives": directives})
        return
    if not directives:
        return
    try:
        limit = max(60, int(_consistency_number("qa_patch_max_chars", 300)))
    except (TypeError, ValueError):
        limit = 300
    text = "Strict correction for this retry: " + "; ".join(directives)
    if len(text) > limit:
        text = text[:max(1, limit - 1)].rstrip(" ,;") + "."
    patch = "[QA-CORRECTION] " + text
    shot["qa_prompt_patch"] = patch
    history = list(shot.get("qa_patch_history") or [])
    history.append({"attempt": attempt, "patch": patch, "metrics": summary,
                    "critical_violations": violations, "created_at": time.time()})
    shot["qa_patch_history"] = history[-5:]
    _qa_log_append(pid, {"action": "prompt_patch", "scope": "video",
                         "target_kind": "shot", "target_id": shot.get("id"),
                         "attempt": attempt, "status": qa.get("status"),
                         "metrics": summary, "patch": patch[:400],
                         "critical_violations": violations,
                         "repair_directives": directives})


def rescan_qa(pid: str, include_shots: bool = True) -> dict:
    """Re-judge currently mounted image assets and approved shot clips.

    Read-only w.r.t. files: nothing is deleted.  A failed asset verdict makes
    the asset fail ``_asset_ready_for_contract`` so the existing audit/repair
    loop will rebuild it on the next final generation; a failed video verdict
    only updates ``shot.video_qa`` plus the QA log so the human can decide.
    Each target gets exactly one judge call, and the run budget applies.
    """
    if not pe.vision_available("drama_visual_qa"):
        raise ValueError("重新质检模型未配置：请在 AI API 中为 drama_visual_qa 选择支持图片输入的模型")
    run_id = _QA_RUN_ID.get() or f"rescan_{secrets.token_hex(4)}"
    with qa_run_context(run_id):
        return _rescan_qa_body(pid, run_id, include_shots)


def _rescan_qa_body(pid: str, run_id: str, include_shots: bool) -> dict:
    bible = _load_bible(pid)
    if not bible:
        raise ValueError("Production Bible 尚不存在，无法重新质检")
    _ensure_bible_contracts(bible)
    shots = _load_shots(pid)
    results_assets: list[dict] = []
    results_shots: list[dict] = []
    budget_hit = False
    for group, kind in (("characters", "character"), ("locations", "location"),
                        ("props", "prop")):
        for entry in bible.get(group, []) or []:
            asset = entry.get("asset") or {}
            local = str(asset.get("local") or "")
            path: str | None = None
            if local:
                try:
                    path = safe_project_path(pid, local)
                except ValueError:
                    path = None
            if not (asset.get("file") and path and os.path.isfile(path)):
                continue
            if run_id and _qa_judges_used(pid, run_id) >= _qa_budget_limit():
                budget_hit = True
                break
            qa = _visual_qa(kind, _entity_contract(bible, kind, entry), path,
                            pid=pid, target_kind=kind, target_id=entry.get("id"),
                            attempt=0)
            asset["qa"] = qa
            asset["qa_rescan_at"] = qa.get("checked_at")
            results_assets.append({"kind": kind, "id": entry.get("id"),
                                   "name": entry.get("name"), "status": qa.get("status")})
            if "qa_budget_exhausted" in (qa.get("critical_violations") or []):
                budget_hit = True
                break
        if budget_hit:
            break
    if include_shots and not budget_hit:
        for shot in shots:
            if shot.get("status") != "done":
                continue
            clip_name = str(shot.get("clip_file") or "clip.mp4")
            try:
                clip_path = safe_project_path(
                    pid, os.path.join("shots", str(shot.get("id")), clip_name))
            except ValueError:
                continue
            if not os.path.isfile(clip_path):
                continue
            if run_id and _qa_judges_used(pid, run_id) >= _qa_budget_limit():
                budget_hit = True
                break
            qa = _audit_video_candidate(pid, bible, shot, clip_path, None)
            shot["video_qa"] = qa
            shot["video_qa_rescan_at"] = qa.get("checked_at")
            results_shots.append({"shot_id": shot.get("id"), "status": qa.get("status")})
            if "qa_budget_exhausted" in (qa.get("critical_violations") or []):
                budget_hit = True
                break
    _save_bible(pid, bible)
    if results_shots:
        _save_shots(pid, shots)
    combined = (*results_assets, *results_shots)
    _qa_log_append(pid, {"action": "rescan", "scope": "rescan",
                         "target_kind": "project", "target_id": pid,
                         "status": "blocked" if budget_hit else
                                   ("passed" if all(item["status"] == "passed"
                                                    for item in combined) else "failed"),
                         "checked_assets": len(results_assets),
                         "checked_shots": len(results_shots),
                         "budget_exhausted": budget_hit})
    return {"run_id": run_id, "assets": results_assets, "shots": results_shots,
            "checked": len(combined),
            "failed": sum(1 for item in combined if item["status"] != "passed"),
            "budget_exhausted": budget_hit,
            "ok": bool(combined) and not budget_hit and all(
                item["status"] == "passed" for item in combined)}


def qa_log_summary(pid: str, limit: int = 200) -> dict:
    """Lightweight snapshot for API responses / polling messages."""
    data = read_qa_log(pid, limit=limit)
    data["budget"] = _qa_budget_limit()
    run_id = _QA_RUN_ID.get()
    if run_id:
        data["current_run"] = {"run_id": run_id, "judges_used": _qa_judges_used(pid, run_id)}
    return data


class DramaRunner:
    """Drives shots through ComfyUI sequentially, one active run per project."""

    def __init__(self):
        self._active: dict[str, threading.Thread] = {}
        self._stop: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    # -- public --
    def start(self, pid: str, shot_ids=None, quality: str = "final") -> str:
        with self._lock:
            if pid in self._active and self._active[pid].is_alive():
                return "already running"
            quality = quality if quality in ("draft", "final") else "final"
            # Publish the queued state before starting the background thread.
            # Otherwise a task polling immediately after `start()` can observe
            # an older completed stage and report success before this run has
            # submitted its first provider request.
            try:
                shots = _load_shots(pid)
                wanted = set(shot_ids or [])
                changed = False
                for shot in shots:
                    if wanted and shot.get("id") not in wanted:
                        continue
                    same_stage_done = (
                        not wanted and shot.get("status") == "done" and
                        (shot.get("quality_stage") or "final") == quality
                    )
                    if same_stage_done:
                        continue
                    shot["status"] = "queued"
                    shot["error"] = None
                    shot["prompt_id"] = None
                    shot["output_video"] = None
                    changed = True
                if changed:
                    _save_shots(pid, shots)
            except Exception as exc:
                print(f"[drama] unable to publish queued shot state: {exc}", flush=True)
            ev = threading.Event()
            self._stop[pid] = ev
            # One QA budget run per generation attempt. The ID is persisted in
            # meta.json so "which run produced this qa_log window" is answerable
            # from the website after a restart.
            run_id = f"runner_{secrets.token_hex(6)}"
            try:
                meta = _load_meta(pid)
                if meta is not None:
                    meta["last_qa_run"] = {"run_id": run_id, "quality": quality,
                                           "started_at": time.time()}
                    _save_meta(pid, meta)
            except Exception as exc:
                print(f"[drama] unable to publish qa run id: {exc}", flush=True)
            t = threading.Thread(target=self._drive,
                                 args=(pid, shot_ids, ev, quality, run_id),
                                 daemon=True, name=f"drama-{pid}")
            self._active[pid] = t
            t.start()
            return "started"

    def stop(self, pid: str) -> str:
        with self._lock:
            ev = self._stop.get(pid)
        if ev:
            ev.set()
            return "stopping"
        return "not running"

    def recover(self):
        """After server restart: harvest or fail shots left in queued/running."""
        if not os.path.isdir(PROJECTS):
            return
        for name in os.listdir(PROJECTS):
            if not re.fullmatch(r"drama_[0-9a-f]{8}", name):
                continue
            shots = _read_json(os.path.join(PROJECTS, name, "shots.json"), [])
            changed = False
            for shot in shots:
                if shot.get("status") in ("queued", "running") and shot.get("prompt_id"):
                    try:
                        h = cc.get_history(shot["prompt_id"])
                    except Exception:
                        h = None
                    item = cc.find_output_video(h) if h else None
                    if item:
                        self._harvest(name, shot, h, item)
                    else:
                        shot["status"] = "error"
                        shot["error"] = "lost_across_restart"
                    changed = True
            if changed:
                _write_json(os.path.join(PROJECTS, name, "shots.json"), shots)

    # -- internals --
    def _harvest(self, pid, shot, history, item):
        shotdir = os.path.join(project_dir(pid), "shots", shot["id"])
        os.makedirs(shotdir, exist_ok=True)
        try:
            quality_stage = shot.get("quality_stage") or "final"
            # Keep debug and final artifacts physically separate. A draft
            # rerun must never overwrite a previously approved final clip or
            # its lossless continuity frame.
            attempt = int(shot.get("attempts") or 1)
            approved_clip = "clip_draft.mp4" if quality_stage == "draft" else "clip.mp4"
            approved_last = "last_frame_draft.png" if quality_stage == "draft" else "last_frame.png"
            clip_name = approved_clip if quality_stage == "draft" else f"clip_candidate_{attempt}.mp4"
            last_name = approved_last if quality_stage == "draft" else f"last_frame_candidate_{attempt}.png"
            candidate_prefix = "draft_" if quality_stage == "draft" else ""
            url = cc.view_url(item["filename"], item.get("subfolder", ""), item.get("type", "output"))
            last = os.path.join(shotdir, last_name)
            with urllib.request.urlopen(url, timeout=120) as r:
                tmp = os.path.join(shotdir, clip_name)
                with open(tmp, "wb") as f:
                    f.write(r.read())
            try:
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", tmp],
                    check=True, timeout=30, capture_output=True, text=True)
                shot["actual_duration"] = round(float(probe.stdout.strip()), 3)
            except (OSError, ValueError, subprocess.SubprocessError):
                shot["actual_duration"] = float(shot.get("effective_duration") or
                                                _effective_duration(shot.get("duration", 5)))
            # Prefer the PNG emitted directly from the decoded H3 frames.  The
            # video is H.264, so extracting a frame from it would add a lossy
            # encode/decode cycle before the image becomes the next shot's
            # first-frame condition.  Older prompts do not have this image node;
            # retain the candidate-frame extraction as a safe fallback.
            direct_last = None
            try:
                direct_items = cc.find_output_images(history)
                if direct_items:
                    # Download the small tail window and use the largest PNG as
                    # a deterministic sharpness proxy.  This avoids selecting a
                    # motion-blurred boundary frame while staying lossless.
                    direct_dir = os.path.join(shotdir, f"{candidate_prefix}continuity_candidates")
                    os.makedirs(direct_dir, exist_ok=True)
                    candidates = []
                    for index, direct_item in enumerate(direct_items):
                        direct_url = cc.view_url(
                            direct_item["filename"], direct_item.get("subfolder", ""),
                            direct_item.get("type", "output"))
                        candidate = os.path.join(direct_dir, f"cand_{index:02d}.png")
                        with urllib.request.urlopen(direct_url, timeout=120) as r, open(candidate, "wb") as f:
                            f.write(r.read())
                        if os.path.getsize(candidate) > 1000:
                            candidates.append(candidate)
                    best = max(candidates, key=os.path.getsize, default=None)
                    if best:
                        shutil.copy2(best, last)
                        direct_last = last
                    shutil.rmtree(direct_dir, ignore_errors=True)
            except Exception as exc:
                print(f"[drama] direct continuity PNG unavailable for {shot['id']}: {exc}", flush=True)

            if not direct_last:
                # Smart last-frame fallback: extract 5 candidates from the final
                # second and keep the sharpest PNG (avoids motion blur).
                candidates_dir = os.path.join(shotdir, f"{candidate_prefix}lf_candidates")
                os.makedirs(candidates_dir, exist_ok=True)
                subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-1.0",
                     "-i", tmp, "-vf", "fps=5", "-frames:v", "5",
                     os.path.join(candidates_dir, "cand_%02d.png")],
                    check=True, timeout=60)
                best_cand = None
                best_score = -1.0
                for cand_name in sorted(os.listdir(candidates_dir)):
                    cand_path = os.path.join(candidates_dir, cand_name)
                    if not cand_name.endswith(".png"):
                        continue
                    try:
                        # Use file size as a simple sharpness proxy (sharper =
                        # more detail = larger PNG).
                        score = float(os.path.getsize(cand_path))
                        if score > best_score:
                            best_score = score
                            best_cand = cand_path
                    except Exception:
                        continue
                if best_cand and os.path.isfile(best_cand):
                    shutil.copy2(best_cand, last)
                else:
                    # Fallback: single frame at -0.15s (original behaviour).
                    subprocess.run(
                        ["ffmpeg", "-y", "-loglevel", "error", "-sseof", "-0.15",
                         "-i", tmp, "-frames:v", "1", "-update", "1", last],
                        check=True, timeout=60)
                try:
                    shutil.rmtree(candidates_dir, ignore_errors=True)
                except Exception:
                    pass
            if quality_stage == "draft":
                shot["status"] = "done"
                shot["output_video"] = item
                shot["last_frame_draft"] = last_name
                shot["clip_file"] = clip_name
                return True
            prev = next((item for item in _load_shots(pid)
                         if item.get("index") == shot.get("index", 0) - 1), None)
            previous_tail = None
            if prev and prev.get("last_frame"):
                candidate = os.path.join(project_dir(pid), "shots", prev.get("id", ""), prev["last_frame"])
                if os.path.isfile(candidate):
                    previous_tail = candidate
            qa = _audit_video_candidate(pid, _load_bible(pid), shot,
                                        os.path.join(shotdir, clip_name), previous_tail)
            shot["video_qa"] = qa
            candidates = list(shot.get("video_candidates") or [])
            candidates.append({"attempt": attempt, "clip": os.path.relpath(os.path.join(shotdir, clip_name), project_dir(pid)),
                               "last_frame": os.path.relpath(os.path.join(shotdir, last_name), project_dir(pid)),
                               "qa": qa, "created_at": time.time()})
            shot["video_candidates"] = candidates[-10:]
            if qa.get("status") != "passed":
                max_attempts = _consistency_attempts("shot_attempts", 2)
                if attempt < max_attempts:
                    _record_video_qa_retry(pid, shot, qa, attempt)
                violations = [str(v) for v in (qa.get("critical_violations") or [])]
                budget_hit = "qa_budget_exhausted" in violations
                if attempt >= max_attempts:
                    # Budget exhausted: do not carry a stale correction into a
                    # future manual retry; qa_patch_history keeps it visible.
                    shot["qa_prompt_patch"] = None
                shot["status"] = "qa_retry" if attempt < max_attempts else "blocked"
                shot["error"] = (
                    ("质检预算耗尽（max_qa_calls_per_run），已停止调用质检模型；请在系统配置调大预算后重试"
                     if budget_hit else
                     "最终成片未通过视觉一致性质检，准备自动重试")
                    if attempt < max_attempts else
                    ("最终成片未通过视觉一致性质检：质检预算耗尽（max_qa_calls_per_run），请调整配置后重试"
                     if budget_hit else
                     "最终成片未通过视觉一致性质检，已阻断下游连续性"
                     + (f"（{violations[0][:120]}）" if violations else "")))
                shot["output_video"] = None
                return False
            os.replace(os.path.join(shotdir, clip_name), os.path.join(shotdir, approved_clip))
            os.replace(os.path.join(shotdir, last_name), os.path.join(shotdir, approved_last))
            shot["status"] = "done"
            shot["output_video"] = item
            shot["last_frame"] = approved_last
            shot["clip_file"] = approved_clip
            shot["qa_prompt_patch"] = None
            return True
        except Exception as e:
            shot["status"] = "blocked"
            shot["error"] = f"成片候选提取或一致性质检失败: {e}"
            return False

    def _drive(self, pid, shot_ids, stop_ev: threading.Event, quality: str = "final",
               run_id: str | None = None):
        meta = _load_meta(pid)
        bible = _load_bible(pid)
        shots = _load_shots(pid)
        quality = quality if quality in ("draft", "final") else "final"
        render_resolution, render_steps = _generation_profile(meta or {}, quality)
        ctx_token = None
        qa_token = _QA_RUN_ID.set(run_id or f"runner_{secrets.token_hex(6)}")
        try:
            import studio_store

            ctx_token = studio_store.set_current_user_id((meta or {}).get("user_id"))
        except Exception:
            pass
        wanted = set(shot_ids) if shot_ids else None
        retry_after_qa: str | None = None
        try:
            if any("split_reason" not in s for s in shots):
                _stamp_split_reasons(shots)
                _save_shots(pid, shots)
            for shot in sorted(shots, key=lambda s: s["index"]):
                if stop_ev.is_set():
                    break
                if wanted is not None and shot["id"] not in wanted:
                    continue
                if (shot["status"] == "done" and not wanted and
                        (shot.get("quality_stage") or "final") == quality):
                    continue
                raw_prev = next((s for s in shots if s["index"] == shot["index"] - 1), None)
                # Never let a low-resolution debug clip become the continuity
                # source for a final render (or the reverse). Stage mismatches
                # start from the target shot's own reference/anchor contract.
                prev = raw_prev if raw_prev and (
                    raw_prev.get("quality_stage") or "final") == quality else None
                cont_ref = None
                continuity_cfg = (meta or {}).get("continuity") or {}
                direct_limit = int(continuity_cfg.get("direct_tail_limit", 2) or 2)
                boundary_mode = _continuity_boundary_mode(prev, shot, direct_limit)
                prev_last_local = None
                prev_frame_name = ((prev or {}).get("last_frame_draft") if quality == "draft"
                                   else (prev or {}).get("last_frame"))
                if prev and prev_frame_name:
                    candidate = safe_project_path(
                        pid, os.path.join("shots", prev["id"], prev_frame_name))
                    if os.path.isfile(candidate):
                        prev_last_local = candidate
                identity_boundary = _continuity_identity_boundary(prev, shot)
                target_contract_changes = bool(prev and (
                    set(prev.get("character_ids") or []) != set(shot.get("character_ids") or []) or
                    set(prev.get("props") or []) != set(shot.get("props") or [])))
                can_reuse_tail = _can_reuse_previous_tail(prev, shot, boundary_mode)
                # Direct reuse is deliberately short-lived. It is also forbidden
                # whenever cast/props change: an I2V first frame cannot introduce a
                # missing person or move an existing person to another seat. The
                # target shot must receive a clean composition in that case.
                if can_reuse_tail and prev_last_local:
                    # continuity frame must live in ComfyUI input dir
                    path = prev_last_local
                    if os.path.isfile(path):
                        # Never reuse a fixed ComfyUI input filename here.  The
                        # upload endpoint is intentionally `overwrite=false`,
                        # so a regenerated upstream clip would otherwise leave
                        # the downstream shot bound to its old last frame.
                        frame_version = os.stat(path).st_mtime_ns
                        up = cc.upload_file_path(path, f"{prev['id']}_last_{frame_version}.png",
                                                subfolder=f"h3_frontend/{pid}")
                        cont_ref = f"{up.get('subfolder', '')}/{up['name']}"
                extra_refs = []                        # per-shot pose/keyframe references
                for kf_index, kf_path in enumerate(shot.get("keyframes") or []):
                    path = safe_project_path(pid, kf_path)
                    if os.path.isfile(path):
                        frame_version = os.stat(path).st_mtime_ns
                        up = cc.upload_file_path(path, f"{shot['id']}_kf{kf_index}_{frame_version}.png",
                                                subfolder=f"h3_frontend/{pid}")
                        extra_refs.append({
                            "role": "shot_keyframe",
                            "file": f"{up.get('subfolder', '')}/{up['name']}",
                            "source": "shot_keyframe",
                        })
                shot["seed"] = secrets.randbits(48)
                shot["quality_stage"] = quality
                shot["generation_resolution"] = list(render_resolution)
                shot["generation_steps"] = render_steps
                shot["attempts"] = int(shot.get("attempts", 0)) + 1
                w, h = render_resolution
                duration = float(shot["duration"])
                steps = render_steps

                # -- Anchored keyframe pre-generation --
                # The previous decoded tail is only a pose/composition reference for
                # the image provider.  H3 receives the newly reconstructed PNG, which
                # breaks the lossy video->video feedback chain.
                composed_keyframe_ref = None
                # Draft renders are the prompt/debug loop and must reach H3
                # quickly.  The image-provider anchor reconstruction is an
                # expensive preflight step (and therefore makes ComfyUI look
                # idle while a shot is still queued).  Keep that quality gate
                # for final renders only; draft continuity uses the normal
                # H3 reference/tail contract and never waits on image upscaling.
                anchored = (quality != "draft" and
                            continuity_cfg.get("anchor_keyframes", True))
                # A scene/cast/prop boundary starts from a target-owned clean
                # composition. For camera-only reframes, the previous tail remains
                # useful as an image-edit source because the identity contract is
                # unchanged.
                needs_anchor = boundary_mode in ("restore", "reframe", "independent")
                provider_ready = ig.image_gen_available("image_client")
                if anchored and needs_anchor and provider_ready:
                    for anchor_attempt in range(_consistency_attempts("anchor_attempts", 2)):
                        try:
                            fresh_target_anchor = boundary_mode == "independent"
                            anchor_source = None if fresh_target_anchor else prev_last_local
                            anchor_mode = "independent" if fresh_target_anchor else boundary_mode
                            kf_path = generate_composed_keyframe(
                                pid, bible, shot, w, h, anchor_source,
                                force=anchor_attempt > 0, continuity_mode=anchor_mode)
                            if kf_path and os.path.isfile(kf_path):
                                frame_version = os.stat(kf_path).st_mtime_ns
                                up = cc.upload_file_path(
                                    kf_path, f"{shot['id']}_composed_kf_{frame_version}.png",
                                    subfolder=f"h3_frontend/{pid}")
                                composed_keyframe_ref = f"{up.get('subfolder', '')}/{up['name']}"
                                shot["composed_keyframe"] = os.path.basename(kf_path)
                                break
                        except Exception as e:
                            print(f"[drama] composed keyframe failed for {shot['id']}: {e}", flush=True)

                # A local pixel repair is safe for a quality/camera reset, but it
                # cannot introduce a newly appearing character or prop.  Never
                # use the old tail as a substitute for those immutable Bible refs.
                if (anchored and boundary_mode in ("restore", "reframe") and
                        not composed_keyframe_ref and prev_last_local and
                        not target_contract_changes):
                    local_path = _generate_local_tail_repair(
                        pid, shot, w, h, prev_last_local)
                    if local_path:
                        frame_version = os.stat(local_path).st_mtime_ns
                        up = cc.upload_file_path(
                            local_path, f"{shot['id']}_local_repair_{frame_version}.png",
                            subfolder=f"h3_frontend/{pid}")
                        composed_keyframe_ref = f"{up.get('subfolder', '')}/{up['name']}"
                        shot["composed_keyframe"] = os.path.basename(local_path)
                        boundary_mode = "local_repair"

                # A reframe/quality reset must never silently fall back to the
                # degraded tail that triggered it. Stop here and let the durable
                # task expose the provider error for a safe retry.
                # A manually reviewed/generated anchor is a durable first-frame
                # input. Upload it here so a preflight anchor task is not merely
                # cosmetic; H3 must actually receive it as Picture 1.
                prebuilt_anchor_ref = None
                saved_anchor = shot.get("anchor_keyframe") or {}
                saved_anchor_local = saved_anchor.get("local")
                if (saved_anchor.get("status", "ready") == "ready" and saved_anchor_local):
                    try:
                        saved_anchor_path = safe_project_path(pid, saved_anchor_local)
                        if os.path.isfile(saved_anchor_path):
                            frame_version = os.stat(saved_anchor_path).st_mtime_ns
                            up = cc.upload_file_path(
                                saved_anchor_path,
                                f"{shot['id']}_prebuilt_kf_{frame_version}.png",
                                subfolder=f"h3_frontend/{pid}")
                            prebuilt_anchor_ref = f"{up.get('subfolder', '')}/{up['name']}"
                    except (OSError, ValueError) as exc:
                        print(f"[drama] saved anchor upload failed for {shot['id']}: {exc}",
                              flush=True)

                if (anchored and boundary_mode in ("restore", "reframe") and
                        not composed_keyframe_ref and
                        not prebuilt_anchor_ref):
                    shot["status"] = "error"
                    shot["error"] = (
                        "连续性锚点修复失败，已阻止使用劣化尾帧继续级联；请重试本镜头"
                        if provider_ready else
                        "图片 Provider 不可用，已阻止使用劣化尾帧继续级联"
                    )
                    shot["continuity_mode"] = boundary_mode
                    _save_shots(pid, shots)
                    continue

                # Prefer the clean reconstructed anchor. Direct continuity is a
                # fail-safe only when the image provider is unavailable/fails.
                effective_first_frame = composed_keyframe_ref or cont_ref or prebuilt_anchor_ref
                # Expose the actual policy rather than the preliminary classifier:
                # a cast/prop transition is an independent target composition even
                # when the old classifier called it a reframe.
                continuity_mode = boundary_mode
                shot["continuity_mode"] = continuity_mode
                shot["continuity_depth"] = (
                    int((prev or {}).get("continuity_depth") or 0) + 1
                    if boundary_mode == "direct" else
                    (1 if boundary_mode == "local_repair" else 0)
                )

                # I2VA provides the strongest visual continuity lock. The native H3
                # ImageToVideo node accepts one first-frame anchor plus optional
                # immutable reference images, so pose/keyframe and Bible references
                # must not force a downgrade to Ref2VA. Ref2VA remains the safe
                # fallback only when no usable first-frame anchor exists.
                use_first_frame = bool(effective_first_frame)
                if use_first_frame:
                    ff_source = (f"anchor_{boundary_mode}" if composed_keyframe_ref
                                 else "direct_lossless_tail" if cont_ref
                                 else "prebuilt_anchor")
                    if not composed_keyframe_ref and not prebuilt_anchor_ref:
                        # Do not expose a stale image-model anchor from an older
                        # generation as if it were the current unchanged tail.
                        shot["anchor_keyframe"] = None
                    if shot.get("prompt_locked"):
                        prompt = shot["prompt"]
                        if (shot.get("locked_prompt_mode") not in (None, "i2v") or
                                not str(prompt or "").startswith("For the target video")):
                            shot["status"] = "error"
                            shot["error"] = "用户确认稿与实际 I2V 模式不匹配，已阻止旧模板覆盖，请重新确认提示词"
                            _save_shots(pid, shots)
                            continue
                    else:
                        prompt = build_shot_prompt_i2v(bible, shot)
                        draft_zh = build_shot_prompt_zh_i2v(bible, shot)
                        if quality == "draft" or int(shot.get("attempts") or 0) > 1:
                            # The debug pass must get to ComfyUI without two
                            # serial LLM quality-pass calls.  The deterministic
                            # H3 prompt is already persisted by shot planning;
                            # the final pass applies the full enhancement.
                            shot["prompt_zh"] = draft_zh
                        else:
                            prompt = _enhance_default_shot_prompt(
                                pid, bible, shot, prompt, "i2v", draft_zh=draft_zh)
                        if int(shot.get("attempts") or 0) > 1:
                            prompt = _append_identity_contract(pid, bible, shot, prompt, "i2v")
                    # Keep the exact first-frame file as Picture 1 while adding
                    # the current Production Bible character images as Picture
                    # 2..N.  The local H3 I2V node treats these as immutable
                    # identity references without repainting Picture 1.
                    identity_refs = []
                    for ref in _keyframe_reference_paths(pid, bible, shot):
                        if ref.get("role") != "character":
                            continue
                        frame_version = os.stat(ref["path"]).st_mtime_ns
                        up = cc.upload_file_path(
                            ref["path"],
                            f"{shot['id']}_identity_{ref['target_id']}_{frame_version}.png",
                            subfolder=f"h3_frontend/{pid}")
                        identity_refs.append({
                            "role": "character_identity",
                            "target_id": ref["target_id"],
                            "file": f"{up.get('subfolder', '')}/{up['name']}",
                            "source": "production_bible",
                        })
                    # H3 accepts additional image references alongside Picture 1.
                    # Keep the first frame as the hard temporal anchor, then append
                    # both Bible identity images and user-provided shot keyframes.
                    i2v_refs = [*identity_refs, *extra_refs]
                    if i2v_refs and "Additional immutable" not in prompt:
                        identity_lines = [
                            f"<Picture {i + 2}> is the exact identity, face, hair and wardrobe of "
                            f"character {ref['target_id']} and must be preserved."
                            for i, ref in enumerate(identity_refs)
                        ]
                        keyframe_offset = 2 + len(identity_refs)
                        keyframe_lines = [
                            f"<Picture {keyframe_offset + i}> is a locked shot pose/composition "
                            "reference; preserve its spatial relationship and physical geometry."
                            for i, _ref in enumerate(extra_refs)
                        ]
                        prompt += "\nAdditional immutable identity references: " + "; ".join(identity_lines) \
                            if identity_lines else ""
                        if keyframe_lines:
                            prompt += "\nAdditional immutable shot references: " + "; ".join(keyframe_lines)
                    shot["prompt"] = prompt
                    if not shot.get("prompt_locked"):
                        shot["prompt_zh"] = shot.get("auto_prompt_zh") or draft_zh
                    shot["generation_mode"] = (f"i2v_anchor_{continuity_mode}"
                                               if composed_keyframe_ref
                                               else "i2v_direct_lossless_tail")
                    shot["first_frame_ref"] = effective_first_frame
                    ref_pictures = [{"picture_idx": 1, "role": "first_frame",
                                     "file": effective_first_frame, "source": ff_source}]
                    ref_pictures.extend({
                        "picture_idx": i + 2, **ref
                    } for i, ref in enumerate(i2v_refs))
                    shot["ref_pictures"] = ref_pictures
                    if (quality == "final" and shot.get("qa_prompt_patch")
                            and not shot.get("prompt_locked")):
                        # Previous video QA verdict: the deterministic builder
                        # produced this line from repair_directives only.
                        prompt = f"{prompt} {shot['qa_prompt_patch']}"
                        shot["prompt"] = prompt
                    graph = cc.build_t2v_graph(
                        prompt, w, h, duration, shot["seed"], steps,
                        first_frame=effective_first_frame,
                        reference_images=[ref["file"] for ref in i2v_refs],
                        prefix=f"video/MiniMax_H3_{shot['id']}")
                    op_label = (f"adaptive {continuity_mode} anchor" if composed_keyframe_ref
                                else "direct lossless tail + immutable refs" if i2v_refs
                                else "direct lossless tail")
                    operation = f"MiniMax H3 I2VA ({op_label})"
                    parameters = {
                        "width": w, "height": h, "duration": duration,
                        "steps": steps, "seed": shot["seed"],
                        "first_frame": effective_first_frame,
                    }
                else:
                    if shot.get("prompt_locked") and shot.get("prompt"):
                        # locked prompt text is kept, but the reference pictures are
                        # ALWAYS rebuilt from the bible so a lock can never drop refs
                        prompt = shot["prompt"]
                        _, ref_pictures = build_shot_prompt(bible, shot, cont_ref, extra_refs)
                        shot["ref_pictures"] = ref_pictures
                    else:
                        prompt, ref_pictures = build_shot_prompt(bible, shot, cont_ref, extra_refs)
                        draft_zh, _ = build_shot_prompt_zh(
                            bible, shot, cont_ref, extra_refs)
                        if quality == "draft" or int(shot.get("attempts") or 0) > 1:
                            shot["prompt_zh"] = draft_zh
                        else:
                            prompt = _enhance_default_shot_prompt(
                                pid, bible, shot, prompt, "r2v", ref_pictures, draft_zh)
                        if int(shot.get("attempts") or 0) > 1:
                            prompt = _append_identity_contract(pid, bible, shot, prompt, "r2v")
                        shot["prompt"], shot["ref_pictures"] = prompt, ref_pictures
                        shot["prompt_zh"] = shot.get("auto_prompt_zh") or draft_zh
                    shot["generation_mode"] = "r2v"
                    shot["first_frame_ref"] = None
                    if (quality == "final" and shot.get("qa_prompt_patch")
                            and not shot.get("prompt_locked")):
                        prompt = f"{prompt} {shot['qa_prompt_patch']}"
                        shot["prompt"] = prompt
                    graph = cc.build_r2v_graph(
                        prompt, w, h, duration, shot["seed"], steps,
                        ref_images=[r["file"] for r in ref_pictures], ref_image_size="match",
                        prefix=f"video/MiniMax_H3_{shot['id']}")
                    operation = "MiniMax H3 Ref2VA"
                    parameters = {
                        "width": w, "height": h, "duration": duration,
                        "steps": steps, "seed": shot["seed"],
                        "ref_image_size": "match",
                    }
                # Keep the selected quality stage and the exact effective
                # render profile in the durable request audit.  This makes it
                # possible to distinguish a fast debug submission from the
                # final render even after the worker has finished.
                parameters["quality"] = quality
                parameters["quality_stage"] = quality
                shot["request_snapshot"] = {
                    "captured_at": time.time(),
                    "capture_source": "exact_submission",
                    "client_id": "drama-runner",
                    "operation": operation,
                    "parameters": parameters,
                    "references": [dict(r) for r in ref_pictures],
                    # I2V can only receive one first-frame image.  Preserve the
                    # immutable Bible references that were fed to the image model
                    # while composing that frame, so the audit does not make a
                    # re-framed character look like it was omitted.
                    "anchor_references": [
                        dict(r) for r in ((shot.get("anchor_keyframe") or {}).get("references") or [])
                    ],
                    "prompt": prompt,
                    "graph": graph,
                }
                backoff = 1
                for _ in range(5):
                    try:
                        shot["prompt_id"] = cc.queue_prompt(graph, "drama-runner")
                        shot["request_snapshot"]["prompt_id"] = shot["prompt_id"]
                        break
                    except Exception as e:
                        backoff = min(backoff * 2, 30)
                        shot["error"] = str(e)
                        time.sleep(backoff)
                else:
                    shot["status"] = "error"
                    _save_shots(pid, shots)
                    continue
                shot["status"] = "running"
                _save_shots(pid, shots)
                deadline = time.time() + 40 * 60
                while time.time() < deadline:
                    try:
                        hst = cc.get_history(shot["prompt_id"])
                    except Exception:
                        hst = None
                    if hst:
                        item = cc.find_output_video(hst)
                        if item:
                            accepted = self._harvest(pid, shot, hst, item)
                            if not accepted and shot.get("status") == "qa_retry":
                                retry_after_qa = shot["id"]
                            break
                        st = hst.get("status", {})
                        if st.get("status_str") == "error" or st.get("completed") is False:
                            msgs = st.get("messages", [])
                            err = ""
                            for m in msgs:
                                if isinstance(m, list) and m and m[0] == "execution_error":
                                    err = (m[1] or {}).get("exception_message", "")
                            shot["status"] = "error"
                            shot["error"] = err or "execution failed"
                            break
                    time.sleep(3)
                else:
                    shot["status"] = "error"
                    shot["error"] = "timeout (40 min)"
                _save_shots(pid, shots)
                if retry_after_qa:
                    break
        except Exception as e:  # runner must never kill the server
            import traceback
            traceback.print_exc()
        finally:
            _QA_RUN_ID.reset(qa_token)
            if ctx_token is not None:
                try:
                    import studio_store

                    studio_store.reset_current_user(ctx_token)
                except Exception:
                    pass
            meta = _load_meta(pid)
            if meta:
                meta["stage"] = "generating"
                _save_meta(pid, meta)
            with self._lock:
                self._active.pop(pid, None)
            if retry_after_qa and not stop_ev.is_set():
                # Let the current worker leave the active registry first; the
                # retry uses a new seed and a freshly rebuilt bridge anchor.
                threading.Timer(0.25, lambda: self.start(pid, [retry_after_qa], quality)).start()

    def retry(self, pid: str, shot_id: str) -> str:
        shots = _load_shots(pid)
        shot = next((s for s in shots if s["id"] == shot_id), None)
        if shot is None:
            raise ValueError("unknown shot")
        if shot.get("output_video"):      # archive previous attempt
            old = shot["output_video"].get("filename")
            if old:
                shotdir = os.path.join(project_dir(pid), "shots", shot_id)
                os.makedirs(shotdir, exist_ok=True)
        shot["status"] = "pending"
        shot["error"] = None
        shot["output_video"] = None
        shot["last_frame"] = None
        _save_shots(pid, shots)
        return self.start(pid, [shot_id])


RUNNER = DramaRunner()


# --------------------------------------------------------------------------
# stage 5: compose (ffmpeg concat + optional subtitle burn-in, audio kept)
# --------------------------------------------------------------------------

_COMPOSE_LOCK = threading.Lock()
_COMPOSE_STATE: dict[str, dict] = {}


def _run_ff(args, timeout=600):
    return subprocess.run(["ffmpeg", "-y", "-loglevel", "error"] + args,
                          check=True, timeout=timeout, capture_output=True)


def _probe_video_duration(path: str, fallback: float) -> float:
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            check=True, timeout=30, capture_output=True, text=True)
        return round(float(probe.stdout.strip()), 3)
    except (OSError, ValueError, subprocess.SubprocessError):
        return float(fallback)


def _srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def compose_project(pid: str, subtitles: bool, burn_in: bool) -> dict:
    with _COMPOSE_LOCK:
        if _COMPOSE_STATE.get(pid, {}).get("status") == "running":
            return {"status": "already running"}
        _COMPOSE_STATE[pid] = {"status": "running"}
    threading.Thread(target=_compose_drive, args=(pid, subtitles, burn_in),
                     daemon=True, name=f"compose-{pid}").start()
    return {"status": "started"}


def compose_status(pid: str) -> dict:
    return _COMPOSE_STATE.get(pid, {"status": "idle"})


def _compose_drive(pid, subtitles, burn_in):
    try:
        meta = _load_meta(pid)
        shots = sorted([s for s in _load_shots(pid) if s["status"] == "done"
                        and s.get("output_video")], key=lambda s: s["index"])
        if not shots:
            raise RuntimeError("no completed shots to compose")
        clips = []
        for shot in shots:
            shotdir = os.path.join(project_dir(pid), "shots", shot["id"])
            os.makedirs(shotdir, exist_ok=True)
            clip = os.path.join(shotdir, "clip.mp4")
            # A draft-only shot has no final clip and must not be silently
            # promoted into the exported film. If a final clip already exists,
            # the current draft status still points at that approved artifact.
            if (shot.get("quality_stage") or "final") == "draft" and not os.path.isfile(clip):
                continue
            if not os.path.isfile(clip):
                item = shot["output_video"]
                url = cc.view_url(item["filename"], item.get("subfolder", ""), item.get("type", "output"))
                with urllib.request.urlopen(url, timeout=300) as r, open(clip, "wb") as f:
                    f.write(r.read())
            shot["actual_duration"] = _probe_video_duration(
                clip, shot.get("actual_duration") or shot.get("effective_duration") or
                shot.get("duration", MIN_SHOT_SECONDS))
            clips.append(clip)
        if not clips:
            raise RuntimeError("no completed final shots to compose")
        pdir = project_dir(pid)
        concat_raw = os.path.join(pdir, "concat_raw.mp4")
        concat_txt = os.path.join(pdir, "concat.txt")
        with open(concat_txt, "w") as f:
            f.write("".join(f"file '{c}'\n" for c in clips))
        try:   # same-pipeline clips usually concat bit-exactly
            _run_ff(["-f", "concat", "-safe", "0", "-i", concat_txt, "-c", "copy", concat_raw])
        except subprocess.CalledProcessError:
            uniform = []
            w, h = meta.get("resolution", [864, 480])
            for i, c in enumerate(clips):
                u = os.path.join(pdir, f"uniform_{i:02d}.mp4")
                _run_ff(["-i", c, "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                         "-pix_fmt", "yuv420p",
                         "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
                         "-r", "24", "-c:a", "aac", "-b:a", "192k", "-ar", "32000", u])
                uniform.append(u)
            with open(concat_txt, "w") as f:
                f.write("".join(f"file '{c}'\n" for c in uniform))
            _run_ff(["-f", "concat", "-safe", "0", "-i", concat_txt, "-c", "copy", concat_raw])

        final = os.path.join(pdir, "final.mp4")
        srt_path = os.path.join(pdir, "final.srt")
        if subtitles:
            _write_srt(pid, shots, srt_path)
        if subtitles and burn_in:
            font = next((f for f in FONT_CANDIDATES if os.path.exists(f)), None)
            force = (":force_style='FontName=Noto Sans CJK SC,FontSize=20,Outline=2,Shadow=1,"
                     "MarginV=24'") if font else ""
            srt_arg = srt_path.replace("\\", "/").replace(":", "\\:").replace("'", "’")
            _run_ff(["-i", concat_raw, "-vf", f"subtitles={srt_arg}{force}",
                     "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-pix_fmt", "yuv420p",
                     "-c:a", "copy", final])
        else:
            _run_ff(["-i", concat_raw, "-c", "copy", final])

        meta["stage"] = "composed"
        meta["compose"] = {"subtitles": bool(subtitles), "burn_in": bool(burn_in)}
        _save_meta(pid, meta)
        _COMPOSE_STATE[pid] = {"status": "done", "final": "final.mp4",
                               "srt": "final.srt" if subtitles else None}
    except Exception as e:
        import traceback
        traceback.print_exc()
        _COMPOSE_STATE[pid] = {"status": "error", "error": str(e)}


def _write_srt(pid, shots, srt_path):
    t = 0.0
    cues = []
    for shot in shots:
        lines = shot.get("dialogue", [])
        actual = float(shot.get("actual_duration") or shot.get("effective_duration") or
                       shot.get("duration", MIN_SHOT_SECONDS))
        planned = float(shot.get("effective_duration") or shot.get("duration") or actual)
        events = [e for e in shot.get("timeline", []) if e.get("type") == "dialogue"]
        if len(events) == len(lines) and planned > 0:
            scale = actual / planned
            for i, (line, event) in enumerate(zip(lines, events)):
                start = t + min(actual, float(event.get("start", 0.2)) * scale)
                end = t + min(actual, float(event.get("end", actual)) * scale)
                if end <= start:
                    end = min(t + actual, start + 0.4)
                cues.append((line.get("line_no", i + 1), start, end,
                             line.get("text", "")))
        elif lines:
            weights = [estimate_speech_seconds(line.get("text", "")) for line in lines]
            usable, cursor = max(0.4, actual - 0.4), 0.2
            factor = usable / max(sum(weights), 0.1)
            for i, (line, weight) in enumerate(zip(lines, weights)):
                start = t + cursor
                cursor += weight * factor
                end = min(t + actual, t + cursor)
                cues.append((line.get("line_no", i + 1), start, end,
                             line.get("text", "")))
        t += actual
    cues.sort(key=lambda c: c[1])
    with open(srt_path, "w", encoding="utf-8") as f:
        for n, (_, s, e, text) in enumerate(cues, 1):
            f.write(f"{n}\n{_srt_time(s)} --> {_srt_time(e)}\n{text}\n\n")
