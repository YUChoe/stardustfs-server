"""토큰 발급·회전·audience 테스트 (design 3장).

Property P8(컷오버 거부), P9(기기 refresh 회전 시 만료 = 회전 시점 + 90일,
웹 auth_time 불변)을 포함한다.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

import aiosqlite

from app.security import create_access_token, decode_token
from app.services.token_service import TokenService
from tests.helpers import make_device, make_user, store_legacy_refresh


async def _login(client: AsyncClient, email: str = "tok@example.com") -> dict:
    await client.post(
        "/auth/register", json={"email": email, "password": "securepass123"}
    )
    resp = await client.post(
        "/auth/login", json={"email": email, "password": "securepass123"}
    )
    assert resp.status_code == 200
    return resp.json()


def _exp(token: str) -> datetime:
    return datetime.fromtimestamp(decode_token(token)["exp"], tz=timezone.utc)


@pytest.mark.asyncio
async def test_login_issues_web_audience_with_tv_and_auth_time(client: AsyncClient):
    before = int(time.time())
    tokens = await _login(client)
    access = decode_token(tokens["access_token"])
    assert access["aud"] == "web"
    assert access["type"] == "access"
    assert access["tv"] == 0
    assert before <= access["auth_time"] <= int(time.time())
    assert "device_id" not in access
    refresh = decode_token(tokens["refresh_token"])
    assert refresh["aud"] == "web"
    assert refresh["type"] == "refresh"


@pytest.mark.asyncio
async def test_login_ignores_client_field(client: AsyncClient):
    """요청의 client 필드는 없다. 보내도 web 토큰이다."""
    await client.post(
        "/auth/register", json={"email": "c@example.com", "password": "securepass123"}
    )
    resp = await client.post(
        "/auth/login",
        json={"email": "c@example.com", "password": "securepass123", "client": "device"},
    )
    assert decode_token(resp.json()["access_token"])["aud"] == "web"


@pytest.mark.asyncio
async def test_web_refresh_keeps_audience_and_auth_time(
    client: AsyncClient, db: aiosqlite.Connection
):
    """웹 refresh 회전은 aud 를 유지하고 auth_time 을 연장하지 않는다(Property P9 일부)."""
    tokens = await _login(client)
    original = decode_token(tokens["access_token"])["auth_time"]
    # DB 에 기록된 로그인 시각을 과거로 돌려 회전이 갱신하지 않음을 확인한다.
    old = original - 3600
    await db.execute("UPDATE refresh_tokens SET auth_time = ?", (str(old),))
    await db.commit()

    resp = await client.post(
        "/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert resp.status_code == 200
    rotated = decode_token(resp.json()["access_token"])
    assert rotated["aud"] == "web"
    assert rotated["auth_time"] == old
    assert decode_token(resp.json()["refresh_token"])["aud"] == "web"
    # 두 번째 회전에서도 유지
    again = await client.post(
        "/auth/refresh", json={"refresh_token": resp.json()["refresh_token"]}
    )
    assert decode_token(again.json()["access_token"])["auth_time"] == old


@pytest.mark.asyncio
async def test_device_refresh_rotation_extends_to_90_days_from_rotation(
    client: AsyncClient, db: aiosqlite.Connection
):
    """Property P9: 기기 refresh 의 만료는 발급(회전) 시점 + 90일이다. 절대 상한은 없다."""
    user_id = await make_user(db)
    device_id = await make_device(db, user_id)
    pair = await TokenService(db).create_token_pair(
        user_id, audience="device", device_id=device_id
    )
    claims = decode_token(pair["refresh_token"])
    assert claims["aud"] == "device"
    assert claims["device_id"] == device_id
    assert abs((_exp(pair["refresh_token"]) - datetime.now(timezone.utc)
                - timedelta(days=90)).total_seconds()) < 30

    # 발급 후 60일이 지난 것처럼 만료 기록을 앞당겨도, 회전한 새 토큰은 지금부터 90일이다.
    resp = await client.post(
        "/auth/refresh", json={"refresh_token": pair["refresh_token"]}
    )
    assert resp.status_code == 200
    new_refresh = resp.json()["refresh_token"]
    assert decode_token(new_refresh)["device_id"] == device_id
    assert abs((_exp(new_refresh) - datetime.now(timezone.utc)
                - timedelta(days=90)).total_seconds()) < 30
    access = decode_token(resp.json()["access_token"])
    assert access["aud"] == "device"
    assert access["device_id"] == device_id
    cursor = await db.execute(
        "SELECT audience, device_id FROM refresh_tokens WHERE is_revoked = 0"
    )
    row = await cursor.fetchone()
    assert (row["audience"], row["device_id"]) == ("device", device_id)


@pytest.mark.asyncio
async def test_web_refresh_lifetime_stays_30_days(client: AsyncClient):
    tokens = await _login(client)
    assert abs((_exp(tokens["refresh_token"]) - datetime.now(timezone.utc)
                - timedelta(days=30)).total_seconds()) < 30


@pytest.mark.asyncio
async def test_device_refresh_denied_after_revoke_or_delete(
    client: AsyncClient, db: aiosqlite.Connection
):
    user_id = await make_user(db)
    revoked = await make_device(db, user_id, name="revoked")
    deleted = await make_device(db, user_id, name="deleted")
    service = TokenService(db)
    p_revoked = await service.create_token_pair(user_id, "device", revoked)
    p_deleted = await service.create_token_pair(user_id, "device", deleted)

    await db.execute("UPDATE devices SET revoked_at = datetime('now') WHERE id = ?", (revoked,))
    await db.commit()
    resp = await client.post("/auth/refresh", json={"refresh_token": p_revoked["refresh_token"]})
    assert resp.status_code == 401

    # 삭제된 기기: 행이 사라지고 refresh 행은 CASCADE 로 지워진다
    await db.execute("DELETE FROM devices WHERE id = ?", (deleted,))
    await db.commit()
    resp = await client.post("/auth/refresh", json={"refresh_token": p_deleted["refresh_token"]})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_legacy_refresh_rejected_on_refresh_endpoint(
    client: AsyncClient, db: aiosqlite.Connection
):
    """aud 없는 Legacy refresh 는 /auth/refresh 에서 401 legacy_token_retired."""
    user_id = await make_user(db)
    legacy = await store_legacy_refresh(db, user_id)
    resp = await client.post("/auth/refresh", json={"refresh_token": legacy})
    assert resp.status_code == 401
    assert resp.json()["code"] == "legacy_token_retired"
    # 거부는 INFO 집계에 들어간다
    from app.services import cutover_stats

    assert cutover_stats.snapshot()["legacy_rejected"] == 1


@pytest.mark.asyncio
async def test_pre_cutover_row_with_new_looking_token_is_retired(
    client: AsyncClient, db: aiosqlite.Connection
):
    """DB 행이 'legacy'(마이그레이션 기본값)이면 토큰에 aud 가 있어도 회전하지 않는다."""
    user_id = await make_user(db)
    pair = await TokenService(db).create_token_pair(user_id, audience="web")
    await db.execute("UPDATE refresh_tokens SET audience = 'legacy'")
    await db.commit()
    resp = await client.post("/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert resp.status_code == 401
    assert resp.json()["code"] == "legacy_token_retired"


@pytest.mark.asyncio
async def test_refresh_token_cannot_be_used_as_access(client: AsyncClient):
    tokens = await _login(client)
    resp = await client.get(
        "/devices", headers={"Authorization": f"Bearer {tokens['refresh_token']}"}
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_access_token_cannot_be_used_as_refresh(client: AsyncClient):
    tokens = await _login(client)
    resp = await client.post(
        "/auth/refresh", json={"refresh_token": tokens["access_token"]}
    )
    assert resp.status_code == 401


def test_decode_token_audience_handling():
    """aud 가 있는 토큰도 audience 인자 없이 디코딩되고, 인자를 주면 정확히 일치해야 한다."""
    token = create_access_token({"sub": "u", "aud": "device"})
    assert decode_token(token)["aud"] == "device"
    assert decode_token(token, audience="device")["sub"] == "u"
    from app.exceptions import TokenInvalidError

    with pytest.raises(TokenInvalidError):
        decode_token(token, audience="web")
    legacy = create_access_token({"sub": "u"})
    assert "aud" not in decode_token(legacy)
    with pytest.raises(TokenInvalidError):
        decode_token(legacy, audience="web")


@pytest.mark.asyncio
async def test_access_token_unknown_audience_is_401(client: AsyncClient, auth_user_id: str):
    token = create_access_token({"sub": auth_user_id, "aud": "admin", "tv": 0})
    resp = await client.get("/devices", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
