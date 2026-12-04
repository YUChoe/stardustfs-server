"""Security utilities: JWT and password hashing."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from jose import JWTError, jwt
from passlib.context import CryptContext

from app.config import get_settings
from app.exceptions import TokenExpiredError, TokenInvalidError

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(password: str) -> str:
    """비밀번호를 bcrypt로 해싱."""
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    """비밀번호 검증."""
    return pwd_context.verify(plain, hashed)


def create_access_token(data: dict, expires_minutes: int | None = None) -> str:
    """JWT Access Token 생성. exp/iat/type 클레임 포함.

    audience(`aud`)와 `tv`, `device_id`, `auth_time` 같은 클레임은 호출자가 data에
    담는다. `aud`가 없으면 컷오버 이전에 발급된 Legacy 토큰 형태가 된다.
    """
    settings = get_settings()
    if expires_minutes is None:
        expires_minutes = settings.access_token_expire_minutes

    now = datetime.now(timezone.utc)
    to_encode = data.copy()
    to_encode.update(
        {"exp": now + timedelta(minutes=expires_minutes), "iat": now, "type": "access"}
    )
    return jwt.encode(to_encode, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def create_refresh_token(data: dict, expires_days: int | None = None) -> str:
    """JWT Refresh Token 생성. 수명은 호출자가 정하지 않으면 웹 기본값."""
    settings = get_settings()
    if expires_days is None:
        expires_days = settings.refresh_token_expire_days
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(days=expires_days)
    to_encode.update({"exp": expire, "type": "refresh"})
    return jwt.encode(to_encode, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def create_peer_token(
    user_id: str,
    requester_device_id: str,
    holder_device_id: str,
    scope: list[str],
    chunk_id: str | None = None,
    ttl_seconds: int | None = None,
) -> str:
    """피어 위임 토큰(aud="p2p"). holder·scope에 묶인 단기 토큰이다.

    jti는 로그 상관관계와 호스트의 검증 캐시 키로만 쓰고 서버는 저장하지 않는다.
    """
    settings = get_settings()
    if ttl_seconds is None:
        ttl_seconds = settings.peer_token_ttl_seconds
    now = datetime.now(timezone.utc)
    claims: dict = {
        "sub": user_id,
        "aud": "p2p",
        "type": "peer",
        "device_id": requester_device_id,
        "hd": holder_device_id,
        "scope": scope,
        "jti": uuid.uuid4().hex,
        "iat": now,
        "exp": now + timedelta(seconds=ttl_seconds),
    }
    if chunk_id is not None:
        claims["cid"] = chunk_id
    return jwt.encode(claims, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_token(token: str, audience: str | None = None) -> dict:
    """JWT 디코딩 및 검증. 만료/서명 오류 시 예외 발생.

    python-jose는 `aud`가 있는 토큰을 audience 인자 없이 decode하면 "Invalid
    audience"로 거부한다. audience 검사를 라이브러리에 맡기지 않고 verify_aud를
    끈 뒤 직접 비교한다(aud 없는 Legacy 토큰도 같은 경로로 디코딩할 수 있다).

    audience를 주면 payload의 aud가 정확히 그 값이어야 한다(없으면 거부).
    """
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"verify_aud": False},
        )
    except JWTError as e:
        error_msg = str(e).lower()
        if "expired" in error_msg:
            raise TokenExpiredError() from e
        raise TokenInvalidError() from e
    if audience is not None and payload.get("aud") != audience:
        raise TokenInvalidError()
    return payload
