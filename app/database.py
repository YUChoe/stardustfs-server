"""Database connection management and schema initialisation."""
from __future__ import annotations

import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import aiosqlite

from app.config import get_settings

logger = logging.getLogger(__name__)

SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT,
    oauth_provider TEXT,
    oauth_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- 전체 로그아웃이 올린다. access 토큰의 tv 클레임과 다르면 401.
    token_version INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY DEFAULT (lower(hex(randomblob(16)))),
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    os TEXT NOT NULL,
    connection_address TEXT NOT NULL,
    last_heartbeat TEXT NOT NULL DEFAULT (datetime('now')),
    is_online INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    -- NULL = 등록 대기(코드 교환 전). 대기·폐기 기기는 placement/routing/소스 목록에서 뺀다.
    enrolled_at TEXT,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_devices_user_id ON devices(user_id);

CREATE TABLE IF NOT EXISTS metadata_backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    encrypted_blob BLOB NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    uploaded_at TEXT NOT NULL DEFAULT (datetime('now')),
    uploaded_by_device_id TEXT  -- FK 없음: 기기를 지워도 이력은 남는다
);

CREATE INDEX IF NOT EXISTS idx_metadata_backups_user_id ON metadata_backups(user_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_metadata_backups_user_version
    ON metadata_backups(user_id, version);

-- 파셜/증분 메타데이터 동기화: 레코드 단위 암호문 저장 (zero-knowledge: record_id는
-- 경로의 HMAC hex, encrypted_record는 패딩+AES-GCM 암호문. 평문은 저장하지 않음).
CREATE TABLE IF NOT EXISTS metadata_records (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    record_id TEXT NOT NULL,
    encrypted_record BLOB NOT NULL,
    record_version INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, record_id)
);

CREATE INDEX IF NOT EXISTS idx_metadata_records_version
    ON metadata_records(user_id, record_version);

-- 파셜 동기화용 user별 글로벌 version 카운터 (metadata_backups.version과 동일 의미).
CREATE TABLE IF NOT EXISTS metadata_version (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    current_version INTEGER NOT NULL DEFAULT 0,
    -- 'none' | 'blob' | 'records'. 첫 쓰기로 정해지고 바뀌지 않는다.
    mode TEXT NOT NULL DEFAULT 'none',
    -- 레코드 이력을 정리한 최대 superseded_by_version. 이보다 작은 V의 스냅샷은 410.
    history_floor INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS key_backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    encrypted_blob BLOB NOT NULL,
    uploaded_at TEXT NOT NULL DEFAULT (datetime('now')),
    version INTEGER NOT NULL DEFAULT 1,
    sha256 TEXT,
    format_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS key_backups_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    encrypted_blob BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    format_version INTEGER NOT NULL DEFAULT 1,
    uploaded_at TEXT NOT NULL,
    replaced_at TEXT NOT NULL DEFAULT (datetime('now')),
    replaced_by_device_id TEXT,
    UNIQUE (user_id, version)
);

CREATE TABLE IF NOT EXISTS refresh_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    is_revoked INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    -- 'web' | 'device' | 'legacy'(컷오버 이전 발급분, 기본값)
    audience TEXT NOT NULL DEFAULT 'legacy',
    device_id TEXT REFERENCES devices(id) ON DELETE CASCADE,
    auth_time TEXT
);

CREATE INDEX IF NOT EXISTS idx_refresh_tokens_user_id ON refresh_tokens(user_id);
CREATE INDEX IF NOT EXISTS idx_refresh_tokens_token_hash ON refresh_tokens(token_hash);

CREATE TABLE IF NOT EXISTS shares (
    token TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device_id TEXT NOT NULL,
    physical_path TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_shares_owner ON shares(owner_user_id);

-- 리플리케이션(암호화 패리티 백업): 위치 레지스트리 + 상호 보관 회계 (zero-knowledge:
-- 청크 내용/키는 저장하지 않고 위치/크기/회계 메타데이터만 보관)
CREATE TABLE IF NOT EXISTS hosting (
    device_id TEXT PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    -- hosted_bytes: 실제 보관 중인 타 사용자 청크 바이트. 카피 등록/해제로 증감하고
    -- 보관 기기의 사용량 보고로 실측에 맞춘다.
    hosted_bytes INTEGER NOT NULL DEFAULT 0,
    -- quota_bytes: 서버가 정하는 이 기기의 호스팅 상한.
    -- NULL = 미지정(서버 기본 할당량 적용), 0 = 호스팅 금지.
    quota_bytes INTEGER,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    file_ref TEXT NOT NULL,
    idx INTEGER NOT NULL,
    size INTEGER NOT NULL,
    -- 청크 암호문 내용 해시(SHA-256 hex). 소유자 클라이언트가 복구/재복제 시 검증해
    -- 손상된 홀더를 배제한다. 서버는 불투명 문자열로만 다룬다(기존 행은 NULL).
    hash TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_chunks_owner ON chunks(owner_user_id);
CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(owner_user_id, file_ref);

-- 카피 위치 레지스트리. 한 청크의 카피는 (holder_device_id, source_id) 단위로 센다.
-- 같은 기기의 서로 다른 소스에 놓인 카피를 구분해야 하므로 UNIQUE에 source_id가 든다
-- (source_id=''는 소스를 알리지 않는 구버전 홀더).
CREATE TABLE IF NOT EXISTS replicas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chunk_id TEXT NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE,
    holder_device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_replicas_chunk ON replicas(chunk_id);
CREATE INDEX IF NOT EXISTS idx_replicas_holder ON replicas(holder_device_id);
-- idx_replicas_location(chunk_id, holder_device_id, source_id)은 여기서 만들지
-- 않는다. 기존 DB의 replicas에는 아직 source_id가 없어 이 스크립트 단계에서
-- 인덱스를 만들면 "no such column: source_id"로 기동이 실패한다. 컬럼을 채우는
-- _migrate_replicas_location이 이관 후 생성한다.

-- 디바이스 소스 레지스트리: 각 디바이스가 자신의 로컬 소스 인벤토리를 신고한다
-- (zero-knowledge: 식별자/타입/용량/사용 바이트만, 물리 경로·파일명은 저장하지 않음).
CREATE TABLE IF NOT EXISTS device_sources (
    device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL,
    type TEXT NOT NULL,
    capacity_bytes INTEGER NOT NULL DEFAULT 0,
    used_bytes INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'ready',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (device_id, source_id)
);

CREATE INDEX IF NOT EXISTS idx_device_sources_device ON device_sources(device_id);

-- 기기 등록 코드. 원문은 저장하지 않고 HMAC만 둔다.
CREATE TABLE IF NOT EXISTS enrollment_codes (
    code_hmac TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    used_at TEXT,
    client_nonce TEXT
);

CREATE INDEX IF NOT EXISTS idx_enrollment_codes_user ON enrollment_codes(user_id);

-- 레코드 모드 이력: 업서트·purge 직전 행을 보존한다. 한 행은
-- [record_version, superseded_by_version) 구간에서 유효했다.
CREATE TABLE IF NOT EXISTS metadata_records_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    record_id TEXT NOT NULL,
    encrypted_record BLOB NOT NULL,
    record_version INTEGER NOT NULL,
    superseded_by_version INTEGER NOT NULL,
    purged INTEGER NOT NULL DEFAULT 0,
    superseded_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_mrh_user_version
    ON metadata_records_history(user_id, superseded_by_version);
CREATE INDEX IF NOT EXISTS idx_mrh_user_time
    ON metadata_records_history(user_id, superseded_at);
"""


async def init_db() -> None:
    """데이터베이스 스키마를 초기화한다. 테이블이 없으면 생성한다."""
    settings = get_settings()
    db_path = settings.database_url

    # DB 파일이 위치할 디렉토리 생성
    db_dir = os.path.dirname(db_path)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA foreign_keys=ON")
        await db.executescript(SCHEMA_SQL)
        await _migrate(db)
        await db.commit()

    logger.info(f"Database initialised at {db_path}")


async def _migrate(db: aiosqlite.Connection) -> None:
    """기존 DB에 대한 멱등 마이그레이션(ADD COLUMN 등). CREATE TABLE IF NOT EXISTS는
    기존 테이블에 컬럼을 추가하지 못하므로 여기서 보강한다."""
    # device_sources.state: 소스 단위 상태(ready|initializing). 기존 행은 'ready'.
    cursor = await db.execute("PRAGMA table_info(device_sources)")
    cols = {row[1] for row in await cursor.fetchall()}
    if "state" not in cols:
        await db.execute(
            "ALTER TABLE device_sources ADD COLUMN state TEXT NOT NULL "
            "DEFAULT 'ready'"
        )
        logger.info("Migration: added device_sources.state")

    # chunks.hash: 청크 암호문 내용 해시(SHA-256 hex). 기존 행은 NULL로 남고,
    # 다음 복제 때 소유자 클라이언트가 채운다(강제 백필 없음).
    cursor = await db.execute("PRAGMA table_info(chunks)")
    cols = {row[1] for row in await cursor.fetchall()}
    if "hash" not in cols:
        await db.execute("ALTER TABLE chunks ADD COLUMN hash TEXT")
        logger.info("Migration: added chunks.hash")

    # hosting.quota_bytes: 서버가 정하는 기기별 호스팅 상한(프로비저닝).
    # NULL=미지정(기본 할당량), 0=호스팅 금지. 제공 용량 비율 예약 방식을 대체한다.
    cursor = await db.execute("PRAGMA table_info(hosting)")
    cols = {row[1] for row in await cursor.fetchall()}
    if "quota_bytes" not in cols:
        await db.execute("ALTER TABLE hosting ADD COLUMN quota_bytes INTEGER")
        logger.info("Migration: added hosting.quota_bytes")

    # provided_bytes: 클라이언트 신고값이던 폐기 컬럼. 상한은 서버가 정하고
    # 클라이언트는 사용량만 보고하므로 더 이상 읽지 않는다. DROP COLUMN을 지원하지
    # 않는 SQLite에서는 컬럼을 남겨 둔다(읽지 않으므로 무해하다).
    cursor = await db.execute("PRAGMA table_info(hosting)")
    cols = {row[1] for row in await cursor.fetchall()}
    if "provided_bytes" in cols:
        try:
            await db.execute("ALTER TABLE hosting DROP COLUMN provided_bytes")
            logger.info("Migration: dropped hosting.provided_bytes")
        except Exception as e:  # noqa: BLE001 — 구버전 SQLite는 그대로 둔다
            logger.info(
                "Migration: hosting.provided_bytes 제거 생략(미사용 컬럼): %s", e
            )

    await _migrate_replicas_location(db)
    await _migrate_security_hardening(db)


async def _table_columns(db: aiosqlite.Connection, table: str) -> set[str]:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return {row[1] for row in await cursor.fetchall()}


async def _add_column(
    db: aiosqlite.Connection, table: str, column: str, ddl: str
) -> bool:
    """컬럼이 없을 때만 추가한다. 새로 추가했으면 True."""
    if column in await _table_columns(db, table):
        return False
    await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    logger.info("Migration: added %s.%s", table, column)
    return True


async def _migrate_security_hardening(db: aiosqlite.Connection) -> None:
    """보안 보완 스키마(추가 전용)와 백필. 모든 단계는 멱등이다."""
    import hashlib

    await _add_column(db, "users", "token_version", "INTEGER NOT NULL DEFAULT 0")

    # 기존 기기는 등록 완료로 본다. NULL이 '등록 대기'를 뜻하므로 컬럼을 새로 추가한
    # 실행에서만 백필한다(이후 실행이 대기 기기를 등록 완료로 바꾸면 안 된다).
    if await _add_column(db, "devices", "enrolled_at", "TEXT"):
        await db.execute("UPDATE devices SET enrolled_at = created_at")
    await _add_column(db, "devices", "revoked_at", "TEXT")

    await _add_column(
        db, "refresh_tokens", "audience", "TEXT NOT NULL DEFAULT 'legacy'"
    )
    await _add_column(
        db, "refresh_tokens", "device_id",
        "TEXT REFERENCES devices(id) ON DELETE CASCADE",
    )
    await _add_column(db, "refresh_tokens", "auth_time", "TEXT")

    await _add_column(db, "key_backups", "version", "INTEGER NOT NULL DEFAULT 1")
    await _add_column(db, "key_backups", "sha256", "TEXT")
    await _add_column(
        db, "key_backups", "format_version", "INTEGER NOT NULL DEFAULT 1"
    )
    await _add_column(db, "metadata_backups", "uploaded_by_device_id", "TEXT")
    await _add_column(
        db, "metadata_version", "mode", "TEXT NOT NULL DEFAULT 'none'"
    )
    await _add_column(
        db, "metadata_version", "history_floor", "INTEGER NOT NULL DEFAULT 0"
    )

    # key_backups 백필: SQLite에는 sha256 함수가 없어 파이썬으로 채운다.
    # 형식은 길이로 판정한다(헤더 없는 v1은 정확히 76바이트).
    cursor = await db.execute(
        "SELECT id, encrypted_blob FROM key_backups WHERE sha256 IS NULL"
    )
    for row in await cursor.fetchall():
        blob = bytes(row[1])
        await db.execute(
            "UPDATE key_backups SET sha256 = ?, format_version = ? WHERE id = ?",
            (hashlib.sha256(blob).hexdigest(), 1 if len(blob) == 76 else 2, row[0]),
        )

    # 메타데이터 모드 백필. 기존에 metadata_version 행이 있던 사용자는 records
    # 모드였다(행은 레코드 업로드가 만들었다). 행 없이 blob만 있던 사용자는 blob.
    # 두 문장 모두 mode='none' 행/행 없는 사용자만 건드리므로 반복 실행해도 같다.
    await db.execute(
        "UPDATE metadata_version SET mode = 'records' "
        "WHERE mode = 'none' AND (current_version > 0 OR EXISTS ("
        "SELECT 1 FROM metadata_records r "
        "WHERE r.user_id = metadata_version.user_id))"
    )
    await db.execute(
        "INSERT INTO metadata_version (user_id, current_version, mode) "
        "SELECT user_id, MAX(version), 'blob' FROM metadata_backups "
        "WHERE user_id NOT IN (SELECT user_id FROM metadata_version) "
        "GROUP BY user_id"
    )


async def _migrate_replicas_location(db: aiosqlite.Connection) -> None:
    """replicas를 카피 위치(기기+소스) 단위로 확장한다.

    기존 테이블은 `UNIQUE(chunk_id, holder_device_id)`를 인라인 제약으로 갖고 있어
    ALTER로는 제거할 수 없다. 테이블을 새로 만들어 기존 행을 source_id=''로 옮기고
    교체한다(기존 카피는 위치 1개로 이관된다).

    위치 UNIQUE 인덱스는 SCHEMA_SQL이 아니라 여기서 만든다 — 스키마 스크립트는
    source_id가 없는 기존 replicas에도 실행되기 때문이다.
    """
    cursor = await db.execute("PRAGMA table_info(replicas)")
    cols = {row[1] for row in await cursor.fetchall()}
    if not cols:
        return  # 테이블 미생성
    if "source_id" in cols:
        # 신규 생성이거나 이미 이관된 DB — 인덱스만 보장한다.
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_replicas_location "
            "ON replicas(chunk_id, holder_device_id, source_id)"
        )
        return

    await db.execute("PRAGMA foreign_keys=OFF")
    try:
        await db.execute("""
            CREATE TABLE replicas_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chunk_id TEXT NOT NULL
                    REFERENCES chunks(chunk_id) ON DELETE CASCADE,
                holder_device_id TEXT NOT NULL
                    REFERENCES devices(id) ON DELETE CASCADE,
                source_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        await db.execute(
            "INSERT INTO replicas_new "
            "(id, chunk_id, holder_device_id, source_id, status, updated_at) "
            "SELECT id, chunk_id, holder_device_id, '', status, updated_at "
            "FROM replicas"
        )
        await db.execute("DROP TABLE replicas")
        await db.execute("ALTER TABLE replicas_new RENAME TO replicas")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_replicas_chunk ON replicas(chunk_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_replicas_holder "
            "ON replicas(holder_device_id)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_replicas_location "
            "ON replicas(chunk_id, holder_device_id, source_id)"
        )
        await db.commit()
        logger.info("Migration: replicas → 카피 위치(기기+소스) 단위로 재생성")
    except Exception:
        await db.rollback()
        logger.error("Migration 실패: replicas 재생성 — 스키마를 바꾸지 않았습니다")
        raise
    finally:
        await db.execute("PRAGMA foreign_keys=ON")


@asynccontextmanager
async def get_db_connection() -> AsyncGenerator[aiosqlite.Connection, None]:
    """aiosqlite 연결을 yield하는 비동기 컨텍스트 매니저."""
    settings = get_settings()
    db = await aiosqlite.connect(settings.database_url)
    try:
        await db.execute("PRAGMA foreign_keys=ON")
        # 동시 writer가 즉시 SQLITE_BUSY로 실패하지 않고 락 해제를 대기하도록 설정.
        # CAS의 UNIQUE(user_id, version) 충돌을 정확히 감지하기 위해 필요.
        await db.execute("PRAGMA busy_timeout=5000")
        db.row_factory = aiosqlite.Row
        yield db
    finally:
        await db.close()
