"""서버 스모크 테스트 — 관리자 보안키·크레딧·상태·회전.

실행: python3 server/smoke_test.py
외부 의존성(Play 검증·Gemini)은 호출하지 않는다.
"""
import os
import sys
import tempfile
from pathlib import Path

# DB·키 파일을 임시 폴더로 옮겨 실제 운영 데이터를 건드리지 않는다.
sys.path.insert(0, str(Path(__file__).resolve().parent))
tmp = Path(tempfile.mkdtemp(prefix="kkomi_smoke_"))
import kkomi_db

kkomi_db.DB_PATH = tmp / "kkomi.db"

import app as server

server.ADMIN_KEY_FILE = tmp / "admin_key.txt"
os.environ.pop("ADMIN_KEY", None)
os.environ.pop("ADMIN_TOKEN", None)
server.ADMIN_TOKEN = ""

from fastapi.testclient import TestClient

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" " + detail if detail else ""))
    if not cond:
        failures.append(name)


with TestClient(server.app) as client:
    # 1) 헬스
    r = client.get("/health")
    check("health", r.status_code == 200, str(r.json()))

    # 2) 관리자 키 없이 접근 → 401
    r = client.get("/api/admin/status")
    check("admin requires key", r.status_code == 401, str(r.status_code))

    # 3) 키 파일 자동 생성 확인
    key = server.ADMIN_KEY
    check("admin key auto generated", len(key) >= 32, f"len={len(key)}")
    check("admin key file written", server.ADMIN_KEY_FILE.exists())

    headers = {"X-Admin-Key": key}

    # 4) 잘못된 키 → 403 (상수시간 비교)
    r = client.get("/api/admin/status", headers={"X-Admin-Key": key[:-1] + "x"})
    check("wrong key rejected", r.status_code == 403, str(r.status_code))

    # 5) 상태
    r = client.get("/api/admin/status", headers=headers)
    check("admin status", r.status_code == 200 and r.json()["ok"], str(r.json())[:120])

    # 6) 가입 → 크레딧 조정
    email = "smoke@example.com"
    r = client.post("/api/auth/signup", json={"email": email, "password": "smoke-pass-1", "display_name": "스모크"})
    check("signup", r.status_code in (200, 201), str(r.status_code) + " " + r.text[:120])

    r = client.post(
        "/api/admin/credits",
        headers=headers,
        json={"email": email, "amount": 500, "reason": "스모크 지급"},
    )
    body = r.json() if r.status_code == 200 else {}
    check("credit grant", r.status_code == 200 and body.get("credits", 0) >= 500, str(body)[:120])

    r = client.post(
        "/api/admin/credits",
        headers=headers,
        json={"email": email, "amount": -100, "reason": "스모크 회수"},
    )
    check("credit revoke", r.status_code == 200, str(r.json())[:120] if r.status_code == 200 else str(r.status_code))

    # 7) 원격 작업 큐 조회
    r = client.get("/api/admin/tasks", headers=headers)
    check("admin tasks", r.status_code == 200 and "tasks" in r.json(), str(r.status_code))

    # 8) 사용자 목록에 방금 가입한 계정
    r = client.get("/api/admin/users", headers=headers)
    users = r.json().get("users", []) if r.status_code == 200 else []
    check("admin users", any(u.get("email") == email for u in users), f"{len(users)} users")

    # 9) 키 회전 → 새 키로만 접근 가능
    r = client.post("/api/admin/security-key/rotate", headers=headers)
    new_key = r.json().get("admin_key", "") if r.status_code == 200 else ""
    check("key rotate", r.status_code == 200 and len(new_key) >= 32)

    r_old = client.get("/api/admin/status", headers=headers)
    r_new = client.get("/api/admin/status", headers={"X-Admin-Key": new_key})
    check("old key rejected after rotate", r_old.status_code == 403, str(r_old.status_code))
    check("new key works", r_new.status_code == 200, str(r_new.status_code))

    # 10) 매출 집계(구매 없음 → 0건이어도 200)
    r = client.get("/api/admin/revenue", headers={"X-Admin-Key": new_key})
    check("admin revenue", r.status_code == 200, str(r.status_code))

print()

# 11) AI 폴백 우선순위·DeepSeek 파싱 (네트워크 없이 순수 함수만 검증)
server.DEEPSEEK_API_KEY = "test-deepseek-key"
server.GEMINI_API_KEY = "test-gemini-key"
server.AI_PRIMARY = "deepseek"
server.RETRY_BACKOFF_SEC = 0.0  # 테스트에서는 기다리지 않는다
order = [f"{s['provider']}:{s['model']}" for s in server.ai_plan()]
check(
    "ai order deepseek first",
    order == ["deepseek:deepseek-flash", "gemini:gemini-3.5-flash-lite", "deepseek:deepseek-flash"],
    str(order),
)
server.AI_PRIMARY = "gemini"
order_g = [f"{s['provider']}:{s['model']}" for s in server.ai_plan()]
check("ai order gemini first", order_g[0].startswith("gemini:"), str(order_g))
server.AI_PRIMARY = "deepseek"

payload = server.deepseek_payload("deepseek-flash", [{"role": "user", "content": "hi"}], 0.7, 128, "enabled")
check("thinking mode drops temperature", "temperature" not in payload, str(sorted(payload.keys())))
check("thinking mode requests thinking", payload.get("thinking") == {"type": "enabled"}, str(payload.get("thinking")))
payload_chat = server.deepseek_payload("deepseek-flash", [{"role": "user", "content": "hi"}], 0.7, 128, None)
check("plain mode keeps temperature", payload_chat.get("temperature") == 0.7, str(payload_chat.get("temperature")))
check("legacy reasoner name normalized", server.normalize_deepseek_model("deepseek-reasoner") == ("deepseek-flash", "enabled"), str(server.normalize_deepseek_model("deepseek-reasoner")))
check("legacy chat name normalized", server.normalize_deepseek_model("deepseek-chat") == ("deepseek-flash", "disabled"), str(server.normalize_deepseek_model("deepseek-chat")))
check("payload has stream false", payload.get("stream") is False)

parsed = server.parse_deepseek(
    {
        "choices": [
            {
                "message": {"content": "최종 답변", "reasoning_content": "생각 과정 " * 5},
                "finish_reason": "stop",
            },
        ],
    },
)
check("deepseek uses content", parsed["text"] == "최종 답변", parsed["text"])
check("deepseek reasoning not merged", "생각 과정" not in parsed["text"])
check("deepseek reasoning length kept", parsed["reasoning_chars"] == len(("생각 과정 " * 5).strip()), str(parsed["reasoning_chars"]))
check("deepseek finish reason", parsed["finish_reason"] == "stop")

msgs = server.gemini_to_messages(
    [
        {"role": "user", "parts": [{"text": "안녕"}]},
        {"role": "model", "parts": [{"text": "네"}]},
        {"role": "user", "parts": [{"text": "오늘 날짜"}]},
    ],
    system="시스템 지시",
)
check("gemini->messages roles", [m["role"] for m in msgs] == ["system", "user", "assistant", "user"], str(msgs))
check("gemini->messages system first", msgs[0]["content"] == "시스템 지시")

server.DEEPSEEK_API_KEY = ""
order_no_ds = [f"{s['provider']}:{s['model']}" for s in server.ai_plan()]
check("no deepseek key -> gemini only", order_no_ds == ["gemini:gemini-3.5-flash-lite"], str(order_no_ds))
server.DEEPSEEK_API_KEY = "test-deepseek-key"

now_ts = 1_000_000.0
check("rate ok empty", server.rate_ok([], now_ts))
check("rate blocks burst", not server.rate_ok([now_ts - 1] * server.RATE_LIMIT_PER_MIN, now_ts))
check("rate ignores old calls", server.rate_ok([now_ts - 120] * server.RATE_LIMIT_PER_MIN, now_ts))
check("thinking costs more", server.cost_for({"thinking": "enabled"}) == server.THINKING_COST, str(server.cost_for({"thinking": "enabled"})))
check("plain chat cost", server.cost_for({"thinking": ""}) == server.CALL_COST, str(server.cost_for({"thinking": ""})))

# 12) 멀티 AI 무음 릴레이: 1순위 429 → 2순위 503 → 3순위 200 (사용자 경고 0건)
import asyncio

async def _relay_test():
    calls = []

    async def first_429(*a, **k):
        calls.append("first")
        return {"ok": False, "text": "", "sources": [], "status": 429, "kind": "transient", "detail": "deepseek 429: rate limit"}

    async def second_503(*a, **k):
        calls.append("second")
        return {"ok": False, "text": "", "sources": [], "status": 503, "kind": "transient", "detail": "gemini 503: overloaded"}

    async def third_200(*a, **k):
        calls.append("third")
        return {"ok": True, "text": "꼬미 답변입니다.", "sources": [], "status": 200, "kind": "", "detail": "", "tokens_in": 10, "tokens_out": 5}

    server.DEEPSEEK_API_KEY = "k1"
    server.GEMINI_API_KEY = "k2"
    server.GROQ_API_KEY = "k3"
    server.OPENROUTER_API_KEY = ""
    server.MISTRAL_API_KEY = ""
    server.AI_PRIMARY = "deepseek"
    orig = (server._deepseek_once, server._gemini_once, server._compat_once)
    server._deepseek_once = first_429
    server._gemini_once = second_503
    server._compat_once = third_200
    try:
        result = await server.ai_generate([{"role": "user", "parts": [{"text": "안녕"}]}])
    finally:
        server._deepseek_once, server._gemini_once, server._compat_once = orig
    return result, calls

relay, relay_calls = asyncio.run(_relay_test())
check("relay reaches third provider", relay["ok"] and relay["text"] == "꼬미 답변입니다.", str(relay)[:160])
# 일시적 오류는 공급자당 1회 백오프 재시도 후 다음 공급자로 넘어간다.
check("relay retries once per provider", relay_calls == ["first", "first", "second", "second", "third"], str(relay_calls))
check("relay silent to user", relay["detail"] == "" and "deepseek" not in relay["text"] and "gemini" not in relay["text"], str(relay.get("detail")))
check("relay marks fallback internally", relay["fallback"] is True)

r_json = None
with TestClient(server.app) as c2:
    r_json = c2.get("/health").json()
check("health exposes ai order", "ai_order" in r_json and "deepseek_key" in r_json, str(r_json)[:160])

# 13) 능력 기반 라우팅 — 비전 지원 여부
check("vision: deepseek-v4-pro 없음", not server.supports_vision("deepseek", "deepseek-v4-pro"))
check("vision: deepseek-flash 있음", server.supports_vision("deepseek", "deepseek-flash"))
check("vision: gemini 있음", server.supports_vision("gemini", server.GEMINI_MODEL_DEFAULT))
check("vision: groq 없음", not server.supports_vision("groq", "llama-3.3-70b-versatile"))
check("vision: mistral 없음", not server.supports_vision("mistral", "mistral-small-latest"))
check("document: gemini 만", server.supports_document("gemini", "x") and not server.supports_document("deepseek", "deepseek-flash"))

vision_order = [f"{s['provider']}:{s['model']}" for s in server.ai_plan(has_images=True)]
check(
    "vision plan keeps only vision models",
    all(s["vision"] for s in server.ai_plan(has_images=True)) and vision_order[0] == "deepseek:deepseek-flash",
    str(vision_order),
)
server.DEEPSEEK_VISION_MODEL = "deepseek-v4-pro"  # 비전 미지원 모델을 지정해도 걸러져야 한다
vision_pro_only = [s["model"] for s in server.ai_plan(has_images=True) if s["provider"] == "deepseek"]
check("vision plan drops non-vision deepseek model", "deepseek-v4-pro" not in vision_pro_only, str(vision_pro_only))
server.DEEPSEEK_VISION_MODEL = "deepseek-flash"

gemini_first_order = [s["provider"] for s in server.ai_plan(gemini_first=True)]
check("gemini_first puts gemini first", gemini_first_order[0] == "gemini", str(gemini_first_order))

# 14) 이미지 요청은 비전 미지원 공급자에 절대 가지 않는다
async def _vision_route_test():
    calls = []

    async def deepseek_ok(*a, **k):
        calls.append("deepseek")
        return {"ok": True, "text": "이미지 설명", "sources": [], "status": 200, "kind": "", "detail": ""}

    async def compat_should_not(*a, **k):
        calls.append("compat")
        return {"ok": True, "text": "안 되어야 함", "sources": [], "status": 200, "kind": "", "detail": ""}

    server.DEEPSEEK_API_KEY = "k1"
    server.GEMINI_API_KEY = "k2"
    server.GROQ_API_KEY = "k3"
    server.AI_PRIMARY = "deepseek"
    orig = (server._deepseek_once, server._gemini_once, server._compat_once)
    server._deepseek_once = deepseek_ok
    server._gemini_once = compat_should_not
    server._compat_once = compat_should_not
    contents = server.with_images(
        [{"role": "user", "parts": [{"text": "이 사진 설명해 줘"}]}],
        ["data:image/png;base64,AAAA"],
    )
    try:
        result = await server.ai_generate(contents, has_images=True)
    finally:
        server._deepseek_once, server._gemini_once, server._compat_once = orig
    return result, calls, contents


vision_result, vision_calls, vision_contents = asyncio.run(_vision_route_test())
check("vision request uses vision model", vision_result["ok"] and vision_calls == ["deepseek"], str(vision_calls))
check(
    "image attached as inline_data",
    any((p or {}).get("inline_data", {}).get("data") == "AAAA" for c in vision_contents for p in c["parts"]),
)
mime, data = server.parse_data_url("data:image/jpeg;base64,QQ==")
check("data url parsed", (mime, data) == ("image/jpeg", "QQ=="), f"{mime} {data}")
openai_msgs = server.gemini_to_messages(
    [{"role": "user", "parts": [{"text": "설명"}, {"inline_data": {"mime_type": "image/png", "data": "AA"}}]}]
)
check(
    "inline_data -> image_url for openai providers",
    isinstance(openai_msgs[0]["content"], list)
    and openai_msgs[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,"),
    str(openai_msgs)[:160],
)

# 15) 인증키 오류(401) — 재시도 없이 다음 공급자, 관리자 경고 기록, 사용자 응답에 공급자명 없음
async def _auth_alert_test():
    calls = []

    async def deepseek_401(*a, **k):
        calls.append("deepseek")
        return {"ok": False, "text": "", "sources": [], "status": 401, "kind": "auth", "detail": "deepseek 401: invalid api key"}

    async def gemini_ok(*a, **k):
        calls.append("gemini")
        return {"ok": True, "text": "정상 답변", "sources": [], "status": 200, "kind": "", "detail": ""}

    server.DEEPSEEK_API_KEY = "k1"
    server.GEMINI_API_KEY = "k2"
    server.GROQ_API_KEY = ""
    server.AI_PRIMARY = "deepseek"
    orig = (server._deepseek_once, server._gemini_once)
    server._deepseek_once = deepseek_401
    server._gemini_once = gemini_ok
    try:
        result = await server.ai_generate([{"role": "user", "parts": [{"text": "안녕"}]}])
    finally:
        server._deepseek_once, server._gemini_once = orig
    return result, calls


auth_result, auth_calls = asyncio.run(_auth_alert_test())
check("auth error skips retry and moves on", auth_calls == ["deepseek", "gemini"], str(auth_calls))
check("auth error still answered by next provider", auth_result["ok"] and auth_result["provider"] == "gemini")
check("auth error text has no provider name", "deepseek" not in auth_result["text"].lower(), auth_result["text"])

conn = server.connect()
rows = conn.execute("SELECT kind, provider FROM admin_alerts ORDER BY id DESC").fetchall()
conn.close()
alert_kinds = [r["kind"] for r in rows]
check("admin alert recorded for auth key error", "공급자 인증키 오류" in alert_kinds, str(alert_kinds))

# 모든 공급자 장애 → 관리자 경고
async def _all_down_test():
    async def down(*a, **k):
        return {"ok": False, "text": "", "sources": [], "status": 503, "kind": "transient", "detail": "503"}

    server.DEEPSEEK_API_KEY = "k1"
    server.GEMINI_API_KEY = ""
    server.GROQ_API_KEY = ""
    server.OPENROUTER_API_KEY = ""
    server.MISTRAL_API_KEY = ""
    server.AI_PRIMARY = "deepseek"
    orig = server._deepseek_once
    server._deepseek_once = down
    try:
        return await server.ai_generate([{"role": "user", "parts": [{"text": "안녕"}]}])
    finally:
        server._deepseek_once = orig


down_result = asyncio.run(_all_down_test())
check("all providers down returns failure", not down_result["ok"])
conn = server.connect()
all_down_rows = conn.execute("SELECT kind FROM admin_alerts WHERE kind = ?", ("모든 AI 공급자 응답 불가",)).fetchall()
conn.close()
check("admin alert for all providers down", len(all_down_rows) >= 1, str(len(all_down_rows)))

# 16) 멱등성 — 원격 작업·AI 호출이 두 번 실행되지 않는다
server.DEEPSEEK_API_KEY = "test-deepseek-key"
server.GEMINI_API_KEY = "test-gemini-key"
server.AI_PRIMARY = "deepseek"
with TestClient(server.app) as c3:
    email2 = "idem@example.com"
    r = c3.post("/api/auth/signup", json={"email": email2, "password": "idem-pass-1", "display_name": "멱등"})
    token2 = r.json().get("access_token", "")
    auth2 = {"Authorization": f"Bearer {token2}"}

    body = {"kind": "browser", "title": "예약 요청 테스트", "payload": {"a": "b"}, "idempotency_key": "task-key-1"}
    r1 = c3.post("/api/tasks", json=body, headers=auth2)
    r2 = c3.post("/api/tasks", json=body, headers=auth2)
    id1 = r1.json().get("task", {}).get("id") if r1.status_code == 200 else ""
    id2 = r2.json().get("task", {}).get("id") if r2.status_code == 200 else ""
    check("task created", bool(id1), str(r1.status_code))
    check("task idempotent same id", id1 == id2 and bool(id1), f"{id1} vs {id2}")
    check("task deduplicated flag", r2.json().get("deduplicated") is True, str(r2.json())[:160])
    conn = server.connect()
    count = conn.execute(
        "SELECT COUNT(*) AS c FROM remote_tasks WHERE user_id = (SELECT user_id FROM users WHERE email = ?)",
        (email2,),
    ).fetchone()["c"]
    conn.close()
    check("only one task row despite two calls", count == 1, str(count))

    # AI 멱등성 — 가짜 AI 응답으로 크레딧이 한 번만 차감되는지
    async def fake_ai(*a, **k):
        return {
            "ok": True, "text": "응답", "sources": [], "model": "m", "provider": "deepseek",
            "thinking": "", "fallback": False, "reasoning_note": "", "tried": [],
            "attempts": 1, "tokens_in": 3, "tokens_out": 2, "detail": "",
        }

    orig_ai = server.ai_generate
    server.ai_generate = fake_ai
    try:
        c0 = c3.get("/api/me", headers=auth2).json()["credits"]
        g1 = c3.post("/api/ai/generate", json={"prompt": "안녕", "idempotency_key": "ai-key-1"}, headers=auth2)
        c1 = c3.get("/api/me", headers=auth2).json()["credits"]
        g2 = c3.post("/api/ai/generate", json={"prompt": "안녕", "idempotency_key": "ai-key-1"}, headers=auth2)
        c2v = c3.get("/api/me", headers=auth2).json()["credits"]
    finally:
        server.ai_generate = orig_ai
    check("ai first call ok", g1.status_code == 200, str(g1.status_code))
    check("ai charges once", c1 == c0 - server.CALL_COST, f"{c0}->{c1}")
    check("ai second call deduplicated", g2.json().get("deduplicated") is True, str(g2.json())[:160])
    check("ai no second charge", c2v == c1, f"{c1}->{c2v}")

    # 사용량 장부에 대체 모델 호출의 공급자·재시도 횟수가 남는지
    conn = server.connect()
    usage = conn.execute(
        "SELECT provider, attempts, tokens_in, tokens_out FROM usage_log "
        "WHERE user_id = (SELECT user_id FROM users WHERE email = ?) ORDER BY id DESC LIMIT 1",
        (email2,),
    ).fetchone()
    ledger = conn.execute(
        "SELECT COUNT(*) AS c FROM credit_ledger WHERE user_id = (SELECT user_id FROM users WHERE email = ?)",
        (email2,),
    ).fetchone()["c"]
    conn.close()
    check("usage_log keeps provider", usage is not None and usage["provider"] == "deepseek", str(dict(usage) if usage else None))
    check("usage_log keeps attempts and tokens", usage is not None and usage["attempts"] == 1 and usage["tokens_in"] == 3, str(dict(usage) if usage else None))
    check("credit ledger records charge", ledger >= 1, str(ledger))

    # 이미지 요청인데 비전 모델 키가 없으면 정직하게 503
    server.DEEPSEEK_API_KEY = ""
    server.GEMINI_API_KEY = ""
    r_img = c3.post(
        "/api/ai/generate",
        json={"prompt": "사진 설명", "images": ["data:image/png;base64,AAAA"]},
        headers=auth2,
    )
    check("no vision model -> 503 neutral", r_img.status_code == 503 and "이미지" in r_img.json().get("detail", ""), str(r_img.status_code) + r_img.text[:120])
    server.DEEPSEEK_API_KEY = "test-deepseek-key"
    server.GEMINI_API_KEY = "test-gemini-key"

    # 관리자 경고 목록 API
    key_now = server.ADMIN_KEY
    r_alerts = c3.get("/api/admin/alerts", headers={"X-Admin-Key": key_now})
    check("admin alerts endpoint", r_alerts.status_code == 200 and "alerts" in r_alerts.json(), str(r_alerts.status_code))
    unacked = r_alerts.json().get("unacknowledged", 0)
    r_ack = c3.post("/api/admin/alerts/ack", headers={"X-Admin-Key": key_now}, json={"all": True})
    check("admin alerts ack", r_ack.status_code == 200 and r_ack.json().get("unacknowledged") == 0, f"{unacked} -> {r_ack.json().get('unacknowledged')}")
    r_status = c3.get("/api/admin/status", headers={"X-Admin-Key": key_now})
    st = r_status.json()
    check("admin status includes alerts + vision order", "alerts" in st and "vision_order" in st.get("ai", {}), str(st.get("ai", {}).get("vision_order"))[:120])

    # ---------- v3.1.0: 멀티 AI 공급자 목록 · 우선 공급자 라우팅 · 전화 발신 상태 ----------
    r_prov = c3.get("/api/ai/providers", headers=auth2)
    prov = r_prov.json() if r_prov.status_code == 200 else {}
    check("ai providers endpoint", r_prov.status_code == 200 and isinstance(prov.get("providers"), list), str(r_prov.status_code))
    pids = [p.get("id") for p in prov.get("providers", [])]
    check("ai providers include configured deepseek", "deepseek" in pids and any(p.get("id") == "deepseek" and p.get("configured") for p in prov.get("providers", [])), str(pids))
    check("ai providers auto fallback flag", prov.get("auto_fallback") is True and bool(prov.get("active")), str(prov.get("active")))
    check("ai providers hide secrets", "sk-" not in r_prov.text and "key" not in r_prov.text.lower().replace("key 없음", "").replace("키", ""), r_prov.text[:120])
    r_prov_unauth = c3.get("/api/ai/providers")
    check(
        "ai providers guest auto connect",
        r_prov_unauth.status_code == 200 and isinstance(r_prov_unauth.json().get("providers"), list),
        str(r_prov_unauth.status_code),
    )

    # ---------- Ai꼬쪼미 2.0: 로그인·크레딧 없이 게스트 자동 연결 ----------
    r_me_guest = c3.get("/api/me")
    me_guest = r_me_guest.json() if r_me_guest.status_code == 200 else {}
    check(
        "guest auto created on /api/me",
        r_me_guest.status_code == 200
        and me_guest.get("user_id") == server.GUEST_USER_ID
        and me_guest.get("plan") == "pro"
        and int(me_guest.get("credits") or 0) >= server.GUEST_CREDITS,
        str(me_guest)[:160],
    )
    r_bad_token = c3.get("/api/me", headers={"Authorization": "Bearer not-a-real-token"})
    check(
        "invalid token falls back to guest",
        r_bad_token.status_code == 200 and r_bad_token.json().get("user_id") == server.GUEST_USER_ID,
        str(r_bad_token.status_code),
    )

    # 게스트도 크레딧 차단 없이 AI 호출 200 (가짜 AI 응답으로 서버 키는 안 씀)
    async def fake_ai_guest(*a, **k):
        return {
            "ok": True, "text": "게스트 응답", "sources": [], "model": "m", "provider": "deepseek",
            "thinking": "", "fallback": False, "reasoning_note": "", "tried": [],
            "attempts": 1, "tokens_in": 2, "tokens_out": 2, "detail": "",
        }

    orig_ai_guest = server.ai_generate
    server.ai_generate = fake_ai_guest
    try:
        g_guest = c3.post("/api/ai/generate", json={"prompt": "안녕", "idempotency_key": "guest-ai-key-1"})
    finally:
        server.ai_generate = orig_ai_guest
    check(
        "guest ai generate 200 without login",
        g_guest.status_code == 200 and g_guest.json().get("reply") == "게스트 응답",
        str(g_guest.status_code) + " " + g_guest.text[:120],
    )
    check(
        "guest keeps unlimited credits after charge",
        g_guest.status_code == 200 and int(g_guest.json().get("credits_left") or 0) >= server.GUEST_CREDITS - 100,
        str(g_guest.json().get("credits_left")),
    )
    # 게스트 연결 후에도 관리자 API 는 키 없이 차단되어야 한다
    r_admin_after_guest = c3.get("/api/admin/status")
    check("admin still requires key after guest connect", r_admin_after_guest.status_code == 401, str(r_admin_after_guest.status_code))

    # 우선 공급자(preferred_provider)가 응답 공급자 선택에 반영되는지 — 가짜 ai_generate 로 순서만 확인
    seen_plans = []
    orig_ai_pref = server.ai_generate

    async def fake_ai_pref(contents, **kwargs):
        plan = server.ai_plan()
        pref = (kwargs.get("preferred_provider") or "").strip().lower()
        if pref and pref != "auto":
            plan = sorted(plan, key=lambda s: 0 if (s.get("provider") or "").lower() == pref else 1)
        seen_plans.append((pref, [p["provider"] for p in plan]))
        return {"ok": True, "text": "우선 공급자 응답", "sources": [], "model": plan[0]["model"], "provider": plan[0]["provider"], "fallback": False, "tried": [], "attempts": 1, "tokens_in": 1, "tokens_out": 1, "detail": ""}

    try:
        server.ai_generate = fake_ai_pref
        r_pg = c3.post("/api/ai/generate", json={"prompt": "안녕", "preferred_provider": "gemini", "idempotency_key": "pref-key-1"}, headers=auth2)
        body_pg = r_pg.json() if r_pg.status_code == 200 else {}
    finally:
        server.ai_generate = orig_ai_pref
    check("preferred provider request accepted", r_pg.status_code == 200 and body_pg.get("provider") == "gemini", str(r_pg.status_code) + " " + r_pg.text[:120])
    check("preferred provider passed to generator", any(pref == "gemini" for pref, _ in seen_plans), str(seen_plans))

    # 서버 자동 전화 발신: Twilio 환경변수가 없으면 503 + 정직한 안내
    server.TWILIO_ACCOUNT_SID = ""
    server.TWILIO_AUTH_TOKEN = ""
    server.TWILIO_FROM_NUMBER = ""
    r_tel = c3.get("/api/telephony/status", headers=auth2)
    tel = r_tel.json() if r_tel.status_code == 200 else {}
    check("telephony status unconfigured", r_tel.status_code == 200 and tel.get("configured") is False and tel.get("mode") == "device_only", str(tel)[:120])
    r_tcall = c3.post("/api/telephony/call", headers=auth2, json={"to": "+821000000000", "script": "안내"})
    check("telephony call unconfigured -> 503", r_tcall.status_code == 503 and "단말" in r_tcall.json().get("detail", ""), str(r_tcall.status_code) + r_tcall.text[:120])
    r_tbad = c3.post("/api/telephony/call", headers=auth2, json={"to": "010-0000-0000"})
    check("telephony call bad number -> 400", r_tbad.status_code == 400, str(r_tbad.status_code))

print()
print("실패:", failures if failures else "없음")
sys.exit(1 if failures else 0)
