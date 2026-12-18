from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from PIL import Image

from processors.reel_scorer import ReelScorer, classify_content_lane
from scheduler.peak_scheduler import (
    HARVEST_INTERVAL_MINUTES,
    PeakTimeScheduler,
    check_ist_pre_scan_gate,
)
from scrapers.apify_harvester import ApifyCooldownGuard
from storage.scheduler_db import (
    DEFAULT_SLOT_TIMES,
    MAX_POSTS_PER_ACCOUNT_PER_DAY,
    get_slot_content_lane,
)


def test_5h_harvest_interval_and_270m_cooldown():
    assert HARVEST_INTERVAL_MINUTES == 300
    guard = ApifyCooldownGuard()
    assert guard.min_interval_seconds == 270 * 60


def test_12_dual_lane_ist_slots_are_100_percent_peak_safe():
    assert MAX_POSTS_PER_ACCOUNT_PER_DAY == 12
    assert len(DEFAULT_SLOT_TIMES) == 12
    lanes = [get_slot_content_lane(t, DEFAULT_SLOT_TIMES) for t in DEFAULT_SLOT_TIMES]
    assert lanes.count("REEL") == 6
    assert lanes.count("POST") == 6

    ist = ZoneInfo("Asia/Kolkata")
    for slot_time in DEFAULT_SLOT_TIMES:
        hh, mm = (int(x) for x in slot_time.split(":"))
        dt_utc = datetime(2026, 12, 12, hh, mm, tzinfo=ist).astimezone(timezone.utc)
        gate = check_ist_pre_scan_gate(now_utc=dt_utc)
        assert gate["eligible"] is True, f"Slot {slot_time} IST violated IST gate: {gate}"


def test_dual_lane_scorer_accepts_posts_and_reels_and_fills_12_slots(tmp_path, monkeypatch):
    import config as cfg_mod
    import storage.db as db
    import storage.db_driver as drv_mod
    from storage.scheduler_db import init_scheduler_tables, upsert_candidate

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(cfg_mod.settings, "DATABASE_URL", "")
    monkeypatch.setattr(drv_mod, "_PG_POOL", None)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "dual_lane.db")
    db.init_octopus_db()
    init_scheduler_tables()

    db.create_or_update_niche({
        "id": "ai_tech",
        "name": "Cult Information",
        "description": "AI robotics science breakthroughs",
        "default_hashtags": "#ai #tech #robotics",
        "plugin_id": "tech_ai_informative_cult",
    })

    scorer = ReelScorer(use_llm=False)
    now = datetime.now(timezone.utc)

    # Confirm both CAROUSEL_ALBUM, IMAGE, and VIDEO pass quality_gate
    for mt in ("VIDEO", "CAROUSEL_ALBUM", "IMAGE"):
        q, reason = scorer.quality_gate({"media_type": mt, "caption": "AI robot launch", "shortcode": f"sc_{mt}"})
        assert q == 100.0 and reason is None

    # Seed 20 scraped candidates across 5 sources (10 REEL + 10 POST)
    sources = ["technology", "evolving.ai", "theaifocus", "artificialintelligenceee", "openai_news"]
    for i in range(20):
        is_post = (i % 2 == 1)
        upsert_candidate({
            "niche_id": "ai_tech",
            "source_handle": sources[i % len(sources)],
            "shortcode": f"sc_{i:02d}",
            "permalink": f"https://www.instagram.com/p/sc_{i:02d}/",
            "caption": f"Major AI robotics breakthrough #{i}",
            "posted_at": (now - timedelta(hours=2 + (i % 6))).isoformat(),
            "like_count": 5000 + i * 300,
            "comments_count": 120 + i * 5,
            "source_followers": 200000,
            "media_type": "CAROUSEL_ALBUM" if is_post else "VIDEO",
        })

    scored = scorer.score_niche("ai_tech", now=now)
    assert scored == 20

    sched = {"min_score": 30, "source_diversity": True, "evergreen_fallback": True}

    # Even if ALL 5 sources were already used earlier today, soft diversity still ranks candidates for slots 6..12!
    with patch("processors.reel_scorer.sources_used_today", return_value=set(sources)):
        top_post = scorer.rank_for_slot("ai_tech", sched, now=now, preferred_lane="POST", top_n=5)
        top_reel = scorer.rank_for_slot("ai_tech", sched, now=now, preferred_lane="REEL", top_n=5)

    assert len(top_post) == 5
    assert classify_content_lane(top_post[0]["media_type"]) == "POST"
    assert len(top_reel) == 5
    assert classify_content_lane(top_reel[0]["media_type"]) == "REEL"


def test_sorted_multipage_plugin_editing_and_zero_leak_multiplication(tmp_path, monkeypatch):
    import config as cfg_mod
    import storage.db as db
    import storage.db_driver as drv_mod
    from config import settings
    from storage.scheduler_db import create_slot_run, init_scheduler_tables, upsert_candidate

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(cfg_mod.settings, "DATABASE_URL", "")
    monkeypatch.setattr(drv_mod, "_PG_POOL", None)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "multipage.db")
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)
    db.init_octopus_db()
    init_scheduler_tables()

    db.create_or_update_niche({
        "id": "ai_tech",
        "name": "Cult Information",
        "brand_color": "#CCFF00",
        "plugin_id": "tech_ai_informative_cult",
    })

    # Connect 3 distinct destination Tech pages
    pages = [
        ("cult_information", "@cult_information", "Cult Information", "CULT INFORMATION"),
        ("nova_signal", "@nova.signal", "Nova Signal", "NOVA SIGNAL"),
        ("tech_pulse", "@tech.pulse", "Tech Pulse", "TECH PULSE"),
    ]
    for pid, handle, disp, mid in pages:
        db.add_or_update_account({
            "id": pid,
            "handle": handle,
            "display_name": disp,
            "middle_brand_name": mid,
            "niche": "Cult Information",
            "niche_id": "ai_tech",
            "ig_user_id": f"1784140000{pid[:3]}",
            "access_token": "EAAG_valid_dummy_token_12345678901234567890",
            "is_active": 1,
        })

    # Create 2 synthetic source carousel slides
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    s1 = raw_dir / "slide_1.jpg"
    s2 = raw_dir / "slide_2.jpg"
    Image.new("RGB", (1080, 1440), (15, 18, 25)).save(s1, format="JPEG")
    Image.new("RGB", (1080, 1440), (18, 22, 30)).save(s2, format="JPEG")

    now = datetime.now(timezone.utc)
    upsert_candidate({
        "niche_id": "ai_tech",
        "source_handle": "technology",
        "shortcode": "DgMultiTest1",
        "permalink": "https://www.instagram.com/p/DgMultiTest1/",
        "caption": "OpenAI unveils next-gen autonomous robotics model.",
        "posted_at": (now - timedelta(hours=1)).isoformat(),
        "like_count": 25000,
        "comments_count": 400,
        "source_followers": 500000,
        "media_type": "CAROUSEL_ALBUM",
    })

    sched = PeakTimeScheduler(dry_run=True)
    sched.scorer.use_llm = False
    sched.scorer.score_niche("ai_tech", now=now)

    # Create a POST slot (09:55 IST) and verify sorted per-page plugin editing across all 3 pages
    run = create_slot_run("ai_tech", "09:55", now.date().isoformat(), now, dry_run=True)

    fake_dl = {
        "filepath": str(s1),
        "slide_paths": [str(s1), str(s2)],
        "description": "OpenAI unveils next-gen autonomous robotics model.",
    }
    with patch("scrapers.content_harvester.ContentHarvester.download_media_3tier", return_value=fake_dl):
        prepared = sched.prepare_slot(run["id"], now=now)

    assert prepared["status"] == "APPROVED"
    assert prepared["accounts_total"] == 3

    import json
    payload = json.loads(prepared["prepared_payload"])
    assert payload["execution_mode"] == "plugin_multipage"
    assert payload["content_lane"] == "POST"
    tasks = payload["tasks"]
    assert len(tasks) == 3

    # Verify each page has its own isolated directory, unique handle in caption, and 4:5 (1080x1350) compliant slides!
    seen_dirs = set()
    for t in tasks:
        out_dir = Path(t["output_dir"])
        assert out_dir.exists()
        assert str(out_dir) not in seen_dirs
        seen_dirs.add(str(out_dir))
        assert len(t["slide_paths"]) >= 1
        with Image.open(t["slide_paths"][0]) as im:
            assert im.size == (1080, 1350)
        # Zero cross-page handle leak!
        assert t["handle"].lstrip("@").lower() in t["caption"].lower()
        if t["account_id"] != "cult_information":
            assert "@cult_information" not in t["caption"].lower()

    # Dry-run publish all 3 pages cleanly
    finished = sched.publish_slot(run["id"], now=now)
    assert finished["status"] == "DONE"
    assert finished["accounts_posted"] == 3
    assert finished["accounts_skipped"] == 0


def test_last_slide_promo_detector_drops_promo_and_keeps_real_photos():
    import numpy as np
    from PIL import ImageDraw
    from processors.slide_vision_architect import detect_local_promo_outro_card, is_promo_cta_text

    # Promo CTA text patterns
    assert is_promo_cta_text("Subscribe now to our free AI newsletter — link in bio!") is True
    assert is_promo_cta_text("Use code TECH20 for 20% off — shop now") is True
    assert is_promo_cta_text("Andrew Garfield plays Sam Altman in Artificial") is False

    # Layer-3 offline CV promo card: dark flat card with centered text block -> True
    promo_im = Image.new("RGB", (1080, 1350), (14, 16, 20))
    d = ImageDraw.Draw(promo_im)
    d.rectangle([220, 520, 860, 580], fill=(255, 255, 255))
    d.rectangle([260, 620, 820, 670], fill=(204, 255, 0))
    is_p, _ = detect_local_promo_outro_card(np.array(promo_im))
    assert is_p is True

    # Photographic texture gradient -> NEVER false-dropped
    rng = np.random.default_rng(42)
    photo_rgb = rng.integers(30, 220, size=(1350, 1080, 3), dtype=np.uint8)
    is_p_photo, _ = detect_local_promo_outro_card(photo_rgb)
    assert is_p_photo is False


def test_telegram_bot_blocks_duplicate_session_execution():
    from bot.octopus_telegram_bot import OctopusTelegramBot

    bot = OctopusTelegramBot(bot_token="", chat_id="")
    bot._executed_sessions.add("sess_dup_01")
    res = bot.handle_execution(session_id="sess_dup_01", niche_id="girls_dance", target="all", dry_run=True)
    assert res["step"] == "already_executing"


def test_inner_photo_slide_colored_text_recolors_to_theme_while_keeping_white():
    import numpy as np
    from PIL import ImageDraw, ImageFont
    from renderers.carousel_brand_swapper import CarouselBrandSwapper

    # Synthetic photographic inner slide (bright mid-gray noisy photo background) with white text + blue text
    rng = np.random.default_rng(7)
    arr = rng.integers(90, 145, size=(1350, 1080, 3), dtype=np.uint8)
    im = Image.fromarray(arr)
    d = ImageDraw.Draw(im)
    f = ImageFont.truetype("assets/fonts/Roboto-Black.ttf", 52)
    d.text((540, 560), "WHITE TITLE", font=f, fill=(255, 255, 255), anchor="mm")
    d.text((540, 720), "MIRA MURATI", font=f, fill=(55, 165, 250), anchor="mm")

    swapper = CarouselBrandSwapper()
    before = np.array(im)
    after = swapper._retheme_accents_to_target(before, target_hex="#CCFF00", slide_index=2)

    # Blue text region around y=690..750 should now have Electric Lime pixels (high G > 170, low B < 90)
    blue_band_after = after[690:755, 320:760]
    lime_pixels = int(((blue_band_after[:, :, 1] > 165) & (blue_band_after[:, :, 0] > 120) & (blue_band_after[:, :, 2] < 95)).sum())
    assert lime_pixels > 500, f"Expected blue text to convert to Electric Lime, got only {lime_pixels} lime pixels"

    # White text region around y=530..590 must remain white (zero lime conversion)
    white_band_after = after[530:595, 320:760]
    white_lime = int(((white_band_after[:, :, 1] > 165) & (white_band_after[:, :, 2] < 95)).sum())
    assert white_lime == 0



