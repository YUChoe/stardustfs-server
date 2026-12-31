"""Pydantic request/response models."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field


# === Auth 관련 ===


class RegisterRequest(BaseModel):
    """회원가입 요청."""

    email: EmailStr
    password: str = Field(min_length=8)


class LoginRequest(BaseModel):
    """로그인 요청."""

    email: EmailStr
    password: str


class OAuthRequest(BaseModel):
    """OAuth 인증 코드 요청."""

    code: str


class TokenResponse(BaseModel):
    """토큰 발급 응답."""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 900  # 15분 = 900초


class RefreshRequest(BaseModel):
    """토큰 갱신 요청."""

    refresh_token: str


class VerifyRequest(BaseModel):
    """토큰 검증 요청 (P2P 서버용)."""

    token: str


class VerifyResponse(BaseModel):
    """토큰 검증 응답. Peer_Token 만 valid=true 이고 나머지 필드가 채워진다."""

    valid: bool
    user_id: str | None = None
    kind: str | None = None
    device_id: str | None = None
    holder_device_id: str | None = None
    scope: list[str] | None = None
    chunk_id: str | None = None
    exp: int | None = None


class PeerTokenRequest(BaseModel):
    """피어 토큰 발급 요청(Device_Token)."""

    holder_device_id: str = Field(min_length=1)
    scope: list[str] = Field(min_length=1)
    chunk_id: str | None = Field(default=None, min_length=1)


class PeerTokenResponse(BaseModel):
    """피어 토큰 발급 응답."""

    token: str
    expires_in: int
    holder_device_id: str
    scope: list[str]


class DeviceMigrateRequest(BaseModel):
    """기존 클라이언트 이행 요청. Legacy refresh 토큰만 받는다."""

    refresh_token: str
    name: str = Field(min_length=1)
    os: str
    connection_address: str


class KeyBackupInfo(BaseModel):
    """계정의 키 백업 상태(등록 응답용)."""

    exists: bool
    version: int | None = None
    sha256: str | None = None
    format: int | None = None


class MetadataInfo(BaseModel):
    """계정의 메타데이터 모드와 현재 버전(등록 응답용)."""

    mode: str
    version: int


class EnrollRequest(BaseModel):
    """등록 코드 교환 요청."""

    code: str = Field(min_length=1, max_length=64)
    client_nonce: str = Field(min_length=1, max_length=128)
    os: str = Field(default="", max_length=100)
    connection_address: str = Field(default="", max_length=500)
    client_version: str | None = Field(default=None, max_length=64)
    # 피어 mTLS 확장용 예약 필드. 형식만 검증하고 저장·사용하지 않는다.
    device_public_key: str | None = Field(default=None, max_length=4096)


class EnrollResponse(BaseModel):
    """등록·이행 응답: 기기 토큰 쌍과 키·메타데이터 상태."""

    device_id: str
    user_id: str
    device_name: str
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = 900
    key_backup: KeyBackupInfo
    metadata: MetadataInfo


class UserResponse(BaseModel):
    """사용자 정보 응답."""

    id: str
    email: str
    created_at: datetime


class WebSessionResponse(BaseModel):
    """웹 세션 정보. stepup_remaining_seconds 가 0 이면 디바이스 추가 전에 재로그인한다."""

    email: str
    stepup_remaining_seconds: int


# === Device 관련 ===


class DeviceCreateRequest(BaseModel):
    """웹 디바이스 생성 요청. os/주소는 등록 시 기기가 채운다."""

    name: str = Field(min_length=1, max_length=100)


class DeviceCodeResponse(BaseModel):
    """디바이스 생성·재등록 코드 발급 응답. 코드 원문은 이 응답에서만 볼 수 있다."""

    device_id: str
    code: str
    expires_at: datetime


class EnrollmentCodeStatusResponse(BaseModel):
    """최근 등록 코드의 상태. 코드 원문과 HMAC 은 담지 않는다."""

    status: Literal["waiting", "enrolled", "expired"]


class DeviceResponse(BaseModel):
    """디바이스 정보 응답."""

    id: str
    name: str
    os: str
    connection_address: str
    is_online: bool
    last_heartbeat: datetime
    created_at: datetime
    # pending(등록 대기) | active | revoked
    status: str = "active"
    enrolled_at: str | None = None
    revoked_at: str | None = None


class HeartbeatRequest(BaseModel):
    """Heartbeat 갱신 요청."""

    connection_address: str | None = None


class DeviceSourceItem(BaseModel):
    """디바이스 소스 인벤토리 항목(신고용). 경로·파일명 비포함(zero-knowledge)."""

    source_id: str = Field(min_length=1)
    type: str = Field(min_length=1)
    capacity_bytes: int = Field(ge=0)
    used_bytes: int = Field(ge=0)
    # 소스 단위 상태(ready|initializing). 구버전 클라이언트 미전송 시 'ready'.
    state: str = Field(default="ready")


class DeviceSourcesReport(BaseModel):
    """디바이스 소스 인벤토리 신고(전량 교체)."""

    sources: list[DeviceSourceItem] = Field(default_factory=list)


class DeviceSourceView(BaseModel):
    """디바이스에 딸린 소스 항목(디바이스 정보는 상위에 있으므로 중복하지 않는다)."""

    source_id: str
    type: str
    capacity_bytes: int
    used_bytes: int
    state: str
    updated_at: str


class DeviceWithSources(DeviceResponse):
    """디바이스 + 그 디바이스의 소스 인벤토리.

    화면 하나를 그리는 데 /devices와 /devices/sources를 따로 부르지 않도록 합쳤다.
    """

    sources: list[DeviceSourceView] = Field(default_factory=list)


class DeviceInventoryResponse(BaseModel):
    """내 모든 디바이스와 소스 인벤토리(스토리지 패널용)."""

    devices: list[DeviceWithSources] = Field(default_factory=list)


class DeviceSourceEntry(BaseModel):
    """디바이스 소스 조회 응답 항목(디바이스 정보 조인)."""

    device_id: str
    device_name: str
    source_id: str
    type: str
    capacity_bytes: int
    used_bytes: int
    state: str
    is_online: bool
    updated_at: str


# === Sync 관련 ===


class MetadataUploadResponse(BaseModel):
    """메타데이터 업로드 응답."""

    version: int


class MetadataRecordUpload(BaseModel):
    """업로드할 레코드 1건 (encrypted_record는 base64)."""

    record_id: str = Field(min_length=1)
    encrypted_record: str = Field(min_length=1)


class MetadataRecordsUploadRequest(BaseModel):
    """레코드 증분 업로드 요청 (파셜 동기화)."""

    base_version: int = Field(ge=0)
    records: list[MetadataRecordUpload] = Field(default_factory=list)
    purge_ids: list[str] = Field(default_factory=list)


class MetadataRecordDownload(BaseModel):
    """다운로드 레코드 1건 (encrypted_record는 base64)."""

    record_id: str
    record_version: int
    encrypted_record: str


class MetadataRecordsDownloadResponse(BaseModel):
    """레코드 증분 다운로드 응답 (파셜 동기화)."""

    current_version: int
    records: list[MetadataRecordDownload] = Field(default_factory=list)


# === Share 관련 (MVP5) ===


class ShareCreateRequest(BaseModel):
    """공유 토큰 발급 요청."""

    device_id: str
    physical_path: str = Field(min_length=1)
    expires_in_seconds: int = Field(ge=1, le=2_592_000)  # 1초 ~ 30일


class ShareCreateResponse(BaseModel):
    """공유 토큰 발급 응답."""

    share_token: str
    expires_at: datetime


class ShareInfoResponse(BaseModel):
    """공유 토큰 조회 응답 (physical_path 비노출)."""

    device_id: str
    expired: bool


class ShareVerifyRequest(BaseModel):
    """P2P 서버의 공유 토큰 위임 검증 요청."""

    physical_path: str


class ShareVerifyResponse(BaseModel):
    """공유 토큰 검증 응답."""

    valid: bool
    device_id: str | None = None


# === Routing 관련 ===


class RoutingResponse(BaseModel):
    """디바이스 라우팅 정보 응답."""

    device_id: str
    connection_address: str
    is_online: bool
    last_heartbeat: datetime


# === Relay 관련 (P2P 릴레이 fallback) ===


class RelayRequestBody(BaseModel):
    """릴레이 요청 (요청자 → 서버). payload는 불투명 blob."""

    target_device_id: str
    op: str
    payload: dict
    # 서버가 무시한다. 있고 토큰 device_id 와 다르면 403 이다.
    requester_device_id: str | None = None


class RelayRequestAccepted(BaseModel):
    """릴레이 요청 수락 응답."""

    request_id: str


class RelayPolled(BaseModel):
    """대상이 폴링으로 수신한 요청."""

    request_id: str
    op: str
    payload: dict
    # 서버가 인증한 요청자 신원(요청자가 정할 수 없다).
    requester_device_id: str | None = None
    requester_user_id: str | None = None


class RelayResponseBody(BaseModel):
    """릴레이 응답 (대상 → 서버). result는 불투명 blob."""

    status: int
    result: dict


# === 공통 ===


class ErrorResponse(BaseModel):
    """에러 응답."""

    detail: str


# --- 리플리케이션(패리티 백업) ---


class HostingRequest(BaseModel):
    """디바이스의 실제 호스팅 사용량 보고.

    호스팅 상한은 서버가 정하므로(프로비저닝) 클라이언트는 제공 용량을 신고하지 않고
    실제 사용량만 보고한다. hosted_bytes로 서버 회계를 실제와 정렬한다.
    """

    device_id: str = Field(min_length=1)
    hosted_bytes: int = Field(ge=0)
    total_bytes: int = Field(default=0, ge=0)  # 로컬 소스 총 용량(참고용)


class PlacementRequest(BaseModel):
    """청크 복제 배치 요청."""

    size: int = Field(ge=1)
    count: int = Field(default=3, ge=1, le=10)
    exclude: list[str] = Field(default_factory=list)  # 제외할 device_id
    # 이미 카피가 있는 위치 [(device_id, source_id), ...]. 남은 소스가 없는 기기를
    # 후보에서 뺀다(같은 소스에 두 카피를 두지 않기 위해서다).
    exclude_locations: list[tuple[str, str]] = Field(default_factory=list)


class HolderInfo(BaseModel):
    """카피 위치 후보/현황.

    source_id는 그 기기 안에서 카피를 보관한 소스다(배치 후보 응답에서는 빈 문자열 —
    소스는 보관 기기가 정하고 저장 응답으로 알려준다).
    """

    device_id: str
    source_id: str = ""
    connection_address: str | None = None
    is_online: bool = True
    status: str = "active"


class PlacementResponse(BaseModel):
    """배치 결과(홀더 후보 목록)."""

    holders: list[HolderInfo]


class ChunkRegisterRequest(BaseModel):
    """청크 등록(소유자 기준)."""

    chunk_id: str = Field(min_length=1)
    file_ref: str = Field(min_length=1)
    idx: int = Field(ge=0)
    size: int = Field(ge=0)
    # 청크 암호문 내용 해시(SHA-256 hex). 구버전 클라이언트 호환을 위해 선택.
    hash: str | None = None


class ReplicaRequest(BaseModel):
    """카피 위치 등록(기기+소스 단위 멱등)."""

    chunk_id: str = Field(min_length=1)
    holder_device_id: str = Field(min_length=1)
    # 보관 소스. 구버전 클라이언트는 보내지 않으므로 기본 빈 문자열(위치 1개).
    source_id: str = ""


class HealthResponse(BaseModel):
    """청크 카피 수와 위치 분포.

    total/online은 카피 수(위치 수), devices/online_devices는 서로 다른 기기 수다.
    """

    chunk_id: str
    total: int
    online: int
    devices: int = 0
    online_devices: int = 0


class ChunkInfo(BaseModel):
    """파일(file_ref)에 속한 청크 메타(복구용)."""

    chunk_id: str
    idx: int
    size: int
    # 내용 해시(SHA-256 hex). 레거시 청크는 None → 클라이언트가 검증을 생략한다.
    hash: str | None = None


class ChunkManifestEntry(ChunkInfo):
    """청크 메타 + 그 청크의 카피 위치(복구·백업 재개용).

    청크마다 /replication/replicas를 따로 부르지 않도록 함께 실어 보낸다.
    """

    holders: list[HolderInfo] = Field(default_factory=list)


class FileManifestResponse(BaseModel):
    """파일(file_ref)의 청크 매니페스트 — 청크 목록과 카피 위치를 한 번에."""

    chunks: list[ChunkManifestEntry] = Field(default_factory=list)


class ReplicationPolicy(BaseModel):
    """클라이언트가 내려받는 리플리케이션·전송 정책(프로비저닝).

    p2p_enabled/hosting_enabled는 기능 스위치다. 구버전 클라이언트는 이 필드를
    무시하고 로컬 설정을 쓴다(기본 허용이므로 동작 차이 없음).
    """

    reciprocity_fraction: float
    min_replicas: int
    p2p_enabled: bool = True       # 피어 서빙 허용(끄면 내 기기 간 접근도 막힘)
    hosting_enabled: bool = True   # 타 사용자 청크 보관 허용
    # 목표 카피 수: 각 청크를 서로 다른 위치 몇 곳에 둘지(카피 간 우열 없음).
    target_copies: int = 3
    # 이 기기의 호스팅 상한(바이트). device_id 없이 조회하면 기본 할당량이 온다.
    hosting_quota_bytes: int = 0
