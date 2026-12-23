import os
import time
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Callable
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import settings, ChannelProfile
from renderers.card_renderer import CardRenderer
from renderers.video_compositor import VideoCompositor
from renderers.niche_templates import get_template_for_niche
from publisher.meta_graph_api import MetaReelsPublisher
import uuid
from scrapers.instagram_harvester import InstagramHarvester
from scrapers.content_harvester import ContentHarvester
from processors.ai_enricher import AIEnricher
from processors.anti_shadowban import AntiShadowbanEngine
from storage.db import (
    get_all_accounts,
    get_account_by_id,
    record_broadcast_log,
    update_broadcast_log,
    insert_or_update_reel,
    get_reel,
    get_niche_cluster,
    get_niche_by_id,
    update_source_last_scraped,
    is_source_already_scraped
)

logger = logging.getLogger("OctopusFanout")

class OctopusFanoutEngine:
    def __init__(self):
        self.compositor = VideoCompositor()
        self.card_renderer = CardRenderer()

    def generate_account_customized_reel(
        self,
        raw_video_path: str,
        hook_text: str,
        account: Dict[str, Any],
        task_id: str,
        account_index: int = 0,
        highlight_word: Optional[str] = None,
        crop_box: Optional[Dict[str, int]] = None,
        auto_crop_header: bool = True
    ) -> Optional[str]:
        """
        Creates an anti-shadowban custom 9:16 reel tailored specifically for this account:
        - Uses account handle & brand styling
        - Slices competitor headers/footers to isolate pure middle video footage
        - Applies perceptual video & audio mutation (color EQ, noise dithering, metadata stripping, device spoofing)
        - Guarantees unique file hash (SHA256) and distinct perceptual fingerprint per account
        """
        niche_key = account.get("niche_id") or account.get("niche", "")
        template = get_template_for_niche(niche_key)
        output_filename = f"{task_id}_{account['id']}.mp4"

        # Pure AS-IS passthrough for Girls' Dance & Parties — zero on-video text, overlays, or edits
        if (
            getattr(template, "id", "") == "girls_raw"
            or getattr(template, "render_profile", "") in ("raw_passthrough", "raw_full_bleed")
            or niche_key in ("girls_dance", "girls", "girls_party")
        ):
            channel_profile = ChannelProfile(
                handle=account["handle"],
                display_name=account["display_name"],
                niche=account.get("niche_id") or account["niche"],
                logo_filename="",
                subreddits=[],
                default_hashtags=[],
                cta_link=""
            )
            passthrough_path = self.compositor.build_viral_dance_reel(
                raw_video_path=raw_video_path,
                hook_text="",
                channel=channel_profile,
                output_filename=output_filename,
                credit_handle=None,
                account_index=account_index,
                template=template
            )
            logger.info(f"Girls' Dance raw AS-IS passthrough for {account.get('handle')} ({output_filename}) — zero text or edits.")
            return passthrough_path

        # Hydrate niche logo & placement config (Parties / Culture / Concerts logo_only profiles)
        logo_pos, logo_sz, logo_op, logo_override = "top_right", "medium", 0.88, account.get("logo_path")
        try:
            from storage.db import get_niche_cluster, hydrate_niche_logo_path
            _cl = get_niche_cluster(niche_key, allow_placeholders=False)
            _acfg = _cl.get("automation_config") or {}
            logo_pos = str(_acfg.get("logo_position") or "top_right")
            logo_sz = str(_acfg.get("logo_size") or "medium")
            logo_op = float(_acfg.get("logo_opacity") if _acfg.get("logo_opacity") is not None else 0.88)
            if not logo_override or not Path(str(logo_override)).exists():
                logo_override = hydrate_niche_logo_path(niche_key) or logo_override
        except Exception:
            pass

        channel_profile = ChannelProfile(
            handle=account["handle"],
            display_name=account["display_name"],
            niche=account.get("niche_id") or account["niche"],
            logo_filename=f"logo_{account['id']}.png",
            subreddits=[],
            default_hashtags=[],
            cta_link="",
            brand_color=account.get("brand_color") or getattr(template, "highlight_color", "#CCFF00"),
            avatar_initials=account.get("avatar_initials") or "AI",
            middle_brand_name=account.get("middle_brand_name") or str(account["display_name"]).upper(),
            logo_path=logo_override,
        )
        
        rendered_path = self.compositor.build_reel(
            raw_video_path=raw_video_path,
            hook_text=hook_text,
            channel=channel_profile,
            output_filename=output_filename,
            account_index=account_index,
            apply_anti_shadowban=True,
            highlight_word=highlight_word,
            template=template,
            crop_box=crop_box,
            auto_crop_header=False if getattr(template, "render_profile", "") == "logo_only" else auto_crop_header,
            logo_position=logo_pos,
            logo_size=logo_sz,
            logo_opacity=logo_op,
            logo_path_override=logo_override,
        )
        return rendered_path

    def build_cross_network_caption(
        self,
        base_caption: str,
        target_account: Dict[str, Any],
        all_accounts: List[Dict[str, Any]],
        cta_template: Optional[str] = None
    ) -> str:
        """
        Synthesizes caption with dynamic per-account Follow CTA and sister accounts cross-promo.
        Interpolates @{destination_account} with target_account['handle'].
        """
        handle = target_account.get("handle", "")
        if not handle.startswith("@"):
            handle = f"@{handle}"
        niche_name = target_account.get("niche", "curated insights")
        
        sister_handles = [a["handle"] for a in all_accounts if a["id"] != target_account["id"]][:4]
        cross_promo = " | ".join(sister_handles)
        
        if cta_template:
            dynamic_cta = cta_template
            for token in ["@{destination_account}", "{destination_account}", "@{account_handle}", "{account_handle}", "@{handle}", "{handle}"]:
                dynamic_cta = dynamic_cta.replace(token, handle)
            for token in ["{niche}", "{niche_name}"]:
                dynamic_cta = dynamic_cta.replace(token, niche_name)
            cta_block = f"👉 {dynamic_cta}"
        else:
            cta_block = f"✨ Follow {handle} for daily {niche_name} breakdowns."
        
        return (
            f"{base_caption}\n\n"
            f"{cta_block}\n"
            f"🌐 Network: {cross_promo}\n"
            f"🔗 Link in bio for our free archive."
        )

    def publish_single_account(
        self,
        log_id: int,
        account: Dict[str, Any],
        rendered_filename: str,
        caption: str,
        dry_run: bool = True,
        extra_telemetry: Optional[Dict[str, Any]] = None,
        on_account_progress: Optional[Callable[[str], None]] = None,
        auto_share_to_story: bool = False
    ) -> Dict[str, Any]:
        """Publishes one anti-shadowbanned reel variation to one specific Instagram account with staggered scheduling."""
        local_candidates = [
            settings.OUTPUT_DIR / rendered_filename,
            Path(rendered_filename),
            settings.STORAGE_DIR / "temp" / rendered_filename,
            settings.OUTPUT_DIR / Path(rendered_filename).name,
        ]
        local_file = next((p for p in local_candidates if p.exists() and p.is_file()), None)

        publisher = MetaReelsPublisher(
            ig_user_id=account.get("ig_user_id"),
            access_token=account.get("access_token")
        )

        auto_story = auto_share_to_story or bool(account.get("auto_share_to_story")) or bool(extra_telemetry and extra_telemetry.get("auto_share_to_story"))

        pub_base = str(getattr(settings, "PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
        is_public_https = pub_base.startswith("https://") and ("localhost" not in pub_base) and ("127.0.0.1" not in pub_base)

        if not dry_run:
            raw_tok = str(account.get("access_token") or "").strip()
            ig_uid = str(account.get("ig_user_id") or "").strip()
            if not ig_uid or len(raw_tok) < 20 or "****" in raw_tok:
                err = f"Missing or invalid Meta Graph API credentials for {account.get('handle')} — add IG User ID & Page Access Token in Dashboard."
                update_broadcast_log(log_id, {"status": "FAILED", "error_message": err})
                return {"account_id": account["id"], "handle": account["handle"], "success": False, "error": err}

        # On live HTTPS cloud deployments (Render), publish via direct HTTPS `video_url` FIRST
        # (faster & avoids Meta rupload 400 ProcessingFailedError), falling back to rupload if needed.
        if is_public_https and local_file and not dry_run:
            try:
                rel_out = local_file.resolve().relative_to(settings.OUTPUT_DIR.resolve()).as_posix()
                public_url = f"{pub_base}/output/{rel_out}"
            except Exception:
                public_url = f"{pub_base}/output/{local_file.name}"
            logger.info(f"Publishing via Cloud HTTPS video_url for {account.get('handle')}: {public_url}")
            result = publisher.publish_reel(
                video_public_url=public_url,
                caption=caption,
                share_to_feed=True,
                auto_share_to_story=auto_story,
                dry_run=dry_run,
                on_progress=on_account_progress,
            )
            if not result.get("success"):
                logger.warning(
                    f"Cloud HTTPS video_url failed for {account.get('handle')} ({str(result.get('error'))[:90]}); "
                    "retrying via Meta Resumable Upload..."
                )
                result = publisher.publish_local_reel(
                    local_video_path=str(local_file),
                    caption=caption,
                    share_to_feed=True,
                    auto_share_to_story=auto_story,
                    dry_run=dry_run,
                    on_progress=on_account_progress,
                )
        elif local_file and (not dry_run or "localhost" in pub_base):
            logger.info(f"Publishing via Meta Resumable Upload for {account.get('handle')}: {local_file.name}")
            result = publisher.publish_local_reel(
                local_video_path=str(local_file),
                caption=caption,
                share_to_feed=True,
                auto_share_to_story=auto_story,
                dry_run=dry_run,
                on_progress=on_account_progress
            )
            if not result.get("success") and not dry_run:
                err_low = str(result.get("error") or "").lower()
                if any(k in err_low for k in ("400", "processingfailed", "upload", "timeout", "connection", "binary")):
                    try:
                        from publisher.tunnel_service import ensure_tunnel_online
                        live_base = ensure_tunnel_online()
                        if live_base and live_base.startswith("https://"):
                            fallback_url = f"{live_base.rstrip('/')}/output/{local_file.name}"
                            logger.warning(
                                f"Resumable upload failed for {account.get('handle')} ({str(result.get('error'))[:90]}); "
                                f"auto-retrying via live HTTPS video_url: {fallback_url}"
                            )
                            result = publisher.publish_reel(
                                video_public_url=fallback_url,
                                caption=caption,
                                share_to_feed=True,
                                auto_share_to_story=auto_story,
                                dry_run=dry_run,
                                on_progress=on_account_progress,
                            )
                    except Exception as fb_exc:
                        logger.warning(f"HTTPS video_url fallback skipped: {fb_exc}")
        else:
            public_url = f"{pub_base}/output/{rendered_filename}"
            result = publisher.publish_reel(
                video_public_url=public_url,
                caption=caption,
                share_to_feed=True,
                auto_share_to_story=auto_story,
                dry_run=dry_run,
                on_progress=on_account_progress
            )
        
        extra = extra_telemetry or {}
        if result.get("success"):
            media_id = result.get("media_id") or result.get("simulated_media_id")
            post_url = result.get("permalink") or f"https://www.instagram.com/reel/{media_id}/"
            update_broadcast_log(log_id, {
                "status": "PUBLISHED",
                "instagram_media_id": media_id,
                "instagram_post_url": post_url,
                "published_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            })
            res_dict = {
                "account_id": account["id"],
                "handle": account["handle"],
                "success": True,
                "post_url": post_url,
                "story_result": result.get("story_result"),
                "media_hash": extra.get("media_hash", ""),
                "scheduled_offset": extra.get("scheduled_offset", "+0m 00s"),
                "caption_snippet": (caption[:90] + "...") if len(caption) > 90 else caption
            }
            return res_dict
        else:
            err = result.get("error", "Failed")
            update_broadcast_log(log_id, {
                "status": "FAILED",
                "error_message": err
            })
            return {"account_id": account["id"], "handle": account["handle"], "success": False, "error": err}

    def prepare_broadcast(
        self,
        reel_id: str,
        account_ids: Optional[List[str]] = None,
        fanout_mode: str = "balanced"
    ) -> Dict[str, Any]:
        """
        PRE-RENDER phase (runs ~30 min before a peak slot):
        renders every per-account anti-shadowban variant, mutates captions, computes the staggered
        offsets and records READY broadcast logs. Returns a JSON-serialisable task list that
        execute_broadcast() can publish later.
        """
        reel = get_reel(reel_id)
        if not reel:
            return {"success": False, "error": f"Reel {reel_id} not found.", "tasks": []}

        all_active = get_all_accounts(active_only=True)
        target_accounts = [a for a in all_active if a["id"] in account_ids] if account_ids else all_active
        if not target_accounts:
            return {"success": False, "error": "No active accounts selected for broadcast.", "tasks": []}

        master_rendered = reel.get("rendered_video_path")
        is_pre_rendered = bool(master_rendered and Path(master_rendered).exists())

        # Pre-synthesize multi-account distinct angles and hooks for dance/entertainment
        is_dance_niche = any(
            (a.get("niche_id") or a.get("niche", "")) in ("girls_dance", "girls", "girls_party")
            for a in target_accounts
        )
        resolved_fanout_mode = fanout_mode
        if resolved_fanout_mode == "balanced" and is_dance_niche:
            resolved_fanout_mode = "parallel_stealth"
        staggered_schedule = AntiShadowbanEngine.get_staggered_schedule(len(target_accounts), mode=resolved_fanout_mode)
        dance_packages = []
        if is_dance_niche:
            try:
                from processors.ai_enricher import AIEnricher
                enricher = AIEnricher()
                dance_packages = enricher.generate_multi_account_dance_package(
                    count=len(target_accounts),
                    title=reel.get("hook_text", "") or reel.get("caption", ""),
                    description=reel.get("caption", ""),
                    creator_credit=reel.get("source_author") or reel.get("creator_credit")
                )
            except Exception as e:
                logger.warning(f"Failed to generate multi-account dance packages: {e}")

        tasks: List[Dict[str, Any]] = []
        shared_logo_render_cache: Dict[str, str] = {}
        for idx, account in enumerate(target_accounts):
            raw_input = reel.get("raw_video_path") or (master_rendered if is_pre_rendered else None)

            per_account_hook = (
                dance_packages[idx]["hook_text"]
                if (dance_packages and idx < len(dance_packages))
                else reel.get("hook_text", "")
            )

            acc_niche_key = account.get("niche_id") or account.get("niche", "")
            acc_tpl = get_template_for_niche(acc_niche_key)
            is_logo_only = getattr(acc_tpl, "render_profile", "") == "logo_only"
            shared_logo_key = (
                f"{acc_niche_key}:{account.get('logo_path') or 'niche_default'}"
                if is_logo_only else None
            )

            # For logo_only niches (Parties / Culture / Concerts), reuse the single rendered logo-watermarked
            # MP4 across attached pages that share the same logo — 5x faster & 512MB Render RAM safe!
            if shared_logo_key and shared_logo_key in shared_logo_render_cache and Path(shared_logo_render_cache[shared_logo_key]).exists():
                rendered_path = shared_logo_render_cache[shared_logo_key]
            elif raw_input and Path(raw_input).exists():
                rendered_path = self.generate_account_customized_reel(
                    raw_video_path=raw_input,
                    hook_text=per_account_hook,
                    account=account,
                    task_id=f"{reel_id}_{account['id']}",
                    account_index=idx,
                    highlight_word=reel.get("highlight_word")
                )
                if shared_logo_key and rendered_path and Path(rendered_path).exists():
                    shared_logo_render_cache[shared_logo_key] = rendered_path
            else:
                rendered_path = master_rendered or f"output/{reel_id}_{account['id']}.mp4"

            if not rendered_path:
                logger.error(f"Failed to resolve video for {account['handle']}")
                continue

            rendered_filename = Path(rendered_path).name

            # Unique per-account caption with @{destination_account} CTA & niche hashtags
            if dance_packages and idx < len(dance_packages):
                caption = dance_packages[idx]["full_caption"]
            elif is_logo_only:
                from processors.niche_plugin_base import get_niche_plugin
                _plug = get_niche_plugin(acc_niche_key)
                if _plug is not None:
                    caption = _plug.build_caption(
                        raw_caption=reel.get("caption") or reel.get("original_title") or "",
                        source_username=reel.get("source_author") or reel.get("creator_credit") or "",
                        account=account,
                        template=acc_tpl,
                    )
                else:
                    caption = AntiShadowbanEngine.mutate_caption(
                        base_caption=reel["caption"] or reel["hook_text"],
                        hook_headline=reel.get("hook_text", ""),
                        account_handle=account["handle"],
                        niche=account.get("niche", "clubbing"),
                        account_index=idx,
                    )
            else:
                caption = AntiShadowbanEngine.mutate_caption(
                    base_caption=reel["caption"] or reel["hook_text"],
                    hook_headline=reel.get("hook_text", ""),
                    account_handle=account["handle"],
                    niche=account.get("niche", "information"),
                    account_index=idx
                )

            file_hash = AntiShadowbanEngine.compute_file_sha256(rendered_path) if Path(rendered_path).exists() else f"sha256_{account['id'][:6]}_{idx}"
            sched = staggered_schedule[idx] if idx < len(staggered_schedule) else {"offset_seconds": 0, "offset_display": "+0m 00s", "scheduled_iso": "immediate"}

            log_id = record_broadcast_log({
                "reel_id": reel_id,
                "account_id": account["id"],
                "rendered_video_path": rendered_path,
                "rendered_filename": rendered_filename,
                "status": "READY",
                "instagram_media_id": None,
                "instagram_post_url": None,
                "error_message": None,
                "published_at": None
            })

            auto_story = bool(account.get("auto_share_to_story", False))
            tasks.append({
                "log_id": log_id,
                "account": account,
                "filename": rendered_filename,
                "caption": caption,
                "offset_seconds": int(sched.get("offset_seconds", 0)),
                "auto_share_to_story": auto_story,
                "telemetry": {
                    "media_hash": file_hash[:16],
                    "scheduled_offset": sched["offset_display"],
                    "scheduled_iso": sched["scheduled_iso"],
                    "auto_share_to_story": auto_story
                }
            })

        return {"success": True, "reel_id": reel_id, "total_accounts": len(target_accounts), "tasks": tasks}

    def execute_broadcast(
        self,
        reel_id: str,
        tasks: List[Dict[str, Any]],
        dry_run: bool = True,
        max_workers: int = 10,
        respect_stagger: bool = False,
        enforce_guards: bool = False,
        sleep_fn=None
    ) -> Dict[str, Any]:
        """
        PUBLISH phase.
        - respect_stagger=True : account N is published at T0 + offset_seconds (real 30-45s Balanced gaps)
        - enforce_guards=True  : skips accounts at their daily cap / posted < 2.5h ago
        """
        import time as _time
        from storage.scheduler_db import account_guard
        sleep_fn = sleep_fn or _time.sleep

        insert_or_update_reel({"id": reel_id, "status": "BROADCASTING"})
        results: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []

        runnable = []
        for t in tasks:
            if enforce_guards:
                reason = account_guard(t["account"]["id"])
                if reason:
                    update_broadcast_log(t["log_id"], {"status": "SKIPPED", "error_message": f"Guard: {reason}"})
                    skipped.append({"account_id": t["account"]["id"], "handle": t["account"]["handle"], "reason": reason})
                    continue
            runnable.append(t)

        runnable.sort(key=lambda t: t.get("offset_seconds", 0))
        t0 = _time.monotonic()
        with ThreadPoolExecutor(max_workers=min(max_workers, len(runnable) or 1)) as executor:
            futures = {}
            for t in runnable:
                if respect_stagger:
                    wait = t.get("offset_seconds", 0) - (_time.monotonic() - t0)
                    if wait > 0:
                        sleep_fn(wait)
                fut = executor.submit(
                    self.publish_single_account,
                    t["log_id"], t["account"], t["filename"], t["caption"], dry_run, t.get("telemetry"),
                    auto_share_to_story=bool(t.get("auto_share_to_story", False))
                )
                futures[fut] = t["account"]["handle"]

            for future in as_completed(futures):
                handle = futures[future]
                try:
                    res = future.result()
                    results.append(res)
                    logger.info(f"[{handle}] Broadcast complete: {res.get('success')}")
                except Exception as exc:
                    logger.error(f"[{handle}] Exception during broadcast: {exc}")
                    results.append({"handle": handle, "success": False, "error": str(exc)})

        insert_or_update_reel({"id": reel_id, "status": "BROADCASTED"})
        success_count = sum(1 for r in results if r.get("success"))
        total = len(tasks)
        return {
            "success": True,
            "total_accounts": total,
            "successful_publishes": success_count,
            "successful_posts_count": success_count,
            "skipped_accounts": skipped,
            "success_rate": f"{int((success_count / max(1, total)) * 100)}%",
            "dry_run": dry_run,
            "details": results
        }

    def broadcast_to_all_accounts(
        self,
        reel_id: str,
        account_ids: Optional[List[str]] = None,
        dry_run: bool = True,
        max_workers: int = 10,
        cta_template: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        The Master Octopus Action (immediate mode, used by manual / Telegram broadcasts):
        renders customised videos and broadcasts across all connected accounts.
        Peak-slot publishing uses prepare_broadcast() + execute_broadcast() instead.
        """
        prepared = self.prepare_broadcast(reel_id, account_ids=account_ids)
        if not prepared.get("success"):
            return {"success": False, "error": prepared.get("error")}
        logger.info(f"🐙 Octopus Agent deploying {reel_id} across {prepared['total_accounts']} accounts...")
        result = self.execute_broadcast(reel_id, prepared["tasks"], dry_run=dry_run, max_workers=max_workers)
        result["total_accounts"] = prepared["total_accounts"]
        return result

    def broadcast_source_reel_to_niche_pages(
        self,
        source_handle: Optional[str] = None,
        niche_id: str = "information",
        dry_run: bool = True,
        source_id: Optional[int] = None,
        source_mode: str = "all_sources",
        direct_url: Optional[str] = None,
        custom_headline: Optional[str] = None,
        cta_template: Optional[str] = None,
        ai_caption_mode: str = "smart_adapt",
        hook_style: str = "curiosity",
        highlight_word: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        The 1-to-All Niche Automation Engine:
        1. Harvests from all monitored sources in niche (multi-source cycle), specific handle, or direct URL
        2. Downloads 1080p MP4
        3. Enriches / adapts caption retaining original context + auto AI hooks + hashtags
        4. Composites customized 9:16 layout for all 10-20+ destination pages in this niche
        5. Simultaneously publishes to all destination pages with dynamic per-account @{destination_account} CTA
        """
        cluster = get_niche_cluster(niche_id)
        niche = cluster.get("niche") or {}
        niche_name = niche.get("name", niche_id.capitalize())
        accounts = cluster.get("accounts", [])
        sources = cluster.get("sources", [])
        auto_cfg = cluster.get("automation_config") or {}
        
        if not accounts:
            return {
                "success": False,
                "error": f"No destination accounts connected to niche '{niche_name}'. Please add accounts first."
            }

        effective_cta = cta_template or auto_cfg.get("cta_template") or niche.get("cta_text") or f"Follow @{{destination_account}} for more daily {niche_name} breakdowns!"

        # 1. Determine target source / URL
        is_direct = bool(direct_url and direct_url.strip())
        clean_handle = ""
        task_id = f"niche_{niche_id}_{str(uuid.uuid4())[:6]}"

        dl = None
        reel_meta = {}

        if is_direct:
            clean_url = direct_url.strip()
            logger.info(f"🐙 Processing direct URL ingest for [{niche_name}]: {clean_url}")
            # Try to extract shortcode or creator handle if present in URL
            clean_handle = "source"
            if "/reel/" in clean_url or "/p/" in clean_url:
                parts = clean_url.split("/reel/") if "/reel/" in clean_url else clean_url.split("/p/")
                if len(parts) > 1:
                    clean_handle = parts[1].strip("/").split("/")[0].split("?")[0]
            
            # Prefer 3-tier downloader (Tier-1 Zero-Cost Apify CDN Cache -> yt-dlp -> Apify Single)
            dl = ContentHarvester().download_media_3tier(clean_url, custom_id=task_id)
            if not dl or not dl.get("filepath"):
                try:
                    dl = InstagramHarvester().download_reel(clean_url, task_id)
                except Exception:
                    dl = None
            
            if dl and (dl.get("creator") or dl.get("author")):
                clean_handle = (dl.get("creator") or dl.get("author") or clean_handle).lstrip("@")
            reel_meta = {"permalink": clean_url, "id": task_id, "shortcode": clean_handle}
        else:
            from scrapers.apify_harvester import ApifyBatchedHarvester
            apify = ApifyBatchedHarvester()
            target_handles: List[str] = []
            if not source_handle or source_mode == "all_sources":
                seen_h = set()
                for s in sources:
                    if s.get("source_type", "instagram_handle") == "instagram_handle" and s.get("is_active", 1):
                        h = (s.get("source_value") or "").strip().lstrip("@").lower()
                        if h and h not in seen_h:
                            seen_h.add(h)
                            target_handles.append(h)
                if not target_handles and source_handle:
                    target_handles = [source_handle.strip().lstrip("@").lower()]
            else:
                target_handles = [source_handle.strip().lstrip("@").lower()]

            clean_handle = target_handles[0] if target_handles else ""
            logger.info(
                f"🐙 Starting multi-source ingest: {len(target_handles)} handle(s) (mode: {source_mode}, "
                f"apify={'ON' if apify.is_configured else 'OFF'}) ➔ {len(accounts)} pages in [{niche_name}]"
            )

            if target_handles and apify.is_configured:
                scan = apify.scan_handles_batched(target_handles)
                items = scan.get("items") or []
                picked = None
                for it in items:
                    url = it.get("url") or ""
                    if url and not is_source_already_scraped(url) and it.get("post_type") == "Video":
                        picked = it
                        break
                if not picked:
                    for it in items:
                        url = it.get("url") or ""
                        if url and not is_source_already_scraped(url):
                            picked = it
                            break
                if not picked and items:
                    picked = items[0]

                if picked and picked.get("url"):
                    clean_handle = (picked.get("ownerUsername") or clean_handle).strip().lstrip("@")
                    reel_meta = {
                        "permalink": picked["url"],
                        "id": picked.get("shortCode") or task_id,
                        "shortcode": picked.get("shortCode") or task_id,
                        "caption": picked.get("caption", ""),
                    }
                    dl = ContentHarvester().download_media_3tier(
                        reel_meta["permalink"], custom_id=task_id, apify_harvester=apify
                    )
                else:
                    return {
                        "success": False,
                        "error": f"Apify scan returned no fresh posts for {len(target_handles)} source(s) in [{niche_name}] ({scan.get('error') or scan.get('status')}).",
                    }
            else:
                if not clean_handle:
                    return {
                        "success": False,
                        "error": f"No active Instagram source handles configured for niche '{niche_name}'.",
                    }
                harvester = InstagramHarvester()
                reel_meta = harvester.get_latest_reel_from_handle(clean_handle)
                if not reel_meta or not reel_meta.get("permalink"):
                    return {
                        "success": False,
                        "error": f"Could not discover a fresh post from @{clean_handle}. Configure your Global APIFY_TOKEN in Settings for reliable batched scraping.",
                    }
                dl = ContentHarvester().download_media_3tier(reel_meta["permalink"], custom_id=task_id)
                if not dl or not dl.get("filepath"):
                    dl = harvester.download_reel(reel_meta["permalink"], task_id)

        if not dl or not dl.get("filepath") or not Path(dl.get("filepath", "")).exists():
            return {
                "success": False,
                "error": f"Failed to download video stream from source."
            }

        # 2. AI Caption Tracking & Adaptation
        enricher = AIEnricher()
        mock_profile = ChannelProfile(
            handle=accounts[0]["handle"],
            display_name=accounts[0]["display_name"],
            niche=niche_name,
            logo_filename="logo.png",
            subreddits=[],
            default_hashtags=auto_cfg.get("custom_hashtags", niche.get("default_hashtags", "")).split(),
            cta_link="bit.ly/free-newsletter"
        )

        original_caption = dl.get("description", "") or dl.get("title", "")
        enriched = enricher.generate_hook_and_caption(
            title=dl.get("title", ""),
            description=original_caption,
            channel=mock_profile,
            formula=hook_style or auto_cfg.get("hook_style", "curiosity")
        )

        is_raw_passthrough_niche = (
            getattr(get_template_for_niche(niche_id), "render_profile", "") in ("raw_passthrough", "raw_full_bleed")
            or getattr(get_template_for_niche(niche_id), "id", "") == "girls_raw"
        )
        final_hook = "" if is_raw_passthrough_niche else (
            custom_headline.strip() if custom_headline and custom_headline.strip() else enriched["hook_text"]
        )

        # Base caption without account-specific CTA (CTA is interpolated per-account in broadcast_to_all_accounts)
        if is_raw_passthrough_niche:
            # For Girls' Dance: keep scraped original post caption cleanly; NEVER write text onto the video
            base_caption = (
                f"{original_caption}\n\nCredit: @{clean_handle}"
                if original_caption
                else f"Credit: @{clean_handle}"
            )
        elif ai_caption_mode == "exact_cta" and original_caption:
            base_caption = f"{original_caption}\n\nCredit: @{clean_handle}"
        else:
            base_caption = f"{enriched['full_caption']}\n\nCredit: @{clean_handle}"

        # 3. Store Master Reel
        insert_or_update_reel({
            "id": task_id,
            "source_url": reel_meta.get("permalink", ""),
            "original_title": dl.get("title"),
            "hook_text": final_hook,
            "highlight_word": highlight_word or enriched.get("highlight_word"),
            "caption": base_caption,
            "raw_video_path": dl["filepath"],
            "status": "READY_FOR_FANOUT"
        })

        # 4. Broadcast to ALL accounts in this Niche Cluster with dynamic per-account CTA
        account_ids = [a["id"] for a in accounts]
        broadcast_res = self.broadcast_to_all_accounts(
            reel_id=task_id,
            account_ids=account_ids,
            dry_run=dry_run,
            cta_template=effective_cta
        )

        # 5. Update last scraped post ID if source_id provided
        if source_id and reel_meta.get("id"):
            update_source_last_scraped(source_id, reel_meta.get("id") or reel_meta.get("shortcode", ""))

        # 6. Automated Telegram completion notification
        try:
            from bot.octopus_telegram_bot import OctopusTelegramBot
            from zoneinfo import ZoneInfo
            from datetime import datetime
            tg = OctopusTelegramBot()
            now_ist = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d %H:%M:%S IST")
            tg.send_broadcast_completion_summary(
                niche_id=niche_id,
                niche_name=niche_name,
                slot_time="On-Demand Pipeline",
                accounts_posted=broadcast_res.get("successful_publishes", len(accounts)),
                accounts_total=broadcast_res.get("total_accounts", len(accounts)),
                accounts_skipped=len(broadcast_res.get("skipped_accounts", [])),
                source_handle=clean_handle,
                hook_text=final_hook,
                completed_at_ist=now_ist,
                dry_run=dry_run
            )
        except Exception as tg_err:
            logger.warning(f"Telegram completion notification error: {tg_err}")

        broadcast_res["task_id"] = task_id
        broadcast_res["niche_id"] = niche_id
        broadcast_res["source_handle"] = clean_handle
        broadcast_res["hook_text"] = final_hook
        broadcast_res["source_mode"] = source_mode
        broadcast_res["cta_template"] = effective_cta
        return broadcast_res

    def fanout_omni_tech_pod(
        self,
        task_id: Optional[str] = None,
        niche_id: str = "ai_tech",
        slide_paths: Optional[List[str]] = None,
        raw_video_path: Optional[str] = None,
        hook_text: str = "",
        base_caption: str = "",
        dry_run: bool = True,
        enforce_ist_gate: bool = True,
        publish_companion_story: bool = True,
        export_pdf_carousel: bool = True,
        account_ids: Optional[List[str]] = None,
        inter_page_stagger_s: int = 20,
        notify_telegram: bool = True,
    ) -> Dict[str, Any]:
        """Public alias invoked by Telegram bot & API routes for Tech & AI Omni pod publishing."""
        res = self.execute_tech_pod_omni_publish(
            niche_id=niche_id,
            raw_video_path=raw_video_path,
            slide_paths=slide_paths,
            hook_text=hook_text,
            base_caption=base_caption,
            account_ids=account_ids,
            dry_run=dry_run,
            enforce_ist_gate=enforce_ist_gate,
            export_pdf_carousel=export_pdf_carousel,
            publish_companion_story=publish_companion_story,
            inter_page_stagger_s=inter_page_stagger_s,
            notify_telegram=notify_telegram,
        )
        if task_id and isinstance(res, dict) and not res.get("task_id"):
            res["task_id"] = task_id
        return res

    def execute_tech_pod_omni_publish(
        self,
        niche_id: str = "ai_tech",
        raw_video_path: Optional[str] = None,
        slide_paths: Optional[List[str]] = None,
        hook_text: str = "",
        base_caption: str = "",
        account_ids: Optional[List[str]] = None,
        dry_run: bool = True,
        enforce_ist_gate: bool = True,
        export_pdf_carousel: bool = True,
        publish_companion_story: bool = True,
        inter_page_stagger_s: int = 20,
        notify_telegram: bool = True,
    ) -> Dict[str, Any]:
        """
        Omni Flagship Blueprint End-to-End Tech Niche Pod Output Pipeline:
        For EACH destination account in the Tech Niche Pod (ai_tech):
          1. Enforces IST Peak Windows, Night Blackout (21:30-08:30 IST), 3h spacing & 4/day quota
          2. Hardcodes Informative Cult template (Electric Lime #CCFF00 on matte black #000000)
          3. Renders unique per-account branded Reel + 5-Rule Swapped Carousel & Swipeable PDF
             + Concurrent 1080x1920 Companion Story using THAT account's own uppercase
             middle_brand_name, @handle, and logo/monogram (zero brand leaks!)
          4. Generates Anti-Spam caption (<= 5 hashtags, sanitized handles, rotated follow line)
          5. Publishes Feed (Reel &/or Batch-4 Carousel) + Companion Story concurrently via
             Meta Graph API v21.0 and sends an audible Telegram summary.
        """
        from renderers.carousel_brand_swapper import CarouselBrandSwapper
        from scheduler.peak_scheduler import check_ist_pre_scan_gate

        cluster = get_niche_cluster(niche_id, allow_placeholders=dry_run)
        accounts = cluster.get("accounts", [])
        if account_ids:
            id_set = set(account_ids)
            accounts = [a for a in accounts if a["id"] in id_set]
        if not accounts:
            return {"success": False, "error": f"No eligible destination accounts in {niche_id}.", "results": []}

        template = get_template_for_niche("ai_tech")
        swapper = CarouselBrandSwapper()
        task_id = f"omni_{niche_id}_{uuid.uuid4().hex[:6]}"

        insert_or_update_reel({
            "id": task_id,
            "source_url": raw_video_path or (slide_paths[0] if slide_paths else "omni_tech_pod"),
            "original_title": hook_text or "Omni Tech Pod Dispatch",
            "hook_text": hook_text,
            "caption": base_caption,
            "raw_video_path": raw_video_path or "",
            "rendered_video_path": "",
            "rendered_filename": "",
            "status": "BROADCASTING",
        })

        account_results = []
        skipped_accounts = []

        # FIX #3: Per-Page Shortcode Deduplication (`shortcode + page_id`) BEFORE editing/publishing
        from storage.db import filter_unpublished_accounts_for_shortcode, record_published_page_shortcode
        from scrapers.apify_harvester import extract_shortcode_from_url
        dedup_shortcode = extract_shortcode_from_url(raw_video_path or "") or (
            extract_shortcode_from_url(slide_paths[0]) if slide_paths else ""
        )
        if dedup_shortcode:
            dedup = filter_unpublished_accounts_for_shortcode(dedup_shortcode, accounts)
            for dup_acc in dedup["duplicates"]:
                skipped_accounts.append({
                    "account_id": dup_acc["id"],
                    "handle": dup_acc["handle"],
                    "reason": f"duplicate_shortcode:{dedup_shortcode}",
                })
            accounts = dedup["eligible"]

        from processors.niche_plugin_base import get_niche_plugin
        niche_plugin = get_niche_plugin(niche_id)
        public_base = settings.PUBLIC_BASE_URL
        if not dry_run:
            try:
                from publisher.tunnel_service import ensure_tunnel_online
                public_base = ensure_tunnel_online() or public_base
            except Exception as tun_exc:
                logger.debug(f"Tunnel check skipped: {tun_exc}")

        def _process_single_account(idx_acc):
            idx, acc = idx_acc
            # FIX #1: 1-second Pre-Flight Meta Token Check BEFORE IST spacing/editing/uploading!
            publisher = MetaReelsPublisher(ig_user_id=acc.get("ig_user_id"), access_token=acc.get("access_token"))
            if not dry_run:
                pf = publisher.preflight_token_check()
                if not pf.get("valid"):
                    return ("skipped", {
                        "account_id": acc["id"],
                        "handle": acc["handle"],
                        "reason": pf.get("diagnostic") or "meta_token_expired",
                    })

            if enforce_ist_gate:
                gate = check_ist_pre_scan_gate(account=acc, niche_id=niche_id, live_meta_check=not dry_run)
                if not gate.get("eligible"):
                    return ("skipped", {"account_id": acc["id"], "handle": acc["handle"], "reason": gate["reason"]})

            middle_name = (acc.get("middle_brand_name") or acc.get("display_name") or acc["handle"].lstrip("@")).strip().upper()
            channel_profile = ChannelProfile(
                handle=acc["handle"],
                display_name=acc["display_name"],
                niche="ai_tech",
                logo_filename=f"logo_{acc['id']}.png",
                brand_color=template.highlight_color,
                avatar_initials=acc.get("avatar_initials") or "AI",
                middle_brand_name=middle_name,
                logo_path=acc.get("logo_path"),
            )

            # MIDDLE LAYER: Dispatch through pluggable NichePlugin (`TechAINichePlugin` for Tech/AI)
            carousel_out = None
            reel_path = None
            story_path = None
            anti_spam_caption = ""

            if niche_plugin is not None:
                if slide_paths:
                    carousel_out = niche_plugin.process_carousel(
                        slide_paths=slide_paths,
                        account=acc,
                        template=template,
                        context={
                            "task_id": task_id,
                            "raw_caption": base_caption or hook_text,
                            "export_pdf": export_pdf_carousel,
                            "use_remote_vision": False,
                            "max_slides": 20,
                        },
                    )
                    anti_spam_caption = carousel_out.get("caption") or ""
                    if publish_companion_story and carousel_out.get("story_path"):
                        story_path = carousel_out["story_path"]
                if raw_video_path and Path(raw_video_path).exists():
                    reel_res = niche_plugin.process_reel(
                        video_path=raw_video_path,
                        account=acc,
                        template=template,
                        context={
                            "task_id": task_id,
                            "hook_text": hook_text or "Breakthrough in AI Engineering",
                            "raw_caption": base_caption or hook_text,
                            "account_index": idx,
                            "output_filename": f"{task_id}_{acc['id']}.mp4",
                        },
                    )
                    reel_path = reel_res.get("reel_path")
                    if not anti_spam_caption:
                        anti_spam_caption = reel_res.get("caption") or ""
                    if publish_companion_story and not story_path and reel_res.get("story_path"):
                        story_path = reel_res["story_path"]
                if not anti_spam_caption:
                    anti_spam_caption = niche_plugin.build_caption(
                        raw_caption=base_caption or hook_text,
                        source_username="",
                        account=acc,
                        template=template,
                    )
            else:
                anti_spam_caption = AIEnricher.build_anti_spam_caption(
                    body_text=base_caption or hook_text,
                    account_handle=acc["handle"],
                    niche_id="ai_tech",
                    story_key=f"{task_id}_{acc['id']}",
                )
                if slide_paths:
                    carousel_out = swapper.process_carousel_for_account(
                        slide_paths=slide_paths,
                        account=acc,
                        task_id=task_id,
                        template=template,
                        use_remote_vision=False,
                        export_pdf=export_pdf_carousel,
                    )
                if raw_video_path and Path(raw_video_path).exists():
                    reel_path = self.generate_account_customized_reel(
                        raw_video_path=raw_video_path,
                        hook_text=hook_text or "Breakthrough in AI Engineering",
                        account=acc,
                        task_id=task_id,
                        account_index=idx,
                    )
                if publish_companion_story:
                    story_src = None
                    if carousel_out and carousel_out.get("cover_slide_path"):
                        story_src = Path(carousel_out["cover_slide_path"])
                    elif slide_paths and Path(slide_paths[0]).exists():
                        story_src = Path(slide_paths[0])
                    story_dest = settings.OUTPUT_DIR / f"{task_id}_{acc['id']}_story.jpg"
                    story_path = str(self.card_renderer.render_companion_story(story_src, channel_profile, story_dest, template=template))

            # 4. RIGHT LAYER: Staggered Inter-Page Anti-Spam Gap (when publishing to 2+ pages live) + Concurrent Feed & Story Publish
            if not dry_run and len(accounts) > 1 and idx > 0 and inter_page_stagger_s > 0:
                import time as _t_stag
                stagger_delay = (idx * int(inter_page_stagger_s)) + ((idx * 7) % 9)
                logger.info(f"[{acc['handle']}] Anti-spam inter-page publish spacing: waiting {stagger_delay}s (page {idx + 1}/{len(accounts)})...")
                _t_stag.sleep(stagger_delay)

            pub_futures = {}
            with ThreadPoolExecutor(max_workers=3) as ex:
                if reel_path:
                    pub_futures["reel"] = ex.submit(
                        publisher.publish_local_reel,
                        local_video_path=reel_path,
                        caption=anti_spam_caption,
                        share_to_feed=True,
                        auto_share_to_story=False,
                        dry_run=dry_run,
                    )
                if carousel_out and carousel_out.get("slides") and len(carousel_out["slides"]) >= 2:
                    slide_payloads = [
                        {
                            "type": s.get("type", "image"),
                            "filepath": s.get("filepath", ""),
                            "url": f"{public_base.rstrip('/')}/output/{s['filename']}",
                        }
                        for s in carousel_out["slides"]
                    ]
                    from publisher.tunnel_service import heal_tunnel as _heal_tunnel
                    pub_futures["carousel"] = ex.submit(
                        publisher.publish_carousel,
                        slides=slide_payloads,
                        caption=anti_spam_caption,
                        dry_run=dry_run,
                        batch_size=4,
                        max_slides=20,
                        tunnel_heal_callback=_heal_tunnel,
                    )
                elif carousel_out and carousel_out.get("slides") and len(carousel_out["slides"]) == 1:
                    s0 = carousel_out["slides"][0]
                    pub_futures["photo"] = ex.submit(
                        publisher.publish_photo,
                        image_public_url=f"{public_base.rstrip('/')}/output/{s0['filename']}",
                        caption=anti_spam_caption,
                        local_path=s0.get("filepath", ""),
                        dry_run=dry_run,
                    )
                if story_path:
                    story_url = f"{public_base.rstrip('/')}/output/{Path(story_path).name}"
                    pub_futures["story"] = ex.submit(
                        publisher.publish_photo_story,
                        image_public_url=story_url,
                        dry_run=dry_run,
                    )
                pub_results = {k: f.result() for k, f in pub_futures.items()}

            primary_res = pub_results.get("reel") or pub_results.get("carousel") or pub_results.get("photo") or pub_results.get("story") or {"success": False}
            log_id = record_broadcast_log({
                "reel_id": task_id,
                "account_id": acc["id"],
                "rendered_video_path": reel_path or (carousel_out["pdf_carousel_path"] if carousel_out else ""),
                "rendered_filename": Path(reel_path).name if reel_path else (Path(carousel_out["pdf_carousel_path"]).name if carousel_out and carousel_out.get("pdf_carousel_path") else ""),
                "status": "PUBLISHED" if primary_res.get("success") else "FAILED",
                "instagram_media_id": primary_res.get("media_id") or primary_res.get("simulated_media_id"),
                "instagram_post_url": primary_res.get("permalink"),
                "error_message": primary_res.get("error"),
                "published_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if primary_res.get("success") else None,
            })

            if primary_res.get("success") and dedup_shortcode and not dry_run:
                try:
                    record_published_page_shortcode(dedup_shortcode, acc["id"], niche_id=niche_id)
                except Exception as dup_rec_exc:
                    logger.debug(f"Dedup shortcode record skipped: {dup_rec_exc}")

            return ("processed", {
                "account_id": acc["id"],
                "handle": acc["handle"],
                "middle_brand_name": middle_name,
                "log_id": log_id,
                "caption": anti_spam_caption,
                "reel_path": reel_path,
                "story_path": story_path,
                "carousel_slides": [s["filepath"] for s in (carousel_out.get("slides", []) if carousel_out else [])],
                "pdf_carousel_path": carousel_out.get("pdf_carousel_path") if carousel_out else None,
                "publish_results": pub_results,
            })

        if len(accounts) == 1:
            outcomes = [_process_single_account((0, accounts[0]))]
        else:
            with ThreadPoolExecutor(max_workers=min(3, len(accounts))) as acc_pool:
                outcomes = list(acc_pool.map(_process_single_account, enumerate(accounts)))

        for status_kind, payload_obj in outcomes:
            if status_kind == "skipped":
                skipped_accounts.append(payload_obj)
            else:
                account_results.append(payload_obj)

        if notify_telegram:
            try:
                from bot.octopus_telegram_bot import OctopusTelegramBot
                tg = OctopusTelegramBot()
                if tg.is_configured() and account_results:
                    lines = [f"🐙 *OMNI TECH POD DISPATCH COMPLETE* (`{niche_id}` · {'DRY-RUN' if dry_run else 'LIVE'})"]
                    for r in account_results:
                        feed_url = (r["publish_results"].get("reel") or r["publish_results"].get("carousel") or {}).get("permalink", "ready")
                        story_url = (r["publish_results"].get("story") or {}).get("permalink", "ready")
                        lines.append(f"• *{r['middle_brand_name']}* ({r['handle']}) — Feed: {feed_url} | Story: {story_url}")
                    tg.send_text_message("\n".join(lines), disable_notification=False)
            except Exception as tg_exc:
                logger.debug(f"Audible Telegram summary skipped: {tg_exc}")

        succeeded_count = sum(
            1 for r in account_results
            if any((v or {}).get("success") for v in (r.get("publish_results") or {}).values())
        )
        return {
            "success": succeeded_count > 0 or bool(dry_run and account_results),
            "task_id": task_id,
            "niche_id": niche_id,
            "template_id": "informative_cult",
            "accent_color": template.highlight_color,
            "published_accounts": succeeded_count,
            "processed_accounts": len(account_results),
            "skipped_accounts": skipped_accounts,
            "results": account_results,
        }

