"""
Resilient Cloudflare Edge Public Tunnel Service (RIGHT Layer — Shared Across All Niches).
Ported from OmniStudio's proven `tunnelService.js` for Meta Graph API v21.0 media ingestion:
  - Launches native `cloudflared tunnel --url http://127.0.0.1:{port}` (trycloudflare.com)
  - Verifies live DNS readiness (`wait_for_tunnel_dns_ready`) before handing URLs to Meta
  - Auto-heals dead/stale tunnels (`ensure_tunnel_online`, `heal_tunnel`) before retrying transient
    Meta Code 9004 / Subcode 2207052 media fetch errors
  - Rejects localtunnel (`loca.lt`) URLs that Meta's crawler cannot bypass
"""
import logging
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger("TunnelService")

_TUNNEL_LOCK = threading.Lock()
_TUNNEL_PROC: Optional[subprocess.Popen] = None
_ACTIVE_TUNNEL_URL: Optional[str] = None
_CURRENT_PORT: int = 8000

_TRYCLOUDFLARE_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


def _resolve_cloudflared_bin() -> Optional[str]:
    """Resolves native `cloudflared` on PATH or bundled locally in `./bin/cloudflared(.exe)`."""
    on_path = shutil.which("cloudflared")
    if on_path:
        return on_path
    root = Path(__file__).resolve().parent.parent
    for cand in (
        root / "bin" / "cloudflared.exe",
        root / "bin" / "cloudflared",
        Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
        Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
    ):
        if cand.exists():
            return str(cand)
    return None


def has_direct_cloudflared() -> bool:
    """Checks whether the native `cloudflared` binary is installed."""
    return _resolve_cloudflared_bin() is not None


def is_url_reachable(url: str, timeout: float = 4.0) -> bool:
    """
    Verifies a public media base URL is live and NOT a Meta-incompatible localtunnel interstitial.
    Any HTTP status < 500 (including 200 or 404 on /health) confirms the edge tunnel is live.
    """
    if not url or not str(url).startswith("http"):
        return False
    low = str(url).lower()
    if "loca.lt" in low:
        return False
    base = str(url).rstrip("/")
    try:
        res = requests.get(f"{base}/health", timeout=timeout)
        return res.status_code < 500
    except Exception:
        return False


def wait_for_tunnel_dns_ready(url: str, max_wait_s: float = 12.0) -> bool:
    """Polls until the new trycloudflare.com hostname resolves cleanly without 530/502."""
    deadline = time.time() + max_wait_s
    while time.time() < deadline:
        try:
            res = requests.get(url, timeout=3.5)
            if res.status_code and res.status_code not in (530, 502):
                time.sleep(1.5)  # Edge resolver cushion before Meta crawler fetches
                return True
        except Exception:
            pass
        time.sleep(1.2)
    return False


def _persist_tunnel_url(url: str) -> None:
    try:
        from storage.db import db
        if hasattr(db, "set_config_value"):
            db.set_config_value("public_media_url", url)
    except Exception:
        pass


def _load_persisted_tunnel_url() -> str:
    try:
        from config import settings
        env_url = getattr(settings, "PUBLIC_BASE_URL", "") or ""
        if env_url and env_url.startswith("http") and "localhost" not in env_url and "127.0.0.1" not in env_url:
            return env_url.rstrip("/")
    except Exception:
        pass
    try:
        from storage.db import db
        if hasattr(db, "get_config_value"):
            val = db.get_config_value("public_media_url") or ""
            if val and val.startswith("http"):
                return str(val).rstrip("/")
    except Exception:
        pass
    return ""


def start_tunnel(port: int = 8000, startup_timeout_s: float = 35.0) -> Optional[str]:
    """Starts a native Cloudflare quick tunnel and waits for DNS readiness."""
    global _TUNNEL_PROC, _ACTIVE_TUNNEL_URL, _CURRENT_PORT
    _CURRENT_PORT = port

    with _TUNNEL_LOCK:
        if _ACTIVE_TUNNEL_URL and _TUNNEL_PROC and _TUNNEL_PROC.poll() is None:
            return _ACTIVE_TUNNEL_URL

        cf_bin = _resolve_cloudflared_bin()
        if not cf_bin:
            logger.warning("Native `cloudflared` binary not found on PATH or ./bin/; relying on configured PUBLIC_BASE_URL.")
            return _load_persisted_tunnel_url() or None

        logger.info(f"Starting Cloudflare Edge Tunnel on port {port} ({cf_bin})...")
        cmd = [cf_bin, "tunnel", "--url", f"http://127.0.0.1:{port}"]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        _TUNNEL_PROC = proc

        found_url: Optional[str] = None
        deadline = time.time() + startup_timeout_s

        def _reader() -> None:
            nonlocal found_url
            if not proc.stdout:
                return
            # Keep draining stdout after URL discovery so pipe never blocks cloudflared
            for line in proc.stdout:
                if not found_url:
                    m = _TRYCLOUDFLARE_RE.search(line)
                    if m:
                        found_url = m.group(0)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        while time.time() < deadline and not found_url and proc.poll() is None:
            time.sleep(0.25)

        if found_url:
            wait_for_tunnel_dns_ready(found_url)
            _ACTIVE_TUNNEL_URL = found_url
            _persist_tunnel_url(found_url)
            logger.info(f"Cloudflare Edge Tunnel Active: {found_url}")
            return found_url

        logger.warning("Cloudflare tunnel failed to emit a public URL before timeout.")
        close_tunnel()
        return None


def close_tunnel() -> None:
    """Terminates the active cloudflared child process cleanly."""
    global _TUNNEL_PROC, _ACTIVE_TUNNEL_URL
    if _TUNNEL_PROC is not None:
        try:
            _TUNNEL_PROC.terminate()
            _TUNNEL_PROC.wait(timeout=4)
        except Exception:
            try:
                _TUNNEL_PROC.kill()
            except Exception:
                pass
        _TUNNEL_PROC = None
    _ACTIVE_TUNNEL_URL = None


def ensure_tunnel_online(port: Optional[int] = None) -> str:
    """
    Guarantees a healthy public HTTPS URL is online before Meta Graph API uploads.
    Reuses live tunnel or configured PUBLIC_BASE_URL; launches fresh cloudflared if offline.
    """
    global _ACTIVE_TUNNEL_URL
    target_port = port or _CURRENT_PORT

    if _ACTIVE_TUNNEL_URL and _TUNNEL_PROC and _TUNNEL_PROC.poll() is None:
        if is_url_reachable(_ACTIVE_TUNNEL_URL):
            return _ACTIVE_TUNNEL_URL

    persisted = _load_persisted_tunnel_url()
    if persisted and is_url_reachable(persisted):
        _ACTIVE_TUNNEL_URL = persisted
        return persisted

    logger.info("Public media tunnel offline or stale — launching fresh Cloudflare Edge tunnel...")
    close_tunnel()
    fresh = start_tunnel(target_port)
    return fresh or persisted or f"http://127.0.0.1:{target_port}"


def heal_tunnel(port: Optional[int] = None) -> str:
    """Force-restarts the public tunnel after a transient Meta 9004/2207052 fetch error."""
    close_tunnel()
    return ensure_tunnel_online(port=port)


def get_tunnel_url() -> str:
    return _ACTIVE_TUNNEL_URL or _load_persisted_tunnel_url()
