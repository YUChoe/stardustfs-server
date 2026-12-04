"""리플리케이션(패리티 백업) 라우터.

위치 레지스트리/배치/회계/건강성. 모든 엔드포인트는 access_token 인증.
zero-knowledge: 청크 내용/키는 다루지 않는다.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

import aiosqlite

from app.dependencies import Principal, get_db, require, require_own_device
from app.config import get_settings
from app.schemas import (
    ChunkInfo,
    ChunkManifestEntry,
    ChunkRegisterRequest,
    FileManifestResponse,
    HealthResponse,
    HolderInfo,
    HostingRequest,
    PlacementRequest,
    PlacementResponse,
    ReplicaRequest,
    ReplicationPolicy,
)
from app.services.replication_service import ReplicationService

router = APIRouter(prefix="/replication", tags=["replication"])


@router.get("/policy", response_model=ReplicationPolicy)
async def get_policy(
    device_id: str | None = None,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """리플리케이션·전송 정책을 반환한다(프로비저닝).

    목표 카피 수 + 이 기기의 호스팅 상한 + 기능 스위치(p2p_enabled, hosting_enabled).
    device_id를 주면 그 기기의 할당량을, 없으면 서버 기본 할당량을 돌려준다
    (구버전 클라이언트 호환). reciprocity_fraction/min_replicas는 폐기 예정 필드로
    남겨 둔다.
    """
    settings = get_settings()
    service = ReplicationService(db)
    if device_id:
        require_own_device(principal, device_id)
        quota = await service.get_hosting_quota(device_id)
    else:
        quota = settings.replication_default_hosting_quota_bytes
    return ReplicationPolicy(
        reciprocity_fraction=settings.replication_reciprocity_fraction,
        min_replicas=settings.replication_min_replicas,
        p2p_enabled=settings.policy_p2p_enabled,
        hosting_enabled=settings.replication_hosting_enabled,
        target_copies=settings.replication_target_copies,
        hosting_quota_bytes=quota,
    )


@router.post("/hosting", status_code=status.HTTP_200_OK)
async def set_hosting(
    body: HostingRequest,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """내 디바이스의 실제 호스팅 사용량을 보고한다(회계 정렬). 본인 기기만."""
    require_own_device(principal, body.device_id)
    service = ReplicationService(db)
    ok = await service.set_hosted_usage(
        principal.user_id, body.device_id, body.hosted_bytes
    )
    if not ok:
        raise HTTPException(status_code=404, detail="device not found")
    return {"status": "ok"}


@router.post("/placement", response_model=PlacementResponse)
async def placement(
    body: PlacementRequest,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """카피 배치 후보(≤count)를 반환한다.

    exclude_locations에 이미 카피가 있는 (device_id, source_id)를 주면 남은 소스가
    없는 기기를 후보에서 뺀다.
    """
    service = ReplicationService(db)
    holders = await service.placement(
        principal.user_id, body.size, body.count, body.exclude,
        exclude_locations=[tuple(loc) for loc in body.exclude_locations],
    )
    return PlacementResponse(holders=[
        HolderInfo(device_id=h["device_id"],
                   connection_address=h["connection_address"])
        for h in holders
    ])


@router.post("/chunks", status_code=status.HTTP_200_OK)
async def register_chunk(
    body: ChunkRegisterRequest,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """청크를 등록한다(소유자 기준)."""
    service = ReplicationService(db)
    await service.register_chunk(
        principal.user_id, body.chunk_id, body.file_ref, body.idx, body.size,
        chunk_hash=body.hash,
    )
    return {"status": "ok"}


@router.get("/chunks/{file_ref}", response_model=list[ChunkInfo])
async def list_chunks(
    file_ref: str,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """파일(file_ref)에 속한 청크 목록(idx 순)을 반환한다(복구용, 소유자 한정)."""
    service = ReplicationService(db)
    rows = await service.list_chunks(principal.user_id, file_ref)
    return [
        ChunkInfo(
            chunk_id=r["chunk_id"], idx=r["idx"], size=r["size"],
            hash=r.get("hash"),
        )
        for r in rows
    ]


@router.get("/manifest/{file_ref}", response_model=FileManifestResponse)
async def file_manifest(
    file_ref: str,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """파일의 청크 목록과 각 청크의 카피 위치를 한 번에 반환한다(소유자 한정).

    `GET /chunks/{file_ref}` + 청크마다 `GET /replicas/{chunk_id}`를 대체한다 —
    청크 수만큼 왕복이 생기던 것을 요청 1회로 줄인다.
    """
    service = ReplicationService(db)
    rows = await service.file_manifest(principal.user_id, file_ref)
    return FileManifestResponse(chunks=[
        ChunkManifestEntry(
            chunk_id=r["chunk_id"], idx=r["idx"], size=r["size"],
            hash=r.get("hash"),
            holders=[
                HolderInfo(
                    device_id=h["device_id"], source_id=h.get("source_id", ""),
                    status=h["status"], is_online=h["is_online"],
                    connection_address=h["connection_address"],
                )
                for h in r["holders"]
            ],
        )
        for r in rows
    ])


@router.post("/replicas", status_code=status.HTTP_200_OK)
async def record_replica(
    body: ReplicaRequest,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """카피 위치를 등록한다(기기+소스 단위 멱등)."""
    service = ReplicationService(db)
    ok = await service.record_replica(
        principal.user_id, body.chunk_id, body.holder_device_id,
        body.source_id,
    )
    if not ok:
        raise HTTPException(
            status_code=404, detail="chunk not owned or holder not found"
        )
    return {"status": "ok"}


@router.delete("/replicas", status_code=status.HTTP_200_OK)
async def remove_replica(
    body: ReplicaRequest,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """카피 위치 등록을 해제한다(이전 완료 후 원래 위치 정리).

    source_id를 주면 그 위치만, 빈 문자열이면 그 기기의 그 위치(source_id='')만
    지운다. 소유자 본인 청크에 대해서만 허용한다.
    """
    service = ReplicationService(db)
    ok = await service.remove_replica(
        principal.user_id, body.chunk_id, body.holder_device_id,
        body.source_id,
    )
    if not ok:
        raise HTTPException(status_code=404, detail="chunk not owned")
    return {"status": "ok"}


@router.get("/replicas/{chunk_id}", response_model=list[HolderInfo])
async def list_replicas(
    chunk_id: str,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """청크의 카피 위치 목록(기기+소스, 온라인/주소)을 반환한다(복구용)."""
    service = ReplicationService(db)
    rows = await service.list_replicas(chunk_id)
    return [
        HolderInfo(
            device_id=r["device_id"], source_id=r.get("source_id", ""),
            status=r["status"],
            is_online=r["is_online"], connection_address=r["connection_address"],
        )
        for r in rows
    ]


@router.get("/health/{chunk_id}", response_model=HealthResponse)
async def chunk_health(
    chunk_id: str,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """청크 카피 수와 위치 분포(카피 수 / 서로 다른 기기 수)."""
    service = ReplicationService(db)
    return HealthResponse(**await service.health(chunk_id))
