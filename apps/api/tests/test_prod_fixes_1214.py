"""Prod log review 2026-12-13/14, second round: explain size cap, bulk
where negation + keep-only routing, search path_prefix wildcards, prompt
bulk example. One section per finding."""

from __future__ import annotations

import json

import pytest

from src.json_ai_studio import bulk_edits
from src.json_ai_studio.answer_pipeline import apply_guarded
from src.json_ai_studio.bulk_edits import BulkEditError, expand_bulk
from src.json_ai_studio.services import intent as intent_rules
from src.json_ai_studio.services import job_packing

# -- 2. Bulk where: not / ncontains / and / or; text-part lists --------------

# Telegram export: "text" is a string OR a list of parts.
TG = {
    "name": "Study group",
    "messages": [
        {"id": 1, "text": "Class 11 Math lecture 1: sets"},
        {"id": 2, "text": [{"type": "bold", "text": "Class 11 "}, "Math lecture 2"]},
        {"id": 3, "text": "Class 12 Physics lecture 1"},
        {"id": 4, "text": [{"type": "plain", "text": "Holiday notice"}]},
        {"id": 5, "text": ""},
    ],
}


def _ids(diffs):
    return sorted(int(d["path"].rsplit("/", 1)[1]) for d in diffs)


def test_field_level_not_keeps_only_matching_records():
    # prod 2026-12-14: {"not": ...} → "unknown operator 'not'", 0 diffs.
    op = {
        "path": "/messages/*",
        "where": {"not": {"text": {"contains": "class 11 math"}}},
        "operation": "delete",
    }
    assert _ids(expand_bulk(op, TG, 100)) == [
        2,
        3,
        4,
    ]  # index 1's parts join to a match


def test_contains_matches_joined_text_parts():
    op = {
        "path": "/messages/*",
        "where": {"text": {"contains": "class 11 math"}},
        "operation": "delete",
    }
    # Message 2's parts join to "Class 11 Math lecture 2".
    assert _ids(expand_bulk(op, TG, 100)) == [0, 1]


def test_operator_not_and_ncontains():
    by_not = {
        "path": "/messages/*",
        "where": {"text": {"not": {"contains": "lecture"}}},
        "operation": "delete",
    }
    by_ncontains = {**by_not, "where": {"text": {"ncontains": "lecture"}}}
    assert _ids(expand_bulk(by_not, TG, 100)) == [3, 4]
    assert _ids(expand_bulk(by_ncontains, TG, 100)) == [3, 4]


def test_and_or_combinators_and_contains_list():
    either = {
        "path": "/messages/*",
        "where": {"or": [{"id": 1}, {"text": {"contains": "physics"}}]},
        "operation": "delete",
    }
    both = {
        "path": "/messages/*",
        "where": {"$and": [{"text": {"contains": "class"}}, {"id": {"gt": 1}}]},
        "operation": "delete",
    }
    any_word = {
        "path": "/messages/*",
        "where": {"text": {"contains": ["holiday", "physics"]}},
        "operation": "delete",
    }
    assert _ids(expand_bulk(either, TG, 100)) == [0, 2]
    assert _ids(expand_bulk(both, TG, 100)) == [1, 2]
    assert _ids(expand_bulk(any_word, TG, 100)) == [2, 3]


def test_combinator_keys_are_normalised():
    where = bulk_edits.normalize_where({'"NOT"': {'"text"': {'"Contains"': "math"}}})
    assert where == {"not": {"text": {"contains": "math"}}}


def test_malformed_combinator_is_an_error():
    op = {"path": "/messages/*", "where": {"or": {"id": 1}}, "operation": "delete"}
    with pytest.raises(BulkEditError):
        expand_bulk(op, TG, 100)


def test_prompt_documents_new_operators():
    from src.json_ai_studio import prompting

    text = open(prompting.__file__).read()
    assert "ncontains" in text and '{"not": {<where>}}' in text


# -- 2b. "Keep only <meaning>" on a collection → review job ------------------


def _big_tg(n=50):
    return {
        "messages": [
            {"id": i, "text": f"Lecture {i} about something long enough"}
            for i in range(n)
        ]
    }


@pytest.mark.parametrize(
    "message",
    [
        "Keep only Class 11 Math lectures and delete everything else",
        "Delete all messages except the Class 11 maths ones",
        "remove everything that isn't about physics",
        "Mantenha apenas as aulas de matemática",
    ],
)
def test_keep_only_by_meaning_is_a_review(message):
    stats = intent_rules.doc_stats(_big_tg())
    assert intent_rules.might_be_review(message)
    got = intent_rules.classify_intent(message, stats)
    assert (got.kind, got.rule) == (intent_rules.REVIEW, "review.keep_only")


@pytest.mark.parametrize(
    "message",
    [
        "Keep only the first 100 messages",
        "Keep only messages whose type is 'service'",
        "Delete message 5",
    ],
)
def test_positional_or_literal_keep_only_is_not_a_review(message):
    got = intent_rules.classify_intent(message, intent_rules.doc_stats(_big_tg()))
    assert got.rule != "review.keep_only"


def test_review_batch_may_delete_whole_records_without_old_value():
    msgs = job_packing.lean_messages("Keep only maths lectures", [])
    assert '"operation": "delete", "old_value": null' in msgs[0]["content"]
    doc = _big_tg(3)
    out = apply_guarded(
        [{"path": "/messages/1", "operation": "delete", "old_value": None}],
        doc,
        "Keep only maths lectures",
    )
    assert [m["id"] for m in out.merged["messages"]] == [0, 2]
    assert out.applied[0]["old_value"]["id"] == 1  # filled for reject


# -- 3. search path_prefix with "*" -----------------------------------------


def _toolbox(doc):
    from src.json_ai_studio.json_tools import JsonToolbox

    return JsonToolbox(doc)


def test_search_prefix_wildcard_searches_every_element():
    # prod 2026-12-14: path_prefix "/messages/*" → 61-char error, model
    # retried without the "*".
    box = _toolbox(TG)
    out = box.search({"query": "lecture", "path_prefix": "/messages/*"})
    paths = [m["path"] for m in out["matches"]]
    assert paths == ["/messages/0/text", "/messages/1/text/1", "/messages/2/text"]
    narrow = box.search({"query": "class", "path_prefix": "/messages/*/text"})
    assert narrow["total"] == 3


def test_search_prefix_wildcard_with_context_and_no_match():
    from src.json_ai_studio.json_tools import ToolError

    box = _toolbox(TG)
    out = box.search(
        {"query": "physics", "path_prefix": "/messages/*", "context_levels": 1}
    )
    assert out["matches"][0]["context"]["path"] == "/messages/2"
    with pytest.raises(ToolError, match="no path matches"):
        box.search({"query": "x", "path_prefix": "/nope/*"})


# -- 4. Prompt bulk example off the eval/prod topic ---------------------------


def test_bulk_delete_example_is_not_the_draft_season_case():
    # Nemotron copied {"contains": "draft 2027"} verbatim; the prod/eval
    # titles read "Draft Season 2027", so nothing matched.
    from src.json_ai_studio import prompting

    text = open(prompting.__file__).read()
    assert "draft 2027" not in text.casefold()
    assert '{"caption": {"contains": "beach trip"}}' in text


# -- 1. Explain: same planning as chat, budget-gated --------------------------

from src.json_ai_studio import gateway as gw  # noqa: E402
from src.json_ai_studio.auth import Principal  # noqa: E402
from src.json_ai_studio.services import deployment_budget as budget  # noqa: E402
from src.json_ai_studio.services.explain_planner import plan_explain  # noqa: E402
from tests.test_deployment_budget import _deployment, stub_llm  # noqa: E402,F401


def _telegram(n=900):
    """~235 KB export shape: long-ish messages, text string or parts."""
    return {
        "name": "Physics & Math batch",
        "type": "public_channel",
        "messages": [
            {
                "id": i,
                "type": "message",
                "date": f"2025-01-{1 + i % 28:02d}T10:00:00",
                "from": "Teacher",
                "text": (
                    f"Class {11 + i % 2} lecture {i}: " + "notes and links " * 12
                    if i % 3
                    else [{"type": "bold", "text": f"Lecture {i}"}, " homework " * 20]
                ),
            }
            for i in range(n)
        ],
    }


async def _explain(monkeypatch, dep, doc):
    monkeypatch.setattr(
        gw.DeploymentRegistry, "pick_default", classmethod(lambda cls: dep)
    )
    principal = Principal(kind="anonymous", quota_key="q-explain", rate_key="r")
    return await gw.GatewayService.explain("s", principal, doc)


def test_small_doc_is_sent_inline_and_compact():
    plan = plan_explain({"a": {"b": [1, 2]}}, _deployment(tpm=16_000), "fake/m")
    assert plan.mode == "inline" and plan.note == ""
    assert plan.messages[1]["content"].endswith('{"a":{"b":[1,2]}}')


def test_large_doc_gets_skeleton_and_samples_within_budget():
    doc = _telegram()
    assert len(json.dumps(doc)) > 200_000
    dep = _deployment(tpm=16_000)
    plan = plan_explain(doc, dep, "fake/m")
    assert plan.mode == "sample" and plan.samples > 0
    user = plan.messages[1]["content"]
    assert "SKELETON:" in user and "SAMPLE RECORDS:" in user
    assert '"path": "/messages/0"' in user and '"path": "/messages/899"' in user
    key = budget.budget_key(dep, "fake/m")
    assert budget.calibrated(key, plan.raw_estimate) <= get_settings_limit(dep)
    assert "too large to send to the AI whole" in plan.note
    assert "sample record" in plan.note


def get_settings_limit(dep):
    from src.json_ai_studio.services.turn_planner import turn_budget
    from src.json_ai_studio.settings import get_settings

    return min(turn_budget(dep, "fake/m"), get_settings().llm_inline_max_prompt_tokens)


def test_no_budget_known_falls_back_to_char_cap():
    plan = plan_explain(_telegram(), _deployment(tpm=None), "fake/m")
    assert plan.mode == "sample"
    assert len(plan.messages[1]["content"]) < 120_000


async def test_explain_sends_the_plan_and_prefixes_the_note(monkeypatch, stub_llm):
    reserved = []
    real = budget.try_reserve

    def spy(dep, model, raw):
        reserved.append(raw)
        return real(dep, model, raw)

    monkeypatch.setattr(budget, "try_reserve", spy)
    text = await _explain(monkeypatch, _deployment(tpm=16_000), _telegram())
    sent = stub_llm.calls[0]["messages"][1]["content"]
    assert "SKELETON:" in sent and "  " not in sent[:200]
    assert text.startswith("_This explanation is based on")
    assert reserved, "explain must reserve deployment budget"


async def test_explain_budget_exhausted_is_429(monkeypatch, stub_llm):
    from fastapi import HTTPException

    monkeypatch.setattr(
        budget, "try_reserve", lambda dep, model, raw: (None, float("inf"))
    )
    with pytest.raises(HTTPException) as exc:
        await _explain(monkeypatch, _deployment(tpm=16_000), {"a": 1})
    assert exc.value.status_code == 429
    assert exc.value.detail["scope"] == "model"
    assert not stub_llm.calls
