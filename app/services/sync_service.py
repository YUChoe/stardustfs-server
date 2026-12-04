"""Metadata synchronisation logic (blob 모드와 records 모드).

두 모드는 `metadata_version` 의 사용자별 단일 카운터와 모드(`none|blob|records`)
를 공유한다. 첫 쓰기가 모드를 정하고 이후 바꾸지 않는다. 모든 쓰기는 이 카운터에
대한 조건부 UPDATE(CAS)로 직렬화한다.
"""
from __future__ import annotations

import logging
import sqlite3

import aiosqlite

from app.config import get_settings
from app.exceptions import (
    BackupNotFoundError,
    MetadataExistsError,
    MetadataVersionConflictError,
    StardustException,
)

logger = logging.getLogger(__name__)


class SyncService:
    """메타데이터 업로드/다운로드/보관 관리."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    # --- 공통 상태 ---

    async def _state(self, user_id: str) -> tuple[int, str, int]:
        """(current_version, mode, history_floor). 행이 없으면 (0, 'none', 0)."""
        cursor = await self.db.execute(
            "SELECT current_version, mode, history_floor FROM metadata_version "
            "WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return 0, "none", 0
        return int(row["current_version"]), row["mode"], int(row["history_floor"])

    async def _ensure_row(self, user_id: str) -> None:
        await self.db.execute(
            "INSERT OR IGNORE INTO metadata_version (user_id) VALUES (?)", (user_id,)
        )

    async def _fail_conflict(
        self, user_id: str, base_version: int
    ) -> StardustException:
        """쓰기를 되돌리고 현재 상태에 맞는 409 예외를 만든다."""
        await self.db.rollback()
        current, mode, _ = await self._state(user_id)
        if base_version == 0 and current > 0:
            return MetadataExistsError(current, mode)
        return MetadataVersionConflictError(current, mode)

    async def get_current_version(self, user_id: str) -> int:
        """현재 통합 메타데이터 version. 데이터가 없으면 0."""
        return (await self._state(user_id))[0]

    async def get_mode(self, user_id: str) -> str:
        return (await self._state(user_id))[1]

    async def records_supported(self, user_id: str) -> bool:
        """레코드 모드 사용 가능 여부. blob 모드 사용자는 False(404 로 폴백 유도)."""
        return (await self._state(user_id))[1] in ("none", "records")

    async def get_metadata_status(self, user_id: str) -> dict:
        """메타데이터 상태: version, mode, uploaded_at. 데이터가 없으면 version=None."""
        current, mode, _ = await self._state(user_id)
        if current == 0:
            return {"version": None, "mode": mode, "uploaded_at": None}
        if mode == "blob":
            cursor = await self.db.execute(
                "SELECT uploaded_at FROM metadata_backups "
                "WHERE user_id = ? AND version = ?",
                (user_id, current),
            )
        else:
            cursor = await self.db.execute(
                "SELECT MAX(updated_at) AS uploaded_at FROM metadata_records "
                "WHERE user_id = ?",
                (user_id,),
            )
        row = await cursor.fetchone()
        return {
            "version": current, "mode": mode,
            "uploaded_at": row["uploaded_at"] if row is not None else None,
        }

    # --- blob 모드 ---

    async def upload_metadata(
        self,
        user_id: str,
        blob: bytes,
        base_version: int,
        device_id: str | None = None,
    ) -> int:
        """메타데이터 blob 을 조건부로 기록한다. 새 version 반환.

        `base_version=0` 은 생성 전용(데이터가 있으면 409 metadata_exists)이고,
        n 은 현재 version 이 n 일 때만 n+1 을 기록한다. records 모드 사용자는 409
        mode_mismatch 다. 기록 후 최근 metadata_keep_versions 개만 남긴다.

        Raises:
            MetadataExistsError, MetadataVersionConflictError, StardustException
        """
        try:
            await self._ensure_row(user_id)
            current, mode, _ = await self._state(user_id)
            if mode == "records":
                await self.db.rollback()
                raise StardustException(
                    409, "Metadata is stored in records mode", code="mode_mismatch",
                    current_version=current, mode=mode,
                )
            if base_version != current:
                raise await self._fail_conflict(user_id, base_version)

            new_version = base_version + 1
            cas = await self.db.execute(
                "UPDATE metadata_version SET current_version = ?, mode = 'blob' "
                "WHERE user_id = ? AND current_version = ? "
                "AND mode IN ('none', 'blob')",
                (new_version, user_id, base_version),
            )
            if cas.rowcount == 0:
                raise await self._fail_conflict(user_id, base_version)

            try:
                await self.db.execute(
                    "INSERT INTO metadata_backups "
                    "(user_id, encrypted_blob, version, uploaded_by_device_id) "
                    "VALUES (?, ?, ?, ?)",
                    (user_id, blob, new_version, device_id),
                )
            except sqlite3.IntegrityError:
                raise await self._fail_conflict(user_id, base_version)

            # 최근 N개만 보관(개수 기준). 오래된 버전은 410 으로 응답한다.
            await self.db.execute(
                "DELETE FROM metadata_backups WHERE user_id = ? AND version NOT IN "
                "(SELECT version FROM metadata_backups WHERE user_id = ? "
                "ORDER BY version DESC LIMIT ?)",
                (user_id, user_id, get_settings().metadata_keep_versions),
            )
            await self.db.commit()
        except StardustException:
            raise
        except Exception:
            await self.db.rollback()
            raise

        logger.info(f"Metadata uploaded for user {user_id}, version={new_version}")
        return new_version

    async def download_metadata(
        self, user_id: str, version: int | None = None
    ) -> tuple[bytes, int]:
        """최신 또는 지정 버전의 blob 과 version 을 반환한다.

        Raises:
            BackupNotFoundError: 백업 미존재(또는 보관 범위 위의 버전)
            StardustException: 정리된 버전이면 410 `version_not_retained`
        """
        if version is None:
            cursor = await self.db.execute(
                "SELECT encrypted_blob, version FROM metadata_backups "
                "WHERE user_id = ? ORDER BY version DESC LIMIT 1",
                (user_id,),
            )
        else:
            cursor = await self.db.execute(
                "SELECT encrypted_blob, version FROM metadata_backups "
                "WHERE user_id = ? AND version = ?",
                (user_id, version),
            )
        row = await cursor.fetchone()
        if row is not None:
            return bytes(row["encrypted_blob"]), int(row["version"])

        if version is not None:
            cursor = await self.db.execute(
                "SELECT MIN(version) AS oldest FROM metadata_backups WHERE user_id = ?",
                (user_id,),
            )
            oldest = (await cursor.fetchone())["oldest"]
            if oldest is not None and version < oldest:
                raise StardustException(
                    410, "Metadata version is no longer retained",
                    code="version_not_retained", oldest_retained_version=oldest,
                )
        raise BackupNotFoundError("Metadata")

    async def list_versions(self, user_id: str) -> dict:
        """보관 중인 버전 목록. records 모드는 복원 가능한 최소 버전을 알린다."""
        current, mode, floor = await self._state(user_id)
        if mode == "records":
            return {
                "mode": mode, "current_version": current,
                "restorable_from_version": floor,
            }
        cursor = await self.db.execute(
            "SELECT version, uploaded_at, LENGTH(encrypted_blob) AS size, "
            "uploaded_by_device_id FROM metadata_backups "
            "WHERE user_id = ? ORDER BY version DESC",
            (user_id,),
        )
        return {
            "mode": mode,
            "current_version": current,
            "versions": [
                {
                    "version": int(r["version"]),
                    "uploaded_at": r["uploaded_at"],
                    "size": int(r["size"]),
                    "uploaded_by_device_id": r["uploaded_by_device_id"],
                }
                for r in await cursor.fetchall()
            ],
        }

    # --- records 모드 ---

    async def download_records(
        self, user_id: str, since: int
    ) -> tuple[int, list[dict]]:
        """record_version > since 인 레코드와 현재 통합 version을 반환한다."""
        version = await self.get_current_version(user_id)
        cursor = await self.db.execute(
            "SELECT record_id, encrypted_record, record_version "
            "FROM metadata_records WHERE user_id = ? AND record_version > ? "
            "ORDER BY record_version",
            (user_id, since),
        )
        rows = await cursor.fetchall()
        records = [
            {
                "record_id": row["record_id"],
                "record_version": int(row["record_version"]),
                "encrypted_record": bytes(row["encrypted_record"]),
            }
            for row in rows
        ]
        return version, records

    async def upload_records(
        self,
        user_id: str,
        base_version: int,
        records: list[dict],
        purge_ids: list[str],
    ) -> int:
        """레코드 배치를 업서트하고 purge를 적용한다 (단일 트랜잭션 CAS).

        업서트·purge 직전 행은 `metadata_records_history` 로 복사한다. blob 모드
        사용자는 404(클라이언트가 blob 경로로 폴백), `base_version=0` 인데 데이터가
        있으면 409 metadata_exists, 그 밖의 불일치는 409 version_conflict 다.

        Returns:
            새 통합 version.
        """
        try:
            await self._ensure_row(user_id)
            current, mode, _ = await self._state(user_id)
            if mode == "blob":
                await self.db.rollback()
                raise StardustException(
                    404, "Record-level metadata sync not available"
                )
            if base_version != current:
                raise await self._fail_conflict(user_id, base_version)

            new_version = base_version + 1
            cas = await self.db.execute(
                "UPDATE metadata_version SET current_version = ?, mode = 'records' "
                "WHERE user_id = ? AND current_version = ? "
                "AND mode IN ('none', 'records')",
                (new_version, user_id, base_version),
            )
            if cas.rowcount == 0:
                raise await self._fail_conflict(user_id, base_version)

            for rec in records:
                await self._archive_record(user_id, rec["record_id"], new_version, 0)
                await self.db.execute(
                    "INSERT INTO metadata_records "
                    "(user_id, record_id, encrypted_record, record_version) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(user_id, record_id) DO UPDATE SET "
                    "encrypted_record = excluded.encrypted_record, "
                    "record_version = excluded.record_version, "
                    "updated_at = datetime('now')",
                    (user_id, rec["record_id"], rec["encrypted_record"], new_version),
                )

            for record_id in purge_ids:
                await self._archive_record(user_id, record_id, new_version, 1)
                await self.db.execute(
                    "DELETE FROM metadata_records WHERE user_id = ? AND record_id = ?",
                    (user_id, record_id),
                )

            await self._trim_record_history(user_id)
            await self.db.commit()
        except StardustException:
            raise
        except Exception:
            await self.db.rollback()
            raise

        logger.info(
            "Records uploaded for user %s: %d upsert, %d purge, version=%d",
            user_id, len(records), len(purge_ids), new_version,
        )
        return new_version

    async def _archive_record(
        self, user_id: str, record_id: str, new_version: int, purged: int
    ) -> None:
        """현재 행을 이력으로 복사한다. 이번 배치가 방금 쓴 행(같은 version)은 건너뛴다."""
        await self.db.execute(
            "INSERT INTO metadata_records_history "
            "(user_id, record_id, encrypted_record, record_version, "
            "superseded_by_version, purged) "
            "SELECT user_id, record_id, encrypted_record, record_version, ?, ? "
            "FROM metadata_records "
            "WHERE user_id = ? AND record_id = ? AND record_version < ?",
            (new_version, purged, user_id, record_id, new_version),
        )

    async def _trim_record_history(self, user_id: str) -> None:
        """보관 기간이 지난 이력을 지우고 history_floor 를 올린다.

        지운 행의 최대 superseded_by_version S 보다 작은 V 의 스냅샷에는 그 행이
        필요하므로 floor 를 S 로 올려 V < S 를 410 으로 막는다.
        """
        window = f"-{get_settings().metadata_records_history_days} days"
        cursor = await self.db.execute(
            "SELECT MAX(superseded_by_version) AS top FROM metadata_records_history "
            "WHERE user_id = ? AND superseded_at < datetime('now', ?)",
            (user_id, window),
        )
        top = (await cursor.fetchone())["top"]
        if top is None:
            return
        await self.db.execute(
            "DELETE FROM metadata_records_history "
            "WHERE user_id = ? AND superseded_at < datetime('now', ?)",
            (user_id, window),
        )
        await self.db.execute(
            "UPDATE metadata_version SET history_floor = MAX(history_floor, ?) "
            "WHERE user_id = ?",
            (top, user_id),
        )

    async def records_snapshot(self, user_id: str, version: int) -> tuple[int, list[dict]]:
        """버전 V 직후의 레코드 집합. (current_version, records) 를 반환한다.

        현재 행(record_version <= V) 과 이력 행(record_version <= V < superseded_by)
        의 합이다. V < history_floor 이면 필요한 이력이 정리되었을 수 있어 410.

        Raises:
            StardustException: records 모드가 아니거나 V 가 현재보다 크면 404,
                정리된 구간이면 410 `version_not_retained`
        """
        current, mode, floor = await self._state(user_id)
        if mode != "records" or version > current:
            raise StardustException(404, "Metadata snapshot not found")
        if version < floor:
            raise StardustException(
                410, "Metadata snapshot is no longer retained",
                code="version_not_retained", restorable_from_version=floor,
            )
        cursor = await self.db.execute(
            "SELECT record_id, record_version, encrypted_record "
            "FROM metadata_records WHERE user_id = ? AND record_version <= ? "
            "UNION ALL "
            "SELECT record_id, record_version, encrypted_record "
            "FROM metadata_records_history "
            "WHERE user_id = ? AND record_version <= ? AND superseded_by_version > ? "
            "ORDER BY record_id",
            (user_id, version, user_id, version, version),
        )
        return current, [
            {
                "record_id": r["record_id"],
                "record_version": int(r["record_version"]),
                "encrypted_record": bytes(r["encrypted_record"]),
            }
            for r in await cursor.fetchall()
        ]
