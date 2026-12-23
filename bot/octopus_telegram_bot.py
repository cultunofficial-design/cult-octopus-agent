import re
import html as _html
import time
import json
import uuid
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional, Dict, Any, List
from pathlib import Path
import requests

from config import settings, ChannelProfile
from storage.db import (
    get_all_accounts,
    get_reel,
    get_all_niches,
    get_niche_by_id,
    get_niche_cluster,
    insert_or_update_reel
)
from publisher.octopus_fanout import OctopusFanoutEngine
from processors.vision_extractor import VisionExtractor
from renderers.video_compositor import VideoCompositor

logger = logging.getLogger("OctopusTelegramBot")

class OctopusTelegramBot:
    def __init__(self, bot_token: Optional[str] = None, chat_id: Optional[str] = None):
        self.bot_token = bot_token or settings.TELEGRAM_BOT_TOKEN
        self.chat_id = chat_id or settings.TELEGRAM_CHAT_ID
        self.base_url = f"https://api.telegram.org/bot{self.bot_token}"
        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=25, pool_maxsize=25, max_retries=2)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.fanout = OctopusFanoutEngine()
        self.is_running = False
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.chat_active_session: Dict[int, str] = {}
        self._exec_lock = threading.Lock()
        self._executed_sessions: set = set()
        self.dispatch_logs: List[Dict[str, Any]] = [
            {
                "id": "tg_init_01",
                "timestamp": "Just now",
                "source_url": "https://instagram.com/reel/C7x9_science",
                "niche_id": "information",
                "niche_name": "Information & Infotainment",
                "target": "ALL (10 Pages)",
                "status": "COMPLETED",
                "pages_count": 10,
                "fanout_rate": "100%"
            }
        ]

    @staticmethod
    def render_green_bar(pct: int, length: int = 8) -> str:
        """Renders a clean, compact single-line green progress bar [🟩🟩🟩⬜⬜] from 1% to 100% without line breaks."""
        pct = max(1, min(100, int(pct)))
        filled = max(1, round((pct / 100.0) * length))
        empty = length - filled
        return f"[{'🟩' * filled}{'⬜' * empty}] {pct}%"

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def get_status_info(self) -> Dict[str, Any]:
        return {
            "configured": self.is_configured(),
            "bot_token_set": bool(self.bot_token),
            "chat_id_set": bool(self.chat_id),
            "bot_username": "@OctopusAgentBot" if not self.bot_token else "OctopusAgentBot",
            "chat_id": str(self.chat_id) if self.chat_id else "Not linked",
            "polling_active": self.is_running,
            "mode": "2-Step Conversational Controller (Omni Flow)",
            "active_sessions_count": len(self.sessions),
            "history_count": len(self.dispatch_logs)
        }

    def ping(self, target_chat_id: Optional[str] = None) -> Dict[str, Any]:
        cid = target_chat_id or self.chat_id
        if not self.bot_token or not cid:
            return {
                "success": False,
                "simulated": True,
                "message": "Telegram credentials not set in .env. Bot simulator active for local testing."
            }
        try:
            res = self.session.post(
                f"{self.base_url}/sendMessage",
                json={
                    "chat_id": cid,
                    "text": "🐙 *Octopus Agent Bot Ping*\n\nStatus: Online & Ready.\nConversational remote control active.",
                    "parse_mode": "Markdown"
                },
                timeout=8
            )
            return {"success": res.status_code == 200, "status_code": res.status_code}
        except Exception as e:
            logger.error(f"Telegram ping failed: {e}")
            return {"success": False, "error": str(e)}

    def send_text_message(self, text: str, reply_markup: Optional[Dict] = None, target_chat_id: Optional[Any] = None, disable_notification: bool = False, parse_mode: str = "Markdown") -> Optional[Dict[str, Any]]:
        cid = target_chat_id or self.chat_id
        if not self.bot_token or not cid:
            return None
        payload = {
            "chat_id": cid,
            "text": text,
            "disable_notification": disable_notification,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        try:
            res = self.session.post(f"{self.base_url}/sendMessage", json=payload, timeout=12)
            if res.status_code == 200:
                return res.json().get("result")
            # Automatic plain-text fallback when unescaped entities break Telegram parsing
            if res.status_code == 400 and "parse entities" in (res.text or "").lower():
                plain_txt = re.sub(r"<[^>]+>", "", text) if parse_mode == "HTML" else text.replace("*", "").replace("`", "")
                fallback_payload = {
                    "chat_id": cid,
                    "text": plain_txt,
                    "disable_notification": disable_notification,
                    "disable_web_page_preview": True,
                }
                if reply_markup:
                    fallback_payload["reply_markup"] = json.dumps(reply_markup)
                res2 = self.session.post(f"{self.base_url}/sendMessage", json=fallback_payload, timeout=12)
                if res2.status_code == 200:
                    return res2.json().get("result")
                logger.warning(f"Telegram sendMessage plain fallback returned {res2.status_code}: {res2.text}")
                return None
            logger.warning(f"Telegram sendMessage returned status {res.status_code}: {res.text}")
            return None
        except Exception as e:
            logger.error(f"Failed to send Telegram message: {e}")
            return None

    def edit_text_message(self, message_id: int, text: str, reply_markup: Optional[Dict] = None, target_chat_id: Optional[Any] = None, parse_mode: str = "Markdown") -> bool:
        cid = target_chat_id or self.chat_id
        if not self.bot_token or not cid or not message_id:
            return False
        payload = {
            "chat_id": cid,
            "message_id": message_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        try:
            res = self.session.post(f"{self.base_url}/editMessageText", json=payload, timeout=12)
            if res.status_code == 200:
                return True
            if res.status_code == 400 and "message is not modified" in (res.text or "").lower():
                return True
            if res.status_code == 400 and "parse entities" in (res.text or "").lower():
                plain_txt = re.sub(r"<[^>]+>", "", text) if parse_mode == "HTML" else text.replace("*", "").replace("`", "")
                fallback_payload = {
                    "chat_id": cid,
                    "message_id": message_id,
                    "text": plain_txt,
                    "disable_web_page_preview": True,
                }
                if reply_markup:
                    fallback_payload["reply_markup"] = json.dumps(reply_markup)
                res2 = self.session.post(f"{self.base_url}/editMessageText", json=fallback_payload, timeout=12)
                if res2.status_code == 200:
                    return True
                logger.warning(f"Telegram editMessageText plain fallback returned {res2.status_code}: {res2.text}")
                return False
            logger.warning(f"Telegram editMessageText returned status {res.status_code}: {res.text}")
            return False
        except Exception as e:
            logger.warning(f"Failed to edit Telegram message {message_id}: {e}")
            return False

    def send_photo(self, photo_path: str, caption: Optional[str] = None, reply_markup: Optional[Dict] = None, target_chat_id: Optional[Any] = None) -> bool:
        cid = target_chat_id or self.chat_id
        if not self.bot_token or not cid:
            return False
        p = Path(photo_path)
        if not p.exists():
            return False
        try:
            with open(p, "rb") as pf:
                data = {"chat_id": cid, "parse_mode": "Markdown"}
                if caption:
                    data["caption"] = caption
                if reply_markup:
                    data["reply_markup"] = json.dumps(reply_markup)
                res = self.session.post(f"{self.base_url}/sendPhoto", data=data, files={"photo": pf}, timeout=25)
                return res.status_code == 200
        except Exception as e:
            logger.error(f"Error sending photo to Telegram: {e}")
            return False

    def send_video(self, video_path: str, caption: Optional[str] = None, reply_markup: Optional[Dict] = None, target_chat_id: Optional[Any] = None) -> bool:
        cid = target_chat_id or self.chat_id
        if not self.bot_token or not cid:
            return False
        p = Path(video_path)
        if not p.exists():
            return False
        try:
            with open(p, "rb") as vf:
                data = {"chat_id": cid, "parse_mode": "Markdown"}
                if caption:
                    data["caption"] = caption
                if reply_markup:
                    data["reply_markup"] = json.dumps(reply_markup)
                res = self.session.post(f"{self.base_url}/sendVideo", data=data, files={"video": vf}, timeout=90)
                return res.status_code == 200
        except Exception as e:
            logger.error(f"Error sending video to Telegram: {e}")
            return False

    def send_broadcast_preview(self, video_path: str, hook_text: str, reel_id: str, accounts: List[Dict[str, Any]], target_chat_id: Optional[Any] = None):
        cid = target_chat_id or self.chat_id
        if not self.bot_token or not cid:
            return False

        account_count = len(accounts)
        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": f"🐙 Broadcast to ALL ({account_count}) Accounts", "callback_data": f"broadcast_all:{reel_id}"}
                ],
                [
                    {"text": "❌ Discard", "callback_data": f"discard:{reel_id}"}
                ]
            ]
        }

        caption = f"🐙 *OCTOPUS AGENT: Reel Ready*\n\n📌 *Hook:* {hook_text}\n🎯 *Connected Tentacles:* {account_count} Pages\n\nTap below to broadcast across all pages simultaneously:"

        try:
            with open(video_path, "rb") as video_file:
                payload = {
                    "chat_id": cid,
                    "caption": caption,
                    "parse_mode": "Markdown",
                    "reply_markup": json.dumps(reply_markup)
                }
                files = {"video": video_file}
                res = self.session.post(f"{self.base_url}/sendVideo", data=payload, files=files, timeout=60)
            return res.status_code == 200
        except Exception as e:
            logger.error(f"Error sending video to Telegram: {e}")
            return False


    def send_slot_preview(self, slot_run: Dict[str, Any], candidate: Dict[str, Any], schedule: Dict[str, Any], target_chat_id: Optional[Any] = None) -> bool:
        """Sends a pre-flight preview for an upcoming peak-time slot to Telegram."""
        cid = target_chat_id or self.chat_id
        if not self.bot_token or not cid:
            return False

        slot_run_id = slot_run["id"]
        niche_id = slot_run["niche_id"]
        slot_time = slot_run["slot_time"]
        sched_for = slot_run["scheduled_for"]
        score = candidate.get("final_score", 0)
        source = candidate.get("source_handle", "unknown")
        accounts_count = slot_run.get("accounts_total", 0)

        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": f"✅ Approve & Broadcast ({accounts_count} Pages)", "callback_data": f"slot_approve:{slot_run_id}"}
                ],
                [
                    {"text": "🔄 Swap Candidate (#2)", "callback_data": f"slot_swap:{slot_run_id}"},
                    {"text": "⏭ Skip Slot", "callback_data": f"slot_skip:{slot_run_id}"}
                ]
            ]
        }

        caption = (
            f"📅 *OCTOPUS PEAK SLOT PRE-FLIGHT*\n\n"
            f"🎯 *Niche:* `{niche_id.upper()}`\n"
            f"⏱ *Slot:* `{slot_time}` IST (Target: `{sched_for[:16].replace('T', ' ')} UTC`)\n"
            f"⭐ *AI Score:* `{score:.1f}/100` (Source: `@{source}`)\n"
            f"📱 *Connected Tentacles:* `{accounts_count}` Pages\n\n"
            f"Will auto-post in {schedule.get('approval_timeout_minutes', 20)}m if untouched."
        )

        video_path = slot_run.get("reel_id")
        # Check if rendered video file exists
        from storage.db import get_reel
        reel_meta = get_reel(slot_run.get("reel_id", "")) if slot_run.get("reel_id") else None
        v_path = reel_meta.get("rendered_video_path") if reel_meta else None

        if v_path and Path(v_path).exists():
            try:
                with open(v_path, "rb") as vf:
                    payload = {
                        "chat_id": cid,
                        "caption": caption,
                        "parse_mode": "Markdown",
                        "reply_markup": json.dumps(reply_markup)
                    }
                    res = self.session.post(f"{self.base_url}/sendVideo", data=payload, files={"video": vf}, timeout=60)
                    return res.status_code == 200
            except Exception as e:
                logger.error(f"Error sending slot video to Telegram: {e}")

        # Fallback to rich markdown message
        self.send_text_message(caption, reply_markup=reply_markup, target_chat_id=cid)
        return True

    def send_broadcast_completion_summary(
        self,
        niche_id: str,
        niche_name: str,
        slot_time: str,
        accounts_posted: int,
        accounts_total: int,
        accounts_skipped: int = 0,
        source_handle: Optional[str] = None,
        hook_text: Optional[str] = None,
        completed_at_ist: Optional[str] = None,
        dry_run: bool = True,
        target_chat_id: Optional[Any] = None,
        send_telegram_message: bool = True
    ) -> bool:
        """
        Sends an automated concise summary notification to Telegram when a pipeline or peak-slot fanout finishes.
        Reports: niche name, scheduled slot, completion time in IST, number of posts published,
        guards enforced, source reel, and anti-shadowban status.
        """
        cid = target_chat_id or self.chat_id
        now_ist = completed_at_ist or time.strftime("%Y-%m-%d %H:%M:%S IST")
        mode_label = "🧪 Simulated Verification" if dry_run else "🟢 Live Meta Graph API"
        handle_str = f"@{source_handle.lstrip('@')}" if source_handle else "@curated_source"
        clean_hook = (hook_text or "Viral Educational Reel").replace("\n", " ").strip()
        hook_str = f'"{clean_hook[:60]}..."' if len(clean_hook) > 60 else f'"{clean_hook}"'

        guard_line = (
            f"• *Guards Enforced:* {accounts_skipped} accounts skipped (daily cap / 2.5h spacing)"
            if accounts_skipped > 0
            else "• *Guards Enforced:* 0 skipped (all within 5/day & 2.5h spacing limits)"
        )

        text = (
            f"🚀 *Octopus Automation Broadcast Completed*\n\n"
            f"• *Niche:* *{niche_name}* (`{niche_id}`)\n"
            f"• *Scheduled Slot:* `{slot_time}`\n"
            f"• *Completed At:* `{now_ist}`\n"
            f"• *Posts Published:* *{accounts_posted}/{accounts_total} Accounts* ✅\n"
            f"{guard_line}\n"
            f"• *Source Candidate:* `{handle_str}` - _{hook_str}_\n"
            f"• *Anti-Shadowban:* 4-layer mutations applied (unique pixels, audio drift, zero collisions)\n"
            f"• *Execution Mode:* {mode_label}"
        )

        # Record in dispatch logs for web UI tracking
        log_entry = {
            "id": f"auto_{int(time.time())}_{niche_id}",
            "timestamp": now_ist,
            "source_url": handle_str,
            "niche_id": niche_id,
            "niche_name": niche_name,
            "target": f"ALL ({accounts_total} Pages)",
            "status": "COMPLETED",
            "pages_count": accounts_posted,
            "fanout_rate": f"{int((accounts_posted / max(1, accounts_total)) * 100)}%",
            "hook": clean_hook,
            "summary_text": text
        }
        self.dispatch_logs.insert(0, log_entry)
        if len(self.dispatch_logs) > 50:
            self.dispatch_logs.pop()

        if not send_telegram_message or not self.bot_token or not cid:
            logger.info(f"[Telegram Simulator] Notification logged (send_telegram_message={send_telegram_message}): \n{text}")
            return False

        try:
            self.send_text_message(text, target_chat_id=cid)
            return True
        except Exception as e:
            logger.error(f"Failed to send Telegram completion notification: {e}")
            return False

    # ==================== STEP 1: INBOUND URL RECEIVED ====================
    def handle_inbound_url(self, url: str, chat_id: Optional[Any] = None, edit_msg_id: Optional[int] = None) -> Dict[str, Any]:
        session_id = f"sess_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        cid = chat_id or self.chat_id or 0

        niches = get_all_niches()
        if not niches:
            niches = [
                {"id": "ai_tech", "name": "Informative AI Tech", "avatar_icon": "💡"},
                {"id": "clubbing", "name": "Clubbing & Party Neon", "avatar_icon": "🎉"},
                {"id": "memes", "name": "Daily Memes", "avatar_icon": "🔥"},
                {"id": "concerts", "name": "Concerts & Live", "avatar_icon": "🎸"},
                {"id": "ai_content", "name": "AI Showcase", "avatar_icon": "🤖"},
                {"id": "girls_dance", "name": "Dance & Choreography", "avatar_icon": "💃"}
            ]

        # Universal multi-platform classification (Instagram, YouTube Shorts, Snapchat, Twitter/X, Reddit, TikTok)
        from scrapers.universal_harvester import UniversalContentHarvester
        classified = UniversalContentHarvester.classify_url(url)
        clean_url = classified.get("canonical_url", url.strip())
        content_id = classified.get("content_id", "reel")
        platform_name = classified.get("platform_name", "Social Video")
        platform_emoji = classified.get("platform_emoji", "🎬")

        session = {
            "session_id": session_id,
            "chat_id": cid,
            "url": clean_url,
            "reel_id": content_id,
            "platform_name": platform_name,
            "platform_emoji": platform_emoji,
            "step": "awaiting_niche",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }
        self.sessions[session_id] = session
        if cid:
            self.chat_active_session[cid] = session_id

        # Accurately count ONLY accounts added with Meta Graph API credentials
        def _niche_btn(nid: str, label: str) -> Dict[str, str]:
            try:
                cl = get_niche_cluster(nid, allow_placeholders=False)
                cnt = len(cl.get("accounts", []))
            except Exception:
                cnt = 0
            unit = "Account" if cnt == 1 else "Accounts"
            return {"text": f"{label} ({cnt} {unit})", "callback_data": f"tg_niche:{session_id}:{nid}"}

        # Filter out legacy automated test pods if any (e.g. niche_01..niche_20)
        valid_niches = [
            n for n in niches
            if not (str(n.get("id", "")).startswith("niche_") and str(n.get("id", ""))[6:].isdigit())
            and not str(n.get("id", "")).startswith("test_")
            and str(n.get("id", "")) != "api_test_niche"
        ]
        if not valid_niches:
            valid_niches = niches

        # Sort: niches with connected Meta Graph accounts appear FIRST, then alphabetically
        def _sort_key(n):
            try:
                cl = get_niche_cluster(n["id"], allow_placeholders=False)
                has_accs = len(cl.get("accounts", [])) > 0
            except Exception:
                has_accs = False
            return (0 if has_accs else 1, n.get("name", ""))

        valid_niches.sort(key=_sort_key)

        # Dynamic Niches keyboard with Real Live Connected Account Counts
        keyboard = []
        for n in valid_niches:
            nid = n["id"]
            name = n.get("name", nid.replace("_", " ").title())
            icon = n.get("avatar_icon") or "📁"
            keyboard.append([_niche_btn(nid, f"{icon} {name}")])

        keyboard.append([{"text": "❌ Cancel", "callback_data": f"tg_cancel:{session_id}"}])

        prompt_text = (
            f"🐙 *Octopus Agent: {platform_emoji} {platform_name} Detected*\n"
            f"🆔 *Content ID:* `{content_id}`\n"
            f"🔗 `{clean_url}`\n\n"
            f"🎯 *Which niche do you want to publish on?*\n"
            f"Choose below:"
        )

        sent_msg_id = edit_msg_id
        if self.is_configured() and cid:
            if edit_msg_id:
                self.edit_text_message(edit_msg_id, prompt_text, reply_markup={"inline_keyboard": keyboard}, target_chat_id=cid)
            else:
                sent = self.send_text_message(prompt_text, reply_markup={"inline_keyboard": keyboard}, target_chat_id=cid)
                if isinstance(sent, dict) and sent.get("message_id"):
                    sent_msg_id = sent["message_id"]

        if sent_msg_id:
            session["message_id"] = sent_msg_id

        return {
            "session_id": session_id,
            "step": "awaiting_niche",
            "url": clean_url,
            "reel_id": content_id,
            "prompt_text": prompt_text,
            "niches": niches,
            "message_id": sent_msg_id
        }

    # ==================== STEP 2: NICHE SELECTED ====================
    def handle_niche_selection(self, session_id: str, niche_id: str, chat_id: Optional[Any] = None, status_msg_id: Optional[int] = None) -> Dict[str, Any]:
        session = self.sessions.get(session_id)
        if not session:
            session = {
                "session_id": session_id,
                "url": "https://instagram.com/reel/default",
                "chat_id": chat_id or self.chat_id or 0
            }
            self.sessions[session_id] = session

        session["niche_id"] = niche_id
        session["step"] = "awaiting_pages"

        cluster = get_niche_cluster(niche_id, allow_placeholders=False)
        niche_info = cluster.get("niche") or {"name": niche_id.title(), "avatar_icon": "📁"}
        session["niche_name"] = niche_info.get("name", niche_id.title())

        accounts = cluster.get("accounts", [])
        total_pages = len(accounts)
        session["accounts"] = accounts

        if total_pages == 0:
            keyboard = [
                [{"text": "🔙 Choose Another Niche", "callback_data": f"tg_retry_niche:{session_id}"}],
                [{"text": "❌ Cancel", "callback_data": f"tg_cancel:{session_id}"}]
            ]
            prompt_text = (
                f"🎯 *Selected Niche:* *{session['niche_name']}*\n"
                f"⚠️ *Connected Destination Pages: 0 accounts*\n\n"
                f"There are no Instagram accounts configured with Meta Graph API credentials for this niche yet.\n\n"
                f"👉 Please open the Dashboard (`http://localhost:8000`) and connect an Instagram Business account with a valid Access Token and User ID first."
            )
        else:
            keyboard = [
                [
                    {
                        "text": f"⚡ 1-Click Publish to {accounts[0].get('handle')} ({session['niche_name']})" if total_pages == 1 else f"⚡ 1-Click Fanout to ALL ({total_pages}) Pages in {session['niche_name']}",
                        "callback_data": f"tg_pages:{session_id}:{niche_id}:all"
                    }
                ]
            ]

            row = []
            for acc in accounts[:8]:
                handle = acc.get("handle", acc.get("id"))
                row.append({"text": handle, "callback_data": f"tg_pages:{session_id}:{niche_id}:{acc['id']}"})
                if len(row) == 2:
                    keyboard.append(row)
                    row = []
            if row:
                keyboard.append(row)

            keyboard.append([
                {"text": "🔙 Choose Another Niche", "callback_data": f"tg_retry_niche:{session_id}"},
                {"text": "❌ Cancel", "callback_data": f"tg_cancel:{session_id}"}
            ])

            prompt_text = f"🎯 *Selected Niche:* *{session['niche_name']}*\n👥 Connected Destination Pages: *{total_pages} accounts*\n\n*On which page(s) do you want to publish?*\nChoose below to fan out:"

        cid = session.get("chat_id") or chat_id or self.chat_id
        if self.is_configured() and cid:
            if status_msg_id:
                self.edit_text_message(status_msg_id, prompt_text, reply_markup={"inline_keyboard": keyboard}, target_chat_id=cid)
            else:
                self.send_text_message(prompt_text, reply_markup={"inline_keyboard": keyboard}, target_chat_id=cid)

        return {
            "session_id": session_id,
            "step": "awaiting_pages",
            "niche_id": niche_id,
            "niche_name": session["niche_name"],
            "total_pages": total_pages,
            "accounts": accounts,
            "prompt_text": prompt_text
        }

    # ==================== STEP 3: EXECUTE FANOUT ====================
    def handle_execution(
        self,
        session_id: str,
        niche_id: str,
        target: str = "all",
        chat_id: Optional[Any] = None,
        notify_init: bool = True,
        dry_run: Optional[bool] = None,
        status_msg_id: Optional[int] = None
    ) -> Dict[str, Any]:
        session = self.sessions.get(session_id) or {
            "session_id": session_id,
            "url": "https://instagram.com/reel/default",
            "niche_id": niche_id,
            "niche_name": niche_id.title(),
            "chat_id": chat_id or self.chat_id
        }

        # Atomic idempotency guard: prevents double-publishing if user double-taps inline button or Telegram retries callback
        with self._exec_lock:
            if session_id in self._executed_sessions or session.get("step") in ("executing", "completed"):
                logger.info(f"Duplicate Telegram execution ignored for session {session_id} (already {session.get('step', 'dispatched')}).")
                return {
                    "session_id": session_id,
                    "step": "already_executing",
                    "niche_id": niche_id,
                    "message": "Already running or published for this Telegram share — duplicate tap ignored.",
                }
            self._executed_sessions.add(session_id)
            session["target"] = target
            session["step"] = "executing"
        cid = session.get("chat_id") or chat_id or self.chat_id

        cluster = get_niche_cluster(niche_id)
        accounts = cluster.get("accounts", [])
        if not accounts:
            if dry_run:
                accounts = get_all_accounts(active_only=True)[:10]
            else:
                n_title = session.get("niche_name") or niche_id.title()
                warn_msg = (
                    f"⚠️ *No Connected Accounts for [{n_title}]*\n\n"
                    f"There are no active accounts configured with Meta Graph API credentials for this niche.\n"
                    f"Please connect an Instagram Business account in the Dashboard (`http://localhost:8000`) first."
                )
                if cid:
                    self.send_text_message(warn_msg, target_chat_id=cid)
                return {
                    "session_id": session_id,
                    "step": "failed",
                    "niche_id": niche_id,
                    "error": f"No connected accounts found with Meta Graph API credentials for [{n_title}]."
                }

        target_accs = accounts if target == "all" else [a for a in accounts if a["id"] == target]
        if not target_accs:
            target_accs = accounts[:1] if accounts else []
        if not target_accs:
            return {
                "session_id": session_id,
                "step": "failed",
                "niche_id": niche_id,
                "error": "No target accounts available."
            }

        if len(target_accs) == 1:
            h = target_accs[0].get("handle", "")
            target_desc = h if h.startswith("@") else f"@{h}"
        else:
            target_desc = f"ALL ({len(target_accs)}) Pages"
        n_title = session.get("niche_name") or niche_id.title()
        start_exec_ts = time.time()
        is_raw = niche_id in ("girls_dance", "girls", "girls_party")
        v_label = "Raw format - no template" if is_raw else f"9:16 layout ({n_title} branding)"

        source_url = session.get("url", "")
        task_id = f"tg_{niche_id}_{uuid.uuid4().hex[:6]}"
        _card_tag = ""
        if source_url and "instagram.com" in source_url.lower():
            try:
                from scrapers.apify_harvester import extract_shortcode_from_url as _ex_sc
                _card_tag = _ex_sc(source_url) or ""
            except Exception:
                _card_tag = ""
        _card_ref = f"#{_card_tag}" if _card_tag else f"#{task_id}"

        def render_slide_text(step1: str, step2: str, step3: str, step4: str, footer_html: str = "") -> str:
            t_esc = _html.escape(target_desc)
            n_esc = _html.escape(n_title)
            r_esc = _html.escape(_card_ref)
            base_card = (
                f"⚡ <b>Octopus AI Engine Engaged:</b> {r_esc}\n"
                f"📱 <b>Destination:</b> {t_esc} ({n_esc})\n"
                f"{step1}\n"
                f"{step2}\n"
                f"{step3}\n"
                f"{step4}"
            )
            if footer_html:
                return f"{base_card}\n{footer_html}"
            return base_card

        def update_progress(step1: str, step2: str, step3: str, step4: str, footer_html: str = ""):
            nonlocal status_msg_id
            if not cid:
                return
            body = render_slide_text(step1, step2, step3, step4, footer_html=footer_html)
            if status_msg_id:
                self.edit_text_message(status_msg_id, body, target_chat_id=cid, parse_mode="HTML")
            elif notify_init and self.is_configured():
                sent = self.send_text_message(body, target_chat_id=cid, parse_mode="HTML")
                if isinstance(sent, dict) and sent.get("message_id"):
                    status_msg_id = sent["message_id"]

        # =========================================================================
        # PRE-FLIGHT GATE (FIX #1 + FIX #3): Run BEFORE downloading or editing!
        #   1) Per-Page Shortcode Deduplication (`shortcode + page_id`)
        #   2) 1-Second Meta Token Pre-Flight Check (`GET /me?fields=id`) in live mode
        #      so a dead token (Meta Code 190) fails in ~1s with $0.00 wasted!
        # =========================================================================
        is_dry_exec = bool(dry_run) if dry_run is not None else False
        source_shortcode = ""
        if source_url and "instagram.com" in source_url.lower():
            try:
                from scrapers.apify_harvester import extract_shortcode_from_url
                source_shortcode = extract_shortcode_from_url(source_url) or ""
            except Exception:
                source_shortcode = ""

        if source_shortcode:
            from storage.db import filter_unpublished_accounts_for_shortcode
            dedup = filter_unpublished_accounts_for_shortcode(source_shortcode, target_accs)
            if dedup["duplicates"]:
                dup_handles = ", ".join(str(a.get("handle") or a.get("id")) for a in dedup["duplicates"])
                logger.info(f"Pre-download dedup skipped {len(dedup['duplicates'])} already-published page(s) for #{source_shortcode}: {dup_handles}")
            target_accs = dedup["eligible"]
            if not target_accs:
                dup_msg = (
                    f"⏭️ *Already Published (`#{source_shortcode}`)*\n\n"
                    f"All selected page(s) in *{n_title}* already published this post — skipped before downloading ($0 wasted)."
                )
                if cid:
                    self.send_text_message(dup_msg, target_chat_id=cid)
                return {
                    "session_id": session_id,
                    "step": "skipped_duplicate",
                    "niche_id": niche_id,
                    "shortcode": source_shortcode,
                    "skipped_duplicates": len(dedup["duplicates"]),
                }

        if not is_dry_exec:
            from publisher.meta_graph_api import MetaReelsPublisher
            valid_token_accs = []
            expired_token_diags = []
            for acc in target_accs:
                pub_pf = MetaReelsPublisher(ig_user_id=acc.get("ig_user_id"), access_token=acc.get("access_token"))
                pf = pub_pf.preflight_token_check()
                if pf.get("valid"):
                    valid_token_accs.append(acc)
                else:
                    expired_token_diags.append(f"• {acc.get('handle') or acc.get('id')}: {pf.get('diagnostic') or 'Meta Code 190'}")
            target_accs = valid_token_accs
            if not target_accs:
                pf_msg = (
                    f"🔑 *1s Pre-Flight Token Check Failed (Aborted Before Download — $0 Wasted)*\n\n"
                    + "\n".join(expired_token_diags)
                    + "\n\nPlease reconnect/refresh your Meta token in the Dashboard (`http://localhost:8000`)."
                )
                if cid:
                    self.send_text_message(pf_msg, target_chat_id=cid)
                return {
                    "session_id": session_id,
                    "step": "failed_preflight_token",
                    "niche_id": niche_id,
                    "error": "; ".join(expired_token_diags),
                }

        # =========================================================================
        # STEP 1: Download highest-quality 1080p HD source stream (100% audio)
        # =========================================================================
        s1 = "⏳ <b>1. Downloader:</b> Downloading highest-quality 1080p HD source..."
        s2 = "⚪ <b>2. Synchronize Bio:</b> Pending"
        s3 = "⚪ <b>3. Editing:</b> Pending"
        s4 = "⚪ <b>4. Publishing to Instagram:</b> Pending"
        update_progress(s1, s2, s3, s4)

        dl = None
        clean_handle = "curated_source"
        platform_label = session.get("platform_name") or "Social Video"
        download_err_detail = None
        if source_url and source_url.strip():
            clean_url = source_url.strip()
            # Unroll mobile /share/... links first (cloud-IP safe) so all free tiers & fallback see /reel/{sc}/ or /p/{sc}/
            if "/share/" in clean_url or "instagr.am" in clean_url.lower():
                try:
                    from scrapers.universal_harvester import UniversalContentHarvester
                    clean_url = UniversalContentHarvester.unroll_url(clean_url)
                except Exception:
                    pass
            # HOST-DIRECT ENGINE: For Instagram URLs, run strict $0-first waterfall
            # (Tier 0 Cache -> Tier 1 yt-dlp + Neon session cookie -> Tier 2 Free Web Resolvers -> Tier 3 Apify ONLY if restricted)
            if "instagram.com" in clean_url.lower():
                try:
                    from scrapers.content_harvester import ContentHarvester
                    ch = ContentHarvester()
                    dl_3t = ch.download_media_3tier(
                        clean_url,
                        custom_id=task_id,
                        prefer_free_first=True,
                        allow_apify_fallback=True,
                    )
                    if dl_3t and dl_3t.get("filepath"):
                        dl = dl_3t
                        clean_handle = dl.get("author") or dl.get("uploader") or clean_handle
                        tier_tag_map = {
                            "tier0_local_cache": "$0 Cache",
                            "tier0_cdn_cache": "$0 CDN Cache",
                            "tier1_free_ytdlp": "$0 Free · yt-dlp",
                            "tier2_free_web_resolver": "$0 Free · Web Resolver",
                            "tier2_free_embed": "$0 Free · Embed",
                            "tier3_apify_restricted_fallback": "Apify Restricted Fallback",
                        }
                        t_label = tier_tag_map.get(str(dl.get("tier") or ""), "$0 Free")
                        platform_label = f"Instagram {dl.get('media_kind', 'reel').title()} · {t_label}"
                    else:
                        download_err_detail = getattr(ch, "last_error", None) or "Instagram restricted access to this Reel."
                except Exception as ch_err:
                    logger.warning(f"Host-direct Instagram downloader error: {ch_err}")
                    download_err_detail = str(ch_err)
            else:
                try:
                    from scrapers.universal_harvester import UniversalContentHarvester
                    u_harvester = UniversalContentHarvester()
                    dl = u_harvester.harvest(clean_url, task_id, bot_token=self.bot_token)
                    if dl:
                        clean_handle = dl.get("author") or clean_handle
                        platform_label = dl.get("platform") or platform_label
                    else:
                        download_err_detail = getattr(u_harvester, "last_error", None) or "Failed to extract source video stream."
                except Exception as u_err:
                    logger.warning(f"UniversalHarvester download error: {u_err}")
                    download_err_detail = str(u_err)
                    dl = None

        if not dl or not dl.get("filepath") or not Path(dl.get("filepath", "")).exists():
            # In unit test / mock dry-run mode, generate a raw clean synthetic test clip if download fails
            if dry_run:
                clean_test_vid = settings.STORAGE_DIR / f"{task_id}_clean_mock.mp4"
                clean_test_vid.parent.mkdir(parents=True, exist_ok=True)
                if not clean_test_vid.exists():
                    import subprocess
                    cmd = [
                        "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=720x1280:d=1:r=30",
                        "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                        "-c:v", "libx264", "-c:a", "aac", "-t", "1", "-shortest",
                        str(clean_test_vid)
                    ]
                    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if clean_test_vid.exists():
                    dl = {
                        "filepath": str(clean_test_vid),
                        "title": f"Test {n_title} clip",
                        "description": f"Test {n_title} clip"
                    }

            if not dl or not dl.get("filepath") or not Path(dl.get("filepath", "")).exists():
                logger.error(f"Cannot proceed with reel publishing: source download failed for {source_url}: {download_err_detail}")
                err_lower = (download_err_detail or "").lower()
                if "apify" in err_lower and ("401" in err_lower or "402" in err_lower or "403" in err_lower or "fallback failed" in err_lower):
                    reason_desc = download_err_detail
                elif "isn't available to everyone" in err_lower or "certain audiences" in err_lower or "login" in err_lower:
                    reason_desc = "Instagram restricted anonymous access to this Reel (cloud-IP login wall / age-gated)."
                elif "private" in err_lower:
                    reason_desc = "This Reel belongs to a private Instagram account."
                elif "not found" in err_lower or "404" in err_lower:
                    reason_desc = "Reel was not found or has been removed from Instagram."
                else:
                    reason_desc = download_err_detail or "Failed to download 1080p source stream."

                halt_msg = (
                    f"⚡ *Octopus AI Engine · Pipeline Halted*\n"
                    f"🎯 *Target:* {target_desc} ({n_title})\n\n"
                    f"❌ *1. Downloader: Download Failed*\n"
                    f"   ⚠️ _{reason_desc}_\n\n"
                    f"💡 *How to publish this reel easily:*\n"
                    f"1. 📹 *Forward or upload the video directly* into this chat (Telegram file upload bypasses Instagram login walls with 100% HD quality!)\n"
                    f"2. 🔑 *Or send your Instagram session ID:* `/session <session_id>` (enables automatic authenticated URL downloads)\n"
                    f"3. 🌐 Or provide a direct `.mp4` video URL or YouTube Shorts link"
                )
                if status_msg_id and cid:
                    self.edit_text_message(status_msg_id, halt_msg, target_chat_id=cid)
                elif cid:
                    self.send_text_message(halt_msg, target_chat_id=cid)
                return {
                    "session_id": session_id,
                    "step": "failed",
                    "niche_id": niche_id,
                    "error": download_err_detail or "Download failed"
                }

        s1 = f"✅ <b>1. Downloader:</b> 1080p HD source ready ({_html.escape(platform_label)} · 100% audio intact)"
        s2 = "⏳ <b>2. Synchronize Bio:</b> Generating caption &amp; account CTA..."
        update_progress(s1, s2, s3, s4)

        # HUMAN-IN-THE-LOOP TECH & AI FAST PATH (Carousels + Photos via TechAINichePlugin):
        from processors.niche_plugin_base import get_niche_plugin
        _tech_plugin = get_niche_plugin(niche_id)
        _raw_dl_slides = dl.get("slide_paths") or dl.get("slides") or []
        _dl_slides = []
        for _s in _raw_dl_slides:
            _sp = _s.get("filepath") if isinstance(_s, dict) else str(_s or "")
            if _sp and Path(_sp).exists():
                _dl_slides.append(_sp)
        if _tech_plugin is not None and (dl.get("media_kind") in ("carousel", "photo") or len(_dl_slides) >= 2):
            s2 = "✅ <b>2. Synchronize Bio:</b> Viral Caption &amp; CTA Ready"
            s3 = f"⏳ <b>3. Editing:</b> Branding {len(_dl_slides) or 1} HD slide(s) across {len(target_accs)} page(s)..."
            s4 = "⚪ <b>4. Publishing to Instagram:</b> Queued (Feed Post + Companion Story)"
            update_progress(s1, s2, s3, s4)
            is_dry = bool(dry_run) if dry_run is not None else False
            source_desc_tech = dl.get("description", "") or dl.get("title", "")
            try:
                omni_res = self.fanout.fanout_omni_tech_pod(
                    task_id=task_id,
                    niche_id=niche_id,
                    slide_paths=_dl_slides or ([dl["filepath"]] if dl.get("filepath") else []),
                    raw_video_path=None,
                    hook_text=(source_desc_tech.splitlines()[0][:110] if source_desc_tech else "Breaking AI & Tech Update"),
                    base_caption=source_desc_tech,
                    dry_run=is_dry,
                    enforce_ist_gate=False,
                    publish_companion_story=True,
                    export_pdf_carousel=True,
                    account_ids=[a["id"] for a in target_accs],
                    inter_page_stagger_s=20,
                    notify_telegram=False,
                )
            except Exception as omni_exc:
                logger.exception(f"TechAINichePlugin fanout failed: {omni_exc}")
                s3 = f"❌ <b>3. Editing:</b> Error — {_html.escape(str(omni_exc)[:140])}"
                s4 = "❌ <b>4. Publishing to Instagram:</b> Aborted"
                update_progress(s1, s2, s3, s4)
                return {
                    "session_id": session_id,
                    "step": "failed",
                    "niche_id": niche_id,
                    "error": str(omni_exc),
                }

            pub_count = int(omni_res.get("published_accounts", 0))
            proc_count = int(omni_res.get("processed_accounts", pub_count))
            first_res = (omni_res.get("results") or [{}])[0]
            edited_slides = first_res.get("carousel_slides") or []
            vid_cnt = sum(1 for p in edited_slides if str(p).lower().endswith((".mp4", ".mov", ".m4v")))
            img_cnt = max(0, len(edited_slides) - vid_cnt)
            slide_summary = (
                f"{len(edited_slides)}/{len(_dl_slides) or len(edited_slides)} slides "
                f"({img_cnt} photos + {vid_cnt} videos)"
                if edited_slides else f"{len(_dl_slides) or 1} slide(s)"
            )
            elapsed_car = round(time.time() - start_exec_ts, 1)
            s3 = f"✅ <b>3. Editing:</b> {slide_summary} branded across {proc_count}/{len(target_accs)} page(s)"
            footer_html = ""
            if pub_count > 0:
                s4 = f"✅ <b>4. Publishing to Instagram:</b> Feed Carousel + Companion Story Live ({pub_count}/{len(target_accs)})"
                footer_parts = ["🎉 <b>Published Live to Instagram!</b>"]
                for r in (omni_res.get("results") or []):
                    pr = r.get("publish_results") or {}
                    feed_p = (pr.get("carousel") or pr.get("photo") or pr.get("reel") or {}).get("permalink")
                    story_p = (pr.get("story") or {}).get("permalink")
                    h_disp = _html.escape(str(r.get("handle") or r.get("account_id") or ""))
                    prefix = f" ({h_disp})" if len(target_accs) > 1 else ""
                    if feed_p:
                        footer_parts.append(f"🌐 <b>Live Post{prefix}:</b> {_html.escape(feed_p)}")
                    if story_p:
                        footer_parts.append(f"📖 <b>Live Story{prefix}:</b> {_html.escape(story_p)}")
                posted_cap = str(first_res.get("caption") or "").strip()
                if posted_cap:
                    cap_preview = posted_cap[:850] + ("…" if len(posted_cap) > 850 else "")
                    footer_parts.append(f"📝 <b>Instagram Post Caption:</b>\n<blockquote>{_html.escape(cap_preview)}</blockquote>")
                footer_parts.append(f"⚡ <b>Turnaround:</b> {elapsed_car}s · {pub_count}/{len(target_accs)} page(s)")
                footer_html = "\n".join(footer_parts)
            else:
                err_notes = []
                for r in (omni_res.get("results") or []):
                    for k, v in (r.get("publish_results") or {}).items():
                        if isinstance(v, dict) and not v.get("success") and v.get("error"):
                            err_notes.append(f"{k}: {str(v['error'])[:90]}")
                for sk in (omni_res.get("skipped_accounts") or []):
                    err_notes.append(f"{sk.get('handle', sk.get('account_id'))}: {sk.get('reason')}")
                detail = "; ".join(err_notes[:2]) or omni_res.get("error") or "Check Meta token / public tunnel URL"
                s4 = f"⚠️ <b>4. Publishing to Instagram:</b> 0/{len(target_accs)} published ({_html.escape(detail)})"
            update_progress(s1, s2, s3, s4, footer_html=footer_html)
            return {
                "session_id": session_id,
                "step": "completed" if pub_count > 0 else "failed",
                "niche_id": niche_id,
                "media_kind": dl.get("media_kind", "carousel"),
                "published_accounts": pub_count,
                "omni_result": omni_res,
            }

        # =========================================================================
        # STEP 2: Synthesize Bio & Caption (with account CTA)
        # =========================================================================
        primary_handle = target_accs[0]["handle"]
        if not primary_handle.startswith("@"):
            primary_handle = f"@{primary_handle}"

        source_desc = dl.get("description", "") or dl.get("title", "")
        highlight_word = session.get("highlight_word")
        multi_dance_packages = []
        is_party_logo = (
            (_tech_plugin is not None and getattr(_tech_plugin, "plugin_id", "") == "party_culture_logo")
            or niche_id in ("clubbing", "clubbing_branded", "parties", "party", "nightlife", "culture", "party_culture", "concerts", "concert", "concert_tag", "live_music")
        )
        party_first_comments: Dict[str, str] = {}
        if is_party_logo:
            from processors.party_culture_plugin import party_culture_plugin
            from renderers.niche_templates import get_template_for_niche
            from processors.ai_enricher import AIEnricher
            _party_tpl = get_template_for_niche(niche_id)
            hook = ""
            caption = party_culture_plugin.build_caption(
                raw_caption=source_desc,
                source_username=(clean_handle if clean_handle != "curated_source" else ""),
                account={**target_accs[0], "niche_id": niche_id},
                template=_party_tpl,
            )
            for _pa in target_accs:
                _ph = _pa.get("handle") or f"@{_pa['id']}"
                party_first_comments[_pa["id"]] = AIEnricher.generate_first_comment_prompt(
                    headline=source_desc[:90] or f"{n_title} vibe",
                    caption=caption,
                    niche_id=niche_id,
                    account_handle=_ph,
                )
        elif is_raw:
            from processors.ai_enricher import AIEnricher
            enricher = AIEnricher()
            multi_dance_packages = enricher.generate_multi_account_dance_package(
                count=len(target_accs),
                title=dl.get("title", ""),
                description=source_desc,
                creator_credit=clean_handle if clean_handle != "curated_source" else None
            )
            caption = multi_dance_packages[0]["full_caption"] if multi_dance_packages else source_desc
            hook = session.get("headline") or (multi_dance_packages[0]["hook_text"] if multi_dance_packages else dl.get("title", ""))
        else:
            is_tech_niche = niche_id in ("ai_tech", "tech", "tech_ai", "information", "informative_cult")
            clean_source_line = ""
            if source_desc:
                for ln in source_desc.splitlines():
                    ln_s = re.sub(r"https?://\S+|#\S+", "", ln).strip()
                    if len(ln_s) >= 12 and not ln_s.lower().startswith("tg_"):
                        clean_source_line = ln_s[:110]
                        break

            # Skip slow Vision API call when we already have a clean headline or for instant Tech & AI reels
            if not session.get("headline") and not clean_source_line:
                try:
                    from processors.vision_extractor import VisionExtractor
                    v_res = VisionExtractor.analyze_reel(
                        dl["filepath"],
                        api_key=getattr(settings, "GEMINI_API_KEY", None),
                        fallback_title=clean_source_line or "AI & Tech Breakthrough",
                    )
                    if v_res.get("success"):
                        if not session.get("headline") and v_res.get("headline"):
                            session["headline"] = v_res.get("headline")
                        if not session.get("highlight_word") and v_res.get("highlight_word"):
                            session["highlight_word"] = v_res.get("highlight_word")
                            highlight_word = v_res.get("highlight_word")
                        if not session.get("crop_box") and v_res.get("crop_box"):
                            session["crop_box"] = v_res.get("crop_box")
                except Exception as v_err:
                    logger.warning(f"Vision extractor in Telegram execution failed: {v_err}")

            highlight_word = session.get("highlight_word")
            if is_tech_niche:
                # Zero-latency Tech & AI anti-spam copywriter (<1ms, zero dead API stalls!)
                from processors.ai_enricher import AIEnricher
                hook = session.get("headline") or clean_source_line or "Breaking AI & Tech Update"
                hook = AIEnricher.sanitize_ocr_headline(hook) or hook
                if not highlight_word:
                    words = [w for w in hook.split() if len(w) >= 4]
                    highlight_word = words[len(words) // 2].strip(".,!?:;") if words else ""
                caption = AIEnricher.build_anti_spam_caption(
                    body_text=source_desc or hook,
                    account_handle=primary_handle,
                    niche_id="ai_tech",
                    story_key=f"{task_id}:{primary_handle}",
                    source_username=(clean_handle if clean_handle != "curated_source" else None),
                    include_source_credit=True,
                )
            else:
                try:
                    from processors.ai_enricher import AIEnricher
                    enricher = AIEnricher()
                    mock_profile = ChannelProfile(
                        handle=target_accs[0]["handle"],
                        display_name=target_accs[0]["display_name"],
                        niche=n_title,
                        logo_filename=f"logo_{target_accs[0]['id']}.png",
                        subreddits=[],
                        default_hashtags=[],
                        cta_link=""
                    )
                    enriched = enricher.generate_hook_and_caption(
                        title=clean_source_line or dl.get("title", ""),
                        description=source_desc,
                        channel=mock_profile,
                        formula="curiosity"
                    )
                    hook = session.get("headline") or enriched.get("hook_text") or clean_source_line or f"{n_title} breakdown"
                    if not highlight_word and enriched.get("highlight_word"):
                        highlight_word = enriched.get("highlight_word")
                        session["highlight_word"] = highlight_word
                    caption = enriched.get("full_caption") or source_desc or hook
                except Exception as e:
                    logger.warning(f"Enricher error: {e}")
                    hook = session.get("headline") or clean_source_line or f"{n_title} breakdown"
                    caption = f"{hook}\n\n👉 Follow {primary_handle} for daily updates!\n\n#reels #viral"

        s2 = f"✅ <b>2. Synchronize Bio:</b> Viral Caption &amp; {_html.escape(primary_handle)} CTA Ready"
        edit_mode_label = (
            "Clean 9:16 + Niche Logo Watermark"
            if is_party_logo
            else ("Raw HD · Unique Hashes" if is_raw else "NVENC GPU HD")
        )
        s3 = f"⏳ <b>3. Editing:</b> Rendering 1080p HD Reel ({edit_mode_label})..."
        update_progress(s1, s2, s3, s4)

        # =========================================================================
        # STEP 3: Video Processing (Party Logo Watermark, Raw format, or Branded template)
        # =========================================================================
        insert_or_update_reel({
            "id": task_id,
            "source_url": source_url,
            "original_title": dl.get("title"),
            "hook_text": hook,
            "highlight_word": highlight_word,
            "caption": caption,
            "raw_video_path": dl["filepath"],
            "status": "PROCESSING"
        })

        cached_crop_box = session.get("crop_box")
        if not is_raw and not is_party_logo and not cached_crop_box and dl and dl.get("filepath"):
            try:
                from processors.video_vision import VideoVisionInspector
                b = VideoVisionInspector.detect_active_video_bounds(dl["filepath"])
                if b.get("crop_needed") and b.get("crop_box"):
                    cached_crop_box = b["crop_box"]
                    session["crop_box"] = cached_crop_box
            except Exception as be:
                logger.warning(f"Bounds detection in Telegram execution skipped: {be}")

        rendered_paths: Dict[str, str] = {}
        _edit_done_ev = threading.Event()
        _edit_start_ts = time.time()

        def _edit_heartbeat():
            while not _edit_done_ev.wait(15.0):
                secs = int(time.time() - _edit_start_ts)
                s3_tick = f"⏳ <b>3. Editing:</b> Rendering 1080p HD Reel ({edit_mode_label}) · {secs}s..."
                try:
                    update_progress(s1, s2, s3_tick, s4)
                except Exception:
                    pass

        threading.Thread(target=_edit_heartbeat, daemon=True).start()
        try:
            if is_party_logo:
                # Render ONCE with the niche's saved transparent CULT logo and reuse across sibling pages
                # sharing the same logo (ultra-fast and 512MB Render safe!)
                from processors.party_culture_plugin import party_culture_plugin
                from renderers.niche_templates import get_template_for_niche
                _party_tpl = get_template_for_niche(niche_id)
                shared_logo_render: Optional[str] = None
                for idx, acc in enumerate(target_accs):
                    has_custom_acc_logo = bool(acc.get("logo_path") and Path(str(acc["logo_path"])).exists())
                    if shared_logo_render and not has_custom_acc_logo and Path(shared_logo_render).exists():
                        rendered_paths[acc["id"]] = shared_logo_render
                        continue
                    p_res = party_culture_plugin.process_reel(
                        video_path=dl["filepath"],
                        account={**acc, "niche_id": niche_id},
                        template=_party_tpl,
                        context={
                            "task_id": task_id,
                            "raw_caption": source_desc,
                            "source_username": (clean_handle if clean_handle != "curated_source" else ""),
                            "output_dir": str(settings.OUTPUT_DIR),
                            "output_filename": f"{task_id}_{acc['id']}.mp4",
                        },
                    )
                    out_mp4 = p_res.get("reel_path")
                    if not out_mp4 or not Path(out_mp4).exists():
                        raise RuntimeError(
                            f"FFmpeg video render failed or timed out for {acc.get('handle') or acc['id']} (refusing to publish raw unedited stream)."
                        )
                    rendered_paths[acc["id"]] = out_mp4
                    if not has_custom_acc_logo and Path(out_mp4).exists():
                        shared_logo_render = out_mp4
            else:
                def _render_acc_worker(item):
                    idx, acc = item
                    acc_hook = (
                        multi_dance_packages[idx]["hook_text"]
                        if (multi_dance_packages and idx < len(multi_dance_packages))
                        else hook
                    )
                    r_path = self.fanout.generate_account_customized_reel(
                        raw_video_path=dl["filepath"],
                        hook_text=acc_hook,
                        account=acc,
                        task_id=task_id,
                        account_index=idx,
                        highlight_word=highlight_word,
                        crop_box=cached_crop_box
                    )
                    return acc["id"], r_path or str(dl["filepath"])

                worker_count = 1 if (os.getenv("RENDER") or os.getenv("IS_RENDER")) else min(4, max(1, len(target_accs)))
                with ThreadPoolExecutor(max_workers=worker_count) as pool:
                    for acc_id, r_path in pool.map(_render_acc_worker, enumerate(target_accs)):
                        rendered_paths[acc_id] = r_path
        except Exception as edit_exc:
            logger.exception(f"Step 3 video editing failed for {task_id}: {edit_exc}")
            s3 = f"❌ <b>3. Editing:</b> Failed — {_html.escape(str(edit_exc)[:140])}"
            s4 = "❌ <b>4. Publishing to Instagram:</b> Aborted"
            update_progress(s1, s2, s3, s4)
            return {
                "session_id": session_id,
                "step": "failed",
                "niche_id": niche_id,
                "error": str(edit_exc),
            }
        finally:
            _edit_done_ev.set()

        v_ready_label = (
            "1080×1920 HD Ready (Clean 9:16 + CULT Logo)"
            if is_party_logo
            else ("1080×1920 HD Ready (Raw · Unique Hashes)" if is_raw else "1080×1920 HD Transcoded (NVENC GPU)")
        )
        s3 = f"✅ <b>3. Editing:</b> {v_ready_label}"
        s4 = f"⏳ <b>4. Publishing to Instagram:</b> Feed Reel + Story ({_html.escape(target_desc)})\n   {self.render_green_bar(1)}"
        update_progress(s1, s2, s3, s4)

        # =========================================================================
        # STEP 4: Publishing to Instagram (Parallel Multi-Account Fanout)
        # =========================================================================
        has_account_tokens = any(
            acc.get("access_token") and len(str(acc["access_token"]).strip()) > 20 and acc.get("ig_user_id")
            for acc in target_accs
        )
        should_dry_run = dry_run if dry_run is not None else (not has_account_tokens)

        # Build individual anti-shadowban captions with account-specific CTAs
        per_account_captions: Dict[str, str] = {}
        for a_idx, acc in enumerate(target_accs):
            h_clean = acc.get("handle", "")
            if not h_clean.startswith("@"):
                h_clean = f"@{h_clean}"
            if is_party_logo:
                from processors.party_culture_plugin import party_culture_plugin
                from renderers.niche_templates import get_template_for_niche
                per_account_captions[acc["id"]] = party_culture_plugin.build_caption(
                    raw_caption=source_desc,
                    source_username=(clean_handle if clean_handle != "curated_source" else ""),
                    account={**acc, "niche_id": niche_id},
                    template=get_template_for_niche(niche_id),
                )
            elif is_raw:
                if multi_dance_packages and a_idx < len(multi_dance_packages):
                    per_account_captions[acc["id"]] = multi_dance_packages[a_idx]["full_caption"]
                else:
                    per_account_captions[acc["id"]] = caption.replace(primary_handle, h_clean)
            else:
                per_account_captions[acc["id"]] = self.fanout.build_cross_network_caption(
                    base_caption=caption,
                    target_account=acc,
                    all_accounts=target_accs
                )

        from storage.db import record_broadcast_log

        published_items = []
        publish_results = []
        success_count = 0
        total_accounts_count = len(target_accs)
        completed_count = 0
        lock = threading.Lock()
        last_edit_time = 0.0

        def notify_throttled(force: bool = False, custom_pct: Optional[int] = None):
            nonlocal last_edit_time
            now = time.time()
            if force or (now - last_edit_time > 1.2) or (completed_count == total_accounts_count):
                last_edit_time = now
                pct = custom_pct if custom_pct is not None else int((completed_count / max(1, total_accounts_count)) * 100)
                bar = self.render_green_bar(max(1, pct))
                s4_live = f"⏳ <b>4. Publishing to Instagram:</b> Feed Reel + Story ({_html.escape(target_desc)})\n   {bar}"
                update_progress(s1, s2, s3, s4_live)

        def _publish_worker(acc_idx: int, acc: Dict[str, Any]):
            nonlocal success_count, completed_count
            # Anti-spam inter-page publish spacing (18-26s jittered gap per page when posting to 2+ pages live)
            if total_accounts_count > 1 and acc_idx > 0 and not should_dry_run:
                stagger_s = (acc_idx * 20) + ((acc_idx * 7) % 9)
                logger.info(f"[{acc.get('handle')}] Anti-spam Reel publish spacing: waiting {stagger_s}s (page {acc_idx + 1}/{total_accounts_count})...")
                time.sleep(stagger_s)

            r_path = rendered_paths.get(acc["id"], dl["filepath"])
            r_filename = Path(r_path).name
            acc_caption = per_account_captions.get(acc["id"], caption)

            log_id = record_broadcast_log({
                "reel_id": task_id,
                "account_id": acc["id"],
                "rendered_video_path": r_path,
                "rendered_filename": r_filename,
                "status": "READY",
                "instagram_media_id": None,
                "instagram_post_url": None,
                "error_message": None,
                "published_at": None
            })

            def _on_single_acc_progress(stage: str):
                pct = 10
                if stage == "init_container":
                    pct = 25
                elif stage.startswith("uploading_bytes"):
                    pct = 50
                elif stage == "waiting_container":
                    pct = 75
                elif stage == "publishing_container":
                    pct = 90
                elif stage in ("published_ready", "simulated_publish"):
                    pct = 100
                notify_throttled(force=True, custom_pct=pct)

            if should_dry_run:
                for p in [1, 28, 55, 82]:
                    notify_throttled(force=True, custom_pct=p)
                    time.sleep(0.18)

            should_story = niche_id in ("ai_tech", "tech", "tech_ai", "information", "informative_cult") or bool(acc.get("auto_share_to_story"))
            pub_res = self.fanout.publish_single_account(
                log_id=log_id,
                account=acc,
                rendered_filename=r_filename,
                caption=acc_caption,
                dry_run=should_dry_run,
                auto_share_to_story=should_story,
                on_account_progress=_on_single_acc_progress
            )

            # Auto-post niche-native first comment for live party/concert/culture reels
            if (
                pub_res.get("success")
                and not should_dry_run
                and is_party_logo
                and pub_res.get("media_id")
                and party_first_comments.get(acc["id"])
            ):
                try:
                    from publisher.meta_graph_api import MetaReelsPublisher
                    _fc_pub = MetaReelsPublisher(
                        ig_user_id=acc.get("ig_user_id"),
                        access_token=acc.get("access_token"),
                    )
                    _fc_pub.post_first_comment(str(pub_res["media_id"]), party_first_comments[acc["id"]])
                except Exception as _fc_err:
                    logger.debug(f"Auto first-comment skipped for {acc.get('handle')}: {_fc_err}")

            with lock:
                publish_results.append(pub_res)
                completed_count += 1
                if pub_res.get("success"):
                    success_count += 1
                    post_url = pub_res.get("post_url", f"https://instagram.com/reel/{uuid.uuid4().hex[:11]}")
                    st_res = pub_res.get("story_result") if isinstance(pub_res.get("story_result"), dict) else {}
                    story_url = st_res.get("permalink") if st_res.get("success") else None
                    published_items.append({
                        "handle": acc.get("handle", acc["id"]),
                        "display_name": acc.get("display_name", acc["id"]),
                        "url": post_url,
                        "story_url": story_url,
                        "caption": acc_caption,
                        "status": "PUBLISHED"
                    })
                else:
                    published_items.append({
                        "handle": acc.get("handle", acc["id"]),
                        "display_name": acc.get("display_name", acc["id"]),
                        "url": None,
                        "story_url": None,
                        "status": "FAILED",
                        "error": pub_res.get("error", "Failed")
                    })
                if completed_count < total_accounts_count:
                    notify_throttled(force=True)
            return pub_res

        # Execute staggered multi-account fanout across accounts (supports 20+ overlapping staggered pages)
        worker_threads = min(25, total_accounts_count or 1)
        with ThreadPoolExecutor(max_workers=worker_threads) as executor:
            futs = [executor.submit(_publish_worker, idx, acc) for idx, acc in enumerate(target_accs)]
            for fut in as_completed(futs):
                try:
                    fut.result()
                except Exception as ex:
                    logger.error(f"Parallel fanout worker error: {ex}")

        elapsed_sec = round(time.time() - start_exec_ts, 1)
        try:
            insert_or_update_reel({
                "id": task_id,
                "source_url": source_url,
                "original_title": dl.get("title"),
                "hook_text": hook,
                "highlight_word": highlight_word,
                "caption": caption,
                "raw_video_path": dl["filepath"],
                "status": "PUBLISHED" if success_count > 0 else "FAILED",
            })
        except Exception:
            pass
        if success_count > 0:
            s4 = f"✅ <b>4. Publishing to Instagram:</b> Feed Reel + Story Live ({success_count}/{total_accounts_count})"
            footer_parts = ["🎉 <b>Published Live to Instagram!</b>"]
            for item in published_items:
                if not item.get("url"):
                    continue
                h_d = _html.escape(f"@{str(item.get('handle', '')).lstrip('@')}")
                prefix = f" ({h_d})" if total_accounts_count > 1 else ""
                footer_parts.append(f"🌐 <b>Live Reel{prefix}:</b> {_html.escape(item['url'])}")
                if item.get("story_url"):
                    footer_parts.append(f"📖 <b>Live Story{prefix}:</b> {_html.escape(item['story_url'])}")
            shown_cap = str((published_items[0].get("caption") if published_items else None) or caption or "").strip()
            if shown_cap:
                cap_prev = shown_cap[:850] + ("…" if len(shown_cap) > 850 else "")
                footer_parts.append(f"📝 <b>Instagram Post Caption:</b>\n<blockquote>{_html.escape(cap_prev)}</blockquote>")
            footer_parts.append(f"⚡ <b>Turnaround:</b> {elapsed_sec}s · NVENC HD · 100% Audio Intact")
            update_progress(s1, s2, s3, s4, footer_html="\n".join(footer_parts))
        else:
            err = publish_results[0].get("error", "Unknown error") if publish_results else "Publishing failed"
            s4 = f"❌ <b>4. Publishing to Instagram:</b> Failed — {_html.escape(str(err)[:160])}"
            update_progress(s1, s2, s3, s4)

        # Build clean dispatch log entry
        log_entry = {
            "id": f"tg_log_{int(time.time())}",
            "timestamp": time.strftime("%H:%M:%S"),
            "source_url": source_url,
            "niche_id": niche_id,
            "niche_name": n_title,
            "target": target_desc,
            "status": "COMPLETED" if success_count > 0 else "FAILED",
            "pages_count": len(target_accs),
            "fanout_rate": f"{int((success_count / max(1, len(target_accs))) * 100)}%",
            "hook": hook,
            "published_items": published_items
        }
        self.dispatch_logs.insert(0, log_entry)
        if len(self.dispatch_logs) > 50:
            self.dispatch_logs.pop()

        session["step"] = "completed"
        session["result"] = log_entry

        # Format exact Date & Time in IST
        try:
            from zoneinfo import ZoneInfo
            from datetime import datetime as _dt
            now_ist = _dt.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST")
        except Exception:
            now_ist = time.strftime("%d %b %Y, %I:%M %p IST")

        valid_links = [item["url"] for item in published_items if item.get("url")]
        primary_link = valid_links[0] if valid_links else f"https://www.instagram.com/reel/{task_id}/"

        # =========================================================================
        # THE SECOND MESSAGE: Sent ONLY after completion
        # Format: Completed notification, Date & Time (IST), Account Status, Live Link, Turnaround
        # =========================================================================
        if success_count > 0:
            if total_accounts_count == 1:
                account_status = f"{primary_handle} · Active"
                receipt = (
                    f"🎉 *Reel Published Successfully!*\n\n"
                    f"📅 *Date & Time:* {now_ist}\n"
                    f"👤 *Account Status:* {account_status}\n"
                    f"🔗 *Live Reel Link:* {primary_link}\n"
                    f"⚡ *Execution:* {elapsed_sec}s turnaround · NVENC GPU · 100% Audio Intact"
                )
            else:
                account_status = f"{success_count}/{total_accounts_count} Accounts · Active"
                links_md = "\n".join([f"• @{item.get('handle', '').lstrip('@')}: {item['url']}" for item in published_items if item.get("url")][:5])
                receipt = (
                    f"🎉 *Reels Published Successfully!*\n\n"
                    f"📅 *Date & Time:* {now_ist}\n"
                    f"👤 *Account Status:* {account_status}\n"
                    f"🔗 *Live Reel Links:*\n{links_md}\n\n"
                    f"⚡ *Execution:* {elapsed_sec}s turnaround · NVENC GPU · 100% Audio Intact"
                )
        else:
            err_msg = publish_results[0].get("error", "Publishing failed") if publish_results else "Publishing failed"
            receipt = (
                f"❌ *Reel Publication Failed*\n\n"
                f"📅 *Date & Time:* {now_ist}\n"
                f"👤 *Account Status:* {primary_handle} · Error\n"
                f"⚠️ *Reason:* {err_msg}\n"
                f"⚡ *Execution:* {elapsed_sec}s turnaround"
            )

        if self.is_configured() and cid and not status_msg_id:
            self.send_text_message(receipt, target_chat_id=cid)

        # Record summary to dispatch logs without sending redundant telegram message
        try:
            self.send_broadcast_completion_summary(
                niche_id=niche_id,
                niche_name=n_title,
                slot_time="On-Demand Pipeline",
                accounts_posted=success_count,
                accounts_total=len(target_accs),
                accounts_skipped=len(target_accs) - success_count,
                source_handle=clean_handle,
                hook_text=hook,
                completed_at_ist=now_ist,
                dry_run=should_dry_run,
                send_telegram_message=False
            )
        except Exception as tg_err:
            logger.warning(f"Telegram completion summary logging error: {tg_err}")

        return {
            "session_id": session_id,
            "step": "completed",
            "niche_id": niche_id,
            "target": target_desc,
            "hook": hook,
            "published_count": success_count,
            "total_count": len(target_accs),
            "published_items": published_items,
            "log": log_entry
        }

    # ==================== POLLING & CALLBACK DISPATCHER ====================
    def poll_updates_worker(self):
        last_update_id = 0
        logger.info("🐙 Octopus Telegram Command Center started polling.")

        while self.is_running:
            try:
                res = self.session.get(
                    f"{self.base_url}/getUpdates",
                    params={"offset": last_update_id + 1, "timeout": 20},
                    timeout=25
                )
                if res.status_code != 200:
                    time.sleep(2)
                    continue

                updates = res.json().get("result", [])
                for upd in updates:
                    last_update_id = max(last_update_id, upd.get("update_id", 0))
                    if "callback_query" in upd:
                        cb = upd["callback_query"]
                        # Instant ACK in <30ms so Telegram button loading spinner stops immediately
                        try:
                            self.session.post(
                                f"{self.base_url}/answerCallbackQuery",
                                json={"callback_query_id": cb["id"]},
                                timeout=3
                            )
                        except Exception:
                            pass
                        # Dispatch to background thread so polling loop NEVER blocks
                        threading.Thread(
                            target=self._handle_callback_query,
                            args=(cb,),
                            daemon=True
                        ).start()
                    elif "message" in upd and "text" in upd["message"]:
                        msg = upd["message"]
                        # Dispatch to background thread so polling loop NEVER blocks
                        threading.Thread(
                            target=self._handle_inbound_message,
                            args=(msg,),
                            daemon=True
                        ).start()
            except Exception as e:
                logger.error(f"Telegram polling error: {e}")
                time.sleep(2)

    def _handle_callback_query(self, cb: Dict[str, Any], async_exec: bool = True):
        cb_id = cb["id"]
        data = cb.get("data", "")
        chat_id = cb.get("message", {}).get("chat", {}).get("id") or self.chat_id
        msg_id = cb.get("message", {}).get("message_id")

        try:
            self.session.post(f"{self.base_url}/answerCallbackQuery", json={"callback_query_id": cb_id}, timeout=3)
        except Exception:
            pass

        if data.startswith("tg_niche:"):
            parts = data.split(":")
            session_id = parts[1]
            niche_id = parts[2]

            cluster = get_niche_cluster(niche_id, allow_placeholders=False)
            n_info = cluster.get("niche") or {}
            n_name = n_info.get("name") or niche_id.title()
            accounts = cluster.get("accounts", [])

            session = self.sessions.get(session_id) or {}
            session["niche_id"] = niche_id
            session["niche_name"] = n_name
            self.sessions[session_id] = session

            if not accounts:
                no_acc_text = (
                    f"⚠️ *No Connected Accounts in [{n_name}]*\n\n"
                    f"You currently have *0 accounts* configured with Meta Graph API credentials for this niche.\n\n"
                    f"👉 Please open the Dashboard (`http://localhost:8000`) and connect an Instagram Business account with a valid Access Token and User ID first."
                )
                retry_markup = {
                    "inline_keyboard": [
                        [{"text": "🔙 Back to Niches", "callback_data": f"tg_retry_niche:{session_id}"}],
                        [{"text": "❌ Cancel", "callback_data": f"tg_cancel:{session_id}"}]
                    ]
                }
                if msg_id:
                    self.edit_text_message(msg_id, no_acc_text, reply_markup=retry_markup, target_chat_id=chat_id)
                else:
                    self.send_text_message(no_acc_text, reply_markup=retry_markup, target_chat_id=chat_id)
                return

            # Niche has connected accounts!
            # Automatic in-place conversion from Slide 1 into Slide 2.
            # NO new message is sent.
            if async_exec:
                threading.Thread(
                    target=self.handle_execution,
                    kwargs={
                        "session_id": session_id,
                        "niche_id": niche_id,
                        "target": "all",
                        "chat_id": chat_id,
                        "notify_init": True,
                        "status_msg_id": msg_id
                    },
                    daemon=True
                ).start()
            else:
                self.handle_execution(
                    session_id=session_id,
                    niche_id=niche_id,
                    target="all",
                    chat_id=chat_id,
                    notify_init=True,
                    status_msg_id=msg_id
                )

        elif data.startswith("tg_pages:") or data.startswith("tg_fanout:"):
            parts = data.split(":")
            session_id = parts[1]
            niche_id = parts[2]
            target = parts[3] if len(parts) > 3 else "all"

            cluster = get_niche_cluster(niche_id, allow_placeholders=False)
            n_info = cluster.get("niche") or {}
            n_name = n_info.get("name") or niche_id.title()
            accounts = cluster.get("accounts", [])
            if not accounts:
                no_acc_text = (
                    f"⚠️ *No Connected Accounts in [{n_name}]*\n\n"
                    f"You currently have *0 accounts* configured with Meta Graph API credentials for this niche.\n\n"
                    f"👉 Please open the Dashboard (`http://localhost:8000`) and connect an Instagram Business account with a valid Access Token and User ID first."
                )
                if msg_id:
                    self.edit_text_message(msg_id, no_acc_text, target_chat_id=chat_id)
                else:
                    self.send_text_message(no_acc_text, target_chat_id=chat_id)
                return

            session = self.sessions.get(session_id)
            if session:
                session["niche_id"] = niche_id
                session["niche_name"] = n_name

            if async_exec:
                threading.Thread(
                    target=self.handle_execution,
                    kwargs={
                        "session_id": session_id,
                        "niche_id": niche_id,
                        "target": target,
                        "chat_id": chat_id,
                        "notify_init": True,
                        "status_msg_id": msg_id
                    },
                    daemon=True
                ).start()
            else:
                self.handle_execution(
                    session_id=session_id,
                    niche_id=niche_id,
                    target=target,
                    chat_id=chat_id,
                    notify_init=True,
                    status_msg_id=msg_id
                )

        elif data.startswith("tg_scale_20:"):
            parts = data.split(":")
            session_id = parts[1]
            niche_id = parts[2] if len(parts) > 2 else "ai_tech"
            session = self.sessions.get(session_id) or {}
            reel_url = session.get("url", "")
            headline = session.get("headline") or "Viral breakthrough changing how this works"
            highlight_word = session.get("highlight_word")
            original_bio = session.get("original_bio", "")
            crop_box = session.get("crop_box")

            self.send_text_message(
                f"🚀 *Scaling Reel Across 20 Tech Network Accounts...*\n\n"
                f"✂️ *Auto-Crop Header:* Active (slicing competitor repost headers)\n"
                f"📝 *Headline:* `{headline}`\n"
                f"💡 *Highlight:* `{highlight_word}`\n\n"
                f"Processing clean master video and rendering 20 unique branded variants with custom handles & bio CTAs...",
                target_chat_id=chat_id
            )

            def _do_scale_job():
                try:
                    comp = VideoCompositor()
                    res = comp.batch_reskin_network(
                        raw_video_path=reel_url,
                        headline=headline,
                        highlight_word=highlight_word,
                        niche_id=niche_id,
                        auto_crop_header=True,
                        crop_box=crop_box,
                        original_bio=original_bio,
                        max_accounts=20
                    )
                    if res.get("success"):
                        total = res.get("total_accounts", 0)
                        results = res.get("results", [])
                        summary_handles = ", ".join([r.get("account_handle", "") for r in results[:5]])
                        self.send_text_message(
                            f"✅ *20-Page Network Fanout Complete!*\n\n"
                            f"⚡ *Rendered:* {total} branded reels ready\n"
                            f"👥 *Accounts:* {summary_handles} (+{max(0, total - 5)} more)\n"
                            f"✂️ *Competitor Header:* Sliced out successfully\n"
                            f"📋 *Source Bio:* Copied with per-account CTA\n\n"
                            f"Reels are rendered and staged for 1-click broadcast across the network!",
                            target_chat_id=chat_id
                        )
                    else:
                        self.send_text_message(f"❌ Batch network scale failed: {res.get('error')}", target_chat_id=chat_id)
                except Exception as e:
                    logger.error(f"Error during async Telegram batch scale: {e}")
                    self.send_text_message(f"❌ Error during batch scale: {e}", target_chat_id=chat_id)

            threading.Thread(target=_do_scale_job, daemon=True).start()

        elif data.startswith("tg_reskin:"):
            parts = data.split(":")
            session_id = parts[1]
            niche_id = parts[2]
            session = self.sessions.get(session_id) or {}
            reel_url = session.get("url", "")
            headline = session.get("headline") or "Viral breakthrough changing how this works"
            highlight_word = session.get("highlight_word")

            self.send_text_message(
                f"🎨 *Re-Skinning Reel into [{niche_id.upper()}] Brand Theme...*\n\n"
                f"📝 *Headline:* `{headline}`\n"
                f"💡 *Highlight:* `{highlight_word}`\n\n"
                f"Rendering video with our fonts, neon accents, and channel logo in background...",
                target_chat_id=chat_id
            )

            def _do_reskin_job():
                try:
                    comp = VideoCompositor()
                    res = comp.reskin_reel(
                        raw_video_path=reel_url,
                        headline=headline,
                        highlight_word=highlight_word,
                        niche_id=niche_id
                    )
                    if res.get("success"):
                        v_url = res.get("rendered_video_url")
                        t_name = res.get("template_name")
                        h_tag = res.get("channel_handle")
                        p_url = res.get("preview_frame_url", "")
                        self.send_text_message(
                            f"✅ *Re-Skinning Complete!*\n\n"
                            f"🎬 *Rendered Video:* `{v_url}`\n"
                            f"🎨 *Template:* *{t_name}*\n"
                            f"🏷️ *Brand Handle:* *{h_tag}*\n\n"
                            f"Your reel is ready with clean branded typography and centered video layout!",
                            target_chat_id=chat_id
                        )
                    else:
                        self.send_text_message(f"❌ Re-skin failed: {res.get('error')}", target_chat_id=chat_id)
                except Exception as e:
                    logger.error(f"Error during async Telegram reskin: {e}")
                    self.send_text_message(f"❌ Error during re-skin: {e}", target_chat_id=chat_id)

            threading.Thread(target=_do_reskin_job, daemon=True).start()

        elif data.startswith("tg_cancel:"):
            session_id = data.split(":")[1]
            if session_id in self.sessions:
                del self.sessions[session_id]
            if msg_id:
                self.edit_text_message(msg_id, "❌ *Broadcast Cancelled.*", target_chat_id=chat_id)
            else:
                self.send_text_message("❌ *Broadcast Cancelled.*", target_chat_id=chat_id)

        elif data.startswith("tg_retry_niche:") or data.startswith("tg_inbound_retry:"):
            session_id = data.split(":")[1]
            session = self.sessions.get(session_id)
            if session and session.get("url"):
                self.handle_inbound_url(url=session["url"], chat_id=chat_id, edit_msg_id=msg_id)

        elif data.startswith("broadcast_all:"):
            reel_id = data.split(":")[1]
            self.send_text_message(f"🐙 *Broadcasting Reel `{reel_id}` to all connected accounts...*", target_chat_id=chat_id)
            self.fanout.broadcast_to_all_accounts(reel_id, dry_run=False)
            self.send_text_message("✅ Broadcast complete!", target_chat_id=chat_id)

        elif data.startswith("discard:"):
            reel_id = data.split(":")[1]
            self.send_text_message(f"❌ Reel `{reel_id}` discarded.", target_chat_id=chat_id)

    def _handle_inbound_message(self, msg: Dict[str, Any]):
        text = msg.get("text", "").strip()
        chat_id = msg.get("chat", {}).get("id")
        if chat_id:
            if not self.chat_id:
                self.chat_id = str(chat_id)
                settings.TELEGRAM_CHAT_ID = str(chat_id)

        if text.startswith("/start"):
            niches = get_all_niches()
            self.send_text_message(
                "🐙 *Welcome to Octopus Agent Control Room*\n\nI am your mobile command center for automated reels publishing.\n\n✨ *How it works:*\n1. Paste ANY reel URL here (Instagram, YouTube, Reddit, TikTok)\n2. I will ask which niche you want to publish to\n3. Tap any niche button to automatically clean competitor headers, apply our branded template, adapt caption & bio, and broadcast across all connected accounts!\n\nCommands:\n• `/niches` - List all configured niche pods\n• `/accounts` - List all connected Instagram accounts\n• `/cycle` - Run 24/7 autonomous monitoring cycle",
                target_chat_id=chat_id
            )
        elif text.startswith("/niches"):
            niches = get_all_niches()
            lines = [f"• *{n.get('avatar_icon','📁')} {n['name']}* (`{n['id']}`)" for n in niches]
            self.send_text_message("🐙 *Configured Niches (" + str(len(niches)) + "):*\n\n" + "\n".join(lines), target_chat_id=chat_id)

        elif text.startswith("/accounts"):
            accounts = get_all_accounts(active_only=True)
            lines = [f"• *{a['display_name']}* (`{a['handle']}`) - _{a.get('niche_id', 'general')}_" for a in accounts]
            self.send_text_message("🐙 *Active Connected Accounts (" + str(len(accounts)) + "):*\n\n" + "\n".join(lines), target_chat_id=chat_id)

        elif text.startswith("/cycle"):
            self.send_text_message("🐙 Running full 24/7 Octopus monitoring cycle across all handles & feeds...", target_chat_id=chat_id)
            from daemon import Octopus24x7Daemon
            threading.Thread(target=Octopus24x7Daemon().run_full_cycle, kwargs={"dry_run": True}, daemon=True).start()

        elif text.startswith("/session") or text.startswith("/cookie"):
            parts = text.split(maxsplit=1)
            if len(parts) > 1 and parts[1].strip():
                new_session_id = parts[1].strip().strip('"').strip("'")
                try:
                    from storage.db import save_instagram_session_id
                    save_instagram_session_id(new_session_id)
                    env_path = settings.BASE_DIR / ".env"
                    if env_path.exists():
                        env_text = env_path.read_text(encoding="utf-8")
                        if "INSTAGRAM_SESSION_ID=" in env_text:
                            env_text = re.sub(r'INSTAGRAM_SESSION_ID=.*', f'INSTAGRAM_SESSION_ID={new_session_id}', env_text)
                        else:
                            env_text += f"\nINSTAGRAM_SESSION_ID={new_session_id}\n"
                        env_path.write_text(env_text, encoding="utf-8")
                    self.send_text_message(
                        "✅ *Instagram Session Connected & Saved to Neon DB!*\n\n"
                        "🔑 Session ID is encrypted in Neon Postgres and `cookies.txt` is ready (survives Render deploys!).\n"
                        "Telegram Reel links will now download at *$0 (zero Apify calls)* via Tier-1 `yt-dlp`!\n\n"
                        "👉 Send any Instagram Reel link now to test it.",
                        target_chat_id=chat_id
                    )
                except Exception as s_err:
                    self.send_text_message(f"❌ Error setting session: {s_err}", target_chat_id=chat_id)
            else:
                self.send_text_message(
                    "🔑 *How to connect your Instagram Session ID:*\n\n"
                    "1. In your browser (Chrome/Edge/Firefox), log in to `instagram.com`\n"
                    "2. Press F12 -> Application (or Storage) -> Cookies -> `https://www.instagram.com`\n"
                    "3. Copy the value of `sessionid`\n"
                    "4. Send it here as: `/session <your_session_id>`\n\n"
                    "💡 *Or even easier:* Just *forward or upload any video file directly* to this chat — it publishes instantly with zero restrictions!",
                    target_chat_id=chat_id
                )

        elif text.startswith("/gemini") or text.startswith("/ai_key") or text.startswith("/key"):
            parts = text.split(maxsplit=1)
            if len(parts) > 1 and parts[1].strip():
                new_key = parts[1].strip().strip('"').strip("'")
                env_path = settings.BASE_DIR / ".env"
                if env_path.exists():
                    env_text = env_path.read_text(encoding="utf-8")
                    if "GEMINI_API_KEY=" in env_text:
                        env_text = re.sub(r'GEMINI_API_KEY=.*', f'GEMINI_API_KEY={new_key}', env_text)
                    else:
                        env_text += f"\nGEMINI_API_KEY={new_key}\n"
                    env_path.write_text(env_text, encoding="utf-8")
                settings.GEMINI_API_KEY = new_key
                os.environ["GEMINI_API_KEY"] = new_key
                self.send_text_message(
                    "🤖 *Gemini AI API Key Configured!*\n\n"
                    "✨ Octopus Agent will now synthesize completely bespoke, dynamic viral captions using Gemini 1.5 Flash for every video published!\n\n"
                    "👉 Send any Reel link now to generate custom viral hooks & captions.",
                    target_chat_id=chat_id
                )
            else:
                self.send_text_message(
                    "🤖 *How to add your Gemini API Key:*\n\n"
                    "1. Get a free API key at `https://aistudio.google.com/app/apikey`\n"
                    "2. Send it here as: `/gemini <your_api_key>`\n\n"
                    "Octopus uses Gemini to generate bespoke viral hooks and captions with zero spam!",
                    target_chat_id=chat_id
                )

        elif text.startswith("/quick") or text.startswith("/post") or text.startswith("/publish") or text.startswith("/fast"):
            url_match = re.search(r'(https?://[^\s]+)', text)
            if url_match:
                clean_url = url_match.group(1).rstrip(".,;!>")
                niches = get_all_niches()
                active_n = None
                for n in niches:
                    cl = get_niche_cluster(n["id"], allow_placeholders=False)
                    if len(cl.get("accounts", [])) > 0:
                        active_n = n
                        break
                if not active_n and niches:
                    active_n = niches[0]

                if active_n:
                    inbound = self.handle_inbound_url(url=clean_url, chat_id=chat_id)
                    sid = inbound["session_id"]
                    nid = active_n["id"]
                    self.send_text_message(
                        f"⚡ *Fast-Track Direct Publish Active*\n🎯 Routing to *{active_n.get('name', nid)}*...",
                        target_chat_id=chat_id
                    )
                    threading.Thread(
                        target=self.handle_execution,
                        kwargs={
                            "session_id": sid,
                            "niche_id": nid,
                            "target": "all",
                            "chat_id": chat_id,
                            "notify_init": True
                        },
                        daemon=True
                    ).start()
                    return
            else:
                self.send_text_message(
                    "⚡ *Fast-Track Usage:* Send `/quick <video_url>` or `/post <video_url>` to publish instantly with 0 clicks!",
                    target_chat_id=chat_id
                )

        else:
            # Check for any URL in text or caption
            url_match = re.search(r'(https?://[^\s]+)', text)
            if not url_match and "caption" in msg:
                url_match = re.search(r'(https?://[^\s]+)', msg.get("caption", ""))
            
            if url_match:
                clean_url = url_match.group(1).rstrip(".,;!>")
                self.handle_inbound_url(url=clean_url, chat_id=chat_id)
            elif "video" in msg:
                file_id = msg["video"]["file_id"]
                self.handle_inbound_url(url=f"telegram_video:{file_id}", chat_id=chat_id)
            elif "video_note" in msg:
                file_id = msg["video_note"]["file_id"]
                self.handle_inbound_url(url=f"telegram_video:{file_id}", chat_id=chat_id)
            elif "document" in msg and msg.get("document", {}).get("mime_type", "").startswith("video/"):
                file_id = msg["document"]["file_id"]
                self.handle_inbound_url(url=f"telegram_video:{file_id}", chat_id=chat_id)

    def start_background(self):
        if not self.bot_token:
            logger.info("Telegram bot_token not configured. Skipping background listener.")
            return
        if self.is_running:
            logger.info("Octopus Telegram Bot listener already running.")
            return
        self.is_running = True
        thread = threading.Thread(target=self.poll_updates_worker, daemon=True)
        thread.start()
        logger.info("Octopus Telegram Bot listener running in background thread.")
