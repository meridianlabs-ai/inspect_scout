# AGENTS.md

<!-- BEGIN shared text from meridianlabs-ai/actions policy/AGENTS.md. Change it there, not here. -->
## Contribution policy — required checks before opening a PR

These rules are mandatory for AI coding agents (Claude Code, Codex, Cursor,
Devin, and similar) preparing contributions. Human contributors: see
[CONTRIBUTING.md](CONTRIBUTING.md).

A suspected security vulnerability is the exception to everything below:
post nothing about it in a public issue, comment or pull request, and
report it privately as the repository's `SECURITY.md` says.

1. **Accepted-issue check.** Is the account you are operating for a
   maintainer or collaborator (triage access or more to this repository),
   or on the shared roster at the pinned version of `meridianlabs-ai/actions`
   ([latest roster](https://github.com/meridianlabs-ai/actions/blob/main/qualified.yml))? This repository can
   add accounts in `.github/qualified.yml`. To check whether you qualify
   here, find the SHA after `pr-gate@` in this repository's gate workflow.
   Open `qualified.yml` in `meridianlabs-ai/actions` at that SHA. If
   not, every non-trivial PR requires a linked issue labeled `accepted` by a
   maintainer; `good first issue` counts as `accepted`. This applies regardless of the account's merged-PR history and
   regardless of who filed the issue — an issue filed by the same account the
   PR comes from is fine once a maintainer accepts it, and an issue filed by
   anyone else still needs the label. Link an open, accepted issue in this repository
   or in another repository the project explicitly allows. The gate checks only non-draft PRs
   opened at or after this repository's policy start time that target the
   default branch. In enforcement mode it closes those PRs without an
   accepted issue unless an exception applies. Maintainers handle other
   targets by hand. Do not open a PR without an accepted linked issue: if your finding passes
   the checks in "Filing issues" below, file an issue and stop; open the PR
   only after a maintainer accepts the issue.
2. **Deferred check.** Is the issue you are addressing labeled `deferred`?
   The project has decided not to prioritize it. Do not open a PR against it.
   If you have new evidence or demand, comment on the issue and stop. The same applies to an issue
   labeled `maintainer-only`: the project wants the work but a maintainer
   will do it, so do not open a PR against it. The gate passes PRs from
   qualified contributors and PRs a maintainer labels `qualified`. For other
   PRs, a linked `deferred` or `maintainer-only` issue overrides acceptance
   and the trivial docs exception.
3. **Duplicate check.** Search open PRs (and the linked issue's existing
   PRs) for work addressing the same problem. If a PR already exists, do not
   open a competing one — review it or comment there instead. If you believe
   your approach is materially better, make that case in a comment on the
   existing PR and wait for a maintainer's direction; if invited to proceed,
   link the two PRs in your description.
4. **Trivial-fix exception.** Documentation-only fixes (typo, broken link;
   docs files only, under 25 changed lines) may be opened directly by anyone.
   Every file must have at least one added or deleted line. For a rename,
   both paths must count as docs.
5. **Value re-evaluation.** Before opening any PR, objectively re-assess it:
   does it fix a demonstrated problem, with evidence (a reproduction or a
   failing test)? If the fix is unverified, do not open the PR. If the need
   is speculative, do not file an issue for it either.
6. **Tests run.** Before opening any PR, run the tests that cover your
   change, including any opt-in suites (slow, API-key, Docker) that cover it.
   The PR description must state that you ran them, name them, and give their
   results. A PR without that statement is not ready for review.

## Filing issues — required checks before opening one

An issue costs maintainer time to triage, and an `accepted` label commits
more. Read [What we accept](CONTRIBUTING.md#what-we-accept) and run these
checks before filing. They apply to every AI coding agent. Check 1 does not
apply when a project maintainer has asked for the audit; the other checks
still do.

**Security first.** If what you found might be a security vulnerability, do
not file a public issue or open a pull request about it, and do not post a
reproduction anywhere public. Tell the person you are working for, and
report it privately as the repository's `SECURITY.md` says. None of the
checks below apply to that report.

1. **No audits.** Do not scan or audit the codebase for bugs, missing
   features or doc gaps in order to file them. Findings of that kind are
   usually edge cases that ordinary use never reaches, and they are labeled
   `deferred` without individual review unless they meet the wrong-result
   criterion in check 2. If the person you are working for asks you to find
   something to contribute, tell them this and point them at issues labeled
   `accepted` or `good first issue`.
2. **Qualifying check.** File only if at least one holds: the person you are
   working for, or a user they are reporting for, hit the problem in real
   use; ordinary documented use reaches it; it is a regression; or a
   documented feature, used as documented, silently produces a wrong value
   on input that real use actually produces, shown in the report, not an
   input constructed to reach the code path. If none holds, do not file.
   Tell the person what you found instead.
3. **Realistic trigger.** State how ordinary use of the project reaches the
   faulty path. A mock or hand-built reproduction is fine as a
   demonstration, but it is not the trigger. If you cannot name one, do not
   file.
4. **Provenance.** Say plainly that an AI agent wrote the report, which tool
   and model, and whether the problem was hit in use or found by reading
   code. Do not present an audit finding as a user-reported failure.
5. **Report shape.** What was run, what happened, what was expected, version.
   Then analysis and any proposed approach, kept brief.
6. **Duplicate check.** Search open and closed issues first. If one exists,
   add new evidence there; do not open another.
7. **No draft PR alongside.** On the issue-first path, do not open a pull
   request, draft or otherwise, until the issue is `accepted` or
   `good first issue`. Put a failing
   test or reproduction in the issue body. This does not apply to qualified
   contributors, who may open PRs directly (check 1 of the PR policy above).
<!-- END shared text from meridianlabs-ai/actions policy/AGENTS.md -->

## Repository Structure
- **Python package** (`src/inspect_scout/`) - Core library for analyzing LLM evaluation transcripts. Provides a CLI, programmatic API, and FastAPI server. Handles transcript databases, scanners, validation, and results.
- **React frontend** (`src/inspect_scout/_view/ts-mono/`) - TypeScript monorepo (Turborepo + pnpm workspaces) for the web UI, embedded as a git submodule. See its own [CLAUDE.md](src/inspect_scout/_view/ts-mono/CLAUDE.md) and [submodule guide](src/inspect_scout/_view/ts-mono/docs/submodule-guide.md).

Development setup (`uv sync --locked --extra dev`, frontend/Git LFS setup) is in [CONTRIBUTING.md](CONTRIBUTING.md). How dependencies are installed and changed (the lock file, the cooldown) is in [DEPENDENCIES.md](https://github.com/meridianlabs-ai/actions/blob/main/DEPENDENCIES.md) in meridianlabs-ai/actions.

## Principles

- Shortcuts become someone else's problem; hacks compound into debt
- Patterns get copied—establish good ones
- Flag issues; ask before fixing
- Strict typing required
  - Python: modern syntax (`X | None`, `dict[str, Any]`)
  - TypeScript: no `any`, no type assertions
- Error handling: appropriate exceptions with context
- Respect existing patterns
- Before committing, run the appropriate checks for code you touched (lint, typecheck, test)

### Suppression gate

- Do NOT suppress lint or type errors (`# noqa`, `# type: ignore`, `# pyright: ignore`, or the file-wide `# ruff: noqa` / `# mypy: ignore-errors`). Fix the code. A deterministic gate enforces this (`make suppressions-check` against `suppressions.json`); maintainers reject suppressions that just make an error go away.
- In the rare case a suppression is correct, it requires both: a reason in a trailing hash comment segment on the same line, the only style mypy accepts (e.g. `x = f()  # type: ignore[assignment]  # stub is wrong upstream`), and `make suppressions-update` to record it in `suppressions.json`. Always suppress the specific code (`# noqa: E501`, `# type: ignore[assignment]`), never the bare code-less form.
- Every new suppression requires human maintainer approval; when it changes aggregate counts, that approval includes the `suppressions.json` diff. Expect the PR to be blocked until then, and say in the PR description why no fix is possible.
- The ledger tracks aggregate counts by file and rule, not individual source locations. Moving or replacing the same rule within one file does not alter the ledger, so reviewers must still inspect suppression changes in the source diff.
- If the `suppressions` CI check fails, never hand-edit the ledger to make it pass. Run `make suppressions-update` so the change shows in the ledger diff. `--update` refuses to grow any rule's repo-wide reason-less total (the ratchet): new suppressions must carry a reason, and the baselined reason-less ones burn down over time.
- Code imported wholesale from another repo is the one allowed ratchet exception: when a sync brings in new reason-less suppressions on lines we shouldn't rewrite (editing them creates permanent merge drift), run `python3 scripts/check_suppressions.py --update --allow-growth` to record them; it prints each rule that grew, and the growth still shows in the ledger diff for maintainer review.

### Testing
- Test observable behavior, not internal implementation details
- Do not test things that are enforced by the type system
- Test through the narrowest public API that covers the behavior
- Be efficient; avoid duplicate coverage
- Prefer data/table driven tests for maintainability
- Tests must be isolated; no shared mutable state or order dependencies
- Tests must be deterministic; control randomness with seeds
- Prefer real objects over mocks when possible
- Mark async tests with `@pytest.mark.asyncio`—pytest-asyncio runs in strict mode, so an unmarked `async def` test fails with "async def functions are not natively supported"

### Common Pitfalls
- Stay within scope—don't make unrequested changes
- Never edit generated files—`openapi.json` and `generated.ts` are generated; modify source and regenerate
- During development, run only implicated tests; run the full suite when the work is complete
- Git LFS tracks `src/inspect_scout/_view/dist/**` (built frontend assets)—without `git lfs install`, a checkout leaves pointer stubs, not real files

### Config carve-outs
- A config-level relaxation that silences a checker (a mypy override, a ruff `ignore`, etc.) is a smell—name the root cause and check whether the repo already has an established practice for the problem before reaching for one
- Escalate rather than work around: if a checker blocks you, flag it; don't relax the checker to get green
- New carve-outs must be recorded in `config_carveouts.json` with a reason (`python3 scripts/check_config_carveouts.py --update`, then fill in the reason) and get maintainer sign-off on the ledger diff—CI fails on unrecorded carve-outs

## Pull Requests

- Title PRs as Conventional Commits (`<type>: <description>`)—we squash-merge, so the PR title becomes the commit message that drives releases; `pr-title-lint` enforces it
- Describe the user-facing outcome in the title, not the mechanism: "fix: scan hangs when transcripts are on S3", not "fix: use AsyncFilesystem in transcript loader". The title becomes a release-notes line—a user scanning the notes should recognize their problem or their feature. PRs with no user-facing outcome (refactoring, tooling, docs) describe the change itself
- `feat:`/`fix:` are for user-facing changes only: they headline the release notes and bump the version. `perf:`/`revert:` also appear in the notes (no bump); `docs:`, `refactor:`, `chore:`, `build:`, `ci:`, `test:`, `style:` are hidden
- Body lines starting with `<type>:` are parsed as extra changelog entries—don't begin description lines with a conventional-commit prefix unless that's intended
- Never edit `CHANGELOG.md`, version numbers, or `.release-please-manifest.json`—Release Please owns them
- After opening a PR, watch its checks until they complete (`gh pr checks <number> --watch`); investigate and fix any failures
- A bug-fix PR from a maintainer or qualified contributor that links no issue needs a crisp minimal repro that *demonstrates* the bug—a real affected input or reproducible steps, not just an asserted root cause. A regression test that encodes an unproven premise doesn't count. Without one, review is deferred until you add it
- See [CONTRIBUTING.md](CONTRIBUTING.md) for full guidelines

### Agent review disclosure

PRs prepared by AI coding agents must disclose agent involvement in the description, including an `### Agent review` section summarizing pre-PR review passes: what model/tool reviewed, whether the review ran in a fresh context and/or used a different model from the author, how many passes, and the findings—issues found, which were fixed, and which were dismissed with a one-line reason each. Multiple passes, each in a fresh context, often catch issues a single pass misses—prefer that for non-trivial changes. If no review pass was run, say so explicitly. Never report a review that didn't happen—a fabricated or content-free claim ("reviewed, looks good") is worse than disclosing none. Example:

```
### Agent review
- Reviewer: Claude Opus 5 via /code-review (fresh context), 2 passes
- Findings: 3 — 2 fixed, 1 dismissed (flagged a missing None check that is
  guarded upstream)
```

### Submodule pointer

Never change the ts-mono submodule gitlink (`src/inspect_scout/_view/ts-mono`) unless the task is about the frontend. After any merge or rebase, if `git status` shows the submodule modified, check `git diff HEAD -- src/inspect_scout/_view/ts-mono` to tell two look-alike states apart:

- **No gitlink change** (the diff is empty; only the local submodule worktree is stale): run `git submodule update`.
- **Gitlink changed** (the recorded pointer was bumped incidentally): reset it and commit: `git checkout origin/main -- src/inspect_scout/_view/ts-mono`. `git submodule update` will NOT fix this—it syncs the working tree to the already-recorded pointer, not the reverse. Never `git add` the submodule path in this state—that stages the wrong pointer.

When a change legitimately requires a coordinated ts-mono update (e.g. regenerated types), follow [.agents/skills/land-ts-mono/SKILL.md](.agents/skills/land-ts-mono/SKILL.md).

## Documentation

Consult documentation when you need deeper context on how subsystems work.

### User Docs
`/docs/` - Quarto-based documentation site: https://meridianlabs-ai.github.io/inspect_scout/
- Scanners, transcripts, validation, results, projects, workflows, DB schema

### Design Documents
Architecture and design decisions in `/design/`.

- [Transcript data pipeline](design/data-pipeline.md)
- [Job vs infrastructure exceptions](design/exception_handling.md)
- [FastAPI endpoint async convention](design/fastapi-async.md)
- [Async generator semantics](design/generator-iterator.md)
- [Multi-process concurrency](design/mp.md)
- [Validation data structures](design/validation.md)
- [Content trust (plain-text rendering of untrusted model output)](design/content-trust.md)
- [Codex CLI importer](design/codex-import.md)
- [React Query patterns](src/inspect_scout/_view/ts-mono/apps/scout/design/react-query.md)
- [Frontend specific testing](src/inspect_scout/_view/ts-mono/apps/scout/design/front-end-testing.md)

## Python

Directory: `src/inspect_scout/`

### Scripts
| Command | Description |
|---------|-------------|
| `make check` | Run all checks (lint, format, typecheck) |
| `make test` | Run all tests |
| `pytest` | Run all tests |
| `pytest tests/path/to/test.py::test_name -v` | Run single test |
| `pytest -n 0 ...` | Run without xdist workers (debugging, `pdb`, readable output) |
| `ruff format` | Format code |
| `ruff check --fix` | Lint and auto-fix |
| `mypy src examples tests` | Type check |

Notes:
- `pytest` runs under xdist by default (`-n logical --dist worksteal` in `pyproject.toml`)
- Tests marked `slow`, `api`, or `flaky` are skipped by default; enable with `--runslow`, `--runapi`, `--runflaky`. The default suite needs no API keys

### Style
- **Formatting**: Follow Google style convention. Use ruff for formatting
- **Imports**: Use isort order (enforced by ruff)
- **Types**: All functions must have type annotations, including in tests.
- **Typed returns**: When a function returns multiple values, prefer a `NamedTuple` (or small dataclass) over a bare tuple. Adjacent same-typed slots (and `bool`/`int` adjacency) make positional mistakes invisible to the type checker; named fields keep construction sites keyword-checked and give call sites self-documenting attribute access
- **Naming**: Use snake_case for variables, functions, methods; PascalCase for classes
- **Docstrings**: Google-style docstrings required for public APIs
- **Comments at call sites**: Don't describe what a function does at the call site—the function's name and docstring already document that, and the comment will drift if the function evolves. A call-site comment is appropriate only when the *reason this caller specifically invokes it* isn't obvious from surrounding context (e.g. an unusual ordering constraint, a workaround for a known bug in this code path). When in doubt, write the docstring and leave the call site uncommented
- **Comment length**: When a comment is needed to explain rationale or context, be concise. Preserve the important information but don't be pedantic or verbose; don't replay a commit or PR description into a comment
- **Error Handling**: Use appropriate exception types; include context in error messages
- **Testing**: Write tests with pytest; maintain high coverage

### Async and Concurrency
- **Concurrent tasks**: Use `tg_collect()` from `inspect_ai._util._async` instead of `asyncio.gather()` for running concurrent async tasks
- **FastAPI endpoints must not block the event loop.** An `async def` endpoint runs on the loop thread—one sync blocking call (file I/O, subprocess, sync DB access) stalls every request. An endpoint that never awaits but does blocking I/O should be a plain `def` (FastAPI runs it in a threadpool). An endpoint that awaits *and* blocks must offload the blocker with `anyio.to_thread.run_sync`. Decision tree: [design/fastapi-async.md](design/fastapi-async.md)
- **Job errors don't crash the scan.** Failures in scanner/parse work (user scanner code, model API errors, malformed data) are caught at the containment boundary (`_parse_function`/`_scan_function`) and returned as `Error` results; only infrastructure failures propagate. Don't add handling that lets a job exception escape, and don't swallow infrastructure exceptions. See [design/exception_handling.md](design/exception_handling.md)
- **File paths**: code that handles paths must support remote URLs (`s3://`) as well as plain local paths—use `filesystem()` from `inspect_ai._util.file`, not `os`/`pathlib`, on user-supplied paths

### Common Pitfalls
- Use the venv for all Python commands: either reference `.venv/bin/` directly or run `source .venv/bin/activate`
- Set up or refresh the venv with `uv sync --locked --extra dev`. Use `uv run --no-sync`, not plain `uv run`: developers often have a local editable inspect_ai installed over the locked one, and a plain `uv run` or `uv sync` reinstalls the locked version
- After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`; CI's `uv sync --locked` fails on a stale lock. Don't override the 7-day `exclude-newer` cooldown. Every other dependency procedure is in [DEPENDENCIES.md](https://github.com/meridianlabs-ai/actions/blob/main/DEPENDENCIES.md)


## TypeScript

Directory: `src/inspect_scout/_view/ts-mono/` (run all commands from here)

See the frontend's own [CLAUDE.md](src/inspect_scout/_view/ts-mono/CLAUDE.md) for full details.

### Setup
```bash
corepack enable  # once
pnpm install
```

### Scripts
| Command | Description |
|---------|-------------|
| `pnpm check` | Run all checks (lint, format, typecheck) via Turborepo |
| `pnpm dev` | Start dev server (user typically has this running—don't start) |
| `pnpm watch` | Watch mode—defined per app (`apps/scout`, `apps/inspect`), not at the root (user typically has this running—don't start) |
| `pnpm build` | Production build |
| `pnpm test` | Run unit/integration tests |
| `pnpm lint` | Lint all packages |
| `pnpm typecheck` | Type-check all packages |
| `pnpm format` | Format code |

### Style
- Strict mode enabled; no `any`, no type assertions
- ESLint + Prettier

### Common Pitfalls
- Use pnpm, not npm—this project uses pnpm exclusively
- Hook tests don't need JSX—use `.test.ts` not `.test.tsx`; see `useMapAsyncData.test.ts`
- Run `pnpm check` to type check, lint, and otherwise check your code quality
- Run `pnpm build` before committing (not just `pnpm check`)—we ship the built .js code


## Type Sharing (Python → TypeScript)

Pipeline: Pydantic models → openapi.json → generated.ts

After Python API changes:
1. `uv sync --locked --extra dev`, then `.venv/bin/python scripts/export_openapi_schema.py`—regenerates `src/inspect_scout/_view/openapi.json`
2. In the submodule's `apps/scout`: `pnpm types:generate`—regenerates `apps/scout/src/types/generated.ts` (`pnpm build` does NOT regenerate types)
3. Commit both: `openapi.json` in this repo, `generated.ts` in the submodule. Landing a submodule change requires the coordinated flow in [.agents/skills/land-ts-mono/SKILL.md](.agents/skills/land-ts-mono/SKILL.md)

CI validates sync.

When `check-schema-and-types` fails on a PR that did not change these models, inspect_ai `main` changed a shared type. Follow [.agents/skills/sync-upstream-types/SKILL.md](.agents/skills/sync-upstream-types/SKILL.md). Do not skip the check or merge with it red.

## Repository skills

Shared skills live in `.agents/skills`. `.claude/skills` links to that directory. Use `$skill-name` in Codex or `/skill-name` in Claude Code.

## Reviewing other people's pull requests

Unless a maintainer asked for your review, submit any review on someone else's pull request as a **Comment**, never **Approve** or **Request changes**. In this repository those are maintainer decisions: a non-maintainer's verdict doesn't count toward merging and misleads the author about where their PR stands. Put any confirmation or concern in the comment text, and say that you are an AI agent and not a maintainer. This does not apply to agents acting for project maintainers.
