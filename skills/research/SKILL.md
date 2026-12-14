---
name: research
description: >-
  Run a 4-stage multi-model deep research workflow: fold-first gate, freeze a verified corpus,
  fan out parallel Codex research workers (CLI or /run-workflow template) with structured
  citations, optional synthesis critique, spot-check sources, and deliver a clear Chinese brief.
---

# Deep Multi-Model Research Workflow (`/research`)

Act as **Principal Research Manager** in Google Antigravity orchestrating **Gemini (breadth collection, synthesis, source spot-checking) + Codex `gpt-6.3-astra` (deep corpus extraction, structured evidence, synthesis critique)**.

Execute strictly in order:

1. **Stage 0 — Fold-First Gate, Scope Alignment & Frozen Corpus (`corpus/`)**:
   * Default to single-pass local aggregation when it can answer the question. Fan out for independently verifiable evidence slices when the time saved exceeds coordination and synthesis costs.
   * Gather primary sources using Gemini's `search_web`, `browser` subagent, `read_file`, or external SSH fetches into `/tmp/codex-orchestrator/<task-id>/corpus/` along with `sources_index.json`.
   * Keep Codex **offline on the frozen `corpus/` by default**; pass `--web-search` only when live search inside Codex is explicitly desired.
2. **Stage 1 — Research the Corpus**:
   * When one pass suffices, invoke `run_codex.sh research --dir "<corpus_or_repo>" --structured --spec ...` directly (read `last_message.md` if stdout was compacted).
   * **Headless CLI batch for parallel research**. Author slice Specs + `manifest.json` and run `run_codex_parallel.sh --out-dir /tmp/codex-orchestrator/<task-id>/stage1 --mode research --structured --max-parallel 3 --dir /tmp/codex-orchestrator/<task-id>/corpus --manifest /tmp/codex-orchestrator/<task-id>/manifest.json`. `research` defaults to `gpt-6.3-astra xhigh fast`.
   * **Native Antigravity `/run-workflow` card UI (optional for interactive read-only slices)**. Run `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/workflows/research_parallel.py` via `run_workflow(ScriptPath=..., Args={"corpus_dir": ..., "slices": [...], "out_dir": ..., "run_critique": true})`. Pass applicable parent restrictions in `restrictions` as a string or list.
3. **Stage 2 — Synthesis Critique (Recommended for High-Stakes Decisions)**:
   * Audit successful Stage 1 findings against the frozen corpus. For an independent corpus critique, give a separate critic only the questions and source corpus, withholding Stage 1 findings. For a manual synthesis critique, write a neutral synthesis draft (`/tmp/codex-orchestrator/<task-id>/draft.md`) and run one independent Codex `critique` pass (`run_codex.sh critique --dir /tmp/codex-orchestrator/<task-id> --structured --spec ...`).
4. **Stage 3 — Source Spot-Check & Chinese Decision Brief**:
   * For a single run verify `status == "ok"` and `structured_valid == true` in `summary.json`. For parallel runs check the overall status in `parallel-summary.json` and verify each task’s `status` and `tasks[].structured_valid` or its individual `summary.json` before using its findings.
   * Spot-check at least `2–3` core `claims` against their cited `source_ids` / `quote_or_location` directly via `read_file` (or source URL).
   * Rewrite into a decision-ready Chinese brief following the **deep research / red-team / analysis route** of the Communication Charter v3.2 in `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/references/user-brief-template.md`. Apply the Synthesis Firewall. Preserve exact evidence anchors and measurements, explain gaps, and rewrite working shorthand in self-contained Chinese.
