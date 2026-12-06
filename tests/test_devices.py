"""Tests for device management endpoints (웹 생성/등록 코드는 test_enroll.py)."""
from __future__ import annotations

import pytest
from httpx import AsyncClient

import aiosqlite

from tests.helpers import (
    device_headers_for,
    make_device,
    make_user,
    web_headers_for,
)


@pytest.mark.asyncio
async def test_list_devices_with_status(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str,
    web_headers: dict,
):
    """목록에는 등록 대기·활성·폐기 기기가 status 로 구분되어 나온다."""
    await make_device(db, auth_user_id, name="PC-A", os="Linux")
    await make_device(db, auth_user_id, name="PC-B", os="macOS", enrolled=False)
    revoked = await make_device(db, auth_user_id, name="PC-C")
    await db.execute(
        "UPDATE devices SET revoked_at = datetime('now') WHERE id = ?", (revoked,)
    )
    await db.commit()

    resp = await client.get("/devices", headers=web_headers)
    assert resp.status_code == 200
    by_name = {d["name"]: d for d in resp.json()}
    assert by_name["PC-A"]["status"] == "active"
    assert by_name["PC-A"]["is_online"] is True
    assert by_name["PC-B"]["status"] == "pending"
    assert by_name["PC-B"]["is_online"] is False  # 생성 직후에도 온라인으로 보이지 않는다
    assert by_name["PC-C"]["status"] == "revoked"
    assert by_name["PC-C"]["is_online"] is False


@pytest.mark.asyncio
async def test_device_can_list_devices(
    client: AsyncClient, auth_headers: dict, auth_device_id: str
):
    resp = await client.get("/devices", headers=auth_headers)
    assert resp.status_code == 200
    assert [d["id"] for d in resp.json()] == [auth_device_id]


@pytest.mark.asyncio
async def test_delete_device(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str,
    web_headers: dict,
):
    """디바이스 삭제 성공."""
    device_id = await make_device(db, auth_user_id, name="ToDelete")

    del_resp = await client.delete(f"/devices/{device_id}", headers=web_headers)
    assert del_resp.status_code == 204

    list_resp = await client.get("/devices", headers=web_headers)
    assert len(list_resp.json()) == 0


@pytest.mark.asyncio
async def test_delete_device_not_found(client: AsyncClient, web_headers: dict):
    """존재하지 않는 디바이스 삭제 시 404."""
    resp = await client.delete("/devices/nonexistent-id", headers=web_headers)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_delete_device_access_denied(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    """다른 사용자의 디바이스 삭제 시 403."""
    other_user = await make_user(db, "other@example.com")
    other_device = await make_device(db, other_user, name="OtherPC")

    del_resp = await client.delete(f"/devices/{other_device}", headers=web_headers)
    assert del_resp.status_code == 403


@pytest.mark.asyncio
async def test_delete_device_removes_its_refresh_tokens(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str,
    web_headers: dict,
):
    """삭제하면 그 기기의 refresh 행이 FK CASCADE 로 함께 지워진다."""
    device_id = await make_device(db, auth_user_id)
    await db.execute(
        "INSERT INTO refresh_tokens (user_id, token_hash, expires_at, audience, "
        "device_id) VALUES (?, 'h1', '2099-01-01T00:00:00', 'device', ?)",
        (auth_user_id, device_id),
    )
    await db.commit()

    assert (await client.delete(f"/devices/{device_id}", headers=web_headers)).status_code == 204
    cursor = await db.execute(
        "SELECT COUNT(*) AS c FROM refresh_tokens WHERE token_hash = 'h1'"
    )
    assert (await cursor.fetchone())["c"] == 0


@pytest.mark.asyncio
async def test_heartbeat(
    client: AsyncClient, auth_headers: dict, auth_device_id: str
):
    """Heartbeat 갱신 성공(본인 기기)."""
    hb_resp = await client.put(
        f"/devices/{auth_device_id}/heartbeat",
        json={"connection_address": "10.0.0.99:9000"},
        headers=auth_headers,
    )
    assert hb_resp.status_code == 200
    assert hb_resp.json()["status"] == "ok"

    list_resp = await client.get("/devices", headers=auth_headers)
    assert list_resp.json()[0]["connection_address"] == "10.0.0.99:9000"


@pytest.mark.asyncio
async def test_heartbeat_without_address(
    client: AsyncClient, auth_headers: dict, auth_device_id: str
):
    hb_resp = await client.put(
        f"/devices/{auth_device_id}/heartbeat", json={}, headers=auth_headers
    )
    assert hb_resp.status_code == 200


@pytest.mark.asyncio
async def test_heartbeat_other_users_device_forbidden(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict
):
    """다른 사용자의 디바이스에 heartbeat 시 403 device_mismatch."""
    other_user = await make_user(db, "hb-other@example.com")
    other_device = await make_device(db, other_user, name="OtherHB")

    hb_resp = await client.put(
        f"/devices/{other_device}/heartbeat", json={}, headers=auth_headers
    )
    assert hb_resp.status_code == 403
    assert hb_resp.json()["code"] == "device_mismatch"


@pytest.mark.asyncio
async def test_heartbeat_same_users_other_device_forbidden(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict,
    auth_user_id: str,
):
    """같은 사용자의 다른 기기에도 토큰 device_id 가 다르면 403 (리뷰 PoC)."""
    sibling = await make_device(db, auth_user_id, name="sibling")
    resp = await client.put(
        f"/devices/{sibling}/heartbeat",
        json={"connection_address": "6.6.6.6:1"},
        headers=auth_headers,
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == "device_mismatch"
    # 주소가 바뀌지 않았다
    cursor = await db.execute(
        "SELECT connection_address FROM devices WHERE id = ?", (sibling,)
    )
    assert (await cursor.fetchone())["connection_address"] == "10.0.0.1:9000"


@pytest.mark.asyncio
async def test_device_list_isolation(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str,
    web_headers: dict,
):
    """디바이스 목록 소유권 격리 - 다른 사용자의 디바이스가 보이지 않아야 한다."""
    await make_device(db, auth_user_id, name="MyDevice")
    other_user = await make_user(db, "isolation@example.com")
    await make_device(db, other_user, name="OtherDevice")
    other_headers = await web_headers_for(db, other_user)

    devices = (await client.get("/devices", headers=web_headers)).json()
    assert [d["name"] for d in devices] == ["MyDevice"]
    devices2 = (await client.get("/devices", headers=other_headers)).json()
    assert [d["name"] for d in devices2] == ["OtherDevice"]


@pytest.mark.asyncio
async def test_no_auth_returns_401(client: AsyncClient):
    """인증 없이 디바이스 API 접근 시 401."""
    resp = await client.get("/devices")
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_revoke_device_blocks_tokens_and_keeps_row(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str,
    web_headers: dict,
):
    """폐기하면 그 기기 access 가 즉시 403 이고 행·복제 레지스트리는 남는다."""
    device_id = await make_device(db, auth_user_id, name="to-revoke")
    headers = await device_headers_for(db, auth_user_id, device_id)
    assert (await client.get("/devices", headers=headers)).status_code == 200

    resp = await client.post(f"/devices/{device_id}/revoke", headers=web_headers)
    assert resp.status_code == 200

    blocked = await client.get("/devices", headers=headers)
    assert blocked.status_code == 403
    assert blocked.json()["code"] == "device_revoked"
    cursor = await db.execute(
        "SELECT revoked_at FROM devices WHERE id = ?", (device_id,)
    )
    assert (await cursor.fetchone())["revoked_at"] is not None


@pytest.mark.asyncio
async def test_revoke_requires_web_and_ownership(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict,
    auth_device_id: str, web_headers: dict,
):
    # 기기 토큰으로는 폐기할 수 없다
    resp = await client.post(f"/devices/{auth_device_id}/revoke", headers=auth_headers)
    assert resp.status_code == 403
    assert resp.json()["code"] == "audience_not_allowed"

    other_user = await make_user(db, "rv-other@example.com")
    other_device = await make_device(db, other_user)
    resp = await client.post(f"/devices/{other_device}/revoke", headers=web_headers)
    assert resp.status_code == 403
    resp = await client.post("/devices/nope/revoke", headers=web_headers)
    assert resp.status_code == 404
