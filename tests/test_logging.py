"""파일 로깅 설정 테스트.

서버가 죽은 뒤에도 원인을 봐야 하므로 콘솔과 함께 파일에도 남긴다. 파일을 열 수
없는 환경(권한/읽기 전용)에서도 서버는 떠야 한다.
"""
from __future__ import annotations

import logging
import os

from app.main import _file_handler, setup_logging


def _formatter() -> logging.Formatter:
    return logging.Formatter("%(message)s")


def test_file_handler_creates_directory(tmp_path, monkeypatch):
    """설정한 디렉토리가 없으면 만들고 회전 핸들러를 돌려준다."""
    log_dir = os.path.join(str(tmp_path), "logs")
    monkeypatch.setenv("STARDUST_LOG_DIR", log_dir)
    monkeypatch.setenv("STARDUST_LOG_FILE", "server.log")

    handler = _file_handler(_formatter())
    assert handler is not None
    try:
        assert os.path.isdir(log_dir)
        handler.emit(logging.LogRecord(
            "t", logging.INFO, __file__, 1, "기록 확인", None, None
        ))
        handler.flush()
        with open(os.path.join(log_dir, "server.log"), encoding="utf-8") as f:
            assert "기록 확인" in f.read()
    finally:
        handler.close()


def test_file_handler_disabled_when_dir_blank(monkeypatch):
    """log_dir가 비면 파일 기록을 끈다(stdout만 쓰는 컨테이너 배포)."""
    monkeypatch.setenv("STARDUST_LOG_DIR", "")
    assert _file_handler(_formatter()) is None


def test_file_handler_survives_unwritable_path(tmp_path, monkeypatch):
    """디렉토리를 만들 수 없으면 None을 돌려주고 서버는 콘솔로 계속 간다."""
    blocker = os.path.join(str(tmp_path), "blocked")
    with open(blocker, "w", encoding="utf-8") as f:  # 파일이 있으니 mkdir 실패
        f.write("x")
    monkeypatch.setenv("STARDUST_LOG_DIR", os.path.join(blocker, "logs"))
    assert _file_handler(_formatter()) is None


def test_setup_logging_attaches_file_handler_to_uvicorn(tmp_path, monkeypatch):
    """접근 로그(uvicorn.access)도 파일에 남는다."""
    from logging.handlers import RotatingFileHandler

    log_dir = os.path.join(str(tmp_path), "logs")
    monkeypatch.setenv("STARDUST_LOG_DIR", log_dir)
    try:
        setup_logging()
        access = logging.getLogger("uvicorn.access")
        assert any(
            isinstance(h, RotatingFileHandler) for h in access.handlers
        ), "접근 로그가 파일 핸들러를 갖지 않음"
        assert access.propagate is False  # 중복 기록 방지
        logging.getLogger(__name__).info("파일 기록 경로 확인")
        for handler in logging.getLogger().handlers:
            handler.flush()
        with open(os.path.join(log_dir, "server.log"), encoding="utf-8") as f:
            assert "파일 기록 경로 확인" in f.read()
    finally:
        # 다른 테스트가 tmp_path의 파일을 붙들지 않게 되돌린다
        monkeypatch.delenv("STARDUST_LOG_DIR", raising=False)
        for handler in list(logging.getLogger().handlers):
            handler.close()
        for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
            logging.getLogger(name).handlers.clear()
        setup_logging()
