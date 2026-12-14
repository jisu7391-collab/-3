"""꼬미 서버 원격 작업 워커.

역할
  - DB 에 쌓인 '대기(queued)' 작업 중 **서버가 실제로 처리할 수 있는 것**(search/shopping)을 집어 실행한다.
  - 브라우저 자동화(browser)는 Playwright 가 설치되어 있어야 하고, 이 저장소에는 아직 그 자동화 스크립트가 없다.
    그래서 브라우저 작업은 '대기'로 두고 왜 대기 중인지 DB detail 에 남긴다(가짜 완료 금지).

실행
    cd server
    python3 tasks_worker.py --once        # 한 번만 처리
    python3 tasks_worker.py --loop 30     # 30초 간격으로 계속

환경변수
    GEMINI_API_KEY, NAVER_CLIENT_ID, NAVER_CLIENT_SECRET  (app.py 와 동일)
"""
import argparse
import asyncio
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from kkomi_db import connect, init_db  # noqa: E402
import app as server  # noqa: E402


def fetch_queued(limit: int = 20):
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, kind, title FROM remote_tasks WHERE status = 'queued' ORDER BY created_at ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def update(task_id: str, status: str, detail: str, result: str = "", result_url: str = "") -> None:
    conn = connect()
    try:
        conn.execute(
            "UPDATE remote_tasks SET status = ?, detail = ?, result = ?, result_url = ?, updated_at = ? WHERE id = ?",
            (status, detail, result, result_url, server.now_str(), task_id),
        )
        conn.commit()
    finally:
        conn.close()


async def process_once() -> int:
    tasks = fetch_queued()
    handled = 0
    for task in tasks:
        kind = task["kind"]
        if kind in ("search", "shopping"):
            status, detail, result, url = await server.run_task_now(kind, task["title"])
            update(task["id"], status, detail, result, url)
            handled += 1
            print(f"[{task['id']}] {kind} -> {status} ({detail})")
        elif kind == "browser":
            # Playwright 미설치 상태에서 '완료'로 만들면 거짓 보고가 된다. 이유만 갱신하고 대기 유지.
            try:
                import playwright  # noqa: F401

                note = "Playwright 는 설치되어 있지만 자동화 시나리오가 아직 없습니다. 시나리오를 추가한 뒤 이 워커에서 실행하세요."
            except Exception:  # noqa: BLE001
                note = "브라우저 자동화 워커가 필요합니다(Playwright 설치 후 이 워커 실행). 아직 자동화 시나리오가 없어 대기 상태입니다."
            update(task["id"], "queued", note)
            print(f"[{task['id']}] browser -> queued ({note})")
        else:
            update(task["id"], "queued", "폰에서 직접 실행해야 하는 작업입니다(전화·문자).")
    return handled


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="한 번만 처리")
    parser.add_argument("--loop", type=int, default=0, help="초 단위 반복 간격")
    args = parser.parse_args()

    init_db()
    if args.once or not args.loop:
        handled = asyncio.run(process_once())
        print(f"처리한 작업: {handled}")
        return
    while True:
        handled = asyncio.run(process_once())
        print(f"처리한 작업: {handled} · {time.strftime('%H:%M:%S')}")
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
