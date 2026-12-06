"""등록·이행 응답 조립: 기기 토큰 쌍 + 키 백업 상태 + 메타데이터 상태."""
from __future__ import annotations

import aiosqlite

from app.schemas import EnrollResponse
from app.services.key_backup_service import KeyBackupService
from app.services.sync_service import SyncService


async def build_enroll_response(
    db: aiosqlite.Connection,
    user_id: str,
    device_id: str,
    device_name: str,
    tokens: dict,
) -> EnrollResponse:
    key_backup = await KeyBackupService(db).info(user_id)
    status = await SyncService(db).get_metadata_status(user_id)
    return EnrollResponse(
        device_id=device_id,
        user_id=user_id,
        device_name=device_name,
        access_token=tokens["access_token"],
        refresh_token=tokens["refresh_token"],
        token_type=tokens["token_type"],
        expires_in=tokens["expires_in"],
        key_backup=key_backup,
        metadata={"mode": status["mode"], "version": status["version"] or 0},
    )
