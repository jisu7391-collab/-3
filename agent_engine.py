"""Ai꼬쪼미 v4.0.0 — 통합 에이전트 엔진 (서버 측).

흐름
  목표(goal) → 작업 계획(plan, 여러 단계) → 도구 호출
    · web_search      : Playwright 브라우저 검색(실제)
    · browser         : Playwright 페이지 조작 · 추출 · 스크린샷 · 사용자 인계
    · pc_bridge       : 사용자 PC 브리지(/api/command) 호출 (서버에서 닿을 때)
    · memory_save / memory_update / memory_delete : 장기 기억 관리
    · schedule        : 반복 예약 작업 등록(서버 스케줄러가 실행)
    · approval_request / payment / email_send / booking / file_delete : 승인 게이트
    · final_report    : 결과 보고서 저장
  → 단계별 결과 검증 · DB 영구 저장(앱을 닫아도 서버에서 상태 유지) · 활동 로그

승인 게이트(Security)
  - 결제·메일 발송·예약 확정·파일 삭제·긴급 정지 등 되돌리기 어려운 작업은
    플래너가 승인 불필요라고 적어도 서버가 requires_approval=True 로 강제한다.
  - 승인 전에는 절대 실행하지 않으며, 승인 대기함(approvals)에 남는다.
  - 승인 범위(once / type / always)로 같은 유형을 다음부터 자동 승인할 수 있다.
"""
from __future__ import annotations

import json
import os
import re
import smtplib
import time
import uuid
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from kkomi_db import connect

SERVER_DIR = Path(__file__).resolve().parent
WORKSPACE_ROOT = Path(os.environ.get("KKOMI_AGENT_WORKSPACE", str(SERVER_DIR / "workspace")))
ARTIFACT_DIR = Path(os.environ.get("KKOMI_ARTIFACT_DIR", str(SERVER_DIR / "artifacts")))

AGENT_TOOLS = [
    "web_search", "browser", "pc_bridge", "memory_save", "memory_update", "memory_delete",
    "schedule", "approval_request", "payment", "email_send", "booking", "file_delete",
    "final_report", "noop",
]

# 서버가 강제로 승인을 요구하는 도구(플래너 판단과 무관).
GATED_TOOLS = {"payment", "email_send", "booking", "file_delete", "approval_request", "emergency_stop"}

RISK_PATTERNS: List[Tuple[str, str, List[str]]] = [
    ("payment", "결제·구매", ["결제", "구매", "송금", "카드", "주문하기", "pay", "purchase", "checkout"]),
    ("email_send", "메일 발송", ["메일 발송", "메일 보내", "이메일 발송", "이메일 보내", "send email", "메일 보내줘"]),
    ("booking", "예약 확정", ["예약 확정", "예약해", "예약하기", "book ", "reservation", "예매"]),
    ("file_delete", "파일 삭제", ["파일 삭제", "삭제해", "delete file", "지워줘"]),
    ("emergency_stop", "긴급 정지", ["긴급 정지", "emergency stop", "비상 정지"]),
]

URL_RE = re.compile(r"https?://[^\s'\"<>]+")


def _now() -> float:
    return time.time()


def _stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------
def init_agent_tables() -> None:
    conn = connect()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS agent_plans (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, goal TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'planned', plan_json TEXT NOT NULL DEFAULT '[]',
                provider TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_steps (
                id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, user_id TEXT NOT NULL, idx INTEGER NOT NULL,
                tool TEXT NOT NULL, title TEXT NOT NULL, args_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending', requires_approval INTEGER NOT NULL DEFAULT 0,
                approval_id TEXT NOT NULL DEFAULT '', result_json TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_approvals (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, plan_id TEXT NOT NULL, step_id TEXT NOT NULL,
                action_type TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending',
                decision_scope TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, decided_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS agent_rules (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, action_type TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'type', created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_memories (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, text TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'user', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_artifacts (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, plan_id TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'text', title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '', content_type TEXT NOT NULL DEFAULT 'text/plain',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, plan_id TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'info', title TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_schedules (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL, prompt TEXT NOT NULL,
                interval_minutes INTEGER NOT NULL DEFAULT 1440, next_run_at REAL NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1, last_run_at REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_plans_user ON agent_plans(user_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_agent_steps_plan ON agent_steps(plan_id, idx);
            CREATE INDEX IF NOT EXISTS idx_agent_approvals_user ON agent_approvals(user_id, status);
            CREATE INDEX IF NOT EXISTS idx_agent_memories_user ON agent_memories(user_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_agent_events_user ON agent_events(user_id, id);
            """
        )
        conn.commit()
    finally:
        conn.close()


def log_event(user_id: str, kind: str, title: str, detail: str = "", plan_id: str = "") -> None:
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO agent_events (user_id, plan_id, kind, title, detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, plan_id, kind, title, detail[:2000], _stamp()),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 위험 분류 · 승인 규칙 (순수 함수 — 단위 테스트 대상)
# ---------------------------------------------------------------------------
def classify_risk(text: str) -> Tuple[str, str]:
    """텍스트에서 위험 작업 유형을 찾는다 → (action_type, reason). 없으면 ("", "")."""
    t = (text or "").lower()
    for action_type, _label, keys in RISK_PATTERNS:
        for k in keys:
            if k.lower() in t:
                return action_type, f"'{k}' 표현 감지"
    return "", ""


def step_needs_approval(tool: str, title: str, args: Dict[str, Any], planner_flag: bool = False) -> bool:
    """서버 측 강제 승인 판단. 플래너가 false 라도 위험 도구·표현이면 True."""
    if planner_flag:
        return True
    if tool in GATED_TOOLS:
        return True
    if str(args.get("requires_approval", "")).lower() in ("1", "true", "yes"):
        return True
    risky, _ = classify_risk(f"{title} {args.get('query', '')} {args.get('text', '')} {args.get('url', '')}")
    if risky:
        return True
    if tool == "browser":
        action = str(args.get("action", "")).lower()
        url = str(args.get("url", "")).lower()
        if action in ("click", "fill", "press") and any(w in url for w in ("checkout", "pay", "order", "booking", "purchase")):
            return True
    return False


def rule_plan(goal: str) -> List[Dict[str, Any]]:
    """AI 없이도 항상 만들 수 있는 결정적 계획(한국어 키워드 기반)."""
    g = (goal or "").strip()
    low = g.lower()
    steps: List[Dict[str, Any]] = []
    urls = URL_RE.findall(g)
    if urls:
        url = urls[0].rstrip(".,)")
        steps.append({"tool": "browser", "title": f"웹페이지 열기: {url[:60]}", "args": {"action": "goto", "url": url}})
        steps.append({"tool": "browser", "title": "페이지 내용 추출", "args": {"action": "extract_text", "max_chars": 4000}})
        steps.append({"tool": "browser", "title": "화면 캡처", "args": {"action": "screenshot"}})

    if any(k in low for k in ("검색", "찾아", "알아봐", "조사", "search")):
        steps.append({"tool": "web_search", "title": f"웹 검색: {g[:50]}", "args": {"query": g[:200]}})
    elif not urls and any(k in low for k in ("화면", "스크린샷", "screenshot")):
        steps.append({"tool": "browser", "title": "현재 화면 캡처", "args": {"action": "screenshot"}})
    elif not urls and any(k in low for k in ("열어", "접속", "방문", "사이트")) and not any(
        k in low for k in ("기억", "예약", "결제", "메일", "삭제")
    ):
        steps.append({"tool": "web_search", "title": f"사이트 찾기: {g[:50]}", "args": {"query": g[:200]}})

    if "기억해" in g or "기억 저장" in g or low.startswith("remember"):
        text = re.sub(r"^.*?(기억해\s*:?|기억\s*저장\s*:?|remember\s*:?)", "", g, flags=re.I).strip() or g
        steps.append({"tool": "memory_save", "title": "장기 기억에 저장", "args": {"text": text[:500]}})

    risky, reason = classify_risk(g)
    if risky:
        action_label = dict((t, l) for t, l, _ in RISK_PATTERNS)[risky]
        detail = f"요청: {g[:300]}"
        risky_args: Dict[str, Any] = {"detail": detail, "action_type": risky}
        if risky == "file_delete":
            mfile = re.search(r"[\w.\-가-힣]+\.(?:txt|md|csv|json|docx|png|jpg|jpeg|log)", g)
            risky_args["path"] = mfile.group(0) if mfile else ""
        # 되돌리기 어려운 작업은 실행 단계 자체가 승인 게이트를 탄다(승인 없이는 실행되지 않는다).
        steps.append({
            "tool": "emergency_stop" if risky == "emergency_stop" else risky,
            "title": f"{action_label}: {g[:40]}",
            "args": risky_args,
        })

    m = re.search(r"(\d+)\s*(분|시간|일)\s*마다", g)
    if m or "매일" in g:
        n = int(m.group(1)) if m else 1
        unit = m.group(2) if m else "일"
        minutes = n * {"분": 1, "시간": 60, "일": 1440}[unit]
        steps.append({
            "tool": "schedule",
            "title": f"예약 작업 등록: {minutes}분마다",
            "args": {"title": g[:40], "prompt": g[:300], "interval_minutes": minutes},
        })

    if not steps:
        steps.append({
            "tool": "final_report",
            "title": "요청 정리",
            "args": {"text": "요청을 작업으로 기록했습니다. 지금 서버에는 이 요청을 바로 실행할 외부 도구가 없어, 채팅에서 더 구체적으로 물어보거나 도구함에서 직접 실행해 주세요."},
        })
    elif steps[-1]["tool"] != "final_report":
        steps.append({"tool": "final_report", "title": "결과 보고서 정리", "args": {"text": ""}})
    return steps


ALLOWED_PLAN_TOOLS = {
    "web_search", "browser", "pc_bridge", "memory_save", "memory_update", "memory_delete",
    "schedule", "approval_request", "payment", "email_send", "booking", "file_delete", "emergency_stop", "final_report",
}

# AI 가 만든 args 에서 허용하는 키만 남긴다(도구별 스키마 검증).
TOOL_ARG_KEYS: Dict[str, set] = {
    "web_search": {"query", "engine"},
    "browser": {"action", "url", "selector", "text", "value", "key", "dy", "ms", "full_page", "max_chars", "query", "engine"},
    "pc_bridge": {"bridge_url", "url", "bridge_token", "token", "command", "timeout_sec"},
    "memory_save": {"text"},
    "memory_update": {"id", "text"},
    "memory_delete": {"id"},
    "schedule": {"title", "prompt", "interval_minutes"},
    "approval_request": {"action_type", "title", "detail", "payload"},
    "payment": {"detail"},
    "email_send": {"detail", "to", "subject"},
    "booking": {"detail"},
    "file_delete": {"path", "detail"},
    "emergency_stop": {"detail"},
    "final_report": {"text"},
}
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
RULE_TTL_SEC = 24 * 3600



def parse_ai_plan(raw: str) -> List[Dict[str, Any]]:
    """AI 가 만든 JSON 계획을 검증해 안전한 단계 목록으로 바꾼다(실패 시 빈 목록)."""
    text = (raw or "").strip()
    if not text:
        return []
    fence = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.S)
    if fence:
        text = fence.group(1)
    else:
        start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
        if start >= 0:
            text = text[start:]
            end = max(text.rfind("}"), text.rfind("]"))
            if end >= 0:
                text = text[: end + 1]
    try:
        data = json.loads(text)
    except Exception:
        return []
    items = data.get("steps") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in items[:10]:
        if not isinstance(item, dict):
            continue
        tool = str(item.get("tool") or "").strip()
        if tool not in ALLOWED_PLAN_TOOLS:
            continue
        args = item.get("args") if isinstance(item.get("args"), dict) else {}
        allowed_keys = TOOL_ARG_KEYS.get(tool, set())
        args = {k: v for k, v in args.items() if k in allowed_keys}
        title = str(item.get("title") or tool)[:80]
        out.append({
            "tool": tool,
            "title": title,
            "args": args,
            "planner_requires_approval": bool(item.get("requires_approval") or False),
        })
    return out


# ---------------------------------------------------------------------------
# 계획 생성
# ---------------------------------------------------------------------------
def create_plan(user_id: str, goal: str, preferred_provider: str = "") -> Dict[str, Any]:
    goal = (goal or "").strip()
    if not goal:
        raise ValueError("목표 내용이 비어 있습니다.")
    steps = []
    if os.environ.get("KKOMI_AGENT_AI_PLANNER", "0") == "1":
        steps = _ai_plan(goal)
    if not steps:
        steps = rule_plan(goal)
    plan_id = _new_id("plan")
    now = _stamp()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO agent_plans (id, user_id, goal, status, plan_json, provider, created_at, updated_at) "
            "VALUES (?, ?, ?, 'planned', ?, ?, ?, ?)",
            (plan_id, user_id, goal[:1000], json.dumps(steps, ensure_ascii=False), preferred_provider or "", now, now),
        )
        for idx, st in enumerate(steps):
            args = dict(st.get("args") or {})
            planner_flag = bool(st.get("planner_requires_approval") or False)
            needs = step_needs_approval(st["tool"], st.get("title", ""), args, planner_flag)
            conn.execute(
                "INSERT INTO agent_steps (id, plan_id, user_id, idx, tool, title, args_json, status, requires_approval, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (_new_id("step"), plan_id, user_id, idx, st["tool"], st.get("title", st["tool"])[:120],
                 json.dumps(args, ensure_ascii=False), 1 if needs else 0, now, now),
            )
        conn.commit()
    finally:
        conn.close()
    log_event(user_id, "plan", "작업 계획 수립", f"{len(steps)}단계 · {goal[:80]}", plan_id)
    return get_plan(user_id, plan_id)


def _ai_plan(goal: str) -> List[Dict[str, Any]]:
    """환경변수 KKOMI_AGENT_AI_PLANNER=1 일 때만 AI 로 계획을 만든다(실패 시 규칙 기반)."""
    try:
        import asyncio

        import app as server  # 지연 import(순환 방지)

        prompt = (
            "너는 AI 비서의 작업 플래너다. 아래 목표를 도구 호출 단계 JSON 으로만 답하라.\n"
            "도구: web_search{query}, browser{action:goto|extract_text|screenshot|click|fill|handoff, ...}, "
            "memory_save{text}, memory_update{id,text}, memory_delete{id}, schedule{title,prompt,interval_minutes}, "
            "approval_request{action_type,detail}, payment{detail}, email_send{detail}, booking{detail}, "
            "file_delete{path}, final_report{text}.\n"
            "결제·메일 발송·예약·삭제는 반드시 approval_request 뒤에 실행 단계를 둔다.\n"
            '형식: {"steps":[{"tool":"...","title":"...","args":{...}}]}\n목표: ' + goal[:600]
        )
        result = asyncio.run(server.ai_generate([{"role": "user", "parts": [{"text": prompt}]}], temperature=0.1, max_tokens=900))
        if not result.get("ok"):
            return []
        return parse_ai_plan(result.get("text", ""))
    except Exception:
        return []


# ---------------------------------------------------------------------------
# 조회
# ---------------------------------------------------------------------------
def _row_dict(row) -> Dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _step_public(row) -> Dict[str, Any]:
    d = _row_dict(row)
    try:
        d["args"] = json.loads(d.pop("args_json") or "{}")
    except Exception:
        d["args"] = {}
    raw = d.pop("result_json") or ""
    try:
        d["result"] = json.loads(raw) if raw else None
    except Exception:
        d["result"] = {"raw": raw[:1000]}
    d["requires_approval"] = bool(d.get("requires_approval"))
    return d


def _approval_public(row) -> Dict[str, Any]:
    d = _row_dict(row)
    try:
        d["payload"] = json.loads(d.pop("payload_json") or "{}")
    except Exception:
        d["payload"] = {}
    return d


def get_plan(user_id: str, plan_id: str) -> Optional[Dict[str, Any]]:
    conn = connect()
    try:
        plan = conn.execute("SELECT * FROM agent_plans WHERE id = ? AND user_id = ?", (plan_id, user_id)).fetchone()
        if plan is None:
            return None
        steps = conn.execute("SELECT * FROM agent_steps WHERE plan_id = ? ORDER BY idx", (plan_id,)).fetchall()
        approvals = conn.execute("SELECT * FROM agent_approvals WHERE plan_id = ? ORDER BY created_at", (plan_id,)).fetchall()
        artifacts = conn.execute(
            "SELECT id, plan_id, kind, title, content_type, length(content) AS size, created_at FROM agent_artifacts WHERE plan_id = ? ORDER BY created_at",
            (plan_id,),
        ).fetchall()
    finally:
        conn.close()
    d = _row_dict(plan)
    try:
        d["plan"] = json.loads(d.pop("plan_json") or "[]")
    except Exception:
        d["plan"] = []
    d["steps"] = [_step_public(s) for s in steps]
    d["approvals"] = [_approval_public(a) for a in approvals]
    d["artifacts"] = [_row_dict(a) for a in artifacts]
    return d


def list_plans(user_id: str, limit: int = 30) -> List[Dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, goal, status, created_at, updated_at FROM agent_plans WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(limit, 100))),
        ).fetchall()
    finally:
        conn.close()
    return [_row_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 승인
# ---------------------------------------------------------------------------
def _auto_approved(user_id: str, action_type: str) -> bool:
    if not action_type:
        return False
    conn = connect()
    try:
        row = conn.execute(
            "SELECT created_at FROM agent_rules WHERE user_id = ? AND action_type = ? ORDER BY created_at DESC LIMIT 1",
            (user_id, action_type),
        ).fetchone()
        if row is None:
            return False
        # "이 유형 허용" 규칙도 영구적이지 않다 — 24시간 뒤에는 다시 승인대기함을 거친다.
        try:
            created = time.mktime(time.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S"))
        except Exception:
            return False
        return (time.time() - created) <= RULE_TTL_SEC
    finally:
        conn.close()


def _ensure_approval(user_id: str, plan: Dict[str, Any], step: Dict[str, Any]) -> Dict[str, Any]:
    conn = connect()
    try:
        existing = conn.execute("SELECT * FROM agent_approvals WHERE step_id = ? ORDER BY created_at DESC LIMIT 1", (step["id"],)).fetchone()
        if existing is not None:
            return _approval_public(existing)
        args = step.get("args") or {}
        action_type = str(args.get("action_type") or step["tool"])
        if step["tool"] == "approval_request":
            action_type = str(args.get("action_type") or "approval_request")
        title = str(args.get("title") or step.get("title") or "승인 요청")[:120]
        detail = str(args.get("detail") or plan.get("goal") or "")[:500]
        payload = args.get("payload") if isinstance(args.get("payload"), dict) else {"args": args}
        payload = dict(payload)
        payload.setdefault("tool", step["tool"])
        if step["tool"] == "file_delete":
            payload.setdefault("path", str(args.get("path") or args.get("detail") or ""))
        status = "pending"
        decided_at = ""
        if _auto_approved(user_id, action_type):
            status = "approved"
            decided_at = _stamp()
        approval_id = _new_id("appr")
        conn.execute(
            "INSERT INTO agent_approvals (id, user_id, plan_id, step_id, action_type, title, detail, payload_json, status, decision_scope, created_at, decided_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (approval_id, user_id, plan["id"], step["id"], action_type, title, detail,
             json.dumps(payload, ensure_ascii=False), status, "auto" if status == "approved" else "", _stamp(), decided_at),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM agent_approvals WHERE id = ?", (approval_id,)).fetchone()
    finally:
        conn.close()
    return _approval_public(row)


def list_approvals(user_id: str, status: str = "pending", limit: int = 50) -> List[Dict[str, Any]]:
    conn = connect()
    try:
        if status in ("", "all"):
            rows = conn.execute(
                "SELECT * FROM agent_approvals WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
                (user_id, max(1, min(limit, 100))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM agent_approvals WHERE user_id = ? AND status = ? ORDER BY created_at DESC LIMIT ?",
                (user_id, status, max(1, min(limit, 100))),
            ).fetchall()
    finally:
        conn.close()
    return [_approval_public(r) for r in rows]


def decide_approval(user_id: str, approval_id: str, decision: str, scope: str = "once", run_after: bool = True) -> Dict[str, Any]:
    decision = (decision or "").strip().lower()
    scope = (scope or "once").strip().lower()
    if decision not in ("approve", "deny", "later"):
        raise ValueError("decision 은 approve / deny / later 중 하나여야 합니다.")
    if scope not in ("once", "type", "always"):
        scope = "once"
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM agent_approvals WHERE id = ? AND user_id = ?", (approval_id, user_id)).fetchone()
        if row is None:
            raise KeyError("승인 요청을 찾지 못했습니다.")
        if row["status"] in ("approved", "denied"):
            return {"ok": True, "approval": _approval_public(row), "deduplicated": True}
        stamp = _stamp()
        new_status = {"approve": "approved", "deny": "denied", "later": "later"}[decision]
        conn.execute(
            "UPDATE agent_approvals SET status = ?, decision_scope = ?, decided_at = ? WHERE id = ?",
            (new_status, scope, stamp if decision != "later" else "", approval_id),
        )
        if decision == "approve":
            conn.execute(
                "UPDATE agent_steps SET status = 'approved', updated_at = ? WHERE id = ?", (stamp, row["step_id"])
            )
            if scope in ("type", "always") and row["action_type"]:
                conn.execute(
                    "INSERT INTO agent_rules (id, user_id, action_type, scope, created_at) VALUES (?, ?, ?, ?, ?)",
                    (_new_id("rule"), user_id, row["action_type"], scope, stamp),
                )
        elif decision == "deny":
            conn.execute(
                "UPDATE agent_steps SET status = 'denied', updated_at = ? WHERE id = ?", (stamp, row["step_id"])
            )
            conn.execute(
                "UPDATE agent_steps SET status = 'skipped', updated_at = ? WHERE plan_id = ? AND idx > (SELECT idx FROM agent_steps WHERE id = ?) AND status = 'pending'",
                (stamp, row["plan_id"], row["step_id"]),
            )
            conn.execute(
                "UPDATE agent_plans SET status = 'denied', updated_at = ? WHERE id = ?", (stamp, row["plan_id"])
            )
        conn.commit()
        updated = conn.execute("SELECT * FROM agent_approvals WHERE id = ?", (approval_id,)).fetchone()
        plan_id = row["plan_id"]
    finally:
        conn.close()
    log_event(user_id, "approval", f"승인 {new_status}", f"{row['title']} ({scope})", plan_id)
    if decision == "approve" and run_after:
        run_plan(user_id, plan_id)
    return {"ok": True, "approval": _approval_public(updated), "plan": get_plan(user_id, plan_id)}


# ---------------------------------------------------------------------------
# 도구 실행
# ---------------------------------------------------------------------------
def _save_artifact(user_id: str, plan_id: str, kind: str, title: str, content: str, content_type: str = "text/plain") -> str:
    artifact_id = _new_id("art")
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO agent_artifacts (id, user_id, plan_id, kind, title, content, content_type, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (artifact_id, user_id, plan_id, kind, title[:120], content[:3_000_000], content_type, _stamp()),
        )
        conn.commit()
    finally:
        conn.close()
    return artifact_id


def get_artifact(user_id: str, artifact_id: str) -> Optional[Dict[str, Any]]:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM agent_artifacts WHERE id = ? AND user_id = ?", (artifact_id, user_id)).fetchone()
    finally:
        conn.close()
    return _row_dict(row) if row is not None else None


def _tool_web_search(user_id: str, plan_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "검색어가 비어 있습니다."}
    import browser_agent

    res = browser_agent.run_action({"action": "search", "query": query, "engine": str(args.get("engine") or "bing")}, timeout=70, user_id=user_id)
    if res.get("ok") and res.get("results"):
        lines = [f"- {r.get('title', '')} · {r.get('url', '')}" for r in res["results"][:6]]
        artifact_id = _save_artifact(
            user_id, plan_id, "search", f"검색 결과: {query[:60]}",
            json.dumps({"query": query, "results": res["results"]}, ensure_ascii=False), "application/json",
        )
        return {"ok": True, "query": query, "results": res["results"][:6], "summary": "\n".join(lines), "artifact_id": artifact_id}
    # 브라우저 검색이 막히면 서버 AI 검색 그라운딩으로 한 번 더 시도한다(설정된 경우에만).
    try:
        import asyncio

        import app as server

        ai = asyncio.run(server.ai_generate([{"role": "user", "parts": [{"text": query}]}], temperature=0.3, max_tokens=1500, grounding=True, gemini_first=True))
        if ai.get("ok") and ai.get("text"):
            artifact_id = _save_artifact(user_id, plan_id, "search", f"검색 답변: {query[:60]}", ai["text"], "text/plain")
            return {"ok": True, "query": query, "summary": ai["text"][:2000], "source": (ai.get("sources") or [""])[0], "artifact_id": artifact_id, "via": "ai_grounding"}
    except Exception:
        pass
    return {"ok": False, "error": res.get("error") or res.get("note") or "검색 결과를 찾지 못했습니다."}


def _tool_browser(user_id: str, plan_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    import browser_agent

    res = browser_agent.run_action(args, timeout=80, user_id=user_id)
    if res.get("ok"):
        shot_b64 = res.pop("base64", "") if isinstance(res, dict) else ""
        if shot_b64:
            artifact_id = _save_artifact(user_id, plan_id, "image", f"브라우저 화면: {str(res.get('title') or res.get('url') or '')[:60]}", shot_b64, "image/png;base64")
            res["artifact_id"] = artifact_id
            res.pop("path", None)
        text = res.get("text")
        if text:
            artifact_id = _save_artifact(user_id, plan_id, "text", f"페이지 내용: {str(res.get('title') or '')[:60]}", str(text), "text/plain")
            res["artifact_id"] = artifact_id
        if "results" in res:
            _save_artifact(user_id, plan_id, "search", f"검색 결과: {str(args.get('query') or '')[:60]}", json.dumps(res["results"], ensure_ascii=False), "application/json")
    return res


def _host_is_private_ip(host: str) -> bool:
    """호스트(도메인 포함)를 실제로 DNS 조회해 사설·로컬 IP 인지 확인한다(DNS 리바인딩 방어)."""
    import ipaddress
    import socket

    h = (host or "").strip().lower()
    if h in ("localhost", "::1") or h.endswith(".local"):
        return True
    try:
        infos = socket.getaddrinfo(h, None)
    except Exception:
        # 이름을 풀 수 없으면 사설망으로 간주하지 않되, 호출은 실패한다.
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return True
    return False


def _pc_url_allowed(url: str) -> Tuple[bool, str]:
    from urllib.parse import urlparse

    raw = (url or "").strip()
    try:
        p = urlparse(raw)
    except ValueError:
        return False, "주소 형식이 올바르지 않습니다."
    if p.scheme not in ("http", "https") or not p.hostname:
        return False, "http/https 주소가 필요합니다."
    if p.username or p.password:
        return False, "주소에 아이디·비밀번호를 넣을 수 없습니다."
    host = p.hostname.lower()
    if host in ("169.254.169.254", "metadata.google.internal"):
        return False, "차단된 주소입니다."
    is_local = _host_is_private_ip(host)
    if is_local and os.environ.get("KKOMI_AGENT_ALLOW_PRIVATE", "0") != "1":
        return False, "서버에서는 사설 PC 주소에 직접 접근할 수 없습니다. 앱의 도구함 > PC 브리지에서 실행해 주세요."
    return True, ""


def _tool_pc_bridge(user_id: str, plan_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    url = str(args.get("bridge_url") or args.get("url") or "").strip().rstrip("/")
    token = str(args.get("bridge_token") or args.get("token") or "").strip()
    command = str(args.get("command") or "").strip()
    if not url or not command:
        return {"ok": False, "error": "PC 브리지 주소와 명령이 필요합니다."}
    ok, reason = _pc_url_allowed(url)
    if not ok:
        artifact_id = _save_artifact(user_id, plan_id, "pc_task", f"PC 명령 대기: {command[:60]}", json.dumps({"command": command, "bridge_url": url, "note": reason}, ensure_ascii=False), "application/json")
        return {"ok": True, "status": "awaiting_device", "command": command, "note": reason, "artifact_id": artifact_id}
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
        # 공용 서버 주소(예: https://kkomi-server.onrender.com)면 서버가 제공하는
        # PC 브리지 중계(/api/bridge/proxy/api/command)로 전달한다.
        endpoint = f"{url}/api/command" if _host_is_private_ip(host) else f"{url}/api/bridge/proxy/api/command"
        resp = httpx.post(endpoint, json={"command": command, "timeout_sec": int(args.get("timeout_sec") or 30)},
                          headers={"X-Bridge-Token": token}, timeout=40.0)
        data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"output": resp.text[:1000]}
        out = {"ok": bool(data.get("ok")), "status_code": resp.status_code, "output": str(data.get("output", ""))[:8000], "note": data.get("note", ""), "exit_code": data.get("exit_code", -1)}
        _save_artifact(user_id, plan_id, "pc_result", f"PC 명령 결과: {command[:60]}", json.dumps(out, ensure_ascii=False), "application/json")
        return out
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"PC 브리지 연결 실패: {str(exc)[:200]}"}


def _tool_memory_save(user_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    text = str(args.get("text") or "").strip()[:500]
    if not text:
        return {"ok": False, "error": "저장할 기억 내용이 비어 있습니다."}
    return memory_add(user_id, text, source="agent")


def _tool_memory_update(user_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    mid, text = str(args.get("id") or ""), str(args.get("text") or "").strip()[:500]
    if not mid or not text:
        return {"ok": False, "error": "기억 id 와 새 내용이 필요합니다."}
    return memory_update(user_id, mid, text)


def _tool_memory_delete(user_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    mid = str(args.get("id") or "")
    if not mid:
        return {"ok": False, "error": "삭제할 기억 id 가 필요합니다."}
    return memory_delete(user_id, mid)


def _tool_schedule(user_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    title = str(args.get("title") or "예약 작업").strip()[:120]
    prompt = str(args.get("prompt") or title).strip()[:500]
    minutes = max(1, min(int(args.get("interval_minutes") or 1440), 60 * 24 * 30))
    sched = schedule_create(user_id, title, prompt, minutes)
    return {"ok": True, "schedule": sched}


def _tool_payment(user_id: str, plan_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    endpoint = os.environ.get("KKOMI_PAYMENT_ENDPOINT", "").strip()
    detail = str(args.get("detail") or "")
    if not endpoint:
        out = {"ok": False, "status": "not_configured", "note": "결제 대행 연동(KKOMI_PAYMENT_ENDPOINT)이 설정되지 않아 실제 결제는 실행하지 않았습니다. 승인은 기록되었습니다."}
        _save_artifact(user_id, plan_id, "note", "결제 승인 기록", json.dumps({"detail": detail, **out}, ensure_ascii=False), "application/json")
        return out
    try:
        resp = httpx.post(endpoint, json={"user_id": user_id, "detail": detail}, timeout=30.0)
        return {"ok": resp.status_code < 300, "status_code": resp.status_code, "note": "결제 대행 응답"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "error", "note": f"결제 대행 호출 실패: {str(exc)[:150]}"}


def _tool_email_send(user_id: str, plan_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    detail = str(args.get("detail") or "").strip()
    to = str(args.get("to") or "").strip()
    if to and (len(to) > 254 or not EMAIL_RE.match(to) or "\n" in to or "\r" in to):
        return {"ok": False, "status": "invalid_recipient", "note": "수신 이메일 주소 형식이 올바르지 않습니다."}
    subject = str(args.get("subject") or "Ai꼬쪼미 메일 초안").strip()[:120]
    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "587") or 587)
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "")
    sender = os.environ.get("SMTP_FROM", user).strip()
    draft_id = _save_artifact(user_id, plan_id, "draft", f"메일 초안: {subject}", json.dumps({"to": to, "subject": subject, "body": detail}, ensure_ascii=False), "application/json")
    if not (host and sender and to):
        return {"ok": False, "status": "not_configured", "note": "SMTP 설정 또는 수신 주소가 없어 발송하지 않고 초안만 보관했습니다.", "artifact_id": draft_id}
    try:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = sender, to, subject
        msg.set_content(detail)
        with smtplib.SMTP(host, port, timeout=20) as s:
            s.starttls()
            if user:
                s.login(user, password)
            s.send_message(msg)
        _save_artifact(user_id, plan_id, "note", "메일 발송 완료", json.dumps({"to": to, "subject": subject}, ensure_ascii=False), "application/json")
        return {"ok": True, "status": "sent", "to": to, "artifact_id": draft_id}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "error", "note": f"메일 발송 실패: {str(exc)[:150]}", "artifact_id": draft_id}


def _tool_booking(user_id: str, plan_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    endpoint = os.environ.get("KKOMI_BOOKING_ENDPOINT", "").strip()
    detail = str(args.get("detail") or "")
    if not endpoint:
        out = {"ok": False, "status": "not_configured", "note": "예약 연동(KKOMI_BOOKING_ENDPOINT)이 설정되지 않아 실제 예약은 진행하지 않았습니다. 승인은 기록되었습니다. 브라우저 도구로 예약 사이트를 열어 직접 진행할 수 있습니다."}
        _save_artifact(user_id, plan_id, "note", "예약 승인 기록", json.dumps({"detail": detail, **out}, ensure_ascii=False), "application/json")
        return out
    try:
        resp = httpx.post(endpoint, json={"user_id": user_id, "detail": detail}, timeout=30.0)
        return {"ok": resp.status_code < 300, "status_code": resp.status_code, "note": "예약 연동 응답"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "error", "note": f"예약 연동 호출 실패: {str(exc)[:150]}"}


def _tool_file_delete(user_id: str, plan_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    rel = str(args.get("path") or args.get("detail") or "").strip()
    if not rel:
        return {"ok": False, "error": "삭제할 파일 경로가 필요합니다."}
    base = (WORKSPACE_ROOT / re.sub(r"[^a-zA-Z0-9_-]", "_", user_id)).resolve()
    base.mkdir(parents=True, exist_ok=True)
    target = (base / rel).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return {"ok": False, "error": "허용된 작업 폴더 밖의 파일은 삭제할 수 없습니다."}
    if target == base or not target.exists():
        return {"ok": False, "error": "파일을 찾지 못했습니다."}
    try:
        if target.is_file():
            target.unlink()
        else:
            import shutil

            shutil.rmtree(target)
        return {"ok": True, "deleted": str(target.relative_to(base))}
    except OSError as exc:
        return {"ok": False, "error": f"삭제 실패: {exc}"}


def _tool_final_report(user_id: str, plan_id: str, plan_goal: str, args: Dict[str, Any], previous: List[Dict[str, Any]]) -> Dict[str, Any]:
    text = str(args.get("text") or "").strip()
    lines = []
    if text:
        lines.append(text)
    else:
        lines.append(f"요청 '{plan_goal[:80]}' 처리 결과입니다.")
        for st in previous:
            r = st.get("result") or {}
            note = r.get("summary") or r.get("note") or r.get("error") or ""
            lines.append(f"- [{st.get('status')}] {st.get('title')}: {str(note)[:300]}")
    report = "\n".join(lines)
    artifact_id = _save_artifact(user_id, plan_id, "report", f"결과 보고서: {plan_goal[:50]}", report, "text/plain")
    return {"ok": True, "report": report, "artifact_id": artifact_id}


def _execute_step(user_id: str, plan: Dict[str, Any], step: Dict[str, Any], previous: List[Dict[str, Any]]) -> Dict[str, Any]:
    tool = step["tool"]
    args = step.get("args") or {}
    if tool == "web_search":
        return _tool_web_search(user_id, plan["id"], args)
    if tool == "browser":
        return _tool_browser(user_id, plan["id"], args)
    if tool == "pc_bridge":
        return _tool_pc_bridge(user_id, plan["id"], args)
    if tool == "memory_save":
        return _tool_memory_save(user_id, args)
    if tool == "memory_update":
        return _tool_memory_update(user_id, args)
    if tool == "memory_delete":
        return _tool_memory_delete(user_id, args)
    if tool == "schedule":
        return _tool_schedule(user_id, args)
    if tool == "payment":
        return _tool_payment(user_id, plan["id"], args)
    if tool == "email_send":
        return _tool_email_send(user_id, plan["id"], args)
    if tool == "booking":
        return _tool_booking(user_id, plan["id"], args)
    if tool == "file_delete":
        return _tool_file_delete(user_id, plan["id"], args)
    if tool == "emergency_stop":
        stop_user(user_id)
        return {"ok": True, "stopped": True}
    if tool == "approval_request":
        # 승인 요청 단계 자체는 "승인되면 통과" 로 처리한다. 실제 위험 실행은 뒤 단계에서 다시 게이트된다.
        return {"ok": True, "note": "승인되었습니다."}
    if tool == "final_report":
        return _tool_final_report(user_id, plan["id"], plan.get("goal", ""), args, previous)
    if tool == "noop":
        return {"ok": True}
    return {"ok": False, "error": f"허용되지 않은 도구입니다: {tool}"}


def _verify_result(tool: str, result: Dict[str, Any]) -> Tuple[bool, str]:
    """결과 검증 — 거짓 성공을 막는다."""
    if not isinstance(result, dict):
        return False, "결과 형식이 올바르지 않습니다."
    if result.get("status") == "awaiting_device":
        return True, ""
    if result.get("ok") is True:
        return True, ""
    note = str(result.get("note") or result.get("error") or "도구가 작업을 완료하지 못했습니다.")
    if result.get("status") in ("not_configured", "error"):
        # 승인 후 실행했지만 연동 미설정 등으로 실제 실행이 안 된 경우 — 정직하게 완료로 표시하지 않는다.
        return False, note
    return False, note


# ---------------------------------------------------------------------------
# 계획 실행 (동기 — FastAPI 백그라운드 태스크/스레드에서 호출)
# ---------------------------------------------------------------------------
_RUN_LOCK = __import__("threading").Lock()
_USER_LOCKS: Dict[str, Any] = {}
_USER_LOCKS_GUARD = __import__("threading").Lock()


def _user_lock(user_id: str):
    with _USER_LOCKS_GUARD:
        lock = _USER_LOCKS.get(user_id)
        if lock is None:
            lock = __import__("threading").Lock()
            _USER_LOCKS[user_id] = lock
        return lock


def run_plan(user_id: str, plan_id: str) -> Dict[str, Any]:
    # 사용자별 락 — 한 사용자의 긴 작업이 다른 사용자를 막지 않는다.
    with _user_lock(user_id):
        return _run_plan_locked(user_id, plan_id)


def _set_plan_status(plan_id: str, status: str) -> None:
    conn = connect()
    try:
        conn.execute("UPDATE agent_plans SET status = ?, updated_at = ? WHERE id = ?", (status, _stamp(), plan_id))
        conn.commit()
    finally:
        conn.close()


def _run_plan_locked(user_id: str, plan_id: str) -> Dict[str, Any]:
    plan = get_plan(user_id, plan_id)
    if plan is None:
        raise KeyError("계획을 찾지 못했습니다.")
    if plan["status"] in ("done", "cancelled", "denied", "stopped"):
        return plan
    _set_plan_status(plan_id, "running")
    steps = plan["steps"]
    previous: List[Dict[str, Any]] = []
    for step in steps:
        if step["status"] in ("done", "skipped", "denied"):
            previous.append(step)
            continue
        if step["requires_approval"]:
            approval = _ensure_approval(user_id, plan, step)
            if approval["status"] == "pending":
                _update_step(step["id"], status="awaiting_approval", approval_id=approval["id"])
                _set_plan_status(plan_id, "awaiting_approval")
                log_event(user_id, "approval", "승인 대기", f"{approval['title']} — 승인 대기함에서 결정해 주세요.", plan_id)
                return get_plan(user_id, plan_id) or plan
            if approval["status"] == "later":
                _update_step(step["id"], status="awaiting_approval", approval_id=approval["id"])
                _set_plan_status(plan_id, "awaiting_approval")
                return get_plan(user_id, plan_id) or plan
            if approval["status"] == "denied":
                _update_step(step["id"], status="denied", approval_id=approval["id"])
                _set_plan_status(plan_id, "denied")
                return get_plan(user_id, plan_id) or plan
            # approved → 계속 실행
            if step["status"] != "approved":
                _update_step(step["id"], status="approved", approval_id=approval["id"])
        _update_step(step["id"], status="running")
        try:
            result = _execute_step(user_id, plan, step, previous)
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)[:300]}
        ok, reason = _verify_result(step["tool"], result)
        status = "done" if ok else "failed"
        _update_step(step["id"], status=status, result=result, error="" if ok else reason[:500])
        log_event(user_id, "step", f"{step['title']} — {'완료' if ok else '실패'}", (reason or str(result.get('summary') or result.get('note') or ''))[:400], plan_id)
        if not ok:
            _set_plan_status(plan_id, "failed")
            return get_plan(user_id, plan_id) or plan
        step = dict(step, status=status, result=result)
        previous.append(step)
    _set_plan_status(plan_id, "done")
    log_event(user_id, "plan", "작업 완료", plan.get("goal", "")[:200], plan_id)
    return get_plan(user_id, plan_id) or plan


def _update_step(step_id: str, status: str, result: Optional[Dict[str, Any]] = None, error: str = "", approval_id: str = "") -> None:
    conn = connect()
    try:
        sets = ["status = ?", "updated_at = ?"]
        vals: List[Any] = [status, _stamp()]
        if result is not None:
            sets.append("result_json = ?")
            vals.append(json.dumps(result, ensure_ascii=False)[:200_000])
        if error:
            sets.append("error = ?")
            vals.append(error)
        if approval_id:
            sets.append("approval_id = ?")
            vals.append(approval_id)
        vals.append(step_id)
        conn.execute(f"UPDATE agent_steps SET {', '.join(sets)} WHERE id = ?", vals)
        conn.commit()
    finally:
        conn.close()


def cancel_plan(user_id: str, plan_id: str) -> Dict[str, Any]:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM agent_plans WHERE id = ? AND user_id = ?", (plan_id, user_id)).fetchone()
        if row is None:
            raise KeyError("계획을 찾지 못했습니다.")
        stamp = _stamp()
        conn.execute("UPDATE agent_plans SET status = 'cancelled', updated_at = ? WHERE id = ?", (stamp, plan_id))
        conn.execute("UPDATE agent_steps SET status = 'skipped', updated_at = ? WHERE plan_id = ? AND status IN ('pending','awaiting_approval')", (stamp, plan_id))
        conn.execute("UPDATE agent_approvals SET status = 'denied', decided_at = ? WHERE plan_id = ? AND status = 'pending'", (stamp, plan_id))
        conn.commit()
    finally:
        conn.close()
    log_event(user_id, "plan", "작업 취소", plan_id, plan_id)
    return get_plan(user_id, plan_id) or {}


def stop_user(user_id: str) -> Dict[str, Any]:
    """긴급 정지 — 사용자의 진행 중 작업·승인 대기를 모두 멈춘다."""
    conn = connect()
    stopped = 0
    try:
        stamp = _stamp()
        rows = conn.execute("SELECT id FROM agent_plans WHERE user_id = ? AND status IN ('planned','running','awaiting_approval')", (user_id,)).fetchall()
        for r in rows:
            conn.execute("UPDATE agent_plans SET status = 'stopped', updated_at = ? WHERE id = ?", (stamp, r["id"]))
            conn.execute("UPDATE agent_steps SET status = 'skipped', updated_at = ? WHERE plan_id = ? AND status IN ('pending','awaiting_approval','approved')", (stamp, r["id"]))
            stopped += 1
        conn.execute("UPDATE agent_approvals SET status = 'denied', decided_at = ? WHERE user_id = ? AND status IN ('pending','later')", (stamp, user_id))
        conn.commit()
    finally:
        conn.close()
    log_event(user_id, "stop", "긴급 정지", f"진행 중 작업 {stopped}건을 멈췄습니다.")
    return {"ok": True, "stopped_plans": stopped}


# ---------------------------------------------------------------------------
# 장기 기억 관리 API
# ---------------------------------------------------------------------------
def memory_add(user_id: str, text: str, source: str = "user") -> Dict[str, Any]:
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "기억 내용이 비어 있습니다."}
    if len(text) > 500:
        text = text[:500]
    mid = _new_id("mem")
    stamp = _stamp()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO agent_memories (id, user_id, text, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (mid, user_id, text, source or "user", stamp, stamp),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM agent_memories WHERE id = ?", (mid,)).fetchone()
    finally:
        conn.close()
    log_event(user_id, "memory", "기억 저장", text[:200])
    return {"ok": True, "memory": _row_dict(row)}


def memory_list(user_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM agent_memories WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
            (user_id, max(1, min(limit, 500))),
        ).fetchall()
    finally:
        conn.close()
    return [_row_dict(r) for r in rows]


def memory_update(user_id: str, memory_id: str, text: str) -> Dict[str, Any]:
    text = (text or "").strip()[:500]
    if not text:
        return {"ok": False, "error": "새 기억 내용이 비어 있습니다."}
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM agent_memories WHERE id = ? AND user_id = ?", (memory_id, user_id)).fetchone()
        if row is None:
            return {"ok": False, "error": "기억을 찾지 못했습니다."}
        conn.execute("UPDATE agent_memories SET text = ?, updated_at = ? WHERE id = ? AND user_id = ?", (text, _stamp(), memory_id, user_id))
        conn.commit()
        updated = conn.execute("SELECT * FROM agent_memories WHERE id = ?", (memory_id,)).fetchone()
    finally:
        conn.close()
    log_event(user_id, "memory", "기억 수정", text[:200])
    return {"ok": True, "memory": _row_dict(updated)}


def memory_delete(user_id: str, memory_id: str) -> Dict[str, Any]:
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM agent_memories WHERE id = ? AND user_id = ?", (memory_id, user_id)).fetchone()
        if row is None:
            return {"ok": False, "error": "기억을 찾지 못했습니다."}
        conn.execute("DELETE FROM agent_memories WHERE id = ? AND user_id = ?", (memory_id, user_id))
        conn.commit()
    finally:
        conn.close()
    log_event(user_id, "memory", "기억 삭제", str(row["text"])[:200])
    return {"ok": True, "deleted": memory_id}


# ---------------------------------------------------------------------------
# 예약 스케줄
# ---------------------------------------------------------------------------
def schedule_create(user_id: str, title: str, prompt: str, interval_minutes: int) -> Dict[str, Any]:
    sid = _new_id("sch")
    now = _now()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO agent_schedules (id, user_id, title, prompt, interval_minutes, next_run_at, enabled, last_run_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?)",
            (sid, user_id, title[:120], prompt[:500], int(interval_minutes), now + int(interval_minutes) * 60, _stamp()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM agent_schedules WHERE id = ?", (sid,)).fetchone()
    finally:
        conn.close()
    log_event(user_id, "schedule", "예약 작업 등록", f"{title[:60]} · {interval_minutes}분마다")
    return _row_dict(row)


def schedule_list(user_id: str) -> List[Dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute("SELECT * FROM agent_schedules WHERE user_id = ? ORDER BY created_at DESC LIMIT 100", (user_id,)).fetchall()
    finally:
        conn.close()
    return [_row_dict(r) for r in rows]


def schedule_delete(user_id: str, schedule_id: str) -> Dict[str, Any]:
    conn = connect()
    try:
        cur = conn.execute("DELETE FROM agent_schedules WHERE id = ? AND user_id = ?", (schedule_id, user_id))
        conn.commit()
    finally:
        conn.close()
    return {"ok": cur.rowcount > 0}


def schedule_toggle(user_id: str, schedule_id: str, enabled: bool) -> Dict[str, Any]:
    conn = connect()
    try:
        cur = conn.execute("UPDATE agent_schedules SET enabled = ? WHERE id = ? AND user_id = ?", (1 if enabled else 0, schedule_id, user_id))
        conn.commit()
        row = conn.execute("SELECT * FROM agent_schedules WHERE id = ?", (schedule_id,)).fetchone()
    finally:
        conn.close()
    return {"ok": cur.rowcount > 0, "schedule": _row_dict(row) if row is not None else None}


def run_due_schedules(now: Optional[float] = None) -> int:
    """주기가 된 예약 작업을 실행한다(서버 스케줄러가 주기적으로 호출)."""
    ts = _now() if now is None else now
    conn = connect()
    try:
        due = conn.execute("SELECT * FROM agent_schedules WHERE enabled = 1 AND next_run_at <= ? ORDER BY next_run_at LIMIT 10", (ts,)).fetchall()
        rows = [_row_dict(r) for r in due]
    finally:
        conn.close()
    count = 0
    for s in rows:
        try:
            plan = create_plan(s["user_id"], s["prompt"], preferred_provider="")
            run_plan(s["user_id"], plan["id"])
            conn = connect()
            try:
                conn.execute(
                    "UPDATE agent_schedules SET last_run_at = ?, next_run_at = ? WHERE id = ?",
                    (ts, ts + int(s["interval_minutes"]) * 60, s["id"]),
                )
                conn.commit()
            finally:
                conn.close()
            count += 1
        except Exception:
            continue
    return count


# ---------------------------------------------------------------------------
# 활동 로그
# ---------------------------------------------------------------------------
def activity_list(user_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM agent_events WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, max(1, min(limit, 200)))
        ).fetchall()
    finally:
        conn.close()
    return [_row_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 도구 상태 (정직한 능력 보고)
# ---------------------------------------------------------------------------
def tools_status() -> Dict[str, Any]:
    import browser_agent

    ok, detail = browser_agent.available()
    return {
        "tools": AGENT_TOOLS,
        "gated": sorted(GATED_TOOLS),
        "browser": {"available": ok, "detail": detail},
        "web_search": {"available": ok, "via": "Playwright Bing 검색 + 서버 AI 검색 폴백"},
        "payment": {"available": bool(os.environ.get("KKOMI_PAYMENT_ENDPOINT")), "note": "결제 대행 연동은 환경변수로 설정"},
        "email": {"available": bool(os.environ.get("SMTP_HOST")), "note": "SMTP 미설정 시 초안만 보관"},
        "booking": {"available": bool(os.environ.get("KKOMI_BOOKING_ENDPOINT")), "note": "예약 연동은 환경변수로 설정"},
        "pc_bridge": {"available": True, "note": "서버에서 사설 PC로 직접 못 닿으면 앱(도구함 > PC 브리지)에서 실행"},
        "scheduler": {"available": True, "note": "서버 스케줄러가 주기(30초)마다 확인"},
    }
