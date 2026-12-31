"""기기 등록 코드: 발급, 정규화, 교환, IP 별 실패 제한.

코드는 Crockford Base32 8자(40비트)이고 `XXXX-XXXX` 로 표시한다. 서버는 원문을
저장하지 않고 `HMAC-SHA256(jwt_secret_key, "enroll:" + 정규화 코드)` 만 저장한다.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import aiosqlite

from app.config import get_settings
from app.exceptions import StardustException
from app.services.token_service import TokenService

logger = logging.getLogger(__name__)

# Crockford Base32: I, L, O, U 제외
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_LENGTH = 8
_TS_FMT = "%Y-%m-%dT%H:%M:%S"

# 혼동 문자 정규화(입력 측): O→0, I/L→1
_CONFUSABLES = str.maketrans({"O": "0", "I": "1", "L": "1"})


def generate_code() -> str:
    """무작위 등록 코드(정규화 형태, 하이픈 없음)."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(_CODE_LENGTH))


def format_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


def normalise_code(raw: str) -> str | None:
    """사용자 입력을 정규화한다. 형식이 맞지 않으면 None."""
    cleaned = "".join(ch for ch in raw.upper() if ch not in "- \t\r\n")
    cleaned = cleaned.translate(_CONFUSABLES)
    if len(cleaned) != _CODE_LENGTH or any(ch not in _ALPHABET for ch in cleaned):
        return None
    return cleaned


def code_hmac(code: str) -> str:
    key = get_settings().jwt_secret_key.encode("utf-8")
    return hmac.new(key, b"enroll:" + code.encode("ascii"), hashlib.sha256).hexdigest()


def _now_str() -> str:
    return datetime.now(timezone.utc).strftime(_TS_FMT)


# --- IP 별 /enroll 실패 제한(프로세스 메모리, 단일 워커 전제) ---

_failures: dict[str, deque[float]] = defaultdict(deque)
_FAIL_WINDOW_SECONDS = 60.0


def _recent_failures(ip: str) -> deque[float]:
    window = _failures[ip]
    cutoff = time.monotonic() - _FAIL_WINDOW_SECONDS
    while window and window[0] < cutoff:
        window.popleft()
    if not window:
        _failures.pop(ip, None)
        window = _failures[ip]
    return window


def check_enroll_rate_limit(ip: str) -> None:
    """최근 1분 실패가 한도에 도달했으면 429 `rate_limited`."""
    limit = get_settings().enroll_fail_limit_per_minute
    if len(_recent_failures(ip)) >= limit:
        raise StardustException(
            429, "Too many failed enrolment attempts", code="rate_limited"
        )


def record_enroll_failure(ip: str) -> None:
    _recent_failures(ip).append(time.monotonic())


def reset_enroll_rate_limit() -> None:
    _failures.clear()


class EnrollmentService:
    """등록 코드 발급과 교환."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    async def _check_active_limit(self, user_id: str) -> None:
        cursor = await self.db.execute(
            "SELECT COUNT(*) AS c FROM enrollment_codes "
            "WHERE user_id = ? AND used_at IS NULL AND expires_at > ?",
            (user_id, _now_str()),
        )
        row = await cursor.fetchone()
        if row["c"] >= get_settings().enrollment_max_active_codes:
            raise StardustException(
                429, "Too many active enrolment codes", code="too_many_codes"
            )

    async def _insert_code(self, user_id: str, device_id: str) -> tuple[str, datetime]:
        """코드를 만들어 HMAC 만 저장한다(commit 은 호출자). 표시용 코드와 만료를 반환."""
        ttl = get_settings().enrollment_code_ttl_seconds
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
        code = generate_code()
        await self.db.execute(
            "INSERT INTO enrollment_codes (code_hmac, user_id, device_id, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (code_hmac(code), user_id, device_id, expires_at.strftime(_TS_FMT)),
        )
        return format_code(code), expires_at.replace(tzinfo=None)

    async def create_device_with_code(self, user_id: str, name: str) -> dict:
        """등록 대기 디바이스와 첫 코드를 만든다(한 트랜잭션).

        devices.os/connection_address 는 NOT NULL 이라 빈 문자열로 두고 /enroll 에서
        채운다. 활성 코드가 상한이면 디바이스도 만들지 않는다(429).
        """
        await self._check_active_limit(user_id)
        cursor = await self.db.execute(
            "INSERT INTO devices (user_id, name, os, connection_address, is_online) "
            "VALUES (?, ?, '', '', 0) RETURNING id",
            (user_id, name),
        )
        device_id = (await cursor.fetchone())["id"]
        code, expires_at = await self._insert_code(user_id, device_id)
        await self.db.commit()
        logger.info("Device created (pending enrolment): %s for user %s", device_id, user_id)
        return {"device_id": device_id, "code": code, "expires_at": expires_at}

    async def issue_code_for_device(self, user_id: str, device_id: str) -> dict:
        """기존 device_id 에 묶인 재등록 코드를 발급한다(호출자가 소유 검증)."""
        await self._check_active_limit(user_id)
        code, expires_at = await self._insert_code(user_id, device_id)
        await self.db.commit()
        logger.info("Enrolment code issued for device %s", device_id)
        return {"device_id": device_id, "code": code, "expires_at": expires_at}

    async def code_status(self, device_id: str) -> str:
        """최근 발급 코드의 상태: waiting | enrolled | expired (호출자가 소유 검증).

        이미 등록된 기기의 재등록은 devices 행만으로 구분할 수 없어 코드 사용 여부로
        판정한다. 최근 코드를 발급한 뒤 이전 코드로 등록해도 enrolled 다.
        """
        # created_at 과 used_at 은 구분자(공백/T)가 달라 datetime() 으로 맞춘다.
        cursor = await self.db.execute(
            "SELECT c.expires_at, c.used_at IS NOT NULL OR EXISTS ("
            "  SELECT 1 FROM enrollment_codes o WHERE o.device_id = c.device_id "
            "  AND datetime(o.used_at) > datetime(c.created_at)) AS enrolled "
            "FROM enrollment_codes c WHERE c.device_id = ? "
            "ORDER BY c.rowid DESC LIMIT 1",
            (device_id,),
        )
        row = await cursor.fetchone()
        if row is not None and row["enrolled"]:
            return "enrolled"
        if row is None or row["expires_at"] <= _now_str():
            return "expired"
        return "waiting"

    async def exchange(
        self, raw_code: str, client_nonce: str, os: str, connection_address: str
    ) -> dict | None:
        """코드를 교환해 기기 토큰 쌍을 발급한다. 무효이면 None(사유 비공개).

        코드는 1회용이다. 같은 코드가 같은 client_nonce 로 이미 사용되었고 만료
        전이면 응답 유실로 보고 직전 기기 refresh 를 폐기한 뒤 새 쌍을 준다.
        교환 성공 시 revoked_at 을 NULL 로 되돌리고 기존 기기 refresh 를 모두
        폐기한다(디바이스 행은 유지되므로 replicas 등이 보존된다).
        """
        code = normalise_code(raw_code)
        if code is None:
            return None
        hashed = code_hmac(code)
        now = _now_str()

        cursor = await self.db.execute(
            "SELECT code_hmac, user_id, device_id, expires_at, used_at, client_nonce "
            "FROM enrollment_codes WHERE code_hmac = ?",
            (hashed,),
        )
        row = await cursor.fetchone()
        if row is None or row["expires_at"] <= now:
            return None

        if row["used_at"] is None:
            claimed = await self.db.execute(
                "UPDATE enrollment_codes SET used_at = ?, client_nonce = ? "
                "WHERE code_hmac = ? AND used_at IS NULL",
                (now, client_nonce, hashed),
            )
            if claimed.rowcount == 0:
                # 동시 요청이 먼저 가져갔다. 같은 nonce 의 재시도만 이어간다.
                await self.db.rollback()
                cursor = await self.db.execute(
                    "SELECT client_nonce FROM enrollment_codes WHERE code_hmac = ?",
                    (hashed,),
                )
                latest = await cursor.fetchone()
                if latest is None or latest["client_nonce"] != client_nonce:
                    return None
        elif row["client_nonce"] != client_nonce:
            return None

        cursor = await self.db.execute(
            "SELECT id, name, os, connection_address FROM devices "
            "WHERE id = ? AND user_id = ?",
            (row["device_id"], row["user_id"]),
        )
        device = await cursor.fetchone()
        if device is None:
            await self.db.rollback()
            return None

        await self.db.execute(
            "UPDATE devices SET os = ?, connection_address = ?, "
            "enrolled_at = COALESCE(enrolled_at, ?), revoked_at = NULL, "
            "last_heartbeat = ?, is_online = 1 WHERE id = ?",
            (os or device["os"], connection_address or device["connection_address"],
             now, now, device["id"]),
        )
        tokens = TokenService(self.db)
        await tokens.revoke_device_tokens(device["id"])
        pair = await tokens.create_token_pair(
            row["user_id"], audience="device", device_id=device["id"]
        )  # create_token_pair 가 위 변경까지 함께 commit 한다
        logger.info("Device enrolled: %s", device["id"])
        return {
            "device_id": device["id"],
            "user_id": row["user_id"],
            "device_name": device["name"],
            **pair,
        }
