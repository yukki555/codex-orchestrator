"""Schema checks shared by the Antigravity workflow templates."""

import json
from pathlib import Path

from .schema_check import matches_schema


def worker_schema(mode):
    path = Path(__file__).resolve().parents[2] / "references" / f"{mode}-output-schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    for key in ("status", "summary_json", "last_message"):
        schema["properties"][key] = {"type": "string"}
        schema["required"].append(key)
    return schema


def _canonical_challenge(item):
    if not isinstance(item, dict):
        return item
    item = item.copy()
    for alias, key in (("claim_or_assumption", "target_claim"), ("objection", "counter_argument")):
        if alias in item and key not in item:
            item[key] = item.pop(alias)
    return item


def normalize_result(result, schema):
    if not isinstance(result, dict):
        result = {}
    if isinstance(result.get("challenges"), list):
        result = {**result, "challenges": [_canonical_challenge(item) for item in result["challenges"]]}
    if matches_schema(result, schema) and all(
        value.strip() for challenge in result.get("challenges", []) for value in challenge.values()
    ):
        return result
    return {
        "verdict": "blocked", "status": "error", "summary": "The agent returned malformed output.",
        **{key: result[key] if isinstance(result.get(key), str) else "" for key in ("summary_json", "last_message")},
        **{key: [] for key, field in schema["properties"].items() if field["type"] == "array"},
    }
