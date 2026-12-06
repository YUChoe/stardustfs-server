"""StardustFS Central Server - FastAPI application entry point."""
from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from collections.abc import AsyncGenerator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.database import init_db
from app.exceptions import StardustException
from app.routers import (
    auth, devices, enroll, pages, relay, replication, routing, shares, sync,
)


def _file_handler(formatter: logging.Formatter) -> logging.Handler | None:
    """회전 파일 핸들러. 설정에서 log_dir가 비었거나 만들 수 없으면 None.

    파일 기록에 실패해도 서버는 떠야 하므로 콘솔 로깅만으로 계속 진행한다.
    """
    import os
    from logging.handlers import RotatingFileHandler

    try:
        from app.config import get_settings
        settings = get_settings()
    except Exception:  # noqa: BLE001 — 설정 로드 실패 시 콘솔만
        return None

    log_dir = (settings.log_dir or "").strip()
    if not log_dir:
        return None
    try:
        os.makedirs(log_dir, exist_ok=True)
        handler = RotatingFileHandler(
            os.path.join(log_dir, settings.log_file),
            maxBytes=settings.log_max_bytes,
            backupCount=settings.log_backup_count,
            encoding="utf-8",
        )
    except OSError as e:
        print(f"WARNING: 로그 파일을 열 수 없습니다({e}). 콘솔에만 기록합니다.",
              file=sys.stderr)
        return None
    handler.setFormatter(formatter)
    return handler


def setup_logging() -> None:
    """로깅 포맷 설정. 시분초.ms + 레벨 + 위치 + 메시지.

    콘솔(stdout)과 회전 파일(logs/server.log)에 함께 기록한다. 파일에는 날짜까지
    남긴다 — 회전된 파일을 나중에 볼 때 시분초만으로는 언제인지 알 수 없다.
    """
    fmt = "%(asctime)s.%(msecs)03d %(levelname)s [%(filename)s:%(lineno)d] %(message)s"
    datefmt = "%H:%M:%S"
    file_datefmt = "%Y-%m-%d %H:%M:%S"

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    handlers[0].setFormatter(logging.Formatter(fmt, datefmt=datefmt))
    file_handler = _file_handler(logging.Formatter(fmt, datefmt=file_datefmt))
    if file_handler is not None:
        handlers.append(file_handler)

    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    # uvicorn 로거도 같은 핸들러를 쓴다(접근 로그까지 파일에 남는다)
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers.clear()
        for handler in handlers:
            uv_logger.addHandler(handler)
        uv_logger.propagate = False


setup_logging()


def _verify_access_token(token: str) -> tuple[str, str, str | None] | None:
    """access JWT를 검증해 (user_id, audience, device_id)를 반환한다. 실패 시 None.

    UDP 랑데부 서버용(HTTP 미들웨어 밖). DB 조회 없이 서명/만료만 본다. aud 없는
    Legacy 토큰은 audience를 알 수 없으므로 거부한다.
    """
    from app.security import decode_token

    try:
        payload = decode_token(token)
    except Exception:
        return None
    if payload.get("type") != "access":
        return None
    user_id = payload.get("sub")
    audience = payload.get("aud")
    if not user_id or audience not in ("web", "device"):
        return None
    return user_id, audience, payload.get("device_id")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """앱 시작 시 DB 초기화 + (선택) UDP 랑데부 서버 시작."""
    await init_db()

    from app.config import get_settings

    settings = get_settings()
    rendezvous = None
    if settings.rendezvous_enabled:
        from app.rendezvous import RendezvousServer

        rendezvous = RendezvousServer(
            settings.rendezvous_host,
            settings.rendezvous_port,
            _verify_access_token,
        )
        await rendezvous.start()
    try:
        yield
    finally:
        if rendezvous is not None:
            await rendezvous.stop()


app = FastAPI(title="StardustFS Central Server", lifespan=lifespan)


@app.exception_handler(StardustException)
async def stardust_exception_handler(request: Request, exc: StardustException) -> JSONResponse:
    """커스텀 예외를 JSON 응답으로 변환."""
    return JSONResponse(
        status_code=exc.status_code,
        content=exc.body(),
    )


# 라우터 등록
app.include_router(auth.router)
app.include_router(enroll.router)
app.include_router(devices.router)
app.include_router(sync.router)
app.include_router(routing.router)

app.include_router(relay.router)
app.include_router(shares.router)
app.include_router(replication.router)
app.include_router(pages.router)

# 정적 파일 마운트
app.mount("/static", StaticFiles(directory="static"), name="static")
