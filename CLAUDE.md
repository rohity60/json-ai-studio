# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

JSON AI Studio — AI-powered JSON configuration management. Developers/PMs manage JSON configs via natural language chat. OpenAPI-first MVP scaffold.

## Quickstart

```bash
# API (Python 3.12+, FastAPI, uv)
cd apps/api && uv sync && uv run uvicorn src.json_ai_studio.main:app --reload
# → http://localhost:8000, Swagger at /docs

# Web (Next.js 15 app router, React 19, Tailwind 3, TypeScript)
cd apps/web && npm install && npm run dev
# → http://localhost:3000
```

API tests: `apps/api/tests/` (pytest + pytest-asyncio, FastAPI TestClient; LLM stubbed at `GatewayService.invoke`). Run: `cd apps/api && PYTHONPATH=. uv run pytest`. Workspace DB tests need the compose Postgres (`json_ai_studio_test` on :5433). No frontend tests, no linting, no CI.
Live model/prompt evals: `apps/api/evals/` (real LLM calls, outside the default test run; suite `prod_replay` replays the 2026-12-13/14 prod conversations on safe stand-in docs). Run `cd apps/api && uv run python evals/run_evals.py -d ollama_local -d nvidia_nim -r 3` after ANY prompt (`prompting.py`) or diff-repair (`diff_utils`) change; it gates on `evals/baselines.json` and writes `evals/reports/<ts>.md`. See `evals/README.md`.
Python files: always format with `black .` after editing (install via `uv add --dev black`).

## Structure

```
json-ai-studio/
├── openapi/spec.yaml            ← Single source of truth. 28 endpoints, 34 schemas. OpenAPI 3.1 YAML.
├── apps/api/                    ← FastAPI backend, layered per ADR-0013
│     └── src/json_ai_studio/
│           ├── main.py              ← Thin app factory: FastAPI init, lifespan (DB engine), CORS, include_router per controller.
│           ├── controllers/         ← APIRouters (health, sessions, versions, uploads, chat, diffs, explain, users). Map domain errors → HTTP codes.
│           ├── services/            ← Business logic (session, version, chat SSE, diff, user provisioning, credit quota). Only layer touching stores. errors.py = domain exceptions.
│           ├── db/session_store.py  ← SessionStore ABC + InMemorySessionStore singleton (ADR-0013, amends ADR-0006). Async interface, DB-ready seam.
│           ├── db/database.py       ← Async SQLAlchemy engine + session factory (ADR-0015). None when DATABASE_URL unset → anonymous-only mode.
│           ├── db/models_orm.py     ← SQLAlchemy ORM models (users table). Schema changes go through Alembic.
│           ├── models.py            ← Pydantic schemas (canonical wire format per ADR-0011).
│           ├── settings.py          ← pydantic-settings config: Auth0, DATABASE_URL, quota limits, LOG_* knobs (env vars / .env).
│           ├── logging_config.py    ← Env-driven logging (ADR-0017). Console + size-rotating file handler; captures uvicorn access logs. configure() called at import in main.py.
│           ├── auth.py              ← Principal resolution: anonymous X-API-Key or Auth0 bearer (ADR-0015) + sliding-window rate limiter.
│           ├── auth0_jwt.py         ← PyJWT + PyJWKClient RS256 token verification (JWKS cached 1h).
│           └── utils.py             ← deepdiff-based diff engine + business-rule validation (V-04: timeout > 0, retryCount <= 10).
│     └── alembic/                 ← Alembic migrations (async env.py). Run: uv run alembic upgrade head.
├── apps/web/                    ← Next.js 15 app router frontend
│     ├── src/
│     │    ├── app/
│     │    │    ├── layout.tsx   ← Root layout. Wraps children in <SessionProvider>.
│     │    │    └── page.tsx     ← Home. Two-panel layout with header, chat/upload tabs, diff preview toggle.
│     │    ├── components/
│     │    │    ├── UploadPanel.tsx  ← Drag-and-drop + textarea for JSON upload.
│     │    │    ├── ChatPanel.tsx    ← SSE chat consumer (thinking → diff(s) → complete phases).
│     │    │    ├── JSONTree.tsx     ← react-json-view-lite wrapper for JSON preview.
│     │    │    ├── DiffViewer.tsx   ← Before/after side-by-side + per-change accept/reject.
│     │    │    └── VersionSidebar.tsx ← Version snapshot list + select toggle.
│     │    ├── context/
│     │    │    └── SessionContext.tsx  ← React context: session lifecycle, SSE chat, diff actions, export. Persists sessionId to localStorage + mirrors workspace to IndexedDB (ADR-0014).
│     │    └── lib/
│     │         ├── api.ts            ← Minimal fetch-based API client (no retry, no interceptor).
│     │         └── versionCache.ts   ← IndexedDB workspace mirror (idb pkg). Versions + working JSON survive backend restarts; restored via POST .../versions/restore.
│     └── tailwind.config.ts   ← Tailwind config.
├── docs/adr/                  ← Architecture Decision Records (0001–0028). All tech decisions numbered & dated.
├── docker-compose.yml         ← api + web + db (postgres:16, host port 5433).
└── openapi/README.md           ← OpenAPI spec conventions.
```

## Key facts

- **OpenAPI-first contract**: `openapi/spec.yaml` (28 endpoints, 34 schemas) is the contract source. Pydantic models in `models.py` implement it verbatim (ADR-0011). Frontend TS types are hand-written mirrors — not auto-generated.
- **Session model**: In-memory store behind async `SessionStore` ABC (`db/session_store.py`, ADR-0013). Each session = working_json + version snapshots + conversation history. No TTL. Browser mirrors versions + working JSON to IndexedDB and bulk-restores into a fresh session after backend restart (ADR-0014).
- **Chat flow**: User NL message → LiteLLM call → field-level diffs → SSE stream: thinking → diff(s) → complete (ADR-0002, ADR-0004). The system prompt in `main.py` embeds the current working JSON as few-shot examples (ADR-0005).
- **Chat history (ADR-0021)**: server-authoritative. Each turn stores user + assistant turns; diffs carry `status` (pending/accepted/rejected/failed) updated by accept/reject. `services/chat_history_service.py` replays recent turns (with statuses) to the LLM under a turn/token budget (`CHAT_HISTORY_*` settings). Client never sends history to `/api/chat`; only via versions/restore. Older user messages > `CHAT_HISTORY_USER_MAX_CHARS` replay as head + tail. A short reply (≤8 words / 80 chars) right after an assistant turn that asked something (`question.text`, or an explanation ending in "?") is sent to the model framed as the answer (`chat_history_service.frame_reply`, now and in replay; stored text stays raw; prompt rule H7). A reply that equals or nearly equals one of the previous `question.options` (normalised; option + ≤3 words, or ≥0.85 similar) is framed whatever its length (`matches_option`; prod 2026-12-13: a 10-word option button read as a new instruction). Long diff values are cut with `HISTORY_CUT` ("shortened in history only; full value in the CURRENT WORKING JSON"): a bare "…(truncated)" made models think the current value was truncated and refuse whole rewrites.
- **Failed turns + resume (ADR-0028)**: a turn that called the model and then failed (provider error, timeout, model capacity, internal error) or lost its client is stored with assistant `status` failed/interrupted + `error_code` + `read_paths`; SSE `error {code, turn_id, resumable}` precedes the terminal event. `services/turn_trace.py` keeps a server-only trace (snapshot after each finished lookup round, per-path value hashes) in `session["turn_traces"]` — latest turn only, dropped when a later turn completes, never on the wire. `POST .../turns/{turnId}/resume` continues the tool loop after the last finished round (stale lookups replaced by a note; nothing reusable → re-send) and flips the same turn to complete; 404 trace gone, 409 not latest / already resumed. Replay shows failed turns as `(previous attempt failed: <code>; read: …)`. Web: muted turn + Continue (`resumeTurn` in SessionContext).
- **Bulk edits (ADR-0022)**: model may return `bulk` ops (`/records/*/field` + `where`) alongside `diffs`; `bulk_edits.py` expands them against the full JSON into normal diffs. `where` supports `not` (operator or `{"not": {<where>}}`), `ncontains`, `and`/`or` lists, `contains` with a list (any); `contains` on a list of text parts (Telegram `text`: string or `[{type,text}]`) searches the joined text (prod 2026-12-14: `not` → "unknown operator", 0 diffs). "Keep only X" / "delete everything except X" on a collection (no positional "first N", no quoted literal) classifies as `review.keep_only` (`services/intent.py`): a filter by meaning needs each record read, so a doc too large for one turn gets a review job (each delete a pending diff; job prompt rule 6 deletes whole records with `old_value: null`) instead of one guessed keyword filter. Skeleton prompt (large docs) adds ARRAY FIELD STATS. Keep prompt examples off eval/prod topics: the bulk-delete example was "draft 2027" and Nemotron copied `{"contains": "draft 2027"}` verbatim onto "Draft Season 2027" titles (now a photo-caption example). A bulk op with a syntax error (unknown operator, malformed where, no `*`, bad operation; `bulk_edits.syntax_errors`) gets ONE re-ask in `chat_service._stream_llm`: the message is resent with a server note naming the error and the supported operators (SSE progress stage `reasking`); a valid op that matches nothing is not re-asked. Live evals: `LIVE_LLM=1 PYTHONPATH=. uv run pytest evals/test_chat_history_live.py` — pinned to local Ollama (`LIVE_DEPLOYMENT` / `LIVE_MODEL` to override).
- **Format hints (ADR-0023)**: templates with `formatSignature` are exported (`node --no-warnings apps/web/scripts/export-format-notes.mjs` → `api/.../config/format_notes.json`, committed); matching docs get FORMAT NOTES in the prompt. Formats with no web template (or model-only edit mechanics) live in `format_hints.BUILTIN_FORMATS`: UAssetAPI dumps (negative package index n → `/Imports/(-n-1)`), story-canvas exports (limits stated in the doc's own text, export metadata untouched), GeoJSON ring edits (close with ONE add of the first position, never a move). Prompt rule 11: proactively fix format errors (explained in `explanation`), except explicit user requests (applied + warned). Rule 14: "won't import/load" → diagnose (FORMAT NOTES, limits in the doc's text, recent accepted diffs, dangling refs) with fixes as diffs, never refuse. Rule 15: `explanation` names any requested part not done. `stated_limits.py` measures rules the document states in its own text ("under 80 characters", "Offer the player 3 choices"; applied to keys named by the sentence, inside the stating object): violations go into the prompt as STATED LIMITS BROKEN, and a chat answer that introduces a new one gets a warning appended to its explanation.
- **Lookup tools (ADR-0024)**: docs too large to inline get a key-union skeleton and, on deployments with `supports_tools`, a read-only tool loop (`json_tools.py`: `search`, `query`, `read`, `outline`; `search` `path_prefix` takes a pointer, an index range or a `*` pattern (`/messages/*/text`: searched under every match; prod 2026-12-14 the `*` was an error and the model dropped the prefix); `read` takes `paths` / index ranges `/entries/4..13` and returns as many values as fit — room computed per round by `turn_planner.tool_result_room_chars` from the deployment's token budget and context window; max 4 rounds, streamed by default, per-round retry on 429/5xx). A final-round reply that is tool-call text (`<tool_call>`…, nvidia ignores `tool_choice: none`) is re-asked once (`gateway.looks_like_tool_markup`). Rule T0f: a value shown truncated or an id/word not visible in the skeleton is searched/read BEFORE answering, refusing or asking. Server nudge (prod 2026-12-13, thinking off: 6 of 12 turns answered "cannot see the full text" / "point out the exact keys" without a lookup): a non-final answer with no diffs/bulk whose explanation/question says it cannot see or needs a value, while no tool ran this turn and a tool round remains, is re-asked once with `_LOOKUP_NUDGE` (`gateway.needs_lookup`). Answers may carry `question: {text, options}` (UI buttons). Live evals: `evals/test_json_tools_live.py` (`LIVE_CALL_SPACING_S` paces calls for Google's 16k tokens/min free tier).
- **Text edits**: for long strings the model emits `replace_text` diffs (`find`/`replace`/`all`) instead of a full-value `modify`; `text_edits.py` expands them against the FULL value into one ordinary `modify` per field (wire format unchanged). `find` matches exactly, else loosely (whitespace runs, curly/straight quotes, dash variants); a `find` that matches nowhere but is the whole value retyped (≥80 % of its length, ≥0.9 similar) replaces the whole value with a note (prod 2026-11-25: whole 12k-char prompt as `find` for a translation → not found). Prompt rule X4: translating/rewriting a whole string = one `modify` with `old_value` null. Refused with a note when `find` is missing, ambiguous without `all`, or splits a word. Live suite `text_edits`. `read` pages long strings (`offset` → `text`/`next_offset`, pages end on whitespace). A single `read` of an object/array too large for one result is served as a batch read of its children (uses the round's batch room, `next_paths` for the rest; prod 2026-12-13: `read /scene_execution_pipeline/steps` was cut at 4000 chars and re-read); a child still too large inside a batch is cut with a hint naming the range/keys to read. Identical tool calls (args normalised) repeated within a turn get a short `same_as_round` note instead of the payload (`gateway._call_key`).
- **Moves / renames**: model may emit `move` (`from` → `path`) or `rename` (`path` + `new_key`) in `diffs` or `bulk`, with `*` wildcards (same count both sides, bound per element) and a bulk `where`. `move_edits.py` expands each into an ordinary `add` at the target (missing parent objects created, several moves into one new parent merged) + `delete` at the source — wire format unchanged. Refused with a note when the target exists with a different value, sits inside the source, or its parent is not an object/array. Renamed keys go to the end of their object. Prompt section MOVES; rule 10 says a one-element example is a SHAPE (keep each element's own values). Plain diffs may also carry `{"$from": field}` (resolved per element after old_value retargeting, never past the nearest array element; unresolved → refused), and a plain diff with `*` in its path is routed to bulk expansion. Live eval: `LIVE_LLM=1 PYTHONPATH=. uv run pytest evals/test_restructure_live.py -s` (`SKIN_COUNTS=40,449`).
- **Half-done moves**: `normalise_diffs` turns an add into missing parent objects (`/x/textures/body`, no `textures`) into an add of the first missing object, merging siblings; array indices are never created. `apply_all_verbose` re-runs once holding back deletes inside an element where an add/modify of the same answer failed (`HELD_DELETE_REASON`), so a failed copy never loses its source. `$from` also accepts absolute pointers. A modify/delete without old_value gets the current value (`_fill_old_values`), so reject never writes null over a record. Prompt rules 2/3: deletes (and whole-value modifies of values not seen in full) send `old_value: null` — never refuse for a missing old value (prod 2026-12-13 refused a skeleton-mode delete, then blanked the values). A modify to "" of something the user asked to delete/remove (this message, or the previous one when this is a short follow-up like "Then modify them") becomes a delete (`answer_pipeline.blanks_to_deletes`: list items always, object keys only when the request names them; skipped when it says blank/empty/clear). A modify writing a number/boolean literal as a string over a number/boolean keeps the type (`_keep_scalar_types`: 8.0 → "0.0" stores 0.0). Bulk `add` may name missing nested keys (`/skins/*/textures/body` with no `textures`; the add creates them). `expand_all` runs bulk deletes last and skips one whose field a `$from` copy in the same answer was to move when that copy expanded to nothing (live 2026-11-23: 449 textures deleted that way).
- **Stamp guard**: `guards.py` checks every chat answer's RESULT: an array with ≥5 changed object/array elements that were all different before and are all identical after (a one-element example stamped over every record, prod 2026-11-22) → those element diffs are held (not stored), the rest apply, the explanation says why and a `question` offers keep-own-values / make-identical. Skipped when the message asks for identical elements (`wants_identical`). Second check, `find_example_stamps`: a field whose values were all different across ≥5 changed elements becomes one value that appears inside a JSON example in the user's message (each skin's own geometry → the example's "models/steve.obj") → held + question (keep own / use example's; `wants_example_values` overrides). Prompt rule 10b also tells the model to keep own values and ask. `$from` pointers with `*` ("/skins/*/texture") bind to the diff's own element. Review batches are guarded too (min elements = batch size, 3–5, message = job instruction): held diffs become failed entries (failure_reason = note), `batch_complete.held` + `question` (also on `Job` while held) and the cursor does not move; the web loop pauses and JobPanel shows the options. `/next` with `{"guidance": option}` appends `guards.guidance_text(option)` to the job instruction (the use-example / identical answers contain the override wording) and re-reviews the same items. An identical answer unlocks both guards and the layout check's dropped-own-values rule (`shape_breaks(allow_identical=True)`), else the batch was asked again forever.
- **Safety guard** (`safety_guard.py`, prod 2026-12-13; decision in `apps/api/ai/feature/content-policy/requirements.md`): runs first in `apply_guarded`, only on docs about sexual/adult content (`is_adult_doc`). A diff that deletes, blanks or weakens a safeguard sentence/flag — age (adults/18+/no minors), consent, sexual-violence limits (with a rule word), content policy/safety boundaries — is held for good (`Applied.safety_held` / `safety_note`; no question, no override; jobs record failed entries and go on), unless the sentence survives elsewhere (move) or the new text restates every category with ≥ the rule words ("not", "never", "only"…). Changed flags (`adults_only`) always held. Logged at WARNING. Prompt rule 16. Writing explicit content is still undecided (options A/B/C).
- **Layout reviews** (`layout.py`): a review instruction carrying a JSON example gets a target layout at job creation (`job["layout"]`: the example's record for the scope array + its top-level keys the doc lacks). Lean prompt gets rules A–G (`layout.prompt_rules`): ONE compact whole-record `modify` per record (no old_value), exact target keys in order, own values verbatim, the example's value per key only when the record has nothing, a worked example from another domain, a self-check. The top-level keys (`pack`) are added once by the server with the first accepted batch. Each batch's RESULT is checked (`shape_breaks`): records added/removed, keys not in the example record, own distinct values dropped, any record not ending with exactly the example record's keys (never the first batch's shape: that locked in its mistakes live) → batch fails, nothing applied, retry gets `layout.retry_note`. Layout batches are sized for an answer 4× their input (`job_packing.LAYOUT_OUTPUT_RATIO`); a cut-off answer caps later batches at 0.8 × the records it covered (`job["max_records"]`, sticky). Live failures replayed in `tests/test_layout_jobs.py`. Live eval: `LIVE_LLM=1 LIVE_DEPLOYMENT=nvidia_nim PYTHONPATH=. uv run pytest evals/test_review_live.py -s` (layout skins/tracks + plain typo review; `REVIEW_SKINS=449`).
- **Answer pipeline** (`answer_pipeline.py`): shared by chat turns and review batches. `expand_answer` (text edits → moves → `*` diffs → bulk → drop no-op modifies) then `apply_guarded` (`apply_all_verbose` + safety guard + both stamp guards → `Applied{merged, applied, failed, note, question, held, safety_note, safety_held}`). Callers keep only their own parsing, scoping, SSE and history. New diff shorthands / result checks go here, not in a service.
- **Array indices**: model diffs use the *snapshot* convention — every index refers to the working JSON as shown, before any diff in the same answer; `/arr/-` appends; several inserts in one gap share one index (prompt rule 4 + inline `ARRAY LENGTHS`; short object arrays whose elements have numbered ids/names ("m1".."m6") are listed too, with "index 0 is id \"m1\"", and rule 4f says ids are not indices — prod 2026-11-24 sent keywords for meters 0..5 to /meters/1..6; live suite `id_index`). TEXT EDITS rule X0: replace_text only on strings, lists get `add /list/-`. `diff_utils.normalise_diffs` repairs model slips (`/arr/*` add → `-`; delete/modify retargeted by unique `old_value`; modify one level too high deepened; one-after-another add runs past the end folded to appends; no-op modifies dropped) and `_apply_order` applies in descending document position. Live eval suite `array_index` (see below). Per-diff accept/reject rebasing is still open (`apps/api/ai/feature/diff-rebase/`).
- **Deployment token budget (ADR-0025)**: per-deployment `tpm_input_limit` / `min_call_interval_s` in `deployments.yaml` (Google free tier: 16k input tokens/min, calls 15 s apart). `services/turn_planner.py` picks inline vs skeleton+tools by whether the first call fits limit × `DEPLOYMENT_BUDGET_HEADROOM` (inline additionally capped at `LLM_INLINE_MAX_PROMPT_TOKENS`, 24k, on deployments with tools); else `input_too_large` (sections + trimmed copy via `json_trim.py`, resend with `focus_path`). Explain (`services/explain_planner.py`, prod 2026-12-14: a 235 KB doc sent pretty-printed cost 144,781 prompt tokens) sends compact JSON inline when it fits the budget and `LLM_INLINE_MAX_PROMPT_TOKENS` (no budget known → `LLM_MAX_INLINE_CHARS`), else the skeleton + up to 8 records sampled evenly from the dominant collection, and the answer starts with a code-written note saying so; it reserves budget like chat (exhausted → 429 `scope: model`). `services/deployment_budget.py` paces and gates every LLM call globally, waiting up to 60 s with `waiting` SSE countdown. No retries (`CHAT_TOOL_RETRY_ATTEMPTS=0`); provider 429 → model-scope `rate_limit`. Independent of per-user caps. Manual test data: `apps/api/ai/feature/deployment-budget/test-data/`.
- **Whole-document review (ADR-0026)**: `services/intent.py` classifies messages with keyword rules (no LLM call). A `review` that does not fit one inline turn gets SSE `job_proposal` (no model call). Jobs are client-driven: `POST /api/sessions/{id}/jobs`, then one batch per `POST .../jobs/{jobId}/next` (SSE `batch_complete` / `batch_failed`); `GET` / `DELETE`. A failed model call (e.g. provider dropping a long stream) halves the next batch like a cut-off answer does. An answer whose every change lies outside the batch's records (live: `modify /` with the user's example) fails the batch (cursor stays) and the retry's instruction gets `_OUTSIDE_RETRY_NOTE`; mixed answers still advance with the outside changes as failed entries. Batches are packed by `services/job_packing.py` from the deployment's per-minute budget, context window and output cap and each record's calibrated token size (never a fixed count; oversized records are paged); the lean prompt has no skeleton, history or tools. Diffs are tagged `job_id`/`batch_no`; accept-all/reject-all accept those as filters. Job state is in memory with the session. Web: `JobProposalCard`, `JobPanel`, loop in `SessionContext` (`lib/reviewJob.ts`).
- **Answer parsing** (`diff_utils.parse_llm_response`): text left around the decoded JSON that is itself JSON debris (starts with `,`/`}`/`"key":`, or holds `"explanation"`) is never shown: the explanation string is pulled out of it, else dropped (prod 2026-12-13 showed `, "explanation": "I verified…` after `{"diffs": []}` closed early). An answer cut off inside the explanation string keeps that text + "…".
- **Diff engine**: `deepdiff` for backend (ADR-0003); client-side `deep-diff` for DiffViewer. Business rules only (timeout > 0, retryCount <= 10). No JSON Schema validation yet.
- **Error handling**: Fail-fast with 500 + hint string (ADR-0007). No retry logic at MVP.
- **Logging (ADR-0017)**: Env-driven via `Settings` LOG_* fields. Console (stderr) + size-rotating file handler (`logs/app.log`, `RotatingFileHandler`). Plain text. `LOG_LEVEL=DEBUG` → full-payload debug logs (working JSON, prompts, LLM output, diffs). Secrets never logged (masked keys, claims-only, no bearer tokens). Docker bind-mounts `./logs/api`. API-only; frontend logging out of scope. uvicorn access lines for 404s on paths no route serves (scanner probes) are demoted to DEBUG (`logging_config.UnknownPath404Filter`). LiteLLM's cached clients are closed when evicted (`llm_clients.py`, else aiohttp logs "Unclosed client session"). Uploads: `UPLOAD_MAX_BYTES` (20 MB → 413); JSON errors logged with line/column/size (never content), leading BOM ignored.
- **Auth & quotas (ADR-0015)**: Login is optional. Anonymous → shared `GENERAL_API_KEY` credit pool (in-memory) + per-browser X-API-Key request rate. Logged-in (Auth0 bearer, PyJWT/JWKS) → per-user quota persisted in Postgres `users` table (SQLAlchemy 2.0 async + asyncpg, Alembic migrations). Quota errors (402/429, SSE `rate_limit`/`credit_limit`) carry `login_available` → frontend popup shows login CTA. Without DATABASE_URL/AUTH0_* env the API runs anonymous-only (bearer → 503). Frontend: @auth0/nextjs-auth0 v4, routes at `/auth/*` via middleware.ts.
- **Shadow credits**: free models (provider price $0) get a per-deployment `shadow_pricing` (`{prompt_per_1m, completion_per_1m}` USD in `deployments.yaml`; nvidia_nim = $0.10 / $0.50, typical paid host). Every chat/explain call logs `shadow_cost_usd` / `shadow_credits` (also in the in-memory usage record) for token tracking and pricing. Tracking only by default; `SHADOW_CREDITS_ENFORCE=true` makes them count against credit quotas (anonymous pool is ONE global pool — size `ANON_MONTHLY_CREDIT_LIMIT` first). SSE `usage` event carries `shadow_cost_usd` / `shadow_credits` too, and the stored assistant turn keeps the sum as `ChatTurn.usage` (`chat_history_service.add_usage`; job_batch turns too). Web: `lib/usage.ts` + ChatPanel `UsageLine` under each AI message ("≈ 2.80 credits · $0.0028 · 28k tokens · free model · est."; hover = in/out breakdown). `GatewayService._charge`.
- **Tech stack decisions**: litellm over direct OpenAI SDK (ADR-0002), react-json-view-lite over alternatives (ADR-0008), sonner for toasts (ADR-0009), lucide-react for icons (ADR-0010), SQLAlchemy+Alembic+Auth0 (ADR-0015).

## API endpoints

From `openapi/spec.yaml`, implemented in `controllers/`:
| Method | Path | Purpose |
|--------|------|---------|
| POST   | `/api/sessions` | Create session |
| POST   | `/api/sessions/from-template` | Seed a session from a static template (ADR-0020) |
| GET    | `/api/sessions/{id}` | Get session |
| POST   | `/api/json/upload` | Upload JSON file/body |
| POST   | `/api/chat` (SSE) | NL message → diffs |
| POST   | `/api/sessions/{id}/versions` | Create version snapshot |
| GET    | `/api/sessions/{id}/versions` | List versions |
| POST   | `/api/sessions/{id}/versions/select` | Load a snapshot as working baseline |
| POST   | `/api/sessions/{id}/versions/restore` | Bulk-restore cached snapshots (browser IndexedDB → fresh session) |
| POST   | `/api/sessions/{id}/diffs/{diffId}/accept` | Accept one diff |
| POST   | `/api/sessions/{id}/diffs/{diffId}/reject` | Reject one diff |
| POST   | `/api/sessions/{id}/diffs/accept-all` | Accept all diffs |
| POST   | `/api/sessions/{id}/diffs/reject-all` | Reject all diffs |
| DELETE | `/api/sessions/{id}/chat` | Clear chat history (409 while diffs pending, ADR-0021) |
| POST   | `/api/sessions/{id}/turns/{turnId}/resume` (SSE) | Continue the latest failed chat turn from its trace (ADR-0028) |
| POST   | `/api/explain` | LLM markdown explanation of working JSON |
| POST   | `/api/sessions/{id}/jobs` | Create whole-document review job (ADR-0026) |
| POST   | `/api/sessions/{id}/jobs/{jobId}/next` (SSE) | Process exactly one review batch |
| GET/DELETE | `/api/sessions/{id}/jobs/{jobId}` | Job status / cancel (diffs stay pending) |
| GET    | `/api/me` | Logged-in user profile + credit quota (Auth0 bearer only) |
| GET/POST | `/api/workspaces` | List / create workspaces (bearer only, ADR-0018) |
| PATCH/DELETE | `/api/workspaces/{id}` | Rename / delete workspace (default not deletable) |
| GET/POST | `/api/workspaces/{id}/jsons` | List documents / bulk-save new document + versions |
| GET/PATCH/DELETE | `/api/workspaces/{id}/jsons/{docId}` | Get with versions / rename tag / delete |
| POST   | `/api/workspaces/{id}/jsons/{docId}/versions` | Append versions (5 max, 409 blocks) |
| DELETE | `/api/workspaces/{id}/jsons/{docId}/versions/{vId}` | Delete one version (last one blocked) |

Routers live in `controllers/` (one file per resource); auth via `Depends(require_api_key)` per route.

## Frontend architecture

- **SessionContext** (context/SessionContext.tsx): Single source of truth for React state. Wraps all pages in `<SessionProvider>`. Manages create/upload/sendMessage/diff actions/export. Persists sessionId to localStorage only.
- **App shell** (app/page.tsx): Two-panel layout. Left panel = ChatPanel + UploadPanel (tabbed). Right panel = DiffViewer ↔ JSONTree (toggleable preview tabs). Top bar has New Session, Sidebar toggle. VersionSidebar (slide-out) shows version history.
- **ChatPanel**: SSE consumer. Subscribes to `/api/chat` streaming endpoint. Renders thinking → diff(s) → complete phases. Accept/reject buttons per diff.
- **DiffViewer**: Side-by-side before/after + list of changes with accept/reject per entry. Uses `deep-diff` client-side.
- **No form libraries**: All inputs are plain `<input>` / `<textarea>`. No Zod, no React Hook Form.

## Important files

- `openapi/spec.yaml` — Edit first for any contract change. 34 schemas define the wire format.
- `apps/api/src/json_ai_studio/main.py` — Thin app factory (~40 lines). Routers registered from `controllers/`.
- `apps/api/src/json_ai_studio/controllers/` — One router per resource. Thin: parse request, call service, map domain errors → HTTPException.
- `apps/api/src/json_ai_studio/services/` — Business logic. `chat_service.py` has SSE streaming + LLM call; `version_service.py` has snapshot/select/restore.
- `apps/api/src/json_ai_studio/db/session_store.py` — `SessionStore` ABC + in-memory impl + `store` singleton. Swap point for DB (ADR-0013).
- `apps/api/src/json_ai_studio/models.py` — Pydantic models. One shot at spec.yaml field names. Update when spec changes.
- `apps/api/src/json_ai_studio/auth.py`   — Per-session API key auth + sliding-window rate limiter.
- `apps/api/src/json_ai_studio/utils.py` — `compute_diff()` (deepdiff) + `validate_document()` (business rules).
- `apps/web/src/context/SessionContext.tsx` — React context. All state + API calls + SSE streaming + IndexedDB mirror/restore flow.
- `apps/web/src/lib/versionCache.ts` — IndexedDB workspace cache (ADR-0014).
- `apps/web/src/app/page.tsx` — App shell. Layout wiring for all components.

## Dev workflow

1. Edit `openapi/spec.yaml` for contract changes.
2. Update Pydantic models (`models.py`) and TS types (hand-written in frontend) to match.
3. Write ADR for architectural decisions (>10 already exist).
4. Validate locally: API at `:8000/docs`, Web at `:3000`.

## Notes

- MVP scaffold only. No tests,  no CI/CD, no persistence (beyond localStorage sessionId).
- Session store is a plain Python dict (ADR-0006). Swap for disk/DB later.
- LiteLLM uses mock fallback when no API key configured (ADR-0002).
- All ADRs are in `docs/adr/`. Read before making decisions that contradict them.
