"""디바이스 소스 레지스트리(신고/조회) 엔드포인트 테스트."""
from __future__ import annotations

import pytest
from httpx import AsyncClient

import aiosqlite

from app.security import create_access_token, hash_password


async def _register(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/devices",
        json={"name": name, "os": "Linux", "connection_address": "10.0.0.1:9000"},
        headers=headers,
    )
    assert resp.status_code == 201
    return resp.json()["id"]


@pytest.mark.asyncio
async def test_report_and_list_sources(client: AsyncClient, auth_headers: dict):
    """신고한 소스가 조회에 device 정보와 함께 나타난다."""
    dev_id = await _register(client, auth_headers, "PC-A")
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
    client: AsyncClient, auth_headers: dict
):
    """state를 신고하면 조회에 반영되고, 미전송(구버전)이면 'ready'로 기본 처리된다."""
    dev_id = await _register(client, auth_headers, "PC-A")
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
async def test_report_replaces_previous(client: AsyncClient, auth_headers: dict):
    """재신고는 전량 교체(멱등)된다."""
    dev_id = await _register(client, auth_headers, "PC-A")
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
    """존재하지 않는 device 신고는 404."""
    resp = await client.put(
        "/devices/nonexistent/sources",
        json={"sources": []},
        headers=auth_headers,
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_ownership_isolation(client: AsyncClient, auth_headers: dict,
                                   db: aiosqlite.Connection):
    """다른 사용자의 device에는 신고할 수 없고, 조회는 본인 것만 반환한다."""
    dev_id = await _register(client, auth_headers, "PC-A")

    # 두 번째 사용자
    other_hash = hash_password("password456")
    cur = await db.execute(
        "INSERT INTO users (email, password_hash) VALUES (?, ?) RETURNING id",
        ("other@example.com", other_hash),
    )
    other_id = (await cur.fetchone())["id"]
    await db.commit()
    other_headers = {"Authorization": f"Bearer {create_access_token({'sub': other_id})}"}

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
    client: AsyncClient, auth_headers: dict
):
    """인벤토리가 디바이스 목록과 소스를 한 번에 돌려준다.

    /devices와 /devices/sources를 따로 부르면 화면 하나에 왕복이 두 번 생긴다
    (GUI가 주기 폴링하므로 그만큼 반복된다).
    """
    dev_a = await _register(client, auth_headers, "inv-a")
    dev_b = await _register(client, auth_headers, "inv-b")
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
    client: AsyncClient, auth_headers: dict
):
    """인벤토리 결과가 기존 두 엔드포인트 조합과 일치한다."""
    dev = await _register(client, auth_headers, "inv-c")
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
    client: AsyncClient, auth_headers: dict, db: aiosqlite.Connection
):
    """남의 디바이스·소스는 인벤토리에 들어오지 않는다."""
    mine = await _register(client, auth_headers, "inv-mine")

    await db.execute(
        "INSERT INTO users (id, email, password_hash) VALUES (?, ?, ?)",
        ("other-user", "other-inv@example.com", hash_password("pw12345678")),
    )
    await db.execute(
        "INSERT INTO devices (id, user_id, name, os, connection_address) "
        "VALUES (?, ?, ?, ?, ?)",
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
    client: AsyncClient, auth_headers: dict
):
    r = await client.get("/devices/inventory", headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["devices"] == []
