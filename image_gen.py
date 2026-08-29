"""gpt-image-2 relay image generation for drama asset building.

OpenAI-compatible POST /v1/images/generations through a user-provided relay
(New-API style). Config keys, read from .env / process env (same parsing as
prompt_enhancer):
  GPT_IMAGE_BASE_URL=https://api.opensand.ai
  GPT_IMAGE_MODEL=gpt-image-2
  GPT_IMAGE_API_KEY=sk-...

Stdlib only (urllib), matching the rest of the project.
"""

import base64
import json
import mimetypes
import os
import secrets
import time
import urllib.error
import urllib.request

import ai_config
import prompt_enhancer as pe


def legacy_image_config() -> dict:
    """Resolve image provider from the legacy .env / process env chain."""
    env = dict(os.environ)
    file_cfg = pe._parse_env_file()
    base = (env.get("GPT_IMAGE_BASE_URL") or file_cfg.get("GPT_IMAGE_BASE_URL") or "").rstrip("/")
    key = env.get("GPT_IMAGE_API_KEY") or file_cfg.get("GPT_IMAGE_API_KEY") or ""
    model = env.get("GPT_IMAGE_MODEL") or file_cfg.get("GPT_IMAGE_MODEL") or "gpt-image-2"
    return {"base_url": base, "api_key": key, "model": model}


def image_config(operation_key: str | None = None) -> dict:
    """Resolve the image provider and optional per-operation model override."""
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
        cfg = studio_store.active_provider("image", provider_id=provider_id)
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
    return legacy_image_config()


def image_gen_available(operation_key: str | None = None) -> bool:
    cfg = image_config(operation_key)
    return bool(cfg["base_url"] and cfg["api_key"])


TRANSIENT_HTTP = {429, 500, 502, 503, 504}


def _as_int(value, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _multipart_body(fields: dict, files: list[dict], file_field: str) -> tuple[bytes, str]:
    """Build the Images Edit multipart payload without adding an SDK dependency."""
    boundary = "----h3studio" + secrets.token_hex(12)
    body = bytearray()

    def add_part(name: str, value: str | bytes, filename: str | None = None,
                 content_type: str | None = None) -> None:
        body.extend(f"--{boundary}\r\n".encode())
        disposition = f'form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{os.path.basename(filename).replace(chr(34), "")}"'
        body.extend(f"Content-Disposition: {disposition}\r\n".encode())
        if content_type:
            body.extend(f"Content-Type: {content_type}\r\n".encode())
        body.extend(b"\r\n")
        body.extend(value if isinstance(value, bytes) else str(value).encode())
        body.extend(b"\r\n")

    for name, value in fields.items():
        if value is not None:
            add_part(name, str(value))
    for index, item in enumerate(files, start=1):
        data = item.get("data")
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ValueError(f"reference image {index} is empty")
        filename = item.get("name") or item.get("filename") or f"reference_{index}.png"
        content_type = item.get("mime_type") or mimetypes.guess_type(filename)[0] or "image/png"
        add_part(file_field, bytes(data), filename, content_type)
    body.extend(f"--{boundary}--\r\n".encode())
    return bytes(body), boundary


def generate_image(prompt: str, out_path: str, size: str | None = None,
                   timeout: int | None = None, retries: int | None = None,
                   reference_images: list[dict] | None = None,
                   operation_key: str = "image_client") -> str:
    """Generate one image and save it to out_path (PNG bytes from b64 or url).

    Transient upstream failures (429 / 5xx / network blips) are retried with
    exponential backoff so the web UI doesn't surface 503/500 on every click.
    """
    cfg = image_config(operation_key)
    if not cfg["base_url"] or not cfg["api_key"]:
        raise RuntimeError("GPT_IMAGE_* not configured in .env")
    opts = ai_config.image_options()
    provider_extra = cfg.get("extra") or {}
    size = size or provider_extra.get("default_size") or opts.get("default_size", "1024x1024")
    timeout = _as_int(timeout if timeout is not None else
                      provider_extra.get("timeout", opts.get("timeout", 240)), 240)
    retries = _as_int(retries if retries is not None else
                      provider_extra.get("retries", opts.get("retries", 3)), 3)
    references = list(reference_images or [])
    endpoint_key = "reference_endpoint_path" if references else "endpoint_path"
    endpoint_default = "/v1/images/edits" if references else "/v1/images/generations"
    endpoint_path = str(provider_extra.get(
        endpoint_key, opts.get(endpoint_key, endpoint_default)) or endpoint_default)
    if not endpoint_path.startswith("/"):
        endpoint_path = "/" + endpoint_path
    base_url = cfg["base_url"].rstrip("/")
    if base_url.endswith("/v1") and endpoint_path.startswith("/v1/"):
        endpoint_path = endpoint_path[3:]
    response_format = str(provider_extra.get(
        "response_format", opts.get("response_format", "b64_json")) or "b64_json")
    fields = {
        "model": cfg["model"], "prompt": prompt, "n": 1,
        "size": size, "response_format": response_format,
    }
    if references:
        reference_field = str(provider_extra.get(
            "reference_field", opts.get("reference_field", "image[]")) or "image[]")
        body, boundary = _multipart_body(fields, references, reference_field)
        content_type = f"multipart/form-data; boundary={boundary}"
    else:
        body = json.dumps(fields).encode()
        content_type = "application/json"
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                base_url + endpoint_path, data=body,
                headers={"Content-Type": content_type,
                         "Authorization": "Bearer " + cfg["api_key"]})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
            items = data.get("data") or []
            if not items:
                raise RuntimeError("image API returned no data: " + str(data)[:300])
            item = items[0]
            if item.get("b64_json"):
                with open(out_path, "wb") as f:
                    f.write(base64.b64decode(item["b64_json"]))
            elif item.get("url"):
                with urllib.request.urlopen(item["url"], timeout=timeout) as r:
                    with open(out_path, "wb") as f:
                        f.write(r.read())
            else:
                raise RuntimeError("image API returned an unexpected payload")
            return out_path
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            if e.code == 403 and any(marker in detail.lower()
                                     for marker in ("quota", "balance", "insufficient")):
                raise RuntimeError(
                    "图像 Provider 额度不足，请充值或切换图像 Provider；本次没有覆盖旧图片。"
                    f" Provider 返回：{detail[:220]}"
                ) from e
            last_err = RuntimeError(f"image API HTTP {e.code}: {detail or e.reason}")
            if e.code in TRANSIENT_HTTP and attempt < retries:
                time.sleep(min(30, 2 ** attempt * 3))
                continue
            raise last_err
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            reason = getattr(e, "reason", None) or e
            last_err = RuntimeError(f"image API unreachable: {reason}")
            if attempt < retries:
                time.sleep(min(30, 2 ** attempt * 3))
                continue
            raise last_err
    raise last_err or RuntimeError("image generation failed")
