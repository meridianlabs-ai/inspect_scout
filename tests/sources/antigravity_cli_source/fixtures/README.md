# Antigravity test fixtures

These fixtures are hand-written miniatures, each distilled from an edge case
observed in a real Antigravity CLI corpus (agy 1.1.14–1.1.19). The `root/`
directory mirrors the on-disk layout of `~/.gemini/antigravity-cli`
(`brain/<id>/.system_generated/logs/transcript_full.jsonl` +
`annotations/<id>.pbtxt`); real conversations are not committed because they
embed prompts, paths, and account details.

- `aaaaaaaa-…0001` — simple conversation: `<USER_REQUEST>`/settings chrome,
  session-start `{{ CHECKPOINT 0 }}`, thinking + tool call/result, one
  malformed JSONL line (exercises skip-and-warn), and the tool result's line
  flushed before its planner step's (out-of-order write, exercises the
  `step_index` sort).
- `bbbbbbbb-…0002` — mid-conversation `{{ CHECKPOINT 1 }}` compaction, a
  resume seam with a verbatim-duplicated user request, and a stream-error
  `ERROR_MESSAGE`.
- `cccccccc-…0003` — parent that spawns a sub-agent (`invoke_subagent` call,
  spawn result carrying the child `conversationId`, subagent message).
- `dddddddd-…0004` — the spawned sub-agent: chrome-wrapped prompt (subagent
  prompts carry `<USER_REQUEST>` chrome like top-level ones), parallel tool
  calls, `send_message` report, and — after the final planner step — the
  `send_message` result, a stream-error `ERROR_MESSAGE`, and a user turn
  that never got a response (exercises trailing-step preservation inside
  the agent span: the tool span, the failed `ModelEvent` the error
  records, and the message records of the error text and the user turn).
- `eeeeeeee-…0005` — typed tool results (`RUN_COMMAND`, `VIEW_FILE`,
  `INVOKE_SUBAGENT`), which third-party parsers document for agy versions
  outside the corpus (the corpus records every result as `GENERIC`); the
  typed spawn result names `ffffffff-…0006`.
- `ffffffff-…0006` — the sub-agent spawned by `eeeeeeee-…0005` (minimal:
  prompt + `send_message` report).
- `77777777-…0007` — a user-only recording: prompt + `{{ CHECKPOINT 0 }}`
  and no planner step (exercises that no model call, failed or not, is
  invented for it: the prompt's message record is its only event).
- `88888888-…0008` — a recording that ends on a successful tool result
  (exercises that no model call is added after it).

Tests that need a `conversations/<id>.db` (generation metadata / token
usage) construct one at runtime via `helpers.write_generation_db`.
