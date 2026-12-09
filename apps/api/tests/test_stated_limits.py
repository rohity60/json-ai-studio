"""Limits stated in the document's own text, measured by the server
(live evals 2026-12-07: nemotron missed a 99-char choice 2/5 runs and once
counted a 3-item list as 2)."""

from src.json_ai_studio.prompting import build_system_prompt
from src.json_ai_studio.stated_limits import find_violations, violations_block

LONG = "Walk slowly to the old lighthouse, light the lamp and wait there for the stranger to come back"


def _meta(choices, directions):
    return {
        "metadataSet": {"n1": {"directions": directions, "initialChoices": choices}}
    }


def test_char_limit_flags_only_the_long_choice():
    doc = _meta(
        ["Ask", "Check the boat", LONG],
        "Each choice label must be under 80 characters.",
    )
    out = find_violations(doc)
    assert len(out) == 1
    assert out[0].startswith(
        f"/metadataSet/n1/initialChoices/2: {len(LONG)} characters"
    )
    assert "/metadataSet/n1/directions" in out[0]


def test_under_is_strict_at_most_is_not():
    eighty = "x" * 80
    assert find_violations(_meta([eighty], "Choices under 80 characters."))
    assert not find_violations(_meta([eighty], "Choices at most 80 characters."))


def test_count_exact_max_min():
    three = ["a", "b", "c"]
    assert find_violations(_meta(three + ["d"], "Offer the player 3 choices."))
    assert not find_violations(_meta(three, "Offer the player 3 choices."))
    assert not find_violations(_meta(["a"], "Offer at most 3 choices."))
    assert find_violations(_meta(["a"], "Offer at least 2 choices."))


def test_rule_never_flags_unrelated_fields():
    doc = {
        "directions": "Each choice label must be under 10 characters.",
        "description": "A very long description that is not a choice at all",
        "characters": ["A rather long character name here"],
        "choices": ["short"],
    }
    assert find_violations(doc) == []


def test_numbers_that_are_not_limits_are_ignored():
    doc = {"note": "Released in 2024 with 12 levels.", "choices": ["a"]}
    assert find_violations(doc) == []


def test_block_reaches_prompt_only_with_violations():
    bad = _meta(["Ask", LONG], "Each choice label must be under 80 characters.")
    assert "STATED LIMITS BROKEN" in build_system_prompt(bad, mode="inline")
    assert "STATED LIMITS BROKEN" in build_system_prompt(bad, mode="skeleton")
    good = _meta(["Ask"], "Each choice label must be under 80 characters.")
    assert violations_block(good) == ""
    assert "STATED LIMITS BROKEN" not in build_system_prompt(good, mode="inline")


def test_introduced_reports_only_new_breaks():
    from src.json_ai_studio.stated_limits import introduced

    rule = "Offer the player 3 choices. Each choice must be under 80 characters."
    before = _meta(["a", "b", LONG], rule)
    after = _meta(["a", "b", "Walk to the lighthouse", "Wait for the stranger"], rule)
    out = introduced(before, after)
    assert len(out) == 1 and "4 items" in out[0]
    assert introduced(before, before) == []
