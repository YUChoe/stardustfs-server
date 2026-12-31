"""웹 온보딩 테스트: 가입 직후 로그인, /auth/me, 등록 코드 상태."""
from __future__ import annotations

import logging
import time

import aiosqlite
import pytest
from httpx import AsyncClient

from tests.helpers import make_device, make_user, web_headers_for


async def _status(client: AsyncClient, headers: dict, device_id: str) -> str:
    resp = await client.get(f"/devices/{device_id}/enrollment-code", headers=headers)
    assert resp.status_code == 200, resp.text
    assert set(resp.json()) == {"status"}
    return resp.json()["status"]


async def _enroll(client: AsyncClient, code: str) -> None:
    resp = await client.post("/enroll", json={
        "code": code, "client_nonce": "n-1", "os": "Windows",
        "connection_address": "127.0.0.1:9000"})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("age,low,high", [(0, 595, 600), (300, 295, 300), (601, 0, 0)])
async def test_me_returns_email_and_stepup_remaining(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str, age, low, high
):
    headers = await web_headers_for(db, auth_user_id, int(time.time()) - age)
    body = (await client.get("/auth/me", headers=headers)).json()
    assert body["email"] == "testuser@example.com"
    assert low <= body["stepup_remaining_seconds"] <= high


@pytest.mark.asyncio
async def test_code_status_waiting_then_enrolled(client: AsyncClient, web_headers: dict):
    created = (await client.post(
        "/devices", json={"name": "PC-A"}, headers=web_headers)).json()
    assert await _status(client, web_headers, created["device_id"]) == "waiting"
    await _enroll(client, created["code"])
    assert await _status(client, web_headers, created["device_id"]) == "enrolled"


@pytest.mark.asyncio
async def test_reenrolment_of_active_device_waits_for_new_code(
    client: AsyncClient, web_headers: dict
):
    """이미 등록된 기기도 새 코드가 쓰이기 전에는 waiting 이다."""
    created = (await client.post(
        "/devices", json={"name": "PC-A"}, headers=web_headers)).json()
    device_id = created["device_id"]
    await _enroll(client, created["code"])
    again = (await client.post(
        f"/devices/{device_id}/enrollment-code", headers=web_headers)).json()
    assert await _status(client, web_headers, device_id) == "waiting"
    await _enroll(client, again["code"])
    assert await _status(client, web_headers, device_id) == "enrolled"


@pytest.mark.asyncio
async def test_older_code_used_after_reissue_counts_as_enrolled(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    first = (await client.post(
        "/devices", json={"name": "PC-A"}, headers=web_headers)).json()
    device_id = first["device_id"]
    await client.post(f"/devices/{device_id}/enrollment-code", headers=web_headers)
    await db.execute(
        "UPDATE enrollment_codes SET created_at = datetime('now', '-5 seconds')")
    await db.commit()
    await _enroll(client, first["code"])
    assert await _status(client, web_headers, device_id) == "enrolled"


@pytest.mark.asyncio
async def test_code_status_expired(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict, auth_device_id: str
):
    created = (await client.post(
        "/devices", json={"name": "PC-A"}, headers=web_headers)).json()
    await db.execute("UPDATE enrollment_codes SET expires_at = '2000-01-01T00:00:00'")
    await db.commit()
    assert await _status(client, web_headers, created["device_id"]) == "expired"
    # 코드를 발급한 적이 없는 기기
    assert await _status(client, web_headers, auth_device_id) == "expired"


@pytest.mark.asyncio
async def test_code_status_is_limited_to_own_devices(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    other = await make_user(db, "other@example.com")
    foreign = await make_device(db, other, enrolled=False)
    denied = await client.get(f"/devices/{foreign}/enrollment-code", headers=web_headers)
    assert denied.status_code == 403
    assert "status" not in denied.json()
    missing = await client.get("/devices/none/enrollment-code", headers=web_headers)
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_code_is_not_logged(client: AsyncClient, web_headers: dict, caplog):
    with caplog.at_level(logging.DEBUG):
        created = (await client.post(
            "/devices", json={"name": "PC-A"}, headers=web_headers)).json()
        await _status(client, web_headers, created["device_id"])
        await _enroll(client, created["code"])
    assert created["code"] not in caplog.text
    assert created["code"].replace("-", "") not in caplog.text


@pytest.mark.asyncio
async def test_register_then_login_can_add_device(client: AsyncClient):
    """가입 화면의 호출 순서(가입 → 로그인)로 바로 디바이스를 추가할 수 있다."""
    credentials = {"email": "new@example.com", "password": "securepass123"}
    registered = await client.post("/auth/register", json=credentials)
    assert registered.status_code == 201
    # 가입 응답은 기존 클라이언트와 같은 형태이고 토큰을 담지 않는다
    assert set(registered.json()) == {"id", "email", "created_at"}

    tokens = (await client.post("/auth/login", json=credentials)).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    me = (await client.get("/auth/me", headers=headers)).json()
    assert me["email"] == "new@example.com"
    assert me["stepup_remaining_seconds"] > 590
    created = await client.post("/devices", json={"name": "PC-A"}, headers=headers)
    assert created.status_code == 201


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["testpassword123", "wrong-password"])
async def test_register_existing_email_reveals_nothing_more(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str, password: str
):
    """이미 있는 이메일이면 암호가 맞든 틀리든 같은 409 이고 토큰을 만들지 않는다."""
    resp = await client.post("/auth/register", json={
        "email": "testuser@example.com", "password": password})
    assert resp.status_code == 409
    assert resp.json() == {"detail": "Email already registered"}
    cursor = await db.execute("SELECT COUNT(*) AS c FROM refresh_tokens")
    assert (await cursor.fetchone())["c"] == 0
