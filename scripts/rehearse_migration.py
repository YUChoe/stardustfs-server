"""운영 DB 사본으로 보안 보완 마이그레이션을 리허설한다(컷오버 태스크 20.1).

사용법(운영 DB 의 사본 파일을 넘긴다. 원본은 읽기 전용으로만 연다):

    PYTHONPATH=. python scripts/rehearse_migration.py --db /path/to/stardustfs-copy.db

동작
1. 대상 DB 를 읽기 전용으로 열어 임시 파일로 백업(consistent copy)한다. 원본은 바꾸지 않는다.
2. 임시 사본에 `init_db()` 를 두 번 실행한다(기동 + 멱등 확인).
3. 마이그레이션 전후 건수와 백필 결과를 점검하고 결과표를 출력한다.

종료 코드: 모든 점검이 통과하면 0, 하나라도 실패하면 1.
이 스크립트는 서버에 접속하거나 운영 DB 를 수정하지 않는다.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
import tempfile
from dataclasses import dataclass


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


def _scalar(conn: sqlite3.Connection, sql: str) -> int:
    row = conn.execute(sql).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _count(conn: sqlite3.Connection, table: str) -> int:
    return _scalar(conn, f"SELECT COUNT(*) FROM {table}") if _table_exists(conn, table) else 0


def snapshot_before(conn: sqlite3.Connection) -> dict[str, int]:
    """마이그레이션 전 건수. 새 스키마의 컬럼에 의존하지 않는다."""
    counts = {
        t: _count(conn, t)
        for t in ("users", "devices", "refresh_tokens", "key_backups",
                  "metadata_backups", "metadata_records", "replicas", "chunks",
                  "hosting", "device_sources", "shares")
    }
    counts["key_v1_blobs"] = (
        _scalar(conn, "SELECT COUNT(*) FROM key_backups WHERE LENGTH(encrypted_blob) = 76")
        if _table_exists(conn, "key_backups") else 0
    )
    has_version = _table_exists(conn, "metadata_version")
    counts["blob_only_users"] = _scalar(
        conn,
        "SELECT COUNT(DISTINCT user_id) FROM metadata_backups "
        "WHERE user_id NOT IN (SELECT user_id FROM metadata_version)"
        if has_version else "SELECT COUNT(DISTINCT user_id) FROM metadata_backups",
    ) if _table_exists(conn, "metadata_backups") else 0
    counts["records_users"] = _scalar(
        conn, "SELECT COUNT(*) FROM metadata_version") if has_version else 0
    return counts


def verify_after(before: dict[str, int], conn: sqlite3.Connection) -> list[Check]:
    checks: list[Check] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append(Check(name, ok, detail))

    for table in ("users", "devices", "refresh_tokens", "key_backups", "metadata_backups",
                  "metadata_records", "replicas", "chunks", "hosting",
                  "device_sources", "shares"):
        after = _count(conn, table)
        add(f"row count unchanged: {table}", after == before[table],
            f"before={before[table]} after={after}")

    add("devices.enrolled_at backfilled",
        _scalar(conn, "SELECT COUNT(*) FROM devices WHERE enrolled_at IS NULL") == 0,
        f"{_scalar(conn, 'SELECT COUNT(*) FROM devices WHERE enrolled_at IS NULL')} rows NULL")
    add("devices.revoked_at all NULL",
        _scalar(conn, "SELECT COUNT(*) FROM devices WHERE revoked_at IS NOT NULL") == 0)
    add("refresh_tokens.audience all 'legacy'",
        _scalar(conn, "SELECT COUNT(*) FROM refresh_tokens WHERE audience != 'legacy'") == 0)
    add("users.token_version all 0",
        _scalar(conn, "SELECT COUNT(*) FROM users WHERE token_version != 0") == 0)
    add("key_backups.sha256 backfilled",
        _scalar(conn, "SELECT COUNT(*) FROM key_backups WHERE sha256 IS NULL") == 0)
    v1_after = _scalar(conn, "SELECT COUNT(*) FROM key_backups WHERE format_version = 1")
    add("key_backups v1 (76 bytes) marked format_version=1",
        v1_after == before["key_v1_blobs"],
        f"v1 blobs before={before['key_v1_blobs']} format_version=1 after={v1_after}")
    add("key_backups_history empty", _count(conn, "key_backups_history") == 0)
    blob_users = _scalar(conn, "SELECT COUNT(*) FROM metadata_version WHERE mode = 'blob'")
    add("blob-only users seeded as mode=blob",
        blob_users == before["blob_only_users"],
        f"before={before['blob_only_users']} after={blob_users}")
    records_users = _scalar(conn, "SELECT COUNT(*) FROM metadata_version WHERE mode = 'records'")
    add("existing metadata_version rows became mode=records",
        records_users == before["records_users"],
        f"before={before['records_users']} after={records_users}")
    add("no metadata_version row left with mode='none' and data",
        _scalar(conn, "SELECT COUNT(*) FROM metadata_version "
                      "WHERE mode = 'none' AND current_version > 0") == 0)
    add("blob metadata_version matches newest blob",
        _scalar(conn, "SELECT COUNT(*) FROM metadata_version v WHERE v.mode = 'blob' AND "
                      "v.current_version != (SELECT MAX(version) FROM metadata_backups b "
                      "WHERE b.user_id = v.user_id)") == 0)
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    add("foreign_key_check clean", not fk, f"{len(fk)} violations")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    add("integrity_check ok", integrity == "ok", integrity)
    return checks


def _fingerprint(conn: sqlite3.Connection) -> dict[str, list]:
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name")]
    return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall() for t in tables}


async def rehearse(db_path: str) -> list[Check]:
    """db_path 를 읽기 전용으로 열어 임시 사본에 마이그레이션을 두 번 실행하고 점검한다."""
    if not os.path.exists(db_path):
        raise FileNotFoundError(db_path)
    os.environ.setdefault("STARDUST_JWT_SECRET_KEY", "rehearsal-only-not-a-secret")

    with tempfile.TemporaryDirectory(prefix="stardust-rehearsal-") as workdir:
        copy_path = os.path.join(workdir, "rehearsal.db")
        source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(copy_path)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()

        probe = sqlite3.connect(copy_path)
        try:
            before = snapshot_before(probe)
        finally:
            probe.close()

        previous_url = os.environ.get("STARDUST_DATABASE_URL")
        os.environ["STARDUST_DATABASE_URL"] = copy_path
        try:
            from app.database import init_db

            await init_db()
            conn = sqlite3.connect(copy_path)
            try:
                checks = verify_after(before, conn)
                first_pass = _fingerprint(conn)
            finally:
                conn.close()

            await init_db()  # 멱등: 두 번째 기동이 아무것도 바꾸지 않아야 한다
            conn = sqlite3.connect(copy_path)
            try:
                second_pass = _fingerprint(conn)
            finally:
                conn.close()
            checks.append(Check(
                "second init_db is a no-op", first_pass == second_pass,
                "table contents changed on rerun" if first_pass != second_pass else ""))
        finally:
            if previous_url is None:
                os.environ.pop("STARDUST_DATABASE_URL", None)
            else:
                os.environ["STARDUST_DATABASE_URL"] = previous_url
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="운영 DB 사본 경로(읽기 전용으로 연다)")
    args = parser.parse_args()

    checks = asyncio.run(rehearse(args.db))
    width = max(len(c.name) for c in checks)
    for check in checks:
        mark = "PASS" if check.ok else "FAIL"
        print(f"[{mark}] {check.name.ljust(width)}  {check.detail}")
    failed = [c for c in checks if not c.ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
