"""SSE chat streaming (ADR-0004): LLM call, diff parsing, session persistence.

Moved verbatim from main.py during the layered restructure (ADR-0013).
Event sequence: thinking -> diff(s) -> complete.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
from contextlib import aclosing
from typing import Any, AsyncGenerator
from uuid import uuid4

from ..db.session_store import store
from ..bulk_edits import KNOWN_OPERATORS as BULK_OPERATORS
from ..bulk_edits import extract_bulk, extract_question
from ..bulk_edits import syntax_errors as bulk_syntax_errors
from ..answer_pipeline import MISSING as _MISSING
from ..answer_pipeline import apply_guarded, blanks_to_deletes, expand_answer
from ..answer_pipeline import value_at as _value_at
from ..diff_utils import (
    TRUNCATION_REASON,
    DiffApplyError,
    DiffUtils,
    _current_value,
    _split_path,
    parse_llm_response,
)
from .. import stated_limits
from ..settings import get_settings
from ..gateway import SERVICE_BUSY_MESSAGE, GatewayService
from . import chat_history_service, intent as intent_rules, progress
from . import review_proposal, turn_trace
from .errors import ConflictError, NotFoundError
from .turn_planner import plan_turn
from .session_service import now_iso

logger = logging.getLogger("json_ai_studio.chat")


def _truncation_note(diff: dict[str, Any], working_json: Any) -> str:
    """User-facing note for a diff the edit-safety guard refused."""
    path = str(diff.get("path") or "")
    try:
        _, old = _current_value(working_json, _split_path(path))
    except DiffApplyError:
        old = None
    new = diff.get("new_value")
    sizes = ""
    if isinstance(old, str) and isinstance(new, str):
        sizes = f" (from {len(old):,} to {len(new):,} characters)"
    return (
        f"NOT changed: {path}. The AI only saw part of this long field, and "
        f"its version would have cut the text{sizes}, so the field was left "
        "as it was. Any fixes described above for it were not made — ask "
        "again for just this field."
    )


def sse(event: str, payload: dict[str, Any]) -> str:
    """Format one spec-compliant SSE event block."""
    return f"event: {event}\ndata: {_json.dumps(payload)}\n\n"


def parse_sse(event_text: str) -> tuple[str | None, dict[str, Any] | None]:
    """Parse one SSE block back into (event_name, payload).

    Tolerates both the spec-compliant "data: {...}" form and the legacy
    "data{...}" form so mixed streams keep working.
    """
    event: str | None = None
    data_lines: list[str] = []
    for line in event_text.split("\n"):
        if line.startswith("event:"):
            event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
        elif line.startswith("data"):
            data_lines.append(line[len("data") :].strip())
    if not data_lines:
        return event, None
    try:
        return event, _json.loads("\n".join(data_lines))
    except (_json.JSONDecodeError, ValueError):
        return event, None


def _short(value: Any, limit: int = 120) -> str:
    """Compact repr for logging a diff value — truncated so a large
    new_value (e.g. an embedded object) doesn't flood the log line."""
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "…"


_BULK_REASK = (
    "[Server note] Your previous answer could not be applied: {errors}. "
    'Bulk "where" supports only these operators: {ops}, plus the '
    'combinators not / and / or (e.g. {{"text": {{"ncontains": "x"}}}} or '
    '{{"not": {{"text": {{"contains": "x"}}}}}}). Answer the request '
    "above again in full using only this syntax; if it cannot be expressed, "
    "use individual diffs or ask the user."
)


def _bulk_reask_message(message: str, errors: list[str]) -> str:
    note = _BULK_REASK.format(
        errors="; ".join(errors[:5]), ops=", ".join(BULK_OPERATORS)
    )
    return f"{message}\n\n{note}"


async def _stream_llm(
    session_id: str,
    working_json: dict[str, Any],
    message: str,
    principal,
    reasoning: str | None = None,
    history: list[dict[str, str]] | None = None,
    outcome: dict[str, Any] | None = None,
    focus_path: str | None = None,
    trace: dict[str, Any] | None = None,
    resume: dict[str, Any] | None = None,
) -> AsyncGenerator[str, None]:
    """Stream LLM response as SSE events via GatewayService.

    `trace` / `resume` are passed to the gateway (ADR-0028): the trace is
    filled as the turn runs; `resume` continues an earlier failed attempt.

    The turn planner (ADR-0025) sizes the prompt to the chosen deployment.
    `focus_path` (JSON Pointer) limits what the model sees to one subtree;
    its diff and bulk paths are prefixed back onto the full document.

    `history` is replayed prior turns (chat history). `outcome`, when given,
    is filled with what the turn produced (applied/failed diffs,
    explanation) so the caller can persist it without re-parsing SSE; it is
    left with ``store=False`` when the turn should not be recorded (quota
    stop, provider error, exception).

    Event sequence: thinking -> diff(s) -> complete (ADR-0004).
    Parses the LLM output into diffs, applies only the ones that
    resolve against the current document, and emits diff events solely
    for those. The complete event carries the merged JSON plus a
    human-readable explanation (never raw model output when diffs
    parsed successfully).
    """
    try:
        logger.info(
            "chat turn start session=%s message_len=%d working_keys=%d user_message=%r",
            session_id,
            len(message),
            len(working_json),
            message[:500],
        )
        logger.debug(
            "chat turn full session=%s message=%r working_json=%s",
            session_id,
            message,
            working_json,
        )
        yield sse("thinking", {"text": "Analyzing your request..."})

        if outcome is None:
            outcome = {}
        outcome["store"] = False
        model_json: Any = working_json
        if focus_path:
            model_json = _value_at(working_json, focus_path)
            if not isinstance(model_json, (dict, list)):
                yield sse(
                    "complete",
                    {
                        "working_json": working_json,
                        "explanation": (
                            f"The section {focus_path} was not found in the "
                            "current JSON. No changes were made."
                        ),
                    },
                )
                return
            logger.info("chat focus session=%s path=%s", session_id, focus_path)
        logger.debug("chat history session=%s messages=%s", session_id, history)

        # A short reply to the model's own question is sent framed as the
        # answer (rule H7); history stores the user's raw text.
        model_message = chat_history_service.frame_reply(list(history or []), message)
        if model_message != message:
            logger.info("chat reply framed as answer session=%s", session_id)

        def planner(deployment: Any, litellm_model: str):
            plan = plan_turn(
                model_json,
                model_message,
                list(history or []),
                deployment,
                litellm_model,
            )
            messages = getattr(plan, "messages", None)
            if messages:
                logger.debug(
                    "chat system_prompt session=%s prompt=%s",
                    session_id,
                    messages[0]["content"],
                )
            return plan

        reasked = False
        while True:
            content_parts: list[str] = []
            error_payload: dict[str, Any] | None = None
            quota_hit = False
            async for event_text in GatewayService.invoke(
                session_id,
                message,
                principal,
                "",
                reasoning=reasoning,
                planner=planner,
                trace=trace,
                resume=resume,
            ):
                yield event_text
                event, payload = parse_sse(event_text)
                if event == "thinking" and payload is not None:
                    text = payload.get("text")
                    if isinstance(text, str):
                        content_parts.append(text)
                elif event == "error" and payload is not None:
                    error_payload = payload
                elif event in (
                    "rate_limit",
                    "credit_limit",
                    "service_unavailable",
                    "input_too_large",
                ):
                    quota_hit = True

            # The rate_limit/credit_limit/service_unavailable/input_too_large
            # event was already
            # forwarded to the client (it becomes a popup); stop here so we don't
            # emit a misleading "complete" with an empty explanation.
            if quota_hit:
                return

            combined = "".join(content_parts)
            logger.info("chat stream finished response_len=%d", len(combined))
            logger.debug("llm raw output (full) session=%s: %s", session_id, combined)

            if error_payload is not None:
                yield sse(
                    "complete",
                    {
                        "working_json": working_json,
                        "explanation": (
                            "The AI request failed: "
                            f"{error_payload.get('error', 'unknown error')}. "
                            "No changes were made."
                        ),
                    },
                )
                return

            diffs, explanation = parse_llm_response(combined)
            # Bulk ops (pattern + where) are expanded server-side against the
            # full document into ordinary diffs — the model may only have seen a
            # skeleton, and listing hundreds of diffs would blow the output cap.
            bulk_ops, bulk_explanation = extract_bulk(combined)
            # Clarifying question with options (ADR-0024); rendered as buttons.
            question = extract_question(combined)
            if focus_path:
                # The model saw only the focused subtree; re-anchor its paths.
                for entry in [*diffs, *bulk_ops]:
                    for key in ("path", "from"):  # "from": move ops
                        if isinstance(entry.get(key), str):
                            entry[key] = focus_path + entry[key]
            if question:
                outcome["question"] = question
            expanded = expand_answer(
                diffs, bulk_ops, working_json, get_settings().bulk_max_matches
            )
            bad = bulk_syntax_errors(expanded.bulk_ops)
            if not bad or reasked or resume is not None:
                break
            # One re-ask with the error and the supported syntax: an
            # invented operator ({"not": ...}, prod 2026-12-14) would
            # otherwise end the turn with nothing done.
            reasked = True
            logger.warning(
                "bulk syntax errors session=%s errors=%s; re-asking once",
                session_id,
                bad,
            )
            yield progress.progress_event(
                "reasking", "Fixing an invalid filter in the answer — asking again"
            )
            model_message = _bulk_reask_message(model_message, bad)
            if outcome is not None:
                outcome.pop("question", None)

        diffs, bulk_notes = expanded.diffs, expanded.notes
        # "Delete X" answered with X set to "" (prod 2026-12-13): a delete.
        requests = [message]
        if chat_history_service.is_short_reply(message):
            requests += [
                str(m.get("content", ""))
                for m in list(history or [])[-2:]
                if m.get("role") == "user"
            ]
        diffs, _ = blanks_to_deletes(diffs, working_json, requests)
        if expanded.bulk_ops:
            explanation = bulk_explanation or explanation
            outcome["bulk"] = expanded.bulk_ops
            logger.info(
                "bulk ops=%d expanded_diffs=%d",
                len(expanded.bulk_ops),
                expanded.bulk_diffs,
            )
            logger.debug(
                "bulk ops (full) session=%s ops=%s", session_id, expanded.bulk_ops
            )
        if bulk_notes:
            logger.info("expansion notes=%s", bulk_notes)
        if expanded.noops:
            logger.info("dropped no-op diffs=%d", expanded.noops)
        logger.info(
            "parsed llm response: diffs=%d explanation=%r",
            len(diffs),
            explanation[:300],
        )
        # Log each generated diff at INFO (not just DEBUG) so failures to
        # apply can be diagnosed from the standard log without flipping to
        # DEBUG. old/new values are truncated to keep lines readable.
        for i, d in enumerate(diffs):
            logger.info(
                "  diff[%d] op=%s path=%s old=%s new=%s",
                i,
                d.get("operation"),
                d.get("path"),
                _short(d.get("old_value")),
                _short(d.get("new_value")),
            )
        logger.debug(
            "parsed llm response (full) session=%s diffs=%s explanation=%r",
            session_id,
            diffs,
            explanation,
        )

        outcome.update(store=True, applied=[], failed=[])
        if not diffs and bulk_notes:
            # The model claimed a bulk change but nothing matched / it was
            # rejected — report that, not the model's optimistic sentence.
            explanation = " ".join(bulk_notes)
        if not diffs:
            outcome["explanation"] = explanation or "The model returned no changes."
            logger.warning(
                "no diffs parsed from llm output (len=%d); "
                "returning explanation only",
                len(combined),
            )
            yield sse(
                "complete",
                {
                    "working_json": working_json,
                    # Never fall back to `combined` (raw model output): a
                    # truncated/malformed diff payload would leak as the
                    # explanation. parse_llm_response returns prose or a
                    # friendly message; "" only for a genuinely empty parse.
                    "explanation": explanation or "The model returned no changes.",
                    **({"question": question} if question else {}),
                },
            )
            return

        yield progress.applying(len(diffs))  # B-52
        result = apply_guarded(diffs, working_json, message)
        merged, applied, failed = result.merged, result.applied, result.failed
        guard_note = " ".join(n for n in (result.safety_note, result.note) if n)
        if result.safety_held:
            logger.warning(
                "safety guard session=%s held=%d paths=%s",
                session_id,
                len(result.safety_held),
                [d.get("path") for d in result.safety_held],
            )
            outcome["safety_held"] = len(result.safety_held)
        if result.question:
            question = result.question  # the held diffs depend on it
            outcome["question"] = question
        logger.info("diff application: applied=%d failed=%d", len(applied), len(failed))
        # Per-failed-diff path + reason at INFO — the key signal for "model
        # produced N diffs but none applied" (usually a path that does not
        # resolve against the current working JSON).
        for d, reason in failed:
            logger.info(
                "  FAILED op=%s path=%s reason=%s",
                d.get("operation"),
                d.get("path"),
                reason,
            )
        logger.debug(
            "diff application (full) session=%s applied=%s failed=%s merged=%s",
            session_id,
            applied,
            failed,
            merged,
        )

        applied_entries = [
            {**diff, "id": str(uuid4()), "status": "pending"} for diff in applied
        ]
        for entry in applied_entries:
            yield sse("diff", {"entry": entry})
        outcome["applied"] = applied_entries
        outcome["failed"] = [
            {**diff, "id": str(uuid4()), "status": "failed", "failure_reason": reason}
            for diff, reason in failed
        ]

        notes: list[str] = []
        if guard_note:
            # The model's own sentence describes the refused change: drop it.
            notes.append(guard_note)
            if applied:
                notes.append(f"Applied the other {len(applied)} change(s).")
        elif explanation:
            notes.append(explanation)
        elif applied:
            notes.append(f"Applied {len(applied)} change(s).")
        notes.extend(bulk_notes)
        if applied:
            # Server check (prod 2026-12 / live 2026-12-07): an answer that
            # breaks a rule the document states about itself ("Offer the
            # player 3 choices") gets a warning, whatever its explanation says.
            new_breaks = stated_limits.introduced(working_json, merged)
            if new_breaks:
                logger.info("stated limits broken by answer: %s", new_breaks)
                notes.append(
                    "Warning: this change breaks a rule stated in the document "
                    "itself — " + "; ".join(new_breaks) + "."
                )
        guarded = [d for d, reason in failed if reason == TRUNCATION_REASON]
        other = [(d, reason) for d, reason in failed if reason != TRUNCATION_REASON]
        for d in guarded:
            # Edit-safety guard: say plainly that the field is unchanged —
            # the model's explanation above may describe fixes to it.
            notes.append(_truncation_note(d, working_json))
        if other:
            failed_desc = "; ".join(
                f"{d.get('path')} ({reason})" for d, reason in other
            )
            notes.append(
                f"Skipped {len(other)} proposed change(s) that did not match "
                f"the current JSON: {failed_desc}."
            )
        outcome["explanation"] = " ".join(notes) or "Done."
        yield sse(
            "complete",
            {
                "working_json": merged,
                "explanation": outcome["explanation"],
                **({"question": question} if question else {}),
            },
        )

    except Exception:
        # Fail-fast error (ADR-0007): yield error in stream, don't retry.
        # Provider/deployment failures are already turned into a friendly
        # service_unavailable event inside GatewayService.invoke/explain;
        # this is the catch-all for anything else (diff application, JSON
        # parsing, session store, ...). Never surface the raw exception —
        # same friendly message as the provider-failure popup, full
        # traceback stays in the logs.
        logger.exception("chat stream failed")
        if outcome is not None:
            outcome["store"] = False
            outcome["internal_error"] = True
        yield sse(
            "complete",
            {"working_json": working_json, "explanation": SERVICE_BUSY_MESSAGE},
        )


def _job_proposal(
    session: dict[str, Any],
    working_json: dict[str, Any],
    message: str,
    history: list[dict[str, str]],
) -> dict[str, Any] | None:
    """JobProposal payload when this message is a whole-document review
    that does not fit one turn (ADR-0026); None → run the turn as usual.
    Never raises: a failed estimate must not break the chat."""
    if not get_settings().intent_review_enabled:
        return None
    if not intent_rules.might_be_review(message):
        return None
    try:
        intent = intent_rules.classify_intent(
            message, intent_rules.doc_stats(working_json)
        )
        if intent.kind != intent_rules.REVIEW:
            return None
        target = review_proposal.default_deployment()
        if target is None:
            return None
        return review_proposal.propose(working_json, message, intent, history, *target)
    except Exception:
        logger.exception("job proposal failed session=%s", session.get("id"))
        return None


async def chat_event_stream(
    session: dict[str, Any],
    working_json: dict[str, Any],
    message: str,
    principal,
    thinking: bool = False,
    focus_path: str | None = None,
) -> AsyncGenerator[str, None]:
    """Full chat turn: stream LLM events, then persist the merged JSON.

    `thinking` is the UI on/off switch: True elevates the model to high
    reasoning; False uses the deployment default (backends that don't
    support a thinking override ignore this either way).
    """
    # Map the boolean switch onto a generic reasoning level. None = no
    # override (deployment default); "high" = maximum reasoning.
    reasoning = "high" if thinking else None
    try:
        # If session has no JSON yet, tell user to upload
        if not working_json:
            yield sse("thinking", {"text": "No JSON configured yet."})
            yield sse(
                "complete",
                {
                    "working_json": {},
                    "explanation": (
                        "Please upload a JSON configuration first. Use the "
                        "Upload tab to provide your initial JSON, then chat "
                        "to modify it."
                    ),
                },
            )
            return

        history = chat_history_service.build_history_messages(session)

        # Whole-document review that cannot fit one turn: say what it costs
        # as a batch job instead of starting a lookup loop. No model call.
        proposal = (
            None
            if focus_path
            else _job_proposal(session, working_json, message, history)
        )
        if proposal is not None:
            yield sse("thinking", {"text": "Sizing the review..."})
            yield sse("job_proposal", proposal)
            explanation = review_proposal.explanation(proposal)
            user_turn = chat_history_service.make_turn("user", message)
            assistant_turn = chat_history_service.make_turn(
                "assistant", explanation, kind="job_proposal"
            )
            assistant_turn["job_proposal"] = proposal
            chat_history_service.append_turns(session, user_turn, assistant_turn)
            turn_trace.drop_all(session)  # a later turn: no resume (B-47)
            session["updated_at"] = now_iso()
            await store.save_session(session)
            logger.info(
                "chat job proposal session=%s scope=%s records=%d batches=%d eta_s=%d",
                session.get("id"),
                proposal["scope_path"] or "/",
                proposal["record_count"],
                proposal["batch_count"],
                proposal["eta_s"],
            )
            yield sse(
                "complete",
                {
                    "working_json": working_json,
                    "explanation": explanation,
                    "job_proposal": proposal,
                    "user_turn_id": user_turn["id"],
                    "assistant_turn_id": assistant_turn["id"],
                },
            )
            return

        # aclosing: a client that disconnects while this generator waits at
        # a yield closes it; the turn must still be recorded (interrupted).
        async with aclosing(
            _run_turn(
                session,
                working_json,
                message,
                principal,
                reasoning,
                focus_path or None,
                history,
            )
        ) as turn:
            async for event_text in turn:
                yield event_text

    except Exception:
        # Catch-all for failures in persistence (session store, chat
        # history) wrapping the inner stream — provider failures are
        # already handled as friendly events inside it. Never surface the
        # raw exception; full traceback stays in the logs.
        logger.exception("chat endpoint stream failed")
        yield sse(
            "complete",
            {"working_json": working_json, "explanation": SERVICE_BUSY_MESSAGE},
        )


# -- Failed turns + resume (PRD B §5, ADR-0028) ------------------------------

# Terminal stop events: held back until the turn is classified, so a stored
# failure's `error` event (with turn_id) reaches the client before them.
_STOP_EVENTS = ("rate_limit", "credit_limit", "service_unavailable", "input_too_large")

# Turn ids with a resume in flight (one per turn).
_resuming: set[str] = set()


def _failure_code(
    event: str, payload: dict[str, Any] | None, trace: dict
) -> str | None:
    """error_code when a stop event ends a turn that already called the
    model (stored as failed); None for quota stops, input_too_large and a
    capacity stop before the first call — those stay unstored (H-05)."""
    if trace.get("calls", 0) < 1:
        return None
    if event == "service_unavailable":
        return trace.get("error_code") or "provider_error"
    if event == "rate_limit" and (payload or {}).get("scope") == "model":
        return trace.get("error_code") or "rate_limit"
    return None


def _store_failure(
    session: dict[str, Any],
    message: str,
    trace: dict[str, Any],
    code: str,
    resume: dict[str, Any] | None,
    status: str = "failed",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Record a failed/interrupted turn and keep its trace (only the latest
    turn keeps one). A resumed turn is updated in place."""
    trace["error_code"] = code
    content = turn_trace.failure_content(code, int(trace.get("round_reached") or 0))
    paths = turn_trace.read_paths(trace, trace.get("focus_path")) or None
    if resume is not None:
        user_turn, assistant_turn = resume["user_turn"], resume["assistant_turn"]
        assistant_turn.update(
            content=content, status=status, error_code=code, read_paths=paths
        )
    else:
        user_turn = chat_history_service.make_turn("user", message)
        assistant_turn = chat_history_service.make_turn(
            "assistant", content, status=status, error_code=code
        )
        assistant_turn["read_paths"] = paths
        chat_history_service.append_turns(session, user_turn, assistant_turn)
    trace.pop("doc_changed", None)
    turn_trace.keep_only(session, assistant_turn["id"], trace)
    session["updated_at"] = now_iso()
    logger.info(
        "chat turn stored %s session=%s turn=%s code=%s calls=%d rounds=%d resumed=%s",
        status,
        session.get("id"),
        assistant_turn["id"],
        code,
        trace.get("calls", 0),
        trace.get("round_reached", 0),
        resume is not None,
    )
    return user_turn, assistant_turn


def _error_event(user_turn: dict[str, Any], assistant_turn: dict[str, Any]) -> str:
    return sse(
        "error",
        {
            "error": assistant_turn["content"],
            "code": assistant_turn.get("error_code"),
            "turn_id": assistant_turn["id"],
            "user_turn_id": user_turn["id"],
            "read_paths": assistant_turn.get("read_paths") or [],
            "resumable": True,
        },
    )


async def _run_turn(
    session: dict[str, Any],
    working_json: dict[str, Any],
    message: str,
    principal,
    reasoning: str | None,
    focus_path: str | None,
    history: list[dict[str, str]],
    resume: dict[str, Any] | None = None,
) -> AsyncGenerator[str, None]:
    """Run one model turn and persist it — complete, failed or interrupted.

    `resume` ({user_turn, assistant_turn, trace}) continues a failed turn:
    the same pair is updated in place instead of appending a new one.
    """
    doc_at_start = session.get("working_json")
    trace = turn_trace.new_trace(working_json, focus_path)
    resume_trace: dict[str, Any] | None = None
    if resume is not None:
        old = resume["trace"]
        resume_trace = {
            **old,
            "doc_changed": old.get("json_hash") != trace["json_hash"],
        }
    outcome: dict[str, Any] = {}
    held: tuple[str, str, dict[str, Any] | None] | None = None
    persisted = False
    usage_events: list[dict[str, Any]] = []
    try:
        async for event_text in _stream_llm(
            session.get("id", "chat-session"),
            working_json,
            message,
            principal,
            reasoning=reasoning,
            history=history,
            outcome=outcome,
            focus_path=focus_path,
            trace=trace,
            resume=resume_trace,
        ):
            event, payload = parse_sse(event_text)
            if event == "usage" and payload is not None:
                usage_events.append(payload)
            if event in _STOP_EVENTS:
                held = (event_text, event, payload)
                continue
            if event != "complete" or payload is None:
                yield event_text
                continue

            if outcome.get("internal_error"):
                user_turn, assistant_turn = _store_failure(
                    session, message, trace, "internal_error", resume
                )
                await store.save_session(session)
                persisted = True
                yield _error_event(user_turn, assistant_turn)
                yield event_text
                continue

            # Persist before the client sees "complete" so an immediate
            # accept/reject finds the diff ids in history.
            merged_json = payload.get("working_json")
            if (
                merged_json is not None
                and session.get("working_json") is not doc_at_start
            ):
                # A review batch (ADR-0026) changed the document while this
                # turn ran: put this turn's changes on top of the current
                # document instead of overwriting it with a stale copy.
                merged_json, _, stale = DiffUtils.apply_all_verbose(
                    [
                        {
                            **{
                                k: d[k] for k in ("operation", "old_value", "new_value")
                            },
                            # an append re-lands at the end of the NEW doc
                            "path": d.get("model_path") or d["path"],
                        }
                        for d in outcome.get("applied", [])
                    ],
                    session["working_json"],
                )
                stale_paths = {d["path"] for d, _ in stale}
                for d in outcome.get("applied", []):
                    if (d.get("model_path") or d["path"]) in stale_paths:
                        d.update(
                            status="failed",
                            failure_reason="the document changed while the AI worked",
                        )
                payload["working_json"] = merged_json
            if merged_json is not None:
                session["working_json"] = merged_json
            if outcome.get("store"):
                diffs = [*outcome.get("applied", []), *outcome.get("failed", [])]
                if resume is not None:
                    # Same pair, now complete (B-43): no new user turn.
                    user_turn = resume["user_turn"]
                    assistant_turn = resume["assistant_turn"]
                    for key in ("bulk", "question", "read_paths"):
                        assistant_turn.pop(key, None)
                    assistant_turn.update(
                        content=outcome.get("explanation", ""),
                        diffs=diffs,
                        status="complete",
                        error_code=None,
                    )
                else:
                    user_turn = chat_history_service.make_turn("user", message)
                    assistant_turn = chat_history_service.make_turn(
                        "assistant", outcome.get("explanation", ""), diffs=diffs
                    )
                if outcome.get("bulk"):
                    # Replayed instead of the (possibly hundreds of) expanded
                    # diffs' detail, so follow-ups see the intent.
                    assistant_turn["bulk"] = outcome["bulk"]
                if outcome.get("question"):
                    assistant_turn["question"] = outcome["question"]
                for usage_event in usage_events:
                    chat_history_service.add_usage(assistant_turn, usage_event)
                if resume is None:
                    chat_history_service.append_turns(
                        session, user_turn, assistant_turn
                    )
                # A turn completed: earlier failures can't be resumed (B-47).
                turn_trace.drop_all(session)
                payload["user_turn_id"] = user_turn["id"]
                payload["assistant_turn_id"] = assistant_turn["id"]
            session["updated_at"] = now_iso()
            await store.save_session(session)
            persisted = True
            logger.info(
                "chat turn persisted session=%s applied=%d failed=%d stored=%s resumed=%s",
                session.get("id"),
                len(outcome.get("applied", [])),
                len(outcome.get("failed", [])),
                bool(outcome.get("store")),
                resume is not None,
            )
            logger.debug(
                "chat turn merged_json session=%s json=%s",
                session.get("id"),
                merged_json,
            )
            yield sse("complete", payload)

        if held is not None:
            event_text, event, payload = held
            code = _failure_code(event, payload, trace)
            if code is not None:
                user_turn, assistant_turn = _store_failure(
                    session, message, trace, code, resume
                )
                await store.save_session(session)
                yield _error_event(user_turn, assistant_turn)
            persisted = True
            yield event_text
    except (asyncio.CancelledError, GeneratorExit):
        # Client went away mid-turn. Record what was done so far so the
        # turn can be continued (synchronous only: no awaits while closing;
        # the in-memory store holds this very dict).
        if not persisted and trace.get("calls", 0) >= 1:
            _store_failure(
                session, message, trace, "interrupted", resume, status="interrupted"
            )
        raise


def prepare_resume(session: dict[str, Any], turn_id: str) -> dict[str, Any]:
    """Check a resume request (B-42); raises NotFoundError / ConflictError.

    Only the session's latest turn, if it is a failed/interrupted assistant
    turn whose trace is still in memory, can be resumed.
    """
    history = session.get("conversation_history") or []
    index = next((i for i, t in enumerate(history) if t.get("id") == turn_id), None)
    if index is None:
        raise NotFoundError(f"turn {turn_id} not found")
    turn = history[index]
    if (
        turn.get("role") != "assistant"
        or turn.get("status") not in turn_trace.FAILED_STATUSES
        or index != len(history) - 1
    ):
        raise ConflictError("not_resumable")
    trace = turn_trace.traces(session).get(turn_id)
    user_turn = history[index - 1] if index > 0 else None
    if trace is None or user_turn is None or user_turn.get("role") != "user":
        raise NotFoundError(f"turn {turn_id} can no longer be resumed")
    if turn_id in _resuming:
        raise ConflictError("resume_running")
    return {"user_turn": user_turn, "assistant_turn": turn, "trace": trace}


async def resume_event_stream(
    session: dict[str, Any],
    prepared: dict[str, Any],
    principal,
    thinking: bool = False,
) -> AsyncGenerator[str, None]:
    """Continue a failed turn (B-42/B-43); same events as /api/chat."""
    turn_id = prepared["assistant_turn"]["id"]
    if turn_id in _resuming:
        yield sse(
            "complete",
            {
                "working_json": session.get("working_json") or {},
                "explanation": "This request is already being continued.",
            },
        )
        return
    _resuming.add(turn_id)
    try:
        user_turn = prepared["user_turn"]
        history = chat_history_service.build_history_messages(
            session, exclude={user_turn["id"], turn_id}
        )
        logger.info(
            "chat resume session=%s turn=%s rounds_done=%d",
            session.get("id"),
            turn_id,
            prepared["trace"].get("round_reached", 0),
        )
        async with aclosing(
            _run_turn(
                session,
                session.get("working_json") or {},
                user_turn.get("content", ""),
                principal,
                "high" if thinking else None,
                prepared["trace"].get("focus_path"),
                history,
                resume=prepared,
            )
        ) as turn:
            async for event_text in turn:
                yield event_text
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except Exception:
        logger.exception("chat resume stream failed")
        yield sse(
            "complete",
            {
                "working_json": session.get("working_json") or {},
                "explanation": SERVICE_BUSY_MESSAGE,
            },
        )
    finally:
        _resuming.discard(turn_id)
