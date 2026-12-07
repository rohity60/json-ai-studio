"""Close LiteLLM's cached HTTP clients instead of leaking them.

LiteLLM keeps one async client per (provider, key, base URL, event loop) in
``litellm.in_memory_llm_clients_cache`` for an hour, then drops it WITHOUT
closing it (on purpose: an in-flight request may still use it). Each client
wraps an aiohttp ``ClientSession``; when the dropped client is garbage
collected aiohttp logs ``ERROR asyncio ... Unclosed client session`` — prod
2026-12: 6 at once at the start of a turn after an idle hour.

``configure()`` (called once at import of the gateway) makes the cache
*retire* evicted clients instead of forgetting them; ``close_retired()``
(awaited before each LLM call) closes those retired longer than
``_GRACE_S`` ago, by when no request can still be using them. ``aclose()``
closes everything at shutdown.
"""

from __future__ import annotations

import inspect
import logging
import time
from typing import Any

import litellm

logger = logging.getLogger("json_ai_studio.llm_clients")

# Longer than any single LLM call (120 s timeout per call, streamed).
_GRACE_S = 15 * 60

_retired: list[tuple[float, Any]] = []
_configured_cache: Any = None


def _closable(value: Any) -> bool:
    return callable(getattr(value, "aclose", None)) or callable(
        getattr(value, "close", None)
    )


def _retire(value: Any) -> None:
    if value is not None and _closable(value):
        if not any(v is value for _, v in _retired):
            _retired.append((time.monotonic(), value))


def configure() -> None:
    """Hook LiteLLM's client cache so evicted clients are retired, not lost.
    Idempotent; re-hooks if LiteLLM's cache object was replaced."""
    global _configured_cache
    cache = getattr(litellm, "in_memory_llm_clients_cache", None)
    if cache is None or cache is _configured_cache:
        return
    remove_key = cache._remove_key
    set_cache = cache.set_cache

    def _remove_key_retiring(key: str) -> None:
        _retire(cache.cache_dict.get(key))
        remove_key(key)

    def _set_cache_retiring(key: str, value: Any, **kwargs: Any) -> Any:
        full_key = cache.update_cache_key_with_event_loop(key)
        old = cache.cache_dict.get(full_key)
        result = set_cache(key, value, **kwargs)
        if old is not None and old is not value:
            _retire(old)  # replaced in place: never evicted, never closed
        return result

    cache._remove_key = _remove_key_retiring
    cache.set_cache = _set_cache_retiring
    _configured_cache = cache


async def _close(value: Any) -> None:
    try:
        close = getattr(value, "aclose", None) or getattr(value, "close")
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception as exc:  # closing is best effort
        logger.debug("closing LLM client failed: %s", type(exc).__name__)


async def close_retired(now: float | None = None, grace_s: float = _GRACE_S) -> int:
    """Close clients retired more than ``grace_s`` ago; return how many."""
    now = time.monotonic() if now is None else now
    due = [v for t, v in _retired if now - t >= grace_s]
    if not due:
        return 0
    _retired[:] = [(t, v) for t, v in _retired if now - t < grace_s]
    for value in due:
        await _close(value)
    logger.info("closed %d evicted LLM client(s)", len(due))
    return len(due)


async def aclose() -> None:
    """Shutdown: close retired and still-cached clients."""
    for _, value in list(_retired):
        await _close(value)
    _retired.clear()
    try:
        from litellm.llms.custom_httpx.async_client_cleanup import (
            close_litellm_async_clients,
        )

        await close_litellm_async_clients()
    except Exception as exc:
        logger.debug("litellm client cleanup failed: %s", type(exc).__name__)
    cache = getattr(litellm, "in_memory_llm_clients_cache", None)
    for value in list(getattr(cache, "cache_dict", {}).values()):
        if _closable(value):
            await _close(value)
