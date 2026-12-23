"""
End-to-end verification tests for:
  1. Cache-isolation fix on GET /api/niches/{niche_id}/cluster (no masked token poisoning!)
  2. Masked-token protection in POST /api/accounts & GET /api/accounts?niche=clubbing filtering
  3. Niche logo upload + Neon DB base64 persistence + auto-hydration after disk wipe
  4. PartyCultureNichePlugin real FFmpeg 9:16 logo-on-reel placement (top_right & bottom_left)
  5. Multi-Account 1-to-All broadcast across 3 attached Meta Graph API accounts on Parties (`clubbing`)
"""
import base64
import io
import subprocess
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from fastapi.testclient import TestClient
from PIL import Image


def _setup_isolated_db(tmp_path, monkeypatch):
    import config as cfg_mod
    import storage.db as db_mod
    import storage.db_driver as drv_mod
    from storage.scheduler_db import init_scheduler_tables

    monkeypatch.setattr(db_mod, "DB_PATH", tmp_path / "party_multi.db")
    monkeypatch.setattr(cfg_mod.settings, "DATABASE_URL", "")
    monkeypatch.setattr(cfg_mod.settings, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(cfg_mod.settings, "ASSETS_DIR", tmp_path / "assets")
    monkeypatch.setattr(cfg_mod.settings, "DASHBOARD_API_KEY", "")
    monkeypatch.setattr(cfg_mod.settings, "PUBLIC_BASE_URL", "https://cult-octopus-agent.onrender.com")
    monkeypatch.setattr(drv_mod, "_PG_POOL", None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)
    (tmp_path / "assets" / "logos").mkdir(parents=True, exist_ok=True)
    db_mod.invalidate_dashboard_cache()
    db_mod.init_octopus_db()
    init_scheduler_tables()


def _make_sample_logo_png(color_rgb=(255, 0, 127)) -> bytes:
    im = Image.new("RGBA", (180, 180), color_rgb + (255,))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_sample_vertical_mp4(dest: Path) -> Path:
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "color=c=0x101018:s=540x960:d=1.2:r=24",
        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
        "-t", "1.2",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        str(dest),
    ]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    assert res.returncode == 0 and dest.exists(), res.stderr.decode("utf-8", "ignore")[-300:]
    return dest


def test_cluster_cache_isolation_token_protection_and_niche_filter(tmp_path, monkeypatch):
    import server as srv_mod
    from storage.db import add_or_update_account, get_account_by_id, get_niche_cluster

    _setup_isolated_db(tmp_path, monkeypatch)
    real_tok = "EAAG_REAL_SYSTEM_USER_TOKEN_1234567890_ABCDEFGH_987654321"
    add_or_update_account({
        "id": "party_page_1",
        "handle": "@party.culture.one",
        "display_name": "Party Culture One",
        "niche": "Parties",
        "niche_id": "clubbing",
        "ig_user_id": "178414000011111",
        "access_token": real_tok,
        "is_active": 1,
    })

    client = TestClient(srv_mod.app)

    # 1. Calling HTTP /cluster must mask HTTP payload WITHOUT poisoning cached backend cluster!
    r_cl = client.get("/api/niches/clubbing/cluster")
    assert r_cl.status_code == 200
    http_acc = r_cl.json()["accounts"][0]
    assert "****" in http_acc["access_token"]
    assert http_acc["has_token"] is True
    assert http_acc["is_live"] is True

    cached_backend = get_niche_cluster("clubbing")
    assert cached_backend["accounts"][0]["access_token"] == real_tok

    # 2. Sending masked token back to POST /api/accounts must preserve real DB token!
    with patch.object(srv_mod.get_peak_scheduler(), "ensure_niche_armed", return_value={"armed": True}), \
         patch.object(srv_mod.swarm_coordinator, "refresh_agents", return_value=None):
        r_save = client.post("/api/accounts", json={
            "id": "party_page_1",
            "handle": "@party.culture.one",
            "display_name": "Party Culture One Updated",
            "niche": "Parties",
            "niche_id": "clubbing",
            "ig_user_id": "178414000011111",
            "access_token": http_acc["access_token"],
        })
    assert r_save.status_code == 200
    assert get_account_by_id("party_page_1")["access_token"] == real_tok

    # 3. GET /api/accounts?niche=clubbing matches by niche_id AND display name
    r_accs = client.get("/api/accounts?niche=clubbing")
    assert r_accs.status_code == 200
    ids = [a["id"] for a in r_accs.json()]
    assert "party_page_1" in ids


def test_party_logo_upload_hydration_and_exact_reel_placement(tmp_path, monkeypatch):
    import server as srv_mod
    from processors.niche_plugin_base import get_niche_plugin
    from renderers.niche_templates import get_template_for_niche
    from storage.db import hydrate_niche_logo_path, save_niche_automation_config

    _setup_isolated_db(tmp_path, monkeypatch)
    client = TestClient(srv_mod.app)

    # Upload bright pink logo PNG for `clubbing` (Parties)
    pink_png = _make_sample_logo_png((255, 0, 127))
    b64_payload = "data:image/png;base64," + base64.b64encode(pink_png).decode("ascii")
    r_up = client.post("/api/niches/clubbing/logo", json={"image_base64": b64_payload})
    assert r_up.status_code == 200
    saved_logo = Path(r_up.json()["logo_path"])
    assert saved_logo.exists()

    # Simulate Render ephemeral disk wipe -> hydrate_niche_logo_path must restore from DB!
    saved_logo.unlink()
    assert not saved_logo.exists()
    restored = hydrate_niche_logo_path("clubbing")
    assert restored and Path(restored).exists()

    # GET /api/niches/clubbing/logo serves the restored PNG cleanly
    r_get = client.get("/api/niches/clubbing/logo")
    assert r_get.status_code == 200 and r_get.headers["content-type"].startswith("image/png")

    # Save exact logo position `bottom_left` in automation_config and render a real 9:16 MP4
    save_niche_automation_config("clubbing", {
        "logo_position": "bottom_left",
        "logo_size": "large",
        "logo_opacity": 1.0,
    })

    raw_mp4 = _make_sample_vertical_mp4(tmp_path / "party_raw.mp4")
    plugin = get_niche_plugin("clubbing")
    assert plugin is not None and plugin.plugin_id == "party_culture_logo"
    tpl = get_template_for_niche("clubbing")
    acc = {"id": "night_cult", "handle": "@night.cult", "display_name": "Night Cult", "niche_id": "clubbing"}

    res = plugin.process_reel(str(raw_mp4), acc, tpl, {
        "caption": "Insane crowd drop at Sunburn afterparty!",
        "source_handle": "partyhub",
        "task_id": "test_party_bl",
        "output_dir": str(tmp_path / "output"),
    })
    assert res["success"] is True
    assert res["logo_position"] == "bottom_left"
    out_mp4 = Path(res["reel_path"])
    assert out_mp4.exists()

    # Decode frame from rendered 1080x1920 MP4 and verify bright pink logo pixels sit in bottom-left (NOT top-right!)
    cap = cv2.VideoCapture(str(out_mp4))
    ok, frame = cap.read()
    cap.release()
    assert ok and frame is not None
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    assert rgb.shape[:2] == (1920, 1080)

    bl_region = rgb[1200:1800, 0:420]
    tr_region = rgb[0:450, 660:1080]
    bl_pink = int(((bl_region[:, :, 0] > 180) & (bl_region[:, :, 1] < 80) & (bl_region[:, :, 2] > 80)).sum())
    tr_pink = int(((tr_region[:, :, 0] > 180) & (tr_region[:, :, 1] < 80) & (tr_region[:, :, 2] > 80)).sum())
    assert bl_pink > 3000, f"Expected pink logo in bottom-left, got {bl_pink} px"
    assert tr_pink < 100, f"Unexpected pink pixels in top-right: {tr_pink}"


def test_party_niche_1_to_all_multiaccount_meta_graph_publish(tmp_path, monkeypatch):
    from publisher.meta_graph_api import MetaReelsPublisher
    from publisher.octopus_fanout import OctopusFanoutEngine
    from scrapers.content_harvester import ContentHarvester
    from storage.db import add_or_update_account, get_recent_broadcast_activity, save_niche_logo_bytes

    _setup_isolated_db(tmp_path, monkeypatch)
    save_niche_logo_bytes("clubbing", _make_sample_logo_png((204, 255, 0)))

    # Attach 3 destination Party/Culture Instagram accounts on the right side
    for i in range(1, 4):
        add_or_update_account({
            "id": f"culture_p{i}",
            "handle": f"@culture.party{i}",
            "display_name": f"Culture Party {i}",
            "niche": "Parties",
            "niche_id": "clubbing",
            "ig_user_id": f"1784149999000{i}",
            "access_token": f"EAAG_LIVE_PARTY_TOKEN_ACCOUNT_{i}_9999999999",
            "is_active": 1,
        })

    raw_mp4 = _make_sample_vertical_mp4(tmp_path / "party_source.mp4")
    fake_dl = {
        "media_kind": "reel",
        "filepath": str(raw_mp4),
        "title": "Friday rooftop takeover",
        "description": "Wild rooftop DJ set in Mumbai tonight!",
        "author": "clubscene",
    }

    published_calls = []

    def _fake_publish_reel(self, video_public_url, caption, share_to_feed=True, auto_share_to_story=False, dry_run=True, on_progress=None):
        published_calls.append({
            "ig_user_id": self.ig_user_id,
            "video_public_url": video_public_url,
            "caption": caption,
            "dry_run": dry_run,
        })
        return {"success": True, "media_id": f"ig_media_{self.ig_user_id[-4:]}", "permalink": f"https://www.instagram.com/reel/R{self.ig_user_id[-4:]}/"}

    fanout = OctopusFanoutEngine()
    with patch.object(ContentHarvester, "download_media_3tier", return_value=fake_dl), \
         patch.object(MetaReelsPublisher, "publish_reel", new=_fake_publish_reel):
        res = fanout.broadcast_source_reel_to_niche_pages(
            niche_id="clubbing",
            direct_url="https://www.instagram.com/reel/PARTYTEST99/",
            dry_run=False,
        )

    assert res["success"] is True
    assert res["total_accounts"] == 3
    assert res["successful_publishes"] == 3
    assert len(published_calls) == 3

    # Verify all 3 accounts published via HTTPS URL, with distinct per-account @handles in captions!
    assert {c["ig_user_id"] for c in published_calls} == {"17841499990001", "17841499990002", "17841499990003"}
    assert all(c["video_public_url"].startswith("https://cult-octopus-agent.onrender.com/output/") for c in published_calls)
    assert len({c["caption"] for c in published_calls}) == 3
    assert any("@culture.party1" in c["caption"] for c in published_calls)
    assert any("@culture.party2" in c["caption"] for c in published_calls)
    assert any("@culture.party3" in c["caption"] for c in published_calls)

    # Confirm all 3 broadcast_logs recorded as PUBLISHED
    logs = get_recent_broadcast_activity()
    pub_ids = {row["account_id"] for row in logs if row["status"] == "PUBLISHED"}
    assert pub_ids == {"culture_p1", "culture_p2", "culture_p3"}
