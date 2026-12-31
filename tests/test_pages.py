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


DOWNLOAD_URL = (
    "https://github.com/YUChoe/stardustfs/releases/latest/download/StardustFS.exe"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/", "/dashboard"])
@pytest.mark.parametrize("lang,label", [("en", "Download for Windows"),
                                        ("ko", "Windows용 다운로드")])
async def test_download_guide(client: AsyncClient, path: str, lang: str, label: str):
    """랜딩과 대시보드에 다운로드 링크, 3단계 안내, SmartScreen 안내가 있다."""
    html = (await client.get(f"{path}?lang={lang}")).text
    assert f'href="{DOWNLOAD_URL}"' in html
    assert label in html
    assert html.split("download-steps")[1].split("</ol>")[0].count("<li>") == 3
    assert "SmartScreen" in html


@pytest.mark.asyncio
async def test_landing_links_to_client_repository(client: AsyncClient):
    html = (await client.get("/")).text
    assert 'href="https://github.com/YUChoe/stardustfs"' in html
    assert "stardustfs-server" not in html


@pytest.mark.asyncio
async def test_dashboard_minutes_follow_settings(client: AsyncClient, monkeypatch):
    """안내 문구의 분 값은 정책 설정을 따른다."""
    monkeypatch.setenv("STARDUST_ENROLLMENT_CODE_TTL_SECONDS", "420")
    monkeypatch.setenv("STARDUST_WEB_STEPUP_MAX_AGE_SECONDS", "180")
    html = (await client.get("/dashboard?lang=ko")).text
    assert "7분 동안 한 번만" in html
    assert "로그인한 지 3분이" in html


@pytest.mark.asyncio
async def test_dashboard_serialises_token_refresh_across_tabs(client: AsyncClient):
    """토큰 갱신은 탭 간 잠금을 거치고, 잠금이 없으면 자동 확인이 갱신하지 않는다."""
    html = (await client.get("/dashboard")).text
    assert "navigator.locks.request('stardustfs-token-refresh'" in html
    assert "'/enrollment-code', {}, CAN_LOCK)" in html
    assert html.count("rotateToken()") == 2  # 정의와 refreshOnce 의 호출 하나뿐


@pytest.mark.asyncio
async def test_register_page_logs_in_only_after_success(client: AsyncClient):
    """가입이 성공한 분기에서만 로그인 API 를 부른다(409 는 오류만 표시)."""
    html = (await client.get("/auth/register")).text
    success, failure = html.split("if (resp.ok) {")[2].split("} else {")
    assert "loginAfterRegister(email, password)" in success
    assert "loginAfterRegister" not in failure
    assert html.count("loginAfterRegister(") == 2  # 정의와 호출 하나
