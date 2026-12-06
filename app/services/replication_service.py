"""리플리케이션(암호화 패리티 백업) 제어 서비스.

위치 레지스트리(chunks/replicas) + 상호 보관 회계(hosting) + 배치(placement) + 건강성.
zero-knowledge: 청크 내용/키는 저장하지 않고 위치/크기/회계 메타데이터만 다룬다.
"""

from __future__ import annotations

import logging

import aiosqlite

from app.config import get_settings

logger = logging.getLogger(__name__)


def _default_quota() -> int:
    """기기별 할당량이 지정되지 않았을 때 쓰는 기본 호스팅 상한(바이트)."""
    return get_settings().replication_default_hosting_quota_bytes


# devices.is_online 컬럼은 heartbeat를 받을 때 1이 되기만 하고 0으로 돌아오지 않는다
# (만료시키는 주체가 없다). 그 컬럼으로 배치하면 죽은 기기가 영영 후보로 뽑혀 전송
# 타임아웃만 소진하고, 카피 집계도 부풀려져 내구성 판단이 틀린다. 리플리케이션의
# 온라인 판정은 last_heartbeat 신선도로 한다(DeviceService.is_device_online과 동일 기준).
# 저장 형식이 'YYYY-MM-DDTHH:MM:SS'와 스키마 기본값 'YYYY-MM-DD HH:MM:SS'로 섞여 있어
# 문자열 비교는 어긋난다 — 양쪽을 datetime()으로 정규화한다.
_ONLINE_SQL = "datetime(d.last_heartbeat) > datetime('now', ?)"


def _online_window() -> str:
    """_ONLINE_SQL에 넣을 SQLite datetime 수정자(heartbeat 만료 임계)."""
    return f"-{get_settings().heartbeat_timeout_minutes} minutes"


# 매니페스트 IN 절 한 번에 넣을 chunk_id 수. SQLite 기본 변수 상한(999)에서
# 다른 바인딩 몫을 남긴 값이다.
_MANIFEST_BATCH = 900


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

    async def set_hosted_usage(
        self, user_id: str, device_id: str, hosted_bytes: int
    ) -> bool:
        """디바이스가 보고한 실제 호스팅 사용량으로 회계를 정렬한다.

        record_replica/remove_replica의 증감 회계는 홀더가 청크를 직접 지운 경우 등
        실제와 어긋날 수 있다. 보관 기기가 보고한 값이 물리 실측이므로 그것을 채택한다.
        본인 소유 디바이스일 때만 True.
        """
        cur = await self.db.execute(
            "SELECT id FROM devices WHERE id = ? AND user_id = ?",
            (device_id, user_id),
        )
        if await cur.fetchone() is None:
            return False
        await self.db.execute(
            "INSERT INTO hosting (device_id, hosted_bytes, updated_at) "
            "VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(device_id) DO UPDATE SET "
            "hosted_bytes = excluded.hosted_bytes, updated_at = datetime('now')",
            (device_id, hosted_bytes),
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
        self, owner_user_id: str, chunk_id: str, holder_device_id: str,
        source_id: str = "",
    ) -> bool:
        """카피 위치를 등록한다. 청크가 본인 소유일 때만 기록(True).

        멱등 단위는 (chunk_id, holder_device_id, source_id)다 — 같은 기기의 다른
        소스에 놓인 카피는 별개 위치로 센다. 새로 등록될 때만 홀더의 hosted_bytes를
        청크 크기만큼 증가시킨다.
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
            "INSERT OR IGNORE INTO replicas "
            "(chunk_id, holder_device_id, source_id) VALUES (?, ?, ?)",
            (chunk_id, holder_device_id, source_id or ""),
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
        self, owner_user_id: str, chunk_id: str, holder_device_id: str,
        source_id: str | None = None,
    ) -> bool:
        """카피 위치를 제거하고 홀더의 hosted_bytes를 감한다(본인 소유 청크 한정).

        source_id를 주면 그 위치만, 없으면 그 기기의 모든 위치를 제거한다(기기 반환).
        지운 행 수만큼 회계를 감한다.
        """
        cur = await self.db.execute(
            "SELECT size FROM chunks WHERE chunk_id = ? AND owner_user_id = ?",
            (chunk_id, owner_user_id),
        )
        row = await cur.fetchone()
        if row is None:
            return False
        size = row["size"]
        if source_id is None:
            cur = await self.db.execute(
                "DELETE FROM replicas WHERE chunk_id = ? AND holder_device_id = ?",
                (chunk_id, holder_device_id),
            )
        else:
            cur = await self.db.execute(
                "DELETE FROM replicas WHERE chunk_id = ? AND holder_device_id = ? "
                "AND source_id = ?",
                (chunk_id, holder_device_id, source_id),
            )
        removed = cur.rowcount or 0
        if removed > 0:
            await self.db.execute(
                "UPDATE hosting SET hosted_bytes = MAX(0, hosted_bytes - ?), "
                "updated_at = datetime('now') WHERE device_id = ?",
                (size * removed, holder_device_id),
            )
        await self.db.commit()
        return True

    async def file_manifest(
        self, owner_user_id: str, file_ref: str
    ) -> list[dict]:
        """파일의 청크 목록과 각 청크의 카피 위치를 한 번에 반환한다(소유자 한정).

        list_chunks + 청크마다 list_replicas를 부르면 청크 수만큼 왕복이 생긴다
        (4MiB 청크 파일 하나에 수십~수백 회). 여기서는 쿼리 2회로 끝낸다.
        반환 형식은 청크당 list_chunks 항목 + `holders`(list_replicas와 동일 항목)다.
        """
        chunks = await self.list_chunks(owner_user_id, file_ref)
        if not chunks:
            return []

        by_chunk: dict[str, list[dict]] = {c["chunk_id"]: [] for c in chunks}
        ids = list(by_chunk)
        # SQLite 변수 상한(기본 999)을 넘지 않도록 나눠 조회한다.
        window = _online_window()
        for start in range(0, len(ids), _MANIFEST_BATCH):
            batch = ids[start:start + _MANIFEST_BATCH]
            placeholders = ",".join("?" for _ in batch)
            cur = await self.db.execute(
                "SELECT r.chunk_id, r.holder_device_id, r.source_id, r.status, "
                f"({_ONLINE_SQL}) AS is_online, d.connection_address "
                "FROM replicas r JOIN devices d ON d.id = r.holder_device_id "
                f"WHERE r.chunk_id IN ({placeholders})",
                (window, *batch),
            )
            for row in await cur.fetchall():
                by_chunk[row["chunk_id"]].append({
                    "device_id": row["holder_device_id"],
                    "source_id": row["source_id"],
                    "status": row["status"],
                    "is_online": bool(row["is_online"]),
                    "connection_address": row["connection_address"],
                })

        return [
            {**chunk, "holders": by_chunk[chunk["chunk_id"]]}
            for chunk in chunks
        ]

    async def list_replicas(self, chunk_id: str) -> list[dict]:
        """청크의 카피 위치 목록(기기+소스, 온라인/주소 포함)을 반환한다."""
        cur = await self.db.execute(
            "SELECT r.holder_device_id, r.source_id, r.status, "
            f"({_ONLINE_SQL}) AS is_online, "
            "d.connection_address "
            "FROM replicas r JOIN devices d ON d.id = r.holder_device_id "
            "WHERE r.chunk_id = ?",
            (_online_window(), chunk_id),
        )
        rows = await cur.fetchall()
        return [
            {
                "device_id": row["holder_device_id"],
                "source_id": row["source_id"],
                "status": row["status"],
                "is_online": bool(row["is_online"]),
                "connection_address": row["connection_address"],
            }
            for row in rows
        ]

    # --- 배치 ---

    async def _devices_fully_excluded(
        self, exclude_locations: list[tuple[str, str]]
    ) -> list[str]:
        """모든 소스에 이미 카피가 있는 기기 목록(배치 후보에서 뺄 대상).

        홀더가 소스를 하나만 신고했거나 신고하지 않은 경우(레거시)에는 위치 하나가
        곧 기기 전체이므로, `(device, '')`가 배제 목록에 있으면 기기를 뺀다.
        """
        by_device: dict[str, set[str]] = {}
        for device_id, source_id in exclude_locations:
            by_device.setdefault(device_id, set()).add(source_id or "")
        full: list[str] = []
        for device_id, used in by_device.items():
            cur = await self.db.execute(
                "SELECT source_id FROM device_sources WHERE device_id = ?",
                (device_id,),
            )
            known = {row["source_id"] for row in await cur.fetchall()}
            if not known:
                if "" in used:
                    full.append(device_id)
            elif known <= used:
                full.append(device_id)
        return full

    async def placement(
        self, user_id: str, size: int, count: int, exclude: list[str],
        exclude_locations: list[tuple[str, str]] | None = None,
    ) -> list[dict]:
        """용량·온라인을 고려해 ≤count개 홀더 후보를 선정한다.

        등록 대기·폐기 기기는 후보에서 뺀다.

        가용 = quota_bytes - hosted_bytes ≥ size 인 온라인 디바이스 중 가용량 큰 순.
        quota_bytes가 0(미지정)이면 서버 기본 할당량을 쓴다. 제공 용량의 비율을
        예약하던 방식은 폐기했다 — 상한은 서버가 정한다.

        exclude된 device_id는 제외한다. exclude_locations((device_id, source_id)
        목록)로는 이미 카피가 있는 위치를 알려, 남은 소스가 없는 기기를 뺀다
        (같은 소스에 두 카피를 두지 않기 위해서다).
        """
        exclude = list(exclude)
        if exclude_locations:
            exclude += [
                d for d in await self._devices_fully_excluded(exclude_locations)
                if d not in exclude
            ]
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
            f"WHERE {_ONLINE_SQL} "
            "AND d.enrolled_at IS NOT NULL AND d.revoked_at IS NULL "
            f"{exclude_clause} "
            f"AND {avail_expr} >= ? "
            "ORDER BY avail DESC LIMIT ?"
        )
        default_quota = _default_quota()
        params: list = [
            default_quota, _online_window(), *exclude, default_quota, size, count,
        ]
        cur = await self.db.execute(sql, tuple(params))
        rows = await cur.fetchall()
        return [
            {"device_id": row["id"],
             "connection_address": row["connection_address"]}
            for row in rows
        ]

    # --- 건강성 ---

    async def health(self, chunk_id: str) -> dict:
        """청크의 카피 수와 위치 분포를 반환한다.

        total/online은 카피 수(위치 수), devices/online_devices는 서로 다른 기기 수다.
        카피 3개가 한 기기에 몰린 상태(total=3, devices=1)를 분산 상태와 구분하기 위해
        둘을 함께 돌려준다.
        """
        window = _online_window()
        cur = await self.db.execute(
            "SELECT COUNT(*) AS total, "
            f"COALESCE(SUM(CASE WHEN {_ONLINE_SQL} THEN 1 ELSE 0 END), 0) "
            "AS online, "
            "COUNT(DISTINCT r.holder_device_id) AS devices, "
            f"COUNT(DISTINCT CASE WHEN {_ONLINE_SQL} "
            "THEN r.holder_device_id END) AS online_devices "
            "FROM replicas r JOIN devices d ON d.id = r.holder_device_id "
            "WHERE r.chunk_id = ? AND r.status = 'active'",
            (window, window, chunk_id),
        )
        row = await cur.fetchone()
        return {
            "chunk_id": chunk_id,
            "total": row["total"] if row else 0,
            "online": row["online"] if row else 0,
            "devices": row["devices"] if row else 0,
            "online_devices": row["online_devices"] if row else 0,
        }
