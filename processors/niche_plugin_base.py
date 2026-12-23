"""
Modular 3-Layer Architecture — Pluggable MIDDLE Layer Base Interface.

Architecture separation:
  - LEFT LAYER  (Shared across ALL niches): Pre-Scan Gate + Batched Apify Scraper + 3-Tier Downloader
  - MIDDLE LAYER (Pluggable per niche):     Subclasses of `NichePluginBase` — ONLY this layer changes per niche
  - RIGHT LAYER (Shared across ALL niches): Pre-Flight Token Check + 4:5 Compliance + Batch-2 Meta Publisher + Cloudflare Tunnel

Each Niche Plugin implements exactly 3 clean methods:
  1. `process_carousel(slide_paths, account, template, context)`
  2. `process_reel(video_path, account, template, context)`
  3. `build_caption(raw_caption, source_username, account, template)`
"""
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

from renderers.niche_templates import NicheTemplate


class NichePluginBase(ABC):
    """Abstract interface for every niche-specific Middle Layer editing & copywriting plugin."""

    plugin_id: str = "base"
    supported_niches: Tuple[str, ...] = ()

    @abstractmethod
    def process_carousel(
        self,
        slide_paths: List[str],
        account: Dict[str, Any],
        template: NicheTemplate,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Edits & brands a multi-slide Carousel (up to 10-20 slides) for ONE destination account."""

    @abstractmethod
    def process_reel(
        self,
        video_path: str,
        account: Dict[str, Any],
        template: NicheTemplate,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Edits & brands a 9:16 vertical Reel + Companion Story for ONE destination account."""

    @abstractmethod
    def build_caption(
        self,
        raw_caption: str,
        source_username: str,
        account: Dict[str, Any],
        template: NicheTemplate,
    ) -> str:
        """Generates an original, anti-spam caption tailored to the niche persona & destination handle."""


class NichePluginRegistry:
    """Thread-safe registry mapping niche IDs / template IDs to their Middle Layer plugin."""

    def __init__(self) -> None:
        self._by_niche: Dict[str, NichePluginBase] = {}
        self._by_id: Dict[str, NichePluginBase] = {}

    def register(self, plugin: NichePluginBase) -> NichePluginBase:
        self._by_id[plugin.plugin_id.lower()] = plugin
        for key in plugin.supported_niches:
            self._by_niche[str(key).strip().lower()] = plugin
        return plugin

    def get_for_niche(self, niche_key: str) -> Optional[NichePluginBase]:
        if not niche_key:
            return None
        return self._by_niche.get(str(niche_key).strip().lower())

    def get_by_id(self, plugin_id: str) -> Optional[NichePluginBase]:
        if not plugin_id:
            return None
        return self._by_id.get(str(plugin_id).strip().lower())

    def list_plugins(self) -> List[Dict[str, Any]]:
        return [
            {
                "plugin_id": p.plugin_id,
                "supported_niches": list(p.supported_niches),
                "class": p.__class__.__name__,
            }
            for p in self._by_id.values()
        ]


plugin_registry = NichePluginRegistry()


def get_niche_plugin(niche_key: str) -> Optional[NichePluginBase]:
    """Resolves the registered Middle Layer plugin for a given niche_id or template_id."""
    # Ensure flagship plugins are loaded lazily on first lookup
    if not plugin_registry.get_by_id("tech_ai_informative_cult"):
        try:
            import processors.tech_ai_plugin  # noqa: F401
        except Exception:
            pass
    if not plugin_registry.get_by_id("party_culture_logo"):
        try:
            import processors.party_culture_plugin  # noqa: F401
        except Exception:
            pass
    return plugin_registry.get_for_niche(niche_key)
