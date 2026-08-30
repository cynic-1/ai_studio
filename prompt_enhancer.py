"""Prompt enhancement for MiniMax H3, following the official h3-prompt-writing skill.

Primary path: an LLM (Anthropic-compatible Messages API) rewrites the user's raw
request using the official reference guides as its rulebook:
  - T2VA / I2VA / L2VA / FL2VA -> base-en.txt
  - Ref2VA               -> references/ref-en.txt

Fallback path (no LLM reachable): a deterministic template builder that still
packs the user text into the official field structure.

Config resolution (first complete source wins, so a key never pairs with a
foreign base_url):
  1. process env H3_LLM_BASE_URL / H3_LLM_API_KEY / H3_LLM_MODEL
  2. .env file next to this file (same three keys)
  3. ANTHROPIC_* env / Claude Code settings.json fallback
"""

import base64
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

import ai_config
from h3_capabilities import CONTRACT_VERSION, validate_prompt, validate_request

SKILL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "official_skill")
ENV_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def _read_skill(name: str) -> str:
    with open(os.path.join(SKILL_DIR, name), "r", encoding="utf-8") as f:
        return f.read()


# --------------------------------------------------------------------------
# LLM configuration
# --------------------------------------------------------------------------

def _parse_env_file() -> dict:
    out = {}
    try:
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                v = v.strip().strip("'\"")
                if k.strip():
                    out[k.strip()] = v
    except OSError:
        pass
    return out


def _claude_code_settings() -> dict:
    path = os.path.expanduser("~/.claude/settings.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("env", {})
    except Exception:
        return {}


def _source(env: dict, base_key: str, key_keys: tuple, model_key: str,
            model_default: str = "") -> dict | None:
    """A config source is only used when it provides base_url AND api_key."""
    base = (env.get(base_key) or "").rstrip("/")
    key = next((env.get(k) for k in key_keys if env.get(k)), "")
    model = env.get(model_key) or model_default
    if base and key:
        return {"base_url": base, "api_key": key, "model": model}
    return None


def legacy_llm_config() -> dict:
    """Resolve base_url / api_key / model from legacy env/.env fallbacks."""
    cc = _claude_code_settings()
    cfg = (
        _source(os.environ, "H3_LLM_BASE_URL",
                ("H3_LLM_API_KEY",), "H3_LLM_MODEL")
        or _source(_parse_env_file(), "H3_LLM_BASE_URL",
                   ("H3_LLM_API_KEY",), "H3_LLM_MODEL")
        or _source(os.environ, "ANTHROPIC_BASE_URL",
                   ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"), "ANTHROPIC_MODEL")
        or _source(cc, "ANTHROPIC_BASE_URL",
                   ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"), "ANTHROPIC_MODEL",
                   model_default="claude-sonnet-4-5")
    )
    return cfg or {"base_url": "", "api_key": "", "model": ""}


def llm_config(operation_key: str | None = None) -> dict:
    """Resolve the LLM provider and optional per-operation model override."""
    try:
        import studio_store

        route = ai_config.get(operation_key) if operation_key else {}
        if not isinstance(route, dict):
            route = {}
        content_mode = route.get("content_mode", "normal")
        if content_mode == "adult":
            provider_id = route.get("adult_provider_id") or route.get("provider_id")
            model_override = route.get("adult_model") or route.get("model")
        else:
            provider_id = route.get("provider_id")
            model_override = route.get("model")
        cfg = studio_store.active_provider("llm", provider_id=provider_id)
        if cfg:
            return {
                "base_url": cfg.get("base_url", ""),
                "api_key": cfg.get("api_key", ""),
                "model": model_override or cfg.get("model", ""),
                "provider_id": cfg.get("id"),
                "extra": cfg.get("extra", {}),
                "content_mode": content_mode,
            }
    except Exception:
        pass
    return legacy_llm_config()


def llm_available(operation_key: str | None = None) -> bool:
    cfg = llm_config(operation_key)
    return bool(cfg["base_url"] and cfg["api_key"])


def _llm_protocols(cfg: dict, provider_extra: dict) -> list[str]:
    protocol = str(provider_extra.get("protocol", "auto") or "auto").lower()
    if protocol in {"anthropic", "anthropic_messages", "messages"}:
        return ["anthropic"]
    if protocol in {"openai", "openai_chat", "openai_chat_completions", "chat_completions"}:
        return ["openai"]
    if protocol in {"responses", "openai_responses"}:
        return ["responses"]
    # DeepSeek's /anthropic relay is Anthropic-compatible. OpenSand and newer
    # reasoning gateways commonly expose the OpenAI Responses API first.
    return ["anthropic", "responses", "openai"] if "/anthropic" in cfg.get("base_url", "") else ["responses", "openai", "anthropic"]


def _request_body_overrides(provider_extra: dict) -> dict:
    """Return provider-specific, non-secret JSON fields for compatible APIs.

    Some OpenAI-compatible providers expose useful controls outside the shared
    API surface.  For example, DashScope accepts ``enable_thinking`` to keep a
    visual QA call in its fast, non-thinking mode.  Keeping these fields on the
    provider avoids hard-coding one vendor into the drama pipeline.
    """
    value = provider_extra.get("request_body") or {}
    return dict(value) if isinstance(value, dict) else {}


def _response_text(data: dict, protocol: str) -> str:
    if protocol == "responses":
        if isinstance(data.get("output_text"), str) and data["output_text"].strip():
            return data["output_text"].strip()
        parts = []
        for item in data.get("output", []) or []:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            for block in item.get("content", []) or []:
                if isinstance(block, dict) and block.get("type") in {"output_text", "text"}:
                    parts.append(str(block.get("text", "")))
        return "\n".join(parts).strip()
    if protocol == "openai":
        choices = data.get("choices") or []
        if choices:
            content = (choices[0].get("message") or {}).get("content", "")
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                return "\n".join(str(item.get("text", "")) for item in content
                                   if isinstance(item, dict)).strip()
    else:
        parts = [block.get("text", "") for block in data.get("content", [])
                 if isinstance(block, dict) and block.get("type") == "text"]
        return "\n".join(parts).strip()
    return ""


def _sse_text(stream_lines, protocol: str) -> str:
    """Accumulate the assistant answer from an SSE stream (OpenAI chat,
    OpenAI Responses, Anthropic Messages event shapes).

    Streaming is what keeps long drama-directing calls alive: without it both
    the client read timeout and the relay's gateway see one silent request,
    and ~50 tok/s generations of 10k+ tokens die at HTTP 408 after minutes.
    """
    parts: list[str] = []
    for raw in stream_lines:
        line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else raw.strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue  # "event:"/"id:" bookkeeping lines
        body = line[5:].strip()
        if body == "[DONE]":
            break
        try:
            event = json.loads(body)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("error"):
            raise RuntimeError("LLM 流式返回错误：" +
                               json.dumps(event["error"], ensure_ascii=False)[:200])
        etype = str(event.get("type") or "")
        if protocol == "openai":
            choices = event.get("choices") or []
            if choices:
                content = (choices[0].get("delta") or {}).get("content")
                if isinstance(content, str):
                    parts.append(content)
                elif isinstance(content, list):
                    parts.extend(str(item.get("text", "")) for item in content
                                 if isinstance(item, dict))
        elif protocol == "responses":
            if etype == "response.output_text.delta":
                parts.append(str(event.get("delta") or ""))
        else:  # anthropic messages
            if etype == "content_block_delta":
                delta = event.get("delta") or {}
                if delta.get("type") == "text":
                    parts.append(str(delta.get("text") or ""))
            elif etype == "message_stop":
                break
    return "".join(parts).strip()


def _read_llm_response(response, protocol: str) -> str:
    """Decode one LLM HTTP response as SSE when it streams, JSON otherwise.

    Some compatible providers ignore ``stream:true`` and answer with plain
    JSON; falling back keeps them working instead of reporting empty text."""
    ctype = (response.headers.get("Content-Type") or "").lower()
    if "text/event-stream" in ctype or "stream" in ctype:
        return _sse_text(response, protocol)
    return _response_text(json.loads(response.read()), protocol)


def _call_llm(system: str, user: str, operation_key: str | None = None) -> str:
    # Support Anthropic Messages, OpenAI Chat Completions, and OpenAI Responses.
    # Auto mode makes a root Base URL use Responses first, while a Base URL
    # containing /anthropic keeps the existing behavior.
    cfg = llm_config(operation_key)
    opts = ai_config.llm_call_options()
    provider_extra = cfg.get("extra") or {}
    timeout = _as_float(provider_extra.get("timeout", opts.get("timeout", 180)), 180)
    max_tokens = provider_extra.get("max_tokens", opts.get("max_tokens"))
    headers = dict(opts.get("extra_headers") or {})
    headers.update(provider_extra.get("headers") or {})
    protocols = _llm_protocols(cfg, provider_extra)
    last_error = None

    for index, protocol in enumerate(protocols):
        try:
            default_path = {
                "responses": "/v1/responses",
                "openai": "/v1/chat/completions",
                "anthropic": "/v1/messages",
            }[protocol]
            endpoint_path = str(provider_extra.get("endpoint_path") or
                                (default_path if protocol != "anthropic"
                                 else opts.get("endpoint_path", default_path)))
            if not endpoint_path.startswith("/"):
                endpoint_path = "/" + endpoint_path
            base_url = cfg["base_url"].rstrip("/")
            if base_url.endswith("/v1") and endpoint_path.startswith("/v1/"):
                endpoint_path = endpoint_path[3:]

            if protocol == "responses":
                payload = {
                    "model": cfg["model"], "instructions": system,
                    "input": user,
                }
                request_headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {cfg['api_key']}",
                }
                if isinstance(max_tokens, int) and max_tokens > 0:
                    payload["max_output_tokens"] = max_tokens
            elif protocol == "openai":
                payload = {
                    "model": cfg["model"],
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                }
                request_headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {cfg['api_key']}",
                }
                if isinstance(max_tokens, int) and max_tokens > 0:
                    payload["max_tokens"] = max_tokens
            else:
                payload = {
                    "model": cfg["model"], "system": system,
                    "messages": [{"role": "user", "content": user}],
                }
                request_headers = {
                    "Content-Type": "application/json",
                    "x-api-key": cfg["api_key"],
                    "authorization": f"Bearer {cfg['api_key']}",
                    "anthropic-version": "2023-06-01",
                }
                if isinstance(max_tokens, int) and max_tokens > 0:
                    payload["max_tokens"] = max_tokens
            payload.update(_request_body_overrides(provider_extra))
            request_headers.update(headers)
            if protocol == "openai":
                # Long JSON generations take minutes; stream so every token is
                # traffic (no idle sockets for gateways or the read timeout to
                # kill). A provider's ``request_body`` can still force false.
                payload.setdefault("stream", True)
            req = urllib.request.Request(
                base_url + endpoint_path, data=json.dumps(payload).encode(),
                headers={**request_headers, "Accept": "text/event-stream"})
            with urllib.request.urlopen(req, timeout=timeout) as response:
                out = _read_llm_response(response, protocol)
            if not out:
                raise RuntimeError("LLM returned empty text")
            return out
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError,
                RuntimeError, json.JSONDecodeError) as exc:
            last_error = exc
            # Auto mode may be a protocol mismatch (502/404/405/415/422), so
            # try the other standard protocol once before surfacing the error.
            code = getattr(exc, "code", None)
            if index + 1 >= len(protocols) or (code is not None and code not in {400, 404, 405, 415, 422, 502, 503}):
                raise
    raise last_error or RuntimeError("LLM request failed")


def vision_available(operation_key: str = "drama_visual_qa") -> bool:
    """Whether a separately routed multimodal judge is configured.

    Keeping this distinct from prompt rewriting is intentional: a text-only
    writer must never silently become the final visual-quality gate.
    """
    return llm_available(operation_key)


def _image_data_url(path: str, max_edge: int = 768) -> str:
    """Encode a compact visual-QA copy without changing the source asset.

    A QA request may contain one candidate plus seven high-resolution reference
    PNGs. Sending those originals as Base64 can exceed compatible API request
    limits (DashScope returns HTTP 413).  A 768px JPEG is sufficient for the
    identity, wardrobe and layout checks performed here, while the original
    full-resolution image stays on disk for H3 generation.
    """
    try:
        edge = max(256, min(2048, int(max_edge)))
    except (TypeError, ValueError):
        edge = 768
    try:
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path,
             "-vf", f"scale={edge}:{edge}:force_original_aspect_ratio=decrease",
             "-frames:v", "1", "-q:v", "5", "-f", "image2", "-vcodec", "mjpeg", "pipe:1"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
        )
        if len(result.stdout) > 100:
            payload = base64.b64encode(result.stdout).decode("ascii")
            return f"data:image/jpeg;base64,{payload}"
    except (OSError, subprocess.SubprocessError):
        pass
    ext = os.path.splitext(path)[1].lower()
    mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(ext, "image/png")
    with open(path, "rb") as handle:
        payload = base64.b64encode(handle.read()).decode("ascii")
    return f"data:{mime};base64,{payload}"


def call_vision_json(system: str, user: str, image_paths: list[str],
                     operation_key: str = "drama_visual_qa") -> dict:
    """Call an OpenAI/Anthropic compatible vision model and require JSON output.

    The three protocol payloads are deliberately built here rather than in the
    drama pipeline, so the provider routing and fallback semantics remain the
    same as the normal LLM client.
    """
    cfg = llm_config(operation_key)
    if not (cfg.get("base_url") and cfg.get("api_key")):
        raise RuntimeError("视觉质检模型未配置")
    opts = ai_config.get(operation_key)
    provider_extra = cfg.get("extra") or {}
    timeout = _as_float(provider_extra.get("timeout", opts.get("timeout", 120)), 120)
    max_images = max(1, int(opts.get("max_images", 8) or 8))
    max_image_edge = opts.get("max_image_edge", 768)
    paths = [path for path in image_paths if path and os.path.isfile(path)][:max_images]
    if not paths:
        raise ValueError("视觉质检没有可用图片")
    images = [_image_data_url(path, max_image_edge) for path in paths]
    headers = dict(opts.get("extra_headers") or {})
    headers.update(provider_extra.get("headers") or {})
    last_error = None
    for index, protocol in enumerate(_llm_protocols(cfg, provider_extra)):
        try:
            default_path = {"responses": "/v1/responses", "openai": "/v1/chat/completions",
                            "anthropic": "/v1/messages"}[protocol]
            endpoint_path = str(provider_extra.get("endpoint_path") or default_path)
            if not endpoint_path.startswith("/"):
                endpoint_path = "/" + endpoint_path
            base_url = cfg["base_url"].rstrip("/")
            if base_url.endswith("/v1") and endpoint_path.startswith("/v1/"):
                endpoint_path = endpoint_path[3:]
            if protocol == "responses":
                content = [{"type": "input_text", "text": user}]
                content.extend({"type": "input_image", "image_url": image} for image in images)
                payload = {"model": cfg["model"], "instructions": system,
                           "input": [{"role": "user", "content": content}]}
                request_headers = {"Content-Type": "application/json",
                                   "Authorization": f"Bearer {cfg['api_key']}"}
            elif protocol == "openai":
                # DashScope's OpenAI-compatible VL examples place image blocks
                # before the question.  Keeping that order also avoids an
                # intermittent "no images provided" judgement on multi-image
                # QA requests, despite valid Base64 image URLs.
                content = [{"type": "image_url", "image_url": {"url": image}}
                           for image in images]
                content.append({"type": "text", "text": user})
                payload = {"model": cfg["model"], "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ], "response_format": {"type": "json_object"}}
                request_headers = {"Content-Type": "application/json",
                                   "Authorization": f"Bearer {cfg['api_key']}"}
            else:
                content = [{"type": "text", "text": user}]
                for image in images:
                    header, encoded = image.split(",", 1)
                    mime = header.split(";")[0].split(":", 1)[1]
                    content.append({"type": "image", "source": {"type": "base64",
                                    "media_type": mime, "data": encoded}})
                payload = {"model": cfg["model"], "system": system,
                           "messages": [{"role": "user", "content": content}]}
                request_headers = {"Content-Type": "application/json", "x-api-key": cfg["api_key"],
                                   "authorization": f"Bearer {cfg['api_key']}",
                                   "anthropic-version": "2023-06-01"}
            payload.update(_request_body_overrides(provider_extra))
            request_headers.update(headers)
            req = urllib.request.Request(base_url + endpoint_path,
                                         data=json.dumps(payload).encode(), headers=request_headers)
            with urllib.request.urlopen(req, timeout=timeout) as response:
                data = json.loads(response.read())
            text = _response_text(data, protocol)
            parsed = json.loads(_clean_llm_output(text))
            if not isinstance(parsed, dict):
                raise ValueError("视觉质检模型未返回 JSON 对象")
            return parsed
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError,
                RuntimeError, ValueError, json.JSONDecodeError) as exc:
            last_error = exc
            code = getattr(exc, "code", None)
            if index + 1 >= len(_llm_protocols(cfg, provider_extra)) or (
                    code is not None and code not in {400, 404, 405, 415, 422, 502, 503}):
                raise
    raise last_error or RuntimeError("视觉质检请求失败")


def _clean_llm_output(text: str) -> str:
    """Strip code fences / leading commentary the model may add."""
    text = text.strip()
    text = re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
    text = re.sub(r"\n?```\s*$", "", text)
    return text.strip()


def _as_float(value, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


# --------------------------------------------------------------------------
# System prompts built from the official skill
# --------------------------------------------------------------------------

_COMMON_RULES = """
CORE PURPOSE — EXPAND, DON'T REFORMAT:
The user's raw input is a SPARSE IDEA, not a prompt. Your job is to EXPAND it into a complete, detail-rich, directly executable H3 prompt. The official guide mandates this: for T2VA "you may add scene, character, action, and sound details that remain consistent with the user's intent"; for Ref2VA "make detailed_description as detailed and explicit as possible". A rewrite that merely restructures the user's own words is a FAILURE. Enrich every dimension, faithfully:
1. Visual style & look: open [Shot 1] with a concrete style (Live-action cinematic / 3D CG / 2D-animated / claymation / watercolor / vintage film …) plus lighting design, color palette, lens characteristics (anamorphic flare, shallow depth of field, film grain) and atmosphere. If the user named a style, keep it.
2. Subjects: (base modes) full appearance — apparent age, gender, hairstyle, wardrobe, accessories, expression, posture; identities stay consistent across all shots. (Ref2VA: OVERRIDDEN by the REFERENCE FIDELITY rules below — appearance comes from the reference pixels, never from invented words.)
3. Environment & props: specific setting, time of day, weather, set dressing and key props with material/texture detail.
4. Action choreography: decompose each requested action into observable micro-actions, reactions and physical cause-effect along the timeline.
5. Camera language: give every shot a framing (wide / medium / close-up / extreme close-up / POV) and camera motion in the official vocabulary (motion type + amplitude + speed); each cut must introduce new information.
6. Sound design: diegetic sound synchronized to each visible action; the ambient bed goes in overall_soundscape; non_diegetic_music is described by instrumentation, tempo, rhythm and dynamics whenever music serves the piece (N/A only for intended silence).
7. Dialogue & lyrics: preserve the user's exact words in their original language inside <d>[Language] ...</d>, with speaker IDs plus voice/tone/pace description.
8. Shot structure: one well-developed shot for <=5s; 2-3 shots with strictly increasing in-duration cut timestamps for longer requests.
Length targets: about 250-450 English words of body for base modes at 5s (scale up with duration and shot count); 350-500 words for Ref2VA detailed_description. Sparse input must still reach these targets through invented-but-consistent detail.

OUTPUT RULES (strict):
- Output ONLY the final prompt text. No explanations, no headings outside the format, no code fences.
- Write all descriptive sections in English. Keep dialogue, lyrics, and visible on-screen text in their ORIGINAL language, wrapped in <d>[Language] ...</d> exactly as the guide shows (e.g. <d>[Chinese] 你好。</d>).
- Match the shot timeline to the requested duration; cut timestamps must be strictly increasing and inside the duration.
- Expanding scene/character/action/sound detail is REQUIRED; inventing reference ASSETS that were not provided is FORBIDDEN — use exactly the reference labels given below.
- Every sentence must describe something visible or audible; no meta commentary, but rich description is mandatory.
"""


_EXTRA_TECHNIQUES = """
LOCAL FIELD-TESTED TECHNIQUES (advisory; never override the official skill):
- The prompt is an EXECUTION SCHEDULE, not just a description: bind every action and sound to the timeline. Multi-action requests must be segmented into shots with timestamps; an unsegmented single shot stretches and loses rhythm.
- Negative constraints are free and effective: close the description body with a short exclusion list matching the request (e.g. "No text, no logos, no watermarks, no cross-dissolves, no handheld shake."). When the camera must stay still, state prohibitions explicitly ("locked static shot, no push-in, no cuts").
- Visible text uses absolute literal matching: any word that must be readable on screen is printed as a complete phrase in double quotes, followed by "spelled exactly as written"; unspecified text degenerates into garbled glyph textures.
- Schedule sound to the second: key diegetic sounds fire at the exact moment their visible cause happens; an empty sound plan makes the engine emit random ambience.
- Reference assets get ONE declared task each: in Ref2VA, state each <Picture i>/<Video k>/<Audio j>'s functional role once, and do NOT re-describe in words the appearance/texture the reference already shows — let the image carry identity and surface, spend words on motion, camera, lighting change and sound.
"""

_ZEPHYR_CINEMA_RULES = """
ZEPHYR-STYLE CINEMA RULES (from a viral AI short-drama case study, 1.3M views in hours):
- PHYSICS THROUGH BODIES, NOT CAPTIONS: "the robot punches the monster" is a caption, not direction. Describe what force does to a body — mass, momentum, recoil, consequence (hair blown back by recoil while hands stay firm on the controls; heavy strides that visibly shake the ground; dust kicked up at the moment of impact). Every impact needs a visible physical reaction inside the same shot.
- PERSONALITY REGISTER: when the request names a character trait (calm, arrogant, playful, unbothered), let it drive the action register — an unbothered character stays relaxed while alarms blare, an arrogant one moves unhurried before a decisive hit. The model renders the emotional register you name.
- SCALE AND REVEAL: introduce large objects by scale before revealing their occupant; establish who a character is first, and what she can do second.
- ANCHOR POINTS: for hard or physically impossible choreography, dictate only 2-4 anchor states (start pose, the hit/transition, end state) and let the model invent the in-between motion. Over-specifying every frame of a stunt fights the model; baking the pose into a reference image beats describing it.
- NEGATIVE SPACE + EXCLUSIONS: environment-heavy shots keep large empty areas and close with explicit constraints ("no other characters, no text, no logos, no watermarks") instead of cluttering the frame.
- LOCKED LOOK: when a style line, color grade or lens language already exists, repeat it verbatim instead of re-inventing lighting per shot.
"""

_REF_FIDELITY_RULES = """
REFERENCE FIDELITY — THE CARDINAL RULE OF Ref2VA (overrides expansion rule 2):
- Identity comes ONLY from the reference pixels. subject_definitions must read "<Subject N> is the person/object shown in <Picture i>" plus at most a functional role taken from the user's request (e.g. "the dancer", "the speaker").
- NEVER invent or state appearance words for a referenced subject: no clothing, hairstyle, hair color, age, body type, facial features, accessories — unless the user explicitly wrote them in the raw request. One invented word that disagrees with the photo (e.g. writing "hoodie" when the photo shows a t-shirt) makes the model blend text over image and the person's likeness collapses.
- detailed_description: refer to <Subject N> for identity; spend ALL invented enrichment on action choreography, camera language, lighting, environment and sound. The environment/style MAY be newly invented; the subject's body, face and outfit MAY NOT.
- retention_analysis: for every subject use fully_preserved with the explicit clause "appearance, hairstyle and clothing exactly as in <Picture i>, no wardrobe change".
- If the user's raw request itself describes the subject with words that may conflict with the image (e.g. naming different clothes), keep ONLY the user's action/style words and drop the conflicting appearance words.
"""


def _system_for_mode(mode: str) -> str:
    skill_key = "r2v" if mode == "r2v" else "t2v"
    if mode in ("t2v", "i2v", "i2v_ref", "l2v", "fl2v", "fl2v_ref"):
        guide = _read_skill("base-en.txt")
        mode_note = {
            "t2v": "This task is T2VA (pure text to video+audio). No keyframe instruction line; start directly with the three core fields (integrated_multimodal_description, overall_soundscape, non_diegetic_music).",
            "i2v": "This task is I2VA (first-frame image to video+audio). The user's reference image is <Picture 1>, the actual first frame at 0.00 seconds of [Shot 1]. Start with the I2VA instruction line from the guide, then the three core fields. Develop forward from the image; preserve the image's subjects, clothing, composition and scene.",
            "i2v_ref": "This task is I2VA with identity references. <Picture 1> is the actual first frame at 0.00 seconds; the additional <Picture N> images are immutable identity references. Start with the I2VA instruction line, preserve the opening composition, and use the extra pictures only to keep identity, clothing and scene details consistent.",
            "l2v": "This task is L2VA (last-frame image to video+audio). The user's reference image is <Picture 1>, the actual final frame at the requested duration. Start with the L2VA alignment line from the guide, infer a plausible opening, and make the action and camera path converge exactly to the supplied last frame.",
            "fl2v": "This task is FL2VA (first + last frame to video+audio). Picture 1 is the opening frame, Picture 2 is the ending frame. Start with the FL2VA alignment instruction line from the guide (Picture 1 at 0.00s, Picture 2 at the final timestamp equal to the duration), then the three core fields. Prefer a single shot describing the continuous path between the frames.",
            "fl2v_ref": "This task is FL2VA with identity references. <Picture 1> is the opening frame, <Picture 2> is the ending frame, and <Picture N> after those are immutable identity references. Start with the FL2VA alignment line, preserve both keyframes, and use the extra pictures only to maintain identity and scene continuity.",
        }[mode]
        builtin = ("You are the MiniMax H3 official prompt-writing skill. Rewrite the user's raw video idea into "
                   "a professional H3 prompt that strictly follows the official guide below.\n\n"
                   f"TASK MODE: {mode_note}\n{_COMMON_RULES}\n\n"
                   f"=== OFFICIAL GUIDE (base modes) ===\n{guide}\n\n"
                   f"{_EXTRA_TECHNIQUES}\n\n{_ZEPHYR_CINEMA_RULES}")
    else:
        guide = _read_skill("ref-en.txt")
        # slim the shared-format annex: sections 4.2-4.7 + cases carry the format
        # value; 1-3 overlap with the ref guide and only inflate the system prompt
        base_full = _read_skill("base-en.txt")
        base_bits = "### 4.2" + base_full.split("### 4.2", 1)[1] if "### 4.2" in base_full else base_full
        builtin = ("You are the MiniMax H3 official prompt-writing skill. Rewrite the user's raw request into a "
                   "professional full-reference (Ref2VA) H3 prompt with the six sections in order: "
                   "subject_definitions, summary, retention_analysis, detailed_description, overall_soundscape, "
                   "non_diegetic_music — strictly following the official guide below.\n\n"
                   "TASK MODE: Ref2VA full-reference generation. The reference assets and their fixed labels are given "
                   "in the user message. Tie every <Subject N> to its source <Picture i>/<Video k>/<Audio j>. "
                   "If an image only defines a character/scene/style, fold it into the matching <Subject N> definition "
                   "instead of giving it its own standalone role, UNLESS the user asks it to be a keyframe/first frame.\n"
                   f"{_COMMON_RULES}\n\n{_REF_FIDELITY_RULES}\n\n"
                   f"=== OFFICIAL GUIDE (full-reference mode) ===\n{guide}\n\n"
                   f"=== SHARED FORMAT REFERENCE (shots / camera / dialogue) ===\n{base_bits}\n\n"
                   f"{_EXTRA_TECHNIQUES}\n\n{_ZEPHYR_CINEMA_RULES}")
    try:
        import studio_store

        guide = studio_store.skill_guide(skill_key, guide)
        if skill_key == "r2v":
            base_bits = studio_store.skill_shared_guide(skill_key, base_bits)
        if mode in ("t2v", "i2v", "i2v_ref", "l2v", "fl2v", "fl2v_ref"):
            builtin = ("You are the MiniMax H3 official prompt-writing skill. Rewrite the user's raw video idea into "
                       "a professional H3 prompt that strictly follows the official guide below.\n\n"
                       f"TASK MODE: {mode_note}\n{_COMMON_RULES}\n\n"
                       f"=== OFFICIAL GUIDE (base modes) ===\n{guide}\n\n"
                       f"{_EXTRA_TECHNIQUES}\n\n{_ZEPHYR_CINEMA_RULES}")
        else:
            builtin = ("You are the MiniMax H3 official prompt-writing skill. Rewrite the user's raw request into a "
                       "professional full-reference (Ref2VA) H3 prompt with the six sections in order: "
                       "subject_definitions, summary, retention_analysis, detailed_description, overall_soundscape, "
                       "non_diegetic_music — strictly following the official guide below.\n\n"
                       "TASK MODE: Ref2VA full-reference generation. The reference assets and their fixed labels are given "
                       "in the user message. Tie every <Subject N> to its source <Picture i>/<Video k>/<Audio j>. "
                       "If an image only defines a character/scene/style, fold it into the matching <Subject N> definition "
                       "instead of giving it its own standalone role, UNLESS the user asks it to be a keyframe/first frame.\n"
                       f"{_COMMON_RULES}\n\n{_REF_FIDELITY_RULES}\n\n"
                       f"=== OFFICIAL GUIDE (full-reference mode) ===\n{guide}\n\n"
                       f"=== SHARED FORMAT REFERENCE (shots / camera / dialogue) ===\n{base_bits}\n\n"
                       f"{_EXTRA_TECHNIQUES}\n\n{_ZEPHYR_CINEMA_RULES}")
        return studio_store.skill_system_prompt(
            skill_key,
            builtin,
            {"mode": mode, "mode_note": mode_note if "mode_note" in locals() else "",
             "guide": guide, "base_bits": base_bits if "base_bits" in locals() else ""},
        )
    except Exception:
        return builtin


def _user_message(mode: str, user_prompt: str, duration: float,
                  ref_images: list[dict], ref_videos: list[dict],
                  ref_audios: list[dict], extra: str) -> str:
    lines = [f"Requested video duration: {duration} seconds."]
    if ref_images or ref_videos or ref_audios:
        lines.append("Reference assets provided by the user (labels are fixed by connection order):")
        ref_start = 2 if mode == "i2v_ref" else 3 if mode == "fl2v_ref" else 1
        for i, img in enumerate(ref_images, ref_start):
            note = f" — user note: {img['note']}" if img.get("note") else ""
            lines.append(f"- <Picture {i}>: image file \"{img['name']}\"{note}")
        video_audio_index = 0
        for k, vid in enumerate(ref_videos, 1):
            note = f" — user note: {vid['note']}" if vid.get("note") else ""
            lines.append(f"- <Video {k}>: reference video \"{vid['name']}\"{note}")
            if vid.get("use_audio"):
                video_audio_index += 1
                lines.append(
                    f"- <Audio {video_audio_index}>: enabled synchronized audio track from <Video {k}>")
        for j, aud in enumerate(ref_audios, video_audio_index + 1):
            note = f" — user note: {aud['note']}" if aud.get("note") else ""
            lines.append(f"- <Audio {j}>: reference audio \"{aud['name']}\"{note}")
    lines.append("")
    lines.append("User's raw request (may be in Chinese; rewrite descriptive parts into English, keep dialogue/lyrics/visible text in the original language):")
    lines.append('"""')
    lines.append(user_prompt.strip())
    lines.append('"""')
    lines.append("This raw request is intentionally sparse. EXPAND it into a full, vivid, detail-rich prompt "
                 "following the expansion directives and length targets — the user explicitly wants enrichment, "
                 "not a reformatting of their own words.")
    if extra.strip():
        lines.append(f"Additional user constraints: {extra.strip()}")
    return "\n".join(lines)


def _skill_user_message(mode: str, user_prompt: str, duration: float,
                        ref_images: list[dict], ref_videos: list[dict],
                        ref_audios: list[dict], extra: str) -> str:
    default = _user_message(mode, user_prompt, duration,
                            ref_images, ref_videos, ref_audios, extra)
    skill_key = "r2v" if mode == "r2v" else "t2v"
    ref_lines = []
    ref_start = 2 if mode == "i2v_ref" else 3 if mode == "fl2v_ref" else 1
    for i, img in enumerate(ref_images, ref_start):
        note = f" — user note: {img['note']}" if img.get("note") else ""
        ref_lines.append(f"- <Picture {i}>: image file \"{img['name']}\"{note}")
    video_audio_index = 0
    for k, vid in enumerate(ref_videos, 1):
        note = f" — user note: {vid['note']}" if vid.get("note") else ""
        ref_lines.append(f"- <Video {k}>: reference video \"{vid['name']}\"{note}")
        if vid.get("use_audio"):
            video_audio_index += 1
            ref_lines.append(f"- <Audio {video_audio_index}>: enabled synchronized audio track from <Video {k}>")
    for j, aud in enumerate(ref_audios, video_audio_index + 1):
        note = f" — user note: {aud['note']}" if aud.get("note") else ""
        ref_lines.append(f"- <Audio {j}>: reference audio \"{aud['name']}\"{note}")
    try:
        import studio_store

        return studio_store.skill_user_message(
            skill_key,
            default,
            {
                "mode": mode,
                "user_prompt": user_prompt.strip(),
                "duration": str(duration),
                "extra": extra.strip(),
                "ref_assets": "\n".join(ref_lines),
            },
        )
    except Exception:
        return default


# --------------------------------------------------------------------------
# Rule-based fallback (no LLM)
# --------------------------------------------------------------------------

def _fallback(mode: str, user_prompt: str, duration: float,
              ref_images: list[dict], ref_videos: list[dict],
              ref_audios: list[dict]) -> str:
    body = user_prompt.strip()
    if mode == "r2v":
        defs = []
        ret_lines = []
        for i, img in enumerate(ref_images, 1):
            role = img.get("note") or "a visual reference"
            defs.append(f"<Subject {i}> is the content shown in <Picture {i}> ({role}).")
            ret_lines.append(
                f"<Subject {i}> (appears in [Shot 1]): fully_preserved - appearance, hairstyle and clothing "
                f"exactly as in <Picture {i}>, no wardrobe change.")
        for k, vid in enumerate(ref_videos, 1):
            role = vid.get("note") or "a motion/reference video"
            defs.append(f"<Video {k}> is a reference video ({role}).")
            ret_lines.append(
                f"<Video {k}> (motion and timing reference): weak_reference - its requested motion structure is followed.")
        audio_index = 0
        for k, vid in enumerate(ref_videos, 1):
            if vid.get("use_audio"):
                audio_index += 1
                defs.append(f"<Audio {audio_index}> is the enabled synchronized audio track from <Video {k}>.")
                ret_lines.append(
                    f"<Audio {audio_index}>: reference - its synchronized sound and timing guide the target audio.")
        for j, aud in enumerate(ref_audios, audio_index + 1):
            defs.append(f"<Audio {j}> is a reference audio track.")
            ret_lines.append(f"<Audio {j}>: reference - its audible characteristics guide the target audio.")
        subjects = ", ".join(f"<Subject {i}>" for i in range(1, len(ref_images) + 1))
        ret = "\n".join(ret_lines)
        return (
            "subject_definitions:\n" + ("\n".join(defs) if defs else "N/A") + "\n\n"
            f"summary:\n[reference generation] The target video features {subjects or 'the referenced content'} "
            f"in the scene described by the user, over about {duration:.0f} seconds.\n\n"
            f"retention_analysis:\n{ret if ret else 'N/A'}\n\n"
            "detailed_description:\nThe target video is in a cinematic live-action style with natural lighting.\n"
            f"[Shot 1] {body}\n\n"
            "overall_soundscape:\nNatural ambient sound matching the scene continues throughout the video.\n\n"
            "non_diegetic_music:\nN/A")
    fields = f"integrated_multimodal_description: [Shot 1] {body}"
    if mode in {"i2v", "i2v_ref"}:
        header = ("For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) "
                  "is fully referenced.\n\n")
        fields = (f"integrated_multimodal_description: [Shot 1] The scene opens exactly as shown in <Picture 1>, "
                  f"preserving its subjects, appearance, composition and location. {body}")
        if mode == "i2v_ref" and ref_images:
            fields += " Keep the subjects and environment consistent with the additional identity references " \
                      + ", ".join(f"<Picture {i}>" for i in range(2, len(ref_images) + 2)) + "."
        return header + fields + ("\n\noverall_soundscape:\nNatural ambient sound matching the scene.\n\n"
                                  "non_diegetic_music:\nN/A")
    if mode in {"fl2v", "fl2v_ref"}:
        header = (f"How the reference pictures align with the target video — Picture 1 (from Shot 1) aligns with "
                  f"the 0.00-second mark of the target video; Picture 2 (from Shot 1) aligns with the "
                  f"{duration:.2f}-second mark of the target video.\n\n")
        fields = (f"integrated_multimodal_description: [Shot 1] Starting from the state established by Picture 1, "
                  f"{body} The shot ends exactly on the state established by Picture 2.")
        if mode == "fl2v_ref" and ref_images:
            fields += " Keep identity and environment consistent with the additional references " \
                      + ", ".join(f"<Picture {i}>" for i in range(3, len(ref_images) + 3)) + "."
        return header + fields + ("\n\noverall_soundscape:\nNatural ambient sound matching the scene.\n\n"
                                  "non_diegetic_music:\nN/A")
    if mode == "l2v":
        header = (f"How the reference pictures align with the target video — <Picture 1> (from [Shot 1]) "
                  f"aligns with the {duration:.2f}-second mark of the target video.\n\n")
        fields = (f"integrated_multimodal_description: [Shot 1] {body} The action, camera position, "
                  "subject pose, lighting, and composition gradually converge to the exact final state "
                  "established by <Picture 1>.")
        return header + fields + ("\n\noverall_soundscape:\nNatural ambient sound matching the scene.\n\n"
                                  "non_diegetic_music:\nN/A")
    return fields + ("\n\noverall_soundscape:\nNatural ambient sound matching the scene.\n\n"
                     "non_diegetic_music:\nN/A")


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

def enhance(mode: str, user_prompt: str, duration: float = 5.0,
            ref_images: list[dict] | None = None, ref_videos: list[dict] | None = None,
            ref_audios: list[dict] | None = None, extra: str = "",
            use_llm: bool = True, operation_key: str = "prompt_rewrite") -> dict:
    """Rewrite a raw user prompt into an official H3 prompt.

    Returns {enhanced, engine, notes}.
    """
    ref_images = ref_images or []
    ref_videos = ref_videos or []
    ref_audios = ref_audios or []
    if not user_prompt.strip():
        raise ValueError("prompt is empty")

    video_audio_count = sum(1 for item in ref_videos if item.get("use_audio"))
    keyframe_first = mode in {"i2v", "i2v_ref", "fl2v", "fl2v_ref"}
    keyframe_last = mode in {"l2v", "fl2v", "fl2v_ref"}
    hybrid_refs = mode in {"i2v_ref", "fl2v_ref"}
    request_validation = validate_request(
        mode=mode, duration=duration,
        first_frame=keyframe_first, last_frame=keyframe_last,
        ref_images=len(ref_images) if mode == "r2v" or hybrid_refs else 0,
        ref_videos=len(ref_videos) if mode == "r2v" else 0,
        ref_audios=len(ref_audios) if mode == "r2v" else 0,
    )
    if not request_validation["valid"]:
        raise ValueError("；".join(item["message"] for item in request_validation["errors"]))

    picture_count = (len(ref_images) + (1 if mode == "i2v_ref" else 2 if mode == "fl2v_ref" else 0)
                     if hybrid_refs else len(ref_images) or ({"i2v": 1, "l2v": 1, "fl2v": 2}.get(mode, 0)))

    def result_for(text: str, engine: str, notes: str, **extra_result) -> dict:
        validation = validate_prompt(
            text, mode=mode, duration=duration, ref_images=picture_count,
            ref_videos=len(ref_videos), ref_audios=video_audio_count + len(ref_audios),
        )
        return {
            "enhanced": text, "engine": engine, "notes": notes,
            "validation": validation, "contract_version": CONTRACT_VERSION,
            **extra_result,
        }

    opts = ai_config.prompt_rewrite_options()
    use_llm = bool(use_llm and opts.get("use_llm", True))
    fallback_on_error = bool(opts.get("fallback_on_error", True))

    if use_llm and llm_available(operation_key):
        try:
            t0 = time.time()
            out = _call_llm(_system_for_mode(mode),
                            _skill_user_message(mode, user_prompt, duration,
                                                ref_images, ref_videos, ref_audios, extra),
                            operation_key=operation_key)
            out = _clean_llm_output(out)
            llm_result = result_for(
                out, "llm", "Rewritten by LLM following the official h3-prompt-writing skill.",
                model=llm_config(operation_key)["model"], elapsed=round(time.time() - t0, 1))
            # If LLM output fails contract validation, treat as failure and fallback
            if not llm_result["validation"]["valid"] and fallback_on_error:
                fb = _fallback(mode, user_prompt, duration, ref_images, ref_videos, ref_audios)
                return result_for(
                    fb, "fallback",
                    f"LLM output failed validation ({'; '.join(e['message'] for e in llm_result['validation']['errors'])}); used rule-based template instead.")
            return llm_result
        except Exception as e:  # noqa: BLE001 - fall back gracefully
            if not fallback_on_error:
                raise RuntimeError(f"LLM 提示词改写失败：{e}") from e
            fb = _fallback(mode, user_prompt, duration, ref_images, ref_videos, ref_audios)
            return result_for(
                fb, "fallback", f"LLM rewrite failed ({e}); used rule-based template instead.")

    fb = _fallback(mode, user_prompt, duration, ref_images, ref_videos, ref_audios)
    return result_for(fb, "fallback", "Rule-based template (no LLM configured).")
