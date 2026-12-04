"""기기 등록 코드 교환 라우터. 인증 헤더 없이 코드 자체가 자격증명이다."""
from __future__ import annotations

import aiosqlite
from fastapi import APIRouter, Depends, Request

from app.dependencies import get_db
from app.exceptions import StardustException
from app.schemas import EnrollRequest, EnrollResponse
from app.services.enroll_info import build_enroll_response
from app.services.enrollment_service import (
    EnrollmentService,
    check_enroll_rate_limit,
    record_enroll_failure,
)

router = APIRouter(tags=["enroll"])


@router.post("/enroll", response_model=EnrollResponse)
async def enroll(
    body: EnrollRequest,
    request: Request,
    db: aiosqlite.Connection = Depends(get_db),
):
    """등록 코드를 기기 토큰으로 교환한다.

    코드가 없거나 만료되었거나 이미 사용되었거나 형식이 틀리면 모두 같은 응답
    (400 invalid_code)이다. IP 당 실패는 분당 제한을 넘으면 429 rate_limited.
    `device_public_key` 는 길이만 검증하고 저장하지 않는다.
    """
    ip = request.client.host if request.client else "unknown"
    check_enroll_rate_limit(ip)

    result = await EnrollmentService(db).exchange(
        body.code, body.client_nonce, body.os, body.connection_address
    )
    if result is None:
        record_enroll_failure(ip)
        raise StardustException(400, "Invalid enrolment code", code="invalid_code")

    return await build_enroll_response(
        db,
        user_id=result["user_id"],
        device_id=result["device_id"],
        device_name=result["device_name"],
        tokens=result,
    )
