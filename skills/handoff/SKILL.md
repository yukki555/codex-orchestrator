---
name: handoff
description: Inspect Antigravity context, write a verified handoff packet, and launch a successor.
---

# Session Handoff (`/handoff`)

1. **Quiescence Gate**. Await tasks. Collect subagent and Launch-Verify-Return receipts. Finish the milestone or leave a conflict-free workspace.
2. Run `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/scripts/handoff.sh inspect`. Check context, band, checkpoints, model, activity, and `effective_mode`. Use `/compact` to trim. Caps are `240K/340K`. At a completed milestone near `200K` or above with `>= 10` substantial turns left (`~107s` with cold start vs. `11–14s/turn`), follow `effective_mode`. `auto` creates, `propose` suggests, `off` skips. Explicit `/handoff` proceeds.
3. Draft eight sections in `<artifactDirectoryPath>/handoff/draft-handoff.md` or `/tmp/codex-orchestrator/handoff-draft.md` (400–24,576 bytes). Compress history. Omit placeholders, comments, and secrets.

- `## 1. Objective & Immutable Constraints`. Give goals, completion criteria, constraints, and approvals.
- `## 2. Current Phase & Remaining Checklist`. List progress, remaining work, next atomic action, and parallel assignments.
- `## 3. Verified Facts & Evidence Anchors`. Use up to five bullets for verified symbols and lines, immutable interface constraints, and evidence (commits, exits, measurements). Label hypotheses.
- `## 4. Architecture & Decisions Locked`. Record decisions and rationale.
  At >= 3 research hops, consider Concept Glossary and Current Milestone Stack (Section 3) and Occam Check (Section 4).
- `## 5. Dead Ends & Do-Not-Repeat Pitfalls`. Record failures, causes, and environment quirks.
- `## 6. Active Working Set`. Give Immediate Touch (1–2 paths with line ranges) and a Reference Map for bounded reads.
- `## 7. Codex Orchestrator & Artifact State`. Link specs, receipts, checks, and thread IDs with resume status.
  In Sections 6–7, host-qualify remote paths (e.g. `ARX3:/tmp/run.json`) outside `/mnt/`, `/root/`, `/home/`, `/data/`, `/opt/conda/`, and `/workspace/`. Backtick suffix globs like `*/plots/keyframes`. Use `--workspace <subdir>` or paths relative to the root.
- `## 8. Open Risks, Unverified Boundaries & Pending User Decisions`. List gaps and decisions.

4. Run `handoff.sh create --packet "<draft>" --workspace "<repo>" --artifact-dir "<artifacts>" --resume-mode auto`. Use `pause` for decisions. Require user approval for `--archive-old`. `CODEX_HANDOFF_MODE` overrides inheritance. Pin runs with `--dispatch-run-dir <dir>`.
   - Turn 1. Read `handoff-hop-NN.md`, check Git and Section 6, then take the next atomic action. Skip unchanged `SKILL.md` and `AGENTS.md` and verified files unless editing them. Dispatch `research` only for named open questions. Use `Model="flash"` for bounded lookups. Scope `Model="inherit"` cross-module audits and set a stop condition.
   - On exit 7, read `receipt.status`. Give `fallback_prompt_path` for manual startup on `ls_api_unreachable`. Give `attempt_tag` for operator reconciliation before retry on `create_outcome_unknown`.
5. **Terminal-Action Receipt**. On exit 0, stop mutations. In natural Chinese, give successor and packet links, context usage/limit, model, hop count/limit, and next action.
   - Follow **Communication Charter v3.2** (`../codex-orchestrator/references/user-brief-template.md`). Disclose verification gaps.
