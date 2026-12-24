"""Build and compare offline PQF previews. No model, review or execution calls."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from copy import deepcopy
from pathlib import Path
from typing import Any

from app.domains.assembly.constants import HIFIASM_METHOD
from app.domains.parameter_recommendation.catalog import load_method_parameter_catalog
from app.llm.json_response import parse_json_object
from app.llm.parameters.assembly.request import AssemblyParameterRequestDTO
from app.llm.parameters.assembly.response import (
    parameter_schema,
    parse_parameter_submission,
)
from app.llm.prompts import PROMPT_ROOT
from app.llm.recommender import recommendation_arguments
from app.schemas.parameter_catalog import MethodParameterCatalog

TRACKS = ("recommended", "exploratory")
SYSTEM = PROMPT_ROOT / "assembly" / "parameter_hifiasm_pqf_v5_1_system.md"
Record = dict[str, Any]


def _validate_request(source: Record, catalog: MethodParameterCatalog) -> Record:
    messages = source["messages"]
    if [m["role"] for m in messages] != ["system", "user"]:
        raise ValueError("Expected a single system/user pair")
    dto = parse_json_object(messages[1]["content"])
    request = AssemblyParameterRequestDTO.model_validate(dto)
    if request.method_id != HIFIASM_METHOD or request.task != "recommend_initial":
        raise ValueError("This preview requires an initial HiFi hifiasm request")
    (tool,) = source["tools"]
    schema = tool["function"]["parameters"]
    if (
        tool["function"]["name"] != "submit_recommendation"
        or not tool["function"]["strict"]
        or set(schema["required"]) != set(TRACKS)
        or set(schema["properties"]) != set(TRACKS)
    ):
        raise ValueError("Expected the V5 dual-track function")
    dto["proposal_mode"] = "pqf_v5_1"
    expected = parameter_schema(dto, catalog)["properties"]["recommended"]
    if any(schema["properties"][name] != expected for name in TRACKS):
        raise ValueError("Preview schema and installed parameter catalog differ")
    return dto


def build_preview(source: Record) -> Record:
    """Change only the system prompt in an existing dual-track API request."""
    _validate_request(source, load_method_parameter_catalog(HIFIASM_METHOD))
    body = deepcopy(source)
    body["messages"][0]["content"] = SYSTEM.read_text(encoding="utf-8").strip()
    return body


def _track(parsed: Record, dto: Record) -> Record:
    params = parsed["parameters"]
    defaults = {
        name: spec["default"]
        for name, spec in dto["adjustable_parameters"].items()
        if "default" in spec
    }
    effective = {**defaults, **params}
    level = effective.get("purge_level")
    if level in (1, 2, 3) and dto.get("defaults_build") == "0.25.0-r726":
        defaults["purge_similarity"] = 0.55 if level == 3 else 0.75
    repeated = {k for k, v in params.items() if v == defaults.get(k)}
    return {
        **parsed,
        "explicit_defaults": sorted(repeated),
        "overrides": {k: v for k, v in sorted(params.items()) if k not in repeated},
    }


def differences(recommended: Record, exploratory: Record) -> Record:
    """Compare standalone overrides, including reversion to an implicit default."""
    common = sorted(recommended.keys() & exploratory.keys())
    return {
        "shared": {
            k: recommended[k] for k in common if recommended[k] == exploratory[k]
        },
        "changed": {
            k: {"recommended": recommended[k], "exploratory": exploratory[k]}
            for k in common
            if recommended[k] != exploratory[k]
        },
        "added": {
            k: exploratory[k] for k in sorted(exploratory.keys() - recommended.keys())
        },
        "withdrawn": {
            k: recommended[k] for k in sorted(recommended.keys() - exploratory.keys())
        },
    }


def _arguments(response: Record) -> Record:
    if "choices" not in response:
        return response
    (choice,) = response["choices"]
    if not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
        raise ValueError("Expected an assistant message")
    message = choice["message"]
    if choice.get("finish_reason") != "tool_calls" or message.get("refusal"):
        raise ValueError("Expected a completed tool call")
    return parse_json_object(recommendation_arguments({"additional_kwargs": message}))


def compare(body: Record, response: Record) -> Record:
    """Validate the two submissions independently of the production approval path."""
    catalog = load_method_parameter_catalog(HIFIASM_METHOD)
    dto = _validate_request(body, catalog)
    args = _arguments(response)
    if set(args) != set(TRACKS):
        raise ValueError("Expected exactly recommended and exploratory")
    parsed = parse_parameter_submission(args, dto, catalog)
    result: Record = {
        "recommended": _track(parsed.pop("recommended"), dto),
        "exploratory": _track(parsed, dto),
    }
    delta = differences(*(result[name]["overrides"] for name in TRACKS))
    result["delta"] = delta
    result["distinct"] = any(delta[k] for k in ("changed", "added", "withdrawn"))
    result["clean"] = all(
        not result[k]["explicit_defaults"] and not result[k]["missing_info"]
        for k in TRACKS
    )
    if "usage" in response:
        result["usage"] = response["usage"]
    return result


def summarize(runs: list[Record]) -> Record:
    valid = [r for r in runs if "error" not in r]
    summary: Record = {
        "submitted": len(runs),
        "valid_pairs": len(valid),
        "clean_pairs": sum(r["clean"] for r in valid),
        "distinct_pairs": sum(r["distinct"] for r in valid),
        "pairs_with_questions": sum(
            any(r[k]["missing_info"] for k in TRACKS) for r in valid
        ),
    }
    for track in TRACKS:
        counts = Counter(tuple(sorted(r[track]["overrides"].items())) for r in valid)
        summary[track] = {
            "unique_configurations": len(counts),
            "most_frequent_count": max(counts.values(), default=0),
            "mean_overrides": (
                sum(len(r[track]["overrides"]) for r in valid) / len(valid)
                if valid
                else None
            ),
        }
    return {"summary": summary, "runs": runs}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    build.add_argument("request", type=Path)
    check = commands.add_parser("compare")
    check.add_argument("request", type=Path)
    check.add_argument("responses", nargs="+", type=Path)
    args = parser.parse_args()
    body = parse_json_object(args.request.read_text(encoding="utf-8"))
    if args.command == "build":
        output = build_preview(body)
    else:
        runs = []
        for path in args.responses:
            try:
                run = compare(body, parse_json_object(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError, KeyError) as exc:
                run = {"error": str(exc)}
            runs.append({"file": path.name, **run})
        output = summarize(runs)
    print(json.dumps(output, indent=2, ensure_ascii=False, allow_nan=False))
    if args.command == "compare" and any("error" in run for run in output["runs"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
