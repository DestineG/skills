from __future__ import annotations

from abc import ABC, abstractmethod

from common import FetchOptions, FetchResult


class BaseAdapter(ABC):
    name: str = "base"

    @abstractmethod
    def can_handle(self, url: str) -> bool:
        """Return True if this adapter should handle the given URL."""

    @abstractmethod
    def fetch(self, url: str, opts: FetchOptions) -> FetchResult:
        """Extract metadata plus either subtitle text or an audio file."""
