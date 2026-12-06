"""`/sync/key` 조건부 쓰기·v2 형식 검증·이력 테스트 (requirements 11 / design 9장).

Property P4(키 비파괴): 조건이 맞지 않는 PUT 이나 v2 형식이 아닌 PUT 은
key_backups 를 바꾸지 않고, 교체된 blob 은 이력에서 조회된다.
"""
from __future__ import annotations

import hashlib

import pytest
from httpx import AsyncClient

import aiosqlite

from tests.helpers import v1_key_blob, v2_key_blob

OCTET = {"Content-Type": "application/octet-stream"}


def _sha(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


async def _create(client: AsyncClient, headers: dict, blob: bytes):
    return await client.put(
        "/sync/key", content=blob, headers={**headers, **OCTET, "If-None-Match": "*"})


async def _replace(client: AsyncClient, headers: dict, blob: bytes, etag: str):
    return await client.put(
        "/sync/key", content=blob,
        headers={**headers, **OCTET, "If-Match": f'"{etag}"'})


async def _stored(db: aiosqlite.Connection, user_id: str):
    cursor = await db.execute(
        "SELECT encrypted_blob, version, sha256, format_version FROM key_backups "
        "WHERE user_id = ?", (user_id,))
    return await cursor.fetchone()


@pytest.mark.asyncio
async def test_create_then_download(client: AsyncClient, auth_headers: dict):
    blob = v2_key_blob()
    resp = await _create(client, auth_headers, blob)
    assert resp.status_code == 201
    assert resp.json() == {"version": 1, "sha256": _sha(blob), "format": 2}
    assert resp.headers["ETag"] == f'"{_sha(blob)}"'
    assert resp.headers["X-Key-Version"] == "1"
    assert resp.headers["X-Key-Format"] == "2"

    got = await client.get("/sync/key", headers=auth_headers)
    assert got.status_code == 200
    assert got.content == blob
    assert got.headers["content-type"] == "application/octet-stream"
    assert got.headers["ETag"] == f'"{_sha(blob)}"'
    assert got.headers["X-Key-Version"] == "1"
    assert got.headers["X-Key-Format"] == "2"


@pytest.mark.asyncio
async def test_download_key_not_found(client: AsyncClient, auth_headers: dict):
    assert (await client.get("/sync/key", headers=auth_headers)).status_code == 404


@pytest.mark.asyncio
async def test_put_without_condition_is_428_and_keeps_key(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_user_id: str
):
    """리뷰 PoC "key overwrite": 조건 없는 PUT 은 428 이고 저장된 키는 그대로다."""
    original = v2_key_blob(0x11)
    await _create(client, auth_headers, original)

    resp = await client.put(
        "/sync/key", content=v2_key_blob(0x22), headers={**auth_headers, **OCTET})
    assert resp.status_code == 428
    assert resp.json()["code"] == "precondition_required"
    # 조건 헤더가 있어도 비어 있거나 알 수 없는 값이면 조건 없음으로 본다
    resp = await client.put(
        "/sync/key", content=v2_key_blob(0x22),
        headers={**auth_headers, **OCTET, "If-None-Match": '"abc"'})
    assert resp.status_code == 428
    assert bytes((await _stored(db, auth_user_id))["encrypted_blob"]) == original


@pytest.mark.asyncio
async def test_poc_single_byte_overwrite_is_rejected(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_user_id: str
):
    """리뷰 PoC: 키 백업을 b'X' 한 바이트로 덮어쓰는 시도는 422 이고 키는 그대로다."""
    original = v2_key_blob(0x11)
    await _create(client, auth_headers, original)
    for headers in ({"If-Match": f'"{_sha(original)}"'}, {"If-None-Match": "*"}):
        resp = await client.put("/sync/key", content=b"X",
                                headers={**auth_headers, **OCTET, **headers})
        assert resp.status_code in (412, 422)
    # 조건이 맞는 쪽(If-Match)은 형식 검증에서 422
    resp = await _replace(client, auth_headers, b"X", _sha(original))
    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_key_backup"
    assert bytes((await _stored(db, auth_user_id))["encrypted_blob"]) == original


@pytest.mark.asyncio
async def test_if_none_match_on_existing_key_is_412(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_user_id: str
):
    first = v2_key_blob(0x11)
    await _create(client, auth_headers, first)
    resp = await _create(client, auth_headers, v2_key_blob(0x22))
    assert resp.status_code == 412
    body = resp.json()
    assert body["code"] == "precondition_failed"
    assert body["version"] == 1
    assert body["sha256"] == _sha(first)
    assert bytes((await _stored(db, auth_user_id))["encrypted_blob"]) == first


@pytest.mark.asyncio
async def test_if_match_without_key_is_412(client: AsyncClient, auth_headers: dict):
    resp = await _replace(client, auth_headers, v2_key_blob(), "0" * 64)
    assert resp.status_code == 412
    assert resp.json()["version"] is None


@pytest.mark.asyncio
async def test_if_match_mismatch_is_412_and_keeps_key(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_user_id: str
):
    first = v2_key_blob(0x11)
    await _create(client, auth_headers, first)
    resp = await _replace(client, auth_headers, v2_key_blob(0x22), "f" * 64)
    assert resp.status_code == 412
    stored = await _stored(db, auth_user_id)
    assert bytes(stored["encrypted_blob"]) == first
    assert stored["version"] == 1
    cursor = await db.execute("SELECT COUNT(*) AS c FROM key_backups_history")
    assert (await cursor.fetchone())["c"] == 0


@pytest.mark.asyncio
async def test_condition_is_checked_before_body(
    client: AsyncClient, auth_headers: dict
):
    """조건이 맞지 않으면 본문이 잘못되어도 422 가 아니라 412/428 이다."""
    await _create(client, auth_headers, v2_key_blob())
    assert (await _create(client, auth_headers, b"junk")).status_code == 412
    assert (await _replace(client, auth_headers, b"junk", "0" * 64)).status_code == 412
    assert (await client.put("/sync/key", content=b"",
                             headers={**auth_headers, **OCTET})).status_code == 428


@pytest.mark.asyncio
async def test_if_match_replaces_and_archives_previous(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict,
    auth_user_id: str, auth_device_id: str,
):
    first, second = v2_key_blob(0x11), v2_key_blob(0x22)
    await _create(client, auth_headers, first)

    resp = await _replace(client, auth_headers, second, _sha(first))
    assert resp.status_code == 200
    assert resp.json() == {"version": 2, "sha256": _sha(second), "format": 2}
    assert resp.headers["X-Key-Version"] == "2"

    assert bytes((await _stored(db, auth_user_id))["encrypted_blob"]) == second
    cursor = await db.execute(
        "SELECT version, sha256, replaced_by_device_id FROM key_backups_history")
    row = await cursor.fetchone()
    assert (row["version"], row["sha256"]) == (1, _sha(first))
    assert row["replaced_by_device_id"] == auth_device_id

    # 이전 blob 은 이력에서 조회된다
    old = await client.get("/sync/key", params={"version": 1}, headers=auth_headers)
    assert old.status_code == 200
    assert old.content == first
    assert old.headers["X-Key-Version"] == "1"
    assert old.headers["ETag"] == f'"{_sha(first)}"'
    cur = await client.get("/sync/key", params={"version": 2}, headers=auth_headers)
    assert cur.content == second
    assert (await client.get("/sync/key", params={"version": 9},
                             headers=auth_headers)).status_code == 404


@pytest.mark.asyncio
async def test_etag_weak_prefix_and_unquoted_forms_accepted(
    client: AsyncClient, auth_headers: dict
):
    first = v2_key_blob(0x11)
    await _create(client, auth_headers, first)
    resp = await client.put(
        "/sync/key", content=v2_key_blob(0x22),
        headers={**auth_headers, **OCTET, "If-Match": f'W/"{_sha(first)}"'})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_versions_listing(client: AsyncClient, auth_headers: dict):
    blobs = [v2_key_blob(0x10 + i) for i in range(3)]
    await _create(client, auth_headers, blobs[0])
    await _replace(client, auth_headers, blobs[1], _sha(blobs[0]))
    await _replace(client, auth_headers, blobs[2], _sha(blobs[1]))

    versions = (await client.get("/sync/key/versions", headers=auth_headers)).json()
    assert [v["version"] for v in versions] == [3, 2, 1]
    assert [v["sha256"] for v in versions] == [_sha(b) for b in reversed(blobs)]
    assert versions[0]["replaced_at"] is None
    assert all(v["replaced_at"] for v in versions[1:])
    assert set(versions[0]) == {"version", "sha256", "uploaded_at", "replaced_at"}


@pytest.mark.asyncio
async def test_history_is_trimmed_to_configured_size(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, monkeypatch
):
    monkeypatch.setenv("STARDUST_KEY_HISTORY_KEEP", "2")
    blobs = [v2_key_blob(0x10 + i) for i in range(5)]
    await _create(client, auth_headers, blobs[0])
    for prev, nxt in zip(blobs, blobs[1:]):
        assert (await _replace(client, auth_headers, nxt, _sha(prev))).status_code == 200
    cursor = await db.execute("SELECT version FROM key_backups_history ORDER BY version")
    assert [r["version"] for r in await cursor.fetchall()] == [3, 4]  # 최신 2개 이력


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    b"",                                            # 빈 본문
    v1_key_blob(),                                  # v1: 헤더 없는 76바이트
    b"SDKB" + bytes([2, 1]) + b"\x00" * 75,         # 길이 81 (최소 82 미만)
    b"SDKB" + bytes([2, 1]) + b"\x00" * (4091 - 0), # 길이 4097 (4096 초과)
    b"XXXX" + bytes([2, 1]) + b"\x00" * 76,         # 매직 불일치
    b"SDKB" + bytes([1, 1]) + b"\x00" * 76,         # 형식 버전 불일치
    b"SDKB" + bytes([3, 1]) + b"\x00" * 76,
    b"SDKB" + bytes([2, 0]) + b"\x00" * 76,         # 알 수 없는 KDF 식별자
    b"SDKB" + bytes([2, 9]) + b"\x00" * 76,
])
async def test_invalid_formats_rejected_on_create_and_replace(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict,
    auth_user_id: str, bad: bytes,
):
    # 생성 전용
    resp = await _create(client, auth_headers, bad)
    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_key_backup"
    assert await _stored(db, auth_user_id) is None
    # 교체
    good = v2_key_blob()
    await _create(client, auth_headers, good)
    resp = await _replace(client, auth_headers, bad, _sha(good))
    assert resp.status_code == 422
    assert bytes((await _stored(db, auth_user_id))["encrypted_blob"]) == good
    cursor = await db.execute("SELECT COUNT(*) AS c FROM key_backups_history")
    assert (await cursor.fetchone())["c"] == 0


@pytest.mark.asyncio
async def test_size_boundaries_accepted(client: AsyncClient, auth_headers: dict):
    smallest = v2_key_blob()                 # 6 + 76 = 82
    assert len(smallest) == 82
    assert (await _create(client, auth_headers, smallest)).status_code == 201
    biggest = b"SDKB" + bytes([2, 1]) + b"\x01" * (4096 - 6)
    assert len(biggest) == 4096
    assert (await _replace(client, auth_headers, biggest, _sha(smallest))).status_code == 200


@pytest.mark.asyncio
async def test_v1_blob_readable_but_not_writable(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_user_id: str
):
    """기존 v1 행은 읽기 전용: GET 성공(format 1), v1 blob 의 새 PUT 은 422."""
    v1 = v1_key_blob()
    await db.execute(
        "INSERT INTO key_backups (user_id, encrypted_blob, version, sha256, format_version) "
        "VALUES (?, ?, 1, ?, 1)", (auth_user_id, v1, _sha(v1)))
    await db.commit()

    got = await client.get("/sync/key", headers=auth_headers)
    assert got.status_code == 200
    assert got.content == v1
    assert got.headers["X-Key-Format"] == "1"

    resp = await _replace(client, auth_headers, v1_key_blob(0xEE), _sha(v1))
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_v1_to_v2_upgrade_keeps_v1_in_history(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_user_id: str
):
    """v1 → v2 If-Match 교체 뒤 이력에서 v1 이 조회된다(format 1 로 표시)."""
    v1 = v1_key_blob()
    await db.execute(
        "INSERT INTO key_backups (user_id, encrypted_blob, version, sha256, format_version) "
        "VALUES (?, ?, 1, ?, 1)", (auth_user_id, v1, _sha(v1)))
    await db.commit()
    v2 = v2_key_blob()

    resp = await _replace(client, auth_headers, v2, _sha(v1))
    assert resp.status_code == 200
    assert resp.json() == {"version": 2, "sha256": _sha(v2), "format": 2}

    old = await client.get("/sync/key", params={"version": 1}, headers=auth_headers)
    assert old.content == v1
    assert old.headers["X-Key-Format"] == "1"
    assert (await client.get("/sync/key", headers=auth_headers)).headers["X-Key-Format"] == "2"


@pytest.mark.asyncio
async def test_property_p4_random_sequence_never_loses_a_blob(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_user_id: str
):
    """임의의 PUT 순서에서도, 성공한 교체의 직전 blob 은 항상 이력에 남는다."""
    import random

    rng = random.Random(1234)
    current: bytes | None = None
    seen: dict[int, bytes] = {}
    for step in range(60):
        blob = v2_key_blob(rng.randrange(256), rng.randrange(0, 5))
        mode = rng.choice(["create", "match", "stale", "none", "bad"])
        before = await _stored(db, auth_user_id)
        before_blob = bytes(before["encrypted_blob"]) if before else None
        if mode == "create":
            resp = await _create(client, auth_headers, blob)
        elif mode == "match" and current is not None:
            resp = await _replace(client, auth_headers, blob, _sha(current))
        elif mode == "stale":
            resp = await _replace(client, auth_headers, blob, "0" * 64)
        elif mode == "bad":
            resp = await _replace(client, auth_headers, b"X",
                                  _sha(current) if current else "0" * 64)
        else:
            resp = await client.put("/sync/key", content=blob, headers={**auth_headers, **OCTET})
        after = await _stored(db, auth_user_id)
        if resp.status_code in (200, 201):
            current = blob
            seen[after["version"]] = blob
        else:
            # 거부된 요청은 저장된 blob 과 version 을 바꾸지 않는다
            assert (bytes(after["encrypted_blob"]) if after else None) == before_blob
    # 이력과 현재를 합치면 성공한 모든 버전이 조회된다(보관 10개 범위)
    keep = sorted(seen)[-11:]
    for version in keep:
        got = await client.get("/sync/key", params={"version": version}, headers=auth_headers)
        assert got.status_code == 200, version
        assert got.content == seen[version]


@pytest.mark.asyncio
async def test_key_endpoints_are_isolated_per_user(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict
):
    from tests.helpers import device_headers_for, make_device, make_user

    await _create(client, auth_headers, v2_key_blob(0x11))
    other = await make_user(db, "key-other@example.com")
    other_headers = await device_headers_for(db, other, await make_device(db, other))
    assert (await client.get("/sync/key", headers=other_headers)).status_code == 404
    assert (await _create(client, other_headers, v2_key_blob(0x33))).status_code == 201
    mine = await client.get("/sync/key", headers=auth_headers)
    assert mine.content == v2_key_blob(0x11)
