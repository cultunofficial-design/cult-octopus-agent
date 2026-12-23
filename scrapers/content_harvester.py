import os
import re
import json
import logging
from pathlib import Path
from typing import Optional, Dict, List
import requests
import yt_dlp

from config import settings

logger = logging.getLogger("Harvester")

class ContentHarvester:
    def __init__(self, download_dir: Optional[Path] = None):
        from requests.adapters import HTTPAdapter
        self.download_dir = download_dir or settings.STORAGE_DIR
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        self._session = requests.Session()
        self._session.headers.update(self.headers)
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)

    def fetch_reddit_candidates(self, subreddit: str, limit: int = 10, time_filter: str = "day") -> List[Dict]:
        """
        Fetches top video candidates from a subreddit using public JSON endpoint.
        No Reddit API credentials required.
        """
        url = f"https://www.reddit.com/r/{subreddit}/top.json?t={time_filter}&limit={limit}"
        try:
            res = requests.get(url, headers=self.headers, timeout=10)
            if res.status_code != 200:
                logger.warning(f"Reddit r/{subreddit} returned status {res.status_code}")
                return []
            
            data = res.json()
            posts = data.get("data", {}).get("children", [])
            candidates = []

            for post in posts:
                p = post.get("data", {})
                title = p.get("title", "")
                author = p.get("author", "unknown")
                permalink = f"https://reddit.com{p.get('permalink', '')}"
                is_video = p.get("is_video", False)
                post_url = p.get("url", "")
                over_18 = p.get("over_18", False)

                if over_18:
                    continue

                # Check if it has direct video media or is a link to supported platforms
                if is_video or any(domain in post_url for domain in ["v.redd.it", "youtube.com", "youtu.be", "gfycat.com", "imgur.com"]):
                    candidates.append({
                        "id": p.get("id"),
                        "title": title,
                        "author": author,
                        "source_url": permalink if is_video else post_url,
                        "ups": p.get("ups", 0),
                        "subreddit": subreddit
                    })

            logger.info(f"Found {len(candidates)} candidate videos in r/{subreddit}")
            return candidates

        except Exception as e:
            logger.error(f"Error fetching r/{subreddit}: {e}")
            return []

    def download_video(self, source_url: str, custom_id: Optional[str] = None, **kwargs) -> Optional[Dict]:
        """
        Downloads the best MP4 video under 120 seconds from any URL using yt-dlp.
        Returns metadata including local file path.
        """
        cid = custom_id or kwargs.get("task_id")
        out_template = str(self.download_dir / f"%(id)s_raw.%(ext)s")
        if cid:
            out_template = str(self.download_dir / f"{cid}_raw.%(ext)s")

        def _duration_filter(info_dict, *, incomplete):
            dur = info_dict.get("duration")
            if dur is not None and dur > 120:
                return "Video is too long (> 120s)"
            return None

        ydl_opts = {
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best",
            "outtmpl": out_template,
            "quiet": True,
            "no_warnings": True,
            "merge_output_format": "mp4",
            "match_filter": _duration_filter,
            "socket_timeout": 20,
        }
        # Optional cookiefile if caller explicitly passes one, with automatic anonymous retry
        # so an expired session cookie NEVER poisons public downloads.
        cookiefile = kwargs.get("cookiefile")
        attempt_configs = []
        if cookiefile and os.path.exists(str(cookiefile)):
            attempt_configs.append({**ydl_opts, "cookiefile": str(cookiefile)})
        attempt_configs.append(dict(ydl_opts))  # Anonymous cookie-free attempt

        last_err = None
        for opts in attempt_configs:
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(source_url, download=True)
                    if not info:
                        continue

                    video_id = info.get("id")
                    filepath = Path(ydl.prepare_filename(info))
                    if not filepath.exists():
                        mp4_candidate = filepath.with_suffix(".mp4")
                        if mp4_candidate.exists():
                            filepath = mp4_candidate

                    if filepath.exists():
                        return {
                            "video_id": video_id,
                            "filepath": str(filepath),
                            "title": info.get("title", ""),
                            "description": info.get("description", ""),
                            "duration": info.get("duration", 0),
                            "uploader": info.get("uploader", ""),
                            "source_url": source_url
                        }
            except Exception as e:
                last_err = e
                logger.warning(f"yt-dlp attempt failed for {source_url} (cookie={'cookiefile' in opts}): {e}")

        if last_err:
            logger.error(f"Failed to download video from {source_url}: {last_err}")
        return None

    def download_ytdlp_smart(
        self,
        source_url: str,
        custom_id: Optional[str] = None,
        cookiefile: Optional[str] = None,
    ) -> Optional[Dict]:
        """
        Open-source `yt-dlp` downloader that preserves ALL video slides of a multi-slide
        Instagram carousel as native `.mp4` files (never converting videos to images!) AND
        handles single Reels cleanly, retrying cookie-free if an auth cookie fails.
        """
        cid = custom_id or f"yt_{abs(hash(source_url)) % 1000000}"
        slide_dir = self.download_dir / f"{cid}_ytdlp"
        slide_dir.mkdir(parents=True, exist_ok=True)
        out_tmpl = str(slide_dir / f"{cid}_slide_%(playlist_index|01)02d.%(ext)s")

        base_opts = {
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bv*+ba/b[ext=mp4]/b",
            "outtmpl": out_tmpl,
            "ignoreerrors": True,
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 20,
        }
        attempt_configs = []
        if cookiefile and os.path.exists(str(cookiefile)):
            attempt_configs.append({**base_opts, "cookiefile": str(cookiefile)})
        attempt_configs.append(dict(base_opts))  # Cookie-free anonymous fallback

        for opts in attempt_configs:
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(source_url, download=True)
                if not info:
                    continue

                mp4_files = sorted(
                    p for p in slide_dir.glob(f"{cid}_slide_*.mp4")
                    if p.exists() and p.stat().st_size > 1024
                )
                if not mp4_files:
                    # Fallback glob in case yt-dlp emitted a single non-indexed file
                    mp4_files = sorted(
                        p for p in slide_dir.glob("*.mp4")
                        if p.exists() and p.stat().st_size > 1024
                    )
                if not mp4_files:
                    continue

                entries = info.get("entries") or []
                total_entries = len(entries)
                missing_photo_slides = bool(
                    entries and (any(e is None for e in entries) or total_entries > len(mp4_files))
                )
                first_meta = next((e for e in entries if isinstance(e, dict)), info)
                caption = (
                    info.get("description")
                    or first_meta.get("description")
                    or info.get("title")
                    or first_meta.get("title")
                    or ""
                )
                uploader = (
                    info.get("uploader")
                    or info.get("channel")
                    or first_meta.get("uploader")
                    or ""
                )

                if len(mp4_files) > 1:
                    slides = [
                        {"index": idx, "type": "video", "filepath": str(p), "url": source_url}
                        for idx, p in enumerate(mp4_files)
                    ]
                    return {
                        "media_kind": "carousel",
                        "tier": "tier2_ytdlp_carousel",
                        "shortCode": cid,
                        "slides": slides,
                        "filepath": str(mp4_files[0]),
                        "title": caption[:80],
                        "description": caption,
                        "author": uploader,
                        "uploader": uploader,
                        "source_url": source_url,
                        "total_entries": total_entries or len(mp4_files),
                        "incomplete_mixed_carousel": missing_photo_slides,
                    }

                return {
                    "media_kind": "reel",
                    "tier": "tier2_ytdlp",
                    "video_id": first_meta.get("id") or cid,
                    "shortCode": cid,
                    "filepath": str(mp4_files[0]),
                    "slides": [{"index": 0, "type": "video", "filepath": str(mp4_files[0]), "url": source_url}],
                    "title": caption[:80],
                    "description": caption,
                    "duration": first_meta.get("duration", 0),
                    "author": uploader,
                    "uploader": uploader,
                    "source_url": source_url,
                    "total_entries": total_entries or 1,
                    "incomplete_mixed_carousel": missing_photo_slides,
                }
            except Exception as exc:
                logger.warning(f"yt-dlp smart attempt failed for {source_url}: {exc}")

        return None

    def materialize_direct_upload(
        self,
        local_paths: List[str],
        caption: str = "",
        uploader: str = "telegram_upload",
    ) -> Optional[Dict]:
        """
        Direct Telegram photo/video upload escape hatch (0 scraping calls):
        Normalizes already-uploaded local files into the exact 3-tier harvester payload.
        """
        valid = [Path(p) for p in local_paths if p and Path(p).exists()]
        if not valid:
            return None
        video_exts = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
        slides = [
            {
                "index": idx,
                "type": "video" if p.suffix.lower() in video_exts else "image",
                "filepath": str(p),
                "url": "",
            }
            for idx, p in enumerate(valid)
        ]
        if len(slides) > 1:
            kind = "carousel"
        elif slides[0]["type"] == "video":
            kind = "reel"
        else:
            kind = "photo"
        return {
            "media_kind": kind,
            "tier": "direct_telegram_upload",
            "shortCode": f"tg_{abs(hash(str(valid[0]))) % 1000000}",
            "filepath": str(valid[0]),
            "slides": slides,
            "title": (caption or "")[:80],
            "description": caption or "",
            "author": uploader,
            "source_url": "",
        }

    def _stream_cdn_file(self, url: str, dest: Path, timeout: int = 30) -> Optional[Path]:
        import time as _t
        if not url:
            return None
        # Zero-latency local disk cache reuse if exact slide file was already downloaded within 4 hours
        try:
            if dest.exists() and dest.stat().st_size > 2048 and (_t.time() - dest.stat().st_mtime) < 14400:
                return dest
        except Exception:
            pass
        alt_url = re.sub(r"https://scontent-[^/]+\.cdninstagram\.com", "https://scontent.cdninstagram.com", url)
        candidates = [url] if alt_url == url else [url, alt_url, url]
        last_exc = None
        for attempt, target_url in enumerate(candidates):
            try:
                with self._session.get(target_url, stream=True, timeout=timeout) as r:
                    r.raise_for_status()
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with open(dest, "wb") as f:
                        for chunk in r.iter_content(chunk_size=131072):
                            if chunk:
                                f.write(chunk)
                if dest.exists() and dest.stat().st_size > 1024:
                    return dest
            except Exception as exc:
                last_exc = exc
                if attempt < len(candidates) - 1:
                    _t.sleep(0.5 * (attempt + 1))
        if last_exc:
            logger.warning(f"CDN stream download failed after {len(candidates)} attempts ({url[:60]}...): {last_exc}")
        return None

    def download_media_3tier(
        self,
        source_url: str,
        custom_id: Optional[str] = None,
        apify_harvester=None,
    ) -> Optional[Dict]:
        """
        3-Tier Omni Media Downloader supporting Reels, Photos, and Multi-Slide Carousels:
          Tier 1 ($0.00, ~2s): Zero-Cost Apify Media CDN Cache (parallel slide stream)
          Tier 2: Multi-platform yt-dlp (Instagram, YouTube Shorts, Reddit, TikTok)
          Tier 3: Cloud-Safe Apify Single-Post Fallback (resultsLimit=1, $0.0027)
        """
        from concurrent.futures import ThreadPoolExecutor
        from scrapers.apify_harvester import ApifyBatchedHarvester, extract_shortcode_from_url

        # Always unroll Instagram /share/... links (including cloud-IP /accounts/login/?next= redirects)
        # BEFORE Tier 1/2/3 so Apify and yt-dlp always receive a canonical /reel/{sc}/ or /p/{sc}/ URL.
        if source_url and ("/share/" in source_url or "instagr.am" in source_url.lower()):
            try:
                from scrapers.universal_harvester import UniversalContentHarvester
                unrolled = UniversalContentHarvester.unroll_url(source_url)
                if unrolled and unrolled != source_url:
                    logger.info(f"3-Tier Downloader unrolled {source_url} -> {unrolled}")
                    source_url = unrolled
            except Exception as u_exc:
                logger.debug(f"3-Tier unroll skipped: {u_exc}")
        elif source_url and "instagram.com" in source_url.lower():
            sc_norm = extract_shortcode_from_url(source_url)
            if sc_norm:
                kind_norm = "p" if "/p/" in source_url else "reel"
                source_url = f"https://www.instagram.com/{kind_norm}/{sc_norm}/"

        harvester = apify_harvester or ApifyBatchedHarvester()
        cid = custom_id or extract_shortcode_from_url(source_url) or f"media_{abs(hash(source_url)) % 100000}"

        def _materialize_from_item(item: Dict, tier_label: str) -> Optional[Dict]:
            post_type = item.get("post_type", "Image")
            if post_type == "Sidecar" and item.get("slides"):
                slides_meta = item["slides"]
                # Prefer canonical shortcode filename so repeat/multi-page runs hit 0ms local disk cache
                sc_key = re.sub(r"[^A-Za-z0-9_-]", "", str(item.get("shortCode") or "")) or cid

                def _dl_slide(idx_slide):
                    idx, s = idx_slide
                    s_type = s.get("type", "image")
                    ext = ".mp4" if s_type == "video" else ".jpg"
                    dest = self.download_dir / f"sc_{sc_key}_slide_{idx + 1:02d}{ext}"
                    saved = self._stream_cdn_file(s.get("url", ""), dest)
                    if saved:
                        return {"index": idx, "type": s_type, "filepath": str(saved), "url": s.get("url", "")}
                    return None

                with ThreadPoolExecutor(max_workers=min(10, len(slides_meta))) as ex:
                    results = list(ex.map(_dl_slide, enumerate(slides_meta)))
                downloaded_slides = [r for r in results if r]
                if downloaded_slides:
                    return {
                        "media_kind": "carousel",
                        "tier": tier_label,
                        "shortCode": item.get("shortCode", cid),
                        "slides": downloaded_slides,
                        "filepath": downloaded_slides[0]["filepath"],
                        "title": (item.get("caption") or "")[:80],
                        "description": item.get("caption") or "",
                        "author": item.get("ownerUsername", ""),
                        "source_url": source_url,
                    }
            elif post_type == "Video" and item.get("videoUrl"):
                dest = self.download_dir / f"{cid}_raw.mp4"
                saved = self._stream_cdn_file(item["videoUrl"], dest)
                if saved:
                    return {
                        "media_kind": "reel",
                        "tier": tier_label,
                        "shortCode": item.get("shortCode", cid),
                        "filepath": str(saved),
                        "cover_url": item.get("displayUrl", ""),
                        "title": (item.get("caption") or "")[:80],
                        "description": item.get("caption") or "",
                        "author": item.get("ownerUsername", ""),
                        "source_url": source_url,
                    }
            elif item.get("displayUrl"):
                dest = self.download_dir / f"{cid}_raw.jpg"
                saved = self._stream_cdn_file(item["displayUrl"], dest)
                if saved:
                    return {
                        "media_kind": "photo",
                        "tier": tier_label,
                        "shortCode": item.get("shortCode", cid),
                        "filepath": str(saved),
                        "slides": [{"index": 0, "type": "image", "filepath": str(saved), "url": item["displayUrl"]}],
                        "title": (item.get("caption") or "")[:80],
                        "description": item.get("caption") or "",
                        "author": item.get("ownerUsername", ""),
                        "source_url": source_url,
                    }
            return None

        # Tier 1: Zero-Cost Apify CDN Cache
        cached = harvester.cache.get(source_url)
        if cached:
            res = _materialize_from_item(cached, "tier1_cdn_cache")
            if res:
                return res

        # CRITICAL FIX FOR MIXED PHOTO + VIDEO CAROUSELS (`/p/{shortcode}`):
        # `yt-dlp` cannot download photo slides ("No video formats found!") and silently drops all
        # photo slides in a 10–14 slide mixed carousel! For Instagram `/p/` post links, use Apify
        # single-post (cached 4h, $0.0027) FIRST so ALL photo AND video slides download in exact order!
        is_ig_post_url = "instagram.com" in source_url and ("/p/" in source_url)
        if is_ig_post_url and harvester.is_configured:
            try:
                single = harvester.fetch_single_post(source_url)
                if single:
                    res = _materialize_from_item(single, "tier3_apify_single_full_carousel")
                    if res:
                        logger.info(
                            f"Downloaded COMPLETE Instagram post via Apify ({res.get('media_kind')}, "
                            f"{len(res.get('slides') or [])} slide(s)) for {cid}"
                        )
                        return res
            except Exception as ap_exc:
                logger.warning(f"Apify full-carousel fetch failed for {source_url}, falling back to yt-dlp: {ap_exc}")

        # Tier 2: Open-source cookie-free yt-dlp (ideal $0 path for `/reel/` videos & non-IG links)
        yt_smart = self.download_ytdlp_smart(source_url, custom_id=cid)
        if yt_smart and yt_smart.get("filepath"):
            # If yt-dlp detected missing photo slides in a mixed carousel, upgrade via Apify!
            if yt_smart.get("incomplete_mixed_carousel") and "instagram.com" in source_url and harvester.is_configured:
                logger.info(
                    f"yt-dlp returned partial mixed carousel ({len(yt_smart.get('slides') or [])}/"
                    f"{yt_smart.get('total_entries')}); upgrading to Apify for ALL photo+video slides..."
                )
                single = harvester.fetch_single_post(source_url)
                if single:
                    res = _materialize_from_item(single, "tier3_apify_mixed_upgrade")
                    if res and len(res.get("slides") or []) >= len(yt_smart.get("slides") or []):
                        return res
            return yt_smart

        yt_res = self.download_video(source_url, custom_id=cid)
        if yt_res and yt_res.get("filepath"):
            yt_res["media_kind"] = "reel"
            yt_res["tier"] = "tier2_ytdlp"
            return yt_res

        # Tier 2B: Cookie-free anonymous Instagram embed fallback ONLY for single-photo /p/ posts
        # (NEVER for /reel/ videos — otherwise it would grab the cover JPG instead of letting Tier 3 Apify fetch the MP4!)
        if "instagram.com" in source_url and "/reel/" not in source_url and "/reels/" not in source_url:
            sc = extract_shortcode_from_url(source_url)
            if sc:
                try:
                    emb = requests.get(
                        f"https://www.instagram.com/p/{sc}/embed/captioned/",
                        headers=self.headers,
                        timeout=15,
                    )
                    if emb.status_code == 200:
                        m_img = re.search(r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="(https://[^"]+)"', emb.text)
                        if m_img:
                            img_url = m_img.group(1).replace("&amp;", "&")
                            dest = self.download_dir / f"{cid}_embed_raw.jpg"
                            saved = self._stream_cdn_file(img_url, dest)
                            if saved:
                                return {
                                    "media_kind": "photo",
                                    "tier": "tier2_anonymous_embed",
                                    "shortCode": sc,
                                    "filepath": str(saved),
                                    "slides": [{"index": 0, "type": "image", "filepath": str(saved), "url": img_url}],
                                    "title": "",
                                    "description": "",
                                    "author": "",
                                    "source_url": source_url,
                                }
                except Exception as emb_exc:
                    logger.debug(f"Anonymous embed fallback skipped for {sc}: {emb_exc}")

        # Tier 3: Cloud-Safe Apify Single-Post Fallback ($0.0027)
        if "instagram.com" in source_url and harvester.is_configured:
            single = harvester.fetch_single_post(source_url)
            if single:
                res = _materialize_from_item(single, "tier3_apify_single")
                if res:
                    return res

        return None
