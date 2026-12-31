# StardustFS 아키텍처

## 개요

StardustFS는 여러 디바이스의 스토리지를 하나의 가상 파일서버로 묶는 암호화 분산
파일시스템이다. 사용자는 같은 계정의 여러 PC/Linux에 분산된 스토리지를 단일
네임스페이스로 업로드/다운로드한다.

접근 계층은 FTP 유사 CLI다(MVP10 피벗). 과거의 WebDAV 실시간 마운트는 제거되었다.
파일은 클라이언트에서 AES-256-GCM으로 암호화되어 각 디바이스의 스토리지에
저장되고, 메타데이터는 중앙 서버를 통해 디바이스 간 동기화된다. 디바이스 간 파일
전송은 P2P(직접 연결 또는 서버 릴레이)로 이뤄진다.

핵심 보안 원칙(zero-knowledge): 서버는 파일 내용과 메타데이터 내용을 보지 못한다.
서버가 다루는 것은 암호화된 불투명 blob과 정수 version, 그리고 라우팅/인증에 필요한
최소 정보뿐이다.

## 프로세스 구조 (daemon + CLI)

같은 설정(config + metadata_db)을 공유하는 두 종류의 프로세스가 있다.

```
┌─────────────────────────┐     ┌─────────────────────────┐
│  stardustfs daemon       │     │  stardustfs <cmd>        │
│  (상주, 온라인 피어)      │     │  (단발 CLI)              │
│  - device 등록/heartbeat │     │  - ls/df/status         │
│  - P2P 서버 + 릴레이 워커 │     │  - put/get/rm/mkdir/... │
│  - 주기/롱폴 메타 동기화  │     │  - devices/login/logout │
└───────────┬─────────────┘     └───────────┬─────────────┘
            │   메타데이터 SQLite (WAL, 동시 접근)   │
            └───────────────┬───────────────────────┘
                            ▼
                  {metadata_db} (.credentials/.daemon/.syncstate)
```

- daemon(`stardustfs.py daemon`): 이 device를 온라인 피어로 유지한다. device 등록,
  P2P 서버, 릴레이 워커, heartbeat, 주기/version 롱폴 동기화를 수행한다. 생존·종료는
  제어 파일 기반 라이프사이클(start/status/stop)로 관리한다(POSIX 시그널 비의존).
- CLI(`stardustfs.py <cmd>`): 단발 명령. 로컬 명령(ls/df/status)은 서버 없이 동작하고,
  온라인 명령(devices/get/put 등)은 저장된 토큰으로 서버에 접근한다. CLI는 device를
  재등록하지 않고(daemon이 소유), 메타데이터 DB를 WAL로 daemon과 공유한다.

## 클라이언트 핵심 컴포넌트 (stardustlib/)

- `storage_pool.py`: 스토리지 풀 통합. 파일 읽기/쓰기 라우팅의 중심.
  `read_file`은 metadata의 device_id로 로컬/원격을 분기한다(원격은 P2P/릴레이 fetch
  후 로컬 복호화). `write_file`은 로컬 소유는 덮어쓰기, 원격 소유는 소유권 이전
  (takeover) + orphan GC.
- `metadata_store.py`: SQLite 메타데이터(SQLCipher 가능 시 암호화, 아니면 평문 폴백).
  WAL 모드. files 테이블에 device_id/version/sync_status/deleted(tombstone).
- `storage_source.py`: `DirectorySource`/`LoopbackSource`(로컬) + `is_remote` 속성.
  LoopbackSource는 `<path>.d/` 동반 디렉토리에 `<hex32>_<name>`으로 저장.
- `remote_source.py`: 원격 디바이스 프록시. 전용 백그라운드 이벤트 루프에서 P2P
  직접 연결 + 실패 시 릴레이 fallback. 동기 메서드로 자가 브리지.
- `p2p_server.py` / `relay_client.py` / `relay_worker.py`: P2P 서버와 서버 경유 릴레이.
- `sync_client.py`: 메타데이터 동기화(주기 폴링 + version 롱폴 + CAS + orphan GC).
- `device_manager.py`: device 등록/heartbeat/UPnP/reflexive 공인 IP 보정.
- `auth_client.py` + `credential_store.py`: 토큰 인증. 토큰을 자격증명 저장소
  (`{metadata_db}.credentials.json`, 소유자 전용)에 영속화하고 만료 전 자동 갱신.
- `daemon.py`: daemon 라이프사이클(제어 파일 + 정지 센티넬 + heartbeat).
- `cli/`: 단발 명령 디스패처/세션/명령/출력 포매터.
- 리플리케이션(MVP3): `chunker.py`(암호문 4MiB 청크 split/join), `parity_store.py`
  (호스트 역할 — 타 사용자 청크 암호문 보관·쿼터·소유자 인가), `replication_manager.py`
  (replicate/recover/ensure_replicas), `holepunch.py`(UDP 동시 오픈). P2P
  `/p2p/replica_{store,fetch,delete}`는 교차 사용자 토큰을 검증하되 소유자=요청자
  인가는 ParityStore가 청크 단위로 집행.

## 중앙 서버 (별도 저장소 ../stardustfs-server, FastAPI)

- 인증(security-hardening, 서버·클라이언트 동시 배포): 토큰은 `aud` 로 종류가 나뉜다.
  웹 세션(`aud=web`, access 15분 + refresh 30일, `auth_time`·`tv` 클레임)은 `/auth/login`·
  OAuth 가 발급하고, 기기(`aud=device`, `device_id`, refresh 90일이며 회전마다 연장)는
  `/enroll`(등록 코드 교환)과 `/auth/device-migrate`(기존 클라이언트 1회 이행, Legacy
  refresh 만 받음)가 발급한다. 피어 위임 토큰(`aud=p2p`, holder·scope 에 묶인 120초)은
  `/auth/peer-token` 이 발급하고 `/auth/verify` 가 검증한다. `aud` 없는 컷오버 이전
  토큰은 모든 API 에서 401 `legacy_token_retired` 다. 엔드포인트별 허용 audience 는
  `app/routers/` 의 `require(...)` 의존성이 집행하고(매트릭스는
  `.kiro/specs/security-hardening/design.md` 3.3) 오류 본문은 `{detail, code}` 다.
  `/auth/refresh`·`/auth/logout`(자기 refresh)·`/auth/logout-all`(웹 전용: 모든 refresh
  폐기 + `token_version` 증가 + 모든 기기 폐기)이 세션을 관리한다. `/auth/me`(웹 전용)는
  이메일과 재로그인까지 남은 시간을 준다.
- device: 웹이 `POST /devices` 로 등록 대기 기기와 1회용 등록 코드(10분, 웹 로그인 10분
  이내만)를 만들고, 기기는 코드를 `/enroll` 로 교환한다. `/devices/{id}/revoke`(폐기,
  복제 레지스트리 보존), `/devices/{id}/enrollment-code`(재등록 코드, 같은 device_id
  복구, 웹이 `GET` 으로 waiting/enrolled/expired 를 확인). 기기는 자기 device_id 에 대해서만 heartbeat·소스·호스팅·공유를 쓴다. UDP
  랑데부도 기기 토큰의 device_id 와 메시지 device_id 가 같아야 한다. 릴레이 요청자
  신원(`requester_user_id/device_id`)은 서버가 토큰으로 채운다.
- 메타데이터 백업/동기화: 암호화 blob 또는 records 모드(사용자별 첫 쓰기로 고정, 단일
  `metadata_version` 카운터). 모든 쓰기는 조건부(CAS)다: blob 은 `X-Base-Version` 필수
  (없으면 428, `0` 은 생성 전용), 최근 20개 보관·`GET /sync/metadata?version=N`·
  `/sync/metadata/versions`, records 는 직전 행을 이력에 보존하고
  `/sync/metadata/records/snapshot?version=V` 로 시점 복원.
- key 백업: 마스터키를 key_password로 암호화한 v2 형식(`SDKB` 헤더) blob 보관
  (zero-knowledge). 쓰기는 `If-None-Match: *`(생성) 또는 `If-Match: "<sha256>"`(교체)
  뿐이고(없으면 428), 교체 시 직전 blob 을 `key_backups_history` 에 남긴다. v1(헤더
  없는 76바이트)은 읽기 전용이며 승격은 클라이언트가 한다.
- 라우팅/릴레이: 디바이스 접속 주소 조회, 직접 연결 불가 시 HTTP 롱폴 릴레이.
- 컷오버 운영: 이행 요청·Legacy 토큰 거부 건수는 INFO 로그(`Cutover:`)로 집계한다.
  이행 요청이 사라지면 `STARDUST_DEVICE_MIGRATE_ENABLED=false` 로 끈다. 절차와 DB 리허설은
  [docs/security-hardening-cutover.md](./docs/security-hardening-cutover.md).
- 참고: `.kiro/specs/mvp2-central-server` 의 인증·기기 등록 서술(클라이언트 자기 등록
  `POST /devices` upsert, 계정 토큰 하나로 모든 API, 무조건 덮어쓰는 `PUT /sync/key`·
  `PUT /sync/metadata`)은 이 보안 보완으로 대체되었다. 해당 spec 은 이력 문서로 남기고
  현재 동작은 `.kiro/specs/security-hardening` 과 이 문서를 따른다.
- 리플리케이션 제어 평면: `/replication/*`(청크 레지스트리·배치·카피 위치·건강성),
  chunks/replicas/hosting 테이블. 카피 위치는 `(holder_device_id, source_id)` 단위로
  세고(같은 기기의 다른 소스를 구분), 배치 가용량은 서버가 정한 호스팅 상한
  (`quota_bytes`) − 사용량(`hosted_bytes`)이다(제공 용량 비율 예약은 폐기). 등록 대기·
  폐기 기기는 배치 후보에서 제외된다.
  위치/크기/회계 메타데이터만 저장(내용·키 미저장). UDP 랑데부(`rendezvous.py`,
  옵트인)로 홀펀칭 보조.

## 데이터 흐름

### 업로드 (put)
1. CLI가 로컬 파일을 읽는다.
2. `write_file` → AES-256-GCM 암호화 → 소스 선택 후 저장 → 메타데이터 등록(pending).
3. `upload_metadata`로 암호화된 메타데이터 blob을 서버에 업로드(CAS).

### 다운로드 (get)
1. `read_file`가 metadata의 device_id로 소유 device 판정.
2. 로컬 소유면 로컬 소스에서 읽고, 원격 소유면 remote_source가 P2P(실패 시 릴레이)로
   암호문을 fetch.
3. 로컬 encryption_engine으로 복호화(같은 계정 = 같은 master_key) 후 로컬 파일 저장.

### 동기화
- daemon이 version 롱폴로 변경을 즉시 감지해 다운로드·병합하고, 주기 폴링을
  안전망으로 둔다. 삭제는 tombstone으로 전파되고 만료 tombstone은 GC된다.

### 리플리케이션 (backup/restore/heal)
- backup: 평문을 AES-256-GCM으로 자체 포함 암호문 blob으로 암호화 → 4MiB 청크 분할
  → 청크 등록 + 서버 배치(placement) → 각 청크를 ≥3 홀더의 ParityStore에 직접 push →
  레지스트리 확정. ≥3 확보 시 replicated, 아니면 pending(경고). file_ref/chunk_id는
  가상경로 SHA-256(서버에 경로 비노출).
- restore: 서버에서 청크 목록 조회 → 청크별 온라인·도달 가능한 홀더에서 fetch(스웜) →
  결합 → 복호화 → 로컬 복원. 도달 불가 청크가 있으면 누락 chunk_id 명시 에러.
- heal: 청크별 online 복제 수가 부족하면 온라인 홀더에서 받아(불변 청크) 새 홀더로
  복사. 호스트는 키가 없어 청크를 복호화할 수 없다.

## 설계 결정 (요약)

- zero-knowledge 유지: 서버는 암호문 + version 정수만.
- 같은 유저 디바이스 간만 P2P/릴레이 허용. 교차 사용자 평문 공유는 폐기.
- 클라이언트 구동 중에만 파일 접근 가능(오프라인 device는 변경 불가) → 소유권 이전
  충돌 없음.
- 실패 시 graceful 건너뛰기 금지: 오프라인/용량부족 등은 규격 에러/종료 코드로 반환.

상세 현황·작업 규칙은 [HANDOVER.md](./HANDOVER.md), 제품 방향은 [ROADMAP.md](./ROADMAP.md)
참조.
