"""单用户认证：管理员口令登录 + 会话。

单机版去掉了邮箱验证码与用户体系：固定一个本地用户，账号表继续以 user_id 关联它。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta

from . import config as cfg
from . import db
from .clock import local_now, to_local_iso
from .errors import BadRequestError, RateLimitError
from .ratelimit import SlidingWindow

SESSION_COOKIE = "csu_dk_session"
LOCAL_USER_EMAIL = "local@localhost"
LOGIN_MAX_ATTEMPTS = 10

# 本机部署也可能被同局域网访问，保留一个宽松的失败限流防爆破。
_login_limiter = SlidingWindow(15 * 60 * 1000, LOGIN_MAX_ATTEMPTS)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def local_user() -> dict:
    """单机版固定用户。"""
    return db.upsert_user(LOCAL_USER_EMAIL, to_local_iso(local_now(cfg.config.tz)))


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    user: dict | None = None
    token: str | None = None      # 会话令牌；与用户绑定
    reason: str = ""


def login_with_password(password: object, ip: str = "unknown") -> VerifyResult:
    """校验管理员口令；成功则下发会话 Cookie。"""
    if not cfg.config.admin_password:
        raise BadRequestError("服务端未配置 CSU_DK_ADMIN_PASSWORD，无法登录")
    verdict = _login_limiter.take(ip)
    if not verdict.ok:
        raise RateLimitError(f"登录尝试过于频繁，请 {verdict.retry_after_sec} 秒后再试", verdict.retry_after_sec)

    provided = str(password or "")
    if not hmac.compare_digest(provided.encode(), cfg.config.admin_password.encode()):
        return VerifyResult(False, reason="口令不正确")

    now = local_now(cfg.config.tz)
    user = local_user()
    token = _insert_session(user["id"], now)
    return VerifyResult(True, user=user, token=token)


def _insert_session(user_id: int, now) -> str:
    token = secrets.token_urlsafe(32)
    db.insert_session(
        _sha256(token),
        user_id,
        to_local_iso(now),
        to_local_iso(now + timedelta(days=cfg.config.session_days)),
        "",
    )
    db.touch_user_login(user_id, to_local_iso(now))
    db.trim_sessions(user_id, cfg.config.max_sessions_per_user)
    return token


def resolve_session(token: str | None) -> dict | None:
    if not token:
        return None
    row = db.find_session(_sha256(token))
    if not row:
        return None
    if to_local_iso(local_now(cfg.config.tz)) > row["expires_at"]:
        db.delete_session(row["token_hash"])
        return None
    return db.find_user_by_id(row["user_id"])


def destroy_session(token: str | None) -> None:
    if token:
        db.delete_session(_sha256(token))


def session_cookie_options() -> dict:
    """Cookie 是否仅通过 HTTPS 发送由部署配置决定（本机 HTTP 用 false）。"""
    return {
        "httponly": True,
        "samesite": "lax",
        "path": "/",
        "secure": cfg.config.cookie_secure,
        "max_age": cfg.config.session_days * 86_400,
    }
