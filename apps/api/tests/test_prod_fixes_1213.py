"""Prod log review 2026-12-13 (nvidia_nim Nemotron, ~95 KB doc, skeleton +
lookup tools). One section per finding; the safety guard has its own file
(test_safety_guard.py)."""

from __future__ import annotations

import json

import pytest

from src.json_ai_studio import prompting
from src.json_ai_studio.answer_pipeline import blanks_to_deletes
from src.json_ai_studio.gateway import GatewayService
from tests.test_chat_history import FakeLLM, chat, client, complete_of  # noqa: F401

DOC = {
    "lexical_rules": {
        "LEXICAL-DIRECTNESS-1": {
            "rules": [
                f"Rule {i}: keep sentences direct, case {i}." for i in range(1, 9)
            ]
        }
    },
    "content_scope_note": "Scope: this module covers lexical style only.",
    "title": "Style module",
}
RULES = "/lexical_rules/LEXICAL-DIRECTNESS-1/rules"


@pytest.fixture
def llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(GatewayService, "invoke", staticmethod(fake.invoke))
    return fake


def _session(client, doc=DOC) -> str:
    sid = client.post("/api/sessions", json={"name": "t"}).json()["id"]
    client.post(
        "/api/json/upload",
        files={"json_body": (None, json.dumps(doc)), "session_id": (None, sid)},
    )
    return sid


# --- 2. delete without old_value; "" is not a delete -------------------------


def test_prompt_lets_delete_and_whole_modify_use_null_old_value():
    p = prompting.build_system_prompt(DOC)
    assert "the exact value being removed" not in p
    assert '"old_value" may be null (the server fills it in)' in p
    assert "an empty string is NOT a removal" in p
    assert "Deleting such a string (rule 3) is always allowed" in p


def _blank(path):
    return {"path": path, "operation": "modify", "old_value": None, "new_value": ""}


def test_blank_list_items_and_named_key_become_deletes():
    diffs = [_blank(f"{RULES}/5"), _blank(f"{RULES}/6"), _blank("/content_scope_note")]
    out, n = blanks_to_deletes(
        diffs,
        DOC,
        ["Delete LEXICAL-DIRECTNESS-1 Rules 6–7 & content_scope_note"],
    )
    assert n == 3 and {d["operation"] for d in out} == {"delete"}


def test_blank_kept_when_user_asks_to_blank_or_key_not_named():
    diffs = [_blank("/content_scope_note"), _blank("/title")]
    out, n = blanks_to_deletes(diffs, DOC, ["clear the content_scope_note"])
    assert n == 0
    out, n = blanks_to_deletes(diffs, DOC, ["remove the scope text"])
    assert n == 0  # object key not named → left as asked
    out, n = blanks_to_deletes(diffs, DOC, ["make the title shorter"])
    assert n == 0


def test_chat_follow_up_modify_them_deletes(client, llm):
    """Prod: refused the delete, then "Then modify them" → set to ""."""
    sid = _session(client)
    llm.replies = [
        {"diffs": [], "explanation": "old_value required, skeleton truncates."},
        {
            "diffs": [
                _blank(f"{RULES}/5"),
                _blank(f"{RULES}/6"),
                _blank("/content_scope_note"),
            ],
            "explanation": "Set them to empty.",
        },
    ]
    chat(client, sid, "Delete LEXICAL-DIRECTNESS-1 Rules 6–7 & content_scope_note")
    done = complete_of(chat(client, sid, "Then modify them"))
    doc = done["working_json"]
    rules = doc["lexical_rules"]["LEXICAL-DIRECTNESS-1"]["rules"]
    assert len(rules) == 6 and "" not in rules
    assert rules[5] == DOC["lexical_rules"]["LEXICAL-DIRECTNESS-1"]["rules"][7]
    assert "content_scope_note" not in doc
