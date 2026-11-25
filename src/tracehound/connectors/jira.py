from __future__ import annotations

from collections.abc import Iterator

from tracehound.connectors.base import BaseConnector
from tracehound.core.models import CanonicalDocument, HealthStatus, SyncCursor


class JiraConnector(BaseConnector):
    """Jira / REST API connector (scheduled for Phase 4 implementation)."""

    source_type = "jira"

    def fetch_updates(self, since: SyncCursor | None) -> Iterator[CanonicalDocument]:
        raise NotImplementedError("JiraConnector will be implemented in Phase 4.")

    def health_check(self) -> HealthStatus:
        return HealthStatus(ok=False, detail="JiraConnector not yet implemented (Phase 4).")
