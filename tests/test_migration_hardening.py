"""보안 보완 스키마 마이그레이션 리허설 테스트 (tasks 1.5).

컷오버 이전 서버의 스키마(tests/fixtures/pre_cutover_schema.sql)로 파일 DB 를 만들고
init_db 를 두 번 돌려 기동·멱등·백필 결과를 확인한다. 운영 DB 에는 접속하지 않는다.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path

import pytest

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "pre_cutover_schema.sql"
V1_BLOB = bytes([0xAA]) * 76             # 헤더 없는 v1
V2_LIKE_BLOB = b"SDKB" + bytes([2, 1]) + bytes([0xBB]) * 76


@pytest.fixture
def old_db(tmp_path, monkeypatch) -> str:
    db_path = os.path.join(str(tmp_path), "pre_cutover.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(FIXTURE.read_text(encoding="utf-8"))
    conn.executescript("""
        INSERT INTO users (id, email) VALUES
            ('u-blob', 'blob@example.com'), ('u-rec', 'rec@example.com'),
            ('u-none', 'none@example.com'), ('u-key2', 'key2@example.com');
        INSERT INTO devices (id, user_id, name, os, connection_address, created_at)
            VALUES ('d1', 'u-blob', 'pc', 'linux', '1.1.1.1:1', '2025-01-02 03:04:05'),
                   ('d2', 'u-rec', 'pc', 'linux', '1.1.1.2:1', '2025-02-03 04:05:06');
        INSERT INTO refresh_tokens (user_id, token_hash, expires_at)
            VALUES ('u-blob', 'hash-1', '2099-01-01T00:00:00');
        INSERT INTO metadata_backups (user_id, encrypted_blob, version)
            VALUES ('u-blob', x'0102', 4);
        INSERT INTO metadata_records (user_id, record_id, encrypted_record, record_version)
            VALUES ('u-rec', 'r1', x'aa', 3);
        INSERT INTO metadata_version (user_id, current_version) VALUES ('u-rec', 3);
    """)
    conn.execute("INSERT INTO key_backups (user_id, encrypted_blob) VALUES (?, ?)",
                 ("u-blob", V1_BLOB))
    conn.execute("INSERT INTO key_backups (user_id, encrypted_blob) VALUES (?, ?)",
                 ("u-key2", V2_LIKE_BLOB))
    conn.commit()
    conn.close()
    monkeypatch.setenv("STARDUST_DATABASE_URL", db_path)
    return db_path


def _columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


async def test_init_db_adds_columns_tables_and_backfills(old_db):
    from app.database import init_db

    await init_db()
    conn = sqlite3.connect(old_db)
    conn.row_factory = sqlite3.Row
    try:
        # 컬럼 추가
        assert "token_version" in _columns(conn, "users")
        assert {"enrolled_at", "revoked_at"} <= _columns(conn, "devices")
        assert {"audience", "device_id", "auth_time"} <= _columns(conn, "refresh_tokens")
        assert {"version", "sha256", "format_version"} <= _columns(conn, "key_backups")
        assert "uploaded_by_device_id" in _columns(conn, "metadata_backups")
        assert {"mode", "history_floor"} <= _columns(conn, "metadata_version")
        # 신규 테이블
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"enrollment_codes", "key_backups_history",
                "metadata_records_history"} <= tables
        indexes = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"idx_enrollment_codes_user", "idx_mrh_user_version",
                "idx_mrh_user_time"} <= indexes

        # users.token_version 기본값
        assert {r["token_version"] for r in conn.execute("SELECT * FROM users")} == {0}

        # devices.enrolled_at = created_at (기존 기기는 등록 완료)
        rows = {r["id"]: r for r in conn.execute("SELECT * FROM devices")}
        assert rows["d1"]["enrolled_at"] == "2025-01-02 03:04:05"
        assert rows["d2"]["enrolled_at"] == "2025-02-03 04:05:06"
        assert rows["d1"]["revoked_at"] is None

        # 기존 refresh 는 'legacy'
        token = conn.execute("SELECT * FROM refresh_tokens").fetchone()
        assert (token["audience"], token["device_id"], token["auth_time"]) == (
            "legacy", None, None)

        # key_backups 백필: v1(76바이트) → format 1, 그 외 → format 2, sha256 채움
        keys = {r["user_id"]: r for r in conn.execute("SELECT * FROM key_backups")}
        assert keys["u-blob"]["format_version"] == 1
        assert keys["u-blob"]["sha256"] == hashlib.sha256(V1_BLOB).hexdigest()
        assert keys["u-blob"]["version"] == 1
        assert keys["u-key2"]["format_version"] == 2
        assert keys["u-key2"]["sha256"] == hashlib.sha256(V2_LIKE_BLOB).hexdigest()
        assert conn.execute("SELECT COUNT(*) FROM key_backups_history").fetchone()[0] == 0

        # metadata_version 백필
        meta = {r["user_id"]: (r["mode"], r["current_version"])
                for r in conn.execute("SELECT * FROM metadata_version")}
        assert meta["u-blob"] == ("blob", 4)      # blob 만 있던 사용자: 행 seed
        assert meta["u-rec"] == ("records", 3)    # 기존 행이 있던 사용자: records
        assert "u-none" not in meta               # 데이터 없는 사용자는 행 없음
    finally:
        conn.close()


async def test_init_db_is_idempotent_and_does_not_rewrite_backfill(old_db):
    from app.database import init_db

    await init_db()
    conn = sqlite3.connect(old_db)
    # 기동 이후 생긴 상태: 등록 대기 기기와 새 key 이력
    conn.execute("INSERT INTO devices (id, user_id, name, os, connection_address) "
                 "VALUES ('pending', 'u-blob', 'new', '', '')")
    conn.execute("UPDATE metadata_version SET history_floor = 2 WHERE user_id = 'u-rec'")
    conn.commit()
    snapshot = {
        "devices": conn.execute("SELECT id, enrolled_at FROM devices ORDER BY id").fetchall(),
        "keys": conn.execute("SELECT user_id, sha256, format_version FROM key_backups "
                             "ORDER BY user_id").fetchall(),
        "meta": conn.execute("SELECT * FROM metadata_version ORDER BY user_id").fetchall(),
        "tokens": conn.execute("SELECT token_hash, audience FROM refresh_tokens").fetchall(),
    }
    conn.close()

    await init_db()
    await init_db()

    conn = sqlite3.connect(old_db)
    try:
        assert conn.execute("SELECT id, enrolled_at FROM devices ORDER BY id").fetchall() \
            == snapshot["devices"]
        assert dict(conn.execute("SELECT id, enrolled_at FROM devices")) \
            .get("pending") is None  # 대기 기기가 등록 완료로 바뀌지 않는다
        assert conn.execute("SELECT user_id, sha256, format_version FROM key_backups "
                            "ORDER BY user_id").fetchall() == snapshot["keys"]
        assert conn.execute("SELECT * FROM metadata_version ORDER BY user_id").fetchall() \
            == snapshot["meta"]
        assert conn.execute("SELECT token_hash, audience FROM refresh_tokens").fetchall() \
            == snapshot["tokens"]
    finally:
        conn.close()


async def test_blob_user_is_not_flipped_to_records_on_rerun(old_db):
    """blob 사용자에게 metadata_version 행이 생긴 뒤에도 재기동이 모드를 바꾸지 않는다."""
    from app.database import init_db

    await init_db()
    await init_db()
    conn = sqlite3.connect(old_db)
    try:
        mode = conn.execute(
            "SELECT mode FROM metadata_version WHERE user_id = 'u-blob'").fetchone()[0]
        assert mode == "blob"
    finally:
        conn.close()


async def test_migrated_db_serves_records_and_blob_semantics(old_db):
    """마이그레이션한 DB 에서 blob 사용자는 records 404, records 사용자는 blob 409."""
    from app.database import init_db
    from app.services.sync_service import SyncService
    from app.exceptions import StardustException
    import aiosqlite

    await init_db()
    async with aiosqlite.connect(old_db) as db:
        db.row_factory = aiosqlite.Row
        service = SyncService(db)
        assert await service.get_current_version("u-blob") == 4
        assert await service.records_supported("u-blob") is False
        assert await service.records_supported("u-rec") is True
        assert await service.records_supported("u-none") is True
        with pytest.raises(StardustException) as info:
            await service.upload_metadata("u-rec", b"x", 3)
        assert info.value.code == "mode_mismatch"
        assert await service.upload_metadata("u-blob", b"x", 4) == 5
