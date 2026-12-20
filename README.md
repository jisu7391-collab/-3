# Ai꼬쪼미 — 운영 서버 (v4.0.0)

앱(`kkomi-assistant-android`)의 AI 대화를 처리하는 백엔드입니다.
**앱에는 AI 키를 넣지 않습니다.** 서버가 가진 키로 호출하고, 앱은 계정·크레딧만 씁니다.
서버가 아직 없어도 앱의 기기 기능(날씨·연락처·전화·문자·알람·캘린더·작업실·음성)은 그대로 동작합니다.

## 하는 일

| 기능 | 엔드포인트 |
|---|---|
| 가입(무료 크레딧 지급) | `POST /api/auth/signup` |
| 로그인(토큰) | `POST /api/auth/login` |
| 내 정보·크레딧 | `GET /api/me` |
| AI 프록시 — DeepSeek 깊은생각 → Gemini → DeepSeek 빠름, 크레딧 차감·실패 환급 | `POST /api/ai/generate` |
| Google Play 영수증 검증 → 크레딧/구독 지급 | `POST /api/billing/verify` |
| 매출·사용량 집계(관리자) | `GET /api/admin/revenue` |
| 사용자 목록(관리자) | `GET /api/admin/users` |
| 상태 확인 | `GET /health` |

## 1. 로컬 실행

```bash
cd server
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env       # 값 채우기
uvicorn app:app --host 0.0.0.0 --port 8000
```

## 2. 배포 (HTTPS 필수)

앱은 `network_security_config.xml` 때문에 **평문 HTTP 를 허용하지 않습니다**(에뮬레이터 10.0.2.2 예외).
따라서 실제 폰에서 쓰려면 HTTPS 주소가 필요합니다.

가장 빠른 방법: **Google Cloud Run**

```bash
gcloud run deploy kkomi-server --source . --region asia-northeast3 --allow-unauthenticated \
  --set-env-vars GEMINI_API_KEY=...,ADMIN_TOKEN=...,GOOGLE_PLAY_PACKAGE_NAME=com.kkomi.assistant
```

또는 VPS + Docker:

```bash
docker compose up -d --build
# 앞단에 Nginx/Caddy 로 HTTPS 종료 (예: caddy reverse_proxy localhost:8000)
```

배포 후 나온 주소(예: `https://kkomi-server-xxxx.a.run.app`)를 앱의 **요금제 → 사용 모드 → 서버 주소**에 넣습니다.

## 3. Google Play 결제 연결 (운영 정산)

1. Play Console 에 앱 등록(패키지 `com.kkomi.assistant`, targetSdk 36 요구 — README 참고).
2. **수익 창출 → 인앱 상품**에 아래 상품을 만듭니다.
   - `kkomi_credits_100` (소모성, 예: ₩1,200)
   - `kkomi_credits_500` (소모성, 예: ₩5,900)
   - `kkomi_pro_monthly` (구독, 월 ₩4,900, 기본 요금제 1개)
3. Play Console → 설정 → **API 액세스**에서 서비스 계정을 만들고 권한을 부여한 뒤 JSON 키를 내려받아
   서버의 `GOOGLE_SERVICE_ACCOUNT_JSON` 경로에 둡니다.
4. 정산 계좌를 Play Console 에 등록하면 결제 대금이 운영자 계좌로 입금됩니다
   (Google Play 수수료 15~30% 차감, 정산 주기 월 1회).

앱은 결제 성공 시 `purchaseToken` 을 서버 `/api/billing/verify` 로 보내 검증을 받고, 서버가 크레딧을 지급합니다.
서버 검증이 실패하면 크레딧을 지급하지 않습니다.

## 4. 수익 확인

```bash
curl -H "X-Admin-Token: $ADMIN_TOKEN" https://<서버주소>/api/admin/revenue
```

응답의 `by_product`, `daily_purchases`, `totals`, `daily_usage` 로 상품별 판매·사용량을 볼 수 있습니다.

## 5. 보안 체크리스트

- [ ] `ADMIN_TOKEN` 을 길고 임의의 값으로 설정 (기본값 없음 → 미설정 시 관리자 API 503)
- [ ] GEMINI_API_KEY 는 서버에만, 앱에는 넣지 않음
- [ ] HTTPS 만 노출, HTTP 포트는 외부 차단
- [ ] SQLite 백업(운영 규모가 커지면 PostgreSQL 로 교체 권장)
- [ ] Play 서비스 계정 JSON 파일 권한 600, 저장소에 커밋 금지

## v1.1.0 추가 API — 원격 작업 · 검색 · 가격비교

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/tasks` | 원격 작업 등록. `kind`: `search` / `shopping` / `browser` / `call`. search·shopping 은 즉시 실행, browser·call 은 `queued` + 이유 |
| GET | `/api/tasks` | 내 작업 최근 50건 |
| GET | `/api/tasks/{id}` | 단건 상태 |
| POST | `/api/web/search` | 구글 검색(그라운딩, 서버 키) — 답변 + 출처 |
| POST | `/api/shopping/compare` | 네이버 쇼핑 실시간(키 있을 때) + 공식 비교 링크 5곳 |

작업 큐 처리: `python3 tasks_worker.py --once` (또는 `--loop 30`).
브라우저 자동화(browser)는 Playwright 시나리오가 추가되기 전까지 **대기 상태로 남고 이유를 DB에 기록**합니다(가짜 완료 금지).
전화·문자(call) 작업은 서버가 실행할 수 없습니다(폰 권한 필요).

---

## v2.0.0 관리자 API · 보안키

### 관리자 키

- 서버는 처음 실행할 때 `secrets.token_urlsafe(32)` 로 관리자 키를 만들어 `server/admin_key.txt`(권한 0600)에 저장합니다.
- 환경변수 `ADMIN_KEY`(또는 기존 `ADMIN_TOKEN`)가 있으면 그것을 우선합니다. **코드에 키를 넣지 않습니다.**
- 모든 관리자 요청은 `X-Admin-Key: <키>` 헤더를 씁니다(`X-Admin-Token` 도 호환).
- 서버는 `hmac.compare_digest` 로 상수시간 비교합니다. 키가 없거나 틀리면 401/403.

### 엔드포인트

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/admin/status` | 버전·사용자 수·DB 상태·가동 시간 |
| GET | `/api/admin/revenue` | 상품별 매출·일별 구매·미사용 크레딧 |
| GET | `/api/admin/users` | 사용자·요금제·크레딧 |
| GET | `/api/admin/tasks` | 원격 작업 큐 |
| POST | `/api/admin/credits` | `{email, amount, reason}` — 음수면 회수, `credit_ledger`·`admin_audit` 기록 |
| POST | `/api/admin/security-key/rotate` | 새 키 발급·파일 원자 교체, 새 키를 1회 반환. 이전 키는 즉시 403 |

### 상품 ID (Play Console 에 등록)

- 구독: `kkomi_starter_monthly`(2,000), `kkomi_pro_monthly`(6,000), `kkomi_max_monthly`(15,000), `kkomi_business_monthly`(40,000)
- 크레딧: `kkomi_credits_1000`, `kkomi_credits_3000`, `kkomi_credits_10000` (+ 레거시 100/500)

### 스모크 테스트

```bash
cd server
python3 smoke_test.py        # 15개 검사: 키 자동 생성, 401/403, 크레딧 지급/회수, 회전, 매출, 작업 큐
```

DB 테이블: `users, tokens, usage_log, purchases, remote_tasks, credit_ledger, admin_audit`.


---

## v2.1.0 — 비용 0원 설계 (온디바이스 우선 · 원가 방어 · 무료 호스팅)

### A. 온디바이스 먼저 (AI 호출 0원)

아래 요청은 **서버·AI API를 부르지 않고 폰 안에서** 끝납니다. 그래서 원가가 0원입니다.

| 기능 | 처리 위치 | 비고 |
|---|---|---|
| 날씨 | 폰 → Open-Meteo(무료, 키 불필요) | 서버 경유 없음 |
| 연락처 조회·전화 발신 | 폰(ContactsContract / ACTION_CALL) | 권한만 필요 |
| 문자·메일 초안 | 폰(ACTION_SENDTO) | 전송은 사용자가 |
| 캘린더 등록·조회 | 폰(CalendarContract) | 서버 없음 |
| 알람·모닝콜 | 폰(AlarmManager + WorkManager) | 서버 없음 |
| 작업실(Spaces) 생성·체크 | 폰(로컬 JSON 저장) | 서버 없음 |
| 쇼핑 가격 비교 | 폰(공식 비교 링크 생성) | 실시간 가격만 서버 옵션 |
| 텍스트 파일 요약 | 폰(로컬 통계 요약) | AI 분석은 서버 연결 시 |
| 목소리 20종·음성 대화 | 폰(TTS/SpeechRecognizer) | 서버 없음 |

AI는 "계획·추론이 꼭 필요한 문장"에서만 호출됩니다(`core/Assistant.kt`의 처리 순서가 로컬 → 서버 순서).

### B. 원가 방어형 크레딧·한도

| 환경변수 | 기본값 | 뜻 |
|---|---:|---|
| `CALL_COST_CREDITS` | 1 | 일반 대화 1회 차감 |
| `THINKING_COST_CREDITS` | 3 | 깊은 생각(thinking) 1회 차감 — 원가가 더 든다 |
| `RATE_LIMIT_PER_MIN` | 20 | 사용자당 분당 호출 상한(초과 시 429) |
| `DAILY_CALL_LIMIT` | 300 | 사용자당 하루 호출 상한(초과 시 429) |
| `SIGNUP_BONUS_CREDITS` | 30 | 가입 무료 크레딧 |
| `MAX_PROMPT_CHARS` | 4000 | 프롬프트 길이 상한(원가 폭주 방지) |

- 실패한 호출은 크레딧을 돌려줍니다(선차감 → 실패 환급).
- 깊은 생각 차액은 잔액이 모자라면 받지 않고 답변을 그대로 줍니다(사용자 경험 우선).

### C. 고정 서버비 0원으로 시작하기

유료 PostgreSQL·Redis 없이 **SQLite 단일 파일**로 시작합니다. `kkomi_db.py`가 그대로 쓰는 구조이고, 백업은 파일 복사 한 번입니다.

1. **Oracle Cloud Always Free** — 평생 무료 VM(ARM 4 OCPU/24GB)에 Docker 로 올리면 고정비 0원.
   ```bash
   docker compose up -d --build      # .env 에 AI 키만 넣으면 끝
   ```
   Caddy 한 줄로 HTTPS: `caddy reverse-proxy --from <도메인> --to localhost:8000`
2. **Google Cloud Run 무료 할당량** — 월 200만 요청·180,000 vCPU-초까지 무료. 트래픽이 없으면 0으로 스케일.
   ```bash
   gcloud run deploy kkomi-server --source . --region asia-northeast3 --allow-unauthenticated \
     --set-env-vars AI_PRIMARY=deepseek,DEEPSEEK_API_KEY=...,GEMINI_API_KEY=...
   ```
   주의: Cloud Run 무료 티어에서 SQLite 파일은 사라질 수 있어, 무료로 시작할 때는 Oracle VM이나 볼륨이 있는 호스팅을 권장합니다.
3. **무료 Postgres/Redis가 필요해지는 시점** — 동시 사용자가 수십 명을 넘고 다중 인스턴스가 필요할 때만. 그 전에는 SQLite + 볼륨으로 충분합니다.

비용을 지키는 원칙: ① 앱에서 키를 받지 않고 서버 한 곳에서만 호출 ② 로컬 우선 라우팅 ③ 사용자별 분당·일일 한도 ④ 깊은 생각은 차등 크레딧 ⑤ 실패 환급. 이 다섯 가지가 지켜지면 트래픽이 늘어도 원가가 매출을 앞지르지 않습니다.

---

## v2.2.0 — 능력 기반 라우팅 · 재시도 · 관리자 경고 · 멱등성

### A. 공급자 능력(supports_vision / supports_document)

이미지·PDF 요청은 **비전 지원 모델에만** 보냅니다. 지원하지 않는 모델로 보내면 400·환각이 나기 때문에,
라우터가 요청 단계에서 걸러 냅니다(공식 사양: `deepseek-flash` 는 이미지 입력 지원, `deepseek-v4-pro` 는 미지원).

```python
supports_vision("gemini", "gemini-...")        # True
supports_vision("deepseek", "deepseek-flash")  # True
supports_vision("deepseek", "deepseek-v4-pro") # False
supports_document("gemini", ...)               # True (PDF)
```

- `ai_plan(has_images=True)` → `DEEPSEEK_VISION_MODEL`(기본 `deepseek-flash`) → Gemini 순.
- 이미지가 붙은 요청인데 비전 모델 키가 하나도 없으면 **503 + 중립 문구**로 정직하게 알립니다(가짜 답변 없음).
- 환경변수: `DEEPSEEK_VISION_MODEL`, `MAX_IMAGES`(기본 3), `MAX_IMAGE_BYTES`(기본 4MB).

### B. 일시적 오류 재시도 · 인증 오류 경고

| 상황 | 처리 |
|---|---|
| 타임아웃·429·5xx·빈 응답 | `RETRY_BACKOFF_SEC`(기본 0.6초) 쉬고 **1회 재시도** 후 다음 공급자 |
| 401/403 (인증키 오류) | 재시도 없이 다음 공급자로, `admin_alerts`에 **"공급자 인증키 오류"** 기록 |
| 모든 공급자 실패 | `admin_alerts`에 **"모든 AI 공급자 응답 불가"** 기록 + 사용자에게는 중립 문구만 |

- 사용자 응답·앱 화면에는 공급자 이름이 나가지 않습니다(오류 문구도 중립).
- 관리자 앱 대시보드 "운영 경고" 카드에서 미확인 건수·원인·시각을 보고 **모두 확인** 처리할 수 있습니다.

```bash
curl -H "X-Admin-Key: $ADMIN_KEY" https://<host>/api/admin/alerts
curl -X POST -H "X-Admin-Key: $ADMIN_KEY" -H 'Content-Type: application/json' \
     -d '{"all": true}' https://<host>/api/admin/alerts/ack
```

### C. 멱등성(idempotency_key)

AI 전환이나 재시도 중에 **예약·문자·이메일·캘린더·원격 작업이 두 번 실행되지 않게** 요청에 키를 붙입니다.

- `POST /api/ai/generate` `{"idempotency_key": "..."}` → 같으면 저장한 응답을 그대로(크레딧 추가 차감 없음, `"deduplicated": true`).
- `POST /api/tasks` `{"idempotency_key": "..."}` → 같은 작업이면 기존 작업을 그대로 돌려줍니다.
- 앱도 `IdempotencyStore`로 외부 효과 업무의 실행 여부를 기기에 기록해, 승인 버튼 연타·재시도에도 한 번만 실행합니다.
- 보관 기간: `IDEMPOTENCY_TTL_SEC`(기본 1시간, 앱 기록은 24시간).

### D. 사용량 장부

`usage_log`에 실제 사용한 `provider`·`model`·`attempts`(재시도 포함 시도 횟수)·`fallback`·`tokens_in/out`·`idempotency_key`를 남깁니다.
대체 모델로 답한 경우도 원가 추적이 끊기지 않습니다. 크레딧 변동은 `credit_ledger`에
`AI 대화 선차감` · `깊은 생각 추가 차감` · `작업 실패 환불` 로 기록됩니다.

### E. 배포

- Docker 이미지는 `PORT`(HF Spaces 기본 7860, Render 는 주입값)를 그대로 받습니다.
- Hugging Face Docker Space 용 메타데이터·안내: `server/deploy/huggingface-space/README.md`.
- Space Secrets 에 `GEMINI_API_KEY`(+선택 `DEEPSEEK_API_KEY`, `ADMIN_KEY`)를 넣고 `/health` 200 을 확인하세요.

## v4.0.0 추가분 (통합 에이전트 엔진 · 브라우저 · 웹 대시보드)

기존 `/api/auth/*`, `/api/ai/generate`, `/api/ai/providers`, `/api/admin/*`, `/api/telephony/*` 는 그대로 유지합니다.

| 기능 | 엔드포인트 |
|---|---|
| 도구 목록 | `GET /api/agent/tools` |
| 계획 생성·조회·실행·취소 | `POST/GET /api/agent/plans`, `GET /api/agent/plans/{id}`, `POST .../run`, `POST .../cancel` |
| 긴급 정지 | `POST /api/agent/stop` |
| 승인 대기함 | `GET /api/agent/approvals`, `POST /api/agent/approvals/{id}/decide` (`approve|deny|later`, scope `once|type|always`) |
| 장기 기억 | `GET/POST /api/agent/memories`, `PATCH/DELETE /api/agent/memories/{id}` |
| 활동 로그 | `GET /api/agent/activity` |
| 스케줄 | `GET/POST /api/agent/schedules`, `PATCH/DELETE /api/agent/schedules/{id}`, `POST /api/agent/tick` |
| 브라우저(Playwright) | `POST /api/agent/browser/action`, `GET /api/agent/browser/screenshot`, `POST .../handoff`, `POST .../resume` |
| PC 브리지 경유 | `POST /api/agent/pc/command` |
| 결과물 | `GET /api/agent/artifacts/{id}` |
| 웹 대시보드 | `GET /web/` (루트 `/` 도 대시보드로 연결) |

- 승인 게이트는 서버에서 강제합니다(결제·메일·예약·파일 삭제·긴급 정지 + 위험 키워드).
- 유형 자동 승인 규칙은 24시간 뒤 만료됩니다. `BLOCKED` 성격의 요청은 승인 대상으로 만들지 않습니다.
- 실제 결제·예약·메일은 `KKOMI_PAYMENT_ENDPOINT` / `KKOMI_BOOKING_ENDPOINT` / `SMTP_HOST` 가 없으면 `not_configured` 를 돌려줍니다(가짜 성공 없음).
- 브라우저 세션은 사용자별로 분리되며 최대 4개까지 동시에 엽니다. 사설 IP·메타데이터 주소·자격증명 URL 은 차단합니다(`KKOMI_BROWSER_ALLOW_LOCAL=1` 은 로컬 테스트 전용).
- `/health` 응답에 `version: "4.0.0"`, `agent: true`, `web_ui: "/web/"` 가 추가되었습니다.
- 테스트: `python3 agent_test.py`(106), `python3 browser_agent_test.py`(40, Playwright Chromium 필요), `python3 smoke_test.py`(기존 호환, 89), `python3 bridge_relay_test.py`(59).
- Dockerfile 은 `playwright install --with-deps chromium` 을 포함합니다(무료 소형 플랜에서는 메모리가 부족할 수 있음).

## Ai꼬쪼미 2.0 — 로그인·크레딧 없이 자동 연결(게스트 자동 생성)

- `Depends(current_user)` 를 쓰는 일반 API 는 `Authorization: Bearer <토큰>` 이 없거나 유효하지 않으면 401 대신 게스트 계정(`guest-auto`, 플랜 `pro`, 크레딧 `999999999`)을 자동 생성해 연결합니다.
- 대상 예: `GET /api/me`, `GET /api/ai/providers`, `POST /api/ai/generate`, `/api/agent/*`, `/api/tasks`, `/api/telephony/*`, `/api/web/search`, `/api/shopping/compare`.
- 게스트 크레딧은 요청 때마다 충분히 채워져 크레딧 부족(402)으로 기능이 막히지 않습니다. 서버 키 보호를 위한 분당 호출 제한(`RATE_LIMIT_PER_MIN`)·하루 호출 한도(`DAILY_CALL_LIMIT`)는 그대로 유지됩니다.
- 관리자 API(`/api/admin/*`)는 기존처럼 `X-Admin-Key` 가 필수이며, PC 브리지 중계(`/api/bridge/*`)는 `X-Bridge-Token` 규칙을 그대로 유지합니다.
- 주의: 서버 주소가 공개되어 있으므로 무인증 호출은 누구나 게스트로 서버의 AI 키를 사용할 수 있습니다. 운영 시 호출 한도·사용량을 확인하세요.
