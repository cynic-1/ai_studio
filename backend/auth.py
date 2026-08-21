from __future__ import annotations

import contextvars
import hmac
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status

import studio_store as legacy_store

# Use ContextVar instead of global state to prevent user leakage across concurrent requests
_current_user_var: contextvars.ContextVar[dict | None] = contextvars.ContextVar("_current_user", default=None)


def _token_from_request(request: Request) -> tuple[str, bool]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), False
    return (
        request.cookies.get("h3_session")
        or request.cookies.get("h3_token")
        or "",
        True,
    )


def current_user(request: Request) -> dict:
    token, cookie_auth = _token_from_request(request)
    user = legacy_store.resolve_session(token) if token else None
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="请先登录")
    request.state.user = user
    request.state.cookie_auth = cookie_auth
    _current_user_var.set(user)
    # Also set legacy global for backward compatibility with non-async code paths
    # but the ContextVar is the authoritative source for concurrent safety
    try:
        legacy_store.set_current_user(user)
    except Exception:
        pass
    return user


User = Annotated[dict, Depends(current_user)]


def require_admin(user: User) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


AdminUser = Annotated[dict, Depends(require_admin)]


def csrf_guard(request: Request) -> None:
    """Double-submit CSRF check for cookie-authenticated writes.

    Legacy bearer clients do not need a CSRF token. SameSite cookies remain a
    useful first line of defence; this explicit check protects deployments
    placed behind a reverse proxy as well.
    """
    _, cookie_auth = _token_from_request(request)
    if not cookie_auth:
        return
    cookie = request.cookies.get("h3_csrf", "")
    header = request.headers.get("x-csrf-token", "")
    if not cookie or not header or not hmac.compare_digest(cookie, header):
        raise HTTPException(status_code=403, detail="安全令牌需要更新，系统将自动恢复；如仍失败请重新登录")
