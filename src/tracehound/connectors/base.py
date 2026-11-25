from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import Any

from tracehound.core.models import CanonicalDocument, HealthStatus, SyncCursor


class BaseConnector(ABC):
    """Standard plugin contract for all Tracehound data sources."""

    source_type: str = "generic"

    def __init__(self, source_name: str, config: dict[str, Any]) -> None:
        self.source_name = source_name
        self.config = config

    @abstractmethod
    def fetch_updates(self, since: SyncCursor | None) -> Iterator[CanonicalDocument]:
        """Yield new or modified CanonicalDocuments since the last cursor."""

    def fetch_deleted_ids(self, since: SyncCursor | None) -> Iterator[str]:
        """Optionally yield external_ids of deleted/archived records for purge."""
        return iter(())

    @abstractmethod
    def health_check(self) -> HealthStatus:
        """Verify credentials and upstream connectivity."""
