"""
Flagship Middle Layer Plugin #1: `TechAINichePlugin` (`informative_cult` — Cult Information Style).

Built strictly against the 3-Layer Roadmap Architecture:
  - Zero hardcoded `@cult_information` leaks: dynamically parameterized per destination account
    (`middle_brand_name`, `@handle`, `logo_path` or `#CCFF00` dynamic monogram, `anti_shadowban.py`)
  - Carousels: runs Anti-Spam Copywriting CONCURRENTLY with 10–20 slide parallel Brand Swapping
    (9-zone logo erasure, Thin-Border Seam Guard, universal Electric Lime `#CCFF00` accent remap,
     video-slide temporal+dark guard, 7x7 `white_card_bleed` QA, strict `1080x1350` `yuvj420p`)
  - Reels: NEVER runs static single-frame `brandSwapVideoSlide` before framed Reels — keeps the
    middle moving video 100% clean & uncorrupted via deterministic auto-crop + `1080x1920` top card
  - Companion Story: generates `1080x1920` gapless Story from the rebranded cover frame ready for
    concurrent Meta Graph API publishing
"""
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2

from config import ChannelProfile, settings
from processors.ai_enricher import AIEnricher
from processors.niche_plugin_base import NichePluginBase, plugin_registry
from renderers.card_renderer import CardRenderer
from renderers.carousel_brand_swapper import CarouselBrandSwapper
from renderers.niche_templates import NicheTemplate, get_template_for_niche
from renderers.video_compositor import VideoCompositor

logger = logging.getLogger("TechAINichePlugin")


def _build_channel_profile(account: Dict[str, Any], template: NicheTemplate) -> ChannelProfile:
    """Resolves a clean, zero-leak ChannelProfile strictly from the destination account."""
    raw_handle = str(account.get("handle") or account.get("username") or "").strip().lstrip("@")
    if not raw_handle:
        raw_handle = f"tech_page_{account.get('id', '1')}"
    middle_brand = str(
        account.get("middle_brand_name")
        or account.get("display_name")
        or raw_handle.replace("_", " ").replace(".", " ")
    ).strip().upper()
    words = [w for w in re.split(r"[^A-Za-z0-9]+", middle_brand) if w]
    initials = (words[0][0] + words[1][0]).upper() if len(words) >= 2 else (words[0][:2].upper() if words else "AI")
    return ChannelProfile(
        handle=raw_handle,
        display_name=middle_brand,
        middle_brand_name=middle_brand,
        niche=str(account.get("niche_id") or account.get("niche") or "ai_tech"),
        brand_color=str(account.get("brand_color") or getattr(template, "highlight_color", "#CCFF00") or "#CCFF00"),
        avatar_initials=str(account.get("avatar_initials") or initials)[:2].upper(),
        logo_path=account.get("logo_path") or None,
    )


def _extract_video_frame_jpg(video_path: Path, out_jpg: Path, frac: float = 0.25) -> Optional[Path]:
    try:
        cap = cv2.VideoCapture(str(video_path))
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, min(max(total - 1, 0), int(total * frac))))
        ok, frame = cap.read()
        if not ok:
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = cap.read()
        cap.release()
        if ok and frame is not None:
            out_jpg.parent.mkdir(parents=True, exist_ok=True)
            cv2.imwrite(str(out_jpg), frame, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
            return out_jpg
    except Exception as exc:
        logger.debug(f"Frame extraction skipped for {video_path}: {exc}")
    return None


class TechAINichePlugin(NichePluginBase):
    """
    Production Middle Layer Plugin for Tech / AI / Deep Knowledge pages (`informative_cult`).
    Electric Lime `#CCFF00` on deep matte black `#000000`, `Roboto-Black` / `Roboto-Bold`.
    """

    plugin_id = "tech_ai_informative_cult"
    supported_niches = (
        "ai_tech",
        "tech",
        "tech_ai",
        "information",
        "informative_cult",
        "cult_information",
    )

    def __init__(self, output_dir: Optional[Path] = None) -> None:
        self.output_dir = output_dir or settings.OUTPUT_DIR
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.swapper = CarouselBrandSwapper(output_dir=self.output_dir)
        self.compositor = VideoCompositor(output_dir=self.output_dir)
        self.card_renderer = CardRenderer()

    def build_caption(
        self,
        raw_caption: str,
        source_username: str,
        account: Dict[str, Any],
        template: NicheTemplate,
    ) -> str:
        """Anti-Spam Tech Copywriter: strips competitor handles, omits bait CTAs, rotates 4 follow lines, max 5 hashtags."""
        channel = _build_channel_profile(account, template)
        niche_id = str(account.get("niche_id") or account.get("niche") or "ai_tech")
        # Strip any explicit source handle mention before passing to AIEnricher
        cleaned = str(raw_caption or "").strip()
        if source_username:
            su = source_username.strip().lstrip("@")
            cleaned = re.sub(rf"(?i)@?{re.escape(su)}\b", "", cleaned).strip()

        # Extract 3-4 fresh story-specific topic tags from capitalized entities/keywords
        topic_tags: List[str] = []
        for word in re.findall(r"\b[A-Z][a-zA-Z0-9]{2,18}\b", cleaned):
            low = word.lower()
            if low not in {"the", "this", "that", "during", "media", "follow", "just", "with", "from", "into"}:
                if word not in topic_tags:
                    topic_tags.append(word)
            if len(topic_tags) >= 4:
                break

        return AIEnricher.build_anti_spam_caption(
            body_text=cleaned,
            account_handle=channel.handle,
            niche_id=niche_id,
            story_key=f"{source_username}:{cleaned[:60]}",
            topic_tags=topic_tags or None,
            source_username=source_username or None,
            include_source_credit=True,
        )

    def process_carousel(
        self,
        slide_paths: List[str],
        account: Dict[str, Any],
        template: NicheTemplate,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Concurrently runs:
          1. 10–20 Slide Carousel Brand-Swapper (Slide 1 first -> Slides 2..N parallel)
          2. Anti-Spam Tech Copywriter
        Then renders the 1080x1920 Companion Story from Slide 1's rebranded cover image.
        """
        t0 = time.perf_counter()
        ctx = context or {}
        tpl = template or get_template_for_niche("ai_tech")
        channel = _build_channel_profile(account, tpl)
        task_id = str(ctx.get("task_id") or f"tech_car_{int(time.time())}")
        raw_caption = str(ctx.get("raw_caption") or ctx.get("caption") or "")
        source_username = str(ctx.get("source_username") or ctx.get("author") or "")
        # Default to fast Vision AI failover (Gemini Flash -> Groq Llama-4 Vision) when keys exist
        # so trailing competitor promo outro slides (e.g. Slide 7 "WE SHARE MAJOR STORIES...") drop automatically!
        if "use_remote_vision" in ctx:
            use_remote_vision = bool(ctx["use_remote_vision"])
        else:
            use_remote_vision = bool(getattr(settings, "GEMINI_API_KEY", "") or getattr(settings, "GROQ_API_KEY", ""))
        export_pdf = bool(ctx.get("export_pdf", True))
        max_slides = int(ctx.get("max_slides", 20))

        # Run visual editing & anti-spam copywriting CONCURRENTLY
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_visual = pool.submit(
                self.swapper.process_carousel_for_account,
                slide_paths=slide_paths,
                account=account,
                task_id=task_id,
                template=tpl,
                slide_captions=ctx.get("slide_captions"),
                use_remote_vision=use_remote_vision,
                export_pdf=export_pdf,
                max_slides=max_slides,
            )
            fut_caption = pool.submit(
                self.build_caption,
                raw_caption=raw_caption,
                source_username=source_username,
                account=account,
                template=tpl,
            )
            car_res = fut_visual.result()
            caption = fut_caption.result()

        # Render 1080x1920 Companion Story from Slide 1's rebranded cover
        story_path: Optional[Path] = None
        cover_candidate = car_res.get("cover_slide_path")
        cover_img_path: Optional[Path] = None
        if cover_candidate and Path(cover_candidate).exists():
            p_cov = Path(cover_candidate)
            if p_cov.suffix.lower() in (".mp4", ".mov", ".m4v", ".webm", ".mkv"):
                cover_img_path = _extract_video_frame_jpg(p_cov, self.output_dir / f"{task_id}_{channel.handle}_cover.jpg")
            else:
                cover_img_path = p_cov

        if cover_img_path and cover_img_path.exists():
            story_out = self.output_dir / f"{task_id}_{channel.handle}_story.jpg"
            try:
                story_path = self.card_renderer.render_companion_story(
                    media_image_path=cover_img_path,
                    channel=channel,
                    output_path=story_out,
                    template=tpl,
                )
            except Exception as exc:
                logger.warning(f"Companion Story render skipped: {exc}")

        elapsed = round(time.perf_counter() - t0, 2)
        first_comment = AIEnricher.generate_first_comment_prompt(
            headline=str(ctx.get("hook_text") or raw_caption[:90]),
            caption=caption,
            niche_id=str(account.get("niche_id") or "ai_tech"),
            account_handle=channel.handle,
        )
        return {
            **car_res,
            "plugin_id": self.plugin_id,
            "caption": caption,
            "first_comment": first_comment,
            "story_path": str(story_path) if story_path and Path(story_path).exists() else None,
            "edit_elapsed_s": elapsed,
        }

    def process_reel(
        self,
        video_path: str,
        account: Dict[str, Any],
        template: NicheTemplate,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Clean Untouched Middle Video 9:16 Tech Reel + Concurrent Companion Story:
        NEVER runs static single-frame `brandSwapVideoSlide` before `VideoCompositor.build_reel`.
        Runs Anti-Spam Tech Copywriter concurrently with 9:16 FFmpeg compositing.
        """
        t0 = time.perf_counter()
        ctx = context or {}
        tpl = template or get_template_for_niche("ai_tech")
        channel = _build_channel_profile(account, tpl)
        task_id = str(ctx.get("task_id") or f"tech_reel_{int(time.time())}")
        raw_caption = str(ctx.get("raw_caption") or ctx.get("caption") or "")
        source_username = str(ctx.get("source_username") or ctx.get("author") or "")
        raw_hook = str(ctx.get("hook_text") or "").strip()
        if not raw_hook:
            first_line = raw_caption.splitlines()[0].strip() if raw_caption else "Breaking breakthrough in AI and robotics."
            raw_hook = first_line[:110]
        hook_text = AIEnricher.sanitize_ocr_headline(raw_hook) or raw_hook
        highlight_word = ctx.get("highlight_word")
        account_index = int(ctx.get("account_index", 0))
        output_filename = str(ctx.get("output_filename") or f"{task_id}_{channel.handle}_reel.mp4")

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_reel = pool.submit(
                self.compositor.build_reel,
                raw_video_path=str(video_path),
                hook_text=hook_text,
                channel=channel,
                output_filename=output_filename,
                credit_handle=source_username or None,
                highlight_word=highlight_word,
                account_index=account_index,
                apply_anti_shadowban=True,
                template=tpl,
                auto_crop_header=True,
            )
            fut_caption = pool.submit(
                self.build_caption,
                raw_caption=raw_caption,
                source_username=source_username,
                account=account,
                template=tpl,
            )
            reel_out = fut_reel.result()
            caption = fut_caption.result()

        # Render 1080x1920 Companion Story from the clean rendered Reel frame
        story_path: Optional[Path] = None
        if reel_out and Path(reel_out).exists():
            frame_jpg = _extract_video_frame_jpg(
                Path(reel_out),
                self.output_dir / f"{task_id}_{channel.handle}_reel_frame.jpg",
                frac=0.30,
            )
            if frame_jpg and frame_jpg.exists():
                story_out = self.output_dir / f"{task_id}_{channel.handle}_story.jpg"
                try:
                    story_path = self.card_renderer.render_companion_story(
                        media_image_path=frame_jpg,
                        channel=channel,
                        output_path=story_out,
                        template=tpl,
                    )
                except Exception as exc:
                    logger.warning(f"Reel Companion Story render skipped: {exc}")

        elapsed = round(time.perf_counter() - t0, 2)
        first_comment = AIEnricher.generate_first_comment_prompt(
            headline=hook_text,
            caption=caption,
            niche_id=str(account.get("niche_id") or "ai_tech"),
            account_handle=channel.handle,
        )
        return {
            "success": bool(reel_out and Path(reel_out).exists()),
            "plugin_id": self.plugin_id,
            "handle": channel.handle,
            "middle_brand_name": channel.middle_brand_name,
            "reel_path": str(reel_out) if reel_out else None,
            "story_path": str(story_path) if story_path and Path(story_path).exists() else None,
            "hook_text": hook_text,
            "caption": caption,
            "first_comment": first_comment,
            "edit_elapsed_s": elapsed,
        }


# Register TechAINichePlugin as the flagship Middle Layer plugin
tech_ai_plugin = plugin_registry.register(TechAINichePlugin())
