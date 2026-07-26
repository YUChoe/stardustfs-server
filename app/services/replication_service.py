"""리플리케이션(암호화 패리티 백업) 제어 서비스.

위치 레지스트리(chunks/replicas) + 상호 보관 회계(hosting) + 배치(placement) + 건강성.
zero-knowledge: 청크 내용/키는 저장하지 않고 위치/크기/회계 메타데이터만 다룬다.
"""

from __future__ import annotations

import logging

import aiosqlite

from app.config import get_settings

logger = logging.getLogger(__name__)

# 상호 보관 한도 기본값(설정 미지정 시). 실제 값은 Settings에서 읽는다.
RECIPROCITY_FRACTION = 0.5


def _reciprocity_fraction() -> float:
    """(폐기 예정) 상호 보관 비율. 구버전 클라이언트 응답에만 남긴다."""
    return get_settings().replication_reciprocity_fraction


def _default_quota() -> int:
    """기기별 할당량이 지정되지 않았을 때 쓰는 기본 호스팅 상한(바이트)."""
    return get_settings().replication_default_hosting_quota_bytes


class ReplicationService:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    # --- 상호 보관 회계 ---

    async def get_hosting_quota(self, device_id: str) -> int:
        """이 기기의 호스팅 상한(바이트).

        `quota_bytes`가 NULL(미지정)이면 서버 기본 할당량, 0이면 호스팅 금지다.
        서버 프로비저닝이 값을 넣으면 그것이 우선한다.
        """
        cur = await self.db.execute(
            "SELECT quota_bytes FROM hosting WHERE device_id = ?", (device_id,)
        )
        row = await cur.fetchone()
        if row is None or row["quota_bytes"] is None:
            return _default_quota()
        return int(row["quota_bytes"])

    async def set_hosting_quota(self, device_id: str, quota_bytes: int) -> None:
        """기기별 호스팅 상한을 기록한다(운영/프로비저닝 경로)."""
        await self.db.execute(
            "INSERT INTO hosting (device_id, quota_bytes, updated_at) "
            "VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(device_id) DO UPDATE SET "
            "quota_bytes = excluded.quota_bytes, updated_at = datetime('now')",
            (device_id, quota_bytes),
        )
        await self.db.commit()

    async def set_provided_bytes(
        self, user_id: str, device_id: str, provided_bytes: int
    ) -> bool:
        """디바이스의 제공 용량을 신고한다. 본인 소유 디바이스일 때만 True."""
        cur = await self.db.execute(
            "SELECT id FROM devices WHERE id = ? AND user_id = ?",
            (device_id, user_id),
        )
        if await cur.fetchone() is None:
            return False
        await self.db.execute(
            "INSERT INTO hosting (device_id, provided_bytes, updated_at) "
            "VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(device_id) DO UPDATE SET "
            "provided_bytes = excluded.provided_bytes, updated_at = datetime('now')",
            (device_id, provided_bytes),
        )
        await self.db.commit()
        return True

    # --- 레지스트리 ---

    async def register_chunk(
        self, owner_user_id: str, chunk_id: str, file_ref: str,
        idx: int, size: int, chunk_hash: str | None = None,
    ) -> None:
        """청크를 등록한다(소유자 기준). 이미 있으면 유지.

        chunk_hash(암호문 내용 SHA-256 hex)는 소유자 클라이언트가 계산해 보낸다.
        기존 행의 hash가 비어 있으면 채운다(레거시 청크 백필 — 재복제 시 갱신).
        내용이 바뀐 청크는 새 해시로 갱신된다.
        """
        await self.db.execute(
            "INSERT OR IGNORE INTO chunks "
            "(chunk_id, owner_user_id, file_ref, idx, size, hash) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (chunk_id, owner_user_id, file_ref, idx, size, chunk_hash),
        )
        if chunk_hash:
            # 이미 존재하던 행(INSERT OR IGNORE로 건너뜀)의 해시를 갱신한다.
            # 소유자 본인 청크만 대상(다른 사용자 청크 변조 방지).
            await self.db.execute(
                "UPDATE chunks SET hash = ? "
                "WHERE chunk_id = ? AND owner_user_id = ?",
                (chunk_hash, chunk_id, owner_user_id),
            )
        await self.db.commit()

    async def list_chunks(self, owner_user_id: str, file_ref: str) -> list[dict]:
        """파일(file_ref)에 속한 청크 목록(idx 순)을 반환한다(소유자 한정).

        복구 시 클라이언트가 어떤 청크를 어디서 받아야 하는지 알기 위해 사용한다.
        """
        cur = await self.db.execute(
            "SELECT chunk_id, idx, size, hash FROM chunks "
            "WHERE owner_user_id = ? AND file_ref = ? ORDER BY idx",
            (owner_user_id, file_ref),
        )
        rows = await cur.fetchall()
        return [
            {
                "chunk_id": row["chunk_id"],
                "idx": row["idx"],
                "size": row["size"],
                "hash": row["hash"],
            }
            for row in rows
        ]

    async def record_replica(
        self, owner_user_id: str, chunk_id: str, holder_device_id: str
    ) -> bool:
        """복제본 저장을 확정한다. 청크가 본인 소유일 때만 기록(True).

        새로 등록될 때만 홀더의 hosted_bytes를 청크 크기만큼 증가시킨다(멱등).
        """
        cur = await self.db.execute(
            "SELECT size FROM chunks WHERE chunk_id = ? AND owner_user_id = ?",
            (chunk_id, owner_user_id),
        )
        row = await cur.fetchone()
        if row is None:
            return False
        size = row["size"]

        # 홀더 디바이스 존재 확인(FK 위반 방지)
        cur = await self.db.execute(
            "SELECT id FROM devices WHERE id = ?", (holder_device_id,)
        )
        if await cur.fetchone() is None:
            return False

        cur = await self.db.execute(
            "INSERT OR IGNORE INTO replicas (chunk_id, holder_device_id) "
            "VALUES (?, ?)",
            (chunk_id, holder_device_id),
        )
        newly_added = cur.rowcount == 1
        if newly_added:
            await self.db.execute(
                "INSERT INTO hosting (device_id, hosted_bytes, updated_at) "
                "VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(device_id) DO UPDATE SET "
                "hosted_bytes = hosted_bytes + ?, updated_at = datetime('now')",
                (holder_device_id, size, size),
            )
        await self.db.commit()
        return True

    async def remove_replica(
        self, owner_user_id: str, chunk_id: str, holder_device_id: str
    ) -> bool:
        """복제본을 제거하고 홀더의 hosted_bytes를 감한다(본인 소유 청크 한정)."""
        cur = await self.db.execute(
            "SELECT size FROM chunks WHERE chunk_id = ? AND owner_user_id = ?",
            (chunk_id, owner_user_id),
        )
        row = await cur.fetchone()
        if row is None:
            return False
        size = row["size"]
        cur = await self.db.execute(
            "DELETE FROM replicas WHERE chunk_id = ? AND holder_device_id = ?",
            (chunk_id, holder_device_id),
        )
        if cur.rowcount and cur.rowcount > 0:
            await self.db.execute(
                "UPDATE hosting SET hosted_bytes = MAX(0, hosted_bytes - ?), "
                "updated_at = datetime('now') WHERE device_id = ?",
                (size, holder_device_id),
            )
        await self.db.commit()
        return True

    async def list_replicas(self, chunk_id: str) -> list[dict]:
        """청크의 홀더 목록(온라인/주소 포함)을 반환한다(복구용)."""
        cur = await self.db.execute(
            "SELECT r.holder_device_id, r.status, d.is_online, "
            "d.connection_address "
            "FROM replicas r JOIN devices d ON d.id = r.holder_device_id "
            "WHERE r.chunk_id = ?",
            (chunk_id,),
        )
        rows = await cur.fetchall()
        return [
            {
                "device_id": row["holder_device_id"],
                "status": row["status"],
                "is_online": bool(row["is_online"]),
                "connection_address": row["connection_address"],
            }
            for row in rows
        ]

    # --- 배치 ---

    async def placement(
        self, user_id: str, size: int, count: int, exclude: list[str]
    ) -> list[dict]:
        """용량·온라인을 고려해 ≤count개 홀더 후보를 선정한다.

        가용 = quota_bytes - hosted_bytes ≥ size 인 온라인 디바이스 중 가용량 큰 순.
        quota_bytes가 0(미지정)이면 서버 기본 할당량을 쓴다. 제공 용량의 비율을
        예약하던 방식은 폐기했다 — 상한은 서버가 정한다.

        exclude된 device_id는 제외.
        """
        placeholders = ",".join("?" for _ in exclude) if exclude else ""
        exclude_clause = f"AND d.id NOT IN ({placeholders})" if exclude else ""
        # quota_bytes가 NULL(미지정)이면 기본 할당량으로 대체한다. 0은 호스팅 금지라
        # 가용량이 음수가 되어 후보에서 빠진다.
        avail_expr = (
            "(CASE WHEN h.quota_bytes IS NULL THEN ? ELSE h.quota_bytes END "
            "- COALESCE(h.hosted_bytes,0))"
        )
        sql = (
            f"SELECT d.id, d.connection_address, {avail_expr} AS avail "
            "FROM devices d LEFT JOIN hosting h ON h.device_id = d.id "
            "WHERE d.is_online = 1 "
            f"{exclude_clause} "
            f"AND {avail_expr} >= ? "
            "ORDER BY avail DESC LIMIT ?"
        )
        default_quota = _default_quota()
        params: list = [default_quota, *exclude, default_quota, size, count]
        cur = await self.db.execute(sql, tuple(params))
        rows = await cur.fetchall()
        return [
            {"device_id": row["id"],
             "connection_address": row["connection_address"]}
            for row in rows
        ]

    # --- 건강성 ---

    async def health(self, chunk_id: str) -> dict:
        """청크의 활성 복제 수와 그중 온라인 수를 반환한다."""
        cur = await self.db.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN d.is_online = 1 THEN 1 ELSE 0 END), 0) "
            "AS online "
            "FROM replicas r JOIN devices d ON d.id = r.holder_device_id "
            "WHERE r.chunk_id = ? AND r.status = 'active'",
            (chunk_id,),
        )
        row = await cur.fetchone()
        return {
            "chunk_id": chunk_id,
            "total": row["total"] if row else 0,
            "online": row["online"] if row else 0,
        }
