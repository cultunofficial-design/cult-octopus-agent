"""
PeakTimeScheduler: posts the AI-selected best reel of every niche at Instagram peak hours (IST).

Timeline for each niche & slot (e.g. 18:00 IST):
  all day      : HarvestWorker fills the Candidate Pool every ~75 min (staggered per niche)
  T-30 min     : prepare_slot  -> rank pool, download best reel, AI hook/caption, master render,
                                  pre-render 20 per-account anti-shadowban variants, Telegram preview
  T (+-jitter) : publish_slot  -> Balanced staggered fanout (30-45s gaps) with per-account guards
  03:00 daily  : housekeeping  -> expire stale candidates, delete media older than 48h

Each niche gets a deterministic +-jitter (default 8 min) per slot so 20 niches never fire at the
exact same second. Slots missed by more than 15 min (server down) are SKIPPED, never posted off-peak.
"""
import hashlib
import json
import logging
import os
import random
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from config import settings, ChannelProfile
from storage.db import get_all_niches, get_niche_cluster, insert_or_update_reel
from storage.scheduler_db import (
    assign_candidate_to_slot,
    compute_account_warmup_policy,
    create_slot_run,
    enqueue_wave_task,
    expire_stale_candidates,
    from_iso,
    get_candidate,
    get_niche_schedule,
    get_page_schedule,
    get_slot_content_lane,
    get_slot_run,
    get_slot_runs,
    list_due_wave_tasks,
    list_page_schedules,
    list_post_insights,
    list_wave_queue,
    mark_insight_winner_multiplied,
    mark_wave_task,
    to_iso,
    update_candidate,
    update_slot_run,
    upsert_candidate,
    upsert_post_insight,
    utcnow,
)
from processors.reel_scorer import ReelScorer, classify_content_lane
from agents.harvest_worker import HarvestWorker

logger = logging.getLogger("PeakTimeScheduler")

PRERENDER_LEAD_MINUTES = 30
MISFIRE_GRACE_MINUTES = 15
HARVEST_INTERVAL_MINUTES = 300  # 5-hour batched Apify scrape schedule (3 daytime scans/day, 0 overnight)
MEDIA_RETENTION_HOURS = 48


def slot_jitter_seconds(niche_id: str, slot_date: str, slot_time: str, jitter_minutes: int) -> int:
    """Deterministic per (niche, date, slot) jitter so restarts never re-roll the posting time."""
    if jitter_minutes <= 0:
        return 0
    seed = int(hashlib.sha256(f"{niche_id}|{slot_date}|{slot_time}".encode()).hexdigest()[:12], 16)
    return random.Random(seed).randint(-jitter_minutes * 60, jitter_minutes * 60)


def compute_scheduled_for(niche_id: str, local_day: date, slot_time: str, tz_name: str, jitter_minutes: int) -> datetime:
    tz = ZoneInfo(tz_name)
    hh, mm = (int(x) for x in slot_time.split(":"))
    local_dt = datetime(local_day.year, local_day.month, local_day.day, hh, mm, tzinfo=tz)
    jitter = slot_jitter_seconds(niche_id, local_day.isoformat(), slot_time, jitter_minutes)
    return (local_dt + timedelta(seconds=jitter)).astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Omni Flagship Blueprint Section 4: Per-Account IST Pre-Scan Gate
# ---------------------------------------------------------------------------
IST_PEAK_WINDOWS = [
    ("morning_peak", 8 * 60 + 30, 11 * 60 + 30),         # 08:30 - 11:30 IST
    ("lunch_afternoon_peak", 12 * 60 + 30, 16 * 60 + 30),# 12:30 - 16:30 IST
    ("evening_prime_peak", 17 * 60 + 0, 21 * 60 + 30),   # 17:00 - 21:30 IST
]
DEFAULT_MIN_LIVE_SPACING_MINUTES = 180
DEFAULT_SAFE_DAILY_QUOTA = 4


def next_ist_peak_open_utc(
    now_utc: Optional[datetime] = None,
    tz_name: str = "Asia/Kolkata",
    offset_seconds: int = 45,
) -> datetime:
    """
    Returns the UTC timestamp of the next IST peak window opening (+offset_seconds)
    so gated/startup harvests never sleep 5 hours across a freshly opened window.
    """
    now = now_utc or utcnow()
    tz = ZoneInfo(tz_name)
    local_dt = now.astimezone(tz)
    mins = local_dt.hour * 60 + local_dt.minute
    day_base = datetime(local_dt.year, local_dt.month, local_dt.day, tzinfo=tz)
    for _, start_m, _ in IST_PEAK_WINDOWS:
        if mins < start_m:
            return (day_base + timedelta(minutes=start_m, seconds=offset_seconds)).astimezone(timezone.utc)
    tomorrow_base = day_base + timedelta(days=1)
    first_start_m = IST_PEAK_WINDOWS[0][1]
    return (tomorrow_base + timedelta(minutes=first_start_m, seconds=offset_seconds)).astimezone(timezone.utc)


def check_ist_pre_scan_gate(
    account: Optional[Dict[str, Any]] = None,
    niche_id: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    tz_name: str = "Asia/Kolkata",
    live_meta_check: bool = False,
) -> Dict[str, Any]:
    """
    Enforces the Omni Flagship Blueprint Pre-Scan Gate BEFORE invoking Apify or Meta Graph API:
      - Night Blackout: 21:30 - 08:30 IST -> 0 scans, 0 posts
      - Off-Peak Gaps: 11:30 - 12:30 IST & 16:30 - 17:00 IST -> skip scan ($0.00 spent)
      - Active Peak Windows: 08:30-11:30, 12:30-16:30, 17:00-21:30 IST
      - Live Per-Account Spacing Guard: >= 180m (3h) since last live post & <= 4 posts / rolling 24h
    """
    now = now_utc or utcnow()
    local_dt = now.astimezone(ZoneInfo(tz_name))
    mins = local_dt.hour * 60 + local_dt.minute

    # 1. Night Blackout (21:30 - 08:30 IST)
    if mins >= (21 * 60 + 30) or mins < (8 * 60 + 30):
        return {
            "eligible": False,
            "window": "night_blackout",
            "local_time_ist": local_dt.strftime("%Y-%m-%d %H:%M IST"),
            "reason": "Night Blackout active (21:30-08:30 IST) — 0 scans, 0 posts.",
        }

    # 2. Active Peak Window vs Off-Peak Gap (11:30-12:30 & 16:30-17:00 IST)
    active_window = None
    for w_name, start_m, end_m in IST_PEAK_WINDOWS:
        if start_m <= mins < end_m:
            active_window = w_name
            break
    if not active_window:
        return {
            "eligible": False,
            "window": "off_peak_gap",
            "local_time_ist": local_dt.strftime("%Y-%m-%d %H:%M IST"),
            "reason": "Off-peak gap (11:30-12:30 or 16:30-17:00 IST) — skipping scan ($0.00 spent).",
        }

    # 3. Per-Account Warm-Up Ramp, Health Gate, Live Spacing & 24h Quota Guard
    if account:
        from storage.scheduler_db import count_account_posts_since, last_post_time
        acc_id = account.get("id", "")
        warmup_pol = compute_account_warmup_policy(account, now=now)
        if not warmup_pol.get("eligible", True):
            return {
                "eligible": False,
                "window": active_window,
                "local_time_ist": local_dt.strftime("%Y-%m-%d %H:%M IST"),
                "warmup_stage": warmup_pol.get("stage"),
                "health_status": warmup_pol.get("health_status"),
                "reason": warmup_pol.get("reason", "Account paused by health gate."),
            }
        has_explicit_warmup = bool(account.get("warmup_mode") or account.get("account_health_status"))
        if has_explicit_warmup:
            min_spacing = int(warmup_pol["min_spacing_minutes"])
            daily_quota = int(warmup_pol["daily_cap"])
        else:
            min_spacing = int(account.get("min_spacing_minutes") or DEFAULT_MIN_LIVE_SPACING_MINUTES)
            daily_quota = int(account.get("daily_quota") or DEFAULT_SAFE_DAILY_QUOTA)

        recent_timestamps: List[datetime] = []
        if live_meta_check and account.get("ig_user_id") and account.get("access_token"):
            try:
                from publisher.meta_graph_api import MetaReelsPublisher
                pub = MetaReelsPublisher(account.get("ig_user_id"), account.get("access_token"))
                # FIX #1: 1-second Pre-Flight Meta Token Check BEFORE scraping/downloading/editing!
                # Fails fast on Meta Code 190 with $0.00 Apify/LLM spent + immediate Telegram alert.
                pf = pub.preflight_token_check()
                if not pf.get("valid"):
                    return {
                        "eligible": False,
                        "window": active_window,
                        "local_time_ist": local_dt.strftime("%Y-%m-%d %H:%M IST"),
                        "error_code": pf.get("code") or pf.get("error_code") or 190,
                        "category": pf.get("category", "meta_token_expired"),
                        "reason": pf.get("diagnostic") or f"Meta Code 190 pre-flight token check failed for {account.get('handle', acc_id)} ($0 wasted).",
                    }
                recent_timestamps.extend(pub.get_recent_published_timestamps(limit=10))
            except Exception as exc:
                logger.debug(f"Live Meta pre-flight/timestamp check skipped for {acc_id}: {exc}")

        local_last = last_post_time(acc_id) if acc_id else None
        if local_last:
            recent_timestamps.append(local_last)

        cutoff_24h = now - timedelta(hours=24)
        local_count_24h = count_account_posts_since(acc_id, cutoff_24h) if acc_id else 0
        meta_count_24h = sum(1 for ts in recent_timestamps if ts >= cutoff_24h)
        posts_24h = max(local_count_24h, meta_count_24h)

        if posts_24h >= daily_quota:
            return {
                "eligible": False,
                "window": active_window,
                "local_time_ist": local_dt.strftime("%Y-%m-%d %H:%M IST"),
                "posts_24h": posts_24h,
                "daily_quota": daily_quota,
                "reason": f"Daily cap reached for {account.get('handle', acc_id)} ({posts_24h}/{daily_quota} posts in 24h).",
            }

        if recent_timestamps:
            latest_ts = max(recent_timestamps)
            elapsed_min = (now - latest_ts).total_seconds() / 60.0
            if elapsed_min < min_spacing:
                return {
                    "eligible": False,
                    "window": active_window,
                    "local_time_ist": local_dt.strftime("%Y-%m-%d %H:%M IST"),
                    "elapsed_minutes": round(elapsed_min, 1),
                    "min_spacing_minutes": min_spacing,
                    "reason": f"3h spacing guard active ({int(elapsed_min)}m < {min_spacing}m since last post).",
                }

    return {
        "eligible": True,
        "window": active_window,
        "local_time_ist": local_dt.strftime("%Y-%m-%d %H:%M IST"),
        "max_posts_per_cycle": 1,
        "reason": f"Eligible inside {active_window} ({local_dt.strftime('%H:%M IST')}).",
    }


def rank_candidates_with_breaking_priority(
    candidates: List[Dict[str, Any]],
    now_utc: Optional[datetime] = None,
    breaking_hours: float = 5.0,
    max_age_hours: float = 48.0,
    preferred_media_type: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Ranks scraped candidates per Omni Flagship Blueprint Section 4:
      - Tier-0 Breaking Priority: items <= 5h old always rank ahead of older items (up to 48h).
      - Dual-Lane Balancing: when preferred_media_type ('CAROUSEL_ALBUM' vs 'VIDEO') is passed
        for 2 Carousels + 2 Reels interleaving, matching items get a clean tie-break boost.
      - Drops stale items older than max_age_hours (48h).
    """
    now = now_utc or utcnow()
    scored = []
    for c in candidates:
        ts_raw = c.get("posted_at") or c.get("timestamp")
        age_h = 12.0
        if ts_raw:
            try:
                dt = from_iso(str(ts_raw))
                if dt:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    age_h = max(0.0, (now - dt.astimezone(timezone.utc)).total_seconds() / 3600.0)
            except Exception:
                pass
        if age_h > max_age_hours:
            continue
        is_breaking = age_h <= breaking_hours
        m_type = str(c.get("media_type") or "VIDEO").upper()
        lane_match = 1 if (preferred_media_type and m_type == preferred_media_type.upper()) else 0
        base_score = float(c.get("score") or c.get("like_count") or c.get("likesCount") or 0.0)
        scored.append((1 if is_breaking else 0, lane_match, base_score, -age_h, {**c, "is_breaking_tier0": is_breaking, "age_hours": round(age_h, 2)}))
    scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
    return [row[4] for row in scored]


def pick_next_dual_lane_type(published_today_types: List[str]) -> str:
    """
    Dual-lane 2 Carousels + 2 Reels interleaving across the 4/day safe cap:
    picks CAROUSEL_ALBUM if fewer carousels than reels have posted today, else VIDEO.
    """
    c_count = sum(1 for t in published_today_types if "CAROUSEL" in str(t).upper() or "SIDECAR" in str(t).upper())
    r_count = sum(1 for t in published_today_types if "VIDEO" in str(t).upper() or "REEL" in str(t).upper())
    if c_count < 2 and c_count <= r_count:
        return "CAROUSEL_ALBUM"
    return "VIDEO"


# ---------------------------------------------------------------------------
# Upgrade #1: 10+ Page Pool-Splitting & Wave-Staggered Distribution Engine
# ---------------------------------------------------------------------------
DEFAULT_MAX_PAGES_PER_POST = 2
WAVE_MIN_GAP_MINUTES = 75
WAVE_MAX_GAP_MINUTES = 150


def plan_pool_split_and_waves(
    accounts: List[Dict[str, Any]],
    candidates: List[Dict[str, Any]],
    max_pages_per_post: int = DEFAULT_MAX_PAGES_PER_POST,
    wave_min_gap_min: int = WAVE_MIN_GAP_MINUTES,
    wave_max_gap_min: int = WAVE_MAX_GAP_MINUTES,
    now_utc: Optional[datetime] = None,
    slot_seed: str = "",
) -> List[Dict[str, Any]]:
    """
    Multi-Page Anti-Spam Pool-Splitter & Wave Staggerer:
      - Splits N pages (e.g. 10 pages in 1 niche) into small sub-groups of at most
        `max_pages_per_post` (default 2) and assigns DISTINCT scraped candidates from the
        5-hour pool to each group (so 10 pages publish 5 different breaking stories instead
        of 10 identical simultaneous copies!).
      - Within every group sharing a candidate:
          * Account #0 fires immediately in Wave 1 (`delay_minutes = 0`).
          * Account #1+ fires in Wave 2+ (`delay_minutes = 75..150` deterministic randomized jitter),
            with `reangle_hook = True`, NEVER 30-45 seconds apart.
    """
    if not accounts or not candidates:
        return []

    now = now_utc or utcnow()
    cap_per_post = max(1, int(max_pages_per_post or DEFAULT_MAX_PAGES_PER_POST))
    # Sort deterministically by (sub_angle, id) so sibling sub-angles stay cleanly grouped
    ordered_accs = sorted(
        accounts,
        key=lambda a: (str(a.get("sub_angle") or ""), str(a.get("id") or "")),
    )
    assignments: List[Dict[str, Any]] = []
    num_cands = len(candidates)

    for chunk_idx in range(0, len(ordered_accs), cap_per_post):
        chunk = ordered_accs[chunk_idx : chunk_idx + cap_per_post]
        group_no = chunk_idx // cap_per_post
        cand = candidates[group_no % num_cands]
        cumulative_delay = 0
        for pos_in_group, acc in enumerate(chunk):
            if pos_in_group == 0:
                wave_no = 1
                delay_min = 0
            else:
                wave_no = pos_in_group + 1
                seed_str = f"{slot_seed}|{cand.get('shortcode', group_no)}|{acc.get('id', pos_in_group)}"
                seed_int = int(hashlib.sha256(seed_str.encode("utf-8")).hexdigest()[:10], 16)
                step_gap = random.Random(seed_int).randint(wave_min_gap_min, wave_max_gap_min)
                cumulative_delay += step_gap
                delay_min = cumulative_delay
            assignments.append({
                "account_id": str(acc.get("id", "")),
                "handle": str(acc.get("handle", "")),
                "sub_angle": str(acc.get("sub_angle") or ""),
                "brand_color": str(acc.get("brand_color") or ""),
                "candidate_id": cand.get("id"),
                "shortcode": str(cand.get("shortcode") or ""),
                "candidate": cand,
                "group_index": group_no,
                "wave_number": wave_no,
                "delay_minutes": delay_min,
                "scheduled_for": now + timedelta(minutes=delay_min),
                "reangle_hook": wave_no > 1,
            })
    return assignments


class PeakTimeScheduler:
    def __init__(self, dry_run: Optional[bool] = None, tz_name: str = "Asia/Kolkata",
                 scorer: Optional[ReelScorer] = None, harvest_worker: Optional[HarvestWorker] = None,
                 media_builder: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Optional[str]]] = None,
                 telegram=None, fanout=None):
        if dry_run is None:
            dry_run = os.getenv("OCTOPUS_LIVE_POSTING", "false").lower() not in ("1", "true", "yes")
        self.dry_run = dry_run
        self.tz_name = tz_name
        self.scorer = scorer or ReelScorer()
        self.harvest_worker = harvest_worker or HarvestWorker(scorer=self.scorer)
        self._media_builder = media_builder
        self._telegram = telegram
        self._fanout = fanout
        self.scheduler = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ lazy deps
    @property
    def fanout(self):
        if self._fanout is None:
            from publisher.octopus_fanout import OctopusFanoutEngine
            self._fanout = OctopusFanoutEngine()
        return self._fanout

    @property
    def telegram(self):
        if self._telegram is None:
            try:
                from bot.octopus_telegram_bot import OctopusTelegramBot
                self._telegram = OctopusTelegramBot()
            except Exception:
                self._telegram = False
        return self._telegram or None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger

        if self.scheduler and self.scheduler.running:
            return
        self.scheduler = BackgroundScheduler(timezone=ZoneInfo(self.tz_name),
                                             job_defaults={"coalesce": True, "max_instances": 1})
        niches = [n["id"] for n in get_all_niches()]
        # Single coordinator-level batched Apify harvest job every 180 min (strictly gated by IST Peak Windows + 150m cooldown)
        self.scheduler.add_job(
            self.harvest_all_eligible_niches,
            IntervalTrigger(minutes=HARVEST_INTERVAL_MINUTES, jitter=300),
            id="harvest:coordinator_batched",
            replace_existing=True,
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=45),
            misfire_grace_time=600,
        )
        self.scheduler.add_job(self.plan_all, CronTrigger(hour=0, minute=5), id="planner:daily", replace_existing=True)
        self.scheduler.add_job(self.housekeeping, CronTrigger(hour=3, minute=0), id="housekeeping:daily", replace_existing=True)
        # Wave-Staggered Fanout Processor (executes due Wave 2/3 tasks every 5 min inside IST peak windows)
        self.scheduler.add_job(
            self.process_due_waves,
            IntervalTrigger(minutes=5),
            id="waves:processor",
            replace_existing=True,
            misfire_grace_time=180,
        )
        # +6h Meta Insights & Winner Multiplication Evaluator (hourly)
        self.scheduler.add_job(
            self.evaluate_winner_multiplication,
            IntervalTrigger(minutes=60, jitter=120),
            id="insights:winner_multiplier",
            replace_existing=True,
            misfire_grace_time=600,
        )
        self.scheduler.start()
        self.plan_all()
        logger.info(f"Peak-Time Scheduler started ({len(niches)} niches, 1 batched Apify job every {HARVEST_INTERVAL_MINUTES}m, tz={self.tz_name}, dry_run={self.dry_run}).")

    def shutdown(self) -> None:
        if self.scheduler and self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    # ------------------------------------------------------------------ planning
    def plan_all(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        planned = []
        for n in get_all_niches():
            planned.extend(self.plan_niche(n["id"], now=now))
        return planned

    def plan_niche(self, niche_id: str, now: Optional[datetime] = None, days: int = 2,
                   replan: bool = False) -> List[Dict[str, Any]]:
        """Creates slot_runs for today + tomorrow (local tz) and registers prepare/publish jobs."""
        now = now or utcnow()
        sched = get_niche_schedule(niche_id)
        tz_name = sched.get("timezone") or self.tz_name
        local_today = now.astimezone(ZoneInfo(tz_name)).date()
        out = []

        if replan:
            self._drop_planned(niche_id, set(sched["slot_times"]) if sched.get("enabled") else set(), now)
        if sched.get("enabled"):
            for d in range(days):
                day = local_today + timedelta(days=d)
                for slot_time in sched["slot_times"]:
                    when = compute_scheduled_for(niche_id, day, slot_time, tz_name, int(sched.get("jitter_minutes", 8)))
                    if when < now - timedelta(minutes=MISFIRE_GRACE_MINUTES):
                        continue  # already passed
                    run = create_slot_run(niche_id, slot_time, day.isoformat(), when, dry_run=self.dry_run)
                    if run["status"] in ("PLANNED", "AWAITING_APPROVAL", "APPROVED"):
                        self._register_jobs(run, now)
                    out.append(run)

        # Also plan any per-page custom schedules belonging to this niche
        for ps in list_page_schedules(niche_id=niche_id):
            out.extend(self.plan_page(ps["account_id"], niche_id, now=now, days=days, replan=replan))
        return out

    def plan_page(self, account_id: str, niche_id: str, now: Optional[datetime] = None, days: int = 2,
                  replan: bool = False) -> List[Dict[str, Any]]:
        """Creates per-page slot_runs for an account with a custom schedule."""
        now = now or utcnow()
        ps = get_page_schedule(account_id, niche_id)
        if not ps.get("is_custom"):
            # Drop any previously planned page-specific slots if reset to niche default
            if replan:
                self._drop_planned(niche_id, set(), now, target_account_id=account_id)
            return []
        tz_name = ps.get("timezone") or self.tz_name
        local_today = now.astimezone(ZoneInfo(tz_name)).date()
        keep_keys = {f"{t}@{account_id}" for t in ps["slot_times"]} if ps.get("enabled") else set()
        if replan:
            self._drop_planned(niche_id, keep_keys, now, target_account_id=account_id)
        if not ps.get("enabled"):
            return []
        out = []
        for d in range(days):
            day = local_today + timedelta(days=d)
            for slot_time in ps["slot_times"]:
                slot_key = f"{slot_time}@{account_id}"
                when = compute_scheduled_for(f"{niche_id}:{account_id}", day, slot_time, tz_name, int(ps.get("jitter_minutes", 5)))
                if when < now - timedelta(minutes=MISFIRE_GRACE_MINUTES):
                    continue
                run = create_slot_run(niche_id, slot_key, day.isoformat(), when, dry_run=self.dry_run,
                                      target_account_id=account_id)
                if run["status"] in ("PLANNED", "AWAITING_APPROVAL", "APPROVED"):
                    self._register_jobs(run, now)
                out.append(run)
        return out

    def schedule_custom_timestamp(self, niche_id: str, run_date: str, slot_time: str,
                                  target_account_id: Optional[str] = None,
                                  reel_url: Optional[str] = None,
                                  dry_run: Optional[bool] = None) -> Dict[str, Any]:
        """Schedules an exact one-off post at a particular date & timestamp (0 jitter)."""
        now = utcnow()
        sched = get_niche_schedule(niche_id)
        tz_name = sched.get("timezone") or self.tz_name
        tz = ZoneInfo(tz_name)
        y, m, d = (int(x) for x in run_date.split("-"))
        hh, mm = (int(x) for x in slot_time.split(":"))
        local_dt = datetime(y, m, d, hh, mm, tzinfo=tz)
        when_utc = local_dt.astimezone(timezone.utc)
        if when_utc < now - timedelta(minutes=5):
            raise ValueError("Selected timestamp is in the past. Please choose a current or future timestamp.")

        suffix = f"@{target_account_id}" if target_account_id else ""
        slot_key = f"exact-{hh:02d}:{mm:02d}{suffix}"
        use_dry = self.dry_run if dry_run is None else bool(dry_run)
        run = create_slot_run(niche_id, slot_key, run_date, when_utc, dry_run=use_dry,
                              target_account_id=target_account_id)
        if reel_url:
            import re
            m_sc = re.search(r"/(?:reel|reels|p)/([A-Za-z0-9_-]+)", reel_url)
            shortcode = m_sc.group(1) if m_sc else f"exact_{int(time.time())}"
            cand_id = upsert_candidate({
                "niche_id": niche_id,
                "source_handle": "custom",
                "shortcode": shortcode,
                "permalink": reel_url,
                "caption": f"Exact-timestamp scheduled reel ({run_date} {slot_time})",
            })
            if cand_id:
                run = assign_candidate_to_slot(run["id"], cand_id)
        self._register_jobs(run, now)
        return get_slot_run(run["id"]) or run

    def _drop_planned(self, niche_id: str, keep_slots: set, now: datetime,
                      target_account_id: Optional[str] = None) -> None:
        for run in get_slot_runs(since=now - timedelta(minutes=MISFIRE_GRACE_MINUTES), niche_id=niche_id):
            if run["status"] != "PLANNED":
                continue
            # Never drop explicit one-off exact-timestamp or manual runs on daily cadence replan
            if str(run.get("slot_time", "")).startswith(("exact-", "manual-")):
                continue
            if target_account_id is not None:
                if run.get("target_account_id") != target_account_id:
                    continue
            else:
                if run.get("target_account_id") is not None:
                    continue
            if run["slot_time"] not in keep_slots:
                update_slot_run(run["id"], {"status": "SKIPPED", "error": "Removed: schedule changed"})
                self._remove_jobs(run["id"])

    def _register_jobs(self, run: Dict[str, Any], now: datetime) -> None:
        if not self.scheduler:
            return
        from apscheduler.triggers.date import DateTrigger
        when = from_iso(run["scheduled_for"])
        prep_at = when - timedelta(minutes=PRERENDER_LEAD_MINUTES)
        if run["status"] == "PLANNED":
            self.scheduler.add_job(self.prepare_slot, DateTrigger(run_date=max(prep_at, now + timedelta(seconds=5))),
                                   args=[run["id"]], id=f"prepare:{run['id']}", replace_existing=True,
                                   misfire_grace_time=PRERENDER_LEAD_MINUTES * 60)
        self.scheduler.add_job(self.publish_slot, DateTrigger(run_date=max(when, now + timedelta(seconds=10))),
                               args=[run["id"]], id=f"publish:{run['id']}", replace_existing=True,
                               misfire_grace_time=MISFIRE_GRACE_MINUTES * 60)

    def _remove_jobs(self, slot_run_id: int) -> None:
        if not self.scheduler:
            return
        for prefix in ("prepare", "publish"):
            try:
                self.scheduler.remove_job(f"{prefix}:{slot_run_id}")
            except Exception:
                pass

    # ------------------------------------------------------------------ dynamic arming
    def ensure_niche_armed(self, niche_id: str, trigger_immediate_harvest: bool = False) -> Dict[str, Any]:
        """
        Ensures a newly created or newly connected niche is immediately wired into the live
        APScheduler loop (recurring harvest job + 8/day posting slots) without requiring a restart.
        Optionally triggers an immediate background harvest so scraping starts right away.
        """
        if not niche_id:
            return {"armed": False}
        from storage.scheduler_db import save_niche_schedule, DEFAULT_SLOT_TIMES
        # Ensure niche has a persisted schedule row
        sched = get_niche_schedule(niche_id)
        if not sched.get("updated_at"):
            save_niche_schedule(niche_id, {"slot_times": sched.get("slot_times") or list(DEFAULT_SLOT_TIMES)})

        # Ensure the single coordinator-level batched harvest job is active (never spawn duplicate per-niche timers)
        harvest_job_registered = False
        if self.scheduler and self.scheduler.running:
            from apscheduler.triggers.interval import IntervalTrigger
            job_id = "harvest:coordinator_batched"
            if not self.scheduler.get_job(job_id):
                self.scheduler.add_job(
                    self.harvest_all_eligible_niches,
                    IntervalTrigger(minutes=HARVEST_INTERVAL_MINUTES, jitter=300),
                    id=job_id,
                    replace_existing=True,
                    next_run_time=datetime.now(timezone.utc) + timedelta(seconds=45),
                    misfire_grace_time=600,
                )
            harvest_job_registered = True

        # Plan upcoming 48h slots immediately
        planned = self.plan_niche(niche_id, replan=False)

        # Optional immediate harvest (still subject to IST gate & cooldown unless manually forced)
        harvest_started = False
        if trigger_immediate_harvest:
            def _bg_harvest():
                try:
                    self.harvest_all_eligible_niches(force=False)
                except Exception as exc:
                    logger.warning(f"[{niche_id}] immediate auto-harvest error: {exc}")
            threading.Thread(target=_bg_harvest, daemon=True).start()
            harvest_started = True

        logger.info(
            f"[{niche_id}] Auto-armed niche pipeline (planned_slots={len(planned)}, "
            f"harvest_job={harvest_job_registered}, immediate_harvest={harvest_started})."
        )
        return {
            "armed": True,
            "niche_id": niche_id,
            "planned_slots": len(planned),
            "harvest_job_registered": harvest_job_registered,
            "immediate_harvest_started": harvest_started,
        }

    def _schedule_window_open_harvest_retry(self, now_utc: Optional[datetime] = None) -> Optional[datetime]:
        """Schedules a one-shot retry at the next IST peak window opening (+45s) when gated."""
        if not (self.scheduler and self.scheduler.running):
            return None
        try:
            from apscheduler.triggers.date import DateTrigger
            target_utc = next_ist_peak_open_utc(now_utc=now_utc, tz_name=self.tz_name, offset_seconds=45)
            self.scheduler.add_job(
                self.harvest_all_eligible_niches,
                DateTrigger(run_date=target_utc),
                id="harvest:window_open_retry",
                replace_existing=True,
                misfire_grace_time=900,
            )
            logger.info(
                f"Queued next-window batched harvest retry at "
                f"{target_utc.astimezone(ZoneInfo(self.tz_name)).strftime('%Y-%m-%d %H:%M:%S IST')}."
            )
            return target_utc
        except Exception as exc:
            logger.debug(f"Could not queue window-open harvest retry: {exc}")
            return None

    # ------------------------------------------------------------------ harvest
    def harvest_all_eligible_niches(
        self,
        force: bool = False,
        check_window_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Single coordinator-level batched Apify harvest ($5/mo free-tier safe):
          1. Enforces IST Peak Windows (08:30-11:30, 12:30-16:30, 17:00-21:30 IST);
             spends $0.00 during Night Blackout (21:30-08:30) and Off-Peak Gaps,
             and schedules a one-shot retry when the next IST peak window opens.
          2. Enforces 270-minute minimum cooldown across restarts/deploys.
          3. Only includes niches that have BOTH active sources AND >=1 connected Meta account.
          4. Fires ONE single batched Apify Actor call across all eligible handles.
        """
        if not force:
            gate = check_ist_pre_scan_gate(now_utc=check_window_at, tz_name=self.tz_name)
            if not gate.get("eligible"):
                self._schedule_window_open_harvest_retry(now_utc=check_window_at)
                logger.info(f"Batched harvest skipped ($0.00): {gate.get('reason')}")
                return {"status": "gated", "apify_cost_usd": 0.0, "gate": gate}

        from scrapers.apify_harvester import ApifyBatchedHarvester
        apify = ApifyBatchedHarvester()
        if not apify.is_configured:
            return {"status": "unconfigured", "apify_cost_usd": 0.0}

        if not apify.cooldown.can_run(force=force):
            rem = apify.cooldown.seconds_remaining()
            logger.info(f"Batched harvest skipped ($0.00): cooldown active ({rem}s remaining).")
            return {"status": "cooldown_active", "seconds_remaining": rem, "apify_cost_usd": 0.0}

        handle_to_niches: Dict[str, List[str]] = {}
        eligible_niches: List[str] = []
        for n in get_all_niches():
            nid = n["id"]
            cluster = get_niche_cluster(nid, allow_placeholders=False)
            accounts = cluster.get("accounts") or []
            sources = [s for s in cluster.get("sources") or [] if s.get("source_type") == "instagram_handle"]
            if not sources or (not force and not accounts):
                continue
            eligible_niches.append(nid)
            for s in sources:
                h = (s.get("source_value") or "").strip().lstrip("@").lower()
                if h:
                    handle_to_niches.setdefault(h, [])
                    if nid not in handle_to_niches[h]:
                        handle_to_niches[h].append(nid)

        if not handle_to_niches:
            logger.info("Batched harvest skipped ($0.00): no niches have both connected IG accounts and active sources.")
            return {"status": "no_eligible_sources", "eligible_niches": [], "apify_cost_usd": 0.0}

        all_handles = list(handle_to_niches.keys())
        scan = apify.scan_handles_batched(all_handles)
        apify.cooldown.mark_run(summary=f"{len(eligible_niches)} niches / {len(all_handles)} handles")

        routed_counts: Dict[str, int] = {nid: 0 for nid in eligible_niches}
        from storage.db import is_source_already_scraped
        for it in scan.get("items") or []:
            if is_source_already_scraped(it.get("url", "")):
                continue
            owner = (it.get("ownerUsername") or "").strip().lstrip("@").lower()
            target_nids = handle_to_niches.get(owner) or eligible_niches
            ts = from_iso(it.get("timestamp"))
            for nid in target_nids:
                upsert_candidate({
                    "niche_id": nid,
                    "source_handle": owner,
                    "shortcode": it["shortCode"],
                    "permalink": it["url"],
                    "caption": it.get("caption", ""),
                    "posted_at": to_iso(ts) if ts else None,
                    "like_count": it.get("likesCount"),
                    "comments_count": it.get("commentsCount"),
                    "view_count": it.get("videoViewCount"),
                    "media_type": it.get("media_type", "VIDEO"),
                })
                routed_counts[nid] = routed_counts.get(nid, 0) + 1

        for nid in eligible_niches:
            try:
                self.scorer.score_niche(nid)
            except Exception as e:
                logger.warning(f"[{nid}] scoring skipped: {e}")

        report = {
            "status": scan.get("status", "success"),
            "engine": "apify_coordinator_batched",
            "eligible_niches": eligible_niches,
            "sources_scanned": len(all_handles),
            "routed_counts": routed_counts,
            "apify_cost_usd": scan.get("cost_usd", 0.0),
            "budget": scan.get("budget", apify.budget.status()),
        }
        logger.info(f"Coordinator Batched Harvest complete: {report}")
        return report

    def harvest_niche(self, niche_id: str, force: bool = False) -> Dict[str, Any]:
        if not force:
            gate = check_ist_pre_scan_gate(niche_id=niche_id, tz_name=self.tz_name)
            if not gate.get("eligible"):
                logger.info(f"[{niche_id}] harvest skipped ($0.00): {gate.get('reason')}")
                return {"niche_id": niche_id, "status": "gated", "apify_cost_usd": 0.0, "gate": gate}
            cluster = get_niche_cluster(niche_id, allow_placeholders=False)
            if not (cluster.get("accounts") or []):
                logger.info(f"[{niche_id}] harvest skipped ($0.00): 0 connected IG accounts.")
                return {"niche_id": niche_id, "status": "no_connected_accounts", "apify_cost_usd": 0.0}
        try:
            return self.harvest_worker.harvest_niche(niche_id)
        except Exception as e:
            logger.error(f"[{niche_id}] harvest failed: {e}", exc_info=True)
            return {"niche_id": niche_id, "error": str(e)}

    # ------------------------------------------------------------------ media build
    def build_master_reel(self, candidate: Dict[str, Any], cluster: Dict[str, Any]) -> Optional[str]:
        """Download -> AI hook & caption -> 9:16 master render. Returns reel_id or None."""
        if self._media_builder:
            return self._media_builder(candidate, cluster)

        from scrapers.instagram_harvester import InstagramHarvester
        from scrapers.content_harvester import ContentHarvester
        from processors.ai_enricher import AIEnricher
        from renderers.video_compositor import VideoCompositor

        niche = cluster.get("niche") or {}
        auto_cfg = cluster.get("automation_config") or {}
        niche_id = niche.get("id") or candidate["niche_id"]
        name = niche.get("name", niche_id)
        task_id = f"slot_{niche_id}_{uuid.uuid4().hex[:6]}"

        dl = ContentHarvester().download_media_3tier(candidate["permalink"], custom_id=task_id)
        if not dl or not dl.get("filepath"):
            dl = InstagramHarvester().download_reel(candidate["permalink"], custom_id=task_id)
        if not dl or not dl.get("filepath"):
            logger.warning(f"[{niche_id}] download failed: {candidate['permalink']}")
            return None

        accounts = cluster.get("accounts", [])
        primary = accounts[0] if accounts else {"id": niche_id, "handle": f"@{niche_id}.hub", "display_name": name}
        raw_tags = auto_cfg.get("custom_hashtags") or niche.get("default_hashtags") or ""
        tags_list = [t.strip() for t in str(raw_tags).split() if t.strip()]
        ch = ChannelProfile(handle=primary.get("handle"), display_name=primary.get("display_name", name), niche=niche_id,
                            logo_filename=f"logo_{primary.get('id', niche_id)}.png", subreddits=[],
                            default_hashtags=tags_list, cta_link="")
        from renderers.niche_templates import get_template_for_niche
        niche_tpl = get_template_for_niche(niche_id)
        is_raw_passthrough = (
            getattr(niche_tpl, "render_profile", "") in ("raw_passthrough", "raw_full_bleed")
            or getattr(niche_tpl, "id", "") == "girls_raw"
        )
        orig_title = dl.get("title") or (candidate.get("caption") or "")[:60]
        orig_desc = dl.get("description") or candidate.get("caption") or ""
        credit = candidate.get("source_handle", "")
        cta_tpl = auto_cfg.get("cta_template") or niche.get("cta_text") or f"Follow for daily {name}!"
        cta_rendered = cta_tpl.replace("@{handle}", primary.get("handle", "")).replace("{handle}", primary.get("handle", "").lstrip("@")).replace("@{destination_account}", primary.get("handle", ""))
        include_attr = auto_cfg.get("include_attribution", True)
        credit_line = f"\n\nCredit: @{credit}" if (include_attr and credit) else ""

        if is_raw_passthrough:
            # Pure AS-IS video passthrough (zero text written onto video); preserve scraped post caption
            hook = ""
            hashtags_block = str(raw_tags).strip()
            full_caption = "\n\n".join(p for p in (orig_desc.strip(), cta_rendered.strip(), hashtags_block) if p) + credit_line
        else:
            hook_formula = auto_cfg.get("hook_style") or "curiosity"
            enriched = AIEnricher().generate_hook_and_caption(orig_title, orig_desc, ch, formula=hook_formula)
            hook = (auto_cfg.get("custom_headline") or "").strip() or enriched.get("hook_text", orig_title)
            hashtags_block = str(raw_tags).strip() or enriched.get("hashtags", "")
            full_caption = (f"{hook}\n\n{enriched.get('full_caption', '')}\n\n"
                            f"{cta_rendered}\n\n"
                            f"{hashtags_block}{credit_line}").strip()
        rendered_name = f"{task_id}.mp4"
        rendered = VideoCompositor().build_reel(raw_video_path=dl["filepath"], hook_text=hook, channel=ch,
                                                output_filename=rendered_name, credit_handle=credit if include_attr else None)
        if not rendered:
            return None
        update_candidate(candidate["id"], {"raw_video_path": dl["filepath"]})
        insert_or_update_reel({
            "id": task_id, "source_url": candidate["permalink"], "original_title": orig_title,
            "hook_text": hook, "caption": full_caption, "raw_video_path": dl["filepath"],
            "rendered_video_path": rendered, "rendered_filename": rendered_name, "status": "READY_FOR_PUBLISH",
        })
        return task_id

    # ------------------------------------------------------------------ sorted per-page plugin build & publish
    def prepare_plugin_multipage_tasks(
        self,
        slot_run_id: int,
        candidate: Dict[str, Any],
        cluster: Dict[str, Any],
        account_ids: List[str],
    ) -> Dict[str, Any]:
        """
        Downloads a candidate ONCE via Tier-1 zero-cost Apify CDN cache, deduplicates per destination
        page (`shortcode + page_id`), and renders a sorted, isolated, uniquely branded package for
        EVERY connected destination page under `output/runs/slot_{slot_run_id}/{account_id}/`.
        Supports BOTH Posts (Carousels / Photos) and Reels cleanly.
        """
        from scrapers.content_harvester import ContentHarvester
        from scrapers.instagram_harvester import InstagramHarvester
        from processors.niche_plugin_base import get_niche_plugin
        from renderers.niche_templates import get_template_for_niche
        from publisher.meta_graph_api import MetaReelsPublisher
        from storage.db import filter_unpublished_accounts_for_shortcode
        import shutil as _shutil

        niche = cluster.get("niche") or {}
        niche_id = niche.get("id") or candidate["niche_id"]
        shortcode = str(candidate.get("shortcode") or uuid.uuid4().hex[:8])
        all_accs = {a["id"]: a for a in (cluster.get("accounts") or [])}
        target_accounts = [all_accs[aid] for aid in sorted(account_ids) if aid in all_accs]
        if not target_accounts:
            return {"success": False, "error": "No matching active destination accounts"}

        dedup = filter_unpublished_accounts_for_shortcode(shortcode, target_accounts)
        eligible_accounts = dedup.get("eligible") or []
        if not eligible_accounts:
            return {"success": False, "error": f"Shortcode {shortcode} already published on all target pages"}

        task_root = f"slot_{slot_run_id}_{shortcode}"
        dl = ContentHarvester().download_media_3tier(candidate["permalink"], custom_id=task_root)
        if not dl or (not dl.get("filepath") and not dl.get("slide_paths")):
            dl = InstagramHarvester().download_reel(candidate["permalink"], custom_id=task_root)
        if not dl or (not dl.get("filepath") and not dl.get("slide_paths")):
            return {"success": False, "error": f"Media download failed for {candidate['permalink']}"}

        raw_slides_list = list(dl.get("slide_paths") or dl.get("slides") or [])
        slide_paths: List[str] = []
        for _item in raw_slides_list:
            _sp = _item.get("filepath") if isinstance(_item, dict) else str(_item or "")
            if _sp and Path(_sp).exists():
                slide_paths.append(str(_sp))
        if not slide_paths and dl.get("filepath") and Path(str(dl["filepath"])).exists():
            slide_paths = [str(dl["filepath"])]
        if not slide_paths:
            return {"success": False, "error": f"No valid local media files downloaded for {candidate['permalink']}"}

        cand_lane = classify_content_lane(candidate.get("media_type"))
        is_post = cand_lane == "POST" or len(slide_paths) > 1 or (
            len(slide_paths) == 1 and str(slide_paths[0]).lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
        )

        plugin = get_niche_plugin(niche_id)
        tpl = get_template_for_niche(niche_id)
        raw_caption = dl.get("description") or candidate.get("caption") or ""
        source_handle = candidate.get("source_handle", "")

        runs_base = Path(settings.OUTPUT_DIR) / "runs" / f"slot_{slot_run_id}"
        runs_base.mkdir(parents=True, exist_ok=True)

        per_page_tasks: List[Dict[str, Any]] = []
        primary_rendered = ""
        primary_caption = ""
        primary_hook = ""
        shared_logo_reel_cache: Dict[str, str] = {}

        for acc in eligible_accounts:
            acc_id = str(acc["id"])
            page_dir = runs_base / acc_id
            page_dir.mkdir(parents=True, exist_ok=True)
            page_task_id = f"slot{slot_run_id}_{acc_id}_{shortcode}"

            # Unique per-page context so ZERO branding leaks across pages
            ctx = {
                "caption": raw_caption,
                "raw_caption": raw_caption,
                "source_handle": source_handle,
                "source_username": source_handle,
                "task_id": page_task_id,
                "output_dir": str(page_dir),
            }
            if plugin is not None:
                if is_post:
                    edit_res = plugin.process_carousel(slide_paths, acc, tpl, ctx)
                else:
                    shared_key = (
                        f"{niche_id}:{acc.get('logo_path') or 'niche_default'}"
                        if getattr(plugin, "plugin_id", "") == "party_culture_logo" else None
                    )
                    if shared_key and shared_key in shared_logo_reel_cache and Path(shared_logo_reel_cache[shared_key]).exists():
                        edit_res = {"success": True, "reel_path": shared_logo_reel_cache[shared_key]}
                    else:
                        edit_res = plugin.process_reel(slide_paths[0], acc, tpl, ctx)
                        if shared_key and edit_res and edit_res.get("success") and edit_res.get("reel_path"):
                            shared_logo_reel_cache[shared_key] = str(edit_res["reel_path"])
                cap_res = plugin.build_caption(raw_caption, source_handle, acc, tpl)
                final_caption = cap_res.get("caption") if isinstance(cap_res, dict) else str(cap_res or "")
            else:
                # Generic clean copy for non-plugin niches on POST lane
                edit_res = {"success": True, "slides": slide_paths} if is_post else {"success": True, "reel_path": slide_paths[0]}
                final_caption = raw_caption

            if not edit_res or not edit_res.get("success", True):
                logger.warning(f"[{niche_id}] Page {acc_id} render failed for {shortcode}: {edit_res}")
                continue

            # Organize & copy rendered outputs cleanly into `output/runs/slot_{id}/{account_id}/`
            out_slides: List[str] = []
            raw_out_slides = edit_res.get("output_slides") or edit_res.get("slides") or edit_res.get("slide_paths") or []
            for idx_s, sp in enumerate(raw_out_slides, start=1):
                sp_str = (
                    sp.get("output_path") or sp.get("filepath") or sp.get("path") or ""
                    if isinstance(sp, dict)
                    else str(sp or "")
                )
                if not sp_str:
                    continue
                sp_path = Path(sp_str)
                if not sp_path.exists():
                    continue
                dest = page_dir / f"slide_{idx_s:02d}{sp_path.suffix.lower()}"
                if sp_path.suffix.lower() in (".jpg", ".jpeg", ".png"):
                    dest = page_dir / f"slide_{idx_s:02d}.jpg"
                    comp = MetaReelsPublisher.enforce_meta_aspect_ratio_jpeg(str(sp_path), output_path=str(dest))
                    out_slides.append(str(comp.get("filepath") or dest))
                else:
                    if sp_path.resolve() != dest.resolve():
                        _shutil.copy2(sp_path, dest)
                    out_slides.append(str(dest))

            out_reel = ""
            raw_reel = edit_res.get("reel_path") or edit_res.get("output_path") or ""
            if raw_reel and Path(raw_reel).exists():
                rp = Path(raw_reel)
                dest_r = page_dir / f"reel{rp.suffix.lower()}"
                if rp.resolve() != dest_r.resolve():
                    _shutil.copy2(rp, dest_r)
                out_reel = str(dest_r)

            out_story = ""
            raw_story = edit_res.get("story_path") or ""
            if raw_story and Path(raw_story).exists():
                stp = Path(raw_story)
                dest_s = page_dir / f"story{stp.suffix.lower()}"
                if stp.resolve() != dest_s.resolve():
                    _shutil.copy2(stp, dest_s)
                out_story = str(dest_s)

            if not out_slides and not out_reel:
                continue

            if not primary_rendered:
                primary_rendered = out_reel or out_slides[0]
                primary_caption = final_caption
                primary_hook = str(edit_res.get("hook_text") or (raw_caption[:60] if raw_caption else shortcode))

            per_page_tasks.append({
                "account_id": acc_id,
                "handle": acc.get("handle", f"@{acc_id}"),
                "middle_brand_name": acc.get("middle_brand_name") or acc.get("display_name") or acc_id.upper(),
                "brand_color": acc.get("brand_color") or "",
                "sub_angle": acc.get("sub_angle") or "",
                "niche_id": niche_id,
                "shortcode": shortcode,
                "candidate_id": candidate.get("id"),
                "content_lane": "POST" if is_post else "REEL",
                "output_dir": str(page_dir),
                "slide_paths": out_slides,
                "reel_path": out_reel,
                "story_path": out_story,
                "caption": final_caption,
                "first_comment": str(edit_res.get("first_comment") or ""),
            })

        if not per_page_tasks:
            return {"success": False, "error": "All destination page renders failed"}

        reel_id = f"slot_{slot_run_id}_{shortcode}"
        update_candidate(candidate["id"], {"raw_video_path": slide_paths[0]})
        insert_or_update_reel({
            "id": reel_id,
            "source_url": candidate["permalink"],
            "original_title": (raw_caption or shortcode)[:80],
            "hook_text": primary_hook,
            "caption": primary_caption,
            "raw_video_path": slide_paths[0],
            "rendered_video_path": primary_rendered,
            "rendered_filename": Path(primary_rendered).name,
            "status": "READY_FOR_PUBLISH",
        })
        return {
            "success": True,
            "reel_id": reel_id,
            "execution_mode": "plugin_multipage",
            "content_lane": "POST" if is_post else "REEL",
            "shortcode": shortcode,
            "tasks": per_page_tasks,
            "skipped_duplicates": [a["id"] for a in (dedup.get("duplicates") or [])],
        }

    def execute_plugin_multipage_publish(
        self,
        slot_run_id: int,
        run: Dict[str, Any],
        payload: Dict[str, Any],
        dry_run: bool = True,
        sleep_fn=None,
        use_wave_staggering: bool = True,
    ) -> Dict[str, Any]:
        """
        Publishes sorted per-page Posts (Carousels/Photos) and Reels with:
          - Wave-Staggered Fanout: Wave 1 (Page 1) publishes live immediately; Wave 2+ (Pages 2..N)
            are enqueued into `wave_queue` spaced 75-150 min apart instead of 30s simultaneous blasts.
          - Per-Account Warm-Up Ramp & Health Gate (`account_guard`) before live publishing.
          - Automated First-Comment Debate Trigger via official Meta Graph API (`post_first_comment`).
          - Automatic `post_insights` registration for `+6h` Winner Multiplication.
        """
        from publisher.meta_graph_api import MetaReelsPublisher
        from storage.db import get_account_by_id, record_broadcast_log, record_published_page_shortcode
        from storage.scheduler_db import account_guard

        tasks = payload.get("tasks") or []
        reel_id = run.get("reel_id") or f"slot_{slot_run_id}"
        niche_id = run.get("niche_id", "")
        shortcode = payload.get("shortcode", "")
        sleeper = sleep_fn or time.sleep

        posted = 0
        waves_enqueued = 0
        first_comments_posted = 0
        skipped: List[str] = []
        base_url = str(settings.PUBLIC_BASE_URL or "").rstrip("/")

        def _to_public_url(local_path: str) -> str:
            if not local_path:
                return ""
            try:
                rel = Path(local_path).resolve().relative_to(Path(settings.OUTPUT_DIR).resolve()).as_posix()
                return f"{base_url}/output/{rel}" if base_url else f"/output/{rel}"
            except Exception:
                return f"{base_url}/output/{Path(local_path).name}" if base_url else f"/output/{Path(local_path).name}"

        cumulative_wave_delay = 0
        for idx, t in enumerate(tasks):
            acc_id = t["account_id"]

            if dry_run:
                record_broadcast_log({
                    "reel_id": reel_id,
                    "account_id": acc_id,
                    "rendered_video_path": t.get("reel_path") or (t.get("slide_paths") or [""])[0],
                    "rendered_filename": Path(t.get("reel_path") or (t.get("slide_paths") or ["slide.jpg"])[0]).name,
                    "status": "READY",
                    "instagram_media_id": None,
                    "instagram_post_url": None,
                    "error_message": None,
                    "published_at": None,
                })
                posted += 1
                continue

            # Upgrade #1: Enqueue Wave 2+ tasks (75-150m staggered) instead of 30-45s simultaneous blasts!
            task_wave_no = int(t.get("wave_number") or (idx + 1))
            task_delay_min = int(t.get("delay_minutes") or 0)
            if use_wave_staggering and len(tasks) > 1 and (task_wave_no > 1 or (task_wave_no == 0 and idx > 0)):
                if task_delay_min <= 0:
                    seed_str = f"{slot_run_id}|{t.get('shortcode') or shortcode}|{acc_id}|{idx}"
                    seed_int = int(hashlib.sha256(seed_str.encode("utf-8")).hexdigest()[:10], 16)
                    cumulative_wave_delay += random.Random(seed_int).randint(WAVE_MIN_GAP_MINUTES, WAVE_MAX_GAP_MINUTES)
                    task_delay_min = cumulative_wave_delay
                wave_when = utcnow() + timedelta(minutes=task_delay_min)
                t_sc = str(t.get("shortcode") or shortcode or f"{reel_id}_{idx}")
                enqueue_wave_task(
                    niche_id=niche_id,
                    shortcode=t_sc,
                    account_id=acc_id,
                    scheduled_for=wave_when,
                    wave_number=max(2, task_wave_no),
                    slot_run_id=slot_run_id,
                    candidate_id=t.get("candidate_id") or run.get("candidate_id"),
                    reangle_hook=True,
                    payload={"task": t, "reel_id": reel_id, "shortcode": t_sc},
                )
                waves_enqueued += 1
                logger.info(f"[{niche_id}] Enqueued Wave {max(2, task_wave_no)} for {acc_id} (+{task_delay_min}m, shortcode={t_sc}).")
                continue

            if idx > 0 and not use_wave_staggering:
                sleeper(random.randint(30, 45))

            acc = get_account_by_id(acc_id)
            if not acc or not acc.get("access_token") or not acc.get("ig_user_id"):
                skipped.append(f"{acc_id}: missing credentials")
                continue

            # Upgrade #2: Warm-Up Ramp & Account Health Guard
            guard_reason = account_guard(acc_id, account=acc)
            if guard_reason:
                skipped.append(f"{acc_id}: {guard_reason}")
                continue

            pub = MetaReelsPublisher(ig_user_id=acc["ig_user_id"], access_token=acc["access_token"])
            pf = pub.preflight_token_check()
            if not pf.get("valid"):
                skipped.append(f"{acc_id}: {pf.get('diagnostic', 'token invalid')}")
                continue

            story_url = _to_public_url(t.get("story_path", "")) if t.get("story_path") else None
            caption = t.get("caption", "")
            slides = t.get("slide_paths") or []
            reel_path = t.get("reel_path") or ""

            if t.get("content_lane") == "POST" and len(slides) >= 2:
                slide_payloads = [
                    {
                        "type": "video" if str(sp).lower().endswith((".mp4", ".mov", ".m4v", ".webm", ".mkv")) else "image",
                        "filepath": sp,
                        "url": _to_public_url(sp),
                    }
                    for sp in slides
                ]
                res = pub.publish_carousel(slides=slide_payloads, caption=caption, dry_run=False, batch_size=4, max_slides=20)
                if story_url and isinstance(res, dict) and res.get("success"):
                    try:
                        res["story_result"] = pub.publish_photo_story(image_public_url=story_url, dry_run=False)
                    except Exception as st_exc:
                        logger.warning(f"[{acc_id}] Carousel Companion Story skipped: {st_exc}")
                m_type = "CAROUSEL_ALBUM"
            elif t.get("content_lane") == "POST" and len(slides) == 1:
                res = pub.publish_photo(image_public_url=_to_public_url(slides[0]), caption=caption, local_path=slides[0], dry_run=False)
                if story_url and isinstance(res, dict) and res.get("success"):
                    try:
                        res["story_result"] = pub.publish_photo_story(image_public_url=story_url, dry_run=False)
                    except Exception as st_exc:
                        logger.warning(f"[{acc_id}] Photo Companion Story skipped: {st_exc}")
                m_type = "IMAGE"
            else:
                res = pub.publish_reel(_to_public_url(reel_path), caption=caption, auto_share_to_story=bool(story_url), dry_run=False)
                m_type = "REEL"

            ok = bool(
                res
                and (
                    res.get("success")
                    or res.get("status") == "success"
                    or res.get("media_id")
                    or res.get("instagram_media_id")
                    or res.get("id")
                )
            )
            media_id = (res or {}).get("media_id") or (res or {}).get("instagram_media_id") or (res or {}).get("id")
            post_url = (res or {}).get("permalink") or (res or {}).get("instagram_post_url")
            now_iso = to_iso(utcnow())
            record_broadcast_log({
                "reel_id": reel_id,
                "account_id": acc_id,
                "rendered_video_path": reel_path or (slides[0] if slides else ""),
                "rendered_filename": Path(reel_path or (slides[0] if slides else "slide.jpg")).name,
                "status": "PUBLISHED" if ok else "FAILED",
                "instagram_media_id": str(media_id) if media_id else None,
                "instagram_post_url": post_url,
                "error_message": None if ok else str((res or {}).get("error") or (res or {}).get("diagnostic") or "publish failed"),
                "published_at": now_iso if ok else None,
            })
            if ok:
                posted += 1
                if shortcode:
                    record_published_page_shortcode(shortcode, acc_id, niche_id=niche_id)
                # Upgrade #3: Automated First-Comment Debate Trigger (non-fatal)
                fc_text = str(t.get("first_comment") or "").strip()
                if media_id and fc_text and int(acc.get("auto_first_comment", 1)):
                    fc_res = pub.post_first_comment(str(media_id), fc_text, dry_run=False)
                    if fc_res.get("success"):
                        first_comments_posted += 1
                # Upgrade #4: Register post for +6h Meta Insights & Winner Multiplication
                if media_id:
                    try:
                        upsert_post_insight({
                            "media_id": str(media_id),
                            "account_id": acc_id,
                            "niche_id": niche_id,
                            "candidate_id": t.get("candidate_id") or run.get("candidate_id"),
                            "shortcode": shortcode,
                            "media_type": m_type,
                            "published_at": now_iso,
                        })
                    except Exception as ins_err:
                        logger.debug(f"Insight registration skipped for {media_id}: {ins_err}")
            else:
                skipped.append(f"{acc_id}: publish failed")

        return {
            "successful_posts_count": posted,
            "waves_enqueued": waves_enqueued,
            "first_comments_posted": first_comments_posted,
            "skipped_accounts": skipped,
            "total_tasks": len(tasks),
        }

    # ------------------------------------------------------------------ Wave Queue & +6h Winner Multiplication
    def process_due_waves(self, now: Optional[datetime] = None, dry_run: Optional[bool] = None) -> Dict[str, Any]:
        """
        Executes due Wave 2 (staggered 75-150m) and Wave 3 (+6h/+24h Winner Multiplication) tasks
        strictly inside active IST peak windows and respecting per-page warm-up guards.
        """
        now = now or utcnow()
        use_dry = self.dry_run if dry_run is None else bool(dry_run)
        gate = check_ist_pre_scan_gate(now_utc=now, tz_name=self.tz_name, live_meta_check=False)
        if not gate.get("eligible") and not use_dry:
            return {"processed": 0, "skipped_reason": gate.get("reason")}

        due = list_due_wave_tasks(now=now, limit=15)
        executed = 0
        failed = 0
        for wtask in due:
            wt_id = int(wtask["id"])
            pl = wtask.get("payload") or {}
            single_task = pl.get("task")
            # Wave 3 Winner Multiplication tasks render fresh on-the-fly for their target page
            if not single_task and wtask.get("candidate_id"):
                cand = get_candidate(int(wtask["candidate_id"]))
                if cand:
                    cluster = get_niche_cluster(wtask["niche_id"])
                    mp = self.prepare_plugin_multipage_tasks(
                        slot_run_id=int(wtask.get("slot_run_id") or 0),
                        candidate=cand,
                        cluster=cluster,
                        account_ids=[wtask["account_id"]],
                    )
                    if mp.get("success") and mp.get("tasks"):
                        single_task = mp["tasks"][0]
            if not single_task:
                mark_wave_task(wt_id, "SKIPPED", error="missing prepared task payload")
                continue
            try:
                res = self.execute_plugin_multipage_publish(
                    slot_run_id=int(wtask.get("slot_run_id") or 0),
                    run={"niche_id": wtask["niche_id"], "reel_id": pl.get("reel_id") or f"wave_{wt_id}", "candidate_id": wtask.get("candidate_id")},
                    payload={"shortcode": wtask["shortcode"], "tasks": [single_task]},
                    dry_run=use_dry,
                    use_wave_staggering=False,
                )
                if res.get("successful_posts_count", 0) > 0:
                    mark_wave_task(wt_id, "PUBLISHED")
                    executed += 1
                else:
                    mark_wave_task(wt_id, "SKIPPED", error="; ".join(res.get("skipped_accounts") or ["skipped"]))
            except Exception as exc:
                mark_wave_task(wt_id, "FAILED", error=str(exc))
                failed += 1
        return {"due": len(due), "executed": executed, "failed": failed}

    def evaluate_winner_multiplication(
        self,
        now: Optional[datetime] = None,
        min_age_hours: float = 6.0,
        max_age_hours: float = 48.0,
        insights_fetcher: Optional[Callable[[Dict[str, Any], str, str], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Upgrade #4: +6h Meta Insights Evaluator & Winner Multiplication Engine.
          1. Pulls Meta Insights (`reach`, `shares`, `saved`, `likes`, `comments`) for posts aged 6..48h.
          2. Identifies PROVEN WINNERS (`sends_per_reach >= 1.0%` OR `saves_per_reach >= 2.0%` OR `virality_score >= 6.5`).
          3. Automatically enqueues staggered Wave 3 tasks (`+2h..+24h`) onto remaining unpublished active
             pages in the same niche with `reangle_hook = True`, so winning stories compound safely!
        """
        from publisher.meta_graph_api import MetaReelsPublisher
        from storage.db import filter_unpublished_accounts_for_shortcode, get_account_by_id

        now = now or utcnow()
        rows = list_post_insights(limit=100)
        checked = 0
        winners_found = 0
        wave3_enqueued = 0

        for row in rows:
            if int(row.get("winner_multiplied") or 0) == 1:
                continue
            pub_dt = from_iso(row.get("published_at"))
            if pub_dt:
                age_h = (now - pub_dt).total_seconds() / 3600.0
                if age_h < min_age_hours or age_h > max_age_hours:
                    continue

            acc = get_account_by_id(row["account_id"])
            if insights_fetcher is not None:
                metrics = insights_fetcher(acc or {}, row["media_id"], row.get("media_type", "REEL"))
            else:
                if not acc or not acc.get("access_token") or not acc.get("ig_user_id"):
                    continue
                pub = MetaReelsPublisher(acc["ig_user_id"], acc["access_token"])
                metrics = pub.fetch_media_insights(row["media_id"], media_type=row.get("media_type", "REEL"))

            if not metrics or not metrics.get("success", True):
                continue

            updated = upsert_post_insight({**row, **metrics})
            checked += 1

            if int(updated.get("is_winner") or 0) == 1 and int(updated.get("winner_multiplied") or 0) == 0:
                winners_found += 1
                niche_id = updated.get("niche_id") or row.get("niche_id") or ""
                shortcode = updated.get("shortcode") or row.get("shortcode") or ""
                if not niche_id or not shortcode:
                    continue
                cluster = get_niche_cluster(niche_id)
                active_accs = [
                    a for a in (cluster.get("accounts") or [])
                    if a.get("is_active", 1) and a["id"] != row["account_id"]
                ]
                dedup = filter_unpublished_accounts_for_shortcode(shortcode, active_accs)
                eligible_targets = dedup.get("eligible") or []
                for idx_w, target_acc in enumerate(eligible_targets):
                    pol = compute_account_warmup_policy(target_acc, now=now)
                    if not pol.get("eligible"):
                        continue
                    # Stagger Wave 3 across remaining pages over +2h .. +24h
                    delay_h = min(24.0, 2.0 + idx_w * 3.0)
                    enqueue_wave_task(
                        niche_id=niche_id,
                        shortcode=shortcode,
                        account_id=target_acc["id"],
                        scheduled_for=now + timedelta(hours=delay_h),
                        wave_number=3,
                        candidate_id=updated.get("candidate_id"),
                        reangle_hook=True,
                        payload={
                            "winner_source_media_id": updated["media_id"],
                            "winner_virality_score": updated.get("virality_score", 0.0),
                            "shortcode": shortcode,
                            "niche_id": niche_id,
                            "account_id": target_acc["id"],
                        },
                    )
                    wave3_enqueued += 1
                mark_insight_winner_multiplied(updated["media_id"])

        return {
            "checked": checked,
            "winners_found": winners_found,
            "wave3_enqueued": wave3_enqueued,
        }

    # ------------------------------------------------------------------ prepare (T-30)
    def prepare_slot(self, slot_run_id: int, exclude_candidate_ids: Optional[List[int]] = None,
                     now: Optional[datetime] = None) -> Dict[str, Any]:
        with self._lock:
            run = get_slot_run(slot_run_id)
            if not run or run["status"] not in ("PLANNED",):
                return run or {}
            niche_id = run["niche_id"]
            now = now or utcnow()
            sched = get_niche_schedule(niche_id)
            cluster = get_niche_cluster(niche_id)
            if run.get("target_account_id"):
                account_ids = [run["target_account_id"]]
            else:
                custom_page_ids = {ps["account_id"] for ps in list_page_schedules(niche_id=niche_id) if ps.get("enabled")}
                account_ids = [
                    a["id"] for a in cluster.get("accounts", [])
                    if a.get("is_active", 1) and a["id"] not in custom_page_ids
                ]
            if not account_ids:
                update_slot_run(slot_run_id, {"status": "SKIPPED", "error": "No active accounts in niche"})
                return get_slot_run(slot_run_id)

            tz = ZoneInfo(sched.get("timezone") or self.tz_name)
            local_day_start = datetime.combine(now.astimezone(tz).date(), datetime.min.time(), tzinfo=tz)
            preferred_lane = get_slot_content_lane(run.get("slot_time", ""), sched.get("slot_times"))
            ranked = self.scorer.rank_for_slot(
                niche_id, sched, now=now,
                day_start_utc=local_day_start.astimezone(timezone.utc),
                preferred_lane=preferred_lane,
            )
            if not ranked:
                # Pool empty -> run on-demand harvest when either NOW or the upcoming slot publish time
                # falls inside an active IST Peak Window (fixes T-30m off-peak buffers at 08:15/12:10/16:45 IST),
                # while strictly preserving the 270-minute Apify cooldown and $5/mo cap.
                slot_sched_dt = from_iso(run.get("scheduled_for"))
                now_gate = check_ist_pre_scan_gate(now_utc=now, tz_name=self.tz_name)
                slot_gate = (
                    check_ist_pre_scan_gate(now_utc=slot_sched_dt, tz_name=self.tz_name)
                    if slot_sched_dt else now_gate
                )
                effective_window_dt = None
                if now_gate.get("eligible"):
                    effective_window_dt = now
                elif slot_gate.get("eligible"):
                    effective_window_dt = slot_sched_dt

                if effective_window_dt is not None:
                    self.harvest_all_eligible_niches(force=False, check_window_at=effective_window_dt)
                    ranked = self.scorer.rank_for_slot(
                        niche_id, sched, now=now,
                        day_start_utc=local_day_start.astimezone(timezone.utc),
                        preferred_lane=preferred_lane,
                    )
                    if not ranked:
                        # Meta Discovery fallback / mocked worker fallback when Apify yielded nothing and cooldown isn't locked
                        try:
                            from scrapers.apify_harvester import ApifyCooldownGuard
                            cd_ok = ApifyCooldownGuard().can_run()
                        except Exception:
                            cd_ok = True
                        if cd_ok:
                            self.harvest_niche(niche_id, force=not now_gate.get("eligible"))
                            ranked = self.scorer.rank_for_slot(
                                niche_id, sched, now=now,
                                day_start_utc=local_day_start.astimezone(timezone.utc),
                                preferred_lane=preferred_lane,
                            )
                else:
                    self.harvest_niche(niche_id)
                    ranked = self.scorer.rank_for_slot(
                        niche_id, sched, now=now,
                        day_start_utc=local_day_start.astimezone(timezone.utc),
                        preferred_lane=preferred_lane,
                    )
            excl = set(exclude_candidate_ids or [])
            ranked = [c for c in ranked if c["id"] not in excl]
            if run.get("candidate_id"):
                pinned_cand = get_candidate(run["candidate_id"])
                if pinned_cand and pinned_cand["id"] not in excl:
                    ranked = [pinned_cand] + [c for c in ranked if c["id"] != pinned_cand["id"]]

            from processors.niche_plugin_base import get_niche_plugin
            niche_plugin = get_niche_plugin(niche_id)

            # Upgrade #1: Pool-Splitting across 3..10+ pages (assigns DISTINCT stories to 2-page sub-groups!)
            if (
                self._media_builder is None
                and niche_plugin is not None
                and not run.get("candidate_id")
                and len(account_ids) > DEFAULT_MAX_PAGES_PER_POST
                and len(ranked) >= 2
            ):
                active_acc_objs = [a for a in (cluster.get("accounts") or []) if a["id"] in set(account_ids)]
                split_plan = plan_pool_split_and_waves(
                    accounts=active_acc_objs,
                    candidates=ranked,
                    max_pages_per_post=DEFAULT_MAX_PAGES_PER_POST,
                    now_utc=now,
                    slot_seed=f"{niche_id}|{run.get('slot_date')}|{run.get('slot_time')}",
                )
                grouped_by_cand: Dict[int, List[Dict[str, Any]]] = {}
                for item in split_plan:
                    cid = int(item["candidate"]["id"])
                    grouped_by_cand.setdefault(cid, []).append(item)

                combined_tasks: List[Dict[str, Any]] = []
                primary_cand = None
                primary_mp = None
                for cid, group_items in grouped_by_cand.items():
                    cand_g = group_items[0]["candidate"]
                    g_acc_ids = [gi["account_id"] for gi in group_items]
                    wave_lookup = {gi["account_id"]: gi for gi in group_items}
                    try:
                        mp_g = self.prepare_plugin_multipage_tasks(slot_run_id, cand_g, cluster, g_acc_ids)
                    except Exception as e:
                        logger.warning(f"[{niche_id}] pool-split candidate {cid} failed: {e}")
                        continue
                    if not mp_g.get("success"):
                        continue
                    update_candidate(cid, {"status": "RENDERED", "selected_for_slot": slot_run_id})
                    if primary_cand is None:
                        primary_cand = cand_g
                        primary_mp = mp_g
                    for t_item in mp_g.get("tasks") or []:
                        w_info = wave_lookup.get(t_item["account_id"], {})
                        t_item["wave_number"] = int(w_info.get("wave_number", 1))
                        t_item["delay_minutes"] = int(w_info.get("delay_minutes", 0))
                        combined_tasks.append(t_item)

                if combined_tasks and primary_cand and primary_mp:
                    status = "APPROVED"
                    tg = self.telegram
                    if sched.get("approval_mode") == "telegram_timeout" and tg and tg.is_configured():
                        status = "AWAITING_APPROVAL"
                    update_slot_run(slot_run_id, {
                        "status": status,
                        "candidate_id": primary_cand["id"],
                        "reel_id": primary_mp["reel_id"],
                        "accounts_total": len(combined_tasks),
                        "prepared_payload": {
                            "execution_mode": "plugin_multipage",
                            "pool_split": True,
                            "content_lane": primary_mp["content_lane"],
                            "shortcode": primary_mp["shortcode"],
                            "tasks": combined_tasks,
                            "evergreen": bool(primary_cand.get("evergreen")),
                        },
                    })
                    logger.info(
                        f"[{niche_id}] Pool-split slot {run['slot_time']}: {len(grouped_by_cand)} distinct stories "
                        f"assigned across {len(combined_tasks)} page(s)."
                    )
                    return get_slot_run(slot_run_id)

            for cand in ranked:
                update_candidate(cand["id"], {"status": "SELECTED", "selected_for_slot": slot_run_id})
                cand_lane = classify_content_lane(cand.get("media_type"))

                # Use sorted per-page plugin editing for plugin niches (e.g. Tech/AI) and all Carousel/Photo POSTs
                if self._media_builder is None and (niche_plugin is not None or cand_lane == "POST"):
                    try:
                        mp = self.prepare_plugin_multipage_tasks(slot_run_id, cand, cluster, account_ids)
                    except Exception as e:
                        logger.error(f"[{niche_id}] multi-page plugin build failed for candidate {cand['id']}: {e}", exc_info=True)
                        mp = {"success": False, "error": str(e)}
                    if not mp.get("success"):
                        update_candidate(cand["id"], {"status": "REJECTED", "score_reason": mp.get("error", "plugin build failed")})
                        continue
                    update_candidate(cand["id"], {"status": "RENDERED"})
                    status = "APPROVED"
                    tg = self.telegram
                    if sched.get("approval_mode") == "telegram_timeout" and tg and tg.is_configured():
                        status = "AWAITING_APPROVAL"
                    update_slot_run(slot_run_id, {
                        "status": status,
                        "candidate_id": cand["id"],
                        "reel_id": mp["reel_id"],
                        "accounts_total": len(mp["tasks"]),
                        "prepared_payload": {
                            "execution_mode": "plugin_multipage",
                            "content_lane": mp["content_lane"],
                            "shortcode": mp["shortcode"],
                            "tasks": mp["tasks"],
                            "evergreen": bool(cand.get("evergreen")),
                        },
                    })
                    if status == "AWAITING_APPROVAL":
                        try:
                            tg.send_slot_preview(get_slot_run(slot_run_id), cand, sched)
                        except Exception as e:
                            logger.warning(f"Telegram slot preview failed: {e}")
                    logger.info(
                        f"[{niche_id}] Slot {run['slot_time']} ({mp['content_lane']}) prepared across "
                        f"{len(mp['tasks'])} page(s) with candidate {cand['id']} (score {cand.get('final_score')})."
                    )
                    return get_slot_run(slot_run_id)

                # Legacy / raw passthrough (e.g., girls_dance) or test-injected media_builder
                try:
                    reel_id = self.build_master_reel(cand, cluster)
                except Exception as e:
                    logger.error(f"[{niche_id}] master build failed for candidate {cand['id']}: {e}", exc_info=True)
                    reel_id = None
                if not reel_id:
                    update_candidate(cand["id"], {"status": "REJECTED", "score_reason": "Build failed (download/render)"})
                    continue
                fan_mode = sched.get("fanout_mode")
                if not fan_mode or (fan_mode == "balanced" and niche_id in ("girls_dance", "girls", "girls_party")):
                    fan_mode = "parallel_stealth"
                prepared = self.fanout.prepare_broadcast(reel_id, account_ids=account_ids, fanout_mode=fan_mode)
                if not prepared.get("success"):
                    update_candidate(cand["id"], {"status": "REJECTED", "score_reason": prepared.get("error", "prepare failed")})
                    continue
                update_candidate(cand["id"], {"status": "RENDERED"})
                status = "APPROVED"
                tg = self.telegram
                if sched.get("approval_mode") == "telegram_timeout" and tg and tg.is_configured():
                    status = "AWAITING_APPROVAL"
                update_slot_run(slot_run_id, {
                    "status": status, "candidate_id": cand["id"], "reel_id": reel_id,
                    "accounts_total": len(prepared["tasks"]),
                    "prepared_payload": {"tasks": prepared["tasks"], "evergreen": bool(cand.get("evergreen"))},
                })
                if status == "AWAITING_APPROVAL":
                    try:
                        tg.send_slot_preview(get_slot_run(slot_run_id), cand, sched)
                    except Exception as e:
                        logger.warning(f"Telegram slot preview failed: {e}")
                logger.info(f"[{niche_id}] Slot {run['slot_time']} prepared with candidate {cand['id']} (score {cand.get('final_score')}).")
                return get_slot_run(slot_run_id)

            update_slot_run(slot_run_id, {"status": "SKIPPED", "error": "No eligible candidate above min_score"})
            logger.info(f"[{niche_id}] Slot {run['slot_time']} skipped: empty pool.")
            return get_slot_run(slot_run_id)

    # ------------------------------------------------------------------ approval actions
    def approve_slot(self, slot_run_id: int) -> Dict[str, Any]:
        run = get_slot_run(slot_run_id)
        if run and run["status"] == "AWAITING_APPROVAL":
            update_slot_run(slot_run_id, {"status": "APPROVED"})
        return get_slot_run(slot_run_id) or {}

    def skip_slot(self, slot_run_id: int, reason: str = "Skipped by operator") -> Dict[str, Any]:
        run = get_slot_run(slot_run_id)
        if run and run["status"] not in ("DONE", "PUBLISHING"):
            update_slot_run(slot_run_id, {"status": "SKIPPED", "error": reason})
            if run.get("candidate_id"):
                update_candidate(run["candidate_id"], {"status": "SCORED", "selected_for_slot": None})
            self._remove_jobs(slot_run_id)
        return get_slot_run(slot_run_id) or {}

    def swap_slot(self, slot_run_id: int) -> Dict[str, Any]:
        """Reject the current pick and prepare the next-best candidate for the same slot."""
        run = get_slot_run(slot_run_id)
        if not run or run["status"] in ("DONE", "PUBLISHING", "SKIPPED"):
            return run or {}
        excl = []
        if run.get("candidate_id"):
            excl.append(run["candidate_id"])
            update_candidate(run["candidate_id"], {"status": "REJECTED", "score_reason": "Swapped by operator"})
        update_slot_run(slot_run_id, {"status": "PLANNED", "candidate_id": None, "reel_id": None, "prepared_payload": None})
        return self.prepare_slot(slot_run_id, exclude_candidate_ids=excl)

    # ------------------------------------------------------------------ publish (T)
    def publish_slot(self, slot_run_id: int, now: Optional[datetime] = None, sleep_fn=None) -> Dict[str, Any]:
        run = get_slot_run(slot_run_id)
        if not run:
            return {}
        now = now or utcnow()
        when = from_iso(run["scheduled_for"])
        if run["status"] in ("DONE", "SKIPPED", "FAILED", "PUBLISHING"):
            return run
        if when and now > when + timedelta(minutes=MISFIRE_GRACE_MINUTES):
            update_slot_run(slot_run_id, {"status": "SKIPPED", "error": "Missed peak window (> 15 min late)"})
            return get_slot_run(slot_run_id)

        if run["status"] == "PLANNED":  # prepare job didn't run (e.g. restart) -> prepare now
            run = self.prepare_slot(slot_run_id, now=now)
            if run.get("status") not in ("APPROVED", "AWAITING_APPROVAL"):
                return run
        if run["status"] == "AWAITING_APPROVAL":
            logger.info(f"Slot {slot_run_id}: no Telegram response before slot time -> auto-approved.")

        payload = json.loads(run.get("prepared_payload") or "{}")
        tasks = payload.get("tasks", [])
        dry = bool(run.get("dry_run", 1))
        update_slot_run(slot_run_id, {"status": "PUBLISHING", "started_at": to_iso(utcnow())})
        try:
            if payload.get("execution_mode") == "plugin_multipage":
                res = self.execute_plugin_multipage_publish(
                    slot_run_id, run, payload, dry_run=dry, sleep_fn=sleep_fn
                )
            else:
                res = self.fanout.execute_broadcast(
                    run["reel_id"], tasks, dry_run=dry,
                    respect_stagger=not dry,      # real 30-45s gaps when live
                    enforce_guards=not dry,       # daily cap / spacing when live
                    sleep_fn=sleep_fn,
                )
            update_slot_run(slot_run_id, {
                "status": "DONE", "finished_at": to_iso(utcnow()),
                "accounts_posted": res.get("successful_posts_count", 0),
                "accounts_skipped": len(res.get("skipped_accounts", [])),
            })
            if run.get("candidate_id"):
                update_candidate(run["candidate_id"], {"status": "PUBLISHED"})

            # Automated Telegram completion notification
            if self.telegram:
                try:
                    cluster = get_niche_cluster(run["niche_id"])
                    n_info = cluster.get("niche") or {}
                    n_name = n_info.get("name", run["niche_id"].title())
                    from storage.scheduler_db import get_candidate
                    cand = get_candidate(run["candidate_id"]) if run.get("candidate_id") else None
                    completed_at_ist = datetime.now(ZoneInfo(self.tz_name)).strftime("%Y-%m-%d %H:%M:%S IST")
                    self.telegram.send_broadcast_completion_summary(
                        niche_id=run["niche_id"],
                        niche_name=n_name,
                        slot_time=run.get("slot_time", "Peak-Slot"),
                        accounts_posted=res.get("successful_posts_count", 0),
                        accounts_total=len(tasks),
                        accounts_skipped=len(res.get("skipped_accounts", [])),
                        source_handle=cand.get("source_handle") if cand else None,
                        hook_text=cand.get("title") if cand else None,
                        completed_at_ist=completed_at_ist,
                        dry_run=dry,
                    )
                except Exception as tg_err:
                    logger.warning(f"Telegram completion notification error: {tg_err}")
        except Exception as e:
            logger.error(f"Slot {slot_run_id} publish failed: {e}", exc_info=True)
            update_slot_run(slot_run_id, {"status": "FAILED", "error": str(e), "finished_at": to_iso(utcnow())})
        return get_slot_run(slot_run_id)

    # ------------------------------------------------------------------ manual trigger
    def run_slot_now(
        self,
        niche_id: str,
        dry_run: bool = True,
        background: bool = True,
        candidate_id: Optional[int] = None,
        target_account_id: Optional[str] = None,
        auto_publish: bool = True,
    ) -> Dict[str, Any]:
        now = utcnow()
        local = now.astimezone(ZoneInfo(self.tz_name))
        run = create_slot_run(
            niche_id,
            f"manual-{local.strftime('%H%M%S')}",
            local.date().isoformat(),
            now,
            dry_run=dry_run,
            target_account_id=target_account_id,
        )
        if candidate_id is not None:
            update_slot_run(run["id"], {"candidate_id": candidate_id})

        def _go():
            self.prepare_slot(run["id"], now=now)
            if not auto_publish:
                return
            r = get_slot_run(run["id"])
            if r and r["status"] in ("SKIPPED", "FAILED"):
                return
            if r and r["status"] == "AWAITING_APPROVAL":
                self.approve_slot(run["id"])
            self.publish_slot(run["id"], now=utcnow())

        if background:
            threading.Thread(target=_go, daemon=True).start()
        else:
            _go()
        return get_slot_run(run["id"])

    # ------------------------------------------------------------------ housekeeping
    def housekeeping(self) -> Dict[str, Any]:
        expired = expire_stale_candidates()
        deleted = 0
        cutoff = time.time() - MEDIA_RETENTION_HOURS * 3600
        try:
            out_dir = Path(settings.OUTPUT_DIR)
            for p in out_dir.rglob("*.mp4"):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink()
                        deleted += 1
                except Exception:
                    continue
        except Exception as e:
            logger.warning(f"Media cleanup error: {e}")
        logger.info(f"Housekeeping: expired {expired} candidates, deleted {deleted} old media files.")
        return {"expired_candidates": expired, "deleted_files": deleted}

    # ------------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        jobs = self.scheduler.get_jobs() if self.scheduler else []
        return {
            "running": bool(self.scheduler and self.scheduler.running),
            "dry_run": self.dry_run,
            "timezone": self.tz_name,
            "jobs": len(jobs),
        }


_instance: Optional[PeakTimeScheduler] = None


def get_peak_scheduler() -> PeakTimeScheduler:
    global _instance
    if _instance is None:
        _instance = PeakTimeScheduler()
    return _instance
