import os
import hmac
import json
import time
import uuid
import logging
import threading
import requests
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, List, Any
from fastapi import FastAPI, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from config import settings, ChannelProfile
from pipeline import ReelsAutomationPipeline
from publisher.octopus_fanout import OctopusFanoutEngine
from publisher.meta_graph_api import MetaReelsPublisher
from bot.octopus_telegram_bot import OctopusTelegramBot
from scrapers.instagram_harvester import InstagramHarvester
from scrapers.content_harvester import ContentHarvester
from processors.ai_enricher import AIEnricher
from processors.llm_manager import LLMManager
from processors.vision_extractor import VisionExtractor
from renderers.video_compositor import VideoCompositor
from renderers.niche_templates import (
    list_all_templates,
    get_template_by_id,
    get_template_for_niche,
    register_custom_template,
    NicheTemplate
)
from storage.db import get_niche_template, set_niche_template
from storage.db_driver import get_db_backend
from storage.crypto import is_encryption_enabled
from storage.db import (
    init_octopus_db,
    get_all_reels,
    get_reel,
    get_all_accounts,
    get_account_by_id,
    add_or_update_account,
    delete_account,
    get_recent_broadcast_activity,
    get_monitored_sources,
    add_monitored_source,
    delete_monitored_source,
    update_source_last_scraped,
    insert_or_update_reel,
    get_network_stats,
    create_or_update_niche,
    get_all_niches,
    get_niche_by_id,
    delete_niche,
    get_niche_cluster,
    save_niche_automation_config,
    bulk_add_accounts_to_niche,
    bulk_add_sources_to_niche,
    clear_niche_sources,
    get_analytics_summary,
    get_monthly_analytics,
    get_daily_analytics,
    get_accounts_analytics,
    get_niches_analytics,
    get_filtered_broadcast_history,
    get_monthly_state_breakdown
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("OctopusServer")

from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from storage.cache import cache_get, cache_set, cache_invalidate

init_octopus_db()
try:
    from storage.db import load_runtime_secrets_from_db
    _hydrated = load_runtime_secrets_from_db()
    if _hydrated:
        logger.info(f"Hydrated {len(_hydrated)} persistent runtime key(s) from database.")
except Exception as _hyd_err:
    logger.warning(f"Runtime DB secret hydration skipped: {_hyd_err}")
app = FastAPI(title="Octopus Agent: Enterprise Multi-Account Reels Engine", version="3.0.0")

# Enable Cross-Origin Resource Sharing (CORS) — strict allowlist in production (ALLOWED_ORIGINS), open in local dev
_cors_origins = list(settings.ALLOWED_ORIGINS) if getattr(settings, "ALLOWED_ORIGINS", None) else ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def dashboard_api_key_guard(request: Request, call_next):
    """
    Optional zero-friction API key guard for public Render deployments.
    Active only when `DASHBOARD_API_KEY` is configured; protects `/api/*` while keeping
    `/`, `/health`, `/output/*`, `/assets/*`, OAuth callbacks, and webhooks accessible.
    """
    configured_key = (os.getenv("DASHBOARD_API_KEY") or getattr(settings, "DASHBOARD_API_KEY", "") or "").strip()
    if not configured_key:
        return await call_next(request)

    path = request.url.path or "/"
    if request.method == "OPTIONS" or not path.startswith("/api/"):
        return await call_next(request)
    if path.startswith("/api/webhook/") or path == "/api/auth/meta/callback":
        return await call_next(request)
    if request.method == "GET" and path.startswith("/api/niches/") and path.endswith("/logo"):
        return await call_next(request)

    supplied = (request.headers.get("x-octopus-key") or "").strip()
    if not supplied:
        auth_hdr = (request.headers.get("authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            supplied = auth_hdr[7:].strip()
    if not supplied:
        supplied = (request.query_params.get("api_key") or "").strip()

    if not supplied or not hmac.compare_digest(supplied, configured_key):
        return JSONResponse(
            status_code=401,
            content={"detail": "Unauthorized: valid X-Octopus-Key header required"},
        )
    return await call_next(request)

# Mount output and assets folders to stream generated videos and logos
app.mount("/output", StaticFiles(directory=str(settings.OUTPUT_DIR)), name="output")
app.mount("/assets", StaticFiles(directory=str(settings.ASSETS_DIR)), name="assets")


@app.get("/health")
def health_check():
    """Production health probe for Railway, Render, Docker HEALTHCHECK, and Cloudflare Tunnel readiness."""
    import shutil as _shutil
    db_ok = False
    try:
        _ = len(get_all_niches())
        db_ok = True
    except Exception:
        db_ok = False
    ffmpeg_ok = bool(_shutil.which("ffmpeg"))
    fonts_ok = (settings.ASSETS_DIR / "fonts" / "Roboto-Black.ttf").exists()
    from processors.niche_plugin_base import get_niche_plugin
    tech_plugin = get_niche_plugin("ai_tech")
    auth_key_set = bool((os.getenv("DASHBOARD_API_KEY") or getattr(settings, "DASHBOARD_API_KEY", "") or "").strip())
    return {
        "status": "ok" if (db_ok and ffmpeg_ok) else "degraded",
        "db_ok": db_ok,
        "db_backend": get_db_backend(),
        "token_encryption": is_encryption_enabled(),
        "cors_restricted": bool(getattr(settings, "ALLOWED_ORIGINS", None)),
        "dashboard_auth_enabled": auth_key_set,
        "ffmpeg_ok": ffmpeg_ok,
        "fonts_ok": fonts_ok,
        "tech_plugin": tech_plugin.plugin_id if tech_plugin else None,
        "public_base_url": settings.PUBLIC_BASE_URL,
        "public_https_ready": str(settings.PUBLIC_BASE_URL).startswith("https://"),
        "apify_configured": bool(getattr(settings, "APIFY_TOKEN", "")),
        "telegram_polling": bool(getattr(telegram_bot, "is_running", False)),
    }

from agents.swarm_coordinator import OctopusSwarmCoordinator

fanout_engine = OctopusFanoutEngine()
swarm_coordinator = OctopusSwarmCoordinator()
telegram_bot = OctopusTelegramBot()
telegram_bot.start_background()

TEMPLATE_PATH = (
    settings.BASE_DIR / "frontend" / "index.html"
    if (settings.BASE_DIR / "frontend" / "index.html").exists()
    else settings.BASE_DIR / "templates" / "index.html"
)

# Request schemas
class IngestRequest(BaseModel):
    url: str
    channel: str = "quantum"
    target_account_ids: Optional[List[str]] = None
    auto_broadcast: bool = False
    dry_run: bool = True

class AccountRequest(BaseModel):
    id: str
    handle: str
    display_name: str
    niche: str
    niche_id: Optional[str] = None
    ig_user_id: Optional[str] = ""
    access_token: Optional[str] = ""
    avatar_initials: Optional[str] = "OC"
    brand_color: Optional[str] = "#CCFF00"
    profile_pic_url: Optional[str] = None
    middle_brand_name: Optional[str] = None
    logo_path: Optional[str] = None
    daily_quota: Optional[int] = 4
    min_spacing_minutes: Optional[int] = 180
    is_active: Optional[int] = 1

class BulkAccountsRequest(BaseModel):
    accounts: List[AccountRequest]

class SourceRequest(BaseModel):
    source_type: str
    source_value: str
    category: str = "quantum"
    target_account_id: Optional[str] = None
    auto_publish: Optional[int] = 1

class BroadcastRequest(BaseModel):
    account_ids: Optional[List[str]] = None
    dry_run: bool = True

class InstagramScrapeRequest(BaseModel):
    handle: str
    category: str = "quantum"
    target_account_id: Optional[str] = None
    auto_publish: bool = True
    dry_run: bool = True

class MetaTokenRequest(BaseModel):
    access_token: str
    ig_user_id: Optional[str] = None

class NicheRequest(BaseModel):
    id: str
    name: str
    description: Optional[str] = ""
    brand_color: Optional[str] = "#C86237"
    avatar_icon: Optional[str] = "💡"
    default_hashtags: Optional[str] = ""
    cta_text: Optional[str] = ""
    template_id: Optional[str] = None
    plugin_id: Optional[str] = None

class BulkNicheAccountsRequest(BaseModel):
    accounts: List[Dict[str, Any]]

class BulkNicheSourcesRequest(BaseModel):
    sources: List[str]


class TelegramPingRequest(BaseModel):
    chat_id: Optional[str] = None

class MetaCredentialsRequest(BaseModel):
    app_id: Optional[str] = None
    app_secret: Optional[str] = None
    redirect_uri: Optional[str] = None

class MetaExchangeRequest(BaseModel):
    access_token: str
    app_id: Optional[str] = None
    app_secret: Optional[str] = None

class TelegramConfigRequest(BaseModel):
    bot_token: str
    chat_id: Optional[str] = ""

class TelegramDispatchStepRequest(BaseModel):
    step: str
    url: Optional[str] = None
    session_id: Optional[str] = None
    niche_id: Optional[str] = None
    target: Optional[str] = "all"
    chat_id: Optional[str] = None

class PodAutomationConfigRequest(BaseModel):
    source_mode: Optional[str] = "all_sources"
    selected_source: Optional[str] = None
    direct_url: Optional[str] = None
    ai_caption_mode: Optional[str] = "smart_adapt"
    cta_template: Optional[str] = "Follow @{destination_account} for more daily insights!"
    hook_style: Optional[str] = "curiosity"
    custom_headline: Optional[str] = None
    auto_hashtags: Optional[bool] = True
    custom_hashtags: Optional[str] = None
    include_attribution: Optional[bool] = True
    verified_badge: Optional[bool] = True
    video_ratio: Optional[str] = "auto"
    branding_template: Optional[str] = "dynamic"
    logo_watermark: Optional[bool] = None
    logo_position: Optional[str] = None
    logo_size: Optional[str] = None
    logo_opacity: Optional[float] = None


class NicheLogoUploadRequest(BaseModel):
    image_base64: str

class RunNicheRequest(BaseModel):
    source_handle: Optional[str] = None
    direct_url: Optional[str] = None
    source_mode: Optional[str] = "all_sources"
    custom_headline: Optional[str] = None
    cta_template: Optional[str] = None
    ai_caption_mode: Optional[str] = "smart_adapt"
    hook_style: Optional[str] = "curiosity"
    dry_run: bool = True

class LLMConfigRequest(BaseModel):
    provider: str
    model: str
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    temperature: Optional[float] = 0.7
    system_persona: Optional[str] = "viral_curiosity"

class LLMTestRequest(BaseModel):
    provider: str
    model: str
    api_key: Optional[str] = None
    base_url: Optional[str] = None

class GeminiVisionSettingsRequest(BaseModel):
    gemini_api_key: Optional[str] = None
    model: str = "gemini-1.5-flash"
    auto_crop_competitor_headers: bool = True
    dynamic_neon_highlights: bool = True

class GeminiVisionTestRequest(BaseModel):
    api_key: Optional[str] = None

class PipelineRunRequest(BaseModel):
    source_handle: Optional[str] = "@dailyfacts"
    niche_id: Optional[str] = "information"
    provider: Optional[str] = None
    model: Optional[str] = None
    dry_run: Optional[bool] = True
    aspect_mode: Optional[str] = "pillarbox"
    voice_tone: Optional[str] = "curiosity"

class PipelineUpdateStepRequest(BaseModel):
    headline: Optional[str] = None
    caption_paragraphs: Optional[List[str]] = None
    credit: Optional[str] = None
    hashtags: Optional[List[str]] = None
    aspect_mode: Optional[str] = None
    source_handle: Optional[str] = None

class PipelineRegenerateRequest(BaseModel):
    source_handle: Optional[str] = "@dailyfacts"
    topic: Optional[str] = "Curiosity & Science"
    voice_tone: Optional[str] = "curiosity"
    niche: Optional[str] = "information"
    niche_id: Optional[str] = "information"

# API Endpoints
@app.get("/api/niches")
def list_niches():
    return get_all_niches()

@app.post("/api/niches")
def create_niche(req: NicheRequest):
    create_or_update_niche(req.dict())
    if req.template_id:
        try:
            set_niche_template(req.id, req.template_id)
        except Exception as e:
            logger.warning(f"Failed setting template_id for niche {req.id}: {e}")

    def _arm_niche_bg(nid: str):
        try:
            swarm_coordinator.refresh_agents()
            get_peak_scheduler().ensure_niche_armed(nid, trigger_immediate_harvest=False)
        except Exception as e:
            logger.warning(f"Background auto-arm on niche create skipped: {e}")

    threading.Thread(target=_arm_niche_bg, args=(req.id,), daemon=True).start()
    return {"status": "success", "message": f"Saved niche {req.name} & arming scheduler in background", "armed": {"background": True}}

@app.delete("/api/niches/{niche_id}")
def remove_niche(niche_id: str):
    delete_niche(niche_id)
    return {"status": "success"}

_POD_RUN_STATUS: Dict[str, Dict[str, Any]] = {}


@app.get("/api/niches/{niche_id}/cluster")
def get_cluster(niche_id: str, include_all: bool = False):
    from storage.db import hydrate_niche_logo_path
    raw_cluster = get_niche_cluster(niche_id, allow_placeholders=include_all)
    # CRITICAL: Never mutate cached dicts returned by get_niche_cluster() in-place,
    # otherwise background publishers read masked "EAAX****..." tokens from cache and fail Meta Code 190!
    safe_accounts = []
    for acc in raw_cluster.get("accounts") or []:
        acc_copy = dict(acc)
        raw_tok = str(acc_copy.get("access_token") or "").strip()
        has_token = bool(
            len(raw_tok) > 20
            and "****" not in raw_tok
            and "..." not in raw_tok
            and acc_copy.get("ig_user_id")
            and len(str(acc_copy["ig_user_id"]).strip()) > 3
        )
        acc_copy["has_token"] = has_token
        acc_copy["is_live"] = has_token and acc_copy.get("is_active", 1) == 1
        if len(raw_tok) > 14 and "****" not in raw_tok:
            acc_copy["token_preview"] = f"{raw_tok[:8]}...{raw_tok[-6:]}"
            acc_copy["access_token"] = f"{raw_tok[:8]}****************{raw_tok[-6:]}"
        else:
            acc_copy["token_preview"] = ""
        safe_accounts.append(acc_copy)

    custom_logo = hydrate_niche_logo_path(niche_id)
    out = dict(raw_cluster)
    out["accounts"] = safe_accounts
    out["has_custom_logo"] = bool(custom_logo)
    out["logo_url"] = f"/api/niches/{niche_id}/logo"
    out["latest_run_status"] = _POD_RUN_STATUS.get(niche_id)
    return out


@app.get("/api/niches/{niche_id}/logo")
def get_niche_logo_file(niche_id: str):
    """Serves the niche's custom uploaded logo PNG (auto-hydrated from Neon DB) or Cult default badge."""
    from storage.db import hydrate_niche_logo_path
    logo_path = hydrate_niche_logo_path(niche_id)
    if logo_path and Path(logo_path).exists():
        return FileResponse(logo_path, media_type="image/png", headers={"Cache-Control": "no-cache"})
    for fallback in (
        settings.ASSETS_DIR / "logos" / "logo_cult_badge.png",
        settings.ASSETS_DIR / "logo_cult_badge.png",
        settings.ASSETS_DIR / "logo.png",
    ):
        if fallback.exists():
            return FileResponse(str(fallback), media_type="image/png", headers={"Cache-Control": "no-cache"})
    raise HTTPException(status_code=404, detail="No logo found for this niche")


@app.post("/api/niches/{niche_id}/logo")
def upload_niche_logo(niche_id: str, req: NicheLogoUploadRequest):
    """Uploads and persists a PNG/JPG/WebP logo for a niche (saved to disk + Neon Postgres)."""
    import base64 as _b64
    from storage.db import save_niche_logo_bytes

    raw_b64 = (req.image_base64 or "").strip()
    if "," in raw_b64 and raw_b64.lower().startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    if not raw_b64:
        raise HTTPException(status_code=400, detail="Empty logo payload.")
    try:
        img_bytes = _b64.b64decode(raw_b64)
        if len(img_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Logo image must be under 5 MB.")
        saved_path = save_niche_logo_bytes(niche_id, img_bytes)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image upload: {exc}")

    return {
        "status": "success",
        "niche_id": niche_id,
        "logo_path": saved_path,
        "logo_url": f"/api/niches/{niche_id}/logo?t={int(time.time())}",
        "message": f"Uploaded & persisted logo for [{niche_id}] in database!",
    }


@app.get("/api/niches/{niche_id}/run-status")
def get_niche_run_status(niche_id: str):
    return {"status": "success", "niche_id": niche_id, "run": _POD_RUN_STATUS.get(niche_id)}


@app.post("/api/niches/{niche_id}/accounts/bulk")
def bulk_add_niche_accounts(niche_id: str, req: BulkNicheAccountsRequest):
    count = bulk_add_accounts_to_niche(niche_id, req.accounts)
    live_count = sum(
        1 for a in (req.accounts or [])
        if str(a.get("ig_user_id") or "").strip() and len(str(a.get("access_token") or "").strip()) >= 20
    )
    cache_invalidate("api:niches:", "api:accounts:", "api:dashboard:")
    def _arm_bulk_acc_bg(nid: str):
        try:
            swarm_coordinator.refresh_agents()
            get_peak_scheduler().ensure_niche_armed(nid, trigger_immediate_harvest=False)
        except Exception as e:
            logger.warning(f"Auto-arm on bulk accounts skipped: {e}")
    threading.Thread(target=_arm_bulk_acc_bg, args=(niche_id,), daemon=True).start()
    return {
        "status": "success",
        "count": count,
        "live_count": live_count,
        "message": f"Connected {count} page(s) to niche {niche_id}" + (f" ({live_count} with live Meta credentials)" if live_count else ""),
    }

@app.post("/api/niches/{niche_id}/sources/bulk")
def bulk_add_niche_sources(niche_id: str, req: BulkNicheSourcesRequest):
    count = bulk_add_sources_to_niche(niche_id, req.sources)
    try:
        from storage.scheduler_db import get_candidates
        swarm_coordinator.refresh_agents()
        pool_empty = not get_candidates(niche_id, statuses=["DISCOVERED", "SCORED"], limit=1)
        get_peak_scheduler().ensure_niche_armed(niche_id, trigger_immediate_harvest=pool_empty)
    except Exception as e:
        logger.warning(f"Auto-arm on bulk sources skipped: {e}")
    return {"status": "success", "count": count, "message": f"Added {count} sources to niche {niche_id} (queued for batched IST peak scan; click Scrape Now to run immediately)"}

@app.delete("/api/niches/{niche_id}/sources")
def clear_all_niche_sources(niche_id: str):
    deleted = clear_niche_sources(niche_id)
    try:
        swarm_coordinator.refresh_agents()
    except Exception:
        pass
    return {"status": "success", "deleted": deleted, "message": f"Cleared {deleted} source(s) from niche {niche_id}."}

@app.post("/api/niches/{niche_id}/automation-config")
def update_niche_automation_config(niche_id: str, req: PodAutomationConfigRequest):
    saved_cfg = save_niche_automation_config(niche_id, req.dict())
    return {
        "status": "success",
        "message": f"Saved automation setup for niche [{niche_id}] successfully!",
        "automation_config": saved_cfg
    }

@app.post("/api/niches/{niche_id}/run")
def run_niche_pipeline(niche_id: str, req: RunNicheRequest, background_tasks: BackgroundTasks):
    cluster = get_niche_cluster(niche_id)
    sources = cluster.get("sources", [])
    accounts = cluster.get("accounts", [])
    if not accounts:
        raise HTTPException(status_code=400, detail=f"No destination accounts attached to niche [{niche_id}]. Add pages on the right panel first.")
    if not sources and not req.source_handle and not req.direct_url:
        raise HTTPException(status_code=400, detail="No source handles or direct URL configured for this niche.")

    target_source = req.source_handle or (sources[0]["source_value"] if sources else None)
    run_id = f"run_{niche_id}_{uuid.uuid4().hex[:6]}"
    _POD_RUN_STATUS[niche_id] = {
        "run_id": run_id,
        "state": "running",
        "stage": "Downloading source reel & applying niche logo/branding...",
        "total_accounts": len(accounts),
        "successful_publishes": 0,
        "failed_accounts": 0,
        "dry_run": bool(req.dry_run),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "details": [],
        "error": None,
    }

    def worker():
        try:
            res = fanout_engine.broadcast_source_reel_to_niche_pages(
                source_handle=target_source,
                niche_id=niche_id,
                dry_run=req.dry_run,
                source_mode=req.source_mode or "all_sources",
                direct_url=req.direct_url,
                custom_headline=req.custom_headline,
                cta_template=req.cta_template,
                ai_caption_mode=req.ai_caption_mode or "smart_adapt",
                hook_style=req.hook_style or "curiosity",
            )
            details = res.get("details") or []
            ok_n = int(res.get("successful_publishes") or 0)
            fail_n = sum(1 for d in details if not d.get("success"))
            _POD_RUN_STATUS[niche_id] = {
                "run_id": run_id,
                "state": "completed" if res.get("success") and ok_n > 0 else "failed",
                "stage": (
                    f"Published to {ok_n}/{res.get('total_accounts', len(accounts))} account(s)"
                    if ok_n > 0
                    else (res.get("error") or "Publishing failed — check per-account Meta tokens")
                ),
                "total_accounts": res.get("total_accounts", len(accounts)),
                "successful_publishes": ok_n,
                "failed_accounts": fail_n,
                "dry_run": bool(req.dry_run),
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "details": details,
                "error": res.get("error"),
            }
        except Exception as exc:
            logger.error(f"Niche pipeline run [{niche_id}] failed: {exc}", exc_info=True)
            _POD_RUN_STATUS[niche_id] = {
                "run_id": run_id,
                "state": "failed",
                "stage": f"Pipeline error: {exc}",
                "total_accounts": len(accounts),
                "successful_publishes": 0,
                "failed_accounts": len(accounts),
                "dry_run": bool(req.dry_run),
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "details": [],
                "error": str(exc),
            }

    background_tasks.add_task(worker)
    mode_text = "direct URL" if req.direct_url else (f"all {len(sources)} niche sources" if req.source_mode == "all_sources" else f"source @{target_source}")
    return {
        "status": "queued",
        "run_id": run_id,
        "total_accounts": len(accounts),
        "message": f"Started 1-to-All pipeline for [{niche_id}]: ingesting via {mode_text} and broadcasting to {len(accounts)} destination page(s)!",
    }
@app.get("/api/stats")
def get_stats():
    return get_network_stats()

@app.get("/api/analytics/overview")
def get_analytics_overview():
    """Returns aggregated real-time analytics for the dashboard (60s TTL cache)."""
    ck = "api:analytics:overview"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    summary = get_analytics_summary()
    monthly = get_monthly_analytics()
    daily_trends = get_daily_analytics(days=30)
    accounts = get_accounts_analytics()
    niches = get_niches_analytics()
    monthly_state = get_monthly_state_breakdown(month_key="latest")
    payload = {
        "status": "success",
        "summary": summary,
        "monthly": monthly,
        "daily_trends": daily_trends,
        "accounts": accounts,
        "niches": niches,
        "monthly_state": monthly_state
    }
    return cache_set(ck, payload, ttl=60.0)

@app.get("/api/analytics/monthly-state")
def get_analytics_monthly_state(month: Optional[str] = Query(None)):
    """Returns deep per-niche and per-account monthly performance state (60s TTL cache)."""
    ck = f"api:analytics:monthly_state:{month or 'latest'}"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    data = get_monthly_state_breakdown(month_key=month)
    return cache_set(ck, {"status": "success", "data": data}, ttl=60.0)

@app.get("/api/analytics/history")
def get_analytics_history(
    account_id: Optional[str] = Query(None),
    niche_id: Optional[str] = Query(None),
    month: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100)
):
    """Returns filtered, paginated publication history logs with deep drill-down (30s TTL cache)."""
    ck = f"api:analytics:history:{account_id}:{niche_id}:{month}:{status}:{search}:{page}:{page_size}"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    history = get_filtered_broadcast_history(
        account_id=account_id,
        niche_id=niche_id,
        month=month,
        status=status,
        search=search,
        page=page,
        page_size=page_size
    )
    return cache_set(ck, {"status": "success", **history}, ttl=30.0)


@app.get("/api/accounts")
def list_accounts(niche: Optional[str] = None, search: Optional[str] = None):
    accounts = get_all_accounts(active_only=False)
    if niche and niche != "all":
        nl = niche.strip().lower()
        accounts = [
            a for a in accounts
            if (a.get("niche_id") or "").strip().lower() == nl
            or (a.get("niche") or "").strip().lower() == nl
            or nl in (a.get("niche") or "").strip().lower()
        ]
    if search:
        s = search.lower()
        accounts = [a for a in accounts if s in a["handle"].lower() or s in a["display_name"].lower()]
    
    # Enrich with live Meta Graph status & mask raw secret tokens in API responses
    for a in accounts:
        raw_tok = str(a.get("access_token") or "").strip()
        has_token = bool(
            len(raw_tok) > 20 and
            a.get("ig_user_id") and len(str(a["ig_user_id"]).strip()) > 3
        )
        a["has_token"] = has_token
        a["is_live"] = has_token and a.get("is_active", 1) == 1
        if raw_tok.startswith("EAAG"):
            a["token_kind"] = "system_user_eaag"
        elif raw_tok.startswith("IG"):
            a["token_kind"] = "instagram_igaa"
        elif raw_tok:
            a["token_kind"] = "facebook_page_eaa"
        else:
            a["token_kind"] = "none"
        if len(raw_tok) > 20:
            a["token_preview"] = f"{raw_tok[:8]}...{raw_tok[-6:]}"
            # Keep masked placeholder > 20 chars for Dashboard UI connected-badge check without leaking secret
            a["access_token"] = f"{raw_tok[:8]}****************{raw_tok[-6:]}"
        else:
            a["token_preview"] = ""
    return accounts


@app.post("/api/accounts/{account_id}/verify-token")
def verify_account_token(account_id: str):
    """Runs an instant 1-second live Meta Graph API token health check."""
    acc = get_account_by_id(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail=f"Account {account_id} not found")
    pub = MetaReelsPublisher(ig_user_id=acc.get("ig_user_id"), access_token=acc.get("access_token"))
    res = pub.preflight_token_check()
    return {"status": "success" if res.get("valid") else "error", "account_id": account_id, **res}

@app.patch("/api/accounts/{account_id}/token")
def update_account_token_endpoint(account_id: str, body: Dict[str, Any]):
    """
    1-Click Dashboard Token Rotation: saves a fresh Meta Graph API access_token directly into
    Neon Postgres / SQLite (encrypted via Fernet) with zero .env edits and zero server restarts,
    then runs an instant live Meta pre-flight validity check.
    """
    from storage.db import update_account_token
    existing = get_account_by_id(account_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Account {account_id} not found")
    new_token = str(body.get("access_token") or "").strip()
    new_ig_id = str(body.get("ig_user_id") or "").strip() or None
    if len(new_token) < 20:
        raise HTTPException(status_code=400, detail="Please paste a valid Meta Graph API access token.")
    updated = update_account_token(account_id, new_token, ig_user_id=new_ig_id)
    if not updated:
        raise HTTPException(status_code=500, detail="Failed to save updated token.")
    pub = MetaReelsPublisher(ig_user_id=updated.get("ig_user_id"), access_token=updated.get("access_token"))
    pf = pub.preflight_token_check()
    return {
        "status": "success",
        "account_id": account_id,
        "handle": updated.get("handle"),
        "ig_user_id": updated.get("ig_user_id"),
        "token_verified": bool(pf.get("valid")),
        "preflight": pf,
        "message": (
            f"Token updated in database and verified live for {updated.get('handle')}!"
            if pf.get("valid")
            else f"Token saved in database for {updated.get('handle')}, but Meta returned: {pf.get('diagnostic') or pf.get('error') or 'check permissions'}"
        ),
    }

@app.post("/api/accounts/rotate-system-token")
def rotate_system_user_token_endpoint(body: Dict[str, Any]):
    """Rotates a single Meta Business System User token across multiple/all accounts in DB at once."""
    from storage.db import update_account_token
    new_token = str(body.get("access_token") or "").strip()
    if len(new_token) < 20:
        raise HTTPException(status_code=400, detail="Please provide a valid Meta System User access token.")
    target_ids = body.get("account_ids")
    niche_id = body.get("niche_id")
    accs = get_all_accounts(active_only=False)
    if target_ids:
        id_set = set(target_ids)
        accs = [a for a in accs if a["id"] in id_set]
    elif niche_id:
        accs = [a for a in accs if (a.get("niche_id") or "") == niche_id]
    updated_ids = []
    for a in accs:
        if update_account_token(a["id"], new_token):
            updated_ids.append(a["id"])
    return {
        "status": "success",
        "updated_count": len(updated_ids),
        "account_ids": updated_ids,
        "message": f"Updated Meta access token in database for {len(updated_ids)} account(s).",
    }

@app.post("/api/accounts")
def create_account(acc: AccountRequest):
    data = acc.dict()
    # Preserve existing DB access_token if UI sends back masked placeholder ("EAAX****..." / "EAAX...xxxx") or empty string
    raw_in_tok = str(data.get("access_token") or "").strip()
    if (not raw_in_tok) or ("****" in raw_in_tok) or ("..." in raw_in_tok):
        existing = get_account_by_id(data["id"])
        if existing and existing.get("access_token"):
            data["access_token"] = existing["access_token"]
        else:
            data["access_token"] = ""
    target_niche_id = (data.get("niche_id") or data.get("niche") or "ai_tech").strip()
    # If connecting to a brand-new custom niche from the modal, auto-create the niche record
    if target_niche_id and not get_niche_by_id(target_niche_id):
        create_or_update_niche({
            "id": target_niche_id,
            "name": data.get("niche") or target_niche_id.replace("_", " ").title(),
            "description": f"Custom niche cluster for {data.get('handle', target_niche_id)}",
            "brand_color": "#C86237",
            "avatar_icon": "🚀",
            "default_hashtags": f"#{target_niche_id}",
            "cta_text": "Follow @{handle} for daily reels!",
        })
    data["niche_id"] = target_niche_id
    add_or_update_account(data)
    has_token = bool(acc.access_token and len(acc.access_token.strip()) > 20 and acc.ig_user_id and len(acc.ig_user_id.strip()) > 3)

    # Arm 4/day IST peak schedule asynchronously so "Save & Connect Page" finishes in <400ms
    def _arm_account_niche_bg(nid: str):
        try:
            swarm_coordinator.refresh_agents()
            get_peak_scheduler().ensure_niche_armed(nid, trigger_immediate_harvest=False)
        except Exception as e:
            logger.warning(f"Background auto-arm on account connect skipped: {e}")

    threading.Thread(target=_arm_account_niche_bg, args=(target_niche_id,), daemon=True).start()

    return {
        "status": "success",
        "message": (
            f"Connected {acc.handle} with LIVE Meta Graph credentials! Scheduling armed for [{target_niche_id}]."
            if has_token
            else f"Saved draft account {acc.handle} for [{target_niche_id}]. Add Meta tokens to activate live posting."
        ),
        "has_token": has_token,
        "armed": {"background": True},
    }

@app.post("/api/accounts/bulk-add")
def bulk_create_accounts(req: BulkAccountsRequest):
    count = 0
    for acc in req.accounts:
        add_or_update_account(acc.dict())
        count += 1
    return {"status": "success", "count": count, "message": f"Successfully imported {count} accounts."}

@app.delete("/api/accounts/{account_id}")
def remove_account(account_id: str):
    delete_account(account_id)
    return {"status": "success"}

@app.get("/api/reels")
def list_reels():
    ck = "api:reels:all"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    return cache_set(ck, get_all_reels(), ttl=25.0)

@app.get("/api/broadcasts")
def list_broadcasts():
    return get_recent_broadcast_activity()

@app.get("/api/sources")
def list_sources():
    return get_monitored_sources()

@app.post("/api/sources")
def create_source(req: SourceRequest):
    add_monitored_source(
        req.source_type,
        req.source_value,
        req.category,
        target_account_id=req.target_account_id or req.category,
        auto_publish=req.auto_publish or 1
    )
    def _arm_src_bg(cat: str):
        try:
            from storage.scheduler_db import get_candidates
            swarm_coordinator.refresh_agents()
            pool_empty = not get_candidates(cat, statuses=["DISCOVERED", "SCORED"], limit=1)
            get_peak_scheduler().ensure_niche_armed(cat, trigger_immediate_harvest=pool_empty)
        except Exception as e:
            logger.warning(f"Background auto-arm on source add skipped: {e}")
    threading.Thread(target=_arm_src_bg, args=(req.category,), daemon=True).start()
    return {"status": "success"}

@app.delete("/api/sources/{source_id}")
def remove_source(source_id: int):
    delete_monitored_source(source_id)
    return {"status": "success"}

@app.get("/api/suggestions/handles")
def get_handle_suggestions(niche: Optional[str] = None):
    return InstagramHarvester().get_recommended_handles(niche)

@app.post("/api/meta/discover")
def discover_meta_pages(req: MetaTokenRequest):
    discovered = MetaReelsPublisher.discover_instagram_accounts(req.access_token)
    return {"discovered": discovered, "count": len(discovered)}

@app.post("/api/meta/test-connection")
def test_meta_connection(req: MetaTokenRequest):
    if req.ig_user_id and len(req.ig_user_id.strip()) > 3:
        pub = MetaReelsPublisher(ig_user_id=req.ig_user_id.strip(), access_token=req.access_token.strip())
        return pub.preflight_token_check()
    return MetaReelsPublisher.test_token_validity(req.access_token)

# ==================== LLM BRAIN & PIPELINE STATE API ====================

@app.get("/api/settings/llm")
def get_llm_settings():
    return LLMManager().get_public_config()

@app.post("/api/settings/llm")
def update_llm_settings(req: LLMConfigRequest):
    data = req.dict(exclude_unset=True)
    if not data.get("api_key"):
        data.pop("api_key", None)
    LLMManager().save_config(data)
    return {"status": "success", "message": f"Updated active LLM Brain to {req.provider.upper()} ({req.model})"}

@app.post("/api/settings/llm/test")
def test_llm_connection(req: LLMTestRequest):
    res = LLMManager().test_connection(
        provider=req.provider,
        model=req.model,
        api_key=req.api_key or "",
        base_url=req.base_url
    )
    return res

# ==================== GEMINI MULTIMODAL VISION SETTINGS API ====================

@app.get("/api/settings/gemini")
def get_gemini_settings():
    key = os.getenv("GEMINI_API_KEY") or getattr(settings, "GEMINI_API_KEY", "")
    cfg_file = settings.STORAGE_DIR / "gemini_config.json"
    model = "gemini-1.5-flash"
    auto_crop = True
    dynamic_neon = True
    if cfg_file.exists():
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                saved = json.load(f)
                key = saved.get("gemini_api_key") or key
                model = saved.get("model", model)
                auto_crop = saved.get("auto_crop_competitor_headers", True)
                dynamic_neon = saved.get("dynamic_neon_highlights", True)
        except Exception as e:
            logger.warning(f"Failed to read gemini_config.json: {e}")

    masked = ""
    if key and len(key) > 8:
        masked = key[:6] + "..." + key[-4:]
    elif key:
        masked = "••••••••"

    return {
        "has_key": bool(key),
        "masked_key": masked,
        "model": model,
        "auto_crop_competitor_headers": auto_crop,
        "dynamic_neon_highlights": dynamic_neon,
        "status": "active" if bool(key) else "fallback"
    }

@app.post("/api/settings/gemini")
def save_gemini_settings(req: GeminiVisionSettingsRequest):
    key = (req.gemini_api_key or "").strip()
    cfg_file = settings.STORAGE_DIR / "gemini_config.json"
    cfg = {}
    if cfg_file.exists():
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}

    if key:
        cfg["gemini_api_key"] = key
        settings.GEMINI_API_KEY = key
        os.environ["GEMINI_API_KEY"] = key
        # Persist encrypted into Neon Postgres `system_settings` (survives Render redeploys!)
        try:
            from storage.db import set_secret_setting
            set_secret_setting("GEMINI_API_KEY", key)
        except Exception as db_err:
            logger.warning(f"DB GEMINI_API_KEY save skipped: {db_err}")

        # Best-effort sync to local .env when running locally
        try:
            env_path = settings.BASE_DIR / ".env"
            existing_lines = []
            if env_path.exists():
                with open(env_path, "r", encoding="utf-8") as f:
                    existing_lines = f.readlines()
            updated = False
            new_lines = []
            for line in existing_lines:
                if line.startswith("GEMINI_API_KEY="):
                    new_lines.append(f"GEMINI_API_KEY={key}\n")
                    updated = True
                else:
                    new_lines.append(line)
            if not updated:
                new_lines.append(f"GEMINI_API_KEY={key}\n")
            with open(env_path, "w", encoding="utf-8") as f:
                f.writelines(new_lines)
        except Exception:
            pass

    cfg["model"] = req.model
    cfg["auto_crop_competitor_headers"] = req.auto_crop_competitor_headers
    cfg["dynamic_neon_highlights"] = req.dynamic_neon_highlights

    try:
        from storage.db import set_config_value
        set_config_value("gemini_vision_prefs", json.dumps({
            "model": req.model,
            "auto_crop_competitor_headers": req.auto_crop_competitor_headers,
            "dynamic_neon_highlights": req.dynamic_neon_highlights,
        }))
    except Exception:
        pass

    try:
        with open(cfg_file, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass

    return {"status": "success", "message": "Gemini Multimodal Vision settings saved encrypted to database!"}

@app.post("/api/settings/gemini/test")
def test_gemini_key(req: GeminiVisionTestRequest):
    key = req.api_key or os.getenv("GEMINI_API_KEY") or getattr(settings, "GEMINI_API_KEY", "")
    cfg_file = settings.STORAGE_DIR / "gemini_config.json"
    if not key and cfg_file.exists():
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                key = json.load(f).get("gemini_api_key")
        except Exception:
            pass
    if not key:
        raise HTTPException(status_code=400, detail="Gemini API Key is required to test.")
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={key}"
        res = requests.get(url, timeout=10)
        if res.status_code == 200:
            return {"status": "success", "message": "Google Gemini Vision API authenticated successfully!"}
        else:
            return {"status": "error", "message": f"Gemini API returned status {res.status_code}: {res.text[:200]}"}
    except Exception as e:
        return {"status": "error", "message": f"Connection error: {str(e)}"}

latest_pipeline_trace = {
    "active_step": 0,
    "status": "IDLE",
    "updated_at": "Waiting for first live run",
    "step1_scrape": {
        "title": "1. Source Scrape",
        "handle": "",
        "shortcode": "",
        "source_url": "",
        "author": "",
        "duration": "-",
        "resolution": "-",
        "file_size": "-",
        "raw_video_path": "",
        "status": "IDLE"
    },
    "step2_media": {
        "title": "2. Media Ingest & Aspect Fit",
        "input_aspect_ratio": "-",
        "output_format": "1080x1920 (9:16 Vertical Reel)",
        "compositing_mode": "Auto-Fit Aspect Ratio",
        "audio_codec": "AAC Stereo 48kHz",
        "fps": 30,
        "status": "IDLE"
    },
    "step3_llm": {
        "title": "3. LLM Brain Synthesizer",
        "provider": "Global LLM",
        "model": "-",
        "latency_ms": 0,
        "tokens_used": 0,
        "hook_formula": "-",
        "headline": "",
        "caption_paragraphs": [],
        "credit": "",
        "hashtags": "",
        "status": "IDLE"
    },
    "step4_compositor": {
        "title": "4. 9:16 Video Compositor",
        "canvas_size": "1080x1920",
        "branding_mode": "Dynamic Logo Per Destination Page",
        "logo_badge": "",
        "verified_badge": True,
        "rendered_filename": "",
        "rendered_url": "",
        "status": "IDLE"
    },
    "step5_fanout": {
        "title": "5. Multi-Tentacle Fanout",
        "niche_id": "ai_tech",
        "total_pages": 0,
        "mode": "Idle",
        "status": "IDLE",
        "destinations": []
    }
}


@app.get("/api/templates")
def get_templates():
    return list_all_templates()

@app.get("/api/templates/{template_id}")
def get_template(template_id: str):
    t = get_template_by_id(template_id)
    if not t:
        raise HTTPException(status_code=404, detail="Template not found")
    return t.model_dump()

@app.post("/api/templates")
def create_template(tpl: NicheTemplate):
    register_custom_template(tpl)
    return {"status": "success", "template": tpl.model_dump()}

@app.post("/api/niches/{niche_id}/template")
def assign_niche_template(niche_id: str, payload: Dict[str, str]):
    template_id = payload.get("template_id")
    if not template_id:
        raise HTTPException(status_code=400, detail="template_id required")
    set_niche_template(niche_id, template_id)
    return {"status": "success", "niche_id": niche_id, "template_id": template_id}

@app.get("/api/pipeline/state")
def get_pipeline_state():
    mgr = LLMManager()
    cfg = mgr.get_public_config()
    latest_pipeline_trace["step3_llm"]["provider"] = cfg.get("provider", "gemini").upper()
    latest_pipeline_trace["step3_llm"]["model"] = cfg.get("model", "gemini-1.5-flash")
    if mgr.last_execution_trace:
        t = mgr.last_execution_trace
        latest_pipeline_trace["step3_llm"]["headline"] = t.get("hook_text", latest_pipeline_trace["step3_llm"]["headline"])
        latest_pipeline_trace["step3_llm"]["caption_paragraphs"] = t.get("caption_paragraphs", latest_pipeline_trace["step3_llm"]["caption_paragraphs"])
        latest_pipeline_trace["step3_llm"]["credit"] = t.get("credit", latest_pipeline_trace["step3_llm"]["credit"])
        latest_pipeline_trace["step3_llm"]["hashtags"] = t.get("hashtags", latest_pipeline_trace["step3_llm"]["hashtags"])
        latest_pipeline_trace["step3_llm"]["latency_ms"] = t.get("latency_ms", 185)
        latest_pipeline_trace["step3_llm"]["tokens_used"] = t.get("tokens_used", 140)
    return latest_pipeline_trace

@app.post("/api/pipeline/run")
def run_pipeline(req: PipelineRunRequest):
    handle = req.source_handle or "@dailyfacts"
    niche_id = req.niche_id or "information"
    
    # 1. Update Step 1 (Source)
    clean_handle = handle.lstrip("@")
    shortcode = f"{clean_handle[:3].upper()}_{uuid.uuid4().hex[:6].upper()}"
    latest_pipeline_trace["step1_scrape"]["handle"] = f"@{clean_handle}"
    latest_pipeline_trace["step1_scrape"]["shortcode"] = shortcode
    latest_pipeline_trace["step1_scrape"]["status"] = "COMPLETED"
    
    # 2. Update Step 2 (Aspect & Audio)
    latest_pipeline_trace["step2_media"]["fit_mode"] = req.aspect_mode or "pillarbox"
    
    # 3. Step 3 (LLM Brain)
    mgr = LLMManager()
    cfg = mgr.get_public_config()
    latest_pipeline_trace["step3_llm"]["provider"] = (req.provider or cfg.get("provider", "gemini")).upper()
    latest_pipeline_trace["step3_llm"]["model"] = req.model or cfg.get("model", "gemini-1.5-flash")
    
    # 4. Step 5 (Fanout Destination Accounts)
    cluster = get_niche_cluster(niche_id)
    if cluster and cluster.get("accounts"):
        latest_pipeline_trace["step5_fanout"]["accounts_dispatched"] = len(cluster["accounts"])
        fanout_list = []
        for acct in cluster["accounts"]:
            fanout_list.append({
                "handle": f"@{acct['handle']}" if not acct['handle'].startswith('@') else acct['handle'],
                "logo": acct.get("profile_pic_url") or f"/assets/logos/logo_{niche_id[:4]}_{acct['id'][-2:]}.png",
                "status": "SIMULATED" if req.dry_run else "PUBLISHED",
                "hash": f"0x{uuid.uuid4().hex[:6].upper()}"
            })
        latest_pipeline_trace["step5_fanout"]["destinations"] = fanout_list
    
    return {
        "success": True,
        "message": f"Pipeline pass executed for {handle} ➔ [{niche_id}] ({latest_pipeline_trace['step5_fanout'].get('accounts_dispatched', 0)} pages)!",
        "state": latest_pipeline_trace
    }

@app.post("/api/pipeline/update-step")
def update_pipeline_step(req: PipelineUpdateStepRequest):
    if req.source_handle:
        latest_pipeline_trace["step1_scrape"]["handle"] = req.source_handle
    if req.aspect_mode:
        latest_pipeline_trace["step2_media"]["fit_mode"] = req.aspect_mode
    if req.headline:
        latest_pipeline_trace["step3_llm"]["headline"] = req.headline
    if req.caption_paragraphs:
        latest_pipeline_trace["step3_llm"]["caption_paragraphs"] = req.caption_paragraphs
    if req.credit:
        latest_pipeline_trace["step3_llm"]["credit"] = req.credit
    if req.hashtags:
        latest_pipeline_trace["step3_llm"]["hashtags"] = req.hashtags
    return {
        "success": True,
        "message": "Pipeline parameters updated successfully!",
        "state": latest_pipeline_trace
    }

@app.post("/api/pipeline/regenerate-copy")
def regenerate_pipeline_copy(req: PipelineRegenerateRequest):
    handle = req.source_handle or "@dailyfacts"
    topic = req.topic or "Educational Viral Reel"
    mgr = LLMManager()
    
    niche_target = req.niche_id or req.niche or "information"
    hook_data = mgr.synthesize_reel(
        title=f"Viral demonstration reel from {handle}",
        description=f"Demonstration illustrating {topic}",
        niche=niche_target,
        channel_handle=handle,
        formula="curiosity"
    )
    
    latest_pipeline_trace["step3_llm"]["headline"] = hook_data.get("hook_text", latest_pipeline_trace["step3_llm"]["headline"])
    latest_pipeline_trace["step3_llm"]["caption_paragraphs"] = hook_data.get("caption_paragraphs", latest_pipeline_trace["step3_llm"]["caption_paragraphs"])
    latest_pipeline_trace["step3_llm"]["credit"] = hook_data.get("credit", latest_pipeline_trace["step3_llm"]["credit"])
    latest_pipeline_trace["step3_llm"]["hashtags"] = hook_data.get("hashtags", latest_pipeline_trace["step3_llm"]["hashtags"])
    latest_pipeline_trace["step3_llm"]["latency_ms"] = hook_data.get("latency_ms", 210)
    latest_pipeline_trace["step3_llm"]["tokens_used"] = hook_data.get("tokens_used", 155)
    
    return {
        "success": True,
        "message": "LLM Brain successfully synthesized new viral hook & 3-paragraph caption!",
        "headline": latest_pipeline_trace["step3_llm"]["headline"],
        "caption_paragraphs": latest_pipeline_trace["step3_llm"]["caption_paragraphs"],
        "state": latest_pipeline_trace
    }

@app.post("/api/instagram/scrape-now")
def scrape_instagram_now(req: InstagramScrapeRequest, background_tasks: BackgroundTasks):
    """
    Scrapes the latest post/carousel/reel from `@handle`, scores it into the niche candidate pool,
    runs niche-plugin branding (Carousels, Photos, & Reels), and publishes when `auto_publish=True`.
    """
    clean_handle = req.handle.strip().lstrip("@").lower()
    niche_id = (req.category or "ai_tech").strip()

    def worker():
        from scrapers.apify_harvester import ApifyBatchedHarvester
        from storage.scheduler_db import from_iso, get_candidates, to_iso, upsert_candidate

        apify = ApifyBatchedHarvester()
        harvester = InstagramHarvester()
        sched = get_peak_scheduler()
        picked_cand_id = None

        items = []
        if apify.is_configured:
            scan = apify.scan_handles_batched([clean_handle])
            items = scan.get("items") or []

        if items:
            for it in items:
                sc = (it.get("shortCode") or "").strip()
                url = (it.get("url") or "").strip()
                if not sc or not url:
                    continue
                ts = from_iso(it.get("timestamp"))
                cid = upsert_candidate({
                    "niche_id": niche_id,
                    "source_handle": (it.get("ownerUsername") or clean_handle).strip().lstrip("@").lower(),
                    "shortcode": sc,
                    "permalink": url,
                    "caption": it.get("caption", ""),
                    "posted_at": to_iso(ts) if ts else None,
                    "like_count": it.get("likesCount"),
                    "comments_count": it.get("commentsCount"),
                    "view_count": it.get("videoViewCount"),
                    "media_type": it.get("media_type", "VIDEO"),
                })
                if picked_cand_id is None and cid is not None:
                    picked_cand_id = cid
            try:
                sched.scorer.score_niche(niche_id)
            except Exception as exc:
                logger.warning(f"[{niche_id}] score_niche after scrape-now skipped: {exc}")
        else:
            reel = harvester.get_latest_reel_from_handle(clean_handle)
            if reel and reel.get("permalink"):
                sc = reel.get("reel_id") or f"ig_{str(uuid.uuid4())[:8]}"
                picked_cand_id = upsert_candidate({
                    "niche_id": niche_id,
                    "source_handle": clean_handle,
                    "shortcode": sc,
                    "permalink": reel["permalink"],
                    "caption": reel.get("caption", ""),
                    "media_type": "VIDEO",
                })
                try:
                    sched.scorer.score_niche(niche_id)
                except Exception:
                    pass

        # Pick highest-scoring ready candidate from this source handle if available
        scored = [
            c for c in get_candidates(niche_id, statuses=["SCORED", "DISCOVERED"], limit=30)
            if (c.get("source_handle") or "").strip().lstrip("@").lower() == clean_handle
        ]
        if scored:
            picked_cand_id = scored[0]["id"]

        if not picked_cand_id:
            logger.warning(f"[{niche_id}] scrape-now found no eligible candidate for @{clean_handle}")
            return

        live_allowed = (
            os.getenv("OCTOPUS_LIVE_POSTING", "false").strip().lower() in ("1", "true", "yes")
            or (not bool(sched.dry_run))
        )
        effective_dry = bool(req.dry_run) or (not live_allowed)
        target_acc_id = req.target_account_id if (req.target_account_id and req.target_account_id != niche_id) else None
        sched.run_slot_now(
            niche_id=niche_id,
            dry_run=effective_dry,
            background=False,
            candidate_id=picked_cand_id,
            target_account_id=target_acc_id,
            auto_publish=bool(req.auto_publish),
        )

    background_tasks.add_task(worker)
    return {
        "status": "queued",
        "handle": clean_handle,
        "niche_id": niche_id,
        "auto_publish": bool(req.auto_publish),
        "message": f"Scraping newest post/reel from @{clean_handle}, running [{niche_id}] plugin pipeline...",
    }

@app.post("/api/daemon/cycle")
def run_daemon_cycle(background_tasks: BackgroundTasks):
    from daemon import Octopus24x7Daemon
    daemon = Octopus24x7Daemon()
    background_tasks.add_task(daemon.run_full_cycle, dry_run=True)
    return {"status": "started", "message": "24/7 autonomous monitoring cycle running in background"}

@app.get("/api/swarm/status")
def get_swarm_status():
    from agents.swarm_coordinator import OctopusSwarmCoordinator
    coordinator = OctopusSwarmCoordinator()
    return coordinator.get_swarm_status()

@app.post("/api/swarm/trigger")
def trigger_swarm_cycle(background_tasks: BackgroundTasks):
    from agents.swarm_coordinator import OctopusSwarmCoordinator
    coordinator = OctopusSwarmCoordinator()
    background_tasks.add_task(coordinator.run_swarm_parallel, dry_run=True)
    return {
        "status": "started",
        "message": "Parallel Multi-Agent Swarm cycle initiated across all niches!"
    }

@app.post("/api/ingest")
def ingest_url(req: IngestRequest, background_tasks: BackgroundTasks):
    def worker():
        pipeline = ReelsAutomationPipeline(channel_key=req.channel)
        res = pipeline.process_url(req.url, auto_publish=False, dry_run=req.dry_run)
        if res and req.auto_broadcast:
            fanout_engine.broadcast_to_all_accounts(res["id"], account_ids=req.target_account_ids, dry_run=req.dry_run)
            
        if res and telegram_bot.is_configured():
            accounts = get_all_accounts(active_only=True)
            telegram_bot.send_broadcast_preview(
                video_path=res["rendered_video_path"],
                hook_text=res["hook_text"],
                reel_id=res["id"],
                accounts=accounts
            )

    background_tasks.add_task(worker)
    return {"status": "queued", "message": f"Octopus Agent processing: {req.url}"}

@app.post("/api/broadcast/{reel_id}")
def broadcast_reel(reel_id: str, req: BroadcastRequest):
    res = fanout_engine.broadcast_to_all_accounts(
        reel_id=reel_id,
        account_ids=req.account_ids,
        dry_run=req.dry_run
    )
    return res

# Web UI Dashboard (Beige & Orange Cloud Theme)

# ==================== TELEGRAM REMOTE CONTROL API ====================
@app.get("/api/telegram/status")
def get_telegram_status():
    return telegram_bot.get_status_info()

@app.post("/api/telegram/test_ping")
def test_telegram_ping(req: TelegramPingRequest):
    res = telegram_bot.ping(target_chat_id=req.chat_id)
    return res

@app.post("/api/meta/save_token")
def save_meta_token(req: MetaTokenRequest):
    token = req.access_token.strip()
    settings.META_ACCESS_TOKEN = token
    settings.META_GRAPH_ACCESS_TOKEN = token
    
    # Save/update .env file
    env_path = settings.BASE_DIR / ".env"
    existing_lines = []
    if env_path.exists():
        with open(env_path, "r", encoding="utf-8") as f:
            existing_lines = f.readlines()
            
    updated_token = False
    new_lines = []
    for line in existing_lines:
        if line.startswith("META_GRAPH_ACCESS_TOKEN="):
            new_lines.append(f"META_GRAPH_ACCESS_TOKEN={token}\n")
            updated_token = True
        else:
            new_lines.append(line)
            
    if not updated_token:
        new_lines.append(f"META_GRAPH_ACCESS_TOKEN={token}\n")
        
    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)

    test_res = MetaReelsPublisher.test_token_validity(token)
    return {
        "success": test_res.get("valid", False),
        "test": test_res,
        "message": "Meta Graph API Access Token saved successfully!"
    }

# ==================== META 1-CLICK OAUTH & PERMANENT TOKEN API ====================

@app.get("/api/auth/meta/login")
def meta_oauth_login(redirect: bool = False, app_id: Optional[str] = None):
    aid = app_id or getattr(settings, "META_APP_ID", "") or os.getenv("META_APP_ID", "")
    if not aid:
        raise HTTPException(status_code=400, detail="META_APP_ID not configured. Please provide it in settings or .env")
    oauth_url = MetaReelsPublisher.get_oauth_url(app_id=aid)
    if redirect:
        return RedirectResponse(oauth_url)
    return {"oauth_url": oauth_url, "app_id": aid}

@app.get("/api/auth/meta/callback", response_class=HTMLResponse)
def meta_oauth_callback(
    code: Optional[str] = None,
    error: Optional[str] = None,
    error_reason: Optional[str] = None,
    error_description: Optional[str] = None
):
    if error or not code:
        err_msg = error_description or error_reason or error or "OAuth authorization was cancelled or failed."
        html_error = f"""<!DOCTYPE html>
<html>
<head>
    <title>Meta Connection Failed</title>
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-[#1C1917] text-white flex items-center justify-center min-h-screen p-4">
    <div class="max-w-md w-full bg-[#292524] border border-rose-500/30 rounded-2xl p-6 text-center shadow-2xl">
        <div class="w-12 h-12 rounded-full bg-rose-500/10 text-rose-400 mx-auto flex items-center justify-center text-2xl mb-4 font-bold">✕</div>
        <h1 class="text-lg font-bold text-rose-300 mb-2">Meta Connection Failed</h1>
        <p class="text-xs text-gray-300 mb-6 bg-black/40 p-3 rounded-lg font-mono text-left">{err_msg}</p>
        <button onclick="window.close()" class="px-5 py-2 bg-rose-600 hover:bg-rose-500 text-white text-xs font-bold rounded-lg transition-all">Close Window</button>
    </div>
</body>
</html>"""
        return HTMLResponse(content=html_error, status_code=400)

    try:
        res = MetaReelsPublisher.process_oauth_callback(code)
        count = res.get("accounts_discovered", 0)
        acc_list = res.get("accounts", [])
        acc_badges = "".join([f'<div class="flex items-center gap-2 p-2 bg-emerald-950/40 border border-emerald-500/30 rounded-lg text-left"><span class="text-emerald-400 font-bold text-xs">{a.get("handle")}</span><span class="text-[10px] text-gray-400 ml-auto font-mono">{a.get("display_name")}</span></div>' for a in acc_list])
        if not acc_badges:
            acc_badges = '<p class="text-xs text-amber-300">User token received, but no linked Instagram Business accounts were returned. Ensure your Instagram account is switched to Professional/Business and linked to a Facebook Page.</p>'

        html_success = f"""<!DOCTYPE html>
<html>
<head>
    <title>Meta Instagram Connected Successfully</title>
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-[#1C1917] text-white flex items-center justify-center min-h-screen p-4">
    <div class="max-w-lg w-full bg-[#292524] border border-emerald-500/40 rounded-2xl p-6 text-center shadow-2xl">
        <div class="w-14 h-14 rounded-full bg-emerald-500/10 text-emerald-400 mx-auto flex items-center justify-center text-3xl mb-4 font-bold">✓</div>
        <h1 class="text-xl font-bold text-emerald-400 mb-1">1-Click Meta Login Success!</h1>
        <p class="text-xs text-gray-300 mb-4">Direct permanent access tokens generated & populated automatically.</p>
        
        <div class="bg-black/50 border border-white/5 rounded-xl p-4 mb-6 space-y-2">
            <div class="text-[11px] font-bold uppercase tracking-wider text-gray-400 text-left">Connected Instagram Profiles ({count})</div>
            <div class="space-y-1.5 max-h-48 overflow-y-auto pr-1">{acc_badges}</div>
        </div>

        <div class="flex items-center justify-center gap-3">
            <button onclick="if(window.opener){{window.opener.location.reload(); window.close();}} else {{window.location.href='/';}}" class="px-5 py-2.5 bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-bold rounded-lg transition-all shadow-lg">Back to Dashboard</button>
            <button onclick="window.close()" class="px-4 py-2.5 bg-white/10 hover:bg-white/20 text-gray-300 text-xs font-medium rounded-lg transition-all">Close</button>
        </div>
    </div>
    <script>
        if (window.opener) {{
            try {{ window.opener.postMessage({{ type: "META_CONNECTED", count: {count} }}, "*"); }} catch(e) {{}}
            setTimeout(() => {{ window.opener.location.reload(); window.close(); }}, 3000);
        }}
    </script>
</body>
</html>"""
        return HTMLResponse(content=html_success)
    except Exception as e:
        logger.error(f"Error handling Meta OAuth callback: {e}")
        return HTMLResponse(content=f"<h3>OAuth Handshake Error</h3><p>{e}</p>", status_code=500)

@app.post("/api/auth/meta/exchange")
def exchange_meta_token(req: MetaExchangeRequest):
    return MetaReelsPublisher.upgrade_and_save_token(
        token=req.access_token,
        app_id=req.app_id,
        app_secret=req.app_secret
    )

@app.get("/api/auth/meta/status")
def get_meta_auth_status():
    ck = "api:meta:auth_status"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    token = getattr(settings, "META_GRAPH_ACCESS_TOKEN", "") or os.getenv("META_GRAPH_ACCESS_TOKEN", "")
    app_id = getattr(settings, "META_APP_ID", "") or os.getenv("META_APP_ID", "")
    app_secret = getattr(settings, "META_APP_SECRET", "") or os.getenv("META_APP_SECRET", "")
    
    if not token:
        return cache_set(ck, {
            "connected": False,
            "has_app_id": bool(app_id),
            "has_app_secret": bool(app_secret),
            "message": "No Meta Access Token configured."
        }, ttl=120.0)
        
    insp = MetaReelsPublisher.inspect_token(token, app_id=app_id, app_secret=app_secret)
    return cache_set(ck, {
        "connected": insp.get("is_valid", False) or insp.get("valid", False),
        "app_id": app_id,
        "has_app_secret": bool(app_secret),
        "token_preview": f"{token[:8]}...{token[-6:]}" if len(token) > 14 else "***",
        "inspection": insp
    }, ttl=300.0)

@app.post("/api/auth/meta/save_credentials")
def save_meta_app_credentials(req: MetaCredentialsRequest):
    MetaReelsPublisher._save_tokens_to_env(
        access_token=getattr(settings, "META_GRAPH_ACCESS_TOKEN", ""),
        ig_user_id=getattr(settings, "INSTAGRAM_USER_ID", ""),
        app_id=req.app_id or "",
        app_secret=req.app_secret or ""
    )
    return {"status": "success", "message": "Saved Meta App credentials successfully."}

@app.post("/api/telegram/save_config")
def save_telegram_config(req: TelegramConfigRequest):
    token = req.bot_token.strip()
    cid = (req.chat_id or "").strip()
    
    settings.TELEGRAM_BOT_TOKEN = token
    os.environ["TELEGRAM_BOT_TOKEN"] = token
    if cid:
        settings.TELEGRAM_CHAT_ID = cid
        os.environ["TELEGRAM_CHAT_ID"] = cid
    telegram_bot.bot_token = token
    if cid:
        telegram_bot.chat_id = cid
    telegram_bot.base_url = f"https://api.telegram.org/bot{token}"

    # Persist encrypted into Neon Postgres `system_settings` (survives Render redeploys!)
    try:
        from storage.db import set_secret_setting
        set_secret_setting("TELEGRAM_BOT_TOKEN", token)
        if cid:
            set_secret_setting("TELEGRAM_CHAT_ID", cid)
    except Exception as db_err:
        logger.warning(f"DB Telegram secret save skipped: {db_err}")

    # Best-effort local .env sync
    try:
        env_path = settings.BASE_DIR / ".env"
        existing_lines = []
        if env_path.exists():
            with open(env_path, "r", encoding="utf-8") as f:
                existing_lines = f.readlines()

        updated_token = False
        updated_chat = False
        new_lines = []
        for line in existing_lines:
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                new_lines.append(f"TELEGRAM_BOT_TOKEN={token}\n")
                updated_token = True
            elif line.startswith("TELEGRAM_CHAT_ID="):
                if cid:
                    new_lines.append(f"TELEGRAM_CHAT_ID={cid}\n")
                else:
                    new_lines.append(line)
                updated_chat = True
            else:
                new_lines.append(line)

        if not updated_token:
            new_lines.append(f"TELEGRAM_BOT_TOKEN={token}\n")
        if cid and not updated_chat:
            new_lines.append(f"TELEGRAM_CHAT_ID={cid}\n")

        with open(env_path, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
    except Exception:
        pass

    bot_username = "OctopusAgentBot"
    try:
        r = requests.get(f"{telegram_bot.base_url}/getMe", timeout=8)
        if r.status_code == 200:
            bot_username = r.json().get("result", {}).get("username", bot_username)
            telegram_bot.bot_username = bot_username
    except Exception as e:
        logger.warning(f"Failed to query getMe: {e}")
        
    # Start polling if not already started
    if token:
        telegram_bot.start_background()
        
    ping_res = telegram_bot.ping() if cid else {"success": True, "message": f"Bot activated! Message @{bot_username} on Telegram to start controlling."}
    return {
        "success": True,
        "bot_username": bot_username,
        "message": f"Telegram Bot activated successfully for @{bot_username}!",
        "status": telegram_bot.get_status_info(),
        "ping": ping_res
    }

@app.post("/api/telegram/test")
def test_telegram_connection():
    if not telegram_bot.is_configured():
        return {"success": False, "message": "Telegram Bot is not configured yet. Please enter Bot Token and Chat ID."}
    res = telegram_bot.ping()
    if res.get("success"):
        return {"success": True, "message": "✅ Success! Ping message sent and received on your Telegram app."}
    else:
        return {"success": False, "message": f"❌ Could not ping bot: {res.get('error', 'Please check your Bot Token and Chat ID')}"}

@app.post("/api/telegram/dispatch_step")
def dispatch_telegram_step(req: TelegramDispatchStepRequest):
    if req.step == "start":
        return telegram_bot.handle_inbound_url(
            url=req.url or "https://instagram.com/reel/C7x9_science",
            chat_id=req.chat_id
        )
    elif req.step == "select_niche":
        return telegram_bot.handle_niche_selection(
            session_id=req.session_id,
            niche_id=req.niche_id,
            chat_id=req.chat_id
        )
    elif req.step == "execute":
        return telegram_bot.handle_execution(
            session_id=req.session_id,
            niche_id=req.niche_id,
            target=req.target or "all",
            chat_id=req.chat_id
        )
    else:
        raise HTTPException(status_code=400, detail=f"Unknown step: {req.step}")

@app.get("/api/telegram/logs")
def get_telegram_logs():
    return telegram_bot.dispatch_logs

@app.get("/api/anti-shadowban/preview")
def get_anti_shadowban_preview(niche: str = "information", handle: str = "dailyfacts"):
    from processors.anti_shadowban import AntiShadowbanEngine
    
    clean_niche = niche.lower().strip()
    clean_handle = handle.lstrip("@").strip()
    
    sample_accounts = [
        {"id": "1", "handle": f"@{clean_niche}.daily", "name": f"{clean_niche.title()} Daily"},
        {"id": "2", "handle": f"@{clean_niche}.pulse", "name": f"{clean_niche.title()} Pulse"},
        {"id": "3", "handle": f"@{clean_niche}.nexus", "name": f"{clean_niche.title()} Nexus"},
    ]
    
    base_hook = "Two people can earn the exact same salary and end up living completely different lives"
    base_caption = (
        "Two people can earn the exact same salary and end up living completely different lives.\n\n"
        "The difference is not how much money you earn, but how much you retain. "
        "Furthermore, small daily financial decisions compound exponentially over a decade."
    )
    
    schedule = AntiShadowbanEngine.get_staggered_schedule(len(sample_accounts))
    variations = []
    
    for idx, acc in enumerate(sample_accounts):
        mut_params = AntiShadowbanEngine.get_video_mutation_params(idx)
        mut_caption = AntiShadowbanEngine.mutate_caption(
            base_caption=base_caption,
            hook_headline=base_hook,
            account_handle=acc["handle"],
            niche=clean_niche,
            account_index=idx
        )
        hashtags = AntiShadowbanEngine.generate_niche_hashtags(clean_niche, account_index=idx, count=7)
        
        variations.append({
            "account_index": idx,
            "account_handle": acc["handle"],
            "account_name": acc["name"],
            "caption": mut_caption,
            "hashtags": hashtags,
            "scheduled_offset": schedule[idx]["offset_display"],
            "scheduled_iso": schedule[idx]["scheduled_iso"],
            "video_mutation": {
                "contrast": mut_params["contrast"],
                "brightness": mut_params["brightness"],
                "saturation": mut_params["saturation"],
                "gamma": mut_params["gamma"],
                "crop_offset": mut_params["crop_offset"],
                "device_profile": mut_params["device_profile"]["model"],
                "encoder_tag": mut_params["device_profile"]["encoder"]
            }
        })
        
    return {
        "status": "success",
        "niche": clean_niche,
        "shield_active": True,
        "total_variants_simulated": len(variations),
        "variations": variations
    }


# ==============================================================================
# META INSTAGRAM WEBHOOKS (Callback URL & Challenge Handshake)
# ==============================================================================
META_WEBHOOK_VERIFY_TOKEN = os.getenv("META_WEBHOOK_VERIFY_TOKEN", "octopus_webhook_secret_2026")

@app.get("/api/webhook/instagram")
def verify_meta_instagram_webhook(
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token")
):
    """
    Handles Meta's Hub Challenge verification handshake:
    Meta sends GET ?hub.mode=subscribe&hub.challenge=...&hub.verify_token=...
    Must respond with hub.challenge as plain text and HTTP 200.
    """
    logger.info(f"Received Meta Webhook verification handshake: mode={hub_mode}, token={hub_verify_token}")
    if hub_mode == "subscribe" and hub_verify_token == META_WEBHOOK_VERIFY_TOKEN:
        logger.info(f"Webhook verified successfully! Returning challenge: {hub_challenge}")
        return PlainTextResponse(content=hub_challenge or "OK", status_code=200)
    logger.warning(f"Webhook verification failed. Provided: {hub_verify_token!r}, expected: {META_WEBHOOK_VERIFY_TOKEN!r}")
    raise HTTPException(status_code=403, detail="Verification token mismatch")

@app.post("/api/webhook/instagram")
async def handle_meta_instagram_webhook(request: Request):
    """
    Receives real-time Instagram Webhook event updates:
    Messages, comments, media container processing status updates.
    """
    try:
        payload = await request.json()
        logger.info(f"Meta Instagram Webhook event received: {str(payload)[:250]}")
    except Exception as e:
        logger.warning(f"Could not parse webhook payload: {e}")
        payload = {}
    return {"status": "EVENT_RECEIVED"}

@app.get("/api/webhook/info")
def get_webhook_info():
    """
    Helper endpoint returning the configured Callback URL path and Verify Token.
    """
    return {
        "status": "success",
        "callback_path": "/api/webhook/instagram",
        "verify_token": META_WEBHOOK_VERIFY_TOKEN,
        "instructions": (
            "1. If testing locally, expose port 8000 using ngrok: 'ngrok http 8000'\n"
            "2. In Meta App Dashboard, set Callback URL to: 'https://<your-ngrok-domain>/api/webhook/instagram'\n"
            "3. Set Verify token to: '" + META_WEBHOOK_VERIFY_TOKEN + "'\n"
            "4. Click 'Verify and save'."
        )
    }


# ==============================================================================
# PEAK-TIME SCHEDULER & CANDIDATE POOL ENDPOINTS
# ==============================================================================
from scheduler.peak_scheduler import get_peak_scheduler
from storage.scheduler_db import (
    get_niche_schedule,
    save_niche_schedule,
    get_page_schedule,
    save_page_schedule,
    delete_page_schedule,
    list_page_schedules,
    MAX_POSTS_PER_ACCOUNT_PER_DAY,
    get_candidates,
    get_candidate,
    update_candidate,
    upsert_candidate,
    get_slot_runs,
    get_slot_run,
    assign_candidate_to_slot,
    utcnow
)
from datetime import timedelta

class NicheScheduleUpdateRequest(BaseModel):
    slot_times: Optional[List[str]] = None
    timezone: Optional[str] = None
    jitter_minutes: Optional[int] = None
    fanout_mode: Optional[str] = None
    approval_mode: Optional[str] = None
    approval_timeout_minutes: Optional[int] = None
    min_score: Optional[float] = None
    evergreen_fallback: Optional[bool] = None
    source_diversity: Optional[bool] = None
    enabled: Optional[bool] = None

class PageScheduleUpdateRequest(BaseModel):
    niche_id: str
    slot_times: List[str]
    timezone: Optional[str] = "Asia/Kolkata"
    jitter_minutes: Optional[int] = 5
    enabled: Optional[bool] = True

class ApplyAllNichesScheduleRequest(BaseModel):
    slot_times: List[str]
    timezone: Optional[str] = "Asia/Kolkata"

class CustomTimestampSlotRequest(BaseModel):
    niche_id: str
    slot_date: str
    slot_time: str
    target_account_id: Optional[str] = None
    reel_url: Optional[str] = None
    dry_run: Optional[bool] = None

class CandidateActionRequest(BaseModel):
    reason: Optional[str] = None

class AssignSlotCandidateRequest(BaseModel):
    candidate_id: Optional[int] = None
    reel_url: Optional[str] = None
    source_handle: Optional[str] = None

def _cleanup_old_rendered_media(max_age_hours: int = 72) -> int:
    """Deletes temporary rendered .mp4/.jpg/.pdf files older than 72h so 24/7 cloud disks never fill up."""
    removed = 0
    cutoff = time.time() - (max_age_hours * 3600)
    temp_exts = {".mp4", ".mov", ".jpg", ".jpeg", ".png", ".pdf", ".webp"}
    for folder in (settings.OUTPUT_DIR, settings.STORAGE_DIR):
        if not folder.exists():
            continue
        for item in folder.iterdir():
            if item.is_file() and item.suffix.lower() in temp_exts:
                try:
                    if item.stat().st_mtime < cutoff:
                        item.unlink()
                        removed += 1
                except Exception:
                    pass
    if removed:
        logger.info(f"Disk hygiene: purged {removed} temporary rendered media file(s) older than {max_age_hours}h.")
    return removed


@app.on_event("startup")
def start_scheduler_lifecycle():
    """
    Runs disk hygiene & PeakTimeScheduler initialization in a background daemon thread
    so FastAPI binds port 8000 and responds to Render `/health` probes in <2 seconds
    even over remote Neon Postgres connections.
    """
    def _bg_boot():
        try:
            # Pre-warm Neon Postgres read cache for instant dashboard & niche clicks
            niches = get_all_niches()
            get_all_accounts(active_only=False)
            get_network_stats()
            for n in niches:
                try:
                    get_niche_cluster(n["id"], allow_placeholders=False)
                except Exception:
                    pass
            try:
                get_analytics_overview()
                get_growth_overview()
            except Exception:
                pass
            logger.info(f"Pre-warmed dashboard + analytics cache for {len(niches)} niches.")
        except Exception as e:
            logger.debug(f"Cache pre-warm skipped: {e}")
        try:
            # On localhost dev (when PUBLIC_BASE_URL is not yet an HTTPS Render domain), pre-warm
            # 1 persistent Cloudflare Edge tunnel so Meta Graph API can fetch local slides/stories immediately.
            pub_base = str(getattr(settings, "PUBLIC_BASE_URL", "") or "")
            if not pub_base.startswith("https://") or "localhost" in pub_base or "127.0.0.1" in pub_base:
                from publisher.tunnel_service import ensure_tunnel_online, has_direct_cloudflared
                if has_direct_cloudflared():
                    tun_url = ensure_tunnel_online(port=int(os.getenv("PORT", "8000")))
                    if tun_url:
                        settings.PUBLIC_BASE_URL = tun_url
                        os.environ["PUBLIC_BASE_URL"] = tun_url
                        logger.info(f"Pre-warmed live Cloudflare HTTPS tunnel for Meta Graph API: {tun_url}")
        except Exception as _tun_err:
            logger.debug(f"Startup Cloudflare tunnel pre-warm skipped: {_tun_err}")
        try:
            from storage.db import hydrate_instagram_cookie_file
            ck = hydrate_instagram_cookie_file()
            if ck:
                logger.info(f"Hydrated Neon-persisted Instagram session cookie for $0 host downloads: {ck}")
        except Exception:
            pass
        try:
            _cleanup_old_rendered_media(max_age_hours=72)
        except Exception:
            pass
        try:
            sched = get_peak_scheduler()
            if os.getenv("ENABLE_PEAK_SCHEDULER", "true").lower() in ("1", "true", "yes"):
                sched.start()
                logger.info("Peak-Time Scheduler background runner initialized.")
            else:
                sched.plan_all()
        except Exception as e:
            logger.warning(f"Peak-Time Scheduler background init skipped: {e}")

    import threading
    threading.Thread(target=_bg_boot, daemon=True, name="octopus-scheduler-boot").start()

@app.get("/api/schedule/status")
def get_scheduler_status():
    sched = get_peak_scheduler()
    return {"status": "success", "scheduler": sched.status()}

@app.get("/api/niches/{niche_id}/schedule")
def get_schedule(niche_id: str):
    sched = get_niche_schedule(niche_id)
    return {"status": "success", "schedule": sched}

@app.put("/api/niches/{niche_id}/schedule")
def update_schedule(niche_id: str, req: NicheScheduleUpdateRequest):
    updates = req.dict(exclude_unset=True) if hasattr(req, "dict") else req.model_dump(exclude_unset=True)
    try:
        saved = save_niche_schedule(niche_id, updates)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    # Replan slots with the new configuration
    try:
        get_peak_scheduler().plan_niche(niche_id, replan=True)
    except Exception as e:
        logger.warning(f"Error replanning after schedule update: {e}")
    return {"status": "success", "schedule": saved}

@app.get("/api/niches/{niche_id}/page-schedules")
def list_niche_page_schedules_endpoint(niche_id: str):
    return {"status": "success", "page_schedules": list_page_schedules(niche_id=niche_id)}

@app.get("/api/accounts/{account_id}/schedule")
def get_account_schedule_endpoint(account_id: str, niche_id: Optional[str] = None):
    sched = get_page_schedule(account_id, niche_id=niche_id)
    return {"status": "success", "schedule": sched}

@app.put("/api/accounts/{account_id}/schedule")
def update_account_schedule_endpoint(account_id: str, req: PageScheduleUpdateRequest):
    payload = req.dict(exclude_unset=True) if hasattr(req, "dict") else req.model_dump(exclude_unset=True)
    try:
        saved = save_page_schedule(account_id, req.niche_id, payload)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    try:
        get_peak_scheduler().plan_page(account_id, req.niche_id, replan=True)
    except Exception as e:
        logger.warning(f"Error replanning page {account_id}: {e}")
    return {"status": "success", "schedule": saved}

@app.delete("/api/accounts/{account_id}/schedule")
def delete_account_schedule_endpoint(account_id: str, niche_id: Optional[str] = None):
    delete_page_schedule(account_id)
    try:
        if niche_id:
            get_peak_scheduler().plan_page(account_id, niche_id, replan=True)
    except Exception as e:
        logger.warning(f"Error replanning after page schedule reset: {e}")
    return {"status": "success", "schedule": get_page_schedule(account_id, niche_id=niche_id)}

@app.post("/api/schedule/apply-all-niches")
def apply_schedule_all_niches_endpoint(req: ApplyAllNichesScheduleRequest):
    niches = get_all_niches()
    updated = 0
    for n in niches:
        try:
            save_niche_schedule(n["id"], {"slot_times": req.slot_times, "timezone": req.timezone or "Asia/Kolkata"})
            get_peak_scheduler().plan_niche(n["id"], replan=True)
            updated += 1
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        except Exception as e:
            logger.warning(f"Error applying schedule to niche {n['id']}: {e}")
    return {"status": "success", "updated_niches": updated, "slot_times": req.slot_times}

@app.post("/api/schedule/custom-slot")
def schedule_custom_timestamp_endpoint(req: CustomTimestampSlotRequest):
    try:
        if req.niche_id == "__ALL__" and not req.target_account_id:
            created = []
            for n in get_all_niches():
                r = get_peak_scheduler().schedule_custom_timestamp(
                    niche_id=n["id"],
                    run_date=req.slot_date,
                    slot_time=req.slot_time,
                    target_account_id=None,
                    reel_url=req.reel_url or None,
                    dry_run=req.dry_run,
                )
                created.append(r)
            return {"status": "success", "count": len(created), "slot_run": created[0] if created else None, "slot_runs": created}
        target_niche = req.niche_id
        if target_niche == "__ALL__" and req.target_account_id:
            acc = next((a for a in get_all_accounts() if a["id"] == req.target_account_id), None)
            target_niche = (acc.get("niche_id") or acc.get("niche") or "ai_tech") if acc else "ai_tech"
        run = get_peak_scheduler().schedule_custom_timestamp(
            niche_id=target_niche,
            run_date=req.slot_date,
            slot_time=req.slot_time,
            target_account_id=req.target_account_id or None,
            reel_url=req.reel_url or None,
            dry_run=req.dry_run,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    return {"status": "success", "slot_run": run}

@app.get("/api/candidates")
def list_candidates(niche_id: Optional[str] = None, status: Optional[str] = None, limit: int = 50):
    ck = f"api:candidates:{niche_id}:{status}:{limit}"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    statuses = [s.strip().upper() for s in status.split(",")] if status else None
    target_niche = None if (not niche_id or niche_id == "__ALL__") else niche_id
    cands = get_candidates(target_niche, statuses=statuses, limit=limit)
    return cache_set(ck, {
        "status": "success",
        "niche_id": niche_id or "__ALL__",
        "count": len(cands),
        "candidates": cands
    }, ttl=20.0)

@app.post("/api/candidates/{candidate_id}/pin")
def pin_candidate(candidate_id: int):
    update_candidate(candidate_id, {"pinned": 1})
    return {"status": "success", "candidate_id": candidate_id, "message": "Candidate pinned for next slot."}

@app.post("/api/candidates/{candidate_id}/reject")
def reject_candidate(candidate_id: int, req: Optional[CandidateActionRequest] = None):
    reason = req.reason if req and req.reason else "Manually rejected by operator"
    update_candidate(candidate_id, {"status": "REJECTED", "score_reason": reason, "pinned": 0})
    return {"status": "success", "candidate_id": candidate_id, "message": "Candidate rejected."}

@app.get("/api/schedule/upcoming")
def get_upcoming_schedule(niche_id: Optional[str] = None, account_id: Optional[str] = None, hours: int = 48):
    ck = f"api:schedule:upcoming:{niche_id}:{account_id}:{hours}"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    now = utcnow()
    since = now - timedelta(hours=2)
    until = now + timedelta(hours=hours)
    runs = get_slot_runs(since=since, until=until, niche_id=niche_id, account_id=account_id, limit=200)
    return cache_set(ck, {
        "status": "success",
        "now_utc": now.isoformat(),
        "count": len(runs),
        "slot_runs": runs
    }, ttl=20.0)

@app.post("/api/schedule/{niche_id}/run-slot-now")
def run_slot_now_endpoint(niche_id: str, dry_run: bool = True):
    run = get_peak_scheduler().run_slot_now(niche_id, dry_run=dry_run, background=True)
    return {
        "status": "success",
        "message": f"Slot initiated for niche [{niche_id}]",
        "slot_run": run
    }

@app.post("/api/harvest/{niche_id}")
def harvest_niche_endpoint(niche_id: str):
    from scrapers.apify_harvester import ApifyBatchedHarvester
    apify = ApifyBatchedHarvester()
    swarm_coordinator.refresh_agents()
    if not apify.is_configured:
        return {
            "status": "token_required",
            "apify_configured": False,
            "budget": apify.budget.status(),
            "harvest": {"niche_id": niche_id, "engine": "unconfigured", "sources_scanned": 0, "candidates_seen": 0, "apify_cost_usd": 0.0},
        }
    res = get_peak_scheduler().harvest_niche(niche_id, force=True)
    return {
        "status": "success",
        "apify_configured": True,
        "budget": apify.budget.status(),
        "harvest": res,
    }

@app.post("/api/schedule/slot/{slot_run_id}/approve")
def approve_slot_endpoint(slot_run_id: int):
    run = get_peak_scheduler().approve_slot(slot_run_id)
    return {"status": "success", "slot_run": run}

@app.post("/api/schedule/slot/{slot_run_id}/swap")
def swap_slot_endpoint(slot_run_id: int):
    run = get_peak_scheduler().swap_slot(slot_run_id)
    return {"status": "success", "slot_run": run}

@app.post("/api/schedule/slot/{slot_run_id}/skip")
def skip_slot_endpoint(slot_run_id: int, req: Optional[CandidateActionRequest] = None):
    reason = req.reason if req and req.reason else "Skipped via API"
    run = get_peak_scheduler().skip_slot(slot_run_id, reason=reason)
    return {"status": "success", "slot_run": run}

@app.post("/api/schedule/slot/{slot_run_id}/assign")
def assign_candidate_to_slot_endpoint(slot_run_id: int, req: AssignSlotCandidateRequest):
    run = get_slot_run(slot_run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Slot run not found")
    
    cand_id = req.candidate_id
    if not cand_id and req.reel_url:
        import re
        m = re.search(r"/(?:reel|reels|p)/([A-Za-z0-9_-]+)", req.reel_url)
        shortcode = m.group(1) if m else f"manual_{int(time.time())}"
        cand_id = upsert_candidate({
            "niche_id": run["niche_id"],
            "source_handle": (req.source_handle or "custom").lstrip("@"),
            "shortcode": shortcode,
            "permalink": req.reel_url,
            "caption": "Operator manually assigned reel",
            "pinned": 1
        })
    
    if not cand_id:
        raise HTTPException(status_code=400, detail="Either candidate_id or reel_url must be provided.")
    
    cand = get_candidate(cand_id)
    if not cand:
        raise HTTPException(status_code=404, detail=f"Candidate #{cand_id} not found")
    
    updated_run = assign_candidate_to_slot(slot_run_id, cand_id)
    return {
        "status": "success",
        "slot_run": updated_run,
        "candidate": cand,
        "message": f"Bound Reel candidate #{cand_id} to slot {run['slot_time']} ({run['slot_date']})"
    }

@app.post("/api/schedule/slot/{slot_run_id}/prepare-now")
def prepare_slot_now_endpoint(slot_run_id: int):
    run = get_slot_run(slot_run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Slot run not found")
    res = get_peak_scheduler().prepare_slot(slot_run_id)
    return {"status": "success", "slot_run": res}


# ==================== AI VISION REEL READER & RE-SKINNER ====================
class VisionReadRequest(BaseModel):
    url: Optional[str] = None
    video_path: Optional[str] = None
    gemini_api_key: Optional[str] = None

class VisionReskinRequest(BaseModel):
    video_path_or_url: str
    headline: str
    highlight_word: Optional[str] = None
    niche_id: str = "ai_tech"
    account_id: Optional[str] = None
    credit_handle: Optional[str] = None
    auto_crop_header: bool = True
    crop_box: Optional[Dict[str, int]] = None
    auto_publish: bool = False
    dry_run: bool = True

class VisionBatchNetworkRequest(BaseModel):
    video_path_or_url: str
    headline: str
    highlight_word: Optional[str] = None
    niche_id: str = "ai_tech"
    account_ids: Optional[List[str]] = None
    auto_crop_header: bool = True
    crop_box: Optional[Dict[str, int]] = None
    original_bio: Optional[str] = None
    cta_template: Optional[str] = None
    max_accounts: int = 20

@app.post("/api/vision/read-reel")
def api_vision_read_reel(req: VisionReadRequest):
    source = req.video_path or req.url
    if not source:
        raise HTTPException(status_code=400, detail="Either 'url' or 'video_path' must be provided.")
    try:
        analysis = VisionExtractor.analyze_reel(source_url_or_path=source, api_key=req.gemini_api_key)
        if not analysis.get("success"):
            raise HTTPException(status_code=500, detail=analysis.get("error", "Vision analysis failed."))
        return {"status": "success", "analysis": analysis}
    except Exception as e:
        logger.error(f"Error in /api/vision/read-reel: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/vision/reskin-reel")
def api_vision_reskin_reel(req: VisionReskinRequest):
    compositor = VideoCompositor()
    source = req.video_path_or_url.strip()
    
    if source.startswith("http://") or source.startswith("https://"):
        from scrapers.content_harvester import ContentHarvester
        downloaded = ContentHarvester().download_video(source)
        if isinstance(downloaded, dict):
            source = downloaded.get("video_path") or ""
        elif isinstance(downloaded, str):
            source = downloaded
        else:
            source = ""
        if not source or not Path(source).exists():
            raise HTTPException(status_code=400, detail=f"Failed to download video from {req.video_path_or_url}")
    
    if not Path(source).exists():
        raise HTTPException(status_code=404, detail=f"Source video file not found: {source}")

    result = compositor.reskin_reel(
        raw_video_path=source,
        headline=req.headline,
        highlight_word=req.highlight_word,
        niche_id=req.niche_id,
        account_id=req.account_id,
        credit_handle=req.credit_handle,
        auto_crop_header=req.auto_crop_header,
        crop_box=req.crop_box,
    )
    
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "Video composition failed."))

    publish_result = None
    if req.auto_publish and req.account_id:
        try:
            account = get_account_by_id(req.account_id)
            if account:
                publisher = MetaReelsPublisher(
                    ig_user_id=account.get("ig_user_id") or settings.IG_USER_ID,
                    access_token=account.get("access_token") or settings.META_ACCESS_TOKEN
                )
                publish_result = publisher.publish_reel(
                    video_url=result["rendered_video_url"],
                    caption=f"{req.headline}\n\nFollow {account.get('handle', '@channel')} for more!",
                    dry_run=req.dry_run
                )
        except Exception as pe:
            logger.warning(f"Auto-publish failed: {pe}")
            publish_result = {"status": "error", "error": str(pe)}

    return {
        "status": "success",
        "reskin": result,
        "publish": publish_result
    }

@app.post("/api/vision/batch-reskin-network")
def api_vision_batch_reskin_network(req: VisionBatchNetworkRequest):
    compositor = VideoCompositor()
    source = req.video_path_or_url.strip()
    
    if source.startswith("http://") or source.startswith("https://"):
        from scrapers.content_harvester import ContentHarvester
        downloaded = ContentHarvester().download_video(source)
        if isinstance(downloaded, dict):
            source = downloaded.get("video_path") or ""
        elif isinstance(downloaded, str):
            source = downloaded
        else:
            source = ""
        if not source or not Path(source).exists():
            raise HTTPException(status_code=400, detail=f"Failed to download video from {req.video_path_or_url}")
    
    if not Path(source).exists():
        raise HTTPException(status_code=404, detail=f"Source video file not found: {source}")

    result = compositor.batch_reskin_network(
        raw_video_path=source,
        headline=req.headline,
        highlight_word=req.highlight_word,
        niche_id=req.niche_id,
        account_ids=req.account_ids,
        auto_crop_header=req.auto_crop_header,
        crop_box=req.crop_box,
        original_bio=req.original_bio,
        cta_template=req.cta_template,
        max_accounts=req.max_accounts,
    )
    
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=result.get("error", "Batch video composition failed."))

    return {
        "status": "success",
        "batch": result
    }

# ==============================================================================
# OMNI FLAGSHIP TECH NICHE POD ENDPOINTS (Apify + Informative Cult + PDF/Story)
# ==============================================================================
class TechPodApifyScanRequest(BaseModel):
    niche_ids: Optional[List[str]] = None
    enforce_pre_scan_gate: bool = True
    results_limit: int = 3
    newer_than: str = "2 days"

class TechPodOmniPublishRequest(BaseModel):
    niche_id: str = "ai_tech"
    raw_video_path: Optional[str] = None
    slide_paths: Optional[List[str]] = None
    hook_text: str = ""
    base_caption: str = ""
    account_ids: Optional[List[str]] = None
    dry_run: bool = True
    enforce_ist_gate: bool = True
    export_pdf_carousel: bool = True
    publish_companion_story: bool = True

class ApifySettingsRequest(BaseModel):
    apify_token: str
    results_limit: Optional[int] = 3
    newer_than: Optional[str] = "2 days"

@app.get("/api/settings/apify")
def get_apify_settings():
    from scrapers.apify_harvester import ApifyBatchedHarvester
    h = ApifyBatchedHarvester()
    return {
        "status": "success",
        "configured": h.is_configured,
        "results_limit": h.results_limit,
        "newer_than": h.newer_than,
        "skip_pinned": h.skip_pinned,
        "budget": h.budget.status(),
        "cdn_cache": h.cache.stats(),
    }

@app.post("/api/settings/apify")
def save_apify_settings(req: ApifySettingsRequest):
    tok = (req.apify_token or "").strip()
    if not tok:
        raise HTTPException(status_code=400, detail="APIFY_TOKEN cannot be empty.")
    # Persist encrypted into Neon Postgres `system_settings` (survives Render redeploys!)
    try:
        from storage.db import set_config_value, set_secret_setting
        set_secret_setting("APIFY_TOKEN", tok)
        set_config_value("APIFY_RESULTS_PER_PAGE", str(int(req.results_limit or 3)))
        set_config_value("APIFY_NEWER_THAN", str(req.newer_than or "2 days"))
    except Exception as db_err:
        logger.warning(f"DB APIFY_TOKEN save skipped: {db_err}")

    # Best-effort local .env sync
    updates = {
        "APIFY_TOKEN": tok,
        "APIFY_RESULTS_PER_PAGE": str(int(req.results_limit or 3)),
        "APIFY_NEWER_THAN": str(req.newer_than or "2 days"),
    }
    try:
        env_path = settings.BASE_DIR / ".env"
        lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
        written = set()
        new_lines = []
        for ln in lines:
            matched = False
            for k, v in updates.items():
                if ln.strip().startswith(f"{k}="):
                    new_lines.append(f'{k}="{v}"' if " " in v else f"{k}={v}")
                    written.add(k)
                    matched = True
                    break
            if not matched:
                new_lines.append(ln)
        for k, v in updates.items():
            if k not in written:
                new_lines.append(f'{k}="{v}"' if " " in v else f"{k}={v}")
        env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except Exception:
        pass

    # Apply live in-process immediately (zero restart needed)
    os.environ["APIFY_TOKEN"] = tok
    os.environ["APIFY_RESULTS_PER_PAGE"] = updates["APIFY_RESULTS_PER_PAGE"]
    os.environ["APIFY_NEWER_THAN"] = updates["APIFY_NEWER_THAN"]
    settings.APIFY_TOKEN = tok
    settings.APIFY_RESULTS_PER_PAGE = int(updates["APIFY_RESULTS_PER_PAGE"])
    settings.APIFY_NEWER_THAN = updates["APIFY_NEWER_THAN"]

    return {"status": "success", "message": "Global Apify token saved and active across all niches & left-side source pages."}

@app.post("/api/settings/apify/test")
def test_apify_token(req: Optional[ApifySettingsRequest] = None):
    import requests as _req
    tok = (req.apify_token.strip() if (req and req.apify_token) else settings.APIFY_TOKEN).strip()
    if not tok:
        return {"valid": False, "error": "No Apify token provided or configured."}
    try:
        r = _req.get("https://api.apify.com/v2/users/me", params={"token": tok}, timeout=12)
        if r.status_code == 200:
            user = r.json().get("data", {})
            return {"valid": True, "username": user.get("username"), "plan": user.get("plan", {}).get("id", "FREE")}
        return {"valid": False, "error": f"HTTP {r.status_code}: Apify rejected token."}
    except Exception as exc:
        return {"valid": False, "error": str(exc)}

@app.get("/api/tech-pod/omni-status")
def get_tech_pod_omni_status():
    from scrapers.apify_harvester import ApifyBatchedHarvester
    from scheduler.peak_scheduler import check_ist_pre_scan_gate
    from renderers.niche_templates import get_template_for_niche

    harvester = ApifyBatchedHarvester()
    cluster = get_niche_cluster("ai_tech", allow_placeholders=True)
    tpl = get_template_for_niche("ai_tech")
    gate = check_ist_pre_scan_gate(account=None, niche_id="ai_tech")
    return {
        "status": "success",
        "niche_id": "ai_tech",
        "template": {
            "id": tpl.id,
            "highlight_color": tpl.highlight_color,
            "card_background": tpl.card_background,
            "render_profile": tpl.render_profile,
        },
        "apify": {
            "configured": harvester.is_configured,
            "results_limit": harvester.results_limit,
            "newer_than": harvester.newer_than,
            "skip_pinned": harvester.skip_pinned,
            "budget": harvester.budget.status(),
            "cdn_cache": harvester.cache.stats(),
        },
        "ist_gate": gate,
        "sources_count": len(cluster.get("sources", [])),
        "accounts_count": len(cluster.get("accounts", [])),
    }

@app.post("/api/tech-pod/apify-scan")
def run_tech_pod_apify_scan(req: TechPodApifyScanRequest):
    target_niches = req.niche_ids or ["ai_tech"]
    res = swarm_coordinator.run_batched_apify_discovery(
        niche_ids=target_niches,
        enforce_pre_scan_gate=req.enforce_pre_scan_gate,
        results_limit=req.results_limit,
        newer_than=req.newer_than,
    )
    return {"status": "success", "scan": res}

@app.post("/api/apify/scrape-all-niches")
def run_global_apify_scrape_all_niches(req: Optional[TechPodApifyScanRequest] = None):
    """
    Triggers ONE single batched Apify scraping run across ALL niches & ALL active
    left-side source pages using the single global APIFY_TOKEN.
    """
    from scrapers.apify_harvester import ApifyBatchedHarvester
    apify = ApifyBatchedHarvester()
    if not apify.is_configured:
        raise HTTPException(
            status_code=400,
            detail="Global APIFY_TOKEN is not configured yet. Paste and save your Apify API token in Settings first.",
        )
    target_niches = (req.niche_ids if (req and req.niche_ids) else None)
    enforce_gate = bool(req.enforce_pre_scan_gate) if req else False
    res = swarm_coordinator.run_batched_apify_discovery(
        niche_ids=target_niches,
        enforce_pre_scan_gate=enforce_gate,
        results_limit=(req.results_limit if req else None),
        newer_than=(req.newer_than if req else None),
    )
    return {"status": "success", "scan": res}

@app.post("/api/tech-pod/omni-publish")
def run_tech_pod_omni_publish(req: TechPodOmniPublishRequest):
    res = fanout_engine.execute_tech_pod_omni_publish(
        niche_id=req.niche_id,
        raw_video_path=req.raw_video_path,
        slide_paths=req.slide_paths,
        hook_text=req.hook_text,
        base_caption=req.base_caption,
        account_ids=req.account_ids,
        dry_run=req.dry_run,
        enforce_ist_gate=req.enforce_ist_gate,
        export_pdf_carousel=req.export_pdf_carousel,
        publish_companion_story=req.publish_companion_story,
    )
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("error", "Omni Tech Pod publish failed"))
    return {"status": "success", "omni_publish": res}

@app.get("/api/growth/overview")
def get_growth_overview(niche_id: Optional[str] = None):
    """Returns per-page warm-up stage, health gate, active wave queue, and +6h Meta Insights winners (30s TTL cache)."""
    ck = f"api:growth:overview:{niche_id or 'all'}"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    from storage.scheduler_db import compute_account_warmup_policy, list_post_insights, list_wave_queue
    accs = get_all_accounts(active_only=False)
    if niche_id:
        accs = [a for a in accs if (a.get("niche_id") or "") == niche_id]
    pages_summary = []
    for a in accs:
        pol = compute_account_warmup_policy(a)
        pages_summary.append({
            "id": a["id"],
            "handle": a.get("handle"),
            "middle_brand_name": a.get("middle_brand_name"),
            "niche_id": a.get("niche_id"),
            "brand_color": a.get("brand_color"),
            "sub_angle": a.get("sub_angle") or "",
            "warmup_mode": a.get("warmup_mode") or "auto",
            "account_health_status": a.get("account_health_status") or "green",
            "auto_first_comment": bool(a.get("auto_first_comment", 1)),
            "effective_policy": pol,
        })
    return cache_set(ck, {
        "status": "success",
        "pages": pages_summary,
        "wave_queue": list_wave_queue(niche_id=niche_id, limit=50),
        "winners": list_post_insights(niche_id=niche_id, winners_only=True, limit=25),
        "recent_insights": list_post_insights(niche_id=niche_id, limit=25),
    }, ttl=30.0)

@app.patch("/api/accounts/{account_id}/growth")
def update_account_growth_endpoint(account_id: str, body: Dict[str, Any]):
    """Updates an account's warm-up mode, health status, sub-angle, accent color, or auto first-comment."""
    from storage.db import update_account_growth_settings
    updated = update_account_growth_settings(
        account_id=account_id,
        warmup_mode=body.get("warmup_mode"),
        account_health_status=body.get("account_health_status"),
        sub_angle=body.get("sub_angle"),
        brand_color=body.get("brand_color"),
        auto_first_comment=body.get("auto_first_comment"),
    )
    if not updated:
        raise HTTPException(status_code=404, detail=f"Account {account_id} not found")
    return {"status": "success", "account": updated}

@app.post("/api/growth/process-waves")
def trigger_wave_processing(dry_run: bool = True):
    return {"status": "success", "result": get_peak_scheduler().process_due_waves(dry_run=dry_run)}

@app.post("/api/growth/evaluate-winners")
def trigger_winner_multiplication():
    return {"status": "success", "result": get_peak_scheduler().evaluate_winner_multiplication()}

@app.get("/", response_class=HTMLResponse)
def dashboard_ui():
    if TEMPLATE_PATH.exists():
        with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>Template not found. Please verify templates/index.html</h1>"
