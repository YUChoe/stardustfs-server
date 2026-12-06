"""Custom exception classes for StardustFS Central Server."""
from __future__ import annotations


class StardustException(Exception):
    """기본 예외 클래스."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        code: str | None = None,
        **extra: object,
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        # 선택 필드: 오류 본문 {"detail", "code", ...extra} 에 그대로 실린다.
        self.code = code
        self.extra = extra
        super().__init__(detail)

    def body(self) -> dict:
        """오류 응답 본문. `code` 와 추가 필드는 있을 때만 넣는다."""
        content: dict = {"detail": self.detail}
        if self.code is not None:
            content["code"] = self.code
        content.update(self.extra)
        return content


class DuplicateEmailError(StardustException):
    """이메일 중복 가입 시도."""

    def __init__(self) -> None:
        super().__init__(409, "Email already registered")


class InvalidCredentialsError(StardustException):
    """잘못된 자격증명."""

    def __init__(self) -> None:
        super().__init__(401, "Invalid credentials")


class DeviceNotFoundError(StardustException):
    """디바이스 미존재."""

    def __init__(self) -> None:
        super().__init__(404, "Device not found")


class DeviceAccessDeniedError(StardustException):
    """디바이스 접근 권한 없음."""

    def __init__(self) -> None:
        super().__init__(403, "Access denied to this device")


class TokenExpiredError(StardustException):
    """토큰 만료."""

    def __init__(self) -> None:
        super().__init__(401, "Token has expired")


class TokenInvalidError(StardustException):
    """유효하지 않은 토큰."""

    def __init__(self) -> None:
        super().__init__(401, "Invalid token")


class BackupNotFoundError(StardustException):
    """백업 데이터 미존재."""

    def __init__(self, backup_type: str) -> None:
        super().__init__(404, f"{backup_type} backup not found")


class MetadataVersionConflictError(StardustException):
    """메타데이터 낙관적 잠금(CAS) 충돌.

    클라이언트가 보낸 base version이 서버의 현재 version과 일치하지 않을 때
    발생한다. 다른 디바이스가 그 사이에 업로드했음을 의미한다.
    """

    def __init__(self, current_version: int, mode: str | None = None) -> None:
        self.current_version = current_version
        super().__init__(
            409,
            f"Metadata version conflict: server is at version {current_version}",
            code="version_conflict",
            current_version=current_version,
            mode=mode,
        )


class MetadataExistsError(StardustException):
    """`X-Base-Version: 0`(생성 전용) 쓰기인데 메타데이터가 이미 있다."""

    def __init__(self, current_version: int, mode: str | None = None) -> None:
        self.current_version = current_version
        super().__init__(
            409,
            "Metadata already exists",
            code="metadata_exists",
            current_version=current_version,
            mode=mode,
        )


class LegacyTokenRetiredError(StardustException):
    """컷오버 이전에 발급된 Legacy 토큰(aud 없음)."""

    def __init__(self) -> None:
        super().__init__(
            401, "Legacy token retired; sign in again or enrol this device",
            code="legacy_token_retired",
        )


class AudienceNotAllowedError(StardustException):
    """인가 매트릭스에서 허용되지 않은 토큰 종류."""

    def __init__(self) -> None:
        super().__init__(
            403, "Token type not allowed for this endpoint",
            code="audience_not_allowed",
        )


class DeviceMismatchError(StardustException):
    """토큰의 device_id 와 대상 device_id 불일치."""

    def __init__(self) -> None:
        super().__init__(
            403, "Device does not match the token", code="device_mismatch"
        )


class DeviceRevokedError(StardustException):
    """폐기된 기기."""

    def __init__(self) -> None:
        super().__init__(403, "Device has been revoked", code="device_revoked")


class ReauthRequiredError(StardustException):
    """step-up: 최근 로그인이 필요하다."""

    def __init__(self) -> None:
        super().__init__(
            401, "Recent sign-in required", code="reauth_required"
        )


class ShareNotFoundError(StardustException):
    """공유 토큰 미존재."""

    def __init__(self) -> None:
        super().__init__(404, "Share not found")


class ShareExpiredError(StardustException):
    """공유 토큰 만료."""

    def __init__(self) -> None:
        super().__init__(410, "Share has expired")
