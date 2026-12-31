"""Device management router."""
from __future__ import annotations

from fastapi import APIRouter, Depends, status

import aiosqlite

from app.dependencies import (
    Principal,
    get_db,
    require,
    require_own_device,
    require_recent_login,
)
from app.schemas import (
    DeviceCodeResponse,
    DeviceCreateRequest,
    DeviceInventoryResponse,
    DeviceResponse,
    DeviceSourceEntry,
    DeviceSourcesReport,
    DeviceWithSources,
    EnrollmentCodeStatusResponse,
    HeartbeatRequest,
)
from app.services.device_service import DeviceService
from app.services.enrollment_service import EnrollmentService

router = APIRouter(prefix="/devices", tags=["devices"])


@router.get("", response_model=list[DeviceResponse])
async def list_devices(
    principal: Principal = Depends(require("web", "device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """내 디바이스 목록 조회(등록 대기·폐기 포함, status 로 구분)."""
    service = DeviceService(db)
    devices = await service.list_devices(principal.user_id)
    return devices


@router.post(
    "", response_model=DeviceCodeResponse, status_code=status.HTTP_201_CREATED
)
async def create_device(
    body: DeviceCreateRequest,
    principal: Principal = Depends(require("web")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """웹에서 등록 대기 디바이스를 만들고 등록 코드를 발급한다.

    웹 세션 전용이며 실제 로그인이 최근이어야 한다(401 reauth_required).
    활성 코드가 상한이면 429 too_many_codes.
    """
    require_recent_login(principal)
    return await EnrollmentService(db).create_device_with_code(
        principal.user_id, body.name
    )


@router.post("/{device_id}/enrollment-code", response_model=DeviceCodeResponse)
async def issue_enrollment_code(
    device_id: str,
    principal: Principal = Depends(require("web")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """기존 device_id 에 묶인 재등록 코드를 발급한다(재설치, 폐기 후 복구)."""
    require_recent_login(principal)
    await DeviceService(db).get_owned_device(principal.user_id, device_id)
    return await EnrollmentService(db).issue_code_for_device(
        principal.user_id, device_id
    )


@router.get(
    "/{device_id}/enrollment-code", response_model=EnrollmentCodeStatusResponse
)
async def enrollment_code_status(
    device_id: str,
    principal: Principal = Depends(require("web")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """본인 기기의 최근 등록 코드 상태(등록 코드 화면의 자동 갱신용)."""
    await DeviceService(db).get_owned_device(principal.user_id, device_id)
    return {"status": await EnrollmentService(db).code_status(device_id)}


@router.post("/{device_id}/revoke")
async def revoke_device(
    device_id: str,
    principal: Principal = Depends(require("web")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """디바이스를 폐기한다. 비상 조치이므로 step-up 을 요구하지 않는다."""
    await DeviceService(db).revoke_device(principal.user_id, device_id)
    return {"status": "ok"}


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device(
    device_id: str,
    principal: Principal = Depends(require("web")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """디바이스 제거."""
    service = DeviceService(db)
    await service.delete_device(principal.user_id, device_id)
    return None


@router.get("/sources", response_model=list[DeviceSourceEntry])
async def list_device_sources(
    principal: Principal = Depends(require("web", "device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """내 모든 디바이스의 소스 인벤토리 조회(리모트 스토리지 목록용)."""
    service = DeviceService(db)
    return await service.list_all_sources(principal.user_id)


@router.get("/inventory", response_model=DeviceInventoryResponse)
async def device_inventory(
    principal: Principal = Depends(require("web", "device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """내 디바이스 목록 + 각 디바이스의 소스 인벤토리를 한 번에 반환한다.

    `GET /devices`와 `GET /devices/sources`를 대체한다 — 화면 하나를 그리는 데
    왕복이 두 번 생기던 것을 1회로 줄인다(GUI가 주기 폴링하므로 그만큼 반복된다).
    등록 대기·폐기 기기는 뺀다.
    """
    service = DeviceService(db)
    rows = await service.list_devices_with_sources(principal.user_id)
    return DeviceInventoryResponse(
        devices=[DeviceWithSources(**row) for row in rows]
    )


@router.put("/{device_id}/sources")
async def report_device_sources(
    device_id: str,
    body: DeviceSourcesReport,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """디바이스 소스 인벤토리 신고(전량 교체). 본인 기기만."""
    require_own_device(principal, device_id)
    service = DeviceService(db)
    await service.replace_sources(
        principal.user_id, device_id, [s.model_dump() for s in body.sources]
    )
    return {"status": "ok"}


@router.put("/{device_id}/heartbeat")
async def heartbeat(
    device_id: str,
    body: HeartbeatRequest,
    principal: Principal = Depends(require("device")),
    db: aiosqlite.Connection = Depends(get_db),
):
    """Heartbeat 갱신. 본인 기기만."""
    require_own_device(principal, device_id)
    service = DeviceService(db)
    await service.heartbeat(principal.user_id, device_id, body.connection_address)
    return {"status": "ok"}
