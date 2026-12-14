"""Chat history: turn storage, diff status lifecycle, LLM replay.

The session's ``conversation_history`` is server-authoritative. Each chat
turn stores a user turn and an assistant turn; assistant diffs carry a
``status`` (pending -> accepted | rejected, or failed) that accept/reject
endpoints update in place. On the next chat call the recent turns are
replayed to the LLM in the model's own output format, with statuses, so
follow-ups ("do it for all such elements", "try again but smaller")
resolve against what actually happened to earlier proposals.

Budgeting uses LiteLLM's token helpers (no memory framework): whole
user/assistant pairs are dropped oldest-first until the history fits.
"""

from __future__ import annotations

import json
import logging
import re
from difflib import SequenceMatcher
from typing import Any, Iterable
from uuid import uuid4

import litellm

from ..db.session_store import store
from ..settings import get_settings
from . import turn_trace
from .errors import ConflictError
from .session_service import get_session, now_iso

logger = logging.getLogger("json_ai_studio.chat_history")

TERMINAL_STATUSES = frozenset({"accepted", "rejected", "failed"})


# -- Storage ---------------------------------------------------------------


def _history(session: dict[str, Any]) -> list[dict[str, Any]]:
    return session.setdefault("conversation_history", [])


def make_turn(
    role: str,
    content: str,
    *,
    diffs: list[dict[str, Any]] | None = None,
    kind: str = "message",
    status: str | None = None,
    error_code: str | None = None,
) -> dict[str, Any]:
    turn: dict[str, Any] = {
        "id": uuid4().hex,
        "role": role,
        "kind": kind,
        "content": content,
        "diffs": diffs,
        "created_at": now_iso(),
    }
    if status is not None:
        # failed / interrupted assistant turns (ADR-0028)
        turn["status"] = status
        turn["error_code"] = error_code
    return turn


def add_usage(turn: dict[str, Any], event: dict[str, Any] | None) -> None:
    """Add one SSE `usage` event (gateway._make_usage_event) to a turn's
    `usage` (ChatTurn.usage): tokens, real cost and shadow cost summed, so a
    resumed turn shows what all its calls cost together."""
    if not event:
        return
    tokens = event.get("tokens") or {}
    usage = turn.setdefault(
        "usage",
        {
            "model": None,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_usd": 0.0,
            "credits_used": 0.0,
            "shadow_cost_usd": 0.0,
            "shadow_credits": 0.0,
        },
    )
    usage["model"] = event.get("model") or usage.get("model")
    usage["prompt_tokens"] += int(tokens.get("prompt") or 0)
    usage["completion_tokens"] += int(tokens.get("completion") or 0)
    for key, digits in (
        ("cost_usd", 6),
        ("credits_used", 3),
        ("shadow_cost_usd", 6),
        ("shadow_credits", 3),
    ):
        usage[key] = round(usage[key] + float(event.get(key) or 0), digits)


def append_turns(session: dict[str, Any], *turns: dict[str, Any]) -> None:
    """Append turns and prune the oldest beyond the stored-turn cap."""
    history = _history(session)
    history.extend(turns)
    cap = get_settings().chat_history_max_stored_turns
    if len(history) > cap:
        del history[: len(history) - cap]


def append_boundary(session: dict[str, Any], content: str) -> dict[str, Any]:
    turn = make_turn("assistant", content, kind="boundary")
    append_turns(session, turn)
    return turn


def iter_diffs(session: dict[str, Any]) -> Iterable[dict[str, Any]]:
    for turn in _history(session):
        for diff in turn.get("diffs") or []:
            yield diff


def find_diff(session: dict[str, Any], diff_id: str) -> dict[str, Any] | None:
    for turn in reversed(_history(session)):
        for diff in turn.get("diffs") or []:
            if diff.get("id") == diff_id:
                return diff
    return None


def pending_diffs(session: dict[str, Any]) -> list[dict[str, Any]]:
    return [d for d in iter_diffs(session) if d.get("status", "pending") == "pending"]


def mark_all_pending(session: dict[str, Any], status: str) -> int:
    """Move every pending diff to ``status``; return how many changed."""
    changed = pending_diffs(session)
    for diff in changed:
        diff["status"] = status
    return len(changed)


def diff_ids_with_status(session: dict[str, Any], status: str) -> list[str]:
    return [d.get("id", "") for d in iter_diffs(session) if d.get("status") == status]


async def clear_chat(session_id: str) -> None:
    """Drop the chat thread. Refused while diffs are pending: their ids
    would vanish and they could no longer be accepted/rejected singly."""
    session = await get_session(session_id)
    pending = pending_diffs(session)
    if pending:
        raise ConflictError(
            f"{len(pending)} pending change(s); accept or reject them first"
        )
    session["conversation_history"] = []
    turn_trace.drop_all(session)
    session["updated_at"] = now_iso()
    await store.save_session(session)
    logger.info("chat cleared session=%s", session_id)


# -- LLM replay ------------------------------------------------------------


# Prod 2026-11-25 (live eval text_edits/after_edit): a bare "…(truncated)" on
# an earlier turn's old_value made the model believe the CURRENT value was
# truncated too, so it refused to translate the whole prompt.
HISTORY_CUT = "…(shortened in history only; full value in the CURRENT WORKING JSON)"


def _compact_value(value: Any, max_chars: int) -> Any:
    """Return value as-is when small, else a truncated JSON string."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return value
    return text[:max_chars] + HISTORY_CUT


def _assistant_payload(turn: dict[str, Any]) -> str:
    """Serialise an assistant turn in the model's own output contract.

    old_value is kept (compacted): it carries the change's *condition*
    ("99 -> 60"), which "do it for all" follow-ups generalise from. The
    prompt's H1 rule still forces fresh values from the CURRENT WORKING JSON.
    """
    settings = get_settings()
    diffs = turn.get("diffs") or []
    cap = settings.chat_history_max_diffs_per_turn
    out: list[dict[str, Any]] = []
    for diff in diffs[:cap]:
        entry: dict[str, Any] = {
            "path": diff.get("path", ""),
            "operation": diff.get("operation", ""),
            "old_value": _compact_value(
                diff.get("old_value"), settings.chat_history_value_max_chars
            ),
            "new_value": _compact_value(
                diff.get("new_value"), settings.chat_history_value_max_chars
            ),
            "status": diff.get("status", "pending"),
        }
        if diff.get("status") == "failed" and diff.get("failure_reason"):
            entry["failure_reason"] = diff["failure_reason"]
        out.append(entry)
    if len(diffs) > cap:
        rest = diffs[cap:]
        counts: dict[str, int] = {}
        for diff in rest:
            status = diff.get("status", "pending")
            counts[status] = counts.get(status, 0) + 1
        summary = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
        out.append({"note": f"…and {len(rest)} more diffs ({summary})"})
    payload: dict[str, Any] = {"diffs": out}
    if turn.get("bulk"):
        payload["bulk"] = turn["bulk"]
    if turn.get("question"):
        payload["question"] = turn["question"]
    payload["explanation"] = turn.get("content", "")
    return json.dumps(
        payload,
        ensure_ascii=False,
        default=str,
    )


def _failed_payload(turn: dict[str, Any]) -> str:
    """A failed/interrupted turn replays as a short note in the output
    contract (B-45): what was attempted and read, never the results."""
    return json.dumps(
        {"diffs": [], "explanation": turn_trace.replay_summary(turn)},
        ensure_ascii=False,
    )


def _compact_user(content: str) -> str:
    """Head + tail of an older long user message (B-46)."""
    s = get_settings()
    if len(content) <= s.chat_history_user_max_chars:
        return content
    head = content[: s.chat_history_user_head_chars]
    tail = (
        content[-s.chat_history_user_tail_chars :]
        if s.chat_history_user_tail_chars
        else ""
    )
    omitted = len(content) - len(head) - len(tail)
    return f"{head}…({omitted} chars omitted){tail}"


# -- Short answers to the model's own question --------------------------------

# A reply this short right after the assistant asked something is an answer,
# not a new instruction (prod 2026-12: "Game engine or visual novel tool" and
# "STORY ENGINE LIVE" were read as fresh requests; the second one got 7 new
# story choices instead of the import diagnosis the user was answering).
_ANSWER_MAX_WORDS = 8
_ANSWER_MAX_CHARS = 80
_QUESTION_MAX_CHARS = 300


def asked_question(assistant_content: str) -> str | None:
    """The question an assistant reply (replay JSON) asked, if any: its
    ``question.text``, else the last sentence of ``explanation`` ending in
    "?"."""
    try:
        payload = json.loads(assistant_content)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    q = payload.get("question")
    if isinstance(q, dict) and isinstance(q.get("text"), str) and q["text"].strip():
        text = q["text"].strip()
        options = [o for o in q.get("options") or [] if isinstance(o, str)]
        if options:
            text += " (options: " + " / ".join(options) + ")"
        return text[:_QUESTION_MAX_CHARS]
    explanation = payload.get("explanation")
    if not isinstance(explanation, str) or "?" not in explanation:
        return None
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", explanation)]
    asked = [s for s in sentences if s.endswith("?")]
    return asked[-1][:_QUESTION_MAX_CHARS] if asked else None


def is_short_reply(message: str) -> bool:
    text = message.strip()
    return bool(text) and (
        len(text) <= _ANSWER_MAX_CHARS and len(text.split()) <= _ANSWER_MAX_WORDS
    )


def frame_answer(question: str, message: str) -> str:
    return (
        f"{message}\n\n(This is my reply to your previous question: "
        f'"{question}" — treat it as the answer and continue THAT task with '
        "it; it is not a new, separate instruction. Only if it clearly does "
        "not answer the question, handle it as a new request.)"
    )


def question_options(assistant_content: str) -> list[str]:
    """The ``question.options`` (UI buttons) of an assistant reply."""
    try:
        payload = json.loads(assistant_content)
    except (TypeError, ValueError):
        return []
    q = payload.get("question") if isinstance(payload, dict) else None
    if not isinstance(q, dict):
        return []
    return [o for o in q.get("options") or [] if isinstance(o, str) and o.strip()]


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", text.lower()).split())


def matches_option(message: str, options: list[str]) -> bool:
    """The reply is one of the offered options (a clicked button, or typed
    nearly the same: case, punctuation, dashes, a leading "yes"/"ok")."""
    msg = _norm(message)
    if not msg:
        return False
    for option in options:
        opt = _norm(option)
        if not opt:
            continue
        if msg == opt:
            return True
        # "Yes — <option>" / "<option>, please": the option plus a few words.
        if opt in msg and len(msg.split()) - len(opt.split()) <= 3:
            return True
        if SequenceMatcher(None, msg, opt).ratio() >= 0.85:
            return True
    return False


def frame_reply(history: list[dict[str, str]], message: str) -> str:
    """``message`` as the model should see it this turn: framed as the
    answer when the latest replayed assistant turn asked a question and the
    reply is short (prompt rule H7) or is one of its options, whatever its
    length (prod 2026-12-13: a 10-word option button was read as a new
    instruction). Stored history keeps the raw text."""
    if not history:
        return message
    last = history[-1]
    if last.get("role") != "assistant":
        return message
    content = last.get("content", "")
    if not is_short_reply(message) and not matches_option(
        message, question_options(content)
    ):
        return message
    question = asked_question(content)
    return frame_answer(question, message) if question else message


def _replayable_pairs(
    session: dict[str, Any], exclude: set[str] | None = None
) -> list[list[dict[str, str]]]:
    """User/assistant message pairs after the last boundary, oldest first.

    `exclude` drops turns by id (a resumed turn re-sends its own message).
    Older user messages are compacted to head + tail; the latest replayed
    one stays whole.
    """
    history = [t for t in _history(session) if t.get("id") not in (exclude or ())]
    start = 0
    for i, turn in enumerate(history):
        if turn.get("kind") == "boundary":
            start = i + 1
    pairs: list[list[dict[str, str]]] = []
    pending_user: dict[str, Any] | None = None
    job_progress: dict[str, Any] | None = None

    def flush_job() -> None:
        # A review job's batches (ADR-0026) replay as ONE compact pair: the
        # latest progress line, without the batches' diffs.
        nonlocal job_progress
        if job_progress is not None:
            pairs.append(
                [
                    {"role": "user", "content": "(review job progress)"},
                    {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "diffs": [],
                                "explanation": job_progress.get("content", ""),
                            },
                            ensure_ascii=False,
                        ),
                    },
                ]
            )
            job_progress = None

    for turn in history[start:]:
        if turn.get("kind") == "boundary":
            continue
        if turn.get("kind") == "job_batch":
            job_progress = turn
            continue
        if turn.get("role") == "user":
            flush_job()
            pending_user = turn
        elif turn.get("role") == "assistant" and pending_user is not None:
            failed = turn.get("status") in turn_trace.FAILED_STATUSES
            pairs.append(
                [
                    {"role": "user", "content": pending_user.get("content", "")},
                    {
                        "role": "assistant",
                        "content": (
                            _failed_payload(turn)
                            if failed
                            else _assistant_payload(turn)
                        ),
                    },
                ]
            )
            pending_user = None
    flush_job()
    for prev, pair in zip(pairs, pairs[1:]):
        pair[0]["content"] = frame_reply(prev, pair[0]["content"])
    for pair in pairs[:-1]:
        pair[0]["content"] = _compact_user(pair[0]["content"])
    return pairs


def _count_tokens(model: str, messages: list[dict[str, str]]) -> int:
    if not messages:
        return 0
    try:
        return litellm.token_counter(model=model, messages=messages)
    except Exception:  # unknown tokenizer → rough 4 chars/token estimate
        return sum(len(m.get("content", "")) for m in messages) // 4


def build_history_messages(
    session: dict[str, Any], model: str = "", exclude: set[str] | None = None
) -> list[dict[str, str]]:
    """Recent turns as LLM messages, bounded by pair count and tokens."""
    settings = get_settings()
    if not settings.chat_history_enabled:
        return []
    pairs = _replayable_pairs(session, exclude)
    total = len(pairs)
    pairs = pairs[-settings.chat_history_max_turns :] if pairs else []
    flat = [m for pair in pairs for m in pair]
    while pairs and _count_tokens(model, flat) > settings.chat_history_max_tokens:
        pairs = pairs[1:]
        flat = [m for pair in pairs for m in pair]
    logger.info(
        "history session=%s pairs_sent=%d pairs_dropped=%d",
        session.get("id"),
        len(pairs),
        total - len(pairs),
    )
    return flat


def fit_to_context(
    model: str,
    system_prompt: str,
    history: list[dict[str, str]],
    message: str,
    reserve_output: int,
) -> list[dict[str, str]]:
    """Assemble [system, *history, user], dropping history to fit the window.

    History is always sacrificed before the system prompt (which carries the
    authoritative CURRENT WORKING JSON).
    """
    system = {"role": "system", "content": system_prompt}
    user = {"role": "user", "content": message}
    max_input: int | None = None
    try:
        info = litellm.get_model_info(model)
        max_input = info.get("max_input_tokens") or info.get("max_tokens")
    except Exception:
        max_input = None
    if max_input and history:
        budget = max_input - reserve_output
        while history and _count_tokens(model, [system, *history, user]) > budget:
            history = history[2:]  # drop oldest pair
    return [system, *history, user]
