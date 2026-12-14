---
name: impl
description: >-
  Plan and delegate implementation to Codex CLI via run_codex.sh, verify with optional host Proof-of-Work or TDD,
  and report in Chinese. Route remote SSH and GPU operations through remote-runner or /dispatch.
---

# Single-Task Structured Implementation (`/impl`)

Consult `../codex-orchestrator/references/cli-reference.md` only when using advanced `--tdd`, `--contract`, or `--verify-cmd` options.

Execute strictly in order:

1. **Fold-First Check & Targeted Exploration**:
   * Start with focused reads and read-only checks. Delegate a scoped question to `research` when an unresolved dependency or uncertain behavior could change the implementation and independent investigation would help.
   * Clarify any major architecture or scope tradeoff with the user before implementing.
   * For changes to visible layout, theme, hierarchy, responsive behavior, or interaction states, apply ../codex-orchestrator/references/frontend-visual-workflow.md before choosing single-task or DAG implementation.
   * Default to one `gpt-6.3-astra` worker for a coherent change. Switch to `/dag` only when interfaces and verification are independent and the time saved exceeds coordination and integration costs.
2. **Author GPT-6.3 Spec (Optional Cross-Model TDD)**:
   * Write `/tmp/codex-orchestrator/<task-id>/spec.md` using `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/references/task-spec-template.md`.
   * For bug fixes or strict algorithmic contracts, use host `--tdd` to verify RED and GREEN and protect the staged tests. See `cli-reference.md` for flags.
3. **Delegate Implementation (1-Hop First)**:
   * **Default (1-hop)**: Invoke `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/scripts/run_codex.sh implement --dir "<repo>" --structured --stdout-mode facts --spec /tmp/codex-orchestrator/<task-id>/spec.md --out-dir /tmp/codex-orchestrator/<task-id>/implement` (add `--verify-cmd` / `--verify-preset` and `--protected-path` when host-side Proof-of-Work is desired). `implement` defaults to `gpt-6.3-astra high fast`.
   * Use `high` for routine work, `xhigh` for complex coherent changes, in-depth review, research, critique, or analysis, and `max` for the hardest architecture, concurrency, or numerical audits. `ultra` and `persistent` are opt-in. Do not nest `ultra` inside an external parallel `/dag`.
   * The default sandbox is offline `workspace-write`. For local Web/UI tasks, explicitly pass `--sandbox danger-full-access` only when `gpt-6.3-astra` should implement, preview on localhost, and visually verify with `ego-browser` in one loop.
   * For risky behavior changes, cross-module invariants, or gaps in test evidence, use `run_codex.sh review --dir "<edited checkout>" --uncommitted --structured` after implementation. Reuse a valid review only after verifying identical baseline, scope, inputs, and actual file contents. Summary statistics alone cannot establish file content equality. When review is warranted, rerun it after further edits or if any of these conditions cannot be verified. The review defaults to `gpt-6.3-astra high fast`.
   * Use `codex-worker` for local repair loops (`<= 2` rounds) or noisy local build logs. Route remote SSH/GPU operations to `remote-runner` or `/dispatch`.
   * Never run `implement` in-place against this plugin's own script directory; pass `--worktree` or run from a frozen `/tmp` script copy.
4. **Layered Independent Verification**:
   * Always complete final host verification after writes. Reuse valid verification only after verifying identical baseline, scope, inputs, and actual file contents. Rerun checks after edits or if any of these conditions cannot be verified.
   * Confirm `status == "ok"`, `exit_code == 0`, `structured_valid == true`, and (when enabled) `verification.json["ok"] == true` in `summary.json`.
   * Before reading `last_message.md`, inspect `git diff --stat`, key hunks and host `verification.json` when present. Audit every Spec `Done When` item for diff or test proof and explicitly report skipped or unverified items. The `facts` preview keeps Codex prose off stdout.
5. **Chinese Executive Brief**:
   * Rewrite findings from scratch in calm, precise natural Chinese following the **Communication Charter v3.2** in `~/.gemini/config/plugins/codex-orchestrator/skills/codex-orchestrator/references/user-brief-template.md` (use the compact lightweight route for 1–2 file targeted changes, or the heavyweight engineering route for multi-module/cross-host deliveries; never paste raw Codex prose or internal metadata).
