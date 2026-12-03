from __future__ import annotations

from adapters.base import BaseAdapter
from adapters.bilibili import BilibiliAdapter
from adapters.generic_ytdlp import GenericYtDlpAdapter
from adapters.youtube import YouTubeAdapter

ADAPTERS: list[BaseAdapter] = [
    BilibiliAdapter(),
    YouTubeAdapter(),
    GenericYtDlpAdapter(),
]

ADAPTER_BY_NAME: dict[str, BaseAdapter] = {a.name: a for a in ADAPTERS}


def select_adapter(url: str, site_override: str | None = None) -> BaseAdapter:
    if site_override:
        key = site_override.lower().strip()
        if key not in ADAPTER_BY_NAME:
            raise ValueError(f"Unknown --site '{site_override}'. Available: {list(ADAPTER_BY_NAME)}")
        return ADAPTER_BY_NAME[key]

    for adapter in ADAPTERS:
        if adapter.can_handle(url):
            return adapter
    return ADAPTER_BY_NAME["generic"]
