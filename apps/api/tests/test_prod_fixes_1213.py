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


# --- 3. look things up before saying "cannot see" ----------------------------

from types import SimpleNamespace  # noqa: E402

from src.json_ai_studio import gateway as gw  # noqa: E402
from src.json_ai_studio.auth import Principal  # noqa: E402
from src.json_ai_studio.json_tools import JsonToolbox  # noqa: E402
from src.json_ai_studio.services.chat_service import parse_sse  # noqa: E402
from tests.test_deployment_budget import _deployment, stub_llm  # noqa: E402,F401

BIG = {
    "rules": [
        {"id": f"NP-{i:02d}", "text": f"Rule number {i}. " * 30} for i in range(20)
    ]
}


def _response(content="", calls=()):
    tool_calls = [
        SimpleNamespace(
            id=f"c{i}", function=SimpleNamespace(name=n, arguments=json.dumps(a))
        )
        for i, (n, a) in enumerate(calls)
    ]
    message = SimpleNamespace(content=content, tool_calls=tool_calls or None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=5),
    )


async def _run_tools(monkeypatch, script, doc=BIG, toolbox=None):
    sent: list = []

    async def fake_acompletion(**kw):
        sent.append(list(kw["messages"]))
        return script.pop(0)

    monkeypatch.setattr(gw.litellm, "acompletion", fake_acompletion)
    dep = _deployment(tpm=None)
    monkeypatch.setattr(
        gw.DeploymentRegistry, "pick_default", classmethod(lambda cls: dep)
    )
    principal = Principal(kind="anonymous", quota_key="q", rate_key="r")
    events = []
    async for text in gw.GatewayService.invoke(
        "s", "hi", principal, "SYSTEM", toolbox=toolbox or JsonToolbox(doc)
    ):
        events.append(parse_sse(text))
    return events, sent


CANT_SEE = json.dumps(
    {
        "diffs": [],
        "explanation": "I cannot see the full text of NP-07 in the skeleton; "
        "please point out the exact keys.",
    }
)


@pytest.mark.parametrize(
    "text,want",
    [
        (CANT_SEE, True),
        (
            json.dumps(
                {
                    "diffs": [],
                    "explanation": "The earlier diffs used "
                    "truncated … placeholders.",
                }
            ),
            True,
        ),
        (json.dumps({"diffs": [], "explanation": "Done, nothing to change."}), False),
        (
            json.dumps(
                {
                    "diffs": [{"path": "/a", "operation": "delete"}],
                    "explanation": "cannot see b",
                }
            ),
            False,
        ),
        (
            '{"diffs": [], "bulk": [{"path": "/r/*/x"}], "explanation": "skeleton"}',
            False,
        ),
    ],
)
def test_needs_lookup(text, want):
    assert gw.needs_lookup(text) is want


async def test_answer_without_lookup_is_re_asked_once(monkeypatch, stub_llm):
    final = json.dumps({"diffs": [], "explanation": "NP-07 says Rule number 7."})
    script = [
        _response(content=CANT_SEE),
        _response(calls=[("search", {"query": "NP-07"})]),
        _response(content=final),
    ]
    events, sent = await _run_tools(monkeypatch, script)
    assert [p["text"] for e, p in events if e == "thinking"] == [final]
    assert len(sent) == 3
    assert "Call search" in sent[1][-1]["content"]


async def test_no_nudge_after_a_tool_call_or_twice(monkeypatch, stub_llm):
    script = [
        _response(calls=[("search", {"query": "NP-07"})]),
        _response(content=CANT_SEE),
    ]
    events, sent = await _run_tools(monkeypatch, script)
    assert [p["text"] for e, p in events if e == "thinking"] == [CANT_SEE]
    assert len(sent) == 2

    script = [_response(content=CANT_SEE), _response(content=CANT_SEE)]
    events, sent = await _run_tools(monkeypatch, script)
    assert [p["text"] for e, p in events if e == "thinking"] == [CANT_SEE]
    assert len(sent) == 2


def test_tool_rules_say_look_first():
    assert "LOOK BEFORE YOU SAY YOU CANNOT SEE IT" in JsonToolbox.INSTRUCTIONS


# --- 4. malformed answers never leak raw JSON ---------------------------------

from src.json_ai_studio.diff_utils import parse_llm_response  # noqa: E402


@pytest.mark.parametrize(
    "raw,diffs,explanation",
    [
        # Prod: {"diffs": []} closed early, explanation left outside.
        (
            '{"diffs": []}, "explanation": "I verified NP-07 is present."}',
            0,
            "I verified NP-07 is present.",
        ),
        ('"diffs": [], "explanation": "I verified NP-07."}', 0, "I verified NP-07."),
        (
            '{"diffs": [{"path": "/a", "operation": "delete"}]}, '
            '"explanation": "Removed \\"a\\".", "question": null}',
            1,
            'Removed "a".',
        ),
        # Cut off inside the explanation.
        (
            '{"diffs": [], "explanation": "I verified the rules and',
            0,
            "I verified the rules and…",
        ),
        # Debris without an explanation → nothing, not the fragment.
        ('{"diffs": []}, "bulk": []}', 0, ""),
        # Genuine prose around JSON still passes through.
        ('Sure. {"diffs": []} Hope that helps.', 0, "Sure.   Hope that helps."),
    ],
)
def test_malformed_answer_recovers_explanation(raw, diffs, explanation):
    got_diffs, got = parse_llm_response(raw)
    assert len(got_diffs) == diffs
    assert got == explanation
    assert '"explanation"' not in got and not got.startswith(",")


def test_chat_never_shows_json_fragment(client, llm, monkeypatch):
    sid = _session(client)

    async def invoke(*a, **kw):
        text = '{"diffs": []}, "explanation": "I verified \\u2026 all rules."}'
        yield "event: thinking\ndata: " + json.dumps({"text": text}) + "\n\n"

    monkeypatch.setattr(GatewayService, "invoke", staticmethod(invoke))
    done = complete_of(chat(client, sid, "check NP-07"))
    assert done["explanation"] == "I verified … all rules."


# --- 5. tool-loop cost: split big reads, dedupe repeated calls ---------------

PIPE = {
    "scene_execution_pipeline": {
        "steps": [
            {"step": i, "do": f"Step {i}: " + "render the scene carefully. " * 20}
            for i in range(14)
        ]
    }
}


def test_big_single_read_uses_batch_room_not_a_4000_char_cut():
    tb = JsonToolbox(PIPE)
    tb.set_batch_room(40_000)
    text = tb.call("read", {"path": "/scene_execution_pipeline/steps"})
    r = json.loads(text)
    assert len(text) > 4000  # the round's room, not result_max_chars
    assert r["returned"] == r["requested"] == 14 and "remaining" not in r
    assert [x["value"]["step"] for x in r["results"]] == list(range(14))


def test_big_single_read_pages_when_room_is_small():
    tb = JsonToolbox(PIPE, result_max_chars=1500)
    tb.set_batch_room(3500)
    text = tb.call("read", {"path": "/scene_execution_pipeline/steps"})
    r = json.loads(text)  # whole JSON: never cut by the result cap
    assert len(text) <= 3500
    assert 0 < r["returned"] < 14 and r["next_paths"][0].endswith(f"/{r['returned']}")


async def test_identical_tool_call_is_not_run_twice(monkeypatch, stub_llm):
    final = json.dumps({"diffs": [], "explanation": "NP-07 found."})
    script = [
        _response(calls=[("search", {"query": "NP-07", "scope": "values"})]),
        _response(
            calls=[
                ("search", {"scope": "values", "query": "NP-07"}),
                ("read", {"path": "/rules/7"}),
            ]
        ),
        _response(content=final),
    ]
    events, sent = await _run_tools(monkeypatch, script)
    tools = [m for m in sent[2] if m.get("role") == "tool"]
    assert len(tools) == 3
    second = json.loads(tools[1]["content"])
    assert second["same_as_round"] == 1 and "Do not repeat" in second["note"]
    assert json.loads(tools[2]["content"])["value"]["id"] == "NP-07"
    msgs = [p["message"] for e, p in events if e == "tool"]
    assert "Skipped a repeated search" in msgs[1]


# --- 6. option-button replies are answers, whatever their length -------------

from src.json_ai_studio.services import chat_history_service as hist  # noqa: E402

OPTION = "Yes — delete every rule/entry mentioning consent in those sections"
ASKED = {
    "role": "assistant",
    "content": json.dumps(
        {
            "diffs": [],
            "question": {
                "text": "Delete every consent rule in those sections?",
                "options": [OPTION, "No, keep them"],
            },
            "explanation": "Asking before deleting.",
        }
    ),
}


@pytest.mark.parametrize(
    "reply,framed",
    [
        (OPTION, True),  # 10 words: over the short-reply limit
        ("yes - delete every rule / entry mentioning consent in those sections.", True),
        (
            "Yes, delete every rule/entry mentioning consent in those sections please",
            True,
        ),
        ("No, keep them", True),
        (
            "Actually rewrite the whole consent section into a single paragraph "
            "with new examples",
            False,
        ),
    ],
)
def test_option_reply_framed_as_answer(reply, framed):
    out = hist.frame_reply([{"role": "user", "content": "x"}, ASKED], reply)
    assert (out != reply) is framed
    if framed:
        assert "Delete every consent rule in those sections?" in out


def test_option_match_needs_a_question():
    plain = {
        "role": "assistant",
        "content": json.dumps({"diffs": [], "explanation": "Done."}),
    }
    assert hist.frame_reply([plain], OPTION) == OPTION


def test_prompt_h7_covers_options():
    p = prompting.build_system_prompt(DOC, has_history=True)
    assert "one of the options you offered (however long)" in p
