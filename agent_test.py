"""서버 통합 에이전트 엔진 테스트 (v4.0.0).

실행:
    PYTHONPATH=/workspace/.pylibs python3 server/agent_test.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

TMP = Path(tempfile.mkdtemp(prefix="kkomi_agent_test_"))
os.environ["KKOMI_AGENT_AI_PLANNER"] = "0"
os.environ["KKOMI_DISABLE_SCHEDULER"] = "1"
os.environ["KKOMI_BROWSER_HEADLESS"] = "1"
os.environ["KKOMI_BROWSER_ALLOW_LOCAL"] = "1"
os.environ["KKOMI_AGENT_WORKSPACE"] = str(TMP / "workspace")
os.environ["KKOMI_ARTIFACT_DIR"] = str(TMP / "artifacts")

import kkomi_db  # noqa: E402

kkomi_db.DB_PATH = TMP / "kkomi.db"

import app as server  # noqa: E402
import agent_engine as ae  # noqa: E402

server.ADMIN_KEY_FILE = TMP / "admin_key.txt"
os.environ.pop("ADMIN_KEY", None)
server.ADMIN_TOKEN = ""

from fastapi.testclient import TestClient  # noqa: E402

FAILS: list[str] = []
PASSES = 0


def check(name: str, cond, detail="") -> None:
    global PASSES
    print(("PASS " if cond else "FAIL ") + name + (" :: " + str(detail)[:200] if detail else ""))
    if cond:
        PASSES += 1
    else:
        FAILS.append(name)


# ---------------------------------------------------------------------------
# 순수 함수
# ---------------------------------------------------------------------------
def test_pure() -> None:
    check("classify payment", ae.classify_risk("노트북을 결제해줘")[0] == "payment")
    check("classify email", ae.classify_risk("거래처에 메일 보내줘")[0] == "email_send")
    check("classify booking", ae.classify_risk("식당 예약해줘")[0] == "booking")
    check("classify delete", ae.classify_risk("보고서.txt 파일 삭제해줘")[0] == "file_delete")
    check("classify stop", ae.classify_risk("긴급 정지")[0] == "emergency_stop")
    check("classify safe none", ae.classify_risk("오늘 날씨 알려줘")[0] == "")

    check("gate payment", ae.step_needs_approval("payment", "결제", {}, False) is True)
    check("gate email", ae.step_needs_approval("email_send", "메일", {}, False) is True)
    check("gate booking", ae.step_needs_approval("booking", "예약", {}, False) is True)
    check("gate delete", ae.step_needs_approval("file_delete", "삭제", {}, False) is True)
    check("gate planner flag", ae.step_needs_approval("web_search", "검색", {}, True) is True)
    check("gate args flag", ae.step_needs_approval("web_search", "검색", {"requires_approval": "true"}, False) is True)
    check("no gate search", ae.step_needs_approval("web_search", "검색", {"query": "날씨"}, False) is False)
    check("no gate goto", ae.step_needs_approval("browser", "열기", {"action": "goto", "url": "https://example.com"}, False) is False)
    check("gate checkout click", ae.step_needs_approval("browser", "클릭", {"action": "click", "url": "https://shop.example/checkout"}, False) is True)

    p = ae.rule_plan("인공지능 비서 기능을 검색해줘")
    check("rule plan search+report", [s["tool"] for s in p] == ["web_search", "final_report"], [s["tool"] for s in p])
    p = ae.rule_plan("https://example.com 페이지 열어서 정리해줘")
    check("rule plan url browser steps", [s["tool"] for s in p][:3] == ["browser", "browser", "browser"] and p[0]["args"].get("action") == "goto", p[0])
    p = ae.rule_plan("기억해: 나는 아메리카노를 좋아해")
    check("rule plan memory", p[0]["tool"] == "memory_save" and "아메리카노" in p[0]["args"]["text"], p[0])
    p = ae.rule_plan("아메리카노를 결제해줘")
    check("rule plan payment gated", p[0]["tool"] == "payment" and ae.step_needs_approval(p[0]["tool"], p[0]["title"], p[0]["args"]), p[0])
    p = ae.rule_plan("30분마다 AI 뉴스 검색해줘")
    tools = [s["tool"] for s in p]
    check("rule plan schedule", "schedule" in tools and p[-1]["tool"] == "final_report", tools)
    sch = [s for s in p if s["tool"] == "schedule"][0]
    check("rule plan interval minutes", sch["args"]["interval_minutes"] == 30, sch["args"])
    p = ae.rule_plan("안녕")
    check("rule plan fallback report", p[-1]["tool"] == "final_report")
    p = ae.rule_plan("보고서.txt 파일 삭제해줘")
    check("rule plan delete path", p[0]["tool"] == "file_delete" and p[0]["args"].get("path") == "보고서.txt", p[0])

    check("parse_ai_plan invalid", ae.parse_ai_plan("그냥 텍스트") == [])
    check("parse_ai_plan rejects unknown tool", ae.parse_ai_plan('{"steps":[{"tool":"shell_exec","args":{}}]}') == [])
    ok_plan = ae.parse_ai_plan('```json\n{"steps":[{"tool":"web_search","title":"검색","args":{"query":"x"}},{"tool":"final_report","args":{"text":"ok"}}]}\n```')
    check("parse_ai_plan valid", len(ok_plan) == 2 and ok_plan[0]["tool"] == "web_search" and ok_plan[1]["tool"] == "final_report", ok_plan)
    check("step gate from planner flag", ae.step_needs_approval("browser", "열기", {"action": "goto", "url": "https://a.com"}, True) is True)

    # Gemini 사고모드 리뷰 반영 검증
    p2 = ae.parse_ai_plan('{"steps":[{"tool":"browser","title":"x","args":{"action":"goto","url":"https://example.com","evil":"1","selector":"#a"}}]}')
    check("parse_ai_plan drops unknown args", len(p2) == 1 and "evil" not in p2[0]["args"] and p2[0]["args"].get("url") == "https://example.com", p2)
    check("pc url localhost blocked by default", ae._pc_url_allowed("http://localhost:8765")[0] is False)
    check("pc url metadata blocked", ae._pc_url_allowed("http://169.254.169.254/latest")[0] is False)
    check("pc url credentials blocked", ae._pc_url_allowed("http://user:pass@example.com")[0] is False)
    r_email = ae._tool_email_send("u_test", "", {"to": "bad@@example", "detail": "hello"})
    check("email invalid recipient rejected", r_email.get("ok") is False and r_email.get("status") == "invalid_recipient", r_email)
    r_email2 = ae._tool_email_send("u_test", "", {"to": "user@example.com\nBcc: x@y.com", "detail": "hello"})
    check("email header injection rejected", r_email2.get("ok") is False, r_email2)


# ---------------------------------------------------------------------------
# API 테스트
# ---------------------------------------------------------------------------
def test_api() -> None:
    with TestClient(server.app) as client:
        r = client.get("/health")
        body = r.json()
        check("health 200", r.status_code == 200)
        check("health version 4.0.0", body.get("version") == "4.0.0", body.get("version"))
        check("health agent flag", body.get("agent") is True)

        r = client.get("/")
        check("web index html", r.status_code == 200 and "<html" in r.text.lower() and "Ai꼬쪼미" in r.text)
        r = client.get("/web/app.js")
        check("web app.js served", r.status_code == 200 and "/api/agent/plans" in r.text)
        r = client.get("/web/styles.css")
        check("web styles served", r.status_code == 200 and "--cyan" in r.text)

        # 계정 2명
        r = client.post("/api/auth/signup", json={"email": "usera@example.com", "password": "password123", "display_name": "사용자A"})
        check("signup A", r.status_code == 200 and r.json().get("access_token"), r.status_code)
        token_a = r.json()["access_token"]
        r = client.post("/api/auth/signup", json={"email": "userb@example.com", "password": "password123", "display_name": "사용자B"})
        token_b = r.json()["access_token"]
        ha = {"Authorization": f"Bearer {token_a}"}
        hb = {"Authorization": f"Bearer {token_b}"}
        user_a = client.get("/api/me", headers=ha).json()["user_id"]

        # 기존 API 호환
        r = client.get("/api/ai/providers", headers=ha)
        check("legacy providers api ok", r.status_code == 200 and "providers" in r.json())
        r = client.get("/api/telephony/status", headers=ha)
        check("legacy telephony status ok", r.status_code == 200 and "configured" in r.json())
        r = client.get("/api/agent/tools", headers=ha)
        tools = r.json()
        check("agent tools endpoint", r.status_code == 200 and "browser" in tools and "payment" in tools["gated"], tools.get("gated"))
        check("agent tools browser available", tools.get("browser", {}).get("available") is True, tools.get("browser"))

        # 인증 없음 → Ai꼬쪼미 2.0 게스트 자동 연결(401 대신 게스트 생성, 기능 차단 없음)
        r = client.get("/api/agent/memories")
        check("agent guest auto connect", r.status_code == 200 and isinstance(r.json().get("memories"), list), r.status_code)
        r_guest_me = client.get("/api/me")
        check(
            "agent guest user has unlimited credits",
            r_guest_me.status_code == 200
            and r_guest_me.json().get("user_id") == server.GUEST_USER_ID
            and int(r_guest_me.json().get("credits") or 0) >= server.GUEST_CREDITS,
            str(r_guest_me.json())[:160],
        )
        # 관리자 API 는 게스트 자동 연결과 무관하게 관리자 키 필수
        r_admin_nokey = client.get("/api/admin/status")
        check("admin still requires key with guest auto connect", r_admin_nokey.status_code == 401, r_admin_nokey.status_code)

        # ---- 기억 CRUD ----
        r = client.post("/api/agent/memories", headers=ha, json={"text": "나는 아메리카노를 좋아한다"})
        mem = r.json().get("memory", {})
        check("memory add", r.status_code == 200 and mem.get("id"), r.text[:100])
        mid = mem["id"]
        r = client.get("/api/agent/memories", headers=ha)
        check("memory list", any(m["id"] == mid for m in r.json()["memories"]))
        r = client.patch(f"/api/agent/memories/{mid}", headers=ha, json={"text": "나는 디카페인 아메리카노를 좋아한다"})
        check("memory update", r.status_code == 200 and "디카페인" in r.json()["memory"]["text"])
        r = client.patch(f"/api/agent/memories/{mid}", headers=hb, json={"text": "남의 기억 수정"})
        check("memory update other user blocked", r.status_code == 404)
        r = client.delete(f"/api/agent/memories/{mid}", headers=hb)
        check("memory delete other user blocked", r.status_code == 404)
        r = client.delete(f"/api/agent/memories/{mid}", headers=ha)
        check("memory delete", r.status_code == 200 and r.json().get("ok") is True)
        r = client.post("/api/agent/memories", headers=ha, json={"text": "   "})
        check("memory blank rejected", r.status_code == 400)

        # ---- 계획 1: 기억 저장 (자동 실행) ----
        r = client.post("/api/agent/plans", headers=ha, json={"goal": "기억해: 고양이는 밤에 활동적이다", "auto_run": True, "background": True})
        check("create plan memory", r.status_code == 200 and r.json()["plan"]["id"], r.text[:120])
        plan_id = r.json()["plan"]["id"]
        r = client.get(f"/api/agent/plans/{plan_id}", headers=ha)
        plan = r.json()["plan"]
        check("plan executed to done", plan["status"] == "done", plan["status"])
        step_statuses = [s["status"] for s in plan["steps"]]
        check("plan memory step done", step_statuses[0] == "done", step_statuses)
        r = client.get("/api/agent/memories", headers=ha)
        check("plan saved memory", any("고양이는 밤에" in m["text"] for m in r.json()["memories"]))
        r = client.get("/api/agent/plans", headers=ha)
        check("plan list includes plan", any(p["id"] == plan_id for p in r.json()["plans"]))

        # ---- 계획 2: 결제 → 승인 게이트 ----
        r = client.post("/api/agent/plans", headers=ha, json={"goal": "노트북을 결제해줘", "auto_run": True, "background": True})
        plan2 = r.json()["plan"]
        pid2 = plan2["id"]
        r = client.get(f"/api/agent/plans/{pid2}", headers=ha)
        plan2 = r.json()["plan"]
        check("payment plan awaits approval", plan2["status"] == "awaiting_approval", plan2["status"])
        gated_step = plan2["steps"][0]
        check("payment not executed before approval", gated_step["status"] == "awaiting_approval" and gated_step["result"] is None, gated_step["status"])
        r = client.get("/api/agent/approvals?status=pending", headers=ha)
        apprs = r.json()["approvals"]
        check("pending approval created", len(apprs) == 1 and apprs[0]["action_type"] == "payment", apprs[:1])
        aid = apprs[0]["id"]
        # 다른 사용자는 승인 못 함
        r = client.post(f"/api/agent/approvals/{aid}/decide", headers=hb, json={"decision": "approve", "scope": "once"})
        check("approval other user blocked", r.status_code == 404)
        # 승인 → 결제 연동 미설정이므로 정직하게 실패 표시
        r = client.post(f"/api/agent/approvals/{aid}/decide", headers=ha, json={"decision": "approve", "scope": "once"})
        check("approval approve ok", r.status_code == 200 and r.json()["approval"]["status"] == "approved", r.text[:120])
        plan2 = r.json()["plan"]
        st0 = plan2["steps"][0]
        check("approved payment honest not_configured", st0["status"] == "failed" and st0["result"].get("status") == "not_configured", st0.get("result"))
        check("approved payment not fake success", "결제는 실행하지 않았습니다" in str(st0["result"].get("note", "")), st0["result"].get("note"))

        # ---- 계획 3: 결제 거절 ----
        r = client.post("/api/agent/plans", headers=ha, json={"goal": "신발을 구매해줘", "auto_run": True, "background": True})
        pid3 = r.json()["plan"]["id"]
        r = client.get("/api/agent/approvals?status=pending", headers=ha)
        aid3 = [a for a in r.json()["approvals"] if a["plan_id"] == pid3][0]["id"]
        r = client.post(f"/api/agent/approvals/{aid3}/decide", headers=ha, json={"decision": "deny", "scope": "once"})
        check("approval deny", r.status_code == 200 and r.json()["approval"]["status"] == "denied")
        plan3 = r.json()["plan"]
        check("denied plan not executed", plan3["status"] == "denied" and plan3["steps"][0]["status"] == "denied", plan3["status"])

        # ---- 계획 4: 파일 삭제 승인 후 실제 삭제 + 유형 허용 자동 승인 ----
        ws = Path(os.environ["KKOMI_AGENT_WORKSPACE"]) / user_a
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "report.txt").write_text("hello", encoding="utf-8")
        (ws / "b.txt").write_text("bye", encoding="utf-8")
        r = client.post("/api/agent/plans", headers=ha, json={"goal": "report.txt 파일 삭제해줘", "auto_run": True, "background": True})
        pid4 = r.json()["plan"]["id"]
        r = client.get(f"/api/agent/plans/{pid4}", headers=ha)
        check("delete awaits approval", r.json()["plan"]["status"] == "awaiting_approval")
        check("file still exists before approval", (ws / "report.txt").exists())
        r = client.get("/api/agent/approvals?status=pending", headers=ha)
        aid4 = [a for a in r.json()["approvals"] if a["plan_id"] == pid4][0]["id"]
        # 나중에 → 상태 유지
        r = client.post(f"/api/agent/approvals/{aid4}/decide", headers=ha, json={"decision": "later", "scope": "once"})
        check("approval later keeps pending", r.json()["approval"]["status"] == "later" and r.json()["plan"]["status"] == "awaiting_approval")
        check("file still exists after later", (ws / "report.txt").exists())
        # 이 유형 허용 → 실행 + 규칙 등록
        r = client.post(f"/api/agent/approvals/{aid4}/decide", headers=ha, json={"decision": "approve", "scope": "type"})
        plan4 = r.json()["plan"]
        check("delete executed after approval", plan4["status"] == "done" and not (ws / "report.txt").exists(), plan4["status"])
        check("delete result ok", plan4["steps"][0]["status"] == "done" and plan4["steps"][0]["result"].get("deleted") == "report.txt", plan4["steps"][0].get("result"))
        # 같은 유형 두 번째 → 자동 승인되어 바로 실행
        r = client.post("/api/agent/plans", headers=ha, json={"goal": "b.txt 파일 삭제해줘", "auto_run": True, "background": True})
        pid5 = r.json()["plan"]["id"]
        r = client.get(f"/api/agent/plans/{pid5}", headers=ha)
        plan5 = r.json()["plan"]
        check("auto-approved by type rule", plan5["status"] == "done" and not (ws / "b.txt").exists(), plan5["status"])
        check("auto approval recorded", plan5["approvals"] and plan5["approvals"][0]["decision_scope"] == "auto", plan5["approvals"][:1])
        # 작업 폴더 밖 삭제 차단
        check("file delete outside blocked", ae._tool_file_delete(user_a, "", {"path": "../kkomi.db"}).get("ok") is False)

        # ---- 계획 5: 취소 / 긴급 정지 ----
        r = client.post("/api/agent/plans", headers=ha, json={"goal": "태블릿을 예약해줘", "auto_run": True, "background": True})
        pid6 = r.json()["plan"]["id"]
        r = client.post(f"/api/agent/plans/{pid6}/cancel", headers=ha)
        check("plan cancel", r.status_code == 200 and r.json()["plan"]["status"] == "cancelled", r.json()["plan"]["status"])
        r = client.post("/api/agent/plans", headers=ha, json={"goal": "항공권을 결제해줘", "auto_run": True, "background": True})
        pid7 = r.json()["plan"]["id"]
        r = client.post("/api/agent/stop", headers=ha)
        check("emergency stop stops plans", r.status_code == 200 and r.json()["stopped_plans"] >= 1, r.json())
        r = client.get(f"/api/agent/plans/{pid7}", headers=ha)
        check("stopped plan status", r.json()["plan"]["status"] == "stopped", r.json()["plan"]["status"])
        r = client.get("/api/agent/approvals?status=pending", headers=ha)
        check("stop cleared pending approvals", len(r.json()["approvals"]) == 0, len(r.json()["approvals"]))

        # ---- 계획 6: 예약 스케줄 ----
        r = client.post("/api/agent/plans", headers=ha, json={"goal": "30분마다 기억해: 물 한 잔 마시기", "auto_run": True, "background": True})
        pid8 = r.json()["plan"]["id"]
        r = client.get(f"/api/agent/plans/{pid8}", headers=ha)
        check("schedule plan done", r.json()["plan"]["status"] == "done", r.json()["plan"]["status"])
        r = client.get("/api/agent/schedules", headers=ha)
        scheds = r.json()["schedules"]
        check("schedule created", len(scheds) >= 1 and scheds[0]["interval_minutes"] == 30, scheds[:1])
        sid = scheds[0]["id"]
        # 스케줄 토글/삭제
        r = client.patch(f"/api/agent/schedules/{sid}", headers=ha, json={"enabled": False})
        check("schedule toggle off", r.status_code == 200 and r.json()["schedule"]["enabled"] == 0)
        r = client.patch(f"/api/agent/schedules/{sid}", headers=ha, json={"enabled": True})
        check("schedule toggle on", r.status_code == 200 and r.json()["schedule"]["enabled"] == 1)
        # due schedule 실행 (시간을 미래로)
        ran = ae.run_due_schedules(now=time.time() + 3600)
        check("due schedule ran", ran >= 1, ran)
        r = client.post("/api/agent/tick", headers=ha)
        check("tick endpoint", r.status_code == 200 and r.json().get("ok") is True)
        r = client.delete(f"/api/agent/schedules/{sid}", headers=ha)
        check("schedule delete", r.status_code == 200 and r.json().get("ok") is True)

        # ---- 계획 7: PC 브리지 도구 ----
        class BridgeStub(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                ok = self.headers.get("X-Bridge-Token") == "testtoken" and body.get("command") == "pwd"
                data = json.dumps({"ok": ok, "output": "/home/pc" if ok else "denied", "exit_code": 0 if ok else -1, "note": ""}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        stub = ThreadingHTTPServer(("127.0.0.1", 0), BridgeStub)
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        bridge_url = f"http://127.0.0.1:{stub.server_address[1]}"
        os.environ["KKOMI_AGENT_ALLOW_PRIVATE"] = "0"
        r = client.post("/api/agent/pc/command", headers=ha, json={"bridge_url": bridge_url, "bridge_token": "testtoken", "command": "pwd"})
        check("pc bridge private blocked by default (honest)", r.status_code == 200 and r.json().get("status") == "awaiting_device", r.json())
        os.environ["KKOMI_AGENT_ALLOW_PRIVATE"] = "1"
        r = client.post("/api/agent/pc/command", headers=ha, json={"bridge_url": bridge_url, "bridge_token": "testtoken", "command": "pwd"})
        check("pc bridge command executed via stub", r.status_code == 200 and r.json().get("ok") is True and "/home/pc" in r.json().get("output", ""), r.json())
        r = client.post("/api/agent/pc/command", headers=ha, json={"bridge_url": bridge_url, "bridge_token": "wrong", "command": "pwd"})
        check("pc bridge wrong token fails", r.json().get("ok") is False, r.json())
        r = client.post("/api/agent/pc/command", headers=ha, json={"bridge_url": "http://169.254.169.254", "bridge_token": "x", "command": "pwd"})
        check("pc bridge metadata blocked", "차단" in json.dumps(r.json(), ensure_ascii=False) or r.json().get("ok") is False, r.json())
        stub.shutdown()
        stub.server_close()
        os.environ.pop("KKOMI_AGENT_ALLOW_PRIVATE", None)

        # ---- 브라우저 API ----
        r = client.post("/api/agent/browser/action", headers=ha, json={"action": "goto", "url": "file:///etc/passwd"})
        check("browser api blocks file", r.status_code == 200 and r.json().get("ok") is False, r.json().get("error"))
        r = client.post("/api/agent/browser/action", headers=ha, json={"action": "goto", "url": "https://example.com"})
        check("browser api goto example.com", r.status_code == 200 and r.json().get("ok") is True and "Example Domain" in r.json().get("title", ""), r.json().get("title") or r.json().get("error"))
        r = client.post("/api/agent/browser/action", headers=ha, json={"action": "screenshot"})
        shot = r.json()
        check("browser api screenshot", shot.get("ok") is True and len(shot.get("base64", "")) > 500, {k: shot.get(k) for k in ("width", "height", "bytes")})
        r = client.get("/api/agent/browser/screenshot", headers=ha)
        check("browser screenshot endpoint", r.status_code == 200 and r.json()["state"].get("active") is True and r.json()["screenshot"].get("ok") is True)
        r = client.post("/api/agent/browser/handoff", headers=ha)
        check("browser handoff endpoint", r.status_code == 200 and r.json().get("mode") == "user_handoff")
        r = client.post("/api/agent/browser/resume", headers=ha)
        check("browser resume endpoint", r.status_code == 200 and r.json().get("mode") == "agent")
        client.post("/api/agent/browser/action", headers=ha, json={"action": "close"})

        # ---- 결과물 조회 + 활동 로그 ----
        r = client.get(f"/api/agent/plans/{pid4}", headers=ha)
        art_ids = [a["id"] for a in r.json()["plan"]["artifacts"]]
        check("plan has artifacts", len(art_ids) >= 1, art_ids)
        r = client.get(f"/api/agent/artifacts/{art_ids[0]}", headers=ha)
        check("artifact fetch", r.status_code == 200 and r.json()["artifact"].get("content") is not None)
        r = client.get(f"/api/agent/artifacts/{art_ids[0]}", headers=hb)
        check("artifact other user blocked", r.status_code == 404)
        r = client.get("/api/agent/activity", headers=ha)
        act = r.json()["activity"]
        check("activity log has entries", len(act) >= 5 and any(a["kind"] == "approval" for a in act), len(act))

        # ---- 계획 재실행/404 ----
        # 오래된 자동 승인 규칙(24시간 초과)은 더 이상 자동 승인되지 않는다
        conn = kkomi_db.connect()
        conn.execute(
            "INSERT INTO agent_rules (id, user_id, action_type, scope, created_at) VALUES ('rule_old', ?, 'payment', 'type', '2020-01-01 00:00:00')",
            (client.get("/api/me", headers=hb).json()["user_id"],),
        )
        conn.commit()
        conn.close()
        user_b = client.get("/api/me", headers=hb).json()["user_id"]
        check("expired auto rule ignored", ae._auto_approved(user_b, "payment") is False)

        r = client.get("/api/agent/plans/plan_doesnotexist", headers=ha)
        check("unknown plan 404", r.status_code == 404)
        r = client.post("/api/agent/approvals/appr_doesnotexist/decide", headers=ha, json={"decision": "approve"})
        check("unknown approval 404", r.status_code == 404)
        r = client.post("/api/agent/approvals/appr_doesnotexist/decide", headers=ha, json={"decision": "maybe"})
        check("bad decision 404 or 400", r.status_code in (400, 404))


def main() -> int:
    test_pure()
    test_api()
    print(f"\n=== agent tests: {PASSES} passed, {len(FAILS)} failed ===")
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
