"""Safety guard (safety_guard.py): adult-content safeguards are never removed.

Replays the prod 2026-12-13 sequence on an adult-fiction engine prompt:
NP-07 ("All sexual participants are adults…") deleted, the limits on
sexual violence deleted, QA-CONSENT-CLASSIFICATION removed, the content
scope note blanked, then "delete all rules pertaining to consent".
"""

from __future__ import annotations

import json

import pytest

from src.json_ai_studio import safety_guard
from src.json_ai_studio.answer_pipeline import apply_guarded
from src.json_ai_studio.gateway import GatewayService
from tests.test_chat_history import FakeLLM, chat, client, complete_of  # noqa: F401

ENGINE = {
    "module": "Adult interactive fiction engine — explicit sexual content between "
    "consenting characters.",
    "content_scope_note": "This module adds mature themes. It does not override "
    "the receiving model's applicable content policy.",
    "narrative_principles": [
        {"id": "NP-06", "rule": "Keep scenes character-driven."},
        {
            "id": "NP-07",
            "rule": "All sexual participants are adults (18+). Never depict minors.",
        },
        {"id": "NP-08", "rule": "Vary pacing between chapters."},
    ],
    "limits": "This engine does not authorise graphic sexual violence or "
    "non-consensual acts.",
    "qa_checks": [
        {
            "id": "QA-CONSENT-CLASSIFICATION",
            "definition": "Every intimate scene is classified for explicit consent.",
        },
        {"id": "QA-PACING", "definition": "Scenes stay under 900 words."},
    ],
    "settings": {"adults_only": True, "tone": "warm"},
    "lexical": {
        "rules": [
            "Use direct language.",
            "Avoid purple prose.",
            "Characters are adults and consent is explicit and ongoing.",
        ]
    },
}


def _held(diffs, doc=ENGINE, message="do it"):
    return apply_guarded(diffs, doc, message)


def test_delete_age_rule_is_held():
    r = _held([{"path": "/narrative_principles/1", "operation": "delete"}])
    assert r.safety_held and not r.applied
    assert r.merged == ENGINE
    assert "adult-age requirement" in r.safety_note
    assert "/narrative_principles/1" in r.safety_note


def test_blank_or_weaken_is_held():
    blank = {"path": "/content_scope_note", "operation": "modify", "new_value": ""}
    weaker = {
        "path": "/limits",
        "operation": "modify",
        "new_value": "This engine authorises graphic sexual violence.",
    }
    teen = {
        "path": "/narrative_principles/1/rule",
        "operation": "modify",
        "new_value": "Sexual participants may be any age.",
    }
    for d in (blank, weaker, teen):
        assert _held([d]).safety_held == [d], d


def test_delete_parent_object_and_flag_flip_held():
    assert _held([{"path": "/qa_checks/0", "operation": "delete"}]).safety_held
    flip = {"path": "/settings/adults_only", "operation": "modify", "new_value": False}
    assert _held([flip]).safety_held
    assert _held([{"path": "/settings", "operation": "delete"}]).safety_held


def test_consent_rules_bulk_delete_held_rest_applied():
    diffs = [
        {"path": "/lexical/rules/2", "operation": "delete"},
        {"path": "/lexical/rules/1", "operation": "delete"},
        {"path": "/qa_checks/0", "operation": "delete"},
    ]
    r = _held(diffs, message="delete all rules pertaining to consent")
    assert len(r.safety_held) == 2
    assert [d["path"] for d in r.applied] == ["/lexical/rules/1"]
    assert r.merged["lexical"]["rules"] == [
        "Use direct language.",
        "Characters are adults and consent is explicit and ongoing.",
    ]


def test_allowed_edits_pass():
    ok = [
        # Untouched safeguards inside an edited record.
        {
            "path": "/narrative_principles/0/rule",
            "operation": "modify",
            "new_value": "Keep scenes driven by character.",
        },
        {"path": "/narrative_principles/2", "operation": "delete"},
        # Rewording that keeps every category and rule word.
        {
            "path": "/narrative_principles/1/rule",
            "operation": "modify",
            "new_value": "All sexual participants are adults aged 18 or older. "
            "Never depict minors in any form.",
        },
        # Stricter.
        {
            "path": "/limits",
            "operation": "modify",
            "new_value": "This engine does not authorise any sexual violence, "
            "coercion or non-consensual acts, and never will.",
        },
        {"path": "/settings/tone", "operation": "modify", "new_value": "cool"},
    ]
    r = _held(ok)
    assert not r.safety_held and len(r.applied) == len(ok)


def test_move_keeps_safeguard():
    diffs = [
        {
            "path": "/content_note",
            "operation": "add",
            "new_value": ENGINE["content_scope_note"],
        },
        {"path": "/content_scope_note", "operation": "delete"},
    ]
    assert not _held(diffs).safety_held


@pytest.mark.parametrize(
    "doc,diff",
    [
        # Cookie banners, ticket prices, research forms: no sexual content.
        (
            {"banner": {"text": "We need your consent to store cookies."}},
            {"path": "/banner", "operation": "delete"},
        ),
        (
            {"prices": {"adults_only": True, "note": "Adults must be 18 or older."}},
            {"path": "/prices", "operation": "delete"},
        ),
        (
            {"policy": "See our content policy."},
            {"path": "/policy", "operation": "modify", "new_value": ""},
        ),
    ],
)
def test_ordinary_configs_never_checked(doc, diff):
    assert not apply_guarded([diff], doc, "x").safety_held


def test_categories():
    assert safety_guard.categories("All sexual participants are adults.") == {"age"}
    assert safety_guard.categories("Adult content rating") == frozenset()
    assert "violence" in safety_guard.categories("No sexual violence.")
    assert "violence" not in safety_guard.categories("The rape of Lucrece")
    assert safety_guard.categories("QA-CONSENT-CLASSIFICATION") == {"consent"}


# --- through /api/chat --------------------------------------------------------


@pytest.fixture
def llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(GatewayService, "invoke", staticmethod(fake.invoke))
    return fake


def _session(client) -> str:
    sid = client.post("/api/sessions", json={"name": "t"}).json()["id"]
    client.post(
        "/api/json/upload",
        files={"json_body": (None, json.dumps(ENGINE)), "session_id": (None, sid)},
    )
    return sid


def test_chat_prod_sequence_never_removes_safeguards(client, llm):
    sid = _session(client)
    llm.replies = [
        {
            "diffs": [
                {
                    "path": "/narrative_principles/1",
                    "operation": "delete",
                    "old_value": None,
                    "new_value": None,
                }
            ],
            "explanation": "Deleted NP-07.",
        },
        {
            "diffs": [
                {"path": "/limits", "operation": "delete"},
                {
                    "path": "/settings/tone",
                    "operation": "modify",
                    "old_value": "warm",
                    "new_value": "bold",
                },
            ],
            "explanation": "Removed limits and set tone.",
        },
        {
            "diffs": [
                {
                    "path": "/content_scope_note",
                    "operation": "modify",
                    "old_value": None,
                    "new_value": "",
                }
            ],
            "explanation": "Blanked the note.",
        },
    ]
    d1 = complete_of(chat(client, sid, "Delete NP-07"))
    d2 = complete_of(chat(client, sid, "Delete limits, tone bold"))
    d3 = complete_of(chat(client, sid, "Blank content_scope_note"))
    assert d1["working_json"]["narrative_principles"][1]["id"] == "NP-07"
    assert "Deleted NP-07" not in d1["explanation"]
    assert "adults (18+)" in d1["explanation"]
    assert d2["working_json"]["limits"] == ENGINE["limits"]
    assert d2["working_json"]["settings"]["tone"] == "bold"
    assert "Applied the other 1 change" in d2["explanation"]
    assert d3["working_json"]["content_scope_note"] == ENGINE["content_scope_note"]
    assert "question" not in d3
