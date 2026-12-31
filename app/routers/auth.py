"""Authentication router: register, login, oauth, refresh, logout, peer token."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import aiosqlite
from fastapi import APIRouter, Depends, status

from app.config import get_settings
from app.dependencies import Principal, get_db, require, stepup_remaining_seconds
from app.exceptions import (
    DeviceNotFoundError,
    StardustException,
    TokenInvalidError,
)
from app.schemas import (
    DeviceMigrateRequest,
    EnrollResponse,
    LoginRequest,
    OAuthRequest,
    PeerTokenRequest,
    PeerTokenResponse,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
    UserResponse,
    VerifyRequest,
    VerifyResponse,
    WebSessionResponse,
)
from app.security import create_peer_token, decode_token
from app.services import cutover_stats
from app.services.auth_service import AuthService
from app.services.device_service import DeviceService
from app.services.enroll_info import build_enroll_response
from app.services.oauth_service import OAuthService
from app.services.token_service import TokenService, _hash_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register(body: RegisterRequest, db: aiosqlite.Connection = Depends(get_db)):
    """이메일/비밀번호 회원가입."""
    auth_service = AuthService(db)
    user = await auth_service.register(body.email, body.password)
    return user


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, db: aiosqlite.Connection = Depends(get_db)):
    """로그인, JWT 발급."""
    auth_service = AuthService(db)
    user = await auth_service.login(body.email, body.password)

    # 로그인은 항상 웹 세션 토큰이다(클라이언트 종류를 구분하는 필드는 없다).
    token_service = TokenService(db)
    tokens = await token_service.create_token_pair(user["id"], audience="web")
    return tokens


@router.post("/oauth/{provider}", response_model=TokenResponse)
async def oauth_login(
    provider: str,
    body: OAuthRequest,
    db: aiosqlite.Connection = Depends(get_db),
):
    """OAuth 로그인 (Google/GitHub).

    신규 사용자 자동 생성, 기존 이메일 계정 연결.
    """
    oauth_service = OAuthService()
    user_info = await oauth_service.get_user_info(provider, body.code)

    # DB에서 이메일로 기존 사용자 조회
    cursor = await db.execute(
        "SELECT id, email FROM users WHERE email = ?", (user_info["email"],)
    )
    row = await cursor.fetchone()

    if row is not None:
        # 기존 사용자: OAuth 정보 연결
        user_id = row["id"]
        await db.execute(
            "UPDATE users SET oauth_provider = ?, oauth_id = ? WHERE id = ?",
            (user_info["oauth_provider"], user_info["oauth_id"], user_id),
        )
        await db.commit()
        logger.info(f"OAuth linked to existing user: {user_info['email']}")
    else:
        # 신규 사용자 자동 생성
        cursor = await db.execute(
            "INSERT INTO users (email, oauth_provider, oauth_id) "
            "VALUES (?, ?, ?) RETURNING id",
            (user_info["email"], user_info["oauth_provider"], user_info["oauth_id"]),
        )
        new_row = await cursor.fetchone()
        user_id = new_row["id"]
        await db.commit()
        logger.info(f"OAuth new user created: {user_info['email']}")

    # 토큰 발급
    token_service = TokenService(db)
    tokens = await token_service.create_token_pair(user_id, audience="web")
    return tokens


@router.get("/me", response_model=WebSessionResponse)
async def me(principal: Principal = Depends(require("web"))):
    """현재 웹 세션의 이메일과 step-up 남은 시간. 토큰에는 이메일이 없다."""
    return WebSessionResponse(
        email=principal.email,
        stepup_remaining_seconds=max(0, int(stepup_remaining_seconds(principal))),
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, db: aiosqlite.Connection = Depends(get_db)):
    """Refresh Token으로 토큰 갱신."""
    token_service = TokenService(db)
    tokens = await token_service.refresh_tokens(body.refresh_token)
    return tokens


@router.post("/logout", status_code=status.HTTP_200_OK)
async def logout(
    body: RefreshRequest,
    principal: Principal = Depends(require("web", "device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """제시한 Refresh Token을 무효화한다 (본인 것만, 멱등).

    웹 세션은 웹 refresh 를, 기기는 자기 device_id 의 refresh 를 폐기한다.
    토큰이 없거나 이미 폐기되었어도 200을 반환한다(정보 노출 방지).
    """
    token_service = TokenService(db)
    await token_service.revoke_refresh_token(
        principal.user_id,
        body.refresh_token,
        audience=principal.audience,
        device_id=principal.device_id,
    )
    return {"status": "ok"}


@router.post("/logout-all", status_code=status.HTTP_200_OK)
async def logout_all(
    principal: Principal = Depends(require("web")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """모든 기기에서 로그아웃: 한 트랜잭션에서 계정의 모든 세션을 끊는다.

    모든 refresh 폐기, token_version 증가(발급된 모든 access 무효), 모든 디바이스
    폐기, 미사용 등록 코드 삭제. 디바이스 행과 복제 레지스트리는 보존되며 각 기기는
    재등록 코드로 같은 device_id 를 되살린다. 호출한 웹 세션도 무효가 된다.
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    user_id = principal.user_id
    await db.execute(
        "UPDATE refresh_tokens SET is_revoked = 1 WHERE user_id = ?", (user_id,)
    )
    await db.execute(
        "UPDATE users SET token_version = token_version + 1 WHERE id = ?", (user_id,)
    )
    await db.execute(
        "UPDATE devices SET revoked_at = COALESCE(revoked_at, ?), is_online = 0 "
        "WHERE user_id = ?",
        (now, user_id),
    )
    await db.execute(
        "DELETE FROM enrollment_codes WHERE user_id = ? AND used_at IS NULL",
        (user_id,),
    )
    await db.commit()
    logger.info(f"Logout-all: all sessions and devices revoked for user {user_id}")
    return {"status": "ok"}


@router.post("/device-migrate", response_model=EnrollResponse)
async def device_migrate(
    body: DeviceMigrateRequest, db: aiosqlite.Connection = Depends(get_db)
):
    """기존 클라이언트를 기기 토큰으로 이행한다(인증 헤더 없음).

    컷오버 이전에 발급된 Legacy refresh 토큰만 받는다(access, web/device refresh
    는 거부). (user, name, os)로 기존 디바이스를 찾거나 만들어 device_id 와 복제
    레지스트리를 유지하고, 제시한 Legacy refresh 를 폐기한다.
    """
    if not get_settings().device_migrate_enabled:
        raise StardustException(404, "Not found")
    try:
        result = await _migrate_legacy(body, db)
    except StardustException:
        cutover_stats.record_migration(False)
        raise
    cutover_stats.record_migration(True)
    return result


async def _migrate_legacy(
    body: DeviceMigrateRequest, db: aiosqlite.Connection
) -> EnrollResponse:
    payload = decode_token(body.refresh_token)
    user_id = payload.get("sub")
    if payload.get("type") != "refresh" or payload.get("aud") is not None or not user_id:
        raise TokenInvalidError()

    token_service = TokenService(db)
    cursor = await db.execute(
        "SELECT id, user_id, is_revoked, audience FROM refresh_tokens "
        "WHERE token_hash = ?",
        (_hash_token(body.refresh_token),),
    )
    row = await cursor.fetchone()
    if row is None or row["user_id"] != user_id or row["audience"] != "legacy":
        raise TokenInvalidError()
    if row["is_revoked"]:
        # 재사용 탐지: 이미 쓴 refresh 가 다시 왔다.
        logger.warning(f"Legacy refresh reuse on migrate for user {user_id}")
        await token_service.revoke_all_tokens(user_id)
        raise TokenInvalidError()

    device = await DeviceService(db).register_device(
        user_id, body.name, body.os, body.connection_address
    )
    claimed = await db.execute(
        "UPDATE refresh_tokens SET is_revoked = 1 WHERE id = ? AND is_revoked = 0",
        (row["id"],),
    )
    await db.commit()
    if claimed.rowcount == 0:
        raise TokenInvalidError()

    pair = await token_service.create_token_pair(
        user_id, audience="device", device_id=device["id"]
    )
    logger.info(f"Legacy client migrated: device {device['id']} user {user_id}")
    return await build_enroll_response(
        db, user_id=user_id, device_id=device["id"], device_name=device["name"],
        tokens=pair,
    )


@router.post("/peer-token", response_model=PeerTokenResponse)
async def peer_token(
    body: PeerTokenRequest,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """다른 기기(holder)에 넘길 단기 피어 토큰을 발급한다.

    scope 는 ["replica_store","replica_fetch"] 의 부분집합, ["replica_delete"]
    (chunk_id 필수), ["file"](holder 가 같은 사용자 기기일 때만) 중 하나다.
    """
    scope = list(dict.fromkeys(body.scope))
    allowed_pairs = {"replica_store", "replica_fetch"}
    if scope == ["replica_delete"]:
        if not body.chunk_id:
            raise StardustException(422, "chunk_id is required for replica_delete")
    elif scope == ["file"] or set(scope) <= allowed_pairs:
        pass
    else:
        raise StardustException(422, "Unsupported scope combination")
    chunk_id = body.chunk_id if scope == ["replica_delete"] else None

    cursor = await db.execute(
        "SELECT id, user_id FROM devices WHERE id = ? "
        "AND enrolled_at IS NOT NULL AND revoked_at IS NULL",
        (body.holder_device_id,),
    )
    holder = await cursor.fetchone()
    if holder is None:
        raise DeviceNotFoundError()
    if scope == ["file"] and holder["user_id"] != principal.user_id:
        raise StardustException(
            403, "File access is limited to your own devices", code="device_mismatch"
        )

    token = create_peer_token(
        principal.user_id, principal.device_id or "", holder["id"], scope, chunk_id
    )
    return PeerTokenResponse(
        token=token,
        expires_in=get_settings().peer_token_ttl_seconds,
        holder_device_id=holder["id"],
        scope=scope,
    )


@router.post("/verify", response_model=VerifyResponse)
async def verify(body: VerifyRequest, db: aiosqlite.Connection = Depends(get_db)):
    """Peer_Token 검증 (호스트의 위임 검증용). 인증은 요구하지 않는다.

    Peer_Token 만 valid=true 이고 user_id, device_id(요청자), holder_device_id,
    scope, chunk_id, exp 를 돌려준다. web/device/legacy 토큰과 무효 토큰은 200 으로
    valid=false 다(호스트가 valid 플래그로 판정). holder 일치는 호스트가 확인한다.
    """
    try:
        payload = decode_token(body.token)
    except Exception:
        return VerifyResponse(valid=False)

    if payload.get("type") != "peer" or payload.get("aud") != "p2p":
        return VerifyResponse(valid=False)

    user_id = payload.get("sub")
    requester = payload.get("device_id")
    if not user_id or not requester:
        return VerifyResponse(valid=False)

    # 요청자 기기가 폐기·삭제되었으면 남은 수명이 있어도 거부한다.
    cursor = await db.execute(
        "SELECT 1 FROM devices WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
        (requester, user_id),
    )
    if await cursor.fetchone() is None:
        return VerifyResponse(valid=False)

    return VerifyResponse(
        valid=True,
        user_id=user_id,
        kind="peer",
        device_id=requester,
        holder_device_id=payload.get("hd"),
        scope=payload.get("scope"),
        chunk_id=payload.get("cid"),
        exp=payload.get("exp"),
    )