# StardustFS Central Server - Database Schema

데이터베이스: `data/stardustfs.db` (SQLite, WAL 모드)

스키마 정의 위치: `app/database.py`의 `SCHEMA_SQL`

## 테이블

### users
사용자 계정.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| id | TEXT | PK, 기본값 lower(hex(randomblob(16))) | 사용자 ID |
| email | TEXT | NOT NULL, UNIQUE | 이메일 |
| password_hash | TEXT | | bcrypt 해시 (OAuth 전용 계정은 NULL) |
| oauth_provider | TEXT | | google / github 등 |
| oauth_id | TEXT | | OAuth 제공자 측 사용자 ID |
| created_at | TEXT | NOT NULL, 기본값 datetime('now') | 생성 시각 |
| token_version | INTEGER | NOT NULL, 기본값 0 | 전체 로그아웃이 올린다. access 토큰의 `tv` 클레임과 다르면 401 |

### devices
사용자 디바이스 레지스트리.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| id | TEXT | PK, 기본값 lower(hex(randomblob(16))) | 디바이스 ID |
| user_id | TEXT | NOT NULL, FK users(id) ON DELETE CASCADE | 소유자 |
| name | TEXT | NOT NULL | 디바이스 이름 |
| os | TEXT | NOT NULL | OS 정보 |
| connection_address | TEXT | NOT NULL | P2P 접속 주소 (IP:port) |
| last_heartbeat | TEXT | NOT NULL, 기본값 datetime('now') | 마지막 heartbeat |
| is_online | INTEGER | NOT NULL, 기본값 1 | 온라인 여부 |
| created_at | TEXT | NOT NULL, 기본값 datetime('now') | 생성 시각 |
| enrolled_at | TEXT | | 등록 코드 교환 시각. NULL = 등록 대기. 마이그레이션은 기존 기기에 created_at 을 채운다 |
| revoked_at | TEXT | | 폐기 시각. NULL 이 아니면 기기 토큰은 403 `device_revoked` |

웹 생성 직후에는 `os`, `connection_address` 가 빈 문자열이고 `/enroll` 이 채운다. 등록 대기·폐기 기기는 placement, routing, 소스 목록, 인벤토리에서 제외된다.

인덱스: `idx_devices_user_id (user_id)`

### metadata_backups
사용자별 암호화된 metadata DB blob 백업 (blob 모드). 사용자당 최근 `metadata_keep_versions`(20)개를 보관하고 version 은 `metadata_version` 카운터로 CAS 한다.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| id | INTEGER | PK AUTOINCREMENT | |
| user_id | TEXT | NOT NULL, FK users(id) ON DELETE CASCADE | 소유자 |
| encrypted_blob | BLOB | NOT NULL | AES-256-GCM 암호화된 metadata DB |
| version | INTEGER | NOT NULL, 기본값 1 | 낙관적 잠금(CAS) 버전 |
| uploaded_at | TEXT | NOT NULL, 기본값 datetime('now') | 업로드 시각 |
| uploaded_by_device_id | TEXT | | 올린 기기. FK 없음(기기를 지워도 이력은 남는다) |

인덱스: `idx_metadata_backups_user_id (user_id)`, `idx_metadata_backups_user_version (user_id, version) UNIQUE`

### metadata_records
파셜/증분 동기화용 레코드 단위 암호문 저장 (zero-knowledge). record_id는 경로의
HMAC hex(불투명), encrypted_record는 256B 패딩 후 AES-256-GCM 암호문.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| user_id | TEXT | NOT NULL, FK users(id) ON DELETE CASCADE | 소유자 |
| record_id | TEXT | NOT NULL | 경로 HMAC-SHA256 hex (불투명 식별자) |
| encrypted_record | BLOB | NOT NULL | 패딩 + AES-256-GCM(FileMetadata JSON) |
| record_version | INTEGER | NOT NULL | 마지막 변경 시점의 글로벌 version |
| updated_at | TEXT | NOT NULL, 기본값 datetime('now') | 갱신 시각 |

PK: `(user_id, record_id)`. 인덱스: `idx_metadata_records_version (user_id, record_version)`

### metadata_version
user별 통합 메타데이터 version 카운터와 모드. blob·records 쓰기 모두 이 카운터에 대한 조건부 UPDATE(CAS)로 직렬화한다.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| user_id | TEXT | PK, FK users(id) ON DELETE CASCADE | 소유자 |
| current_version | INTEGER | NOT NULL, 기본값 0 | 현재 글로벌 version (CAS) |
| mode | TEXT | NOT NULL, 기본값 'none' | `none` / `blob` / `records`. 첫 쓰기로 정해지고 바뀌지 않는다 |
| history_floor | INTEGER | NOT NULL, 기본값 0 | 레코드 이력을 정리한 최대 `superseded_by_version`. 이보다 작은 V 의 스냅샷은 410 |

마이그레이션 백필: 기존 행이 있던 사용자는 `records`, 행 없이 `metadata_backups` 만 있던 사용자는 행을 만들어 `blob`(version = MAX).

### metadata_records_history
레코드 모드 이력. 업서트·purge 직전의 행을 복사해 둔다. 한 행은 `[record_version, superseded_by_version)` 구간에서 유효했다. 버전 V 의 스냅샷 = 현재 행(record_version ≤ V) ∪ 이력 행(record_version ≤ V < superseded_by_version).

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| id | INTEGER | PK AUTOINCREMENT | |
| user_id | TEXT | NOT NULL, FK users(id) ON DELETE CASCADE | 소유자 |
| record_id | TEXT | NOT NULL | 레코드 식별자 |
| encrypted_record | BLOB | NOT NULL | 직전 암호문 |
| record_version | INTEGER | NOT NULL | 그 행의 record_version |
| superseded_by_version | INTEGER | NOT NULL | 이 행을 대체(또는 purge)한 version |
| purged | INTEGER | NOT NULL, 기본값 0 | 1 = purge 로 사라진 행 |
| superseded_at | TEXT | NOT NULL, 기본값 datetime('now') | 이력으로 옮긴 시각. `metadata_records_history_days`(30) 지나면 정리 |

인덱스: `idx_mrh_user_version (user_id, superseded_by_version)`, `idx_mrh_user_time (user_id, superseded_at)`
### key_backups
사용자별 암호화된 master_key 백업 (user_id당 1개). 쓰기는 조건부(`If-None-Match: *` 생성, `If-Match` 교체)이고 교체 시 직전 행을 `key_backups_history` 로 옮긴다.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| id | INTEGER | PK AUTOINCREMENT | |
| user_id | TEXT | NOT NULL, UNIQUE, FK users(id) ON DELETE CASCADE | 소유자 |
| encrypted_blob | BLOB | NOT NULL | PBKDF2+AES-256-GCM 암호화된 master_key. 신규 쓰기는 v2 형식(`SDKB` + 버전 `2` + KDF 식별자 + salt16 + iv12 + tag16 + ct32, 82~4096바이트)만 받는다 |
| uploaded_at | TEXT | NOT NULL, 기본값 datetime('now') | 업로드 시각 |
| version | INTEGER | NOT NULL, 기본값 1 | 교체할 때마다 1 증가 |
| sha256 | TEXT | | blob 의 SHA-256 hex. ETag 이자 `If-Match` 값. 마이그레이션이 채운다 |
| format_version | INTEGER | NOT NULL, 기본값 1 | 1 = 헤더 없는 76바이트(읽기 전용), 2 = v2. 마이그레이션은 길이 76 이면 1, 아니면 2 |

### key_backups_history
교체된 키 백업. 사용자당 최근 `key_history_keep`(10)개를 유지한다.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| id | INTEGER | PK AUTOINCREMENT | |
| user_id | TEXT | NOT NULL, FK users(id) ON DELETE CASCADE | 소유자 |
| version | INTEGER | NOT NULL | 그 blob 의 version |
| encrypted_blob | BLOB | NOT NULL | 교체된 blob |
| sha256 | TEXT | NOT NULL | blob 해시 |
| format_version | INTEGER | NOT NULL, 기본값 1 | blob 형식 |
| uploaded_at | TEXT | NOT NULL | 원래 업로드 시각 |
| replaced_at | TEXT | NOT NULL, 기본값 datetime('now') | 교체 시각 |
| replaced_by_device_id | TEXT | | 교체한 기기(FK 없음) |

제약: `UNIQUE (user_id, version)`

### refresh_tokens
JWT refresh 토큰.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| id | INTEGER | PK AUTOINCREMENT | |
| user_id | TEXT | NOT NULL, FK users(id) ON DELETE CASCADE | 소유자 |
| token_hash | TEXT | NOT NULL, UNIQUE | 토큰 해시 |
| is_revoked | INTEGER | NOT NULL, 기본값 0 | 폐기 여부 |
| created_at | TEXT | NOT NULL, 기본값 datetime('now') | 생성 시각 |
| expires_at | TEXT | NOT NULL | 만료 시각 |
| audience | TEXT | NOT NULL, 기본값 'legacy' | `web` / `device` / `legacy`(컷오버 이전 발급분). `/auth/refresh` 는 이 값으로 새 쌍을 만든다 |
| device_id | TEXT | FK devices(id) ON DELETE CASCADE | 기기 refresh 의 기기. 기기를 삭제하면 함께 지워진다 |
| auth_time | TEXT | | 웹 refresh 의 실제 로그인 시각(에포크 초). 회전해도 유지(step-up 판정) |

인덱스: `idx_refresh_tokens_user_id (user_id)`, `idx_refresh_tokens_token_hash (token_hash)`

### shares (MVP5)
파일 공유 토큰. 특정 디바이스의 특정 물리 경로 하나에 대한 읽기 전용 접근을 인가.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| token | TEXT | PK | secrets.token_urlsafe(32) 공유 토큰 |
| owner_user_id | TEXT | NOT NULL, FK users(id) ON DELETE CASCADE | 발급자(소유자) |
| device_id | TEXT | NOT NULL | 대상 디바이스 ID |
| physical_path | TEXT | NOT NULL | 공유 대상 물리 경로 (이 경로에만 접근 허용) |
| created_at | TEXT | NOT NULL, 기본값 datetime('now') | 발급 시각 |
| expires_at | TEXT | NOT NULL | 만료 시각 (ISO 8601) |

인덱스: `idx_shares_owner (owner_user_id)`

### hosting (리플리케이션)
디바이스별 제공/보관 용량 회계. 무료 사용자는 provided_bytes의 50%까지 타 사용자
복제 보관에 제공한다(상호 보관 한도). zero-knowledge: 용량 숫자만 보관.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| device_id | TEXT | PK, FK devices(id) ON DELETE CASCADE | 디바이스 |
| provided_bytes | INTEGER | NOT NULL, 기본값 0 | 신고한 제공 용량 |
| hosted_bytes | INTEGER | NOT NULL, 기본값 0 | 현재 타 사용자 보관 중인 합 |
| updated_at | TEXT | NOT NULL, 기본값 datetime('now') | 갱신 시각 |

### chunks (리플리케이션)
암호문 청크의 위치 레지스트리(소유자/크기 메타데이터만, 내용 미보관).

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| chunk_id | TEXT | PK | 클라이언트 생성 청크 식별자 |
| owner_user_id | TEXT | NOT NULL, FK users(id) ON DELETE CASCADE | 소유자 |
| file_ref | TEXT | NOT NULL | 불투명 파일 참조(경로 비노출) |
| idx | INTEGER | NOT NULL | 파일 내 청크 인덱스 |
| size | INTEGER | NOT NULL | 청크 크기(바이트) |
| hash | TEXT | NULL 허용 | 청크 암호문 내용 해시(SHA-256 hex). 소유자가 복구/재복제 시 검증. 기존 행은 NULL |
| created_at | TEXT | NOT NULL, 기본값 datetime('now') | 생성 시각 |

인덱스: `idx_chunks_owner (owner_user_id)`, `idx_chunks_file (owner_user_id, file_ref)`

`hash`는 암호문의 해시라 평문을 노출하지 않으며, 서버는 불투명 문자열로만 다룬다.
기존 청크는 다음 복제 때 소유자 클라이언트가 채운다(강제 백필 없음).

### replicas (리플리케이션)
청크별 홀더(복제본 보관 디바이스) 매핑.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| id | INTEGER | PK AUTOINCREMENT | |
| chunk_id | TEXT | NOT NULL, FK chunks(chunk_id) ON DELETE CASCADE | 대상 청크 |
| holder_device_id | TEXT | NOT NULL, FK devices(id) ON DELETE CASCADE | 보관 디바이스 |
| status | TEXT | NOT NULL, 기본값 'active' | active/stale |
| updated_at | TEXT | NOT NULL, 기본값 datetime('now') | 갱신 시각 |

제약: `UNIQUE(chunk_id, holder_device_id)`. 인덱스: `idx_replicas_chunk (chunk_id)`,
`idx_replicas_holder (holder_device_id)`

마이그레이션: 위 3개 테이블은 `CREATE TABLE IF NOT EXISTS`(init_db)로 추가되는
신규 테이블이며 기존 데이터에 영향이 없다(추가형, 별도 백업/롤백 불필요).

### enrollment_codes
기기 등록 코드(1회용). 원문은 저장하지 않는다. 코드는 Crockford Base32 8자이고 저장값은 `HMAC-SHA256(jwt_secret_key, "enroll:" + 정규화 코드)` 다.

| 컬럼 | 타입 | 제약 | 설명 |
|------|------|------|------|
| code_hmac | TEXT | PK | 코드 HMAC hex |
| user_id | TEXT | NOT NULL, FK users(id) ON DELETE CASCADE | 발급한 사용자 |
| device_id | TEXT | NOT NULL, FK devices(id) ON DELETE CASCADE | 이 코드가 묶인 기기(재등록 코드는 기존 기기) |
| created_at | TEXT | NOT NULL, 기본값 datetime('now') | 발급 시각 |
| expires_at | TEXT | NOT NULL | 만료 시각(`enrollment_code_ttl_seconds`, 600초) |
| used_at | TEXT | | 교환 시각. NULL = 미사용 |
| client_nonce | TEXT | | 교환한 요청의 nonce. 같은 nonce 의 재시도만 만료 전에 다시 받는다 |

인덱스: `idx_enrollment_codes_user (user_id)`

## 마이그레이션 (보안 보완)

모든 변경은 추가 전용이다(`CREATE TABLE IF NOT EXISTS` + `_migrate` 의 `PRAGMA table_info` 기반 `ADD COLUMN`). 기존 데이터를 지우거나 바꾸지 않고 `init_db()` 를 반복 실행해도 같은 결과다. 서버를 구버전 코드로 되돌려도 DB 는 열린다(새 컬럼은 무시된다).