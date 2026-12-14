"""Antigravity /run-workflow template for independent, read-only proposal critique."""

import json
import shlex
import sys
from collections.abc import Mapping
from pathlib import Path


runner = (Path(globals()["__file__"]).resolve().parents[1] / "scripts" / "run_codex.sh"
          if "__file__" in globals() else None)
if runner is None or not runner.is_file():
    runner = (Path.home() / ".gemini/config/plugins/codex-orchestrator"
              / "skills/codex-orchestrator/scripts/run_codex.sh")


sys.path.insert(0, str(runner.parent))
try:
    from codex_orch.workflow_results import normalize_result, worker_schema
finally:
    sys.path.pop(0)


CRITIC_SCHEMA = worker_schema("critique")


async def main():
    timeout = args.get("timeout")
    timeout_args = ["--timeout", str(timeout)] if timeout is not None else []
    proposal_path = args["proposal_path"]
    target_dir = args["target_dir"]
    out_dir = args["out_dir"].rstrip("/")
    perspectives = args.get("perspectives", [
        "systems-reliability", "correctness-edge-cases", "cost-simplicity",
    ])

    restrictions = []
    for key in ("restrictions", "constraints"):
        value = args.get(key) or ()
        if isinstance(value, Mapping):
            value = (f"{name}: {entry}" for name, entry in value.items())
        elif isinstance(value, str):
            value = (value,)
        lines = (str(entry) for entry in value if entry is not None)
        restrictions.extend(line for line in lines if line.strip())
    parent_restrictions = "\n".join(restrictions)

    async def critique(item):
        idx, perspective = item
        worker_dir = f"{out_dir}/critic-{idx:03d}"
        spec_path = f"{worker_dir}/spec.md"
        parent = f"\n\n## Parent Restrictions\n{parent_restrictions}" if parent_restrictions else ""
        command = shlex.join([
            str(runner), "critique", "--structured", "--ephemeral", "--dir", target_dir,
            "--spec", spec_path, "--out-dir", worker_dir, *timeout_args,
        ])
        result = await agent(
            prompt=(
                f"Create the artifact directory {worker_dir!r} and save this brief at {spec_path!r}:\n"
                f"Read the proposal at {proposal_path!r} and critique it independently from "
                f"the {perspective!r} perspective. Inspect supporting evidence in the target directory. "
                "Give each challenge a severity, target claim, counterargument, precise evidence "
                f"location, and suggested fix. Use P0 for blockers and P1 for major issues.{parent}\n\n"
                "Use the installed codex-orchestrator scripts/run_codex.sh for this command:\n"
                f"{command}\n"
                "Keep the proposal and target read-only and write only to the assigned artifact "
                "directory. Return the wrapper status from summary.json and the requested evidence "
                "from its structured last message."
                " Normalize findings into complete sentences without carrying over Codex shorthand. "
                "Preserve exact anchors, include artifact pointers, and state gaps. "
                "Summarize diagnostics if the wrapper fails."
            ),
            schema=CRITIC_SCHEMA,
            role=f"Critic {perspective}",
            type_name="codex-worker",
        )

        return normalize_result(result, CRITIC_SCHEMA)

    phase("Critique proposal in parallel")
    results = await parallel(list(enumerate(perspectives, start=1)), critique)
    prioritized = [
        {**challenge, "perspective": perspective}
        for severity in ("P0", "P1")
        for perspective, result in zip(perspectives, results)
        if result["status"] == "ok"
        for challenge in result["challenges"]
        if challenge["severity"] == severity
    ]
    log(json.dumps({
        "prioritized_challenges": prioritized,
        "critics": [{"perspective": name, "result": result} for name, result in zip(perspectives, results)],
    }, ensure_ascii=False))


await main()
