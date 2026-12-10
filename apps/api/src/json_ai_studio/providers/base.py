"""Deployment provider interface (ADR-0016).

Each LLM backend is a DeploymentProvider subclass, one file per provider
in this package. The class owns the endpoint, credential seam, litellm
model prefix, pricing, and translation of generic tunables (reasoning)
into backend-specific params. deployments.yaml holds per-deployment
tunables (enabled, models, base_model, reasoning); secrets and endpoint
overrides resolve through pydantic Settings (settings.py) — never raw
os.environ.
"""

from __future__ import annotations

import logging
from abc import ABC
from typing import Any, ClassVar

from ..settings import Settings
from .policy import DeploymentPolicy

_logger = logging.getLogger("json_ai_studio.providers")


class DeploymentProvider(ABC):
    """One LLM backend. Subclasses set the class-level contract below.

    To add a provider: subclass this in a new file, register the class in
    providers/__init__.py PROVIDER_CLASSES, and add a matching entry to
    config/deployments.yaml.
    """

    # --- subclass contract -------------------------------------------------
    # Registry key; must match the deployments.yaml entry name.
    name: ClassVar[str]
    # litellm provider prefix, must end with "/" (e.g. "gemini/").
    model_prefix: ClassVar[str]
    # Settings field holding the API key (e.g. "google_ai_studio_api_key").
    # None = keyless backend. A required-but-missing key disables the
    # deployment at load time (warning, not an error).
    api_key_setting: ClassVar[str | None] = None
    # Fixed endpoint. Subclasses with env-driven endpoints override
    # _resolve_base_url() instead.
    default_base_url: ClassVar[str] = ""
    # model -> (prompt, completion) USD per 1K tokens. Unprefixed model
    # names. Unknown models cost (0.0, 0.0).
    PRICING: ClassVar[dict[str, tuple[float, float]]] = {}

    def __init__(self, cfg: dict[str, Any], settings: Settings) -> None:
        """Resolve instance state from a deployments.yaml entry + Settings."""
        if not self.model_prefix.endswith("/"):
            raise ValueError(f"model_prefix for {self.name} must end with /")

        self.models: list[str] = list(cfg.get("models") or [])
        if not self.models:
            raise ValueError(f"models list for {self.name} must not be empty")

        self.base_model: str = str(cfg.get("base_model", ""))
        if self.base_model not in self.models:
            raise ValueError(
                f"base_model for {self.name} must be one of its models "
                f"{self.models}, got: {self.base_model!r}"
            )

        # Generic reasoning level from yaml ("none", "minimal", "low", ...).
        # None = deployment says nothing about reasoning; no params sent.
        # completion_params() translates it into backend-specific kwargs.
        raw_reasoning = cfg.get("reasoning")
        self.reasoning: str | None = (
            str(raw_reasoning) if raw_reasoning is not None else None
        )

        # Whether this backend honors a per-request thinking override (the
        # UI on/off switch). False = the override is ignored so we never send
        # a reasoning param the backend rejects (e.g. OpenRouter's free Gemma
        # 400s on reasoning_effort). The deployment's own `reasoning` default
        # still applies regardless of this flag.
        self.supports_thinking: bool = bool(cfg.get("supports_thinking", False))
        # Native function calling verified for this backend (ADR-0024). A
        # config flag, not litellm.supports_function_calling: LiteLLM's
        # registry does not know local Ollama models.
        self.supports_tools: bool = bool(cfg.get("supports_tools", False))
        # Stream tool rounds by default; opt out only for backends where
        # streamed tool calls are proven broken.
        self.tool_streaming: bool = bool(cfg.get("tool_streaming", True))
        # Provider input-token budget per model per minute (ADR-0025), e.g.
        # Google free tier 16k. None = no deployment budget. context_tokens
        # overrides the model window when LiteLLM does not know it.
        tpm = cfg.get("tpm_input_limit")
        self.tpm_input_limit: int | None = int(tpm) if tpm else None
        ctx = cfg.get("context_tokens")
        self.context_tokens: int | None = int(ctx) if ctx else None
        # Minimum seconds between call starts on this deployment, across all
        # turns and users (ADR-0025). 0 = no pacing.
        self.min_call_interval_s: float = float(cfg.get("min_call_interval_s") or 0)
        # Shadow price for models the provider bills at $0 (free tiers):
        # (prompt, completion) USD per 1K tokens, from yaml `shadow_pricing`
        # given per 1M tokens. Lets free-model turns report what they would
        # have cost (token tracking, pricing decisions). None = no shadow.
        self.shadow_pricing: tuple[float, float] | None = _parse_shadow_pricing(
            self.name, cfg.get("shadow_pricing")
        )
        # Provider facts + retry caps (PRD B B-19): `policy:` block, Settings
        # defaults for anything omitted.
        self.policy: DeploymentPolicy = DeploymentPolicy.from_config(
            cfg.get("policy"), settings
        )

        # Empty base_url = endpoint env var not set -> deployment disabled
        # (warning, not an error). Non-empty must be a valid http(s) URL.
        self.base_url: str = self._resolve_base_url(cfg, settings) or ""
        if self.base_url and not self.base_url.startswith(("http://", "https://")):
            raise ValueError(
                f"Invalid base_url for {self.name}: must start with "
                "http:// or https://"
            )

        self.api_key: str = self._resolve_api_key(settings)
        self.enabled: bool = bool(cfg.get("enabled", False))
        if not self.base_url:
            _logger.warning(
                "Missing base_url for deployment %s (disabled); "
                "set its endpoint env var",
                self.name,
            )
            self.enabled = False
        if self.api_key_setting and not self.api_key:
            _logger.warning(
                "Missing setting: %s (deployment %s disabled)",
                self.api_key_setting,
                self.name,
            )
            self.enabled = False

        # base_url and model list are safe to log; the API key never is.
        _logger.debug(
            "provider initialized name=%s base_url=%s enabled=%s base_model=%s "
            "models=%s reasoning=%s api_key_present=%s",
            self.name,
            self.base_url or "<none>",
            self.enabled,
            self.base_model,
            self.models,
            self.reasoning,
            bool(self.api_key),
        )

    # --- overridable resolution seams ---------------------------------------

    def _resolve_base_url(self, cfg: dict[str, Any], settings: Settings) -> str:
        """Endpoint URL. Default: the class constant."""
        return self.default_base_url

    def _resolve_api_key(self, settings: Settings) -> str:
        """Credential from Settings. Empty string when keyless or unset."""
        if not self.api_key_setting:
            return ""
        return getattr(settings, self.api_key_setting, None) or ""

    def resolve_reasoning(self, reasoning: str | None) -> str | None:
        """Effective reasoning level for one call.

        `reasoning` is the per-request override (from the UI thinking
        switch); None means "no override, use the deployment default".
        The override is honored only when the backend supports_thinking,
        so unsupported backends never receive a param they reject.
        """
        if reasoning is not None and self.supports_thinking:
            return reasoning
        return self.reasoning

    def completion_params(
        self, model: str, reasoning: str | None = None
    ) -> dict[str, Any]:
        """Extra litellm kwargs for a completion on this backend.

        Translates the effective `reasoning` level into backend params.
        Default: OpenAI-style reasoning_effort. Override for backends with
        different controls (e.g. Google's generationConfig.thinkingConfig).
        """
        level = self.resolve_reasoning(reasoning)
        if level is None or level.lower() == "none":
            return {}
        return {"reasoning_effort": level}

    # --- shared behavior -----------------------------------------------------

    def tool_litellm_model(self, litellm_model: str) -> str:
        """LiteLLM model id for tool-calling rounds (ADR-0024). Default: same
        as for chat; override when the backend needs another route."""
        return litellm_model

    def litellm_model(self, model: str) -> str:
        """Fully-prefixed model id for litellm."""
        if model.startswith(self.model_prefix):
            return model
        return f"{self.model_prefix}{model}"

    def pricing(self, model: str) -> tuple[float, float]:
        """(prompt, completion) USD per 1K tokens; (0.0, 0.0) if unknown."""
        if model.startswith(self.model_prefix):
            model = model[len(self.model_prefix) :]
        return self.PRICING.get(model, (0.0, 0.0))

    def shadow_cost(
        self, model: str, prompt_tokens: int, completion_tokens: int
    ) -> float:
        """USD this call would cost at the shadow price; 0.0 when the model
        has a real (non-zero) price or the deployment sets no shadow price."""
        if self.shadow_pricing is None or any(self.pricing(model)):
            return 0.0
        prompt_rate, completion_rate = self.shadow_pricing
        return round(
            (prompt_tokens * prompt_rate + completion_tokens * completion_rate) / 1000,
            6,
        )


def _parse_shadow_pricing(name: str, raw: Any) -> tuple[float, float] | None:
    """yaml `shadow_pricing: {prompt_per_1m, completion_per_1m}` (USD per 1M
    tokens) -> (prompt, completion) USD per 1K tokens, or None if absent."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(
            f"shadow_pricing for {name} must be a mapping with "
            "prompt_per_1m and completion_per_1m"
        )
    try:
        prompt = float(raw["prompt_per_1m"])
        completion = float(raw["completion_per_1m"])
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(
            f"shadow_pricing for {name} needs numeric prompt_per_1m and "
            "completion_per_1m"
        ) from e
    if prompt < 0 or completion < 0:
        raise ValueError(f"shadow_pricing for {name} must not be negative")
    return (prompt / 1000, completion / 1000)
