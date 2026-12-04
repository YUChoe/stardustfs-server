"""Application configuration using pydantic-settings."""
from __future__ import annotations

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """StardustFS Central Server 설정."""

    # 서버 설정
    app_name: str = "StardustFS Central Server"
    debug: bool = False
    host: str = "0.0.0.0"
    port: int = 8000

    # SEO — canonical/og:url용 절대 도메인. 비우면 요청 host에서 추론.
    # 예: STARDUST_SITE_URL=https://stardustfs.example.com
    site_url: str = ""

    # 데이터베이스
    database_url: str = "data/stardustfs.db"

    # 로깅 — 콘솔에 더해 파일에도 남긴다(서버가 죽은 뒤에도 원인을 봐야 한다).
    # log_dir를 비우면 파일 기록을 끈다(컨테이너에서 stdout만 쓰는 경우).
    log_dir: str = "logs"
    log_file: str = "server.log"
    log_max_bytes: int = 10 * 1024 * 1024  # 회전 임계(10MiB)
    log_backup_count: int = 5              # 보관 세대 수 → 최대 약 60MiB

    # JWT 설정
    jwt_secret_key: str  # 환경변수 필수
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 30

    # OAuth 설정
    google_client_id: str = ""
    google_client_secret: str = ""
    github_client_id: str = ""
    github_client_secret: str = ""

    # Heartbeat 설정
    heartbeat_timeout_minutes: int = 5

    # Tombstone 정리(GC) 정책 — 클라이언트에 전달, 서버는 GC 직접 수행 안 함
    tombstone_retention_days: int = 30

    # UDP 홀펀칭 랑데부 서버 — 직접 P2P 연결의 핵심이므로 기본 활성.
    rendezvous_enabled: bool = True
    rendezvous_host: str = "0.0.0.0"
    rendezvous_port: int = 9091

    # 리플리케이션 정책 (클라이언트가 /replication/policy로 내려받음)
    # 목표 카피 수: 각 청크를 서로 다른 위치 몇 곳에 둘지. 카피 간 우열이 없으므로
    # "원본 외 추가 사본"이 아니라 총 위치 수다(스펙 chunk-copy-policy).
    replication_target_copies: int = 3
    # 기기별 호스팅 할당량 기본값(바이트). 서버 프로비저닝이 hosting.quota_bytes에
    # 기기별 값을 기록하면 그것이 우선한다. 제공 용량의 일정 비율을 예약하는 방식은
    # 폐기했다 — 상한은 서버가 정하고, 실제 저장은 스토리지 소스 공간이 한계다.
    replication_default_hosting_quota_bytes: int = 100 * 1024 * 1024 * 1024
    replication_reciprocity_fraction: float = 0.5  # (폐기 예정) 구버전 클라이언트 호환
    replication_min_replicas: int = 1              # (폐기 예정) 구버전 클라이언트 호환
    # 프로비저닝: 클라이언트가 정책으로 내려받는 기능 스위치(기본 허용).
    # p2p_enabled=False는 피어 서빙 자체를 끄므로 내 다른 기기의 파일 접근도 막힌다.
    # 엔터프라이즈(자체 풀 격리)는 보통 p2p는 켜고 hosting만 끈다.
    policy_p2p_enabled: bool = True               # 피어 서빙(P2P 서버) 허용
    replication_hosting_enabled: bool = True      # 타 사용자 청크 보관(호스팅) 허용

    # 릴레이 정책 — 서버 경유 P2P 릴레이는 서버 대역폭을 쓰는 최후 수단이므로 상품
    # 정책으로 허가를 통제한다. 허가하지 않으면 POST /relay/request가 403으로 거부된다.
    # 현재는 전역 스위치(운영 정책). 향후 사용자 등급(plan)별 허가는 여기에 끼운다.
    relay_enabled: bool = True

    # --- 보안 보완(security-hardening) ---
    # 기기 등록 코드
    enrollment_code_ttl_seconds: int = 600       # 등록 코드 만료(10분)
    enrollment_max_active_codes: int = 5         # 사용자당 미사용·미만료 코드 상한
    enroll_fail_limit_per_minute: int = 10       # IP 당 /enroll 실패 제한(분당)
    # 웹 세션이 디바이스 생성·코드 발급을 하려면 실제 로그인(auth_time)이 이만큼
    # 최근이어야 한다. refresh 회전으로는 연장되지 않는다(step-up).
    web_stepup_max_age_seconds: int = 600
    # 기기 refresh 수명. 회전할 때마다 새 토큰이 회전 시점부터 다시 갖는다.
    device_refresh_token_expire_days: int = 90
    peer_token_ttl_seconds: int = 120            # 피어 위임 토큰 수명
    key_history_keep: int = 10                   # 키 백업 이력 보관 수
    metadata_keep_versions: int = 20             # blob 메타데이터 보관 버전 수
    metadata_records_history_days: int = 30      # 레코드 이력 보관 일수
    # 기존 클라이언트 이행 엔드포인트. 이행 요청이 사라진 뒤 운영자가 끈다.
    device_migrate_enabled: bool = True

    class Config:
        env_file = ".env"
        env_prefix = "STARDUST_"


def get_settings() -> Settings:
    """Settings 싱글톤 인스턴스를 반환한다."""
    return Settings()
