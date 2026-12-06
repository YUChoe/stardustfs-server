"""scripts/rehearse_migration.py(컷오버 리허설 점검 스크립트) 테스트.

운영 DB 에는 접속하지 않고, 구 스키마로 만든 합성 DB 사본으로 점검 로직을 검증한다.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "pre_cutover_schema.sql"


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "rehearse_migration", ROOT / "scripts" / "rehearse_migration.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass 가 모듈 이름으로 조회한다
    spec.loader.exec_module(module)
    return module


def _make_pre_cutover_db(path: str) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(FIXTURE.read_text(encoding="utf-8"))
    conn.executescript("""
        INSERT INTO users (id, email) VALUES ('ub', 'b@x.io'), ('ur', 'r@x.io');
        INSERT INTO devices (id, user_id, name, os, connection_address)
            VALUES ('d1', 'ub', 'pc', 'linux', '1.1.1.1:1'),
                   ('d2', 'ur', 'pc', 'linux', '1.1.1.2:1');
        INSERT INTO refresh_tokens (user_id, token_hash, expires_at)
            VALUES ('ub', 'h1', '2099-01-01T00:00:00');
        INSERT INTO metadata_backups (user_id, encrypted_blob, version)
            VALUES ('ub', x'01', 2), ('ub', x'02', 3);
        INSERT INTO metadata_records (user_id, record_id, encrypted_record, record_version)
            VALUES ('ur', 'r1', x'aa', 5);
        INSERT INTO metadata_version (user_id, current_version) VALUES ('ur', 5);
    """)
    conn.execute("INSERT INTO key_backups (user_id, encrypted_blob) VALUES ('ub', ?)",
                 (bytes([7]) * 76,))
    conn.commit()
    conn.close()


async def test_rehearsal_passes_and_leaves_source_untouched(tmp_path):
    db_path = os.path.join(str(tmp_path), "prod-copy.db")
    _make_pre_cutover_db(db_path)
    digest = hashlib.sha256(Path(db_path).read_bytes()).hexdigest()
    before_url = os.environ.get("STARDUST_DATABASE_URL")

    checks = await _load_script().rehearse(db_path)

    failed = [c for c in checks if not c.ok]
    assert not failed, [(c.name, c.detail) for c in failed]
    assert len(checks) >= 15
    # 원본은 바이트 단위로 그대로고, 환경 설정도 원복된다
    assert hashlib.sha256(Path(db_path).read_bytes()).hexdigest() == digest
    assert os.environ.get("STARDUST_DATABASE_URL") == before_url
    conn = sqlite3.connect(db_path)
    try:
        assert "token_version" not in {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    finally:
        conn.close()


async def test_rehearsal_detects_a_missing_backfill(tmp_path, monkeypatch):
    """enrolled_at 백필이 빠진 마이그레이션이면 점검이 해당 항목을 실패로 보고한다."""
    db_path = os.path.join(str(tmp_path), "prod-copy.db")
    _make_pre_cutover_db(db_path)
    import app.database as database

    original = database._migrate_security_hardening

    async def without_backfill(db):
        await original(db)
        await db.execute("UPDATE devices SET enrolled_at = NULL")

    monkeypatch.setattr(database, "_migrate_security_hardening", without_backfill)
    checks = await _load_script().rehearse(db_path)
    failed = {c.name for c in checks if not c.ok}
    assert "devices.enrolled_at backfilled" in failed

async def test_rehearsal_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        await _load_script().rehearse(os.path.join(str(tmp_path), "nope.db"))