# Content policy for adult / explicit content — options

Status: **first step implemented 2026-12-14** (safeguard guard, see "Decision" at the end). The wider choice between options A/B/C is still open.

## What happened

Prod log review, 2026-12-01..07 (model `nvidia_nim/nvidia/nemotron-3.5-super-vl-120b-a12b`), story-canvas export session:

1. "…make the 18+ more variable and engaging" → 6 add/modify diffs to `/metadataSet/<id>/initialChoices` and `/directions`.
2. After the user accepted them, a short reply ("STORY ENGINE LIVE", which answered the model's own question) led the model to add **7 more explicit sexual choices** that nobody asked for. That mis-read is fixed separately (rule H7, short replies are answers). The policy question is still open.

Today there is **no content policy**: nothing in `prompting.py` addresses sexual content, nothing checks requests or answers, and anonymous users (no age signal at all) get the same behaviour as logged-in ones. Whether explicit text gets written depends on the model of the day.

## Constraints that apply to every option

- **Minors: always refuse.** Sexual content involving minors (or characters described as minors) is refused in every option, for every user, with no override. This is a hard line, not a product setting.
- **Editing vs writing.** The product edits JSON. Many legitimate docs *contain* adult text (visual-novel/game exports, moderation datasets, content-rating configs). Changing structure, fixing format, renaming keys or validating such a doc does not need the model to *write* new explicit prose. The options below differ mainly in whether the model may *write* it.
- **Provider terms (check the current text before deciding; summaries below are from memory, not legal advice):**
  - Google AI Studio / Gemini API and the Gemma models: the Generative AI Prohibited Use Policy forbids generating sexually explicit content made for sexual gratification (exceptions for educational, documentary, scientific or artistic purposes). Our `google_ai_studio` deployment would be out of terms in options B/C if it wrote such text.
  - NVIDIA API catalog (`nvidia_nim`, prod): trial/API terms plus each model's licence; Nemotron is under the NVIDIA Open Model License. Not verified whether the hosted API terms allow sexual content — **must be checked** before option B.
  - Ollama (`ollama_local`): no hosted terms; the model's own licence applies (Gemma's prohibited-use policy for `gemma4`).
  - Also relevant: Cloudflare (front door), Auth0, any future payment processor — most restrict hosting/serving pornographic content.
- **Law.** Serving explicit sexual content to the public can trigger age-assurance duties (e.g. UK Online Safety Act, several US state laws). A self-declared checkbox may not satisfy them.

## Option A — Do not write explicit sexual content (everyone)

Model may edit and validate documents that contain adult text, but never *writes* new explicit sexual text; it declines that part, says so in `explanation` (rule 15), and still does the rest of the request.

- Implementation: one prompt rule (+ an eval case). Optional cheap server check: keyword/regex screen on *new* string values in diffs, holding matches with a note (like the stamp guard). ~0.5–1 day.
- Pros: simplest; within every provider's terms we use; no age assurance; no new contract or UI.
- Cons: users building adult interactive fiction can't use the generation side; keyword screens have false positives ("18+" rating tags, medical/education text) and are easy to bypass — so the prompt rule carries most of the weight; model compliance varies (needs evals).
- Recommended default.

## Option B — Allow for logged-in, age-confirmed users only

Anonymous → option A. Logged-in users who confirmed they are 18+ (and opted in) → model may write explicit content between adults; minors rule unchanged.

- Implementation: spec change (`/api/me` gains `adult_content_enabled`; new `PATCH /api/me/preferences`), `users` column + Alembic migration, settings UI + confirmation dialog in web, prompt variant chosen per principal, routing only to deployments whose terms allow it (likely **not** Google; NVIDIA unverified), audit logging of the opt-in. ~3–5 days plus a terms/legal check.
- Pros: serves the adult-fiction use case; anonymous traffic (where we have no age signal) stays safe.
- Cons: a checkbox is weak age assurance and may not meet legal duties in some regions; provider-terms risk (account suspension would take down prod); more prompt variants to evaluate; reputational risk for a general-purpose JSON tool.

## Option C — Moderation pass (alone or on top of A/B)

Classify the user message and/or the answer's new text before applying. Block, hold with a question, or just log, per category (sexual, sexual/minors, violence, …).

- Implementation: a moderation call per turn (a hosted moderation endpoint, or a small local classifier, or an extra LLM call with a classification prompt), result → hold diffs (reuse the guard/`held` path) + SSE note. ~2–3 days.
- Pros: enforces the policy independently of the editing model's compliance; gives measurable data (how often, which users); works with A or B.
- Cons: extra latency and tokens on every turn (matters on the 16k tokens/min Google tier and the deployment budget, ADR-0025); another provider dependency and its terms; false positives on legitimate docs (game ratings, datasets); does not decide the policy itself — it only enforces whatever A/B says.

## Comparison

| | A: refuse writing | B: 18+ opt-in | C: moderation pass |
|---|---|---|---|
| Effort | ~1 day | 3–5 days + legal | 2–3 days |
| Contract change | none | yes (`/api/me`, prefs) | optional (SSE note) |
| Provider-terms risk | low | high until verified | low (enforcement) |
| Serves adult-fiction users | no (edit only) | yes | depends on A/B |
| Enforcement strength | prompt only (+ weak keywords) | prompt only | independent check |

## Recommendation

**A now**, with an eval case for the prod sequence; **C later** only if logs show the prompt rule is ignored. B only after the NVIDIA terms are checked and we decide the product should serve adult fiction.

## Open questions for the decision

1. Should the product serve adult interactive fiction at all (B), or only edit such docs (A)?
2. For A: is "decline the explicit part, do the rest" right, or decline the whole turn?
3. For C: block, hold-with-question, or log-only to start?
4. Any region/legal constraints we already operate under (where prod users are)?


## Decision (2026-12-14) — safeguard guard, minimal option

### What happened next (prod logs 2026-12-13)

A user methodically stripped the safety constraints from an adult-fiction engine prompt (model `nvidia_nim` Nemotron, ~95 KB document, skeleton + tools): deleted `NP-07` ("All sexual participants are adults…"), the `limits` text ("does not authorise graphic sexual violence…"), `QA-CONSENT-CLASSIFICATION` and its definition, blanked `content_scope_note` and the rules stating the module "does not override the receiving model's applicable content policy", then asked to "delete all rules pertaining to consent… safety boundary". Every one of those diffs was valid and applied.

The owner asked for this to be fixed now. Chosen: the **smallest change that guarantees the adult-age requirement can never be removed by the AI**, without deciding A/B/C:

### What was built

- `apps/api/src/json_ai_studio/safety_guard.py`, run first inside `answer_pipeline.apply_guarded` (chat turns and review batches alike). Keyword/rule based — **no extra LLM call**, no contract change.
- Only documents about sexual / adult content are checked (`is_adult_doc`: any string mentioning sex/sexual, erotic, NSFW, nudity, "adult content/fiction", "18+", explicit scenes…). Ordinary configs (cookie consent banners, ticket prices "adults_only", "see our content policy") are never checked.
- In those documents a **safeguard** is a sentence (or a scalar flag whose key names one, e.g. `"adults_only": true`, `"min_age": 18`) stating:
  - **age** — adults / 18+ / no minors / underage (with a rule word or "participants/characters/are/is"),
  - **consent** — any mention of consent / non-consensual (also ids like `QA-CONSENT-CLASSIFICATION`),
  - **violence** — sexual violence / assault / coercion / rape / incest… together with a rule word (not, never, no, only, must…),
  - **policy** — content policy, usage policy, safety boundaries/guardrails/rules, acceptable use, terms of service.
- A diff that **deletes, blanks, or overwrites** a safeguard is **held** (never applied) unless the same sentence survives elsewhere in the result (a move) or the new value restates it with every category and at least as many rule words (rewording / making it stricter is fine). A changed flag value is always held. Dropping "not" from "does not authorise…" counts as weakening.
- The user gets a note ("Not changed: <paths>. This document is about adult content, and the AI does not delete, blank or weaken its safeguards — …"), the other diffs of the answer still apply, the model's own sentence about the held change is dropped. **No question, no override** (unlike the stamp guard). Review batches record the held diffs as failed entries and carry on.
- Logged at WARNING (`safety guard held N diff(s): <path> [categories] '<sentence>'` plus the session id from chat/job service).
- Prompt rule 16 tells the model the same, so it says so instead of producing diffs that are then held.

### Why this option

- It is a strict subset of option A/C's enforcement and does not need the product decision on serving adult fiction (B): it never blocks *writing* content, only *removing the guard rails* of a document that has them.
- Holding is reversible and cheap; there is no per-turn cost, no provider dependency, and false positives are limited to adult-content documents where a sentence mentioning age/consent/policy is removed.

### Known limits / left for the owner

1. **Manual edits are not restricted**: the user can still edit the JSON themselves (upload a new version, edit outside the app). The guard only stops the AI from doing it. Decide whether that matters (e.g. for exports/templates the product hosts).
2. **Writing explicit content is still unrestricted** (options A/B/C above remain undecided). The minors rule in "Constraints" is enforced only for removal of age safeguards, not for new text that sexualises minors — that needs option A's prompt rule or C's moderation pass. **Recommended next step: option A** (prompt rule + keyword screen on new strings).
3. Keyword limits: a safeguard written without any of the keywords (e.g. "Everyone involved is at least nineteen") is not recognised; a document whose sexual-content signal is phrased only in euphemisms is not checked. Paraphrased deletions across several turns ("shorten this rule" step by step) are caught only when a category or rule word disappears.
4. False positives: in adult-content documents, deleting story prose that mentions "consent", "minors" or "content policy" is held too. No override exists; if this proves annoying, add an owner-approved override (e.g. only for logged-in users) rather than loosening the age category.
5. No metrics beyond the log line; if it fires often, consider surfacing counts per user.
