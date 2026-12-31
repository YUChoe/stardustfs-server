"""인가 매트릭스(design 3.3) 파라미터화 테스트: (엔드포인트 × audience).

Property P1: 매트릭스에서 허용되지 않은 (엔드포인트, audience) 조합은 403
audience_not_allowed 이고, p2p 토큰은 모든 일반 API 에서 401 이다.
Property P8: Legacy 토큰은 모든 API 에서 401 legacy_token_retired 이다.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.security import create_access_token, create_peer_token, create_refresh_token
from tests.helpers import legacy_headers_for

WEB, DEVICE = "web", "device"

# (method, path 템플릿, JSON 본문, 허용 audience). {dev} 는 테스트 기기 id 로 치환한다.
MATRIX: list[tuple[str, str, dict | None, set[str]]] = [
    ("POST", "/devices", {"name": "x"}, {WEB}),
    ("POST", "/devices/{dev}/enrollment-code", None, {WEB}),
    ("GET", "/devices/{dev}/enrollment-code", None, {WEB}),
    ("POST", "/devices/{dev}/revoke", None, {WEB}),
    ("DELETE", "/devices/{dev}", None, {WEB}),
    ("GET", "/auth/me", None, {WEB}),
    ("POST", "/auth/logout-all", None, {WEB}),
    ("POST", "/auth/logout", {"refresh_token": "x"}, {WEB, DEVICE}),
    ("GET", "/devices", None, {WEB, DEVICE}),
    ("GET", "/devices/inventory", None, {WEB, DEVICE}),
    ("GET", "/devices/sources", None, {WEB, DEVICE}),
    ("PUT", "/devices/{dev}/heartbeat", {}, {DEVICE}),
    ("PUT", "/devices/{dev}/sources", {"sources": []}, {DEVICE}),
    ("GET", "/sync/metadata/status", None, {WEB, DEVICE}),
    ("GET", "/sync/metadata", None, {DEVICE}),
    ("GET", "/sync/metadata/versions", None, {DEVICE}),
    ("GET", "/sync/metadata/wait?known_version=-1", None, {DEVICE}),
    ("GET", "/sync/metadata/records", None, {DEVICE}),
    ("GET", "/sync/metadata/records/snapshot?version=0", None, {DEVICE}),
    ("PUT", "/sync/metadata/records",
     {"base_version": 0, "records": [], "purge_ids": []}, {DEVICE}),
    ("GET", "/sync/key", None, {DEVICE}),
    ("GET", "/sync/key/versions", None, {DEVICE}),
    ("POST", "/auth/peer-token",
     {"holder_device_id": "{dev}", "scope": ["replica_store"]}, {DEVICE}),
    ("POST", "/relay/request",
     {"target_device_id": "{dev}", "op": "read", "payload": {}}, {DEVICE}),
    ("POST", "/relay/response/none", {"status": 200, "result": {}}, {DEVICE}),
    ("GET", "/relay/response/none", None, {DEVICE}),
    ("GET", "/replication/policy", None, {DEVICE}),
    ("POST", "/replication/hosting",
     {"device_id": "{dev}", "hosted_bytes": 0}, {DEVICE}),
    ("POST", "/replication/placement", {"size": 1, "count": 1}, {DEVICE}),
    ("POST", "/replication/chunks",
     {"chunk_id": "c", "file_ref": "f", "idx": 0, "size": 1}, {DEVICE}),
    ("GET", "/replication/chunks/f", None, {DEVICE}),
    ("GET", "/replication/manifest/f", None, {DEVICE}),
    ("GET", "/replication/replicas/c", None, {DEVICE}),
    ("GET", "/replication/health/c", None, {DEVICE}),
    ("GET", "/routing/{dev}", None, {DEVICE}),
    ("POST", "/shares",
     {"device_id": "{dev}", "physical_path": "p", "expires_in_seconds": 60},
     {DEVICE}),
    ("GET", "/shares/nonexistent", None, {DEVICE}),
]


def _fill(value, dev: str):
    if isinstance(value, str):
        return value.replace("{dev}", dev)
    if isinstance(value, dict):
        return {k: _fill(v, dev) for k, v in value.items()}
    return value


async def _call(client: AsyncClient, method: str, path: str, body, headers: dict, dev: str):
    return await client.request(
        method, _fill(path, dev), json=_fill(body, dev), headers=headers
    )


def _audience_error(resp) -> bool:
    return resp.status_code == 403 and resp.json().get("code") == "audience_not_allowed"


@pytest.mark.parametrize(
    "method,path,body,allowed", MATRIX, ids=[f"{m} {p}" for m, p, _, _ in MATRIX]
)
@pytest.mark.parametrize("audience", [WEB, DEVICE])
@pytest.mark.asyncio
async def test_audience_matrix(
    client: AsyncClient, auth_headers: dict, web_headers: dict,
    auth_device_id: str, method, path, body, allowed, audience,
):
    headers = web_headers if audience == WEB else auth_headers
    resp = await _call(client, method, path, body, headers, auth_device_id)
    if audience in allowed:
        assert not _audience_error(resp), (resp.status_code, resp.text)
        assert resp.status_code != 401, resp.text
    else:
        assert _audience_error(resp), (resp.status_code, resp.text)


@pytest.mark.parametrize(
    "method,path,body,allowed", MATRIX, ids=[f"{m} {p}" for m, p, _, _ in MATRIX]
)
@pytest.mark.asyncio
async def test_legacy_token_rejected_everywhere(
    client: AsyncClient, auth_user_id: str, auth_device_id: str,
    method, path, body, allowed,
):
    """Property P8: aud 없는 Legacy access 토큰은 모든 API 에서 401."""
    resp = await _call(
        client, method, path, body, legacy_headers_for(auth_user_id), auth_device_id
    )
    assert resp.status_code == 401
    assert resp.json()["code"] == "legacy_token_retired"


@pytest.mark.parametrize(
    "method,path,body,allowed", MATRIX, ids=[f"{m} {p}" for m, p, _, _ in MATRIX]
)
@pytest.mark.asyncio
async def test_peer_and_refresh_tokens_rejected_everywhere(
    client: AsyncClient, auth_user_id: str, auth_device_id: str,
    method, path, body, allowed,
):
    """p2p 토큰과 refresh 토큰은 일반 API 에서 401 이다(Property P1)."""
    peer = create_peer_token(auth_user_id, auth_device_id, auth_device_id, ["file"])
    refresh = create_refresh_token(
        {"sub": auth_user_id, "aud": "device", "device_id": auth_device_id}
    )
    for token in (peer, refresh):
        resp = await _call(
            client, method, path, body,
            {"Authorization": f"Bearer {token}"}, auth_device_id,
        )
        assert resp.status_code == 401, (path, resp.text)


@pytest.mark.asyncio
async def test_stale_token_version_is_401(
    client: AsyncClient, db, auth_user_id: str, auth_headers: dict, web_headers: dict
):
    """tv 가 DB 의 users.token_version 과 다르면 access 토큰이 즉시 401."""
    assert (await client.get("/devices", headers=auth_headers)).status_code == 200
    await db.execute("UPDATE users SET token_version = token_version + 1")
    await db.commit()
    for headers in (auth_headers, web_headers):
        resp = await client.get("/devices", headers=headers)
        assert resp.status_code == 401


@pytest.mark.asyncio
async def test_token_without_tv_claim_is_401(client: AsyncClient, auth_user_id: str):
    token = create_access_token({"sub": auth_user_id, "aud": "web", "auth_time": 1})
    resp = await client.get("/devices", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_device_token_for_other_users_device_is_403(
    client: AsyncClient, db, auth_user_id: str
):
    """토큰의 device_id 가 그 사용자 소유가 아니면 device_revoked(403)."""
    from tests.helpers import device_headers_for, make_device, make_user

    other = await make_user(db, "other-owner@example.com")
    foreign_device = await make_device(db, other)
    headers = await device_headers_for(db, auth_user_id, foreign_device)
    resp = await client.get("/devices", headers=headers)
    assert resp.status_code == 403
    assert resp.json()["code"] == "device_revoked"
