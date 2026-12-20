"""Ai꼬쪼미 운영 서버 (FastAPI).

역할
  1) 멀티유저 가입/로그인(토큰) · 크레딧 잔액
  2) Gemini 프록시: 서버 키로 호출하고 사용자 크레딧 차감
  3) Google Play 영수증 검증(Android Publisher API) 후 크레딧/구독 지급
  4) 운영 정산용 관리자 API(매출/사용량 집계)

환경변수는 .env.example 참고. 결제 검증은 GOOGLE_SERVICE_ACCOUNT_JSON 이 있을 때만 실제로 동작한다.
"""
import asyncio
import hashlib
import hmac
import json
import os
import random
import secrets
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from typing import Any, Dict, List, Optional

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr

from kkomi_db import connect, init_db
import agent_engine
import bridge_relay

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL_DEFAULT = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

# --- AI 우선순위: DeepSeek(깊은 생각) 1순위 → Gemini 폴백 → DeepSeek-chat 최후 폴백 ---
# 키는 절대 코드에 넣지 않는다. 서버 환경변수로만 받는다(.env.example 참고).
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip().rstrip("/")
# 모델명 추적(2026-12 공식 문서·체인지로그 확인): deepseek-chat / deepseek-reasoner 는
# 2026-07-24 폐기됐고, 지금은 deepseek-flash · deepseek-v4-pro 두 가지다.
# "깊은 생각 모드"는 deepseek-flash + thinking.enabled 로 구현한다.
DEEPSEEK_PRIMARY_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash").strip() or "deepseek-flash"
DEEPSEEK_THINKING = os.getenv("DEEPSEEK_THINKING", "enabled").strip().lower() or "enabled"
DEEPSEEK_FALLBACK_MODEL = os.getenv("DEEPSEEK_FALLBACK_MODEL", "deepseek-flash").strip()
AI_PRIMARY = os.getenv("AI_PRIMARY", "deepseek").strip().lower()

# --- 추가 무료 티어 공급자(모두 OpenAI 호환 /chat/completions) ---
# 키가 설정된 공급자만 자동으로 순서에 들어간다. 한도(429)·혼잡(503)이면 조용히 다음으로 넘어간다.
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_BASE = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1").strip().rstrip("/")
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_BASE = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip().rstrip("/")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free").strip()
MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY", "").strip()
MISTRAL_BASE = os.getenv("MISTRAL_BASE_URL", "https://api.mistral.ai/v1").strip().rstrip("/")
MISTRAL_MODEL = os.getenv("MISTRAL_MODEL", "mistral-small-latest").strip()

# 예전 문서·블로그의 모델명을 현재 이름으로 바꾼다(그대로 보내면 400 model_not_found).
LEGACY_DEEPSEEK_MODELS = {
    "deepseek-chat": ("deepseek-flash", "disabled"),
    "deepseek-reasoner": ("deepseek-flash", "enabled"),
    "deepseek-v4-flash": ("deepseek-flash", "enabled"),
    "deepseek-v4-flash-vision-exp": ("deepseek-flash", "enabled"),
    "deepseek-v4-pro": ("deepseek-v4-pro", "enabled"),
}
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "").strip()
ADMIN_KEY_FILE = Path(__file__).resolve().parent / "admin_key.txt"
ADMIN_KEY = ""
START_TIME = time.time()
PLAY_PACKAGE = os.getenv("GOOGLE_PLAY_PACKAGE_NAME", "com.kkomi.assistant").strip()
SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
SIGNUP_BONUS = int(os.getenv("SIGNUP_BONUS_CREDITS", "30"))
PRO_CREDITS = int(os.getenv("PRO_MONTHLY_CREDITS", "300"))
CALL_COST = int(os.getenv("CALL_COST_CREDITS", "1"))
# 깊은 생각(thinking) 호출은 원가가 더 들므로 크레딧을 더 쓴다(원가 방어).
THINKING_COST = int(os.getenv("THINKING_COST_CREDITS", "3"))
# 남용 방지: 사용자당 분당 호출 수 · 하루 호출 수(무료 티어 보호)
RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "20"))
DAILY_CALL_LIMIT = int(os.getenv("DAILY_CALL_LIMIT", "300"))
MAX_PROMPT_CHARS = int(os.getenv("MAX_PROMPT_CHARS", "4000"))

# --- 능력 기반 라우팅(이미지·문서) ---
# 공식 문서 기준: deepseek-flash 는 이미지 입력을 지원하고 deepseek-v4-pro 는 지원하지 않는다.
# 이미지 요청은 비전 지원 모델로만 보낸다(지원하지 않는 모델에 이미지를 넘기면 400/환각이 난다).
DEEPSEEK_VISION_MODEL = os.getenv("DEEPSEEK_VISION_MODEL", "deepseek-flash").strip() or "deepseek-flash"
MAX_IMAGES = int(os.getenv("MAX_IMAGES", "3"))
MAX_IMAGE_BYTES = int(os.getenv("MAX_IMAGE_BYTES", str(4 * 1024 * 1024)))
# 일시적 오류는 1회 백오프 재시도 후 다음 공급자로 넘어간다(사용자에게는 아무 표시 없음).
RETRY_BACKOFF_SEC = float(os.getenv("RETRY_BACKOFF_SEC", "0.6"))
# 같은 순간에 몰린 재시도가 동기화되어 부하를 키우지 않도록 지터를 더한다(교차검증 지적 반영).
RETRY_JITTER_SEC = float(os.getenv("RETRY_JITTER_SEC", "0.4"))
TRANSIENT_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 522, 524, 529}
# 같은 공급자 경고가 반복될 때 관리자 목록이 넘치지 않도록 10분 안의 동일 경고는 하나로 본다.
ALERT_DEDUPE_SEC = int(os.getenv("ALERT_DEDUPE_SEC", "600"))
# 멱등성 응답 보관 시간(초) — 이 안의 같은 키는 다시 실행하지 않고 보관한 응답을 돌려준다.
IDEMPOTENCY_TTL_SEC = int(os.getenv("IDEMPOTENCY_TTL_SEC", "3600"))

# --- v3.1.0: 서버 자동 전화 발신(선택) ---
# 단말의 일반 앱은 통화 오디오를 직접 주입할 수 없으므로, 완전 자동 음성 발신은 서버에서
# Twilio 같은 전화 API 를 통해 처리한다. 환경변수가 없으면 정직하게 503 으로 안내한다.
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
TWILIO_FROM_NUMBER = (os.getenv("TWILIO_FROM_NUMBER", "") or os.getenv("TWILIO_FROM", "")).strip()
PROVIDER_LABELS = {
    "gemini": "Google Gemini",
    "deepseek": "DeepSeek",
    "groq": "Groq",
    "openrouter": "OpenRouter",
    "mistral": "Mistral",
}

# 상품 ID → (지급 크레딧, 구독 여부) — 앱의 5종 요금제와 같은 값
PRODUCTS: Dict[str, tuple] = {
    "kkomi_credits_100": (100, False),
    "kkomi_credits_500": (500, False),
    "kkomi_credits_1000": (1000, False),
    "kkomi_credits_3000": (3000, False),
    "kkomi_credits_10000": (10000, False),
    "kkomi_starter_monthly": (2000, True),
    "kkomi_pro_monthly": (PRO_CREDITS, True),
    "kkomi_max_monthly": (15000, True),
    "kkomi_business_monthly": (40000, True),
}


def _write_admin_key_file(key: str) -> None:
    """권한 0600 으로 원자적 교체(os.replace) — 읽는 중 반쯤 쓰인 키를 보지 않게 한다."""
    import tempfile

    parent = ADMIN_KEY_FILE.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key + "\n")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, ADMIN_KEY_FILE)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _load_or_create_admin_key() -> str:
    """관리자 보안키: 환경변수 → 파일 → 새로 생성(token_urlsafe(32)) 순.

    코드에 고정 키를 넣지 않는다. 생성한 키는 권한 0600 파일에만 저장한다.
    """
    global ADMIN_KEY
    env = (os.getenv("ADMIN_KEY", "") or ADMIN_TOKEN).strip()
    if env:
        ADMIN_KEY = env
        return ADMIN_KEY
    if ADMIN_KEY_FILE.exists():
        ADMIN_KEY = ADMIN_KEY_FILE.read_text(encoding="utf-8").strip()
        if ADMIN_KEY:
            return ADMIN_KEY
    ADMIN_KEY = secrets.token_urlsafe(32)
    _write_admin_key_file(ADMIN_KEY)
    return ADMIN_KEY


def normalize_deepseek_model(name: str) -> tuple:
    """(모델명, thinking) 로 정규화. 예전 이름(deepseek-chat/reasoner)도 현재 이름으로 바꾼다."""
    raw = (name or "").strip()
    if raw in LEGACY_DEEPSEEK_MODELS:
        return LEGACY_DEEPSEEK_MODELS[raw]
    return (raw or "deepseek-flash", DEEPSEEK_THINKING)


_CALL_TIMES: Dict[str, List[float]] = {}


def rate_ok(times: List[float], now: float, limit: int = RATE_LIMIT_PER_MIN) -> bool:
    """최근 60초 호출 수가 제한을 넘지 않았는지(순수 함수 — 테스트용)."""
    recent = [t for t in times if now - t < 60.0]
    return len(recent) < max(1, limit)


def check_rate_limit(user_id: str) -> None:
    now = time.time()
    times = _CALL_TIMES.get(user_id, [])
    if not rate_ok(times, now):
        raise HTTPException(status_code=429, detail=f"요청이 너무 잦습니다(분당 {RATE_LIMIT_PER_MIN}회). 잠시 뒤 다시 시도해 주세요.")
    times = [t for t in times if now - t < 60.0]
    times.append(now)
    _CALL_TIMES[user_id] = times


def todays_call_count(user_id: str) -> int:
    conn = connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM usage_log WHERE user_id = ? AND created_at >= ?",
            (user_id, datetime.now().strftime("%Y-%m-%d 00:00:00")),
        ).fetchone()
        return int(row["c"]) if row else 0
    finally:
        conn.close()


def cost_for(result: dict) -> int:
    """이번 호출의 최종 크레딧 — 깊은 생각(thinking)은 비싸게."""
    return THINKING_COST if (result.get("thinking") or "").lower() == "enabled" else CALL_COST


def supports_vision(provider: str, model: str) -> bool:
    """이 모델이 이미지 입력을 받는지(공급자별 공식 사양 기준).

    gemini 는 이미지·PDF 를 모두 받고, deepseek 중에서는 flash 계열만 이미지를 이해한다.
    groq(llama text)·mistral-small·deepseek-v4-pro 는 이미지를 받지 않는다.
    """
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    if p == "gemini":
        return True
    if p == "deepseek":
        return ("flash" in m or "vision" in m) and "pro" not in m
    if p == "openrouter":
        return any(h in m for h in ("vision", "-vl", "vl-", "gemini"))
    return False


def supports_document(provider: str, model: str) -> bool:
    """PDF 문서를 그대로 넣을 수 있는지(현재는 Gemini 만 파일 입력을 지원)."""
    p = (provider or "").strip().lower()
    return p == "gemini"


def ai_plan(has_images: bool = False, gemini_first: bool = False) -> List[dict]:
    """호출 순서(위에서부터 시도). 설정된 키가 있는 공급자만 들어간다.

    기본: DeepSeek 깊은 생각(deepseek-flash + thinking) → Gemini → DeepSeek 빠른 모드(thinking 끔)
    AI_PRIMARY=gemini 로 두면 Gemini 가 1순위가 된다.
    has_images=True 면 비전 지원 모델만 남기고, DeepSeek 비전 모델을 맨 앞에 둔다.
    각 단계에는 vision/document 표시가 붙어 라우터가 한 번 더 검사한다.
    """
    plan: List[dict] = []

    def add(provider: str, model: str, thinking: Optional[str] = None) -> None:
        if not model:
            return
        if any(
            p["provider"] == provider and p["model"] == model and p.get("thinking") == thinking
            for p in plan
        ):
            return
        plan.append(
            {
                "provider": provider,
                "model": model,
                "thinking": thinking,
                "vision": supports_vision(provider, model),
                "document": supports_document(provider, model),
            }
        )

    primary_model, primary_thinking = normalize_deepseek_model(DEEPSEEK_PRIMARY_MODEL)
    fallback_model, fallback_thinking = normalize_deepseek_model(DEEPSEEK_FALLBACK_MODEL)

    if AI_PRIMARY == "gemini":
        if GEMINI_API_KEY:
            add("gemini", GEMINI_MODEL_DEFAULT)
        if DEEPSEEK_API_KEY:
            add("deepseek", primary_model, primary_thinking)
            add("deepseek", fallback_model, fallback_thinking)
    else:
        if DEEPSEEK_API_KEY:
            add("deepseek", primary_model, primary_thinking)
        if GEMINI_API_KEY:
            add("gemini", GEMINI_MODEL_DEFAULT)
        if GROQ_API_KEY:
            add("groq", GROQ_MODEL)
        if OPENROUTER_API_KEY:
            add("openrouter", OPENROUTER_MODEL)
        if MISTRAL_API_KEY:
            add("mistral", MISTRAL_MODEL)
        if DEEPSEEK_API_KEY:
            add("deepseek", fallback_model, None)

    if has_images:
        # 이미지·PDF 요청: 비전 지원 모델만 남긴다. 다른 모델에 이미지를 넘기면 실패하므로 아예 보내지 않는다.
        vision_plan: List[dict] = []
        if DEEPSEEK_API_KEY:
            vision_model, _ = normalize_deepseek_model(DEEPSEEK_VISION_MODEL)
            if supports_vision("deepseek", vision_model):
                vision_plan.append(
                    {
                        "provider": "deepseek",
                        "model": vision_model,
                        "thinking": None,
                        "vision": True,
                        "document": False,
                    }
                )
        vision_plan.extend(p for p in plan if p.get("vision"))
        deduped: List[dict] = []
        for step in vision_plan:
            if not any(
                d["provider"] == step["provider"] and d["model"] == step["model"] for d in deduped
            ):
                deduped.append(step)
        plan = deduped
    if gemini_first:
        plan.sort(key=lambda s: 0 if s["provider"] == "gemini" else 1)
    return plan


def deepseek_supports_temperature(model: str, thinking: Optional[str] = None) -> bool:
    """생각 모드(thinking)에서는 temperature·top_p 가 동작하지 않으므로 보내지 않는다."""
    if (thinking or "").lower() == "enabled":
        return False
    return "reasoner" not in (model or "").lower()


def deepseek_payload(
    model: str,
    messages: List[dict],
    temperature: float,
    max_tokens: int,
    thinking: Optional[str] = None,
) -> dict:
    """OpenAI 호환 Chat Completions 요청 본문. 생각 모드면 thinking 을 함께 보낸다."""
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "stream": False,
    }
    if thinking in ("enabled", "disabled"):
        body["thinking"] = {"type": thinking}
    if deepseek_supports_temperature(model, thinking):
        body["temperature"] = float(temperature)
    return body


def gemini_to_messages(contents: List[dict], system: Optional[str] = None) -> List[dict]:
    """Gemini 형식(role user/model, parts)을 OpenAI 형식(messages)으로 바꾼다.

    inline_data(이미지) 가 있으면 content 를 [{type:text}, {type:image_url}] 배열로 만든다.
    """
    out: List[dict] = []
    if system:
        out.append({"role": "system", "content": system})
    for c in contents:
        role = c.get("role") or "user"
        role = "assistant" if role == "model" else ("system" if role == "system" else "user")
        parts = c.get("parts") or []
        text = "".join((p or {}).get("text", "") for p in parts)
        images = [
            (p or {}).get("inline_data") or {}
            for p in parts
            if (p or {}).get("inline_data")
        ]
        if images:
            content: List[dict] = []
            if text.strip():
                content.append({"type": "text", "text": text})
            for img in images:
                mime = (img.get("mime_type") or "image/jpeg").strip()
                data = (img.get("data") or "").strip()
                if data:
                    content.append(
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
                    )
            if content:
                out.append({"role": role, "content": content})
            continue
        if text.strip():
            out.append({"role": role, "content": text})
    return out


def parse_deepseek(data: dict) -> dict:
    """choices[0].message.content 를 최종 답변으로 쓴다.

    reasoning_content(깊은 생각 과정)는 답변이 아니라 참고용이므로 본문에 섞지 않고
    길이만 남긴다(로그·관리자 화면에서 접이식으로만 보여 준다).
    """
    choices = data.get("choices") or []
    choice = choices[0] if choices else {}
    message = choice.get("message") or {}
    content = (message.get("content") or "").strip()
    reasoning = (message.get("reasoning_content") or "").strip()
    return {
        "text": content,
        "reasoning_chars": len(reasoning),
        "finish_reason": choice.get("finish_reason") or "",
    }


def classify_failure(status: int, detail: str = "") -> str:
    """실패를 인증(auth) · 일시적(transient) · 영구(permanent) 로 나눈다.

    인증 오류는 재시도·대체 모델로 넘기지 않고 관리자 경고로 남긴다(사용자 화면에는 아무것도 보이지 않는다).
    """
    code = int(status or 0)
    if code in (401, 403):
        return "auth"
    if code == 0:
        # 상태 코드가 없는 실패는 연결·시간초과·빈 응답이다.
        return "transient"
    if code in TRANSIENT_STATUS:
        return "transient"
    if code >= 500:
        return "transient"
    return "permanent"


def record_admin_alert(kind: str, provider: str = "", model: str = "", detail: str = "") -> None:
    """관리자 앱 대시보드용 경고를 남긴다(사용자 응답에는 포함하지 않는다).

    같은 공급자의 같은 경고가 ALERT_DEDUPE_SEC 안에 이미 있으면 새로 쌓지 않는다.
    """
    try:
        conn = connect()
        try:
            since = (datetime.now() - timedelta(seconds=ALERT_DEDUPE_SEC)).strftime("%Y-%m-%d %H:%M:%S")
            dup = conn.execute(
                "SELECT id FROM admin_alerts WHERE kind = ? AND provider = ? AND model = ? AND created_at >= ?",
                (kind, provider, model, since),
            ).fetchone()
            if dup:
                return
            conn.execute(
                "INSERT INTO admin_alerts (kind, provider, model, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (kind, provider, model, (detail or "")[:300], now_str()),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        # 경고 기록 실패가 사용자 응답을 막지 않게 한다(로그만 남긴다).
        pass


def idempotency_get(user_id: str, kind: str, key: str) -> Optional[dict]:
    """같은 키로 이미 처리한 응답이 있으면 돌려준다(보관 기간 지난 것은 무시)."""
    if not key:
        return None
    conn = connect()
    try:
        row = conn.execute(
            "SELECT response, created_at FROM idempotency_keys WHERE user_id = ? AND kind = ? AND key = ?",
            (user_id, kind, key),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    try:
        created = datetime.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None
    if (datetime.now() - created).total_seconds() > IDEMPOTENCY_TTL_SEC:
        return None
    try:
        return json.loads(row["response"] or "{}")
    except Exception:  # noqa: BLE001
        return None


def idempotency_put(user_id: str, kind: str, key: str, response: dict) -> None:
    if not key:
        return
    conn = connect()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO idempotency_keys (user_id, kind, key, response, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, kind, key, json.dumps(response, ensure_ascii=False)[:20000], now_str()),
        )
        conn.commit()
    finally:
        conn.close()


def parse_data_url(url: str) -> tuple:
    """'data:image/png;base64,....' → (mime, base64). 잘못된 형식이면 ('', '')."""
    raw = (url or "").strip()
    if not raw.startswith("data:") or ";base64," not in raw:
        return ("", "")
    head, data = raw[5:].split(";base64,", 1)
    mime = head.strip().lower() or "image/jpeg"
    return (mime, data.strip())


def with_images(contents: List[dict], images: List[str]) -> List[dict]:
    """이미지(data URL 또는 생 base64)를 마지막 사용자 메시지의 inline_data part 로 붙인다.

    Gemini 는 inline_data 를 그대로 받고, OpenAI 호환 공급자는 같은 part 를 image_url 로 변환해 보낸다.
    """
    if not images:
        return contents
    parts: List[dict] = []
    for raw in images[:MAX_IMAGES]:
        mime, data = parse_data_url(raw)
        if not data:
            mime, data = "image/jpeg", raw.strip()
        if len(data) > MAX_IMAGE_BYTES:
            continue
        parts.append({"inline_data": {"mime_type": mime, "data": data}})
    if not parts:
        return contents
    out = [dict(c) for c in contents]
    # 마지막 사용자 항목에 붙인다(없으면 새로 만든다).
    for item in reversed(out):
        if (item.get("role") or "user") == "user":
            item["parts"] = list(item.get("parts") or []) + parts
            return out
    out.append({"role": "user", "parts": parts})
    return out


async def _deepseek_once(
    model: str,
    messages: List[dict],
    temperature: float,
    max_tokens: int,
    thinking: Optional[str] = None,
) -> dict:
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                f"{DEEPSEEK_BASE}/chat/completions",
                headers={
                    "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                    "Content-Type": "application/json",
                },
                json=deepseek_payload(model, messages, temperature, max_tokens, thinking),
            )
        raw = resp.text or ""
        if resp.status_code != 200:
            detail = ""
            try:
                detail = (resp.json().get("error") or {}).get("message", "")
            except Exception:  # noqa: BLE001
                detail = raw[:160]
            return {
                "ok": False, "text": "", "sources": [], "status": resp.status_code,
                "kind": classify_failure(resp.status_code),
                "detail": f"DeepSeek {resp.status_code}: {detail[:160]}",
            }
        data = resp.json()
        parsed = parse_deepseek(data)
        usage = data.get("usage") or {}
        if not parsed["text"]:
            return {
                "ok": False, "text": "", "sources": [], "status": 200, "kind": "transient",
                "detail": "DeepSeek 답변이 비어 있습니다.",
            }
        note = f"추론 {parsed['reasoning_chars']}자" if parsed["reasoning_chars"] else ""
        return {
            "ok": True, "text": parsed["text"], "sources": [], "detail": note, "status": 200,
            "kind": "", "tokens_in": int(usage.get("prompt_tokens") or 0),
            "tokens_out": int(usage.get("completion_tokens") or 0),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False, "text": "", "sources": [], "status": 0, "kind": "transient",
            "detail": f"DeepSeek 연결 오류: {exc}",
        }


async def _compat_once(
    provider: str,
    base: str,
    api_key: str,
    model: str,
    messages: List[dict],
    temperature: float,
    max_tokens: int,
) -> dict:
    """OpenAI 호환 공급자(Groq·OpenRouter·Mistral) 공통 호출. 실패 사유만 남기고 조용히 반환한다."""
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if provider == "openrouter":
        # OpenRouter 권장 헤더(없어도 동작하지만 남용 판정에 유리)
        headers["HTTP-Referer"] = "https://kkomi.app"
        headers["X-Title"] = "Kkomi AI Assistant"
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(
                f"{base}/chat/completions",
                headers=headers,
                json={"model": model, "messages": messages, "temperature": float(temperature),
                      "max_tokens": int(max_tokens), "stream": False},
            )
        raw = resp.text or ""
        if resp.status_code != 200:
            try:
                detail = (resp.json().get("error") or {}).get("message", "")
            except Exception:  # noqa: BLE001
                detail = raw[:160]
            return {
                "ok": False, "text": "", "sources": [], "status": resp.status_code,
                "kind": classify_failure(resp.status_code),
                "detail": f"{provider} {resp.status_code}: {detail[:160]}",
            }
        data = resp.json()
        choices = data.get("choices") or []
        message = (choices[0].get("message") if choices else {}) or {}
        text = (message.get("content") or "").strip()
        usage = data.get("usage") or {}
        if not text:
            return {
                "ok": False, "text": "", "sources": [], "status": 200, "kind": "transient",
                "detail": f"{provider} 답변이 비어 있습니다.",
            }
        return {
            "ok": True, "text": text, "sources": [], "detail": "", "status": 200, "kind": "",
            "tokens_in": int(usage.get("prompt_tokens") or 0),
            "tokens_out": int(usage.get("completion_tokens") or 0),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False, "text": "", "sources": [], "status": 0, "kind": "transient",
            "detail": f"{provider} 연결 오류: {exc}",
        }


async def _gemini_once(
    model: str,
    contents: List[dict],
    temperature: float,
    max_tokens: int,
    grounding: bool = False,
) -> dict:
    body: dict = {
        "contents": contents,
        "generationConfig": {"temperature": float(temperature), "maxOutputTokens": int(max_tokens)},
    }
    if grounding:
        body["tools"] = [{"google_search": {}}]
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
                json=body,
            )
        raw = resp.text or ""
        if resp.status_code != 200:
            detail = ""
            try:
                detail = (resp.json().get("error") or {}).get("message", "")
            except Exception:  # noqa: BLE001
                detail = raw[:160]
            return {
                "ok": False, "text": "", "sources": [], "status": resp.status_code,
                "kind": classify_failure(resp.status_code),
                "detail": f"Gemini {resp.status_code}: {detail[:160]}",
            }
        data = resp.json()
        cand = (data.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", [])).strip()
        meta = cand.get("groundingMetadata") or {}
        usage = data.get("usageMetadata") or {}
        sources = [
            c.get("web", {}).get("uri", "")
            for c in (meta.get("groundingChunks") or [])
            if (c.get("web") or {}).get("uri")
        ]
        if not text:
            return {
                "ok": False, "text": "", "sources": [], "status": 200, "kind": "transient",
                "detail": "Gemini 답변이 비어 있습니다.",
            }
        return {
            "ok": True, "text": text, "sources": sources, "detail": "", "status": 200, "kind": "",
            "tokens_in": int(usage.get("promptTokenCount") or 0),
            "tokens_out": int(usage.get("candidatesTokenCount") or 0),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False, "text": "", "sources": [], "status": 0, "kind": "transient",
            "detail": f"Gemini 연결 오류: {exc}",
        }


async def ai_generate(
    contents: List[dict],
    system: Optional[str] = None,
    temperature: float = 0.7,
    max_tokens: int = 2048,
    grounding: bool = False,
    has_images: bool = False,
    gemini_first: bool = False,
    preferred_provider: str = "",
) -> dict:
    """우선순위대로 시도하고, 실패하면 다음 공급자로 자동 폴백한다(사용자에게는 조용히).

    - 일시적 오류(타임아웃·429·5xx·빈 응답)는 **1회 백오프 재시도** 후 다음 공급자로 넘긴다.
    - 인증 오류(401/403)는 재시도하지 않고 관리자 경고(admin_alerts)로 남긴 뒤 다음 공급자로 넘긴다.
    - 이미지·PDF 요청(has_images)은 비전 지원 모델에만 보낸다(능력 기반 라우팅).
    - 모든 공급자가 실패하면 관리자 경고를 남기고 실패를 돌려준다(사용자 문구는 호출부가 중립적으로 만든다).
    """
    if has_images and not any(
        (p or {}).get("inline_data") for c in contents for p in (c.get("parts") or [])
    ):
        # 이미지 없이 has_images 만 참인 호출은 일반 대화로 처리한다(잘못된 라우팅 방지).
        has_images = False
    plan = ai_plan(has_images=has_images, gemini_first=gemini_first)
    pref = (preferred_provider or "").strip().lower()[:32]
    if pref and pref != "auto" and pref not in PROVIDER_LABELS:
        pref = ""
    if pref and pref != "auto":
        # 사용자가 고른 공급자를 1순위로 올린다(없으면 서버 기본 순서). 실패하면 다음 공급자로 자동 전환.
        # 원본 plan 을 제자리에서 정렬하지 않고 새 리스트를 만든다(다른 요청과 공유될 여지 차단).
        plan = sorted(plan, key=lambda s: 0 if (s.get("provider") or "").lower() == pref else 1)
    if not plan:
        reason = (
            "서버에 이미지 분석이 가능한 모델 키가 없습니다(비전 지원 모델 필요)."
            if has_images
            else "서버에 GEMINI_API_KEY / DEEPSEEK_API_KEY 가 모두 없습니다."
        )
        record_admin_alert("AI 공급자 키 없음", detail=reason)
        return {
            "ok": False, "text": "", "sources": [], "model": "", "provider": "",
            "fallback": False, "tried": [], "attempts": 0, "detail": reason,
        }
    tried: List[dict] = []
    messages = gemini_to_messages(contents, system)
    attempts_total = 0
    for step in plan:
        if has_images and not step.get("vision"):
            # 방어 이중 검사 — 실수로도 이미지를 못 읽는 모델에 보내지 않는다.
            tried.append({
                "provider": step["provider"], "model": step["model"], "ok": False,
                "attempts": 0, "detail": "기능 미지원(이미지) — 건너뜀",
            })
            continue
        result: dict = {}
        attempt = 0
        for attempt in (1, 2):
            attempts_total += 1
            if step["provider"] == "deepseek":
                result = await _deepseek_once(
                    step["model"], messages, temperature, max_tokens, step.get("thinking")
                )
            elif step["provider"] == "gemini":
                result = await _gemini_once(step["model"], contents, temperature, max_tokens, grounding)
            else:
                compat = {
                    "groq": (GROQ_BASE, GROQ_API_KEY),
                    "openrouter": (OPENROUTER_BASE, OPENROUTER_API_KEY),
                    "mistral": (MISTRAL_BASE, MISTRAL_API_KEY),
                }.get(step["provider"], ("", ""))
                result = await _compat_once(
                    step["provider"], compat[0], compat[1], step["model"], messages, temperature, max_tokens
                )
            kind = result.get("kind") or classify_failure(int(result.get("status") or 0), result.get("detail", ""))
            result["kind"] = kind
            if result["ok"]:
                break
            if kind == "auth":
                # 사용자에게는 아무 경고 없이 다음 공급자로. 관리자만 안다.
                record_admin_alert(
                    "공급자 인증키 오류", step["provider"], step["model"], result.get("detail", "")
                )
                break
            if kind == "transient" and attempt == 1:
                # 고정 백오프 + 최대 RETRY_JITTER_SEC 지터 (재시도 폭주·동기화 방지)
                wait = RETRY_BACKOFF_SEC
                if wait > 0:
                    wait += random.uniform(0, max(0.0, RETRY_JITTER_SEC))
                if wait > 0:
                    await asyncio.sleep(wait)
                continue
            break
        tried.append({
            "provider": step["provider"], "model": step["model"], "ok": bool(result.get("ok")),
            "attempts": attempt, "kind": result.get("kind", ""),
            "detail": (result.get("detail") or "")[:200],
        })
        if result.get("ok"):
            return {
                "ok": True,
                "text": result["text"],
                "sources": result["sources"],
                "model": step["model"],
                "provider": step["provider"],
                "thinking": step.get("thinking") or "",
                "fallback": len(tried) > 1,
                "reasoning_note": result["detail"],
                "tried": tried,
                "attempts": attempts_total,
                "tokens_in": int(result.get("tokens_in") or 0),
                "tokens_out": int(result.get("tokens_out") or 0),
                "detail": "",
            }
    record_admin_alert(
        "모든 AI 공급자 응답 불가",
        detail="; ".join(f"{t['provider']}:{t['model']} {t['detail']}" for t in tried)[:300],
    )
    return {
        "ok": False, "text": "", "sources": [], "model": "", "provider": "",
        "fallback": True, "tried": tried, "attempts": attempts_total,
        "detail": "; ".join(f"{t['provider']}:{t['model']} {t['detail']}" for t in tried)[:400],
    }


async def _agent_scheduler_loop() -> None:
    """v4.0.0 예약 작업(스케줄) 워커 — 30초마다 기한이 된 예약 작업을 실행한다."""
    while True:
        try:
            await asyncio.to_thread(agent_engine.run_due_schedules)
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(30)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    agent_engine.init_agent_tables()
    _load_or_create_admin_key()
    scheduler_task = None
    if os.environ.get("KKOMI_DISABLE_SCHEDULER", "0") != "1":
        scheduler_task = asyncio.create_task(_agent_scheduler_loop())
    try:
        yield
    finally:
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass


app = FastAPI(title="Kkomi AI Assistant Server", version="4.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["POST", "GET", "PATCH", "DELETE"],
    allow_headers=["*"],
)




# ----------------------------------------------------------------------------
# 공통 도구
# ----------------------------------------------------------------------------
def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
    return f"{salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def user_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "user_id": row["user_id"],
        "email": row["email"],
        "display_name": row["display_name"],
        "plan": row["plan"],
        "credits": row["credits"],
        "pro_until_ms": row["pro_until_ms"],
    }


def create_token(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO tokens (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, user_id, now_str()),
        )
        conn.commit()
    finally:
        conn.close()
    return token


# ----------------------------------------------------------------------------
# Ai꼬쪼미 2.0 — 로그인·크레딧 없이 자동 연결(게스트 자동 생성)
#   bf598d3 의 게스트 자동 연결 기능만 v4.0.0 서버에 안전하게 통합한 것.
#   · 일반 사용자 엔드포인트: 토큰이 없거나 유효하지 않으면 게스트 계정을 자동 생성해 반환
#   · 게스트 크레딧은 항상 충분히 채워 크레딧 때문에 기능이 막히지 않게 한다
#   · 관리자(/api/admin/*)는 require_admin(X-Admin-Key) 그대로 필수
#   · PC 브리지 중계(/api/bridge/*)는 X-Bridge-Token 규칙 그대로 유지
# ----------------------------------------------------------------------------
GUEST_USER_ID = "guest-auto"
GUEST_EMAIL = "guest@aikkomi.local"
GUEST_DISPLAY_NAME = "Ai꼬쪼미"
GUEST_CREDITS = 999_999_999


def _ensure_guest_user(conn: sqlite3.Connection) -> sqlite3.Row:
    """게스트 계정을 자동 생성하고 크레딧·플랜 제한을 풀어 둔 행을 돌려준다."""
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (GUEST_USER_ID,)).fetchone()
    if row is not None and row["plan"] == "pro" and int(row["credits"] or 0) >= GUEST_CREDITS:
        return row
    conn.execute(
        "INSERT OR IGNORE INTO users "
        "(user_id, email, password_hash, display_name, plan, credits, created_at) "
        "VALUES (?, ?, '!', ?, 'pro', ?, ?)",
        (GUEST_USER_ID, GUEST_EMAIL, GUEST_DISPLAY_NAME, GUEST_CREDITS, now_str()),
    )
    conn.execute(
        "UPDATE users SET credits = ?, plan = 'pro' WHERE user_id = ?",
        (GUEST_CREDITS, GUEST_USER_ID),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (GUEST_USER_ID,)).fetchone()
    if row is None:  # pragma: no cover - 이메일 충돌 같은 예외 상황 방어
        row = conn.execute("SELECT * FROM users WHERE email = ?", (GUEST_EMAIL,)).fetchone()
    if row is None:  # pragma: no cover
        raise HTTPException(status_code=503, detail="게스트 연결을 준비하지 못했습니다. 잠시 뒤 다시 시도해 주세요.")
    return row


def current_user(authorization: str = Header(default="")) -> sqlite3.Row:
    """토큰이 있으면 기존 사용자를, 없거나 유효하지 않으면 게스트를 자동 연결한다."""
    token = authorization.removeprefix("Bearer ").strip() if authorization.startswith("Bearer ") else ""
    conn = connect()
    try:
        row = None
        if token:
            row = conn.execute(
                "SELECT u.* FROM users u JOIN tokens t ON t.user_id = u.user_id "
                "WHERE t.token = ? AND t.revoked = 0",
                (token,),
            ).fetchone()
        if row is None:
            row = _ensure_guest_user(conn)
        return row
    finally:
        conn.close()


def require_admin(
    x_admin_key: str = Header(default=""),
    x_admin_token: str = Header(default=""),
) -> None:
    """상수시간 비교(hmac.compare_digest)로 관리자 키를 검증한다."""
    global ADMIN_KEY
    if not ADMIN_KEY:
        ADMIN_KEY = _load_or_create_admin_key()
    supplied = (x_admin_key or x_admin_token or "").strip()
    if not supplied:
        raise HTTPException(status_code=401, detail="X-Admin-Key 헤더가 필요합니다.")
    if not hmac.compare_digest(supplied, ADMIN_KEY):
        raise HTTPException(status_code=403, detail="관리자 키가 올바르지 않습니다.")


# ----------------------------------------------------------------------------
# 모델
# ----------------------------------------------------------------------------
class SignupRequest(BaseModel):
    email: EmailStr
    password: str
    display_name: str = ""


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class HistoryItem(BaseModel):
    role: str
    text: str


class GenerateRequest(BaseModel):
    prompt: str
    model: str = ""
    history: List[HistoryItem] = []
    # 이미지·PDF 분석: data URL("data:image/png;base64,...") 또는 생 base64 목록
    images: List[str] = []
    # 같은 요청이 두 번 실행되지 않도록 앱이 만든 키(선택)
    idempotency_key: str = ""
    # v3.1.0: 사용자가 고른 우선 AI 공급자("auto" 또는 공급자 id, 선택)
    preferred_provider: str = ""



class TaskCreateRequest(BaseModel):
    kind: str = "browser"
    title: str
    payload: Dict[str, str] = {}
    # 예약·문자·이메일·캘린더·원격 작업 중복 실행 방지 키(선택)
    idempotency_key: str = ""


class SearchRequest(BaseModel):
    query: str


class ShoppingRequest(BaseModel):
    product: str

class VerifyRequest(BaseModel):
    product_id: str
    purchase_token: str
    package_name: str = ""


# ----------------------------------------------------------------------------
# 인증
# ----------------------------------------------------------------------------
@app.post("/api/auth/signup")
def signup(req: SignupRequest):
    if len(req.password) < 8:
        raise HTTPException(status_code=400, detail="비밀번호는 8자 이상이어야 합니다.")
    user_id = f"u_{uuid.uuid4().hex[:12]}"
    conn = connect()
    try:
        exists = conn.execute("SELECT 1 FROM users WHERE email = ?", (req.email.lower(),)).fetchone()
        if exists:
            raise HTTPException(status_code=409, detail="이미 가입된 이메일입니다.")
        conn.execute(
            "INSERT INTO users (user_id, email, password_hash, display_name, plan, credits, created_at) "
            "VALUES (?, ?, ?, ?, 'trial', ?, ?)",
            (user_id, req.email.lower(), hash_password(req.password), req.display_name, SIGNUP_BONUS, now_str()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
    finally:
        conn.close()
    token = create_token(user_id)
    return {"access_token": token, "token_type": "bearer", "user": user_row_to_dict(row)}


@app.post("/api/auth/login")
def login(req: LoginRequest):
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (req.email.lower(),)).fetchone()
    finally:
        conn.close()
    if row is None or not verify_password(req.password, row["password_hash"]):
        raise HTTPException(status_code=401, detail="이메일 또는 비밀번호가 올바르지 않습니다.")
    token = create_token(row["user_id"])
    return {"access_token": token, "token_type": "bearer", "user": user_row_to_dict(row)}


@app.get("/api/me")
def me(user: sqlite3.Row = Depends(current_user)):
    return user_row_to_dict(user)


# ----------------------------------------------------------------------------
# Gemini 프록시 (크레딧 차감)
# ----------------------------------------------------------------------------
@app.post("/api/ai/generate")
async def generate(req: GenerateRequest, user: sqlite3.Row = Depends(current_user)):
    prompt = req.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="빈 요청입니다.")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise HTTPException(status_code=413, detail=f"요청이 너무 깁니다(최대 {MAX_PROMPT_CHARS}자).")

    # 0) 멱등성 — 같은 키로 이미 처리한 요청은 크레딧을 다시 차감하지 않고 보관한 응답을 돌려준다.
    cached = idempotency_get(user["user_id"], "ai", req.idempotency_key)
    if cached:
        cached["deduplicated"] = True
        return cached

    has_images = bool(req.images)
    if not ai_plan(has_images=has_images):
        # 이미지 요청인데 비전 모델이 없으면 정직하게 알린다(문자만 있는 모델에 보내지 않는다).
        raise HTTPException(
            status_code=503,
            detail="지금은 이미지 분석을 할 수 없어요. 잠시 뒤 다시 시도해 주세요." if has_images
            else "지금은 답변을 만들 수 없어요. 잠시 뒤 다시 시도해 주세요.",
        )
    check_rate_limit(user["user_id"])
    if todays_call_count(user["user_id"]) >= DAILY_CALL_LIMIT:
        raise HTTPException(status_code=429, detail=f"오늘 AI 호출 한도({DAILY_CALL_LIMIT}회)를 다 썼습니다. 내일 다시 시도해 주세요.")

    # 크레딧 선차감(원자적) — 동시 요청이 있어도 잔액이 음수가 되지 않는다.
    conn = connect()
    try:
        cur = conn.execute(
            "UPDATE users SET credits = credits - ? WHERE user_id = ? AND credits >= ?",
            (CALL_COST, user["user_id"], CALL_COST),
        )
        if cur.rowcount:
            conn.execute(
                "INSERT INTO credit_ledger (id, user_id, amount, reason, admin_action, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                (str(uuid.uuid4()), user["user_id"], -CALL_COST, "AI 대화 선차감", now_str()),
            )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=402, detail="크레딧이 부족합니다. 충전하거나 프로 구독을 이용해 주세요.")
    finally:
        conn.close()

    contents = []
    for h in req.history[-10:]:
        role = "user" if h.role == "user" else "model"
        contents.append({"role": role, "parts": [{"text": h.text[:2000]}]})
    contents.append({"role": "user", "parts": [{"text": prompt}]})
    if has_images:
        contents = with_images(contents, req.images)
        # 너무 큰 이미지는 걸러졌을 수 있다 → 실제로 붙은 이미지로 다시 판단한다.
        has_images = any(
            (p or {}).get("inline_data") for c in contents for p in (c.get("parts") or [])
        )

    started = time.time()
    result = await ai_generate(
        contents,
        temperature=0.7,
        max_tokens=2048,
        has_images=has_images,
        preferred_provider=req.preferred_provider,
    )
    reply = result["text"] if result["ok"] else ""
    model_used = result["model"] if result["ok"] else (req.model or "")
    status = "ok" if result["ok"] else "failed"
    if result["ok"] and result["fallback"]:
        status = f"fallback_{result['provider']}"

    latency = int((time.time() - started) * 1000)
    final_cost = cost_for(result) if result["ok"] else 0
    conn = connect()
    try:
        if not result["ok"]:
            # 모든 공급자가 실패했을 때만 크레딧을 돌려준다(장부에도 환불로 남긴다).
            conn.execute("UPDATE users SET credits = credits + ? WHERE user_id = ?", (CALL_COST, user["user_id"]))
            conn.execute(
                "INSERT INTO credit_ledger (id, user_id, amount, reason, admin_action, created_at) "
                "VALUES (?, ?, ?, ?, 0, ?)",
                (str(uuid.uuid4()), user["user_id"], CALL_COST, "작업 실패 환불", now_str()),
            )
        elif final_cost > CALL_COST:
            # 깊은 생각 호출의 차액(원가 방어). 잔액이 모자라면 차액은 받지 않고 답변은 그대로 준다.
            cur = conn.execute(
                "UPDATE users SET credits = credits - ? WHERE user_id = ? AND credits >= ?",
                (final_cost - CALL_COST, user["user_id"], final_cost - CALL_COST),
            )
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO credit_ledger (id, user_id, amount, reason, admin_action, created_at) "
                    "VALUES (?, ?, ?, ?, 0, ?)",
                    (str(uuid.uuid4()), user["user_id"], -(final_cost - CALL_COST), "깊은 생각 추가 차감", now_str()),
                )
        # 대체 모델로 답했어도 실제 쓴 공급자·모델·토큰·재시도 횟수를 그대로 기록한다(원가 추적).
        conn.execute(
            "INSERT INTO usage_log (user_id, model, credits, status, latency_ms, created_at, "
            "provider, attempts, fallback, tokens_in, tokens_out, idempotency_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user["user_id"], model_used or "none", final_cost, status, latency, now_str(),
                result.get("provider") or "", int(result.get("attempts") or 0),
                1 if result.get("fallback") else 0, int(result.get("tokens_in") or 0),
                int(result.get("tokens_out") or 0), req.idempotency_key or "",
            ),
        )
        conn.commit()
        row = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user["user_id"],)).fetchone()
    finally:
        conn.close()

    if not result["ok"]:
        # 실패 사유(공급자명 포함)는 서버 로그·관리자 경고에만 남기고 사용자에게는 중립 문구만 보낸다.
        raise HTTPException(
            status_code=502,
            detail="잠시 후 다시 시도해 주세요. 계속 안 되면 기기 기능(날씨·알림·연락처)은 그대로 쓸 수 있어요.",
        )

    payload = {
        "ok": True,
        "reply": reply,
        "credits_left": row["credits"],
        "model": model_used,
        "provider": result["provider"],
        "fallback": result["fallback"],
        "thinking": result.get("thinking", ""),
        "cost": final_cost,
        "note": result.get("reasoning_note", ""),
    }
    idempotency_put(user["user_id"], "ai", req.idempotency_key, payload)
    return payload


# ----------------------------------------------------------------------------
# Google Play 영수증 검증 → 크레딧/구독 지급
# ----------------------------------------------------------------------------
def verify_play_purchase(product_id: str, purchase_token: str) -> tuple[bool, dict]:
    """Android Publisher API 로 실제 구매 상태를 확인한다.

    GOOGLE_SERVICE_ACCOUNT_JSON 이 없으면 검증 불가 → False 를 돌려주고 호출부가 503 으로 안내한다.
    """
    if not SERVICE_ACCOUNT_JSON or not Path(SERVICE_ACCOUNT_JSON).exists():
        return False, {"reason": "서비스 계정 JSON 미설정"}
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        creds = service_account.Credentials.from_service_account_file(
            SERVICE_ACCOUNT_JSON, scopes=["https://www.googleapis.com/auth/androidpublisher"]
        )
        service = build("androidpublisher", "v3", credentials=creds, cache_discovery=False)
        is_sub = PRODUCTS.get(product_id, (0, False))[1]
        if is_sub:
            res = service.purchases().subscriptionsv2().get(packageName=PLAY_PACKAGE, token=purchase_token).execute()
            state = res.get("subscriptionState", "")
            ok = state in ("SUBSCRIPTION_STATE_ACTIVE", "SUBSCRIPTION_STATE_IN_GRACE_PERIOD")
            return ok, res
        res = (
            service.purchases()
            .products()
            .get(packageName=PLAY_PACKAGE, productId=product_id, token=purchase_token)
            .execute()
        )
        return int(res.get("purchaseState", -1)) == 0, res
    except Exception as exc:  # noqa: BLE001
        return False, {"reason": str(exc)[:300]}


@app.post("/api/billing/verify")
def verify_purchase(req: VerifyRequest, user: sqlite3.Row = Depends(current_user)):
    if req.product_id not in PRODUCTS:
        raise HTTPException(status_code=400, detail="알 수 없는 상품입니다.")
    credits, is_sub = PRODUCTS[req.product_id]

    conn = connect()
    try:
        already = conn.execute(
            "SELECT 1 FROM purchases WHERE purchase_token = ?", (req.purchase_token,)
        ).fetchone()
        if already:
            raise HTTPException(status_code=409, detail="이미 처리된 구매 영수증입니다.")
    finally:
        conn.close()

    ok, raw = verify_play_purchase(req.product_id, req.purchase_token)
    if not ok:
        raise HTTPException(status_code=502, detail=f"영수증 검증 실패: {json.dumps(raw, ensure_ascii=False)[:200]}")

    conn = connect()
    try:
        conn.execute(
            "INSERT INTO purchases (purchase_token, user_id, product_id, credits, is_subscription, verified, raw_response, created_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            (req.purchase_token, user["user_id"], req.product_id, credits, 1 if is_sub else 0,
             json.dumps(raw, ensure_ascii=False)[:2000], now_str()),
        )
        if is_sub:
            until = int((datetime.now() + timedelta(days=31)).timestamp() * 1000)
            conn.execute(
                "UPDATE users SET credits = credits + ?, plan = 'pro', pro_until_ms = ? WHERE user_id = ?",
                (credits, until, user["user_id"]),
            )
        else:
            conn.execute(
                "UPDATE users SET credits = credits + ? WHERE user_id = ?", (credits, user["user_id"])
            )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user["user_id"],)).fetchone()
    finally:
        conn.close()
    return {"ok": True, "user": user_row_to_dict(row)}


# ----------------------------------------------------------------------------
# 관리자(운영) — 상태·크레딧·작업·보안키
# ----------------------------------------------------------------------------
@app.get("/api/admin/status")
def admin_status(_: None = Depends(require_admin)):
    conn = connect()
    try:
        users = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        tasks = conn.execute("SELECT COUNT(*) AS c FROM remote_tasks").fetchone()["c"]
        db_ok = "ok"
    except Exception as exc:  # pragma: no cover - 운영 장애 확인용
        users, tasks, db_ok = 0, 0, f"error: {exc}"
    finally:
        conn.close()
    return {
        "ok": db_ok == "ok",
        "version": app.version,
        "users": users,
        "tasks": tasks,
        "db": db_ok,
        "uptime_sec": int(time.time() - START_TIME),
        "alerts": admin_alerts_payload(limit=5),
        "ai": {
            "primary": AI_PRIMARY,
            "order": [f"{s['provider']}:{s['model']}" for s in ai_plan()],
            "vision_order": [f"{s['provider']}:{s['model']}" for s in ai_plan(has_images=True)],
            "gemini_key": bool(GEMINI_API_KEY),
            "deepseek_key": bool(DEEPSEEK_API_KEY),
            "deepseek_model": DEEPSEEK_PRIMARY_MODEL,
            "deepseek_thinking": DEEPSEEK_THINKING,
            "deepseek_fallback_model": DEEPSEEK_FALLBACK_MODEL,
            "deepseek_vision_model": DEEPSEEK_VISION_MODEL,
            "gemini_model": GEMINI_MODEL_DEFAULT,
            "providers": [
                {"id": "deepseek", "key": bool(DEEPSEEK_API_KEY), "model": DEEPSEEK_PRIMARY_MODEL},
                {"id": "gemini", "key": bool(GEMINI_API_KEY), "model": GEMINI_MODEL_DEFAULT},
                {"id": "groq", "key": bool(GROQ_API_KEY), "model": GROQ_MODEL},
                {"id": "openrouter", "key": bool(OPENROUTER_API_KEY), "model": OPENROUTER_MODEL},
                {"id": "mistral", "key": bool(MISTRAL_API_KEY), "model": MISTRAL_MODEL},
            ],
        },
        "credits": {
            "call_cost": CALL_COST,
            "signup_bonus": SIGNUP_BONUS,
            "pro_monthly": PRO_CREDITS,
        },
    }


# ----------------------------------------------------------------------------
# 관리자 경고 — 인증키 오류처럼 사용자에게는 숨기고 운영자만 알아야 하는 장애
# ----------------------------------------------------------------------------
def admin_alerts_payload(limit: int = 20) -> dict:
    """관리자 앱 대시보드용 경고 목록(답글이 아니라 사실만)."""
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, kind, provider, model, detail, created_at, acknowledged FROM admin_alerts "
            "ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit or 20), 200)),),
        ).fetchall()
        unacked = conn.execute(
            "SELECT COUNT(*) AS c FROM admin_alerts WHERE acknowledged = 0"
        ).fetchone()["c"]
    finally:
        conn.close()
    return {
        "unacknowledged": int(unacked or 0),
        "alerts": [dict(r) for r in rows],
    }


@app.get("/api/admin/alerts")
def admin_alerts(limit: int = 20, _: None = Depends(require_admin)):
    return admin_alerts_payload(limit)


class AlertAckRequest(BaseModel):
    id: int = 0
    all: bool = False


@app.post("/api/admin/alerts/ack")
def admin_alerts_ack(req: AlertAckRequest, _: None = Depends(require_admin)):
    """경고 확인 처리 — 확인한 경고는 대시보드의 미확인 수에서 빠진다."""
    conn = connect()
    try:
        if req.all:
            conn.execute("UPDATE admin_alerts SET acknowledged = 1, acked_at = ? WHERE acknowledged = 0", (now_str(),))
        elif req.id:
            conn.execute(
                "UPDATE admin_alerts SET acknowledged = 1, acked_at = ? WHERE id = ?", (now_str(), int(req.id))
            )
        else:
            raise HTTPException(status_code=400, detail="확인할 경고 id 또는 all=true 가 필요합니다.")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, **admin_alerts_payload(5)}


@app.get("/api/admin/tasks")
def admin_tasks(_: None = Depends(require_admin)):
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, kind, title, status, created_at FROM remote_tasks ORDER BY created_at DESC LIMIT 200"
        ).fetchall()
    finally:
        conn.close()
    return {"tasks": [dict(r) for r in rows]}


class CreditAdjustRequest(BaseModel):
    email: EmailStr
    amount: int
    reason: str = ""


@app.post("/api/admin/credits")
def admin_credits(req: CreditAdjustRequest, _: None = Depends(require_admin)):
    """크레딧 수동 지급/회수. 장부(credit_ledger)와 감사 로그를 남긴다."""
    if req.amount == 0:
        raise HTTPException(status_code=400, detail="amount 는 0이 아니어야 합니다.")
    conn = connect()
    try:
        row = conn.execute("SELECT user_id, credits FROM users WHERE email = ?", (str(req.email),)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="사용자를 찾지 못했습니다.")
        new_balance = max(0, int(row["credits"]) + int(req.amount))
        conn.execute("UPDATE users SET credits = ? WHERE user_id = ?", (new_balance, row["user_id"]))
        conn.execute(
            "INSERT INTO credit_ledger (id, user_id, amount, reason, admin_action, created_at) "
            "VALUES (?, ?, ?, ?, 1, ?)",
            (str(uuid.uuid4()), row["user_id"], int(req.amount), req.reason, now_str()),
        )
        conn.execute(
            "INSERT INTO admin_audit (id, action, detail, created_at) VALUES (?, ?, ?, ?)",
            (str(uuid.uuid4()), "credits_adjust", f'{req.email} {req.amount:+d} {req.reason}', now_str()),
        )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "credits": new_balance}


@app.post("/api/admin/security-key/rotate")
def admin_rotate_key(_: None = Depends(require_admin)):
    """관리자 키 회전 — 새 키를 한 번만 돌려주고 파일을 갱신한다."""
    global ADMIN_KEY
    ADMIN_KEY = secrets.token_urlsafe(32)
    _write_admin_key_file(ADMIN_KEY)
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO admin_audit (id, action, detail, created_at) VALUES (?, ?, ?, ?)",
            (str(uuid.uuid4()), "admin_key_rotate", "rotated", now_str()),
        )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "admin_key": ADMIN_KEY}


# ----------------------------------------------------------------------------
# 관리자(운영 정산) — 매출·사용량 집계
# ----------------------------------------------------------------------------
@app.get("/api/admin/revenue")
def admin_revenue(_: None = Depends(require_admin)):
    conn = connect()
    try:
        by_product = [
            dict(r)
            for r in conn.execute(
                "SELECT product_id, COUNT(*) AS purchases, SUM(credits) AS credits_granted "
                "FROM purchases WHERE verified = 1 GROUP BY product_id"
            ).fetchall()
        ]
        daily = [
            dict(r)
            for r in conn.execute(
                "SELECT substr(created_at,1,10) AS day, COUNT(*) AS purchases, SUM(credits) AS credits "
                "FROM purchases WHERE verified = 1 GROUP BY day ORDER BY day DESC LIMIT 30"
            ).fetchall()
        ]
        totals = dict(
            conn.execute(
                "SELECT COUNT(*) AS users, COALESCE(SUM(credits),0) AS credits_outstanding FROM users"
            ).fetchone()
        )
        usage = [
            dict(r)
            for r in conn.execute(
                "SELECT substr(created_at,1,10) AS day, COUNT(*) AS calls, SUM(credits) AS credits_used "
                "FROM usage_log GROUP BY day ORDER BY day DESC LIMIT 30"
            ).fetchall()
        ]
    finally:
        conn.close()
    return {"by_product": by_product, "daily_purchases": daily, "totals": totals, "daily_usage": usage}


@app.get("/api/admin/users")
def admin_users(_: None = Depends(require_admin)):
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT user_id, email, plan, credits, pro_until_ms, created_at FROM users ORDER BY created_at DESC LIMIT 200"
        ).fetchall()
    finally:
        conn.close()
    return {"users": [dict(r) for r in rows]}


# ----------------------------------------------------------------------------
# 원격 작업 (앱의 "원격 작업 · 일 대신 하기" 화면)
# ----------------------------------------------------------------------------
NAVER_CLIENT_ID = os.getenv("NAVER_CLIENT_ID", "").strip()
NAVER_CLIENT_SECRET = os.getenv("NAVER_CLIENT_SECRET", "").strip()

TASK_KINDS = {"search", "shopping", "browser", "call"}


def task_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "status": row["status"],
        "detail": row["detail"],
        "result": row["result"],
        "result_url": row["result_url"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def shopping_links(product: str) -> List[dict]:
    """공식 검색 링크만 만든다. 가격은 절대 지어내지 않는다."""
    q = quote(product)
    return [
        {"mall": "네이버쇼핑", "url": f"https://search.shopping.naver.com/search/all?query={q}"},
        {"mall": "다나와", "url": f"https://search.danawa.com/dsearch.php?query={q}"},
        {"mall": "에누리", "url": f"https://www.enuri.com/search.jsp?keyword={q}"},
        {"mall": "쿠팡", "url": f"https://www.coupang.com/np/search?q={q}"},
        {"mall": "11번가", "url": f"https://search.11st.co.kr/Search.tmall?kwd={q}"},
    ]


async def run_task_now(kind: str, title: str) -> tuple:
    """서버가 즉시 처리할 수 있는 작업만 실제로 수행한다.
    브라우저 자동화(browser)는 Playwright 워커가 필요하므로 '대기'로 남기고 이유를 적는다(정직 고지).
    """
    if kind == "search":
        result = await ai_generate(
            [{"role": "user", "parts": [{"text": title}]}],
            temperature=0.3,
            max_tokens=2048,
            grounding=True,
            gemini_first=True,
        )
        if not result["ok"]:
            return "failed", result["detail"] or "검색을 실행하지 못했습니다.", "", ""
        sources = result["sources"]
        if sources:
            detail = f"출처 {len(sources)}건" + (" · 대체 모델 답변" if result.get("fallback") else "")
        else:
            detail = "출처 없음" + (" · 대체 모델 답변" if result.get("fallback") else "")
        return "done", detail, result["text"], (sources[0] if sources else "")

    if kind == "shopping":
        links = shopping_links(title)
        if NAVER_CLIENT_ID and NAVER_CLIENT_SECRET:
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    resp = await client.get(
                        "https://openapi.naver.com/v1/search/shop.json",
                        params={"query": title, "display": 10, "sort": "asc"},
                        headers={
                            "X-Naver-Client-Id": NAVER_CLIENT_ID,
                            "X-Naver-Client-Secret": NAVER_CLIENT_SECRET,
                        },
                    )
                if resp.status_code == 200:
                    items = resp.json().get("items", [])
                    lines = [
                        f"{int(i.get('lprice', 0)):,}원 · {i.get('mallName', '네이버')} · {i.get('title', '')[:40]}"
                        for i in items[:5]
                        if str(i.get("lprice", "0")).isdigit()
                    ]
                    if lines:
                        return "done", "네이버 쇼핑 실시간 조회", "\n".join(lines), links[0]["url"]
                    return "done", "네이버 쇼핑 결과 없음", "가격을 찾지 못했습니다. 아래 비교 링크를 확인해 주세요.", links[0]["url"]
                return "done", f"네이버 API 오류({resp.status_code})", "가격을 지어내지 않습니다. 비교 링크를 확인해 주세요.", links[0]["url"]
            except Exception as exc:  # noqa: BLE001
                return "done", f"네이버 API 오류: {exc}", "가격을 지어내지 않습니다. 비교 링크를 확인해 주세요.", links[0]["url"]
        return "done", "네이버 키 없음(공식 링크만 제공)", "가격을 지어내지 않습니다. 아래 비교 링크를 확인해 주세요.", links[0]["url"]

    if kind == "call":
        return (
            "queued",
            "전화·문자는 폰에서 직접 실행해야 합니다(앱의 연락처 화면). 서버에는 발신 권한이 없습니다.",
            "",
            "",
        )

    return (
        "queued",
        "브라우저 자동화 워커가 필요합니다(Playwright 설치 후 server/tasks_worker.py 실행).",
        "",
        "",
    )


@app.post("/api/tasks")
async def create_task(req: TaskCreateRequest, user: sqlite3.Row = Depends(current_user)):
    kind = req.kind if req.kind in TASK_KINDS else "browser"
    title = req.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="작업 내용이 비어 있습니다.")

    # 멱등성 — 같은 작업이 두 번 실행되지 않는다(앱 재시도·AI 전환 중 중복 요청 대비).
    cached = idempotency_get(user["user_id"], "task", req.idempotency_key)
    if cached and cached.get("task"):
        return {"task": cached["task"], "deduplicated": True}

    status, detail, result, result_url = await run_task_now(kind, title)
    task_id = uuid.uuid4().hex[:16]
    stamp = now_str()
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO remote_tasks (id, user_id, kind, title, status, detail, result, result_url, payload, created_at, updated_at, idempotency_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id, user["user_id"], kind, title, status, detail, result, result_url,
                json.dumps(req.payload, ensure_ascii=False), stamp, stamp, req.idempotency_key or "",
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM remote_tasks WHERE id = ?", (task_id,)).fetchone()
    finally:
        conn.close()
    payload = {"task": task_row_to_dict(row)}
    idempotency_put(user["user_id"], "task", req.idempotency_key, payload)
    return payload


@app.get("/api/tasks")
def list_tasks(user: sqlite3.Row = Depends(current_user)):
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM remote_tasks WHERE user_id = ? ORDER BY created_at DESC LIMIT 50",
            (user["user_id"],),
        ).fetchall()
    finally:
        conn.close()
    return {"tasks": [task_row_to_dict(r) for r in rows]}


@app.get("/api/tasks/{task_id}")
def get_task(task_id: str, user: sqlite3.Row = Depends(current_user)):
    conn = connect()
    try:
        row = conn.execute(
            "SELECT * FROM remote_tasks WHERE id = ? AND user_id = ?", (task_id, user["user_id"])
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise HTTPException(status_code=404, detail="작업을 찾을 수 없습니다.")
    return {"task": task_row_to_dict(row)}


@app.get("/api/ai/providers")
def ai_providers(user: sqlite3.Row = Depends(current_user)):
    """앱의 멀티 AI 연결 화면에 보여 줄 공급자 목록(키 값은 절대 내보내지 않는다)."""
    plan = ai_plan()
    seen: List[dict] = []
    for step in plan:
        pid = step["provider"]
        if any(p["id"] == pid for p in seen):
            continue
        seen.append(
            {
                "id": pid,
                "label": PROVIDER_LABELS.get(pid, pid),
                "configured": True,
                "order": len(seen) + 1,
                "model": step["model"],
                "note": "깊은 생각 모드" if step.get("thinking") else "",
            }
        )
    # 구현돼 있으나 키가 없는 공급자도 정직하게 configured=false 로 알려 준다.
    supported = [
        ("gemini", bool(GEMINI_API_KEY), GEMINI_MODEL_DEFAULT),
        ("deepseek", bool(DEEPSEEK_API_KEY), DEEPSEEK_PRIMARY_MODEL),
        ("groq", bool(GROQ_API_KEY), GROQ_MODEL),
        ("openrouter", bool(OPENROUTER_API_KEY), OPENROUTER_MODEL),
        ("mistral", bool(MISTRAL_API_KEY), MISTRAL_MODEL),
    ]
    for pid, configured, model in supported:
        if any(p["id"] == pid for p in seen):
            continue
        seen.append(
            {
                "id": pid,
                "label": PROVIDER_LABELS.get(pid, pid),
                "configured": configured,
                "order": 99,
                "model": model if configured else "",
                "note": "서버 키 없음",
            }
        )
    active_id = next((p["id"] for p in seen if p.get("configured")), "")
    return {
        "providers": seen,
        "active": active_id,
        "auto_fallback": True,
        "note": (
            "무료 한도·혼잡 오류가 나면 사용자에게 알리지 않고 다음 AI로 자동 전환합니다."
            if active_id
            else "서버에 설정된 AI 공급자 키가 없습니다."
        ),
    }


@app.post("/api/web/search")
async def web_search(req: SearchRequest, user: sqlite3.Row = Depends(current_user)):
    """사이트 검색(구글 그라운딩) — 서버 키로 실행하고 출처를 돌려준다."""
    query = req.query.strip()
    if not query:
        raise HTTPException(status_code=400, detail="검색어가 비어 있습니다.")
    status, detail, result, url = await run_task_now("search", query)
    if status != "done":
        # 공급자명은 서버 로그·관리자 경고에만 남기고 사용자에게는 중립 문구만 보낸다.
        raise HTTPException(status_code=502, detail="지금은 검색 결과를 가져오지 못했어요. 잠시 뒤 다시 시도해 주세요.")
    return {"query": query, "answer": result, "detail": detail, "source": url}


@app.post("/api/shopping/compare")
async def shopping_compare(req: ShoppingRequest, user: sqlite3.Row = Depends(current_user)):
    product = req.product.strip()
    if not product:
        raise HTTPException(status_code=400, detail="상품명이 비어 있습니다.")
    status, detail, result, _url = await run_task_now("shopping", product)
    return {
        "product": product,
        "status": status,
        "detail": detail,
        "prices": result,
        "links": shopping_links(product),
    }


@app.get("/api/telephony/status")
def telephony_status(user: sqlite3.Row = Depends(current_user)):
    configured = bool(TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER)
    return {
        "configured": configured,
        "provider": "twilio" if configured else "",
        "mode": "server_auto" if configured else "device_only",
        "note": (
            "서버 자동 발신이 설정되었습니다."
            if configured
            else "서버 자동 발신(Twilio) 환경변수가 없습니다. 이 앱은 단말 전화(다이얼/발신)로 연결합니다."
        ),
    }


class TelephonyCallRequest(BaseModel):
    to: str
    script: str = ""


@app.post("/api/telephony/call")
async def telephony_call(req: TelephonyCallRequest, user: sqlite3.Row = Depends(current_user)):
    """서버 자동 발신(선택). Twilio 환경변수가 있을 때만 실제로 거는 척 하지 않고 호출한다."""
    to = (req.to or "").strip()
    if not to.startswith("+") or not to[1:].replace(" ", "").isdigit():
        raise HTTPException(status_code=400, detail="국제 형식(+8210...)의 전화번호가 필요합니다.")
    if not (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER):
        raise HTTPException(
            status_code=503,
            detail="서버 자동 전화 발신이 설정되지 않았습니다. 단말 전화로 연결해 주세요.",
        )
    script = (req.script or "").strip()[:500] or "안녕하세요. Ai꼬쪼미 안내 전화입니다."
    twiml = (
        "<Response><Say language=\"ko-KR\">"
        + script.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        + "</Say></Response>"
    )
    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Calls.json"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                url,
                auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN),
                data={"From": TWILIO_FROM_NUMBER, "To": to, "Twiml": twiml},
            )
    except Exception:
        raise HTTPException(status_code=502, detail="전화 발신 서비스에 연결하지 못했습니다.")
    if resp.status_code >= 300:
        raise HTTPException(status_code=502, detail="전화 발신 요청이 거절되었습니다.")
    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    return {"ok": True, "sid": data.get("sid", ""), "status": data.get("status", "queued")}


@app.get("/health")
def health():
    return {
        "ok": True,
        "version": app.version,
        "gemini_key": bool(GEMINI_API_KEY),
        "deepseek_key": bool(DEEPSEEK_API_KEY),
        "ai_primary": AI_PRIMARY,
        "ai_order": [f"{s['provider']}:{s['model']}" for s in ai_plan()],
        "play_verification": bool(SERVICE_ACCOUNT_JSON and Path(SERVICE_ACCOUNT_JSON).exists()),
        "model": GEMINI_MODEL_DEFAULT,
        "agent": True,
        "web_ui": "/web/",
        "bridge_relay": True,
        "bridge_connected": bridge_relay.is_connected(),
    }


# ---------------------------------------------------------------------------
# v4.0.0 — 통합 에이전트 엔진 (계획 → 도구 호출 → 승인 게이트 → 결과 저장)
# 기존 /api/auth/*, /api/ai/*, /api/admin/*, /api/telephony/* 계약은 그대로 유지한다.
# ---------------------------------------------------------------------------
class PlanRequest(BaseModel):
    goal: str
    auto_run: bool = True
    background: bool = True
    preferred_provider: str = ""


class ApprovalDecisionRequest(BaseModel):
    decision: str
    scope: str = "once"


class MemoryRequest(BaseModel):
    text: str


class ScheduleRequest(BaseModel):
    title: str
    prompt: str
    interval_minutes: int = 1440


class ScheduleToggleRequest(BaseModel):
    enabled: bool = True


class BrowserActionRequest(BaseModel):
    action: str
    url: str = ""
    query: str = ""
    engine: str = "bing"
    selector: str = ""
    text: str = ""
    value: str = ""
    key: str = ""
    dy: int = 600
    ms: int = 800
    full_page: bool = False
    max_chars: int = 8000


class PcCommandRequest(BaseModel):
    bridge_url: str
    bridge_token: str = ""
    command: str
    timeout_sec: int = 30


@app.get("/api/agent/tools")
def agent_tools(user: sqlite3.Row = Depends(current_user)):
    return agent_engine.tools_status()


@app.post("/api/agent/plans")
def agent_create_plan(req: PlanRequest, background_tasks: BackgroundTasks, user: sqlite3.Row = Depends(current_user)):
    if not req.goal.strip():
        raise HTTPException(status_code=400, detail="목표 내용이 비어 있습니다.")
    plan = agent_engine.create_plan(user["user_id"], req.goal, req.preferred_provider)
    if req.auto_run:
        if req.background:
            background_tasks.add_task(agent_engine.run_plan, user["user_id"], plan["id"])
        else:
            plan = agent_engine.run_plan(user["user_id"], plan["id"])
    return {"plan": plan}


@app.get("/api/agent/plans")
def agent_list_plans(limit: int = 30, user: sqlite3.Row = Depends(current_user)):
    return {"plans": agent_engine.list_plans(user["user_id"], limit)}


@app.get("/api/agent/plans/{plan_id}")
def agent_get_plan(plan_id: str, user: sqlite3.Row = Depends(current_user)):
    plan = agent_engine.get_plan(user["user_id"], plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="계획을 찾을 수 없습니다.")
    return {"plan": plan}


@app.post("/api/agent/plans/{plan_id}/run")
def agent_run_plan(plan_id: str, background_tasks: BackgroundTasks, user: sqlite3.Row = Depends(current_user)):
    plan = agent_engine.get_plan(user["user_id"], plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="계획을 찾을 수 없습니다.")
    background_tasks.add_task(agent_engine.run_plan, user["user_id"], plan_id)
    return {"plan": plan, "queued": True}


@app.post("/api/agent/plans/{plan_id}/cancel")
def agent_cancel_plan(plan_id: str, user: sqlite3.Row = Depends(current_user)):
    try:
        return {"plan": agent_engine.cancel_plan(user["user_id"], plan_id)}
    except KeyError:
        raise HTTPException(status_code=404, detail="계획을 찾을 수 없습니다.")


@app.post("/api/agent/stop")
def agent_stop(user: sqlite3.Row = Depends(current_user)):
    return agent_engine.stop_user(user["user_id"])


@app.get("/api/agent/approvals")
def agent_approvals(status: str = "pending", limit: int = 50, user: sqlite3.Row = Depends(current_user)):
    return {"approvals": agent_engine.list_approvals(user["user_id"], status, limit)}


@app.post("/api/agent/approvals/{approval_id}/decide")
def agent_approval_decide(approval_id: str, req: ApprovalDecisionRequest, user: sqlite3.Row = Depends(current_user)):
    try:
        return agent_engine.decide_approval(user["user_id"], approval_id, req.decision, req.scope)
    except KeyError:
        raise HTTPException(status_code=404, detail="승인 요청을 찾을 수 없습니다.")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/agent/memories")
def agent_memories(user: sqlite3.Row = Depends(current_user)):
    return {"memories": agent_engine.memory_list(user["user_id"])}


@app.post("/api/agent/memories")
def agent_memory_add(req: MemoryRequest, user: sqlite3.Row = Depends(current_user)):
    res = agent_engine.memory_add(user["user_id"], req.text)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "저장하지 못했습니다."))
    return res


@app.patch("/api/agent/memories/{memory_id}")
def agent_memory_update(memory_id: str, req: MemoryRequest, user: sqlite3.Row = Depends(current_user)):
    res = agent_engine.memory_update(user["user_id"], memory_id, req.text)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "기억을 찾지 못했습니다."))
    return res


@app.delete("/api/agent/memories/{memory_id}")
def agent_memory_delete(memory_id: str, user: sqlite3.Row = Depends(current_user)):
    res = agent_engine.memory_delete(user["user_id"], memory_id)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=res.get("error", "기억을 찾지 못했습니다."))
    return res


@app.get("/api/agent/activity")
def agent_activity(limit: int = 50, user: sqlite3.Row = Depends(current_user)):
    return {"activity": agent_engine.activity_list(user["user_id"], limit)}


@app.get("/api/agent/schedules")
def agent_schedules(user: sqlite3.Row = Depends(current_user)):
    return {"schedules": agent_engine.schedule_list(user["user_id"])}


@app.post("/api/agent/schedules")
def agent_schedule_create(req: ScheduleRequest, user: sqlite3.Row = Depends(current_user)):
    if not req.title.strip() or not req.prompt.strip():
        raise HTTPException(status_code=400, detail="제목과 실행 내용이 필요합니다.")
    return {"ok": True, "schedule": agent_engine.schedule_create(user["user_id"], req.title, req.prompt, req.interval_minutes)}


@app.patch("/api/agent/schedules/{schedule_id}")
def agent_schedule_toggle(schedule_id: str, req: ScheduleToggleRequest, user: sqlite3.Row = Depends(current_user)):
    return agent_engine.schedule_toggle(user["user_id"], schedule_id, req.enabled)


@app.delete("/api/agent/schedules/{schedule_id}")
def agent_schedule_delete(schedule_id: str, user: sqlite3.Row = Depends(current_user)):
    return agent_engine.schedule_delete(user["user_id"], schedule_id)


@app.post("/api/agent/tick")
def agent_tick(user: sqlite3.Row = Depends(current_user)):
    return {"ok": True, "ran": agent_engine.run_due_schedules()}


@app.post("/api/agent/browser/action")
def agent_browser_action(req: BrowserActionRequest, user: sqlite3.Row = Depends(current_user)):
    payload = {k: v for k, v in req.model_dump().items() if v not in ("", None)}
    import browser_agent

    res = browser_agent.run_action(payload, user_id=user["user_id"])
    if isinstance(res, dict) and res.get("base64"):
        # 화면 캡처는 크므로 1.5MB 를 넘지 않게 자른다.
        if len(res["base64"]) > 2_000_000:
            res.pop("base64", None)
            res["note"] = "화면이 커서 원본 전송을 생략했습니다. 앱에서는 /api/agent/browser/screenshot 을 사용하세요."
    return res


@app.get("/api/agent/browser/screenshot")
def agent_browser_screenshot(user: sqlite3.Row = Depends(current_user)):
    import browser_agent

    state = browser_agent.run_action({"action": "state"}, user_id=user["user_id"])
    shot = browser_agent.run_action({"action": "screenshot"}, user_id=user["user_id"]) if state.get("active") else {"ok": True, "note": "열린 브라우저 세션이 없습니다."}
    return {"state": state, "screenshot": shot}


@app.post("/api/agent/browser/handoff")
def agent_browser_handoff(user: sqlite3.Row = Depends(current_user)):
    import browser_agent

    return browser_agent.run_action({"action": "handoff"}, user_id=user["user_id"])


@app.post("/api/agent/browser/resume")
def agent_browser_resume(user: sqlite3.Row = Depends(current_user)):
    import browser_agent

    return browser_agent.run_action({"action": "resume"}, user_id=user["user_id"])


@app.post("/api/agent/pc/command")
def agent_pc_command(req: PcCommandRequest, user: sqlite3.Row = Depends(current_user)):
    return agent_engine._tool_pc_bridge(
        user["user_id"], "",
        {"bridge_url": req.bridge_url, "bridge_token": req.bridge_token, "command": req.command, "timeout_sec": req.timeout_sec},
    )


# ---------------------------------------------------------------------------
# v4.0.0 — PC 브리지 서버 경유 중계(Relay) — 같은 Wi-Fi 없이 어디서나 PC 연결
#   PC:  POST /api/bridge/poll · POST /api/bridge/result   (X-Bridge-Token)
#   앱:  ANY  /api/bridge/proxy/{path} · GET /api/bridge/status (X-Bridge-Token)
#   관리자: POST /api/admin/bridge/reset (X-Admin-Key) — 등록 토큰·세션 초기화
# ---------------------------------------------------------------------------
class BridgePollRequest(BaseModel):
    pc_name: str = ""
    version: str = ""
    wait_sec: float = 0


class BridgeResultRequest(BaseModel):
    id: str
    status: int = 200
    body: Any = None


@app.post("/api/bridge/poll")
async def bridge_poll(req: BridgePollRequest, x_bridge_token: str = Header(default="")):
    code, reason = bridge_relay.authenticate_pc(x_bridge_token)
    if code != 200:
        bridge_relay._stats["auth_failures"] += 1
        return JSONResponse(status_code=code, content={"ok": False, "detail": reason})
    meta = {"pc_name": req.pc_name, "version": req.version}
    return await bridge_relay.poll(x_bridge_token, meta, req.wait_sec)


@app.post("/api/bridge/result")
async def bridge_result(req: BridgeResultRequest, x_bridge_token: str = Header(default="")):
    code, reason = bridge_relay.authenticate_pc(x_bridge_token)
    if code != 200:
        return JSONResponse(status_code=code, content={"ok": False, "detail": reason})
    return await bridge_relay.resolve(req.id, req.status, req.body)


@app.get("/api/bridge/status")
async def bridge_status(request: Request, x_bridge_token: str = Header(default="")):
    if not bridge_relay.ip_allowed(bridge_relay.client_ip_from(request)):
        bridge_relay._stats["ip_blocked"] += 1
        return JSONResponse(status_code=403, content={"ok": False, "detail": "허용되지 않은 IP 입니다."})
    code, reason = bridge_relay.verify_token(x_bridge_token)
    if code != 200:
        return JSONResponse(status_code=code, content={"ok": False, "detail": reason})
    return bridge_relay.status_snapshot()


@app.api_route("/api/bridge/proxy/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def bridge_proxy(path: str, request: Request, x_bridge_token: str = Header(default="")):
    if not bridge_relay.ip_allowed(bridge_relay.client_ip_from(request)):
        bridge_relay._stats["ip_blocked"] += 1
        return JSONResponse(status_code=403, content={"ok": False, "detail": "허용되지 않은 IP 입니다."})
    code, reason = bridge_relay.verify_token(x_bridge_token)
    if code != 200:
        bridge_relay._stats["auth_failures"] += 1
        return JSONResponse(status_code=code, content={"ok": False, "detail": reason})
    full_path = "/" + path.lstrip("/")
    if not bridge_relay.path_allowed(full_path):
        return JSONResponse(status_code=404, content={"ok": False, "detail": "중계할 수 없는 경로입니다."})
    raw = await request.body()
    if len(raw) > bridge_relay.MAX_REQUEST_BYTES:
        return JSONResponse(status_code=413, content={"ok": False, "detail": "요청 본문이 너무 큽니다."})
    body: Any = None
    if raw:
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"ok": False, "detail": "JSON 요청을 해석하지 못했습니다."})
    status, payload = await bridge_relay.proxy_request(
        method=request.method, path=full_path, query=request.url.query, body=body,
    )
    return JSONResponse(status_code=status, content=payload)


@app.post("/api/admin/bridge/reset")
def admin_bridge_reset(_: None = Depends(require_admin)):
    bridge_relay.reset()
    return {"ok": True, "bridge": bridge_relay.status_snapshot()}


@app.get("/api/agent/artifacts/{artifact_id}")
def agent_artifact(artifact_id: str, user: sqlite3.Row = Depends(current_user)):
    art = agent_engine.get_artifact(user["user_id"], artifact_id)
    if art is None:
        raise HTTPException(status_code=404, detail="결과물을 찾을 수 없습니다.")
    return {"artifact": art}


# ---------------------------------------------------------------------------
# v4.0.0 — 웹 대시보드 (server/web/) — PC/웹에서 채팅·기억·승인·브라우저·작업 이력
# ---------------------------------------------------------------------------
WEB_DIR = Path(__file__).resolve().parent / "web"
if WEB_DIR.is_dir():
    app.mount("/web", StaticFiles(directory=str(WEB_DIR), html=True), name="web")


@app.get("/")
def web_index():
    index = WEB_DIR / "index.html"
    if index.exists():
        return FileResponse(str(index))
    return JSONResponse({"ok": True, "service": "Ai꼬쪼미 서버", "version": app.version, "web_ui": False})
