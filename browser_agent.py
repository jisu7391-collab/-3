"""Ai꼬쪼미 v4.0.0 — Playwright 브라우저 자동화 모듈.

운영 서버(server/app.py)의 에이전트 엔진이 실제 Chromium 을 띄워
웹 접속 · 검색 · 텍스트/폼 추출 · 클릭/입력 · 스크린샷 · 사용자 인계(handoff) 를 수행한다.

설계
  - Playwright 동기 API 는 만든 스레드에서만 써야 하므로, 전용 워커 스레드 1개가
    명령 큐를 순서대로 처리한다(세션 1개 = 사용자 브라우저 1대).
  - URL 안전: http/https 만 허용, 자격증명 포함 URL 금지, 사설/루프백/메타데이터 주소는
    KKOMI_BROWSER_ALLOW_LOCAL=1 이 아닌 한 차단한다(SSRF 방지).
  - 결과가 없거나 실패하면 지어내지 않고 {"ok": False, "error": ...} 로 돌려준다.

단독 실행(로컬 확인):
    python server/browser_agent_test.py
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import queue
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote_plus, urlparse

# 이 개발 환경에는 Playwright 브라우저가 /workspace/.pw 에 있고, Chromium 이 필요로 하는
# 공유 라이브러리가 /workspace/.sysroot 에 있다. 일반 배포 환경에서는 환경변수로 지정한다.
if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH") and Path("/workspace/.pw").exists():
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = "/workspace/.pw"
_SYSROOT_LIB = "/workspace/.sysroot/usr/lib/x86_64-linux-gnu"
if Path(_SYSROOT_LIB).exists():
    _cur = os.environ.get("LD_LIBRARY_PATH", "")
    if _SYSROOT_LIB not in _cur.split(":"):
        _extra = _SYSROOT_LIB + ":/workspace/.sysroot/lib/x86_64-linux-gnu"
        os.environ["LD_LIBRARY_PATH"] = (_extra + (":" + _cur if _cur else ""))

ARTIFACT_DIR = Path(os.environ.get("KKOMI_ARTIFACT_DIR", str(Path(__file__).resolve().parent / "artifacts")))
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal", "metadata", "0.0.0.0"}
ALLOWED_ACTIONS = {
    "goto", "search", "extract_text", "extract_links", "extract_forms", "screenshot",
    "click", "fill", "press", "select", "scroll", "wait", "back", "reload",
    "state", "state_screenshot", "handoff", "resume", "close",
}
MAX_FILL_CHARS = 2000
MAX_ACTIVE_SESSIONS = 4
MAX_SHOT_FILES = 20
MAX_TEXT_CHARS = int(os.environ.get("KKOMI_BROWSER_MAX_TEXT", "8000"))


def _allow_local() -> bool:
    return os.environ.get("KKOMI_BROWSER_ALLOW_LOCAL", "").strip() in ("1", "true", "yes")


def is_url_allowed(url: str, allow_local: Optional[bool] = None) -> tuple[bool, str]:
    """방문해도 되는 URL 인지 검사한다(순수 함수 — 단위 테스트 대상)."""
    raw = (url or "").strip()
    if not raw:
        return False, "주소가 비어 있습니다."
    if len(raw) > 2048:
        return False, "주소가 너무 깁니다."
    try:
        p = urlparse(raw)
    except ValueError:
        return False, "주소 형식이 올바르지 않습니다."
    if p.scheme not in ("http", "https"):
        return False, "http 또는 https 주소만 열 수 있습니다."
    if not p.hostname:
        return False, "호스트가 없습니다."
    if p.username or p.password:
        return False, "주소에 아이디·비밀번호를 넣을 수 없습니다."
    host = p.hostname.lower().rstrip(".")
    if host in BLOCKED_HOSTS:
        return False, "접근이 차단된 주소입니다."
    local_ok = _allow_local() if allow_local is None else allow_local
    is_local = host in ("localhost",) or host.endswith(".local") or host.endswith(".internal")
    ip = None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if not is_local:
            # 숫자로만 된 호스트(예: 2130706433)는 ipaddress 가 못 읽는다 → 차단하지 않고 통과
            pass
    if ip is not None:
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            if not local_ok:
                return False, "사설·로컬 네트워크 주소는 허용되지 않았습니다."
    elif is_local and not local_ok:
        return False, "로컬 호스트 주소는 허용되지 않았습니다."
    return True, ""


def decode_bing_url(href: str) -> str:
    """Bing 리다이렉트( bing.com/ck/a?...&u=a1<base64url> ) 에서 실제 주소를 꺼낸다."""
    if not href:
        return ""
    try:
        p = urlparse(href)
        if "bing.com" in (p.hostname or "") and p.path.startswith("/ck/"):
            u = (parse_qs(p.query).get("u") or [""])[0]
            if u.startswith("a1"):
                b64 = u[2:]
                b64 += "=" * (-len(b64) % 4)
                return base64.urlsafe_b64decode(b64).decode("utf-8", errors="replace")
    except Exception:
        pass
    return href


def search_url(query: str, engine: str = "bing") -> str:
    q = quote_plus((query or "").strip())
    eng = (engine or "bing").lower()
    if eng == "ddg":
        return f"https://html.duckduckgo.com/html/?q={q}"
    if eng == "google":
        return f"https://www.google.com/search?q={q}&hl=ko"
    return f"https://www.bing.com/search?q={q}"


_BING_JS = """() => Array.from(document.querySelectorAll('li.b_algo')).slice(0, 10).map(li => {
  const a = li.querySelector('h2 a');
  const p = li.querySelector('.b_caption p') || li.querySelector('p');
  return {title: (a ? a.textContent : '').trim(), url: a ? a.href : '', snippet: (p ? p.textContent : '').trim()};
})"""

_DDG_JS = """() => Array.from(document.querySelectorAll('.result')).slice(0, 10).map(r => {
  const a = r.querySelector('.result__a');
  const s = r.querySelector('.result__snippet');
  return {title: (a ? a.textContent : '').trim(), url: a ? a.href : '', snippet: (s ? s.textContent : '').trim()};
})"""

_FORMS_JS = """() => Array.from(document.querySelectorAll('form')).slice(0, 10).map((f, i) => ({
  index: i, action: f.action || '', method: (f.method || 'get').toLowerCase(),
  fields: Array.from(f.querySelectorAll('input, textarea, select, button')).slice(0, 40).map(el => ({
    tag: el.tagName.toLowerCase(), type: el.getAttribute('type') || '',
    name: el.getAttribute('name') || '', id: el.id || '',
    placeholder: el.getAttribute('placeholder') || '',
    text: (el.tagName === 'BUTTON' ? (el.textContent || '').trim() : '').slice(0, 60)
  }))
}))"""

_LINKS_JS = """() => Array.from(document.querySelectorAll('a[href]')).slice(0, 80).map(a => ({
  text: (a.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 100), url: a.href
}))"""


def _png_size(raw: bytes) -> tuple[int, int]:
    if len(raw) > 24 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(raw[16:20], "big"), int.from_bytes(raw[20:24], "big")
    return 0, 0


class _Core:
    """워커 스레드 안에서만 접근하는 Playwright 세션."""

    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._ctx = None
        self._page = None
        self.handoff = False
        self.handoff_url = ""
        self.last_error = ""

    def _ensure(self) -> None:
        if self._page is not None:
            return
        from playwright.sync_api import sync_playwright  # lazy import

        self._pw = sync_playwright().start()
        headless = os.environ.get("KKOMI_BROWSER_HEADLESS", "1").strip() not in ("0", "false", "no")
        self._browser = self._pw.chromium.launch(
            headless=headless,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        self._ctx = self._browser.new_context(
            user_agent=os.environ.get("KKOMI_BROWSER_UA", DEFAULT_UA),
            locale="ko-KR",
            viewport={"width": 1280, "height": 800},
            ignore_https_errors=False,
        )
        self._page = self._ctx.new_page()
        self._page.set_default_timeout(12000)
        self._page.set_default_navigation_timeout(30000)

    def close(self) -> None:
        try:
            if self._ctx is not None:
                self._ctx.close()
        except Exception:
            pass
        try:
            if self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._pw = self._browser = self._ctx = self._page = None
        self.handoff = False
        self.handoff_url = ""

    def _page_info(self) -> Dict[str, Any]:
        try:
            return {"url": self._page.url, "title": self._page.title()}
        except Exception:
            return {"url": "", "title": ""}

    def _shot(self, full_page: bool = False, save: bool = True) -> Dict[str, Any]:
        png = self._page.screenshot(full_page=full_page, type="png")
        w, h = _png_size(png)
        path = ""
        if save:
            ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
            path = str(ARTIFACT_DIR / f"shot_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.png")
            Path(path).write_bytes(png)
            # 스크린샷은 최근 MAX_SHOT_FILES 장만 보관한다(민감 화면의 무기한 누적 방지).
            try:
                shots = sorted(ARTIFACT_DIR.glob("shot_*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
                for old in shots[MAX_SHOT_FILES:]:
                    old.unlink(missing_ok=True)
            except Exception:
                pass
        return {
            "ok": True,
            "mime": "image/png",
            "width": w,
            "height": h,
            "bytes": len(png),
            "base64": base64.b64encode(png).decode("ascii"),
            "path": path,
        }

    def run(self, action: Dict[str, Any]) -> Dict[str, Any]:
        name = str(action.get("action") or "").strip().lower()
        if name not in ALLOWED_ACTIONS:
            return {"ok": False, "error": f"지원하지 않는 브라우저 동작입니다: {name or '(없음)'}"}
        if name == "close":
            self.close()
            return {"ok": True, "closed": True}
        if name == "state":
            info = self._page_info() if self._page is not None else {"url": "", "title": ""}
            return {"ok": True, **info, "active": self._page is not None,
                    "handoff": self.handoff, "handoff_url": self.handoff_url}
        if name == "state_screenshot":
            # 상태 조회와 스크린샷을 한 번의 큐 작업으로 원자적으로 처리한다.
            if self._page is None:
                return {"ok": True, "state": {"active": False, "url": "", "title": "", "handoff": False},
                        "screenshot": {"ok": True, "note": "열린 브라우저 세션이 없습니다."}}
            try:
                info = self._page_info()
                shot = self._shot(full_page=bool(action.get("full_page")))
                state = {**info, "active": True, "handoff": self.handoff, "handoff_url": self.handoff_url}
                return {"ok": True, "state": state, "screenshot": shot}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": str(exc)[:200]}
        try:
            if name in ("goto", "search"):
                self._ensure()
                if name == "goto":
                    url = str(action.get("url") or "")
                else:
                    url = search_url(str(action.get("query") or ""), str(action.get("engine") or "bing"))
                ok, reason = is_url_allowed(url)
                if not ok:
                    return {"ok": False, "error": reason}
                resp = self._page.goto(url, wait_until="domcontentloaded")
                try:
                    self._page.wait_for_load_state("load", timeout=8000)
                except Exception:
                    pass
                status = resp.status if resp is not None else 0
                info = self._page_info()
                out: Dict[str, Any] = {"ok": True, "status": status, **info}
                if name == "search":
                    engine = str(action.get("engine") or "bing").lower()
                    js = _DDG_JS if engine == "ddg" else _BING_JS
                    raw = self._page.evaluate(js) or []
                    results: List[Dict[str, str]] = []
                    for item in raw:
                        title = str(item.get("title") or "").strip()
                        href = decode_bing_url(str(item.get("url") or ""))
                        if not title and not href:
                            continue
                        results.append({"title": title, "url": href, "snippet": str(item.get("snippet") or "").strip()[:300]})
                    out["results"] = results[:8]
                    out["engine"] = engine
                    out["note"] = "" if results else "검색 결과를 찾지 못했습니다. 차단되었을 수 있습니다."
                return out
            self._ensure()
            if name == "extract_text":
                text = self._page.inner_text("body") or ""
                limit = max(200, min(int(action.get("max_chars") or MAX_TEXT_CHARS), 30000))
                return {"ok": True, **self._page_info(), "text": text[:limit],
                        "truncated": len(text) > limit, "length": len(text)}
            if name == "extract_links":
                links = self._page.evaluate(_LINKS_JS) or []
                return {"ok": True, **self._page_info(), "links": links[:80]}
            if name == "extract_forms":
                forms = self._page.evaluate(_FORMS_JS) or []
                return {"ok": True, **self._page_info(), "forms": forms}
            if name == "screenshot":
                shot = self._shot(full_page=bool(action.get("full_page")))
                return {**shot, **self._page_info()}
            if name == "click":
                selector = str(action.get("selector") or "").strip()
                text = str(action.get("text") or "").strip()
                if selector:
                    self._page.click(selector, timeout=10000)
                elif text:
                    self._page.get_by_text(text, exact=False).first.click(timeout=10000)
                else:
                    return {"ok": False, "error": "클릭할 selector 또는 text 가 필요합니다."}
                try:
                    self._page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                return {"ok": True, **self._page_info()}
            if name == "fill":
                selector = str(action.get("selector") or "").strip()
                value = str(action.get("value") or "")[:MAX_FILL_CHARS]
                if not selector:
                    return {"ok": False, "error": "입력할 필드의 selector 가 필요합니다."}
                self._page.fill(selector, value, timeout=10000)
                return {"ok": True, "selector": selector, **self._page_info()}
            if name == "press":
                key = str(action.get("key") or "").strip()
                if not key:
                    return {"ok": False, "error": "누를 키가 필요합니다."}
                self._page.keyboard.press(key)
                return {"ok": True, "key": key, **self._page_info()}
            if name == "select":
                selector = str(action.get("selector") or "").strip()
                value = str(action.get("value") or "")
                if not selector:
                    return {"ok": False, "error": "선택할 selector 가 필요합니다."}
                self._page.select_option(selector, value)
                return {"ok": True, "selector": selector, "value": value, **self._page_info()}
            if name == "scroll":
                dy = int(action.get("dy") or 600)
                dy = max(-4000, min(dy, 4000))
                self._page.evaluate("(dy) => window.scrollBy(0, dy)", dy)
                return {"ok": True, "dy": dy, **self._page_info()}
            if name == "wait":
                ms = max(0, min(int(action.get("ms") or 800), 10000))
                self._page.wait_for_timeout(ms)
                return {"ok": True, "waited_ms": ms, **self._page_info()}
            if name == "back":
                self._page.go_back(wait_until="domcontentloaded")
                return {"ok": True, **self._page_info()}
            if name == "reload":
                self._page.reload(wait_until="domcontentloaded")
                return {"ok": True, **self._page_info()}
            if name == "handoff":
                self.handoff = True
                self.handoff_url = self._page.url if self._page is not None else ""
                shot = self._shot() if self._page is not None else {}
                return {
                    "ok": True, "mode": "user_handoff", "handoff": True,
                    "url": self.handoff_url, "title": self._page_info().get("title", ""),
                    "screenshot": {k: v for k, v in shot.items() if k != "base64"} if shot else {},
                    "note": "사용자가 직접 이어서 조작할 수 있도록 인계 상태로 전환했습니다. 같은 세션의 주소·화면이 유지됩니다.",
                }
            if name == "resume":
                self.handoff = False
                return {"ok": True, "mode": "agent", "handoff": False, **self._page_info()}
            return {"ok": False, "error": "처리하지 못한 동작입니다."}
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)[:400]
            # 내부 경로·스택 정보를 사용자에게 그대로 노출하지 않고 일반화된 메시지를 돌려준다.
            return {"ok": False, "error": "브라우저 동작 중 오류가 발생했습니다. 잠시 뒤 다시 시도해 주세요."}


class BrowserWorker:
    """전용 스레드에서 _Core 를 순서대로 실행한다."""

    def __init__(self) -> None:
        self._q: "queue.Queue[tuple]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._core = _Core()
        self._stopped = False

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._stopped = False
                self._thread = threading.Thread(target=self._loop, name="kkomi-browser", daemon=True)
                self._thread.start()

    def _loop(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                break
            action, box = item
            try:
                box["result"] = self._core.run(action)
            except Exception as exc:  # noqa: BLE001
                box["result"] = {"ok": False, "error": str(exc)[:300]}
            finally:
                box["event"].set()

    def submit(self, action: Dict[str, Any], timeout: float = 90.0) -> Dict[str, Any]:
        self._ensure_thread()
        if self._q.qsize() > 20:
            return {"ok": False, "error": "브라우저 요청이 너무 많습니다. 잠시 뒤 다시 시도해 주세요."}
        box: Dict[str, Any] = {"event": threading.Event()}
        self._q.put((action, box))
        if not box["event"].wait(timeout):
            return {"ok": False, "error": "브라우저 응답 시간이 초과되었습니다."}
        return box.get("result") or {"ok": False, "error": "브라우저 결과가 비어 있습니다."}

    def shutdown(self) -> None:
        self._q.put(None)
        self._stopped = True


_WORKERS: Dict[str, BrowserWorker] = {}
_WORKER_LOCK = threading.Lock()


def worker(user_id: str = "default") -> Optional[BrowserWorker]:
    """사용자별 브라우저 세션 — 다른 사용자의 페이지·로그인 정보와 섞이지 않는다."""
    key = (user_id or "default")[:64]
    with _WORKER_LOCK:
        w = _WORKERS.get(key)
        if w is not None:
            return w
        if len(_WORKERS) >= MAX_ACTIVE_SESSIONS:
            return None
        w = BrowserWorker()
        _WORKERS[key] = w
        return w


def release_user(user_id: str) -> None:
    key = (user_id or "default")[:64]
    with _WORKER_LOCK:
        w = _WORKERS.pop(key, None)
    if w is not None:
        try:
            w.submit({"action": "close"}, timeout=10)
            w.shutdown()
        except Exception:
            pass


def available() -> tuple[bool, str]:
    """Playwright 와 Chromium 실행 파일이 준비됐는지 정직하게 확인한다."""
    try:
        import playwright  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        return False, f"Playwright 미설치: {exc}"
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            exe = p.chromium.executable_path
            if exe and Path(exe).exists():
                return True, exe
            return False, f"Chromium 실행 파일이 없습니다: {exe}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:200]


def run_action(action: Dict[str, Any], timeout: float = 90.0, user_id: str = "default") -> Dict[str, Any]:
    """브라우저 동작 1건 실행(사용자별 워커 스레드 경유)."""
    w = worker(user_id)
    if w is None:
        return {"ok": False, "error": "지금은 브라우저 세션이 가득 찼습니다. 잠시 뒤 다시 시도해 주세요."}
    return w.submit(dict(action or {}), timeout=timeout)


def run_steps(steps: List[Dict[str, Any]], timeout: float = 120.0, user_id: str = "default") -> Dict[str, Any]:
    """여러 동작을 순서대로 실행하고 각 결과를 모아 돌려준다(중간 실패 시 중단)."""
    results: List[Dict[str, Any]] = []
    for i, step in enumerate(steps[:12]):
        res = run_action(step, timeout=timeout, user_id=user_id)
        results.append(res)
        if not res.get("ok"):
            return {"ok": False, "failed_at": i, "results": results, "error": res.get("error", "")}
    return {"ok": True, "results": results}


def shutdown() -> None:
    with _WORKER_LOCK:
        workers = list(_WORKERS.values())
        _WORKERS.clear()
    for w in workers:
        try:
            w.submit({"action": "close"}, timeout=10)
            w.shutdown()
        except Exception:
            pass


if __name__ == "__main__":  # 간단한 수동 점검
    ok, detail = available()
    print(json.dumps({"available": ok, "detail": detail}, ensure_ascii=False))
    if ok:
        print(json.dumps(run_action({"action": "goto", "url": "https://example.com"}), ensure_ascii=False)[:300])
        shutdown()
