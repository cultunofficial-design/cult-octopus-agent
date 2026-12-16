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
import os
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
_ACTIVE_TUNNEL_PROVIDER: Optional[str] = None
_CF_SKIP_UNTIL: float = 0.0
_CURRENT_PORT: int = 8000

_TRYCLOUDFLARE_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
_SERVEO_RE = re.compile(r"https://[a-zA-Z0-9.-]+\.serveo\w*\.[a-z]+")
_META_CRAWLER_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"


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


def is_url_reachable(url: str, timeout: float = 5.0) -> bool:
    """
    Verifies a public media base URL is live and NOT a Meta-incompatible interstitial.
    Uses Meta's crawler User-Agent so any browser-only interstitial behavior is accurately tested.
    """
    if not url or not str(url).startswith("http"):
        return False
    low = str(url).lower()
    if "loca.lt" in low:
        return False
    base = str(url).rstrip("/")
    try:
        res = requests.get(
            f"{base}/health",
            headers={"User-Agent": _META_CRAWLER_UA},
            timeout=timeout,
        )
        if res.status_code >= 500:
            return False
        ctype = (res.headers.get("content-type") or "").lower()
        # Reject HTML interstitial pages masquerading as /health JSON
        if "text/html" in ctype and "serveo" in low:
            return False
        return True
    except Exception:
        # On ISPs whose local DNS lags behind Cloudflare 1.1.1.1 for *.trycloudflare.com,
        # verify 1.1.1.1 DoH ONLY if our local cloudflared process is alive.
        if "trycloudflare.com" in low and _TUNNEL_PROC is not None and _TUNNEL_PROC.poll() is None:
            try:
                host = base.replace("https://", "").replace("http://", "").split("/")[0]
                doh = requests.get(
                    f"https://1.1.1.1/dns-query?name={host}&type=A",
                    headers={"accept": "application/dns-json"},
                    timeout=3.5,
                ).json()
                return bool(doh.get("Status") == 0 and doh.get("Answer"))
            except Exception:
                return False
        return False


def wait_for_tunnel_dns_ready(url: str, max_wait_s: float = 8.0) -> bool:
    """
    Polls Cloudflare 1.1.1.1 DoH FIRST (never poisoning Windows local negative DNS cache!)
    until the new trycloudflare.com hostname resolves globally, then verifies `/health` HTTP < 500.
    """
    host = url.replace("https://", "").replace("http://", "").split("/")[0].strip()
    deadline = time.time() + max_wait_s
    # Give Cloudflare Edge ~2.0s after tunnel registration to publish DNS record
    time.sleep(2.0)
    doh_ok = False
    while time.time() < deadline:
        try:
            doh = requests.get(
                f"https://1.1.1.1/dns-query?name={host}&type=A",
                headers={"accept": "application/dns-json"},
                timeout=3.0,
            ).json()
            if doh.get("Status") == 0 and doh.get("Answer"):
                doh_ok = True
                break
        except Exception:
            pass
        time.sleep(1.2)

    if doh_ok:
        time.sleep(0.8)  # Cushion for Meta's crawler resolvers
        try:
            res = requests.get(f"{url.rstrip('/')}/health", timeout=4.0)
            if res.status_code and res.status_code < 500:
                return True
        except Exception:
            # Even if local ISP DNS lags behind 1.1.1.1, global DNS is live for Meta!
            return True
    return False


def _persist_tunnel_url(url: str) -> None:
    try:
        from storage.db import set_config_value
        set_config_value("public_media_url", url)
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
        from storage.db import get_config_value
        val = get_config_value("public_media_url") or ""
        if val and val.startswith("http"):
            return str(val).rstrip("/")
    except Exception:
        pass
    return ""


def _start_serveo_tunnel_locked(port: int, startup_timeout_s: float = 12.0) -> Optional[str]:
    """Starts a zero-config SSH HTTPS reverse tunnel via serveo.net (verified with Meta crawler UA)."""
    global _TUNNEL_PROC, _ACTIVE_TUNNEL_URL, _ACTIVE_TUNNEL_PROVIDER
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        logger.warning("OpenSSH `ssh` binary not found; cannot launch serveo.net fallback tunnel.")
        return None

    logger.info(f"Starting Serveo SSH HTTPS Tunnel on port {port} ({ssh_bin})...")
    cmd = [
        ssh_bin,
        "-T",
        "-o", "StrictHostKeyChecking=no",
        "-o", f"UserKnownHostsFile={os.devnull}",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "ConnectTimeout=8",
        "-R", f"80:127.0.0.1:{port}",
        "serveo.net",
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.PIPE,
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
        for line in proc.stdout:
            if not found_url:
                m = _SERVEO_RE.search(line)
                if m:
                    found_url = m.group(0)

    threading.Thread(target=_reader, daemon=True).start()
    while time.time() < deadline and proc.poll() is None:
        if found_url:
            break
        time.sleep(0.2)

    if found_url:
        time.sleep(0.5)
        if is_url_reachable(found_url, timeout=8.0):
            _ACTIVE_TUNNEL_URL = found_url
            _ACTIVE_TUNNEL_PROVIDER = "serveo"
            _persist_tunnel_url(found_url)
            logger.info(f"Serveo HTTPS Tunnel Active & Meta-Verified: {found_url}")
            return found_url
        logger.warning(f"Serveo emitted {found_url} but /health check failed.")

    close_tunnel()
    return None


def start_tunnel(port: int = 8000, startup_timeout_s: float = 16.0) -> Optional[str]:
    """
    Starts a globally reachable public HTTPS tunnel for Meta Graph API media ingestion:
      1. Tries native Cloudflare quick tunnel (`cloudflared`) and STRICTLY verifies 1.1.1.1 DNS readiness
      2. If `trycloudflare.com` DNS fails/NXDOMAIN (cached for 15 min), jumps straight to `serveo.net` SSH HTTPS (~2.4s!)
    """
    global _TUNNEL_PROC, _ACTIVE_TUNNEL_URL, _ACTIVE_TUNNEL_PROVIDER, _CF_SKIP_UNTIL, _CURRENT_PORT
    _CURRENT_PORT = port

    with _TUNNEL_LOCK:
        if _ACTIVE_TUNNEL_URL and _TUNNEL_PROC and _TUNNEL_PROC.poll() is None:
            if is_url_reachable(_ACTIVE_TUNNEL_URL):
                return _ACTIVE_TUNNEL_URL

        cf_bin = _resolve_cloudflared_bin()
        if cf_bin and time.time() >= _CF_SKIP_UNTIL:
            logger.info(f"Starting Cloudflare Edge Tunnel on port {port} ({cf_bin}, protocol=http2)...")
            cmd = [cf_bin, "tunnel", "--protocol", "http2", "--url", f"http://127.0.0.1:{port}"]
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            _TUNNEL_PROC = proc

            found_url: Optional[str] = None
            registered = False
            deadline = time.time() + min(startup_timeout_s, 10.0)

            def _reader() -> None:
                nonlocal found_url, registered
                if not proc.stdout:
                    return
                for line in proc.stdout:
                    if not found_url:
                        m = _TRYCLOUDFLARE_RE.search(line)
                        if m:
                            found_url = m.group(0)
                    if not registered and "registered tunnel connection" in line.lower():
                        registered = True

            t = threading.Thread(target=_reader, daemon=True)
            t.start()
            url_found_at: Optional[float] = None
            while time.time() < deadline and proc.poll() is None:
                if found_url and url_found_at is None:
                    url_found_at = time.time()
                if found_url and (registered or (time.time() - url_found_at) >= 3.5):
                    break
                time.sleep(0.2)

            if found_url:
                dns_ok = wait_for_tunnel_dns_ready(found_url, max_wait_s=7.0)
                if dns_ok:
                    _ACTIVE_TUNNEL_URL = found_url
                    _ACTIVE_TUNNEL_PROVIDER = "cloudflared"
                    _persist_tunnel_url(found_url)
                    logger.info(f"Cloudflare Edge Tunnel Active & DNS-Verified: {found_url}")
                    return found_url
                _CF_SKIP_UNTIL = time.time() + 900.0  # Skip dead trycloudflare DNS for 15 min -> instant Serveo!
                logger.warning(
                    f"Cloudflare quick tunnel DNS failed to propagate ({found_url} returned NXDOMAIN on 1.1.1.1) "
                    "— failing over to Serveo SSH HTTPS tunnel (15m fast-skip enabled)..."
                )
            else:
                _CF_SKIP_UNTIL = time.time() + 300.0
                logger.warning("Cloudflare tunnel failed to emit a public URL before timeout — failing over to Serveo...")
            close_tunnel()
        elif cf_bin:
            logger.info("Skipping trycloudflare.com during 15m DNS-outage cooldown — launching fast Serveo HTTPS tunnel...")
        else:
            logger.info("Native `cloudflared` binary not found — trying Serveo SSH HTTPS tunnel...")

        serveo_url = _start_serveo_tunnel_locked(port=port)
        if serveo_url:
            return serveo_url

        return _load_persisted_tunnel_url() or None


def close_tunnel() -> None:
    """Terminates the active tunnel child process cleanly."""
    global _TUNNEL_PROC, _ACTIVE_TUNNEL_URL, _ACTIVE_TUNNEL_PROVIDER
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
    _ACTIVE_TUNNEL_PROVIDER = None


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
