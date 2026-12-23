"""
5-Rule Niche Carousel & Photo Brand Swapper + Swipeable PDF Carousel Exporter.
Implements Omni Flagship Blueprint Section 5 specifically tuned for the Tech Niche Pod
(Informative Cult: Electric Lime #CCFF00 on matte black #000000) while remaining
cleanly parameterized by destination account & NicheTemplate.

CRITICAL PER-ACCOUNT MIDDLE-NAME & BRANDING RULE:
Every destination account renders ITS OWN unique uppercase `middle_brand_name`
(e.g., CULT INFORMATION, NOVA SIGNAL, TECH PULSE), `@handle`, circular logo or
dynamic `#CCFF00` monogram — ZERO hardcoded brand leaks!
"""
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from config import settings
from processors.slide_vision_architect import (
    SlideVisionArchitect,
    check_white_card_bleed_7x7,
    detect_local_promo_outro_card,
    extract_bright_and_colored_text_mask,
    extract_white_channel_edge_strip,
    is_promo_cta_text,
    ocr_image_optional,
)
from renderers.niche_templates import NicheTemplate, get_template_for_niche

logger = logging.getLogger("CarouselBrandSwapper")

ALL_9_LOGO_ZONES = (
    "top_right_edge_strip",
    "top_left_edge_strip",
    "top_right_corner",
    "top_left_corner",
    "top_center_strip",
    "top_bar",
    "bottom_bar",
    "headline_crown_strip",
    "divider_band",
)

STOP_WORDS_POWER = {
    "the", "and", "for", "that", "with", "this", "from", "your", "have", "will",
    "are", "was", "were", "been", "into", "over", "just", "than", "then", "they",
    "them", "what", "when", "where", "which", "about", "their", "there", "these",
    "those", "could", "would", "should", "after", "before", "while", "how", "why",
}


def select_proportional_power_words(headline: str, min_ratio: float = 0.32, max_ratio: float = 0.36) -> List[str]:
    """
    Mode 1B: Selects 32-36% proportional power words (target 4-5 spread across lines),
    fixing OCR 'Al' -> 'AI' for all-white dark covers.
    """
    import re as _re
    cleaned = _re.sub(r"\bAl\b", "AI", str(headline or ""))
    tokens = [_re.sub(r"[^A-Za-z0-9.$%+-]", "", w) for w in cleaned.split()]
    tokens = [t for t in tokens if len(t) >= 2]
    if not tokens:
        return []
    target_n = max(1, min(len(tokens), round(len(tokens) * ((min_ratio + max_ratio) / 2.0))))
    if len(tokens) >= 10:
        target_n = max(4, min(5, target_n))
    scored = []
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        score = 0.0
        if low in STOP_WORDS_POWER:
            score -= 5.0
        if tok.isupper() or any(ch.isdigit() for ch in tok) or "%" in tok or "$" in tok:
            score += 4.0
        score += min(len(tok), 10) * 0.4
        scored.append((score, idx, tok))
    scored.sort(key=lambda x: (-x[0], x[1]))
    # Spread picks across indices to avoid clumping all highlights on one line
    picked: List[Tuple[int, str]] = []
    for _, idx, tok in scored:
        if len(picked) >= target_n:
            break
        if any(abs(idx - p_idx) == 1 for p_idx, _ in picked) and len(tokens) >= 6:
            continue
        picked.append((idx, tok))
    if len(picked) < target_n:
        for _, idx, tok in scored:
            if len(picked) >= target_n:
                break
            if not any(p_idx == idx for p_idx, _ in picked):
                picked.append((idx, tok))
    picked.sort(key=lambda x: x[0])
    return [tok for _, tok in picked]


def enforce_meta_aspect_ratio_rgb(rgb: np.ndarray) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    Clamps ANY Carousel/Feed image strictly inside Meta Graph API's allowed aspect ratio range:
      - Ultra-tall (ar < 0.80, e.g., Instagram 3:4 1080x1440 / 2048x2729):
        pads left/right matte-black (#000000) and normalizes cleanly to exact 1080x1350 (4:5, ar=0.8000).
      - Ultra-wide (ar > 1.91):
        pads top/bottom matte-black (#000000) and normalizes cleanly to exact 1080x566 (1.91:1, ar=1.9081).
    ZERO text cropping; baseline yuvj420p (4:2:0) JPEG fixes Meta Code 9004 / Subcode 2207052.
    """
    h, w, _ = rgb.shape
    ar = w / max(1.0, float(h))
    padded = False
    out = rgb
    if ar < 0.80:
        # Fit entire tall slide inside 1080x1350 (4:5) with matte-black side bars (zero cropping!)
        scale = min(1080.0 / max(1, w), 1350.0 / max(1, h))
        nw_inner = max(2, int(round(w * scale)))
        nh_inner = max(2, int(round(h * scale)))
        resized = cv2.resize(rgb, (nw_inner, nh_inner), interpolation=cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LANCZOS4)
        canvas = np.zeros((1350, 1080, 3), dtype=np.uint8)
        y_off = (1350 - nh_inner) // 2
        x_off = (1080 - nw_inner) // 2
        canvas[y_off : y_off + nh_inner, x_off : x_off + nw_inner] = resized
        out = canvas
        padded = True
    elif ar > 1.91:
        # Fit entire wide slide inside 1080x566 (1.91:1) with matte-black top/bottom bars (zero cropping!)
        scale = min(1080.0 / max(1, w), 566.0 / max(1, h))
        nw_inner = max(2, int(round(w * scale)))
        nh_inner = max(2, int(round(h * scale)))
        resized = cv2.resize(rgb, (nw_inner, nh_inner), interpolation=cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LANCZOS4)
        canvas = np.zeros((566, 1080, 3), dtype=np.uint8)
        y_off = (566 - nh_inner) // 2
        x_off = (1080 - nw_inner) // 2
        canvas[y_off : y_off + nh_inner, x_off : x_off + nw_inner] = resized
        out = canvas
        padded = True

    nh, nw, _ = out.shape
    return out, {
        "orig_size": f"{w}x{h}",
        "final_size": f"{nw}x{nh}",
        "orig_ar": round(ar, 4),
        "final_ar": round(nw / max(1.0, float(nh)), 4),
        "padded": padded,
        "pix_fmt": "yuvj420p",
    }


def check_video_region_static_and_dark(
    frames_rgb: List[np.ndarray],
    box: Tuple[int, int, int, int],
    box_kind: str = "bottom_card",
) -> Dict[str, Any]:
    """
    PART A.4 Mixed-Carousel Video Slide Safety Guard:
      - NEVER run dark_card_full_slide_theme on video slides.
      - Allows a static recolored headline strip/box overlay ONLY when the region is BOTH:
        1. Temporally static across video frames (mean abs diff <= 6.0)
        2. Inside a genuine solid dark editorial card:
           - dark_pixel_ratio >= 0.22 for tight word boxes (`box_kind == "tight_word"`)
           - dark_pixel_ratio >= 0.72 for bottom cards (`box_kind == "bottom_card"`)
      - Never overlays over moving faces or interview footage.
    """
    if not frames_rgb or len(frames_rgb) < 2:
        return {"allowed": False, "reason": "insufficient_frames", "temporal_diff": 999.0, "dark_pixel_ratio": 0.0}
    y0, y1, x0, x1 = box
    crops = []
    for fr in frames_rgb:
        h, w = fr.shape[:2]
        cy0, cy1 = max(0, y0), min(h, y1)
        cx0, cx1 = max(0, x0), min(w, x1)
        if cy1 <= cy0 or cx1 <= cx0:
            return {"allowed": False, "reason": "invalid_box", "temporal_diff": 999.0, "dark_pixel_ratio": 0.0}
        crops.append(fr[cy0:cy1, cx0:cx1])

    diffs = [float(np.abs(crops[i].astype(np.float32) - crops[i - 1].astype(np.float32)).mean()) for i in range(1, len(crops))]
    mean_diff = float(np.mean(diffs))
    is_static = mean_diff <= 6.0

    # Measure dark editorial backdrop ratio on first & middle frames (luma < 48)
    luma_samples = [0.299 * c[:, :, 0] + 0.587 * c[:, :, 1] + 0.114 * c[:, :, 2] for c in crops]
    dark_ratio = float(np.mean([(l < 48.0).mean() for l in luma_samples]))
    min_dark = 0.22 if box_kind == "tight_word" else 0.72
    is_solid_dark = dark_ratio >= min_dark

    return {
        "allowed": bool(is_static and is_solid_dark),
        "is_static": is_static,
        "is_solid_dark": is_solid_dark,
        "temporal_diff": round(mean_diff, 3),
        "dark_pixel_ratio": round(dark_ratio, 4),
        "min_dark_required": min_dark,
        "reason": "ok" if (is_static and is_solid_dark) else ("moving_video_region" if not is_static else "not_solid_dark_card"),
    }


def _hex_to_rgb(hex_color: str, default: Tuple[int, int, int] = (204, 255, 0)) -> Tuple[int, int, int]:
    h = (hex_color or "").strip().lstrip("#")
    if len(h) == 6:
        try:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        except Exception:
            pass
    return default


def _rgb_to_hsv_hue_deg(rgb: Tuple[int, int, int]) -> float:
    arr = np.uint8([[list(rgb)]])
    hsv = cv2.cvtColor(arr, cv2.COLOR_RGB2HSV)[0, 0]
    return float(hsv[0]) * 2.0  # OpenCV hue is 0..179 -> 0..358 deg


def _resolve_account_identity(account: Dict[str, Any]) -> Dict[str, str]:
    handle = str(account.get("handle") or f"@{account.get('id', 'tech.hub')}").strip()
    if not handle.startswith("@"):
        handle = f"@{handle}"
    display_name = str(account.get("display_name") or handle.lstrip("@")).strip()
    middle_brand_name = str(account.get("middle_brand_name") or "").strip().upper()
    if not middle_brand_name:
        middle_brand_name = display_name.replace("@", "").replace("_", " ").replace(".", " ").strip().upper()
    words = [w for w in middle_brand_name.split() if w]
    initials = str(account.get("avatar_initials") or "").strip().upper()
    if not initials or initials == "OC":
        initials = ("".join(w[0] for w in words[:2]) or middle_brand_name[:2] or "AI").upper()
    logo_path = str(account.get("logo_path") or "").strip()
    return {
        "account_id": str(account.get("id") or handle.lstrip("@")),
        "handle": handle,
        "display_name": display_name,
        "middle_brand_name": middle_brand_name,
        "initials": initials[:2],
        "logo_path": logo_path,
    }


class CarouselBrandSwapper:
    """Applies the 5-Rule Carousel Brand Swapper per destination account and exports swipeable PDFs."""

    def __init__(
        self,
        output_dir: Optional[Path] = None,
        vision_architect: Optional[SlideVisionArchitect] = None,
    ):
        self.output_dir = Path(output_dir or settings.OUTPUT_DIR)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.vision = vision_architect or SlideVisionArchitect()

        # Load bold/black typography (Roboto/Arial Black/Segoe UI Bold fallback)
        font_candidates = [
            str(settings.ASSETS_DIR / "fonts" / "Roboto-Black.ttf"),
            "C:/Windows/Fonts/ariblk.ttf",
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ]
        self.font_black_path = next((p for p in font_candidates if os.path.exists(p)), "")
        bold_candidates = [
            str(settings.ASSETS_DIR / "fonts" / "Roboto-Bold.ttf"),
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ]
        self.font_bold_path = next((p for p in bold_candidates if os.path.exists(p)), self.font_black_path)

    def _load_font(self, size: int, black: bool = True) -> ImageFont.FreeTypeFont:
        path = self.font_black_path if black else self.font_bold_path
        if path and os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
        return ImageFont.load_default()

    # ------------------------------------------------------------------ Rule 1: Promo Outro Dropper
    def _is_trailing_promo_slide(
        self,
        slide_path: Path,
        slide_index: int,
        is_last: bool,
        vision_info: Dict[str, Any],
        slide_caption_hint: str = "",
    ) -> bool:
        if slide_index == 0:
            return False  # Never drop Slide 1
        if vision_info.get("is_promo_outro"):
            return True
        if is_promo_cta_text(slide_caption_hint):
            return True
        # Bright + colored text mask OCR check (dark outro cards) AND standard RGB OCR (light/white promo cards)
        try:
            with Image.open(slide_path) as im:
                rgb = np.array(im.convert("RGB"))
            mask = extract_bright_and_colored_text_mask(rgb)
            ocr_txt = ocr_image_optional(mask)
            if is_promo_cta_text(ocr_txt):
                return True
            # Also scan standard grayscale on light/white promotional cards where dark text sits on bright bg
            mean_luma = float((0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]).mean())
            if mean_luma > 135.0:
                ocr_light = ocr_image_optional(rgb)
                if is_promo_cta_text(ocr_light):
                    return True
            # Layer-3 offline CV fallback ONLY on trailing slides of 3+ slide carousels when Vision AI & OCR are offline
            if is_last and slide_index >= 2 and not ocr_txt and vision_info.get("provider") == "local_cv":
                is_card, reason = detect_local_promo_outro_card(rgb)
                if is_card:
                    logger.info(f"Dropped trailing promotional outro slide #{slide_index + 1}: {reason}")
                    return True
        except Exception:
            pass
        return False

    # ------------------------------------------------------------------ Rule 2: 9-Zone Competitor Logo Erasure + Thin-Border Seam Guard
    def _detect_thin_border_seam(self, rgb: np.ndarray, y0: int, y1: int, x0: int, x1: int) -> Optional[Dict[str, Any]]:
        """
        Thin-Border Seam Guard: Detects a sharp horizontal color seam 6..24px below y1
        (or inside 0..6.5% top border strip) so logos on vivid magazine borders are filled
        strictly with the border color (zero smearing into artwork/headlines below).
        """
        h, w, _ = rgb.shape
        x0, x1 = max(0, x0), min(w, x1)
        if x1 <= x0 or y1 <= y0:
            return None
        strip_rows = rgb[max(0, y0) : min(h, y1), x0:x1]
        if strip_rows.size == 0:
            return None
        border_color = np.median(strip_rows.reshape(-1, 3), axis=0)
        # Check rows 6..24px below y1 (and also y1..y1+24) for a sharp color seam
        scan_start = max(y0 + 4, y1)
        scan_end = min(h - 2, y1 + 24)
        for ry in range(scan_start, scan_end):
            above = rgb[max(0, ry - 3) : ry, x0:x1].reshape(-1, 3)
            below = rgb[ry : min(h, ry + 4), x0:x1].reshape(-1, 3)
            if above.size == 0 or below.size == 0:
                continue
            med_above = np.median(above, axis=0)
            med_below = np.median(below, axis=0)
            seam_delta = float(np.linalg.norm(med_above - med_below))
            # Sharp transition between uniform colored border and artwork/card below
            if seam_delta >= 38.0 and (ry - y1) >= 0:
                return {
                    "seam_y": ry,
                    "border_rgb": tuple(int(c) for c in med_above),
                    "seam_delta": round(seam_delta, 1),
                }
        # Also detect thin vivid top-edge border (0..5.2% height) ONLY when the top border is
        # horizontally uniform solid color (true magazine frame, never natural bokeh/photo scenes).
        max_border_y = min(h - 4, int(h * 0.065))
        if y1 <= max_border_y:
            top_strip = rgb[0 : min(h, max(8, y1)), :]
            non_white = top_strip[top_strip.min(axis=2) <= 165]
            color_std = float(non_white.std(axis=0).mean()) if non_white.size > 30 else 99.0
            hsv_strip = cv2.cvtColor(np.uint8([[list(border_color.astype(np.uint8))]]), cv2.COLOR_RGB2HSV)[0, 0]
            if color_std < 24.0 and int(hsv_strip[1]) >= 85 and int(hsv_strip[2]) >= 80:
                return {
                    "seam_y": max(y1, int(h * 0.052)),
                    "border_rgb": tuple(int(c) for c in border_color),
                    "seam_delta": 50.0,
                }
        return None

    def _detect_edge_strip_logos(self, rgb: np.ndarray) -> List[Dict[str, Any]]:
        """
        Scans `top_left_edge_strip` & `top_right_edge_strip` (0-5.2% height) using
        un-stretched white-channel isolation (`scaleX=2.0, scaleY=3.6`, `minCh > 165`)
        to catch flat stretched logos like `TECHNOLOGY` on vivid red/orange/blue borders.
        Measures strictly above any detected thin horizontal border seam so bright artwork
        below the border never inflates the white pixel ratio.
        """
        h, w, _ = rgb.shape
        strip_h = max(12, int(h * 0.052))
        detected: List[Dict[str, Any]] = []
        zones = [
            ("top_left_edge_strip", 0, strip_h, 0, int(w * 0.42)),
            ("top_right_edge_strip", 0, strip_h, int(w * 0.58), w),
        ]
        # Detect full-width thin horizontal border seam once across the top edge (0..6.5% height)
        full_seam = None
        top_band = rgb[0 : min(8, h), :]
        top_non_white = top_band[top_band.min(axis=2) <= 165]
        top_is_uniform = (float(top_non_white.std(axis=0).mean()) < 24.0) if top_non_white.size > 30 else False
        top_seed = np.median(top_band.reshape(-1, 3), axis=0)
        if top_is_uniform:
            for ry in range(16, min(h - 12, strip_h + 16)):
                above = np.median(rgb[max(0, ry - 4) : ry, :].reshape(-1, 3), axis=0)
                below = np.median(rgb[ry : min(h, ry + 12), :].reshape(-1, 3), axis=0)
                delta = float(np.linalg.norm(above - below))
                if delta >= 38.0 and float(np.linalg.norm(above - top_seed)) < 45.0:
                    full_seam = {
                        "seam_y": ry,
                        "border_rgb": tuple(int(c) for c in top_seed),
                        "seam_delta": round(delta, 1),
                    }
                    break

        for z_name, y0, y1, x0, x1 in zones:
            seam = full_seam
            eff_y1 = min(y1, seam["seam_y"]) if seam else y1
            patch = rgb[y0:eff_y1, x0:x1]
            if patch.size == 0:
                continue
            med_rgb = np.median(patch.reshape(-1, 3), axis=0).astype(np.uint8)
            med_hsv = cv2.cvtColor(np.uint8([[list(med_rgb)]]), cv2.COLOR_RGB2HSV)[0, 0]
            # Vivid solid colored border OR dark solid bar with bright white text marks (minCh > 165)
            white_mask = (patch.min(axis=2) > 165)
            white_ratio = float(white_mask.mean())
            non_white_patch = patch[~white_mask]
            patch_bg_std = float(non_white_patch.std(axis=0).mean()) if non_white_patch.size > 30 else 99.0
            is_vivid_border = (patch_bg_std < 26.0) and int(med_hsv[1]) >= 70 and int(med_hsv[2]) >= 60
            is_dark_bar = (patch_bg_std < 28.0) and float(med_rgb.mean()) < 48.0
            if (is_vivid_border or is_dark_bar) and 0.008 <= white_ratio <= 0.45:
                unstretched = extract_white_channel_edge_strip(patch, scale_x=2.0, scale_y=3.6)
                ocr_txt = ocr_image_optional(unstretched)
                if seam is None:
                    seam = self._detect_thin_border_seam(rgb, y0, eff_y1, x0, x1)
                detected.append({
                    "zone": z_name,
                    "box": (y0, eff_y1, x0, x1),
                    "ocr_text": ocr_txt,
                    "white_ratio": round(white_ratio, 4),
                    "thin_border_seam": seam,
                })
        return detected

    def _detect_headline_crown_y(self, rgb: np.ndarray) -> Optional[int]:
        """Finds top Y of the primary giant headline block to define `headline_crown_strip`."""
        h, w, _ = rgb.shape
        mask = extract_bright_and_colored_text_mask(rgb)
        row_density = (mask > 0).mean(axis=1)
        # Giant headlines occupy a band with >= 12% bright/colored pixel coverage across width
        for y in range(int(h * 0.14), int(h * 0.80)):
            if float(row_density[y : min(h, y + 12)].mean()) >= 0.12:
                return y
        return None

    def _scan_corner_4x_backfill(self, rgb: np.ndarray, corner_box: Tuple[int, int, int, int]) -> bool:
        """4x high-zoom corner backfill check for sibling consensus logos missed on early slides."""
        y0, y1, x0, x1 = corner_box
        patch = rgb[max(0, y0) : y1, max(0, x0) : x1]
        if patch.size == 0:
            return False
        up = cv2.resize(patch, (patch.shape[1] * 4, patch.shape[0] * 4), interpolation=cv2.INTER_CUBIC)
        mask = extract_bright_and_colored_text_mask(up)
        fg_ratio = float((mask > 0).mean())
        return 0.006 <= fg_ratio <= 0.55

    def _detect_divider_y(self, rgb: np.ndarray) -> Optional[int]:
        """
        Detects a horizontal divider bar between photo/visual area and dark headline area,
        including thin vivid-colored or white flanking hairlines (`─── BRAND NAME ───`) across 35%..78% height.
        """
        h, w, _ = rgb.shape
        y_start, y_end = int(h * 0.35), int(h * 0.78)

        # Pass 1: Detect flanking horizontal hairlines (accent-colored or bright white) left & right of center brand
        arr = rgb[y_start:y_end].astype(np.float32)
        cmax = arr.max(axis=2)
        cmin = arr.min(axis=2)
        sat = np.where(cmax > 1.0, (cmax - cmin) / np.maximum(cmax, 1.0), 0.0)
        line_px = ((sat > 0.42) & (cmax > 130.0)) | (cmin > 215.0)
        lx0, lx1 = int(w * 0.14), int(w * 0.34)
        rx0, rx1 = int(w * 0.66), int(w * 0.86)
        left_dens = line_px[:, lx0:lx1].mean(axis=1)
        right_dens = line_px[:, rx0:rx1].mean(axis=1)
        for rel_y in range(6, len(left_dens) - 6):
            if left_dens[rel_y] >= 0.65 and right_dens[rel_y] >= 0.65:
                # Must be a thin hairline (not a solid bright block above & below)
                above_l = float(left_dens[rel_y - 6 : rel_y - 2].mean())
                below_l = float(left_dens[rel_y + 3 : rel_y + 7].mean())
                if above_l < 0.35 and below_l < 0.35:
                    return y_start + rel_y

        # Pass 2: Classic bright-photo -> dark-headline transition divider
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        row_means = gray[y_start:y_end, :].mean(axis=1)
        row_stds = gray[y_start:y_end, :].std(axis=1)
        best_y = None
        best_score = 0.0
        for rel_y in range(8, len(row_means) - 8):
            above = float(row_means[rel_y - 8 : rel_y].mean())
            below = float(row_means[rel_y : rel_y + 8].mean())
            if above - below > 30 and below < 38:
                score = above - below
                if score > best_score:
                    best_score = score
                    best_y = y_start + rel_y
            if row_stds[rel_y] < 18 and row_means[rel_y] > 90 and above < 40 and below < 40:
                return y_start + rel_y
        return best_y

    def _erase_competitor_marks(
        self,
        rgb: np.ndarray,
        slide_index: int,
        vision_info: Dict[str, Any],
        consensus_corners: List[str],
    ) -> Tuple[np.ndarray, Optional[int], Dict[str, Any]]:
        """
        Rule 2: Scans & erases competitor logos across ALL 9 zones:
          1. top_right_edge_strip   2. top_left_edge_strip   3. top_right_corner
          4. top_left_corner        5. top_center_strip      6. top_bar
          7. bottom_bar             8. headline_crown_strip  9. divider_band
        Applies Thin-Border Seam Guard and 4x sibling corner backfill while preserving
        Content Shield for tweet/meme screenshots.
        """
        out = rgb.copy()
        h, w, _ = out.shape
        is_tweet_or_meme = bool(vision_info.get("is_tweet_or_meme"))
        divider_y = None if is_tweet_or_meme else self._detect_divider_y(out)
        meta: Dict[str, Any] = {
            "zones_erased": [],
            "thin_border_mode": False,
            "thin_border_info": None,
            "backfill_hits": [],
        }

        def _erase_region_directional(y0: int, y1: int, x0: int, x1: int) -> None:
            """
            Omni-grade directional seamless background restoration (zero Telea diagonal smear):
              - If halo pixels around the erased box are uniform/solid (e.g. black tweet cards
                or solid editorial frames), fills with exact median halo RGB (100% invisible).
              - Otherwise interpolates smoothly along the background geometry from clean top/bottom
                strips with 14% horizontal cosine edge-feathering from left/right boundaries so
                vertical architectural lines, bokeh, and photo gradients continue cleanly.
            """
            y0, y1 = max(0, y0), min(h, y1)
            x0, x1 = max(0, x0), min(w, x1)
            bh, bw = y1 - y0, x1 - x0
            if bh <= 0 or bw <= 0:
                return

            halo_chunks = []
            top_strip = out[max(0, y0 - 6) : y0, x0:x1] if y0 >= 4 else None
            bot_strip = out[y1 : min(h, y1 + 8), x0:x1] if (y1 + 4 <= h) else None
            left_strip = out[y0:y1, max(0, x0 - 8) : x0] if x0 >= 4 else None
            right_strip = out[y0:y1, x1 : min(w, x1 + 6)] if (x1 + 4 <= w) else None
            for st in (top_strip, bot_strip, left_strip, right_strip):
                if st is not None and st.size > 0:
                    halo_chunks.append(st.reshape(-1, 3))
            if not halo_chunks:
                return
            halo_all = np.vstack(halo_chunks)
            halo_std = float(halo_all.std(axis=0).mean())
            if halo_std < 15.5:
                med = np.median(halo_all, axis=0).astype(np.uint8)
                out[y0:y1, x0:x1] = med
                return

            # Compute smooth 1D boundary profiles (median across thin 4-6px clean border strips)
            bot_row = np.median(bot_strip, axis=0).astype(np.float32) if (bot_strip is not None and bot_strip.size > 0) else None
            top_row = np.median(top_strip, axis=0).astype(np.float32) if (top_strip is not None and top_strip.size > 0) else None
            left_col = np.median(left_strip, axis=1).astype(np.float32) if (left_strip is not None and left_strip.size > 0) else None
            right_col = np.median(right_strip, axis=1).astype(np.float32) if (right_strip is not None and right_strip.size > 0) else None

            # Vertical primary fill (continues vertical window frames/bokeh cleanly straight upward)
            if top_row is not None and bot_row is not None:
                ty = np.linspace(0.0, 1.0, bh, dtype=np.float32)[:, None, None]
                recon = top_row[None, :, :] * (1.0 - ty) + bot_row[None, :, :] * ty
            elif bot_row is not None:
                # Top-edge corner: gently decay any tiny contrast toward local left/bot blend
                recon = np.repeat(bot_row[None, :, :], bh, axis=0)
            elif top_row is not None:
                recon = np.repeat(top_row[None, :, :], bh, axis=0)
            elif left_col is not None:
                recon = np.repeat(left_col[:, None, :], bw, axis=1)
            else:
                med = np.median(halo_all, axis=0).astype(np.uint8)
                out[y0:y1, x0:x1] = med
                return

            # Soft horizontal cosine edge feathering (18% width on left/right so seams vanish completely)
            edge_w = max(6, int(round(bw * 0.22)))
            if left_col is not None and bw > 2:
                ew = min(edge_w, bw)
                t = np.linspace(0.0, 1.0, ew, dtype=np.float32)
                w_left = (0.5 * (1.0 + np.cos(np.pi * t)))[None, :, None]
                recon[:, :ew, :] = recon[:, :ew, :] * (1.0 - w_left) + left_col[:, None, :] * w_left
            if right_col is not None and bw > 2:
                ew = min(edge_w, bw)
                t = np.linspace(0.0, 1.0, ew, dtype=np.float32)
                w_right = (0.5 * (1.0 - np.cos(np.pi * t)))[None, :, None]
                recon[:, bw - ew :, :] = recon[:, bw - ew :, :] * (1.0 - w_right) + right_col[:, None, :] * w_right

            # Match natural photographic grain from the clean border strip below/left so the
            # restored area never looks artificially smooth or blurry next to real camera texture!
            recon_f = recon.copy()
            grain_src = bot_strip if (bot_strip is not None and bot_strip.size >= 48) else left_strip
            if grain_src is not None and grain_src.size >= 48:
                gs_f = grain_src.astype(np.float32)
                gs_blur = cv2.GaussianBlur(gs_f, (5, 5), 1.0)
                grain_std = float(np.clip(np.std(gs_f - gs_blur), 0.0, 14.0))
                if grain_std >= 1.2:
                    rng = np.random.default_rng(seed=(y0 * 73856093 ^ x0 * 19349663) & 0xFFFFFFFF)
                    noise = rng.normal(0.0, grain_std * 0.85, size=(bh, bw, 1)).astype(np.float32)
                    recon_f = recon_f + noise

            recon_u8 = np.clip(np.round(recon_f), 0, 255).astype(np.uint8)
            out[y0:y1, x0:x1] = recon_u8

        def _fill_local_bg(y0: int, y1: int, x0: int, x1: int, seam_info: Optional[Dict[str, Any]] = None) -> None:
            y0, y1 = max(0, y0), min(h, y1)
            x0, x1 = max(0, x0), min(w, x1)
            if y1 <= y0 or x1 <= x0:
                return
            if seam_info and seam_info.get("border_rgb"):
                # Thin-Border Seam Guard: clamp strictly above seam_y and sample border color cleanly to the LEFT of the logo
                safe_y1 = min(y1, int(seam_info["seam_y"]))
                if safe_y1 > y0:
                    fill_rgb = np.array(seam_info["border_rgb"], dtype=np.uint8)
                    if x0 >= 16:
                        left_sample = out[y0:safe_y1, max(0, x0 - 48) : max(0, x0 - 4)].reshape(-1, 3)
                        if left_sample.size > 0:
                            fill_rgb = np.median(left_sample, axis=0).astype(np.uint8)
                    out[y0:safe_y1, x0:x1] = fill_rgb
                return
            _erase_region_directional(y0, y1, x0, x1)

        # Zones 1 & 2: Un-stretched top_left_edge_strip & top_right_edge_strip (0-5.2% height)
        edge_hits = self._detect_edge_strip_logos(out)
        for hit in edge_hits:
            seam = hit.get("thin_border_seam")
            _fill_local_bg(*hit["box"], seam_info=seam)
            meta["zones_erased"].append(hit["zone"])
            if seam:
                meta["thin_border_mode"] = True
                meta["thin_border_info"] = {**seam, "zone": hit["zone"], "box": hit["box"]}

        # Content Shield for Tweet/Meme Screenshots: protect middle tweet body (skip divider, crown, top_center),
        # while STILL erasing top-right / top-left competitor corner watermarks cleanly!
        if not is_tweet_or_meme:
            # Zone 9: Tight center-only divider_band erasure (never bites headline letters below or collar artwork above!)
            if divider_y is not None and (slide_index == 0 or vision_info.get("has_center_emblem")):
                cx = w // 2
                pad_x = max(135, int(w * 0.165))
                pad_y = min(20, max(14, int(h * 0.015))) if not vision_info.get("has_center_emblem") else min(52, max(24, int(h * 0.032)))
                y0_d, y1_d = max(0, divider_y - pad_y), min(h, divider_y + pad_y)
                x0_d, x1_d = max(0, cx - pad_x), min(w, cx + pad_x)
                mask_d = np.zeros((h, w), dtype=np.uint8)
                mask_d[y0_d:y1_d, x0_d:x1_d] = 255
                out = cv2.inpaint(out, mask_d, 5, cv2.INPAINT_TELEA)
                meta["zones_erased"].append("divider_band")

            # Zones 5 & 6: top_center_strip ONLY if actual bright white text/logo marks exist inside it (never bite artwork!)
            tc_y0, tc_y1, tc_x0, tc_x1 = int(h * 0.008), int(h * 0.052), int(w * 0.30), int(w * 0.70)
            tc_patch = out[tc_y0:tc_y1, tc_x0:tc_x1]
            if tc_patch.size > 0 and float(tc_patch.mean()) < 42.0:
                tc_white_ratio = float((tc_patch.min(axis=2) > 175).mean())
                if 0.008 <= tc_white_ratio <= 0.25:
                    _fill_local_bg(tc_y0, tc_y1, tc_x0, tc_x1)
                    meta["zones_erased"].append("top_center_strip")

            # Zone 8: headline_crown_strip (narrow crown strip immediately above giant headline)
            crown_y = self._detect_headline_crown_y(out)
            if crown_y is not None and crown_y > int(h * 0.12):
                c_y0, c_y1 = max(0, crown_y - int(h * 0.055)), max(0, crown_y - 6)
                crown_patch = out[c_y0:c_y1, int(w * 0.22) : int(w * 0.78)]
                if crown_patch.size > 0 and float(crown_patch.mean()) < 55.0:
                    white_r = float((crown_patch.min(axis=2) > 165).mean())
                    if 0.005 <= white_r <= 0.25:
                        _fill_local_bg(c_y0, c_y1, int(w * 0.22), int(w * 0.78))
                        meta["zones_erased"].append("headline_crown_strip")

        # Zones 3, 4, 6, 7: Corners + top_bar + bottom_bar + 4x sibling backfill (supports BOTH dark & light corners!)
        zone_boxes = {
            "top_left": (int(h * 0.003), int(h * 0.070), int(w * 0.005), int(w * 0.34)),
            "top_left_corner": (int(h * 0.003), int(h * 0.070), int(w * 0.005), int(w * 0.34)),
            "top_left_edge_strip": (0, int(h * 0.055), 0, int(w * 0.36)),
            "top_right": (int(h * 0.003), int(h * 0.070), int(w * 0.66), int(w * 0.998)),
            "top_right_corner": (int(h * 0.003), int(h * 0.070), int(w * 0.66), int(w * 0.998)),
            "top_right_edge_strip": (0, int(h * 0.055), int(w * 0.68), w),
            "bottom_left": (int(h * 0.925), int(h * 0.99), int(w * 0.01), int(w * 0.30)),
            "bottom_right": (int(h * 0.925), int(h * 0.99), int(w * 0.70), int(w * 0.99)),
            "top_center": (int(h * 0.008), int(h * 0.052), int(w * 0.30), int(w * 0.70)),
            "top_bar": (int(h * 0.005), int(h * 0.055), int(w * 0.02), int(w * 0.98)),
            "bottom_bar": (int(h * 0.935), int(h * 0.995), int(w * 0.02), int(w * 0.98)),
        }

        def _inpaint_corner_box(y0: int, y1: int, x0: int, x1: int, seam_info: Optional[Dict[str, Any]] = None) -> Optional[Tuple[int, int, int, int]]:
            """
            3-Mode Seamless Competitor Watermark Eraser (Zero Black Box Needed!):
              - Mode 1 (Thin Colored Border): solid border-color fill strictly above seam_y.
              - Mode 2 (Solid Background, e.g. black tweet cards): exact median halo fill (0 artifacts).
              - Mode 3A (Borderless text/logo directly on a photo/bokeh, e.g. Dg2pLBGAcaR Slide 3):
                  OpenCV stroke-level foreground mask (`cv2.inpaint` ONLY on dilated letter strokes,
                  preserving 100% of untouched photo/bokeh pixels right between & around letters!).
              - Mode 3B (Opaque dark competitor pill baked on a bright photo, e.g. DgzybwDkd0k Slide 2):
                  Directional vertical + edge-feathered background interpolation so window frames /
                  photo gradients flow straight through cleanly without diagonal Telea blur!
            """
            if seam_info and seam_info.get("border_rgb"):
                _fill_local_bg(y0, y1, x0, x1, seam_info=seam_info)
                return (x0, y0, x1, min(y1, int(seam_info["seam_y"])))
            y0, y1 = max(0, y0), min(h, y1)
            x0, x1 = max(0, x0), min(w, x1)
            if y1 <= y0 or x1 <= x0:
                return None

            patch = out[y0:y1, x0:x1]
            p_luma = 0.299 * patch[:, :, 0] + 0.587 * patch[:, :, 1] + 0.114 * patch[:, :, 2]
            p_max = patch.max(axis=2)
            p_min = patch.min(axis=2)
            p_gray = cv2.cvtColor(patch, cv2.COLOR_RGB2GRAY)
            # Morphological TopHat isolates actual fine letter strokes while 100% ignoring flat white window glass / sky!
            tophat = cv2.morphologyEx(p_gray, cv2.MORPH_TOPHAT, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)))
            bright_px = (p_max > 150) & ((p_min > 150) | ((p_max - p_min) > 70)) & (tophat > 30)
            ys_b, xs_b = np.where(bright_px)
            if ys_b.size < 14:
                return None

            ty0 = max(y0, y0 + int(ys_b.min()) - 6)
            ty1 = min(y1, y0 + int(ys_b.max()) + 6)
            tx0 = max(x0, x0 + int(xs_b.min()) - 8)
            tx1 = min(x1, x0 + int(xs_b.max()) + 8)

            # Inspect clean surrounding halo (left & below the tight text box)
            halo_parts = []
            if tx0 >= 8:
                halo_parts.append(out[ty0:ty1, max(0, tx0 - 16) : tx0].reshape(-1, 3))
            if ty1 + 8 <= h:
                halo_parts.append(out[ty1 : min(h, ty1 + 14), tx0:tx1].reshape(-1, 3))
            halo_arr = np.vstack(halo_parts) if halo_parts else np.zeros((1, 3), dtype=np.uint8)
            halo_std = float(halo_arr.std(axis=0).mean()) if halo_arr.size > 9 else 99.0
            halo_luma = float((0.299 * halo_arr[:, 0] + 0.587 * halo_arr[:, 1] + 0.114 * halo_arr[:, 2]).mean()) if halo_arr.size > 0 else 0.0

            # Check if text sits inside an opaque dark competitor pill on a brighter photo (like DgzybwDkd0k Slide 2)
            sub_luma = p_luma[max(0, ty0 - y0) : max(1, ty1 - y0), max(0, tx0 - x0) : max(1, tx1 - x0)]
            pill_dark_ratio = float((sub_luma < 68).mean()) if sub_luma.size > 0 else 0.0
            is_opaque_pill = (pill_dark_ratio >= 0.25) and (halo_luma >= 68.0)

            # Mode 2: Solid / uniform background (e.g. matte black tweet slides -> exact median fill)
            if halo_std < 15.5 and not is_opaque_pill:
                med = np.median(halo_arr, axis=0).astype(np.uint8)
                out[max(0, ty0 - 2) : min(h, ty1 + 2), max(0, tx0 - 4) : min(w, tx1 + 4)] = med
                return (tx0, ty0, tx1, ty1)

            # Mode 3B: Opaque dark competitor pill over a brighter photo -> expand strictly to the pill's connected dark rectangle & directional-erase!
            if is_opaque_pill:
                dark_mask = (p_luma < 74).astype(np.uint8) * 255
                # Keep only dark pixels hugging the text box (within 32px horizontally, 16px vertically)
                near_box = np.zeros_like(dark_mask)
                ny0 = max(0, int(ys_b.min()) - 18)
                ny1 = min(patch.shape[0], int(ys_b.max()) + 18)
                nx0 = max(0, int(xs_b.min()) - 32)
                nx1 = min(patch.shape[1], int(xs_b.max()) + 28)
                near_box[ny0:ny1, nx0:nx1] = 255
                pill_dark = cv2.bitwise_and(dark_mask, near_box)
                dys, dxs = np.where(pill_dark > 0)
                if dxs.size > 0:
                    tx0 = max(x0, x0 + int(dxs.min()) - 4)
                    tx1 = min(x1, x0 + int(dxs.max()) + 4)
                    ty0 = max(y0, y0 + int(dys.min()) - 4)
                    ty1 = min(y1, y0 + int(dys.max()) + 4)
                _erase_region_directional(ty0, ty1, tx0, tx1)
                return (tx0, ty0, tx1, ty1)

            # Mode 3A: Borderless text/logo strokes directly over photo/bokeh -> tight OpenCV stroke-level inpainting!
            # Mask exact old letter strokes (+2px) AND any dark drop-shadow pixels immediately hugging them (within 4px),
            # then re-inject exact measured camera grain strictly onto inpainted pixels so zero smudge or blur remains!
            stroke_local = np.zeros((y1 - y0, x1 - x0), dtype=np.uint8)
            stroke_local[bright_px] = 255
            tight_stroke = cv2.dilate(stroke_local, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)), iterations=1)
            shadow_ring = cv2.dilate(stroke_local, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11)), iterations=1)
            # Only include extra ring pixels that are noticeably darker than the local surrounding photo (old drop shadow!)
            local_med_luma = float(np.median(p_luma))
            dark_shadow_px = (p_luma < max(42.0, local_med_luma - 14.0)).astype(np.uint8) * 255
            stroke_local = cv2.bitwise_or(tight_stroke, cv2.bitwise_and(shadow_ring, dark_shadow_px))
            mask_c = np.zeros((h, w), dtype=np.uint8)
            mask_c[y0:y1, x0:x1] = stroke_local
            inpainted = cv2.inpaint(out, mask_c, 4, cv2.INPAINT_TELEA)
            # Match local camera film grain strictly on the inpainted stroke pixels
            sample_y0, sample_y1 = min(h - 1, ty1), min(h, ty1 + 18)
            grain_patch = out[sample_y0:sample_y1, tx0:tx1] if (sample_y1 - sample_y0 >= 4 and tx1 > tx0) else out[y0:y1, x0:x1]
            if grain_patch.size >= 48:
                gp_f = grain_patch.astype(np.float32)
                gp_blur = cv2.GaussianBlur(gp_f, (5, 5), 1.0)
                grain_std = float(np.clip(np.std(gp_f - gp_blur), 0.0, 14.0))
                if grain_std >= 1.2:
                    rng = np.random.default_rng(seed=(ty0 * 73856093 ^ tx0 * 19349663) & 0xFFFFFFFF)
                    patch_in = inpainted[y0:y1, x0:x1].astype(np.float32)
                    m_bool = stroke_local > 0
                    noise = rng.normal(0.0, grain_std * 0.9, size=(y1 - y0, x1 - x0, 1)).astype(np.float32)
                    patch_in = np.where(m_bool[:, :, None], patch_in + noise, patch_in)
                    inpainted[y0:y1, x0:x1] = np.clip(np.round(patch_in), 0, 255).astype(np.uint8)
            out[:, :] = inpainted
            return (tx0, ty0, tx1, ty1)

        def _corner_group(z_name: str) -> str:
            if z_name in ("top_right", "top_right_corner", "top_right_edge_strip"):
                return "TOP_RIGHT"
            if z_name in ("top_left", "top_left_corner", "top_left_edge_strip"):
                return "TOP_LEFT"
            return z_name

        erased_groups = {_corner_group(z) for z in meta["zones_erased"]}

        explicit_corners = set(vision_info.get("logo_corners") or []) | set(meta["zones_erased"])
        for c in set(vision_info.get("logo_corners") or []):
            if is_tweet_or_meme and _corner_group(c) not in ("TOP_RIGHT", "TOP_LEFT"):
                continue
            if c in zone_boxes and _corner_group(c) not in erased_groups:
                seam = self._detect_thin_border_seam(out, *zone_boxes[c])
                ebox = _inpaint_corner_box(*zone_boxes[c], seam_info=seam)
                if ebox:
                    meta["zones_erased"].append(c)
                    erased_groups.add(_corner_group(c))
                    if _corner_group(c) in ("TOP_RIGHT", "TOP_LEFT"):
                        meta["erased_corner_box"] = ebox
                    if seam:
                        meta["thin_border_mode"] = True
                        meta["thin_border_info"] = {**seam, "zone": c, "box": zone_boxes[c]}

        # Deterministic offline morphological TopHat corner-watermark detector on ALL slides without a cover divider
        # (ignores flat white windows/sky; catches dark pills, bokeh text, and black-header watermarks with ~100% precision!)
        if slide_index > 0 or divider_y is None:
            scored_corners = []
            for c_name in ("top_right", "top_left"):
                if _corner_group(c_name) in erased_groups:
                    continue
                cy0, cy1, cx0, cx1 = zone_boxes[c_name]
                patch = out[cy0:cy1, cx0:cx1]
                if patch.size == 0:
                    continue
                p_gray = cv2.cvtColor(patch, cv2.COLOR_RGB2GRAY)
                tophat = cv2.morphologyEx(p_gray, cv2.MORPH_TOPHAT, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)))
                tophat_r = float((tophat > 45).mean())
                p_edges = cv2.Canny(p_gray, 55, 155)
                edge_r = float((p_edges > 0).mean())
                if tophat_r >= 0.025 and edge_r >= 0.032:
                    # Slight tie-break preference for top_right (95%+ of IG editorial pages place watermarks top-right)
                    score = tophat_r + (0.008 if c_name == "top_right" else 0.0)
                    scored_corners.append((score, c_name, (cy0, cy1, cx0, cx1)))
            scored_corners.sort(reverse=True)
            for _sc, c_name, (cy0, cy1, cx0, cx1) in scored_corners:
                if erased_groups.intersection({"TOP_RIGHT", "TOP_LEFT"}) and c_name not in consensus_corners:
                    break
                seam = self._detect_thin_border_seam(out, cy0, cy1, cx0, cx1)
                ebox = _inpaint_corner_box(cy0, cy1, cx0, cx1, seam_info=seam)
                if ebox:
                    meta["zones_erased"].append(c_name)
                    erased_groups.add(_corner_group(c_name))
                    meta["erased_corner_box"] = ebox
                    if seam:
                        meta["thin_border_mode"] = True
                        meta["thin_border_info"] = {**seam, "zone": c_name, "box": (cy0, cy1, cx0, cx1)}

        # 4x high-zoom sibling corner backfill ONLY for canonical corner groups NOT already erased on this slide!
        for c in consensus_corners:
            if _corner_group(c) in erased_groups:
                continue
            if c not in explicit_corners and c in zone_boxes:
                y0, y1, x0, x1 = zone_boxes[c]
                patch = out[max(0, y0) : y1, max(0, x0) : x1]
                if patch.size == 0:
                    continue
                p_gray = cv2.cvtColor(patch, cv2.COLOR_RGB2GRAY)
                tophat = cv2.morphologyEx(p_gray, cv2.MORPH_TOPHAT, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)))
                if float((tophat > 45).mean()) >= 0.018 or self._scan_corner_4x_backfill(out, zone_boxes[c]):
                    seam = self._detect_thin_border_seam(out, y0, y1, x0, x1)
                    ebox = _inpaint_corner_box(y0, y1, x0, x1, seam_info=seam)
                    if ebox:
                        meta["zones_erased"].append(c)
                        erased_groups.add(_corner_group(c))
                        meta["backfill_hits"].append(c)

        return out, divider_y, meta

    # ------------------------------------------------------------------ Rule 3: Universal All-Color Accent Conversion (36-Bin Dominant-Hue Feathered HSL)
    @staticmethod
    def _remap_feathered_hsl_region(
        rgb_region: np.ndarray,
        accent_rgb: Tuple[int, int, int],
        protect_skin: bool = True,
        hue_tolerance_deg: float = 52.0,
    ) -> np.ndarray:
        """
        Vectorized Python port of OmniStudio's `findDominantHueInRegion` + `remapHueInBox`:
          - Clusters saturated pixels in 36 x 10-degree circular hue bins to find the dominant
            competitor accent hue (or falls back to universal vivid non-target hue remap).
          - Smoothly feathers the outer 28% of `hue_tolerance_deg` so anti-aliased letter edges
            and glossy/textured typography transition cleanly with zero halos.
          - Protects warm human skin tones when `protect_skin=True`.
        """
        if rgb_region.size == 0:
            return rgb_region.copy()

        rf = rgb_region.astype(np.float32) / 255.0
        r, g, b = rf[:, :, 0], rf[:, :, 1], rf[:, :, 2]
        cmax = np.maximum(np.maximum(r, g), b)
        cmin = np.minimum(np.minimum(r, g), b)
        delta = cmax - cmin
        l = (cmax + cmin) * 0.5
        s = np.where(delta > 1e-6, delta / np.maximum(1e-6, 1.0 - np.abs(2.0 * l - 1.0)), 0.0)

        h_deg = np.zeros_like(cmax)
        mask_d = delta > 1e-6
        m_r = mask_d & (cmax == r)
        m_g = mask_d & (~m_r) & (cmax == g)
        m_b = mask_d & (~m_r) & (~m_g)
        h_deg[m_r] = (60.0 * (((g[m_r] - b[m_r]) / delta[m_r]) % 6.0))
        h_deg[m_g] = (60.0 * (((b[m_g] - r[m_g]) / delta[m_g]) + 2.0))
        h_deg[m_b] = (60.0 * (((r[m_b] - g[m_b]) / delta[m_b]) + 4.0))
        h_deg = np.mod(h_deg + 360.0, 360.0)

        # Target accent in HSL
        tr, tg, tb = accent_rgb[0] / 255.0, accent_rgb[1] / 255.0, accent_rgb[2] / 255.0
        tmax, tmin = max(tr, tg, tb), min(tr, tg, tb)
        td = tmax - tmin
        tl = (tmax + tmin) * 0.5
        ts = (td / max(1e-6, 1.0 - abs(2.0 * tl - 1.0))) if td > 1e-6 else 0.0
        if td <= 1e-6:
            th = 72.0
        elif tmax == tr:
            th = (60.0 * (((tg - tb) / td) % 6.0)) % 360.0
        elif tmax == tg:
            th = (60.0 * (((tb - tr) / td) + 2.0)) % 360.0
        else:
            th = (60.0 * (((tr - tg) / td) + 4.0)) % 360.0
        ts = max(0.88, ts)

        chroma_255 = delta * 255.0
        luma_255 = (r * 0.299 + g * 0.587 + b * 0.114) * 255.0

        # Protect warm skin tones (hue 0..42 deg, moderate sat) when requested
        if protect_skin:
            skin_mask = (h_deg <= 42.0) & (s >= 0.10) & (s <= 0.68) & (luma_255 >= 60.0)
        else:
            skin_mask = np.zeros_like(cmax, dtype=bool)

        # 36-bin (10-deg) circular histogram for dominant competitor accent hue
        dist_to_target = np.minimum(np.abs(h_deg - th), 360.0 - np.abs(h_deg - th))
        cand_mask = (chroma_255 >= 34.0) & (luma_255 >= 32.0) & (s >= 0.24) & (dist_to_target >= 18.0) & (~skin_mask)
        if int(cand_mask.sum()) < 40:
            return rgb_region.copy()

        bins = np.zeros(36, dtype=np.float64)
        bin_idx = (np.floor(h_deg[cand_mask] / 10.0).astype(np.int32)) % 36
        weights = s[cand_mask] * delta[cand_mask]
        np.add.at(bins, bin_idx, weights)
        # Peak 3-bin (30-deg) circular window
        win = np.array([bins[(i - 1) % 36] + bins[i] + bins[(i + 1) % 36] for i in range(36)])
        best_bin = int(np.argmax(win))
        peak_hue = best_bin * 10.0 + 5.0
        bin_hues = np.arange(36) * 10.0 + 5.0
        near_peak = np.minimum(np.abs(bin_hues - peak_hue), 360.0 - np.abs(bin_hues - peak_hue)) <= 45.0
        rads = np.deg2rad(bin_hues[near_peak])
        sin_sum = float(np.sum(np.sin(rads) * bins[near_peak]))
        cos_sum = float(np.sum(np.cos(rads) * bins[near_peak]))
        dom_hue = (np.rad2deg(np.arctan2(sin_sum, cos_sum)) + 360.0) % 360.0

        # Smooth feathered blend inside hue_tolerance_deg around dominant hue (+ any vivid non-target accent)
        dist_dom = np.minimum(np.abs(h_deg - dom_hue), 360.0 - np.abs(h_deg - dom_hue))
        inner = hue_tolerance_deg * 0.72
        outer = max(1.0, hue_tolerance_deg * 0.28)
        hue_blend = np.where(
            dist_dom <= inner,
            1.0,
            np.clip(1.0 - (dist_dom - inner) / outer, 0.0, 1.0),
        )
        # Also catch secondary vivid competitor hues (e.g. mixed red + blue headline) with clean threshold
        sec_vivid = (chroma_255 >= 58.0) & (s >= 0.42) & (luma_255 >= 52.0) & (dist_to_target >= 22.0) & (~skin_mask)
        hue_blend = np.where(sec_vivid, np.maximum(hue_blend, 1.0), hue_blend)
        valid_px = (chroma_255 >= 14.0) & (s >= 0.12) & (luma_255 >= 24.0) & (dist_to_target >= 15.0) & (~skin_mask)
        hue_blend = np.where(valid_px, hue_blend, 0.0)
        if not np.any(hue_blend > 0.02):
            return rgb_region.copy()

        # Calibrate saturation & lightness preserving glossy texture & anti-aliasing
        boosted_s = np.clip(np.maximum(s, s * 0.35 + ts * 0.65), 0.0, 1.0)
        new_s = s * (1.0 - hue_blend) + boosted_s * hue_blend
        l_shift = (tl - 0.50) * 0.45
        new_l = np.where(
            (l >= 0.20) & (l <= 0.78),
            np.clip(l * 0.96 + l_shift, 0.14, 0.84),
            l,
        )

        # Vectorized HSL -> RGB for target hue `th`
        c_val = (1.0 - np.abs(2.0 * new_l - 1.0)) * new_s
        x_val = c_val * (1.0 - np.abs(((th / 60.0) % 2.0) - 1.0))
        m_val = new_l - c_val * 0.5
        if th < 60:
            r1, g1, b1 = c_val, x_val, np.zeros_like(c_val)
        elif th < 120:
            r1, g1, b1 = x_val, c_val, np.zeros_like(c_val)
        elif th < 180:
            r1, g1, b1 = np.zeros_like(c_val), c_val, x_val
        elif th < 240:
            r1, g1, b1 = np.zeros_like(c_val), x_val, c_val
        elif th < 300:
            r1, g1, b1 = x_val, np.zeros_like(c_val), c_val
        else:
            r1, g1, b1 = c_val, np.zeros_like(c_val), x_val

        nr = np.clip((r1 + m_val) * 255.0, 0.0, 255.0)
        ng = np.clip((g1 + m_val) * 255.0, 0.0, 255.0)
        nb = np.clip((b1 + m_val) * 255.0, 0.0, 255.0)

        out = rgb_region.astype(np.float32).copy()
        out[:, :, 0] = out[:, :, 0] * (1.0 - hue_blend) + nr * hue_blend
        out[:, :, 1] = out[:, :, 1] * (1.0 - hue_blend) + ng * hue_blend
        out[:, :, 2] = out[:, :, 2] * (1.0 - hue_blend) + nb * hue_blend
        return np.clip(np.round(out), 0, 255).astype(np.uint8)

    def _find_colored_graphic_text_rows(self, rgb: np.ndarray, target_hue_deg: float) -> List[Tuple[int, int, int, int]]:
        """
        Detects colored non-white on-screen text rows (e.g., blue/orange/red/cyan names, titles,
        or subtitles overlaid on photo slides like `SAM ALTMAN` or `MIRA MURATI`) via connected-component
        glyph geometry (uniform font height, aligned horizontal baseline, consistent hue, >= 4 letters)
        so EVERY colored text element on EVERY slide converts cleanly to the niche's theme color
        without touching human skin tones, sweaters, lips, or photographic backgrounds.
        """
        h, w, _ = rgb.shape
        hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
        H = hsv[:, :, 0].astype(np.float32) * 2.0
        S = hsv[:, :, 1].astype(np.float32) / 255.0
        V = hsv[:, :, 2].astype(np.float32) / 255.0

        # Exclude warm human skin tones & pixels already close to target theme hue
        is_skin = (H >= 6) & (H <= 42) & (S <= 0.62) & (V >= 0.30)
        dh_target = np.abs(H - target_hue_deg)
        dh_target = np.minimum(dh_target, 360.0 - dh_target)
        is_already_target = (dh_target <= 18.0) & (S >= 0.45)

        vivid = (S >= 0.40) & (V >= 0.45) & (~is_skin) & (~is_already_target)
        vivid[: int(h * 0.07), :] = False  # never touch top corner brand zone

        mask_u8 = vivid.astype(np.uint8) * 255
        num, labels, stats, _ = cv2.connectedComponentsWithStats(mask_u8, connectivity=8)
        glyphs = []
        for i in range(1, num):
            x, y, bw, bh, area = stats[i]
            if not (18 <= bh <= 125 and 5 <= bw <= 115 and 65 <= area <= 6500):
                continue
            fill = area / max(1, bw * bh)
            if not (0.16 <= fill <= 0.86):
                continue
            gy0, gy1 = max(0, y - 3), min(h, y + bh + 3)
            gx0, gx1 = max(0, x - 3), min(w, x + bw + 3)
            patch_gray = cv2.cvtColor(rgb[gy0:gy1, gx0:gx1], cv2.COLOR_RGB2GRAY)
            edges = cv2.Canny(patch_gray, 75, 185)
            if float((edges > 0).mean()) < 0.09:
                continue
            comp_mask = (labels[y : y + bh, x : x + bw] == i)
            comp_hues = H[y : y + bh, x : x + bw][comp_mask]
            comp_sats = S[y : y + bh, x : x + bw][comp_mask]
            comp_vals = V[y : y + bh, x : x + bw][comp_mask]
            if comp_hues.size == 0 or float(comp_sats.mean()) < 0.48 or float(comp_vals.mean()) < 0.54:
                continue
            ang = np.deg2rad(comp_hues)
            med_hue = float((np.rad2deg(np.arctan2(np.sin(ang).mean(), np.cos(ang).mean())) + 360.0) % 360.0)
            glyphs.append((int(x), int(y), int(bw), int(bh), float(y + bh / 2.0), med_hue))

        glyphs.sort(key=lambda g: (g[4], g[0]))
        rows: List[Tuple[int, int, int, int]] = []
        used = [False] * len(glyphs)
        for i, g in enumerate(glyphs):
            if used[i]:
                continue
            cluster = [g]
            used[i] = True
            for j in range(i + 1, len(glyphs)):
                if used[j]:
                    continue
                g2 = glyphs[j]
                avg_cy = sum(c[4] for c in cluster) / len(cluster)
                avg_bh = sum(c[3] for c in cluster) / len(cluster)
                dh = abs(g2[5] - cluster[0][5])
                dh = min(dh, 360.0 - dh)
                if (
                    abs(g2[4] - avg_cy) <= max(12.0, avg_bh * 0.28)
                    and 0.72 <= (g2[3] / max(1.0, avg_bh)) <= 1.38
                    and dh <= 24.0
                ):
                    cluster.append(g2)
                    used[j] = True
            cluster.sort(key=lambda c: c[0])
            if len(cluster) >= 5:
                bhs = np.array([c[3] for c in cluster], dtype=np.float32)
                bh_cv = float(bhs.std() / max(1.0, bhs.mean()))
                avg_bh = float(bhs.mean())
                gaps = [max(0, cluster[k + 1][0] - (cluster[k][0] + cluster[k][2])) for k in range(len(cluster) - 1)]
                tight_runs = sum(1 for gp in gaps if gp <= avg_bh * 1.35)
                x0 = min(c[0] for c in cluster)
                y0 = min(c[1] for c in cluster)
                x1 = max(c[0] + c[2] for c in cluster)
                y1 = max(c[1] + c[3] for c in cluster)
                if bh_cv <= 0.18 and tight_runs >= 3 and (x1 - x0) >= avg_bh * 2.6:
                    pad_x = max(3, int(avg_bh * 0.08))
                    pad_y = max(2, int(avg_bh * 0.06))
                    rows.append((max(0, x0 - pad_x), max(0, y0 - pad_y), min(w, x1 + pad_x), min(h, y1 + pad_y)))
        return rows

    def _retheme_accents_to_target(
        self,
        rgb: np.ndarray,
        target_hex: str = "#CCFF00",
        render_profile: str = "full_template",
        divider_y: Optional[int] = None,
        slide_index: int = 0,
    ) -> np.ndarray:
        """
        Rule 3: Converts ANY vivid non-white colored text / accent into target_hex (#CCFF00 Electric Lime):
          - On Slide 1 Cover: rethemes the headline band (`y = bottom_headline .. 100%`) + any colored graphic text rows.
          - On Inner Slides (Slides 2..N):
              1. Flat dark editorial/infographic/quote cards (`dark_ratio >= 0.62`): rethemes all colored text & arrows (`Y=12%..98%`).
              2. Photographic inner slides (split-screens, portraits, news photos): detects exact colored graphic text rows
                 (e.g. blue `SAM ALTMAN` / `MIRA MURATI` overlays) and converts ONLY those colored text strokes to `target_hex`
                 while keeping white text, faces, sweaters, lips, and photographic backgrounds 100% untouched!
        """
        if render_profile in ("meme_native", "raw_full_bleed", "raw_passthrough"):
            return rgb.copy()

        accent_rgb = _hex_to_rgb(target_hex, (204, 255, 0))
        target_hue = _rgb_to_hsv_hue_deg(accent_rgb)
        img_h, img_w, _ = rgb.shape
        luma = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]

        if slide_index > 0:
            full_dark_ratio = float((luma[int(img_h * 0.12) : int(img_h * 0.96), :] < 42.0).mean())
            out = rgb.copy()
            if full_dark_ratio >= 0.62:
                y0, y1 = int(img_h * 0.12), int(img_h * 0.98)
                out[y0:y1, :] = self._remap_feathered_hsl_region(
                    rgb[y0:y1, :],
                    accent_rgb=accent_rgb,
                    protect_skin=True,
                    hue_tolerance_deg=52.0,
                )
                return out

            # Photographic inner slide: convert ALL colored on-screen text rows (except white) -> niche theme color!
            text_boxes = self._find_colored_graphic_text_rows(rgb, target_hue_deg=target_hue)
            for (tx0, ty0, tx1, ty1) in text_boxes:
                sub = rgb[ty0:ty1, tx0:tx1]
                recolored = self._remap_feathered_hsl_region(
                    sub,
                    accent_rgb=accent_rgb,
                    protect_skin=True,
                    hue_tolerance_deg=44.0,
                )
                # Restrict update strictly to bright vivid letter strokes (+2px anti-aliased edge) so dark background behind letters stays 100% clean
                sub_hsv = cv2.cvtColor(sub, cv2.COLOR_RGB2HSV)
                stroke_mask = ((sub_hsv[:, :, 1] >= 85) & (sub_hsv[:, :, 2] >= 105)).astype(np.uint8) * 255
                stroke_mask = cv2.dilate(stroke_mask, np.ones((3, 3), np.uint8), iterations=1)
                alpha_s = (stroke_mask.astype(np.float32) / 255.0)[:, :, None]
                blended = sub.astype(np.float32) * (1.0 - alpha_s) + recolored.astype(np.float32) * alpha_s
                out[ty0:ty1, tx0:tx1] = np.clip(np.round(blended), 0, 255).astype(np.uint8)
            return out

        # Slide 1 Cover: Walk UPWARD from the bottom of the slide to isolate ONLY the contiguous giant bottom headline block
        # (never jumps across a gap into sweaters, badges, or circular graphics like "Astra" above the headline!)
        bright_white = (rgb.min(axis=2) > 205)
        row_white_ratio = bright_white.mean(axis=1)
        row_dark_ratio = (luma < 45).mean(axis=1)
        headline_mask = (row_white_ratio >= 0.10) & (row_dark_ratio >= 0.16)
        bottom_headline_rows = np.where(headline_mask[int(img_h * 0.58) :])[0] + int(img_h * 0.58)

        if len(bottom_headline_rows) >= int(img_h * 0.05):
            # Walk upward from the lowest headline row, stopping at the first clean gap (>= 24px non-headline)
            y_cur = int(bottom_headline_rows[-1])
            gap_run = 0
            y_top = y_cur
            min_y_scan = int(img_h * 0.56)
            while y_cur >= min_y_scan:
                if headline_mask[y_cur]:
                    y_top = y_cur
                    gap_run = 0
                else:
                    gap_run += 1
                    if gap_run >= max(22, int(img_h * 0.022)):
                        break
                y_cur -= 1
            y0 = max(min_y_scan, y_top - 10)
            y1 = img_h
        else:
            upper_luma = luma[int(img_h * 0.12) : int(img_h * 0.62), :]
            is_flat_dark_card = float(np.percentile(upper_luma, 75)) < 45.0
            if is_flat_dark_card:
                y0, y1 = int(img_h * 0.12), int(img_h * 0.98)
            elif divider_y is not None:
                y0, y1 = max(0, divider_y - 10), img_h
            else:
                bottom_dark_ratio = float((luma[int(img_h * 0.65) :, :] < 45.0).mean())
                if bottom_dark_ratio < 0.45:
                    out = rgb.copy()
                    for (tx0, ty0, tx1, ty1) in self._find_colored_graphic_text_rows(rgb, target_hue_deg=target_hue):
                        out[ty0:ty1, tx0:tx1] = self._remap_feathered_hsl_region(
                            rgb[ty0:ty1, tx0:tx1],
                            accent_rgb=accent_rgb,
                            protect_skin=True,
                            hue_tolerance_deg=56.0,
                        )
                    return out
                y0, y1 = int(img_h * 0.68), img_h

        out = rgb.copy()
        out[y0:y1, :] = self._remap_feathered_hsl_region(
            rgb[y0:y1, :],
            accent_rgb=accent_rgb,
            protect_skin=True,
            hue_tolerance_deg=52.0,
        )
        # Also catch any colored graphic text row above y0 on Slide 1 (e.g. top-half colored kicker/badge)
        for (tx0, ty0, tx1, ty1) in self._find_colored_graphic_text_rows(rgb, target_hue_deg=target_hue):
            if ty1 <= y0:
                out[ty0:ty1, tx0:tx1] = self._remap_feathered_hsl_region(
                    rgb[ty0:ty1, tx0:tx1],
                    accent_rgb=accent_rgb,
                    protect_skin=True,
                    hue_tolerance_deg=56.0,
                )
        return out

    # ------------------------------------------------------------------ Omni Borderless Typography Helpers
    @staticmethod
    def _measure_tracked_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, tracking_px: float) -> Tuple[int, int, int]:
        if not text:
            return 0, 0, 0
        total_w = 0.0
        min_top = 9999
        max_bot = -9999
        for idx, ch in enumerate(text):
            tb = draw.textbbox((0, 0), ch, font=font)
            cw = max(1.0, float(tb[2] - tb[0]))
            if ch == " ":
                cw = max(cw, font.size * 0.28)
            total_w += cw
            if idx < len(text) - 1:
                total_w += tracking_px
            min_top = min(min_top, tb[1])
            max_bot = max(max_bot, tb[3])
        return int(round(total_w)), max(1, max_bot - min_top), (min_top if min_top < 9999 else 0)

    def _draw_tracked_text(
        self,
        draw: ImageDraw.ImageDraw,
        text: str,
        x: int,
        y_center: int,
        font: ImageFont.FreeTypeFont,
        fill: Tuple[int, int, int, int],
        tracking_px: float = 2.0,
        align: str = "center",
        shadow: bool = True,
    ) -> int:
        tw, th, top_off = self._measure_tracked_text(draw, text, font, tracking_px)
        if align == "right":
            cur_x = float(x - tw)
        elif align == "center":
            cur_x = float(x - tw / 2.0)
        else:
            cur_x = float(x)
        draw_y = int(round(y_center - th / 2.0 - top_off))
        for idx, ch in enumerate(text):
            tb = draw.textbbox((0, 0), ch, font=font)
            cw = max(1.0, float(tb[2] - tb[0]))
            if ch == " ":
                cw = max(cw, font.size * 0.28)
            ix = int(round(cur_x))
            if shadow and ch != " ":
                draw.text((ix, draw_y + 2), ch, font=font, fill=(0, 0, 0, 215))
                draw.text((ix + 1, draw_y + 1), ch, font=font, fill=(0, 0, 0, 165))
            draw.text((ix, draw_y), ch, font=font, fill=fill)
            cur_x += cw + (tracking_px if idx < len(text) - 1 else 0.0)
        return tw

    def _draw_editorial_corner_lockup(
        self,
        canvas: Image.Image,
        middle_name: str,
        handle: str,
        accent_rgb: Tuple[int, int, int],
        mean_luma: float,
        is_right: bool = True,
        is_top: bool = True,
        compact_single_line: bool = False,
        seam_y: Optional[int] = None,
        anchor_y_override: Optional[int] = None,
        corner_std: float = 0.0,
        cover_box: Optional[Tuple[int, int, int, int]] = None,
    ) -> None:
        """
        100% Borderless Omni-Standard Corner Typography (matches Dg2pLBGAcaR Slide 3 & Slide 7):
          - ZERO black boxes, ZERO neon outlines, ZERO heavy sticker rectangles!
          - Pure editorial typography stamped directly over the seamlessly restored photo/background:
              Line 1: `BRAND NAME` (Roboto-Black, pure white `#FFFFFF`, crisp tracking)
              Line 2: `@handle` (Roboto-Bold, niche theme accent e.g. `#CCFF00`, right-aligned below)
          - Multi-pass Gaussian-blurred dark text drop shadow ONLY behind the letters so white +
            theme-color text remains effortlessly readable over dark bokeh, black headers, and photos.
          - On very bright/white corners (`mean_luma >= 120`), adds ONLY an invisible-edge feathered
            radial shadow scrim (zero hard borders or boxes) right behind the typography.
        """
        w, h = canvas.size
        ui_scale = max(0.65, w / 1080.0)
        show_handle = (not compact_single_line) and bool(handle)
        max_lockup_w = int(round(w * 0.36))

        if compact_single_line:
            max_h = max(18, int(seam_y or int(h * 0.044)))
            title_sz = max(13, min(int(round(18 * ui_scale)), int(max_h * 0.56)))
        else:
            title_sz = max(18, int(round(25.5 * ui_scale)))
        handle_sz = max(14, int(round(18.5 * ui_scale)))
        tracking = max(0.9 * ui_scale, round(title_sz * 0.05, 1))

        tmp_draw = ImageDraw.Draw(canvas)
        while title_sz > 13:
            title_font = self._load_font(title_sz, black=True)
            handle_font = self._load_font(handle_sz, black=False)
            tw, th, _ = self._measure_tracked_text(tmp_draw, middle_name, title_font, tracking)
            handle_tracking = max(0.3 * ui_scale, 0.35)
            hw, hh, _ = self._measure_tracked_text(tmp_draw, handle, handle_font, handle_tracking) if show_handle else (0, 0, 0)
            if max(tw, hw) <= max_lockup_w:
                break
            title_sz -= 1
            handle_sz = max(11, int(round(title_sz * 0.72)))
            tracking = max(0.5, round(title_sz * 0.045, 1))

        gap_lines = int(round(6 * ui_scale)) if show_handle else 0
        content_w = max(tw, hw)
        content_h = (th + gap_lines + hh) if show_handle else th
        edge_margin = int(round(20 * ui_scale))

        if compact_single_line:
            block_cy = max(10, int((seam_y or int(h * 0.044)) // 2))
            anchor_x = (w - edge_margin) if is_right else edge_margin
        else:
            anchor_x = (w - edge_margin) if is_right else edge_margin
            if anchor_y_override is not None:
                block_cy = anchor_y_override
            elif is_top:
                block_cy = max(int(round(15 * ui_scale)) + content_h // 2, int(round(h * 0.032)))
            else:
                block_cy = min(h - int(round(16 * ui_scale)) - content_h // 2, int(round(h * 0.94)))

        top_of_block = block_cy - content_h / 2.0
        title_y = int(round(top_of_block + th / 2.0)) if show_handle else block_cy
        handle_top_y = int(round(top_of_block + th + gap_lines))
        hy_center = int(round(handle_top_y + hh / 2.0))
        txt_align = "right" if is_right else "left"
        handle_tracking = max(0.3 * ui_scale, 0.35)

        # On very bright/white corners (e.g. bright sky or window glass), paint an invisible-edge
        # feathered corner gradient scrim (ZERO rectangle, ZERO border!) so borderless text pops cleanly.
        if (not compact_single_line) and mean_luma >= 115.0:
            scrim = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            scrim_arr = np.zeros((h, w, 4), dtype=np.uint8)
            cx_s = float((anchor_x - content_w * 0.5) if is_right else (anchor_x + content_w * 0.5))
            cy_s = float(block_cy)
            rx_s = max(40.0, content_w * 0.85)
            ry_s = max(24.0, content_h * 1.15)
            sy0, sy1 = max(0, int(cy_s - ry_s * 1.4)), min(h, int(cy_s + ry_s * 1.4))
            sx0, sx1 = max(0, int(cx_s - rx_s * 1.4)), min(w, int(cx_s + rx_s * 1.4))
            if sy1 > sy0 and sx1 > sx0:
                yy, xx = np.ogrid[sy0:sy1, sx0:sx1]
                d2 = ((xx - cx_s) / rx_s) ** 2 + ((yy - cy_s) / ry_s) ** 2
                # Smooth Gaussian falloff to exact 0 alpha (completely invisible boundary!)
                max_alpha = min(135.0, 58.0 + (mean_luma - 115.0) * 0.72)
                a_grid = np.clip(np.round(max_alpha * np.exp(-1.45 * d2)), 0, 255).astype(np.uint8)
                scrim_arr[sy0:sy1, sx0:sx1, 3] = a_grid
                scrim = Image.fromarray(scrim_arr, mode="RGBA")
                canvas.alpha_composite(scrim)

        # Soft Gaussian-blurred text drop-shadow layer strictly behind the letters (zero boxes!)
        shadow_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(shadow_layer)
        shadow_alpha = 240 if mean_luma >= 90.0 else 210
        for ox, oy in ((0, 2), (1, 2), (-1, 1), (0, 0)):
            self._draw_tracked_text(
                sdraw,
                middle_name,
                anchor_x + ox,
                title_y + oy,
                font=title_font,
                fill=(0, 0, 0, shadow_alpha),
                tracking_px=tracking,
                align=txt_align,
                shadow=False,
            )
            if show_handle:
                self._draw_tracked_text(
                    sdraw,
                    handle,
                    anchor_x + ox,
                    hy_center + oy,
                    font=handle_font,
                    fill=(0, 0, 0, shadow_alpha),
                    tracking_px=handle_tracking,
                    align=txt_align,
                    shadow=False,
                )
        shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=max(2.0, 3.2 * ui_scale)))
        canvas.alpha_composite(shadow_layer)

        # Crisp borderless foreground typography: pure white BRAND NAME + niche theme @handle
        fg_draw = ImageDraw.Draw(canvas)
        self._draw_tracked_text(
            fg_draw,
            middle_name,
            anchor_x,
            title_y,
            font=title_font,
            fill=(255, 255, 255, 255),
            tracking_px=tracking,
            align=txt_align,
            shadow=True,
        )
        if show_handle:
            self._draw_tracked_text(
                fg_draw,
                handle,
                anchor_x,
                hy_center,
                font=handle_font,
                fill=accent_rgb + (255,),
                tracking_px=handle_tracking,
                align=txt_align,
                shadow=True,
            )

    # ------------------------------------------------------------------ Rule 4: Per-Account Identity Swap (Omni Borderless Standard)
    def _stamp_destination_brand(
        self,
        pil_img: Image.Image,
        identity: Dict[str, str],
        accent_rgb: Tuple[int, int, int],
        slide_index: int,
        divider_y: Optional[int],
        erase_meta: Optional[Dict[str, Any]] = None,
    ) -> Image.Image:
        """
        Rule 4: Renders THIS specific destination account's own uppercase `middle_brand_name`
        and `@handle` matching Omni AI Agent (`Dgx4WMpDIIj`) — ZERO bulky boxes, ZERO leaks:
          - Thin-Border Seam Mode: compact single-line pure white tracked `middle_brand_name`
            strictly inside the thin colored border margin.
          - Slide 1 Cover with Divider Bar: borderless pure white tracked `middle_brand_name`
            flanked by thin `#CCFF00` Electric Lime hairlines (and NO redundant second corner badge!).
          - Inner Slides (Slides 2..N): ultra-slim borderless 2-line top-right lockup
            (`BRAND NAME` in `#FFFFFF` + `@handle` in `#CCFF00`).
        """
        canvas = pil_img.convert("RGBA")
        draw = ImageDraw.Draw(canvas)
        w, h = canvas.size
        ui_scale = max(0.65, w / 1080.0)
        erase_meta = erase_meta or {}

        middle_name = identity["middle_brand_name"]
        handle = identity["handle"]
        arr_rgb = np.array(pil_img.convert("RGB"))

        # 4A-ThinBorder: Compact single-line pure white tracked `middle_brand_name` inside thin border
        if erase_meta.get("thin_border_mode") and erase_meta.get("thin_border_info"):
            tb_info = erase_meta["thin_border_info"]
            seam_y = max(18, int(tb_info.get("seam_y", int(h * 0.048))))
            zone = str(tb_info.get("zone", ""))
            self._draw_editorial_corner_lockup(
                canvas,
                middle_name=middle_name,
                handle=handle,
                accent_rgb=accent_rgb,
                mean_luma=40.0,
                is_right=("left" not in zone),
                is_top=True,
                compact_single_line=True,
                seam_y=seam_y,
            )
            return canvas.convert("RGB")

        # 4A: Slide 1 Cover Divider Lockup (compact pure white + thin #CCFF00 flanking lines matching DgzybwDkd0k!)
        if slide_index == 0 and divider_y is not None:
            font_sz = max(17, int(round(21 * ui_scale)))
            tracking = max(1.2 * ui_scale, round(font_sz * 0.07, 1))
            max_div_w = int(round(w * 0.42))
            while font_sz > 14:
                brand_font = self._load_font(font_sz, black=True)
                tw_chk, _, _ = self._measure_tracked_text(draw, middle_name, brand_font, tracking)
                if tw_chk <= max_div_w:
                    break
                font_sz -= 1
                tracking = max(0.8, round(font_sz * 0.06, 1))
            cy = max(int(round(28 * ui_scale)), min(h - int(round(28 * ui_scale)), divider_y))
            tw = self._draw_tracked_text(
                draw,
                middle_name,
                w // 2,
                cy,
                font=brand_font,
                fill=(255, 255, 255, 255),
                tracking_px=tracking,
                align="center",
                shadow=True,
            )
            gap = int(round(16 * ui_scale))
            line_w = max(2, int(round(2.2 * ui_scale)))
            lx_end = (w // 2) - (tw // 2) - gap
            rx_start = (w // 2) + (tw // 2) + gap
            if lx_end > int(w * 0.14):
                draw.line([(int(w * 0.13), cy), (lx_end, cy)], fill=accent_rgb + (235,), width=line_w)
            if rx_start < int(w * 0.86):
                draw.line([(rx_start, cy), (int(w * 0.87), cy)], fill=accent_rgb + (235,), width=line_w)
            return canvas.convert("RGB")

        # 4B: Inner Slides (or Cover without divider): Ultra-slim compact 2-line corner lockup
        erased_top_left = any(z in (erase_meta.get("zones_erased") or []) for z in ("top_left_edge_strip", "top_left", "top_left_corner"))
        erased_top_right = any(z in (erase_meta.get("zones_erased") or []) for z in ("top_right_edge_strip", "top_right", "top_right_corner"))
        is_right = (not erased_top_left) or erased_top_right
        corner_patch = arr_rgb[0 : int(h * 0.075), (int(w * 0.72) if is_right else 0) : (w if is_right else int(w * 0.28))]
        if corner_patch.size > 0:
            luma_patch = 0.299 * corner_patch[:, :, 0] + 0.587 * corner_patch[:, :, 1] + 0.114 * corner_patch[:, :, 2]
            mean_luma = float(luma_patch.mean())
            corner_std = float(luma_patch.std())
        else:
            mean_luma, corner_std = 20.0, 0.0

        self._draw_editorial_corner_lockup(
            canvas,
            middle_name=middle_name,
            handle=handle,
            accent_rgb=accent_rgb,
            mean_luma=mean_luma,
            is_right=is_right,
            is_top=True,
            compact_single_line=False,
            corner_std=corner_std,
            cover_box=erase_meta.get("erased_corner_box"),
        )
        return canvas.convert("RGB")

    # ------------------------------------------------------------------ Mixed-Carousel Video Slide Static-Region Rebrander
    def _rebrand_static_video_regions(
        self,
        src_path: Path,
        out_path: Path,
        frames_rgb: List[np.ndarray],
        identity: Dict[str, str],
        accent_rgb: Tuple[int, int, int],
        target_hex: str,
        render_profile: str,
        is_cover_slide: bool = False,
    ) -> Tuple[bool, List[str], Optional[Path]]:
        """
        PART A.4 Compliant Static-Region Video Slide Rebrander:
        NEVER applies full-slide overlays or touches moving faces/video footage!
        Builds a transparent RGBA overlay ONLY for regions proven BOTH temporally static
        across the entire video AND inside genuine solid dark editorial bars/cards:
          1. Static top-right dark corner logo (e.g. `TECHNOLOGY` on editorial video cards)
          2. Static bottom editorial cover card (e.g. `——— TECHNOLOGY ———` + colored headline on solid black)
        Composites via FFmpeg `overlay=0:0` with `-c:a copy` so the moving video stays 100% smooth.
        """
        import gc as _gc
        import subprocess as _sp
        import tempfile as _tf
        import threading as _th

        global _VIDEO_FFMPEG_LOCK
        if "_VIDEO_FFMPEG_LOCK" not in globals():
            _VIDEO_FFMPEG_LOCK = _th.Lock()

        if len(frames_rgb) < 2:
            return False, [], None

        ref = frames_rgb[0]
        h, w, _ = ref.shape
        diffs = [
            np.abs(frames_rgb[i].astype(np.float32) - frames_rgb[i + 1].astype(np.float32)).mean(axis=2)
            for i in range(len(frames_rgb) - 1)
        ]
        avg_diff_map = np.mean(diffs, axis=0)  # H x W per-pixel temporal motion

        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        zones_applied: List[str] = []

        middle_name = identity["middle_brand_name"]
        handle = identity["handle"]

        # --- Check 1: Static top-right dark header logo (0..5.8% H, 70..100% W) ---
        tr_y0, tr_y1 = 0, max(24, int(h * 0.058))
        tr_x0, tr_x1 = int(w * 0.70), w
        tr_patch = ref[tr_y0:tr_y1, tr_x0:tr_x1]
        tr_motion = float(avg_diff_map[tr_y0:tr_y1, tr_x0:tr_x1].mean())
        tr_luma = 0.299 * tr_patch[:, :, 0] + 0.587 * tr_patch[:, :, 1] + 0.114 * tr_patch[:, :, 2]
        tr_dark_ratio = float((tr_luma < 52.0).mean())
        tr_white_ratio = float((tr_patch.min(axis=2) > 165).mean())

        if tr_motion < 3.5 and tr_dark_ratio >= 0.72 and 0.004 <= tr_white_ratio <= 0.30:
            # Sample true dark background color around the corner and erase competitor logo cleanly
            dark_px = tr_patch[tr_luma < 52.0]
            bg_rgb = tuple(int(c) for c in np.median(dark_px, axis=0)) if dark_px.size > 0 else (0, 0, 0)
            erase_h = max(tr_y1, int(h * 0.068))
            erase_x0 = int(w * 0.64)
            draw.rectangle([erase_x0, tr_y0, tr_x1, erase_h], fill=bg_rgb + (255,))
            # Exact Omni borderless 2-line lockup: pure white BRAND NAME + #CCFF00 @handle underneath!
            self._draw_editorial_corner_lockup(
                overlay,
                middle_name=middle_name,
                handle=handle,
                accent_rgb=accent_rgb,
                mean_luma=float(np.mean(bg_rgb)),
                is_right=True,
                is_top=True,
                compact_single_line=False,
                anchor_y_override=max(28, int(erase_h * 0.50)),
            )
            zones_applied.append("video_static_top_right_corner")

        # --- Check 2: Static bottom editorial cover card (STRICTLY Slide 1 cover only — inner video slides stay corner-logo-only!) ---
        # FIX #2: Never draw opaque bands or bottom-card overlays on inner/moving video slides!
        if is_cover_slide:
            hl_check_y0 = int(h * 0.72)
            hl_band_motion = float(avg_diff_map[hl_check_y0:h, :].mean())
            bot_patch = ref[hl_check_y0:h, :]
            bot_luma = 0.299 * bot_patch[:, :, 0] + 0.587 * bot_patch[:, :, 1] + 0.114 * bot_patch[:, :, 2]
            bot_dark_ratio = float((bot_luma < 52.0).mean())
        else:
            hl_band_motion = 99.0
            bot_dark_ratio = 0.0

        if is_cover_slide and hl_band_motion < 4.5 and bot_dark_ratio >= 0.36:
            # Find the horizontal divider line row between 56% and 74% height (catches BOTH white AND colored hairlines!)
            arr_f = ref.astype(np.float32)
            cmax_v = arr_f.max(axis=2)
            cmin_v = arr_f.min(axis=2)
            sat_v = np.where(cmax_v > 1.0, (cmax_v - cmin_v) / np.maximum(cmax_v, 1.0), 0.0)
            line_px_v = ((sat_v > 0.40) & (cmax_v > 125.0)) | (cmin_v > 175.0)
            lx0, lx1 = int(w * 0.14), int(w * 0.34)
            rx0, rx1 = int(w * 0.66), int(w * 0.86)
            div_y = None
            for ry in range(int(h * 0.56), int(h * 0.74)):
                band_any = line_px_v[max(0, ry - 2) : min(h, ry + 3), :].any(axis=0)
                fl = float(band_any[lx0:lx1].mean())
                fr = float(band_any[rx0:rx1].mean())
                if fl > 0.45 and fr > 0.45:
                    div_y = ry
                    break

            card_y0 = max(int(h * 0.56), (div_y - 24) if div_y is not None else int(h * 0.68))
            hl_motion = float(avg_diff_map[min(h - 10, card_y0 + 36) : h, :].mean())
            if hl_motion < 4.5 and (div_y is not None or bot_dark_ratio >= 0.65):
                # 2a. Feathered 36-bin dominant-hue recolor across ALL lines of the static bottom headline card!
                hl_y0 = (div_y + 18) if div_y is not None else card_y0
                hl_sub = ref[hl_y0:h, :].copy()
                hl_recolored = self._remap_feathered_hsl_region(
                    hl_sub,
                    accent_rgb=accent_rgb,
                    protect_skin=False,
                    hue_tolerance_deg=54.0,
                )
                px_diff = np.abs(hl_recolored.astype(np.int16) - hl_sub.astype(np.int16)).max(axis=2)
                changed = px_diff > 14
                if int(changed.sum()) > 120:
                    ov_arr = np.array(overlay)
                    sub_ov = ov_arr[hl_y0:h, :]
                    sub_ov[changed, :3] = hl_recolored[changed]
                    sub_ov[changed, 3] = 255
                    ov_arr[hl_y0:h, :] = sub_ov
                    overlay = Image.fromarray(ov_arr, mode="RGBA")
                    draw = ImageDraw.Draw(overlay)
                    zones_applied.append("video_static_bottom_headline_recolor")

                # 2b. Borderless Omni-style divider replacement: crisp pure WHITE tracked BRAND NAME + thin #CCFF00 hairlines!
                if div_y is not None:
                    ui_scale = max(0.65, w / 1080.0)
                    cx = w // 2
                    font_sz = max(20, int(round(24 * ui_scale)))
                    tracking = max(1.8 * ui_scale, round(font_sz * 0.10, 1))
                    div_font = self._load_font(font_sz, black=True)
                    tw, th, _ = self._measure_tracked_text(draw, middle_name, div_font, tracking)

                    # Feathered dark backdrop ONLY across the tight original competitor wordmark + old white line
                    # so zero hard rectangle/pill edges appear!
                    erase_half_w = max(int(w * 0.14), (tw // 2) + int(round(18 * ui_scale)))
                    erase_half_h = max(16, int(round(17 * ui_scale)))
                    below_sample = ref[min(h - 4, div_y + 18) : min(h, div_y + 26), cx - 120 : cx + 120]
                    bg_rgb = tuple(min(18, int(c)) for c in np.median(below_sample.reshape(-1, 3), axis=0)) if below_sample.size > 0 else (8, 8, 8)
                    # Erase old white flanking line seamlessly first (thin 7px vertical feather)
                    line_x0, line_x1 = int(w * 0.135), int(w * 0.865)
                    ov_arr = np.array(overlay)
                    for dy in range(-5, 6):
                        ry = div_y + dy
                        if 0 <= ry < h:
                            alpha_v = int(round(255 * max(0.0, 1.0 - abs(dy) / 6.0)))
                            ov_arr[ry, line_x0:line_x1, :3] = bg_rgb
                            ov_arr[ry, line_x0:line_x1, 3] = np.maximum(ov_arr[ry, line_x0:line_x1, 3], alpha_v)
                    # Erase centered competitor text (`TECHNOLOGY`) with soft feathered vertical & horizontal edges
                    ex0 = max(0, cx - erase_half_w)
                    ex1 = min(w, cx + erase_half_w)
                    ey0 = max(0, div_y - erase_half_h)
                    ey1 = min(h, div_y + erase_half_h)
                    ys = np.arange(ey0, ey1)[:, None]
                    xs = np.arange(ex0, ex1)[None, :]
                    vy = np.clip((erase_half_h - np.abs(ys - div_y)) / max(1.0, 6.0 * ui_scale), 0.0, 1.0)
                    vx = np.clip((erase_half_w - np.abs(xs - cx)) / max(1.0, 14.0 * ui_scale), 0.0, 1.0)
                    feathered_a = np.clip(np.round(vy * vx * 255.0), 0, 255).astype(np.uint8)
                    ov_arr[ey0:ey1, ex0:ex1, :3] = bg_rgb
                    ov_arr[ey0:ey1, ex0:ex1, 3] = np.maximum(ov_arr[ey0:ey1, ex0:ex1, 3], feathered_a)
                    overlay = Image.fromarray(ov_arr, mode="RGBA")
                    draw = ImageDraw.Draw(overlay)

                    # Razor-thin #CCFF00 flanking lines + pure crisp #FFFFFF tracked BRAND NAME (NO box/pill!)
                    gap = int(round(16 * ui_scale))
                    line_w = max(2, int(round(2.4 * ui_scale)))
                    draw.line([(int(w * 0.145), div_y), (cx - tw // 2 - gap, div_y)], fill=accent_rgb + (240,), width=line_w)
                    draw.line([(cx + tw // 2 + gap, div_y), (int(w * 0.855), div_y)], fill=accent_rgb + (240,), width=line_w)
                    self._draw_tracked_text(
                        draw,
                        middle_name,
                        cx,
                        div_y,
                        font=div_font,
                        fill=(255, 255, 255, 255),
                        tracking_px=tracking,
                        align="center",
                        shadow=True,
                    )
                    zones_applied.append("video_static_divider_brand")

        if not zones_applied:
            return False, [], None

        # Composite transparent RGBA overlay onto full-motion video via FFmpeg (-c:a copy)
        tmp_png = Path(_tf.gettempdir()) / f"octopus_vid_ov_{out_path.stem}.png"
        overlay.save(tmp_png, format="PNG")
        cover_jpg: Optional[Path] = None
        try:
            from renderers.video_compositor import get_best_vcodec_args
            vcodec_args = get_best_vcodec_args()
        except Exception:
            vcodec_args = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23"]
        try:
            del diffs, avg_diff_map
            _gc.collect()
        except Exception:
            pass

        is_cloud_low_mem = bool(
            os.getenv("RENDER")
            or os.getenv("RENDER_SERVICE_ID")
            or os.getenv("LOW_MEMORY_MODE", "").lower() in ("1", "true")
        )
        ff_threads = "2" if is_cloud_low_mem else "0"
        try:
            cmd = [
                "ffmpeg", "-y",
                "-threads", ff_threads,
                "-i", str(src_path),
                "-i", str(tmp_png),
                "-filter_complex", "[0:v][1:v]overlay=0:0:format=auto[v]",
                "-map", "[v]",
                "-map", "0:a?",
                *vcodec_args,
                "-pix_fmt", "yuv420p",
                "-c:a", "copy",
                "-movflags", "+faststart",
                str(out_path),
            ]
            with _VIDEO_FFMPEG_LOCK:
                res = _sp.run(cmd, stdout=_sp.PIPE, stderr=_sp.PIPE, timeout=180)
            if res.returncode != 0 or not out_path.exists():
                logger.warning(f"FFmpeg static video overlay failed: {res.stderr.decode('utf-8', 'ignore')[-300:]}")
                return False, [], None

            if is_cover_slide:
                # Save a clean rebranded Slide 1 cover JPEG for Companion Story & dashboard previews
                cover_jpg = out_path.with_suffix(".cover.jpg")
                base_rgba = Image.fromarray(ref).convert("RGBA")
                comp_rgb = Image.alpha_composite(base_rgba, overlay).convert("RGB")
                comp_rgb.save(cover_jpg, format="JPEG", quality=92, progressive=False, subsampling=2)
            return True, zones_applied, cover_jpg
        except Exception as exc:
            logger.warning(f"Static video rebranding error: {exc}")
            return False, [], None
        finally:
            try:
                tmp_png.unlink(missing_ok=True)
            except Exception:
                pass

    # ------------------------------------------------------------------ End-to-End 5-Rule Carousel Processor (All 10–14+ Slides)
    def process_carousel_for_account(
        self,
        slide_paths: List[str],
        account: Dict[str, Any],
        task_id: str,
        template: Optional[NicheTemplate] = None,
        slide_captions: Optional[List[str]] = None,
        use_remote_vision: bool = False,
        export_pdf: bool = True,
        max_slides: int = 20,
    ) -> Dict[str, Any]:
        """
        Processes EVERY slide (supports 10, 14, up to 20 slides — both images AND video slides!):
        Runs Slide 1 first, then Slides 2..N in parallel (max_workers=3), applying all 5 rules
        for ONE specific destination account, enforcing Meta's strict 4:5 (1080x1350) .. 1.91:1 (1080x566)
        baseline yuvj420p JPEG compliance, video-slide temporal+dark safety guard, and swipeable PDF export.
        Respects `raw_passthrough` (girls_dance): zero text or overlays added.
        """
        if not slide_paths:
            return {"success": False, "error": "No slide paths provided", "slides": []}

        slide_paths = slide_paths[: max(10, int(max_slides or 20))]
        niche_key = account.get("niche_id") or account.get("niche") or "ai_tech"
        tpl = template or get_template_for_niche(niche_key)
        # Upgrade #5: Per-page sub-angle accent color override (e.g. #00E5FF, #FF6B00, #A855F7, #FFD600)
        raw_acc_color = str(account.get("brand_color") or "").strip()
        if raw_acc_color.startswith("#") and len(raw_acc_color) in (4, 7):
            target_hex = raw_acc_color
        else:
            target_hex = getattr(tpl, "highlight_color", "#CCFF00") or "#CCFF00"
        accent_rgb = _hex_to_rgb(target_hex, (204, 255, 0))
        render_profile = getattr(tpl, "render_profile", "full_template")
        is_raw_passthrough = render_profile == "raw_passthrough" or getattr(tpl, "id", "") == "girls_raw"
        identity = _resolve_account_identity(account)
        captions = slide_captions or []

        VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
        def _is_video_slide(p_str: str) -> bool:
            return Path(p_str).suffix.lower() in VIDEO_EXTS

        # Step A: Inspect Slide 1 first (captures source brand + corner consensus)
        p0 = Path(slide_paths[0])
        if _is_video_slide(slide_paths[0]):
            v0 = {"provider": "video_slide", "is_promo_outro": False, "is_tweet_or_meme": False, "logo_corners": [], "has_center_emblem": False, "headline_text": ""}
        else:
            v0 = self.vision.inspect_slide(p0, slide_index=0, is_last_slide=(len(slide_paths) == 1), use_remote_vision=use_remote_vision)
        consensus_corners = list(v0.get("logo_corners") or [])

        # Step B: Inspect Slides 2..N in a 3-worker parallel OCR/Vision pool (FIX #3) & build sibling corner consensus
        vision_results: List[Dict[str, Any]] = [v0]
        if not _is_video_slide(slide_paths[0]):
            try:
                with Image.open(p0) as _im0:
                    for _eh in self._detect_edge_strip_logos(np.array(_im0.convert("RGB"))):
                        if _eh["zone"] not in consensus_corners:
                            consensus_corners.append(_eh["zone"])
            except Exception:
                pass

        def _inspect_sibling_slide(idx: int) -> Tuple[Dict[str, Any], List[str]]:
            if _is_video_slide(slide_paths[idx]):
                return (
                    {"provider": "video_slide", "is_promo_outro": False, "is_tweet_or_meme": False, "logo_corners": [], "has_center_emblem": False, "headline_text": ""},
                    [],
                )
            vi_local = self.vision.inspect_slide(
                Path(slide_paths[idx]),
                slide_index=idx,
                is_last_slide=(idx == len(slide_paths) - 1),
                use_remote_vision=use_remote_vision,
            )
            found_corners = list(vi_local.get("logo_corners") or [])
            try:
                with Image.open(slide_paths[idx]) as _imi:
                    for _eh in self._detect_edge_strip_logos(np.array(_imi.convert("RGB"))):
                        if _eh["zone"] not in found_corners:
                            found_corners.append(_eh["zone"])
            except Exception:
                pass
            return vi_local, found_corners

        is_cloud_low_mem = bool(
            os.getenv("RENDER")
            or os.getenv("RENDER_SERVICE_ID")
            or os.getenv("LOW_MEMORY_MODE", "").lower() in ("1", "true")
        )
        if len(slide_paths) > 1:
            n_inspect_workers = 1 if is_cloud_low_mem else min(6, max(3, (os.cpu_count() or 4)), len(slide_paths) - 1)
            if n_inspect_workers == 1:
                sibling_outputs = [_inspect_sibling_slide(i) for i in range(1, len(slide_paths))]
            else:
                with ThreadPoolExecutor(max_workers=n_inspect_workers) as inspect_pool:
                    sibling_outputs = list(inspect_pool.map(_inspect_sibling_slide, range(1, len(slide_paths))))
            for vi_local, found_corners in sibling_outputs:
                vision_results.append(vi_local)
                for c in found_corners:
                    if c not in consensus_corners:
                        consensus_corners.append(c)

        kept_indices = list(range(len(slide_paths)))
        dropped_slides: List[int] = []
        if not is_raw_passthrough:
            while len(kept_indices) > 1:
                last_idx = kept_indices[-1]
                if _is_video_slide(slide_paths[last_idx]):
                    break
                hint = captions[last_idx] if last_idx < len(captions) else ""
                if self._is_trailing_promo_slide(Path(slide_paths[last_idx]), last_idx, True, vision_results[last_idx], hint):
                    dropped_slides.append(last_idx)
                    kept_indices.pop()
                else:
                    break

        acc_salt = sum(ord(ch) for ch in identity["account_id"]) % 5

        def _transform_single_slide(pos_and_idx: Tuple[int, int]) -> Dict[str, Any]:
            import shutil as _shutil
            out_pos, orig_idx = pos_and_idx
            src_path = Path(slide_paths[orig_idx])
            vi = vision_results[orig_idx]

            # PART A.4: Mixed-Carousel Video Slide Safety Guard
            if _is_video_slide(str(src_path)):
                out_name = f"{task_id}_{identity['account_id']}_slide_{out_pos + 1:02d}.mp4"
                out_path = self.output_dir / out_name
                # Sample up to 4 frames to verify temporal stability & solid dark editorial card;
                # NEVER apply dark_card_full_slide_theme onto video slides!
                frames_rgb: List[np.ndarray] = []
                try:
                    cap = cv2.VideoCapture(str(src_path))
                    total_f = max(1, int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 1))
                    for frac in (0.10, 0.35, 0.65, 0.90):
                        cap.set(cv2.CAP_PROP_POS_FRAMES, min(total_f - 1, int(total_f * frac)))
                        ok, fr = cap.read()
                        if ok and fr is not None:
                            frames_rgb.append(cv2.cvtColor(fr, cv2.COLOR_BGR2RGB))
                    cap.release()
                except Exception:
                    pass
                h_v = frames_rgb[0].shape[0] if frames_rgb else 1920
                w_v = frames_rgb[0].shape[1] if frames_rgb else 1080
                v_guard = check_video_region_static_and_dark(
                    frames_rgb,
                    box=(int(h_v * 0.72), h_v, 0, w_v),
                    box_kind="bottom_card",
                )
                video_zones: List[str] = []
                cover_jpg: Optional[Path] = None
                rebranded_ok = False
                if not is_raw_passthrough and frames_rgb:
                    rebranded_ok, video_zones, cover_jpg = self._rebrand_static_video_regions(
                        src_path=src_path,
                        out_path=out_path,
                        frames_rgb=frames_rgb,
                        identity=identity,
                        accent_rgb=accent_rgb,
                        target_hex=target_hex,
                        render_profile=render_profile,
                        is_cover_slide=(out_pos == 0),
                    )
                if not rebranded_ok and src_path.resolve() != out_path.resolve():
                    # Copy clean moving video intact (zero frozen frames / zero neon bars across moving faces)
                    _shutil.copy2(str(src_path), str(out_path))
                return {
                    "slide_number": out_pos + 1,
                    "source_index": orig_idx,
                    "type": "video",
                    "filepath": str(out_path),
                    "filename": out_name,
                    "cover_frame_path": str(cover_jpg) if cover_jpg and cover_jpg.exists() else None,
                    "qa": {"bleed_detected": False, "bleed_ratio": 0.0},
                    "erase_meta": {"zones_erased": video_zones, "thin_border_mode": False, "backfill_hits": []},
                    "video_safety_guard": {**v_guard, "dark_card_full_slide_theme_blocked": True, "static_overlay_applied": rebranded_ok},
                    "aspect_meta": {"final_size": f"{w_v}x{h_v}", "padded": False},
                    "power_words": [],
                }

            with Image.open(src_path) as raw_im:
                # Fast pre-normalization: Instagram serves max 1080px width anyway; downscaling 2160x2700 -> 1080x1350
                # BEFORE OpenCV erasure & HSV retheming speeds up branding ~6x AND shrinks wire size ~4x!
                if raw_im.width > 1080:
                    scale_ratio = 1080.0 / float(raw_im.width)
                    new_h = max(2, int(round(raw_im.height * scale_ratio)))
                    raw_im = raw_im.convert("RGB").resize((1080, new_h), Image.Resampling.LANCZOS)
                else:
                    raw_im = raw_im.convert("RGB")
                before_rgb = np.array(raw_im)

            if is_raw_passthrough:
                clamped_rgb, ar_meta = enforce_meta_aspect_ratio_rgb(before_rgb)
                final_pil = Image.fromarray(clamped_rgb)
                qa = {"bleed_detected": False, "bleed_ratio": 0.0}
                erase_meta = {"zones_erased": [], "thin_border_mode": False, "backfill_hits": []}
                power_words: List[str] = []
            else:
                cleaned_rgb, divider_y, erase_meta = self._erase_competitor_marks(before_rgb, orig_idx, vi, consensus_corners)
                themed_rgb = self._retheme_accents_to_target(
                    cleaned_rgb,
                    target_hex=target_hex,
                    render_profile=render_profile,
                    divider_y=divider_y if orig_idx == 0 else None,
                    slide_index=orig_idx,
                )
                power_words = select_proportional_power_words(vi.get("headline_text") or (captions[orig_idx] if orig_idx < len(captions) else "")) if orig_idx == 0 else []
                qa = check_white_card_bleed_7x7(cleaned_rgb, themed_rgb, accent_rgb=accent_rgb)
                if qa.get("bleed_detected"):
                    logger.info(f"[{identity['handle']}] Slide {orig_idx + 1} white_card_bleed detected ({qa['bleed_ratio']}) — reverting recolor safely.")
                    themed_rgb = cleaned_rgb
                stamped_pil = self._stamp_destination_brand(
                    Image.fromarray(themed_rgb),
                    identity=identity,
                    accent_rgb=accent_rgb,
                    slide_index=out_pos,
                    divider_y=divider_y,
                    erase_meta=erase_meta,
                )
                stamped_rgb = np.array(stamped_pil.convert("RGB"))
                if stamped_rgb.shape[0] > 2 and stamped_rgb.shape[1] > 2:
                    stamped_rgb[-1, 0, 0] = np.uint8((int(stamped_rgb[-1, 0, 0]) + acc_salt + 1) % 255)
                clamped_rgb, ar_meta = enforce_meta_aspect_ratio_rgb(stamped_rgb)
                final_pil = Image.fromarray(clamped_rgb)

            out_name = f"{task_id}_{identity['account_id']}_slide_{out_pos + 1:02d}.jpg"
            out_path = self.output_dir / out_name
            # Highest Meta-compliant HD baseline yuvj420p JPEG (quality=95, progressive=False, subsampling=2)
            final_pil.save(out_path, format="JPEG", quality=95, progressive=False, subsampling=2, optimize=False)
            return {
                "slide_number": out_pos + 1,
                "source_index": orig_idx,
                "type": "image",
                "filepath": str(out_path),
                "filename": out_name,
                "qa": qa,
                "erase_meta": erase_meta,
                "aspect_meta": ar_meta,
                "power_words": power_words,
            }

        # Render Slide 1 first, then Slides 2..N (sequential on 512MB Render containers; parallel on multi-core hosts)
        ordered_pairs = list(enumerate(kept_indices))
        slide_0_res = _transform_single_slide(ordered_pairs[0])
        rest_results: List[Dict[str, Any]] = []
        if len(ordered_pairs) > 1:
            n_workers = 1 if is_cloud_low_mem else min(6, max(3, (os.cpu_count() or 4)), len(ordered_pairs) - 1)
            if n_workers == 1:
                import gc as _gc_loop
                for pair in ordered_pairs[1:]:
                    rest_results.append(_transform_single_slide(pair))
                    _gc_loop.collect()
            else:
                with ThreadPoolExecutor(max_workers=n_workers) as ex:
                    rest_results = list(ex.map(_transform_single_slide, ordered_pairs[1:]))

        final_slides = [slide_0_res] + rest_results
        pdf_path = None
        image_slide_paths = [s["filepath"] for s in final_slides if s.get("type", "image") == "image"]
        if export_pdf and image_slide_paths:
            pdf_path = self.export_swipeable_pdf_carousel(
                image_slide_paths,
                output_filename=f"{task_id}_{identity['account_id']}_carousel.pdf",
            )

        return {
            "success": True,
            "account_id": identity["account_id"],
            "handle": identity["handle"],
            "middle_brand_name": identity["middle_brand_name"],
            "initials": identity["initials"],
            "accent_color": target_hex,
            "slides_count": len(final_slides),
            "dropped_promo_indices": dropped_slides,
            "slides": final_slides,
            "pdf_carousel_path": str(pdf_path) if pdf_path else None,
            "cover_slide_path": (
                (final_slides[0].get("cover_frame_path") if final_slides else None)
                or (image_slide_paths[0] if image_slide_paths else (final_slides[0]["filepath"] if final_slides else None))
            ),
        }

    def export_swipeable_pdf_carousel(self, slide_image_paths: List[str], output_filename: str) -> Optional[Path]:
        """Exports branded carousel slides as a clean multi-page swipeable PDF document."""
        imgs = []
        is_cloud_low_mem = bool(
            os.getenv("RENDER")
            or os.getenv("RENDER_SERVICE_ID")
            or os.getenv("LOW_MEMORY_MODE", "").lower() in ("1", "true")
        )
        try:
            for p in slide_image_paths:
                if Path(p).exists():
                    im = Image.open(p).convert("RGB")
                    if is_cloud_low_mem and max(im.size) > 960:
                        im.thumbnail((720, 960), Image.Resampling.BILINEAR)
                    imgs.append(im)
            if not imgs:
                return None
            out_path = self.output_dir / output_filename
            imgs[0].save(
                out_path,
                format="PDF",
                resolution=150.0,
                save_all=True,
                append_images=imgs[1:],
            )
            return out_path
        except Exception as exc:
            logger.error(f"Swipeable PDF carousel export failed: {exc}")
            return None
        finally:
            for im in imgs:
                try:
                    im.close()
                except Exception:
                    pass
