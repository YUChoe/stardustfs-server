"""디바이스 소스 레지스트리(신고/조회) 엔드포인트 테스트."""
from __future__ import annotations

import pytest
from httpx import AsyncClient

import aiosqlite


from tests.helpers import device_headers_for, make_device, make_user


async def _register(db: aiosqlite.Connection, user_id: str, name: str) -> str:
    return await make_device(db, user_id, name=name, os="Linux")


@pytest.mark.asyncio
async def test_report_and_list_sources(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """신고한 소스가 조회에 device 정보와 함께 나타난다."""
    dev_id = await _register(db, auth_user_id, "PC-A")
    auth_headers = await device_headers_for(db, auth_user_id, dev_id)
    resp = await client.put(
        f"/devices/{dev_id}/sources",
        json={"sources": [
            {"source_id": "loop-1", "type": "loopback",
             "capacity_bytes": 1000, "used_bytes": 300},
            {"source_id": "loop-2", "type": "loopback",
             "capacity_bytes": 2000, "used_bytes": 0},
        ]},
        headers=auth_headers,
    )
    assert resp.status_code == 200

    resp = await client.get("/devices/sources", headers=auth_headers)
    assert resp.status_code == 200
    rows = resp.json()
    assert len(rows) == 2
    by_id = {r["source_id"]: r for r in rows}
    assert by_id["loop-1"]["device_id"] == dev_id
    assert by_id["loop-1"]["device_name"] == "PC-A"
    assert by_id["loop-1"]["capacity_bytes"] == 1000
    assert by_id["loop-1"]["used_bytes"] == 300
    assert by_id["loop-1"]["is_online"] is True


@pytest.mark.asyncio
async def test_source_state_reported_and_defaulted(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """state를 신고하면 조회에 반영되고, 미전송(구버전)이면 'ready'로 기본 처리된다."""
    dev_id = await _register(db, auth_user_id, "PC-A")
    auth_headers = await device_headers_for(db, auth_user_id, dev_id)
    resp = await client.put(
        f"/devices/{dev_id}/sources",
        json={"sources": [
            {"source_id": "init", "type": "loopback",
             "capacity_bytes": 10, "used_bytes": 0, "state": "initializing"},
            {"source_id": "noState", "type": "loopback",
             "capacity_bytes": 10, "used_bytes": 0},  # state 미전송 → ready
        ]},
        headers=auth_headers,
    )
    assert resp.status_code == 200
    rows = (await client.get("/devices/sources", headers=auth_headers)).json()
    by_id = {r["source_id"]: r for r in rows}
    assert by_id["init"]["state"] == "initializing"
    assert by_id["noState"]["state"] == "ready"


@pytest.mark.asyncio
async def test_report_replaces_previous(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """재신고는 전량 교체(멱등)된다."""
    dev_id = await _register(db, auth_user_id, "PC-A")
    auth_headers = await device_headers_for(db, auth_user_id, dev_id)
    await client.put(
        f"/devices/{dev_id}/sources",
        json={"sources": [{"source_id": "old", "type": "loopback",
                           "capacity_bytes": 1, "used_bytes": 0}]},
        headers=auth_headers,
    )
    await client.put(
        f"/devices/{dev_id}/sources",
        json={"sources": [{"source_id": "new", "type": "loopback",
                           "capacity_bytes": 2, "used_bytes": 0}]},
        headers=auth_headers,
    )
    rows = (await client.get("/devices/sources", headers=auth_headers)).json()
    assert [r["source_id"] for r in rows] == ["new"]


@pytest.mark.asyncio
async def test_report_unknown_device_rejected(
    client: AsyncClient, auth_headers: dict
):
    """토큰 device_id 가 아닌(존재하지 않는) device 신고는 403 device_mismatch."""
    resp = await client.put(
        "/devices/nonexistent/sources",
        json={"sources": []},
        headers=auth_headers,
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == "device_mismatch"


@pytest.mark.asyncio
async def test_ownership_isolation(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """다른 사용자의 device에는 신고할 수 없고, 조회는 본인 것만 반환한다."""
    dev_id = await _register(db, auth_user_id, "PC-A")

    # 두 번째 사용자(자기 기기 토큰)
    other_id = await make_user(db, "other@example.com")
    other_dev = await _register(db, other_id, "other-pc")
    other_headers = await device_headers_for(db, other_id, other_dev)

    # 타인이 내 device에 신고 시도 → 403
    resp = await client.put(
        f"/devices/{dev_id}/sources",
        json={"sources": [{"source_id": "x", "type": "loopback",
                           "capacity_bytes": 1, "used_bytes": 0}]},
        headers=other_headers,
    )
    assert resp.status_code == 403

    # 타인의 조회에는 내 소스가 없어야 한다
    rows = (await client.get("/devices/sources", headers=other_headers)).json()
    assert rows == []


@pytest.mark.asyncio
async def test_inventory_merges_devices_and_sources(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """인벤토리가 디바이스 목록과 소스를 한 번에 돌려준다.

    /devices와 /devices/sources를 따로 부르면 화면 하나에 왕복이 두 번 생긴다
    (GUI가 주기 폴링하므로 그만큼 반복된다).
    """
    dev_a = await _register(db, auth_user_id, "inv-a")
    dev_b = await _register(db, auth_user_id, "inv-b")
    auth_headers = await device_headers_for(db, auth_user_id, dev_a)
    await client.put(
        f"/devices/{dev_a}/sources",
        json={"sources": [
            {"source_id": "s2", "type": "loopback",
             "capacity_bytes": 200, "used_bytes": 20, "state": "ready"},
            {"source_id": "s1", "type": "loopback",
             "capacity_bytes": 100, "used_bytes": 10, "state": "initializing"},
        ]},
        headers=auth_headers,
    )

    r = await client.get("/devices/inventory", headers=auth_headers)
    assert r.status_code == 200
    devices = {d["id"]: d for d in r.json()["devices"]}
    assert set(devices) == {dev_a, dev_b}

    # 소스는 source_id 순으로 정렬돼 오고, 소스가 없는 디바이스는 빈 목록이다
    assert [s["source_id"] for s in devices[dev_a]["sources"]] == ["s1", "s2"]
    assert devices[dev_b]["sources"] == []
    s1 = devices[dev_a]["sources"][0]
    assert s1["capacity_bytes"] == 100
    assert s1["used_bytes"] == 10
    assert s1["state"] == "initializing"
    # 디바이스 필드는 /devices와 동일하다
    assert devices[dev_a]["name"] == "inv-a"
    assert devices[dev_a]["is_online"] is True


@pytest.mark.asyncio
async def test_inventory_matches_separate_endpoints(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """인벤토리 결과가 기존 두 엔드포인트 조합과 일치한다."""
    dev = await _register(db, auth_user_id, "inv-c")
    auth_headers = await device_headers_for(db, auth_user_id, dev)
    await client.put(
        f"/devices/{dev}/sources",
        json={"sources": [
            {"source_id": "sA", "type": "loopback",
             "capacity_bytes": 500, "used_bytes": 50, "state": "ready"},
        ]},
        headers=auth_headers,
    )

    inventory = (await client.get(
        "/devices/inventory", headers=auth_headers)).json()["devices"]
    devices = (await client.get("/devices", headers=auth_headers)).json()
    sources = (await client.get(
        "/devices/sources", headers=auth_headers)).json()

    assert [
        {k: v for k, v in d.items() if k != "sources"} for d in inventory
    ] == devices
    merged = [
        {"source_id": s["source_id"], "type": s["type"],
         "capacity_bytes": s["capacity_bytes"], "used_bytes": s["used_bytes"],
         "state": s["state"], "updated_at": s["updated_at"]}
        for s in sources
    ]
    assert inventory[0]["sources"] == merged


@pytest.mark.asyncio
async def test_inventory_is_owner_scoped(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """남의 디바이스·소스는 인벤토리에 들어오지 않는다."""
    mine = await _register(db, auth_user_id, "inv-mine")
    auth_headers = await device_headers_for(db, auth_user_id, mine)

    await db.execute(
        "INSERT INTO users (id, email, password_hash) VALUES (?, ?, ?)",
        ("other-user", "other-inv@example.com", "x"),
    )
    await db.execute(
        "INSERT INTO devices (id, user_id, name, os, connection_address, "
        "enrolled_at) VALUES (?, ?, ?, ?, ?, datetime('now'))",
        ("other-dev", "other-user", "theirs", "Linux", "10.0.0.9:9000"),
    )
    await db.execute(
        "INSERT INTO device_sources (device_id, source_id, type, "
        "capacity_bytes, used_bytes) VALUES (?, ?, ?, ?, ?)",
        ("other-dev", "their-src", "loopback", 1, 0),
    )
    await db.commit()

    devices = (await client.get(
        "/devices/inventory", headers=auth_headers)).json()["devices"]
    assert [d["id"] for d in devices] == [mine]
    assert devices[0]["sources"] == []


@pytest.mark.asyncio
async def test_inventory_empty_without_devices(
    client: AsyncClient, web_headers: dict
):
    r = await client.get("/devices/inventory", headers=web_headers)
    assert r.status_code == 200
    assert r.json()["devices"] == []


@pytest.mark.asyncio
async def test_pending_and_revoked_devices_hidden_from_sources_and_inventory(
    client: AsyncClient, db: aiosqlite.Connection, auth_user_id: str
):
    """등록 대기·폐기 기기는 소스 목록과 인벤토리에서 빠진다."""
    active = await _register(db, auth_user_id, "act")
    pending = await make_device(db, auth_user_id, name="pend", enrolled=False)
    revoked = await _register(db, auth_user_id, "rev")
    await db.execute("UPDATE devices SET revoked_at = datetime('now') WHERE id = ?", (revoked,))
    for dev in (active, pending, revoked):
        await db.execute(
            "INSERT INTO device_sources (device_id, source_id, type) VALUES (?, 's', 'loopback')",
            (dev,),
        )
    await db.commit()
    headers = await device_headers_for(db, auth_user_id, active)

    sources = (await client.get("/devices/sources", headers=headers)).json()
    assert [s["device_id"] for s in sources] == [active]
    inventory = (await client.get("/devices/inventory", headers=headers)).json()
    assert [d["id"] for d in inventory["devices"]] == [active]
