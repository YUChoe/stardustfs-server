"""JWT token management: issue, refresh, revoke."""
from __future__ import annotations

import hashlib
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

import aiosqlite

from app.config import get_settings
from app.exceptions import (
    LegacyTokenRetiredError,
    TokenInvalidError,
)
from app.security import create_access_token, create_refresh_token, decode_token
from app.services import cutover_stats

logger = logging.getLogger(__name__)


def _hash_token(token: str) -> str:
    """Refresh Token을 SHA-256 해시로 변환."""
    return hashlib.sha256(token.encode()).hexdigest()


class TokenService:
    """JWT 토큰 발급, 갱신, 무효화 관리."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    async def create_token_pair(
        self,
        user_id: str,
        audience: str = "web",
        device_id: str | None = None,
        auth_time: int | None = None,
    ) -> dict:
        """Access Token(15분) + Refresh Token 쌍 생성.

        audience 는 'web' 또는 'device'. web 은 실제 로그인 시각(auth_time, 에포크
        초)을 갖는다(없으면 지금). device 는 device_id 가 필요하다. refresh 수명은
        web 이 refresh_token_expire_days, device 가 device_refresh_token_expire_days
        이고 회전해 새로 발급할 때마다 발급 시점부터 다시 센다.

        Returns:
            dict with access_token, refresh_token, token_type, expires_in
        """
        settings = get_settings()
        if audience not in ("web", "device"):
            raise ValueError(f"unsupported audience: {audience}")
        if audience == "device" and not device_id:
            raise ValueError("device audience requires device_id")

        cursor = await self.db.execute(
            "SELECT token_version FROM users WHERE id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            raise TokenInvalidError()

        access_claims: dict = {"sub": user_id, "aud": audience, "tv": row["token_version"]}
        refresh_claims: dict = {
            "sub": user_id, "aud": audience, "jti": uuid.uuid4().hex,
        }
        if audience == "web":
            auth_time = int(time.time()) if auth_time is None else auth_time
            access_claims["auth_time"] = auth_time
            refresh_days = settings.refresh_token_expire_days
            stored_auth_time: str | None = str(auth_time)
        else:
            access_claims["device_id"] = device_id
            refresh_claims["device_id"] = device_id
            refresh_days = settings.device_refresh_token_expire_days
            stored_auth_time = None

        access_token = create_access_token(access_claims)
        refresh_token = create_refresh_token(refresh_claims, expires_days=refresh_days)

        expires_at = datetime.now(timezone.utc) + timedelta(days=refresh_days)
        await self.db.execute(
            "INSERT INTO refresh_tokens "
            "(user_id, token_hash, expires_at, audience, device_id, auth_time) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                user_id, _hash_token(refresh_token), expires_at.isoformat(),
                audience, device_id, stored_auth_time,
            ),
        )
        await self.db.commit()

        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "expires_in": settings.access_token_expire_minutes * 60,
        }

    async def refresh_tokens(self, refresh_token: str) -> dict:
        """Refresh Token 검증 후 새 토큰 쌍 발급. 이전 토큰 무효화(회전).

        새 쌍은 DB 행에 기록된 audience/device_id/auth_time 을 그대로 이어받는다.
        웹 auth_time 은 회전해도 바뀌지 않는다. 재사용 감지 시 해당 사용자의 모든
        토큰을 무효화한다.

        Raises:
            LegacyTokenRetiredError: 컷오버 이전에 발급된 refresh(audience 'legacy')
            TokenInvalidError: 유효하지 않은 토큰, 폐기·삭제된 기기의 refresh
            TokenExpiredError: 만료된 토큰
        """
        payload = decode_token(refresh_token)

        if payload.get("type") != "refresh":
            raise TokenInvalidError()

        user_id = payload.get("sub")
        if user_id is None:
            raise TokenInvalidError()

        if payload.get("aud") is None:
            cutover_stats.record_legacy_rejection()
            raise LegacyTokenRetiredError()

        cursor = await self.db.execute(
            "SELECT id, is_revoked, user_id, audience, device_id, auth_time "
            "FROM refresh_tokens WHERE token_hash = ?",
            (_hash_token(refresh_token),),
        )
        row = await cursor.fetchone()

        if row is None or row["user_id"] != user_id:
            raise TokenInvalidError()
        if row["audience"] == "legacy":
            cutover_stats.record_legacy_rejection()
            raise LegacyTokenRetiredError()

        # 재사용 감지: 이미 무효화된 토큰이 사용됨
        if row["is_revoked"]:
            logger.warning(
                f"Refresh token reuse detected for user {user_id}, revoking all tokens"
            )
            await self.revoke_all_tokens(user_id)
            raise TokenInvalidError()

        if row["audience"] == "device":
            # 폐기·삭제된 기기는 refresh 로 되살릴 수 없다.
            cursor = await self.db.execute(
                "SELECT 1 FROM devices "
                "WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                (row["device_id"], user_id),
            )
            if await cursor.fetchone() is None:
                raise TokenInvalidError()

        # 이전 토큰 무효화(회전). 조건부 UPDATE 로 동시 회전 중 하나만 통과시킨다.
        cursor = await self.db.execute(
            "UPDATE refresh_tokens SET is_revoked = 1 WHERE id = ? AND is_revoked = 0",
            (row["id"],),
        )
        await self.db.commit()
        if cursor.rowcount == 0:
            raise TokenInvalidError()

        auth_time = int(row["auth_time"]) if row["auth_time"] is not None else None
        return await self.create_token_pair(
            user_id,
            audience=row["audience"],
            device_id=row["device_id"],
            auth_time=auth_time,
        )

    async def revoke_all_tokens(self, user_id: str) -> None:
        """해당 사용자의 모든 Refresh Token 무효화."""
        await self.db.execute(
            "UPDATE refresh_tokens SET is_revoked = 1 WHERE user_id = ?",
            (user_id,),
        )
        await self.db.commit()
        logger.info(f"All refresh tokens revoked for user {user_id}")

    async def revoke_device_tokens(self, device_id: str) -> None:
        """한 기기의 Refresh Token 을 모두 무효화한다(commit 은 호출자)."""
        await self.db.execute(
            "UPDATE refresh_tokens SET is_revoked = 1 WHERE device_id = ?",
            (device_id,),
        )

    async def revoke_refresh_token(
        self,
        user_id: str,
        refresh_token: str,
        audience: str = "web",
        device_id: str | None = None,
    ) -> None:
        """주어진 Refresh Token을 호출자 본인 것일 때만 무효화한다 (멱등).

        웹 호출자는 웹 refresh 만, 기기 호출자는 자기 device_id 의 refresh 만
        무효화한다. 토큰이 없거나 이미 폐기되었어도 예외 없이 통과한다(UPDATE 0행).
        """
        token_hash = _hash_token(refresh_token)
        if audience == "device":
            await self.db.execute(
                "UPDATE refresh_tokens SET is_revoked = 1 "
                "WHERE user_id = ? AND token_hash = ? AND device_id = ?",
                (user_id, token_hash, device_id),
            )
        else:
            await self.db.execute(
                "UPDATE refresh_tokens SET is_revoked = 1 "
                "WHERE user_id = ? AND token_hash = ? AND audience = 'web'",
                (user_id, token_hash),
            )
        await self.db.commit()
        logger.info(f"Refresh token revoked for user {user_id}")
