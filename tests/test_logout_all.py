"""기기 폐기와 전체 로그아웃 테스트 (requirements 5 / design 5장, Property P3)."""
from __future__ import annotations

import pytest
from httpx import AsyncClient

import aiosqlite

from app.services.token_service import TokenService
from tests.helpers import make_device, make_user, web_headers_for


async def _device_session(db: aiosqlite.Connection, user_id: str, name: str):
    """기기와 그 기기의 access/refresh 토큰 쌍을 만든다."""
    device_id = await make_device(db, user_id, name=name)
    pair = await TokenService(db).create_token_pair(user_id, "device", device_id)
    headers = {"Authorization": f"Bearer {pair['access_token']}"}
    return device_id, pair, headers


@pytest.mark.asyncio
async def test_revoke_rejects_access_and_refresh_immediately(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str, web_headers: dict
):
    device_id, pair, headers = await _device_session(db, auth_user_id, "pc")
    assert (await client.get("/devices", headers=headers)).status_code == 200

    assert (await client.post(f"/devices/{device_id}/revoke", headers=web_headers)).status_code == 200

    resp = await client.get("/devices", headers=headers)
    assert (resp.status_code, resp.json()["code"]) == (403, "device_revoked")
    resp = await client.post("/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert resp.status_code == 401
    cursor = await db.execute(
        "SELECT COUNT(*) AS c FROM refresh_tokens WHERE device_id = ? AND is_revoked = 0",
        (device_id,))
    assert (await cursor.fetchone())["c"] == 0


@pytest.mark.asyncio
async def test_revoke_keeps_replicas_and_hosting(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str, web_headers: dict
):
    device_id, _, _ = await _device_session(db, auth_user_id, "host")
    await db.execute(
        "INSERT INTO chunks (chunk_id, owner_user_id, file_ref, idx, size) "
        "VALUES ('c1', ?, 'f', 0, 10)", (auth_user_id,))
    await db.execute(
        "INSERT INTO replicas (chunk_id, holder_device_id) VALUES ('c1', ?)", (device_id,))
    await db.execute(
        "INSERT INTO hosting (device_id, hosted_bytes) VALUES (?, 10)", (device_id,))
    await db.commit()

    await client.post(f"/devices/{device_id}/revoke", headers=web_headers)

    for table, column in (("replicas", "holder_device_id"), ("hosting", "device_id"),
                          ("devices", "id")):
        cursor = await db.execute(
            f"SELECT COUNT(*) AS c FROM {table} WHERE {column} = ?", (device_id,))
        assert (await cursor.fetchone())["c"] == 1, table


@pytest.mark.asyncio
async def test_revoke_leaves_other_devices_working(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str, web_headers: dict
):
    dev_a, _, headers_a = await _device_session(db, auth_user_id, "a")
    _, _, headers_b = await _device_session(db, auth_user_id, "b")
    await client.post(f"/devices/{dev_a}/revoke", headers=web_headers)
    assert (await client.get("/devices", headers=headers_a)).status_code == 403
    assert (await client.get("/devices", headers=headers_b)).status_code == 200


@pytest.mark.asyncio
async def test_logout_all_invalidates_everything(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str, web_headers: dict
):
    """logout-all: web·기기 access 와 모든 refresh 가 즉시 거부되고 token_version 이 오른다."""
    web_pair = await TokenService(db).create_token_pair(auth_user_id, "web")
    dev_a, pair_a, headers_a = await _device_session(db, auth_user_id, "a")
    dev_b, pair_b, headers_b = await _device_session(db, auth_user_id, "b")
    await db.execute(
        "INSERT INTO chunks (chunk_id, owner_user_id, file_ref, idx, size) "
        "VALUES ('c1', ?, 'f', 0, 10)", (auth_user_id,))
    await db.execute(
        "INSERT INTO replicas (chunk_id, holder_device_id) VALUES ('c1', ?)", (dev_a,))
    await db.commit()

    resp = await client.post("/auth/logout-all", headers=web_headers)
    assert resp.status_code == 200

    # 호출한 웹 세션 포함 모든 access 가 401, 기기 토큰도 거부
    assert (await client.get("/devices", headers=web_headers)).status_code == 401
    assert (await client.get("/devices", headers=headers_a)).status_code == 401
    assert (await client.get("/devices", headers=headers_b)).status_code == 401
    # 모든 refresh 가 거부된다
    for refresh in (web_pair["refresh_token"], pair_a["refresh_token"], pair_b["refresh_token"]):
        r = await client.post("/auth/refresh", json={"refresh_token": refresh})
        assert r.status_code == 401

    cursor = await db.execute("SELECT token_version FROM users WHERE id = ?", (auth_user_id,))
    assert (await cursor.fetchone())["token_version"] == 1
    cursor = await db.execute(
        "SELECT COUNT(*) AS c FROM devices WHERE user_id = ? AND revoked_at IS NULL",
        (auth_user_id,))
    assert (await cursor.fetchone())["c"] == 0
    # 디바이스 행과 복제 레지스트리는 보존
    cursor = await db.execute("SELECT COUNT(*) AS c FROM replicas")
    assert (await cursor.fetchone())["c"] == 1


@pytest.mark.asyncio
async def test_logout_all_then_reenroll_restores_same_device_and_replicas(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """전체 로그아웃 후 재로그인(새 tv)·재등록 코드로 같은 device_id 가 복구된다(Property P3)."""
    dev, _, _ = await _device_session(db, auth_user_id, "pc")
    await db.execute(
        "INSERT INTO chunks (chunk_id, owner_user_id, file_ref, idx, size) "
        "VALUES ('c1', ?, 'f', 0, 10)", (auth_user_id,))
    await db.execute(
        "INSERT INTO replicas (chunk_id, holder_device_id) VALUES ('c1', ?)", (dev,))
    await db.commit()
    await client.post("/auth/logout-all", headers=await web_headers_for(db, auth_user_id))

    # 다시 로그인한 새 웹 세션(tv=1)
    fresh = await web_headers_for(db, auth_user_id)
    assert (await client.get("/devices", headers=fresh)).status_code == 200
    issued = await client.post(f"/devices/{dev}/enrollment-code", headers=fresh)
    assert issued.status_code == 200
    enrolled = await client.post("/enroll", json={
        "code": issued.json()["code"], "client_nonce": "n", "os": "Linux",
        "connection_address": "10.1.1.1:9"})
    assert enrolled.status_code == 200
    assert enrolled.json()["device_id"] == dev
    headers = {"Authorization": f"Bearer {enrolled.json()['access_token']}"}
    assert (await client.get("/devices", headers=headers)).status_code == 200
    cursor = await db.execute(
        "SELECT COUNT(*) AS c FROM replicas WHERE holder_device_id = ?", (dev,))
    assert (await cursor.fetchone())["c"] == 1


@pytest.mark.asyncio
async def test_logout_all_cancels_unused_enrollment_codes(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str, web_headers: dict
):
    """발급만 되고 쓰이지 않은 코드는 전체 로그아웃으로 무효가 된다."""
    created = (await client.post("/devices", json={"name": "x"}, headers=web_headers)).json()
    await client.post("/auth/logout-all", headers=web_headers)
    resp = await client.post("/enroll", json={
        "code": created["code"], "client_nonce": "n", "os": "Linux"})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_logout_all_does_not_touch_other_users(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str, web_headers: dict
):
    other = await make_user(db, "bystander@example.com")
    _, _, other_headers = await _device_session(db, other, "theirs")
    await client.post("/auth/logout-all", headers=web_headers)
    assert (await client.get("/devices", headers=other_headers)).status_code == 200


@pytest.mark.asyncio
async def test_logout_all_web_only(
    client: AsyncClient, auth_headers: dict
):
    resp = await client.post("/auth/logout-all", headers=auth_headers)
    assert resp.status_code == 403
    assert resp.json()["code"] == "audience_not_allowed"


@pytest.mark.asyncio
async def test_logout_by_audience(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str, web_headers: dict
):
    """웹은 웹 refresh 만, 기기는 자기 refresh 만 폐기한다."""
    web_pair = await TokenService(db).create_token_pair(auth_user_id, "web")
    dev_a, pair_a, headers_a = await _device_session(db, auth_user_id, "a")
    _, pair_b, _ = await _device_session(db, auth_user_id, "b")

    # 기기 A 가 기기 B 의 refresh 를 폐기하려는 시도: 아무 일도 일어나지 않는다
    await client.post("/auth/logout", json={"refresh_token": pair_b["refresh_token"]},
                      headers=headers_a)
    # 웹 세션이 기기 refresh 를 폐기하려는 시도도 마찬가지다
    await client.post("/auth/logout", json={"refresh_token": pair_a["refresh_token"]},
                      headers=web_headers)
    cursor = await db.execute(
        "SELECT COUNT(*) AS c FROM refresh_tokens WHERE audience = 'device' AND is_revoked = 0")
    assert (await cursor.fetchone())["c"] == 2

    # 자기 refresh 는 폐기된다
    await client.post("/auth/logout", json={"refresh_token": pair_a["refresh_token"]},
                      headers=headers_a)
    await client.post("/auth/logout", json={"refresh_token": web_pair["refresh_token"]},
                      headers=web_headers)
    cursor = await db.execute("SELECT COUNT(*) AS c FROM refresh_tokens WHERE is_revoked = 1")
    assert (await cursor.fetchone())["c"] == 2
