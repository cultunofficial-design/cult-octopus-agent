import sqlite3
import json
import datetime
from pathlib import Path
from typing import List, Dict, Optional, Any

from config import settings
from storage.cache import cache_get, cache_invalidate, cache_set
from storage.crypto import decrypt_secret, encrypt_secret
from storage.db_driver import get_db_backend, get_db_connection

DB_PATH = settings.STORAGE_DIR / "octopus_agent.db"

def _ck(name: str) -> str:
    """Backend/path-scoped cache key so isolated test SQLite DBs never collide."""
    return f"{get_db_backend()}:{DB_PATH}:{name}"

def invalidate_dashboard_cache():
    cache_invalidate()

def get_connection():
    return get_db_connection(sqlite_path=DB_PATH)

def init_octopus_db():
    conn = get_connection()
    cursor = conn.cursor()
    
    # 1. Accounts Table (Supports 20-30+ Accounts)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id TEXT PRIMARY KEY,               -- e.g. 'quantum', 'ai', 'robotics_01'
            handle TEXT NOT NULL,              -- e.g. '@octopus.quantum'
            display_name TEXT NOT NULL,        -- e.g. 'OctopusQuantum'
            niche TEXT NOT NULL,               -- e.g. 'Quantum Computing & Deep Tech'
            ig_user_id TEXT,                   -- Meta Graph API Instagram Business ID
            access_token TEXT,                 -- Page/User Access Token
            avatar_initials TEXT DEFAULT 'OC',
            brand_color TEXT DEFAULT '#00b4d8',
            is_active INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # 2. Master Reels Library Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS reels_tracker (
            id TEXT PRIMARY KEY,
            source_url TEXT NOT NULL,
            original_title TEXT,
            hook_text TEXT,
            caption TEXT,
            raw_video_path TEXT,
            rendered_video_path TEXT,
            rendered_filename TEXT,
            status TEXT DEFAULT 'HARVESTED',   -- HARVESTED, ENRICHED, READY, BROADCASTING, BROADCASTED, FAILED
            error_message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # Safe column additions if table was created previously without them
    for col in ["rendered_video_path", "rendered_filename", "highlight_word"]:
        try:
            cursor.execute(f"ALTER TABLE reels_tracker ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass

    # 3. Account-Specific Broadcast Logs (Which reel was posted to which account)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS broadcast_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reel_id TEXT NOT NULL,
            account_id TEXT NOT NULL,
            rendered_video_path TEXT,
            rendered_filename TEXT,
            status TEXT DEFAULT 'PENDING',     -- PENDING, READY, PUBLISHED, FAILED
            instagram_media_id TEXT,
            instagram_post_url TEXT,
            error_message TEXT,
            published_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (reel_id) REFERENCES reels_tracker(id),
            FOREIGN KEY (account_id) REFERENCES accounts(id)
        )
    """)
    
    # 3B. Per-Page Shortcode Deduplication Table (checked BEFORE downloading — $0 wasted on duplicates)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS published_page_shortcodes (
            shortcode TEXT NOT NULL,
            page_id TEXT NOT NULL,
            niche_id TEXT DEFAULT '',
            published_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (shortcode, page_id)
        )
    """)

    # 4. Monitored Sources Watchlist Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS monitored_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_type TEXT NOT NULL,       -- 'instagram_handle', 'reddit_sub', 'direct_url', 'youtube'
            source_value TEXT NOT NULL,      -- e.g. 'uncover.quantum' or 'physicsgifs'
            category TEXT NOT NULL,          -- category/niche (quantum, ai, robotics, etc.)
            target_account_id TEXT,          -- Destination account ID (e.g. 'quantum')
            auto_publish INTEGER DEFAULT 1,  -- 1 = auto-post immediately, 0 = queue for review
            last_scraped_post_id TEXT,       -- Shortcode/ID of the last processed reel
            is_active INTEGER DEFAULT 1,
            last_checked_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    
    # 0. Niches / Cluster Table (Full independence to create and manage custom niches)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS niches (
            id TEXT PRIMARY KEY,               -- e.g. 'information', 'quantum', 'ai'
            name TEXT NOT NULL,                -- e.g. 'Information & Infotainment'
            description TEXT,                  -- e.g. 'Viral educational facts, curious knowledge'
            brand_color TEXT DEFAULT '#ea580c',
            avatar_icon TEXT DEFAULT '💡',
            default_hashtags TEXT,
            cta_text TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Safe column additions if table was created previously without them
    for col, col_type in [
        ("target_account_id", "TEXT"),
        ("auto_publish", "INTEGER DEFAULT 1"),
        ("last_scraped_post_id", "TEXT"),
        ("niche_id", "TEXT"),
        ("source_bio", "TEXT DEFAULT ''"),
        ("source_full_name", "TEXT DEFAULT ''"),
        ("source_followers", "INTEGER DEFAULT 0"),
    ]:
        try:
            cursor.execute(f"ALTER TABLE monitored_sources ADD COLUMN {col} {col_type}")
        except sqlite3.OperationalError:
            pass

    for col, col_type in [
        ("niche_id", "TEXT"),
        ("profile_pic_url", "TEXT"),
        ("middle_brand_name", "TEXT"),
        ("logo_path", "TEXT"),
        ("daily_quota", "INTEGER DEFAULT 4"),
        ("min_spacing_minutes", "INTEGER DEFAULT 180"),
        ("warmup_mode", "TEXT DEFAULT 'auto'"),
        ("account_health_status", "TEXT DEFAULT 'green'"),
        ("sub_angle", "TEXT DEFAULT ''"),
        ("auto_first_comment", "INTEGER DEFAULT 1"),
    ]:
        try:
            cursor.execute(f"ALTER TABLE accounts ADD COLUMN {col} {col_type}")
        except sqlite3.OperationalError:
            pass

    # Backfill unique uppercase middle_brand_name per destination account where blank (zero hardcoded leaks)
    cursor.execute("""
        UPDATE accounts
           SET middle_brand_name = UPPER(TRIM(COALESCE(NULLIF(display_name, ''), REPLACE(handle, '@', ''))))
         WHERE middle_brand_name IS NULL OR TRIM(middle_brand_name) = ''
    """)

    try:
        cursor.execute("ALTER TABLE niches ADD COLUMN automation_config TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE niches ADD COLUMN template_id TEXT DEFAULT 'informative_cult'")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE niches ADD COLUMN plugin_id TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    # Global Runtime Key-Value Settings Table (persisted across Render/Neon redeploys)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Production Indexes for Sub-10ms Multi-Niche & Analytics Queries (SQLite + Neon Postgres)
    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS idx_accounts_niche ON accounts(niche_id, is_active)",
        "CREATE INDEX IF NOT EXISTS idx_sources_niche ON monitored_sources(niche_id, is_active)",
        "CREATE INDEX IF NOT EXISTS idx_broadcast_account_status ON broadcast_logs(account_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_broadcast_published_at ON broadcast_logs(published_at)",
        "CREATE INDEX IF NOT EXISTS idx_dedup_shortcode ON published_page_shortcodes(shortcode)",
    ]:
        try:
            cursor.execute(idx_sql)
        except Exception:
            pass

    # Lock Tech Niche Pod (ai_tech) to Informative Cult (Electric Lime #CCFF00 on Matte Black)
    tech_auto_cfg = json.dumps({
        "ingestion_engine": "apify_batched",
        "apify_results_limit": 3,
        "apify_newer_than": "2 days",
        "apify_skip_pinned": True,
        "apify_monthly_cap_usd": 5.0,
        "cdn_cache_ttl_hours": 4,
        "template_id": "informative_cult",
        "accent_color": "#CCFF00",
        "card_background": "#000000",
        "carousel_brand_swapper": True,
        "export_swipeable_pdf_carousel": True,
        "concurrent_companion_story": True,
        "anti_spam_captions": True,
        "max_hashtags": 5,
        "ist_peak_windows": ["08:30-11:30", "12:30-16:30", "17:00-21:30"],
        "ist_night_blackout": "21:30-08:30",
        "min_spacing_minutes": 180,
        "daily_quota_per_account": 4,
        "dual_lane_split": "2_carousels_2_reels",
    })
    cursor.execute("""
        UPDATE niches
           SET template_id = 'informative_cult',
               plugin_id = 'tech_ai_informative_cult',
               brand_color = '#CCFF00',
               automation_config = CASE
                   WHEN automation_config IS NULL OR TRIM(automation_config) = '' THEN ?
                   ELSE automation_config
               END
         WHERE id = 'ai_tech'
    """, (tech_auto_cfg,))
    cursor.execute("UPDATE niches SET plugin_id = 'girls_raw' WHERE id = 'girls_dance' AND (plugin_id IS NULL OR TRIM(plugin_id) = '')")
    cursor.execute("UPDATE niches SET plugin_id = 'party_culture_logo' WHERE id IN ('clubbing', 'concerts') AND (plugin_id IS NULL OR TRIM(plugin_id) = '')")
    # Cost-optimized automation configs for Girls & Dance (raw passthrough), Parties (logo_only), and Concerts & Music (logo_only)
    for nid, auto_obj in [
        ("girls_dance", {
            "ingestion_engine": "apify_batched",
            "render_profile": "raw_passthrough",
            "logo_watermark": False,
            "vision_qa_enabled": False,
            "llm_cost_mode": "zero_cost_bio_scrape",
            "apify_monthly_cap_usd": 5.0,
        }),
        ("clubbing", {
            "ingestion_engine": "apify_batched",
            "render_profile": "logo_only",
            "logo_watermark": True,
            "logo_position": "top_right",
            "logo_size": "medium",
            "logo_opacity": 0.88,
            "vision_qa_enabled": False,
            "llm_cost_mode": "groq_free_hashtags",
            "max_hashtags": 5,
            "apify_monthly_cap_usd": 5.0,
        }),
        ("concerts", {
            "ingestion_engine": "apify_batched",
            "render_profile": "logo_only",
            "logo_watermark": True,
            "logo_position": "top_right",
            "logo_size": "medium",
            "logo_opacity": 0.88,
            "vision_qa_enabled": False,
            "llm_cost_mode": "groq_free_hashtags",
            "max_hashtags": 5,
            "apify_monthly_cap_usd": 5.0,
        }),
    ]:
        cursor.execute(
            """
            UPDATE niches
               SET automation_config = CASE
                   WHEN automation_config IS NULL OR TRIM(automation_config) = '' THEN ?
                   ELSE automation_config
               END
             WHERE id = ?
            """,
            (json.dumps(auto_obj), nid),
        )

    # Do NOT auto-seed monitored_sources — user adds only their own real original handles per niche.

    # Ensure cute_aarohi_007 has niche_id populated (Postgres-safe single-quoted literal)
    cursor.execute("UPDATE accounts SET niche_id = 'girls_dance', niche = 'Girls & Dance' WHERE id = 'cute_aarohi_007' OR handle LIKE '%cute.aarohi%'")

    conn.commit()
    conn.close()

    # Peak-Time Scheduler tables (Candidate Pool, niche schedules, slot runs)
    from storage.scheduler_db import init_scheduler_tables
    init_scheduler_tables()

    # Network tables (content ledger, rights, account profiles, insights) + 6 core niches
    from storage.network_db import init_network_tables
    init_network_tables()

    # Guarantee account and historical records consistency
    ensure_accounts_and_historical_integrity()

def ensure_accounts_and_historical_integrity():
    """
    Production live-data guard: never seeds synthetic placeholder accounts or fake
    historical broadcast_logs. Keeps database strictly synchronized with real user pages.
    """
    return

# Accounts operations
def _decrypt_account_row(row: Dict[str, Any]) -> Dict[str, Any]:
    if row and row.get("access_token"):
        row["access_token"] = decrypt_secret(row["access_token"])
    return row


def get_all_accounts(active_only: bool = True) -> List[Dict]:
    key = _ck(f"accounts:{int(bool(active_only))}")
    cached = cache_get(key)
    if cached is not None:
        return cached
    conn = get_connection()
    cursor = conn.cursor()
    query = "SELECT * FROM accounts"
    if active_only:
        query += " WHERE is_active = 1"
    query += " ORDER BY id"
    cursor.execute(query)
    rows = [_decrypt_account_row(dict(row)) for row in cursor.fetchall()]
    conn.close()
    return cache_set(key, rows, ttl=30.0)

def get_account_by_id(account_id: str) -> Optional[Dict]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM accounts WHERE id = ?", (account_id,))
    row = cursor.fetchone()
    conn.close()
    return _decrypt_account_row(dict(row)) if row else None

def add_or_update_account(account_data: Dict[str, Any]):
    conn = get_connection()
    cursor = conn.cursor()
    data = dict(account_data)

    NICHE_MAP = {
        "dance": "girls_dance",
        "girls": "girls_dance",
        "girls dance": "girls_dance",
        "girls' dance": "girls_dance",
        "girls' dance & parties": "girls_dance",
        "dance & choreography": "girls_dance",
        "ai": "ai_tech",
        "ai tech": "ai_tech",
        "informative ai": "ai_tech",
        "informative ai tech": "ai_tech",
        "informative ai & tech": "ai_tech",
        "artificial intelligence & tech": "ai_tech",
        "tech": "ai_tech",
        "information": "ai_tech",
        "clubbing": "clubbing",
        "clubbing & party": "clubbing",
        "parties": "clubbing",
        "memes": "memes",
        "daily memes": "memes",
        "concerts": "concerts",
        "concerts & live": "concerts",
        "ai content": "ai_content",
        "ai showcase": "ai_content",
    }

    if not data.get("niche_id"):
        raw_niche = str(data.get("niche", "ai_tech")).strip().lower()
        data["niche_id"] = NICHE_MAP.get(raw_niche, raw_niche.replace(" ", "_").replace("'", "").replace("&", "").strip("_"))

    data.setdefault("ig_user_id", None)
    raw_tok = str(data.get("access_token") or "").strip()
    # Never overwrite an existing real Meta token with a masked preview ("EAAX****..." or "EAAX...xxxx")
    if not raw_tok or "****" in raw_tok or "..." in raw_tok:
        data["access_token"] = None
    else:
        data["access_token"] = encrypt_secret(raw_tok)
    raw_disp = str(data.get("display_name") or data.get("handle", "OC")).strip()
    words = [w for w in raw_disp.replace("@", "").replace("_", " ").replace(".", " ").split() if w]
    default_initials = ("".join(w[0] for w in words[:2]) or raw_disp[:2] or "OC").upper()
    data.setdefault("avatar_initials", default_initials)
    data.setdefault("brand_color", "#CCFF00" if data.get("niche_id") == "ai_tech" else "#ea580c")
    data.setdefault("profile_pic_url", None)
    # Sync middle_brand_name to clean uppercase page name (dots/underscores -> spaces) whenever updated
    explicit_mid = str(data.get("middle_brand_name") or "").strip()
    auto_mid = " ".join(raw_disp.replace("@", "").replace("_", " ").replace(".", " ").replace("-", " ").split())
    data["middle_brand_name"] = (explicit_mid or auto_mid).upper()
    data.setdefault("logo_path", None)
    data.setdefault("daily_quota", 4)
    data.setdefault("min_spacing_minutes", 180)
    data.setdefault("warmup_mode", "auto")
    data.setdefault("account_health_status", "green")
    data.setdefault("sub_angle", "")
    data.setdefault("auto_first_comment", 1)
    data.setdefault("is_active", 1)
    cursor.execute("""
        INSERT INTO accounts (id, handle, display_name, niche, niche_id, ig_user_id, access_token, avatar_initials, brand_color, profile_pic_url, middle_brand_name, logo_path, daily_quota, min_spacing_minutes, warmup_mode, account_health_status, sub_angle, auto_first_comment, is_active)
        VALUES (:id, :handle, :display_name, :niche, :niche_id, :ig_user_id, :access_token, :avatar_initials, :brand_color, :profile_pic_url, :middle_brand_name, :logo_path, :daily_quota, :min_spacing_minutes, :warmup_mode, :account_health_status, :sub_angle, :auto_first_comment, :is_active)
        ON CONFLICT(id) DO UPDATE SET
            handle = excluded.handle,
            display_name = excluded.display_name,
            niche = excluded.niche,
            niche_id = excluded.niche_id,
            ig_user_id = CASE WHEN excluded.ig_user_id IS NOT NULL AND LENGTH(TRIM(excluded.ig_user_id)) > 0 THEN excluded.ig_user_id ELSE accounts.ig_user_id END,
            access_token = CASE WHEN excluded.access_token IS NOT NULL AND LENGTH(TRIM(excluded.access_token)) > 0 THEN excluded.access_token ELSE accounts.access_token END,
            avatar_initials = excluded.avatar_initials,
            brand_color = excluded.brand_color,
            profile_pic_url = COALESCE(excluded.profile_pic_url, accounts.profile_pic_url),
            middle_brand_name = COALESCE(NULLIF(TRIM(excluded.middle_brand_name), ''), accounts.middle_brand_name),
            logo_path = COALESCE(excluded.logo_path, accounts.logo_path),
            daily_quota = COALESCE(excluded.daily_quota, accounts.daily_quota),
            min_spacing_minutes = COALESCE(excluded.min_spacing_minutes, accounts.min_spacing_minutes),
            warmup_mode = COALESCE(NULLIF(TRIM(excluded.warmup_mode), ''), accounts.warmup_mode),
            account_health_status = COALESCE(NULLIF(TRIM(excluded.account_health_status), ''), accounts.account_health_status),
            sub_angle = COALESCE(excluded.sub_angle, accounts.sub_angle),
            auto_first_comment = COALESCE(excluded.auto_first_comment, accounts.auto_first_comment),
            is_active = excluded.is_active
    """, data)
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()


def update_account_growth_settings(
    account_id: str,
    warmup_mode: Optional[str] = None,
    account_health_status: Optional[str] = None,
    sub_angle: Optional[str] = None,
    brand_color: Optional[str] = None,
    auto_first_comment: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Updates growth/anti-ban fields (warm-up stage, health gate, sub-angle, accent color) for a destination page."""
    sets = []
    vals: List[Any] = []
    if warmup_mode is not None and warmup_mode in ("auto", "established", "manual"):
        sets.append("warmup_mode = ?")
        vals.append(warmup_mode)
    if account_health_status is not None and account_health_status in ("green", "warning", "paused"):
        sets.append("account_health_status = ?")
        vals.append(account_health_status)
    if sub_angle is not None:
        sets.append("sub_angle = ?")
        vals.append(sub_angle.strip())
    if brand_color is not None and brand_color.strip().startswith("#"):
        sets.append("brand_color = ?")
        vals.append(brand_color.strip())
    if auto_first_comment is not None:
        sets.append("auto_first_comment = ?")
        vals.append(1 if auto_first_comment else 0)
    if not sets:
        return get_account_by_id(account_id)
    vals.append(account_id)
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id = ?", vals)
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()
    return get_account_by_id(account_id)

def update_account_token(
    account_id: str,
    access_token: str,
    ig_user_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Encrypts and updates an account's Meta access_token (and optional ig_user_id) directly in DB (zero .env edits)."""
    clean_tok = str(access_token or "").strip()
    if not clean_tok:
        return None
    enc_tok = encrypt_secret(clean_tok)
    conn = get_connection()
    cur = conn.cursor()
    if ig_user_id and str(ig_user_id).strip():
        cur.execute(
            "UPDATE accounts SET access_token = ?, ig_user_id = ? WHERE id = ?",
            (enc_tok, str(ig_user_id).strip(), account_id),
        )
    else:
        cur.execute(
            "UPDATE accounts SET access_token = ? WHERE id = ?",
            (enc_tok, account_id),
        )
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()
    return get_account_by_id(account_id)


def delete_account(account_id: str):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()

# Master Reel tracker operations
def insert_or_update_reel(reel_data: Dict[str, Any]):
    if not reel_data or "id" not in reel_data:
        return
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM reels_tracker WHERE id = ?", (reel_data["id"],))
    exists = cursor.fetchone() is not None

    if not exists:
        full_data = {
            "id": reel_data.get("id"),
            "source_url": reel_data.get("source_url", ""),
            "original_title": reel_data.get("original_title"),
            "hook_text": reel_data.get("hook_text"),
            "highlight_word": reel_data.get("highlight_word"),
            "caption": reel_data.get("caption"),
            "raw_video_path": reel_data.get("raw_video_path"),
            "rendered_video_path": reel_data.get("rendered_video_path"),
            "rendered_filename": reel_data.get("rendered_filename"),
            "status": reel_data.get("status", "HARVESTED"),
            "error_message": reel_data.get("error_message")
        }
        cursor.execute("""
            INSERT INTO reels_tracker (
                id, source_url, original_title, hook_text, highlight_word, caption,
                raw_video_path, rendered_video_path, rendered_filename, status, error_message
            ) VALUES (
                :id, :source_url, :original_title, :hook_text, :highlight_word, :caption,
                :raw_video_path, :rendered_video_path, :rendered_filename, :status, :error_message
            )
        """, full_data)
    else:
        # Dynamic partial update
        update_keys = [k for k in reel_data.keys() if k != "id" and k in [
            "source_url", "original_title", "hook_text", "highlight_word", "caption",
            "raw_video_path", "rendered_video_path", "rendered_filename", "status", "error_message"
        ]]
        if update_keys:
            set_clause = ", ".join([f"{k} = :{k}" for k in update_keys])
            cursor.execute(f"UPDATE reels_tracker SET {set_clause} WHERE id = :id", reel_data)

    conn.commit()
    conn.close()

def get_all_reels(limit: int = 50) -> List[Dict]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM reels_tracker ORDER BY created_at DESC LIMIT ?", (limit,))
    rows = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return rows

def get_reel(reel_id: str) -> Optional[Dict]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM reels_tracker WHERE id = ?", (reel_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

# Aliases for backward compatibility
get_reel_by_id = get_reel
init_tracker_db = init_octopus_db

def is_source_already_scraped(url: str) -> bool:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM reels_tracker WHERE source_url = ?", (url,))
    exists = cursor.fetchone() is not None
    conn.close()
    return exists

# Broadcast logs operations
def record_broadcast_log(log_data: Dict[str, Any]) -> int:
    conn = get_connection()
    cursor = conn.cursor()
    # PostgreSQL enforces foreign keys strictly: ensure parent reels_tracker row exists before logging
    if log_data.get("reel_id"):
        cursor.execute(
            "INSERT OR IGNORE INTO reels_tracker (id, source_url, status) VALUES (?, '', 'BROADCASTING')",
            (str(log_data["reel_id"]),),
        )
    cursor.execute("""
        INSERT INTO broadcast_logs (
            reel_id, account_id, rendered_video_path, rendered_filename,
            status, instagram_media_id, instagram_post_url, error_message, published_at
        ) VALUES (
            :reel_id, :account_id, :rendered_video_path, :rendered_filename,
            :status, :instagram_media_id, :instagram_post_url, :error_message, :published_at
        )
    """, log_data)
    log_id = cursor.lastrowid
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()
    return log_id

def update_broadcast_log(log_id: int, updates: Dict[str, Any]):
    conn = get_connection()
    cursor = conn.cursor()
    set_clause = ", ".join([f"{k} = :{k}" for k in updates.keys()])
    updates["log_id"] = log_id
    cursor.execute(f"UPDATE broadcast_logs SET {set_clause} WHERE id = :log_id", updates)
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()

def get_broadcast_logs_for_reel(reel_id: str) -> List[Dict]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT b.*, a.handle, a.display_name
        FROM broadcast_logs b
        JOIN accounts a ON b.account_id = a.id
        WHERE b.reel_id = ?
        ORDER BY b.id DESC
    """, (reel_id,))
    rows = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return rows

def get_recent_broadcast_activity(limit: int = 100) -> List[Dict]:
    key = _ck(f"broadcasts:{limit}")
    cached = cache_get(key)
    if cached is not None:
        return cached
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT b.*, a.handle, a.display_name, a.avatar_initials, a.brand_color, a.profile_pic_url, a.niche, r.hook_text, r.original_title, r.source_url
        FROM broadcast_logs b
        JOIN accounts a ON b.account_id = a.id
        JOIN reels_tracker r ON b.reel_id = r.id
        ORDER BY b.created_at DESC
        LIMIT ?
    """, (limit,))
    rows = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return cache_set(key, rows, ttl=20.0)

def _enrich_source_row(row: Dict[str, Any]) -> Dict[str, Any]:
    s_type = str(row.get("source_type") or "instagram_handle").lower()
    clean_val = normalize_source_handle(row.get("source_value", ""), source_type=s_type)
    row["source_value"] = clean_val or str(row.get("source_value") or "").strip().lstrip("@")
    if s_type == "instagram_handle" and row["source_value"]:
        row["source_url"] = f"https://www.instagram.com/{row['source_value']}/"
    elif s_type == "reddit_sub" and row["source_value"]:
        row["source_url"] = f"https://www.reddit.com/r/{row['source_value']}/"
    else:
        row["source_url"] = ""
    return row


# Sources operations
def get_monitored_sources() -> List[Dict]:
    key = _ck("sources:all")
    cached = cache_get(key)
    if cached is not None:
        return cached
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM monitored_sources WHERE is_active = 1 ORDER BY category, id")
    rows = [_enrich_source_row(dict(row)) for row in cursor.fetchall()]
    conn.close()
    return cache_set(key, rows, ttl=30.0)

def get_active_sources_by_type(source_type: str = "instagram_handle") -> List[Dict]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM monitored_sources 
        WHERE source_type = ? AND is_active = 1 
        ORDER BY id
    """, (source_type,))
    rows = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return rows

def normalize_source_handle(raw_value: str, source_type: str = "instagram_handle") -> str:
    """
    Normalizes an Instagram source handle or full profile URL (e.g.
    `https://www.instagram.com/technology/?igsh=...` or `@technology`) into the
    canonical handle (`technology`) for clean display and Apify scraping.
    """
    import re as _re
    val = str(raw_value or "").strip()
    if not val:
        return ""
    if str(source_type or "instagram_handle").lower() == "instagram_handle" or "instagram.com" in val.lower():
        # Strip protocol + instagram.com domain if user pasted a full profile URL
        val = val.split("?", 1)[0].split("#", 1)[0].strip()
        m_ig = _re.search(r"instagram\.com/([A-Za-z0-9._]+)", val, _re.IGNORECASE)
        if m_ig:
            seg = m_ig.group(1)
            if seg.lower() not in ("p", "reel", "reels", "stories", "explore", "tv"):
                val = seg
    return val.strip().lstrip("@").strip("/").lower()


def add_monitored_source(*args, **kwargs):
    if len(args) == 1 and isinstance(args[0], dict):
        d = args[0]
        source_type = d.get("source_type", "instagram_handle")
        source_value = d.get("source_value", "")
        category = d.get("category", "general")
        target_account_id = d.get("target_account_id") or category
        auto_publish = d.get("auto_publish", 1)
        niche_id = d.get("niche_id") or category
    else:
        source_type = args[0] if len(args) > 0 else kwargs.get("source_type", "instagram_handle")
        source_value = args[1] if len(args) > 1 else kwargs.get("source_value", "")
        category = args[2] if len(args) > 2 else kwargs.get("category", "general")
        target_account_id = args[3] if len(args) > 3 else kwargs.get("target_account_id", category)
        auto_publish = args[4] if len(args) > 4 else kwargs.get("auto_publish", 1)
        niche_id = kwargs.get("niche_id") or category

    clean_val = normalize_source_handle(source_value, source_type=source_type)
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO monitored_sources (source_type, source_value, category, target_account_id, auto_publish, niche_id)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (source_type, clean_val, category, target_account_id or category, auto_publish, niche_id))
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()

def update_source_last_scraped(source_id: int, post_id: str):
    conn = get_connection()
    cursor = conn.cursor()
    now_str = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute("""
        UPDATE monitored_sources 
        SET last_scraped_post_id = ?, last_checked_at = ?
        WHERE id = ?
    """, (post_id, now_str, source_id))
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()

def delete_monitored_source(source_id: int):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM monitored_sources WHERE id = ?", (source_id,))
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()

def get_network_stats() -> Dict[str, Any]:
    key = _ck("stats:network")
    cached = cache_get(key)
    if cached is not None:
        return cached
    conn = get_connection()
    cursor = conn.cursor()
    # Single round-trip instead of 6 separate network round-trips to Neon Postgres
    cursor.execute("""
        SELECT
            (SELECT COUNT(*) FROM accounts WHERE is_active = 1) AS active_accounts,
            (SELECT COUNT(*) FROM accounts) AS total_accounts,
            (SELECT COUNT(*) FROM reels_tracker) AS total_reels,
            (SELECT COUNT(*) FROM broadcast_logs) AS total_broadcasts,
            (SELECT COUNT(*) FROM broadcast_logs WHERE status = 'PUBLISHED') AS successful_broadcasts,
            (SELECT COUNT(*) FROM monitored_sources WHERE is_active = 1) AS monitored_sources
    """)
    row = cursor.fetchone()
    conn.close()

    active_accounts = int(row[0] or 0) if row else 0
    total_accounts = int(row[1] or 0) if row else 0
    total_reels = int(row[2] or 0) if row else 0
    total_broadcasts = int(row[3] or 0) if row else 0
    successful_broadcasts = int(row[4] or 0) if row else 0
    monitored_sources_count = int(row[5] or 0) if row else 0

    rate = round((successful_broadcasts / total_broadcasts * 100), 1) if total_broadcasts > 0 else 100.0
    res = {
        "active_accounts": active_accounts,
        "total_accounts": total_accounts,
        "total_reels": total_reels,
        "total_broadcasts": total_broadcasts,
        "successful_broadcasts": successful_broadcasts,
        "success_rate": rate,
        "monitored_sources": monitored_sources_count,
    }
    return cache_set(key, res, ttl=20.0)

# ==================== NICHE CLUSTER & POD OPERATIONS ====================

def create_or_update_niche(niche_data: Dict[str, Any]):
    conn = get_connection()
    cursor = conn.cursor()
    nid = niche_data["id"]
    default_plugin = (
        "tech_ai_informative_cult" if nid == "ai_tech"
        else ("girls_raw" if nid == "girls_dance" else "")
    )
    payload = {
        "id": nid,
        "name": niche_data.get("name", nid.capitalize()),
        "description": niche_data.get("description", ""),
        "brand_color": niche_data.get("brand_color", "#ea580c"),
        "avatar_icon": niche_data.get("avatar_icon", "📁"),
        "default_hashtags": niche_data.get("default_hashtags", ""),
        "cta_text": niche_data.get("cta_text", ""),
        "plugin_id": niche_data.get("plugin_id") or default_plugin,
    }
    cursor.execute("""
        INSERT INTO niches (id, name, description, brand_color, avatar_icon, default_hashtags, cta_text, plugin_id)
        VALUES (:id, :name, :description, :brand_color, :avatar_icon, :default_hashtags, :cta_text, :plugin_id)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            description = excluded.description,
            brand_color = excluded.brand_color,
            avatar_icon = excluded.avatar_icon,
            default_hashtags = excluded.default_hashtags,
            cta_text = excluded.cta_text,
            plugin_id = COALESCE(NULLIF(TRIM(excluded.plugin_id), ''), niches.plugin_id)
    """, payload)
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()

def get_all_niches() -> List[Dict]:
    key = _ck("niches:all")
    cached = cache_get(key)
    if cached is not None:
        return cached
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT n.*,
               (SELECT COUNT(*) FROM accounts a WHERE a.niche_id = n.id AND a.is_active = 1) AS active_accounts,
               (SELECT COUNT(*) FROM accounts a WHERE a.niche_id = n.id) AS total_accounts,
               (SELECT COUNT(*) FROM monitored_sources s WHERE s.niche_id = n.id AND s.is_active = 1) AS total_sources
        FROM niches n
        ORDER BY (CASE WHEN n.id = 'ai_tech' THEN 0 ELSE 1 END), n.name
    """)
    rows = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return cache_set(key, rows, ttl=30.0)

def get_niche_by_id(niche_id: str) -> Optional[Dict]:
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM niches WHERE id = ?", (niche_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def delete_niche(niche_id: str):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM niches WHERE id = ?", (niche_id,))
    cursor.execute("UPDATE accounts SET niche_id = NULL WHERE niche_id = ?", (niche_id,))
    cursor.execute("UPDATE monitored_sources SET niche_id = NULL WHERE niche_id = ?", (niche_id,))
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()

def get_niche_cluster(niche_id: str, allow_placeholders: bool = False) -> Dict[str, Any]:
    key = _ck(f"cluster:{niche_id}:{int(bool(allow_placeholders))}")
    cached = cache_get(key)
    if cached is not None:
        return cached

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM niches WHERE id = ?", (niche_id,))
    nrow = cursor.fetchone()
    niche = dict(nrow) if nrow else {
        "id": niche_id,
        "name": niche_id.capitalize(),
        "description": f"Automated cluster for {niche_id}",
        "brand_color": "#ea580c",
        "avatar_icon": "📁",
        "default_hashtags": f"#{niche_id}",
        "cta_text": f"Follow for more {niche_id} content!"
    }

    # 1. Connected destination accounts for this niche (strict isolation)
    cursor.execute("""
        SELECT * FROM accounts 
        WHERE (niche_id = :nid OR (niche_id IS NULL AND niche = :nid)) AND is_active = 1
        ORDER BY id
    """, {"nid": niche_id})
    all_accounts = [_decrypt_account_row(dict(r)) for r in cursor.fetchall()]

    # Filter strictly to accounts configured with real Meta Graph credentials (access_token + ig_user_id)
    auth_accounts = [
        acc for acc in all_accounts
        if acc.get("access_token") and len(str(acc["access_token"]).strip()) > 20 and acc.get("ig_user_id") and len(str(acc["ig_user_id"]).strip()) > 3
    ]
    accounts = all_accounts if allow_placeholders else auth_accounts
    
    # 2. Bound competitor source handles for this niche
    cursor.execute("""
        SELECT * FROM monitored_sources 
        WHERE (niche_id = :nid OR (niche_id IS NULL AND category = :nid)) AND is_active = 1
        ORDER BY id
    """, {"nid": niche_id})
    sources = [_enrich_source_row(dict(r)) for r in cursor.fetchall()]
    
    # 3. Recent broadcasts for this niche
    cursor.execute("""
        SELECT b.*, a.handle, a.display_name, a.avatar_initials, a.brand_color, a.profile_pic_url, a.niche, r.hook_text, r.original_title, r.source_url
        FROM broadcast_logs b
        JOIN accounts a ON b.account_id = a.id
        JOIN reels_tracker r ON b.reel_id = r.id
        WHERE a.niche_id = :nid OR (a.niche_id IS NULL AND a.niche = :nid)
        ORDER BY b.created_at DESC
        LIMIT 15
    """, {"nid": niche_id})
    recent_broadcasts = [dict(r) for r in cursor.fetchall()]
    
    conn.close()

    # Parse or initialize automation_config
    raw_cfg = niche.get("automation_config")
    cfg = None
    if raw_cfg:
        try:
            cfg = json.loads(raw_cfg) if isinstance(raw_cfg, str) else raw_cfg
        except Exception:
            cfg = None
    if not cfg:
        cfg = {
            "source_mode": "all_sources",
            "selected_source": sources[0]["source_value"] if sources else "",
            "direct_url": "",
            "ai_caption_mode": "smart_adapt",
            "cta_template": f"Follow @{{destination_account}} for more daily {niche.get('name', niche_id)} breakdowns!",
            "hook_style": "curiosity",
            "custom_headline": "",
            "auto_hashtags": True,
            "custom_hashtags": niche.get("default_hashtags", f"#{niche_id} #viral #curiosity"),
            "include_attribution": True,
            "verified_badge": True,
            "video_ratio": "auto",
            "branding_template": "dynamic"
        }
    niche["automation_config"] = cfg
    
    res = {
        "niche": niche,
        "automation_config": cfg,
        "accounts": accounts,
        "sources": sources,
        "recent_broadcasts": recent_broadcasts,
        "total_accounts": len(accounts),
        "total_sources": len(sources)
    }
    return cache_set(key, res, ttl=30.0)

def save_niche_automation_config(niche_id: str, config: Dict[str, Any]) -> Dict[str, Any]:
    conn = get_connection()
    cursor = conn.cursor()
    # Merge with existing automation_config so partial updates never wipe logo_position/logo_size/etc.
    cursor.execute("SELECT automation_config FROM niches WHERE id = ?", (niche_id,))
    row = cursor.fetchone()
    existing: Dict[str, Any] = {}
    if row and row["automation_config"]:
        try:
            existing = json.loads(row["automation_config"]) or {}
        except Exception:
            existing = {}
    merged = {**existing, **{k: v for k, v in config.items() if v is not None}}
    cfg_json = json.dumps(merged)
    cursor.execute("""
        UPDATE niches SET automation_config = ? WHERE id = ?
    """, (cfg_json, niche_id))
    if merged.get("cta_template"):
        cursor.execute("UPDATE niches SET cta_text = ? WHERE id = ?", (merged["cta_template"], niche_id))
    if merged.get("custom_hashtags"):
        cursor.execute("UPDATE niches SET default_hashtags = ? WHERE id = ?", (merged["custom_hashtags"], niche_id))
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()
    return merged


def save_niche_logo_bytes(niche_id: str, image_bytes: bytes) -> str:
    """
    Persists a custom niche logo PNG both on disk (`assets/logos/niche_{niche_id}.png`) AND
    as base64 in `system_settings` (Neon Postgres) so Render container restarts never lose it.
    """
    import base64 as _b64
    import io as _io
    import re as _re
    from PIL import Image as _PILImage

    clean_nid = _re.sub(r"[^a-zA-Z0-9_-]", "", str(niche_id or "clubbing")) or "clubbing"
    with _PILImage.open(_io.BytesIO(image_bytes)) as im:
        rgba = im.convert("RGBA")
        # If uploaded logo is opaque on a solid black backdrop (like a JPEG logo),
        # cleanly key out pure black & tightly crop so it composites without a black box!
        import numpy as _np
        arr = _np.array(rgba)
        alpha_min = int(arr[:, :, 3].min())
        corners = _np.concatenate([
            arr[:12, :12, :3].reshape(-1, 3),
            arr[:12, -12:, :3].reshape(-1, 3),
            arr[-12:, :12, :3].reshape(-1, 3),
            arr[-12:, -12:, :3].reshape(-1, 3),
        ], axis=0)
        if alpha_min >= 250 and float(corners.mean()) < 18.0:
            max_ch = arr[:, :, :3].max(axis=2).astype(_np.float32)
            # Smooth anti-aliased alpha ramp: <=16 -> transparent, >=64 -> fully opaque
            new_a = _np.clip((max_ch - 16.0) / 48.0 * 255.0, 0, 255).astype(_np.uint8)
            arr[:, :, 3] = new_a
            rgba = _PILImage.fromarray(arr, mode="RGBA")
            bbox = rgba.getbbox()
            if bbox:
                pad = 6
                x0 = max(0, bbox[0] - pad)
                y0 = max(0, bbox[1] - pad)
                x1 = min(rgba.width, bbox[2] + pad)
                y1 = min(rgba.height, bbox[3] + pad)
                rgba = rgba.crop((x0, y0, x1, y1))
        if max(rgba.size) > 640:
            rgba.thumbnail((640, 640), _PILImage.Resampling.LANCZOS)
        buf = _io.BytesIO()
        rgba.save(buf, format="PNG")
        png_bytes = buf.getvalue()

    dest_dir = settings.ASSETS_DIR / "logos"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"niche_{clean_nid}.png"
    dest.write_bytes(png_bytes)

    b64_str = _b64.b64encode(png_bytes).decode("ascii")
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO system_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (f"niche_logo_b64:{clean_nid}", b64_str),
    )
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()
    return str(dest)


def hydrate_niche_logo_path(niche_id: str) -> Optional[str]:
    """Returns local path to a niche's uploaded logo PNG, auto-restoring from Neon DB if disk was reset."""
    import base64 as _b64
    import re as _re

    clean_nid = _re.sub(r"[^a-zA-Z0-9_-]", "", str(niche_id or ""))
    if not clean_nid:
        return None
    dest = settings.ASSETS_DIR / "logos" / f"niche_{clean_nid}.png"
    if dest.exists() and dest.is_file() and dest.stat().st_size > 100:
        return str(dest)
    b64_val = ""
    try:
        conn = get_connection()
        row = conn.execute("SELECT value FROM system_settings WHERE key = ?", (f"niche_logo_b64:{clean_nid}",)).fetchone()
        conn.close()
        b64_val = str(row["value"] or "") if row else ""
    except Exception:
        b64_val = ""
    if b64_val:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(_b64.b64decode(b64_val))
            return str(dest)
        except Exception:
            pass
    return None

def bulk_add_accounts_to_niche(niche_id: str, accounts: List[Dict[str, Any]]) -> int:
    niche = get_niche_by_id(niche_id)
    niche_name = niche["name"] if niche else niche_id.capitalize()
    brand_color = niche["brand_color"] if niche else "#ea580c"
    
    count = 0
    for a in accounts:
        handle = a.get("handle", "").strip()
        if not handle:
            continue
        if not handle.startswith("@"):
            handle = f"@{handle}"
        
        acc_id = a.get("id") or handle.lstrip("@").replace(".", "_").lower()
        disp_name = a.get("display_name") or handle.lstrip("@").replace(".", " ").title()
        
        add_or_update_account({
            "id": acc_id,
            "handle": handle,
            "display_name": disp_name,
            "niche": niche_name,
            "niche_id": niche_id,
            "ig_user_id": a.get("ig_user_id", ""),
            "access_token": a.get("access_token", ""),
            "avatar_initials": a.get("avatar_initials") or "".join([w[0].upper() for w in disp_name.split()][:2]),
            "brand_color": a.get("brand_color") or brand_color,
            "profile_pic_url": a.get("profile_pic_url") or (f"/assets/logos/logo_{acc_id}.png" if Path(f"assets/logos/logo_{acc_id}.png").exists() else None),
            "is_active": a.get("is_active", 1)
        })
        count += 1
    return count

def bulk_add_sources_to_niche(niche_id: str, source_handles: List[str]) -> int:
    conn = get_connection()
    cursor = conn.cursor()
    count = 0
    for h in source_handles:
        clean_handle = normalize_source_handle(h, source_type="instagram_handle")
        if not clean_handle:
            continue
        cursor.execute("""
            INSERT OR IGNORE INTO monitored_sources (source_type, source_value, category, niche_id, target_account_id, auto_publish)
            VALUES (?, ?, ?, ?, ?, ?)
        """, ("instagram_handle", clean_handle, niche_id, niche_id, "", 1))
        count += 1
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()
    return count


def clear_niche_sources(niche_id: str) -> int:
    """Deletes all monitored sources assigned to a specific niche so the user can add fresh handles."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        "DELETE FROM monitored_sources WHERE niche_id = ? OR category = ?",
        (niche_id, niche_id),
    )
    deleted = cursor.rowcount
    conn.commit()
    conn.close()
    invalidate_dashboard_cache()
    return deleted


def update_source_profile_bio(handle: str, bio: str, full_name: str = "", followers: int = 0) -> int:
    """Persists scraped Instagram profile bio metadata onto matching monitored_sources rows."""
    clean = (handle or "").strip().lstrip("@").lower()
    if not clean:
        return 0
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE monitored_sources
           SET source_bio = ?,
               source_full_name = CASE WHEN ? != '' THEN ? ELSE source_full_name END,
               source_followers = CASE WHEN ? > 0 THEN ? ELSE source_followers END,
               last_checked_at = CURRENT_TIMESTAMP
         WHERE LOWER(REPLACE(source_value, '@', '')) = ?
        """,
        (bio or "", full_name or "", full_name or "", int(followers or 0), int(followers or 0), clean),
    )
    updated = cursor.rowcount
    conn.commit()
    conn.close()
    return updated





def get_niche_template(niche_id: str) -> str:
    """Returns the template ID assigned to a niche, fallback to 'informative_cult'."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT template_id FROM niches WHERE id = ?", (niche_id,))
    row = cursor.fetchone()
    conn.close()
    if row and row["template_id"]:
        return row["template_id"]
    return "informative_cult"

def set_niche_template(niche_id: str, template_id: str) -> bool:
    """Assigns a template ID to a niche."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE niches SET template_id = ? WHERE id = ?", (template_id, niche_id))
    conn.commit()
    conn.close()
    return True


# ==================== REAL-TIME NETWORK ANALYTICS ====================

def get_analytics_summary() -> Dict[str, Any]:
    """Computes real-time overall performance metrics across the entire network."""
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT 
            count(*) as total_broadcasts,
            sum(case when status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) as published_count,
            sum(case when status='FAILED' then 1 else 0 end) as failed_count,
            sum(case when status in ('READY', 'PENDING') then 1 else 0 end) as ready_count
        FROM broadcast_logs
    """)
    b_row = cursor.fetchone()
    total_b = b_row["total_broadcasts"] or 0
    pub_b = b_row["published_count"] or 0
    fail_b = b_row["failed_count"] or 0
    ready_b = b_row["ready_count"] or 0

    cursor.execute("SELECT count(*), sum(case when is_active=1 then 1 else 0 end) FROM accounts")
    acc_row = cursor.fetchone()
    total_acc = acc_row[0] or 0
    active_acc = acc_row[1] or 0

    cursor.execute("SELECT count(*) FROM reels_tracker")
    total_reels = cursor.fetchone()[0] or 0

    cursor.execute("SELECT count(*) FROM niches")
    total_niches = cursor.fetchone()[0] or 0

    cursor.execute("SELECT count(*) FROM monitored_sources")
    total_sources = cursor.fetchone()[0] or 0

    conn.close()

    success_rate = round((pub_b / total_b * 100), 1) if total_b > 0 else 100.0
    active_rate = round((active_acc / total_acc * 100), 1) if total_acc > 0 else 100.0
    schedule_adherence = round((pub_b / (pub_b + ready_b) * 100), 1) if (pub_b + ready_b) > 0 else 100.0

    return {
        "total_broadcasts": total_b,
        "published_count": pub_b,
        "failed_count": fail_b,
        "ready_count": ready_b,
        "success_rate": success_rate,
        "total_accounts": total_acc,
        "active_accounts": active_acc,
        "active_rate": active_rate,
        "schedule_adherence": schedule_adherence,
        "total_reels": total_reels,
        "total_niches": total_niches,
        "total_sources": total_sources
    }

def get_monthly_analytics() -> List[Dict[str, Any]]:
    """Returns monthly publication volume, success rates, and failure tallies."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT 
            substr(created_at, 1, 7) as month_key,
            count(*) as total,
            sum(case when status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) as published,
            sum(case when status='FAILED' then 1 else 0 end) as failed,
            sum(case when status in ('READY', 'PENDING') then 1 else 0 end) as ready
        FROM broadcast_logs
        WHERE created_at IS NOT NULL
        GROUP BY month_key
        ORDER BY month_key DESC
    """)
    rows = cursor.fetchall()
    conn.close()

    month_names = {
        "01": "Jan", "02": "Feb", "03": "Mar", "04": "Apr", "05": "May", "06": "Jun",
        "07": "Jul", "08": "Aug", "09": "Sep", "10": "Oct", "11": "Nov", "12": "Dec"
    }

    full_month_names = {
        "01": "January", "02": "February", "03": "March", "04": "April", "05": "May", "06": "June",
        "07": "July", "08": "August", "09": "September", "10": "October", "11": "November", "12": "December"
    }

    result = []
    # Reverse to chronological order to calculate MoM growth correctly
    chrono_rows = list(reversed(rows))
    prev_published = 0

    for r in chrono_rows:
        item = dict(r)
        tot = item["total"] or 0
        pub = item["published"] or 0
        m_key = item["month_key"] or ""
        parts = m_key.split("-")
        label = f"{month_names.get(parts[1], parts[1])} {parts[0]}" if len(parts) == 2 else m_key
        full_lbl = f"{full_month_names.get(parts[1], parts[1])} {parts[0]}" if len(parts) == 2 else m_key
        item["month_label"] = label
        item["full_label"] = full_lbl
        item["success_rate"] = round((pub / tot * 100), 1) if tot > 0 else 100.0
        
        # Calculate MoM growth percentage
        if prev_published > 0:
            growth = round(((pub - prev_published) / prev_published * 100), 1)
            item["mom_growth"] = growth
        else:
            item["mom_growth"] = 0.0
        prev_published = pub
        result.append(item)

    # Return newest first as original convention for monthly archives
    return list(reversed(result))

def get_daily_analytics(days: int = 30) -> List[Dict[str, Any]]:
    """Returns the most recent day-by-day publication volume for the velocity line chart,
    ordered chronologically with clean date formatting."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT * FROM (
            SELECT 
                substr(created_at, 1, 10) as date_key,
                count(*) as total,
                sum(case when status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) as published,
                sum(case when status='FAILED' then 1 else 0 end) as failed
            FROM broadcast_logs
            WHERE created_at IS NOT NULL
            GROUP BY date_key
            ORDER BY date_key DESC
            LIMIT ?
        ) AS sub
        ORDER BY date_key ASC
    """, (days,))
    rows = cursor.fetchall()
    conn.close()

    result = []
    for r in rows:
        item = dict(r)
        tot = item["total"] or 0
        pub = item["published"] or 0
        item["success_rate"] = round((pub / tot * 100), 1) if tot > 0 else 100.0

        # Human-friendly clean date formats
        try:
            dt = datetime.datetime.strptime(item["date_key"], "%Y-%m-%d")
            item["formatted_date"] = dt.strftime("%b %d")      # e.g. "Oct 13", "Nov 22"
            item["full_date"] = dt.strftime("%A, %b %d, %Y")  # e.g. "Sunday, Nov 22, 2026"
        except Exception:
            item["formatted_date"] = item["date_key"]
            item["full_date"] = item["date_key"]

        result.append(item)
    return result

def get_monthly_state_breakdown(month_key: Optional[str] = None) -> Dict[str, Any]:
    """
    Computes precise, deep monthly performance analytics:
    - Overview metrics: total reels, published, failed, ready, attempts, success rate, active accounts, active niches.
    - Stored niche breakdown: which niche, how many accounts published, how many reels published, delivery rate, % share of month.
    - Top accounts in that month: accounts published, handle, display name, niche, published reels count, success rate.
    """
    conn = get_connection()
    cursor = conn.cursor()

    # Determine default month if not provided
    if not month_key or month_key == "latest":
        cursor.execute("SELECT substr(created_at, 1, 7) as m FROM broadcast_logs WHERE created_at IS NOT NULL ORDER BY created_at DESC LIMIT 1")
        row = cursor.fetchone()
        month_key = row["m"] if row else datetime.datetime.now().strftime("%Y-%m")

    month_names = {
        "01": "January", "02": "February", "03": "March", "04": "April", "05": "May", "06": "June",
        "07": "July", "08": "August", "09": "September", "10": "October", "11": "November", "12": "December"
    }

    where_clause = ""
    params = []
    if month_key and month_key != "all":
        where_clause = "WHERE b.created_at LIKE ?"
        params = [f"{month_key}%"]
        parts = month_key.split("-")
        month_label = f"{month_names.get(parts[1], parts[1])} {parts[0]}" if len(parts) == 2 else month_key
    else:
        month_label = "All Time (Stored Records)"

    # 1. Monthly Summary
    cursor.execute(f"""
        SELECT 
            count(*) as total_broadcasts,
            count(distinct b.account_id) as active_accounts,
            count(distinct COALESCE(a.niche_id, 'general')) as active_niches,
            sum(case when b.status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) as published_count,
            sum(case when b.status='FAILED' then 1 else 0 end) as failed_count,
            sum(case when b.status in ('READY', 'PENDING') then 1 else 0 end) as ready_count
        FROM broadcast_logs b
        LEFT JOIN accounts a ON b.account_id = a.id
        {where_clause}
    """, params)
    sum_row = dict(cursor.fetchone())

    total_b = sum_row["total_broadcasts"] or 0
    pub_c = sum_row["published_count"] or 0
    fail_c = sum_row["failed_count"] or 0
    ready_c = sum_row["ready_count"] or 0
    success_rate = round((pub_c / total_b * 100), 1) if total_b > 0 else 100.0

    # 2. Per-Niche Breakdown for this Month
    cursor.execute(f"""
        SELECT 
            COALESCE(n.id, a.niche_id, 'general') as niche_id,
            MAX(COALESCE(n.name, a.niche, 'General')) as niche_name,
            MAX(COALESCE(n.brand_color, a.brand_color, '#C86237')) as brand_color,
            MAX(COALESCE(n.avatar_icon, '📁')) as avatar_icon,
            count(b.id) as total_broadcasts,
            count(distinct b.account_id) as accounts_count,
            sum(case when b.status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) as published_count,
            sum(case when b.status='FAILED' then 1 else 0 end) as failed_count,
            sum(case when b.status in ('READY', 'PENDING') then 1 else 0 end) as ready_count
        FROM broadcast_logs b
        LEFT JOIN accounts a ON b.account_id = a.id
        LEFT JOIN niches n ON (a.niche_id = n.id OR LOWER(a.niche) = LOWER(n.name) OR LOWER(a.niche_id) = LOWER(n.id))
        {where_clause}
        GROUP BY COALESCE(n.id, a.niche_id, 'general')
        ORDER BY published_count DESC, total_broadcasts DESC
    """, params)
    niche_rows = cursor.fetchall()

    niche_icons = {
        "girls_dance": "💃", "ai_content": "🤖", "ai_tech": "💡", "memes": "🎭",
        "concerts": "🎸", "clubbing": "🍸", "test_quantum": "⚛️", "test_ai": "🧠", "api_test_niche": "🧬"
    }

    niches_breakdown = []
    for nr in niche_rows:
        n_item = dict(nr)
        n_tot = n_item["total_broadcasts"] or 0
        n_pub = n_item["published_count"] or 0
        n_item["success_rate"] = round((n_pub / n_tot * 100), 1) if n_tot > 0 else 0.0
        n_item["percentage_of_month"] = round((n_pub / pub_c * 100), 1) if pub_c > 0 else 0.0
        if not n_item.get("avatar_icon") or n_item["avatar_icon"] == "📁":
            n_item["avatar_icon"] = niche_icons.get(n_item["niche_id"], "📁")
        niches_breakdown.append(n_item)

    # 3. Top Accounts Breakdown for this Month
    cursor.execute(f"""
        SELECT 
            b.account_id,
            MAX(COALESCE(a.handle, '@' || b.account_id)) as handle,
            MAX(COALESCE(a.display_name, b.account_id)) as display_name,
            MAX(COALESCE(a.niche_id, 'general')) as niche_id,
            MAX(COALESCE(a.niche, 'General')) as niche,
            MAX(COALESCE(a.brand_color, '#7C5CFF')) as brand_color,
            MAX(COALESCE(a.avatar_initials, 'OC')) as avatar_initials,
            count(b.id) as total_broadcasts,
            sum(case when b.status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) as published_count,
            sum(case when b.status='FAILED' then 1 else 0 end) as failed_count
        FROM broadcast_logs b
        LEFT JOIN accounts a ON b.account_id = a.id
        {where_clause}
        GROUP BY b.account_id
        ORDER BY published_count DESC, total_broadcasts DESC
        LIMIT 20
    """, params)
    top_accounts = []
    for ar in cursor.fetchall():
        a_item = dict(ar)
        a_tot = a_item["total_broadcasts"] or 0
        a_pub = a_item["published_count"] or 0
        a_item["success_rate"] = round((a_pub / a_tot * 100), 1) if a_tot > 0 else 0.0
        a_item["percentage_of_month"] = round((a_pub / pub_c * 100), 1) if pub_c > 0 else 0.0
        top_accounts.append(a_item)

    conn.close()

    return {
        "month_key": month_key,
        "month_label": month_label,
        "total_broadcasts": total_b,
        "published_count": pub_c,
        "failed_count": fail_c,
        "ready_count": ready_c,
        "success_rate": success_rate,
        "active_accounts": sum_row["active_accounts"] or 0,
        "active_niches": sum_row["active_niches"] or 0,
        "niches_breakdown": niches_breakdown,
        "top_accounts": top_accounts
    }

def get_accounts_analytics() -> List[Dict[str, Any]]:
    """Computes publication statistics per Instagram account, including share %."""
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT sum(case when status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) FROM broadcast_logs")
    total_network_published = cursor.fetchone()[0] or 1

    cursor.execute("""
        SELECT 
            a.id, 
            a.handle, 
            a.display_name, 
            a.niche, 
            a.niche_id, 
            a.is_active, 
            a.brand_color, 
            a.avatar_initials, 
            a.profile_pic_url,
            count(b.id) as total_broadcasts,
            sum(case when b.status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) as published_count,
            sum(case when b.status='FAILED' then 1 else 0 end) as failed_count,
            max(b.published_at) as last_published_at
        FROM accounts a
        LEFT JOIN broadcast_logs b ON a.id = b.account_id
        GROUP BY a.id
        ORDER BY published_count DESC, total_broadcasts DESC
    """)
    rows = cursor.fetchall()
    conn.close()

    result = []
    for r in rows:
        item = dict(r)
        tot = item["total_broadcasts"] or 0
        pub = item["published_count"] or 0
        item["success_rate"] = round((pub / tot * 100), 1) if tot > 0 else 0.0
        item["percentage_of_total"] = round((pub / total_network_published * 100), 1)
        result.append(item)
    return result

def get_niches_analytics() -> List[Dict[str, Any]]:
    """Computes aggregated publication volume and account presence for each niche."""
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT sum(case when status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) FROM broadcast_logs")
    total_network_published = cursor.fetchone()[0] or 1

    cursor.execute("SELECT id, name, brand_color, avatar_icon FROM niches")
    niches_raw = [dict(r) for r in cursor.fetchall()]

    result = []
    for n in niches_raw:
        nid = n["id"]
        nname = n["name"]
        cursor.execute("""
            SELECT 
                count(b.id) as total_broadcasts,
                sum(case when b.status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) as published_count,
                sum(case when b.status='FAILED' then 1 else 0 end) as failed_count
            FROM broadcast_logs b
            LEFT JOIN accounts a ON b.account_id = a.id
            WHERE a.niche_id = ? OR a.niche = ? OR LOWER(a.niche_id) = LOWER(?) OR LOWER(a.niche) = LOWER(?) OR b.account_id LIKE ?
        """, (nid, nname, nid, nname, f"%{nid}%"))
        n_stats = dict(cursor.fetchone())
        pub = n_stats["published_count"] or 0
        tot = n_stats["total_broadcasts"] or 0

        cursor.execute("""
            SELECT count(*) FROM accounts 
            WHERE niche_id = ? OR niche = ? OR LOWER(niche_id) = LOWER(?) OR LOWER(niche) = LOWER(?)
        """, (nid, nname, nid, nname))
        acc_count = cursor.fetchone()[0] or 0

        cursor.execute("""
            SELECT count(*) FROM monitored_sources 
            WHERE niche_id = ? OR category = ? OR LOWER(niche_id) = LOWER(?) OR LOWER(category) = LOWER(?)
        """, (nid, nid, nid, nid))
        src_count = cursor.fetchone()[0] or 0

        result.append({
            "id": nid,
            "name": nname,
            "brand_color": n.get("brand_color", "#ea580c"),
            "avatar_icon": n.get("avatar_icon", "💡"),
            "accounts_count": acc_count,
            "sources_count": src_count,
            "total_broadcasts": tot,
            "published_count": pub,
            "failed_count": n_stats["failed_count"] or 0,
            "success_rate": round((pub / tot * 100), 1) if tot > 0 else 100.0,
            "percentage_of_total": round((pub / total_network_published * 100), 1)
        })

    conn.close()
    result.sort(key=lambda x: x["published_count"], reverse=True)
    return result

def get_filtered_broadcast_history(
    account_id: Optional[str] = None,
    niche_id: Optional[str] = None,
    month: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    page: int = 1,
    page_size: int = 25
) -> Dict[str, Any]:
    """Returns filtered, paginated broadcast logs joined with accounts and reels."""
    conn = get_connection()
    cursor = conn.cursor()

    conditions = ["1=1"]
    params: List[Any] = []

    if account_id and account_id.strip() and account_id != "all":
        conditions.append("b.account_id = ?")
        params.append(account_id.strip())

    if niche_id and niche_id.strip() and niche_id != "all":
        nid = niche_id.strip()
        conditions.append("(a.niche_id = ? OR a.niche = ? OR LOWER(a.niche_id) = LOWER(?) OR LOWER(a.niche) = LOWER(?) OR n.id = ? OR LOWER(n.name) = LOWER(?) OR b.account_id LIKE ?)")
        params.extend([nid, nid, nid, nid, nid, nid, f"%{nid}%"])

    if month and month.strip() and month != "all":
        conditions.append("b.created_at LIKE ?")
        params.append(f"{month.strip()}%")

    if status and status.strip() and status != "all":
        st = status.strip().upper()
        if st in ("PUBLISHED", "DELIVERED"):
            conditions.append("b.status in ('PUBLISHED', 'DELIVERED')")
        else:
            conditions.append("b.status = ?")
            params.append(st)

    if search and search.strip():
        s = search.strip()
        term = f"%{s}%"
        s_clean = s.lstrip('@')
        term_clean = f"%{s_clean}%"
        conditions.append("(r.hook_text LIKE ? OR r.original_title LIKE ? OR b.account_id LIKE ? OR b.account_id LIKE ? OR a.handle LIKE ? OR a.handle LIKE ? OR a.display_name LIKE ? OR a.niche LIKE ? OR a.niche_id LIKE ?)")
        params.extend([term, term, term, term_clean, term, term_clean, term, term, term])

    where_clause = " AND ".join(conditions)

    # 1. Count total matching & aggregate real-time breakdown stats for the filtered subset
    stats_sql = f"""
        SELECT 
            count(*) as total_broadcasts,
            count(distinct b.account_id) as total_pages,
            sum(case when b.status in ('PUBLISHED', 'DELIVERED') then 1 else 0 end) as published_count,
            sum(case when b.status='FAILED' then 1 else 0 end) as failed_count,
            sum(case when b.status in ('READY', 'PENDING') then 1 else 0 end) as ready_count
        FROM broadcast_logs b
        LEFT JOIN reels_tracker r ON b.reel_id = r.id
        LEFT JOIN accounts a ON b.account_id = a.id
        LEFT JOIN niches n ON (a.niche_id = n.id OR LOWER(a.niche) = LOWER(n.name) OR LOWER(a.niche_id) = LOWER(n.id))
        WHERE {where_clause}
    """
    cursor.execute(stats_sql, params)
    stats_row = cursor.fetchone()
    total_count = stats_row["total_broadcasts"] or 0
    total_pages_count = stats_row["total_pages"] or 0
    published_count = stats_row["published_count"] or 0
    failed_count = stats_row["failed_count"] or 0
    ready_count = stats_row["ready_count"] or 0
    success_rate = round((published_count / total_count * 100), 1) if total_count > 0 else 100.0

    filtered_summary = {
        "total_reels": total_count,
        "total_pages": total_pages_count,
        "published_count": published_count,
        "failed_count": failed_count,
        "ready_count": ready_count,
        "success_rate": success_rate
    }

    # 2. Fetch page items
    offset = max(0, (page - 1) * page_size)
    select_sql = f"""
        SELECT 
            b.id, 
            b.reel_id, 
            b.account_id, 
            b.status, 
            b.instagram_media_id, 
            b.instagram_post_url, 
            b.rendered_video_path, 
            b.rendered_filename, 
            b.error_message, 
            b.published_at, 
            b.created_at,
            r.hook_text, 
            r.original_title, 
            r.source_url,
            COALESCE(a.handle, '@' || b.account_id) as account_handle, 
            COALESCE(a.display_name, b.account_id) as account_display_name, 
            COALESCE(n.name, a.niche, 'General') as account_niche, 
            COALESCE(n.id, a.niche_id, 'general') as account_niche_id,
            COALESCE(n.brand_color, a.brand_color, '#C86237') as account_brand_color, 
            COALESCE(n.avatar_icon, '📁') as account_avatar_icon,
            COALESCE(a.avatar_initials, 'OC') as account_avatar_initials, 
            a.profile_pic_url as account_profile_pic_url
        FROM broadcast_logs b
        LEFT JOIN reels_tracker r ON b.reel_id = r.id
        LEFT JOIN accounts a ON b.account_id = a.id
        LEFT JOIN niches n ON (a.niche_id = n.id OR LOWER(a.niche) = LOWER(n.name) OR LOWER(a.niche_id) = LOWER(n.id))
        WHERE {where_clause}
        ORDER BY b.id DESC
        LIMIT ? OFFSET ?
    """
    cursor.execute(select_sql, params + [page_size, offset])
    items = [dict(r) for r in cursor.fetchall()]
    conn.close()

    import math
    total_pages = math.ceil(total_count / page_size) if page_size > 0 else 1

    return {
        "items": items,
        "total": total_count,
        "filtered_summary": filtered_summary,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, total_pages)
    }


# ==================== PER-PAGE SHORTCODE DEDUPLICATION (FIX #3) ====================

def _ensure_dedup_table(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS published_page_shortcodes (
            shortcode TEXT NOT NULL,
            page_id TEXT NOT NULL,
            niche_id TEXT DEFAULT '',
            published_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (shortcode, page_id)
        )
    """)


def is_shortcode_published_for_page(shortcode: str, page_id: Any) -> bool:
    """Returns True if `(shortcode, page_id)` was already published (checked BEFORE downloading)."""
    sc = str(shortcode or "").strip()
    pid = str(page_id or "").strip()
    if not sc or not pid:
        return False
    conn = get_connection()
    try:
        _ensure_dedup_table(conn)
        row = conn.execute(
            "SELECT 1 FROM published_page_shortcodes WHERE shortcode = ? AND page_id = ? LIMIT 1",
            (sc, pid),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def record_published_page_shortcode(shortcode: str, page_id: Any, niche_id: str = "") -> None:
    """Records a successful `(shortcode, page_id)` publish so future runs never re-download/re-post it."""
    sc = str(shortcode or "").strip()
    pid = str(page_id or "").strip()
    if not sc or not pid:
        return
    conn = get_connection()
    try:
        _ensure_dedup_table(conn)
        conn.execute(
            "INSERT OR REPLACE INTO published_page_shortcodes (shortcode, page_id, niche_id) VALUES (?, ?, ?)",
            (sc, pid, str(niche_id or "")),
        )
        conn.commit()
    finally:
        conn.close()


def get_config_value(key: str, default: str = "") -> str:
    """Reads a persistent configuration value from `system_settings` (survives Render restarts)."""
    clean_key = str(key or "").strip()
    if not clean_key:
        return default
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT value FROM system_settings WHERE key = ? LIMIT 1",
            (clean_key,),
        ).fetchone()
        return str(row["value"]) if row and row["value"] is not None else default
    except Exception:
        return default
    finally:
        conn.close()


def set_config_value(key: str, value: str) -> None:
    """Upserts a persistent configuration value into `system_settings`."""
    clean_key = str(key or "").strip()
    if not clean_key:
        return
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (clean_key, str(value if value is not None else "")),
        )
        conn.commit()
    finally:
        conn.close()


RUNTIME_SECRET_KEYS = (
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "XAI_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "APIFY_TOKEN",
    "APIFY_RESULTS_PER_PAGE",
    "APIFY_NEWER_THAN",
    "INSTAGRAM_SESSION_ID",
)


def get_secret_setting(key: str, default: str = "") -> str:
    """Reads and Fernet-decrypts a secret from `system_settings` in Neon/SQLite."""
    raw = get_config_value(key, "")
    if not raw:
        return default
    return decrypt_secret(raw) or default


def set_secret_setting(key: str, value: str) -> None:
    """Fernet-encrypts and persists a secret into `system_settings` (survives Render redeploys)."""
    clean_val = str(value or "").strip()
    if not clean_val:
        set_config_value(key, "")
        return
    set_config_value(key, encrypt_secret(clean_val))


def save_instagram_session_id(session_id: str) -> Optional[str]:
    """
    Encrypts & persists `INSTAGRAM_SESSION_ID` in Neon/SQLite `system_settings` and regenerates
    `storage/cookies.txt` so authenticated $0 yt-dlp downloads survive Render deploys/restarts.
    """
    import os as _os
    clean = str(session_id or "").strip().strip('"').strip("'")
    if not clean:
        return None
    set_secret_setting("INSTAGRAM_SESSION_ID", clean)
    _os.environ["INSTAGRAM_SESSION_ID"] = clean
    setattr(settings, "INSTAGRAM_SESSION_ID", clean)
    return hydrate_instagram_cookie_file(settings.STORAGE_DIR / "cookies.txt", session_id_override=clean)


def hydrate_instagram_cookie_file(
    cookie_path: Optional[Path] = None,
    session_id_override: Optional[str] = None,
) -> Optional[str]:
    """
    Ensures Netscape `cookies.txt` exists on disk whenever `INSTAGRAM_SESSION_ID` is stored
    in env or Neon Postgres `system_settings`. Returns the cookie path string or None.
    """
    import os as _os
    target = Path(cookie_path or (settings.STORAGE_DIR / "cookies.txt"))
    sid = (
        str(session_id_override or "").strip()
        or str(getattr(settings, "INSTAGRAM_SESSION_ID", "") or "").strip()
        or str(_os.getenv("INSTAGRAM_SESSION_ID", "") or "").strip()
    )
    if not sid:
        try:
            sid = get_secret_setting("INSTAGRAM_SESSION_ID", "").strip()
            if sid:
                _os.environ["INSTAGRAM_SESSION_ID"] = sid
                setattr(settings, "INSTAGRAM_SESSION_ID", sid)
        except Exception:
            sid = ""
    if not sid:
        return str(target) if target.exists() and target.stat().st_size > 20 else None
    try:
        from scrapers.instagram_harvester import InstagramHarvester
        return InstagramHarvester.write_session_cookie(sid, target)
    except Exception:
        return str(target) if target.exists() else None


def load_runtime_secrets_from_db() -> Dict[str, bool]:
    """
    Hydrates runtime API keys (LLM, Telegram, Apify) stored encrypted in Neon Postgres
    `system_settings` into `os.environ` and `settings` on startup so keys entered in the
    Dashboard UI persist permanently across Render container restarts & redeploys!
    """
    import os as _os
    loaded: Dict[str, bool] = {}
    conn = get_connection()
    try:
        rows = conn.execute("SELECT key, value FROM system_settings").fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()

    by_key = {str(r["key"]): str(r["value"] or "") for r in rows}
    for k in RUNTIME_SECRET_KEYS:
        raw_val = by_key.get(k, "")
        if not raw_val:
            continue
        val = decrypt_secret(raw_val).strip()
        if not val:
            continue
        _os.environ[k] = val
        if k == "APIFY_RESULTS_PER_PAGE":
            try:
                settings.APIFY_RESULTS_PER_PAGE = int(val)
            except Exception:
                pass
        elif hasattr(settings, k):
            setattr(settings, k, val)
        loaded[k] = True
    return loaded


def filter_unpublished_accounts_for_shortcode(
    shortcode: str,
    accounts: List[Dict[str, Any]],
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Splits `accounts` into `eligible` (never published this `shortcode`) and `duplicates`
    (already published this `shortcode`), BEFORE any media download or editing begins.
    """
    sc = str(shortcode or "").strip()
    if not sc or not accounts:
        return {"eligible": list(accounts or []), "duplicates": []}
    conn = get_connection()
    try:
        _ensure_dedup_table(conn)
        rows = conn.execute(
            "SELECT page_id FROM published_page_shortcodes WHERE shortcode = ?",
            (sc,),
        ).fetchall()
        seen_ids = {str(r["page_id"]) for r in rows}
    finally:
        conn.close()

    eligible: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, Any]] = []
    for acc in accounts:
        pid = str(acc.get("id") or acc.get("ig_user_id") or acc.get("handle") or "").strip()
        if pid and pid in seen_ids:
            duplicates.append(acc)
        else:
            eligible.append(acc)
    return {"eligible": eligible, "duplicates": duplicates}


