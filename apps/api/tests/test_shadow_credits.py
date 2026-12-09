"""Shadow credits: free models report what a call would have cost
(deployments.yaml `shadow_pricing`), charged only with SHADOW_CREDITS_ENFORCE."""

from __future__ import annotations

import json

import pytest

from src.json_ai_studio.deployment import DeploymentRegistry
from src.json_ai_studio.gateway import GatewayService
from src.json_ai_studio.providers.nvidia_nim import NvidiaNimProvider
from src.json_ai_studio.providers.ollama import OllamaProvider
from src.json_ai_studio.settings import get_settings

MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"


def _nim(shadow=None) -> NvidiaNimProvider:
    cfg = {"enabled": True, "base_model": MODEL, "models": [MODEL]}
    if shadow is not None:
        cfg["shadow_pricing"] = shadow
    return NvidiaNimProvider(cfg, get_settings())


SHADOW = {"prompt_per_1m": 0.10, "completion_per_1m": 0.50}


def test_shadow_cost_from_per_million_rates():
    p = _nim(SHADOW)
    # 110,342 in + 7,871 out (prod turn 2026-12-07): $0.011034 + $0.003936
    assert p.shadow_cost(MODEL, 110_342, 7_871) == pytest.approx(0.01497, abs=1e-6)
    assert p.shadow_cost("nvidia_nim/" + MODEL, 1_000_000, 0) == pytest.approx(0.10)


def test_no_shadow_without_config():
    assert _nim().shadow_cost(MODEL, 100_000, 10_000) == 0.0


def test_no_shadow_for_paid_models():
    p = OllamaProvider(
        {
            "enabled": True,
            "base_model": "gemma4:12b",
            "models": ["gemma4:12b"],
            "shadow_pricing": SHADOW,
        },
        get_settings(),
    )
    # gemma4:12b has a real PRICING entry → real cost wins, no shadow.
    assert p.shadow_cost("gemma4:12b", 100_000, 10_000) == 0.0


@pytest.mark.parametrize(
    "bad",
    [
        "0.1",
        {"prompt_per_1m": 0.1},
        {"prompt_per_1m": "x", "completion_per_1m": 1},
        {"prompt_per_1m": -1, "completion_per_1m": 1},
    ],
)
def test_bad_shadow_config_rejected(bad):
    with pytest.raises(ValueError, match="shadow_pricing"):
        _nim(bad)


def test_charge_tracks_only_by_default():
    charge = GatewayService._charge(0.0, 110_342, 7_871, MODEL, _nim(SHADOW))
    assert charge["credits_used"] == 0.0
    assert charge["shadow_cost_usd"] == pytest.approx(0.01497, abs=1e-6)
    assert charge["shadow_credits"] == pytest.approx(14.97, abs=1e-3)


def test_charge_enforced_counts_shadow(monkeypatch):
    monkeypatch.setenv("SHADOW_CREDITS_ENFORCE", "true")
    get_settings.cache_clear()
    charge = GatewayService._charge(0.0, 110_342, 7_871, MODEL, _nim(SHADOW))
    assert charge["credits_used"] == charge["shadow_credits"] > 0


def test_charge_paid_call_has_no_shadow(monkeypatch):
    monkeypatch.setenv("SHADOW_CREDITS_ENFORCE", "true")
    get_settings.cache_clear()
    charge = GatewayService._charge(0.005, 1_000, 100, MODEL, _nim(SHADOW))
    assert charge == {
        "credits_used": 5.0,
        "shadow_cost_usd": 0.0,
        "shadow_credits": 0.0,
    }


def test_repo_config_prices_nvidia_nim():
    """deployments.yaml parses and gives the default deployment a shadow price."""
    DeploymentRegistry.reload()
    nim = next(
        (d for d in DeploymentRegistry.list_deployments() if d.name == "nvidia_nim"),
        None,
    )
    if nim is None:  # disabled without NVIDIA_NIM_API_KEY → not listed
        pytest.skip("nvidia_nim not loaded in this environment")
    assert nim.shadow_pricing == pytest.approx((0.0001, 0.0005))


# ---------------------------------------------------------------------------
# Per-turn usage: SSE `usage` event → stored ChatTurn.usage
# ---------------------------------------------------------------------------

from src.json_ai_studio.services import chat_history_service as history  # noqa: E402

from tests.test_chat_history import (  # noqa: E402,F401  (fixtures)
    chat,
    client,
    get_history,
    session_id,
)

USAGE_EVENT = {
    "cost_usd": 0.0,
    "credits_used": 0.0,
    "shadow_cost_usd": 0.014968,
    "shadow_credits": 14.968,
    "model": MODEL,
    "provider": "nvidia_nim",
    "tokens": {"prompt": 110_342, "completion": 7_871, "total": 118_213},
}


def test_add_usage_sums_attempts():
    turn: dict = {}
    history.add_usage(turn, USAGE_EVENT)
    history.add_usage(turn, USAGE_EVENT)  # a resumed turn's second call
    assert turn["usage"] == {
        "model": MODEL,
        "prompt_tokens": 220_684,
        "completion_tokens": 15_742,
        "cost_usd": 0.0,
        "credits_used": 0.0,
        "shadow_cost_usd": 0.029936,
        "shadow_credits": 29.936,
    }
    history.add_usage(turn, None)  # no event → unchanged
    assert turn["usage"]["prompt_tokens"] == 220_684


def test_chat_turn_stores_usage(monkeypatch, client, session_id):
    async def invoke(*_a, **_kw):
        reply = {
            "diffs": [
                {
                    "path": "/flags/darkMode/rollout",
                    "operation": "modify",
                    "old_value": 100,
                    "new_value": 50,
                }
            ],
            "explanation": "Halved dark mode rollout.",
        }
        yield "event: thinking\ndata: " + json.dumps(
            {"text": json.dumps(reply)}
        ) + "\n\n"
        yield "event: usage\ndata: " + json.dumps(USAGE_EVENT) + "\n\n"

    monkeypatch.setattr(GatewayService, "invoke", staticmethod(invoke))
    events = chat(client, session_id, "halve dark mode rollout")
    names = [e for e, _ in events]
    assert names.index("usage") < names.index("complete")
    usage = next(p for e, p in events if e == "usage")
    assert usage["shadow_credits"] == 14.968

    assistant = [t for t in get_history(client, session_id) if t["role"] == "assistant"]
    assert assistant[-1]["usage"]["shadow_credits"] == 14.968
    assert assistant[-1]["usage"]["prompt_tokens"] == 110_342
    user = [t for t in get_history(client, session_id) if t["role"] == "user"]
    assert user[-1].get("usage") is None
