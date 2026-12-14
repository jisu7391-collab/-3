"""꼬미 서버 DB (SQLite). 멀티유저·크레딧·구매 원장·멱등성·관리자 경고."""
import sqlite3
import threading
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "kkomi.db"
_LOCK = threading.Lock()

# 기존 DB(운영 중)에도 안전하게 붙일 수 있도록 추가 컬럼은 ALTER 로 넣는다.
_USAGE_LOG_COLUMNS = {
    "provider": "TEXT NOT NULL DEFAULT ''",
    "attempts": "INTEGER NOT NULL DEFAULT 0",
    "fallback": "INTEGER NOT NULL DEFAULT 0",
    "tokens_in": "INTEGER NOT NULL DEFAULT 0",
    "tokens_out": "INTEGER NOT NULL DEFAULT 0",
    "idempotency_key": "TEXT NOT NULL DEFAULT ''",
}


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """운영 중인 DB 를 지우지 않고 필요한 컬럼만 더한다(멱등)."""
    have = {row["name"] for row in conn.execute("PRAGMA table_info(usage_log)").fetchall()}
    for name, ddl in _USAGE_LOG_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE usage_log ADD COLUMN {name} {ddl}")
    have_task = {row["name"] for row in conn.execute("PRAGMA table_info(remote_tasks)").fetchall()}
    if "idempotency_key" not in have_task:
        conn.execute("ALTER TABLE remote_tasks ADD COLUMN idempotency_key TEXT NOT NULL DEFAULT ''")


def init_db() -> None:
    with _LOCK:
        conn = connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id       TEXT PRIMARY KEY,
                    email         TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    display_name  TEXT NOT NULL DEFAULT '',
                    plan          TEXT NOT NULL DEFAULT 'trial',
                    credits       INTEGER NOT NULL DEFAULT 30,
                    pro_until_ms  INTEGER NOT NULL DEFAULT 0,
                    created_at    TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tokens (
                    token      TEXT PRIMARY KEY,
                    user_id    TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    revoked    INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (user_id) REFERENCES users(user_id)
                );

                CREATE TABLE IF NOT EXISTS usage_log (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT NOT NULL,
                    model      TEXT NOT NULL,
                    credits    INTEGER NOT NULL,
                    status     TEXT NOT NULL,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS purchases (
                    purchase_token TEXT PRIMARY KEY,
                    user_id        TEXT NOT NULL,
                    product_id     TEXT NOT NULL,
                    credits        INTEGER NOT NULL,
                    is_subscription INTEGER NOT NULL DEFAULT 0,
                    verified       INTEGER NOT NULL DEFAULT 0,
                    raw_response   TEXT NOT NULL DEFAULT '',
                    created_at     TEXT NOT NULL
                );

                -- 크레딧 장부(지급·회수·차감·환불 이력 보존) — 관리자 수동 조정도 여기에 남는다.
                CREATE TABLE IF NOT EXISTS credit_ledger (
                    id           TEXT PRIMARY KEY,
                    user_id      TEXT NOT NULL,
                    amount       INTEGER NOT NULL,
                    reason       TEXT NOT NULL DEFAULT '',
                    admin_action INTEGER NOT NULL DEFAULT 0,
                    created_at   TEXT NOT NULL
                );

                -- 관리자 감사 로그(키 회전·크레딧 조정 등)
                CREATE TABLE IF NOT EXISTS admin_audit (
                    id         TEXT PRIMARY KEY,
                    action     TEXT NOT NULL,
                    detail     TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                -- 관리자 경고(공급자 인증키 오류 등) — 사용자 화면에는 절대 보이지 않는다.
                CREATE TABLE IF NOT EXISTS admin_alerts (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind         TEXT NOT NULL,
                    provider     TEXT NOT NULL DEFAULT '',
                    model        TEXT NOT NULL DEFAULT '',
                    detail       TEXT NOT NULL DEFAULT '',
                    created_at   TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    acked_at     TEXT NOT NULL DEFAULT ''
                );

                -- 멱등성 키 — 같은 작업이 두 번 실행되지 않도록 응답을 보관한다.
                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    TEXT NOT NULL,
                    kind       TEXT NOT NULL,
                    key        TEXT NOT NULL,
                    response   TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE (user_id, kind, key)
                );

                CREATE INDEX IF NOT EXISTS idx_usage_user ON usage_log(user_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_purchase_user ON purchases(user_id);
                CREATE INDEX IF NOT EXISTS idx_ledger_user ON credit_ledger(user_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_alerts_ack ON admin_alerts(acknowledged, created_at);
                CREATE INDEX IF NOT EXISTS idx_idem_user ON idempotency_keys(user_id, kind, key);

                -- 원격 작업(일 대신 하기) 큐. 앱의 "원격 작업" 화면과 연결된다.
                CREATE TABLE IF NOT EXISTS remote_tasks (
                    id         TEXT PRIMARY KEY,
                    user_id    TEXT NOT NULL,
                    kind       TEXT NOT NULL,
                    title      TEXT NOT NULL,
                    status     TEXT NOT NULL DEFAULT 'queued',
                    detail     TEXT NOT NULL DEFAULT '',
                    result     TEXT NOT NULL DEFAULT '',
                    result_url TEXT NOT NULL DEFAULT '',
                    payload    TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(user_id)
                );

                CREATE INDEX IF NOT EXISTS idx_task_user ON remote_tasks(user_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_task_status ON remote_tasks(status);
                """
            )
            _migrate(conn)
            conn.commit()
        finally:
            conn.close()
