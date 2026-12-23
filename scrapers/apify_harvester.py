"""
Production Single-Run Batched Apify Scraping Engine + Zero-Cost CDN Cache.
Implements the Omni Flagship Blueprint Section 3 specification:
  - Single batched REST API call across all eligible source pages
  - Hard-enforced defaults: resultsLimit=3, onlyPostsNewerThan="2 days", skipPinnedPosts=True
  - Zero-cost 4-hour Media CDN Cache (data/apify_media_cache.json)
  - $5.00/month Free-Tier budget ledger ($2.70 / 1,000 items = 1,851 items/mo)
  - Immediate Telegram alerts on HTTP 402 (credit exhausted) or 401/403 (auth rejected)
"""
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from config import settings

logger = logging.getLogger("ApifyHarvester")

APIFY_SYNC_ENDPOINT = (
    "https://api.apify.com/v2/acts/apify~instagram-scraper/"
    "run-sync-get-dataset-items"
)
APIFY_RATE_PER_1000_USD = 2.70
APIFY_COST_PER_ITEM_USD = APIFY_RATE_PER_1000_USD / 1000.0
DEFAULT_FREE_TIER_USD = 5.00
DEFAULT_FREE_TIER_MAX_ITEMS = int(DEFAULT_FREE_TIER_USD / APIFY_COST_PER_ITEM_USD)  # 1,851 items/mo
DEFAULT_CACHE_TTL_SECONDS = 4 * 3600  # 4 hours
DEFAULT_BIO_CACHE_TTL_SECONDS = 24 * 3600  # 24 hours for creator profile bios


class ApifyProfileBioCache:
    """Zero-cost 24-hour JSON cache of scraped creator Instagram profile bios keyed by username."""

    def __init__(self, cache_path: Optional[Path] = None, ttl_seconds: int = DEFAULT_BIO_CACHE_TTL_SECONDS):
        self.cache_path = Path(cache_path or (settings.DATA_DIR / "apify_profile_bio_cache.json"))
        self.ttl_seconds = ttl_seconds
        self._lock = threading.RLock()
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> Dict[str, Any]:
        if not self.cache_path.exists():
            return {}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: Dict[str, Any]) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.cache_path)

    def get(self, handle: str) -> Optional[Dict[str, Any]]:
        key = (handle or "").strip().lstrip("@").lower()
        if not key:
            return None
        now = time.time()
        with self._lock:
            entry = self._load().get(key)
            if not entry or (now - float(entry.get("cached_at", 0))) >= self.ttl_seconds:
                return None
            return entry

    def put_profiles(self, profiles: Dict[str, Dict[str, Any]]) -> int:
        now = time.time()
        with self._lock:
            data = self._load()
            data = {k: v for k, v in data.items() if (now - float(v.get("cached_at", 0))) < self.ttl_seconds}
            stored = 0
            for handle, info in profiles.items():
                key = (handle or "").strip().lstrip("@").lower()
                if not key:
                    continue
                data[key] = {**info, "username": key, "cached_at": now}
                stored += 1
            self._save(data)
            return stored


def _extract_username_from_url(url: str) -> str:
    if not url:
        return ""
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)/?", str(url))
    if not m:
        return ""
    u = m.group(1).strip().lower()
    return "" if u in ("p", "reel", "reels", "tv", "stories", "explore") else u


def extract_shortcode_from_url(url: str) -> str:
    if not url:
        return ""
    m = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]{6,20})", str(url))
    return m.group(1) if m else ""


class ApifyMediaCDNCache:
    """Zero-cost 4-hour JSON cache of Instagram CDN displayUrl/videoUrl/slides keyed by shortCode."""

    def __init__(self, cache_path: Optional[Path] = None, ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS):
        self.cache_path = Path(cache_path or (settings.DATA_DIR / "apify_media_cache.json"))
        self.ttl_seconds = ttl_seconds
        self._lock = threading.RLock()
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> Dict[str, Any]:
        if not self.cache_path.exists():
            return {}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: Dict[str, Any]) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.cache_path)

    def put_items(self, items: List[Dict[str, Any]]) -> int:
        now = time.time()
        with self._lock:
            data = self._load()
            # Prune expired entries first
            data = {k: v for k, v in data.items() if (now - float(v.get("cached_at", 0))) < self.ttl_seconds}
            stored = 0
            for it in items:
                sc = (it.get("shortCode") or it.get("shortcode") or "").strip()
                if not sc:
                    continue
                data[sc] = {
                    "shortCode": sc,
                    "post_type": it.get("post_type", "Image"),
                    "ownerUsername": it.get("ownerUsername", ""),
                    "url": it.get("url", f"https://www.instagram.com/p/{sc}/"),
                    "caption": it.get("caption", ""),
                    "timestamp": it.get("timestamp", ""),
                    "displayUrl": it.get("displayUrl", ""),
                    "videoUrl": it.get("videoUrl", ""),
                    "slides": it.get("slides", []),
                    "likesCount": it.get("likesCount"),
                    "commentsCount": it.get("commentsCount"),
                    "videoViewCount": it.get("videoViewCount"),
                    "cached_at": now,
                }
                stored += 1
            self._save(data)
            return stored

    def get(self, shortcode_or_url: str) -> Optional[Dict[str, Any]]:
        sc = extract_shortcode_from_url(shortcode_or_url) or str(shortcode_or_url).strip()
        if not sc:
            return None
        now = time.time()
        with self._lock:
            data = self._load()
            entry = data.get(sc)
            if not entry:
                return None
            if (now - float(entry.get("cached_at", 0))) >= self.ttl_seconds:
                return None
            return entry

    def stats(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            data = self._load()
            active = [v for v in data.values() if (now - float(v.get("cached_at", 0))) < self.ttl_seconds]
            return {
                "cache_path": str(self.cache_path),
                "active_entries": len(active),
                "ttl_hours": round(self.ttl_seconds / 3600.0, 2),
            }


class ApifyBudgetTracker:
    """Enforces the $5.00/month Apify free-tier guardrail ($2.70 / 1,000 items)."""

    def __init__(self, state_path: Optional[Path] = None, monthly_cap_usd: Optional[float] = None):
        self.state_path = Path(state_path or (settings.DATA_DIR / "apify_budget_state.json"))
        self.monthly_cap_usd = float(monthly_cap_usd if monthly_cap_usd is not None else settings.APIFY_FREE_TIER_USD)
        self._lock = threading.RLock()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _month_key() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def _load(self) -> Dict[str, Any]:
        mk = self._month_key()
        if self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if data.get("month") == mk:
                    return data
            except Exception:
                pass
        return {"month": mk, "items_used": 0, "runs": 0, "estimated_usd": 0.0, "hard_stopped": False}

    def _save(self, data: Dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def can_spend(self, expected_items: int = 0) -> bool:
        with self._lock:
            st = self._load()
            if st.get("hard_stopped"):
                return False
            projected = (st.get("items_used", 0) + max(0, expected_items)) * APIFY_COST_PER_ITEM_USD
            return projected <= self.monthly_cap_usd + 1e-6

    def record_usage(self, items_returned: int, hard_stop: bool = False) -> Dict[str, Any]:
        with self._lock:
            st = self._load()
            st["items_used"] = int(st.get("items_used", 0)) + max(0, int(items_returned))
            st["runs"] = int(st.get("runs", 0)) + 1
            st["estimated_usd"] = round(st["items_used"] * APIFY_COST_PER_ITEM_USD, 4)
            if hard_stop or st["estimated_usd"] >= self.monthly_cap_usd:
                st["hard_stopped"] = True
            self._save(st)
            return self.status()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            st = self._load()
            max_items = int(self.monthly_cap_usd / APIFY_COST_PER_ITEM_USD)
            return {
                "month": st["month"],
                "items_used": st["items_used"],
                "max_free_items": max_items,
                "runs": st["runs"],
                "estimated_usd": st["estimated_usd"],
                "monthly_cap_usd": self.monthly_cap_usd,
                "remaining_usd": round(max(0.0, self.monthly_cap_usd - st["estimated_usd"]), 4),
                "hard_stopped": bool(st.get("hard_stopped")),
            }


class ApifyCooldownGuard:
    """
    Persistent minimum-interval lock (`data/apify_cooldown.json`) preventing continuous or
    back-to-back automatic Apify Actor runs across restarts, deploys, or bulk UI edits.
    Default: 270 minutes (4.5h) minimum gap aligned with the 5-hour batched scrape schedule.
    """

    def __init__(self, state_path: Optional[Path] = None, min_interval_minutes: int = 270):
        self.state_path = Path(state_path or (settings.DATA_DIR / "apify_cooldown.json"))
        self.min_interval_seconds = max(0, int(min_interval_minutes) * 60)
        self._lock = threading.RLock()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> Dict[str, Any]:
        if not self.state_path.exists():
            return {"last_batch_at": 0.0, "last_niche_summary": ""}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {"last_batch_at": 0.0}
        except Exception:
            return {"last_batch_at": 0.0}

    def _save(self, data: Dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    def seconds_remaining(self, now: Optional[float] = None) -> int:
        with self._lock:
            st = self._load()
            last_ts = float(st.get("last_batch_at") or 0.0)
            if last_ts <= 0:
                return 0
            elapsed = (now if now is not None else time.time()) - last_ts
            return max(0, int(self.min_interval_seconds - elapsed))

    def can_run(self, force: bool = False, now: Optional[float] = None) -> bool:
        if force:
            return True
        return self.seconds_remaining(now=now) <= 0

    def mark_run(self, summary: str = "", now: Optional[float] = None) -> None:
        with self._lock:
            ts = now if now is not None else time.time()
            self._save({
                "last_batch_at": ts,
                "last_batch_iso": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(),
                "last_niche_summary": summary,
            })

    def status(self) -> Dict[str, Any]:
        rem = self.seconds_remaining()
        st = self._load()
        return {
            "min_interval_minutes": int(self.min_interval_seconds // 60),
            "cooldown_active": rem > 0,
            "seconds_remaining": rem,
            "last_batch_iso": st.get("last_batch_iso"),
        }


class ApifyBatchedHarvester:
    """
    Single-Run Batched Apify Instagram Scraper.
    Enforces resultsLimit=3, onlyPostsNewerThan="2 days", skipPinnedPosts=True,
    zero-cost CDN caching, and $5.00/mo free-tier budget protection.
    """

    def __init__(
        self,
        token: Optional[str] = None,
        results_limit: Optional[int] = None,
        newer_than: Optional[str] = None,
        skip_pinned: Optional[bool] = None,
        cache: Optional[ApifyMediaCDNCache] = None,
        budget: Optional[ApifyBudgetTracker] = None,
        telegram=None,
    ):
        self.token = (token if token is not None else settings.APIFY_TOKEN).strip()
        self.results_limit = int(results_limit if results_limit is not None else settings.APIFY_RESULTS_PER_PAGE)
        self.newer_than = str(newer_than if newer_than is not None else settings.APIFY_NEWER_THAN)
        self.skip_pinned = bool(skip_pinned if skip_pinned is not None else settings.APIFY_SKIP_PINNED)
        self.cache = cache or ApifyMediaCDNCache(ttl_seconds=settings.APIFY_CACHE_TTL_HOURS * 3600)
        self.bio_cache = ApifyProfileBioCache()
        self.budget = budget or ApifyBudgetTracker(monthly_cap_usd=settings.APIFY_FREE_TIER_USD)
        self.cooldown = ApifyCooldownGuard()
        self._telegram = telegram
        self.last_error: Optional[str] = None

    @property
    def is_configured(self) -> bool:
        return bool(self.token and len(self.token) >= 10)

    def _alert_telegram(self, message: str) -> None:
        tg = self._telegram
        if tg is None:
            try:
                from bot.octopus_telegram_bot import OctopusTelegramBot
                tg = OctopusTelegramBot()
                self._telegram = tg
            except Exception:
                return
        try:
            if tg and tg.is_configured():
                tg.send_text_message(message)
        except Exception as exc:
            logger.warning(f"Failed sending Apify Telegram alert: {exc}")

    def build_batch_payload(
        self,
        handles: List[str],
        results_limit: Optional[int] = None,
        newer_than: Optional[str] = None,
        skip_pinned: Optional[bool] = None,
    ) -> Dict[str, Any]:
        direct_urls = []
        seen = set()
        for h in handles:
            raw = str(h).strip()
            if not raw:
                continue
            if raw.startswith("http"):
                url = raw.rstrip("/") + "/"
            else:
                clean = raw.lstrip("@").strip().lower()
                url = f"https://www.instagram.com/{clean}/"
            if url not in seen:
                seen.add(url)
                direct_urls.append(url)
        return {
            "directUrls": direct_urls,
            "resultsType": "posts",
            "resultsLimit": int(results_limit if results_limit is not None else self.results_limit),
            "onlyPostsNewerThan": str(newer_than if newer_than is not None else self.newer_than),
            "skipPinnedPosts": bool(skip_pinned if skip_pinned is not None else self.skip_pinned),
        }

    @staticmethod
    def normalize_item(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Normalizes a raw Apify dataset item into Octopus's unified Carousel/Reel/Photo schema."""
        if not isinstance(raw, dict):
            return None
        if raw.get("error") or raw.get("errorDescription"):
            return None

        sc = str(raw.get("shortCode") or raw.get("shortcode") or "").strip()
        url = str(raw.get("url") or (f"https://www.instagram.com/p/{sc}/" if sc else "")).strip()
        if not sc:
            sc = extract_shortcode_from_url(url)
        if not sc:
            return None

        owner = str(raw.get("ownerUsername") or "").strip().lstrip("@").lower()
        if not owner:
            owner = _extract_username_from_url(raw.get("inputUrl") or raw.get("url") or "")

        raw_type = str(raw.get("type") or raw.get("productType") or "").strip()
        child_posts = raw.get("childPosts") or []
        slides: List[Dict[str, str]] = []

        if raw_type.lower() == "sidecar" or (isinstance(child_posts, list) and len(child_posts) >= 2):
            post_type = "Sidecar"
            for child in child_posts:
                if not isinstance(child, dict):
                    continue
                c_type = str(child.get("type") or "").lower()
                if c_type == "video" or child.get("videoUrl"):
                    media_url = child.get("videoUrl") or child.get("displayUrl") or ""
                    if media_url:
                        slides.append({"type": "video", "url": media_url, "displayUrl": child.get("displayUrl") or ""})
                else:
                    media_url = child.get("displayUrl") or ""
                    if media_url:
                        slides.append({"type": "image", "url": media_url, "displayUrl": media_url})
        elif raw_type.lower() in ("video", "clip", "clips") or raw.get("videoUrl"):
            post_type = "Video"
        else:
            post_type = "Image"

        return {
            "shortCode": sc,
            "reel_id": sc,
            "post_type": post_type,
            "media_type": "CAROUSEL_ALBUM" if post_type == "Sidecar" else ("VIDEO" if post_type == "Video" else "IMAGE"),
            "ownerUsername": owner,
            "ownerFullName": str(raw.get("ownerFullName") or raw.get("fullName") or ""),
            "ownerBio": str(raw.get("biography") or raw.get("ownerBio") or ""),
            "author": owner,
            "url": url,
            "permalink": url,
            "caption": str(raw.get("caption") or ""),
            "hashtags": raw.get("hashtags") or [],
            "mentions": raw.get("mentions") or [],
            "timestamp": str(raw.get("timestamp") or ""),
            "displayUrl": str(raw.get("displayUrl") or ""),
            "videoUrl": str(raw.get("videoUrl") or ""),
            "slides": slides,
            "likesCount": raw.get("likesCount"),
            "like_count": raw.get("likesCount"),
            "commentsCount": raw.get("commentsCount"),
            "comments_count": raw.get("commentsCount"),
            "videoViewCount": raw.get("videoViewCount"),
            "view_count": raw.get("videoViewCount"),
            "source_type": "apify_batched",
        }

    def scrape_profiles_bio_batched(self, handles: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        Scrapes Instagram profile bios (`biography`, `fullName`, `followersCount`, `externalUrl`)
        in ONE batched Apify `resultsType="details"` call for handles not already in the 24h bio cache,
        and persists them to SQLite `monitored_sources`.
        """
        clean_handles = list(dict.fromkeys(
            (str(h).strip().lstrip("@").lower()) for h in handles if str(h).strip()
        ))
        if not clean_handles:
            return {}

        resolved: Dict[str, Dict[str, Any]] = {}
        missing: List[str] = []
        for h in clean_handles:
            cached = self.bio_cache.get(h)
            if cached:
                resolved[h] = cached
            else:
                missing.append(h)

        if not missing or not self.is_configured:
            return resolved

        if not self.budget.can_spend(expected_items=len(missing)):
            return resolved

        payload = {
            "directUrls": [f"https://www.instagram.com/{h}/" for h in missing],
            "resultsType": "details",
            "resultsLimit": 1,
        }
        url = f"{APIFY_SYNC_ENDPOINT}?token={self.token}&timeout=95"
        try:
            res = requests.post(url, json=payload, timeout=115)
            if res.status_code not in (200, 201):
                logger.warning(f"Apify profile bio scrape returned HTTP {res.status_code}")
                return resolved
            raw_profiles = res.json()
            if not isinstance(raw_profiles, list):
                return resolved

            fresh: Dict[str, Dict[str, Any]] = {}
            for p in raw_profiles:
                if not isinstance(p, dict) or p.get("error"):
                    continue
                uname = str(p.get("username") or _extract_username_from_url(p.get("url") or p.get("inputUrl") or "")).strip().lstrip("@").lower()
                if not uname:
                    continue
                info = {
                    "username": uname,
                    "fullName": str(p.get("fullName") or ""),
                    "biography": str(p.get("biography") or ""),
                    "followersCount": int(p.get("followersCount") or 0),
                    "externalUrl": str(p.get("externalUrl") or ""),
                    "isVerified": bool(p.get("verified") or p.get("isVerified") or False),
                }
                fresh[uname] = info
                resolved[uname] = info
                try:
                    from storage.db import update_source_profile_bio
                    update_source_profile_bio(
                        uname,
                        bio=info["biography"],
                        full_name=info["fullName"],
                        followers=info["followersCount"],
                    )
                except Exception as db_exc:
                    logger.debug(f"Could not persist bio for @{uname}: {db_exc}")

            if fresh:
                self.bio_cache.put_profiles(fresh)
                self.budget.record_usage(len(fresh))
        except Exception as exc:
            logger.warning(f"Apify profile bio batch scrape error: {exc}")

        return resolved

    def scan_handles_batched(
        self,
        handles: List[str],
        results_limit: Optional[int] = None,
        newer_than: Optional[str] = None,
        skip_pinned: Optional[bool] = None,
        include_profile_bios: bool = True,
    ) -> Dict[str, Any]:
        """
        Fires ONE single-run batched Apify API request across all handles,
        caches CDN URLs at $0.00, and groups normalized items by ownerUsername.
        """
        payload = self.build_batch_payload(handles, results_limit=results_limit, newer_than=newer_than, skip_pinned=skip_pinned)
        if not payload["directUrls"]:
            return {"status": "empty", "grouped": {}, "items": [], "cost_usd": 0.0}

        if not self.is_configured:
            logger.warning("APIFY_TOKEN is not configured — skipping batched Apify scrape.")
            return {"status": "unconfigured", "error": "APIFY_TOKEN not set", "grouped": {}, "items": [], "cost_usd": 0.0}

        expected_max = len(payload["directUrls"]) * payload["resultsLimit"]
        if not self.budget.can_spend(expected_items=expected_max):
            st = self.budget.status()
            msg = (
                f"💳 Apify Monthly Credit Cap Guard triggered! "
                f"Used ${st['estimated_usd']:.2f} / ${st['monthly_cap_usd']:.2f} ({st['items_used']} items)."
            )
            logger.warning(msg)
            self._alert_telegram(msg)
            return {"status": "budget_capped", "error": msg, "grouped": {}, "items": [], "budget": st, "cost_usd": 0.0}

        url = f"{APIFY_SYNC_ENDPOINT}?token={self.token}&timeout=95"
        try:
            res = requests.post(url, json=payload, timeout=115)
        except Exception as exc:
            logger.error(f"Apify batched request failed: {exc}")
            return {"status": "error", "error": str(exc), "grouped": {}, "items": [], "cost_usd": 0.0}

        if res.status_code == 402:
            self.budget.record_usage(0, hard_stop=True)
            msg = "💳 Apify Monthly Credit Reached! Free $5.00 tier exhausted — scraping paused cleanly."
            logger.error(msg)
            self._alert_telegram(msg)
            return {"status": "credit_exhausted", "http_status": 402, "error": msg, "grouped": {}, "items": [], "cost_usd": 0.0}

        if res.status_code in (401, 403):
            msg = f"🔑 Apify Token Rejected (HTTP {res.status_code}) — update APIFY_TOKEN in .env / secrets."
            logger.error(msg)
            self._alert_telegram(msg)
            return {"status": "auth_rejected", "http_status": res.status_code, "error": msg, "grouped": {}, "items": [], "cost_usd": 0.0}

        if res.status_code not in (200, 201):
            err = f"Apify returned HTTP {res.status_code}: {res.text[:200]}"
            logger.warning(err)
            return {"status": "error", "http_status": res.status_code, "error": err, "grouped": {}, "items": [], "cost_usd": 0.0}

        try:
            raw_items = res.json()
            if not isinstance(raw_items, list):
                raw_items = []
        except Exception as exc:
            return {"status": "error", "error": f"Invalid JSON from Apify: {exc}", "grouped": {}, "items": [], "cost_usd": 0.0}

        # HTTP 200 with [] is a clean $0.00 quiet-source success — never fall back to blocked browser scraper
        normalized: List[Dict[str, Any]] = []
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for r in raw_items:
            item = self.normalize_item(r)
            if not item:
                continue
            normalized.append(item)
            grouped.setdefault(item["ownerUsername"], []).append(item)

        cached_count = self.cache.put_items(normalized) if normalized else 0
        budget_status = self.budget.record_usage(len(normalized))
        cost_usd = round(len(normalized) * APIFY_COST_PER_ITEM_USD, 4)

        profiles_bios: Dict[str, Dict[str, Any]] = {}
        if include_profile_bios and hasattr(self, "bio_cache") and self.bio_cache is not None:
            profiles_bios = self.scrape_profiles_bio_batched(handles)
            for item in normalized:
                p_info = profiles_bios.get(item.get("ownerUsername", "").lower())
                if p_info:
                    item["ownerBio"] = p_info.get("biography", "") or item.get("ownerBio", "")
                    item["ownerFullName"] = p_info.get("fullName", "") or item.get("ownerFullName", "")
                    item["ownerFollowers"] = p_info.get("followersCount", 0)
            budget_status = self.budget.status()

        logger.info(
            f"Apify batched scan finished: {len(payload['directUrls'])} handles -> "
            f"{len(normalized)} items, {len(profiles_bios)} profile bio(s) (${cost_usd:.4f}, cached={cached_count})."
        )
        return {
            "status": "success",
            "handles_requested": len(payload["directUrls"]),
            "items_count": len(normalized),
            "cached_count": cached_count,
            "cost_usd": cost_usd,
            "budget": budget_status,
            "grouped": grouped,
            "items": normalized,
            "profiles_bios": profiles_bios,
        }

    def fetch_single_post(self, post_url: str) -> Optional[Dict[str, Any]]:
        """Tier-3 Cloud-Safe Last-Resort Fallback: fetches a single Instagram URL via Apify (resultsLimit=1, $0.0027)."""
        self.last_error = None
        if not self.is_configured or not post_url:
            self.last_error = "Apify token not configured"
            return None
        cached = self.cache.get(post_url)
        if cached:
            return cached
        if not self.budget.can_spend(expected_items=1):
            self.last_error = "Apify monthly free-tier credit cap reached"
            return None
        payload = {
            "directUrls": [post_url.strip()],
            "resultsType": "posts",
            "resultsLimit": 1,
        }
        url = f"{APIFY_SYNC_ENDPOINT}?token={self.token}&timeout=95"
        try:
            res = requests.post(url, json=payload, timeout=115)
            if res.status_code == 402:
                self.budget.record_usage(0, hard_stop=True)
                self.last_error = "Apify monthly credit exhausted (HTTP 402)"
                self._alert_telegram("💳 Apify Monthly Credit Reached!")
                return None
            if res.status_code in (401, 403):
                self.last_error = f"Apify token rejected (HTTP {res.status_code}) — update APIFY_TOKEN in Dashboard Settings"
                self._alert_telegram("🔑 Apify Token Rejected — update APIFY_TOKEN")
                return None
            if res.status_code not in (200, 201):
                self.last_error = f"Apify returned HTTP {res.status_code}"
                return None
            raw_items = res.json()
            if isinstance(raw_items, list) and raw_items:
                norm = self.normalize_item(raw_items[0])
                if norm:
                    self.cache.put_items([norm])
                    self.budget.record_usage(1)
                    return norm
                self.last_error = "Apify returned post without downloadable media"
            else:
                self.last_error = "Apify returned 0 items for this URL"
        except Exception as exc:
            self.last_error = f"Apify fallback network error: {exc}"
            logger.warning(f"Apify single-post fallback failed for {post_url}: {exc}")
        return None
