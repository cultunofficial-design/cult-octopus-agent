"""
Party, Culture & Concerts Niche Plugin (`party_culture_logo`).

Implements the Middle Layer (`NichePluginBase`) for Parties (`clubbing`), Culture (`culture`),
and Concerts & Music (`concerts`):
  - Full-screen 1080x1920 9:16 video kept 100% clean (zero intrusive text cards/headlines)
  - Places our configured Cult / niche logo (or per-account custom logo) cleanly at the exact
    user-chosen position (`top_left`, `top_center`, `top_right`, `bottom_left`, `bottom_center`,
    `bottom_right`), size (`small`, `medium`, `large`), and opacity (`0.35..1.0`)
  - Auto-hydrates uploaded niche logo PNGs from Neon Postgres (`system_settings`) so Render
    ephemeral restarts never lose the brand logo
  - Generates unique per-account anti-spam captions (`@{destination_account}` CTA + hashtags)
    so 1 reel can fan out cleanly to all attached Meta Graph API accounts on the right side.
"""
import hashlib
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageFilter

from config import ChannelProfile, settings
from processors.ai_enricher import AIEnricher
from processors.niche_plugin_base import NichePluginBase, plugin_registry
from renderers.card_renderer import CardRenderer
from renderers.niche_templates import NicheTemplate, get_template_for_niche
from renderers.video_compositor import VideoCompositor

logger = logging.getLogger("PartyCulturePlugin")

VALID_LOGO_POSITIONS = (
    "top_left",
    "top_center",
    "top_right",
    "bottom_left",
    "bottom_center",
    "bottom_right",
)


def _resolve_logo_settings(niche_id: str, account: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    """Merges context overrides with saved niche automation_config and hydrates logo PNG from DB if needed."""
    from storage.db import get_niche_cluster, hydrate_niche_logo_path

    cfg: Dict[str, Any] = {}
    try:
        cluster = get_niche_cluster(niche_id, allow_placeholders=False)
        cfg = cluster.get("automation_config") or {}
    except Exception:
        cfg = {}

    pos = str(context.get("logo_position") or cfg.get("logo_position") or "top_right").strip().lower()
    if pos not in VALID_LOGO_POSITIONS:
        pos = "top_right"

    size = str(context.get("logo_size") or cfg.get("logo_size") or "medium").strip().lower()
    if size not in ("small", "medium", "large"):
        size = "medium"

    try:
        opacity = float(context.get("logo_opacity") if context.get("logo_opacity") is not None else cfg.get("logo_opacity", 0.88))
    except Exception:
        opacity = 0.88
    opacity = max(0.35, min(1.0, opacity))

    # Resolution order: explicit context override -> per-account logo_path -> niche-uploaded logo (DB-hydrated) -> Cult default
    logo_override = context.get("logo_path_override") or account.get("logo_path") or None
    if logo_override and not Path(str(logo_override)).exists():
        logo_override = None
    if not logo_override:
        hydrated = hydrate_niche_logo_path(niche_id)
        if hydrated and Path(hydrated).exists():
            logo_override = str(hydrated)
    if not logo_override:
        for cand in (
            settings.ASSETS_DIR / "logos" / f"niche_{niche_id}.png",
            settings.ASSETS_DIR / "logos" / "logo_cult_badge.png",
            settings.ASSETS_DIR / "logo_cult_badge.png",
            settings.ASSETS_DIR / "logo.png",
        ):
            if cand.exists() and cand.is_file():
                logo_override = str(cand)
                break

    return {
        "logo_position": pos,
        "logo_size": size,
        "logo_opacity": opacity,
        "logo_path_override": logo_override,
        "cta_template": str(context.get("cta_template") or cfg.get("cta_template") or "").strip(),
        "custom_hashtags": str(context.get("custom_hashtags") or cfg.get("custom_hashtags") or "").strip(),
    }


def _build_channel_profile(account: Dict[str, Any], tpl: NicheTemplate, logo_override: Optional[str]) -> ChannelProfile:
    raw_handle = str(account.get("handle") or f"@{account.get('id', 'party')}").strip()
    if not raw_handle.startswith("@"):
        raw_handle = f"@{raw_handle}"
    display_name = str(account.get("display_name") or raw_handle.lstrip("@").replace("_", " ").replace(".", " ").title()).strip()
    middle_brand = str(account.get("middle_brand_name") or display_name).strip().upper()
    return ChannelProfile(
        handle=raw_handle,
        display_name=display_name,
        niche=str(account.get("niche_id") or account.get("niche") or tpl.category or "clubbing"),
        logo_filename=f"logo_{account.get('id', 'party')}.png",
        subreddits=[],
        default_hashtags=list(tpl.default_hashtags or ["#party", "#nightlife", "#clubbing", "#partyvibes", "#weekendvibes"]),
        cta_link="",
        brand_color=str(account.get("brand_color") or tpl.highlight_color or "#FF007F"),
        avatar_initials=str(account.get("avatar_initials") or "OC"),
        profile_pic_url=account.get("profile_pic_url"),
        middle_brand_name=middle_brand,
        logo_path=logo_override or account.get("logo_path"),
    )


def _stamp_logo_on_image(
    src_path: Path,
    out_path: Path,
    logo_path: Optional[str],
    logo_position: str = "top_right",
    logo_size: str = "medium",
    logo_opacity: float = 0.88,
) -> Path:
    """Places the configured brand logo onto a photo/carousel slide at the exact safe position."""
    with Image.open(src_path) as im:
        base = im.convert("RGBA")
    w, h = base.size

    if logo_path and Path(logo_path).exists():
        try:
            with Image.open(logo_path) as lim:
                logo_img = lim.convert("RGBA")
            scale_frac = {"small": 0.085, "medium": 0.125, "large": 0.165}.get(logo_size, 0.125)
            max_px = max(56, int(round(min(w, h) * scale_frac)))
            logo_img.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
            lw, lh = logo_img.size
            pad_x = max(28, int(w * 0.045))
            pad_y = max(28, int(h * 0.045))
            coords = {
                "top_left": (pad_x, pad_y),
                "top_center": ((w - lw) // 2, pad_y),
                "top_right": (w - lw - pad_x, pad_y),
                "bottom_left": (pad_x, h - lh - pad_y),
                "bottom_center": ((w - lw) // 2, h - lh - pad_y),
                "bottom_right": (w - lw - pad_x, h - lh - pad_y),
            }
            lx, ly = coords.get(logo_position, (w - lw - pad_x, pad_y))
            _, _, _, orig_a = logo_img.split()
            shadow_a = orig_a.point(lambda p: int(p * 0.42 * logo_opacity)).filter(ImageFilter.GaussianBlur(radius=5))
            shadow = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
            shadow.putalpha(shadow_a)
            base.alpha_composite(shadow, (lx + 2, ly + 3))
            if logo_opacity < 0.99:
                r, g, b, a = logo_img.split()
                a = a.point(lambda p: int(p * logo_opacity))
                logo_img = Image.merge("RGBA", (r, g, b, a))
            base.alpha_composite(logo_img, (lx, ly))
        except Exception as exc:
            logger.warning(f"Logo stamp on photo slide skipped: {exc}")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    base.convert("RGB").save(out_path, format="JPEG", quality=94, progressive=False, subsampling=2)
    return out_path


class PartyCultureNichePlugin(NichePluginBase):
    """
    Middle-Layer Plugin for Parties (`clubbing`), Culture (`culture`), and Concerts & Music (`concerts`).
    Produces clean full-screen 9:16 reels with our logo watermark placed at the exact chosen spot,
    plus unique per-account captions ready for multi-page Meta Graph API publishing.
    """

    plugin_id = "party_culture_logo"
    supported_niches = (
        "clubbing",
        "clubbing_branded",
        "parties",
        "party",
        "nightlife",
        "culture",
        "party_culture",
        "concerts",
        "concert",
        "concert_tag",
        "live_music",
    )

    def __init__(self, output_dir: Optional[Path] = None):
        self.output_dir = Path(output_dir or settings.OUTPUT_DIR)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.compositor = VideoCompositor(output_dir=self.output_dir)
        self.card_renderer = CardRenderer()

    def build_caption(
        self,
        raw_caption: str,
        source_username: str,
        account: Dict[str, Any],
        template: NicheTemplate,
    ) -> str:
        niche_id = str(account.get("niche_id") or getattr(template, "category", "clubbing") or "clubbing")
        cfg = _resolve_logo_settings(niche_id, account, {})
        handle = str(account.get("handle") or f"@{account.get('id', 'party')}").strip()
        if not handle.startswith("@"):
            handle = f"@{handle}"

        cleaned = re.sub(r"#\w+", "", str(raw_caption or "")).strip()
        cleaned = re.sub(r"\s{2,}", " ", cleaned)
        # Never leak internal downloader/system placeholder text into live Instagram captions
        _PLACEHOLDER_PATTERNS = (
            "ingested via",
            "web resolver",
            "cached media stream",
            "direct stream parsed",
            "uploaded via telegram",
            "multi-account synthesis",
        )
        if any(p in cleaned.lower() for p in _PLACEHOLDER_PATTERNS):
            cleaned = ""
        if not cleaned:
            cleaned = (
                "Pure live atmosphere — turn the sound up and feel the energy."
                if niche_id in ("concerts", "concert", "live_music")
                else "Weekend energy hits different when the crowd moves as one."
            )
        if len(cleaned) > 220:
            cleaned = cleaned[:217].rsplit(" ", 1)[0] + "..."

        # Deterministic per-account hook variation so multiple attached pages never share identical captions
        seed = int(hashlib.sha256(f"{handle}|{cleaned[:50]}".encode()).hexdigest()[:8], 16)
        openers = (
            [
                "Unreal live atmosphere right here.",
                "Crowd energy at 100% all night.",
                "If you know, you know — pure live magic.",
                "Moments like this hit different live.",
            ]
            if niche_id in ("concerts", "concert", "live_music")
            else [
                "POV: the night peaked right here.",
                "Pure culture, zero skips — weekend energy.",
                "You had to be there for this vibe.",
                "After-hours energy hitting different tonight.",
            ]
        )
        opener = openers[seed % len(openers)]

        cta_tpl = cfg.get("cta_template") or f"Follow {handle} for daily nightlife & culture drops!"
        cta_line = cta_tpl
        for tok in ("@{destination_account}", "{destination_account}", "@{account_handle}", "{account_handle}", "@{handle}", "{handle}"):
            cta_line = cta_line.replace(tok, handle)

        raw_tags = cfg.get("custom_hashtags") or " ".join(getattr(template, "default_hashtags", []) or [])
        tag_list = [t if t.startswith("#") else f"#{t}" for t in re.split(r"[\s,]+", raw_tags.strip()) if t]
        if not tag_list:
            tag_list = ["#party", "#nightlife", "#clubbing", "#partyvibes", "#culture"]
        # Rotate & cap at 5 crisp hashtags per page
        rot = seed % max(1, len(tag_list))
        tags = (tag_list[rot:] + tag_list[:rot])[:5]

        credit = ""
        src_clean = str(source_username or "").strip().lstrip("@")
        if src_clean and not re.fullmatch(r"[A-Za-z0-9._]{2,30}", src_clean):
            # Ignore display names containing spaces/emojis unless a clean handle is embedded
            m_handle = re.search(r"(?:by\s+|@)([A-Za-z0-9._]{2,30})", src_clean, re.IGNORECASE)
            src_clean = m_handle.group(1) if m_handle else ""
        if src_clean and src_clean.lower() not in (
            "source",
            "custom",
            "direct",
            "cached_source",
            "curated_source",
            "telegram_user",
            "instagram_reel",
            "direct_stream",
        ):
            credit = f"\n\nvia @{src_clean}"

        return f"{opener}\n\n{cleaned}\n\n{cta_line}{credit}\n\n{' '.join(tags)}"

    def process_reel(
        self,
        video_path: str,
        account: Dict[str, Any],
        template: NicheTemplate,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        ctx = context or {}
        niche_id = str(account.get("niche_id") or getattr(template, "category", "clubbing") or "clubbing")
        tpl = template or get_template_for_niche(niche_id)
        # Guarantee clean logo_only profile for Parties / Culture / Concerts
        if getattr(tpl, "render_profile", "") != "logo_only":
            tpl = tpl.model_copy(update={"render_profile": "logo_only", "overlay_layout": "full_bleed"})

        logo_cfg = _resolve_logo_settings(niche_id, account, ctx)
        channel = _build_channel_profile(account, tpl, logo_cfg["logo_path_override"])
        task_id = str(ctx.get("task_id") or f"party_reel_{int(time.time())}")
        raw_caption = str(ctx.get("raw_caption") or ctx.get("caption") or "")
        source_username = str(ctx.get("source_username") or ctx.get("source_handle") or ctx.get("author") or "")
        out_dir = Path(ctx["output_dir"]) if ctx.get("output_dir") else self.output_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        out_name = str(ctx.get("output_filename") or f"{task_id}_{account.get('id', 'page')}.mp4")

        compositor = VideoCompositor(output_dir=out_dir)
        rendered_path = compositor.build_reel(
            raw_video_path=str(video_path),
            hook_text="",
            channel=channel,
            output_filename=out_name,
            credit_handle=source_username or None,
            template=tpl,
            auto_crop_header=False,
            logo_position=logo_cfg["logo_position"],
            logo_size=logo_cfg["logo_size"],
            logo_opacity=logo_cfg["logo_opacity"],
            logo_path_override=logo_cfg["logo_path_override"],
        )

        caption = self.build_caption(raw_caption, source_username, account, tpl)
        first_comment = AIEnricher.generate_first_comment_prompt(
            headline=raw_caption[:90] or "Weekend party energy",
            caption=caption,
            niche_id=niche_id,
            account_handle=channel.handle,
        )
        return {
            "success": bool(rendered_path and Path(rendered_path).exists()),
            "plugin_id": self.plugin_id,
            "reel_path": str(rendered_path) if rendered_path else None,
            "output_path": str(rendered_path) if rendered_path else None,
            "caption": caption,
            "first_comment": first_comment,
            "hook_text": "",
            "logo_position": logo_cfg["logo_position"],
            "logo_size": logo_cfg["logo_size"],
            "logo_opacity": logo_cfg["logo_opacity"],
            "logo_path": logo_cfg["logo_path_override"],
            "edit_elapsed_s": round(time.perf_counter() - t0, 2),
        }

    def process_carousel(
        self,
        slide_paths: List[str],
        account: Dict[str, Any],
        template: NicheTemplate,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        ctx = context or {}
        niche_id = str(account.get("niche_id") or getattr(template, "category", "clubbing") or "clubbing")
        tpl = template or get_template_for_niche(niche_id)
        logo_cfg = _resolve_logo_settings(niche_id, account, ctx)
        channel = _build_channel_profile(account, tpl, logo_cfg["logo_path_override"])
        task_id = str(ctx.get("task_id") or f"party_car_{int(time.time())}")
        raw_caption = str(ctx.get("raw_caption") or ctx.get("caption") or "")
        source_username = str(ctx.get("source_username") or ctx.get("source_handle") or ctx.get("author") or "")
        out_dir = Path(ctx["output_dir"]) if ctx.get("output_dir") else self.output_dir
        out_dir.mkdir(parents=True, exist_ok=True)

        VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
        compositor = VideoCompositor(output_dir=out_dir)
        out_slides: List[Dict[str, Any]] = []
        for idx, sp in enumerate(slide_paths[:20], start=1):
            p = Path(sp)
            if not p.exists():
                continue
            if p.suffix.lower() in VIDEO_EXTS:
                rendered = compositor.build_reel(
                    raw_video_path=str(p),
                    hook_text="",
                    channel=channel,
                    output_filename=f"{task_id}_slide_{idx:02d}.mp4",
                    template=tpl.model_copy(update={"render_profile": "logo_only", "overlay_layout": "full_bleed"}),
                    auto_crop_header=False,
                    logo_position=logo_cfg["logo_position"],
                    logo_size=logo_cfg["logo_size"],
                    logo_opacity=logo_cfg["logo_opacity"],
                    logo_path_override=logo_cfg["logo_path_override"],
                )
                if rendered and Path(rendered).exists():
                    out_slides.append({"slide_number": idx, "type": "video", "filepath": str(rendered)})
            else:
                dest = out_dir / f"{task_id}_slide_{idx:02d}.jpg"
                _stamp_logo_on_image(
                    p,
                    dest,
                    logo_path=logo_cfg["logo_path_override"],
                    logo_position=logo_cfg["logo_position"],
                    logo_size=logo_cfg["logo_size"],
                    logo_opacity=logo_cfg["logo_opacity"],
                )
                out_slides.append({"slide_number": idx, "type": "image", "filepath": str(dest)})

        caption = self.build_caption(raw_caption, source_username, account, tpl)
        first_comment = AIEnricher.generate_first_comment_prompt(
            headline=raw_caption[:90] or "Weekend party energy",
            caption=caption,
            niche_id=niche_id,
            account_handle=channel.handle,
        )
        return {
            "success": bool(out_slides),
            "plugin_id": self.plugin_id,
            "slides": out_slides,
            "slides_count": len(out_slides),
            "caption": caption,
            "first_comment": first_comment,
            "logo_position": logo_cfg["logo_position"],
            "edit_elapsed_s": round(time.perf_counter() - t0, 2),
        }


# Auto-register in global plugin registry upon module import
party_culture_plugin = plugin_registry.register(PartyCultureNichePlugin())
