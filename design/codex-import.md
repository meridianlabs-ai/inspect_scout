# Codex CLI importer — research and design

> **Status**: implemented. The parsing library lives in inspect_swe
> (`_codex_cli/_events/rollout_models.py`, `rollout_extraction.py`,
> `rollout.py`, from inspect-swe 0.3.6 on); the scout source is
> `sources/_codex/` with tests in `tests/sources/codex_source/`. The scout
> source imports from `inspect_swe._codex_cli._events`. Sections 1–3 are the research as
> of August 2026, and section 1 describes the Claude Code importer as it
> was then. Section 6 records the decisions, including the ones made after
> the proposal. The legacy-history fixtures were cross-validated against
> the real codex 0.146.1 binary (`codex exec resume <thread-id>` loads each
> of them without parse errors). The paginated fixtures follow rollouts
> that codex 0.171 to 0.177 wrote and the codex 0.177.3 source. Notable deltas from the plan below:
> `thread_rolled_back` carries `num_turns` (user turns to drop), so rollback
> replay tracks user-turn start indices; hosted `web_search_call` items have
> no output item and are server tool use in the response's content, with
> no tool event; `token_count` events
> arrive after the response, so usage is attached to the just-flushed
> ModelEvent. Current codex writes every thread in `paginated` mode, which
> the proposal treated as the exception. Decision 14 in section 6 says how
> those threads are read.

Research notes and a design proposal for a `codex` transcript source, based on
(1) a deep-dive into the existing Claude Code importer, (2) the OpenAI Codex CLI
rollout format (from the `openai/codex` source, HEAD ≈ v0.146.1/0.147-alpha,
Aug 2026), and (3) inspect_swe's current Claude Code and Codex support.

## 1. How the Claude Code importer works today

### 1.1 Two-repo split

The importer is split across inspect_scout and inspect_swe (`inspect-swe>=0.2.56`
is a dependency). Scout owns discovery and transcript shaping; inspect_swe owns
the JSONL→event conversion library, shared with the live Claude-Code-as-agent path:

| Layer | Location |
|---|---|
| Source entry point + slug merging + transcript assembly | `inspect_scout/sources/_claude_code/transcripts.py` |
| File discovery, path decode, bounded peeking | `inspect_scout/sources/_claude_code/client.py` |
| Scout-specific subagent file loader (`AgentEventLoader`) | `inspect_scout/sources/_claude_code/events.py` |
| Pydantic JSONL models + `consolidate_assistant_events` | `inspect_swe/_claude_code/_events/models.py` |
| Event detection/filtering | `inspect_swe/_claude_code/_events/detection.py` |
| uuid/parentUuid tree + `/clear` splitting | `inspect_swe/_claude_code/_events/tree.py` |
| Message/metadata/usage extraction | `inspect_swe/_claude_code/_events/extraction.py` |
| Core conversion (`_EventProcessor`, `process_parsed_events`) | `inspect_swe/_claude_code/_events/events.py` |

History (see `design/claude-code-events.md`): the conversion modules originally
lived in scout, were copied to inspect_swe for the live agent, then scout deleted
its copies and re-imported. `transcripts.py`/`client.py` deliberately stayed in
scout. The one real extension seam is the `AgentEventLoader` Protocol
(`inspect_swe events.py:76-92`) — the converter is agnostic about where subagent
events come from (files for scout, stream buffers for the live path).

### 1.2 The source contract

There is no base class or registry. A source is an async generator exported from
`inspect_scout.sources.__all__` with the conventional signature:

```python
async def claude_code(
    path: str | PathLike[str] | None = None,
    session_id: str | None = None,
    from_time: datetime | None = None,
    to_time: datetime | None = None,
    limit: int | None = None,
) -> AsyncIterator[Transcript]: ...
```

`limit`/`from_time`/`to_time` are "promoted" CLI params (`--limit/--from/--to`);
everything else goes through `-P name=value`. The CLI discovers sources by
introspecting `__all__` (`_cli/import_command.py:28-41`). Consumers do
`db.insert(claude_code(...))` — streaming, idempotent by `transcript_id`.

### 1.3 Pipeline per file

```
discover (glob, mtime filter, newest-first) → peek slug (≤10 lines) → group by slug
→ backfill time-filtered slug partners → per file:
    read JSONL → parse_events (allowlist user/assistant/system, extra="ignore")
    → consolidate_assistant_events → build_event_tree (uuid/parentUuid)
    → flatten chronologically → split_on_clear → per segment:
        filter chrome → _EventProcessor → scout events
        → timeline_build → span_messages(root, compaction="all")
        → stable_message_ids → Transcript
```

Key mechanics worth carrying forward:

- **Accumulated-messages model**: `_EventProcessor` keeps a running message list;
  each assistant event's `ModelEvent.input` is that reconstruction of what the
  model saw. Compaction clears it.
- **Monotonic timestamps**: parsed timestamps forced strictly increasing (+1ms),
  unparseable → epoch sentinel (so broken timestamps don't stretch timelines to now).
- **Span shapes**: regular tool → `SpanBegin(type="tool") → ToolEvent → SpanEnd`;
  Task/Agent tool → `SpanBegin(type="agent") → ToolEvent → nested subagent events
  (re-parented) → SpanEnd`.
- **Messages are derived, not assembled**: `span_messages(timeline.root,
  compaction="all")` grafts pre-compaction segments and excludes subagent spans.
- **Dedup**: deterministic `transcript_id` (session uuid + optional `-N` segment
  suffix) + DB-level dedup; `agent-*.jsonl` excluded from discovery so subagents
  can never import twice (loaded only on demand via their parent's Task call).
- **Lenient parsing everywhere**: warn-and-skip bad lines, silently drop unknown
  event types, `extra="ignore"` on all models, no version gating.

### 1.4 The five tricky cases

1. **Fragmented assistant turns** — one API response written as several JSONL
   lines sharing `message.id` (thinking / text / each tool_use separately; only
   the last carries final usage). `consolidate_assistant_events`
   (`models.py:277-346`) merges *consecutive* same-id fragments, taking
   model/id/stop_reason/usage from the last; id-less lines pass through.
2. **Plan/exec slug pairs** — plan mode and execution are two files with
   different `sessionId`s sharing a `slug`. Files are grouped by peeked slug;
   `_backfill_slug_groups` re-adds partners a time/session filter would hide;
   `_merge_transcripts` orders by first-event timestamp, inserts an
   `InfoEvent(source="claude-code")` "Context reset" boundary between sessions
   (timestamped from the *next* session to dodge clock skew), and records
   order-deduped `metadata["session_ids"]`.
3. **`/clear` splitting** — detected via `<command-name>/clear</command-name>`;
   split happens *before* chrome filtering (filtering removes the marker). Multi-
   segment files get `<session>-0`, `<session>-1` ids; single-segment files keep
   the clean id (re-import stability).
4. **Task subagent sidechains** — file path: agentId dug out of the tool result
   by JSON parse → embedded-JSON regex → `agentId: <hex>` plaintext regex →
   `agent_id: <team-id>` regex; file found at
   `<session-dir>/<stem>/subagents/agent-<id>.jsonl` (2.1.x) or legacy flat
   layout; team agents (human-readable ids, hashed filenames) matched by
   comparing the spawn prompt's first 200 chars against each candidate file's
   first user message. Loaded events are recursively converted (max_depth=5) and
   re-parented under the agent span. Streaming path instead buffers
   `isSidechain` events by `sessionId` and FIFO-matches to Task tool ids.
5. **Compaction** — `system/compact_boundary` → `CompactionEvent(type="summary",
   tokens_before=preTokens, metadata={trigger, content})` +
   `accumulated_messages.clear()`. `span_messages(compaction="all")` grafts the
   pre-compaction conversation back into `Transcript.messages` while the
   boundary stays in the event timeline.

## 2. The Codex rollout format

All under `$CODEX_HOME` (default `~/.codex`; env var overrides):

```
sessions/YYYY/MM/DD/rollout-YYYY-MM-DDThh-mm-ss-<thread-uuid>.jsonl      # canonical transcript
sessions/.../rollout-*.jsonl.zst      # idle files zstd-compressed since ~v0.140
archived_sessions/                    # same format, moved on archive
history.jsonl                         # cross-session prompt history (not transcripts)
session_index.jsonl                   # thread-name index
state_5.sqlite etc.                   # derived caches (rollouts remain canonical)
```

### 2.1 Envelope and item types (v0.33+)

Every line: `{"timestamp": "<rfc3339>", "ordinal"?: <u64>, "type": "<variant>",
"payload": {...}}`. `RolloutItem` variants:

- **`session_meta`** (first line; forks may copy a second one — first wins):
  `session_id`/`id` (thread id), `forked_from_id?`, `parent_thread_id?`,
  `timestamp`, `cwd`, `originator`, `cli_version`, `source`
  (`cli`/`vscode`/`exec`/`mcp`/`{custom}`/`{subagent: review|compact|{thread_spawn}}`),
  `base_instructions?`, `history_mode` (`legacy`|`paginated`), `history_base?`
  (parent-prefix-by-reference), `git: {commit_hash, branch, repository_url}`, …
- **`response_item`** — the model-visible conversation (Responses-API items):
  `message` (role user/assistant/developer; content input_text/output_text/
  input_image/…; assistant `phase`: commentary|final_answer), `reasoning`
  (`summary[]` + usually `encrypted_content`, plaintext `content` only for some
  providers), `function_call` (`name`, `arguments` JSON-string, `call_id`),
  `function_call_output` (`call_id`, `output`: **string OR content array**),
  `local_shell_call`, `custom_tool_call(_output)` (e.g. `apply_patch`),
  `web_search_call`, `compaction`/`context_compaction` (encrypted, remote),
  `agent_message` (inter-agent), `tool_search_call(_output)`.
- **`compacted`** (local compaction): `{message: <summary>, replacement_history:
  [ResponseItem…], window_id chain…}` — `replacement_history` is the exact
  post-compaction context.
- **`turn_context`** — per real user turn: `cwd`, `approval_policy`,
  `sandbox_policy`, `model`, `effort`, … (model can change mid-session).
- **`event_msg`** — persisted subset only (`rollout/src/policy.rs`):
  always: `token_count` (cumulative + last-turn usage + rate limits),
  `turn_started`, `turn_complete` (incl. `error`), `turn_aborted`
  (`interrupted|replaced|review_ended|budget_limited`), `thread_rolled_back`, …;
  legacy-mode only: `user_message`, `agent_message`, `agent_reasoning`,
  `entered/exited_review_mode`, `patch_apply_end`, `mcp_tool_call_end`,
  `context_compacted`, `sub_agent_activity`;
  paginated-mode only: `item_completed` with `TurnItem`s
  (CommandExecution with `aggregated_output`, McpToolCall, FileChange, Plan, …).
  Errors, deltas, exec begin/end, approvals are **not** persisted.
- **`world_state`**, **`inter_agent_communication`** (2026 additions).

### 2.2 Behaviors an importer must handle

- **Resume appends to the same file** (no new meta line; wall-clock gaps normal).
  One file = one thread across CLI invocations.
- **Fork creates a new file** with `forked_from_id`; `Copied` persistence copies
  the truncated parent history (including the parent's `session_meta`) into the
  new file; `Referenced` (paginated) stores only new records and points at the
  parent via `history_base` ordinals/byte offsets.
- **`thread_rolled_back`** marks in-place history truncation (undo) — earlier
  items remain physically in the file.
- **Turn boundaries**: a model response is several consecutive `response_item`
  lines (reasoning, message(s), function_call(s)) with no shared id;
  `turn_started`/`turn_complete` and `function_call_output`/user items delimit.
- **Duplicate representation**: real user turns appear both as a `response_item`
  message and a `user_message` event (legacy mode); assistant text likewise.
  Codex's own `rollout_reconstruction.rs` dedupes by pairing — we must too.
- **Pseudo-user messages**: `<user_instructions>`, `<environment_context>`,
  `<skills_instructions>`, `<collaboration_mode>`, … arrive as role=user items;
  newer builds wrap genuine user text after a `## My request for Codex:` marker.
- **Exec output**: `function_call_output.output` is the truncated,
  model-formatted text (`Exit code: … / Wall time: … / Output: …`); pre-≈0.4x
  files instead contain a JSON string `{"output", "metadata": {exit_code,
  duration_seconds}}`. Full output only exists in paginated `CommandExecution`
  items. Tool names: `shell`, `shell_command`, `exec_command`/`write_stdin`,
  plus `local_shell_call` items.
- **Subagents**: review mode and multi-agent `thread_spawn` create **separate
  child rollout files** with `source: {subagent: …}` and `parent_thread_id`;
  the parent's `spawn_agent` tool result carries the child thread id (inspect_swe
  `_codex_cli/_events/detection.py` already parses these payloads).
- **Compaction**: local → `compacted` item with plaintext summary +
  `replacement_history`; remote → encrypted `compaction`/`context_compaction`
  response items; auto-compaction near the context limit and manual `/compact`
  share machinery. `token_count` events bracket it.
- **Interruption**: `turn_aborted`; may leave a dangling `function_call` with no
  output (codex synthesizes "aborted" outputs in memory only).
- **Compression**: idle rollouts become `.jsonl.zst`.
- **Versioning**: no format-version field. Pre-v0.33 files have no envelope
  (bare `SessionMeta` line then raw ResponseItems). Field-level drift handled by
  sniffing (`session_id` backfilled from `id`, `instructions` →
  `base_instructions`, ghost_snapshot lines stripped by modern readers, numeric
  → uuid `window_id` migration, …).

## 3. Trick-by-trick mapping

| Claude Code trick | Codex analogue | Assessment |
|---|---|---|
| Fragmented assistant lines merged by `message.id` | Group **consecutive assistant-side `response_item`s** (reasoning → message → function_calls) into one `ModelEvent`; boundary = user/tool-output item or `turn_*` event. No shared id to lean on. | Same shape, different key: positional grouping instead of id grouping. |
| Slug pair merge + backfill | **Fork/`history_base` linkage.** Resume needs nothing (same file). Copied forks: self-contained file, import standalone, record `forked_from_id` in metadata (accept content overlap with the parent, as codex itself does). Referenced forks/subagents (paginated): file is *incomplete* without the parent prefix → resolve parent by thread id, backfill even if time-filtered — the direct analogue of `_backfill_slug_groups`. | Backfill machinery ports; grouping key is an explicit id, not a slug — simpler and unambiguous. |
| `/clear` split, `-N` suffixes | **Not needed** — `/new` starts a new file. Instead: **`thread_rolled_back` replay** — drop rolled-back items when reconstructing (or record an InfoEvent and keep both? see open questions). | New problem replaces old one. |
| Sidechain buffering + FIFO + agentId regex archaeology | **Explicit ids everywhere**: child rollout has `parent_thread_id`; parent's `spawn_agent` result carries the child thread id; child file is found by globbing for `rollout-*-<thread-id>.jsonl`. Reuse inspect_swe `_codex_cli/_events/detection.py` payload parsers. Exclude `source: subagent` files from top-level discovery (= the `agent-*.jsonl` exclusion, our intrinsic dedup). | Strictly easier than Claude Code. Re-parenting under agent spans via the existing `AgentEventLoader`-style seam. |
| `compact_boundary` → CompactionEvent + graft | `compacted` item → `CompactionEvent(type="summary")`; `tokens_before` from the last preceding `token_count`; then set `accumulated_messages` to the converted `replacement_history` (codex tells us the exact post-compaction context — better than Claude Code's clear-and-rebuild). Remote/encrypted compaction → CompactionEvent with metadata noting opacity. `span_messages(compaction="all")` grafting works unchanged. | Same scout-side machinery; richer source data. |

Novel codex-only hazards (no Claude Code precedent):

1. **Dual/triple representation** of the same content (`response_item` vs legacy
   `event_msg` vs paginated `item_completed`). Rule: `response_item`s are the
   source of truth for messages/tools; persisted events supply *supplements only*
   (usage, aborts, turn errors, MCP structured results, full command output).
2. **Two history modes** (`legacy` default, `paginated`), with different
   persisted-event sets and `ordinal`s. Phase 1 can target legacy + the
   mode-independent items and treat `history_base` resolution as the one
   paginated feature we must support (subagent/fork completeness depends on it).
3. **Pseudo-user messages** — must classify XML-tagged role=user items as
   context, not user speech (they're also the best source for `metadata.cwd`
   etc. on old files lacking rich meta). Strip `## My request for Codex:`
   wrappers.
4. **`function_call_output` polymorphism** (string | content array | old
   JSON-encoded string) and image content in MCP outputs.
5. **Encrypted reasoning** — `ContentReasoning` with summary text as the
   reasoning body and `redacted=True` semantics for encrypted-only items.
6. **Dangling `function_call` on interrupt** — flush-pending with
   `turn_aborted` context (Claude Code's `flush_pending` pattern ports).
7. **`.zst` files** — needs `zstandard` (scout already has heavyweight deps;
   small cost). Skip-with-warning fallback if we'd rather not add it.
8. **Pre-envelope legacy files (≤v0.32)** — propose: detect and skip with a
   warning in phase 1 (sniff: first line has `type: session_meta` → supported;
   bare `{"id": …, "timestamp": …}` → legacy, skipped).
9. **Non-conversation rollouts** — `source: {subagent: compact}`,
   `{internal: memory_consolidation}` etc. must be excluded from discovery.
10. **Model/config drift mid-session** — `turn_context` per turn; ModelEvent
    model should come from the latest preceding `turn_context`, not session meta.

## 4. Proposed architecture

Follow the established two-repo split from day one (the Claude Code importer
took the scout-first path and then had to migrate — see
`design/claude-code-events.md` Part 2):

**inspect_swe** (`src/inspect_swe/_codex_cli/_events/` — new modules beside the
existing bridge-only `consumer.py`/`detection.py`/`toolview.py`):

- `rollout_models.py` — Pydantic models for the line envelope, `session_meta`,
  `response_item` variants and persisted `event_msg`s; `extra="ignore"`, unknown
  `type`s dropped (same forward-compat posture as Claude Code). Also what a
  caller needs to know about a file before converting it: the thread kind,
  the parent-history prefix, the first model.
- `rollout_extraction.py` — content conversion (ContentText/Reasoning/Image,
  ToolCall), injected-context classification, usage from `token_count`.
- `rollout.py` — `_RolloutProcessor` mirroring `_EventProcessor`: accumulated
  messages, monotonic timestamps, turn grouping, rollback replay, pending-call
  map keyed on `call_id`, tool/agent span emission, CompactionEvent, plus the
  `ChildThreadLoader` Protocol for child-rollout loading. Reuses `toolview.py`
  for exec/apply_patch/spawn_agent/web_search views.
- `__init__.py` — the names scout imports. Scout imports nothing else from
  the package.

**inspect_scout** (`src/inspect_scout/sources/_codex/`):

- `client.py` — discovery under `$CODEX_HOME/sessions` (+ optional
  `archived_sessions`), date-partition walk, mtime filter, newest-first,
  `.zst` handling, bounded peek of the `session_meta` line (line 1 — cheaper
  than Claude Code's 10-line peek), and `RolloutFinder` for locating a
  child or parent rollout by thread id.
- `events.py` — the child-rollout loader injected into the inspect_swe
  converter (recursion + re-parenting, max depth).
- `transcripts.py` — `async def codex(path, session_id, from_time, to_time,
  limit)`; fork/`history_base` backfill; transcript assembly close to
  Claude Code's (`timeline_build` for timing, `span_conversation(root events,
  compaction="all")` for messages and `messages_from`; see decisions 10 and 12).
- Registration in `sources/__init__.py`; docs stanzas in
  `docs/reference/sources.qmd` and `docs/db_importing.qmd`.

Transcript field mapping:

| Field | Value |
|---|---|
| `transcript_id` / `source_id` | thread id (rollout uuid) |
| `source_type` | `"codex_cli"` |
| `source_uri` | `file://<rollout path>#<thread id>` |
| `agent` | `"codex-cli"` |
| `date` | session_meta `timestamp` (fall back to first line timestamp) |
| `task_set` | session_meta `cwd` |
| `task_id` | thread name from `session_index.jsonl` if present, else thread id |
| `model` | model of the thread's own first response. A thread that only hosts a review has none and takes the review's model |
| `total_tokens` | sum of per-ModelEvent usage (from `token_usage_record`, or `token_count.last` in a legacy thread), cross-checked against final cumulative |
| `metadata` | `cwd`, `git` (branch/commit/url), `cli_version`, `originator`, `source`, `forked_from_id`, `history_mode`, `model_provider` |

**inspect_swe follow-on (separate PR)** — sandboxed eval runs currently discard
session files; to make them importable: widen the dead `_last_rollout()` helper
(`_codex_cli/codex_cli.py:498-510`) to enumerate all rollouts under
`$CODEX_HOME/sessions` (attempts + subagents produce several), read them back
from the sandbox, and attach to the eval log (pattern: `ClaudeCodeDebug`
StoreModel). Same gap exists for Claude Code (`~/.claude/projects/<encoded>/
<session-id>.jsonl` is host-predictable since the session id is allocated
host-side). Then a scout source can import from eval logs, not just local
machines.

## 5. Testing and verification

Mirror the Claude Code suite (`tests/sources/claude_code_source/`, 5 files /
~3.2k lines / 12 hand-authored fixtures of 2–6 lines each):

**Unit fixtures** (hand-written, one per behavior, exact-arithmetic assertions —
token counts and ids chosen so tests assert `== 300`, not `> 0`):

- simple conversation (meta + turn_context + user + reasoning + assistant +
  token_count + turn_complete)
- shell `function_call`/`function_call_output` pair; old-format JSON output
  string; output-as-content-array (MCP with image)
- multi-item assistant turn (reasoning + commentary message + 2 function_calls)
  → single consolidated ModelEvent
- pseudo-user messages (`environment_context`, `user_instructions`,
  `## My request for Codex:` wrapper) → system messages, not user speech
- duplicate `user_message`/`agent_message` events → deduped against
  response_items
- local compaction (`compacted` with `replacement_history`) → CompactionEvent +
  post-compaction `ModelEvent.input` equals replacement history; remote
  encrypted compaction
- interrupted turn (`turn_aborted`, dangling function_call) → flushed pending
  tool
- review thread (`source: {subagent: "review"}`) → agent span in the
  parent that names it, standalone transcript otherwise (decision 9);
  thread_spawn multi-agent pair → nested agent span
- copied fork (second `session_meta` mid-file, `forked_from_id`) — first meta
  wins; referenced fork (`history_base`) → parent backfill incl. the
  `os.utime`-backdated time-filter defeat test (port of
  `test_slug_backfill_with_time_filter`)
- `thread_rolled_back` replay
- `.zst` fixture; pre-envelope legacy file → skipped with warning; unknown
  item/event types → ignored
- discovery: date-partition walk, `session_id` filter, mtime window, child
  rollout exclusion, `limit` early-exit

**Verification against reality** (the format is reverse-engineered from Rust
source, so fixtures alone prove self-consistency, not fidelity):

1. **Real-session corpus**: run codex CLI on scripted toy tasks (a plain task,
   a tool-heavy task, a `/compact`, an interrupt, a review, a resume, a fork)
   across a small version matrix (current stable + the oldest version we claim);
   snapshot the produced rollouts as integration fixtures (scrub paths/keys).
2. **Property checks over any corpus** (importer smoke harness): every file
   yields a transcript or a logged skip reason; no user `response_item` lost;
   every `function_call` paired or flushed; per-event usage sums ≈ final
   cumulative `token_count`; timestamps monotonic; re-import → identical
   `transcript_id`s and DB dedup.
3. **Differential check vs the bridge** (once inspect_swe captures rollouts):
   the same eval run produces both a bridge-built transcript and an imported
   one — message texts, tool sequence, and token totals should agree. This is
   the strongest end-to-end verification available and also validates the
   inspect_swe capture work.
4. **Cross-check against codex's own reader**: `codex resume`/`codex exec
   resume --last` on our fixture files must not error (guards against fixtures
   drifting from the real schema).

## 6. Decisions

1. **Develop in inspect_swe first** — the parsing library goes in
   `inspect_swe/_codex_cli/_events/` from the start; scout gets the thin shell.
   Cross-repo iteration: editable install of a local inspect_swe checkout into
   scout's venv (verified working — the claude_code source suite passes against
   an editable inspect_swe). Landing scout changes requires a released
   `inspect-swe` pin bump.
2. **Copied forks: import both parent and fork** as separate transcripts,
   recording `forked_from_id` in metadata. A fork is genuinely two divergent
   conversations sharing a prefix (unlike the plan/exec slug pair, which is one
   conversation split across files); prefix dedup is an analysis-time concern.
3. **Rollbacks: replay for model view, preserve in timeline** — rolled-back
   items stay in the event timeline (they were real model calls); the
   accumulated-messages reconstruction replays the truncation so subsequent
   `ModelEvent.input` reflects what the model actually saw; an InfoEvent marks
   the boundary. Open implementation detail: how `span_messages` merges
   `Transcript.messages` across the boundary (may need graft/trim treatment
   like compaction).
4. **Paginated mode: legacy + `history_base` resolution in phase 1.** Ignoring
   `history_base` would silently truncate paginated fork/subagent transcripts,
   so parent-prefix resolution is required; `item_completed`/TurnItem extras
   (e.g. untruncated command output) are a later enhancement.
5. **`archived_sessions/` behind a param** — e.g. `include_archived: bool =
   False` (`-P include_archived=true`).
6. **Include `exec`/`mcp`-sourced rollouts**, recording `source` in metadata —
   codex's pickers hide them, but headless runs are exactly what scout analyzes.
7. **Support `.zst`** — stdlib `compression.zstd` on Python 3.14+, the
   `zstandard` package (already a scout dependency) before that.

Decisions made after the proposal:

8. **Imports stay additive; no refresh on re-import.** A resumed session
   appends to the same rollout under the same thread id, so its new turns
   don't reach a database that already holds the transcript. An earlier
   revision replaced the stored transcript on re-import and was backed out:
   it left the superseded rows live in shared parquet files, which broke the
   one-row-per-transcript-id invariant that index rebuild, dedup and the
   no-index read path depend on. Refresh should come back as a general
   mechanism that a source declares and the database layer implements.
   Until then the importing docs tell users to re-create the database.
9. **A review nests where its parent names it**; spawned sub-agents always
   nest. While a review runs, a paginated parent's rollout also gets the
   reviewing thread's items, each with that thread's id, so the parent's
   transcript holds the review as an agent span named `review`. A legacy
   parent records that a review ran and not which thread ran it, so that
   review thread imports standalone. So does one whose parent is not among
   the rollouts being imported (another date directory, a time window, a
   single `session_id`), since no transcript of that import would hold it,
   and one whose parent is in another Codex home, where the parent's
   lookup cannot find it. `codex exec review` starts a thread that makes
   no model call of its own: the reviews it hosts are that transcript's
   conversation, in order, and the first gives it its model. A review that
   codex stopped in has its span too, closed where the next review starts
   or the file ends. Internal threads (compaction, memory consolidation,
   approval review) are skipped.

   Where a review lands depends on what the import selects, and imports
   are additive (decision 8), so two cases follow. A review made after its
   parent was imported is not stored, like the turns of a resumed session.
   A review imported alone is stored again, inside its parent, when a later
   import selects both. The alternatives lose the first case too: a stored
   transcript is never rewritten, whatever identity the review has.
10. **Messages come from root-scoped events, not `timeline.root`.** These
    include the tool events of the root thread's calls, which are in spans of
    their own. This differs from the Claude Code source. `timeline_build` can
    classify a post-compaction model call as a utility agent when its
    refreshed system prompt differs from the first one, and that inferred
    span is not a thread boundary. Spawned children carry an explicit
    `span_id` and stay excluded.
11. **Injected context becomes system messages.** Codex writes
    `<user_instructions>`, `<environment_context>` and similar blocks with
    `role: user`. They convert to system messages, so the log keeps them and
    a transcript's user messages are what the user said.
12. **Ids come from the rollout.** A message takes its rollout item's id and
    a model event takes its response's first item's id; a file without item
    ids gets the thread id plus the item's position. A tool event's
    `message_id` is the id of the message with its output. `messages_from`
    names the model calls behind `Transcript.messages`, as in the other
    sources.
13. **inspect_swe owns the line format, scout owns the disk layout.** Format
    rules that scout first carried (the sub-agent source taxonomy, cutting
    a parent's history at an ordinal, recognizing a `session_meta` line) now
    sit behind `inspect_swe._codex_cli._events`.
14. **Paginated threads are read from the records codex writes for them.**
    Every rollout that codex 0.171 to 0.177 wrote on the development machine
    is `paginated`.
    - A `token_usage_record` line ends a model response and gives its usage
      and model. Codex writes `item_completed` events, and sometimes the
      previous `token_count` again, between the items of one response, so
      neither ends it. Codex migrates a legacy rollout to paginated history
      and keeps its lines, so the responses before the first record still
      take their usage from the `token_count` event.
    - A spawn is linked to its child by the `SubAgentActivity` item whose id
      is the spawn call's. The call's output names a task, not a thread.
      In code mode the model spawns from inside an `exec` script, so no
      call has the item's id. That spawn gets an agent span of its own,
      named from the child's agent path, beside the `exec` tool span.
    - A sub-agent's rollout starts with a copy of its parent's history, up
      to `subagent_history_start_ordinal`. Those lines become the
      sub-agent's model input and emit no events, since the parent's
      rollout has them. The copy ends with the parent's `spawn_agent` call
      and a `turn_aborted` event.
    - A tool call left without an output, by an interrupt or the end of the
      thread's lines, is answered `aborted` in the next model input. Codex
      adds that output when it builds the prompt and does not write it to
      the rollout.
    - `agent_message` items (a task for a sub-agent, its reply) are user
      messages that start with `Agent message from <author>:`, the form
      Inspect's agent bridge gives them in a live run. Their metadata
      records `author` and `recipient`.
    - The call that makes a compaction is a `ModelEvent` with
      `origin="compaction"`, its usage and no output message, placed before
      the `CompactionEvent`, whose `metadata["model_events"]` names it.
      Inspect records its own native compaction the same way. The
      `compacted` line repeats the thread's latest usage record, which is
      that call's when both name the same response. `Transcript.messages`
      therefore keeps the tool outputs that arrived after the last agent
      turn before the compaction. `CompactionEvent.tokens_before` is that
      call's input tokens.
    - A response item's line can carry harness `metadata`. An item marked
      `compaction_output` is what a compaction's call returned, which codex
      writes when it makes the compaction itself. It is neither a model
      response nor a message: as a response it would count the compaction's
      tokens twice. An assistant message marked
      `delivered_assistant_message` is codex's record, for older clients,
      that a tool delivered a message to the user. No model call made it
      and the line is not read. The tool's output carries the same mark and
      stays the call's output.
    - A compaction's `replacement_history` keeps messages, `agent_message`
      items, the tool calls and outputs codex retained and the encrypted
      `compaction` item. A retained call joins the assistant message before
      it. The compaction item becomes a user message holding Inspect's
      `compaction_metadata` content, as in an Inspect log of an OpenAI
      compaction.
    - An `inter_agent_communication` line is the form older codex wrote an
      `agent_message` item in, and converts to the same message.
    - A message that is only an uploaded image or audio becomes a line of
      text that says so (`[image file: <id>]`, `[audio]`), so the turn it
      starts is kept.
    - Span ids carry the thread id. An older fork's rollout repeats its
      parent's spawn call, and both threads' spans are in one transcript.
    - Each message item says what its content is
      (`content_item_kinds`: `user.text`, `environments.environment_context`,
      ...). Where the file says, that decides between a user message and a
      system message. The opening-tag rule of decision 11 covers files that
      do not. A goal the user set (`user.goal`) has a `user.` kind and is
      still a system message: codex sends it as an internal-context block
      and does not count it as a turn.
    - The result codex writes into a reviewed thread when a review ends is
      history only: no model call of that thread produced it.
    - A code mode script's `notify` adds an output to its `exec` call, which
      already has one. Codex writes it with the tool's name. It is a tool
      message in the model's next input, and the call's tool event keeps
      its first output.

    Imported this way, the token totals of all 388 local transcripts equal
    codex's own `thread_token_usage`, including a thread with three
    compactions.

The system prompt is `session_meta.base_instructions`. For a model that
takes its tools incrementally, codex also writes it as a developer message
of kind `model.base_instructions` (on by default from codex 0.164), and
that message is the first system message of the model calls that hold it.
A model call whose input has no such message starts with the text from
`session_meta`, under an id that changes with each compaction. When
`session_meta` has no `base_instructions.text` either, as in the oldest
sessions, the model calls have no system prompt.

A hosted `web_search_call` has no output item. It is server tool use
(`ContentToolUse`) in its response's content, with no `ToolEvent`.

A response that kept no item the importer reads and still has a usage
record is a model call with that usage and no output message. One a user
message cut off is such a response, and so is one made only of the unread
items below. This holds for a paginated thread, where usage comes from
usage records. In a legacy thread, where usage comes from `token_count`
events, such a response has no model event and its tokens are missing
from the total.

These three behaviors need inspect-swe 0.3.7.

Not read yet:

- `additional_tools` items (the tool definitions sent to the model), so
  `ModelEvent.tools` is empty.
- `world_state` lines, the exit code and untruncated output in
  `CommandExecution` items, and the status and error in `McpToolCall`
  items. A failed command is an error on its `ToolEvent` only in the
  oldest output format.
- A nested child's own `history_base`. A fork imported standalone resolves
  it, through every generation of a fork of a fork. A child loaded for its
  parent's transcript does not.
- `tool_search_call`, `tool_search_output` and `image_generation_call`
  items. No local rollout has one.
- A tool call left unanswered when codex exited, in a thread resumed
  later. Its `aborted` answer comes at the end of the thread and not
  before the resumed request. After an interrupt the answer comes where
  the interrupt is recorded, which can be after the `<turn_aborted>`
  message and not directly after the call.
- The oldest form of a message from another agent, an assistant message
  whose text is JSON. It imports as a model response.
- A `compacted` line without `replacement_history` (legacy threads) keeps
  the summary and not the user messages codex kept with it.
- Tool namespaces. A tool call keeps its bare name, as it does through the
  agent bridge. An MCP tool named `spawn_agent` would be read as a
  sub-agent spawn.
- A `local_shell_call` that a compaction keeps. Its output is then a tool
  message with no call before it.
- A legacy sub-agent's rollout that copied its parent's whole file, from
  before codex recorded where the child's own lines start. The parent's
  model calls would repeat inside the child's span, with their usage.
- The context messages codex also drops when it undoes a turn. An undo
  removes the turn's messages and leaves a context update written just
  before it.
- An undo of a turn that compacted. Codex then goes back to the items from
  before the compaction. The importer keeps the compacted history and
  removes the turn from that.
- An undo that is a thread's last line. `Transcript.messages` then still
  ends with the turn it removed.
- The rollout codex writes when a thread is reverted
  (`rollout-<ts>-<thread-id>_<rollout-id>.jsonl`). Codex keeps the old
  file, and the importer reads only that one, so the thread still ends
  with the turns the revert discarded. A fork of the reverted thread names
  the new file's rollout id as its `history_base`. The importer does not
  find it and warns: the fork imports without the history it inherited, or
  not at all if it made no turn of its own. No local file has the name.
- Where a fork's inherited history spawned a sub-agent, the fork's
  transcript holds all of that sub-agent's rollout, with the work it did
  after the fork point and its tokens.
- A message recorded after the thread's last model response: a prompt
  whose turn ended in an error or an interrupt before the model answered,
  or a review's result in a thread that made no later call.
  `Transcript.messages` ends with the last model call and the results of
  its tool calls, so it has none of them. The events keep them.
- Tool outputs as the model saw them. Codex cuts an output that is longer
  than the limit its line records before it sends it, and the rollout
  keeps the full text. `ModelEvent.input` has the full text. No local
  output is over its limit.
- A `role: system` message. Codex leaves it out of the model's history,
  and it imports as a system message.
- A `reasoning` item that a compaction keeps, and the summarization prompt
  codex appends to the input of the call that makes a local compaction.
- A legacy response that codex retried after a partial stream. The
  `token_count` codex repeats for the retry is counted as well.
- Rollouts from codex 0.36 to about 0.6x. That codex wrote a response's
  `token_count` before the response's items, and each tool call directly
  before its output. Read in the later order, each response takes the
  next one's usage and the last has none, and a response with two tool
  calls is two model events. Seen in the codex source at 0.50, not in a
  file.
- The error a `turn_aborted` event can carry. Its info event keeps the
  reason only, and `Transcript.error` reads completed turns.
- Where a copied fork's own lines start. Its file does not say, so its
  `model` is the model of the first response in the file, which is one it
  copied.

What a scanner that reads events sees:

`Transcript.messages` is what a scanner reads by default. A scanner that
asks for events or timelines gets its messages from `timeline_build`, and
Inspect's timeline infers utility agents from the shape of the events.
Three inferences change what such a scanner reads unless it sets
`include_utility`:

- A review run inside the thread it reviews (`/review`) that answers in
  one model call, or in two around one tool call, has its own system
  prompt under a parent with a tool loop. The timeline marks its agent
  span as a utility agent. A review that `codex exec review` hosts is not
  affected, since its host calls no tools.
- The call that makes a compaction has `origin="compaction"` and is a
  utility call, as in an Inspect log of a native compaction. The last tool
  output before the compaction is in that call's input only.
- A model call after a compaction whose system prompt differs from the
  thread's first one is a utility call (decision 10).

The events hold the explicit agent span and the compaction event in every
case. Changing the inference is a change to inspect_ai's timeline.

On the development machine none of the 376 reviews is that short. Read
this way, 387 of the 388 transcripts give every stored message but the
system messages, which a scanner leaves out. The other lacks three tool
outputs, one before each of its compactions.
