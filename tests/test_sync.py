"""Tests for sync (metadata blob 모드) endpoints. 키 백업은 test_sync_key.py."""
from __future__ import annotations

import pytest
from httpx import AsyncClient


OCTET = {"Content-Type": "application/octet-stream"}


def _put_headers(auth_headers: dict, base: int | None) -> dict:
    headers = {**auth_headers, **OCTET}
    if base is not None:
        headers["X-Base-Version"] = str(base)
    return headers


async def _put(client: AsyncClient, auth_headers: dict, blob: bytes, base: int):
    return await client.put(
        "/sync/metadata", content=blob, headers=_put_headers(auth_headers, base)
    )


@pytest.mark.asyncio
async def test_upload_metadata(client: AsyncClient, auth_headers: dict):
    """메타데이터 업로드 성공(생성 전용 base=0)."""
    resp = await _put(client, auth_headers, b"encrypted-metadata-blob-content", 0)
    assert resp.status_code == 200
    assert resp.json()["version"] == 1


@pytest.mark.asyncio
async def test_upload_metadata_version_increment(
    client: AsyncClient, auth_headers: dict
):
    """메타데이터 업로드 시 version 증가."""
    await _put(client, auth_headers, b"blob1", 0)
    resp = await _put(client, auth_headers, b"blob2", 1)
    assert resp.json()["version"] == 2


@pytest.mark.asyncio
async def test_download_metadata(client: AsyncClient, auth_headers: dict):
    """메타데이터 다운로드 성공."""
    blob = b"my-encrypted-metadata"
    await _put(client, auth_headers, blob, 0)

    resp = await client.get("/sync/metadata", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.content == blob
    assert resp.headers["X-Metadata-Version"] == "1"
    assert resp.headers["content-type"] == "application/octet-stream"


@pytest.mark.asyncio
async def test_download_metadata_latest(client: AsyncClient, auth_headers: dict):
    """여러 번 업로드 후 최신 blob 다운로드."""
    await _put(client, auth_headers, b"old-data", 0)
    await _put(client, auth_headers, b"new-data", 1)

    resp = await client.get("/sync/metadata", headers=auth_headers)
    assert resp.content == b"new-data"
    assert resp.headers["X-Metadata-Version"] == "2"


@pytest.mark.asyncio
async def test_download_metadata_not_found(client: AsyncClient, auth_headers: dict):
    """백업 미존재 시 404."""
    resp = await client.get("/sync/metadata", headers=auth_headers)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_upload_metadata_empty_body(client: AsyncClient, auth_headers: dict):
    """빈 body 업로드 시 422."""
    resp = await _put(client, auth_headers, b"", 0)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_metadata_status_includes_tombstone_retention(
    client: AsyncClient, auth_headers: dict
):
    """status 응답에 tombstone_retention_days 정책값이 포함된다 (기본 30)."""
    resp = await client.get("/sync/metadata/status", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["tombstone_retention_days"] == 30
    assert data["mode"] == "none"
    assert data["version"] is None


@pytest.mark.asyncio
async def test_metadata_status_reports_version_and_mode(
    client: AsyncClient, auth_headers: dict, web_headers: dict
):
    """status 는 통합 version 과 mode 를 돌려주고 웹 세션도 조회할 수 있다."""
    await _put(client, auth_headers, b"v1", 0)
    for headers in (auth_headers, web_headers):
        data = (await client.get("/sync/metadata/status", headers=headers)).json()
        assert data["version"] == 1
        assert data["mode"] == "blob"
        assert data["uploaded_at"]


@pytest.mark.asyncio
async def test_upload_metadata_cas_accepts_matching_base(
    client: AsyncClient, auth_headers: dict
):
    """X-Base-Version이 현재 서버 version과 일치하면 업로드 수락."""
    resp = await _put(client, auth_headers, b"v1", 0)
    assert resp.status_code == 200
    assert resp.json()["version"] == 1

    resp = await _put(client, auth_headers, b"v2", 1)
    assert resp.status_code == 200
    assert resp.json()["version"] == 2


@pytest.mark.asyncio
async def test_upload_metadata_cas_rejects_stale_base(
    client: AsyncClient, auth_headers: dict
):
    """X-Base-Version이 서버 version보다 낮으면(stale) 409 version_conflict."""
    await _put(client, auth_headers, b"v1", 0)
    await _put(client, auth_headers, b"v2", 1)

    resp = await _put(client, auth_headers, b"stale", 1)
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "version_conflict"
    assert body["current_version"] == 2
    assert body["mode"] == "blob"

    # 충돌 후에도 서버 데이터는 보존됨 (덮어쓰이지 않음)
    dl = await client.get("/sync/metadata", headers=auth_headers)
    assert dl.content == b"v2"
    assert dl.headers["X-Metadata-Version"] == "2"


@pytest.mark.asyncio
async def test_upload_metadata_without_base_version_is_428(
    client: AsyncClient, auth_headers: dict
):
    """리뷰 PoC "force overwrite": 헤더 없는 PUT 은 428 이고 기존 데이터를 지우지 않는다."""
    await _put(client, auth_headers, b"precious", 0)

    resp = await client.put(
        "/sync/metadata", content=b"overwrite",
        headers={**auth_headers, **OCTET},
    )
    assert resp.status_code == 428
    assert resp.json()["code"] == "precondition_required"

    dl = await client.get("/sync/metadata", headers=auth_headers)
    assert dl.content == b"precious"
    assert dl.headers["X-Metadata-Version"] == "1"


@pytest.mark.asyncio
async def test_create_only_conflicts_when_data_exists(
    client: AsyncClient, auth_headers: dict
):
    """X-Base-Version: 0 은 생성 전용. 데이터가 있으면 409 metadata_exists."""
    await _put(client, auth_headers, b"first", 0)
    resp = await _put(client, auth_headers, b"second-device", 0)
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "metadata_exists"
    assert body["current_version"] == 1
    dl = await client.get("/sync/metadata", headers=auth_headers)
    assert dl.content == b"first"


@pytest.mark.asyncio
async def test_nonzero_base_without_data_conflicts(
    client: AsyncClient, auth_headers: dict
):
    """데이터가 없는데 base=n(n>0) 이면 409 version_conflict."""
    resp = await _put(client, auth_headers, b"x", 3)
    assert resp.status_code == 409
    assert resp.json()["code"] == "version_conflict"
    assert resp.json()["current_version"] == 0


@pytest.mark.asyncio
async def test_upload_metadata_invalid_header(
    client: AsyncClient, auth_headers: dict
):
    """X-Base-Version이 정수가 아니면 422."""
    resp = await client.put(
        "/sync/metadata", content=b"v1",
        headers={**auth_headers, **OCTET, "X-Base-Version": "not-a-number"},
    )
    assert resp.status_code == 422
    resp = await _put(client, auth_headers, b"v1", -1)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_upload_records_user_gets_mode_mismatch(
    client: AsyncClient, auth_headers: dict
):
    """records 모드 사용자의 blob PUT 은 409 mode_mismatch 이고 records 는 그대로다."""
    r = await client.put(
        "/sync/metadata/records",
        json={"base_version": 0, "records": [
            {"record_id": "r1", "encrypted_record": "QUJD"}], "purge_ids": []},
        headers=auth_headers,
    )
    assert r.status_code == 200

    resp = await _put(client, auth_headers, b"blob", 1)
    assert resp.status_code == 409
    assert resp.json()["code"] == "mode_mismatch"
    got = await client.get("/sync/metadata/records?since=0", headers=auth_headers)
    assert [x["record_id"] for x in got.json()["records"]] == ["r1"]
    assert got.json()["current_version"] == 1


@pytest.mark.asyncio
async def test_sync_no_auth(client: AsyncClient):
    """인증 없이 sync API 접근 시 401."""
    resp = await client.get("/sync/metadata")
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_sync_rejects_web_token_except_status(
    client: AsyncClient, web_headers: dict
):
    """웹 세션은 status 만 읽을 수 있고 나머지 sync API 는 403 audience_not_allowed."""
    for method, url in (
        ("GET", "/sync/metadata"),
        ("GET", "/sync/metadata/versions"),
        ("GET", "/sync/metadata/records?since=0"),
        ("GET", "/sync/key"),
        ("GET", "/sync/key/versions"),
    ):
        resp = await client.request(method, url, headers=web_headers)
        assert resp.status_code == 403, url
        assert resp.json()["code"] == "audience_not_allowed", url
    resp = await client.put(
        "/sync/metadata", content=b"x",
        headers={**web_headers, **OCTET, "X-Base-Version": "0"},
    )
    assert resp.status_code == 403
