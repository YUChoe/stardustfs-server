"""Pytest fixtures for StardustFS Central Server tests."""
from __future__ import annotations

import os
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

# 테스트용 환경변수 설정 (import 전에 설정해야 함)
os.environ.setdefault("STARDUST_JWT_SECRET_KEY", "test-secret-key-for-testing-only")
os.environ.setdefault("STARDUST_DATABASE_URL", ":memory:")

from app.database import SCHEMA_SQL, _migrate
from app.main import app
from app.dependencies import get_db
import aiosqlite

from tests.helpers import device_headers_for, make_device, make_user, web_headers_for


@pytest_asyncio.fixture
async def db() -> AsyncGenerator[aiosqlite.Connection, None]:
    """테스트용 인메모리 DB 연결."""
    conn = await aiosqlite.connect(":memory:")
    await conn.execute("PRAGMA foreign_keys=ON")
    await conn.executescript(SCHEMA_SQL)
    # 기동과 같은 경로를 태운다 — 일부 인덱스/컬럼은 SCHEMA_SQL이 아니라
    # 마이그레이션에서 만들어지므로(기존 DB 호환) 여기서도 실행해야 한다.
    await _migrate(conn)
    await conn.commit()
    conn.row_factory = aiosqlite.Row
    try:
        yield conn
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def client(db: aiosqlite.Connection) -> AsyncGenerator[AsyncClient, None]:
    """테스트용 AsyncClient. DB 의존성을 오버라이드."""

    async def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        ac.test_db = db  # 테스트 헬퍼가 사용자·기기를 DB에 직접 만들 때 쓴다
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def auth_user_id(db: aiosqlite.Connection) -> str:
    """테스트 사용자(testuser@example.com) 생성 후 user_id 반환."""
    return await make_user(db)


@pytest_asyncio.fixture
async def auth_device_id(db: aiosqlite.Connection, auth_user_id: str) -> str:
    """테스트 사용자의 등록 완료 기기(default-device)."""
    return await make_device(db, auth_user_id)


@pytest_asyncio.fixture
async def auth_headers(
    db: aiosqlite.Connection, auth_user_id: str, auth_device_id: str
) -> dict:
    """기기(Device_Token) 인증 헤더. 대부분의 API 가 기기 토큰을 요구한다."""
    return await device_headers_for(db, auth_user_id, auth_device_id)


@pytest_asyncio.fixture
async def web_headers(db: aiosqlite.Connection, auth_user_id: str) -> dict:
    """웹 세션(Web_Session_Token, 방금 로그인) 인증 헤더."""
    return await web_headers_for(db, auth_user_id)


@pytest.fixture(autouse=True)
def _reset_process_state():
    """프로세스 메모리 상태(등록 실패 제한, 컷오버 집계)를 테스트마다 초기화한다."""
    from app.services import cutover_stats
    from app.services.enrollment_service import reset_enroll_rate_limit

    reset_enroll_rate_limit()
    cutover_stats.reset()
    yield