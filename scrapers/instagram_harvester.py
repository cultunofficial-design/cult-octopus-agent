import re
import os
import time
import json
import logging
from pathlib import Path
from typing import Optional, Dict, List, Any
import requests
import yt_dlp

from config import settings

logger = logging.getLogger("InstagramHarvester")

# AI Curated directory of top-performing viral Instagram accounts by niche
RECOMMENDED_TARGET_HANDLES = {
    "quantum": [
        {"handle": "uncover.quantum", "name": "Uncover Quantum", "niche": "Quantum Computing & Deep Tech", "desc": "Top viral quantum physics demonstrations"},
        {"handle": "physicsfun", "name": "PhysicsFun", "niche": "Quantum & Experimental Physics", "desc": "Sensational physics toys & quantum levitation"},
        {"handle": "ibm_research", "name": "IBM Research", "niche": "Quantum Supercomputers", "desc": "Official IBM quantum hardware announcements"},
        {"handle": "cern", "name": "CERN", "niche": "Particle Physics", "desc": "Large Hadron Collider & antimatter research"},
    ],
    "ai": [
        {"handle": "uncover.ai", "name": "Uncover AI", "niche": "Generative AI & LLMs", "desc": "Fast-paced AI product releases and demos"},
        {"handle": "openai", "name": "OpenAI", "niche": "Frontier AI", "desc": "Sora, GPT, and reasoning model demos"},
        {"handle": "googledeepmind", "name": "Google DeepMind", "niche": "AGI & Scientific AI", "desc": "AlphaFold, Gemini, and robotics intelligence"},
        {"handle": "huggingface", "name": "Hugging Face", "niche": "Open Source AI", "desc": "Trending open source models and papers"},
    ],
    "robotics": [
        {"handle": "uncover.robotics", "name": "Uncover Robotics", "niche": "Humanoid Robotics", "desc": "Viral robotics and embodied AI clips"},
        {"handle": "bostondynamicsofficial", "name": "Boston Dynamics", "niche": "Agile Robotics", "desc": "Atlas and Spot parkour and factory tasks"},
        {"handle": "figure_robot", "name": "Figure AI", "niche": "Commercial Humanoids", "desc": "Autonomous neural-network driven humanoids"},
        {"handle": "1x_technologies", "name": "1X Technologies", "niche": "Androids", "desc": "Bipedal household and warehouse androids"},
    ],
    "space": [
        {"handle": "nasagoddard", "name": "NASA Goddard", "niche": "Space Exploration", "desc": "James Webb 4K deep space imagery"},
        {"handle": "spacex", "name": "SpaceX", "niche": "Rocket Engineering", "desc": "Starship flight tests and booster catches"},
        {"handle": "dailyoverview", "name": "Daily Overview", "niche": "Satellite Imagery", "desc": "Stunning high-res orbital satellite clips"},
    ],
    "biotech": [
        {"handle": "syntheticbioworld", "name": "Synthetic Biology", "niche": "BioTech & Genetics", "desc": "CRISPR gene editing and cellular engineering"},
        {"handle": "naturebiotech", "name": "Nature Biotechnology", "niche": "Biotech Breakthroughs", "desc": "Leading peer-reviewed biotechnology breakthroughs"},
    ]
}

class InstagramHarvester:
    def __init__(self, download_dir: Optional[Path] = None):
        self.download_dir = download_dir or settings.STORAGE_DIR
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.last_error: Optional[str] = None
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        }

    def get_recommended_handles(self, niche: Optional[str] = None) -> List[Dict]:
        """Returns AI-recommended target handles for a given niche or all niches."""
        if niche and niche.lower() in RECOMMENDED_TARGET_HANDLES:
            return RECOMMENDED_TARGET_HANDLES[niche.lower()]
        all_handles = []
        for n, handles in RECOMMENDED_TARGET_HANDLES.items():
            all_handles.extend(handles)
        return all_handles

    def get_latest_reel_from_handle(
        self,
        username: str,
        meta_ig_user_id: Optional[str] = None,
        meta_access_token: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Discovers the newest Reel for any target Instagram username.
        Tries:
        1. Meta Business Discovery API (Official, reliable)
        2. Web-based public parser fallback
        """
        clean_handle = username.lstrip("@").strip().lower()
        logger.info(f"Checking for latest reel from @{clean_handle}...")

        # 1. Official Meta Business Discovery API
        ig_user_id = meta_ig_user_id or getattr(settings, "INSTAGRAM_USER_ID", getattr(settings, "IG_USER_ID", ""))
        access_token = meta_access_token or getattr(settings, "META_GRAPH_ACCESS_TOKEN", getattr(settings, "META_ACCESS_TOKEN", ""))

        if ig_user_id and access_token:
            result = self._fetch_via_business_discovery(clean_handle, ig_user_id, access_token)
            if result:
                return result

        # 2. Public Fallback
        logger.info(f"Falling back to public discovery for @{clean_handle}...")
        return self._fetch_via_public_fallback(clean_handle)

    def get_recent_reels_from_handle(
        self,
        username: str,
        limit: int = 12,
        meta_ig_user_id: Optional[str] = None,
        meta_access_token: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Discovers the most recent N reels for a handle WITH engagement metrics (for AI scoring).
        Returns a list of dicts: reel_id, permalink, caption, timestamp, like_count, comments_count,
        source_followers, media_type, author, source_type.
        Tries Meta Business Discovery first; falls back to public mirrors (no engagement data).
        """
        clean_handle = username.lstrip("@").strip().lower()
        ig_user_id = meta_ig_user_id or getattr(settings, "INSTAGRAM_USER_ID", getattr(settings, "IG_USER_ID", ""))
        access_token = meta_access_token or getattr(settings, "META_GRAPH_ACCESS_TOKEN", getattr(settings, "META_ACCESS_TOKEN", ""))

        if ig_user_id and access_token:
            api_ver = getattr(settings, "META_GRAPH_VERSION", "v21.0")
            endpoint = f"https://graph.facebook.com/{api_ver}/{ig_user_id}"
            params = {
                "fields": (
                    f"business_discovery.username({clean_handle})"
                    f"{{followers_count,media.limit({int(limit)})"
                    f"{{id,caption,media_type,media_product_type,permalink,timestamp,like_count,comments_count}}}}"
                ),
                "access_token": access_token
            }
            try:
                res = requests.get(endpoint, params=params, timeout=15)
                if res.status_code == 200:
                    bd = res.json().get("business_discovery", {})
                    followers = bd.get("followers_count")
                    out = []
                    for item in bd.get("media", {}).get("data", []):
                        if item.get("media_type") != "VIDEO":
                            continue
                        mid = item.get("id")
                        out.append({
                            "reel_id": mid,
                            "permalink": item.get("permalink") or f"https://www.instagram.com/reel/{mid}/",
                            "caption": item.get("caption", ""),
                            "timestamp": item.get("timestamp", ""),
                            "like_count": item.get("like_count"),
                            "comments_count": item.get("comments_count"),
                            "source_followers": followers,
                            "media_type": item.get("media_product_type") or "VIDEO",
                            "author": clean_handle,
                            "source_type": "meta_business_discovery"
                        })
                    if out:
                        return out
                else:
                    logger.warning(f"Business discovery (multi) for {clean_handle} failed: {res.status_code}")
            except Exception as e:
                logger.error(f"Multi-reel business discovery error for @{clean_handle}: {e}")

        # Public mirror fallback: shortcodes only, no engagement metrics
        out: List[Dict[str, Any]] = []
        seen = set()
        mirrors = [
            (f"https://imginn.com/{clean_handle}/", r'/p/([A-Za-z0-9_-]{10,12})/'),
            (f"https://dumpor.io/v/{clean_handle}", r'https?://(?:www\.)?instagram\.com/(?:p|reel)/([A-Za-z0-9_-]{10,12})'),
        ]
        for url, pattern in mirrors:
            if out:
                break
            try:
                res = requests.get(url, headers=self.headers, timeout=10)
                if res.status_code != 200:
                    continue
                for sc in re.findall(pattern, res.text):
                    if sc in seen:
                        continue
                    seen.add(sc)
                    out.append({
                        "reel_id": sc,
                        "permalink": f"https://www.instagram.com/reel/{sc}/",
                        "caption": "",
                        "timestamp": "",
                        "like_count": None,
                        "comments_count": None,
                        "source_followers": None,
                        "media_type": "VIDEO",
                        "author": clean_handle,
                        "source_type": "public_mirror"
                    })
                    if len(out) >= limit:
                        break
            except Exception as e:
                logger.debug(f"Mirror multi-reel attempt error ({url}): {e}")
        return out

    def _fetch_via_business_discovery(self, target_username: str, ig_user_id: str, access_token: str) -> Optional[Dict[str, Any]]:
        """
        Queries official Meta Graph API Business Discovery for competitor / target handle.
        """
        api_ver = getattr(settings, "META_GRAPH_VERSION", "v21.0")
        endpoint = f"https://graph.facebook.com/{api_ver}/{ig_user_id}"
        params = {
            "fields": f"business_discovery.username({target_username}){{media.limit(5){{id,caption,media_type,permalink,timestamp,media_url}}}}",
            "access_token": access_token
        }
        try:
            res = requests.get(endpoint, params=params, timeout=12)
            if res.status_code == 200:
                data = res.json()
                media_list = data.get("business_discovery", {}).get("media", {}).get("data", [])
                # Find the most recent VIDEO (Reel)
                for item in media_list:
                    if item.get("media_type") == "VIDEO":
                        shortcode = item.get("id")
                        permalink = item.get("permalink") or f"https://www.instagram.com/reel/{shortcode}/"
                        logger.info(f"Found Reel from @{target_username} via Business Discovery: {permalink}")
                        return {
                            "reel_id": shortcode,
                            "permalink": permalink,
                            "caption": item.get("caption", ""),
                            "timestamp": item.get("timestamp", ""),
                            "author": target_username,
                            "source_type": "meta_business_discovery"
                        }
            else:
                logger.warning(f"Business discovery for {target_username} failed with status {res.status_code}: {res.text[:150]}")
        except Exception as e:
            logger.error(f"Error querying Business Discovery for @{target_username}: {e}")
        return None

    def _fetch_via_public_fallback(self, target_username: str) -> Optional[Dict[str, Any]]:
        """
        Scrapes public profile web mirror (e.g. imginn / picuki) to extract the newest reel shortcode.
        """
        # Mirror: imginn
        try:
            url = f"https://imginn.com/{target_username}/"
            res = requests.get(url, headers=self.headers, timeout=10)
            if res.status_code == 200:
                # Look for video / reel links: /p/SHORTCODE/
                matches = re.findall(r'/p/([A-Za-z0-9_-]{10,12})/', res.text)
                if matches:
                    newest_shortcode = matches[0]
                    permalink = f"https://www.instagram.com/reel/{newest_shortcode}/"
                    logger.info(f"Extracted latest reel shortcode {newest_shortcode} via public mirror")
                    return {
                        "reel_id": newest_shortcode,
                        "permalink": permalink,
                        "caption": f"Latest video clip from @{target_username}",
                        "timestamp": str(int(time.time())),
                        "author": target_username,
                        "source_type": "public_mirror"
                    }
        except Exception as e:
            logger.debug(f"Imginn mirror attempt error: {e}")

        # Mirror: dumpor
        try:
            url = f"https://dumpor.io/v/{target_username}"
            res = requests.get(url, headers=self.headers, timeout=10)
            if res.status_code == 200:
                matches = re.findall(r'https?://(?:www\.)?instagram\.com/(?:p|reel)/([A-Za-z0-9_-]{10,12})', res.text)
                if matches:
                    newest_shortcode = matches[0]
                    permalink = f"https://www.instagram.com/reel/{newest_shortcode}/"
                    logger.info(f"Extracted latest reel shortcode {newest_shortcode} via dumpor mirror")
                    return {
                        "reel_id": newest_shortcode,
                        "permalink": permalink,
                        "caption": f"Trending video from @{target_username}",
                        "timestamp": str(int(time.time())),
                        "author": target_username,
                        "source_type": "public_mirror"
                    }
        except Exception as e:
            logger.debug(f"Dumpor mirror attempt error: {e}")

        return None

    @staticmethod
    def write_session_cookie(session_id: str, cookie_path: Path, ds_user_id: str = "") -> str:
        """Generates a standard Netscape cookies.txt file for yt-dlp authentication."""
        cookie_path = Path(cookie_path)
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        exp = int(time.time()) + 86400 * 365
        content = (
            "# Netscape HTTP Cookie File\n"
            "# http://curl.haxx.se/rfc/cookie_spec.html\n\n"
            f".instagram.com\tTRUE\t/\tTRUE\t{exp}\tsessionid\t{session_id.strip()}\n"
        )
        if ds_user_id:
            content += f".instagram.com\tTRUE\t/\tTRUE\t{exp}\tds_user_id\t{ds_user_id.strip()}\n"
        cookie_path.write_text(content, encoding="utf-8")
        logger.info(f"Generated Netscape Instagram cookie file at {cookie_path}")
        return str(cookie_path)

    def _probe_video_duration(self, path: Path) -> int:
        import subprocess
        try:
            p_res = subprocess.run(
                [
                    "ffprobe", "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if p_res.returncode == 0 and p_res.stdout.strip():
                return max(1, int(float(p_res.stdout.strip())))
        except Exception:
            pass
        return 15

    def _download_via_public_mirror(self, clean_url: str, custom_id: str) -> Optional[Dict[str, Any]]:
        """
        $0 Free Tier-2B resolver: probes public Instagram OpenGraph video mirrors
        (ddinstagram / kkinstagram / vxinstagram) for a direct MP4 stream before ever touching Apify.
        """
        import html as _html
        m_sc = re.search(r"/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{6,20})", clean_url)
        if not m_sc:
            return None
        sc = m_sc.group(1)
        out_path = self.download_dir / f"{custom_id}_raw.mp4"
        mirror_urls = [
            f"https://www.ddinstagram.com/reel/{sc}/",
            f"https://kkinstagram.com/reel/{sc}/",
            f"https://vxinstagram.com/reel/{sc}/",
        ]
        headers = {
            "User-Agent": "TelegramBot (like TwitterBot)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        for m_url in mirror_urls:
            try:
                r = requests.get(m_url, headers=headers, timeout=10, allow_redirects=True)
                if r.status_code != 200 or not r.text:
                    continue
                vid_candidates = []
                for pat in (
                    r'<meta[^>]+property=["\']og:video(?::secure_url)?["\'][^>]+content=["\'](https?://[^"\']+)["\']',
                    r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+property=["\']og:video(?::secure_url)?["\']',
                    r'<source[^>]+src=["\'](https?://[^"\']+\.mp4[^"\']*)["\']',
                ):
                    for found in re.findall(pat, r.text, re.IGNORECASE):
                        u = _html.unescape(found).strip()
                        if u and u not in vid_candidates:
                            vid_candidates.append(u)
                if not vid_candidates:
                    continue
                for v_url in vid_candidates[:2]:
                    try:
                        with requests.get(v_url, headers={"User-Agent": self.headers["User-Agent"]}, stream=True, timeout=25) as rs:
                            rs.raise_for_status()
                            ctype = (rs.headers.get("Content-Type") or "").lower()
                            if "text/html" in ctype:
                                continue
                            with open(out_path, "wb") as f_out:
                                for chunk in rs.iter_content(chunk_size=65536):
                                    if chunk:
                                        f_out.write(chunk)
                        if out_path.exists() and out_path.stat().st_size > 50000:
                            # Extract optional description/author from og:description / og:title
                            desc_m = re.search(r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']*)["\']', r.text, re.IGNORECASE)
                            title_m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']*)["\']', r.text, re.IGNORECASE)
                            desc = _html.unescape(desc_m.group(1)).strip() if desc_m else ""
                            title = _html.unescape(title_m.group(1)).strip() if title_m else f"Instagram Reel {custom_id}"
                            author = ""
                            am = re.search(r"@([A-Za-z0-9._]{2,30})", title)
                            if am:
                                author = am.group(1)
                            logger.info(f"Free public mirror ({m_url}) downloaded {out_path.stat().st_size} bytes -> {out_path.name}")
                            return {
                                "filepath": str(out_path),
                                "media_kind": "reel",
                                "tier": "tier2_free_web_resolver",
                                "shortCode": sc,
                                "title": title[:80],
                                "description": desc,
                                "duration": self._probe_video_duration(out_path),
                                "author": author,
                                "source_url": clean_url,
                            }
                    except Exception:
                        continue
            except Exception as exc:
                logger.debug(f"Public mirror {m_url} skipped: {exc}")
        return None

    def _download_via_free_resolvers(self, permalink: str, custom_id: str) -> Optional[Dict[str, Any]]:
        """
        Multi-provider $0 Free Serverless Web Resolver chain (Tier 2).
        Exhausts free CDN/mirror resolvers BEFORE ever escalating to Apify:
          2A. indown.io direct CDN resolver (fast 2-attempt pass)
          2B. Public OpenGraph mirror video probe (ddinstagram / kkinstagram / vxinstagram)
        """
        clean_url = permalink.strip()
        shortcode_match = re.search(r"/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{6,20})", permalink)
        if shortcode_match:
            clean_url = f"https://www.instagram.com/reel/{shortcode_match.group(1)}/"

        res_indown = self._download_via_web_resolver(clean_url, custom_id, max_attempts=2)
        if res_indown and res_indown.get("filepath") and Path(res_indown["filepath"]).exists():
            res_indown.setdefault("media_kind", "reel")
            res_indown["tier"] = "tier2_free_web_resolver"
            return res_indown

        res_mirror = self._download_via_public_mirror(clean_url, custom_id)
        if res_mirror and res_mirror.get("filepath") and Path(res_mirror["filepath"]).exists():
            return res_mirror

        return None

    def _download_via_web_resolver(self, permalink: str, custom_id: str, max_attempts: int = 2) -> Optional[Dict[str, Any]]:
        """
        Serverless web resolver fallback for age-gated, login-walled, or audience-restricted Reels.
        Resolves direct Instagram CDN stream URLs (scontent*.cdninstagram.com) without requiring
        local browser session cookies or DPAPI decryption.
        """
        import html

        clean_url = permalink.strip()
        shortcode_match = re.search(r'/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{6,20})', permalink)
        if shortcode_match:
            clean_url = f"https://www.instagram.com/reel/{shortcode_match.group(1)}/"

        out_path = self.download_dir / f"{custom_id}_raw.mp4"
        logger.info(f"Triggering $0 free web resolver (indown.io) for Reel {clean_url} -> {out_path.name}")

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9"
        }

        for attempt in range(1, max(1, int(max_attempts)) + 1):
            try:
                s = requests.Session()
                s.headers.update(headers)
                r_home = s.get("https://indown.io/reels", timeout=12)
                ref_m = re.search(r'name=["\']referer["\']\s+value=["\']([^"\']+)["\']', r_home.text)
                tok_m = re.search(r'name=["\']_token["\']\s+value=["\']([^"\']+)["\']', r_home.text)
                if not ref_m or not tok_m:
                    logger.debug(f"Web resolver attempt {attempt}: tokens not found")
                    time.sleep(1)
                    continue

                payload = {
                    "referer": ref_m.group(1),
                    "_token": tok_m.group(1),
                    "link": clean_url
                }
                r_dl = s.post("https://indown.io/download", data=payload, timeout=20)
                if r_dl.status_code != 200:
                    logger.debug(f"Web resolver attempt {attempt}: status {r_dl.status_code}")
                    time.sleep(1)
                    continue

                matches = re.findall(r'href=["\'](https?://[^"\']*cdninstagram[^"\']*mp4[^"\']*)["\']', r_dl.text)
                if not matches:
                    matches = re.findall(r'href=["\'](https?://[^"\']*indown\.io/fetch\?url=[^"\']*)["\']', r_dl.text)
                if not matches:
                    matches = re.findall(r'href=["\'](https?://[^"\']*\.mp4[^"\']*)["\']', r_dl.text)

                if not matches:
                    logger.debug(f"Web resolver attempt {attempt}: no stream links in response")
                    time.sleep(1)
                    continue

                video_stream_url = html.unescape(matches[0])
                logger.info(f"Web resolver discovered video CDN stream: {video_stream_url[:75]}...")
                with s.get(video_stream_url, stream=True, timeout=35) as r_stream:
                    r_stream.raise_for_status()
                    with open(out_path, "wb") as f_out:
                        for chunk in r_stream.iter_content(chunk_size=65536):
                            if chunk:
                                f_out.write(chunk)

                if out_path.exists() and out_path.stat().st_size > 50000:
                    logger.info(f"Web resolver successfully downloaded {out_path.stat().st_size} bytes to {out_path.name}")
                    dur = self._probe_video_duration(out_path)
                    # Best-effort $0 metadata lookup from public embed HTML (real caption + @author, never fake placeholders!)
                    real_desc = ""
                    real_author = ""
                    try:
                        sc_m = re.search(r"/(?:reel|reels|p|tv)/([A-Za-z0-9_-]{6,20})", clean_url)
                        if sc_m:
                            emb_r = requests.get(
                                f"https://www.instagram.com/p/{sc_m.group(1)}/embed/captioned/",
                                headers=headers,
                                timeout=8,
                            )
                            if emb_r.status_code == 200 and emb_r.text:
                                u_m = re.search(r'class="[^"]*UsernameText[^"]*"[^>]*>([^<]+)<', emb_r.text)
                                if u_m:
                                    real_author = html.unescape(u_m.group(1)).strip().lstrip("@")
                                c_m = re.search(r'class="[^"]*Caption[^"]*"[^>]*>(.*?)</div>', emb_r.text, re.S)
                                if c_m:
                                    c_txt = re.sub(r"<[^>]+>", " ", c_m.group(1))
                                    c_txt = html.unescape(re.sub(r"\s+", " ", c_txt)).strip()
                                    if real_author and c_txt.lower().startswith(real_author.lower()):
                                        c_txt = c_txt[len(real_author):].strip()
                                    c_txt = re.sub(r"\s*view all \d+ comments.*$", "", c_txt, flags=re.I).strip()
                                    if len(c_txt) >= 6:
                                        real_desc = c_txt[:400]
                    except Exception:
                        pass
                    return {
                        "filepath": str(out_path),
                        "media_kind": "reel",
                        "tier": "tier2_free_web_resolver",
                        "title": real_desc[:80] if real_desc else "",
                        "description": real_desc,
                        "duration": dur,
                        "author": real_author,
                    }
            except Exception as w_err:
                logger.warning(f"Web resolver attempt {attempt} error: {w_err}")
                time.sleep(1.2)

        return None

    def download_reel(self, permalink: str, custom_id: str) -> Optional[Dict[str, Any]]:
        """
        Downloads high-res MP4 video from an Instagram Reel permalink or direct MP4 stream using yt-dlp,
        with local file caching and direct stream fallback.
        """
        self.last_error = None
        # 1. Clean tracking parameters from Instagram URL
        clean_url = permalink.strip()
        shortcode_match = re.search(r'/(?:reel|p|tv)/([A-Za-z0-9_-]{10,14})', permalink)
        if shortcode_match:
            clean_url = f"https://www.instagram.com/reel/{shortcode_match.group(1)}/"

        # 2. Check local cache first
        for ext in [".mp4", "_raw.mp4"]:
            cached_candidate = self.download_dir / f"{custom_id}{ext}"
            if cached_candidate.exists() and cached_candidate.stat().st_size > 50000:
                logger.info(f"Local cache hit for {custom_id}: {cached_candidate}")
                return {
                    "filepath": str(cached_candidate),
                    "title": f"Cached Reel {custom_id}",
                    "description": "Cached media stream ready for multi-account synthesis",
                    "duration": 15,
                    "author": "cached_source"
                }

        # 3. Direct MP4 stream URL check
        if permalink.startswith("http") and (".mp4" in permalink or "mixkit.co" in permalink or "fbcdn.net" in permalink):
            try:
                out_path = self.download_dir / f"{custom_id}_raw.mp4"
                logger.info(f"Downloading direct MP4 stream: {permalink[:60]}... to {out_path.name}")
                with requests.get(permalink, headers=self.headers, stream=True, timeout=25) as r:
                    r.raise_for_status()
                    with open(out_path, "wb") as f_out:
                        for chunk in r.iter_content(chunk_size=65536):
                            if chunk:
                                f_out.write(chunk)
                if out_path.exists() and out_path.stat().st_size > 10000:
                    return {
                        "filepath": str(out_path),
                        "title": f"Ingested Reel {custom_id}",
                        "description": "Direct stream parsed successfully",
                        "duration": 15,
                        "author": "direct_stream"
                    }
            except Exception as direct_err:
                logger.warning(f"Direct stream download failed, falling back to yt-dlp: {direct_err}")

        # 4. Enhanced yt-dlp download
        out_template = str(self.download_dir / f"{custom_id}_raw.%(ext)s")
        proxy = getattr(settings, "SCRAPER_PROXY", "") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY")
        cookies_file = getattr(settings, "INSTAGRAM_COOKIES_FILE", "")
        if not cookies_file:
            default_cookie = settings.STORAGE_DIR / "cookies.txt"
            if default_cookie.exists():
                cookies_file = str(default_cookie)

        # Check for INSTAGRAM_SESSION_ID in settings / env
        session_id = getattr(settings, "INSTAGRAM_SESSION_ID", "") or os.getenv("INSTAGRAM_SESSION_ID", "")
        if session_id and (not cookies_file or not Path(cookies_file).exists()):
            default_cookie = settings.STORAGE_DIR / "cookies.txt"
            cookies_file = self.write_session_cookie(session_id, default_cookie)

        def _duration_filter(info_dict, *, incomplete):
            dur = info_dict.get("duration")
            if dur is not None and dur > 120:
                return "Video is too long (> 120s)"
            return None

        ydl_opts = {
            "format": "bestvideo+bestaudio/best[ext=mp4]/best",
            "outtmpl": out_template,
            "quiet": True,
            "no_warnings": True,
            "merge_output_format": "mp4",
            "match_filter": _duration_filter,
            "socket_timeout": 15,
            "concurrent_fragment_downloads": 4,
            "buffersize": 1048576,
            "nocheckcertificate": True,
            "noplaylist": True,
            "http_headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            }
        }
        if proxy:
            ydl_opts["proxy"] = proxy
        if cookies_file and Path(cookies_file).exists():
            ydl_opts["cookiefile"] = str(cookies_file)

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(clean_url, download=True)
                if not info:
                    logger.warning(f"Could not extract info for {clean_url}, activating web resolver fallback...")
                    fallback_res = self._download_via_web_resolver(clean_url, custom_id)
                    if fallback_res:
                        self.last_error = None
                        return fallback_res
                    self.last_error = f"Could not extract info for {clean_url}"
                    return None

                filepath = Path(ydl.prepare_filename(info))
                if not filepath.exists():
                    mp4_candidate = filepath.with_suffix(".mp4")
                    if mp4_candidate.exists():
                        filepath = mp4_candidate

                return {
                    "filepath": str(filepath),
                    "title": info.get("title") or info.get("description", "")[:60],
                    "description": info.get("description", ""),
                    "duration": info.get("duration", 0),
                    "author": info.get("uploader") or info.get("channel", "")
                }
        except Exception as e:
            err_str = str(e)
            logger.warning(f"yt-dlp encountered error for {clean_url}: {e}. Triggering web resolver fallback...")
            fallback_res = self._download_via_web_resolver(clean_url, custom_id)
            if fallback_res:
                self.last_error = None
                return fallback_res

            if "isn't available to everyone" in err_str.lower() or "certain audiences" in err_str.lower():
                self.last_error = "Instagram restricted access to this Reel (requires login / age-gated audience)."
            elif "empty media response" in err_str.lower():
                self.last_error = "Instagram sent an empty response (requires login session / cookies)."
            else:
                self.last_error = err_str
            logger.error(f"All download methods failed for {clean_url}: {e}")
            return None
