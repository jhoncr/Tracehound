"""Background sandbox session reaper enforcing idle/max-lifetime and user/global caps."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import structlog

from workbench.sandbox.protocol import (
    SandboxConfig,
    SandboxHandle,
    SandboxManager,
    SandboxSessionStore,
)

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class ReaperStats:
    """Summary of one sandbox reaper pass."""

    idle_expired: int = 0
    max_lifetime_expired: int = 0
    per_user_evicted: int = 0
    global_evicted: int = 0
    backend_orphans_reaped: int = 0
    lock_skipped: bool = False

    @property
    def total_reaped(self) -> int:
        return (
            self.idle_expired
            + self.max_lifetime_expired
            + self.per_user_evicted
            + self.global_evicted
            + self.backend_orphans_reaped
        )


class SandboxReaper:
    """Periodic 60-second background reaper for ephemeral sandboxes (TRD §7.4).

    Enforces:
    - Idle timeout (default 20 minutes).
    - Hard max lifetime (default 120 minutes).
    - Per-user active sandbox cap (default 2).
    - Global active sandbox cap (default 200).
    - Backend-level orphan reconciliation via `SandboxManager.reap_expired()`.

    Supports optional `acquire_lock` / `release_lock` callbacks so `workbench-worker`
    can guard each pass with a PostgreSQL session advisory lock (`pg_try_advisory_lock`).
    """

    def __init__(
        self,
        manager: SandboxManager,
        session_store: SandboxSessionStore,
        config: SandboxConfig,
        *,
        interval_seconds: float = 60.0,
        acquire_lock: Callable[[], Awaitable[bool]] | None = None,
        release_lock: Callable[[], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._manager = manager
        self._store = session_store
        self._config = config
        self._interval_seconds = interval_seconds
        self._acquire_lock = acquire_lock
        self._release_lock = release_lock
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def run_once(self) -> ReaperStats:
        stats = ReaperStats()
        lock_acquired = False
        if self._acquire_lock is not None:
            lock_acquired = await self._acquire_lock()
            if not lock_acquired:
                stats.lock_skipped = True
                return stats

        try:
            now = self._clock()
            idle_delta = timedelta(minutes=self._config.idle_timeout_minutes)
            max_delta = timedelta(minutes=self._config.max_lifetime_minutes)

            active = await self._store.list_active()
            surviving: list[SandboxHandle] = []

            # 1. Enforce hard max lifetime & idle timeout.
            for handle in active:
                if now >= handle.max_expires_at or (now - handle.created_at) >= max_delta:
                    await self._safe_release(handle, reason="max_lifetime_expired")
                    stats.max_lifetime_expired += 1
                elif now >= handle.idle_expires_at or (now - handle.last_active_at) >= idle_delta:
                    await self._safe_release(handle, reason="idle_timeout")
                    stats.idle_expired += 1
                else:
                    surviving.append(handle)

            # 2. Enforce per-user cap (evict oldest least-recently-active first).
            by_user: dict[str, list[SandboxHandle]] = defaultdict(list)
            for handle in surviving:
                by_user[handle.user_subject].append(handle)

            after_user_cap: list[SandboxHandle] = []
            for user_handles in by_user.values():
                user_handles.sort(key=lambda h: (h.last_active_at, h.created_at))
                overflow = len(user_handles) - self._config.max_per_user
                if overflow > 0:
                    for victim in user_handles[:overflow]:
                        await self._safe_release(victim, reason="per_user_cap_evicted")
                        stats.per_user_evicted += 1
                    after_user_cap.extend(user_handles[overflow:])
                else:
                    after_user_cap.extend(user_handles)

            # 3. Enforce global cap (evict oldest least-recently-active first).
            if len(after_user_cap) > self._config.max_global:
                after_user_cap.sort(key=lambda h: (h.last_active_at, h.created_at))
                overflow = len(after_user_cap) - self._config.max_global
                for victim in after_user_cap[:overflow]:
                    await self._safe_release(victim, reason="global_cap_evicted")
                    stats.global_evicted += 1

            # 4. Backend-level orphan pod/claim/container reconciliation.
            stats.backend_orphans_reaped = await self._manager.reap_expired()
            return stats
        finally:
            if lock_acquired and self._release_lock is not None:
                await self._release_lock()

    async def _safe_release(self, handle: SandboxHandle, *, reason: str) -> None:
        try:
            await self._manager.release(handle)
            logger.info(
                "sandbox_reaped",
                sandbox_id=str(handle.sandbox_id),
                backend=handle.backend,
                reason=reason,
            )
        except Exception as exc:
            logger.warning(
                "sandbox_reap_release_failed",
                sandbox_id=str(handle.sandbox_id),
                backend=handle.backend,
                reason=reason,
                error=str(exc),
            )

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="workbench-sandbox-reaper")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except Exception as exc:
                logger.exception("sandbox_reaper_pass_failed", error=str(exc))
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval_seconds
                )
            except TimeoutError:
                continue
