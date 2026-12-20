"""PC 브리지 서버 경유 중계(Relay) 테스트 — v4.0.0 + relay.

실행:
    PYTHONPATH=/workspace/.pylibs python3 server/bridge_relay_test.py
또는 kkomi-venv 파이썬:
    /workspace/tmp/kkomi-venv/bin/python server/bridge_relay_test.py

검증 범위
  - 토큰 인증(최초 PC 등록·환경변수 고정·앱 프록시 401/503)·허용 IP 필터·중계 경로 화이트리스트
  - 실제 앱 API 경유: 폰 → /api/bridge/proxy/api/status → PC 폴 → /api/bridge/result → 폰 응답
  - 시간 초과(504) 후 만료 요청이 뒤늦게 PC 에서 실행되지 않음
  - 관리자 키로만 중계 초기화(/api/admin/bridge/reset)
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

TMP = Path(tempfile.mkdtemp(prefix="kkomi_relay_test_"))
os.environ["KKOMI_DISABLE_SCHEDULER"] = "1"
os.environ["KKOMI_AGENT_AI_PLANNER"] = "0"
os.environ.pop("KKOMI_BRIDGE_TOKEN", None)
os.environ.pop("KKOMI_BRIDGE_ALLOWED_IPS", None)

import kkomi_db  # noqa: E402

kkomi_db.DB_PATH = TMP / "kkomi.db"

import app as server  # noqa: E402
import bridge_relay as relay  # noqa: E402

server.ADMIN_KEY_FILE = TMP / "admin_key.txt"
os.environ.pop("ADMIN_KEY", None)
os.environ.pop("ADMIN_TOKEN", None)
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


# 테스트에서는 대기 시간을 짧게
relay.POLL_WAIT_SEC = 5.0
relay.PROXY_TIMEOUT_SEC = 3.0
relay.CONNECT_WAIT_SEC = 0.3

TOKEN = "relay-e2e-token-abc123"
H = {"X-Bridge-Token": TOKEN}


# ---------------------------------------------------------------------------
# 1) 순수 함수 — 토큰 등록/검증, IP 필터, 경로 화이트리스트
# ---------------------------------------------------------------------------
def test_pure() -> None:
    relay.reset()
    os.environ.pop("KKOMI_BRIDGE_TOKEN", None)

    code, _ = relay.verify_token(TOKEN)
    check("app token before registration -> 503", code == 503, code)

    code, _ = relay.authenticate_pc("")
    check("pc empty token -> 401", code == 401, code)

    code, _ = relay.authenticate_pc(TOKEN)
    check("pc first token registers -> 200", code == 200, code)
    code, _ = relay.authenticate_pc(TOKEN)
    check("pc same token again -> 200", code == 200, code)
    code, _ = relay.authenticate_pc("another-token-xyz")
    check("pc different token after lock -> 401", code == 401, code)

    code, _ = relay.verify_token(TOKEN)
    check("app token after registration -> 200", code == 200, code)
    code, _ = relay.verify_token("wrong-token")
    check("app wrong token -> 401", code == 401, code)
    code, _ = relay.verify_token("")
    check("app empty token -> 401", code == 401, code)

    # 환경변수 KKOMI_BRIDGE_TOKEN 이 있으면 그것으로 고정(최초 등록 불필요)
    relay.reset()
    os.environ["KKOMI_BRIDGE_TOKEN"] = "env-fixed-token-9876543210"
    try:
        code, _ = relay.verify_token("env-fixed-token-9876543210")
        check("env token verifies before any poll", code == 200, code)
        code, _ = relay.authenticate_pc("env-fixed-token-9876543210")
        check("env token pc ok", code == 200, code)
        code, _ = relay.authenticate_pc("other-token")
        check("env token rejects other pc token", code == 401, code)
        code, _ = relay.verify_token("other-token")
        check("env token rejects other app token", code == 401, code)
    finally:
        os.environ.pop("KKOMI_BRIDGE_TOKEN", None)
        relay.reset()

    # 허용 IP 필터(기본 꺼짐 → 켜면 지정 IP만)
    os.environ.pop("KKOMI_BRIDGE_ALLOWED_IPS", None)
    check("ip filter off by default allows anything", relay.ip_allowed("1.2.3.4") and relay.ip_allowed(""))
    os.environ["KKOMI_BRIDGE_ALLOWED_IPS"] = "10.0.0.7, 10.0.0.8"
    try:
        check("ip filter allows listed ip", relay.ip_allowed("10.0.0.7"))
        check("ip filter blocks unlisted ip", not relay.ip_allowed("10.0.0.9"))
    finally:
        os.environ.pop("KKOMI_BRIDGE_ALLOWED_IPS", None)

    # 경로 화이트리스트
    for ok_path in ("/api/status", "/api/command", "/api/screenshot", "/api/functions/x", "/health"):
        check(f"path allowed {ok_path}", relay.path_allowed(ok_path))
    for bad_path in ("", "api/status", "/api/", "/api/../agent/plans", "/api//status", "/web/", "/api/status?x=1", "/api/a b", "/api/x\\y"):
        check(f"path blocked {bad_path!r}", not relay.path_allowed(bad_path))


# ---------------------------------------------------------------------------
# 2) TestClient 로 실제 중계 흐름
# ---------------------------------------------------------------------------
class FakeRequest:
    def __init__(self, headers=None, host="9.9.9.9"):
        self.headers = headers or {}
        self.client = type("C", (), {"host": host})()


def test_client_ip() -> None:
    req = FakeRequest({"x-forwarded-for": "203.0.113.7, 10.0.0.1"}, host="10.0.0.5")
    check("client ip uses first X-Forwarded-For", relay.client_ip_from(req) == "203.0.113.7", relay.client_ip_from(req))
    req = FakeRequest({}, host="10.0.0.5")
    check("client ip falls back to socket host", relay.client_ip_from(req) == "10.0.0.5", relay.client_ip_from(req))


def test_api() -> None:
    relay.reset()
    os.environ.pop("KKOMI_BRIDGE_TOKEN", None)
    os.environ.pop("KKOMI_BRIDGE_ALLOWED_IPS", None)

    with TestClient(server.app) as client:
        r = client.get("/health")
        body = r.json() if r.status_code == 200 else {}
        check("health exposes bridge_relay", r.status_code == 200 and body.get("bridge_relay") is True and "bridge_connected" in body, body)

        # PC 연결 전: 앱 프록시·상태는 503 + 안내
        r = client.get("/api/bridge/proxy/api/status", headers=H)
        check("proxy before pc connects -> 503", r.status_code == 503 and "PC" in r.json().get("detail", ""), r.text[:160])

        # 잘못된 PC 토큰은 401 (등록 전에도 빈 토큰 거부)
        r = client.post("/api/bridge/poll", headers={"X-Bridge-Token": ""}, json={"pc_name": "X", "wait_sec": 0})
        check("poll with empty token -> 401", r.status_code == 401, r.status_code)

        # 첫 PC 폴 → 토큰 최초 등록 + 연결됨
        r = client.post("/api/bridge/poll", headers=H, json={"pc_name": "KkomiPC", "version": "2.1.0", "wait_sec": 0})
        check("first poll registers bridge", r.status_code == 200 and r.json().get("ok") is True and r.json().get("request") is None, r.text[:160])
        r = client.get("/api/bridge/status", headers=H)
        st = r.json() if r.status_code == 200 else {}
        check("status shows connected pc", r.status_code == 200 and st.get("connected") is True and st.get("pc_name") == "KkomiPC" and st.get("token_source") == "first_connect", st)

        # 다른 토큰은 401 / 앱도 401
        r = client.post("/api/bridge/poll", headers={"X-Bridge-Token": "intruder-token"}, json={"wait_sec": 0})
        check("second pc token rejected 401", r.status_code == 401, r.status_code)
        r = client.get("/api/bridge/proxy/api/status", headers={"X-Bridge-Token": "intruder-token"})
        check("proxy wrong token -> 401", r.status_code == 401, r.status_code)

        # --- 실제 앱 API 경유: /api/status ---
        poll_result: dict = {}

        def long_poll(wait: float = 5.0):
            poll_result["resp"] = client.post(
                "/api/bridge/poll", headers=H, json={"pc_name": "KkomiPC", "version": "2.1.0", "wait_sec": wait},
            )

        poll_thread = threading.Thread(target=long_poll, args=(5.0,))
        poll_thread.start()
        deadline = time.time() + 3.0
        while time.time() < deadline and not relay.is_connected():
            time.sleep(0.02)
        time.sleep(0.1)  # 폴이 대기 상태가 될 시간

        proxy_result: dict = {}

        def call_proxy():
            proxy_result["resp"] = client.get("/api/bridge/proxy/api/status", headers=H)

        proxy_thread = threading.Thread(target=call_proxy)
        proxy_thread.start()

        poll_thread.join(timeout=4.0)
        pr = poll_result.get("resp")
        req_obj = (pr.json().get("request") if pr is not None and pr.status_code == 200 else None) or {}
        check("pc poll receives app request", pr is not None and pr.status_code == 200 and req_obj.get("path") == "/api/status" and req_obj.get("method") == "GET", req_obj)

        pc_body = {"ok": True, "version": "2.1.0", "pc_name": "KkomiPC", "hostname": "kkomi-pc", "os": "Windows", "cwd": "C:/", "workspace": "C:/work", "uptime_sec": 5, "screen": "1920x1080", "kill_switch": False, "platform_windows": True}
        r = client.post("/api/bridge/result", headers=H, json={"id": req_obj.get("id", ""), "status": 200, "body": pc_body})
        check("pc result accepted", r.status_code == 200 and r.json().get("delivered") is True, r.text[:160])
        proxy_thread.join(timeout=4.0)
        p_resp = proxy_result.get("resp")
        check(
            "app proxy returns pc status",
            p_resp is not None and p_resp.status_code == 200 and p_resp.json().get("pc_name") == "KkomiPC" and p_resp.json().get("hostname") == "kkomi-pc",
            p_resp.text[:200] if p_resp is not None else None,
        )

        # --- POST /api/command 경유 ---
        poll_result.clear()
        poll_thread = threading.Thread(target=long_poll, args=(5.0,))
        poll_thread.start()
        time.sleep(0.15)
        proxy_result.clear()

        def call_command():
            proxy_result["resp"] = client.post("/api/bridge/proxy/api/command", headers=H, json={"command": "echo via-relay", "timeout_sec": 30})

        proxy_thread = threading.Thread(target=call_command)
        proxy_thread.start()
        poll_thread.join(timeout=4.0)
        pr = poll_result.get("resp")
        req_obj = (pr.json().get("request") if pr is not None and pr.status_code == 200 else None) or {}
        check(
            "poll carries POST body to pc",
            req_obj.get("method") == "POST" and req_obj.get("path") == "/api/command" and (req_obj.get("body") or {}).get("command") == "echo via-relay",
            req_obj,
        )
        r = client.post("/api/bridge/result", headers=H, json={"id": req_obj.get("id", ""), "status": 200, "body": {"ok": True, "output": "via-relay\n", "exit_code": 0, "note": ""}})
        check("command result accepted", r.status_code == 200 and r.json().get("delivered") is True, r.text[:120])
        proxy_thread.join(timeout=4.0)
        p_resp = proxy_result.get("resp")
        check(
            "app proxy gets command output",
            p_resp is not None and p_resp.status_code == 200 and "via-relay" in p_resp.json().get("output", ""),
            p_resp.text[:200] if p_resp is not None else None,
        )

        # PC 가 401/404 를 돌려준 경우 상태코드 그대로 전달
        poll_result.clear()
        poll_thread = threading.Thread(target=long_poll, args=(5.0,))
        poll_thread.start()
        time.sleep(0.15)
        proxy_result.clear()
        proxy_thread = threading.Thread(target=lambda: proxy_result.__setitem__("resp", client.get("/api/bridge/proxy/api/capabilities", headers=H)))
        proxy_thread.start()
        poll_thread.join(timeout=4.0)
        req_obj = ((poll_result.get("resp").json().get("request")) if poll_result.get("resp") is not None else None) or {}
        client.post("/api/bridge/result", headers=H, json={"id": req_obj.get("id", ""), "status": 429, "body": {"ok": False, "note": "busy"}})
        proxy_thread.join(timeout=4.0)
        p_resp = proxy_result.get("resp")
        check("pc error status is passed through", p_resp is not None and p_resp.status_code == 429 and p_resp.json().get("note") == "busy", (p_resp.status_code if p_resp is not None else None))

        # 중계 불가 경로(화이트리스트 밖)는 PC 로 보내지 않고 404
        r = client.get("/api/bridge/proxy/admin/status", headers=H)
        check("proxy blocks non-api path 404", r.status_code == 404, r.status_code)
        r = client.get("/api/bridge/proxy/api/..%2Fadmin/status", headers=H)
        check("proxy blocks dot-dot path 404/400", r.status_code in (400, 404), r.status_code)

        # --- 시간 초과(504) + 만료 요청 미실행 ---
        old_timeout = relay.PROXY_TIMEOUT_SEC
        relay.PROXY_TIMEOUT_SEC = 0.6
        try:
            poll_result.clear()
            poll_thread = threading.Thread(target=long_poll, args=(5.0,))
            poll_thread.start()
            time.sleep(0.15)
            proxy_result.clear()
            proxy_thread = threading.Thread(target=lambda: proxy_result.__setitem__("resp", client.get("/api/bridge/proxy/api/screenshot", headers=H)))
            proxy_thread.start()
            poll_thread.join(timeout=4.0)
            req_obj = ((poll_result.get("resp").json().get("request")) if poll_result.get("resp") is not None else None) or {}
            proxy_thread.join(timeout=4.0)
            p_resp = proxy_result.get("resp")
            check("proxy timeout -> 504", p_resp is not None and p_resp.status_code == 504 and "시간" in p_resp.json().get("detail", ""), (p_resp.text[:160] if p_resp is not None else None))
            # 결과가 뒤늦게 도착해도 무시(ignored)되고, 새 폴에는 이 요청이 다시 나가지 않는다.
            r = client.post("/api/bridge/result", headers=H, json={"id": req_obj.get("id", ""), "status": 200, "body": {"ok": True}})
            check("late result after timeout is ignored", r.status_code == 200 and r.json().get("ignored") is True, r.text[:120])
            r = client.post("/api/bridge/poll", headers=H, json={"pc_name": "KkomiPC", "version": "2.1.0", "wait_sec": 0.1})
            check("expired request not delivered again", r.status_code == 200 and r.json().get("request") is None, r.text[:160])
        finally:
            relay.PROXY_TIMEOUT_SEC = old_timeout

        # --- 허용 IP 필터(선택) ---
        os.environ["KKOMI_BRIDGE_ALLOWED_IPS"] = "203.0.113.7"
        try:
            r = client.get("/api/bridge/status", headers={**H, "X-Forwarded-For": "203.0.113.9"})
            check("ip filter blocks unlisted client", r.status_code == 403, r.status_code)
            r = client.get("/api/bridge/status", headers={**H, "X-Forwarded-For": "203.0.113.7"})
            check("ip filter allows listed client", r.status_code == 200, r.status_code)
        finally:
            os.environ.pop("KKOMI_BRIDGE_ALLOWED_IPS", None)

        # --- 관리자 키로만 중계 초기화 ---
        r = client.post("/api/admin/bridge/reset")
        check("admin bridge reset requires key", r.status_code == 401, r.status_code)
        r = client.post("/api/admin/bridge/reset", headers={"X-Admin-Key": "wrong-admin-key"})
        check("admin bridge reset rejects wrong key", r.status_code == 403, r.status_code)
        key = server.ADMIN_KEY or server._load_or_create_admin_key()
        r = client.post("/api/admin/bridge/reset", headers={"X-Admin-Key": key})
        check("admin bridge reset ok", r.status_code == 200 and r.json().get("bridge", {}).get("registered") is False, r.text[:160])
        r = client.get("/api/bridge/status", headers=H)
        check("after reset bridge needs re-registration 503", r.status_code == 503, r.status_code)


def test_agent_pc_tool_uses_relay_for_public_url() -> None:
    """서버 에이전트의 pc_bridge 도구가 공용 서버 주소를 중계 경로로 호출한다."""
    import agent_engine as ae

    ae.ARTIFACT_DIR = TMP / "artifacts"
    seen: dict = {}

    class FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = ""

        def json(self):
            return {"ok": True, "output": "relay-path-ok", "exit_code": 0, "note": ""}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen["url"] = url
        seen["headers"] = headers
        return FakeResp()

    orig = ae.httpx.post
    ae.httpx.post = fake_post
    try:
        out = ae._tool_pc_bridge("u_test", "plan_test", {"bridge_url": "https://kkomi-server.onrender.com", "bridge_token": "tok", "command": "echo hi"})
        check("agent pc_bridge public url uses relay endpoint", seen.get("url") == "https://kkomi-server.onrender.com/api/bridge/proxy/api/command", seen.get("url"))
        check("agent pc_bridge sends bridge token", (seen.get("headers") or {}).get("X-Bridge-Token") == "tok")
        check("agent pc_bridge returns output", out.get("ok") is True and out.get("output") == "relay-path-ok", out)
    finally:
        ae.httpx.post = orig


def main() -> int:
    test_pure()
    test_client_ip()
    test_api()
    test_agent_pc_tool_uses_relay_for_public_url()
    print(f"\n=== bridge relay tests: {PASSES} passed, {len(FAILS)} failed ===")
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
