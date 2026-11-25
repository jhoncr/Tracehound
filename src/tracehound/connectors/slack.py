from __future__ import annotations

from collections.abc import Iterator

from tracehound.connectors.base import BaseConnector
from tracehound.core.models import CanonicalDocument, HealthStatus, SyncCursor


class SlackConnector(BaseConnector):
    """Thread-grouped Slack connector (scheduled for Phase 4 implementation)."""

    source_type = "slack"

    def fetch_updates(self, since: SyncCursor | None) -> Iterator[CanonicalDocument]:
        raise NotImplementedError("SlackConnector will be implemented in Phase 4.")

    def health_check(self) -> HealthStatus:
        return HealthStatus(ok=False, detail="SlackConnector not yet implemented (Phase 4).")
