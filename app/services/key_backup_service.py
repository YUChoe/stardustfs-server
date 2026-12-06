"""키 백업(`/sync/key`) 조건부 쓰기, v2 형식 검증, 이력.

서버는 키 백업 암호를 모르므로 복호화·의미 검증을 할 수 없다. 형식 검증은 v2 헤더
(매직, 버전, KDF 식별자)와 길이까지다. 형식 상세는 design 9장이다.
"""
from __future__ import annotations

import hashlib
import logging
import sqlite3

import aiosqlite

from app.config import get_settings
from app.exceptions import BackupNotFoundError, StardustException

logger = logging.getLogger(__name__)

KEY_MAGIC = b"SDKB"
KEY_FORMAT_V2 = 2
# KDF 식별자 0x01 = 클라이언트 key_backup_engine 의 현행 KDF 와 파라미터. 파라미터를
# 바꾸려면 새 식별자를 쓴다.
KNOWN_KDF_IDS = frozenset({1})
KEY_MIN_BYTES = 82   # 6바이트 헤더 + salt16 + iv12 + tag16 + ct32
KEY_MAX_BYTES = 4096
_V1_LENGTH = 76


def blob_format(blob: bytes) -> int:
    """저장된 blob 의 형식(백필·표시용). 헤더 없는 76바이트면 1, 아니면 2."""
    return 1 if len(blob) == _V1_LENGTH else KEY_FORMAT_V2


def validate_v2_blob(blob: bytes) -> None:
    """v2 형식이 아니면 422 `invalid_key_backup`. v1 형식의 새 PUT 도 여기서 막힌다."""
    problem: str | None = None
    if not KEY_MIN_BYTES <= len(blob) <= KEY_MAX_BYTES:
        problem = f"Key backup must be {KEY_MIN_BYTES}-{KEY_MAX_BYTES} bytes"
    elif blob[:4] != KEY_MAGIC:
        problem = "Key backup must be in v2 format (magic mismatch)"
    elif blob[4] != KEY_FORMAT_V2:
        problem = "Unsupported key backup format version"
    elif blob[5] not in KNOWN_KDF_IDS:
        problem = "Unknown key backup KDF identifier"
    if problem is not None:
        raise StardustException(422, problem, code="invalid_key_backup")


def normalise_etag(value: str) -> str:
    """If-Match 값에서 W/ 접두와 따옴표를 벗긴다."""
    value = value.strip()
    if value.startswith("W/"):
        value = value[2:]
    return value.strip('"')


class KeyBackupService:
    """키 백업 조회와 조건부 쓰기."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    @staticmethod
    def _info(row: aiosqlite.Row) -> dict:
        return {
            "version": int(row["version"]),
            "sha256": row["sha256"],
            "format": int(row["format_version"]),
        }

    async def _current(self, user_id: str) -> aiosqlite.Row | None:
        cursor = await self.db.execute(
            "SELECT encrypted_blob, version, sha256, format_version, uploaded_at "
            "FROM key_backups WHERE user_id = ?",
            (user_id,),
        )
        return await cursor.fetchone()

    async def info(self, user_id: str) -> dict:
        """등록 응답용 상태: {exists, version, sha256, format}."""
        row = await self._current(user_id)
        if row is None:
            return {"exists": False, "version": None, "sha256": None, "format": None}
        return {"exists": True, **self._info(row)}

    async def get(self, user_id: str, version: int | None = None) -> dict:
        """현재 또는 이력의 blob. {blob, version, sha256, format}.

        Raises:
            BackupNotFoundError: 백업이나 요청한 버전이 없다
        """
        row = await self._current(user_id)
        if row is not None and (version is None or version == row["version"]):
            return {"blob": bytes(row["encrypted_blob"]), **self._info(row)}
        if version is not None:
            cursor = await self.db.execute(
                "SELECT encrypted_blob, version, sha256, format_version "
                "FROM key_backups_history WHERE user_id = ? AND version = ?",
                (user_id, version),
            )
            old = await cursor.fetchone()
            if old is not None:
                return {"blob": bytes(old["encrypted_blob"]), **self._info(old)}
        raise BackupNotFoundError("Key")

    async def versions(self, user_id: str) -> list[dict]:
        """현재와 이력 버전 목록(최신 먼저). 현재 버전의 replaced_at 은 None."""
        items: list[dict] = []
        row = await self._current(user_id)
        if row is not None:
            items.append({
                "version": int(row["version"]), "sha256": row["sha256"],
                "uploaded_at": row["uploaded_at"], "replaced_at": None,
            })
        cursor = await self.db.execute(
            "SELECT version, sha256, uploaded_at, replaced_at "
            "FROM key_backups_history WHERE user_id = ? ORDER BY version DESC",
            (user_id,),
        )
        for old in await cursor.fetchall():
            items.append({
                "version": int(old["version"]), "sha256": old["sha256"],
                "uploaded_at": old["uploaded_at"], "replaced_at": old["replaced_at"],
            })
        return items

    def _precondition_failed(self, current: aiosqlite.Row | None) -> StardustException:
        return StardustException(
            412, "Precondition failed", code="precondition_failed",
            version=int(current["version"]) if current is not None else None,
            sha256=current["sha256"] if current is not None else None,
        )

    async def put(
        self,
        user_id: str,
        blob: bytes,
        device_id: str | None,
        create_only: bool,
        if_match: str | None,
    ) -> tuple[int, dict]:
        """조건부 쓰기. (HTTP 상태, {version, sha256, format}) 을 반환한다.

        조건 헤더가 없으면 428, 조건 불일치는 412 이고 둘 다 본문 검사보다 먼저다.
        교체는 직전 행을 이력으로 옮기고 사용자당 key_history_keep 개만 남긴다.
        """
        if not create_only and if_match is None:
            raise StardustException(
                428, "If-None-Match: * or If-Match is required",
                code="precondition_required",
            )

        current = await self._current(user_id)
        if create_only:
            if current is not None:
                raise self._precondition_failed(current)
        elif current is None or current["sha256"] != if_match:
            raise self._precondition_failed(current)

        validate_v2_blob(blob)
        digest = hashlib.sha256(blob).hexdigest()

        try:
            if create_only:
                try:
                    await self.db.execute(
                        "INSERT INTO key_backups "
                        "(user_id, encrypted_blob, version, sha256, format_version) "
                        "VALUES (?, ?, 1, ?, ?)",
                        (user_id, blob, digest, KEY_FORMAT_V2),
                    )
                except sqlite3.IntegrityError:
                    # 동시에 다른 기기가 먼저 만들었다.
                    await self.db.rollback()
                    raise self._precondition_failed(await self._current(user_id))
                await self.db.commit()
                logger.info("Key backup created for user %s", user_id)
                return 201, {"version": 1, "sha256": digest, "format": KEY_FORMAT_V2}

            # 교체: 같은 sha256 조건을 이력 복사와 UPDATE 모두에 걸어 경쟁을 막는다.
            copied = await self.db.execute(
                "INSERT INTO key_backups_history "
                "(user_id, version, encrypted_blob, sha256, format_version, "
                "uploaded_at, replaced_by_device_id) "
                "SELECT user_id, version, encrypted_blob, sha256, format_version, "
                "uploaded_at, ? FROM key_backups WHERE user_id = ? AND sha256 = ?",
                (device_id, user_id, if_match),
            )
            if copied.rowcount == 0:
                await self.db.rollback()
                raise self._precondition_failed(await self._current(user_id))
            updated = await self.db.execute(
                "UPDATE key_backups SET encrypted_blob = ?, version = version + 1, "
                "sha256 = ?, format_version = ?, uploaded_at = datetime('now') "
                "WHERE user_id = ? AND sha256 = ?",
                (blob, digest, KEY_FORMAT_V2, user_id, if_match),
            )
            if updated.rowcount == 0:
                await self.db.rollback()
                raise self._precondition_failed(await self._current(user_id))
            await self.db.execute(
                "DELETE FROM key_backups_history WHERE user_id = ? AND version NOT IN "
                "(SELECT version FROM key_backups_history WHERE user_id = ? "
                "ORDER BY version DESC LIMIT ?)",
                (user_id, user_id, get_settings().key_history_keep),
            )
            await self.db.commit()
        except StardustException:
            raise
        except Exception:
            await self.db.rollback()
            raise

        replaced = await self._current(user_id)
        assert replaced is not None
        logger.info("Key backup replaced for user %s", user_id)
        return 200, self._info(replaced)
