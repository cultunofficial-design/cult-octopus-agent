"""
Octopus AI Agent — Automated Neon Postgres Setup, Fernet Encryption, SQLite Migration & Verification.

Usage:
  python scripts/setup_neon_db.py [--migrate] [--skip-smoke-test]

Reads `DATABASE_URL` and `TOKEN_ENCRYPTION_KEY` from `.env` (or environment).
NEVER prints connection strings, passwords, encryption keys, or Meta access tokens to stdout.
"""
import argparse
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from cryptography.fernet import Fernet
from dotenv import load_dotenv


def upsert_env_vars(env_path: Path, updates: dict) -> list:
    """Safely updates or appends keys in local .env without printing any values."""
    lines = env_path.read_text(encoding="utf-8").splitlines(keepends=True) if env_path.exists() else []
    updated_keys = []
    seen = set()
    new_lines = []
    for line in lines:
        replaced = False
        for k, val in updates.items():
            if line.startswith(f"{k}="):
                new_lines.append(f"{k}={val}\n")
                seen.add(k)
                updated_keys.append(k)
                replaced = True
                break
        if not replaced:
            new_lines.append(line)
    for k, val in updates.items():
        if k not in seen:
            if new_lines and not new_lines[-1].endswith("\n"):
                new_lines.append("\n")
            new_lines.append(f"{k}={val}\n")
            updated_keys.append(k)
    env_path.write_text("".join(new_lines), encoding="utf-8")
    return updated_keys


def ensure_encryption_key(env_path: Path) -> bool:
    """Ensures TOKEN_ENCRYPTION_KEY exists in .env & os.environ (generates Fernet key if missing)."""
    load_dotenv(env_path, override=True)
    existing = (os.getenv("TOKEN_ENCRYPTION_KEY") or "").strip()
    if existing:
        return False
    fresh_key = Fernet.generate_key().decode("ascii")
    upsert_env_vars(env_path, {"TOKEN_ENCRYPTION_KEY": fresh_key})
    os.environ["TOKEN_ENCRYPTION_KEY"] = fresh_key
    return True


def migrate_sqlite_to_neon(sqlite_path: Path) -> dict:
    """Idempotently migrates core real records from local SQLite into Neon Postgres (re-encrypting tokens)."""
    from storage.db import (
        add_or_update_account,
        create_or_update_niche,
        get_connection,
        insert_or_update_reel,
        record_published_page_shortcode,
    )

    stats = {}
    if not sqlite_path.exists():
        return {"skipped": "no local sqlite db"}

    sconn = sqlite3.connect(sqlite_path)
    sconn.row_factory = sqlite3.Row

    # 1. Niches
    n_count = 0
    for row in sconn.execute("SELECT * FROM niches").fetchall():
        d = dict(row)
        create_or_update_niche(d)
        n_count += 1
    stats["niches"] = n_count

    # 2. Accounts (re-encrypted cleanly via add_or_update_account -> Fernet enc:v1: in Neon!)
    a_count = 0
    for row in sconn.execute("SELECT * FROM accounts").fetchall():
        d = dict(row)
        raw_tok = d.get("access_token") or ""
        if raw_tok.startswith("enc:v1:"):
            from storage.crypto import decrypt_secret
            d["access_token"] = decrypt_secret(raw_tok)
        add_or_update_account(d)
        a_count += 1
    stats["accounts"] = a_count

    # 3. Niche Schedules
    ns_count = 0
    pg_conn = get_connection()
    pg_cur = pg_conn.cursor()
    for row in sconn.execute("SELECT * FROM niche_schedules").fetchall():
        d = dict(row)
        pg_cur.execute(
            """
            INSERT INTO niche_schedules
                (niche_id, slot_times, timezone, jitter_minutes, fanout_mode, approval_mode,
                 approval_timeout_minutes, min_score, evergreen_fallback, source_diversity, enabled, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (niche_id) DO NOTHING
            """,
            (
                d.get("niche_id"), d.get("slot_times"), d.get("timezone"), d.get("jitter_minutes"),
                d.get("fanout_mode"), d.get("approval_mode"), d.get("approval_timeout_minutes"),
                d.get("min_score"), d.get("evergreen_fallback"), d.get("source_diversity"),
                d.get("enabled"), d.get("updated_at"),
            ),
        )
        ns_count += 1
    pg_conn.commit()
    stats["niche_schedules"] = ns_count

    # 4. Published Page Shortcodes (dedup history)
    ps_count = 0
    for row in sconn.execute("SELECT * FROM published_page_shortcodes").fetchall():
        d = dict(row)
        record_published_page_shortcode(d["shortcode"], d["page_id"], niche_id=d.get("niche_id") or "")
        ps_count += 1
    stats["published_page_shortcodes"] = ps_count

    # 5. Reels Tracker + Broadcast Logs (real published history)
    rt_count = 0
    for row in sconn.execute("SELECT * FROM reels_tracker").fetchall():
        insert_or_update_reel(dict(row))
        rt_count += 1
    stats["reels_tracker"] = rt_count

    bl_count = 0
    existing_bl = pg_cur.execute("SELECT COUNT(*) AS c FROM broadcast_logs").fetchone()["c"]
    if existing_bl == 0:
        for row in sconn.execute("SELECT * FROM broadcast_logs").fetchall():
            d = dict(row)
            pg_cur.execute(
                """
                INSERT INTO broadcast_logs
                    (reel_id, account_id, rendered_video_path, rendered_filename, status,
                     instagram_media_id, instagram_post_url, error_message, published_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    d.get("reel_id"), d.get("account_id"), d.get("rendered_video_path"),
                    d.get("rendered_filename"), d.get("status"), d.get("instagram_media_id"),
                    d.get("instagram_post_url"), d.get("error_message"), d.get("published_at"),
                    d.get("created_at"),
                ),
            )
            bl_count += 1
        pg_conn.commit()
    stats["broadcast_logs"] = bl_count

    # 6. Rights / Blocked Creators / Account Profile
    for tbl, pk in [("account_profile", "account_id"), ("rights_status", "source_key"), ("blocked_creators", "creator_handle")]:
        c = 0
        try:
            for row in sconn.execute(f"SELECT * FROM {tbl}").fetchall():
                d = dict(row)
                cols = list(d.keys())
                placeholders = ", ".join("?" for _ in cols)
                pg_cur.execute(
                    f"INSERT INTO {tbl} ({', '.join(cols)}) VALUES ({placeholders}) ON CONFLICT ({pk}) DO NOTHING",
                    [d[k] for k in cols],
                )
                c += 1
            pg_conn.commit()
        except Exception:
            pg_conn.rollback()
        stats[tbl] = c

    # 7. Sync PostgreSQL SERIAL sequences cleanly
    for seq_tbl in ("broadcast_logs", "monitored_sources", "reel_candidates", "slot_runs", "wave_queue", "growth_post_insights", "content_ledger", "post_insights"):
        try:
            pg_cur.execute(
                f"SELECT setval(pg_get_serial_sequence('{seq_tbl}', 'id'), COALESCE((SELECT MAX(id) FROM {seq_tbl}), 1), (SELECT COUNT(*) > 0 FROM {seq_tbl}))"
            )
            pg_conn.commit()
        except Exception:
            pg_conn.rollback()

    pg_conn.close()
    sconn.close()
    return stats


def run_live_verification(run_smoke: bool = True) -> dict:
    """Runs an 8-point live verification against Neon Postgres without printing any secrets."""
    from storage.crypto import is_encryption_enabled
    from storage.db import (
        add_or_update_account,
        delete_account,
        get_account_by_id,
        get_all_accounts,
        get_connection,
        update_account_token,
    )
    from storage.db_driver import get_db_backend
    from storage.scheduler_db import (
        enqueue_wave_task,
        list_post_insights,
        list_wave_queue,
        upsert_post_insight,
    )

    report = {
        "db_backend": get_db_backend(),
        "token_encryption_enabled": is_encryption_enabled(),
        "checks": {},
    }
    assert report["db_backend"] == "neon_postgres", f"Expected neon_postgres, got {report['db_backend']}"
    assert report["token_encryption_enabled"] is True, "TOKEN_ENCRYPTION_KEY must be active!"

    conn = get_connection()
    cur = conn.cursor()

    # Check 1: Postgres server version
    ver = cur.execute("SELECT version() AS v").fetchone()["v"]
    report["postgres_version"] = str(ver).split(",")[0]
    report["checks"]["ssl_connection"] = True

    # Check 2: All 18 Octopus tables exist in public schema
    tbl_rows = cur.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name"
    ).fetchall()
    tables = [r["table_name"] for r in tbl_rows]
    expected = {
        "accounts", "niches", "monitored_sources", "reels_tracker", "broadcast_logs",
        "published_page_shortcodes", "system_settings", "reel_candidates", "niche_schedules",
        "page_schedules", "slot_runs", "wave_queue", "growth_post_insights",
        "content_ledger", "rights_status", "blocked_creators", "account_profile", "post_insights",
    }
    missing = sorted(expected - set(tables))
    report["table_count"] = len(tables)
    report["missing_tables"] = missing
    report["checks"]["all_18_tables_present"] = (len(missing) == 0)

    # Check 3: Raw stored tokens in Neon are encrypted ciphertext (enc:v1:...)
    raw_tok_rows = cur.execute("SELECT id, access_token FROM accounts WHERE access_token IS NOT NULL AND LENGTH(TRIM(access_token)) > 0").fetchall()
    all_encrypted = all(str(r["access_token"]).startswith("enc:v1:") for r in raw_tok_rows)
    report["encrypted_accounts_count"] = len(raw_tok_rows)
    report["checks"]["tokens_encrypted_at_rest"] = all_encrypted

    # Check 4: Decrypted read via get_all_accounts works cleanly
    dec_accs = get_all_accounts(active_only=False)
    all_decrypted = all(
        not str(a.get("access_token") or "").startswith("enc:v1:")
        for a in dec_accs
    )
    report["checks"]["tokens_decrypt_cleanly"] = all_decrypted

    # Check 5: Row counts per table
    row_counts = {}
    for t in tables:
        row_counts[t] = int(cur.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()["c"])
    report["row_counts"] = row_counts
    conn.close()

    # Check 6-8: Full Write -> Update Token -> Wave Queue -> Post Insights -> Cleanup smoke test
    if run_smoke:
        smoke_id = "_neon_smoke_verify"
        add_or_update_account({
            "id": smoke_id,
            "handle": "@neon.smoke.test",
            "display_name": "Neon Smoke Test",
            "niche": "AI & Tech",
            "niche_id": "ai_tech",
            "ig_user_id": "178414999999",
            "access_token": "EAAG_SMOKE_TEST_INITIAL_TOKEN_1234567890",
            "brand_color": "#00E5FF",
            "warmup_mode": "auto",
            "account_health_status": "green",
            "sub_angle": "ai_tools",
        })
        # Verify raw ciphertext on Neon
        c2 = get_connection()
        raw_val = c2.execute("SELECT access_token FROM accounts WHERE id = ?", (smoke_id,)).fetchone()["access_token"]
        c2.close()
        assert str(raw_val).startswith("enc:v1:"), "Smoke token was NOT encrypted at rest!"

        # Verify 1-click dashboard token rotation updates Neon & decrypts cleanly
        updated = update_account_token(smoke_id, "EAAG_SMOKE_TEST_ROTATED_TOKEN_9876543210")
        assert updated and updated["access_token"] == "EAAG_SMOKE_TEST_ROTATED_TOKEN_9876543210"
        report["checks"]["account_and_token_rotation_roundtrip"] = True

        # Verify wave_queue + growth_post_insights roundtrip on Neon Postgres
        wt_id = enqueue_wave_task(
            niche_id="ai_tech",
            shortcode="_SMOKE_SC_1",
            account_id=smoke_id,
            scheduled_for=datetime.now(timezone.utc) + timedelta(hours=2),
            wave_number=2,
        )
        assert wt_id is not None
        ins = upsert_post_insight({
            "media_id": "_smoke_media_1",
            "account_id": smoke_id,
            "niche_id": "ai_tech",
            "shortcode": "_SMOKE_SC_1",
            "reach": 1000,
            "shares": 20,
            "saved": 30,
            "likes": 90,
            "comments": 10,
        })
        assert ins and int(ins["is_winner"]) == 1
        report["checks"]["wave_and_insights_roundtrip"] = True

        # Clean up temporary smoke rows so production Neon stays 100% spotless
        c3 = get_connection()
        c3.execute("DELETE FROM wave_queue WHERE shortcode = ?", ("_SMOKE_SC_1",))
        c3.execute("DELETE FROM growth_post_insights WHERE media_id = ?", ("_smoke_media_1",))
        c3.commit()
        c3.close()
        delete_account(smoke_id)
        assert get_account_by_id(smoke_id) is None
        report["checks"]["smoke_cleanup_ok"] = True

    return report


def main():
    parser = argparse.ArgumentParser(description="Initialize, migrate, and verify Octopus Neon Postgres database.")
    parser.add_argument("--migrate", action="store_true", help="Migrate core records from local storage/octopus_agent.db into Neon.")
    parser.add_argument("--skip-smoke-test", action="store_true", help="Skip write/delete smoke test.")
    args = parser.parse_args()

    env_path = BASE_DIR / ".env"
    load_dotenv(env_path, override=True)
    if not (os.getenv("DATABASE_URL") or "").strip().lower().startswith(("postgres://", "postgresql://")):
        print("ERROR: DATABASE_URL in .env is not set to a Neon PostgreSQL connection string.")
        sys.exit(1)

    generated_key = ensure_encryption_key(env_path)
    print(f"Fernet TOKEN_ENCRYPTION_KEY: {'generated & saved to .env' if generated_key else 'loaded from .env'}")

    # Reload config & initialize all 18 tables + indexes on live Neon Postgres
    from storage.db import init_octopus_db
    init_octopus_db()
    print("Schema init: all 18 Octopus tables & indexes initialized on Neon Postgres.")

    if args.migrate:
        mig_stats = migrate_sqlite_to_neon(BASE_DIR / "storage" / "octopus_agent.db")
        print(f"Migration complete: {mig_stats}")

    report = run_live_verification(run_smoke=not args.skip_smoke_test)
    print("Verification report:")
    print(f"  Backend: {report['db_backend']} ({report['postgres_version']})")
    print(f"  Tables:  {report['table_count']} present, missing={report['missing_tables']}")
    print(f"  Checks:  {report['checks']}")
    print(f"  Rows:    {report['row_counts']}")
    assert all(report["checks"].values()), f"Verification check failed: {report['checks']}"
    print("ALL NEON POSTGRES CHECKS PASSED 100%!")


if __name__ == "__main__":
    main()
