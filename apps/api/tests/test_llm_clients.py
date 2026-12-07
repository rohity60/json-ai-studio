"""LiteLLM client cache eviction must close aiohttp sessions (prod
2026-12: 6× "Unclosed client session" at the start of a turn after an idle
hour — LiteLLM drops cached clients after 1 h without closing them)."""

from __future__ import annotations

import asyncio
import gc
import warnings

import litellm
import litellm.llms.openai.common_utils as openai_utils
import pytest
from aiohttp import web

from src.json_ai_studio import llm_clients


async def _fake_openai() -> web.AppRunner:
    async def handler(_req):
        return web.json_response(
            {
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8799).start()
    return runner


async def _calls_across_evictions(n: int) -> None:
    for _ in range(n):
        await litellm.acompletion(
            model="openai/m",
            api_base="http://127.0.0.1:8799/v1",
            api_key="k",
            messages=[{"role": "user", "content": "x"}],
            num_retries=0,
        )
        await asyncio.sleep(0.3)  # > TTL: the cached client is evicted
        gc.collect()


def _run(fixed: bool, monkeypatch) -> list[str]:
    monkeypatch.setattr(openai_utils, "_DEFAULT_TTL_FOR_HTTPX_CLIENTS", 0.1)
    unclosed: list[str] = []

    async def main() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(
            lambda _l, ctx: unclosed.append(str(ctx.get("message")))
        )
        runner = await _fake_openai()
        try:
            await _calls_across_evictions(3)
            if fixed:
                await llm_clients.close_retired(grace_s=0)
            await llm_clients.aclose()  # the still-cached client, both cases
            gc.collect()
        finally:
            await runner.cleanup()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        asyncio.run(main())
        gc.collect()
    unclosed += [
        str(w.message) for w in caught if "Unclosed client session" in str(w.message)
    ]
    return [m for m in unclosed if "Unclosed client session" in m]


@pytest.fixture
def fresh_cache(monkeypatch):
    from litellm.caching.llm_caching_handler import LLMClientCache

    monkeypatch.setattr(litellm, "in_memory_llm_clients_cache", LLMClientCache())
    monkeypatch.setattr(llm_clients, "_configured_cache", None)
    monkeypatch.setattr(llm_clients, "_retired", [])


def test_unhooked_cache_leaks_sessions(fresh_cache, monkeypatch):
    """Documents the LiteLLM behaviour the hook exists for."""
    assert _run(fixed=False, monkeypatch=monkeypatch)


def test_evicted_clients_are_closed(fresh_cache, monkeypatch):
    llm_clients.configure()
    assert _run(fixed=True, monkeypatch=monkeypatch) == []


def test_close_retired_respects_grace():
    closed = []

    class Client:
        async def aclose(self):
            closed.append(self)

    llm_clients._retired[:] = [(100.0, Client()), (900.0, Client())]
    assert asyncio.run(llm_clients.close_retired(now=1000.0, grace_s=600)) == 1
    assert len(closed) == 1 and len(llm_clients._retired) == 1
    llm_clients._retired.clear()


def test_replaced_cache_entry_is_retired(fresh_cache):
    llm_clients.configure()
    llm_clients.configure()  # idempotent

    class Client:
        async def aclose(self):
            pass

    old, new = Client(), Client()
    cache = litellm.in_memory_llm_clients_cache
    cache.set_cache("k", old, ttl=3600)
    cache.set_cache("k", new, ttl=3600)
    assert [v for _, v in llm_clients._retired] == [old]
    cache.set_cache("k", new, ttl=3600)  # same object: nothing retired
    assert len(llm_clients._retired) == 1
