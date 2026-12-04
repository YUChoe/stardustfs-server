"""Routing endpoint tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import AsyncClient

import aiosqlite

from tests.helpers import make_device, make_user


@pytest.mark.asyncio
async def test_routing_success(client: AsyncClient, auth_headers: dict, auth_user_id: str, db: aiosqlite.Connection):
    """라우팅 조회 성공 - 온라인 디바이스."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    await db.execute(
        "INSERT INTO devices (id, user_id, name, os, connection_address, last_heartbeat, is_online, enrolled_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 1, datetime('now'))",
        ("dev-001", auth_user_id, "MyPC", "linux", "192.168.1.10:9000", now),
    )
    await db.commit()

    resp = await client.get("/routing/dev-001", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["device_id"] == "dev-001"
    assert data["connection_address"] == "192.168.1.10:9000"
    assert data["is_online"] is True


@pytest.mark.asyncio
async def test_routing_offline(client: AsyncClient, auth_headers: dict, auth_user_id: str, db: aiosqlite.Connection):
    """라우팅 조회 - 오프라인 디바이스 (heartbeat 10분 전)."""
    old_time = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S")
    await db.execute(
        "INSERT INTO devices (id, user_id, name, os, connection_address, last_heartbeat, is_online, enrolled_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 1, datetime('now'))",
        ("dev-002", auth_user_id, "OldPC", "windows", "10.0.0.5:9000", old_time),
    )
    await db.commit()

    resp = await client.get("/routing/dev-002", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["is_online"] is False


@pytest.mark.asyncio
async def test_routing_not_found(client: AsyncClient, auth_headers: dict):
    """라우팅 조회 - 미존재 디바이스 404."""
    resp = await client.get("/routing/nonexistent", headers=auth_headers)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_routing_access_denied(client: AsyncClient, auth_headers: dict, db: aiosqlite.Connection):
    """라우팅 조회 - 다른 사용자의 디바이스 403."""
    # 다른 사용자 생성
    other_user = await make_user(db, "other@example.com")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    await db.execute(
        "INSERT INTO devices (id, user_id, name, os, connection_address, last_heartbeat, is_online, enrolled_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 1, datetime('now'))",
        ("dev-other", other_user, "OtherPC", "macos", "10.0.0.99:9000", now),
    )
    await db.commit()

    resp = await client.get("/routing/dev-other", headers=auth_headers)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_routing_hides_pending_and_revoked_devices(
    client: AsyncClient, auth_headers: dict, auth_user_id: str, db: aiosqlite.Connection
):
    """등록 대기·폐기 기기는 routing 에서 보이지 않는다(404)."""
    pending = await make_device(db, auth_user_id, name="pend", enrolled=False)
    revoked = await make_device(db, auth_user_id, name="rev")
    await db.execute("UPDATE devices SET revoked_at = datetime('now') WHERE id = ?", (revoked,))
    await db.commit()
    for dev in (pending, revoked):
        assert (await client.get(f"/routing/{dev}", headers=auth_headers)).status_code == 404


@pytest.mark.asyncio
async def test_routing_poc_foreign_heartbeat_does_not_expose_device(
    client: AsyncClient, auth_headers: dict, db: aiosqlite.Connection
):
    """리뷰 PoC "routing after heartbeat": 남의 기기에 heartbeat 를 보내 routing 을
    열 수 없다. heartbeat 는 403 이고 routing 도 403 이다."""
    victim_user = await make_user(db, "victim@example.com")
    victim_dev = await make_device(db, victim_user, name="victim-pc")

    hb = await client.put(
        f"/devices/{victim_dev}/heartbeat",
        json={"connection_address": "6.6.6.6:1"}, headers=auth_headers,
    )
    assert hb.status_code == 403
    assert (await client.get(f"/routing/{victim_dev}", headers=auth_headers)).status_code == 403
