"""
db.py — persistent trade & signal history.

Defaults to SQLite: zero setup, a single file (dhan_agent.db) sitting right
in this folder. You can open it with any free SQLite browser (e.g. "DB
Browser for SQLite") to look at it directly, or just use the dashboard's
Trade History panel / the /api/trades and /api/signals endpoints.

If you specifically want MySQL instead (e.g. you already run a MySQL server
and prefer it), set in .env:
    DB_BACKEND=mysql
    DB_HOST=localhost
    DB_PORT=3306
    DB_USER=your_user
    DB_PASSWORD=your_password
    DB_NAME=dhan_agent
...and `pip install mysql-connector-python` (not installed by default, since
most people won't need it — see requirements-mysql.txt).

Why this exists: everything in the dashboard before this was in-memory only
— it vanished on restart, and "Realized Today: ₹3751.15" had no way to be
traced back to which trades produced it. Every signal decision and every
trade open/close now gets written here, so that number is always auditable:
`SELECT * FROM trades WHERE status='CLOSED'` and the realized column always
sums to exactly what the dashboard shows.
"""

import os
import sqlite3
from datetime import datetime

DB_BACKEND = os.getenv("DB_BACKEND", "sqlite").strip().lower()
SQLITE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dhan_agent.db")

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "3307"))
DB_USER = os.getenv("DB_USER", "root")
DB_PASSWORD = os.getenv("DB_PASSWORD", "Admin")
DB_NAME = os.getenv("DB_NAME", "dhan_agent")

_PH = "%s" if DB_BACKEND == "mysql" else "?"  # SQL placeholder differs by driver


def _connect():
    if DB_BACKEND == "mysql":
        import mysql.connector  # only imported if you actually chose mysql
        return mysql.connector.connect(
            host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD, database=DB_NAME
        )
    conn = sqlite3.connect(SQLITE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _cursor(conn):
    return conn.cursor(dictionary=True) if DB_BACKEND == "mysql" else conn.cursor()


def init_db():
    conn = _connect()
    cur = _cursor(conn)
    auto_id = "INT AUTO_INCREMENT PRIMARY KEY" if DB_BACKEND == "mysql" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS signals (
            id {auto_id},
            ts TEXT, price REAL, rsi REAL, macd REAL, score INTEGER,
            threshold INTEGER, action TEXT, mode TEXT
        )
    """)
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS trades (
            id {auto_id},
            trade_id TEXT, strategy TEXT, leg_side TEXT, security_id TEXT,
            strike REAL, opt_type TEXT, qty INTEGER,
            entry REAL, opened_at TEXT,
            exit_ltp REAL, closed_at TEXT, exit_reason TEXT,
            realized REAL, status TEXT
        )
    """)
    conn.commit()
    conn.close()


def log_signal(price, rsi, macd, score, threshold, action, mode):
    conn = _connect()
    cur = _cursor(conn)
    cur.execute(
        f"INSERT INTO signals (ts, price, rsi, macd, score, threshold, action, mode) "
        f"VALUES ({_PH},{_PH},{_PH},{_PH},{_PH},{_PH},{_PH},{_PH})",
        (datetime.now().isoformat(timespec="seconds"), price, rsi, macd, score, threshold, action, mode),
    )
    conn.commit()
    conn.close()


def log_trade_open(trade_id, strategy, leg_side, security_id, strike, opt_type, qty, entry, opened_at):
    conn = _connect()
    cur = _cursor(conn)
    cur.execute(
        f"""INSERT INTO trades
            (trade_id, strategy, leg_side, security_id, strike, opt_type, qty, entry, opened_at, status)
            VALUES ({_PH},{_PH},{_PH},{_PH},{_PH},{_PH},{_PH},{_PH},{_PH},{_PH})""",
        (trade_id, strategy, leg_side, str(security_id), strike, opt_type, qty, entry, opened_at, "OPEN"),
    )
    conn.commit()
    conn.close()


def log_trade_close(trade_id, exit_ltp, closed_at, exit_reason, realized):
    conn = _connect()
    cur = _cursor(conn)
    cur.execute(
        f"""UPDATE trades SET exit_ltp={_PH}, closed_at={_PH}, exit_reason={_PH},
            realized={_PH}, status='CLOSED' WHERE trade_id={_PH}""",
        (exit_ltp, closed_at, exit_reason, realized, trade_id),
    )
    conn.commit()
    conn.close()


def get_recent_trades(limit=200):
    conn = _connect()
    cur = _cursor(conn)
    cur.execute(f"SELECT * FROM trades ORDER BY id DESC LIMIT {_PH}", (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def get_recent_signals(limit=300):
    conn = _connect()
    cur = _cursor(conn)
    cur.execute(f"SELECT * FROM signals ORDER BY id DESC LIMIT {_PH}", (limit,))
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def get_today_realized():
    """Independent cross-check: sums realized P&L straight from the DB,
    computed separately from the in-memory total the engine also tracks —
    these two numbers should always agree."""
    today = datetime.now().date().isoformat()
    conn = _connect()
    cur = _cursor(conn)
    cur.execute(
        f"SELECT COALESCE(SUM(realized),0) AS total FROM trades WHERE status='CLOSED' AND closed_at LIKE {_PH}",
        (f"{today}%",),
    )
    row = cur.fetchone()
    conn.close()
    if row is None:
        return 0.0
    return float((row["total"] if isinstance(row, dict) else row[0]) or 0)
