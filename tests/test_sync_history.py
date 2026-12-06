"""메타데이터 보관·버전 조회·스냅샷 테스트 (requirements 14, 15 / design 10~11장).

Property P5(보관 범위 안의 모든 버전 조회), P6(스냅샷 정확성, 속성 기반)을 포함한다.
"""
from __future__ import annotations

import asyncio
import base64

import aiosqlite
import pytest
from httpx import AsyncClient
from hypothesis import HealthCheck, given, settings, strategies as st

from app.database import SCHEMA_SQL, _migrate
from app.exceptions import StardustException
from app.services.sync_service import SyncService

OCTET = {"Content-Type": "application/octet-stream"}


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


async def _put_blob(client, headers, blob: bytes, base: int):
    return await client.put(
        "/sync/metadata", content=blob,
        headers={**headers, **OCTET, "X-Base-Version": str(base)})


async def _put_records(client, headers, base: int, upserts=(), purges=()):
    return await client.put(
        "/sync/metadata/records",
        json={"base_version": base,
              "records": [{"record_id": r, "encrypted_record": _b64(raw)}
                          for r, raw in upserts],
              "purge_ids": list(purges)},
        headers=headers)


# --- blob 모드 보관 ---

@pytest.mark.asyncio
async def test_21st_upload_drops_oldest_and_keeps_twenty(
    client: AsyncClient, auth_headers: dict
):
    """Property P5: 21번째 업로드 후 가장 오래된 버전은 410, 나머지 20개는 조회된다."""
    for version in range(1, 22):
        resp = await _put_blob(client, auth_headers, f"blob-{version}".encode(), version - 1)
        assert resp.status_code == 200

    gone = await client.get("/sync/metadata", params={"version": 1}, headers=auth_headers)
    assert gone.status_code == 410
    assert gone.json()["code"] == "version_not_retained"
    for version in range(2, 22):
        got = await client.get(
            "/sync/metadata", params={"version": version}, headers=auth_headers)
        assert got.status_code == 200, version
        assert got.content == f"blob-{version}".encode()
        assert got.headers["X-Metadata-Version"] == str(version)
    # 보관 범위 위의 버전은 404
    assert (await client.get(
        "/sync/metadata", params={"version": 30}, headers=auth_headers)).status_code == 404
    # 기본 GET 은 최신
    assert (await client.get("/sync/metadata", headers=auth_headers)).content == b"blob-21"


@pytest.mark.asyncio
async def test_keep_versions_is_configurable(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, monkeypatch
):
    monkeypatch.setenv("STARDUST_METADATA_KEEP_VERSIONS", "3")
    for version in range(1, 7):
        await _put_blob(client, auth_headers, f"b{version}".encode(), version - 1)
    cursor = await db.execute("SELECT version FROM metadata_backups ORDER BY version")
    assert [r["version"] for r in await cursor.fetchall()] == [4, 5, 6]


@pytest.mark.asyncio
async def test_versions_listing_blob(
    client: AsyncClient, auth_headers: dict, auth_device_id: str
):
    await _put_blob(client, auth_headers, b"aaaa", 0)
    await _put_blob(client, auth_headers, b"bb", 1)
    data = (await client.get("/sync/metadata/versions", headers=auth_headers)).json()
    assert data["mode"] == "blob"
    assert data["current_version"] == 2
    assert [v["version"] for v in data["versions"]] == [2, 1]
    assert [v["size"] for v in data["versions"]] == [2, 4]
    assert all(v["uploaded_by_device_id"] == auth_device_id for v in data["versions"])
    assert all(v["uploaded_at"] for v in data["versions"])


@pytest.mark.asyncio
async def test_uploaded_by_device_survives_device_deletion(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_device_id: str
):
    await _put_blob(client, auth_headers, b"data", 0)
    await db.execute("DELETE FROM devices WHERE id = ?", (auth_device_id,))
    await db.commit()
    cursor = await db.execute("SELECT uploaded_by_device_id FROM metadata_backups")
    assert (await cursor.fetchone())["uploaded_by_device_id"] == auth_device_id


@pytest.mark.asyncio
async def test_rejected_writes_leave_all_versions_intact(
    client: AsyncClient, auth_headers: dict
):
    """Property P5: 헤더 없음/불일치 PUT 은 어떤 버전도 바꾸거나 지우지 않는다."""
    for version in range(1, 4):
        await _put_blob(client, auth_headers, f"v{version}".encode(), version - 1)
    await client.put("/sync/metadata", content=b"evil", headers={**auth_headers, **OCTET})
    await _put_blob(client, auth_headers, b"evil", 1)
    await _put_blob(client, auth_headers, b"evil", 0)
    for version in range(1, 4):
        got = await client.get("/sync/metadata", params={"version": version},
                               headers=auth_headers)
        assert got.content == f"v{version}".encode()


@pytest.mark.asyncio
async def test_versions_for_records_user_reports_floor(
    client: AsyncClient, auth_headers: dict
):
    await _put_records(client, auth_headers, 0, [("A", b"a")])
    data = (await client.get("/sync/metadata/versions", headers=auth_headers)).json()
    assert data == {"mode": "records", "current_version": 1, "restorable_from_version": 0}


@pytest.mark.asyncio
async def test_versions_for_empty_user(client: AsyncClient, auth_headers: dict):
    data = (await client.get("/sync/metadata/versions", headers=auth_headers)).json()
    assert data == {"mode": "none", "current_version": 0, "versions": []}


# --- records 모드 이력·스냅샷 ---

@pytest.mark.asyncio
async def test_records_history_keeps_prior_rows_on_upsert_and_purge(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict
):
    """리뷰 PoC "force overwrite rows kept": 업서트·purge 가 이전 행을 소실시키지 않는다."""
    await _put_records(client, auth_headers, 0, [("A", b"a1"), ("B", b"b1")])
    await _put_records(client, auth_headers, 1, [("A", b"a2")])
    await _put_records(client, auth_headers, 2, purges=["B"])

    cursor = await db.execute(
        "SELECT record_id, record_version, superseded_by_version, purged "
        "FROM metadata_records_history ORDER BY id")
    rows = [tuple(r) for r in await cursor.fetchall()]
    assert rows == [("A", 1, 2, 0), ("B", 1, 3, 1)]


@pytest.mark.asyncio
async def test_snapshot_endpoint_shape_and_values(
    client: AsyncClient, auth_headers: dict
):
    await _put_records(client, auth_headers, 0, [("A", b"a1"), ("B", b"b1")])   # v1
    await _put_records(client, auth_headers, 1, [("A", b"a2")], purges=["B"])    # v2
    await _put_records(client, auth_headers, 2, [("C", b"c3")])                  # v3

    async def snap(v: int) -> dict:
        resp = await client.get("/sync/metadata/records/snapshot",
                                params={"version": v}, headers=auth_headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["version"] == v and body["current_version"] == 3
        return {r["record_id"]: (r["record_version"], base64.b64decode(r["encrypted_record"]))
                for r in body["records"]}

    assert await snap(0) == {}
    assert await snap(1) == {"A": (1, b"a1"), "B": (1, b"b1")}
    assert await snap(2) == {"A": (2, b"a2")}
    assert await snap(3) == {"A": (2, b"a2"), "C": (3, b"c3")}


@pytest.mark.asyncio
async def test_snapshot_errors(client: AsyncClient, auth_headers: dict):
    # records 데이터가 없는 사용자와 blob 사용자: 404
    resp = await client.get("/sync/metadata/records/snapshot", params={"version": 0},
                            headers=auth_headers)
    assert resp.status_code == 404
    await _put_blob(client, auth_headers, b"blob", 0)
    resp = await client.get("/sync/metadata/records/snapshot", params={"version": 1},
                            headers=auth_headers)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_snapshot_beyond_current_is_404_and_negative_is_422(
    client: AsyncClient, auth_headers: dict
):
    await _put_records(client, auth_headers, 0, [("A", b"a")])
    assert (await client.get("/sync/metadata/records/snapshot", params={"version": 2},
                             headers=auth_headers)).status_code == 404
    assert (await client.get("/sync/metadata/records/snapshot", params={"version": -1},
                             headers=auth_headers)).status_code == 422


@pytest.mark.asyncio
async def test_old_history_trimmed_and_floor_raised(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_user_id: str
):
    await _put_records(client, auth_headers, 0, [("A", b"a1")])      # v1
    await _put_records(client, auth_headers, 1, [("A", b"a2")])      # v2: A@1 → 이력(sb=2)
    await _put_records(client, auth_headers, 2, [("A", b"a3")])      # v3: A@2 → 이력(sb=3)
    await db.execute(
        "UPDATE metadata_records_history SET superseded_at = '2000-01-01 00:00:00' "
        "WHERE superseded_by_version = 2")
    await db.commit()

    await _put_records(client, auth_headers, 3, [("B", b"b4")])      # v4 → 정리 실행
    cursor = await db.execute(
        "SELECT superseded_by_version FROM metadata_records_history ORDER BY id")
    assert [r["superseded_by_version"] for r in await cursor.fetchall()] == [3]

    versions = (await client.get("/sync/metadata/versions", headers=auth_headers)).json()
    assert versions["restorable_from_version"] == 2

    gone = await client.get("/sync/metadata/records/snapshot", params={"version": 1},
                            headers=auth_headers)
    assert gone.status_code == 410
    assert gone.json()["code"] == "version_not_retained"
    # floor 이상은 정확하다: V=2 는 A@2 만, V=3 은 A@3
    snap2 = (await client.get("/sync/metadata/records/snapshot", params={"version": 2},
                              headers=auth_headers)).json()
    assert [(r["record_id"], r["record_version"]) for r in snap2["records"]] == [("A", 2)]
    snap3 = (await client.get("/sync/metadata/records/snapshot", params={"version": 3},
                              headers=auth_headers)).json()
    assert [(r["record_id"], r["record_version"]) for r in snap3["records"]] == [("A", 3)]


@pytest.mark.asyncio
async def test_history_days_setting_controls_retention(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, monkeypatch
):
    monkeypatch.setenv("STARDUST_METADATA_RECORDS_HISTORY_DAYS", "1")
    await _put_records(client, auth_headers, 0, [("A", b"a1")])
    await _put_records(client, auth_headers, 1, [("A", b"a2")])
    await db.execute(
        "UPDATE metadata_records_history SET superseded_at = datetime('now', '-2 days')")
    await db.commit()
    await _put_records(client, auth_headers, 2, [("B", b"b")])
    cursor = await db.execute("SELECT COUNT(*) AS c FROM metadata_records_history")
    assert (await cursor.fetchone())["c"] == 0


# --- Property P6: 속성 기반 스냅샷 정확성 ---

_IDS = ["a", "b", "c", "d"]
_op = st.tuples(
    st.lists(st.sampled_from(_IDS), max_size=4),   # upserts
    st.lists(st.sampled_from(_IDS), max_size=3),   # purges
)


async def _run_scenario(ops, trim_through: int | None) -> None:
    conn = await aiosqlite.connect(":memory:")
    try:
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.executescript(SCHEMA_SQL)
        await _migrate(conn)
        conn.row_factory = aiosqlite.Row
        await conn.execute("INSERT INTO users (id, email) VALUES ('u1', 'u1@example.com')")
        await conn.commit()
        service = SyncService(conn)

        state: dict[str, tuple[int, bytes]] = {}
        model: dict[int, dict] = {0: {}}
        version = 0
        for upserts, purges in ops:
            new_version = version + 1
            records = [{"record_id": r, "encrypted_record": f"{r}@{new_version}".encode()}
                      for r in upserts]
            await service.upload_records("u1", version, records, purges)
            for record in records:
                state[record["record_id"]] = (new_version, record["encrypted_record"])
            for rid in purges:
                state.pop(rid, None)
            version = new_version
            model[version] = dict(state)

        floor = 0
        if trim_through is not None and version > 0:
            limit = min(trim_through, version)
            await conn.execute(
                "UPDATE metadata_records_history SET superseded_at = '2000-01-01 00:00:00' "
                "WHERE superseded_by_version <= ?", (limit,))
            await conn.commit()
            # 정리는 다음 업로드에서 일어난다(빈 배치로 version 만 올린다)
            await service.upload_records("u1", version, [], [])
            version += 1
            model[version] = dict(state)
            cursor = await conn.execute(
                "SELECT history_floor FROM metadata_version WHERE user_id = 'u1'")
            floor = (await cursor.fetchone())["history_floor"]

        for v in range(0, version + 1):
            if v < floor:
                with pytest.raises(StardustException) as info:
                    await service.records_snapshot("u1", v)
                assert info.value.status_code == 410
                continue
            _, rows = await service.records_snapshot("u1", v)
            got = {r["record_id"]: (r["record_version"], r["encrypted_record"]) for r in rows}
            assert got == model[v], (v, floor)
            assert len(rows) == len(got)  # 같은 record_id 가 두 번 나오지 않는다
    finally:
        await conn.close()


@settings(max_examples=60, deadline=None,
          suppress_health_check=[HealthCheck.too_slow])
@given(ops=st.lists(_op, min_size=1, max_size=10),
       trim_through=st.one_of(st.none(), st.integers(min_value=1, max_value=12)))
def test_property_p6_snapshot_matches_model(ops, trim_through):
    """임의의 업서트/purge 시퀀스에서 V >= history_floor 인 snapshot(V) 가 모델과 같다."""
    asyncio.run(_run_scenario(ops, trim_through))
