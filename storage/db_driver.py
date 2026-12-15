"""
Dual-Mode Production Database Driver — SQLite WAL (Local) + Neon Postgres (Cloud).

Automatically selects the database backend from `DATABASE_URL`:
  - `DATABASE_URL=postgresql://...` (Neon / Render / Supabase Postgres):
      * ThreadedConnectionPool (`minconn=1, maxconn=10`, `sslmode=require`)
      * Automatic Neon 5-minute idle scale-to-zero cold-start reconnect & 1-retry
      * Transparent SQLite -> Postgres dialect translation (`?` -> `%s`,
        `INTEGER PRIMARY KEY AUTOINCREMENT` -> `SERIAL PRIMARY KEY`,
        `INSERT OR IGNORE` -> `ON CONFLICT DO NOTHING`,
        `INSERT OR REPLACE` -> `ON CONFLICT (...) DO UPDATE`,
        `PRAGMA ...` -> no-op)
      * Dict-compatible row objects (`row["col"]` AND `row[0]`)
  - Unset (local dev or Render Starter persistent SQLite disk):
      * SQLite 3 WAL mode (`timeout=30.0`, `synchronous=NORMAL`, `Row` factory)
"""
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import settings

logger = logging.getLogger("OctopusDBDriver")

_PG_POOL = None
_PG_POOL_LOCK = threading.Lock()

# Known primary-key conflict targets for INSERT OR REPLACE -> Postgres ON CONFLICT translation
_TABLE_CONFLICT_KEYS: Dict[str, Tuple[str, ...]] = {
    "accounts": ("id",),
    "niches": ("id",),
    "reels_tracker": ("id",),
    "published_page_shortcodes": ("shortcode", "page_id"),
    "system_settings": ("key",),
    "niche_schedules": ("niche_id",),
    "page_schedules": ("account_id",),
    "wave_queue": ("shortcode", "account_id"),
    "growth_post_insights": ("media_id",),
    "blocked_creators": ("creator_handle",),
    "rights_status": ("source_key",),
    "account_profile": ("account_id",),
}


def get_database_url() -> str:
    return (os.getenv("DATABASE_URL") or getattr(settings, "DATABASE_URL", "") or "").strip()


def is_postgres_mode() -> bool:
    url = get_database_url().lower()
    return url.startswith("postgres://") or url.startswith("postgresql://")


def get_db_backend() -> str:
    return "neon_postgres" if is_postgres_mode() else "sqlite_wal"


def _ensure_sslmode(dsn: str) -> str:
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://"):]
    if "sslmode=" not in dsn.lower() and ("neon.tech" in dsn.lower() or "render.com" in dsn.lower() or "supabase" in dsn.lower()):
        sep = "&" if "?" in dsn else "?"
        dsn = f"{dsn}{sep}sslmode=require"
    return dsn


def translate_sql_for_postgres(sql: str) -> str:
    """Translates Octopus SQLite DDL/DML statements into valid Neon PostgreSQL SQL."""
    s = sql.strip()
    if not s:
        return s

    # PRAGMA statements are SQLite-only
    if re.match(r"(?i)^PRAGMA\b", s):
        return "SELECT 1"

    # INTEGER PRIMARY KEY AUTOINCREMENT -> SERIAL PRIMARY KEY
    s = re.sub(r"(?i)\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "SERIAL PRIMARY KEY", s)

    # ALTER TABLE tbl ADD COLUMN col -> ALTER TABLE tbl ADD COLUMN IF NOT EXISTS col
    # (prevents PostgreSQL DuplicateColumn from rolling back uncommitted CREATE TABLE statements in the same tx!)
    s = re.sub(
        r"(?i)^ALTER\s+TABLE\s+([a-zA-Z0-9_]+)\s+ADD\s+COLUMN\s+(?!IF\s+NOT\s+EXISTS\b)",
        r"ALTER TABLE \1 ADD COLUMN IF NOT EXISTS ",
        s,
    )

    # INSERT OR IGNORE INTO ... -> INSERT INTO ... ON CONFLICT DO NOTHING
    is_insert_ignore = bool(re.match(r"(?i)^INSERT\s+OR\s+IGNORE\s+INTO\b", s))
    if is_insert_ignore:
        s = re.sub(r"(?i)^INSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", s, count=1)
        if "on conflict" not in s.lower():
            s = s.rstrip(";") + " ON CONFLICT DO NOTHING"

    # INSERT OR REPLACE INTO table (cols) VALUES (...) -> INSERT INTO table (...) VALUES (...) ON CONFLICT (pk) DO UPDATE SET ...
    m_rep = re.match(
        r"(?is)^INSERT\s+OR\s+REPLACE\s+INTO\s+([a-zA-Z0-9_]+)\s*\(([^)]+)\)\s*VALUES\s*\((.+)\)\s*;?$",
        s,
    )
    if m_rep:
        tbl = m_rep.group(1).strip().lower()
        cols = [c.strip() for c in m_rep.group(2).split(",") if c.strip()]
        vals = m_rep.group(3).strip()
        pk_cols = _TABLE_CONFLICT_KEYS.get(tbl, (cols[0],))
        update_cols = [c for c in cols if c not in pk_cols]
        conflict_target = ", ".join(pk_cols)
        if update_cols:
            set_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
            s = f"INSERT INTO {tbl} ({', '.join(cols)}) VALUES ({vals}) ON CONFLICT ({conflict_target}) DO UPDATE SET {set_clause}"
        else:
            s = f"INSERT INTO {tbl} ({', '.join(cols)}) VALUES ({vals}) ON CONFLICT ({conflict_target}) DO NOTHING"

    # SQLite datetime('now') -> Postgres CURRENT_TIMESTAMP
    s = re.sub(r"(?i)datetime\(\s*'now'\s*\)", "CURRENT_TIMESTAMP", s)

    # SQLite strftime('%Y-%m', col) -> Postgres to_char(col::timestamp, 'YYYY-MM')
    s = re.sub(r"(?i)strftime\(\s*'%Y-%m'\s*,\s*([^)]+)\)", r"to_char((\1)::timestamp, 'YYYY-MM')", s)
    s = re.sub(r"(?i)strftime\(\s*'%Y-%m-%d'\s*,\s*([^)]+)\)", r"to_char((\1)::timestamp, 'YYYY-MM-DD')", s)

    # SQLite substr(created_at, ...) and created_at LIKE ? -> CAST(... AS TEXT) for Postgres TIMESTAMP
    s = re.sub(r"(?i)\bsubstr\(\s*([a-zA-Z0-9_.]*created_at)\s*,", r"substr(CAST(\1 AS TEXT),", s)
    s = re.sub(r"(?i)\b([a-zA-Z0-9_.]*created_at)\s+LIKE\b", r"CAST(\1 AS TEXT) LIKE", s)

    # Replace positional ? and SQLite named :param placeholders with %s / %(param)s (outside single-quoted literals)
    out_chars: List[str] = []
    in_sq = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "'":
            out_chars.append(ch)
            if in_sq and i + 1 < n and s[i + 1] == "'":
                out_chars.append("'")
                i += 2
                continue
            in_sq = not in_sq
        elif ch == "?" and not in_sq:
            out_chars.append("%s")
        elif ch == ":" and not in_sq:
            # Skip PostgreSQL type casts like ::timestamp or ::text
            if i + 1 < n and s[i + 1] == ":":
                out_chars.append("::")
                i += 2
                continue
            if i > 0 and s[i - 1] == ":":
                out_chars.append(":")
            else:
                m_named = re.match(r":([a-zA-Z_][a-zA-Z0-9_]*)", s[i:])
                if m_named:
                    out_chars.append(f"%({m_named.group(1)})s")
                    i += len(m_named.group(0))
                    continue
                out_chars.append(":")
        elif ch == "%" and not in_sq:
            out_chars.append("%%")
        else:
            out_chars.append(ch)
        i += 1
    return "".join(out_chars)


class DualRow(dict):
    """Row object supporting both dict key lookup `row['id']` and integer index `row[0]` like `sqlite3.Row`."""

    def __init__(self, mapping: Dict[str, Any]):
        super().__init__(mapping)
        self._values = list(mapping.values())

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)

    def keys(self):
        return super().keys()


class PostgresCompatCursor:
    """Wraps a psycopg2 cursor so SQLite-authored code works transparently on Neon Postgres."""

    def __init__(self, conn_wrapper: "PostgresCompatConnection"):
        self._wrapper = conn_wrapper
        self._cur = conn_wrapper._new_raw_cursor()
        self.lastrowid: Optional[int] = None

    @property
    def rowcount(self) -> int:
        return getattr(self._cur, "rowcount", -1)

    @property
    def description(self):
        return getattr(self._cur, "description", None)

    def execute(self, sql: str, params: Any = None):
        pg_sql = translate_sql_for_postgres(sql)
        if pg_sql == "SELECT 1" and re.match(r"(?i)^PRAGMA\b", sql.strip()):
            return self

        wants_lastrowid = bool(
            re.match(r"(?i)^INSERT\b", pg_sql)
            and "returning " not in pg_sql.lower()
            and "on conflict" not in pg_sql.lower()
        )
        exec_sql = pg_sql
        if wants_lastrowid:
            # Best-effort RETURNING id for autoincrement tables (falls back cleanly if table has no `id` col)
            m_tbl = re.match(r"(?i)^INSERT\s+INTO\s+([a-zA-Z0-9_]+)", pg_sql)
            tbl = m_tbl.group(1).lower() if m_tbl else ""
            if tbl in ("broadcast_logs", "monitored_sources", "reel_candidates", "slot_runs", "wave_queue", "growth_post_insights"):
                exec_sql = pg_sql.rstrip(";") + " RETURNING id"

        for attempt in range(2):
            try:
                if params is None:
                    self._cur.execute(exec_sql)
                else:
                    self._cur.execute(exec_sql, tuple(params) if not isinstance(params, (tuple, dict)) else params)
                if exec_sql.endswith(" RETURNING id"):
                    row = self._cur.fetchone()
                    if row:
                        self.lastrowid = row["id"] if isinstance(row, dict) else row[0]
                return self
            except Exception as exc:
                cls_name = exc.__class__.__name__
                # Duplicate column / already exists during safe ALTER TABLE migrations -> raise sqlite3.OperationalError for compat
                if "DuplicateColumn" in cls_name or "already exists" in str(exc).lower():
                    self._wrapper.rollback()
                    raise sqlite3.OperationalError(str(exc)) from exc
                # Automatic 1-retry on Neon 5-min idle scale-to-zero dropped connection OR transient deadlock
                if attempt == 0 and any(k in cls_name or k in str(exc).lower() for k in ("OperationalError", "InterfaceError", "DeadlockDetected", "deadlock", "InFailedSqlTransaction", "closed", "server closed", "ssl syscall")):
                    logger.warning(f"Neon Postgres transient error ({cls_name}: {exc}); recovering and retrying once...")
                    if "Deadlock" in cls_name or "deadlock" in str(exc).lower() or "InFailedSqlTransaction" in cls_name:
                        try:
                            self._wrapper.rollback()
                        except Exception:
                            self._wrapper._reconnect()
                            self._cur = self._wrapper._new_raw_cursor()
                    else:
                        self._wrapper._reconnect()
                        self._cur = self._wrapper._new_raw_cursor()
                    continue
                raise

    def executemany(self, sql: str, seq_of_params):
        pg_sql = translate_sql_for_postgres(sql)
        self._cur.executemany(pg_sql, seq_of_params)
        return self

    def fetchone(self):
        if getattr(self._cur, "description", None) is None:
            return None
        row = self._cur.fetchone()
        if row is None:
            return None
        return DualRow(dict(row))

    def fetchall(self):
        if getattr(self._cur, "description", None) is None:
            return []
        rows = self._cur.fetchall() or []
        return [DualRow(dict(r)) for r in rows]

    def close(self):
        try:
            self._cur.close()
        except Exception:
            pass


class PostgresCompatConnection:
    """Connection wrapper over psycopg2 ThreadedConnectionPool with sqlite3-compatible API."""

    def __init__(self, pool, raw_conn):
        self._pool = pool
        self._conn = raw_conn
        self._closed = False

    def _new_raw_cursor(self):
        from psycopg2.extras import RealDictCursor
        return self._conn.cursor(cursor_factory=RealDictCursor)

    def _reconnect(self):
        try:
            self._pool.putconn(self._conn, close=True)
        except Exception:
            pass
        self._conn = self._pool.getconn()

    def cursor(self) -> PostgresCompatCursor:
        return PostgresCompatCursor(self)

    def execute(self, sql: str, params: Any = None) -> PostgresCompatCursor:
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def commit(self) -> None:
        if not self._closed:
            self._conn.commit()

    def rollback(self) -> None:
        if not self._closed:
            self._conn.rollback()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            broken = False
            try:
                if getattr(self._conn, "closed", 0) != 0:
                    broken = True
                else:
                    # CRITICAL: Always end open read transactions (IDLE IN TRANSACTION) before
                    # returning connection to the pool — prevents Postgres AccessShareLock deadlocks!
                    tx_status = getattr(getattr(self._conn, "info", None), "transaction_status", None)
                    if tx_status not in (None, 0):  # 0 == TRANSACTION_STATUS_IDLE
                        self._conn.rollback()
            except Exception:
                broken = True
            try:
                self._pool.putconn(self._conn, close=broken)
            except Exception:
                try:
                    self._conn.close()
                except Exception:
                    pass


def _get_pg_pool():
    global _PG_POOL
    if _PG_POOL is not None:
        return _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is not None:
            return _PG_POOL
        import psycopg2.pool
        dsn = _ensure_sslmode(get_database_url())
        _PG_POOL = psycopg2.pool.ThreadedConnectionPool(
            minconn=2,
            maxconn=int(os.getenv("DB_POOL_MAX", "20")),
            dsn=dsn,
            connect_timeout=15,
        )
        logger.info("Initialized Neon/PostgreSQL ThreadedConnectionPool (SSL enabled, maxconn=20).")
        return _PG_POOL


def get_db_connection(sqlite_path: Optional[Path] = None):
    """Returns a pooled Neon Postgres connection when `DATABASE_URL` is Postgres, else SQLite WAL."""
    if is_postgres_mode():
        pool = _get_pg_pool()
        raw_conn = pool.getconn()
        # Ensure pooled connection is alive and never stuck in an aborted transaction
        try:
            if getattr(raw_conn, "closed", 0) != 0:
                pool.putconn(raw_conn, close=True)
                raw_conn = pool.getconn()
            else:
                tx_status = getattr(getattr(raw_conn, "info", None), "transaction_status", None)
                if tx_status not in (None, 0):
                    raw_conn.rollback()
        except Exception:
            try:
                pool.putconn(raw_conn, close=True)
            except Exception:
                pass
            raw_conn = pool.getconn()
        return PostgresCompatConnection(pool, raw_conn)

    db_file = sqlite_path or (settings.STORAGE_DIR / "octopus_agent.db")
    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_file, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.row_factory = sqlite3.Row
    return conn


def close_pool() -> None:
    global _PG_POOL
    with _PG_POOL_LOCK:
        if _PG_POOL is not None:
            try:
                _PG_POOL.closeall()
            except Exception:
                pass
            _PG_POOL = None
