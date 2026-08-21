"""Provider model discovery for OpenAI/Anthropic-compatible endpoints."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


DEFAULT_MODELS_PATH = "/v1/models"


def _endpoint(base_url: str, path: str) -> str:
    base = base_url.strip().rstrip("/")
    path = (path or DEFAULT_MODELS_PATH).strip()
    if not path.startswith("/"):
        path = "/" + path
    # Accept both https://host and https://host/v1 as Base URL input. The
    # runtime clients historically expect the former, but model discovery is
    # friendly to both forms.
    if base.endswith("/v1") and path.startswith("/v1"):
        # Strip the /v1 prefix from path to avoid /v1/v1 duplication
        path = path[3:] if len(path) > 3 else "/"
    return base + path


def _model_items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        raw = data.get("data")
        if raw is None:
            raw = data.get("models")
    else:
        raw = data
    if not isinstance(raw, list):
        raise ValueError("模型接口返回中没有 data/models 列表")

    result = []
    seen = set()
    for item in raw:
        if isinstance(item, str):
            model_id = item.strip()
            item = {"id": model_id, "name": model_id}
        elif isinstance(item, dict):
            model_id = str(item.get("id") or item.get("name") or "").strip()
        else:
            continue
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        result.append({
            "id": model_id,
            "name": str(item.get("name") or model_id),
            "owned_by": item.get("owned_by") or item.get("ownedBy"),
            "created": item.get("created"),
            "context_window": item.get("context_window") or item.get("contextWindow"),
        })
    return sorted(result, key=lambda item: item["id"].lower())


def discover_models(base_url: str, api_key: str, *, path: str = DEFAULT_MODELS_PATH,
                    timeout: int = 30) -> list[dict[str, Any]]:
    if not base_url.strip():
        raise ValueError("Base URL 不能为空")
    if not api_key.strip():
        raise ValueError("API Key 不能为空")
    url = _endpoint(base_url, path)
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        # Different OpenAI-compatible gateways use different names. Sending
        # the standard variants keeps discovery compatible without exposing
        # the key anywhere in the response.
        "Authorization": f"Bearer {api_key}",
        "x-api-key": api_key,
        "api-key": api_key,
    })
    try:
        with urllib.request.urlopen(request, timeout=max(1, int(timeout))) as response:
            data = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")[:500]
        except Exception:
            detail = str(exc.reason)
        detail = detail.replace(api_key, "***")
        raise ValueError(f"模型列表请求失败（HTTP {exc.code}）：{detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        detail = str(exc).replace(api_key, "***")
        raise ValueError(f"无法获取模型列表：{detail}") from exc
    return _model_items(data)
