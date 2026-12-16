"""One re-ask when a bulk op is malformed (prod 2026-12-14: the model wrote
{"not": ...} before 'not' existed → "unknown operator", nothing done).
LLM stubbed at GatewayService.invoke (FakeLLM from test_chat_history)."""

from __future__ import annotations

from src.json_ai_studio.bulk_edits import syntax_errors
from tests.test_chat_history import (  # noqa: F401  (fixtures)
    chat,
    client,
    complete_of,
    llm,
    session_id,
)


def _bulk(where, path="/flags/*"):
    return {"path": path, "where": where, "operation": "delete"}


def test_syntax_errors_flags_unknown_operators_and_shapes():
    assert syntax_errors([_bulk({"enabled": True})]) == []
    assert syntax_errors([_bulk({"not": {"rollout": {"gt": 50}}})]) == []
    assert syntax_errors([_bulk({"name": {"ncontains": "x"}})]) == []
    assert syntax_errors([_bulk({"$or": [{"a": 1}, {"b": {"in": [1]}}]})]) == []
    errs = syntax_errors([_bulk({"name": {"regex": "^a"}})])
    assert len(errs) == 1 and "unknown operator 'regex'" in errs[0]
    assert syntax_errors([_bulk({"name": {"not": {"startswith": "a"}}})])
    assert syntax_errors([_bulk({"and": {"a": 1}})])
    assert syntax_errors([_bulk({"a": 1}, path="/flags/x")])
    assert syntax_errors([{**_bulk({}), "operation": "explode"}])


def test_bad_operator_is_reasked_once_and_fixed(client, session_id, llm):
    llm.replies = [
        {
            "diffs": [],
            "bulk": [_bulk({"rollout": {"between": [0, 50]}})],
            "explanation": "Deleted the low-rollout flags.",
        },
        {
            "diffs": [],
            "bulk": [_bulk({"rollout": {"lt": 50}})],
            "explanation": "Deleted flags with rollout under 50.",
        },
    ]
    events = chat(client, session_id, "Delete flags with rollout under 50")
    assert len(llm.calls) == 2
    retry = llm.calls[1]["sent"]
    assert "[Server note]" in retry and "unknown operator 'between'" in retry
    assert "ncontains" in retry  # supported syntax is spelled out
    stages = [p.get("stage") for e, p in events if e == "progress" and p]
    assert "reasking" in stages
    done = complete_of(events)
    flags = done["working_json"]["flags"]
    assert set(flags) == {"darkMode"}


def test_reask_happens_at_most_once(client, session_id, llm):
    bad = {
        "diffs": [],
        "bulk": [_bulk({"rollout": {"between": [0, 50]}})],
        "explanation": "Deleted them.",
    }
    llm.replies = [bad, dict(bad)]
    events = chat(client, session_id, "Delete flags with rollout under 50")
    assert len(llm.calls) == 2
    done = complete_of(events)
    assert "not applied" in done["explanation"]
    assert len(done["working_json"]["flags"]) == 3


def test_valid_bulk_that_matches_nothing_is_not_reasked(client, session_id, llm):
    llm.replies = [
        {
            "diffs": [],
            "bulk": [_bulk({"rollout": {"gt": 1000}})],
            "explanation": "Deleted them.",
        }
    ]
    events = chat(client, session_id, "Delete flags with rollout over 1000")
    assert len(llm.calls) == 1
    assert "matched nothing" in complete_of(events)["explanation"]
