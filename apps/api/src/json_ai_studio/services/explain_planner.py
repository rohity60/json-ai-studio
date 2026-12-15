"""What the explain call sends (prod 2026-12-14).

Explain used to send the whole document pretty-printed: a 235 KB Telegram
export cost 144,781 prompt tokens (15 shadow credits) in one click, and a
larger one would not fit the model's context at all. Same planning as a chat
turn (turn_planner): compact JSON inline when it fits the deployment budget
and LLM_INLINE_MAX_PROMPT_TOKENS, else the structural skeleton
(prompting.build_skeleton) plus a few records sampled evenly from the
document's dominant collection. The answer then starts with a note saying
what it is based on (`ExplainPlan.note`, written in code, not by the model).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from ..prompting import EXPLAIN_TEMPLATE, build_skeleton, is_skeleton_mode
from ..settings import get_settings
from . import deployment_budget as budget
from .job_packing import dominant_scope, resolve
from .turn_planner import turn_budget

logger = logging.getLogger("json_ai_studio.explain_planner")

# Sample counts tried in order until the prompt fits.
_SAMPLE_COUNTS = (8, 5, 3, 1, 0)
_SAMPLE_MAX_CHARS = 2_000
# Characters per token when only a character cap is known.
_CHARS_PER_TOKEN = 3


@dataclass
class ExplainPlan:
    mode: str  # "inline" | "sample"
    messages: list[dict[str, Any]]
    raw_estimate: int
    samples: int = 0
    note: str = ""  # prepended to the markdown answer ("" when inline)


def _compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def _messages(user: str) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": EXPLAIN_TEMPLATE},
        {"role": "user", "content": user},
    ]


def _samples(doc: Any, count: int) -> tuple[str, list[tuple[str, Any]]]:
    """(scope path, [(path, record)]) spread evenly over the dominant
    collection: first, last and between."""
    scope = dominant_scope(doc)
    node = resolve(doc, scope) if scope else None
    if isinstance(node, list):
        items = [(f"{scope}/{i}", v) for i, v in enumerate(node)]
    elif isinstance(node, dict):
        items = [
            (f"{scope}/{k.replace('~', '~0').replace('/', '~1')}", v)
            for k, v in node.items()
        ]
    else:
        return scope, []
    if count <= 0 or len(items) < 2:
        return scope, []
    if count >= len(items):
        return scope, items
    step = (len(items) - 1) / max(1, count - 1)
    picks = sorted({round(i * step) for i in range(count)})
    return scope, [items[i] for i in picks]


def _record_line(path: str, value: Any) -> str:
    text = _compact(value)
    if len(text) > _SAMPLE_MAX_CHARS:
        text = json.dumps(text[:_SAMPLE_MAX_CHARS] + "…(cut)", ensure_ascii=False)
    return f'{{"path": {json.dumps(path)}, "value": {text}}}'


def _sample_prompt(
    doc: Any, doc_kb: int, count: int, skeleton: str
) -> tuple[str, int, str]:
    scope, picked = _samples(doc, count)
    node = resolve(doc, scope) if scope else doc
    total = len(node) if isinstance(node, (list, dict)) else 0
    parts = [
        f"The JSON document is too large to send whole ({doc_kb} KB). Below is "
        "its STRUCTURAL SKELETON: every key that occurs, with sample values "
        "(long strings cut); each array shows one merged sample element and a "
        '"…+N more items" marker.'
    ]
    if picked:
        parts[0] += (
            f" After it come {len(picked)} SAMPLE RECORDS taken evenly from "
            f"{scope or 'the root'} ({total:,} records)."
        )
    parts[0] += (
        " Explain the document from these. You have NOT seen every record: "
        "do not state counts or facts about records you were not shown, "
        "except the item counts the skeleton gives."
    )
    parts.append("SKELETON:\n" + skeleton)
    if picked:
        parts.append(
            "SAMPLE RECORDS:\n" + "\n".join(_record_line(p, v) for p, v in picked)
        )
    return "\n\n".join(parts), len(picked), scope


def plan_explain(doc: Any, deployment: Any, litellm_model: str) -> ExplainPlan:
    settings = get_settings()
    key = budget.budget_key(deployment, litellm_model)
    compact = _compact(doc)
    inline = _messages("Here is the JSON to explain:\n" + compact)
    raw = budget.estimate_tokens(litellm_model, inline)

    limit = turn_budget(deployment, litellm_model)
    ceiling = settings.llm_inline_max_prompt_tokens
    if limit is None:
        fits = not is_skeleton_mode(doc)
        target = (
            min(ceiling, settings.llm_max_inline_chars // _CHARS_PER_TOKEN)
            if ceiling > 0
            else settings.llm_max_inline_chars // _CHARS_PER_TOKEN
        )
    else:
        target = min(limit, ceiling) if ceiling > 0 else limit
        fits = budget.calibrated(key, raw) <= target
    if fits:
        return ExplainPlan("inline", inline, raw)

    doc_kb = max(1, round(len(compact.encode("utf-8")) / 1024))
    skeleton = _compact(build_skeleton(doc))
    for count in _SAMPLE_COUNTS:
        user, got, scope = _sample_prompt(doc, doc_kb, count, skeleton)
        msgs = _messages(user)
        raw = budget.estimate_tokens(litellm_model, msgs)
        if budget.calibrated(key, raw) <= target or count == 0:
            break
    if budget.calibrated(key, raw) > target:
        # Even the bare skeleton is too large: cut it to what fits.
        room = max(1_000, target * _CHARS_PER_TOKEN - len(EXPLAIN_TEMPLATE) - 600)
        user, got, scope = _sample_prompt(
            doc, doc_kb, 0, skeleton[:room] + "…(skeleton cut)"
        )
        msgs = _messages(user)
        raw = budget.estimate_tokens(litellm_model, msgs)
    based_on = "the document's structure" + (
        f" and {got} sample record{'s' if got != 1 else ''} from {scope}" if got else ""
    )
    note = (
        f"_This explanation is based on {based_on}: at {doc_kb:,} KB the "
        "document is too large to send to the AI whole, so details of "
        "records not shown may be missing._\n\n"
    )
    logger.info(
        "explain plan mode=sample doc_kb=%d samples=%d est_tokens=%d target=%d",
        doc_kb,
        got,
        raw,
        target,
    )
    return ExplainPlan("sample", msgs, raw, got, note)
