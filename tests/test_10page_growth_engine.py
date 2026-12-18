"""
Comprehensive verification tests for all 5 Octopus 10+ Page Growth & Anti-Ban Upgrades:
  1. Pool-Splitting & Wave-Staggered Fanout (10 pages -> 5 distinct stories, 75-150m Wave 2)
  2. Automatic Per-Page Warm-Up Ramp & Account Health Gate (2 -> 4 -> 6 -> 12/day)
  3. Automated First-Comment Debate Trigger (official Meta Graph API + topic rotation)
  4. +6h Meta Insights Fetcher & Winner Multiplication (Wave 3 auto-enqueue onto unpublished pages)
  5. Per-Page Sub-Angle Accent Color Override & Clean Source Attribution (`via @handle`)
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image

from processors.ai_enricher import AIEnricher
from publisher.meta_graph_api import MetaReelsPublisher
from renderers.carousel_brand_swapper import CarouselBrandSwapper
from renderers.niche_templates import get_template_for_niche
from scheduler.peak_scheduler import (
    PeakTimeScheduler,
    WAVE_MAX_GAP_MINUTES,
    WAVE_MIN_GAP_MINUTES,
    check_ist_pre_scan_gate,
    plan_pool_split_and_waves,
)
from storage.db import add_or_update_account, init_octopus_db, update_account_growth_settings
from storage.scheduler_db import (
    compute_account_warmup_policy,
    list_post_insights,
    list_wave_queue,
    to_iso,
    upsert_post_insight,
)


def _setup_isolated_db(tmp_path, monkeypatch):
    import config as cfg_mod
    import storage.db as db_mod
    import storage.db_driver as drv_mod
    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "growth_test.db")
    monkeypatch.setattr(cfg_mod.settings, "DATABASE_URL", "")
    monkeypatch.setattr(drv_mod, "_PG_POOL", None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    init_octopus_db()


def test_upgrade1_pool_splitting_10_pages_5_stories_and_wave_staggering():
    """10 pages + 5 scraped stories -> 5 distinct stories across 2-page pods with 75-150m Wave 2 jitter."""
    sub_angles = ["breaking_ai", "ai_tools", "robotics", "startups", "tech_clips"]
    colors = ["#CCFF00", "#00E5FF", "#FF6B00", "#A855F7", "#FFD600"]
    accounts = [
        {
            "id": f"tech_p{i:02d}",
            "handle": f"@tech_page_{i:02d}",
            "sub_angle": sub_angles[i // 2],
            "brand_color": colors[i // 2],
        }
        for i in range(10)
    ]
    candidates = [
        {"id": 100 + j, "shortcode": f"SC_STORY_{j}", "permalink": f"https://instagram.com/p/SC_STORY_{j}/"}
        for j in range(5)
    ]
    now = datetime(2026, 12, 12, 13, 0, tzinfo=timezone.utc)
    plan = plan_pool_split_and_waves(accounts, candidates, max_pages_per_post=2, now_utc=now, slot_seed="ai_tech|2026-12-12|18:15")

    assert len(plan) == 10
    wave1 = [p for p in plan if p["wave_number"] == 1]
    wave2 = [p for p in plan if p["wave_number"] == 2]
    assert len(wave1) == 5
    assert len(wave2) == 5
    # Wave 1 fires 5 DIFFERENT stories simultaneously (ZERO duplicates across Wave 1!)
    assert len({p["shortcode"] for p in wave1}) == 5
    assert all(p["delay_minutes"] == 0 and not p["reangle_hook"] for p in wave1)
    # Wave 2 fires 75..150 minutes later with re-angled hooks
    for p in wave2:
        assert WAVE_MIN_GAP_MINUTES <= p["delay_minutes"] <= WAVE_MAX_GAP_MINUTES
        assert p["reangle_hook"] is True
        assert p["scheduled_for"] == now + timedelta(minutes=p["delay_minutes"])


def test_upgrade2_automatic_warmup_ramp_and_health_gate():
    """Verifies automatic age-based ramp (2 -> 4 -> 6 -> 12/day) and warning/paused health gates."""
    now = datetime(2026, 12, 12, 8, 30, tzinfo=timezone.utc)  # 14:00 IST (active peak window)

    p_new = compute_account_warmup_policy(
        {"id": "p_new", "warmup_mode": "auto", "daily_quota": 12, "min_spacing_minutes": 60, "created_at": to_iso(now - timedelta(days=2))},
        now=now,
    )
    assert p_new["stage"] == "stage1_new" and p_new["daily_cap"] == 2 and p_new["min_spacing_minutes"] >= 300

    p_warm = compute_account_warmup_policy(
        {"id": "p_warm", "warmup_mode": "auto", "daily_quota": 12, "min_spacing_minutes": 60, "created_at": to_iso(now - timedelta(days=10))},
        now=now,
    )
    assert p_warm["stage"] == "stage2_warming" and p_warm["daily_cap"] == 4 and p_warm["min_spacing_minutes"] >= 180

    p_grow = compute_account_warmup_policy(
        {"id": "p_grow", "warmup_mode": "auto", "daily_quota": 12, "min_spacing_minutes": 60, "created_at": to_iso(now - timedelta(days=20))},
        now=now,
    )
    assert p_grow["stage"] == "stage3_growth" and p_grow["daily_cap"] == 6 and p_grow["min_spacing_minutes"] >= 120

    p_est = compute_account_warmup_policy(
        {"id": "p_est", "warmup_mode": "established", "daily_quota": 10, "min_spacing_minutes": 60, "created_at": to_iso(now - timedelta(days=1))},
        now=now,
    )
    assert p_est["stage"] == "stage4_established" and p_est["daily_cap"] == 10

    p_warn = compute_account_warmup_policy({"id": "p_warn", "account_health_status": "warning", "daily_quota": 12}, now=now)
    assert p_warn["eligible"] is True and p_warn["daily_cap"] == 2 and p_warn["min_spacing_minutes"] == 240

    gate_paused = check_ist_pre_scan_gate(
        account={"id": "p_pause", "account_health_status": "paused"},
        now_utc=now,
        live_meta_check=False,
    )
    assert gate_paused["eligible"] is False
    assert "paused" in gate_paused["reason"].lower()


def test_upgrade3_first_comment_generator_and_meta_api():
    """Verifies topic-aware first-comment debate trigger and official Meta Graph API call."""
    c1 = AIEnricher.generate_first_comment_prompt("OpenAI GPT-7 teased by Sam Altman", "", "ai_tech", "@cult_information")
    c2 = AIEnricher.generate_first_comment_prompt("Tesla Optimus humanoid robot factory test", "", "ai_tech", "@nova.signal")
    assert c1 and "?" in c1
    assert c2 and "?" in c2
    assert c1 != c2

    pub = MetaReelsPublisher(ig_user_id="178414000001", access_token="EAAG_TEST_TOKEN")
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {"id": "180999888777"}
    with patch("publisher.meta_graph_api.requests.post", return_value=mock_resp) as m_post:
        res = pub.post_first_comment("179000111222", c1, dry_run=False)
    assert res["success"] is True
    assert res["comment_id"] == "180999888777"
    assert "/179000111222/comments" in m_post.call_args[0][0]


def test_upgrade4_wave_staggering_first_comment_and_winner_multiplication(tmp_path, monkeypatch):
    """
    End-to-end test:
      - Live 2-page publish fires Page 1 immediately (+ first comment + insights row) and enqueues Page 2 into Wave 2.
      - +6h Winner Multiplication detects Page 1's viral metrics (1.8% sends/reach) and enqueues Wave 3 onto Page 3!
      - Skips paused Page 4 automatically.
    """
    _setup_isolated_db(tmp_path, monkeypatch)
    for aid, handle, color, health in [
        ("p1_hero", "@cult_information", "#CCFF00", "green"),
        ("p2_wave2", "@nova.signal", "#00E5FF", "green"),
        ("p3_winner", "@tech.pulse", "#FF6B00", "green"),
        ("p4_paused", "@paused.page", "#A855F7", "paused"),
    ]:
        add_or_update_account({
            "id": aid,
            "handle": handle,
            "display_name": aid.upper(),
            "niche": "AI & Tech",
            "niche_id": "ai_tech",
            "ig_user_id": f"178414000{aid}",
            "access_token": f"EAAG_LIVE_TEST_TOKEN_VALID_{aid}_999999",
            "brand_color": color,
            "warmup_mode": "established",
            "account_health_status": health,
            "daily_quota": 8,
            "min_spacing_minutes": 60,
        })

    sched = PeakTimeScheduler(dry_run=False)
    tasks = [
        {
            "account_id": "p1_hero",
            "handle": "@cult_information",
            "shortcode": "WIN_SC_99",
            "candidate_id": 77,
            "content_lane": "REEL",
            "reel_path": str(tmp_path / "r1.mp4"),
            "caption": "GPT-7 breaking update",
            "first_comment": "Would you switch your daily AI workflow to this?",
        },
        {
            "account_id": "p2_wave2",
            "handle": "@nova.signal",
            "shortcode": "WIN_SC_99",
            "candidate_id": 77,
            "content_lane": "REEL",
            "reel_path": str(tmp_path / "r2.mp4"),
            "caption": "GPT-7 second wave",
            "first_comment": "Real leap or hype?",
        },
    ]

    with patch.object(MetaReelsPublisher, "preflight_token_check", return_value={"valid": True}), \
         patch.object(MetaReelsPublisher, "publish_reel", return_value={"status": "success", "id": "media_win_001"}), \
         patch.object(MetaReelsPublisher, "post_first_comment", return_value={"success": True, "comment_id": "cm_01"}) as m_fc:
        pub_res = sched.execute_plugin_multipage_publish(
            slot_run_id=12,
            run={"niche_id": "ai_tech", "reel_id": "slot_12_WIN_SC_99", "candidate_id": 77},
            payload={"shortcode": "WIN_SC_99", "tasks": tasks},
            dry_run=False,
            use_wave_staggering=True,
        )

    assert pub_res["successful_posts_count"] == 1
    assert pub_res["waves_enqueued"] == 1
    assert pub_res["first_comments_posted"] == 1
    assert m_fc.call_count == 1

    # Confirm Wave 2 was enqueued for p2_wave2 (75-150m in the future)
    q_before = list_wave_queue(niche_id="ai_tech")
    assert len(q_before) == 1
    assert q_before[0]["account_id"] == "p2_wave2"
    assert q_before[0]["wave_number"] == 2

    # Simulate +8 hours later: evaluate_winner_multiplication fetches viral metrics for media_win_001
    future_now = datetime.now(timezone.utc) + timedelta(hours=8)
    eval_res = sched.evaluate_winner_multiplication(
        now=future_now,
        min_age_hours=6.0,
        insights_fetcher=lambda acc, mid, mtype: {
            "success": True,
            "reach": 5000,
            "shares": 90,   # 1.8% sends/reach -> PROVEN WINNER!
            "saved": 140,   # 2.8% saves/reach
            "likes": 420,
            "comments": 35,
        },
    )
    assert eval_res["checked"] == 1
    assert eval_res["winners_found"] == 1
    # p3_winner gets Wave 3; p2_wave2 already in wave_queue (UNIQUE(shortcode, account_id) deduplicates!); p4_paused is skipped!
    q_after = list_wave_queue(niche_id="ai_tech")
    queued_accounts = {row["account_id"] for row in q_after}
    assert "p3_winner" in queued_accounts
    assert "p4_paused" not in queued_accounts
    winners = list_post_insights(niche_id="ai_tech", winners_only=True)
    assert len(winners) == 1 and winners[0]["winner_multiplied"] == 1


def test_upgrade5_per_page_accent_color_and_source_credit(tmp_path):
    """Verifies per-page brand_color override (#00E5FF Cyan) on Carousels & clean `via @source` caption credit."""
    cap = AIEnricher.build_anti_spam_caption(
        body_text="evolving.aiOpenAI announced a major leap in reasoning efficiency today. Drop your thoughts below!",
        account_handle="@nova.signal",
        niche_id="ai_tech",
        story_key="story_1",
        source_username="evolving.ai",
        include_source_credit=True,
    )
    assert "via @evolving.ai" in cap
    assert "drop your thoughts" not in cap.lower()
    assert "#novasignal" in cap.lower()
    assert cap.splitlines()[-1].count("#") <= 5

    # Render a dark slide with a Cyan (#00E5FF) page brand_color -> confirm swapper emits #00E5FF accent!
    img_path = tmp_path / "dark_slide.jpg"
    Image.fromarray(np.zeros((1080, 1080, 3), dtype=np.uint8)).save(img_path, format="JPEG")
    swapper = CarouselBrandSwapper(output_dir=tmp_path)
    res = swapper.process_carousel_for_account(
        slide_paths=[str(img_path)],
        account={"id": "acc_cyan", "handle": "@ai.tools.lab", "middle_brand_name": "AI TOOLS LAB", "brand_color": "#00E5FF", "niche_id": "ai_tech"},
        task_id="t_cyan",
        template=get_template_for_niche("ai_tech"),
        use_remote_vision=False,
        export_pdf=False,
    )
    assert res["success"] is True
    assert res["accent_color"] == "#00E5FF"
    # Verify actual cyan pixels (high B & G, low R) were stamped in top-right @handle!
    out_rgb = np.array(Image.open(res["slides"][0]["filepath"]).convert("RGB"))
    tr = out_rgb[:120, 720:]
    cyan_px = ((tr[:, :, 2] > 180) & (tr[:, :, 1] > 180) & (tr[:, :, 0] < 80)).sum()
    assert int(cyan_px) > 40


def test_24_7_autonomous_carousel_dict_slides_and_live_publish(tmp_path, monkeypatch):
    """Verifies 24/7 scheduler prepares dict slides from ContentHarvester and publishes Carousels + Stories accurately."""
    import config as cfg_mod
    from scrapers.content_harvester import ContentHarvester

    _setup_isolated_db(tmp_path, monkeypatch)
    monkeypatch.setattr(cfg_mod.settings, "OUTPUT_DIR", tmp_path / "out")
    monkeypatch.setattr(cfg_mod.settings, "PUBLIC_BASE_URL", "https://cult-octopus-agent.onrender.com")

    add_or_update_account({
        "id": "cultunofficial2026",
        "handle": "@cultunofficial2026",
        "display_name": "CULTUNOFFICIAL2026",
        "niche": "AI & Tech",
        "niche_id": "ai_tech",
        "ig_user_id": "17841440377635696",
        "access_token": "EAAG_LIVE_TEST_TOKEN_VALID_999999",
        "brand_color": "#CCFF00",
        "warmup_mode": "established",
        "account_health_status": "green",
        "daily_quota": 8,
    })

    s1 = tmp_path / "raw_1.jpg"
    s2 = tmp_path / "raw_2.jpg"
    Image.fromarray(np.zeros((1350, 1080, 3), dtype=np.uint8)).save(s1, format="JPEG")
    Image.fromarray(np.zeros((1350, 1080, 3), dtype=np.uint8)).save(s2, format="JPEG")

    sched = PeakTimeScheduler(dry_run=False)
    mock_dl = {
        "media_kind": "carousel",
        "filepath": str(s1),
        "slides": [
            {"index": 0, "type": "image", "filepath": str(s1), "url": "https://cdn.example.com/1.jpg"},
            {"index": 1, "type": "image", "filepath": str(s2), "url": "https://cdn.example.com/2.jpg"},
        ],
        "description": "Anthropic shipped new Claude coding agents.",
    }
    cluster = {"niche": {"id": "ai_tech", "name": "Tech & AI"}, "accounts": [{
        "id": "cultunofficial2026", "handle": "@cultunofficial2026", "display_name": "CULTUNOFFICIAL2026", "niche_id": "ai_tech"
    }]}
    cand = {"id": 55, "niche_id": "ai_tech", "shortcode": "AUTOCAR55", "permalink": "https://instagram.com/p/AUTOCAR55/", "media_type": "CAROUSEL_ALBUM"}

    with patch.object(ContentHarvester, "download_media_3tier", return_value=mock_dl):
        prep = sched.prepare_plugin_multipage_tasks(99, cand, cluster, ["cultunofficial2026"])

    assert prep["success"] is True
    assert prep["content_lane"] == "POST"
    assert len(prep["tasks"]) == 1 and len(prep["tasks"][0]["slide_paths"]) == 2

    with patch.object(MetaReelsPublisher, "preflight_token_check", return_value={"valid": True}), \
         patch.object(MetaReelsPublisher, "publish_carousel", return_value={"success": True, "media_id": "180000111222", "permalink": "https://www.instagram.com/p/LIVE55/"}) as m_car, \
         patch.object(MetaReelsPublisher, "publish_photo_story", return_value={"success": True, "media_id": "180000999888"}) as m_st, \
         patch.object(MetaReelsPublisher, "post_first_comment", return_value={"success": True, "comment_id": "c_55"}):
        pub_res = sched.execute_plugin_multipage_publish(
            slot_run_id=99,
            run={"niche_id": "ai_tech", "reel_id": prep["reel_id"], "candidate_id": 55},
            payload=prep,
            dry_run=False,
        )

    assert pub_res["successful_posts_count"] == 1
    assert isinstance(m_car.call_args.kwargs["slides"][0], dict)
    assert m_car.call_args.kwargs["slides"][0]["url"].startswith("https://cult-octopus-agent.onrender.com/output/")
    assert m_st.call_count == 1


def test_next_ist_peak_open_and_empty_pool_offpeak_prepare(tmp_path, monkeypatch):
    """
    Verifies two 24/7 autonomy fixes:
      1. Boot/harvest during off-peak gap (12:28 IST) or night blackout (23:22 IST) queues
         harvest:window_open_retry at the exact next IST peak open (+45s) instead of waiting 5h.
      2. prepare_slot running at T-30m (12:14 IST, inside 11:30-12:30 off-peak gap) for a live
         12:40 IST peak slot with an empty pool harvests cleanly instead of skipping the slot.
    """
    from zoneinfo import ZoneInfo
    import config as cfg_mod
    from scheduler.peak_scheduler import next_ist_peak_open_utc
    from storage.db import add_monitored_source, create_or_update_niche
    from storage.scheduler_db import create_slot_run, get_slot_run, init_scheduler_tables

    _setup_isolated_db(tmp_path, monkeypatch)
    init_scheduler_tables()
    monkeypatch.setattr(cfg_mod.settings, "DATA_DIR", tmp_path)

    ist = ZoneInfo("Asia/Kolkata")
    # 12:28 IST off-peak gap -> opens at 12:30:45 IST same day
    dt_gap = datetime(2026, 12, 18, 12, 28, tzinfo=ist).astimezone(timezone.utc)
    open_lunch = next_ist_peak_open_utc(dt_gap).astimezone(ist)
    assert (open_lunch.hour, open_lunch.minute, open_lunch.second) == (12, 30, 45)

    # 23:22 IST night blackout -> opens at 08:30:45 IST next day
    dt_night = datetime(2026, 12, 17, 23, 22, tzinfo=ist).astimezone(timezone.utc)
    open_morning = next_ist_peak_open_utc(dt_night).astimezone(ist)
    assert open_morning.day == 18 and (open_morning.hour, open_morning.minute, open_morning.second) == (8, 30, 45)

    create_or_update_niche({
        "id": "ai_tech", "name": "Tech & AI", "description": "Tech",
        "brand_color": "#CCFF00", "avatar_icon": "💡", "default_hashtags": "#ai #tech",
    })
    add_or_update_account({
        "id": "cultunofficial2026", "handle": "@cultunofficial2026", "display_name": "CULTUNOFFICIAL2026",
        "niche": "Tech & AI", "niche_id": "ai_tech", "ig_user_id": "17841440377635696",
        "access_token": "EAAG_LIVE_TEST_TOKEN_VALID_999999", "brand_color": "#CCFF00",
    })
    add_monitored_source("instagram_handle", "technology", "ai_tech")

    fake_sched_engine = MagicMock()
    fake_sched_engine.running = True
    sched = PeakTimeScheduler(dry_run=False)
    sched.scheduler = fake_sched_engine

    # 12:28 IST gated harvest must schedule harvest:window_open_retry
    with patch("storage.scheduler_db.utcnow", return_value=dt_gap), \
         patch("scheduler.peak_scheduler.utcnow", return_value=dt_gap):
        res = sched.harvest_all_eligible_niches(force=False)
    assert res["status"] == "gated"
    assert any(c.kwargs.get("id") == "harvest:window_open_retry" for c in fake_sched_engine.add_job.call_args_list)

    # 12:14 IST prepare_slot for 12:44 IST peak slot must trigger batched harvest via check_window_at=12:44 IST
    prep_now = datetime(2026, 12, 18, 12, 14, tzinfo=ist).astimezone(timezone.utc)
    slot_dt = datetime(2026, 12, 18, 12, 44, tzinfo=ist).astimezone(timezone.utc)
    run = create_slot_run("ai_tech", "12:40", "2026-12-18", slot_dt, dry_run=False)

    fake_builder = MagicMock(return_value="slot_r1")
    sched._media_builder = fake_builder
    called_windows = []

    def _fake_batch_harvest(force=False, check_window_at=None):
        called_windows.append(check_window_at)
        from storage.scheduler_db import upsert_candidate
        upsert_candidate({
            "niche_id": "ai_tech", "source_handle": "technology", "shortcode": "TECH_OFFPEAK_1",
            "permalink": "https://www.instagram.com/p/TECH_OFFPEAK_1/", "caption": "Claude AI update #ai #tech",
            "posted_at": to_iso(prep_now - timedelta(hours=2)), "like_count": 5000, "comments_count": 120,
            "source_followers": 100000, "media_type": "CAROUSEL_ALBUM",
        })
        sched.scorer.score_niche("ai_tech", now=prep_now)
        return {"status": "success", "apify_cost_usd": 0.0027}

    sched.scorer.use_llm = False
    with patch.object(sched, "harvest_all_eligible_niches", side_effect=_fake_batch_harvest), \
         patch.object(sched.fanout, "prepare_broadcast", return_value={"success": True, "tasks": [{"account_id": "cultunofficial2026"}]}):
        out_run = sched.prepare_slot(run["id"], now=prep_now)

    assert len(called_windows) == 1 and called_windows[0] == slot_dt
    assert out_run["status"] in ("READY", "AWAITING_APPROVAL", "APPROVED")
    assert out_run["candidate_id"] is not None


def test_source_scrape_now_routes_carousel_through_plugin_pipeline(tmp_path, monkeypatch):
    """
    Verifies POST /api/instagram/scrape-now (source-card `⚡ Scrape` button) scores scraped items
    into reel_candidates and executes PeakTimeScheduler.run_slot_now with candidate_id & auto_publish.
    """
    from fastapi.testclient import TestClient
    import config as cfg_mod
    import server as srv_mod
    from scrapers.apify_harvester import ApifyBatchedHarvester
    from storage.db import add_monitored_source, create_or_update_niche
    from storage.scheduler_db import get_candidates, init_scheduler_tables

    _setup_isolated_db(tmp_path, monkeypatch)
    init_scheduler_tables()
    monkeypatch.setattr(cfg_mod.settings, "DASHBOARD_API_KEY", "")
    monkeypatch.setenv("OCTOPUS_LIVE_POSTING", "true")

    create_or_update_niche({
        "id": "ai_tech", "name": "Tech & AI", "description": "Tech",
        "brand_color": "#CCFF00", "plugin_id": "tech_ai_informative_cult",
    })
    add_or_update_account({
        "id": "cultunofficial2026", "handle": "@cultunofficial2026", "display_name": "CULTUNOFFICIAL2026",
        "niche": "Tech & AI", "niche_id": "ai_tech", "ig_user_id": "17841440377635696",
        "access_token": "EAAG_LIVE_TEST_TOKEN_VALID_999999", "brand_color": "#CCFF00",
    })
    add_monitored_source("instagram_handle", "technology", "ai_tech")

    fake_scan = {
        "status": "success",
        "items": [{
            "shortCode": "DhScrapeTest1",
            "url": "https://www.instagram.com/p/DhScrapeTest1/",
            "ownerUsername": "technology",
            "caption": "Anthropic Claude voice update #ai #tech",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "likesCount": 4200,
            "commentsCount": 85,
            "media_type": "CAROUSEL_ALBUM",
            "post_type": "Sidecar",
        }],
    }
    captured = {}

    def _fake_run_slot_now(niche_id, dry_run=True, background=True, candidate_id=None, target_account_id=None, auto_publish=True):
        captured.update({
            "niche_id": niche_id,
            "dry_run": dry_run,
            "background": background,
            "candidate_id": candidate_id,
            "auto_publish": auto_publish,
        })
        return {"id": 1, "status": "DONE"}

    sched = srv_mod.get_peak_scheduler()
    with patch.object(ApifyBatchedHarvester, "is_configured", new=True), \
         patch.object(ApifyBatchedHarvester, "scan_handles_batched", return_value=fake_scan), \
         patch.object(sched, "run_slot_now", side_effect=_fake_run_slot_now):
        client = TestClient(srv_mod.app)
        resp = client.post("/api/instagram/scrape-now", json={
            "handle": "technology",
            "category": "ai_tech",
            "auto_publish": True,
            "dry_run": False,
        })

    assert resp.status_code == 200
    assert captured["niche_id"] == "ai_tech"
    assert captured["dry_run"] is False
    assert captured["auto_publish"] is True
    assert captured["candidate_id"] is not None
    cands = get_candidates("ai_tech", statuses=["SCORED", "DISCOVERED"], limit=10)
    assert any(c["shortcode"] == "DhScrapeTest1" for c in cands)



