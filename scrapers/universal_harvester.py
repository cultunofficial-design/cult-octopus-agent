import os
import re
import time
import logging
from pathlib import Path
from typing import Optional, Dict, Any, Tuple
from urllib.parse import urlparse, parse_qs
import requests
import yt_dlp

from config import settings

logger = logging.getLogger("UniversalHarvester")

class UniversalContentHarvester:
    """
    Universal multi-platform video harvester that ingests, downloads, and normalizes
    high-res vertical media with 100% original audio preserved from:
    - Instagram (Reels and Posts)
    - YouTube Shorts and Videos
    - Snapchat (Spotlight and Stories)
    - Twitter / X (Video Posts and Broadcasts)
    - Reddit (v.redd.it DASH streams with separate audio auto-merged via FFmpeg)
    - TikTok (Standard and short links)
    - Direct MP4 / Video streams
    """

    def __init__(self, download_dir: Optional[Path] = None):
        self.download_dir = download_dir or settings.STORAGE_DIR
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.last_error: Optional[str] = None
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,video/*,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9"
        }

    @classmethod
    def unroll_url(cls, url: str) -> str:
        from urllib.parse import unquote
        clean_url = url.strip()
        shortlink_domains = ["youtu.be", "t.co", "bit.ly", "tinyurl.com", "vm.tiktok.com", "vt.tiktok.com"]
        parsed = urlparse(clean_url)
        domain = parsed.netloc.lower()

        def _extract_canonical_ig(candidate: str) -> Optional[str]:
            if not candidate:
                return None
            # Recover /reel/<sc>/ or /p/<sc>/ even if Instagram redirected a cloud IP to /accounts/login/?next=...
            p_cand = urlparse(candidate)
            qs = parse_qs(p_cand.query)
            to_check = [candidate]
            if "next" in qs and qs["next"]:
                nxt = unquote(qs["next"][0])
                to_check.insert(0, f"https://www.instagram.com{nxt}" if nxt.startswith("/") else nxt)
            for item in to_check:
                m = re.search(r"/(reel|reels|p|tv)/([A-Za-z0-9_-]{6,20})", item)
                if m:
                    kind = "reel" if m.group(1) in ("reel", "reels") else m.group(1)
                    return f"https://www.instagram.com/{kind}/{m.group(2)}/"
            return None

        if any(short in domain for short in shortlink_domains) or "/t/" in parsed.path or "/share/" in parsed.path:
            # 1. Step-by-step Location inspection (catches /share/ -> /reel/ BEFORE cloud-IP login redirect)
            if "/share/" in parsed.path and ("instagram.com" in domain or "instagr.am" in domain):
                for ua in (
                    "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                ):
                    try:
                        cur = clean_url
                        for _ in range(6):
                            r_hop = requests.get(cur, headers={"User-Agent": ua}, allow_redirects=False, timeout=8)
                            loc = r_hop.headers.get("Location") or r_hop.headers.get("location") or ""
                            if loc:
                                if loc.startswith("/"):
                                    loc = f"https://www.instagram.com{loc}"
                                ig_canon = _extract_canonical_ig(loc)
                                if ig_canon:
                                    logger.info(f"Unrolled IG share link {clean_url} -> {ig_canon}")
                                    return ig_canon
                                cur = loc
                                continue
                            # Check og:url / canonical in HTML response when crawler UA gets 200
                            if r_hop.status_code == 200 and r_hop.text:
                                m_og = re.search(r'https://www\.instagram\.com/(?:reel|p|tv)/[A-Za-z0-9_-]{6,20}/?', r_hop.text)
                                if m_og:
                                    ig_canon = _extract_canonical_ig(m_og.group(0))
                                    if ig_canon:
                                        logger.info(f"Unrolled IG share link via HTML {clean_url} -> {ig_canon}")
                                        return ig_canon
                            break
                    except Exception as e:
                        logger.debug(f"IG share hop unroll error ({ua[:20]}): {e}")

            try:
                res = requests.head(clean_url, headers={"User-Agent": "Mozilla/5.0"}, allow_redirects=True, timeout=8)
                ig_canon = _extract_canonical_ig(res.url)
                if ig_canon:
                    logger.info(f"Unrolled shortlink {clean_url} -> {ig_canon}")
                    return ig_canon
                if res.url and res.url != clean_url and "/share/" not in urlparse(res.url).path and "/accounts/login" not in urlparse(res.url).path:
                    logger.info(f"Unrolled shortlink {clean_url} -> {res.url}")
                    return res.url
            except Exception as e:
                logger.debug(f"Shortlink HEAD unroll error for {clean_url}: {e}")
            try:
                with requests.get(clean_url, headers={"User-Agent": "Mozilla/5.0"}, allow_redirects=True, stream=True, timeout=10) as res_get:
                    ig_canon = _extract_canonical_ig(res_get.url)
                    if ig_canon:
                        logger.info(f"Unrolled share link {clean_url} -> {ig_canon}")
                        return ig_canon
                    if res_get.url and res_get.url != clean_url and "/accounts/login" not in urlparse(res_get.url).path:
                        logger.info(f"Unrolled share link {clean_url} -> {res_get.url}")
                        return res_get.url
            except Exception as e:
                logger.debug(f"Shortlink GET unroll error for {clean_url}: {e}")
        return clean_url

    @classmethod
    def classify_url(cls, raw_url: str) -> Dict[str, Any]:
        # 0. Telegram Direct Video Protocol
        if raw_url.startswith("telegram_video:") or raw_url.startswith("telegram_doc:"):
            file_id = raw_url.split(":", 1)[1]
            return {
                "platform": "telegram",
                "platform_name": "Telegram Video Upload",
                "platform_emoji": "📹",
                "content_id": file_id[:16],
                "canonical_url": raw_url
            }

        canonical_url = cls.unroll_url(raw_url)
        parsed = urlparse(canonical_url)
        domain = parsed.netloc.lower()
        path = parsed.path

        # 1. Instagram
        if "instagram.com" in domain or "instagr.am" in domain:
            content_id = "reel"
            clean_canonical = canonical_url
            if "/reel/" in path:
                parts = path.split("/reel/")[1].split("/")[0]
                if parts:
                    content_id = parts
                    clean_canonical = f"https://www.instagram.com/reel/{parts}/"
            elif "/p/" in path:
                parts = path.split("/p/")[1].split("/")[0]
                if parts:
                    content_id = parts
                    clean_canonical = f"https://www.instagram.com/p/{parts}/"
            elif "/tv/" in path:
                parts = path.split("/tv/")[1].split("/")[0]
                if parts:
                    content_id = parts
                    clean_canonical = f"https://www.instagram.com/tv/{parts}/"
            return {
                "platform": "instagram",
                "platform_name": "Instagram Reel",
                "platform_emoji": "📸",
                "content_id": content_id,
                "canonical_url": clean_canonical
            }

        # 2. YouTube (Shorts & Standard)
        if "youtube.com" in domain or "youtu.be" in domain:
            content_id = "yt_video"
            if "youtu.be" in domain:
                content_id = path.strip("/").split("/")[0].split("?")[0]
            elif "/shorts/" in path:
                content_id = path.split("/shorts/")[1].split("/")[0].split("?")[0]
            elif "/watch" in path:
                qs = parse_qs(parsed.query)
                if "v" in qs:
                    content_id = qs["v"][0]
            return {
                "platform": "youtube",
                "platform_name": "YouTube Shorts" if "/shorts/" in path else "YouTube Video",
                "platform_emoji": "▶️",
                "content_id": content_id,
                "canonical_url": canonical_url
            }

        # 3. Snapchat (Spotlight & Stories)
        if "snapchat.com" in domain:
            content_id = "snap"
            if "/spotlight/" in path:
                content_id = path.split("/spotlight/")[1].split("/")[0].split("?")[0]
            elif "/story/" in path:
                content_id = path.split("/story/")[1].split("/")[0].split("?")[0]
            elif "/t/" in path:
                content_id = path.split("/t/")[1].split("/")[0].split("?")[0]
            return {
                "platform": "snapchat",
                "platform_name": "Snapchat Spotlight" if "/spotlight/" in path else "Snapchat Story",
                "platform_emoji": "👻",
                "content_id": content_id,
                "canonical_url": canonical_url
            }

        # 4. Twitter / X
        if "x.com" in domain or "twitter.com" in domain:
            content_id = "tweet"
            if "/status/" in path:
                content_id = path.split("/status/")[1].split("/")[0].split("?")[0]
            return {
                "platform": "twitter",
                "platform_name": "Twitter / X",
                "platform_emoji": "🐦",
                "content_id": content_id,
                "canonical_url": canonical_url
            }

        # 5. Reddit
        if "reddit.com" in domain or "v.redd.it" in domain:
            content_id = "reddit_post"
            if "v.redd.it" in domain:
                content_id = path.strip("/").split("/")[0]
            elif "/comments/" in path:
                parts = path.split("/comments/")[1].strip("/").split("/")
                if parts: content_id = parts[0]
            return {
                "platform": "reddit",
                "platform_name": "Reddit Video",
                "platform_emoji": "🤖",
                "content_id": content_id,
                "canonical_url": canonical_url
            }

        # 6. TikTok
        if "tiktok.com" in domain:
            content_id = "tiktok_clip"
            if "/video/" in path:
                content_id = path.split("/video/")[1].split("/")[0].split("?")[0]
            return {
                "platform": "tiktok",
                "platform_name": "TikTok",
                "platform_emoji": "🎵",
                "content_id": content_id,
                "canonical_url": canonical_url
            }

        # 7. Direct MP4 or generic media
        if any(ext in path.lower() for ext in [".mp4", ".mov", ".m4v", ".webm"]):
            return {
                "platform": "direct",
                "platform_name": "Direct Video Stream",
                "platform_emoji": "🎥",
                "content_id": Path(path).stem or "direct_media",
                "canonical_url": canonical_url
            }

        return {
            "platform": "generic",
            "platform_name": "Web Video Stream",
            "platform_emoji": "🎬",
            "content_id": "clip_" + str(int(time.time())),
            "canonical_url": canonical_url
        }

    def harvest(self, url: str, custom_id: Optional[str] = None, task_id: Optional[str] = None, **kwargs) -> Optional[Dict[str, Any]]:
        self.last_error = None
        info = self.classify_url(url)
        canonical = info["canonical_url"]
        platform = info["platform"]
        resolved_id = custom_id or task_id or info.get("content_id") or f"harvest_{int(time.time())}"
        out_template = str(self.download_dir / f"{resolved_id}_raw.%(ext)s")

        logger.info(f"UniversalHarvester ingesting [{info['platform_name']}] from {canonical[:80]}")

        # 0. Telegram Direct Video Stream Download
        if platform == "telegram":
            bot_token = kwargs.get("bot_token") or getattr(settings, "TELEGRAM_BOT_TOKEN", "") or os.getenv("TELEGRAM_BOT_TOKEN", "")
            if bot_token and ":" in canonical:
                file_id = canonical.split(":", 1)[1]
                try:
                    info_url = f"https://api.telegram.org/bot{bot_token}/getFile"
                    info_res = requests.get(info_url, params={"file_id": file_id}, timeout=15).json()
                    if info_res.get("ok"):
                        f_path = info_res["result"]["file_path"]
                        dl_url = f"https://api.telegram.org/file/bot{bot_token}/{f_path}"
                        out_path = self.download_dir / f"{resolved_id}_raw.mp4"
                        logger.info(f"Downloading direct Telegram video stream to {out_path.name}...")
                        with requests.get(dl_url, stream=True, timeout=60) as r:
                            r.raise_for_status()
                            with open(out_path, "wb") as f_out:
                                for chunk in r.iter_content(chunk_size=65536):
                                    if chunk:
                                        f_out.write(chunk)
                        if out_path.exists() and out_path.stat().st_size > 1000:
                            return {
                                "filepath": str(out_path),
                                "title": "Uploaded Video Reel",
                                "description": "High resolution vertical video uploaded via Telegram",
                                "duration": 15,
                                "author": "telegram_user",
                                "platform": "Telegram Video",
                                "platform_emoji": "📹",
                                "canonical_url": canonical
                            }
                except Exception as tg_err:
                    self.last_error = f"Telegram direct download error: {tg_err}"
                    logger.error(self.last_error)

        # 1. Local Cache Check
        for ext in [".mp4", "_raw.mp4"]:
            cached = self.download_dir / f"{resolved_id}{ext}"
            if cached.exists() and cached.stat().st_size > 50000:
                logger.info(f"Local cache hit for {resolved_id}: {cached}")
                return {
                    "filepath": str(cached),
                    "title": f"Cached {info['platform_name']}",
                    "description": "Cached media stream ready for multi-account synthesis",
                    "duration": 15,
                    "author": "cached_source",
                    "platform": info["platform_name"],
                    "platform_emoji": info["platform_emoji"],
                    "canonical_url": canonical
                }

        # 2. Direct MP4 Stream Check
        if platform == "direct" or (canonical.startswith("http") and (".mp4" in canonical or "mixkit.co" in canonical or "fbcdn.net" in canonical)):
            try:
                out_path = self.download_dir / f"{resolved_id}_raw.mp4"
                logger.info(f"Downloading direct video stream: {canonical[:60]}... to {out_path.name}")
                with requests.get(canonical, headers=self.headers, stream=True, timeout=30) as r:
                    r.raise_for_status()
                    with open(out_path, "wb") as f_out:
                        for chunk in r.iter_content(chunk_size=65536):
                            if chunk:
                                f_out.write(chunk)
                if out_path.exists() and out_path.stat().st_size > 10000:
                    return {
                        "filepath": str(out_path),
                        "title": f"Ingested {info['platform_name']}",
                        "description": "Direct stream parsed successfully",
                        "duration": 15,
                        "author": "direct_stream",
                        "platform": info["platform_name"],
                        "platform_emoji": info["platform_emoji"],
                        "canonical_url": canonical
                    }
            except Exception as direct_err:
                logger.warning(f"Direct stream download failed, falling back to yt-dlp: {direct_err}")

        # 3. Dedicated Instagram Harvester Call (for Instagram URLs only)
        if platform == "instagram":
            try:
                from scrapers.instagram_harvester import InstagramHarvester
                ig_harvester = InstagramHarvester(download_dir=self.download_dir)
                ig_res = ig_harvester.download_reel(canonical, resolved_id)
                if ig_res and ig_res.get("filepath") and Path(ig_res["filepath"]).exists():
                    ig_res["platform"] = info["platform_name"]
                    ig_res["platform_emoji"] = info["platform_emoji"]
                    ig_res["canonical_url"] = canonical
                    return ig_res
                if hasattr(ig_harvester, "last_error") and ig_harvester.last_error:
                    self.last_error = ig_harvester.last_error
            except Exception as ig_err:
                self.last_error = str(ig_err)
                logger.warning(f"InstagramHarvester attempt error, falling back to universal extractor: {ig_err}")

        # 4. Universal Tailored yt-dlp Extraction with Guaranteed FFmpeg Audio-Muxing
        def _duration_filter(info_dict, *, incomplete):
            dur = info_dict.get("duration")
            if dur is not None and dur > 180:
                return "Video is too long (> 180s for short-form publishing)"
            return None

        ydl_opts: Dict[str, Any] = {
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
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
            "http_headers": self.headers
        }

        cookies_file = getattr(settings, "INSTAGRAM_COOKIES_FILE", "")
        if not cookies_file:
            default_cookie = settings.STORAGE_DIR / "cookies.txt"
            if default_cookie.exists():
                cookies_file = str(default_cookie)

        # Check for INSTAGRAM_SESSION_ID in settings / env
        session_id = getattr(settings, "INSTAGRAM_SESSION_ID", "") or os.getenv("INSTAGRAM_SESSION_ID", "")
        if session_id and (not cookies_file or not Path(cookies_file).exists()):
            try:
                from scrapers.instagram_harvester import InstagramHarvester
                default_cookie = settings.STORAGE_DIR / "cookies.txt"
                cookies_file = InstagramHarvester.write_session_cookie(session_id, default_cookie)
            except Exception:
                pass

        if cookies_file and Path(cookies_file).exists():
            ydl_opts["cookiefile"] = str(cookies_file)
        elif platform == "instagram":
            import glob
            firefox_profiles = glob.glob(os.path.expanduser('~\\AppData\\Roaming\\Mozilla\\Firefox\\Profiles\\*.default*\\cookies.sqlite'))
            if firefox_profiles:
                ydl_opts["cookiesfrombrowser"] = ("firefox", None, None, None)

        if platform == "twitter":
            ydl_opts["http_headers"]["Referer"] = "https://twitter.com/"
        elif platform == "reddit":
            ydl_opts["format"] = "bestvideo+bestaudio/best"
            ydl_opts["merge_output_format"] = "mp4"
        elif platform == "snapchat":
            ydl_opts["http_headers"]["Referer"] = "https://www.snapchat.com/"
        elif platform == "youtube":
            ydl_opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"

        proxy = getattr(settings, "SCRAPER_PROXY", "") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY")
        if proxy:
            ydl_opts["proxy"] = proxy

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                meta = ydl.extract_info(canonical, download=True)
                if not meta:
                    logger.warning(f"No video metadata extracted for {canonical}")
                    self.last_error = f"No video metadata extracted for {canonical}"
                    return None

                filepath = Path(ydl.prepare_filename(meta))
                if not filepath.exists():
                    mp4_candidate = filepath.with_suffix(".mp4")
                    if mp4_candidate.exists():
                        filepath = mp4_candidate

                author = meta.get("uploader") or meta.get("channel") or meta.get("uploader_id") or "curated_creator"
                title = meta.get("title") or meta.get("description", "")[:60] or f"Featured {info['platform_name']}"
                desc = meta.get("description") or title

                return {
                    "filepath": str(filepath),
                    "title": title,
                    "description": desc,
                    "duration": meta.get("duration", 0),
                    "author": author,
                    "platform": info["platform_name"],
                    "platform_emoji": info["platform_emoji"],
                    "canonical_url": canonical
                }

        except Exception as ydl_err:
            err_str = str(ydl_err)
            if platform == "instagram":
                try:
                    from scrapers.instagram_harvester import InstagramHarvester
                    ig_harvester = InstagramHarvester(download_dir=self.download_dir)
                    fb_res = ig_harvester._download_via_web_resolver(canonical, resolved_id)
                    if fb_res and fb_res.get("filepath") and Path(fb_res["filepath"]).exists():
                        fb_res["platform"] = info["platform_name"]
                        fb_res["platform_emoji"] = info["platform_emoji"]
                        fb_res["canonical_url"] = canonical
                        self.last_error = None
                        return fb_res
                except Exception:
                    pass

            if "isn't available to everyone" in err_str.lower() or "certain audiences" in err_str.lower():
                self.last_error = "Instagram restricted access to this Reel (requires login / age-gated audience)."
            elif "empty media response" in err_str.lower():
                self.last_error = "Instagram sent an empty response (requires login session / cookies)."
            else:
                self.last_error = err_str
            logger.error(f"UniversalHarvester failed downloading {canonical}: {ydl_err}")
            return None
