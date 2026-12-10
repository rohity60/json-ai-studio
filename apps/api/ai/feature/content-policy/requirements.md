# Content policy for adult / explicit content — options (DECISION NEEDED)

Status: **proposal, not implemented.** Pick an option (or a combination) before any code is written.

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
