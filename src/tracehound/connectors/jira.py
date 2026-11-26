from __future__ import annotations

import email.utils
import re
import ssl
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any

import httpx

from tracehound.connectors.base import BaseConnector
from tracehound.core.models import CanonicalDocument, HealthStatus, SyncCursor

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_FENCED_CODE_RE = re.compile(r"```(?:[a-zA-Z0-9_+-]*)\n(.*?)```", re.DOTALL)
_JIRA_CODE_RE = re.compile(r"\{(?:code|noformat)(?::[^}]*)?\}(.*?)\{(?:code|noformat)\}", re.DOTALL)
_STACK_TRACE_RE = re.compile(
    r"(?:Traceback \(most recent call last\):(?:\n.+)+|"
    r"(?:[A-Za-z0-9_.$]+(?:Exception|Error): .+(?:\n\s+at .+)+))",
    re.MULTILINE,
)


def _parse_jira_timestamp(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", normalized):
        normalized = normalized[:-2] + ":" + normalized[-2:]
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_adf_text(node: Any) -> str:
    """Recursively render Atlassian Document Format (Jira Cloud v3) JSON into readable text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_extract_adf_text(item) for item in node)
    if not isinstance(node, dict):
        return str(node)

    node_type = node.get("type", "")
    if node_type == "text":
        return str(node.get("text", ""))
    if node_type == "hardBreak":
        return "\n"
    if node_type == "codeBlock":
        attrs = node.get("attrs") or {}
        lang = str(attrs.get("language", ""))
        body = _extract_adf_text(node.get("content", []))
        return f"\n```{lang}\n{body}\n```\n"

    children = _extract_adf_text(node.get("content", []))
    if node_type in {"paragraph", "heading", "blockquote", "listItem", "panel"}:
        return f"{children}\n"
    return children


def _extract_log_snippets(text: str) -> list[str]:
    snippets: list[str] = []
    seen: set[str] = set()

    for pattern in (_FENCED_CODE_RE, _JIRA_CODE_RE, _STACK_TRACE_RE):
        for match in pattern.finditer(text):
            block = (match.group(1) if match.lastindex else match.group(0)).strip()
            if block and block not in seen:
                seen.add(block)
                snippets.append(block)
    return snippets


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    raw = header_value.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return None


class JiraConnector(BaseConnector):
    """Production Jira REST API connector supporting PAT/Basic auth, JQL pagination, and retries."""

    source_type = "jira"

    def __init__(
        self,
        source_name: str,
        config: dict[str, Any],
        *,
        client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(source_name, config)
        self._external_client = client
        self._transport = transport
        self._sleep = sleep_fn

    def _build_client(self) -> tuple[httpx.Client, bool]:
        if self._external_client is not None:
            return self._external_client, False

        base_url = str(self.config.get("base_url", "")).rstrip("/")
        api_token = str(self.config.get("api_token", "")).strip()
        email = str(self.config.get("email") or self.config.get("username") or "").strip()
        timeout_seconds = float(self.config.get("timeout_seconds", 30.0))
        verify_ssl = bool(self.config.get("verify_ssl", True))
        ca_bundle_path = str(self.config.get("ca_bundle_path", "")).strip()

        headers: dict[str, str] = {"Accept": "application/json"}
        auth: httpx.Auth | None = None
        if email and api_token:
            auth = httpx.BasicAuth(email, api_token)
        elif api_token:
            headers["Authorization"] = f"Bearer {api_token}"

        verify: bool | ssl.SSLContext = verify_ssl
        if ca_bundle_path:
            verify = ssl.create_default_context(cafile=ca_bundle_path)

        client = httpx.Client(
            base_url=base_url,
            headers=headers,
            auth=auth,
            timeout=httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds)),
            verify=verify,
            transport=self._transport,
        )
        return client, True

    def _request_with_retry(
        self,
        client: httpx.Client,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> httpx.Response:
        max_retries = max(0, int(self.config.get("max_retries", 3)))
        last_exc: Exception | None = None

        for attempt in range(max_retries + 1):
            try:
                response = client.request(method, path, **kwargs)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt >= max_retries:
                    raise
                self._sleep(min(60.0, 0.5 * (2**attempt)))
                continue

            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < max_retries:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                delay = retry_after if retry_after is not None else min(60.0, 0.5 * (2**attempt))
                self._sleep(delay)
                continue

            response.raise_for_status()
            return response

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Jira request failed after retries.")

    def _build_jql(self, since: SyncCursor | None) -> str:
        base_filter = str(self.config.get("jql_filter", "")).strip()
        clauses: list[str] = []

        order_clause = ""
        if base_filter:
            order_match = re.search(r"\bORDER\s+BY\b.*$", base_filter, flags=re.IGNORECASE)
            if order_match:
                order_clause = order_match.group(0).strip()
                base_filter = base_filter[: order_match.start()].strip()
            if base_filter:
                clauses.append(f"({base_filter})")

        if since and since.updated_at:
            utc_ts = since.updated_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")
            clauses.append(f'updated >= "{utc_ts}"')

        jql = " AND ".join(clauses)
        if not order_clause:
            order_clause = "ORDER BY updated ASC, id ASC"
        return f"{jql} {order_clause}".strip()

    def fetch_updates(self, since: SyncCursor | None) -> Iterator[CanonicalDocument]:
        base_url = str(self.config.get("base_url", "")).rstrip("/")
        if not base_url:
            return

        api_version = str(self.config.get("api_version", "2")).strip() or "2"
        page_size = max(1, min(100, int(self.config.get("page_size", 50))))
        acl_principals = list(self.config.get("acl_principals", ["public:internal"]))
        jql = self._build_jql(since)
        fields = (
            "summary,description,comment,created,updated,status,priority,"
            "issuetype,reporter,assignee,components,labels,project"
        )

        client, should_close = self._build_client()
        try:
            start_at = 0
            next_page_token: str | None = None

            while True:
                params: dict[str, Any] = {
                    "jql": jql,
                    "maxResults": page_size,
                    "fields": fields,
                }
                if next_page_token:
                    params["nextPageToken"] = next_page_token
                else:
                    params["startAt"] = start_at

                response = self._request_with_retry(
                    client,
                    "GET",
                    f"/rest/api/{api_version}/search",
                    params=params,
                )
                payload = response.json()
                issues = payload.get("issues") or []
                if not issues:
                    break

                for issue in issues:
                    yield self._issue_to_document(issue, base_url, acl_principals)

                next_page_token = payload.get("nextPageToken")
                if next_page_token:
                    continue

                total = int(payload.get("total", 0))
                start_at += len(issues)
                if start_at >= total or len(issues) < page_size:
                    break
        finally:
            if should_close:
                client.close()

    def _issue_to_document(
        self,
        issue: dict[str, Any],
        base_url: str,
        acl_principals: list[str],
    ) -> CanonicalDocument:
        key = str(issue.get("key") or issue.get("id") or "")
        fields = issue.get("fields") or {}
        summary = str(fields.get("summary") or key)
        description = _extract_adf_text(fields.get("description")).strip()

        comments_container = fields.get("comment") or {}
        comment_items = (
            comments_container.get("comments", [])
            if isinstance(comments_container, dict)
            else []
        )
        comment_sections: list[str] = []
        for comment in comment_items:
            author_obj = comment.get("author") or {}
            author_name = str(
                author_obj.get("displayName")
                or author_obj.get("name")
                or author_obj.get("emailAddress")
                or "unknown"
            )
            created_str = str(comment.get("created") or "")
            body = _extract_adf_text(comment.get("body")).strip()
            if body:
                header = f"Comment by {author_name}" + (f" ({created_str})" if created_str else "")
                comment_sections.append(f"{header}:\n{body}")

        sections: list[str] = []
        if description:
            sections.append(description)
        if comment_sections:
            sections.append("\n\n".join(comment_sections))
        full_content = "\n\n---\n\n".join(sections) if sections else summary

        log_snippets = _extract_log_snippets(full_content)

        created_at = _parse_jira_timestamp(fields.get("created")) if fields.get("created") else None
        updated_at = _parse_jira_timestamp(fields.get("updated") or fields.get("created"))

        metadata: dict[str, str | int | float | bool | list[str]] = {}
        project = fields.get("project") or {}
        if isinstance(project, dict) and project.get("key"):
            metadata["project"] = str(project["key"])

        status_obj = fields.get("status") or {}
        if isinstance(status_obj, dict) and status_obj.get("name"):
            metadata["status"] = str(status_obj["name"])

        priority_obj = fields.get("priority") or {}
        if isinstance(priority_obj, dict) and priority_obj.get("name"):
            metadata["priority"] = str(priority_obj["name"])

        issuetype_obj = fields.get("issuetype") or {}
        if isinstance(issuetype_obj, dict) and issuetype_obj.get("name"):
            metadata["issue_type"] = str(issuetype_obj["name"])

        reporter_obj = fields.get("reporter") or {}
        if isinstance(reporter_obj, dict):
            reporter = reporter_obj.get("displayName") or reporter_obj.get("name")
            if reporter:
                metadata["author"] = str(reporter)

        assignee_obj = fields.get("assignee") or {}
        if isinstance(assignee_obj, dict):
            assignee = assignee_obj.get("displayName") or assignee_obj.get("name")
            if assignee:
                metadata["assignee"] = str(assignee)

        components = [
            str(c["name"])
            for c in (fields.get("components") or [])
            if isinstance(c, dict) and c.get("name")
        ]
        if components:
            metadata["component"] = components[0]
            metadata["components"] = components

        labels = [str(lbl) for lbl in (fields.get("labels") or []) if lbl]
        if labels:
            metadata["labels"] = labels

        title = summary if key in summary else f"[{key}] {summary}"
        return CanonicalDocument(
            parent_doc_id=f"{self.source_name}:{key}",
            source_type=self.source_name,
            external_id=key,
            title=title,
            content=full_content,
            log_snippets=log_snippets,
            created_at=created_at,
            updated_at=updated_at,
            url=f"{base_url}/browse/{key}",
            acl_principals=acl_principals,
            metadata=metadata,
        )

    def health_check(self) -> HealthStatus:
        base_url = str(self.config.get("base_url", "")).rstrip("/")
        if not base_url:
            return HealthStatus(ok=False, detail="Jira base_url is not configured.")

        api_version = str(self.config.get("api_version", "2")).strip() or "2"
        fallback_version = "3" if api_version == "2" else "2"
        client, should_close = self._build_client()
        try:
            for version in (api_version, fallback_version):
                resp = client.get(f"/rest/api/{version}/myself")
                if resp.status_code == 404:
                    continue
                if resp.status_code >= 400:
                    return HealthStatus(
                        ok=False,
                        detail=f"Jira /rest/api/{version}/myself returned HTTP {resp.status_code}.",
                    )
                data = resp.json()
                identity = (
                    data.get("displayName")
                    or data.get("name")
                    or data.get("emailAddress")
                    or "authenticated"
                )
                return HealthStatus(
                    ok=True,
                    detail=f"Jira API v{version} reachable as {identity}.",
                )
            return HealthStatus(ok=False, detail="Jira /myself endpoint not found on API v2 or v3.")
        except Exception as exc:
            return HealthStatus(ok=False, detail=str(exc))
        finally:
            if should_close:
                client.close()
