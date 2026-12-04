"""Device management business logic."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import aiosqlite

from app.config import get_settings
from app.exceptions import (
    DeviceAccessDeniedError,
    DeviceNotFoundError,
    DeviceRevokedError,
)

logger = logging.getLogger(__name__)


class DeviceService:
    """디바이스 등록, 조회, 삭제, heartbeat 관리."""

    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    async def register_device(
        self, user_id: str, name: str, os: str, connection_address: str
    ) -> dict:
        """디바이스 조회/생성 (upsert). 같은 user_id+name+os면 기존 디바이스 갱신.

        클라이언트 자기 등록 경로는 없다(웹 생성 + 등록 코드). 이 메서드는 기존
        클라이언트 이행(/auth/device-migrate)이 device_id 와 복제 레지스트리를
        유지하기 위해 쓴다. 새로 만든 행은 등록 완료(enrolled_at) 상태다.

        Raises:
            DeviceRevokedError: 일치하는 기기가 폐기 상태

        Returns:
            dict with id, name, os, connection_address, is_online, last_heartbeat, created_at
        """
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

        # 같은 user_id + name + os 조합이 이미 존재하는지 확인
        cursor = await self.db.execute(
            "SELECT id, revoked_at FROM devices "
            "WHERE user_id = ? AND name = ? AND os = ?",
            (user_id, name, os),
        )
        existing = await cursor.fetchone()

        if existing is not None:
            if existing["revoked_at"] is not None:
                raise DeviceRevokedError()
            # 기존 디바이스 갱신
            device_id = existing["id"]
            await self.db.execute(
                "UPDATE devices SET connection_address = ?, last_heartbeat = ?, "
                "is_online = 1, enrolled_at = COALESCE(enrolled_at, ?) "
                "WHERE id = ?",
                (connection_address, now, now, device_id),
            )
            await self.db.commit()
            logger.info(f"Device updated (upsert): {name} for user {user_id}")

            cursor = await self.db.execute(
                "SELECT id, name, os, connection_address, is_online, "
                "last_heartbeat, created_at FROM devices WHERE id = ?",
                (device_id,),
            )
            row = await cursor.fetchone()
        else:
            # 신규 디바이스 등록
            cursor = await self.db.execute(
                "INSERT INTO devices (user_id, name, os, connection_address, "
                "last_heartbeat, is_online, enrolled_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?) "
                "RETURNING id, name, os, connection_address, is_online, "
                "last_heartbeat, created_at",
                (user_id, name, os, connection_address, now, now),
            )
            row = await cursor.fetchone()
            await self.db.commit()
            logger.info(f"Device registered: {name} for user {user_id}")

        return {
            "id": row["id"],
            "name": row["name"],
            "os": row["os"],
            "connection_address": row["connection_address"],
            "is_online": bool(row["is_online"]),
            "last_heartbeat": row["last_heartbeat"],
            "created_at": row["created_at"],
        }

    async def list_devices(self, user_id: str) -> list:
        """해당 사용자의 모든 디바이스 목록 반환."""
        cursor = await self.db.execute(
            "SELECT id, name, os, connection_address, is_online, "
            "last_heartbeat, created_at, enrolled_at, revoked_at "
            "FROM devices WHERE user_id = ?",
            (user_id,),
        )
        rows = await cursor.fetchall()

        devices = []
        for row in rows:
            if row["revoked_at"] is not None:
                state = "revoked"
            elif row["enrolled_at"] is None:
                state = "pending"
            else:
                state = "active"
            # 실시간 온라인 상태 판정. 대기·폐기 기기는 heartbeat 기본값과 무관하게
            # 오프라인이다(생성 직후 5분 동안 온라인으로 보이는 문제 방지).
            online = state == "active" and self.is_device_online(
                row["last_heartbeat"]
            )
            devices.append({
                "id": row["id"],
                "name": row["name"],
                "os": row["os"],
                "connection_address": row["connection_address"],
                "is_online": online,
                "last_heartbeat": row["last_heartbeat"],
                "created_at": row["created_at"],
                "status": state,
                "enrolled_at": row["enrolled_at"],
                "revoked_at": row["revoked_at"],
            })
        return devices

    async def list_devices_with_sources(self, user_id: str) -> list[dict]:
        """디바이스 목록에 각 디바이스의 소스 인벤토리를 실어 반환한다.

        GET /devices + GET /devices/sources를 따로 부르면 화면 하나를 그리는 데
        왕복이 두 번 생긴다(GUI가 주기 폴링하므로 그만큼 반복된다). 쿼리 2회로
        모아서 준다. 소스가 없는 디바이스는 빈 목록이다.
        """
        devices = [
            d for d in await self.list_devices(user_id) if d["status"] == "active"
        ]
        if not devices:
            return []
        by_device: dict[str, list[dict]] = {d["id"]: [] for d in devices}
        cursor = await self.db.execute(
            "SELECT ds.device_id, ds.source_id, ds.type, ds.capacity_bytes, "
            "ds.used_bytes, ds.state, ds.updated_at "
            "FROM device_sources ds JOIN devices d ON ds.device_id = d.id "
            "WHERE d.user_id = ? AND d.enrolled_at IS NOT NULL "
            "AND d.revoked_at IS NULL",
            (user_id,),
        )
        for row in await cursor.fetchall():
            bucket = by_device.get(row["device_id"])
            if bucket is None:
                continue
            bucket.append({
                "source_id": row["source_id"],
                "type": row["type"],
                "capacity_bytes": row["capacity_bytes"],
                "used_bytes": row["used_bytes"],
                "state": row["state"],
                "updated_at": row["updated_at"],
            })
        return [
            {**device, "sources": sorted(
                by_device[device["id"]], key=lambda s: s["source_id"] or ""
            )}
            for device in devices
        ]

    async def delete_device(self, user_id: str, device_id: str) -> None:
        """디바이스 삭제. 소유권 검증 포함.

        Raises:
            DeviceNotFoundError: 디바이스 미존재
            DeviceAccessDeniedError: 소유권 불일치
        """
        cursor = await self.db.execute(
            "SELECT id, user_id FROM devices WHERE id = ?", (device_id,)
        )
        row = await cursor.fetchone()

        if row is None:
            raise DeviceNotFoundError()

        if row["user_id"] != user_id:
            raise DeviceAccessDeniedError()

        await self.db.execute("DELETE FROM devices WHERE id = ?", (device_id,))
        await self.db.commit()
        logger.info(f"Device deleted: {device_id}")

    async def revoke_device(self, user_id: str, device_id: str) -> None:
        """디바이스를 폐기 상태로 바꾸고 그 기기의 refresh 토큰을 모두 폐기한다.

        디바이스 행, 복제 레지스트리, 호스팅 회계는 보존한다(재등록 코드로 복구).
        멱등이며 이미 폐기된 기기의 revoked_at 은 유지한다.

        Raises:
            DeviceNotFoundError: 디바이스 미존재
            DeviceAccessDeniedError: 소유권 불일치
        """
        await self.get_owned_device(user_id, device_id)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        await self.db.execute(
            "UPDATE devices SET revoked_at = COALESCE(revoked_at, ?), is_online = 0 "
            "WHERE id = ?",
            (now, device_id),
        )
        await self.db.execute(
            "UPDATE refresh_tokens SET is_revoked = 1 WHERE device_id = ?",
            (device_id,),
        )
        await self.db.commit()
        logger.info(f"Device revoked: {device_id}")

    async def get_owned_device(self, user_id: str, device_id: str) -> aiosqlite.Row:
        """소유한 디바이스 행을 반환한다.

        Raises:
            DeviceNotFoundError: 디바이스 미존재
            DeviceAccessDeniedError: 소유권 불일치
        """
        cursor = await self.db.execute(
            "SELECT * FROM devices WHERE id = ?", (device_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            raise DeviceNotFoundError()
        if row["user_id"] != user_id:
            raise DeviceAccessDeniedError()
        return row

    async def heartbeat(
        self, user_id: str, device_id: str, connection_address: str | None = None
    ) -> None:
        """last_heartbeat 갱신, 선택적으로 connection_address 갱신.

        Raises:
            DeviceNotFoundError: 디바이스 미존재
            DeviceAccessDeniedError: 소유권 불일치
        """
        cursor = await self.db.execute(
            "SELECT id, user_id FROM devices WHERE id = ?", (device_id,)
        )
        row = await cursor.fetchone()

        if row is None:
            raise DeviceNotFoundError()

        if row["user_id"] != user_id:
            raise DeviceAccessDeniedError()

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

        if connection_address is not None:
            await self.db.execute(
                "UPDATE devices SET last_heartbeat = ?, is_online = 1, "
                "connection_address = ? WHERE id = ?",
                (now, connection_address, device_id),
            )
        else:
            await self.db.execute(
                "UPDATE devices SET last_heartbeat = ?, is_online = 1 WHERE id = ?",
                (now, device_id),
            )
        await self.db.commit()

    async def replace_sources(
        self, user_id: str, device_id: str, sources: list[dict]
    ) -> None:
        """device의 소스 인벤토리를 전량 교체한다(신고). 소유권 검증 포함.

        Raises:
            DeviceNotFoundError: device 미존재
            DeviceAccessDeniedError: 소유권 불일치
        """
        cursor = await self.db.execute(
            "SELECT id, user_id FROM devices WHERE id = ?", (device_id,)
        )
        row = await cursor.fetchone()
        if row is None:
            raise DeviceNotFoundError()
        if row["user_id"] != user_id:
            raise DeviceAccessDeniedError()

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        await self.db.execute(
            "DELETE FROM device_sources WHERE device_id = ?", (device_id,)
        )
        for s in sources:
            await self.db.execute(
                "INSERT INTO device_sources (device_id, source_id, type, "
                "capacity_bytes, used_bytes, state, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    device_id,
                    s["source_id"],
                    s["type"],
                    int(s["capacity_bytes"]),
                    int(s["used_bytes"]),
                    s.get("state", "ready"),
                    now,
                ),
            )
        await self.db.commit()
        logger.info(
            "Device sources updated: %d sources for device %s",
            len(sources),
            device_id,
        )

    async def list_all_sources(self, user_id: str) -> list[dict]:
        """사용자의 모든 device 소스를 devices와 조인해 반환한다(is_online 실시간 판정)."""
        cursor = await self.db.execute(
            "SELECT ds.device_id, d.name AS device_name, ds.source_id, ds.type, "
            "ds.capacity_bytes, ds.used_bytes, ds.state, ds.updated_at, "
            "d.last_heartbeat "
            "FROM device_sources ds JOIN devices d ON ds.device_id = d.id "
            "WHERE d.user_id = ? AND d.enrolled_at IS NOT NULL "
            "AND d.revoked_at IS NULL",
            (user_id,),
        )
        rows = await cursor.fetchall()
        return [
            {
                "device_id": row["device_id"],
                "device_name": row["device_name"],
                "source_id": row["source_id"],
                "type": row["type"],
                "capacity_bytes": row["capacity_bytes"],
                "used_bytes": row["used_bytes"],
                "state": row["state"],
                "is_online": self.is_device_online(row["last_heartbeat"]),
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def is_device_online(self, last_heartbeat: str) -> bool:
        """last_heartbeat가 5분 이내인지 판단."""
        settings = get_settings()
        timeout = timedelta(minutes=settings.heartbeat_timeout_minutes)

        # last_heartbeat 파싱
        try:
            hb_time = datetime.fromisoformat(last_heartbeat).replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            return False

        now = datetime.now(timezone.utc)
        return (now - hb_time) < timeout
