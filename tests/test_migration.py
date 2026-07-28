"""기존 DB에 대한 기동 마이그레이션 회귀 테스트.

conftest는 :memory: DB에 SCHEMA_SQL을 직접 실행하므로 init_db 경로를 타지 않는다.
운영 DB는 구 스키마를 갖고 기동하므로 여기서는 파일 DB로 init_db를 실제로 돌린다.
"""
from __future__ import annotations

import os
import sqlite3

import pytest

pytestmark = pytest.mark.asyncio


# 구 스키마: replicas에 source_id가 없고 UNIQUE(chunk_id, holder_device_id)가
# 인라인 제약으로 들어 있다(chunk-copy-policy 이전).
OLD_SCHEMA = """
CREATE TABLE users (
    id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE,
    password_hash TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE devices (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL, os TEXT NOT NULL, connection_address TEXT NOT NULL,
    last_heartbeat TEXT NOT NULL DEFAULT (datetime('now')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE chunks (
    chunk_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    file_ref TEXT NOT NULL, idx INTEGER NOT NULL, size INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE replicas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chunk_id TEXT NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE,
    holder_device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'active',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(chunk_id, holder_device_id)
);
CREATE INDEX idx_replicas_chunk ON replicas(chunk_id);
CREATE INDEX idx_replicas_holder ON replicas(holder_device_id);
CREATE TABLE hosting (
    device_id TEXT PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    provided_bytes INTEGER NOT NULL DEFAULT 0,
    hosted_bytes INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

SEED = """
INSERT INTO users (id, email) VALUES ('u1', 'a@b.c');
INSERT INTO devices (id, user_id, name, os, connection_address)
    VALUES ('d1', 'u1', 'dev1', 'linux', '1.2.3.4:9090');
INSERT INTO devices (id, user_id, name, os, connection_address)
    VALUES ('d2', 'u1', 'dev2', 'linux', '1.2.3.5:9090');
INSERT INTO chunks (chunk_id, owner_user_id, file_ref, idx, size)
    VALUES ('c1', 'u1', 'f1', 0, 1024);
INSERT INTO replicas (chunk_id, holder_device_id, status)
    VALUES ('c1', 'd1', 'active');
INSERT INTO replicas (chunk_id, holder_device_id, status)
    VALUES ('c1', 'd2', 'active');
INSERT INTO hosting (device_id, provided_bytes, hosted_bytes)
    VALUES ('d1', 999, 1024);
"""


@pytest.fixture
def old_db(tmp_path, monkeypatch) -> str:
    """구 스키마 + 데이터가 들어 있는 파일 DB를 만들고 설정을 그쪽으로 돌린다."""
    db_path = os.path.join(str(tmp_path), "old.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(OLD_SCHEMA)
    conn.executescript(SEED)
    conn.commit()
    conn.close()
    monkeypatch.setenv("STARDUST_DATABASE_URL", db_path)
    return db_path


async def test_init_db_migrates_legacy_replicas(old_db):
    """source_id가 없는 replicas를 가진 DB에서도 기동이 성공한다.

    SCHEMA_SQL에서 위치 UNIQUE 인덱스를 만들면 이 시점에 컬럼이 없어
    'no such column: source_id'로 기동이 실패한다(운영 장애 재현).
    """
    from app.database import init_db

    await init_db()

    conn = sqlite3.connect(old_db)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(replicas)")]
        assert "source_id" in cols

        rows = conn.execute(
            "SELECT chunk_id, holder_device_id, source_id FROM replicas "
            "ORDER BY id"
        ).fetchall()
        assert rows == [("c1", "d1", ""), ("c1", "d2", "")], "기존 카피가 유실됨"

        indexes = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='index' AND tbl_name='replicas'"
            )
        }
        assert "idx_replicas_location" in indexes
    finally:
        conn.close()


async def test_migrated_schema_allows_multiple_sources_per_device(old_db):
    """이관 후 같은 기기의 다른 소스를 별개 위치로 담을 수 있다."""
    from app.database import init_db

    await init_db()

    conn = sqlite3.connect(old_db)
    try:
        conn.execute(
            "INSERT INTO replicas (chunk_id, holder_device_id, source_id) "
            "VALUES ('c1', 'd1', 's2')"
        )
        conn.commit()

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO replicas (chunk_id, holder_device_id, source_id) "
                "VALUES ('c1', 'd1', 's2')"
            )
    finally:
        conn.close()


async def test_init_db_is_idempotent(old_db):
    """두 번째 기동에서도 마이그레이션이 실패하지 않는다."""
    from app.database import init_db

    await init_db()
    await init_db()

    conn = sqlite3.connect(old_db)
    try:
        count = conn.execute("SELECT COUNT(*) FROM replicas").fetchone()[0]
        assert count == 2
    finally:
        conn.close()
