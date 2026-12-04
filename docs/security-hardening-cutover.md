# 보안 보완 컷오버: 서버 준비·점검 문서

대상: stardustfs-server (security-hardening 서버 태스크 1~14 구현분). 이 문서는 서버 측 준비와 점검 절차만 다룬다. 클라이언트 릴리스(태스크 15~19)와 한 릴리스로 함께 배포한다(design 7.2, 결정 Q2).

이 저장소의 구현 작업은 배포·컷오버·운영 DB 마이그레이션을 실행하지 않았다. 아래 절차는 운영자가 컷오버 작업에서 실행한다.

## 1. 컷오버가 바꾸는 것

서버를 올리는 순간부터 다음이 즉시 적용된다. 유예 기간이나 일몰 스위치는 없다.

| 항목 | 컷오버 후 동작 |
|---|---|
| `aud` 없는 Legacy 토큰(access, refresh) | 모든 API 와 `/auth/refresh` 에서 401 `legacy_token_retired` |
| 예외 | `POST /auth/device-migrate` 는 Legacy refresh 토큰만 받는다(설정으로 끌 수 있음) |
| `PUT /sync/key` 조건 헤더 없음 | 428 `precondition_required` |
| `PUT /sync/metadata` `X-Base-Version` 없음 | 428 `precondition_required` |
| 키 백업 신규 쓰기 | v2 형식(`SDKB` 헤더)만 허용, 아니면 422 `invalid_key_backup` |
| `/auth/login`, OAuth | 항상 웹 세션 토큰(`aud=web`). 기존 웹 세션은 401 이므로 다시 로그인 |
| `POST /devices` | 웹 세션 전용. 클라이언트 자기 등록(upsert) 없음 |

구버전 클라이언트와 새 서버, 새 클라이언트와 구서버의 혼용은 지원하지 않는다.

## 2. 사전 점검: 운영 DB 사본 리허설 (태스크 20.1)

스키마 변경은 추가 전용(`CREATE TABLE IF NOT EXISTS` 와 `ADD COLUMN`)이고 `init_db()` 가 기동 때 자동 실행한다. 운영 DB 에 적용하기 전에 사본으로 리허설한다.

1. 운영 DB 의 사본을 만든다. WAL 모드이므로 파일 복사 대신 SQLite 백업 API 나 서버 정지 후 복사를 쓴다.
2. 사본 경로를 넘겨 점검 스크립트를 실행한다. 스크립트는 사본을 읽기 전용으로 열어 임시 파일로 다시 복사하고, 임시 파일에만 `init_db()` 를 두 번 실행한다.

```bash
PYTHONPATH=. python scripts/rehearse_migration.py --db /path/to/stardustfs-copy.db
```

3. 출력의 모든 항목이 `PASS`(종료 코드 0)여야 한다. 점검 내용:
   - 테이블별 행 수가 변하지 않는다.
   - 기존 `devices.enrolled_at` 이 채워지고 `revoked_at` 은 모두 NULL 이다.
   - 기존 `refresh_tokens` 는 모두 `audience='legacy'` 이다.
   - `key_backups.sha256` 이 채워지고 76바이트 백업의 `format_version` 이 1 이다(v1 백업 보존 확인).
   - `metadata_version` 모드: blob 만 있던 사용자는 `blob`, 기존 행이 있던 사용자는 `records`.
   - `foreign_key_check`, `integrity_check` 통과, 두 번째 `init_db()` 가 아무것도 바꾸지 않는다.
4. 실패 항목이 있으면 컷오버하지 않고 원인을 조사한다.

운영 DB 원본에는 이 스크립트를 직접 실행하지 않는다(사본만).

## 3. 환경 설정 (`.env`)

기본값이 spec 의 확정값이다. 바꿀 때만 설정한다(`.env.example` 참고).

| 변수 | 기본값 | 용도 |
|---|---|---|
| `STARDUST_ENROLLMENT_CODE_TTL_SECONDS` | 600 | 등록 코드 만료 |
| `STARDUST_ENROLLMENT_MAX_ACTIVE_CODES` | 5 | 사용자당 활성 코드 |
| `STARDUST_ENROLL_FAIL_LIMIT_PER_MINUTE` | 10 | IP 당 `/enroll` 실패 제한 |
| `STARDUST_WEB_STEPUP_MAX_AGE_SECONDS` | 600 | 디바이스 생성·코드 발급에 필요한 최근 로그인 |
| `STARDUST_DEVICE_REFRESH_TOKEN_EXPIRE_DAYS` | 90 | 기기 refresh 수명(회전마다 연장) |
| `STARDUST_PEER_TOKEN_TTL_SECONDS` | 120 | 피어 토큰 수명 |
| `STARDUST_KEY_HISTORY_KEEP` | 10 | 키 백업 이력 수 |
| `STARDUST_METADATA_KEEP_VERSIONS` | 20 | blob 보관 버전 수 |
| `STARDUST_METADATA_RECORDS_HISTORY_DAYS` | 30 | 레코드 이력 보관 일수 |
| `STARDUST_DEVICE_MIGRATE_ENABLED` | true | `/auth/device-migrate` |

모든 토큰 종류와 등록 코드 HMAC 이 `STARDUST_JWT_SECRET_KEY` 에 의존한다. 컷오버 전에 값을 바꾸면 이미 발급된 등록 코드와 토큰이 모두 무효가 된다. 컷오버 중에는 바꾸지 않는다.

실패 한도(`/enroll`)와 `IP` 별 상태는 프로세스 메모리에 있다. 단일 워커 전제이며 재시작하면 초기화된다.

## 4. 릴리스 노트 필수 문구 (태스크 20.2)

서버 가동과 클라이언트 배포물 공개는 같은 작업에서, 서버를 먼저 올린 뒤 수행한다. 릴리스 노트에 다음을 넣는다.

- 구버전 클라이언트는 배포 즉시 동작하지 않는다. 클라이언트를 업데이트해야 한다.
- 웹 대시보드는 다시 로그인해야 한다.
- 업데이트한 클라이언트는 첫 기동에서 자동 이행한다. 이행에 실패하면 웹 대시보드에서 "디바이스 추가" 로 등록 코드를 받아 입력한다.
- 로그인 후 10분이 지나면 디바이스 추가·재등록 코드 발급에서 다시 로그인하라는 안내가 나온다.
- "모든 디바이스에서 로그아웃" 은 모든 기기를 폐기한다. 각 기기는 재등록 코드로 다시 연결한다.

## 5. 배포 직후 점검 (태스크 20.3, 서버 측)

서버 가동 직후 운영 서버에서 확인한다. 운영 DB 를 바꾸는 요청은 하지 않는다.

| 확인 | 기대 결과 |
|---|---|
| 구버전 access 토큰으로 `GET /devices` | 401, 본문 `code: legacy_token_retired` |
| 구버전 refresh 토큰으로 `POST /auth/refresh` | 401 `legacy_token_retired` |
| 새 웹 로그인 후 `GET /devices` | 200 |
| 웹 로그인 직후 `POST /devices` 와 코드 교환 | 코드 형식 `XXXX-XXXX`, `POST /enroll` 200 |
| 기기 토큰으로 `PUT /sync/key` 조건 헤더 없이 | 428 |
| 기기 토큰으로 `PUT /sync/metadata` 헤더 없이 | 428 |
| `GET /dashboard` | 200, 로그인 후 디바이스 추가 UI 표시 |
| 서버 로그 | `Cutover: legacy token rejected` 가 구버전 클라이언트 요청 수만큼 늘어난다 |

새 서버와 새 클라이언트의 통합 시나리오(등록, 이행, 로그아웃, 복제, 릴레이, 전체 로그아웃 후 재등록, 키 복원, 메타데이터 동기화)는 클라이언트 릴리스와 함께 별도 작업에서 확인한다. 이 문서의 범위 밖이다.

## 6. 이행 엔드포인트 정리 (태스크 20.4)

`Cutover:` 로그로 정리 시점을 판단한다(메트릭 엔드포인트는 없다).

```
Cutover: device-migrate accepted (total=N since start)
Cutover: device-migrate rejected (total=N since start)
Cutover: legacy token rejected (total=N since start)
```

- 카운터는 프로세스 메모리이며 재시작하면 0 에서 다시 센다. 로그 파일(`logs/server.log`)을 날짜별로 집계한다.
- 이행 요청(`accepted`, `rejected`)이 더는 들어오지 않으면 `.env` 에 `STARDUST_DEVICE_MIGRATE_ENABLED=false` 를 두고 서버를 재시작한다. 이후 `POST /auth/device-migrate` 는 404 이고, 이행하지 못한 기기는 등록 코드로 연결한다.
- 필수 단계가 아니라 정리 작업이다.

## 7. 롤백 주의

- DB 변경은 추가 전용이라 구버전 서버 코드도 DB 를 연다(새 컬럼은 무시된다).
- 서버만 구버전으로 되돌리면 새 클라이언트의 토큰(`aud` 있음)을 구서버가 받지 못해 새 클라이언트도 동작하지 않는다. 롤백은 클라이언트와 함께 되돌린다는 전제다.
- 컷오버 뒤 새 클라이언트가 만든 키 백업(v2)과 이력 테이블은 구서버 코드가 해석하지 못한다.

## 8. 알려진 위험·확인 사항

- 컷오버 시점부터 업데이트하지 않은 기기는 오프라인이다. 그 기기가 호스트인 복제본은 업데이트 전까지 접근할 수 없다.
- `/auth/logout-all` 은 사용하지 않은 등록 코드도 삭제한다(발급된 코드가 폐기된 세션 뒤에 남지 않게 한다).
- 웹 토큰은 아직 localStorage 에 있다(후속 과제 W2). 웹 토큰이 계정의 루트 권한이므로 디바이스 생성에는 10분 step-up 을 둔다.
- 피어 간 전송은 이번 범위에서 평문이며 피어 토큰(holder·scope·120초)으로 피해 범위를 제한한다.
