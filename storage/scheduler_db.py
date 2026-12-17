"""
Peak-Time Scheduler storage layer.

Tables:
  - reel_candidates : Candidate Pool of harvested (not yet posted) reels per niche, with scores
  - niche_schedules : Per-niche peak-slot configuration (IST by default)
  - slot_runs       : Execution log of every planned / pre-rendered / published slot

All timestamps are stored as ISO-8601 UTC strings ("YYYY-MM-DDTHH:MM:SS+00:00").
"""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from storage.db import get_connection

# 12 Alternating Viral IST Peak Slots (6 REELS + 6 POSTS/Carousels) — 100% inside active IST peak windows
# (08:30-11:30, 12:30-16:30, 17:00-21:30 IST; zero Night Blackout & zero Off-Peak Gap posts)
DEFAULT_SLOT_TIMES = [
    "08:45",  # REEL
    "09:55",  # POST (Carousel / Photo)
    "11:05",  # REEL
    "12:40",  # POST
    "13:50",  # REEL
    "15:00",  # POST
    "16:10",  # REEL
    "17:15",  # POST
    "18:15",  # REEL
    "19:15",  # POST
    "20:15",  # REEL
    "21:15",  # POST
]
OPTIONAL_SLOT_TIMES = ["10:30", "14:25", "19:45"]
DEFAULT_TIMEZONE = "Asia/Kolkata"

# Safety guards (per destination account) — up to 12 combined Reels + Posts/day (6 Reels + 6 Posts)
MAX_POSTS_PER_ACCOUNT_PER_DAY = 12
MIN_GAP_BETWEEN_POSTS_HOURS = 0.25
CANDIDATE_MAX_AGE_HOURS = 72


def get_slot_content_lane(slot_time: str, slot_times: Optional[List[str]] = None) -> str:
    """
    Deterministically alternates target content lane across the day so Posts (Carousels/Photos)
    and Reels (Videos) are published as two distinct, balanced viral streams:
      - Even slot index (0, 2, 4, ...) -> 'REEL'
      - Odd  slot index (1, 3, 5, ...) -> 'POST'
    """
    slots = list(slot_times or DEFAULT_SLOT_TIMES)
    if slot_time in slots:
        idx = slots.index(slot_time)
        return "REEL" if (idx % 2 == 0) else "POST"
    # Fallback for manual or custom HH:MM slots: hash-free minute parity or REEL default
    if str(slot_time).startswith("manual-post"):
        return "POST"
    return "REEL"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def from_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        v = str(value).strip()
        if v.isdigit():
            return datetime.fromtimestamp(int(v), tz=timezone.utc)
        v = v.replace("Z", "+00:00")
        # Meta returns "+0000" offsets
        if len(v) > 5 and (v[-5] in "+-") and v[-3] != ":":
            v = v[:-2] + ":" + v[-2:]
        dt = datetime.fromisoformat(v.replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
def init_scheduler_tables() -> None:
    conn = get_connection()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS reel_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            niche_id TEXT NOT NULL,
            source_id INTEGER,
            source_handle TEXT,
            shortcode TEXT NOT NULL,
            permalink TEXT NOT NULL,
            caption TEXT,
            posted_at TEXT,
            like_count INTEGER,
            comments_count INTEGER,
            view_count INTEGER,
            source_followers INTEGER,
            duration_s REAL,
            media_type TEXT,
            velocity_score REAL DEFAULT 0,
            freshness_score REAL DEFAULT 0,
            niche_fit_score REAL DEFAULT 0,
            quality_score REAL DEFAULT 0,
            final_score REAL DEFAULT 0,
            score_reason TEXT,
            status TEXT DEFAULT 'DISCOVERED',
            pinned INTEGER DEFAULT 0,
            raw_video_path TEXT,
            selected_for_slot INTEGER,
            discovered_at TEXT,
            updated_at TEXT,
            UNIQUE(niche_id, shortcode)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cand_niche_status ON reel_candidates(niche_id, status, final_score)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS niche_schedules (
            niche_id TEXT PRIMARY KEY,
            slot_times TEXT NOT NULL,
            timezone TEXT DEFAULT 'Asia/Kolkata',
            jitter_minutes INTEGER DEFAULT 8,
            fanout_mode TEXT DEFAULT 'balanced',
            approval_mode TEXT DEFAULT 'telegram_timeout',
            approval_timeout_minutes INTEGER DEFAULT 20,
            min_score REAL DEFAULT 35,
            evergreen_fallback INTEGER DEFAULT 1,
            source_diversity INTEGER DEFAULT 1,
            enabled INTEGER DEFAULT 1,
            updated_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS page_schedules (
            account_id TEXT PRIMARY KEY,
            niche_id TEXT NOT NULL,
            slot_times TEXT NOT NULL,
            timezone TEXT DEFAULT 'Asia/Kolkata',
            jitter_minutes INTEGER DEFAULT 5,
            enabled INTEGER DEFAULT 1,
            updated_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS slot_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            niche_id TEXT NOT NULL,
            target_account_id TEXT,
            slot_time TEXT NOT NULL,
            slot_date TEXT NOT NULL,
            scheduled_for TEXT NOT NULL,
            candidate_id INTEGER,
            reel_id TEXT,
            status TEXT DEFAULT 'PLANNED',
            dry_run INTEGER DEFAULT 1,
            prepared_payload TEXT,
            accounts_total INTEGER DEFAULT 0,
            accounts_posted INTEGER DEFAULT 0,
            accounts_skipped INTEGER DEFAULT 0,
            started_at TEXT,
            finished_at TEXT,
            error TEXT,
            created_at TEXT,
            UNIQUE(niche_id, slot_date, slot_time)
        )
    """)
    # Safe migration for existing databases missing target_account_id (SQLite + Neon Postgres safe)
    try:
        cur.execute("ALTER TABLE slot_runs ADD COLUMN target_account_id TEXT")
    except sqlite3.OperationalError:
        pass
    cur.execute("CREATE INDEX IF NOT EXISTS idx_slot_runs_sched ON slot_runs(scheduled_for, status)")

    # Wave-Staggered Multi-Page Queue (75-150m Wave 2 + 24h Winner Multiplication Wave 3)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS wave_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            niche_id TEXT NOT NULL,
            slot_run_id INTEGER,
            candidate_id INTEGER,
            shortcode TEXT NOT NULL,
            account_id TEXT NOT NULL,
            wave_number INTEGER DEFAULT 2,
            scheduled_for TEXT NOT NULL,
            reangle_hook INTEGER DEFAULT 1,
            payload_json TEXT,
            status TEXT DEFAULT 'PENDING',
            error TEXT,
            created_at TEXT,
            executed_at TEXT,
            UNIQUE(shortcode, account_id)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_wave_queue_due ON wave_queue(status, scheduled_for)")

    # Meta Graph API +6h/+24h Post Insights & Winner Multiplication Tracker
    cur.execute("""
        CREATE TABLE IF NOT EXISTS growth_post_insights (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_id TEXT UNIQUE NOT NULL,
            account_id TEXT NOT NULL,
            niche_id TEXT NOT NULL,
            candidate_id INTEGER,
            shortcode TEXT DEFAULT '',
            media_type TEXT DEFAULT 'REEL',
            published_at TEXT,
            reach INTEGER DEFAULT 0,
            shares INTEGER DEFAULT 0,
            saved INTEGER DEFAULT 0,
            likes INTEGER DEFAULT 0,
            comments INTEGER DEFAULT 0,
            total_interactions INTEGER DEFAULT 0,
            sends_per_reach REAL DEFAULT 0,
            saves_per_reach REAL DEFAULT 0,
            virality_score REAL DEFAULT 0,
            is_winner INTEGER DEFAULT 0,
            winner_multiplied INTEGER DEFAULT 0,
            checked_at TEXT
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_growth_insights_niche_winner ON growth_post_insights(niche_id, is_winner, winner_multiplied)")

    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Candidate Pool
# ---------------------------------------------------------------------------
def upsert_candidate(c: Dict[str, Any]) -> Optional[int]:
    """Insert a newly discovered candidate, or refresh its engagement metrics if it already exists.
    Never resets status of candidates already SELECTED/RENDERED/PUBLISHED/REJECTED."""
    now = to_iso(utcnow())
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, status FROM reel_candidates WHERE niche_id = ? AND shortcode = ?",
                (c["niche_id"], c["shortcode"]))
    row = cur.fetchone()
    if row:
        cur.execute("""
            UPDATE reel_candidates
               SET like_count = COALESCE(?, like_count),
                   comments_count = COALESCE(?, comments_count),
                   view_count = COALESCE(?, view_count),
                   source_followers = COALESCE(?, source_followers),
                   caption = COALESCE(NULLIF(?, ''), caption),
                   updated_at = ?
             WHERE id = ?
        """, (c.get("like_count"), c.get("comments_count"), c.get("view_count"),
              c.get("source_followers"), c.get("caption") or "", now, row["id"]))
        cand_id = row["id"]
    else:
        cur.execute("""
            INSERT INTO reel_candidates
                (niche_id, source_id, source_handle, shortcode, permalink, caption, posted_at,
                 like_count, comments_count, view_count, source_followers, duration_s, media_type,
                 status, discovered_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'DISCOVERED', ?, ?)
        """, (c["niche_id"], c.get("source_id"), c.get("source_handle"), c["shortcode"], c["permalink"],
              c.get("caption", ""), c.get("posted_at"), c.get("like_count"), c.get("comments_count"),
              c.get("view_count"), c.get("source_followers"), c.get("duration_s"), c.get("media_type"),
              now, now))
        cand_id = cur.lastrowid
    conn.commit()
    conn.close()
    return cand_id


def get_candidate(candidate_id: int) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    row = conn.execute("SELECT * FROM reel_candidates WHERE id = ?", (candidate_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_candidates(niche_id: Optional[str] = None, statuses: Optional[List[str]] = None, limit: int = 50) -> List[Dict[str, Any]]:
    conn = get_connection()
    q = "SELECT * FROM reel_candidates WHERE 1=1"
    params: List[Any] = []
    if niche_id and niche_id != "__ALL__":
        q += " AND niche_id = ?"
        params.append(niche_id)
    if statuses:
        q += f" AND status IN ({','.join('?' * len(statuses))})"
        params.extend(statuses)
    q += " ORDER BY pinned DESC, final_score DESC, discovered_at DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def update_candidate(candidate_id: int, updates: Dict[str, Any]) -> None:
    if not updates:
        return
    updates = dict(updates)
    updates["updated_at"] = to_iso(utcnow())
    cols = ", ".join(f"{k} = ?" for k in updates)
    conn = get_connection()
    conn.execute(f"UPDATE reel_candidates SET {cols} WHERE id = ?", (*updates.values(), candidate_id))
    conn.commit()
    conn.close()


def expire_stale_candidates(max_age_hours: int = CANDIDATE_MAX_AGE_HOURS) -> int:
    """Expire unposted candidates whose source post is older than max_age_hours (or discovered long ago
    when the source timestamp is unknown). Evergreen fallback still considers SCORED items up to 7 days."""
    cutoff = to_iso(utcnow() - timedelta(days=7))
    conn = get_connection()
    cur = conn.execute("""
        UPDATE reel_candidates SET status = 'EXPIRED', updated_at = ?
         WHERE status IN ('DISCOVERED', 'SCORED')
           AND COALESCE(posted_at, discovered_at) < ?
    """, (to_iso(utcnow()), cutoff))
    n = cur.rowcount
    conn.commit()
    conn.close()
    return n


def sources_used_today(niche_id: str, day_start_utc: datetime) -> List[str]:
    conn = get_connection()
    rows = conn.execute("""
        SELECT DISTINCT c.source_handle FROM slot_runs s
          JOIN reel_candidates c ON c.id = s.candidate_id
         WHERE s.niche_id = ? AND s.scheduled_for >= ?
           AND s.status NOT IN ('SKIPPED', 'FAILED')
    """, (niche_id, to_iso(day_start_utc))).fetchall()
    conn.close()
    return [r[0] for r in rows if r[0]]


def was_posted_recently(shortcode: str, days: int = 14) -> bool:
    cutoff = to_iso(utcnow() - timedelta(days=days))
    conn = get_connection()
    row = conn.execute("""
        SELECT 1 FROM reel_candidates
         WHERE shortcode = ? AND status = 'PUBLISHED' AND updated_at >= ? LIMIT 1
    """, (shortcode, cutoff)).fetchone()
    conn.close()
    return bool(row)


# ---------------------------------------------------------------------------
# Niche schedules
# ---------------------------------------------------------------------------
def _default_schedule(niche_id: str) -> Dict[str, Any]:
    default_fanout = "parallel_stealth" if niche_id in ("girls_dance", "girls", "girls_party") else "balanced"
    return {
        "niche_id": niche_id,
        "slot_times": list(DEFAULT_SLOT_TIMES),
        "timezone": DEFAULT_TIMEZONE,
        "jitter_minutes": 8,
        "fanout_mode": default_fanout,
        "approval_mode": "telegram_timeout",
        "approval_timeout_minutes": 20,
        "min_score": 35.0,
        "evergreen_fallback": True,
        "source_diversity": True,
        "enabled": True,
    }


def _row_to_schedule(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["slot_times"] = json.loads(d.get("slot_times") or "[]")
    except Exception:
        d["slot_times"] = list(DEFAULT_SLOT_TIMES)
    for b in ("evergreen_fallback", "source_diversity", "enabled"):
        d[b] = bool(d.get(b))
    return d


def get_niche_schedule(niche_id: str) -> Dict[str, Any]:
    conn = get_connection()
    row = conn.execute("SELECT * FROM niche_schedules WHERE niche_id = ?", (niche_id,)).fetchone()
    conn.close()
    return _row_to_schedule(row) if row else _default_schedule(niche_id)


def validate_slot_times(slot_times: List[str]) -> List[str]:
    clean = []
    for t in slot_times:
        t = str(t).strip()
        if not t:
            continue
        hh, mm = t.split(":")
        h, m = int(hh), int(mm)
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError(f"Invalid slot time: {t}")
        clean.append(f"{h:02d}:{m:02d}")
    clean = sorted(set(clean))
    if len(clean) > MAX_POSTS_PER_ACCOUNT_PER_DAY:
        raise ValueError(f"At most {MAX_POSTS_PER_ACCOUNT_PER_DAY} slots per day are allowed.")
    return clean


def save_niche_schedule(niche_id: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    merged = get_niche_schedule(niche_id)
    merged.update({k: v for k, v in cfg.items() if v is not None and k != "niche_id"})
    merged["slot_times"] = validate_slot_times(merged["slot_times"])
    conn = get_connection()
    conn.execute("""
        INSERT INTO niche_schedules
            (niche_id, slot_times, timezone, jitter_minutes, fanout_mode, approval_mode,
             approval_timeout_minutes, min_score, evergreen_fallback, source_diversity, enabled, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(niche_id) DO UPDATE SET
            slot_times = excluded.slot_times, timezone = excluded.timezone,
            jitter_minutes = excluded.jitter_minutes, fanout_mode = excluded.fanout_mode,
            approval_mode = excluded.approval_mode, approval_timeout_minutes = excluded.approval_timeout_minutes,
            min_score = excluded.min_score, evergreen_fallback = excluded.evergreen_fallback,
            source_diversity = excluded.source_diversity, enabled = excluded.enabled,
            updated_at = excluded.updated_at
    """, (niche_id, json.dumps(merged["slot_times"]), merged["timezone"], int(merged["jitter_minutes"]),
          merged["fanout_mode"], merged["approval_mode"], int(merged["approval_timeout_minutes"]),
          float(merged["min_score"]), int(bool(merged["evergreen_fallback"])),
          int(bool(merged["source_diversity"])), int(bool(merged["enabled"])), to_iso(utcnow())))
    conn.commit()
    conn.close()
    return get_niche_schedule(niche_id)


# ---------------------------------------------------------------------------
# Per-page schedules (overrides niche default when configured)
# ---------------------------------------------------------------------------
def _row_to_page_schedule(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["slot_times"] = json.loads(d.get("slot_times") or "[]")
    except Exception:
        d["slot_times"] = list(DEFAULT_SLOT_TIMES)
    d["enabled"] = bool(d.get("enabled", 1))
    d["is_custom"] = True
    return d


def get_page_schedule(account_id: str, niche_id: Optional[str] = None) -> Dict[str, Any]:
    conn = get_connection()
    row = conn.execute("SELECT * FROM page_schedules WHERE account_id = ?", (account_id,)).fetchone()
    conn.close()
    if row:
        return _row_to_page_schedule(row)
    # Inherit from niche schedule
    base = get_niche_schedule(niche_id or "ai_tech")
    return {
        "account_id": account_id,
        "niche_id": niche_id or base.get("niche_id"),
        "slot_times": list(base.get("slot_times", DEFAULT_SLOT_TIMES)),
        "timezone": base.get("timezone", DEFAULT_TIMEZONE),
        "jitter_minutes": int(base.get("jitter_minutes", 5)),
        "enabled": bool(base.get("enabled", True)),
        "is_custom": False,
    }


def list_page_schedules(niche_id: Optional[str] = None) -> List[Dict[str, Any]]:
    conn = get_connection()
    if niche_id:
        rows = conn.execute("SELECT * FROM page_schedules WHERE niche_id = ?", (niche_id,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM page_schedules").fetchall()
    conn.close()
    return [_row_to_page_schedule(r) for r in rows]


def save_page_schedule(account_id: str, niche_id: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    merged = get_page_schedule(account_id, niche_id)
    merged.update({k: v for k, v in cfg.items() if v is not None and k not in ("account_id", "is_custom")})
    merged["slot_times"] = validate_slot_times(merged["slot_times"])
    conn = get_connection()
    conn.execute("""
        INSERT INTO page_schedules (account_id, niche_id, slot_times, timezone, jitter_minutes, enabled, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id) DO UPDATE SET
            niche_id = excluded.niche_id,
            slot_times = excluded.slot_times,
            timezone = excluded.timezone,
            jitter_minutes = excluded.jitter_minutes,
            enabled = excluded.enabled,
            updated_at = excluded.updated_at
    """, (account_id, niche_id, json.dumps(merged["slot_times"]), merged.get("timezone", DEFAULT_TIMEZONE),
          int(merged.get("jitter_minutes", 5)), int(bool(merged.get("enabled", True))), to_iso(utcnow())))
    conn.commit()
    conn.close()
    return get_page_schedule(account_id, niche_id)


def delete_page_schedule(account_id: str) -> None:
    conn = get_connection()
    conn.execute("DELETE FROM page_schedules WHERE account_id = ?", (account_id,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Slot runs
# ---------------------------------------------------------------------------
def create_slot_run(niche_id: str, slot_time: str, slot_date: str, scheduled_for: datetime,
                    dry_run: bool = True, target_account_id: Optional[str] = None) -> Dict[str, Any]:
    """Idempotent: one slot run per (niche, date, slot_time). Reactivates slots previously skipped by a schedule change."""
    conn = get_connection()
    conn.execute("""
        INSERT OR IGNORE INTO slot_runs
            (niche_id, target_account_id, slot_time, slot_date, scheduled_for, status, dry_run, created_at)
        VALUES (?, ?, ?, ?, ?, 'PLANNED', ?, ?)
    """, (niche_id, target_account_id, slot_time, slot_date, to_iso(scheduled_for), int(dry_run), to_iso(utcnow())))
    # If this slot was previously marked SKIPPED due to a cadence change, reactivate it cleanly
    conn.execute("""
        UPDATE slot_runs
           SET status = 'PLANNED', error = NULL, scheduled_for = ?
         WHERE niche_id = ? AND slot_date = ? AND slot_time = ?
           AND status = 'SKIPPED' AND error = 'Removed: schedule changed'
    """, (to_iso(scheduled_for), niche_id, slot_date, slot_time))
    # Keep PLANNED cadence slots aligned with current OCTOPUS_LIVE_POSTING mode on restart/deploy
    if not str(slot_time or "").startswith(("manual-", "exact-")):
        conn.execute("""
            UPDATE slot_runs
               SET dry_run = ?
             WHERE niche_id = ? AND slot_date = ? AND slot_time = ?
               AND status = 'PLANNED'
        """, (int(dry_run), niche_id, slot_date, slot_time))
    conn.commit()
    row = conn.execute("SELECT * FROM slot_runs WHERE niche_id = ? AND slot_date = ? AND slot_time = ?",
                       (niche_id, slot_date, slot_time)).fetchone()
    conn.close()
    return dict(row)


def get_slot_run(slot_run_id: int) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    row = conn.execute("SELECT * FROM slot_runs WHERE id = ?", (slot_run_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def update_slot_run(slot_run_id: int, updates: Dict[str, Any]) -> None:
    if not updates:
        return
    updates = dict(updates)
    if isinstance(updates.get("prepared_payload"), (dict, list)):
        updates["prepared_payload"] = json.dumps(updates["prepared_payload"])
    cols = ", ".join(f"{k} = ?" for k in updates)
    conn = get_connection()
    conn.execute(f"UPDATE slot_runs SET {cols} WHERE id = ?", (*updates.values(), slot_run_id))
    conn.commit()
    conn.close()


def assign_candidate_to_slot(slot_run_id: int, candidate_id: int) -> Dict[str, Any]:
    """Manually binds a specific candidate to a slot run."""
    update_slot_run(slot_run_id, {
        "candidate_id": candidate_id,
        "status": "PLANNED",
    })
    update_candidate(candidate_id, {"pinned": 1, "selected_for_slot": slot_run_id})
    return get_slot_run(slot_run_id) or {}



def get_slot_runs(since: Optional[datetime] = None, until: Optional[datetime] = None,
                  niche_id: Optional[str] = None, account_id: Optional[str] = None,
                  limit: int = 200) -> List[Dict[str, Any]]:
    q = """SELECT s.*, c.source_handle, c.permalink, c.final_score, c.caption AS candidate_caption
             FROM slot_runs s LEFT JOIN reel_candidates c ON c.id = s.candidate_id WHERE 1=1"""
    params: List[Any] = []
    if since:
        q += " AND s.scheduled_for >= ?"
        params.append(to_iso(since))
    if until:
        q += " AND s.scheduled_for <= ?"
        params.append(to_iso(until))
    if niche_id:
        q += " AND s.niche_id = ?"
        params.append(niche_id)
    if account_id:
        q += " AND (s.target_account_id = ? OR s.target_account_id IS NULL)"
        params.append(account_id)
    q += " ORDER BY s.scheduled_for ASC LIMIT ?"
    params.append(limit)
    conn = get_connection()
    rows = conn.execute(q, params).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("prepared_payload", None)
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# Per-account posting guards
# ---------------------------------------------------------------------------
def _parse_db_ts(v: Optional[str]) -> Optional[datetime]:
    return from_iso(v)


def count_account_posts_since(account_id: str, since: datetime) -> int:
    conn = get_connection()
    rows = conn.execute("""
        SELECT published_at FROM broadcast_logs
         WHERE account_id = ? AND status = 'PUBLISHED' AND published_at IS NOT NULL
    """, (account_id,)).fetchall()
    conn.close()
    n = 0
    for r in rows:
        ts = _parse_db_ts(r[0])
        if ts and ts >= since:
            n += 1
    return n


def last_post_time(account_id: str) -> Optional[datetime]:
    conn = get_connection()
    rows = conn.execute("""
        SELECT published_at FROM broadcast_logs
         WHERE account_id = ? AND status = 'PUBLISHED' AND published_at IS NOT NULL
    """, (account_id,)).fetchall()
    conn.close()
    times = [t for t in (_parse_db_ts(r[0]) for r in rows) if t]
    return max(times) if times else None


def compute_account_warmup_policy(account: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Automatic Per-Page Warm-Up Ramp & Account Health Gate (Octopus 10+ Page Growth Blueprint):
      - Health 'paused'  -> 0 posts/day (blocked)
      - Health 'warning' -> 2 posts/day, min gap 240 min
      - warmup_mode == 'established' or 'manual' -> uses account daily_quota / min_spacing_minutes
      - warmup_mode == 'auto':
          * Days 0-7   ('stage1_new'):     2 posts/day, min gap 300 min (5h)
          * Days 8-14  ('stage2_warming'): 4 posts/day, min gap 180 min (3h)
          * Days 15-30 ('stage3_growth'):  6 posts/day, min gap 120 min (2h)
          * Days 31+   ('stage4_established'): up to configured daily_quota (max 12/day), min gap 60 min
    """
    now = now or utcnow()
    acc = account or {}
    health = str(acc.get("account_health_status") or "green").strip().lower()
    if health == "paused":
        return {
            "eligible": False,
            "stage": "health_paused",
            "health_status": "paused",
            "daily_cap": 0,
            "min_spacing_minutes": 1440,
            "age_days": 0,
            "reason": "Account health status is PAUSED (check Instagram Settings -> Account Status).",
        }
    if health == "warning":
        return {
            "eligible": True,
            "stage": "health_warning",
            "health_status": "warning",
            "daily_cap": 2,
            "min_spacing_minutes": 240,
            "age_days": 0,
            "reason": "Account health WARNING: throttled to 2/day with 4h spacing.",
        }

    configured_cap = min(MAX_POSTS_PER_ACCOUNT_PER_DAY, max(1, int(acc.get("daily_quota") or MAX_POSTS_PER_ACCOUNT_PER_DAY)))
    configured_gap = max(15, int(acc.get("min_spacing_minutes") or int(MIN_GAP_BETWEEN_POSTS_HOURS * 60)))
    mode = str(acc.get("warmup_mode") or "auto").strip().lower()

    created_raw = acc.get("created_at")
    created_dt = from_iso(str(created_raw)) if created_raw else None
    age_days = max(0, int((now - created_dt).total_seconds() // 86400)) if created_dt else 31

    if mode in ("established", "manual") or created_dt is None:
        return {
            "eligible": True,
            "stage": "stage4_established",
            "health_status": "green",
            "daily_cap": configured_cap,
            "min_spacing_minutes": configured_gap,
            "age_days": age_days,
            "reason": f"Established/manual mode ({configured_cap}/day, {configured_gap}m gap).",
        }

    if age_days <= 7:
        return {
            "eligible": True,
            "stage": "stage1_new",
            "health_status": "green",
            "daily_cap": min(2, configured_cap),
            "min_spacing_minutes": max(300, configured_gap),
            "age_days": age_days,
            "allowed_slots": ["12:40", "18:15"],
            "reason": f"Stage 1 New-Page Warm-Up (day {age_days}/7 -> 2/day, 5h gap).",
        }
    if age_days <= 14:
        return {
            "eligible": True,
            "stage": "stage2_warming",
            "health_status": "green",
            "daily_cap": min(4, configured_cap),
            "min_spacing_minutes": max(180, configured_gap),
            "age_days": age_days,
            "allowed_slots": ["09:55", "13:50", "17:15", "20:15"],
            "reason": f"Stage 2 Warming (day {age_days}/14 -> 4/day, 3h gap).",
        }
    if age_days <= 30:
        return {
            "eligible": True,
            "stage": "stage3_growth",
            "health_status": "green",
            "daily_cap": min(6, configured_cap),
            "min_spacing_minutes": max(120, configured_gap),
            "age_days": age_days,
            "allowed_slots": ["08:45", "11:05", "13:50", "16:10", "18:15", "20:15"],
            "reason": f"Stage 3 Growth (day {age_days}/30 -> 6/day, 2h gap).",
        }
    return {
        "eligible": True,
        "stage": "stage4_established",
        "health_status": "green",
        "daily_cap": configured_cap,
        "min_spacing_minutes": min(configured_gap, 180) if configured_cap >= 8 else configured_gap,
        "age_days": age_days,
        "reason": f"Stage 4 Established (day {age_days} -> {configured_cap}/day).",
    }


def account_guard(account_id: str, now: Optional[datetime] = None, account: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Returns a skip reason if the account must NOT post right now (enforcing warm-up & health gates), else None."""
    now = now or utcnow()
    if account is None:
        try:
            from storage.db import get_account_by_id
            account = get_account_by_id(account_id)
        except Exception:
            account = None
    if account and (account.get("account_health_status") or account.get("warmup_mode")):
        pol = compute_account_warmup_policy(account, now=now)
        if not pol["eligible"]:
            return pol["reason"]
        cap = int(pol["daily_cap"])
        min_gap_min = int(pol["min_spacing_minutes"])
    else:
        cap = MAX_POSTS_PER_ACCOUNT_PER_DAY
        min_gap_min = int(MIN_GAP_BETWEEN_POSTS_HOURS * 60)

    if count_account_posts_since(account_id, now - timedelta(hours=24)) >= cap:
        return f"daily cap reached ({cap}/24h)"
    last = last_post_time(account_id)
    if last and (now - last).total_seconds() < min_gap_min * 60:
        return f"last post {int((now - last).total_seconds() // 60)} min ago (< {min_gap_min}m gap)"
    return None


# ---------------------------------------------------------------------------
# Wave-Staggered Queue (Wave 2: 75-150m staggered | Wave 3: +6h/+24h Winner Multiplication)
# ---------------------------------------------------------------------------
def enqueue_wave_task(
    niche_id: str,
    shortcode: str,
    account_id: str,
    scheduled_for: datetime,
    wave_number: int = 2,
    slot_run_id: Optional[int] = None,
    candidate_id: Optional[int] = None,
    reangle_hook: bool = True,
    payload: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Idempotently enqueues a staggered Wave 2/3 task for (shortcode, account_id)."""
    now_iso = to_iso(utcnow())
    sched_iso = to_iso(scheduled_for)
    payload_str = json.dumps(payload or {})
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT OR IGNORE INTO wave_queue
            (niche_id, slot_run_id, candidate_id, shortcode, account_id, wave_number,
             scheduled_for, reangle_hook, payload_json, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
        """,
        (
            niche_id,
            slot_run_id,
            candidate_id,
            shortcode,
            account_id,
            int(wave_number),
            sched_iso,
            1 if reangle_hook else 0,
            payload_str,
            now_iso,
        ),
    )
    row = cur.execute(
        "SELECT id FROM wave_queue WHERE shortcode = ? AND account_id = ?",
        (shortcode, account_id),
    ).fetchone()
    conn.commit()
    conn.close()
    return int(row[0]) if row else None


def list_due_wave_tasks(now: Optional[datetime] = None, limit: int = 25) -> List[Dict[str, Any]]:
    now_iso = to_iso(now or utcnow())
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM wave_queue
         WHERE status = 'PENDING' AND scheduled_for <= ?
         ORDER BY scheduled_for ASC
         LIMIT ?
        """,
        (now_iso, limit),
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d.get("payload_json") or "{}")
        except Exception:
            d["payload"] = {}
        out.append(d)
    return out


def list_wave_queue(niche_id: Optional[str] = None, status: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
    q = "SELECT * FROM wave_queue WHERE 1=1"
    params: List[Any] = []
    if niche_id:
        q += " AND niche_id = ?"
        params.append(niche_id)
    if status:
        q += " AND status = ?"
        params.append(status)
    q += " ORDER BY scheduled_for ASC LIMIT ?"
    params.append(limit)
    conn = get_connection()
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def mark_wave_task(task_id: int, status: str, error: Optional[str] = None) -> None:
    conn = get_connection()
    conn.execute(
        "UPDATE wave_queue SET status = ?, error = ?, executed_at = ? WHERE id = ?",
        (status, error, to_iso(utcnow()), task_id),
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Meta Graph API +6h Post Insights & Winner Multiplication
# ---------------------------------------------------------------------------
def upsert_post_insight(record: Dict[str, Any]) -> Dict[str, Any]:
    now_iso = to_iso(utcnow())
    reach = max(0, int(record.get("reach") or 0))
    shares = max(0, int(record.get("shares") or 0))
    saved = max(0, int(record.get("saved") or 0))
    likes = max(0, int(record.get("likes") or 0))
    comments = max(0, int(record.get("comments") or 0))
    total_int = max(0, int(record.get("total_interactions") or (shares + saved + likes + comments)))
    sends_rate = round(shares / reach, 5) if reach > 0 else 0.0
    saves_rate = round(saved / reach, 5) if reach > 0 else 0.0
    likes_rate = round(likes / reach, 5) if reach > 0 else 0.0
    # Mosseri weighting: Sends/Reach (3x) + Saves/Reach (2x) + Likes/Reach (1x)
    virality_score = round((sends_rate * 3.0 + saves_rate * 2.0 + likes_rate) * 100.0, 3)
    # Proven Winner rule: >= 1.0% DM sends per reach OR >= 2.0% saves per reach (with >= 200 reach)
    is_winner = 1 if (record.get("is_winner") or (reach >= 200 and (sends_rate >= 0.010 or saves_rate >= 0.020 or virality_score >= 6.5))) else 0

    conn = get_connection()
    conn.execute(
        """
        INSERT INTO growth_post_insights
            (media_id, account_id, niche_id, candidate_id, shortcode, media_type, published_at,
             reach, shares, saved, likes, comments, total_interactions,
             sends_per_reach, saves_per_reach, virality_score, is_winner, winner_multiplied, checked_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?)
        ON CONFLICT(media_id) DO UPDATE SET
            reach = excluded.reach,
            shares = excluded.shares,
            saved = excluded.saved,
            likes = excluded.likes,
            comments = excluded.comments,
            total_interactions = excluded.total_interactions,
            sends_per_reach = excluded.sends_per_reach,
            saves_per_reach = excluded.saves_per_reach,
            virality_score = excluded.virality_score,
            is_winner = CASE WHEN excluded.is_winner > growth_post_insights.is_winner THEN excluded.is_winner ELSE growth_post_insights.is_winner END,
            checked_at = excluded.checked_at
        """,
        (
            str(record["media_id"]),
            str(record.get("account_id") or ""),
            str(record.get("niche_id") or ""),
            record.get("candidate_id"),
            str(record.get("shortcode") or ""),
            str(record.get("media_type") or "REEL"),
            record.get("published_at") or now_iso,
            reach,
            shares,
            saved,
            likes,
            comments,
            total_int,
            sends_rate,
            saves_rate,
            virality_score,
            is_winner,
            int(record.get("winner_multiplied") or 0),
            now_iso,
        ),
    )
    row = conn.execute("SELECT * FROM growth_post_insights WHERE media_id = ?", (str(record["media_id"]),)).fetchone()
    conn.commit()
    conn.close()
    return dict(row) if row else {}


def list_post_insights(niche_id: Optional[str] = None, winners_only: bool = False, limit: int = 50) -> List[Dict[str, Any]]:
    q = "SELECT * FROM growth_post_insights WHERE 1=1"
    params: List[Any] = []
    if niche_id:
        q += " AND niche_id = ?"
        params.append(niche_id)
    if winners_only:
        q += " AND is_winner = 1"
    q += " ORDER BY virality_score DESC, checked_at DESC LIMIT ?"
    params.append(limit)
    conn = get_connection()
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def mark_insight_winner_multiplied(media_id: str) -> None:
    conn = get_connection()
    conn.execute("UPDATE growth_post_insights SET winner_multiplied = 1 WHERE media_id = ?", (str(media_id),))
    conn.commit()
    conn.close()
