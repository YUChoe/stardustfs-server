"""피어 토큰 발급과 /auth/verify 테스트 (requirements 8 / design 8장)."""
from __future__ import annotations

import time

import pytest
from httpx import AsyncClient

import aiosqlite

from app.security import create_peer_token, decode_token
from tests.helpers import make_device, make_user


async def _issue(client: AsyncClient, headers: dict, holder: str, scope: list, chunk_id=None):
    body: dict = {"holder_device_id": holder, "scope": scope}
    if chunk_id is not None:
        body["chunk_id"] = chunk_id
    return await client.post("/auth/peer-token", json=body, headers=headers)


async def _verify(client: AsyncClient, token: str) -> dict:
    resp = await client.post("/auth/verify", json={"token": token})
    assert resp.status_code == 200
    return resp.json()


@pytest.fixture
async def other_user_holder(db: aiosqlite.Connection) -> str:
    other = await make_user(db, "holder-owner@example.com")
    return await make_device(db, other, name="holder")


@pytest.mark.asyncio
async def test_replica_token_claims_and_verify(
    client: AsyncClient, auth_headers: dict, auth_device_id: str,
    auth_user_id: str, other_user_holder: str,
):
    resp = await _issue(client, auth_headers, other_user_holder,
                        ["replica_store", "replica_fetch"])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["expires_in"] == 120
    assert body["holder_device_id"] == other_user_holder
    assert body["scope"] == ["replica_store", "replica_fetch"]

    claims = decode_token(body["token"])
    assert claims["aud"] == "p2p" and claims["type"] == "peer"
    assert claims["sub"] == auth_user_id
    assert claims["device_id"] == auth_device_id
    assert claims["hd"] == other_user_holder
    assert "cid" not in claims
    assert claims["jti"]
    assert 100 <= claims["exp"] - int(time.time()) <= 121

    verified = await _verify(client, body["token"])
    assert verified["valid"] is True
    assert verified["kind"] == "peer"
    assert verified["user_id"] == auth_user_id
    assert verified["device_id"] == auth_device_id
    assert verified["holder_device_id"] == other_user_holder
    assert verified["scope"] == ["replica_store", "replica_fetch"]
    assert verified["chunk_id"] is None
    assert verified["exp"] == claims["exp"]


@pytest.mark.asyncio
async def test_repeated_verify_of_same_token_succeeds_until_exp(
    client: AsyncClient, auth_headers: dict, other_user_holder: str
):
    """jti 는 1회용이 아니다: 같은 토큰이 exp 안에서 여러 번 verify 된다(Q9)."""
    token = (await _issue(client, auth_headers, other_user_holder, ["replica_fetch"])).json()["token"]
    for _ in range(3):
        assert (await _verify(client, token))["valid"] is True


@pytest.mark.asyncio
async def test_file_scope_only_for_own_users_device(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict,
    auth_user_id: str, other_user_holder: str,
):
    resp = await _issue(client, auth_headers, other_user_holder, ["file"])
    assert resp.status_code == 403
    assert resp.json()["code"] == "device_mismatch"

    mine = await make_device(db, auth_user_id, name="second-pc")
    ok = await _issue(client, auth_headers, mine, ["file"])
    assert ok.status_code == 200
    assert ok.json()["scope"] == ["file"]


@pytest.mark.asyncio
async def test_replica_delete_requires_chunk_id_and_is_exclusive(
    client: AsyncClient, auth_headers: dict, other_user_holder: str
):
    assert (await _issue(client, auth_headers, other_user_holder,
                         ["replica_delete"])).status_code == 422
    assert (await _issue(client, auth_headers, other_user_holder,
                         ["replica_delete", "replica_store"], "c1")).status_code == 422

    ok = await _issue(client, auth_headers, other_user_holder, ["replica_delete"], "chunk-9")
    assert ok.status_code == 200
    assert decode_token(ok.json()["token"])["cid"] == "chunk-9"
    verified = await _verify(client, ok.json()["token"])
    assert verified["chunk_id"] == "chunk-9"
    assert verified["scope"] == ["replica_delete"]


@pytest.mark.asyncio
async def test_non_delete_scopes_do_not_bind_chunk(
    client: AsyncClient, auth_headers: dict, other_user_holder: str
):
    resp = await _issue(client, auth_headers, other_user_holder, ["replica_store"], "c1")
    assert resp.status_code == 200
    assert "cid" not in decode_token(resp.json()["token"])


@pytest.mark.asyncio
async def test_unsupported_scope_is_422(
    client: AsyncClient, auth_headers: dict, other_user_holder: str
):
    for scope in (["admin"], ["file", "replica_store"], ["replica_store", "bogus"], []):
        resp = await _issue(client, auth_headers, other_user_holder, scope)
        assert resp.status_code == 422, scope


@pytest.mark.asyncio
async def test_missing_revoked_or_pending_holder_is_404(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict, auth_user_id: str
):
    pending = await make_device(db, auth_user_id, name="pending", enrolled=False)
    revoked = await make_device(db, auth_user_id, name="revoked")
    await db.execute("UPDATE devices SET revoked_at = datetime('now') WHERE id = ?", (revoked,))
    await db.commit()
    for holder in ("no-such-device", pending, revoked):
        resp = await _issue(client, auth_headers, holder, ["replica_store"])
        assert resp.status_code == 404, holder


@pytest.mark.asyncio
async def test_web_token_cannot_issue_peer_token(
    client: AsyncClient, web_headers: dict, auth_device_id: str
):
    resp = await _issue(client, web_headers, auth_device_id, ["file"])
    assert resp.status_code == 403
    assert resp.json()["code"] == "audience_not_allowed"


@pytest.mark.asyncio
async def test_verify_rejects_web_device_legacy_and_garbage(
    client: AsyncClient, auth_headers: dict, web_headers: dict, auth_user_id: str
):
    from tests.helpers import legacy_headers_for

    for headers in (auth_headers, web_headers, legacy_headers_for(auth_user_id)):
        token = headers["Authorization"].split(" ", 1)[1]
        assert (await _verify(client, token)) == {
            "valid": False, "user_id": None, "kind": None, "device_id": None,
            "holder_device_id": None, "scope": None, "chunk_id": None, "exp": None}
    assert (await _verify(client, "garbage"))["valid"] is False


@pytest.mark.asyncio
async def test_verify_rejects_expired_peer_token(
    client: AsyncClient, auth_user_id: str, auth_device_id: str
):
    expired = create_peer_token(auth_user_id, auth_device_id, auth_device_id,
                                ["file"], ttl_seconds=-5)
    assert (await _verify(client, expired))["valid"] is False


@pytest.mark.asyncio
async def test_verify_rejects_after_requester_revoked(
    client: AsyncClient, db: aiosqlite.Connection, auth_headers: dict,
    auth_device_id: str, other_user_holder: str
):
    token = (await _issue(client, auth_headers, other_user_holder, ["replica_fetch"])).json()["token"]
    assert (await _verify(client, token))["valid"] is True
    await db.execute("UPDATE devices SET revoked_at = datetime('now') WHERE id = ?",
                     (auth_device_id,))
    await db.commit()
    assert (await _verify(client, token))["valid"] is False


@pytest.mark.asyncio
async def test_peer_token_cannot_call_peer_token_or_general_api(
    client: AsyncClient, auth_headers: dict, other_user_holder: str
):
    token = (await _issue(client, auth_headers, other_user_holder, ["replica_fetch"])).json()["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    assert (await client.get("/devices", headers=bearer)).status_code == 401
    assert (await _issue(client, bearer, other_user_holder, ["replica_fetch"])).status_code == 401


@pytest.mark.asyncio
async def test_peer_token_ttl_is_configurable(
    client: AsyncClient, auth_headers: dict, other_user_holder: str, monkeypatch
):
    monkeypatch.setenv("STARDUST_PEER_TOKEN_TTL_SECONDS", "30")
    resp = await _issue(client, auth_headers, other_user_holder, ["replica_fetch"])
    assert resp.json()["expires_in"] == 30
    claims = decode_token(resp.json()["token"])
    assert claims["exp"] - int(time.time()) <= 31
