from __future__ import annotations

from tracehound.connectors.base import BaseConnector
from tracehound.connectors.jira import JiraConnector
from tracehound.connectors.postgres_kb import PostgresKBConnector
from tracehound.connectors.slack import SlackConnector
from tracehound.connectors.swebench_retrieval import SWEBenchRetrievalConnector
from tracehound.core.config import SourceEntryConfig

CONNECTOR_TYPES: dict[str, type[BaseConnector]] = {
    "postgres_kb": PostgresKBConnector,
    "jira": JiraConnector,
    "slack": SlackConnector,
    "swebench_retrieval": SWEBenchRetrievalConnector,
}


def register_connector(type_name: str, cls: type[BaseConnector]) -> None:
    CONNECTOR_TYPES[type_name] = cls


def build_connectors(entries: list[SourceEntryConfig]) -> dict[str, BaseConnector]:
    instances: dict[str, BaseConnector] = {}
    for entry in entries:
        if not entry.enabled:
            continue
        cls = CONNECTOR_TYPES.get(entry.type)
        if cls is None:
            raise ValueError(f"Unknown connector type '{entry.type}' for source '{entry.name}'.")
        instances[entry.name] = cls(source_name=entry.name, config=entry.config)
    return instances
