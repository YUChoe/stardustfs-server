"""Metadata and key backup synchronisation router."""
from __future__ import annotations

import base64
import time

import aiosqlite
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response

from app.dependencies import Principal, get_db, require
from app.exceptions import StardustException
from app.schemas import (
    MetadataRecordsDownloadResponse,
    MetadataRecordsUploadRequest,
    MetadataUploadResponse,
)
from app.services.key_backup_service import KeyBackupService, normalise_etag
from app.services.sync_service import SyncService
from app.services.version_notifier import VersionNotifier

router = APIRouter(prefix="/sync", tags=["sync"])

# 롱폴링 설정
_WAIT_TIMEOUT = 25.0  # 전체 대기 한계 (리버스 프록시 60초 이내)
_WAIT_TICK = 5.0      # 내부 재확인 주기 (알림 누락 보정)


def get_version_notifier(request: Request) -> VersionNotifier:
    """app.state의 단일 VersionNotifier 인스턴스를 반환한다."""
    notifier = getattr(request.app.state, "version_notifier", None)
    if notifier is None:
        notifier = VersionNotifier()
        request.app.state.version_notifier = notifier
    return notifier


@router.put("/metadata", response_model=MetadataUploadResponse)
async def upload_metadata(
    request: Request,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """메타데이터 백업 업로드 (application/octet-stream), 조건부 쓰기.

    `X-Base-Version` 이 필수다. 없으면 428. `0` 은 생성 전용(데이터가 있으면 409
    metadata_exists), `n` 은 현재 version 이 n 일 때만 기록한다(아니면 409
    version_conflict). records 모드 사용자는 409 mode_mismatch 다.
    """
    base_version_header = request.headers.get("X-Base-Version")
    if base_version_header is None:
        raise StardustException(
            428, "X-Base-Version header is required", code="precondition_required"
        )
    try:
        base_version = int(base_version_header)
    except ValueError:
        raise StardustException(422, "X-Base-Version header must be an integer")
    if base_version < 0:
        raise StardustException(422, "X-Base-Version header must not be negative")

    blob = await request.body()
    if not blob:
        raise StardustException(422, "Request body must not be empty")

    service = SyncService(db)
    version = await service.upload_metadata(
        principal.user_id, blob, base_version=base_version,
        device_id=principal.device_id,
    )
    # version 증가 성공 → 대기 중인 롱폴러를 깨운다 (CAS 충돌이면 위에서 409로 반환됨)
    get_version_notifier(request).notify(principal.user_id)
    return {"version": version}


@router.get("/metadata/wait")
async def wait_metadata_version(
    request: Request,
    known_version: int = 0,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """메타데이터 version 변경 롱폴링.

    서버 version이 known_version보다 크면 즉시 반환한다. 같으면 version이
    증가할 때까지(타임아웃 내) 대기한다. 타임아웃 시 changed=false로 현재
    version을 반환한다(클라이언트는 즉시 재대기).
    """
    service = SyncService(db)
    notifier = get_version_notifier(request)
    user_id = principal.user_id

    deadline = time.monotonic() + _WAIT_TIMEOUT
    current = await service.get_current_version(user_id)
    if current > known_version:
        return {"version": current, "changed": True}

    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        await notifier.wait(user_id, timeout=min(remaining, _WAIT_TICK))
        current = await service.get_current_version(user_id)
        if current > known_version:
            return {"version": current, "changed": True}

    return {"version": current, "changed": False}


@router.get("/metadata")
async def download_metadata(
    version: int | None = Query(default=None, ge=1),
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """메타데이터 백업 다운로드 (application/octet-stream + X-Metadata-Version 헤더).

    `?version=N` 이면 보관 중인 그 버전을 준다. 정리된 버전은 410, 그 밖은 404.
    """
    service = SyncService(db)
    blob, version = await service.download_metadata(principal.user_id, version)
    return Response(
        content=blob,
        media_type="application/octet-stream",
        headers={"X-Metadata-Version": str(version)},
    )


@router.get("/metadata/versions")
async def metadata_versions(
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """보관 중인 메타데이터 버전 목록(blob) 또는 복원 가능 최소 버전(records)."""
    return await SyncService(db).list_versions(principal.user_id)


@router.get("/metadata/status")
async def metadata_status(
    principal: Principal = Depends(require("web", "device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """메타데이터 상태 조회 (version, mode, uploaded_at, tombstone 정책)."""
    from app.config import get_settings

    service = SyncService(db)
    status = await service.get_metadata_status(principal.user_id)
    # tombstone GC 정책값을 클라이언트에 전달 (서버는 GC를 직접 수행하지 않음)
    status["tombstone_retention_days"] = get_settings().tombstone_retention_days
    return status


@router.get("/metadata/records", response_model=MetadataRecordsDownloadResponse)
async def download_metadata_records(
    since: int = 0,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """레코드 증분 다운로드 (파셜 동기화).

    record_version > since 인 레코드와 현재 통합 version을 반환한다.
    기존 전체 blob만 있는 user(레코드 미지원)에게는 404를 반환해 클라이언트가
    전체 blob 경로로 초기화하도록 한다(점진 전환).
    """
    service = SyncService(db)
    if not await service.records_supported(principal.user_id):
        raise StardustException(404, "Record-level metadata sync not available")
    version, records = await service.download_records(principal.user_id, since)
    return {
        "current_version": version,
        "records": [
            {
                "record_id": rec["record_id"],
                "record_version": rec["record_version"],
                "encrypted_record": base64.b64encode(
                    rec["encrypted_record"]
                ).decode("ascii"),
            }
            for rec in records
        ],
    }


@router.get("/metadata/records/snapshot")
async def metadata_records_snapshot(
    version: int = Query(ge=0),
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """버전 V 직후의 레코드 집합(복원용). 정리된 구간이면 410."""
    current, records = await SyncService(db).records_snapshot(
        principal.user_id, version
    )
    return {
        "version": version,
        "current_version": current,
        "records": [
            {
                "record_id": rec["record_id"],
                "record_version": rec["record_version"],
                "encrypted_record": base64.b64encode(
                    rec["encrypted_record"]
                ).decode("ascii"),
            }
            for rec in records
        ],
    }


@router.put("/metadata/records", response_model=MetadataUploadResponse)
async def upload_metadata_records(
    request: Request,
    payload: MetadataRecordsUploadRequest,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """레코드 증분 업로드 (파셜 동기화, base_version CAS).

    base_version이 서버 현재 version과 다르면 409를 반환한다. 성공 시 version을
    1 증가시키고 롱폴러를 깨운다.
    """
    records: list[dict] = []
    for item in payload.records:
        try:
            raw = base64.b64decode(item.encrypted_record)
        except (ValueError, TypeError):
            raise StardustException(
                422, f"encrypted_record is not valid base64: {item.record_id}"
            )
        records.append({"record_id": item.record_id, "encrypted_record": raw})

    service = SyncService(db)
    version = await service.upload_records(
        principal.user_id, payload.base_version, records, payload.purge_ids
    )
    get_version_notifier(request).notify(principal.user_id)
    return {"version": version}


def _key_headers(info: dict) -> dict[str, str]:
    return {
        "ETag": f'"{info["sha256"]}"',
        "X-Key-Version": str(info["version"]),
        "X-Key-Format": str(info["format"]),
    }


@router.put("/key")
async def upload_key(
    request: Request,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """암호화 키 백업 업로드 (application/octet-stream), 조건부 쓰기.

    `If-None-Match: *` 는 생성 전용(201, 있으면 412), `If-Match: "<sha256>"` 는
    그 해시일 때만 교체(200, 아니면 412). 조건이 없으면 428. 본문은 v2 형식이어야
    하고(422 invalid_key_backup) 조건 검사가 본문 검사보다 먼저다.
    """
    if_none_match = request.headers.get("If-None-Match")
    if_match = request.headers.get("If-Match")
    create_only = if_match is None and if_none_match is not None and (
        if_none_match.strip() == "*"
    )
    blob = await request.body()

    status_code, info = await KeyBackupService(db).put(
        principal.user_id,
        blob,
        principal.device_id,
        create_only=create_only,
        if_match=normalise_etag(if_match) if if_match is not None else None,
    )
    return JSONResponse(content=info, status_code=status_code, headers=_key_headers(info))


@router.get("/key/versions")
async def key_versions(
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """키 백업의 현재·이력 버전 목록(최신 먼저)."""
    return await KeyBackupService(db).versions(principal.user_id)


@router.get("/key")
async def download_key(
    version: int | None = Query(default=None, ge=1),
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """암호화 키 백업 다운로드 (application/octet-stream).

    `?version=N` 이면 현재 또는 이력의 그 버전을 준다. ETag/X-Key-* 헤더 포함.
    """
    item = await KeyBackupService(db).get(principal.user_id, version)
    return Response(
        content=item["blob"],
        media_type="application/octet-stream",
        headers=_key_headers(item),
    )