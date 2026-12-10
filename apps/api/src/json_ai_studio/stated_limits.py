"""Limits a document states in its own text, checked by the server.

Story/game exports carry their rules as prose ("Each choice label must be
under 80 characters.", "Offer the player 3 choices."). Asked why such a
file would not import, the prod model (nemotron, live evals 2026-12-07)
found the rule but could not measure: 2/5 runs missed a 99-char choice,
once calling a 3-item list "2 entries". The server measures instead and
the prompt lists only the violations.

A limit applies inside the object whose string states it, to keys whose
name contains a word of the sentence ("choice" → initialChoices), so a
rule about choices never flags a description.
"""

from __future__ import annotations

import re
from typing import Any, Iterator

_MAX_LINES = 20
_MAYBE_LIMIT = re.compile(r"\d\s*[A-Za-z]")
_SENTENCE = re.compile(r"[^.!?\n]+")
_CHARS = re.compile(
    r"\b(under|less than|fewer than|at most|max(?:imum)?(?: of)?|up to|"
    r"no more than|within)\s+(\d+)\s*(?:characters|chars)\b",
    re.I,
)
_COUNT = re.compile(
    r"\b(exactly|only|at most|at least|max(?:imum)?(?: of)?|up to|no more than|"
    r"min(?:imum)?(?: of)?)?\s*\b(\d+)\s+([a-z]+)",
    re.I,
)
_MAX_WORDS = ("at most", "max", "up to", "no more than")
_MIN_WORDS = ("at least", "min")
_STRICT_WORDS = ("under", "less than", "fewer than")
# Sentence words that never name a field.
_STOP = {
    "each",
    "every",
    "must",
    "should",
    "have",
    "with",
    "that",
    "this",
    "keep",
    "make",
    "offer",
    "player",
    "user",
    "only",
    "than",
    "least",
}


def _esc(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def _strings(node: Any, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(v, f"{path}/{_esc(str(k))}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, f"{path}/{i}")


def _stem(word: str) -> str:
    w = word.lower()
    for suffix in ("es", "s"):
        if w.endswith(suffix) and len(w) - len(suffix) >= 4:
            return w[: -len(suffix)]
    return w


def _keys_for(sentence: str, obj: dict[str, Any], skip: str) -> list[str]:
    """Keys of obj (other than the limit's own) named by a sentence word."""
    stems = {
        _stem(w)
        for w in re.findall(r"[A-Za-z]{4,}", sentence)
        if w.lower() not in _STOP
    }
    return [
        k
        for k in obj
        if k != skip and any(s in str(k).lower() for s in stems if len(s) >= 4)
    ]


def _check_object(obj: dict[str, Any], path: str, out: list[str]) -> None:
    for key, text in obj.items():
        if not isinstance(text, str) or not _MAYBE_LIMIT.search(text):
            continue  # fast path: no "<number> <word>" → no limit stated
        for sentence in _SENTENCE.findall(text):
            for m in _CHARS.finditer(sentence):
                limit = int(m.group(2))
                strict = m.group(1).lower() in _STRICT_WORDS  # "under 80" → < 80
                for k in _keys_for(sentence[: m.start()], obj, key):
                    for p, s in _strings(obj[k], f"{path}/{_esc(str(k))}"):
                        if len(s) >= limit if strict else len(s) > limit:
                            out.append(
                                f'{p}: {len(s)} characters — breaks "{sentence.strip()}" '
                                f"(stated in {path}/{_esc(key)})"
                            )
            for m in _COUNT.finditer(sentence):
                n, noun = int(m.group(2)), m.group(3)
                if noun.lower() in ("characters", "chars"):
                    continue
                qual = (m.group(1) or "").lower()
                for k in _keys_for(noun, obj, key):
                    arr = obj[k]
                    if not isinstance(arr, list):
                        continue
                    if qual.startswith(_MAX_WORDS):
                        bad = len(arr) > n
                    elif qual.startswith(_MIN_WORDS):
                        bad = len(arr) < n
                    else:
                        bad = len(arr) != n
                    if bad:
                        out.append(
                            f"{path}/{_esc(str(k))}: {len(arr)} items — breaks "
                            f'"{sentence.strip()}" (stated in {path}/{_esc(key)})'
                        )


def find_violations(doc: Any) -> list[str]:
    out: list[str] = []

    def walk(node: Any, path: str) -> None:
        if len(out) >= _MAX_LINES:
            return
        if isinstance(node, dict):
            _check_object(node, path, out)
            for k, v in node.items():
                walk(v, f"{path}/{_esc(str(k))}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}/{i}")

    walk(doc, "")
    return list(dict.fromkeys(out))[:_MAX_LINES]


def violations_block(doc: Any) -> str:
    """Prompt section; "" when the document breaks none of its own rules."""
    lines = find_violations(doc)
    if not lines:
        return ""
    return (
        "STATED LIMITS BROKEN (measured by the server — rules the document "
        "states in its own text; trust these counts, do not recount; fix or "
        "report them, rule 11/14):\n" + "\n".join(f"- {line}" for line in lines)
    )


def introduced(before: Any, after: Any) -> list[str]:
    """Violations present in ``after`` but not in ``before`` (short form)."""
    old = set(find_violations(before))
    return [v for v in find_violations(after) if v not in old]
