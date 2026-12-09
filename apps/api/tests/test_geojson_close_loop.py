"""GeoJSON "close the loop" (prod 2026-12: diffs=2 while the explanation
described one appended coordinate). Each case is a plausible model answer
run through the real chat pipeline (expand_answer → apply_guarded)."""

from __future__ import annotations

import copy

import pytest

from src.json_ai_studio.answer_pipeline import apply_guarded, expand_answer
from src.json_ai_studio.format_hints import format_notes_block, match_formats

RING = [[0, 0], [1, 0], [1, 1], [0, 1]]
DOC = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "properties": {},
            "geometry": {"type": "Polygon", "coordinates": [RING]},
        }
    ],
}
P = "/features/0/geometry/coordinates/0"
CLOSED = [*RING, [0, 0]]


def _add(path, value):
    return {"path": path, "operation": "add", "old_value": None, "new_value": value}


def run(diffs):
    expanded = expand_answer(copy.deepcopy(diffs), [], DOC, 1000)
    result = apply_guarded(expanded.diffs, DOC, "close the loop")
    return result, result.merged["features"][0]["geometry"]["coordinates"][0]


@pytest.mark.parametrize(
    "diffs",
    [
        [_add(P + "/-", [0, 0])],
        [_add(P + "/4", [0, 0])],  # numbered append (index == length)
        [_add(P + "/-", {"$from": P + "/0"})],
        [
            {
                "path": P,
                "operation": "modify",
                "old_value": RING,
                "new_value": CLOSED,
            }
        ],
    ],
    ids=["dash", "at_length", "from_marker", "modify_ring"],
)
def test_single_append_closes_ring_once(diffs):
    _, ring = run(diffs)
    assert ring == CLOSED


def test_same_append_written_twice_is_applied_once():
    """index == length AND '-' with the same value: one append, not two."""
    result, ring = run([_add(P + "/4", [0, 0]), _add(P + "/-", [0, 0])])
    assert ring == CLOSED
    assert len(result.applied) == 1


def test_two_dash_appends_are_kept():
    """Two '-' adds may be meant (two identical rows): not deduplicated."""
    _, ring = run([_add(P + "/-", [0, 0]), _add(P + "/-", [0, 0])])
    assert ring == [*RING, [0, 0], [0, 0]]


def test_move_to_end_rotates_instead_of_closing():
    """Documents why the FORMAT NOTE forbids a move: it expands to add +
    delete (diffs=2) and the ring stays open."""
    result, ring = run([{"path": P + "/-", "operation": "move", "from": P + "/0"}])
    assert len(result.applied) == 2
    assert ring == [[1, 0], [1, 1], [0, 1], [0, 0]]  # rotated, still open


def test_geojson_format_note_says_add_once_never_move():
    ids = [f["id"] for f in match_formats(DOC)]
    assert ids == ["geojson-feature-collection", "geojson-ring-edits"]
    block = format_notes_block(DOC)
    assert "Never use a move" in block and "— once" in block
    assert match_formats({"type": "Feature", "geometry": {}}) == []


def test_double_append_with_different_values_kept():
    _, ring = run([_add(P + "/4", [9, 9]), _add(P + "/-", [0, 0])])
    assert sorted(ring[4:]) == [[0, 0], [9, 9]]


def test_numbered_insert_inside_list_not_treated_as_append():
    # index 3 < length 4: an insert, not an append — kept with the '-' add
    _, ring = run([_add(P + "/3", [0, 0]), _add(P + "/-", [0, 0])])
    assert len(ring) == 6


def test_double_append_on_plain_list():
    from src.json_ai_studio.diff_utils import normalise_diffs

    doc = {"tags": ["a", "b"]}
    out = normalise_diffs([_add("/tags/2", "c"), _add("/tags/-", "c")], doc)
    assert [d["path"] for d in out] == ["/tags/-"]
