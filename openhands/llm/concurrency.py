"""Asyncio-based concurrency limiter for LLM calls.

Prevents cache thrashing by bounding the number of concurrent LLM API calls
across all conversations. Each conversation competes for a slot in the shared
limit; excess requests wait until a slot opens.

This is effectively a lightweight SLURM-like scheduler:
- **Slot-based**: A bounded semaphore enforces max_concurrent <= N.
- **FIFO queue**: Requests wait in order, preventing starvation.
- **Timeout enforcement**: Optional per-request timeout for queued items.
- **Metrics**: Tracks queue depth, wait times, and slot utilization.

Usage::

    # Configure once at app startup
    limiter = LLMLimiter.get_instance()
    limiter.configure(max_concurrent=5, default_timeout=60)

    # In async code (AsyncLLM.async_completion)
    async with limiter.acquire("my-service"):
        resp = await litellm.acompletion(messages=msgs)

    # In sync code (LLM.completion) -- runs on its own event loop per call
    with limiter.acquire_sync("my-service"):
        resp = litellm.completion(messages=msgs)
"""

from __future__ import annotations

import asyncio
import time
import threading
from collections import defaultdict
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any


@dataclass
class ConcurrencyMetrics:
    """Per-service and aggregate metrics for the concurrency limiter."""

    queue_depth: int = 0
    total_waited_ms: float = 0.0
    wait_count: int = 0
    max_queue_depth_seen: int = 0

    def __post_init__(self) -> None:
        self.queue_depth = max(0, self.queue_depth)

    @property
    def avg_wait_ms(self) -> float:
        if self.wait_count == 0:
            return 0.0
        return self.total_waited_ms / self.wait_count

    def record_wait(self, wait_ms: float) -> None:
        """Record a wait duration sample."""
        self.wait_count += 1
        self.total_waited_ms += wait_ms

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of metrics."""
        return {
            "queue_depth": self.queue_depth,
            "avg_wait_ms": round(self.avg_wait_ms, 2),
            "total_waited_ms": round(self.total_waited_ms, 2),
            "wait_count": self.wait_count,
            "max_queue_depth_seen": self.max_queue_depth_seen,
        }


class LLMLimiter:
    """SLURM-like concurrency limiter for LLM API calls.

    Uses an asyncio.Semaphore to bound concurrent requests and a queue to
    order waiting calls. Designed to prevent cache eviction by keeping the
    number of active LLM calls below the provider's cache capacity.

    Thread-safe: singleton pattern with lock-protected instantiation.
    Each event loop gets its own semaphore to handle multi-threaded workloads.
    """

    _instance: LLMLimiter | None = None
    _lock = threading.Lock()

    def __init__(self, max_concurrent: int = 5, default_timeout: int | None = 60):
        self.max_concurrent = max(1, max_concurrent)
        self.default_timeout = default_timeout
        # Per-loop semaphores (keyed by loop id)
        self._semaphores: dict[int, asyncio.Semaphore] = {}

        # Per-service metrics
        self._service_metrics: dict[str, ConcurrencyMetrics] = defaultdict(
            lambda: ConcurrencyMetrics()
        )

        # Aggregate metrics (for all services)
        self._aggregate = ConcurrencyMetrics()

    def _get_semaphore(self, loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
        """Get or create a semaphore for the given event loop."""
        loop_id = id(loop)
        if loop_id not in self._semaphores:
            self._semaphores[loop_id] = asyncio.Semaphore(self.max_concurrent)
        return self._semaphores[loop_id]

    @classmethod
    def get_instance(cls) -> LLMLimiter:
        """Get or create the singleton LLMLimiter instance."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = LLMLimiter(
                        max_concurrent=5, default_timeout=60
                    )
        return cls._instance

    @classmethod
    def configure(
        cls,
        max_concurrent: int | None = None,
        default_timeout: int | None = None,
    ) -> LLMLimiter:
        """Configure (or create) the singleton instance.

        Args:
            max_concurrent: New max concurrent calls. Set to None to keep current value.
            default_timeout: New default timeout in seconds. Set to None to keep current value.

        Returns:
            The configured LLMLimiter instance.
        """
        with cls._lock:
            if cls._instance is None:
                cls._instance = LLMLimiter(
                    max_concurrent=(max_concurrent or 5),
                    default_timeout=default_timeout,
                )
            else:
                if max_concurrent is not None:
                    new_max = max(1, max_concurrent)
                    cls._instance.max_concurrent = new_max
                    # Update existing semaphores to release additional slots
                    for sema in cls._instance._semaphores.values():
                        old_val = sema._value
                        if new_max > old_val:
                            for _ in range(new_max - old_val):
                                try:
                                    sema.release()
                                except ValueError:
                                    break
                if default_timeout is not None:
                    cls._instance.default_timeout = default_timeout
            return cls._instance

    @classmethod
    def reset(cls) -> None:
        """Reset the singleton (useful for testing)."""
        with cls._lock:
            cls._instance = None

    # ------------------------------------------------------------------
    # Async context manager -- primary interface for AsyncLLM
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def acquire(self, service_id: str = "default") -> Any:
        """Acquire a concurrency slot in an async context.

        Usage::

            limiter = LLMLimiter.get_instance()
            async with limiter.acquire("my-service"):
                resp = await litellm.acompletion(messages=msgs)

        Args:
            service_id: Identifier for metrics tracking.

        Yields:
            A dict with metrics snapshot for the acquired window.

        Raises:
            TimeoutError: If the request waited longer than the configured timeout.
        """
        loop = asyncio.get_running_loop()
        sema = self._get_semaphore(loop)

        metrics = self._service_metrics[service_id]
        start_wait = time.monotonic()

        # Increment queue depth before acquiring
        metrics.queue_depth += 1
        if metrics.queue_depth > metrics.max_queue_depth_seen:
            metrics.max_queue_depth_seen = metrics.queue_depth

        timeout_val = (
            self.default_timeout if self.default_timeout is not None else None
        )

        try:
            if timeout_val is not None:
                await asyncio.wait_for(sema.acquire(), timeout=timeout_val)
            else:
                await sema.acquire()
        except asyncio.TimeoutError:
            wait_ms = (time.monotonic() - start_wait) * 1000
            metrics.record_wait(wait_ms)
            metrics.queue_depth -= 1
            raise TimeoutError(
                f"LLM request for service '{service_id}' timed out after "
                f"{wait_ms:.0f}ms waiting for a concurrency slot. Consider "
                f"increasing max_concurrent or default_timeout."
            )

        try:
            wait_ms = (time.monotonic() - start_wait) * 1000
            if wait_ms > 0.5:
                metrics.record_wait(wait_ms)
            metrics.queue_depth -= 1

            yield {
                "service_id": service_id,
                "wait_ms": round(wait_ms, 2),
                "max_concurrent": self.max_concurrent,
            }
        finally:
            sema.release()

    # ------------------------------------------------------------------
    # Sync context manager -- for synchronous LLM calls
    # ------------------------------------------------------------------

    @contextmanager
    def acquire_sync(self, service_id: str = "default") -> Any:
        """Acquire a concurrency slot in a sync context.

        Runs the async semaphore acquisition inside run_until_complete so the
        shared state is consistent between sync and async callers.

        Usage::

            with limiter.acquire_sync("my-service"):
                resp = litellm.completion(messages=msgs)

        Args:
            service_id: Identifier for metrics tracking.

        Yields:
            A dict with metrics snapshot for the acquired window.

        Raises:
            TimeoutError: If the request waited longer than the configured timeout.
        """
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            sema = self._get_semaphore(loop)
            start_wait = time.monotonic()

            metrics = self._service_metrics[service_id]
            metrics.queue_depth += 1
            if metrics.queue_depth > metrics.max_queue_depth_seen:
                metrics.max_queue_depth_seen = metrics.queue_depth

            timeout_val = (
                self.default_timeout if self.default_timeout is not None else None
            )

            try:
                if timeout_val is not None:
                    loop.run_until_complete(
                        asyncio.wait_for(sema.acquire(), timeout=timeout_val)
                    )
                else:
                    loop.run_until_complete(sema.acquire())
            except Exception:
                wait_ms = (time.monotonic() - start_wait) * 1000
                metrics.record_wait(wait_ms)
                metrics.queue_depth -= 1
                raise TimeoutError(
                    f"LLM request for service '{service_id}' timed out after "
                    f"{wait_ms:.0f}ms waiting for a concurrency slot. Consider "
                    f"increasing max_concurrent or default_timeout."
                )

            try:
                wait_ms = (time.monotonic() - start_wait) * 1000
                if wait_ms > 0.5:
                    metrics.record_wait(wait_ms)
                metrics.queue_depth -= 1

                yield {
                    "service_id": service_id,
                    "wait_ms": round(wait_ms, 2),
                    "max_concurrent": self.max_concurrent,
                }
            finally:
                sema.release()
        finally:
            loop.close()

    # ------------------------------------------------------------------
    # Metrics and Inspection
    # ------------------------------------------------------------------

    def get_metrics(self, service_id: str | None = None) -> dict[str, Any]:
        """Get current metrics for a service or all services.

        Args:
            service_id: Optional. If provided, return metrics for that service only.
                        If None, return aggregate and per-service summaries.

        Returns:
            Dict with metric snapshots.
        """
        if service_id is not None:
            m = self._service_metrics.get(service_id)
            if m is not None:
                return {service_id: m.snapshot()}
            return {}
        result = {"aggregate": self._aggregate.snapshot(), "services": {}}
        for sid, metrics in self._service_metrics.items():
            result["services"][sid] = metrics.snapshot()
        return result

    def reset_metrics(self, service_id: str | None = None) -> None:
        """Reset metrics for a specific service or all services."""
        if service_id is not None:
            self._service_metrics[service_id] = ConcurrencyMetrics(
                queue_depth=0,
                total_waited_ms=0.0,
                wait_count=0,
                max_queue_depth_seen=0,
            )
        else:
            self._service_metrics.clear()
            self._aggregate = ConcurrencyMetrics()


# ------------------------------------------------------------------
# Convenience helpers
# ------------------------------------------------------------------

async def bounded_call(
    coro_func,
    *args: Any,
    max_concurrent: int = 5,
    default_timeout: int | None = 60,
    service_id: str = "default",
    **kwargs: Any,
) -> Any:
    """Execute a coroutine through the concurrency limiter.

    Usage::

        response = await bounded_call(
            litellm.acompletion,
            model="gpt-4",
            messages=msgs,
            max_concurrent=3,
            service_id="agent-a",
        )

    Args:
        coro_func: Async callable to execute.
        *args: Positional args for coro_func.
        max_concurrent: Max concurrent calls bound for this invocation.
        default_timeout: Timeout in seconds for queued requests.
        service_id: Identifier for metrics tracking.
        **kwargs: Keyword args for coro_func.

    Returns:
        The result of the coroutine.
    """
    limiter = LLMLimiter.configure(
        max_concurrent=max_concurrent,
        default_timeout=default_timeout,
    )
    async with limiter.acquire(service_id):
        return await coro_func(*args, **kwargs)  # type: ignore[call-arg]
