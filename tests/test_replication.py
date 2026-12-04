"""리플리케이션(레지스트리/배치/회계/건강성) 엔드포인트 테스트."""
from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.security import decode_token
from tests.helpers import device_headers_for, make_device, make_user


async def _token(client: AsyncClient, email: str) -> str:
    """사용자를 만들고 그 사용자의 기기 하나(tok-<email>)의 access 토큰을 돌려준다."""
    db = client.test_db
    user_id = await make_user(db, email)
    device_id = await make_device(db, user_id, name=f"tok-{email}")
    headers = await device_headers_for(db, user_id, device_id)
    return headers["Authorization"].split(" ", 1)[1]


def _h(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _user_id(db, email: str) -> str:
    """이메일로 user_id를 얻는다(서비스 직접 호출 테스트용)."""
    cur = await db.execute("SELECT id FROM users WHERE email = ?", (email,))
    return (await cur.fetchone())["id"]


def _own_device(token: str) -> str:
    """토큰(기기 access)이 가리키는 기기의 device_id."""
    return decode_token(token)["device_id"]


async def _device(client: AsyncClient, token: str, name: str) -> str:
    """토큰 사용자의 등록 완료 기기를 추가로 만든다(토큰의 기기와는 별개)."""
    user_id = decode_token(token)["sub"]
    return await make_device(
        client.test_db, user_id, name=name, connection_address="127.0.0.1:9090"
    )


@pytest.mark.asyncio
async def test_policy_returns_defaults(client: AsyncClient):
    a = await _token(client, "rep-policy@example.com")
    r = await client.get("/replication/policy", headers=_h(a))
    assert r.status_code == 200
    body = r.json()
    assert body["reciprocity_fraction"] == 0.5   # 폐기 예정(구버전 호환)
    assert body["min_replicas"] == 1              # 폐기 예정(구버전 호환)
    # 목표 카피 수와 호스팅 상한(프로비저닝)
    assert body["target_copies"] == 3
    assert body["hosting_quota_bytes"] > 0
    # 프로비저닝 스위치는 기본 허용
    assert body["p2p_enabled"] is True
    assert body["hosting_enabled"] is True


@pytest.mark.asyncio
async def test_policy_reflects_provisioning_switches(
    client: AsyncClient, monkeypatch
):
    """설정으로 p2p/호스팅을 끄면 정책 응답에 반영된다(엔터프라이즈 격리 등)."""
    import app.routers.replication as replication_module
    from app.config import get_settings

    # get_settings는 lru_cache로 공유되므로 라우터가 쓰는 참조를 사본으로 교체한다.
    gated = get_settings().model_copy(
        update={"policy_p2p_enabled": True,
                "replication_hosting_enabled": False}
    )
    monkeypatch.setattr(replication_module, "get_settings", lambda: gated)

    a = await _token(client, "rep-policy-switch@example.com")
    r = await client.get("/replication/policy", headers=_h(a))
    body = r.json()
    assert body["p2p_enabled"] is True
    assert body["hosting_enabled"] is False


@pytest.mark.asyncio
async def test_policy_requires_auth(client: AsyncClient):
    r = await client.get("/replication/policy")
    assert r.status_code in (401, 403)


@pytest.mark.asyncio
async def test_register_chunk_and_replica_and_list(client: AsyncClient):
    a = await _token(client, "rep-a@example.com")
    b = await _token(client, "rep-b@example.com")
    dev_b = await _device(client, b, "host-b")

    # A가 청크 등록
    r = await client.post(
        "/replication/chunks",
        json={"chunk_id": "c1", "file_ref": "f1", "idx": 0, "size": 100},
        headers=_h(a),
    )
    assert r.status_code == 200

    # A가 B의 디바이스에 복제본 저장 확정
    r = await client.post(
        "/replication/replicas",
        json={"chunk_id": "c1", "holder_device_id": dev_b},
        headers=_h(a),
    )
    assert r.status_code == 200

    # 홀더 목록 조회
    r = await client.get("/replication/replicas/c1", headers=_h(a))
    assert r.status_code == 200
    holders = r.json()
    assert len(holders) == 1
    assert holders[0]["device_id"] == dev_b
    assert holders[0]["is_online"] is True

    # 건강성: 카피 수 1, 서로 다른 기기 수 1
    r = await client.get("/replication/health/c1", headers=_h(a))
    assert r.json() == {
        "chunk_id": "c1", "total": 1, "online": 1,
        "devices": 1, "online_devices": 1,
    }


@pytest.mark.asyncio
async def test_list_chunks_by_file_ref_owner_scoped(client: AsyncClient):
    a = await _token(client, "rep-k@example.com")
    b = await _token(client, "rep-l@example.com")
    # A가 file_ref="fr1"에 청크 2개 등록(idx 역순으로 넣어도 정렬 확인)
    for chunk_id, idx in (("k1", 1), ("k0", 0)):
        await client.post(
            "/replication/chunks",
            json={"chunk_id": chunk_id, "file_ref": "fr1", "idx": idx, "size": 10},
            headers=_h(a),
        )
    # B가 다른 file_ref에 등록(격리 확인)
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "kb", "file_ref": "fr1", "idx": 0, "size": 10},
        headers=_h(b),
    )
    r = await client.get("/replication/chunks/fr1", headers=_h(a))
    assert r.status_code == 200
    rows = r.json()
    assert [row["chunk_id"] for row in rows] == ["k0", "k1"]  # idx 순
    # B는 자신의 청크만
    r = await client.get("/replication/chunks/fr1", headers=_h(b))
    assert [row["chunk_id"] for row in r.json()] == ["kb"]
    # 등록 없는 file_ref → 빈 목록
    r = await client.get("/replication/chunks/none", headers=_h(a))
    assert r.json() == []


@pytest.mark.asyncio
async def test_replica_requires_owned_chunk(client: AsyncClient):
    a = await _token(client, "rep-c@example.com")
    b = await _token(client, "rep-d@example.com")
    dev_a = await _device(client, a, "host-a")
    # B가 등록한 청크
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "cb", "file_ref": "f", "idx": 0, "size": 10},
        headers=_h(b),
    )
    # A가 B 소유 청크에 복제 기록 시도 → 404
    r = await client.post(
        "/replication/replicas",
        json={"chunk_id": "cb", "holder_device_id": dev_a},
        headers=_h(a),
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_placement_respects_quota_and_exclude(client: AsyncClient, db):
    """배치는 서버 할당량(quota - hosted)과 exclude를 따른다.

    제공 용량 비율(RECIPROCITY_FRACTION)은 폐기됐다 — 상한은 서버가 정한다.
    """
    from app.services.replication_service import ReplicationService

    a = await _token(client, "rep-e@example.com")
    b = await _token(client, "rep-f@example.com")
    dev_b = await _device(client, b, "host-b")
    service = ReplicationService(db)

    # 할당량 50 → size 40이면 후보
    await service.set_hosting_quota(dev_b, 50)
    r = await client.post(
        "/replication/placement", json={"size": 40, "count": 3}, headers=_h(a)
    )
    assert any(h["device_id"] == dev_b for h in r.json()["holders"])

    # size 60 → 50 < 60 → 할당량 초과로 제외
    r = await client.post(
        "/replication/placement", json={"size": 60, "count": 3}, headers=_h(a)
    )
    assert all(h["device_id"] != dev_b for h in r.json()["holders"])

    # exclude로 제외
    r = await client.post(
        "/replication/placement",
        json={"size": 40, "count": 3, "exclude": [dev_b]}, headers=_h(a),
    )
    assert all(h["device_id"] != dev_b for h in r.json()["holders"])


@pytest.mark.asyncio
async def test_zero_quota_device_never_placed(client: AsyncClient, db):
    """할당량 0(호스팅 금지)인 device는 배치 후보에서 제외된다.

    NULL(미지정)은 서버 기본 할당량이 적용되어 후보가 되고, 0만 금지를 뜻한다.
    """
    from app.services.replication_service import ReplicationService

    a = await _token(client, "rep-m@example.com")
    b = await _token(client, "rep-n@example.com")
    dev_b = await _device(client, b, "host-b")

    # 미지정(NULL) 상태에서는 후보가 된다
    r = await client.post(
        "/replication/placement", json={"size": 1, "count": 3}, headers=_h(a)
    )
    assert any(h["device_id"] == dev_b for h in r.json()["holders"])

    # 0으로 지정하면 호스팅 금지 → 후보에서 빠진다
    await ReplicationService(db).set_hosting_quota(dev_b, 0)
    r = await client.post(
        "/replication/placement", json={"size": 1, "count": 3}, headers=_h(a)
    )
    assert all(h["device_id"] != dev_b for h in r.json()["holders"])


@pytest.mark.asyncio
async def test_set_hosting_requires_own_device(client: AsyncClient):
    a = await _token(client, "rep-g@example.com")
    b = await _token(client, "rep-h@example.com")
    dev_b = await _device(client, b, "host-b")
    # A가 B의 디바이스 사용량 보고 시도 → 403 device_mismatch
    r = await client.post(
        "/replication/hosting",
        json={"device_id": dev_b, "hosted_bytes": 100}, headers=_h(a),
    )
    assert r.status_code == 403
    assert r.json()["code"] == "device_mismatch"
    # 같은 사용자의 다른 기기도 토큰 device_id 와 다르면 거부
    sibling = await _device(client, a, "sibling")
    r = await client.post(
        "/replication/hosting",
        json={"device_id": sibling, "hosted_bytes": 100}, headers=_h(a),
    )
    assert r.status_code == 403
    # 본인 기기는 허용
    r = await client.post(
        "/replication/hosting",
        json={"device_id": _own_device(a), "hosted_bytes": 100}, headers=_h(a),
    )
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_usage_report_reconciles_hosted_bytes(client: AsyncClient, db):
    """보관 기기가 보고한 실측 사용량으로 hosted_bytes 회계를 정렬한다.

    홀더가 청크를 직접 지우면 증감 회계가 실제보다 크게 남는다. 보고값을 채택해
    배치 가용량(상한 − 사용량)이 실제를 반영하게 한다.
    """
    from app.services.replication_service import ReplicationService

    a = await _token(client, "rep-usage@example.com")
    dev = _own_device(a)
    service = ReplicationService(db)
    await service.set_hosting_quota(dev, 1000)
    # 회계를 인위적으로 900으로 만든 뒤(가용 100), 실측 100을 보고 → 가용 900.
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "cusage", "file_ref": "f", "idx": 0, "size": 900},
        headers=_h(a),
    )
    await client.post(
        "/replication/replicas",
        json={"chunk_id": "cusage", "holder_device_id": dev}, headers=_h(a),
    )
    r = await client.post(
        "/replication/hosting",
        json={"device_id": dev, "hosted_bytes": 100, "total_bytes": 10_000},
        headers=_h(a),
    )
    assert r.status_code == 200
    cur = await db.execute(
        "SELECT hosted_bytes FROM hosting WHERE device_id = ?", (dev,)
    )
    row = await cur.fetchone()
    assert row["hosted_bytes"] == 100


@pytest.mark.asyncio
async def test_replica_record_is_idempotent_for_hosted_bytes(
    client: AsyncClient, db
):
    from app.services.replication_service import ReplicationService

    a = await _token(client, "rep-i@example.com")
    b = await _token(client, "rep-j@example.com")
    dev_b = await _device(client, b, "host-b")
    # 할당량 500 → 100바이트 청크 1개 보관 후 가용 400
    await ReplicationService(db).set_hosting_quota(dev_b, 500)
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "cidem", "file_ref": "f", "idx": 0, "size": 100},
        headers=_h(a),
    )
    # 동일 복제본 두 번 기록 → hosted_bytes는 1회만 증가(멱등)
    for _ in range(2):
        r = await client.post(
            "/replication/replicas",
            json={"chunk_id": "cidem", "holder_device_id": dev_b}, headers=_h(a),
        )
        assert r.status_code == 200
    # 가용: 500 - 100(1회만) = 400 >= 400 이어야 후보 포함
    r = await client.post(
        "/replication/placement", json={"size": 400, "count": 3}, headers=_h(a)
    )
    assert any(h["device_id"] == dev_b for h in r.json()["holders"])
    # 401 가용 초과(중복 가산됐다면 300만 남아 실패할 것) → 제외
    r = await client.post(
        "/replication/placement", json={"size": 401, "count": 3}, headers=_h(a)
    )
    assert all(h["device_id"] != dev_b for h in r.json()["holders"])


# --- 청크 무결성 해시 (chunks.hash) ---

_HASH_A = "a" * 64
_HASH_B = "b" * 64


@pytest.mark.asyncio
async def test_chunk_hash_round_trip(client: AsyncClient):
    """등록한 청크 해시가 목록 조회 응답에 그대로 실려 온다."""
    a = await _token(client, "rep-hash-rt@example.com")
    r = await client.post(
        "/replication/chunks",
        json={"chunk_id": "ch-h1", "file_ref": "fr-h1", "idx": 0,
              "size": 100, "hash": _HASH_A},
        headers=_h(a),
    )
    assert r.status_code == 200

    r = await client.get("/replication/chunks/fr-h1", headers=_h(a))
    assert r.status_code == 200
    chunks = r.json()
    assert len(chunks) == 1
    assert chunks[0]["chunk_id"] == "ch-h1"
    assert chunks[0]["hash"] == _HASH_A


@pytest.mark.asyncio
async def test_chunk_without_hash_is_null(client: AsyncClient):
    """hash 없이 등록하면(구버전 클라이언트) None으로 조회된다."""
    a = await _token(client, "rep-hash-null@example.com")
    r = await client.post(
        "/replication/chunks",
        json={"chunk_id": "ch-h2", "file_ref": "fr-h2", "idx": 0, "size": 10},
        headers=_h(a),
    )
    assert r.status_code == 200

    r = await client.get("/replication/chunks/fr-h2", headers=_h(a))
    assert r.json()[0]["hash"] is None


@pytest.mark.asyncio
async def test_chunk_hash_backfills_legacy_row(client: AsyncClient):
    """hash 없이 등록된 기존 청크를 재등록하면 해시가 채워진다."""
    a = await _token(client, "rep-hash-backfill@example.com")
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "ch-h3", "file_ref": "fr-h3", "idx": 0, "size": 10},
        headers=_h(a),
    )
    # 같은 chunk_id로 해시를 포함해 재등록(재복제 시나리오)
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "ch-h3", "file_ref": "fr-h3", "idx": 0,
              "size": 10, "hash": _HASH_A},
        headers=_h(a),
    )
    r = await client.get("/replication/chunks/fr-h3", headers=_h(a))
    assert r.json()[0]["hash"] == _HASH_A


@pytest.mark.asyncio
async def test_chunk_hash_updates_on_content_change(client: AsyncClient):
    """내용이 바뀐 청크를 재등록하면 해시가 새 값으로 갱신된다."""
    a = await _token(client, "rep-hash-update@example.com")
    for chunk_hash in (_HASH_A, _HASH_B):
        await client.post(
            "/replication/chunks",
            json={"chunk_id": "ch-h4", "file_ref": "fr-h4", "idx": 0,
                  "size": 10, "hash": chunk_hash},
            headers=_h(a),
        )
    r = await client.get("/replication/chunks/fr-h4", headers=_h(a))
    assert r.json()[0]["hash"] == _HASH_B


@pytest.mark.asyncio
async def test_chunk_hash_not_updatable_by_other_user(client: AsyncClient):
    """다른 사용자는 같은 chunk_id로 해시를 덮어쓸 수 없다."""
    a = await _token(client, "rep-hash-owner@example.com")
    b = await _token(client, "rep-hash-attacker@example.com")
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "ch-h5", "file_ref": "fr-h5", "idx": 0,
              "size": 10, "hash": _HASH_A},
        headers=_h(a),
    )
    # 타 사용자가 같은 chunk_id로 등록 시도(소유자 행은 불변이어야 함)
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "ch-h5", "file_ref": "fr-h5", "idx": 0,
              "size": 10, "hash": _HASH_B},
        headers=_h(b),
    )
    r = await client.get("/replication/chunks/fr-h5", headers=_h(a))
    assert r.json()[0]["hash"] == _HASH_A


@pytest.mark.asyncio
async def test_hash_migration_is_idempotent(client: AsyncClient, db):
    """chunks.hash 마이그레이션은 여러 번 호출해도 안전하다(멱등).

    SCHEMA_SQL로 이미 hash가 있는 DB에 _migrate를 반복 적용해도 컬럼이 중복되지
    않고 기존 데이터가 보존된다.
    """
    from app.database import _migrate

    a = await _token(client, "rep-hash-migrate@example.com")
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "ch-h6", "file_ref": "fr-h6", "idx": 0,
              "size": 10, "hash": _HASH_A},
        headers=_h(a),
    )

    await _migrate(db)
    await _migrate(db)
    cur = await db.execute("PRAGMA table_info(chunks)")
    cols = [row[1] for row in await cur.fetchall()]
    assert cols.count("hash") == 1

    r = await client.get("/replication/chunks/fr-h6", headers=_h(a))
    assert r.json()[0]["hash"] == _HASH_A


@pytest.mark.asyncio
async def test_hash_migration_adds_column_to_legacy_table(db):
    """hash 컬럼이 없는 레거시 chunks 테이블에 _migrate가 컬럼을 추가한다."""
    from app.database import _migrate

    # 레거시 스키마 재현: hash 없는 chunks 테이블
    await db.execute("DROP TABLE chunks")
    await db.execute(
        "CREATE TABLE chunks ("
        "chunk_id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL, "
        "file_ref TEXT NOT NULL, idx INTEGER NOT NULL, size INTEGER NOT NULL, "
        "created_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    await db.execute(
        "INSERT INTO chunks (chunk_id, owner_user_id, file_ref, idx, size) "
        "VALUES ('legacy', 'u1', 'fr', 0, 10)"
    )
    await db.commit()

    await _migrate(db)

    cur = await db.execute("PRAGMA table_info(chunks)")
    cols = [row[1] for row in await cur.fetchall()]
    assert "hash" in cols
    # 기존 행은 보존되고 hash는 NULL
    cur = await db.execute("SELECT hash FROM chunks WHERE chunk_id = 'legacy'")
    assert (await cur.fetchone())["hash"] is None


# --- 호스팅 상한 프로비저닝 (스펙 chunk-copy-policy Phase 1) ---

@pytest.mark.asyncio
async def test_policy_returns_device_quota(client: AsyncClient, db):
    """device_id를 주면 그 기기에 기록된 할당량을 돌려준다."""
    from app.services.replication_service import ReplicationService

    a = await _token(client, "quota-dev@example.com")
    dev = _own_device(a)
    await ReplicationService(db).set_hosting_quota(dev, 12345678)

    r = await client.get(
        "/replication/policy", params={"device_id": dev}, headers=_h(a)
    )
    assert r.status_code == 200
    assert r.json()["hosting_quota_bytes"] == 12345678


@pytest.mark.asyncio
async def test_policy_falls_back_to_default_quota(client: AsyncClient):
    """할당량이 지정되지 않은 기기는 서버 기본값을 받는다."""
    from app.config import get_settings

    a = await _token(client, "quota-default@example.com")
    dev = _own_device(a)

    r = await client.get(
        "/replication/policy", params={"device_id": dev}, headers=_h(a)
    )
    expected = get_settings().replication_default_hosting_quota_bytes
    assert r.json()["hosting_quota_bytes"] == expected


@pytest.mark.asyncio
async def test_placement_uses_quota_without_reciprocity(client: AsyncClient):
    """배치 가용량이 quota - hosted로 계산된다(제공 용량 비율 미사용).

    provided_bytes를 신고하지 않아도 기본 할당량으로 후보가 된다 — 예전에는
    provided_bytes*0.5가 0이라 후보에서 빠졌다.
    """
    owner = await _token(client, "place-owner@example.com")
    holder = await _token(client, "place-holder@example.com")
    holder_dev = await _device(client, holder, "place-holder-dev")

    r = await client.post(
        "/replication/placement",
        json={"size": 4 * 1024 * 1024, "count": 3, "exclude": []},
        headers=_h(owner),
    )
    assert r.status_code == 200
    assert holder_dev in [h["device_id"] for h in r.json()["holders"]]


@pytest.mark.asyncio
async def test_placement_excludes_device_over_quota(client: AsyncClient, db):
    """할당량을 다 쓴 기기는 후보에서 빠진다."""
    from app.services.replication_service import ReplicationService

    owner = await _token(client, "place-full-owner@example.com")
    holder = await _token(client, "place-full@example.com")
    holder_dev = await _device(client, holder, "place-full-dev")

    await ReplicationService(db).set_hosting_quota(holder_dev, 1024)  # 1KB만

    r = await client.post(
        "/replication/placement",
        json={"size": 4 * 1024 * 1024, "count": 3, "exclude": []},
        headers=_h(owner),
    )
    assert holder_dev not in [h["device_id"] for h in r.json()["holders"]]


# --- 카피 위치(기기+소스) 레지스트리 (스펙 chunk-copy-policy Phase 2) ---

@pytest.mark.asyncio
async def test_replica_is_idempotent_per_location(client: AsyncClient, db):
    """같은 기기의 서로 다른 소스는 별개 카피 위치로 센다(같은 위치는 멱등)."""
    from app.services.replication_service import ReplicationService

    a = await _token(client, "loc-owner@example.com")
    b = await _token(client, "loc-holder@example.com")
    dev = await _device(client, b, "loc-holder-dev")
    await ReplicationService(db).set_hosting_quota(dev, 10_000)
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "cloc", "file_ref": "f", "idx": 0, "size": 100},
        headers=_h(a),
    )
    for source_id, expect in (("s1", 1), ("s1", 1), ("s2", 2)):
        r = await client.post(
            "/replication/replicas",
            json={"chunk_id": "cloc", "holder_device_id": dev,
                  "source_id": source_id},
            headers=_h(a),
        )
        assert r.status_code == 200
        health = await client.get("/replication/health/cloc", headers=_h(a))
        assert health.json()["total"] == expect

    # 카피 2개가 한 기기에 몰린 상태 → 카피 수 2, 기기 수 1(Property 6)
    body = (await client.get("/replication/health/cloc", headers=_h(a))).json()
    assert body["total"] == 2
    assert body["devices"] == 1
    assert body["online_devices"] == 1
    # 위치별 회계: 카피 2개 → hosted_bytes 200
    cur = await db.execute(
        "SELECT hosted_bytes FROM hosting WHERE device_id = ?", (dev,)
    )
    assert (await cur.fetchone())["hosted_bytes"] == 200

    # 목록에 소스가 실려 온다
    holders = (
        await client.get("/replication/replicas/cloc", headers=_h(a))
    ).json()
    assert sorted(h["source_id"] for h in holders) == ["s1", "s2"]


@pytest.mark.asyncio
async def test_remove_replica_targets_one_location(client: AsyncClient, db):
    """source_id를 주면 그 위치만 지운다(나머지 카피는 남는다)."""
    from app.services.replication_service import ReplicationService

    a = await _token(client, "rmloc-owner@example.com")
    b = await _token(client, "rmloc-holder@example.com")
    dev = await _device(client, b, "rmloc-holder-dev")
    service = ReplicationService(db)
    await service.set_hosting_quota(dev, 10_000)
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "crm", "file_ref": "f", "idx": 0, "size": 100},
        headers=_h(a),
    )
    owner_id = await _user_id(db, "rmloc-owner@example.com")
    for source_id in ("s1", "s2"):
        await service.record_replica(owner_id, "crm", dev, source_id)
    assert await service.remove_replica(owner_id, "crm", dev, "s1") is True
    holders = await service.list_replicas("crm")
    assert [h["source_id"] for h in holders] == ["s2"]
    cur = await db.execute(
        "SELECT hosted_bytes FROM hosting WHERE device_id = ?", (dev,)
    )
    assert (await cur.fetchone())["hosted_bytes"] == 100


@pytest.mark.asyncio
async def test_placement_excludes_device_with_no_free_source(
    client: AsyncClient, db
):
    """모든 소스에 이미 카피가 있는 기기는 후보에서 빠진다(같은 소스 중복 금지)."""
    owner = await _token(client, "exloc-owner@example.com")
    holder = await _token(client, "exloc-holder@example.com")
    dev = _own_device(holder)
    await client.put(
        f"/devices/{dev}/sources",
        json={"sources": [
            {"source_id": "s1", "type": "loopback",
             "capacity_bytes": 10**9, "used_bytes": 0},
            {"source_id": "s2", "type": "loopback",
             "capacity_bytes": 10**9, "used_bytes": 0},
        ]},
        headers=_h(holder),
    )

    def _holders(resp):
        return [h["device_id"] for h in resp.json()["holders"]]

    # s1만 사용 중 → 아직 s2가 남아 후보 유지
    r = await client.post(
        "/replication/placement",
        json={"size": 1024, "count": 3, "exclude": [],
              "exclude_locations": [[dev, "s1"]]},
        headers=_h(owner),
    )
    assert dev in _holders(r)
    # s1·s2 모두 사용 중 → 남은 소스 없음 → 후보에서 제외
    r = await client.post(
        "/replication/placement",
        json={"size": 1024, "count": 3, "exclude": [],
              "exclude_locations": [[dev, "s1"], [dev, "s2"]]},
        headers=_h(owner),
    )
    assert dev not in _holders(r)


@pytest.mark.asyncio
async def test_migration_recreates_replicas_with_source_id(tmp_path):
    """구 스키마(UNIQUE(chunk_id, holder_device_id))를 위치 단위로 재생성한다.

    기존 카피 행은 source_id=''로 이관되고, 같은 기기의 다른 소스를 추가로 등록할 수
    있게 된다(구 제약에서는 UNIQUE 위반).
    """
    import aiosqlite

    from app.database import _migrate_replicas_location

    db_path = str(tmp_path / "old.db")
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.executescript("""
            CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY, size INTEGER);
            CREATE TABLE devices (id TEXT PRIMARY KEY);
            CREATE TABLE device_sources (
                device_id TEXT, source_id TEXT, PRIMARY KEY (device_id, source_id)
            );
            CREATE TABLE replicas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chunk_id TEXT NOT NULL,
                holder_device_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(chunk_id, holder_device_id)
            );
            INSERT INTO chunks VALUES ('c1', 100);
            INSERT INTO devices VALUES ('d1');
            INSERT INTO replicas (chunk_id, holder_device_id) VALUES ('c1', 'd1');
        """)
        await db.commit()

        await _migrate_replicas_location(db)

        cur = await db.execute("PRAGMA table_info(replicas)")
        cols = {row["name"] for row in await cur.fetchall()}
        assert "source_id" in cols
        # 기존 행이 위치 1개로 이관됨
        cur = await db.execute("SELECT chunk_id, source_id FROM replicas")
        assert [tuple(r) for r in await cur.fetchall()] == [("c1", "")]
        # 같은 기기의 다른 소스를 추가 등록할 수 있다(구 UNIQUE 제거 확인)
        await db.execute(
            "INSERT INTO replicas (chunk_id, holder_device_id, source_id) "
            "VALUES ('c1', 'd1', 's2')"
        )
        await db.commit()
        cur = await db.execute("SELECT COUNT(*) AS n FROM replicas")
        assert (await cur.fetchone())["n"] == 2
        # 같은 위치 재등록은 UNIQUE 인덱스가 막는다
        cur = await db.execute(
            "INSERT OR IGNORE INTO replicas "
            "(chunk_id, holder_device_id, source_id) VALUES ('c1', 'd1', 's2')"
        )
        assert cur.rowcount == 0
        # 멱등: 두 번 실행해도 아무 일도 하지 않는다
        await _migrate_replicas_location(db)
        cur = await db.execute("SELECT COUNT(*) AS n FROM replicas")
        assert (await cur.fetchone())["n"] == 2


@pytest.mark.asyncio
async def test_stale_heartbeat_device_excluded_everywhere(
    client: AsyncClient, db
):
    """heartbeat가 만료된 기기는 배치 후보·온라인 집계에서 빠진다.

    devices.is_online 컬럼은 heartbeat를 받을 때 1이 되기만 하고 0으로 돌아오지
    않는다. 그 컬럼으로 판정하면 죽은 기기가 영영 후보로 뽑혀 클라이언트가 전송
    타임아웃만 소진하고(실제 운영에서 관측), 카피 집계도 부풀려진다.
    """
    a = await _token(client, "rep-stale-a@example.com")
    b = await _token(client, "rep-stale-b@example.com")
    dev_b = await _device(client, b, "stale-holder")

    await client.post(
        "/replication/chunks",
        json={"chunk_id": "cstale", "file_ref": "frs", "idx": 0, "size": 10},
        headers=_h(a),
    )
    await client.post(
        "/replication/replicas",
        json={"chunk_id": "cstale", "holder_device_id": dev_b},
        headers=_h(a),
    )

    # 방금 등록 → 온라인
    r = await client.post(
        "/replication/placement", json={"size": 10, "count": 5}, headers=_h(a)
    )
    assert any(h["device_id"] == dev_b for h in r.json()["holders"])
    assert (await client.get("/replication/health/cstale", headers=_h(a))
            ).json()["online"] == 1

    # heartbeat를 만료 임계 밖으로 밀어낸다(is_online 컬럼은 1로 남겨 둔다)
    await db.execute(
        "UPDATE devices SET last_heartbeat = datetime('now', '-1 day'), "
        "is_online = 1 WHERE id = ?",
        (dev_b,),
    )
    await db.commit()

    r = await client.post(
        "/replication/placement", json={"size": 10, "count": 5}, headers=_h(a)
    )
    assert all(h["device_id"] != dev_b for h in r.json()["holders"]), (
        "heartbeat 만료 기기가 배치 후보로 남았다"
    )

    holders = (await client.get(
        "/replication/replicas/cstale", headers=_h(a))).json()
    assert holders[0]["is_online"] is False

    body = (await client.get(
        "/replication/health/cstale", headers=_h(a))).json()
    assert body["total"] == 1        # 카피는 여전히 등록되어 있고
    assert body["online"] == 0       # 지금 쓸 수 없을 뿐이다
    assert body["online_devices"] == 0


@pytest.mark.asyncio
async def test_online_judgement_accepts_both_timestamp_formats(
    client: AsyncClient, db
):
    """'T' 구분자(코드 기록)와 공백 구분자(스키마 기본값) 모두 온라인으로 읽는다."""
    a = await _token(client, "rep-fmt-a@example.com")
    b = await _token(client, "rep-fmt-b@example.com")
    dev_b = await _device(client, b, "fmt-holder")

    for expr in ("strftime('%Y-%m-%dT%H:%M:%S','now')", "datetime('now')"):
        await db.execute(
            f"UPDATE devices SET last_heartbeat = {expr} WHERE id = ?", (dev_b,)
        )
        await db.commit()
        r = await client.post(
            "/replication/placement", json={"size": 10, "count": 5},
            headers=_h(a),
        )
        assert any(h["device_id"] == dev_b for h in r.json()["holders"]), (
            f"{expr} 형식의 heartbeat를 오프라인으로 잘못 판정"
        )


@pytest.mark.asyncio
async def test_manifest_returns_chunks_with_holders(client: AsyncClient):
    """매니페스트가 청크 목록과 각 청크의 카피 위치를 한 번에 돌려준다.

    청크마다 /replication/replicas를 부르면 청크 수만큼 왕복이 생긴다.
    """
    a = await _token(client, "rep-man-a@example.com")
    b = await _token(client, "rep-man-b@example.com")
    dev_b = await _device(client, b, "man-holder")

    for idx, cid in enumerate(("mc0", "mc1", "mc2")):
        await client.post(
            "/replication/chunks",
            json={"chunk_id": cid, "file_ref": "frm", "idx": idx,
                  "size": 100 + idx, "hash": "ab" * 32},
            headers=_h(a),
        )
    # mc0에 두 위치(같은 기기의 다른 소스), mc1에 한 위치, mc2는 카피 없음
    for cid, src in (("mc0", "s1"), ("mc0", "s2"), ("mc1", "s1")):
        r = await client.post(
            "/replication/replicas",
            json={"chunk_id": cid, "holder_device_id": dev_b, "source_id": src},
            headers=_h(a),
        )
        assert r.status_code == 200

    r = await client.get("/replication/manifest/frm", headers=_h(a))
    assert r.status_code == 200
    chunks = r.json()["chunks"]

    # idx 순서와 청크 메타가 /chunks와 동일하다
    assert [c["idx"] for c in chunks] == [0, 1, 2]
    assert [c["chunk_id"] for c in chunks] == ["mc0", "mc1", "mc2"]
    assert chunks[0]["size"] == 100 and chunks[0]["hash"] == "ab" * 32

    assert sorted(h["source_id"] for h in chunks[0]["holders"]) == ["s1", "s2"]
    assert all(h["device_id"] == dev_b for h in chunks[0]["holders"])
    assert chunks[0]["holders"][0]["is_online"] is True
    assert chunks[0]["holders"][0]["connection_address"] is not None
    assert len(chunks[1]["holders"]) == 1
    assert chunks[2]["holders"] == []


@pytest.mark.asyncio
async def test_manifest_matches_per_chunk_endpoints(client: AsyncClient):
    """매니페스트 결과가 기존 개별 엔드포인트 조합과 일치한다."""
    a = await _token(client, "rep-man-c@example.com")
    b = await _token(client, "rep-man-d@example.com")
    dev_b = await _device(client, b, "man-holder-2")

    await client.post(
        "/replication/chunks",
        json={"chunk_id": "xc0", "file_ref": "frx", "idx": 0, "size": 7},
        headers=_h(a),
    )
    await client.post(
        "/replication/replicas",
        json={"chunk_id": "xc0", "holder_device_id": dev_b, "source_id": "sA"},
        headers=_h(a),
    )

    manifest = (await client.get(
        "/replication/manifest/frx", headers=_h(a))).json()["chunks"]
    chunks = (await client.get(
        "/replication/chunks/frx", headers=_h(a))).json()
    holders = (await client.get(
        "/replication/replicas/xc0", headers=_h(a))).json()

    assert [
        {k: v for k, v in c.items() if k != "holders"} for c in manifest
    ] == chunks
    assert manifest[0]["holders"] == holders


@pytest.mark.asyncio
async def test_manifest_is_owner_scoped(client: AsyncClient):
    """남의 file_ref로는 빈 매니페스트를 받는다(소유자 한정)."""
    a = await _token(client, "rep-man-e@example.com")
    b = await _token(client, "rep-man-f@example.com")
    await client.post(
        "/replication/chunks",
        json={"chunk_id": "oc0", "file_ref": "fro", "idx": 0, "size": 5},
        headers=_h(a),
    )
    r = await client.get("/replication/manifest/fro", headers=_h(b))
    assert r.status_code == 200
    assert r.json()["chunks"] == []


@pytest.mark.asyncio
async def test_manifest_hides_stale_holder_online_flag(
    client: AsyncClient, db
):
    """heartbeat가 만료된 홀더는 매니페스트에서도 오프라인으로 온다."""
    a = await _token(client, "rep-man-g@example.com")
    b = await _token(client, "rep-man-h@example.com")
    dev_b = await _device(client, b, "man-stale")

    await client.post(
        "/replication/chunks",
        json={"chunk_id": "sc0", "file_ref": "frs2", "idx": 0, "size": 5},
        headers=_h(a),
    )
    await client.post(
        "/replication/replicas",
        json={"chunk_id": "sc0", "holder_device_id": dev_b},
        headers=_h(a),
    )
    await db.execute(
        "UPDATE devices SET last_heartbeat = datetime('now', '-1 day'), "
        "is_online = 1 WHERE id = ?",
        (dev_b,),
    )
    await db.commit()

    chunks = (await client.get(
        "/replication/manifest/frs2", headers=_h(a))).json()["chunks"]
    assert chunks[0]["holders"][0]["is_online"] is False


@pytest.mark.asyncio
async def test_manifest_empty_for_unknown_file_ref(client: AsyncClient):
    a = await _token(client, "rep-man-i@example.com")
    r = await client.get("/replication/manifest/nosuchref", headers=_h(a))
    assert r.status_code == 200
    assert r.json()["chunks"] == []


@pytest.mark.asyncio
async def test_policy_device_id_must_be_own(client: AsyncClient):
    """policy?device_id= 는 토큰의 기기만. 남의 기기 할당량은 볼 수 없다."""
    a = await _token(client, "policy-own-a@example.com")
    b = await _token(client, "policy-own-b@example.com")
    r = await client.get(
        "/replication/policy", params={"device_id": _own_device(b)}, headers=_h(a)
    )
    assert r.status_code == 403
    assert r.json()["code"] == "device_mismatch"
    ok = await client.get("/replication/policy", headers=_h(a))
    assert ok.status_code == 200


@pytest.mark.asyncio
async def test_placement_excludes_pending_and_revoked_devices(
    client: AsyncClient, db
):
    """등록 대기·폐기 기기는 배치 후보에서 빠진다."""
    owner = await _token(client, "place-owner@example.com")
    host = await _token(client, "place-host@example.com")
    active = _own_device(host)
    host_user = decode_token(host)["sub"]
    pending = await make_device(db, host_user, name="pending-host", enrolled=False)
    revoked = await _device(client, host, "revoked-host")
    await db.execute(
        "UPDATE devices SET revoked_at = datetime('now') WHERE id = ?", (revoked,)
    )
    await db.commit()

    r = await client.post(
        "/replication/placement", json={"size": 10, "count": 10}, headers=_h(owner)
    )
    ids = [h["device_id"] for h in r.json()["holders"]]
    assert active in ids
    assert pending not in ids
    assert revoked not in ids
