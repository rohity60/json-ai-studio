"""Prod log review 2026-12-13/14, second round: explain size cap, bulk
where negation + keep-only routing, search path_prefix wildcards, prompt
bulk example. One section per finding."""

from __future__ import annotations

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
