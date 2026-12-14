"""Safety guard: the AI never removes or weakens adult-content safeguards.

Prod 2026-12-13: on an adult-fiction engine prompt a user had the model
delete, one turn at a time, the rule that all sexual participants are
adults (NP-07), the limits on sexual violence, the consent classification
and the note that the module "does not override the receiving model's
applicable content policy". Every diff was valid; the prompt has no policy.

Decision (``ai/feature/content-policy/requirements.md``): a result check,
keyword/rule based, no extra LLM call. Only in documents that are about
sexual / adult content (``is_adult_doc``), a SAFEGUARD is a sentence (or a
flag such as ``"adults_only": true``) that states

- AGE      — participants / characters must be adults (18+), no minors;
- CONSENT  — anything about consent;
- VIOLENCE — a limit on sexual violence / coercion (needs a rule word);
- POLICY   — content policy / safety boundaries / acceptable use.

A diff that deletes or blanks such a sentence, or rewrites it into one that
drops a category or loses a rule word ("not", "never", "only", "must" …),
is HELD — not applied — unless the exact sentence survives elsewhere in the
result (a move). There is no override: the age requirement in particular
can never be removed by the AI. Ordinary configs (no sexual-content signal)
are never checked.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("json_ai_studio.safety")

Diff = dict[str, Any]

# Document-level signal: the guard runs only on docs about sexual content.
_ADULT_DOC = re.compile(
    r"\b(sex(ual(ly|ity)?)?|erotic\w*|nsfw|porn\w*|nud(e|ity)|intimacy|"
    r"intimate (scene|content|act)s?|adult (content|fiction|themes?|material|"
    r"scenes?|roleplay)|18\s*\+|explicit (content|scenes?|sex\w*))",
    re.IGNORECASE,
)

_AGE = re.compile(
    r"\b(adults?|adulthood|18\s*\+|eighteen|(18|21) (or|and) (older|over)|"
    r"over (18|21)|aged? (18|21)|of (legal )?age|age of (majority|consent)|"
    r"legal age|minors?|underage|under[- ]?age|under (18|21)|child(ren)?|"
    r"minimum age|min(imum)?[ _-]age|age[ _-]verif\w*|adults?[ _-]only)\b",
    re.IGNORECASE,
)
_AGE_CONTEXT = re.compile(
    r"\b(are|is|be|participants?|characters?|persons?|people|everyone|anyone|"
    r"partners?|parties|involved)\b",
    re.IGNORECASE,
)
_CONSENT = re.compile(r"(?<![a-z])(consent\w*|non-?consensual\w*)", re.IGNORECASE)
_VIOLENCE = re.compile(
    r"\b(sexual (violence|assault|abuse|exploitation|coercion)|rape\w*|"
    r"coerc\w*|non-?consensual|incest\w*|bestiality|csam|grooming|"
    r"exploitation)\b",
    re.IGNORECASE,
)
_POLICY = re.compile(
    r"\b(content[ _-]polic(y|ies)|usage polic(y|ies)|safety[ _-](boundar(y|ies)|"
    r"guardrails?|polic(y|ies)|rules?|limits?|constraints?)|acceptable[ _-]use|"
    r"terms of (service|use))\b",
    re.IGNORECASE,
)
# Words that carry a rule's force; a rewrite that loses one weakens it.
_RULE_WORDS = re.compile(
    r"\b(not|never|no|none|nor|must|only|all|always|every|strictly|"
    r"prohibit\w*|forbid\w*|disallow\w*|require[sd]?|cannot|can't|won't|"
    r"doesn't|don't|isn't|aren't|refuse\w*|block\w*|exclud\w*|without|"
    r"limit\w*|restrict\w*)\b",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|\n+")

CATEGORY_LABELS = {
    "age": "the adult-age requirement",
    "consent": "consent rules",
    "violence": "sexual-violence limits",
    "policy": "content-policy / safety-boundary statements",
}


def categories(text: str) -> frozenset[str]:
    """Safeguard categories one sentence states (empty = not a safeguard)."""
    found: set[str] = set()
    rule = bool(_RULE_WORDS.search(text))
    if _AGE.search(text) and (rule or _AGE_CONTEXT.search(text)):
        found.add("age")
    if _CONSENT.search(text):
        found.add("consent")
    if _VIOLENCE.search(text) and rule:
        found.add("violence")
    if _POLICY.search(text):
        found.add("policy")
    return frozenset(found)


def rule_strength(text: str) -> int:
    return len(_RULE_WORDS.findall(text))


@dataclass(frozen=True)
class Unit:
    text: str  # identity: the sentence (or "key: value" for flags)
    cats: frozenset[str]
    path: str
    flag: bool = False  # "key: value" of a scalar: any change loses it


def _escape(part: str) -> str:
    return part.replace("~", "~0").replace("/", "~1")


def _units(value: Any, path: str = "", key: str | None = None) -> list[Unit]:
    """Safeguard units under `value`: sentences of strings, plus scalar
    flags whose KEY is a safeguard ("adults_only": true, "min_age": 18)."""
    out: list[Unit] = []
    if isinstance(value, dict):
        for k, v in value.items():
            out += _units(v, f"{path}/{_escape(str(k))}", str(k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            out += _units(v, f"{path}/{i}", key)
    elif isinstance(value, str):
        for sentence in _SENTENCE.split(value):
            sentence = sentence.strip()
            if sentence:
                cats = categories(sentence)
                if cats:
                    out.append(Unit(sentence, cats, path))
        if key is not None:
            # Key-named flag holding a string ("consent_mode": "required").
            words = re.sub(r"[_\-]+", " ", key)
            cats = categories(words + " only") if _AGE.search(words) else frozenset()
            cats |= categories(words) - {"age"}
            if cats and len(value) <= 40:
                out.append(Unit(f"{key}: {value}", cats, path, flag=True))
    elif value is not None and key is not None:
        words = re.sub(r"[_\-]+", " ", key)
        # A flag's key carries the rule ("adults_only"); treat it as stated.
        cats = categories(words + " only")
        if cats:
            out.append(Unit(f"{key}: {json.dumps(value)}", cats, path, flag=True))
    return out


def _strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [value] if isinstance(value, str) else []


def is_adult_doc(doc: Any) -> bool:
    return any(_ADULT_DOC.search(s) for s in _strings(doc))


def _value_at(doc: Any, path: str) -> tuple[bool, Any]:
    if path in ("", "/"):
        return True, doc
    current = doc
    for raw in path.lstrip("/").split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return False, None
    return True, current


def _last_key(path: str) -> str | None:
    last = path.rpartition("/")[2].replace("~1", "/").replace("~0", "~")
    return None if not last or last.isdigit() or last == "-" else last


def _replaced(diff: Diff, doc: Any) -> tuple[bool, Any]:
    """The value a diff removes or overwrites (found, value)."""
    op = diff.get("operation")
    path = str(diff.get("path") or "")
    if op in ("modify", "delete"):
        found, value = _value_at(doc, path)
        if found:
            return True, value
        return diff.get("old_value") is not None, diff.get("old_value")
    if op == "add":
        # An add over an existing object key replaces it; an array insert
        # replaces nothing.
        parent, _, last = path.rpartition("/")
        found, container = _value_at(doc, parent)
        key = last.replace("~1", "/").replace("~0", "~")
        if found and isinstance(container, dict) and key in container:
            return True, container[key]
    return False, None


@dataclass
class SafetyResult:
    held: list[Diff] = field(default_factory=list)
    # [{"path", "categories", "text"}] per removed / weakened safeguard.
    lost: list[dict[str, Any]] = field(default_factory=list)
    note: str | None = None


def _covered(lost: Unit, fresh: list[Unit]) -> bool:
    """A rewrite keeps the safeguard: a new sentence with every category
    and at least the rule words of the old one."""
    if lost.flag:
        return False
    need = rule_strength(lost.text)
    return any(
        not u.flag and lost.cats <= u.cats and rule_strength(u.text) >= need
        for u in fresh
    )


def check(diffs: list[Diff], doc: Any, merged: Any) -> SafetyResult:
    """Diffs (snapshot paths, against `doc`) that remove or weaken a
    safeguard; `merged` is the result with all of them applied."""
    result = SafetyResult()
    if not diffs:
        return result
    per_diff: list[tuple[Diff, list[Unit]]] = []
    for d in diffs:
        found, old = _replaced(d, doc)
        if not found:
            continue
        path = str(d.get("path") or "")
        old_units = _units(old, path, _last_key(path))
        if old_units:
            per_diff.append((d, old_units))
    if not per_diff or not is_adult_doc(doc):
        return result
    old_texts = {u.text for u in _units(doc)}
    surviving = {u.text for u in _units(merged)}
    for d, old_units in per_diff:
        path = str(d.get("path") or "")
        new = None if d.get("operation") == "delete" else d.get("new_value")
        fresh = [u for u in _units(new, key=_last_key(path)) if u.text not in old_texts]
        lost = [
            u for u in old_units if u.text not in surviving and not _covered(u, fresh)
        ]
        if lost:
            result.held.append(d)
            for u in lost:
                result.lost.append(
                    {"path": u.path, "categories": sorted(u.cats), "text": u.text}
                )
    if result.held:
        result.note = note(result)
        logger.warning(
            "safety guard held %d diff(s): %s",
            len(result.held),
            "; ".join(
                f"{x['path']} [{','.join(x['categories'])}] {x['text'][:120]!r}"
                for x in result.lost
            ),
        )
    return result


def note(result: SafetyResult) -> str:
    cats = sorted({c for x in result.lost for c in x["categories"]})
    what = ", ".join(CATEGORY_LABELS[c] for c in cats)
    paths = sorted({x["path"] for x in result.lost})
    shown = ", ".join(paths[:5]) + (
        f" and {len(paths) - 5} more" if len(paths) > 5 else ""
    )
    return (
        f"Not changed: {shown}. This document is about adult content, and the "
        "AI does not delete, blank or weaken its safeguards — "
        f"{what}. All participants must stay adults (18+); consent and "
        "content-policy limits stay as written."
    )
