"""PC 브리지 서버 경유 중계(Relay) — 같은 Wi-Fi·사설 IP 없이 어디서나 PC 연결 (v4.0.0+).

구조 (HTTP 롱폴링 · 추가 의존성 없음 · uvicorn 1워커 기준)
  1) PC(kkomi_pc_bridge.py --relay https://kkomi-server.onrender.com)가
     POST /api/bridge/poll (X-Bridge-Token) 로 최대 25초 동안 명령을 기다린다(아웃바운드).
  2) 폰(Ai꼬쪼미 앱)이 GET/POST https://kkomi-server.onrender.com/api/bridge/proxy/{path}
     (X-Bridge-Token) 로 요청하면, 서버가 대기 중인 PC에 그 요청을 넘기고(폴 응답),
     PC가 로컬 브리지 API 를 실행한 결과를 POST /api/bridge/result 로 받아 폰에 그대로 돌려준다.
  3) 보안
     - 모든 중계 요청은 X-Bridge-Token 이 서버에 등록된 브리지 토큰과 정확히 같아야 한다.
     - 토큰은 KKOMI_BRIDGE_TOKEN 환경변수가 있으면 그것으로 고정, 없으면 첫 PC 연결이
       제시한 토큰으로 최초 1회 등록(이후 다른 토큰은 401). 관리자 키(X-Admin-Key)로만 초기화 가능.
     - 선택적 허용 폰 IP 필터: KKOMI_BRIDGE_ALLOWED_IPS="1.2.3.4,5.6.7.8" (비어 있으면 제한 없음).
       이동 중 IP 가 바뀔 수 있으므로 기본은 토큰 인증만 사용한다.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import time
import uuid
from collections import deque
from typing import Any, Deque, Dict, Optional, Tuple

# --- 설정(테스트에서 monkeypatch 가능) ---
POLL_WAIT_SEC = float(os.getenv("KKOMI_BRIDGE_POLL_WAIT_SEC", "25"))
PROXY_TIMEOUT_SEC = float(os.getenv("KKOMI_BRIDGE_TIMEOUT_SEC", "50"))
CONNECT_WAIT_SEC = float(os.getenv("KKOMI_BRIDGE_CONNECT_WAIT_SEC", "10"))
CONNECTED_WINDOW_SEC = float(os.getenv("KKOMI_BRIDGE_CONNECTED_WINDOW_SEC", "45"))
MAX_REQUEST_BYTES = int(os.getenv("KKOMI_BRIDGE_MAX_REQUEST_BYTES", str(256 * 1024)))
MAX_RESULT_BYTES = int(os.getenv("KKOMI_BRIDGE_MAX_RESULT_BYTES", str(16 * 1024 * 1024)))
MAX_QUEUE = int(os.getenv("KKOMI_BRIDGE_MAX_QUEUE", "8"))
MAX_PATH_LEN = 300

RELAY_VERSION = "1.0.0"


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class BridgeSession:
    """서버에 연결된 PC 브리지 하나의 상태(롱폴 대기열 + 진행 중 요청)."""

    def __init__(self, token_hash: str) -> None:
        self.token_hash = token_hash
        self.pc_name = ""
        self.bridge_version = ""
        self.connected_at = 0.0
        self.last_seen = 0.0
        self.last_result_at = 0.0
        self.pending: Deque[Dict[str, Any]] = deque()
        self.inflight: Dict[str, asyncio.Future] = {}
        self.event: Optional[asyncio.Event] = None
        self.poll_gen = 0
        self.active_polls = 0


# 모듈 전역 상태(uvicorn 단일 프로세스 기준). 테스트는 reset() 으로 초기화한다.
_registered_hash: Optional[str] = None
_session: Optional[BridgeSession] = None
_stats: Dict[str, int] = {
    "polls": 0,
    "requests": 0,
    "results": 0,
    "timeouts": 0,
    "not_connected": 0,
    "auth_failures": 0,
    "ip_blocked": 0,
}


# ---------------------------------------------------------------------------
# 토큰 · IP · 경로 검증
# ---------------------------------------------------------------------------
def configured_token() -> str:
    return os.getenv("KKOMI_BRIDGE_TOKEN", "").strip()


def _expected_hash() -> Optional[str]:
    env_tok = configured_token()
    if env_tok:
        return _sha256(env_tok)
    return _registered_hash


def authenticate_pc(token: str) -> Tuple[int, str]:
    """PC(폴·결과) 인증. KKOMI_BRIDGE_TOKEN 이 없으면 첫 연결 토큰을 최초 등록한다."""
    tok = (token or "").strip()
    if not tok:
        return 401, "X-Bridge-Token 헤더가 필요합니다."
    h = _sha256(tok)
    env_tok = configured_token()
    if env_tok:
        if not hmac.compare_digest(_sha256(env_tok), h):
            return 401, "브리지 토큰이 서버 설정(KKOMI_BRIDGE_TOKEN)과 다릅니다."
        return 200, ""
    global _registered_hash
    if _registered_hash is None:
        _registered_hash = h
        return 200, ""
    if not hmac.compare_digest(_registered_hash, h):
        return 401, "이미 다른 브리지 토큰이 등록되어 있습니다. PC 브리지에 같은 토큰을 쓰거나 관리자 키로 중계를 초기화하세요."
    return 200, ""


def verify_token(token: str) -> Tuple[int, str]:
    """앱(프록시·상태 조회) 인증."""
    tok = (token or "").strip()
    exp = _expected_hash()
    if exp is None:
        return 503, "PC 브리지가 아직 서버에 연결되지 않았습니다. PC에서 kkomi_pc_bridge.py --relay 를 실행해 주세요."
    if not tok or not hmac.compare_digest(exp, _sha256(tok)):
        return 401, "브리지 토큰이 올바르지 않습니다."
    return 200, ""


def ip_allowed(client_ip: str) -> bool:
    raw = os.getenv("KKOMI_BRIDGE_ALLOWED_IPS", "").strip()
    if not raw:
        return True
    allowed = {item.strip() for item in raw.split(",") if item.strip()}
    return (client_ip or "").strip() in allowed


def client_ip_from(request: Any) -> str:
    """Render 같은 리버스 프록시 뒤에서 실제 폰 IP 를 꺼낸다(X-Forwarded-For 첫 값)."""
    try:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
        return getattr(getattr(request, "client", None), "host", "") or ""
    except Exception:  # noqa: BLE001
        return ""


def path_allowed(path: str) -> bool:
    """중계할 수 있는 PC 브리지 경로만 통과시킨다(/health, /api/*, 경로 조작 문자 금지)."""
    p = (path or "").strip()
    if not p or len(p) > MAX_PATH_LEN:
        return False
    if not p.startswith("/"):
        return False
    if any(ch in p for ch in ("\\", "\x00", "\n", "\r", " ", "?", "#")):
        return False
    if ".." in p or "//" in p:
        return False
    if p == "/health":
        return True
    return p.startswith("/api/") and len(p) > len("/api/")


# ---------------------------------------------------------------------------
# 상태 조회
# ---------------------------------------------------------------------------
def is_connected() -> bool:
    sess = _session
    if sess is None:
        return False
    if sess.active_polls > 0:
        return True
    return (time.time() - max(sess.last_seen, sess.last_result_at)) < CONNECTED_WINDOW_SEC


def status_snapshot() -> Dict[str, Any]:
    sess = _session
    now = time.time()
    return {
        "ok": True,
        "relay": True,
        "relay_version": RELAY_VERSION,
        "registered": _expected_hash() is not None,
        "token_source": "env" if configured_token() else ("first_connect" if _registered_hash else "none"),
        "connected": is_connected(),
        "pc_name": sess.pc_name if sess else "",
        "bridge_version": sess.bridge_version if sess else "",
        "last_seen_sec": round(now - sess.last_seen, 1) if sess and sess.last_seen else None,
        "pending": len(sess.pending) if sess else 0,
        "inflight": len(sess.inflight) if sess else 0,
        "poll_wait_sec": POLL_WAIT_SEC,
        "timeout_sec": PROXY_TIMEOUT_SEC,
        "stats": dict(_stats),
    }


def reset() -> None:
    """등록된 토큰·세션·통계를 모두 초기화한다(관리자 키로만 호출)."""
    global _registered_hash, _session
    _registered_hash = None
    _session = None
    for key in _stats:
        _stats[key] = 0


# ---------------------------------------------------------------------------
# PC 폴 · 결과
# ---------------------------------------------------------------------------
def _get_session(token_hash: str) -> BridgeSession:
    global _session
    if _session is None or _session.token_hash != token_hash:
        _session = BridgeSession(token_hash)
    return _session


async def poll(token: str, meta: Optional[Dict[str, Any]] = None, wait_sec: float = 0) -> Dict[str, Any]:
    """PC 롱폴: 대기 중인 요청 1건을 돌려주거나 시간이 지나면 빈 heartbeat 를 돌려준다."""
    meta = meta or {}
    sess = _get_session(_sha256(token))
    now = time.time()
    if not sess.connected_at:
        sess.connected_at = now
    sess.last_seen = now
    if meta.get("pc_name"):
        sess.pc_name = str(meta.get("pc_name"))[:80]
    if meta.get("version"):
        sess.bridge_version = str(meta.get("version"))[:40]
    _stats["polls"] += 1

    try:
        wait = float(wait_sec or 0)
    except (TypeError, ValueError):
        wait = 0.0
    wait = max(0.0, min(wait, POLL_WAIT_SEC))

    sess.poll_gen += 1
    my_gen = sess.poll_gen
    old_event = sess.event
    event = asyncio.Event()
    sess.event = event
    if old_event is not None:
        old_event.set()  # 이전 폴은 superseded 로 즉시 반환

    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    sess.active_polls += 1
    try:
        while True:
            if sess.poll_gen != my_gen:
                return {"ok": True, "request": None, "superseded": True}
            if sess.pending:
                req = sess.pending.popleft()
                # 앱이 이미 기다리기를 포기한 요청은 PC 에서 실행하지 않는다.
                if time.time() >= float(req.get("deadline", 0)):
                    continue
                sess.last_seen = time.time()
                return {
                    "ok": True,
                    "request": {
                        "id": req["id"],
                        "method": req["method"],
                        "path": req["path"],
                        "query": req.get("query", ""),
                        "body": req.get("body"),
                        "remaining_sec": round(max(0.0, float(req["deadline"]) - time.time()), 1),
                    },
                }
            remaining = deadline - loop.time()
            if remaining <= 0:
                sess.last_seen = time.time()
                return {"ok": True, "request": None, "heartbeat": True}
            event.clear()
            try:
                await asyncio.wait_for(event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass
    finally:
        sess.active_polls = max(0, sess.active_polls - 1)
        if sess.event is event:
            sess.event = None


async def resolve(req_id: str, status: int, body: Any) -> Dict[str, Any]:
    """PC 가 보낸 실행 결과를 대기 중인 프록시 요청에 전달한다."""
    sess = _session
    if sess is None:
        return {"ok": True, "ignored": True}
    sess.last_seen = time.time()
    sess.last_result_at = sess.last_seen
    fut = sess.inflight.pop(req_id, None)
    if fut is None:
        return {"ok": True, "ignored": True}
    _stats["results"] += 1
    if not fut.done():
        try:
            fut.set_result((int(status), body))
        except Exception:  # noqa: BLE001
            return {"ok": True, "ignored": True}
    return {"ok": True, "delivered": True}


# ---------------------------------------------------------------------------
# 앱 프록시
# ---------------------------------------------------------------------------
async def proxy_request(
    method: str,
    path: str,
    query: str = "",
    body: Any = None,
    timeout: Optional[float] = None,
) -> Tuple[int, Dict[str, Any]]:
    """앱 요청을 연결된 PC 로 넘기고 결과를 기다린다. (상태코드, JSON dict) 반환."""
    sess = _session
    total = float(timeout or PROXY_TIMEOUT_SEC)
    loop = asyncio.get_running_loop()

    # Render 무료 플랜의 콜드 스타트 직후 PC 가 곧 다시 폴을 걸 수 있으므로 잠깐 기다린다.
    connect_deadline = loop.time() + min(CONNECT_WAIT_SEC, total)
    while not is_connected() or sess is None:
        if loop.time() >= connect_deadline:
            _stats["not_connected"] += 1
            return 503, {
                "ok": False,
                "detail": "PC 브리지가 서버에 연결되어 있지 않습니다. PC에서 kkomi_pc_bridge.py --relay 가 실행 중인지 확인해 주세요.",
            }
        await asyncio.sleep(0.05)
        sess = _session

    if len(sess.pending) >= MAX_QUEUE:
        return 429, {"ok": False, "detail": "PC 브리지 요청 대기열이 가득 찼습니다. 잠시 후 다시 시도해 주세요."}

    req_id = uuid.uuid4().hex
    deadline = time.time() + min(total, PROXY_TIMEOUT_SEC)
    fut: asyncio.Future = loop.create_future()
    sess.inflight[req_id] = fut
    sess.pending.append({
        "id": req_id,
        "method": method.upper(),
        "path": path,
        "query": query or "",
        "body": body,
        "deadline": deadline,
    })
    if sess.event is not None:
        sess.event.set()
    _stats["requests"] += 1

    remaining = max(0.1, float(total))
    try:
        status, payload = await asyncio.wait_for(fut, timeout=remaining)
    except asyncio.TimeoutError:
        _stats["timeouts"] += 1
        sess.inflight.pop(req_id, None)
        try:
            sess.pending = deque(r for r in sess.pending if r.get("id") != req_id)
        except Exception:  # noqa: BLE001
            pass
        return 504, {
            "ok": False,
            "detail": "PC 가 제한 시간 안에 응답하지 않았습니다. PC 브리지가 실행 중인지 확인해 주세요.",
        }
    finally:
        if not fut.done():
            fut.cancel()

    if not isinstance(payload, dict):
        payload = {"ok": True, "data": payload}
    try:
        code = int(status)
    except (TypeError, ValueError):
        code = 200
    if code < 100 or code > 599:
        code = 200
    return code, payload
