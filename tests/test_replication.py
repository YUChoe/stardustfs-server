"""리플리케이션(레지스트리/배치/회계/건강성) 엔드포인트 테스트."""
from __future__ import annotations

import pytest
from httpx import AsyncClient


async def _token(client: AsyncClient, email: str) -> str:
    await client.post(
        "/auth/register", json={"email": email, "password": "securepass123"}
    )
    resp = await client.post(
        "/auth/login", json={"email": email, "password": "securepass123"}
    )
    return resp.json()["access_token"]


def _h(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _device(client: AsyncClient, token: str, name: str) -> str:
    resp = await client.post(
        "/devices",
        json={"name": name, "os": "Linux", "connection_address": "127.0.0.1:9090"},
        headers=_h(token),
    )
    return resp.json()["id"]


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

    # 건강성
    r = await client.get("/replication/health/c1", headers=_h(a))
    assert r.json() == {"chunk_id": "c1", "total": 1, "online": 1}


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
    # A가 B의 디바이스 용량 신고 시도 → 404
    r = await client.post(
        "/replication/hosting",
        json={"device_id": dev_b, "provided_bytes": 100}, headers=_h(a),
    )
    assert r.status_code == 404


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
    dev = await _device(client, a, "quota-host")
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
    dev = await _device(client, a, "quota-default-host")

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
