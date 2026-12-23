import os
import time
import logging
from typing import Optional, Dict, Any, List, Callable
from pathlib import Path
import requests
from requests.adapters import HTTPAdapter

from config import settings

logger = logging.getLogger("MetaPublisher")

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post


class MetaReelsPublisher:
    def __init__(self, ig_user_id: Optional[str] = None, access_token: Optional[str] = None):
        self.ig_user_id = ig_user_id or getattr(settings, "INSTAGRAM_USER_ID", getattr(settings, "IG_USER_ID", ""))
        self.access_token = (access_token or getattr(settings, "META_GRAPH_ACCESS_TOKEN", getattr(settings, "META_ACCESS_TOKEN", ""))).strip()
        self.version = settings.META_GRAPH_VERSION
        # Pooled HTTP/TLS session for fast Meta Graph API batches & status polling
        self._session = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)
        # Support both Meta Business Manager System User tokens (EAAG/EAA...) and Instagram Login tokens (IGAA...)
        if self.access_token.startswith("IGAA"):
            self.token_kind = "instagram_igaa"
            self.base_url = f"https://graph.instagram.com/{self.version}"
        elif self.access_token.startswith("EAAG"):
            self.token_kind = "system_user_eaag"
            self.base_url = f"https://graph.facebook.com/{self.version}"
        else:
            self.token_kind = "facebook_page_eaa"
            self.base_url = f"https://graph.facebook.com/{self.version}"

    def _http_get(self, url: str, **kwargs):
        if requests.get is not _ORIG_REQUESTS_GET:
            return requests.get(url, **kwargs)
        return self._session.get(url, **kwargs)

    def _http_post(self, url: str, **kwargs):
        if requests.post is not _ORIG_REQUESTS_POST:
            return requests.post(url, **kwargs)
        return self._session.post(url, **kwargs)

    @staticmethod
    def classify_meta_error(data: Any) -> Dict[str, Any]:
        """Classifies Meta API errors into actionable categories (Code 190 token vs Code 9004/2207052 media)."""
        err = data.get("error", {}) if isinstance(data, dict) else {}
        code = err.get("code")
        subcode = err.get("error_subcode")
        msg = str(err.get("message") or data)
        if code == 190:
            return {
                "category": "meta_token_expired",
                "code": 190,
                "subcode": subcode,
                "diagnostic": f"🔑 Meta Code 190 (Token Expired/Invalid): {msg}",
            }
        if code == 9004 or subcode == 2207052:
            return {
                "category": "meta_media_fetch_or_aspect",
                "code": code or 9004,
                "subcode": subcode,
                "diagnostic": f"🖼️ Meta Code {code or 9004} / Subcode {subcode or 'N/A'} (Media Fetch / Aspect Ratio): {msg}",
            }
        return {
            "category": "meta_api_error",
            "code": code,
            "subcode": subcode,
            "diagnostic": f"⚠️ Meta API Error ({code}): {msg}",
        }

    @staticmethod
    def _send_telegram_diagnostic(message: str) -> None:
        try:
            from bot.octopus_telegram_bot import OctopusTelegramBot
            tg = OctopusTelegramBot()
            if tg.is_configured():
                tg.send_text_message(message)
        except Exception as exc:
            logger.debug(f"Telegram diagnostic skipped: {exc}")

    @staticmethod
    def enforce_meta_aspect_ratio_jpeg(image_path: str, output_path: Optional[str] = None) -> Dict[str, Any]:
        """
        Clamps ANY Carousel/Feed image strictly inside Meta's allowed 4:5 (0.80) .. 1.91:1 (1.91)
        aspect-ratio range using matte-black padding (zero cropping — fixes 3:4 1080x1440 Code 9004/2207052)
        and saves as strict baseline JPEG (yuvj420p compatible, progressive=False).
        """
        import numpy as np
        from PIL import Image
        from renderers.carousel_brand_swapper import enforce_meta_aspect_ratio_rgb

        src = Path(image_path)
        dst = Path(output_path) if output_path else src
        with Image.open(src) as im:
            w, h = im.size
            ar = w / max(1.0, float(h))
            # Zero-copy fast path: already compliant baseline JPEG <= 1080px wide!
            if (
                dst == src
                and (im.format or "").upper() == "JPEG"
                and not im.info.get("progressive")
                and w <= 1080
                and 0.80 <= ar <= 1.91
            ):
                return {
                    "filepath": str(dst),
                    "orig_size": f"{w}x{h}",
                    "final_size": f"{w}x{h}",
                    "orig_ar": round(ar, 4),
                    "final_ar": round(ar, 4),
                    "padded": False,
                    "pix_fmt": "yuvj420p",
                    "fast_path": True,
                }
            rgb = np.array(im.convert("RGB"))
        clamped_rgb, meta = enforce_meta_aspect_ratio_rgb(rgb)
        Image.fromarray(clamped_rgb).save(
            dst,
            format="JPEG",
            quality=95,
            progressive=False,
            subsampling=2,  # Strict baseline 4:2:0 (yuvj420p) for Meta Graph API
            optimize=False,
        )
        return {"filepath": str(dst), **meta}

    def preflight_token_check(self) -> Dict[str, Any]:
        """Runs a fast 1-second pre-flight token check supporting both IGAA (`/me`) & EAAG (`/{ig_user_id}`) tokens."""
        if not self.access_token or not self.ig_user_id:
            return {"valid": False, "token_kind": self.token_kind, "error_code": 190, "diagnostic": "Missing ig_user_id or access_token"}
        try:
            # Instagram-Login `IGAA...` tokens resolve on `graph.instagram.com/me?fields=id,username`.
            # Facebook Business/System User `EAA...` tokens on `graph.facebook.com/v21.0` return empty `{}`
            # or Code 12 on `/me`, so we query `/{ig_user_id}?fields=id,username` to verify both token & IG access.
            if self.token_kind == "instagram_igaa":
                url = f"{self.base_url}/me"
            else:
                url = f"{self.base_url}/{self.ig_user_id}"
            res = requests.get(url, params={"fields": "id,username", "access_token": self.access_token}, timeout=8)
            data = res.json()
            if res.status_code == 200 and data.get("id"):
                return {
                    "valid": True,
                    "token_kind": self.token_kind,
                    "ig_user_id": data.get("id") or self.ig_user_id,
                    "username": data.get("username", ""),
                }
            classified = self.classify_meta_error(data)
            if classified["category"] == "meta_token_expired":
                self._send_telegram_diagnostic(classified["diagnostic"])
            return {"valid": False, "token_kind": self.token_kind, **classified}
        except Exception as exc:
            return {"valid": False, "token_kind": self.token_kind, "category": "network_error", "diagnostic": str(exc)}

    def refresh_igaa_token(self) -> Dict[str, Any]:
        """
        Weekly refresh helper (`ig_refresh_token`) for Instagram-Login `IGAA...` tokens.
        Meta Business Manager System User `EAAG...` tokens are non-expiring and skipped cleanly.
        """
        if not self.access_token or not self.access_token.startswith("IG"):
            return {
                "refreshed": False,
                "token_kind": self.token_kind,
                "reason": "Non-expiring EAAG/Page token — no ig_refresh_token needed.",
            }
        try:
            res = requests.get(
                "https://graph.instagram.com/refresh_access_token",
                params={"grant_type": "ig_refresh_token", "access_token": self.access_token},
                timeout=12,
            )
            data = res.json()
            if res.status_code == 200 and data.get("access_token"):
                self.access_token = data["access_token"]
                return {
                    "refreshed": True,
                    "token_kind": self.token_kind,
                    "access_token": data["access_token"],
                    "expires_in": data.get("expires_in", 60 * 24 * 3600),
                }
            classified = self.classify_meta_error(data)
            return {"refreshed": False, "token_kind": self.token_kind, **classified}
        except Exception as exc:
            return {"refreshed": False, "token_kind": self.token_kind, "error": str(exc)}

    def publish_reel(
        self,
        video_public_url: str,
        caption: str,
        share_to_feed: bool = True,
        auto_share_to_story: bool = False,
        dry_run: bool = False,
        on_progress: Optional[Callable[[str], None]] = None
    ) -> Dict[str, Any]:
        """
        Publishes a Reel to Instagram via the official Meta Graph API:
        1. Initialize Media Container (media_type=REELS)
        2. Poll container status until FINISHED
        3. Trigger media_publish
        4. Optionally auto-share to Stories for initial high-retention audience warmup.
        """
        if dry_run or not self.ig_user_id or not self.access_token:
            logger.info("[DRY RUN] Simulating Instagram Reel publication.")
            if on_progress:
                on_progress("simulated_publish")
            story_res = None
            if auto_share_to_story:
                story_res = self.publish_story(video_public_url=video_public_url, dry_run=True, on_progress=on_progress)
            return {
                "success": True,
                "mode": "dry_run",
                "simulated_media_id": "18012345678901234",
                "message": "Reel verified for publishing. Add INSTAGRAM_USER_ID and META_GRAPH_ACCESS_TOKEN to post live.",
                "story_result": story_res
            }

        try:
            if on_progress:
                on_progress("init_container")
            container_id = self._create_container(video_public_url, caption, share_to_feed)
            logger.info(f"Created Reel container ID: {container_id}")
            if on_progress:
                on_progress("waiting_container")
            self._wait_until_ready(container_id, on_progress=on_progress)
            logger.info(f"Container {container_id} is ready for publishing.")
            if on_progress:
                on_progress("publishing_container")
            media_id = self._publish_container(container_id)
            logger.info(f"Successfully published Reel! Live Instagram Post ID: {media_id}")
            permalink = self._get_media_permalink(media_id) or f"https://www.instagram.com/reel/{media_id}/"
            if on_progress:
                on_progress("permalink_ready")

            story_result = None
            if auto_share_to_story:
                logger.info(f"Auto-sharing published reel to Instagram Stories for warmup...")
                story_result = self.publish_story(video_public_url=video_public_url, dry_run=dry_run, on_progress=on_progress)

            return {
                "success": True,
                "media_id": media_id,
                "permalink": permalink,
                "container_id": container_id,
                "story_result": story_result
            }
        except Exception as e:
            logger.error(f"Failed to publish reel via Meta Graph API: {e}")
            return {
                "success": False,
                "error": str(e)
            }

    def publish_local_reel(
        self,
        local_video_path: str,
        caption: str,
        share_to_feed: bool = True,
        auto_share_to_story: bool = False,
        dry_run: bool = False,
        on_progress: Optional[Callable[[str], None]] = None
    ) -> Dict[str, Any]:
        """
        Publishes a local video file directly to Instagram Reels using the Meta Resumable Upload API.
        Does not require a public URL or tunnel.
        Optionally shares to Stories for audience warmup.
        """
        if dry_run or not self.ig_user_id or not self.access_token:
            logger.info("[DRY RUN] Simulating local Instagram Reel publication.")
            if on_progress:
                on_progress("simulated_publish")
            story_res = None
            if auto_share_to_story:
                story_res = self.publish_local_story(local_video_path=local_video_path, dry_run=True, on_progress=on_progress)
            return {
                "success": True,
                "mode": "dry_run",
                "simulated_media_id": "18012345678901234",
                "message": "Local reel verified for publishing. Add INSTAGRAM_USER_ID and META_GRAPH_ACCESS_TOKEN to post live.",
                "story_result": story_res
            }

        p = Path(local_video_path)
        if not p.exists():
            return {"success": False, "error": f"File not found: {local_video_path}"}

        file_size = p.stat().st_size

        try:
            # 1. Initialize resumable upload container
            if on_progress:
                on_progress("init_container")
            init_url = f"{self.base_url}/{self.ig_user_id}/media"
            init_payload = {
                "media_type": "REELS",
                "upload_type": "resumable",
                "caption": caption,
                "share_to_feed": share_to_feed,
                "thumb_offset": 1000,
                "access_token": self.access_token
            }
            res = self._http_post(init_url, data=init_payload, timeout=30)
            init_data = res.json()
            if "id" not in init_data or "uri" not in init_data:
                raise RuntimeError(f"Failed to initialize resumable container: {init_data}")

            container_id = init_data["id"]
            upload_uri = init_data["uri"]
            logger.info(f"Initialized Resumable Reel container: {container_id}")

            # 2. Upload video binary bytes to upload_uri
            if on_progress:
                on_progress(f"uploading_bytes_{round(file_size / (1024 * 1024), 1)}mb")
            upload_headers = {
                "Authorization": f"OAuth {self.access_token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream"
            }
            with open(p, "rb") as f:
                up_res = self._http_post(upload_uri, headers=upload_headers, data=f, timeout=90)

            if up_res.status_code not in (200, 201):
                raise RuntimeError(f"Failed to upload binary bytes: {up_res.status_code} - {up_res.text}")

            logger.info(f"Successfully uploaded {file_size} bytes to Meta. Waiting for container to process...")

            # 3. Wait until ready
            if on_progress:
                on_progress("waiting_container")
            self._wait_until_ready(container_id, on_progress=on_progress)
            logger.info(f"Container {container_id} is ready for publishing.")

            # 4. Publish container
            if on_progress:
                on_progress("publishing_container")
            media_id = self._publish_container(container_id)
            logger.info(f"🎉 Successfully published Reel live! Instagram Post ID: {media_id}")

            permalink = self._get_media_permalink(media_id) or f"https://www.instagram.com/reel/{media_id}/"
            logger.info(f"🔗 Real Instagram Reel Permalink: {permalink}")
            if on_progress:
                on_progress("published_ready")

            story_result = None
            if auto_share_to_story:
                logger.info(f"Auto-sharing local reel to Instagram Stories for warmup...")
                story_result = self.publish_local_story(local_video_path=local_video_path, dry_run=dry_run, on_progress=on_progress)

            return {
                "success": True,
                "media_id": media_id,
                "permalink": permalink,
                "container_id": container_id,
                "status": "PUBLISHED",
                "story_result": story_result
            }
        except Exception as e:
            logger.error(f"Failed to publish local reel via Meta Graph API: {e}")
            return {
                "success": False,
                "error": str(e)
            }

    def publish_story(
        self,
        video_public_url: Optional[str] = None,
        image_url: Optional[str] = None,
        dry_run: bool = False,
        on_progress: Optional[Callable[[str], None]] = None
    ) -> Dict[str, Any]:
        """
        Publishes a Story to Instagram via Meta Graph API (media_type=STORIES).
        Used for initial audience warmup and trust-building signals.
        """
        if dry_run or not self.ig_user_id or not self.access_token:
            logger.info("[DRY RUN] Simulating Instagram Story publication.")
            return {
                "success": True,
                "mode": "dry_run",
                "simulated_media_id": "18099887766554433",
                "message": "Story verified for publishing."
            }

        try:
            url = f"{self.base_url}/{self.ig_user_id}/media"
            payload: Dict[str, Any] = {
                "media_type": "STORIES",
                "access_token": self.access_token
            }
            if video_public_url:
                payload["video_url"] = video_public_url
            elif image_url:
                payload["image_url"] = image_url
            else:
                return {"success": False, "error": "Either video_public_url or image_url must be provided"}

            res = requests.post(url, data=payload, timeout=30)
            data = res.json()
            if "id" not in data:
                raise RuntimeError(f"Failed to create story container: {data}")

            container_id = data["id"]
            if video_public_url:
                self._wait_until_ready(container_id, on_progress=on_progress)

            media_id = self._publish_container(container_id)
            logger.info(f"Successfully published Instagram Story! ID: {media_id}")
            return {
                "success": True,
                "media_id": media_id,
                "container_id": container_id,
                "status": "PUBLISHED_STORY"
            }
        except Exception as e:
            logger.error(f"Failed to publish story: {e}")
            return {"success": False, "error": str(e)}

    def publish_local_story(
        self,
        local_video_path: str,
        dry_run: bool = False,
        on_progress: Optional[Callable[[str], None]] = None
    ) -> Dict[str, Any]:
        """
        Publishes a local video directly to Instagram Story via Meta Graph API resumable upload.
        """
        if dry_run or not self.ig_user_id or not self.access_token:
            logger.info("[DRY RUN] Simulating local Instagram Story publication.")
            return {
                "success": True,
                "mode": "dry_run",
                "simulated_media_id": "18099887766554433",
                "message": "Local story verified for publishing."
            }

        p = Path(local_video_path)
        if not p.exists():
            return {"success": False, "error": f"File not found: {local_video_path}"}

        file_size = p.stat().st_size
        try:
            init_url = f"{self.base_url}/{self.ig_user_id}/media"
            init_payload = {
                "media_type": "STORIES",
                "upload_type": "resumable",
                "access_token": self.access_token
            }
            res = requests.post(init_url, data=init_payload, timeout=30)
            init_data = res.json()
            if "id" not in init_data or "uri" not in init_data:
                raise RuntimeError(f"Failed to initialize Story container: {init_data}")

            container_id = init_data["id"]
            upload_uri = init_data["uri"]

            upload_headers = {
                "Authorization": f"OAuth {self.access_token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream"
            }
            with open(p, "rb") as f:
                up_res = requests.post(upload_uri, headers=upload_headers, data=f, timeout=120)

            if up_res.status_code not in (200, 201):
                raise RuntimeError(f"Failed to upload Story binary bytes: {up_res.status_code} - {up_res.text}")

            self._wait_until_ready(container_id, on_progress=on_progress)
            media_id = self._publish_container(container_id)
            logger.info(f"Successfully published local Story! ID: {media_id}")
            return {
                "success": True,
                "media_id": media_id,
                "container_id": container_id,
                "status": "PUBLISHED_STORY"
            }
        except Exception as e:
            logger.error(f"Failed to publish local story: {e}")
            return {"success": False, "error": str(e)}

    def _get_media_permalink(self, media_id: str) -> Optional[str]:
        """Queries Meta Graph API for the public Instagram post permalink (with shortcode)."""
        if not self.access_token or not media_id:
            return None
        try:
            url = f"{self.base_url}/{media_id}"
            params = {
                "fields": "permalink,shortcode",
                "access_token": self.access_token
            }
            res = requests.get(url, params=params, timeout=15)
            if res.status_code == 200:
                data = res.json()
                return data.get("permalink")
        except Exception as e:
            logger.warning(f"Could not fetch permalink for media {media_id}: {e}")
        return None

    def _create_container(self, video_url: str, caption: str, share_to_feed: bool) -> str:
        url = f"{self.base_url}/{self.ig_user_id}/media"
        payload = {
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption,
            "share_to_feed": share_to_feed,
            "thumb_offset": 1000,
            "access_token": self.access_token
        }
        res = self._http_post(url, data=payload, timeout=30)
        data = res.json()
        if "id" not in data:
            raise RuntimeError(f"Failed to initialize container: {data}")
        return data["id"]

    def _wait_until_ready(self, container_id: str, max_retries: int = 85, delay_seconds: float = 1.0, on_progress: Optional[Callable[[str], None]] = None) -> None:
        url = f"{self.base_url}/{container_id}"
        params = {
            "fields": "status_code,status",
            "access_token": self.access_token
        }
        for attempt in range(max_retries):
            try:
                res = self._http_get(url, params=params, timeout=15)
                data = res.json()
                status = data.get("status_code", "").upper()
                logger.info(f"Status check {attempt + 1}/{max_retries}: {status} (container {container_id})")
                if on_progress:
                    on_progress(f"meta_status_{status.lower() or 'checking'}_{attempt + 1}")
                if status == "FINISHED":
                    return
                elif status in ["ERROR", "EXPIRED"]:
                    raise RuntimeError(f"Container processing failed: {data}")
            except requests.RequestException as req_err:
                logger.warning(f"Status check network glitch on attempt {attempt + 1}: {req_err}")

            sleep_time = delay_seconds if attempt < 20 else (2.0 if attempt < 45 else 3.5)
            time.sleep(sleep_time)
        raise TimeoutError(f"Container {container_id} timed out while processing after {max_retries} attempts.")

    def _publish_container(self, container_id: str) -> str:
        url = f"{self.base_url}/{self.ig_user_id}/media_publish"
        payload = {
            "creation_id": container_id,
            "access_token": self.access_token
        }
        res = self._http_post(url, data=payload, timeout=30)
        data = res.json()
        if "id" not in data:
            raise RuntimeError(f"Failed to publish container: {data}")
        return data["id"]

    def get_recent_published_timestamps(self, limit: int = 10) -> List[Any]:
        """Fetches live /{ig_user_id}/media timestamps for the 3-hour spacing & 24h quota guard."""
        from datetime import datetime, timezone
        if not self.ig_user_id or not self.access_token:
            return []
        url = f"{self.base_url}/{self.ig_user_id}/media"
        params = {"fields": "id,timestamp,media_type", "limit": int(limit), "access_token": self.access_token}
        try:
            res = requests.get(url, params=params, timeout=12)
            if res.status_code != 200:
                return []
            out = []
            for item in res.json().get("data", []):
                ts_raw = str(item.get("timestamp") or "").strip()
                if not ts_raw:
                    continue
                if len(ts_raw) > 5 and ts_raw[-5] in "+-" and ts_raw[-3] != ":":
                    ts_raw = ts_raw[:-2] + ":" + ts_raw[-2:]
                dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                out.append(dt.astimezone(timezone.utc))
            return out
        except Exception as exc:
            logger.debug(f"Live media timestamp lookup error: {exc}")
            return []

    def publish_photo_story(
        self,
        image_public_url: str,
        dry_run: bool = False,
        on_progress: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """Publishes a 1080x1920 photo Companion Story (zero caption field)."""
        if dry_run or not self.ig_user_id or not self.access_token:
            if on_progress:
                on_progress("story_simulated")
            return {
                "success": True,
                "mode": "dry_run",
                "media_id": f"sim_story_{int(time.time())}",
                "permalink": f"https://www.instagram.com/stories/{self.ig_user_id or 'preview'}/",
            }
        try:
            url = f"{self.base_url}/{self.ig_user_id}/media"
            payload = {
                "media_type": "STORIES",
                "image_url": image_public_url,
                "access_token": self.access_token,
            }
            res = self._http_post(url, data=payload, timeout=30)
            data = res.json()
            if "id" not in data:
                return {"success": False, "error": f"Story container error: {data}"}
            cid = data["id"]
            self._wait_until_ready(cid, max_retries=30, delay_seconds=1, on_progress=on_progress)
            mid = self._publish_container(cid)
            return {"success": True, "media_id": mid, "container_id": cid, "permalink": self._get_media_permalink(mid) or f"https://www.instagram.com/stories/{self.ig_user_id}/{mid}/"}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def _create_carousel_child_with_retry(
        self,
        slide: Dict[str, Any],
        max_attempts: int = 3,
        tunnel_heal_callback: Optional[Callable[[], Optional[str]]] = None,
    ) -> Dict[str, Any]:
        """
        Creates one carousel child container with:
          - Local image strict 4:5..1.91:1 matte-black aspect-ratio enforcement + baseline JPEG
          - 3-attempt backoff retry on Meta 9004 / 2207052 transient fetch errors
          - Public tunnel verification / heal hook before retrying 9004/2207052 errors
          - Structured Telegram diagnostics separating Meta Code 190 vs Code 9004
        """
        url = f"{self.base_url}/{self.ig_user_id}/media"
        s_type = str(slide.get("type", "image")).lower()
        local_path = slide.get("filepath") or slide.get("local_path")
        if s_type != "video" and local_path and Path(local_path).exists():
            try:
                self.enforce_meta_aspect_ratio_jpeg(local_path)
            except Exception as ar_exc:
                logger.warning(f"Aspect-ratio pre-check skipped for {local_path}: {ar_exc}")

        media_url = slide.get("url") or slide.get("public_url") or ""
        last_err = ""
        last_classified: Dict[str, Any] = {}

        for attempt in range(max_attempts):
            payload = {"is_carousel_item": "true", "access_token": self.access_token}
            if s_type == "video":
                payload["media_type"] = "VIDEO"
                payload["video_url"] = media_url
            else:
                payload["image_url"] = media_url

            try:
                res = self._http_post(url, data=payload, timeout=30)
                data = res.json()
                if "id" in data:
                    return {"id": data["id"], "type": s_type}
                last_classified = self.classify_meta_error(data)
                last_err = last_classified["diagnostic"]
                if last_classified["category"] == "meta_token_expired":
                    self._send_telegram_diagnostic(last_err)
                    break
                if last_classified["category"] == "meta_media_fetch_or_aspect" or res.status_code >= 500:
                    # Verify/heal public tunnel before retrying transient 9004 / 2207052 fetch error
                    if tunnel_heal_callback:
                        try:
                            new_base = tunnel_heal_callback()
                            if new_base and "/output/" in media_url:
                                suffix = media_url.split("/output/", 1)[1]
                                media_url = f"{new_base.rstrip('/')}/output/{suffix}"
                        except Exception as heal_exc:
                            logger.warning(f"Tunnel heal callback failed: {heal_exc}")
                    elif media_url.startswith("http"):
                        try:
                            requests.head(media_url, timeout=8)
                        except Exception:
                            pass
                    time.sleep(1.5 * (attempt + 1))
                    continue
                break
            except Exception as exc:
                last_err = str(exc)
                time.sleep(1.5 * (attempt + 1))

        if last_classified.get("category") == "meta_media_fetch_or_aspect":
            self._send_telegram_diagnostic(last_err)
        raise RuntimeError(f"Carousel child upload failed after {max_attempts} attempts: {last_err}")

    def _wait_until_ready_tiered(self, container_id: str, max_attempts: int = 80) -> None:
        """Fast tiered backoff polling (0.8s -> 1.5s -> 2.5s, max 80 attempts) with pooled HTTP keep-alive."""
        url = f"{self.base_url}/{container_id}"
        params = {"fields": "status_code,status", "access_token": self.access_token}
        for attempt in range(max_attempts):
            res = self._http_get(url, params=params, timeout=15)
            data = res.json()
            status = str(data.get("status_code", "")).upper()
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Carousel container failed: {data}")
            delay = 0.8 if attempt < 12 else (1.5 if attempt < 35 else 2.5)
            time.sleep(delay)
        raise TimeoutError(f"Carousel container {container_id} timed out after {max_attempts} attempts.")

    def publish_photo(
        self,
        image_public_url: str,
        caption: str,
        local_path: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Publishes a single branded Feed photo with strict Meta 4:5..1.91:1 yuvj420p compliance."""
        if local_path and Path(local_path).exists():
            self.enforce_meta_aspect_ratio_jpeg(local_path)
        if dry_run or not self.ig_user_id or not self.access_token:
            return {
                "success": True,
                "mode": "dry_run",
                "media_id": f"sim_photo_{int(time.time())}",
                "permalink": f"https://www.instagram.com/p/sim_{int(time.time())}/",
            }
        try:
            create_url = f"{self.api_base}/{self.ig_user_id}/media"
            res = requests.post(
                create_url,
                data={
                    "image_url": image_public_url,
                    "caption": caption,
                    "access_token": self.access_token,
                },
                timeout=30,
            )
            data = res.json()
            if "id" not in data:
                err_obj = data.get("error", {}) if isinstance(data, dict) else {}
                return {
                    "success": False,
                    "error": err_obj.get("message") or str(data),
                    "code": err_obj.get("code"),
                    "subcode": err_obj.get("error_subcode"),
                }
            creation_id = data["id"]
            pub_res = requests.post(
                f"{self.api_base}/{self.ig_user_id}/media_publish",
                data={"creation_id": creation_id, "access_token": self.access_token},
                timeout=30,
            ).json()
            if "id" not in pub_res:
                err_obj = pub_res.get("error", {}) if isinstance(pub_res, dict) else {}
                return {
                    "success": False,
                    "error": err_obj.get("message") or str(pub_res),
                    "code": err_obj.get("code"),
                    "subcode": err_obj.get("error_subcode"),
                }
            media_id = pub_res["id"]
            permalink = None
            try:
                p_info = requests.get(
                    f"{self.api_base}/{media_id}",
                    params={"fields": "permalink", "access_token": self.access_token},
                    timeout=10,
                ).json()
                permalink = p_info.get("permalink")
            except Exception:
                pass
            return {"success": True, "mode": "live", "media_id": media_id, "permalink": permalink}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    def publish_carousel(
        self,
        slides: List[Dict[str, Any]],
        caption: str,
        dry_run: bool = False,
        on_progress: Optional[Callable[[str], None]] = None,
        batch_size: int = 4,
        max_slides: int = 20,
        tunnel_heal_callback: Optional[Callable[[], Optional[str]]] = None,
    ) -> Dict[str, Any]:
        """
        Tunnel-Safe High-Throughput Meta Graph API v21.0 Carousel Publisher (2-20 slides):
          - Zero-copy check for already-compliant 1080x1350 baseline yuvj420p JPEGs
          - Uploads ALL slides (10, 14, up to 20) in parallel batches (default 4) preserving exact order
          - Verifies/heals public tunnel on transient Meta 9004 / 2207052 fetch errors before retrying
          - Polls video child containers concurrently with pooled keep-alive HTTP, then publishes parent CAROUSEL
        """
        from concurrent.futures import ThreadPoolExecutor

        if not slides or len(slides) < 2:
            return {"success": False, "error": "Instagram Carousels require at least 2 slides."}
        slides = slides[: max(10, int(max_slides or 20))]
        step = max(1, min(6, int(batch_size or 4)))

        if dry_run or not self.ig_user_id or not self.access_token:
            for s in slides:
                lp = s.get("filepath") or s.get("local_path")
                if str(s.get("type", "image")).lower() != "video" and lp and Path(lp).exists():
                    self.enforce_meta_aspect_ratio_jpeg(lp)
            if on_progress:
                on_progress("carousel_simulated")
            return {
                "success": True,
                "mode": "dry_run",
                "batch_size": step,
                "slides_count": len(slides),
                "media_id": f"sim_carousel_{int(time.time())}",
                "permalink": f"https://www.instagram.com/p/sim_{int(time.time())}/",
            }

        try:
            effective_heal = tunnel_heal_callback
            if effective_heal is None:
                try:
                    from publisher.tunnel_service import heal_tunnel
                    effective_heal = heal_tunnel
                except Exception:
                    effective_heal = None

            ordered_children: List[Dict[str, Any]] = []
            # Upload in staggered batches of 2 (tunnel-safe) preserving exact slide order
            healed_base_holder: Dict[str, Optional[str]] = {"base": None}

            def _wrapped_heal() -> Optional[str]:
                if not effective_heal:
                    return None
                nb = effective_heal()
                if nb:
                    healed_base_holder["base"] = nb.rstrip("/")
                return nb

            for i in range(0, len(slides), step):
                batch = slides[i : i + step]
                if healed_base_holder["base"]:
                    for s in batch:
                        u = s.get("url") or s.get("public_url") or ""
                        if "/output/" in u:
                            s["url"] = f"{healed_base_holder['base']}/output/{u.split('/output/', 1)[1]}"
                with ThreadPoolExecutor(max_workers=len(batch)) as ex:
                    batch_results = list(ex.map(
                        lambda s: self._create_carousel_child_with_retry(s, tunnel_heal_callback=_wrapped_heal),
                        batch,
                    ))
                ordered_children.extend(batch_results)
                if i + step < len(slides):
                    time.sleep(0.15)

            # Poll all video child containers concurrently
            video_ids = [c["id"] for c in ordered_children if c.get("type") == "video"]
            if video_ids:
                with ThreadPoolExecutor(max_workers=min(4, len(video_ids))) as ex:
                    list(ex.map(self._wait_until_ready_tiered, video_ids))

            # Create parent CAROUSEL container (auto-fallback to 10 children if Meta caps API at 10)
            url = f"{self.base_url}/{self.ig_user_id}/media"
            active_children = ordered_children
            parent_payload = {
                "media_type": "CAROUSEL",
                "children": ",".join(c["id"] for c in active_children),
                "caption": caption,
                "access_token": self.access_token,
            }
            res = self._http_post(url, data=parent_payload, timeout=30)
            pdata = res.json()
            if "id" not in pdata and len(active_children) > 10:
                err_txt = str(pdata).lower()
                if "10" in err_txt or "children" in err_txt or "limit" in err_txt or "too many" in err_txt:
                    logger.warning(
                        f"Meta Graph API rejected {len(active_children)} carousel children ({err_txt[:160]}); "
                        "retrying parent CAROUSEL with first 10 children..."
                    )
                    active_children = ordered_children[:10]
                    parent_payload["children"] = ",".join(c["id"] for c in active_children)
                    res = self._http_post(url, data=parent_payload, timeout=30)
                    pdata = res.json()
            if "id" not in pdata:
                classified = self.classify_meta_error(pdata)
                if classified["category"] in ("meta_token_expired", "meta_media_fetch_or_aspect"):
                    self._send_telegram_diagnostic(classified["diagnostic"])
                raise RuntimeError(f"Failed to create parent CAROUSEL container: {classified['diagnostic']}")
            parent_id = pdata["id"]
            self._wait_until_ready_tiered(parent_id, max_attempts=80)
            media_id = self._publish_container(parent_id)
            permalink = self._get_media_permalink(media_id) or f"https://www.instagram.com/p/{media_id}/"
            return {
                "success": True,
                "batch_size": step,
                "media_id": media_id,
                "container_id": parent_id,
                "slides_count": len(active_children),
                "permalink": permalink,
            }
        except Exception as exc:
            logger.error(f"Batch-{step} Carousel publish failed: {exc}")
            return {"success": False, "error": str(exc)}

    @classmethod
    def discover_instagram_accounts(cls, user_access_token: str, version: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Auto-discovers all connected Facebook Pages and linked Instagram Business/Creator
        accounts from a Meta User Token OR Business Manager System User Token.
        """
        v = version or settings.META_GRAPH_VERSION
        url = f"https://graph.facebook.com/{v}/me/accounts"
        params = {
            "fields": "id,name,access_token,category,instagram_business_account{id,username,name,profile_picture_url,followers_count}",
            "limit": 100,
            "access_token": user_access_token
        }
        discovered: List[Dict[str, Any]] = []
        seen_ids = set()
        try:
            res = requests.get(url, params=params, timeout=15)
            if res.status_code == 200:
                data = res.json()
                for page in data.get("data", []):
                    page_name = page.get("name")
                    page_token = page.get("access_token") or user_access_token
                    ig_acc = page.get("instagram_business_account")
                    if ig_acc and ig_acc.get("id") and str(ig_acc["id"]) not in seen_ids:
                        seen_ids.add(str(ig_acc["id"]))
                        username = ig_acc.get("username", "")
                        discovered.append({
                            "id": username.replace(".", "_") if username else f"ig_{ig_acc['id']}",
                            "handle": f"@{username}" if username else f"@ig_{ig_acc['id']}",
                            "display_name": ig_acc.get("name") or page_name,
                            "niche": "Tech and Science",
                            "ig_user_id": str(ig_acc["id"]),
                            "access_token": page_token,
                            "avatar_initials": (username[:2] if username else "IG").upper(),
                            "brand_color": "#f97316",
                            "profile_pic_url": ig_acc.get("profile_picture_url", ""),
                            "followers": ig_acc.get("followers_count", 0),
                            "fb_page_name": page_name,
                            "is_active": 1
                        })
            else:
                logger.warning(f"Meta discovery error (/me/accounts): {res.status_code} - {res.text[:200]}")
        except Exception as e:
            logger.error(f"Failed to discover Instagram accounts via /me/accounts: {e}")

        # System User Tokens (Meta Business Manager) expose assigned IG accounts via /me/assigned_instagram_accounts
        try:
            su_url = f"https://graph.facebook.com/{v}/me/assigned_instagram_accounts"
            su_res = requests.get(
                su_url,
                params={
                    "fields": "id,username,name,profile_picture_url,followers_count",
                    "limit": 100,
                    "access_token": user_access_token,
                },
                timeout=15,
            )
            if su_res.status_code == 200:
                for ig_acc in (su_res.json().get("data") or []):
                    ig_id = str(ig_acc.get("id") or "")
                    if not ig_id or ig_id in seen_ids:
                        continue
                    seen_ids.add(ig_id)
                    username = ig_acc.get("username", "")
                    discovered.append({
                        "id": username.replace(".", "_") if username else f"ig_{ig_id}",
                        "handle": f"@{username}" if username else f"@ig_{ig_id}",
                        "display_name": ig_acc.get("name") or username or f"IG {ig_id}",
                        "niche": "Tech and Science",
                        "ig_user_id": ig_id,
                        "access_token": user_access_token,
                        "avatar_initials": (username[:2] if username else "IG").upper(),
                        "brand_color": "#f97316",
                        "profile_pic_url": ig_acc.get("profile_picture_url", ""),
                        "followers": ig_acc.get("followers_count", 0),
                        "fb_page_name": "Meta Business Manager",
                        "is_active": 1
                    })
        except Exception as e:
            logger.debug(f"System user IG discovery skipped: {e}")

        return discovered

    @classmethod
    def test_token_validity(cls, access_token: str, version: Optional[str] = None) -> Dict[str, Any]:
        """
        Tests whether an access token (User, Page, or Business Manager System User) is valid
        and inspects its identity.
        """
        if not access_token:
            return {"valid": False, "error": "No token provided"}
        v = version or settings.META_GRAPH_VERSION
        try:
            me_url = f"https://graph.facebook.com/{v}/me"
            res = requests.get(me_url, params={"fields": "id,name", "access_token": access_token}, timeout=10)
            if res.status_code == 200:
                me_data = res.json()
                if isinstance(me_data, dict) and me_data.get("id"):
                    return {
                        "valid": True,
                        "id": me_data.get("id"),
                        "name": me_data.get("name"),
                        "type": "PAGE_OR_USER_TOKEN",
                        "status": "ACTIVE"
                    }
                # Business Manager System User tokens often return 200 {} on /me; verify via assigned IG accounts / app
                su_res = requests.get(
                    f"https://graph.facebook.com/{v}/me/assigned_instagram_accounts",
                    params={"fields": "id,username,name", "limit": 50, "access_token": access_token},
                    timeout=10,
                )
                if su_res.status_code == 200:
                    ig_list = su_res.json().get("data") or []
                    if ig_list:
                        first = ig_list[0]
                        return {
                            "valid": True,
                            "id": first.get("id"),
                            "name": f"@{first.get('username') or first.get('name')} (+{len(ig_list)-1} more)" if len(ig_list) > 1 else f"@{first.get('username') or first.get('name')}",
                            "type": "SYSTEM_USER_TOKEN",
                            "assigned_accounts": len(ig_list),
                            "status": "ACTIVE",
                        }
                app_res = requests.get(
                    f"https://graph.facebook.com/{v}/app",
                    params={"fields": "id,name", "access_token": access_token},
                    timeout=10,
                )
                if app_res.status_code == 200 and app_res.json().get("id"):
                    app_data = app_res.json()
                    return {
                        "valid": True,
                        "id": app_data.get("id"),
                        "name": app_data.get("name"),
                        "type": "SYSTEM_USER_TOKEN",
                        "assigned_accounts": 0,
                        "status": "ACTIVE",
                    }
                return {
                    "valid": False,
                    "error": "Token is inactive, expired, or missing permissions."
                }
            else:
                try:
                    err_msg = res.json().get("error", {}).get("message", res.text[:150])
                except Exception:
                    err_msg = res.text[:150]
                return {"valid": False, "error": err_msg}
        except Exception as e:
            return {"valid": False, "error": str(e)}

    @classmethod
    def get_oauth_url(
        cls,
        app_id: Optional[str] = None,
        redirect_uri: Optional[str] = None,
        state: str = "octopus_meta_oauth",
        version: Optional[str] = None
    ) -> str:
        """
        Builds the 1-Click Meta OAuth authorization dialog URL.
        """
        aid = app_id or getattr(settings, "META_APP_ID", "") or os.getenv("META_APP_ID", "")
        red_uri = redirect_uri or getattr(settings, "META_REDIRECT_URI", "") or "http://localhost:8000/api/auth/meta/callback"
        v = version or settings.META_GRAPH_VERSION
        scopes = [
            "pages_show_list",
            "pages_read_engagement",
            "pages_manage_posts",
            "instagram_basic",
            "instagram_content_publish",
            "business_management"
        ]
        return (
            f"https://www.facebook.com/{v}/dialog/oauth"
            f"?client_id={aid}"
            f"&redirect_uri={requests.utils.quote(red_uri)}"
            f"&scope={','.join(scopes)}"
            f"&response_type=code"
            f"&state={state}"
        )

    @classmethod
    def exchange_code_for_user_token(
        cls,
        code: str,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
        redirect_uri: Optional[str] = None,
        version: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Exchanges temporary OAuth authorization code for short-lived user access token.
        """
        aid = app_id or getattr(settings, "META_APP_ID", "") or os.getenv("META_APP_ID", "")
        sec = app_secret or getattr(settings, "META_APP_SECRET", "") or os.getenv("META_APP_SECRET", "")
        red_uri = redirect_uri or getattr(settings, "META_REDIRECT_URI", "") or "http://localhost:8000/api/auth/meta/callback"
        v = version or settings.META_GRAPH_VERSION

        url = f"https://graph.facebook.com/{v}/oauth/access_token"
        params = {
            "client_id": aid,
            "client_secret": sec,
            "redirect_uri": red_uri,
            "code": code
        }
        res = requests.get(url, params=params, timeout=15)
        if res.status_code == 200:
            return res.json()
        err = res.json().get("error", {}).get("message", res.text[:200])
        raise RuntimeError(f"Code exchange failed ({res.status_code}): {err}")

    @classmethod
    def exchange_for_long_lived_user_token(
        cls,
        short_lived_token: str,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
        version: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Exchanges a short-lived user access token for a 60-day long-lived user token.
        """
        aid = app_id or getattr(settings, "META_APP_ID", "") or os.getenv("META_APP_ID", "")
        sec = app_secret or getattr(settings, "META_APP_SECRET", "") or os.getenv("META_APP_SECRET", "")
        v = version or settings.META_GRAPH_VERSION

        if not aid or not sec:
            logger.warning("META_APP_ID or META_APP_SECRET missing; cannot exchange for long-lived token")
            return {"access_token": short_lived_token, "is_long_lived": False}

        url = f"https://graph.facebook.com/{v}/oauth/access_token"
        params = {
            "grant_type": "fb_exchange_token",
            "client_id": aid,
            "client_secret": sec,
            "fb_exchange_token": short_lived_token
        }
        res = requests.get(url, params=params, timeout=15)
        if res.status_code == 200:
            data = res.json()
            data["is_long_lived"] = True
            return data
        logger.warning(f"Long-lived exchange failed ({res.status_code}): {res.text[:150]}")
        return {"access_token": short_lived_token, "is_long_lived": False}

    @classmethod
    def inspect_token(
        cls,
        access_token: str,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
        version: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Inspects token longevity, scopes, and target identity via Meta debug_token endpoint.
        """
        if not access_token:
            return {"is_valid": False, "error": "No token provided"}
        aid = app_id or getattr(settings, "META_APP_ID", "") or os.getenv("META_APP_ID", "")
        sec = app_secret or getattr(settings, "META_APP_SECRET", "") or os.getenv("META_APP_SECRET", "")
        v = version or settings.META_GRAPH_VERSION

        app_token = f"{aid}|{sec}" if aid and sec else access_token
        url = f"https://graph.facebook.com/{v}/debug_token"
        params = {
            "input_token": access_token,
            "access_token": app_token
        }
        try:
            res = requests.get(url, params=params, timeout=12)
            if res.status_code == 200:
                data = res.json().get("data", {})
                expires_at = data.get("expires_at", 0)
                is_permanent = (expires_at == 0 or data.get("type", "").upper() == "PAGE")
                return {
                    "is_valid": data.get("is_valid", False),
                    "app_id": data.get("app_id"),
                    "application": data.get("application"),
                    "type": data.get("type"),
                    "expires_at": expires_at,
                    "is_permanent": is_permanent,
                    "longevity_label": "Permanent (Never Expires)" if is_permanent else f"Expires at timestamp {expires_at}",
                    "scopes": data.get("scopes", []),
                    "user_id": data.get("user_id")
                }
            return cls.test_token_validity(access_token, version=v)
        except Exception as e:
            return {"is_valid": False, "error": str(e)}

    @classmethod
    def process_oauth_callback(
        cls,
        code: str,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
        redirect_uri: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Executes the entire 1-Click Meta handshake:
        1. Code -> Short-Lived User Token
        2. Short-Lived User Token -> 60-Day Long-Lived User Token
        3. Long-Lived Token -> Permanent Page Access Tokens & Linked Instagram Accounts
        4. Saves discovered accounts to DB & updates .env
        """
        aid = app_id or getattr(settings, "META_APP_ID", "") or os.getenv("META_APP_ID", "")
        sec = app_secret or getattr(settings, "META_APP_SECRET", "") or os.getenv("META_APP_SECRET", "")
        red_uri = redirect_uri or getattr(settings, "META_REDIRECT_URI", "") or "http://localhost:8000/api/auth/meta/callback"

        short_lived = cls.exchange_code_for_user_token(code, aid, sec, red_uri)
        short_token = short_lived.get("access_token", "")

        best_token = short_token
        if sec:
            try:
                long_lived = cls.exchange_for_long_lived_user_token(short_token, aid, sec)
                best_token = long_lived.get("access_token") or short_token
            except Exception as ex_err:
                logger.warning(f"Could not exchange for long-lived user token: {ex_err}")

        discovered = cls.discover_instagram_accounts(best_token)

        from storage.db import add_or_update_account
        for acc in discovered:
            add_or_update_account(acc)

        primary_token = best_token
        primary_ig_id = ""
        if discovered:
            primary_token = discovered[0].get("access_token") or best_token
            primary_ig_id = discovered[0].get("ig_user_id") or ""

        cls._save_tokens_to_env(access_token=primary_token, ig_user_id=primary_ig_id, app_id=aid, app_secret=sec)

        return {
            "success": True,
            "accounts_discovered": len(discovered),
            "accounts": discovered,
            "primary_ig_user_id": primary_ig_id,
            "token_type": "PERMANENT_PAGE_TOKEN" if discovered else "USER_ACCESS_TOKEN",
            "message": f"Successfully connected {len(discovered)} Instagram accounts with permanent tokens!"
        }

    @classmethod
    def upgrade_and_save_token(
        cls,
        token: str,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        1-Click Token Upgrade: Takes any token (short-lived or long-lived), converts it to
        Permanent Page Tokens, discovers all linked Instagram accounts, and saves them.
        """
        clean_token = token.strip()
        aid = app_id or getattr(settings, "META_APP_ID", "") or os.getenv("META_APP_ID", "")
        sec = app_secret or getattr(settings, "META_APP_SECRET", "") or os.getenv("META_APP_SECRET", "")

        best_token = clean_token
        if aid and sec:
            try:
                long_res = cls.exchange_for_long_lived_user_token(clean_token, aid, sec)
                best_token = long_res.get("access_token") or clean_token
            except Exception as e:
                logger.warning(f"Could not convert token to long-lived: {e}")

        discovered = cls.discover_instagram_accounts(best_token)

        from storage.db import add_or_update_account
        for acc in discovered:
            add_or_update_account(acc)

        primary_token = discovered[0].get("access_token") if discovered else best_token
        primary_ig_id = discovered[0].get("ig_user_id") if discovered else ""

        cls._save_tokens_to_env(access_token=primary_token, ig_user_id=primary_ig_id, app_id=aid, app_secret=sec)

        return {
            "success": True,
            "discovered_count": len(discovered),
            "accounts": discovered,
            "is_permanent": bool(discovered),
            "primary_ig_user_id": primary_ig_id,
            "message": f"Successfully upgraded and saved {len(discovered)} Instagram accounts with permanent access tokens."
        }

    @staticmethod
    def _save_tokens_to_env(access_token: str, ig_user_id: str = "", app_id: str = "", app_secret: str = "") -> None:
        """Helper to safely write Meta tokens and IDs to .env file."""
        env_path = settings.BASE_DIR / ".env"
        lines = []
        if env_path.exists():
            with open(env_path, "r", encoding="utf-8") as f:
                lines = f.readlines()

        keys_to_update = {
            "META_GRAPH_ACCESS_TOKEN": access_token,
        }
        if ig_user_id:
            keys_to_update["INSTAGRAM_USER_ID"] = ig_user_id
        if app_id:
            keys_to_update["META_APP_ID"] = app_id
        if app_secret:
            keys_to_update["META_APP_SECRET"] = app_secret

        updated_keys = set()
        new_lines = []
        for line in lines:
            matched = False
            for k, val in keys_to_update.items():
                if line.startswith(f"{k}="):
                    new_lines.append(f"{k}={val}\n")
                    updated_keys.add(k)
                    matched = True
                    break
            if not matched:
                new_lines.append(line)

        for k, val in keys_to_update.items():
            if k not in updated_keys and val:
                new_lines.append(f"{k}={val}\n")

        with open(env_path, "w", encoding="utf-8") as f:
            f.writelines(new_lines)

        settings.META_ACCESS_TOKEN = access_token
        settings.META_GRAPH_ACCESS_TOKEN = access_token
        if ig_user_id:
            settings.IG_USER_ID = ig_user_id
            settings.INSTAGRAM_USER_ID = ig_user_id
        if app_id:
            settings.META_APP_ID = app_id
        if app_secret:
            settings.META_APP_SECRET = app_secret
        logger.info("Updated Meta credentials in .env and runtime settings")

    # ------------------------------------------------------------------
    # Upgrade #3: Automated First-Comment Debate Trigger (Official Graph API)
    # ------------------------------------------------------------------
    def post_first_comment(
        self,
        media_id: str,
        comment_text: str,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Posts a crisp 1-line debate/curiosity question as the first comment right after publishing
        via `POST /{media_id}/comments`. Non-fatal if token lacks `instagram_manage_comments`.
        """
        clean_msg = str(comment_text or "").strip()
        if not media_id or not clean_msg:
            return {"success": False, "skipped": True, "reason": "empty media_id or comment"}
        if dry_run:
            return {"success": True, "dry_run": True, "media_id": str(media_id), "message": clean_msg}
        if not self.access_token:
            return {"success": False, "skipped": True, "reason": "missing access_token"}
        try:
            url = f"{self.base_url}/{media_id}/comments"
            res = requests.post(
                url,
                data={"message": clean_msg, "access_token": self.access_token},
                timeout=15,
            )
            if res.status_code in (200, 201):
                cid = (res.json() or {}).get("id")
                logger.info(f"Posted first comment {cid} on media {media_id}")
                return {"success": True, "comment_id": cid, "media_id": str(media_id), "message": clean_msg}
            err_body = res.text[:200]
            logger.warning(f"First-comment skipped for media {media_id} (HTTP {res.status_code}): {err_body}")
            return {"success": False, "status_code": res.status_code, "error": err_body}
        except Exception as exc:
            logger.warning(f"First-comment error for media {media_id}: {exc}")
            return {"success": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Upgrade #4: Official Meta Graph API Insights Fetcher (+6h Winner Check)
    # ------------------------------------------------------------------
    def fetch_media_insights(
        self,
        media_id: str,
        media_type: str = "REEL",
    ) -> Dict[str, Any]:
        """
        Fetches post performance (`reach`, `shares`, `saved`, `likes`, `comments`, `total_interactions`)
        via official Meta Graph API v21.0 for `+6h` Winner Multiplication & Page Health tracking.
        """
        if not media_id or not self.access_token:
            return {"success": False, "error": "missing media_id or access_token"}

        metrics = "reach,shares,saved,likes,comments,total_interactions"
        out: Dict[str, Any] = {
            "success": False,
            "media_id": str(media_id),
            "media_type": str(media_type or "REEL").upper(),
            "reach": 0,
            "shares": 0,
            "saved": 0,
            "likes": 0,
            "comments": 0,
            "total_interactions": 0,
        }
        try:
            url = f"{self.base_url}/{media_id}/insights"
            res = requests.get(
                url,
                params={"metric": metrics, "access_token": self.access_token},
                timeout=15,
            )
            if res.status_code == 200:
                for item in (res.json() or {}).get("data") or []:
                    name = str(item.get("name") or "").lower()
                    vals = item.get("values") or []
                    val = int((vals[0].get("value") if vals and isinstance(vals[0], dict) else item.get("total_value", {}).get("value", 0)) or 0)
                    if name in out:
                        out[name] = val
                out["success"] = True
            else:
                # Graceful fallback to basic media counts if insights metric set is restricted
                fb_url = f"{self.base_url}/{media_id}"
                fb = requests.get(
                    fb_url,
                    params={"fields": "like_count,comments_count,media_type,timestamp", "access_token": self.access_token},
                    timeout=12,
                )
                if fb.status_code == 200:
                    d = fb.json() or {}
                    out["likes"] = int(d.get("like_count") or 0)
                    out["comments"] = int(d.get("comments_count") or 0)
                    out["total_interactions"] = out["likes"] + out["comments"]
                    out["success"] = True
                else:
                    out["error"] = f"HTTP {res.status_code}: {res.text[:160]}"
        except Exception as exc:
            out["error"] = str(exc)

        reach = max(0, int(out.get("reach") or 0))
        out["sends_per_reach"] = round(out["shares"] / reach, 5) if reach > 0 else 0.0
        out["saves_per_reach"] = round(out["saved"] / reach, 5) if reach > 0 else 0.0
        return out
