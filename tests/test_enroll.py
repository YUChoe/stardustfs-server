"""디바이스 생성·등록 코드·/enroll 테스트 (requirements 1, 2 / design 4장).

Property P2: 한 코드로 서로 다른 nonce 의 교환은 최대 1회 성공한다.
"""
from __future__ import annotations

import re
import time

import pytest
from httpx import AsyncClient

import aiosqlite

from app.security import decode_token
from app.services.enrollment_service import code_hmac, normalise_code
from app.services.token_service import TokenService
from tests.helpers import (
    make_device,
    make_user,
    v2_key_blob,
    web_headers_for,
)

CODE_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")


async def _create(client: AsyncClient, headers: dict, name: str = "Laptop") -> dict:
    resp = await client.post("/devices", json={"name": name}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _enroll(client: AsyncClient, code: str, nonce: str = "nonce-1", **extra):
    body = {"code": code, "client_nonce": nonce, "os": "Windows",
            "connection_address": "192.168.0.5:9000", **extra}
    return await client.post("/enroll", json=body)


@pytest.mark.asyncio
async def test_create_device_returns_code_and_pending_row(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    data = await _create(client, web_headers)
    assert CODE_RE.match(data["code"])
    assert data["device_id"]
    assert data["expires_at"]

    cursor = await db.execute(
        "SELECT name, os, connection_address, enrolled_at, revoked_at "
        "FROM devices WHERE id = ?", (data["device_id"],))
    row = await cursor.fetchone()
    assert row["name"] == "Laptop"
    assert (row["os"], row["connection_address"]) == ("", "")
    assert row["enrolled_at"] is None


@pytest.mark.asyncio
async def test_code_is_stored_only_as_hmac(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    data = await _create(client, web_headers)
    cursor = await db.execute("SELECT * FROM enrollment_codes")
    rows = await cursor.fetchall()
    assert len(rows) == 1
    raw = normalise_code(data["code"])
    assert rows[0]["code_hmac"] == code_hmac(raw)
    # 원문은 어떤 컬럼에도 없다
    for value in tuple(rows[0]):
        assert raw not in str(value) and data["code"] not in str(value)


@pytest.mark.asyncio
async def test_enroll_success_issues_device_tokens(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict, auth_user_id: str
):
    data = await _create(client, web_headers)
    resp = await _enroll(client, data["code"], client_version="1.0.0")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["device_id"] == data["device_id"]
    assert body["user_id"] == auth_user_id
    assert body["device_name"] == "Laptop"
    assert body["token_type"] == "bearer"
    assert body["key_backup"] == {
        "exists": False, "version": None, "sha256": None, "format": None}
    assert body["metadata"] == {"mode": "none", "version": 0}

    access = decode_token(body["access_token"])
    assert (access["aud"], access["device_id"], access["sub"]) == (
        "device", data["device_id"], auth_user_id)
    assert decode_token(body["refresh_token"])["device_id"] == data["device_id"]

    cursor = await db.execute(
        "SELECT os, connection_address, enrolled_at FROM devices WHERE id = ?",
        (data["device_id"],))
    row = await cursor.fetchone()
    assert (row["os"], row["connection_address"]) == ("Windows", "192.168.0.5:9000")
    assert row["enrolled_at"] is not None

    # 발급된 기기 토큰이 실제로 동작한다
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    assert (await client.get("/devices", headers=headers)).status_code == 200
    # 등록 후 기기가 활성으로 보인다
    listed = (await client.get("/devices", headers=web_headers)).json()
    assert listed[0]["status"] == "active"


@pytest.mark.asyncio
async def test_enroll_reports_key_backup_and_metadata_state(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict,
    auth_user_id: str,
):
    import hashlib

    blob = v2_key_blob()
    sha = hashlib.sha256(blob).hexdigest()
    await db.execute(
        "INSERT INTO key_backups (user_id, encrypted_blob, version, sha256, format_version) "
        "VALUES (?, ?, 3, ?, 2)", (auth_user_id, blob, sha))
    await db.execute(
        "INSERT INTO metadata_version (user_id, current_version, mode) VALUES (?, 7, 'records')",
        (auth_user_id,))
    await db.commit()

    data = await _create(client, web_headers)
    body = (await _enroll(client, data["code"])).json()
    assert body["key_backup"] == {"exists": True, "version": 3, "sha256": sha, "format": 2}
    assert body["metadata"] == {"mode": "records", "version": 7}


@pytest.mark.asyncio
async def test_enroll_normalises_code_input(client: AsyncClient, web_headers: dict):
    data = await _create(client, web_headers)
    sloppy = data["code"].lower().replace("-", " ")
    assert (await _enroll(client, sloppy)).status_code == 200


@pytest.mark.asyncio
async def test_invalid_codes_give_identical_response(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    """없음·만료·사용됨·오입력은 같은 400 invalid_code 응답이라 구분할 수 없다."""
    used = await _create(client, web_headers, "used")
    expired = await _create(client, web_headers, "expired")
    assert (await _enroll(client, used["code"])).status_code == 200
    await db.execute(
        "UPDATE enrollment_codes SET expires_at = '2000-01-01T00:00:00' "
        "WHERE code_hmac = ?", (code_hmac(normalise_code(expired["code"])),))
    await db.commit()

    responses = [
        await _enroll(client, "ZZZZ-ZZZZ", "n2"),            # 존재하지 않음
        await _enroll(client, expired["code"], "n3"),         # 만료
        await _enroll(client, used["code"], "other-nonce"),   # 이미 사용됨(다른 nonce)
        await _enroll(client, "short", "n5"),                 # 형식 오류
        await _enroll(client, "!!!!-????", "n6"),             # 잘못된 문자
    ]
    for resp in responses:
        assert resp.status_code == 400
        assert resp.json() == {"detail": "Invalid enrolment code", "code": "invalid_code"}


@pytest.mark.asyncio
async def test_property_p2_one_code_exchanges_at_most_once_per_nonce_set(
    client: AsyncClient, web_headers: dict
):
    data = await _create(client, web_headers)
    statuses = []
    for i in range(6):
        statuses.append((await _enroll(client, data["code"], f"nonce-{i}")).status_code)
    assert statuses.count(200) == 1
    assert statuses[0] == 200


@pytest.mark.asyncio
async def test_same_nonce_retry_revokes_previous_refresh_and_reissues(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    """응답 유실 대비: 같은 코드·같은 nonce 재시도는 직전 refresh 를 폐기하고 새 쌍을 준다."""
    data = await _create(client, web_headers)
    first = (await _enroll(client, data["code"], "retry-nonce")).json()
    second_resp = await _enroll(client, data["code"], "retry-nonce")
    assert second_resp.status_code == 200
    second = second_resp.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["device_id"] == first["device_id"]

    # 직전 refresh 는 폐기되어 쓸 수 없고, 새 refresh 는 쓸 수 있다
    old = await client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert old.status_code == 401
    # 재사용 탐지가 사용자 전체 refresh 를 폐기하므로 새 쌍으로 다시 확인하려면 재등록한다
    again = await _enroll(client, data["code"], "retry-nonce")
    assert again.status_code == 200
    ok = await client.post("/auth/refresh", json={"refresh_token": again.json()["refresh_token"]})
    assert ok.status_code == 200


@pytest.mark.asyncio
async def test_retry_after_expiry_is_rejected(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    data = await _create(client, web_headers)
    assert (await _enroll(client, data["code"], "n")).status_code == 200
    await db.execute("UPDATE enrollment_codes SET expires_at = '2000-01-01T00:00:00'")
    await db.commit()
    assert (await _enroll(client, data["code"], "n")).status_code == 400


@pytest.mark.asyncio
async def test_device_public_key_is_validated_but_not_stored(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    """Property P4(등록): 필드는 4096자 이하만 받고 저장·사용하지 않는다."""
    data = await _create(client, web_headers)
    too_long = await _enroll(client, data["code"], device_public_key="K" * 4097)
    assert too_long.status_code == 422
    # 검증 실패로 코드가 소모되지 않았다
    ok = await _enroll(client, data["code"], device_public_key="K" * 4096)
    assert ok.status_code == 200

    marker = "UNIQUE-PUBKEY-MARKER"
    other = await _create(client, web_headers, "second")
    assert (await _enroll(client, other["code"], "n9", device_public_key=marker)).status_code == 200
    for table in ("devices", "enrollment_codes", "refresh_tokens", "users"):
        cursor = await db.execute(f"SELECT * FROM {table}")
        for row in await cursor.fetchall():
            assert marker not in " ".join(str(v) for v in tuple(row))
    cursor = await db.execute("PRAGMA table_info(devices)")
    assert not any("public" in r[1] for r in await cursor.fetchall())


@pytest.mark.asyncio
async def test_active_code_limit(client: AsyncClient, db: aiosqlite.Connection, web_headers: dict):
    for i in range(5):
        await _create(client, web_headers, f"dev-{i}")
    resp = await client.post("/devices", json={"name": "sixth"}, headers=web_headers)
    assert resp.status_code == 429
    assert resp.json()["code"] == "too_many_codes"
    cursor = await db.execute("SELECT COUNT(*) AS c FROM devices")
    assert (await cursor.fetchone())["c"] == 5  # 6번째 디바이스는 만들어지지 않았다

    # 만료된 코드는 상한에 들어가지 않는다
    await db.execute("UPDATE enrollment_codes SET expires_at = '2000-01-01T00:00:00'")
    await db.commit()
    assert (await client.post(
        "/devices", json={"name": "sixth"}, headers=web_headers)).status_code == 201


@pytest.mark.asyncio
async def test_enroll_failure_rate_limit_per_ip(
    client: AsyncClient, web_headers: dict, monkeypatch
):
    monkeypatch.setenv("STARDUST_ENROLL_FAIL_LIMIT_PER_MINUTE", "3")
    data = await _create(client, web_headers)
    for i in range(3):
        assert (await _enroll(client, "ZZZZ-ZZZZ", f"n{i}")).status_code == 400
    blocked = await _enroll(client, data["code"], "valid")
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "rate_limited"


@pytest.mark.asyncio
async def test_successful_enroll_does_not_count_as_failure(
    client: AsyncClient, web_headers: dict, monkeypatch
):
    monkeypatch.setenv("STARDUST_ENROLL_FAIL_LIMIT_PER_MINUTE", "2")
    for i in range(3):
        data = await _create(client, web_headers, f"d{i}")
        assert (await _enroll(client, data["code"], f"n{i}")).status_code == 200


# --- step-up (Q8) ---

@pytest.mark.asyncio
async def test_stepup_blocks_old_login_for_create_and_reissue(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    stale = await web_headers_for(db, auth_user_id, auth_time=int(time.time()) - 601)
    resp = await client.post("/devices", json={"name": "x"}, headers=stale)
    assert resp.status_code == 401
    assert resp.json()["code"] == "reauth_required"

    device = await make_device(db, auth_user_id)
    resp = await client.post(f"/devices/{device}/enrollment-code", headers=stale)
    assert resp.status_code == 401
    assert resp.json()["code"] == "reauth_required"

    fresh = await web_headers_for(db, auth_user_id, auth_time=int(time.time()) - 590)
    assert (await client.post("/devices", json={"name": "x"}, headers=fresh)).status_code == 201


@pytest.mark.asyncio
async def test_stepup_not_extended_by_refresh_rotation(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """refresh 로 웹 토큰을 회전해도 auth_time 이 갱신되지 않아 step-up 은 여전히 401."""
    old = int(time.time()) - 3600
    pair = await TokenService(db).create_token_pair(auth_user_id, "web", auth_time=old)
    rotated = (await client.post(
        "/auth/refresh", json={"refresh_token": pair["refresh_token"]})).json()
    headers = {"Authorization": f"Bearer {rotated['access_token']}"}
    resp = await client.post("/devices", json={"name": "x"}, headers=headers)
    assert resp.status_code == 401
    assert resp.json()["code"] == "reauth_required"
    # 읽기 API 는 회전된 토큰으로 계속 쓸 수 있다
    assert (await client.get("/devices", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_revoke_does_not_require_stepup(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    stale = await web_headers_for(db, auth_user_id, auth_time=int(time.time()) - 86400)
    device = await make_device(db, auth_user_id)
    assert (await client.post(f"/devices/{device}/revoke", headers=stale)).status_code == 200
    assert (await client.delete(f"/devices/{device}", headers=stale)).status_code == 204


@pytest.mark.asyncio
async def test_device_token_cannot_create_devices_or_codes(
    client: AsyncClient, auth_headers: dict, auth_device_id: str
):
    resp = await client.post("/devices", json={"name": "x"}, headers=auth_headers)
    assert resp.status_code == 403
    assert resp.json()["code"] == "audience_not_allowed"
    # 클라이언트 자기 등록(upsert) 형태 본문도 같다
    resp = await client.post(
        "/devices",
        json={"name": "x", "os": "Linux", "connection_address": "1.1.1.1:1"},
        headers=auth_headers,
    )
    assert resp.status_code == 403
    resp = await client.post(f"/devices/{auth_device_id}/enrollment-code", headers=auth_headers)
    assert resp.status_code == 403


# --- 재등록 코드 ---

@pytest.mark.asyncio
async def test_reenrollment_code_recovers_same_device_and_keeps_replicas(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict, auth_user_id: str
):
    """Property P3(복구): 폐기 후 재등록 코드가 같은 device_id 를 되살리고 replicas 를 보존한다."""
    data = await _create(client, web_headers)
    first = (await _enroll(client, data["code"])).json()
    device_id = first["device_id"]
    await db.execute(
        "INSERT INTO chunks (chunk_id, owner_user_id, file_ref, idx, size) "
        "VALUES ('c1', ?, 'f', 0, 10)", (auth_user_id,))
    await db.execute(
        "INSERT INTO replicas (chunk_id, holder_device_id) VALUES ('c1', ?)", (device_id,))
    await db.commit()

    assert (await client.post(f"/devices/{device_id}/revoke", headers=web_headers)).status_code == 200
    old_headers = {"Authorization": f"Bearer {first['access_token']}"}
    assert (await client.get("/devices", headers=old_headers)).status_code == 403

    reissue = await client.post(f"/devices/{device_id}/enrollment-code", headers=web_headers)
    assert reissue.status_code == 200, reissue.text
    assert reissue.json()["device_id"] == device_id
    second = (await _enroll(client, reissue.json()["code"], "new-install")).json()
    assert second["device_id"] == device_id

    cursor = await db.execute(
        "SELECT revoked_at FROM devices WHERE id = ?", (device_id,))
    assert (await cursor.fetchone())["revoked_at"] is None
    cursor = await db.execute(
        "SELECT COUNT(*) AS c FROM replicas WHERE holder_device_id = ?", (device_id,))
    assert (await cursor.fetchone())["c"] == 1
    # 이전 기기 토큰은 되살아나지 않고(회수된 refresh), 새 토큰은 동작한다
    stale = await client.post("/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert stale.status_code == 401
    new_headers = {"Authorization": f"Bearer {second['access_token']}"}
    assert (await client.get("/devices", headers=new_headers)).status_code == 200


@pytest.mark.asyncio
async def test_reenrollment_code_ownership(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    other = await make_user(db, "someone@example.com")
    foreign = await make_device(db, other)
    assert (await client.post(
        f"/devices/{foreign}/enrollment-code", headers=web_headers)).status_code == 403
    assert (await client.post(
        "/devices/missing/enrollment-code", headers=web_headers)).status_code == 404


@pytest.mark.asyncio
async def test_codes_are_user_scoped_for_limit(
    client: AsyncClient, db: aiosqlite.Connection, web_headers: dict
):
    """한 사용자의 활성 코드 상한이 다른 사용자에 영향을 주지 않는다."""
    for i in range(5):
        await _create(client, web_headers, f"d{i}")
    other = await make_user(db, "second@example.com")
    other_headers = await web_headers_for(db, other)
    assert (await client.post(
        "/devices", json={"name": "x"}, headers=other_headers)).status_code == 201
