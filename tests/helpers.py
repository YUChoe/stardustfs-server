"""테스트 공용 헬퍼: 사용자·기기·토큰을 DB에 직접 만든다(HTTP 경로를 거치지 않는다)."""
from __future__ import annotations

import hashlib
import time
import uuid

import aiosqlite

from app.security import create_access_token, create_refresh_token, hash_password


async def make_user(
    db: aiosqlite.Connection, email: str = "testuser@example.com"
) -> str:
    cursor = await db.execute(
        "INSERT INTO users (email, password_hash) VALUES (?, ?) RETURNING id",
        (email, hash_password("testpassword123")),
    )
    row = await cursor.fetchone()
    await db.commit()
    return row["id"]


async def make_device(
    db: aiosqlite.Connection,
    user_id: str,
    name: str = "default-device",
    os: str = "linux",
    connection_address: str = "10.0.0.1:9000",
    enrolled: bool = True,
) -> str:
    """디바이스 행을 만든다. enrolled=False 면 등록 대기(enrolled_at NULL)."""
    cursor = await db.execute(
        "INSERT INTO devices (user_id, name, os, connection_address, enrolled_at) "
        "VALUES (?, ?, ?, ?, CASE WHEN ? THEN datetime('now') END) RETURNING id",
        (user_id, name, os, connection_address, 1 if enrolled else 0),
    )
    row = await cursor.fetchone()
    await db.commit()
    return row["id"]


async def token_version(db: aiosqlite.Connection, user_id: str) -> int:
    cursor = await db.execute(
        "SELECT token_version FROM users WHERE id = ?", (user_id,)
    )
    return (await cursor.fetchone())["token_version"]


async def web_headers_for(
    db: aiosqlite.Connection, user_id: str, auth_time: int | None = None
) -> dict:
    """웹 세션 access 토큰 헤더. auth_time 기본값은 지금(최근 로그인)."""
    token = create_access_token({
        "sub": user_id, "aud": "web",
        "tv": await token_version(db, user_id),
        "auth_time": int(time.time()) if auth_time is None else auth_time,
    })
    return {"Authorization": f"Bearer {token}"}


async def device_headers_for(
    db: aiosqlite.Connection, user_id: str, device_id: str
) -> dict:
    """기기 access 토큰 헤더."""
    token = create_access_token({
        "sub": user_id, "aud": "device", "device_id": device_id,
        "tv": await token_version(db, user_id),
    })
    return {"Authorization": f"Bearer {token}"}


def legacy_headers_for(user_id: str) -> dict:
    """컷오버 이전 형태(aud 없음)의 access 토큰 헤더."""
    return {"Authorization": f"Bearer {create_access_token({'sub': user_id})}"}


async def store_legacy_refresh(db: aiosqlite.Connection, user_id: str) -> str:
    """컷오버 이전 형태(aud 없음)의 refresh 토큰을 만들고 audience="legacy" 행을 둔다."""
    token = create_refresh_token({"sub": user_id, "jti": uuid.uuid4().hex})
    await db.execute(
        "INSERT INTO refresh_tokens (user_id, token_hash, expires_at, audience) "
        "VALUES (?, ?, ?, 'legacy')",
        (user_id, hashlib.sha256(token.encode()).hexdigest(), "2099-01-01T00:00:00"),
    )
    await db.commit()
    return token


def v2_key_blob(fill: int = 0xAB, extra: int = 0) -> bytes:
    """v2 키 백업 형식(헤더 SDKB+0x02+KDF 0x01 + salt16+iv12+tag16+ct32)의 더미 blob.

    서버는 복호화할 수 없으므로 헤더와 길이만 검증한다. fill 로 내용을 바꾼다.
    """
    return b"SDKB" + bytes([2, 1]) + bytes([fill]) * (76 + extra)


def v1_key_blob(fill: int = 0xCD) -> bytes:
    """v1 형식(헤더 없는 76바이트) 더미 blob."""
    return bytes([fill]) * 76
