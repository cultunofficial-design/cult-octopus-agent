"""
Slide Vision Architect (Omni Flagship Blueprint Rule 5).
Fast Vision AI failover with process-level circuit breaker:
  - Primary: Gemini 2.5/2.0 Flash (401/403 immediate failover; 429 60s cooldown)
  - Failover: Groq Llama-4 Vision (meta-llama/llama-4-scout-17b-16e-instruct)
  - Downscales images to max 768px JPEG (quality 82) before base64 upload
  - Includes 7x7 local background patch white_card_bleed QA guard
"""
import base64
import io
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import requests
from PIL import Image

from config import settings

logger = logging.getLogger("SlideVisionArchitect")
_OCR_LOCK = threading.Lock()

# Process-level Gemini circuit breaker state
_GEMINI_DISABLED = False
_GEMINI_COOLDOWN_UNTIL = 0.0

PROMO_CTA_PATTERNS = [
    r"link\s+in\s+(our\s+|the\s+)?bio",
    r"\bnewsletter\b",
    r"follow\s+(us|now|for\s+more|@?[a-z0-9_.]+\s+for)",
    r"never\s+come\s+across\s+this\s+page\s+again",
    r"we\s+share\s+major\s+(updates|stories|news)",
    r"happening\s+around\s+the\s+world",
    r"turn\s+on\s+post\s+notifications",
    r"check\s+out\s+our\s+(other\s+page|website|app|store)",
    r"never\s+miss\s+a\s+(story|post|update)",
    r"\bsubscribe\s+(now|today|free|to\s+our)\b",
    r"\bjoin\s+(our|the)\s+(community|waitlist|discord|telegram|channel|newsletter)\b",
    r"\b(promo|discount|coupon)\s+code\b",
    r"\buse\s+code\b",
    r"\b\d+%\s*off\b",
    r"\bsponsored\s+by\b",
    r"\b(shop|buy|order|sign\s+up|download)\s+(now|today|free)\b",
    r"\btap\s+the\s+link\b",
    r"\bdm\s+(us|me)\b",
    r"\bcomment\s+[\"']?[a-z0-9]+[\"']?\s+(to\s+get|for\s+the\s+link)\b",
    r"\bvisit\s+our\s+website\b",
    r"\bpaid\s+partnership\b",
    r"\bget\s+your\s+free\s+(guide|ebook|copy|trial)\b",
]


def downscale_image_to_jpeg_b64(image_path: Path, max_dim: int = 768, quality: int = 82) -> str:
    """Downscales a slide image to <= 768px JPEG (q=82) for ~50-70% faster Vision calls."""
    with Image.open(image_path) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        scale = min(1.0, float(max_dim) / max(w, h, 1))
        if scale < 1.0:
            rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def check_white_card_bleed_7x7(
    before_rgb: np.ndarray,
    after_rgb: np.ndarray,
    accent_rgb: Tuple[int, int, int] = (204, 255, 0),
) -> Dict[str, Any]:
    """
    Rule 5 white_card_bleed QA guard using a 7x7 local background patch check.
    Ensures tightly stacked bold white headlines on dark cards are never false-reverted,
    while catching actual accent color bleeding onto bright white paper/card backgrounds.
    """
    if before_rgb.shape != after_rgb.shape:
        return {"bleed_detected": False, "bleed_ratio": 0.0}

    # Find pixels changed into the target accent color
    diff = np.abs(after_rgb.astype(np.int16) - before_rgb.astype(np.int16)).max(axis=2)
    accent_dist = np.abs(after_rgb.astype(np.int16) - np.array(accent_rgb, dtype=np.int16)).mean(axis=2)
    changed_mask = (diff > 25) & (accent_dist < 55)
    changed_count = int(changed_mask.sum())
    if changed_count == 0:
        return {"bleed_detected": False, "bleed_ratio": 0.0, "changed_pixels": 0}

    # Check 7x7 local background median luminance on the BEFORE image around changed pixels
    h, w, _ = before_rgb.shape
    luma_before = (0.299 * before_rgb[:, :, 0] + 0.587 * before_rgb[:, :, 1] + 0.114 * before_rgb[:, :, 2])
    ys, xs = np.where(changed_mask)
    step = max(1, len(ys) // 400)  # sample up to 400 points deterministically
    bright_bg_hits = 0
    samples = 0
    for y, x in zip(ys[::step], xs[::step]):
        y0, y1 = max(0, y - 3), min(h, y + 4)
        x0, x1 = max(0, x - 3), min(w, x + 4)
        patch = luma_before[y0:y1, x0:x1]
        # True white card background has dark quantile > 195 inside 7x7 patch;
        # Bold white text on dark background has low 25th-percentile luma (< 140)
        if float(np.percentile(patch, 25)) > 195.0:
            bright_bg_hits += 1
        samples += 1

    bleed_ratio = bright_bg_hits / max(1, samples)
    return {
        "bleed_detected": bleed_ratio > 0.35,
        "bleed_ratio": round(bleed_ratio, 4),
        "changed_pixels": changed_count,
    }


def extract_bright_and_colored_text_mask(rgb: np.ndarray) -> np.ndarray:
    """
    Produces a binary mask highlighting both bright white AND vivid colored text on dark/colored cards:
    matches `maxCh > 140 || luma > 130` per Omni Flagship spec so colored promo CTAs & logos are never missed.
    """
    max_ch = rgb.max(axis=2)
    luma = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    mask = ((max_ch > 140) | (luma > 130)).astype(np.uint8) * 255
    return mask


def extract_white_channel_edge_strip(rgb: np.ndarray, scale_x: float = 2.0, scale_y: float = 3.6) -> np.ndarray:
    """
    Isolates bright white logos (`minCh > 165`) on vivid colored magazine borders (red/orange/blue)
    and un-stretches flat wide wordmarks (`scaleX=2.0, scaleY=3.6`) for OCR/detection.
    """
    import cv2
    min_ch = rgb.min(axis=2)
    white_mask = (min_ch > 165).astype(np.uint8) * 255
    h, w = white_mask.shape[:2]
    new_w = max(1, int(round(w * scale_x)))
    new_h = max(1, int(round(h * scale_y)))
    return cv2.resize(white_mask, (new_w, new_h), interpolation=cv2.INTER_CUBIC)


def detect_local_promo_outro_card(rgb: np.ndarray) -> Tuple[bool, str]:
    """
    Pure OpenCV/NumPy Layer-3 fallback for trailing promotional/CTA outro slides when both
    Vision AI and local Tesseract are unavailable.
    Catches flat-background centered CTA cards (e.g. 'FOLLOW US / LINK IN BIO / NEWSLETTER')
    with >=75% uniform background, >=88% clean top/bottom margins, and centered ink (0.6%..32%),
    while never false-dropping photographic slides or full-bleed infographics.
    """
    if rgb is None or rgb.size == 0 or rgb.ndim != 3:
        return False, ""
    arr = rgb.astype(np.float32)
    h, w, _ = arr.shape
    if h < 100 or w < 100:
        return False, ""
    border = np.concatenate([
        arr[: int(h * 0.12), :, :].reshape(-1, 3),
        arr[int(h * 0.85) :, :, :].reshape(-1, 3),
        arr[:, : int(w * 0.08), :].reshape(-1, 3),
        arr[:, int(w * 0.92) :, :].reshape(-1, 3),
    ], axis=0)
    bg = np.median(border, axis=0)
    dist = np.abs(arr - bg).mean(axis=2)
    uniform_bg = float((dist <= 18.0).mean())
    outer = np.concatenate([dist[: int(h * 0.18), :].ravel(), dist[int(h * 0.82) :, :].ravel()])
    outer_uniform = float((outer <= 18.0).mean())
    center = dist[int(h * 0.18) : int(h * 0.82), int(w * 0.08) : int(w * 0.92)]
    center_ink_mask = center > 45.0
    center_ink = float(center_ink_mask.mean())
    if uniform_bg >= 0.75 and outer_uniform >= 0.88 and 0.006 <= center_ink <= 0.32:
        # Distinguish centered Promo/CTA outro cards from left-aligned Tweet/X screenshots:
        # Promo cards ("FOLLOW US / LINK IN BIO / NEWSLETTER") are horizontally centered;
        # tweets ("@theo / I'm not ready Sam") sit strongly on the left half with an empty right side.
        ys_i, xs_i = np.where(center_ink_mask)
        if xs_i.size > 0:
            cw = max(1, center.shape[1])
            ink_cx = float(xs_i.mean()) / cw
            right_share = float((xs_i >= cw * 0.50).mean())
            if not (0.36 <= ink_cx <= 0.64 and 0.22 <= right_share <= 0.78):
                return False, ""
        return True, f"flat promo/CTA outro card (uniform={uniform_bg:.2f}, margin={outer_uniform:.2f}, ink={center_ink:.3f})"
    return False, ""


def ocr_image_optional(img_arr: np.ndarray) -> str:
    """Runs optional local pytesseract OCR if installed (serialized + downscaled + OMP_THREAD_LIMIT=1 for 512MB RAM safety), fixing 'Al' -> 'AI'."""
    try:
        import shutil as _shutil
        import pytesseract
        if not _shutil.which("tesseract"):
            for cand in (
                r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
                r"D:\anaconda3\Library\bin\tesseract.exe",
            ):
                if Path(cand).exists():
                    pytesseract.pytesseract.tesseract_cmd = cand
                    break
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")
        pil_im = Image.fromarray(img_arr)
        if max(pil_im.size) > 900:
            pil_im.thumbnail((900, 900), Image.Resampling.BILINEAR)
        with _OCR_LOCK:
            txt = pytesseract.image_to_string(pil_im, config="--psm 6") or ""
        return re.sub(r"\bAl\b", "AI", txt).strip()
    except Exception:
        return ""


def is_promo_cta_text(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    return any(re.search(pat, low) for pat in PROMO_CTA_PATTERNS)


class SlideVisionArchitect:
    """Fast Vision AI analyzer with Gemini -> Groq Llama-4 Vision failover."""

    def __init__(self, gemini_key: Optional[str] = None, groq_key: Optional[str] = None):
        self.gemini_key = (gemini_key if gemini_key is not None else settings.GEMINI_API_KEY).strip()
        self.groq_key = (groq_key if groq_key is not None else settings.GROQ_API_KEY).strip()

    def _call_gemini(self, b64_jpeg: str, prompt: str) -> Optional[Dict[str, Any]]:
        global _GEMINI_DISABLED, _GEMINI_COOLDOWN_UNTIL
        if not self.gemini_key or _GEMINI_DISABLED or time.time() < _GEMINI_COOLDOWN_UNTIL:
            return None

        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-2.5-flash:generateContent?key={self.gemini_key}"
        )
        payload = {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64_jpeg}},
                ]
            }],
            "generationConfig": {"response_mime_type": "application/json", "temperature": 0.1},
        }
        try:
            res = requests.post(url, json=payload, timeout=20)
            if res.status_code in (401, 403) or (res.status_code == 400 and "API_KEY_INVALID" in res.text):
                _GEMINI_DISABLED = True
                logger.warning("Gemini Vision auth rejected (401/403/API_KEY_INVALID) — tripping circuit breaker to Groq Llama-4 Vision.")
                return None
            if res.status_code == 429:
                _GEMINI_COOLDOWN_UNTIL = time.time() + 60.0
                logger.warning("Gemini Vision rate limited (429) — 60s cooldown, failing over to Groq Llama-4 Vision.")
                return None
            if res.status_code != 200:
                return None
            text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text)
        except Exception as exc:
            logger.debug(f"Gemini Vision call error: {exc}")
            return None

    def _call_groq_vision(self, b64_jpeg: str, prompt: str) -> Optional[Dict[str, Any]]:
        if not self.groq_key:
            return None
        url = "https://api.groq.com/openai/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.groq_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": "meta-llama/llama-4-scout-17b-16e-instruct",
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_jpeg}"}},
                ],
            }],
        }
        try:
            res = requests.post(url, headers=headers, json=payload, timeout=25)
            if res.status_code != 200:
                return None
            content = res.json()["choices"][0]["message"]["content"]
            return json.loads(content)
        except Exception as exc:
            logger.debug(f"Groq Llama-4 Vision call error: {exc}")
            return None

    def inspect_slide(
        self,
        image_path: Path,
        slide_index: int = 0,
        is_last_slide: bool = False,
        use_remote_vision: bool = True,
    ) -> Dict[str, Any]:
        """
        Inspects a slide for competitor logos, promo outro CTAs, tweet/meme Content Shield,
        and headline text. Gracefully falls back to deterministic CV heuristics offline.
        """
        default_result = {
            "provider": "local_cv",
            "is_promo_outro": False,
            "promo_reason": "",
            "is_tweet_or_meme": False,
            "detected_brand": "",
            "headline_text": "",
            "logo_corners": [],
            "has_center_emblem": False,
        }

        if not use_remote_vision or (not self.gemini_key and not self.groq_key):
            return default_result

        prompt = (
            "Analyze this Instagram carousel slide image and respond ONLY in JSON with keys: "
            "is_promo_outro (bool: true ONLY if this is a competitor self-promo/outro CTA slide containing phrases like "
            "'link in bio', 'newsletter', 'follow us', 'follow now', 'never come across this page again', 'we share major updates'), "
            "promo_reason (string), "
            "is_tweet_or_meme (bool: true if it is a screenshot of a tweet/X post or meme), "
            "detected_brand (string: competitor brand/handle visible on the slide, or ''), "
            "headline_text (string: main headline text if any, fixing OCR 'Al' -> 'AI'), "
            "logo_corners (list of strings from ['top_left','top_right','bottom_left','bottom_right','top_center']), "
            "has_center_emblem (bool: true if a brand wordmark or circular emblem sits on a horizontal divider bar)."
        )
        try:
            b64 = downscale_image_to_jpeg_b64(Path(image_path), max_dim=768, quality=82)
        except Exception:
            return default_result

        parsed = self._call_gemini(b64, prompt)
        provider = "gemini_flash"
        if not parsed:
            parsed = self._call_groq_vision(b64, prompt)
            provider = "groq_llama4_vision"
        if not parsed or not isinstance(parsed, dict):
            return default_result

        headline = str(parsed.get("headline_text") or "")
        headline = re.sub(r"\bAl\b", "AI", headline)
        is_promo = bool(parsed.get("is_promo_outro")) and (slide_index > 0)
        if is_promo and parsed.get("promo_reason") and not is_promo_cta_text(parsed.get("promo_reason") + " " + headline):
            # Require actual promo CTA evidence (never drop real content photos with just a corner mark)
            if not is_last_slide:
                is_promo = False

        return {
            "provider": provider,
            "is_promo_outro": is_promo,
            "promo_reason": str(parsed.get("promo_reason") or ""),
            "is_tweet_or_meme": bool(parsed.get("is_tweet_or_meme")),
            "detected_brand": str(parsed.get("detected_brand") or ""),
            "headline_text": headline,
            "logo_corners": list(parsed.get("logo_corners") or []),
            "has_center_emblem": bool(parsed.get("has_center_emblem")),
        }
