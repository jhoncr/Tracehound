from __future__ import annotations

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
_FENCED_CODE_RE = re.compile(r"```(?:[a-zA-Z0-9_+-]*\n)?(.*?)```", re.DOTALL)
_STACK_TRACE_RE = re.compile(
    r"(?:Traceback \(most recent call last\):(?:\n.+)+|"
    r"(?:[A-Za-z0-9_.$]+(?:Exception|Error): .+(?:\n\s+at .+)+))",
    re.MULTILINE,
)


def _slack_ts_to_datetime(ts: str) -> datetime:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def _extract_code_blocks(text: str) -> list[str]:
    snippets: list[str] = []
    seen: set[str] = set()
    for pattern in (_FENCED_CODE_RE, _STACK_TRACE_RE):
        for match in pattern.finditer(text):
            block = (match.group(1) if match.lastindex else match.group(0)).strip()
            if block and block not in seen:
                seen.add(block)
                snippets.append(block)
    return snippets


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        return max(0.0, float(header_value.strip()))
    except ValueError:
        return None


class SlackConnector(BaseConnector):
    """Thread-grouped Slack Web API connector using history and replies endpoints."""

    source_type = "slack"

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

        base_url = str(self.config.get("base_url", "https://slack.com/api")).rstrip("/")
        bot_token = str(self.config.get("bot_token", "")).strip()
        timeout_seconds = float(self.config.get("timeout_seconds", 30.0))
        verify_ssl = bool(self.config.get("verify_ssl", True))
        ca_bundle_path = str(self.config.get("ca_bundle_path", "")).strip()

        headers: dict[str, str] = {"Accept": "application/json"}
        if bot_token:
            headers["Authorization"] = f"Bearer {bot_token}"

        verify: bool | ssl.SSLContext = verify_ssl
        if ca_bundle_path:
            verify = ssl.create_default_context(cafile=ca_bundle_path)

        client = httpx.Client(
            base_url=base_url,
            headers=headers,
            timeout=httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds)),
            verify=verify,
            transport=self._transport,
        )
        return client, True

    def _api_call(
        self,
        client: httpx.Client,
        method: str,
        endpoint: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        max_retries = max(0, int(self.config.get("max_retries", 3)))
        last_exc: Exception | None = None

        for attempt in range(max_retries + 1):
            try:
                response = client.request(method, f"/{endpoint.lstrip('/')}", **kwargs)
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
            data = response.json()
            if not data.get("ok"):
                error_code = str(data.get("error", "unknown_error"))
                if error_code == "ratelimited" and attempt < max_retries:
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                    backoff = min(60.0, 1.0 * (2**attempt))
                    self._sleep(retry_after if retry_after is not None else backoff)
                    continue
                raise RuntimeError(f"Slack API '{endpoint}' failed: {error_code}")
            return dict(data)

        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Slack API '{endpoint}' failed after retries.")

    def _fetch_channel_history(
        self,
        client: httpx.Client,
        channel_id: str,
        oldest: str | None,
        page_size: int,
    ) -> Iterator[dict[str, Any]]:
        cursor = ""
        while True:
            params: dict[str, Any] = {"channel": channel_id, "limit": page_size}
            if oldest:
                params["oldest"] = oldest
            if cursor:
                params["cursor"] = cursor

            payload = self._api_call(client, "GET", "conversations.history", params=params)
            messages = payload.get("messages") or []
            yield from messages

            cursor = str((payload.get("response_metadata") or {}).get("next_cursor") or "").strip()
            if not cursor:
                break

    def _fetch_thread_replies(
        self,
        client: httpx.Client,
        channel_id: str,
        thread_ts: str,
        page_size: int,
    ) -> list[dict[str, Any]]:
        all_messages: list[dict[str, Any]] = []
        cursor = ""
        while True:
            params: dict[str, Any] = {
                "channel": channel_id,
                "ts": thread_ts,
                "limit": page_size,
            }
            if cursor:
                params["cursor"] = cursor

            payload = self._api_call(client, "GET", "conversations.replies", params=params)
            all_messages.extend(payload.get("messages") or [])

            cursor = str((payload.get("response_metadata") or {}).get("next_cursor") or "").strip()
            if not cursor:
                break

        all_messages.sort(key=lambda m: float(m.get("ts") or 0.0))
        return all_messages

    def fetch_updates(self, since: SyncCursor | None) -> Iterator[CanonicalDocument]:
        bot_token = str(self.config.get("bot_token", "")).strip()
        raw_channels = self.config.get("channel_ids") or []
        channel_ids = [str(c).strip() for c in raw_channels if str(c).strip()]
        if not bot_token or not channel_ids:
            return

        page_size = max(1, min(1000, int(self.config.get("page_size", 200))))
        workspace_url = str(self.config.get("workspace_url", "https://slack.com")).rstrip("/")
        acl_principals = list(self.config.get("acl_principals", ["public:internal"]))
        oldest = (
            f"{since.updated_at.astimezone(timezone.utc).timestamp():.6f}"
            if since and since.updated_at
            else None
        )

        client, should_close = self._build_client()
        try:
            for channel_id in channel_ids:
                seen_threads: set[str] = set()
                for msg in self._fetch_channel_history(client, channel_id, oldest, page_size):
                    ts = str(msg.get("ts") or "").strip()
                    if not ts:
                        continue
                    thread_ts = str(msg.get("thread_ts") or ts).strip()
                    if thread_ts in seen_threads:
                        continue
                    seen_threads.add(thread_ts)

                    has_replies = int(msg.get("reply_count") or 0) > 0 or bool(msg.get("thread_ts"))
                    if has_replies:
                        thread_messages = self._fetch_thread_replies(
                            client, channel_id, thread_ts, page_size
                        )
                        if not thread_messages:
                            thread_messages = [msg]
                    else:
                        thread_messages = [msg]

                    doc = self._thread_to_document(
                        channel_id=channel_id,
                        thread_ts=thread_ts,
                        messages=thread_messages,
                        workspace_url=workspace_url,
                        acl_principals=acl_principals,
                    )
                    if doc is not None:
                        yield doc
        finally:
            if should_close:
                client.close()

    def _thread_to_document(
        self,
        channel_id: str,
        thread_ts: str,
        messages: list[dict[str, Any]],
        workspace_url: str,
        acl_principals: list[str],
    ) -> CanonicalDocument | None:
        formatted_lines: list[str] = []
        participants: list[str] = []
        seen_users: set[str] = set()
        raw_texts: list[str] = []

        for item in messages:
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            user = str(item.get("user") or item.get("username") or item.get("bot_id") or "unknown")
            if user not in seen_users:
                seen_users.add(user)
                participants.append(user)
            msg_dt = _slack_ts_to_datetime(str(item.get("ts") or thread_ts))
            formatted_lines.append(f"[{msg_dt.isoformat()}] {user}: {text}")
            raw_texts.append(text)

        if not formatted_lines:
            return None

        root_text = raw_texts[0]
        first_line = next((line.strip() for line in root_text.splitlines() if line.strip()), "")
        title = (first_line[:120] + "...") if len(first_line) > 120 else first_line
        if not title:
            title = f"Slack thread {channel_id}:{thread_ts}"

        full_content = "\n\n".join(formatted_lines)
        log_snippets = _extract_code_blocks("\n\n".join(raw_texts))

        created_at = _slack_ts_to_datetime(thread_ts)
        latest_ts = max(
            (str(m.get("ts") or thread_ts) for m in messages),
            key=lambda v: float(v) if v else 0.0,
        )
        updated_at = _slack_ts_to_datetime(latest_ts)

        external_id = f"{channel_id}:{thread_ts}"
        ts_slug = thread_ts.replace(".", "")
        metadata: dict[str, str | int | float | bool | list[str]] = {
            "channel": channel_id,
            "thread_ts": thread_ts,
            "reply_count": max(0, len(messages) - 1),
        }
        if participants:
            metadata["author"] = participants[0]
            metadata["participants"] = participants

        return CanonicalDocument(
            parent_doc_id=f"{self.source_name}:{external_id}",
            source_type=self.source_name,
            external_id=external_id,
            title=title,
            content=full_content,
            log_snippets=log_snippets,
            created_at=created_at,
            updated_at=updated_at,
            url=f"{workspace_url}/archives/{channel_id}/p{ts_slug}",
            acl_principals=acl_principals,
            metadata=metadata,
        )

    def health_check(self) -> HealthStatus:
        bot_token = str(self.config.get("bot_token", "")).strip()
        if not bot_token:
            return HealthStatus(ok=False, detail="Slack bot_token is not configured.")

        client, should_close = self._build_client()
        try:
            data = self._api_call(client, "POST", "auth.test")
            team = data.get("team") or "unknown-team"
            user = data.get("user") or "bot"
            return HealthStatus(ok=True, detail=f"Slack connected to '{team}' as '{user}'.")
        except Exception as exc:
            return HealthStatus(ok=False, detail=str(exc))
        finally:
            if should_close:
                client.close()
