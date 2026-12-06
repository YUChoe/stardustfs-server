"""Tests for record-level (partial/incremental) metadata sync endpoints."""
from __future__ import annotations

import base64

import pytest
from httpx import AsyncClient


def _b64(data: bytes) -> str:
    """bytes를 base64 문자열로 인코딩한다."""
    return base64.b64encode(data).decode("ascii")


@pytest.mark.asyncio
async def test_records_new_user_empty_download(
    client: AsyncClient, auth_headers: dict
):
    """신규 user는 레코드 모드 지원 — 빈 목록과 version 0을 받는다."""
    resp = await client.get("/sync/metadata/records", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["current_version"] == 0
    assert data["records"] == []


@pytest.mark.asyncio
async def test_records_upload_and_download_round_trip(
    client: AsyncClient, auth_headers: dict
):
    """레코드 업로드 후 다운로드로 동일 암호문을 되돌려 받는다."""
    cipher = b"\x01\x02\x03encrypted-record-bytes"
    resp = await client.put(
        "/sync/metadata/records",
        json={
            "base_version": 0,
            "records": [{"record_id": "aa11", "encrypted_record": _b64(cipher)}],
            "purge_ids": [],
        },
        headers=auth_headers,
    )
    assert resp.status_code == 200
    assert resp.json()["version"] == 1

    dl = await client.get("/sync/metadata/records", headers=auth_headers)
    data = dl.json()
    assert data["current_version"] == 1
    assert len(data["records"]) == 1
    rec = data["records"][0]
    assert rec["record_id"] == "aa11"
    assert rec["record_version"] == 1
    assert base64.b64decode(rec["encrypted_record"]) == cipher


@pytest.mark.asyncio
async def test_records_since_filter(client: AsyncClient, auth_headers: dict):
    """since 이후 변경된 레코드만 반환한다."""
    # v1: 레코드 A
    await client.put(
        "/sync/metadata/records",
        json={"base_version": 0,
              "records": [{"record_id": "A", "encrypted_record": _b64(b"a1")}]},
        headers=auth_headers,
    )
    # v2: 레코드 B
    await client.put(
        "/sync/metadata/records",
        json={"base_version": 1,
              "records": [{"record_id": "B", "encrypted_record": _b64(b"b1")}]},
        headers=auth_headers,
    )

    # since=1이면 v2에서 바뀐 B만
    resp = await client.get(
        "/sync/metadata/records", params={"since": 1}, headers=auth_headers
    )
    data = resp.json()
    assert data["current_version"] == 2
    ids = [r["record_id"] for r in data["records"]]
    assert ids == ["B"]


@pytest.mark.asyncio
async def test_records_cas_conflict_rejected(
    client: AsyncClient, auth_headers: dict
):
    """base_version이 서버 version과 다르면 409."""
    await client.put(
        "/sync/metadata/records",
        json={"base_version": 0,
              "records": [{"record_id": "A", "encrypted_record": _b64(b"a1")}]},
        headers=auth_headers,
    )
    # 서버는 version 1인데 stale base=0으로 재시도 → 409
    resp = await client.put(
        "/sync/metadata/records",
        json={"base_version": 0,
              "records": [{"record_id": "A", "encrypted_record": _b64(b"a2")}]},
        headers=auth_headers,
    )
    assert resp.status_code == 409

    # 충돌 후 데이터 보존 (덮어쓰이지 않음)
    dl = await client.get("/sync/metadata/records", headers=auth_headers)
    rec = dl.json()["records"][0]
    assert base64.b64decode(rec["encrypted_record"]) == b"a1"


@pytest.mark.asyncio
async def test_records_upsert_updates_existing(
    client: AsyncClient, auth_headers: dict
):
    """같은 record_id 재업로드는 암호문을 갱신하고 record_version을 올린다."""
    await client.put(
        "/sync/metadata/records",
        json={"base_version": 0,
              "records": [{"record_id": "A", "encrypted_record": _b64(b"old")}]},
        headers=auth_headers,
    )
    await client.put(
        "/sync/metadata/records",
        json={"base_version": 1,
              "records": [{"record_id": "A", "encrypted_record": _b64(b"new")}]},
        headers=auth_headers,
    )
    dl = await client.get("/sync/metadata/records", headers=auth_headers)
    data = dl.json()
    assert len(data["records"]) == 1
    rec = data["records"][0]
    assert base64.b64decode(rec["encrypted_record"]) == b"new"
    assert rec["record_version"] == 2


@pytest.mark.asyncio
async def test_records_purge_removes(client: AsyncClient, auth_headers: dict):
    """purge_ids에 포함된 record_id는 저장소에서 제거된다."""
    await client.put(
        "/sync/metadata/records",
        json={"base_version": 0,
              "records": [
                  {"record_id": "A", "encrypted_record": _b64(b"a")},
                  {"record_id": "B", "encrypted_record": _b64(b"b")},
              ]},
        headers=auth_headers,
    )
    # A를 purge
    await client.put(
        "/sync/metadata/records",
        json={"base_version": 1, "records": [], "purge_ids": ["A"]},
        headers=auth_headers,
    )
    dl = await client.get("/sync/metadata/records", headers=auth_headers)
    ids = [r["record_id"] for r in dl.json()["records"]]
    assert ids == ["B"]


@pytest.mark.asyncio
async def test_records_404_when_legacy_blob_only(
    client: AsyncClient, auth_headers: dict
):
    """기존 전체 blob만 있는 user는 레코드 다운로드에 404 (blob 경로 폴백 유도)."""
    # blob 업로드로 blob 모드 상태 생성
    await client.put(
        "/sync/metadata",
        content=b"legacy-blob",
        headers={**auth_headers, "Content-Type": "application/octet-stream",
                 "X-Base-Version": "0"},
    )
    resp = await client.get("/sync/metadata/records", headers=auth_headers)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_records_put_404_for_blob_user_and_blob_untouched(
    client: AsyncClient, auth_headers: dict
):
    """리뷰 PoC "PUT records (blob user)": blob 사용자의 records PUT 은 404 이고
    blob 데이터와 version 은 그대로다(S-M3)."""
    await client.put(
        "/sync/metadata",
        content=b"blob-data",
        headers={**auth_headers, "Content-Type": "application/octet-stream",
                 "X-Base-Version": "0"},
    )
    resp = await client.put(
        "/sync/metadata/records",
        json={"base_version": 1,
              "records": [{"record_id": "A", "encrypted_record": _b64(b"a")}]},
        headers=auth_headers,
    )
    assert resp.status_code == 404
    dl = await client.get("/sync/metadata", headers=auth_headers)
    assert dl.content == b"blob-data"
    assert dl.headers["X-Metadata-Version"] == "1"


@pytest.mark.asyncio
async def test_records_base_zero_conflicts_when_data_exists(
    client: AsyncClient, auth_headers: dict
):
    """base_version=0 은 생성 전용: 데이터가 있으면 409 metadata_exists."""
    body = {"base_version": 0,
            "records": [{"record_id": "A", "encrypted_record": _b64(b"a")}]}
    assert (await client.put(
        "/sync/metadata/records", json=body, headers=auth_headers)).status_code == 200
    resp = await client.put("/sync/metadata/records", json=body, headers=auth_headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "metadata_exists"


@pytest.mark.asyncio
async def test_records_status_reports_version_and_mode(
    client: AsyncClient, auth_headers: dict
):
    """records 사용자도 status 에 version 이 보인다."""
    await client.put(
        "/sync/metadata/records",
        json={"base_version": 0,
              "records": [{"record_id": "A", "encrypted_record": _b64(b"a")}]},
        headers=auth_headers,
    )
    data = (await client.get("/sync/metadata/status", headers=auth_headers)).json()
    assert data["version"] == 1
    assert data["mode"] == "records"


@pytest.mark.asyncio
async def test_records_upload_invalid_base64(
    client: AsyncClient, auth_headers: dict
):
    """encrypted_record가 유효한 base64가 아니면 422."""
    resp = await client.put(
        "/sync/metadata/records",
        json={"base_version": 0,
              "records": [{"record_id": "A", "encrypted_record": "!!!not-b64"}]},
        headers=auth_headers,
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_records_no_auth(client: AsyncClient):
    """인증 없이 접근 시 401/403."""
    resp = await client.get("/sync/metadata/records")
    assert resp.status_code in (401, 403)
