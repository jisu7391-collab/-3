"""server/browser_agent.py 실제 실행 테스트 (로컬 픽스처 서버 + 라이브 웹).

실행:
    LD_LIBRARY_PATH=/workspace/.sysroot/usr/lib/x86_64-linux-gnu:/workspace/.sysroot/lib/x86_64-linux-gnu \
    PLAYWRIGHT_BROWSERS_PATH=/workspace/.pw python3 server/browser_agent_test.py
"""
from __future__ import annotations

import base64
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("KKOMI_BROWSER_ALLOW_LOCAL", "1")
os.environ.setdefault("KKOMI_BROWSER_HEADLESS", "1")

import browser_agent as ba  # noqa: E402

FAILS: list[str] = []
PASSES = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSES
    print(("PASS " if cond else "FAIL ") + name + (" :: " + str(detail)[:160] if detail else ""))
    if cond:
        PASSES += 1
    else:
        FAILS.append(name)


FIXTURE = """<!doctype html><html><head><meta charset="utf-8"><title>{title}</title></head>
<body>
<h1>{h1}</h1>
<p>{body}</p>
{extra}
</body></html>"""


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # 조용히
        return

    def do_GET(self):  # noqa: N802
        p = urlparse(self.path)
        if p.path == "/":
            html = FIXTURE.format(
                title="테스트 상점", h1="테스트 상점 홈", body="꼬미 브라우저 자동화 확인 페이지입니다.",
                extra=(
                    '<a href="/item">상품 보기</a>'
                    '<form action="/result" method="get">'
                    '<input id="q" name="q" placeholder="검색어">'
                    '<button type="submit">검색</button></form>'
                ),
            )
        elif p.path == "/item":
            html = FIXTURE.format(
                title="상품 상세", h1="상품 상세 페이지", body="주문 양식을 작성해 주세요.",
                extra=(
                    '<form action="/done" method="post">'
                    '<input name="email" type="email" placeholder="이메일">'
                    '<textarea name="message" placeholder="메모"></textarea>'
                    '<select name="qty"><option value="1">1개</option><option value="2">2개</option></select>'
                    '<button type="submit">주문하기</button></form>'
                ),
            )
        elif p.path == "/result":
            q = (parse_qs(p.query).get("q") or [""])[0]
            html = FIXTURE.format(title="검색 결과", h1="검색 결과", body=f"검색 결과: {q}", extra="")
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def start_fixture() -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{port}"


def main() -> int:
    # 1) 순수 함수
    ok, _ = ba.is_url_allowed("https://example.com/a?b=1")
    check("url: https public allowed", ok)
    ok, _ = ba.is_url_allowed("http://example.com")
    check("url: http public allowed", ok)
    check("url: file scheme blocked", not ba.is_url_allowed("file:///etc/passwd")[0])
    check("url: javascript scheme blocked", not ba.is_url_allowed("javascript:alert(1)")[0])
    check("url: data scheme blocked", not ba.is_url_allowed("data:text/html,hi")[0])
    check("url: credentials blocked", not ba.is_url_allowed("https://user:pass@example.com")[0])
    check("url: empty blocked", not ba.is_url_allowed("")[0])
    check("url: localhost blocked by default", not ba.is_url_allowed("http://localhost:8000", allow_local=False)[0])
    check("url: private ip blocked by default", not ba.is_url_allowed("http://192.168.0.10:8765", allow_local=False)[0])
    check("url: metadata always blocked", not ba.is_url_allowed("http://169.254.169.254/latest", allow_local=True)[0])
    check("url: localhost allowed with flag", ba.is_url_allowed("http://127.0.0.1:8765/x", allow_local=True)[0])
    check("search url bing", ba.search_url("꼬미 비서", "bing").startswith("https://www.bing.com/search?q="))
    check("search url ddg", ba.search_url("test", "ddg").startswith("https://html.duckduckgo.com/html/?q="))
    check("decode bing plain", ba.decode_bing_url("https://example.com/x") == "https://example.com/x")
    enc = base64.urlsafe_b64encode(b"https://playwright.dev/").decode().rstrip("=")
    check("decode bing redirect", ba.decode_bing_url(f"https://www.bing.com/ck/a?u=a1{enc}&ntb=1") == "https://playwright.dev/")

    av, detail = ba.available()
    check("playwright chromium available", av, detail)

    srv, base = start_fixture()
    try:
        r = ba.run_action({"action": "goto", "url": base + "/"})
        check("goto fixture ok", r.get("ok") and r.get("status") == 200, r)
        check("goto title", "테스트 상점" in str(r.get("title", "")), r.get("title"))

        r = ba.run_action({"action": "extract_text"})
        check("extract_text", r.get("ok") and "꼬미 브라우저 자동화" in r.get("text", ""), r.get("text", "")[:80])

        r = ba.run_action({"action": "extract_links"})
        hrefs = [l.get("url") for l in r.get("links", [])]
        check("extract_links", r.get("ok") and any(h and h.endswith("/item") for h in hrefs), hrefs[:3])

        r = ba.run_action({"action": "extract_forms"})
        fields = [f for fm in r.get("forms", []) for f in fm.get("fields", [])]
        check("extract_forms", r.get("ok") and any(f.get("id") == "q" for f in fields), fields[:3])

        r = ba.run_action({"action": "fill", "selector": "#q", "value": "꼬미"})
        check("fill input", r.get("ok"), r)
        r = ba.run_action({"action": "click", "selector": "button[type=submit]"})
        check("click submit ok", r.get("ok"), r)
        time.sleep(0.4)
        r = ba.run_action({"action": "extract_text"})
        check("form submit navigated with query", "검색 결과: 꼬미" in r.get("text", ""), r.get("text", "")[:100])

        r = ba.run_action({"action": "goto", "url": base + "/"})
        r = ba.run_action({"action": "click", "text": "상품 보기"})
        check("click by text navigates", r.get("ok") and str(r.get("url", "")).endswith("/item"), r)
        r = ba.run_action({"action": "extract_forms"})
        names = [f.get("name") for fm in r.get("forms", []) for f in fm.get("fields", [])]
        check("item form fields", "email" in names and "message" in names and "qty" in names, names)

        r = ba.run_action({"action": "screenshot"})
        raw = base64.b64decode(r.get("base64") or "") if r.get("ok") else b""
        check("screenshot png", r.get("ok") and raw[:8] == b"\x89PNG\r\n\x1a\n" and r.get("width", 0) > 0 and len(raw) > 1000,
              {k: r.get(k) for k in ("ok", "width", "height", "bytes")})
        check("screenshot file saved", bool(r.get("path")) and Path(r["path"]).exists(), r.get("path"))

        r = ba.run_action({"action": "handoff"})
        check("handoff state", r.get("ok") and r.get("mode") == "user_handoff" and r.get("handoff") is True, r.get("note"))
        r = ba.run_action({"action": "state"})
        check("state during handoff", r.get("ok") and r.get("handoff") is True and r.get("active") is True, r)
        r = ba.run_action({"action": "resume"})
        check("resume to agent", r.get("ok") and r.get("handoff") is False, r)

        r = ba.run_action({"action": "goto", "url": "file:///etc/passwd"})
        check("goto file blocked", r.get("ok") is False, r.get("error"))
        r = ba.run_action({"action": "goto", "url": "javascript:alert(1)"})
        check("goto javascript blocked", r.get("ok") is False, r.get("error"))
        r = ba.run_action({"action": "teleport"})
        check("unknown action error", r.get("ok") is False and "지원하지" in r.get("error", ""), r.get("error"))
        r = ba.run_action({"action": "fill", "value": "x"})
        check("fill without selector error", r.get("ok") is False, r.get("error"))

        r = ba.run_steps([
            {"action": "goto", "url": base + "/"},
            {"action": "scroll", "dy": 100},
        ])
        check("run_steps ok", r.get("ok") is True and len(r.get("results", [])) == 2, r.get("error"))

        # 라이브 웹: example.com
        r = ba.run_action({"action": "goto", "url": "https://example.com"})
        check("live goto example.com", r.get("ok") and "Example Domain" in str(r.get("title", "")), r.get("title") or r.get("error"))

        # 라이브 검색(Bing) — 결과가 없으면 정직하게 실패로 기록한다.
        r = ba.run_action({"action": "search", "query": "playwright automation", "engine": "bing"})
        results = r.get("results") or []
        check("live bing search returns results", r.get("ok") and len(results) >= 1 and bool(results[0].get("title")),
              (results[:1] if results else r.get("error") or r.get("note")))
        if results:
            check("live search url decoded", results[0].get("url", "").startswith("http") and "bing.com/ck" not in results[0].get("url", ""),
                  results[0].get("url", "")[:70])
            r2 = ba.run_action({"action": "goto", "url": results[0]["url"]})
            check("live goto first result", r2.get("ok") and r2.get("status", 0) < 500, r2.get("url", "")[:70])
    finally:
        ba.run_action({"action": "close"})
        ba.shutdown()
        srv.shutdown()
        srv.server_close()

    print(f"\n=== browser_agent tests: {PASSES} passed, {len(FAILS)} failed ===")
    if FAILS:
        print("FAILED:", ", ".join(FAILS))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
