from __future__ import annotations

from abc import ABC, abstractmethod

from collectors.models import CollectorResult


class BaseCollector(ABC):
    """Base interface for all DealIntel source collectors."""

    source_name: str
    optional: bool = False

    @abstractmethod
    def collect(self) -> CollectorResult:
        """Fetch and parse items from this source."""
