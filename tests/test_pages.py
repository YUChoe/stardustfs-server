"""Landing page tests."""
from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_landing_page_returns_html(client: AsyncClient):
    """GET / 는 200 HTML 응답을 반환해야 한다."""
    resp = await client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


@pytest.mark.asyncio
async def test_landing_page_content(client: AsyncClient):
    """랜딩 페이지에 주요 콘텐츠가 포함되어야 한다."""
    resp = await client.get("/")
    html = resp.text
    assert "StardustFS" in html
    assert "P2P" in html
    assert "/auth/register" in html
    assert "/auth/login" in html


@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["en", "ko"])
async def test_dashboard_renders_device_enrolment_ui(client: AsyncClient, lang: str):
    """대시보드가 디바이스 추가·등록 코드·폐기·전체 로그아웃 UI 를 렌더링한다."""
    resp = await client.get(f"/dashboard?lang={lang}")
    assert resp.status_code == 200
    html = resp.text
    for marker in (
        "add-device-form", "enrol-code-panel", "enrol-code-countdown",
        "/enrollment-code", "/revoke", "/auth/logout-all", "/auth/logout",
        "reauth_required", "metadata-status",
    ):
        assert marker in html, marker
    # 번역 문자열이 JS 에 JSON 으로 안전하게 들어간다(템플릿 변수가 남지 않는다)
    assert "{{" not in html and "{%" not in html


@pytest.mark.asyncio
async def test_login_page_posts_only_credentials(client: AsyncClient):
    """로그인 폼은 client 필드를 보내지 않는다(항상 웹 세션 토큰)."""
    html = (await client.get("/auth/login")).text
    assert "JSON.stringify({email, password})" in html
    assert "client" not in html.replace("client-side", "")
