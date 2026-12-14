# Task Spec Template (GPT-6.3 Tuned, v4.0)

Copy this structure to `/tmp/codex-orchestrator/<task-id>/spec.md` (and keep per-worker Specs focused at ~3–4 KB by placing shared cross-module interfaces in `/tmp/codex-orchestrator/<task-id>/contract.md`) before dispatching to `codex-worker`, `run_codex.sh`, or `run_codex_parallel.sh`.

```markdown
## Goal
<!-- Clear, testable objective of what this single worker needs to implement, diagnose, or review. -->

## Instruction Precedence
Honor applicable repository and project instructions (`AGENTS.md`) unless the user or this Task Spec explicitly overrides them. Avoid unrelated skill discovery under `~/.codex/skills/*` or `~/.agents/skills/*` unless explicitly required by the task or applicable repository instructions.

## Shared Interface Contract (If Part of a Parallel DAG)
<!-- Reference `/tmp/codex-orchestrator/<task-id>/contract.md` or inline the exact cross-module signatures, dict keys, CLI flags, and checkpoint schemas this worker MUST satisfy. -->

## Environment & Tooling Facts
- Default to local edits, static checks, and available unit tests. Do NOT run remote SSH commands or probe remote servers (handled externally by `codex-worker` / Manager).
- Local runtime facts: <!-- e.g., "macOS host has no PyTorch/zarr; use python3 -m py_compile / ast.parse / bash -n locally." -->

## Context & Relevant Files
<!-- Key files, symbols, architecture notes, and verified error snippets Codex should read first. -->
- `<path/to/file>`: <role in task>

## Allowed Scope
<!-- For `consult`: state "Read-only inspection; do not modify any files." -->
<!-- For `implement`: list exact files this worker is allowed to create or modify (must not overlap sibling parallel workers). -->

## Constraints & Non-Goals
- Reuse existing repository helpers, types, and patterns; avoid unnecessary abstractions or unrelated refactors.
- Only add or modify tests explicitly requested below or needed to verify the targeted change/bug fix.
<!-- Add task-specific invariants, backward-compatibility rules, or files not to touch. -->

## Assumptions & Blockers
- Carry authorized work through local verification. Record reversible assumptions and report blockers that materially affect scope or correctness.

<!-- run_codex.sh always adds sandbox rules to exec prompts. It skips execution guidance with explicit --max-cmds 0 and automatically omits OUTPUT_CLARITY_FOOTER for bundled schemas to avoid duplication. -->

## Done When (Review & Verification Criteria)
<!-- Explicit acceptance checklist and exact local verification commands Codex should run and verify. -->
- List offline Codex checks separately from host-side network and browser checks. Only explicit `--sandbox danger-full-access` enables Codex to verify a local UI with localhost and `ego-browser`.
- [ ] <Acceptance criterion 1>
- [ ] Local verification command(s) pass: `<exact local command>`

## Output Contract
- For `review --structured`, use `review-output-schema.json` and report findings and unverified areas explicitly.
<!-- For the general implementation receipt, populate every JSON schema field accurately (`verdict`, `summary`, `root_cause_or_design`, `changes`, `evidence` with `file:line`, `verification` with real exit codes, `risks_and_decisions`). -->
<!-- Without `--structured`: explain causal chain, exact `file:line` evidence, executed commands, and remaining risks. -->
```
