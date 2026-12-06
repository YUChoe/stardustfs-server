"""기존 클라이언트 이행(/auth/device-migrate) 테스트 (requirements 7 / design 7.1)."""
from __future__ import annotations

import pytest
from httpx import AsyncClient

import aiosqlite

from app.security import create_access_token, decode_token
from app.services import cutover_stats
from app.services.token_service import TokenService
from tests.helpers import make_user, store_legacy_refresh


def _body(refresh: str, name: str = "My PC", os: str = "Windows") -> dict:
    return {"refresh_token": refresh, "name": name, "os": os,
            "connection_address": "10.0.0.7:9000"}


async def _legacy_device(db: aiosqlite.Connection, user_id: str) -> str:
    """컷오버 이전 클라이언트가 /devices 로 만들어 둔 기기(enrolled_at 백필됨)."""
    cursor = await db.execute(
        "INSERT INTO devices (user_id, name, os, connection_address, enrolled_at) "
        "VALUES (?, 'My PC', 'Windows', '1.1.1.1:1', datetime('now')) RETURNING id",
        (user_id,))
    device_id = (await cursor.fetchone())["id"]
    await db.commit()
    return device_id


@pytest.mark.asyncio
async def test_migrate_keeps_existing_device_id_and_issues_device_tokens(
    client: AsyncClient, db: aiosqlite.Connection
):
    user_id = await make_user(db)
    existing = await _legacy_device(db, user_id)
    legacy = await store_legacy_refresh(db, user_id)

    resp = await client.post("/auth/device-migrate", json=_body(legacy))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["device_id"] == existing  # 복제 레지스트리가 붙은 device_id 유지
    assert body["user_id"] == user_id
    assert body["device_name"] == "My PC"
    assert body["key_backup"]["exists"] is False
    assert body["metadata"]["mode"] == "none"
    assert decode_token(body["access_token"])["aud"] == "device"
    assert decode_token(body["refresh_token"])["device_id"] == existing

    # 주소가 갱신되고 새 토큰이 동작한다
    cursor = await db.execute("SELECT connection_address FROM devices WHERE id = ?", (existing,))
    assert (await cursor.fetchone())["connection_address"] == "10.0.0.7:9000"
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    assert (await client.get("/devices", headers=headers)).status_code == 200
    assert cutover_stats.snapshot()["migrate_ok"] == 1


@pytest.mark.asyncio
async def test_migrate_creates_device_when_none_matches(
    client: AsyncClient, db: aiosqlite.Connection
):
    user_id = await make_user(db)
    legacy = await store_legacy_refresh(db, user_id)
    resp = await client.post("/auth/device-migrate", json=_body(legacy, name="Brand New"))
    assert resp.status_code == 200
    cursor = await db.execute(
        "SELECT enrolled_at FROM devices WHERE id = ?", (resp.json()["device_id"],))
    assert (await cursor.fetchone())["enrolled_at"] is not None


@pytest.mark.asyncio
async def test_migrate_revokes_presented_legacy_refresh(
    client: AsyncClient, db: aiosqlite.Connection
):
    """제시한 Legacy refresh 는 폐기되어 /auth/refresh 에서도, 재이행에서도 쓸 수 없다."""
    user_id = await make_user(db)
    legacy = await store_legacy_refresh(db, user_id)
    assert (await client.post("/auth/device-migrate", json=_body(legacy))).status_code == 200

    again = await client.post("/auth/device-migrate", json=_body(legacy))
    assert again.status_code == 401
    # 재사용 탐지: 방금 발급된 기기 토큰까지 사용자 전체 refresh 가 폐기된다
    cursor = await db.execute(
        "SELECT COUNT(*) AS c FROM refresh_tokens WHERE is_revoked = 0")
    assert (await cursor.fetchone())["c"] == 0
    assert cutover_stats.snapshot()["migrate_rejected"] == 1


@pytest.mark.asyncio
async def test_migrate_rejects_access_token(
    client: AsyncClient, db: aiosqlite.Connection
):
    """Legacy access 토큰으로는 이행할 수 없다(피어에 넘어간 것은 access 뿐)."""
    user_id = await make_user(db)
    access = create_access_token({"sub": user_id})
    resp = await client.post("/auth/device-migrate", json=_body(access))
    assert resp.status_code == 401
    assert (await client.post("/auth/device-migrate", json=_body("garbage"))).status_code == 401


@pytest.mark.asyncio
async def test_migrate_rejects_web_and_device_refresh(
    client: AsyncClient, db: aiosqlite.Connection
):
    from tests.helpers import make_device

    user_id = await make_user(db)
    device_id = await make_device(db, user_id)
    service = TokenService(db)
    web = await service.create_token_pair(user_id, "web")
    dev = await service.create_token_pair(user_id, "device", device_id)
    for pair in (web, dev):
        resp = await client.post("/auth/device-migrate", json=_body(pair["refresh_token"]))
        assert resp.status_code == 401
    # 거부된 시도가 그 refresh 를 소모하지 않는다
    resp = await client.post("/auth/refresh", json={"refresh_token": web["refresh_token"]})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_migrate_rejects_unknown_signature_and_unstored_refresh(
    client: AsyncClient, db: aiosqlite.Connection
):
    from app.security import create_refresh_token

    user_id = await make_user(db)
    unstored = create_refresh_token({"sub": user_id, "jti": "nobody-stored-me"})
    resp = await client.post("/auth/device-migrate", json=_body(unstored))
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_migrate_disabled_returns_404(
    client: AsyncClient, db: aiosqlite.Connection, monkeypatch
):
    monkeypatch.setenv("STARDUST_DEVICE_MIGRATE_ENABLED", "false")
    user_id = await make_user(db)
    legacy = await store_legacy_refresh(db, user_id)
    resp = await client.post("/auth/device-migrate", json=_body(legacy))
    assert resp.status_code == 404
    # 끈 상태에서는 refresh 도 소모되지 않는다
    cursor = await db.execute("SELECT is_revoked FROM refresh_tokens")
    assert (await cursor.fetchone())["is_revoked"] == 0


@pytest.mark.asyncio
async def test_migrate_refuses_revoked_matching_device(
    client: AsyncClient, db: aiosqlite.Connection
):
    user_id = await make_user(db)
    device_id = await _legacy_device(db, user_id)
    await db.execute("UPDATE devices SET revoked_at = datetime('now') WHERE id = ?", (device_id,))
    await db.commit()
    legacy = await store_legacy_refresh(db, user_id)
    resp = await client.post("/auth/device-migrate", json=_body(legacy))
    assert resp.status_code == 403
    assert resp.json()["code"] == "device_revoked"


@pytest.mark.asyncio
async def test_legacy_access_is_retired_but_migrated_device_token_works(
    client: AsyncClient, db: aiosqlite.Connection
):
    """컷오버 후 같은 사용자의 Legacy access 는 401, 이행으로 받은 기기 토큰은 동작한다."""
    user_id = await make_user(db)
    legacy_access = {"Authorization": f"Bearer {create_access_token({'sub': user_id})}"}
    assert (await client.get("/devices", headers=legacy_access)).status_code == 401
    legacy = await store_legacy_refresh(db, user_id)
    body = (await client.post("/auth/device-migrate", json=_body(legacy))).json()
    ok = await client.get("/devices", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert ok.status_code == 200
    assert cutover_stats.snapshot()["legacy_rejected"] == 1
