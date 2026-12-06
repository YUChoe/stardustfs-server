"""컷오버 후 정리 시점 판단용 집계(INFO 로그).

이행 요청 수와 Legacy 토큰 거부 수를 프로세스 메모리에 세고 INFO 로그로 남긴다.
운영자는 이 로그에서 이행 요청이 사라졌는지 보고 `device_migrate_enabled=false`
로 끌 시점을 정한다. 메트릭 엔드포인트는 열지 않는다. 카운터는 재시작하면 0이다.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_counts = {"migrate_ok": 0, "migrate_rejected": 0, "legacy_rejected": 0}


def _bump(key: str) -> int:
    _counts[key] += 1
    return _counts[key]


def record_migration(success: bool) -> None:
    key = "migrate_ok" if success else "migrate_rejected"
    total = _bump(key)
    logger.info(
        "Cutover: device-migrate %s (total=%d since start)",
        "accepted" if success else "rejected", total,
    )


def record_legacy_rejection() -> None:
    total = _bump("legacy_rejected")
    logger.info("Cutover: legacy token rejected (total=%d since start)", total)


def snapshot() -> dict[str, int]:
    """현재 카운터 사본(테스트·점검용)."""
    return dict(_counts)


def reset() -> None:
    for key in _counts:
        _counts[key] = 0
