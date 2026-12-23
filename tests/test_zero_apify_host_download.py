"""
Verification suite for the $0-First Host-Direct Download Waterfall:
  - Tier 0 ($0): Local disk / CDN cache
  - Tier 1 ($0): yt-dlp (anonymous + Neon-persisted session cookie)
  - Tier 2 ($0): Free serverless web resolvers (indown.io + public mirror video probe)
  - Tier 3 (LAST RESORT ONLY): Apify single-post fallback ONLY when Tiers 0-2 all fail
"""
from pathlib import Path
from unittest.mock import MagicMock, patch

from scrapers.apify_harvester import ApifyBatchedHarvester
from scrapers.content_harvester import ContentHarvester


def _make_dummy_mp4(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 60000)
    return path


def test_tier1_free_ytdlp_never_calls_apify(tmp_path):
    """Normal host-shared Reel downloads at $0 via Tier-1 yt-dlp with ZERO Apify calls."""
    ch = ContentHarvester(download_dir=tmp_path)
    fake_mp4 = _make_dummy_mp4(tmp_path / "yt_free_ok.mp4")

    mock_apify = MagicMock(spec=ApifyBatchedHarvester)
    mock_apify.is_configured = True
    mock_apify.cache = MagicMock()
    mock_apify.cache.get.return_value = None

    with patch.object(ch, "download_ytdlp_smart", return_value={
        "media_kind": "reel",
        "filepath": str(fake_mp4),
        "title": "Party Reel",
        "description": "Nightlife drop",
        "author": "party_source",
    }), patch("storage.db.hydrate_instagram_cookie_file", return_value=None):
        res = ch.download_media_3tier(
            "https://www.instagram.com/reel/TestFree001/",
            custom_id="test_free_001",
            apify_harvester=mock_apify,
            prefer_free_first=True,
            allow_apify_fallback=True,
        )

    assert res is not None
    assert res["tier"] == "tier1_free_ytdlp"
    assert Path(res["filepath"]).exists()
    mock_apify.fetch_single_post.assert_not_called()


def test_tier2_free_web_resolver_runs_before_apify(tmp_path):
    """When yt-dlp hits a cloud-IP login wall, Tier-2 $0 free resolvers run BEFORE Apify (0 Apify calls)."""
    ch = ContentHarvester(download_dir=tmp_path)
    resolver_mp4 = _make_dummy_mp4(tmp_path / "resolver_ok.mp4")

    mock_apify = MagicMock(spec=ApifyBatchedHarvester)
    mock_apify.is_configured = True
    mock_apify.cache = MagicMock()
    mock_apify.cache.get.return_value = None

    with patch.object(ch, "download_ytdlp_smart", return_value=None), \
         patch.object(ch, "download_video", return_value=None), \
         patch("storage.db.hydrate_instagram_cookie_file", return_value=None), \
         patch("scrapers.instagram_harvester.InstagramHarvester._download_via_free_resolvers", return_value={
             "filepath": str(resolver_mp4),
             "media_kind": "reel",
             "tier": "tier2_free_web_resolver",
             "title": "Resolver Reel",
             "description": "Free resolver stream",
             "author": "club_creator",
         }):
        res = ch.download_media_3tier(
            "https://www.instagram.com/reel/TestCloud02/",
            custom_id="test_cloud_02",
            apify_harvester=mock_apify,
            prefer_free_first=True,
            allow_apify_fallback=True,
        )

    assert res is not None
    assert res["tier"] == "tier2_free_web_resolver"
    mock_apify.fetch_single_post.assert_not_called()


def test_tier3_apify_runs_only_as_last_resort_on_hard_restriction(tmp_path):
    """Apify is invoked ONLY when Tiers 0, 1, and 2 ALL fail due to restriction."""
    ch = ContentHarvester(download_dir=tmp_path)
    apify_mp4 = _make_dummy_mp4(tmp_path / "apify_fallback.mp4")

    mock_apify = MagicMock(spec=ApifyBatchedHarvester)
    mock_apify.is_configured = True
    mock_apify.last_error = None
    mock_apify.cache = MagicMock()
    mock_apify.cache.get.return_value = None
    mock_apify.fetch_single_post.return_value = {
        "shortCode": "TestRestr03",
        "post_type": "Video",
        "ownerUsername": "restricted_club",
        "caption": "VIP afterhours",
        "videoUrl": "https://cdn.example.com/restricted.mp4",
        "displayUrl": "https://cdn.example.com/cover.jpg",
    }

    with patch.object(ch, "download_ytdlp_smart", return_value=None), \
         patch.object(ch, "download_video", return_value=None), \
         patch.object(ch, "_stream_cdn_file", return_value=apify_mp4), \
         patch("storage.db.hydrate_instagram_cookie_file", return_value=None), \
         patch("scrapers.instagram_harvester.InstagramHarvester._download_via_free_resolvers", return_value=None):
        res = ch.download_media_3tier(
            "https://www.instagram.com/reel/TestRestr03/",
            custom_id="test_restr_03",
            apify_harvester=mock_apify,
            prefer_free_first=True,
            allow_apify_fallback=True,
        )

    assert res is not None
    assert res["tier"] == "tier3_apify_restricted_fallback"
    assert res["author"] == "restricted_club"
    mock_apify.fetch_single_post.assert_called_once_with("https://www.instagram.com/reel/TestRestr03/")


def test_accurate_diagnostic_when_free_tiers_blocked_and_apify_401(tmp_path):
    """When all $0 tiers hit login wall AND Apify returns HTTP 401, last_error states the exact cause."""
    ch = ContentHarvester(download_dir=tmp_path)

    mock_apify = MagicMock(spec=ApifyBatchedHarvester)
    mock_apify.is_configured = True
    mock_apify.cache = MagicMock()
    mock_apify.cache.get.return_value = None
    mock_apify.fetch_single_post.return_value = None
    mock_apify.last_error = "Apify token rejected (HTTP 401) — update APIFY_TOKEN in Dashboard Settings"

    with patch.object(ch, "download_ytdlp_smart", return_value=None), \
         patch.object(ch, "download_video", return_value=None), \
         patch("storage.db.hydrate_instagram_cookie_file", return_value=None), \
         patch("scrapers.instagram_harvester.InstagramHarvester._download_via_free_resolvers", return_value=None):
        res = ch.download_media_3tier(
            "https://www.instagram.com/reel/TestErr04/",
            custom_id="test_err_04",
            apify_harvester=mock_apify,
            prefer_free_first=True,
            allow_apify_fallback=True,
        )

    assert res is None
    assert ch.last_error is not None
    assert "401" in ch.last_error and "APIFY_TOKEN" in ch.last_error


def test_neon_cookie_hydration_regenerates_netscape_file(tmp_path):
    """hydrate_instagram_cookie_file rebuilds a valid Netscape cookies.txt from stored sessionid."""
    from storage.db import hydrate_instagram_cookie_file

    ck_path = tmp_path / "cookies.txt"
    out = hydrate_instagram_cookie_file(cookie_path=ck_path, session_id_override="12345%3Atest_session_cookie")
    assert out == str(ck_path)
    assert ck_path.exists()
    content = ck_path.read_text(encoding="utf-8")
    assert "# Netscape HTTP Cookie File" in content
    assert "sessionid\t12345%3Atest_session_cookie" in content
