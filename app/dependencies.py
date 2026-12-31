"""FastAPI dependency injection utilities."""
from __future__ import annotations

import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass

import aiosqlite
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import get_settings
from app.exceptions import (
    AudienceNotAllowedError,
    DeviceMismatchError,
    DeviceRevokedError,
    LegacyTokenRetiredError,
    ReauthRequiredError,
)
from app.security import decode_token
from app.services import cutover_stats

security_scheme = HTTPBearer()


@dataclass(frozen=True)
class Principal:
    """요청을 인증한 주체. audience 는 'web' | 'device' 다."""

    user_id: str
    email: str
    audience: str
    device_id: str | None = None
    auth_time: int | None = None


async def get_db() -> AsyncGenerator[aiosqlite.Connection, None]:
    """aiosqlite 연결을 yield하는 의존성."""
    settings = get_settings()
    db = await aiosqlite.connect(settings.database_url)
    try:
        await db.execute("PRAGMA foreign_keys=ON")
        db.row_factory = aiosqlite.Row
        yield db
    finally:
        await db.close()


def _unauthorised(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


async def get_principal(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
    db: aiosqlite.Connection = Depends(get_db),
) -> Principal:
    """Bearer 토큰을 Principal 로 해석한다.

    순서: 서명/만료 → type=="access" → audience(없으면 Legacy) → 사용자 존재와
    token_version → device 토큰이면 기기 존재·소유·미폐기.
    """
    try:
        payload = decode_token(credentials.credentials)
    except Exception:
        raise _unauthorised("Invalid token")

    # access 가 아니면(refresh, peer 포함) 일반 API 에서 쓸 수 없다.
    if payload.get("type") != "access":
        raise _unauthorised("Invalid token type")

    audience = payload.get("aud")
    if audience is None:
        cutover_stats.record_legacy_rejection()
        raise LegacyTokenRetiredError()
    if audience not in ("web", "device"):
        raise _unauthorised("Invalid token type")

    user_id = payload.get("sub")
    if user_id is None:
        raise _unauthorised("Invalid token payload")

    cursor = await db.execute(
        "SELECT id, email, token_version FROM users WHERE id = ?", (user_id,)
    )
    row = await cursor.fetchone()
    if row is None:
        raise _unauthorised("User not found")
    if payload.get("tv") != row["token_version"]:
        raise _unauthorised("Token has been invalidated")

    device_id: str | None = None
    if audience == "device":
        device_id = payload.get("device_id")
        if not device_id:
            raise _unauthorised("Invalid token payload")
        cursor = await db.execute(
            "SELECT id FROM devices "
            "WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
            (device_id, user_id),
        )
        if await cursor.fetchone() is None:
            raise DeviceRevokedError()

    auth_time = payload.get("auth_time")
    return Principal(
        user_id=row["id"],
        email=row["email"],
        audience=audience,
        device_id=device_id,
        auth_time=int(auth_time) if auth_time is not None else None,
    )


def require(*audiences: str) -> Callable[..., Awaitable[Principal]]:
    """허용 audience 를 지정하는 의존성 팩토리. 예: Depends(require("device"))."""

    async def _dependency(
        principal: Principal = Depends(get_principal),
    ) -> Principal:
        if principal.audience not in audiences:
            raise AudienceNotAllowedError()
        return principal

    return _dependency


def require_own_device(principal: Principal, device_id: str | None) -> None:
    """본인 검증: device_id 가 토큰의 device_id 와 같아야 한다(아니면 403)."""
    if device_id != principal.device_id:
        raise DeviceMismatchError()


def stepup_remaining_seconds(principal: Principal) -> float:
    """재로그인 없이 step-up 작업을 할 수 있는 남은 시간(초). 음수면 지났다."""
    if principal.auth_time is None:
        return -1
    max_age = get_settings().web_stepup_max_age_seconds
    return principal.auth_time + max_age - time.time()


def require_recent_login(principal: Principal) -> None:
    """step-up: 웹 세션의 실제 로그인(auth_time)이 최근이어야 한다(아니면 401)."""
    if stepup_remaining_seconds(principal) < 0:
        raise ReauthRequiredError()
