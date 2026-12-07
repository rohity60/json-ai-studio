"""Unit tests for fixes found by the live evals (2026-11-24)."""

from src.json_ai_studio.format_hints import format_notes_block, match_formats
from src.json_ai_studio.gateway import looks_like_tool_markup
from src.json_ai_studio.prompting import build_system_prompt

UASSET = {
    "$type": "UAssetAPI.UAsset, UAssetAPI",
    "NameMap": ["A", "MagazineStop"],
    "Imports": [{"ObjectName": "MagazineStop"}],
    "Exports": [{"ObjectName": "F"}],
}


def test_uassetapi_note_matches_and_explains_negative_indexes():
    assert [f["id"] for f in match_formats(UASSET)] == ["uassetapi-json"]
    block = format_notes_block(UASSET)
    assert "-2 → /Imports/1" in block and "StackNode -2" in block
    assert "uassetapi" not in str(match_formats({"Imports": [], "x": 1}))


def test_uassetapi_note_reaches_skeleton_prompt():
    assert "Package indexes" in build_system_prompt(UASSET, mode="skeleton")


def test_tool_markup_detection():
    assert looks_like_tool_markup('<tool_call>\n<function=read>{"path": "/x"}')
    assert looks_like_tool_markup('{"tool_calls": [{"name": "read"}]}')
    assert not looks_like_tool_markup('{"diffs": [], "explanation": "<function=x>"}')
    assert not looks_like_tool_markup("No changes needed.")
    assert not looks_like_tool_markup("")


def test_rule_11_requires_warning_for_explicit_invalid_value():
    prompt = build_system_prompt({"a": 1}, mode="inline")
    assert '"explanation" MUST warn' in prompt


STORY_CANVAS = {
    "exportVersion": 3,
    "exportedAt": "2026-12-03T10:00:00Z",
    "sourceContentOid": "c1",
    "sourceCanvasOid": "k1",
    "bucketRegion": "eu",
    "canvas": {"title": "Night shift"},
    "storyChat": {},
    "nodes": [{"id": "n1"}],
    "connections": [],
    "annotations": [],
    "metadataSet": {
        "n1": {
            "initialChoices": ["Go"],
            "directions": "Keep choices under 80 characters.",
        }
    },
}


def test_story_canvas_note_matches_prod_export_keys():
    assert [f["id"] for f in match_formats(STORY_CANVAS)] == ["story-canvas-export"]
    block = format_notes_block(STORY_CANVAS)
    assert "never change it" in block and "document's own text" in block
    partial = {k: v for k, v in STORY_CANVAS.items() if k != "metadataSet"}
    assert match_formats(partial) == []


def test_rule_14_import_failures_are_diagnosed_not_refused():
    prompt = build_system_prompt(STORY_CANVAS, mode="inline")
    assert "IT WON'T IMPORT" in prompt
    assert "never say you cannot diagnose external tools" in prompt
    assert "FORMAT NOTES — Story canvas export" in prompt


def test_rule_15_explanation_names_undone_parts():
    prompt = build_system_prompt({"a": 1}, mode="inline")
    assert "15. HONEST EXPLANATION" in prompt
    assert "which part you did NOT do" in prompt


def test_rules_14_15_and_story_notes_in_skeleton_prompt():
    prompt = build_system_prompt(STORY_CANVAS, mode="skeleton")
    assert "IT WON'T IMPORT" in prompt and "15. HONEST EXPLANATION" in prompt
    assert "FORMAT NOTES — Story canvas export" in prompt


def test_story_notes_need_the_whole_signature():
    graph = {"nodes": [], "connections": [], "canvas": {}}
    assert "story-canvas-export" not in str(match_formats(graph))
