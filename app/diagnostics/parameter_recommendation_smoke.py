"""Replay one persisted Assembly parameter request offline or with one LLM call.

The probe deliberately stops before human approval and execution.  It exists
to test the integration boundary that cannot be exercised by unit fixtures:
prompt rendering, the configured model, strict response parsing, catalog
membership, and typed value validation.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from app.domains.assembly.constants import FLYE_METHOD, NEXTDENOVO_METHOD
from app.domains.assembly.selection import method_read_type
from app.entrypoints.environment import load_dotenv_without_override
from app.llm.config import load_llm_profile
from app.llm.parameters.assembly.recommender import (
    AssemblyParameterDecision,
    recommend_assembly_parameters,
    restore_assembly_parameter_decision,
)
from app.llm.parameters.assembly.request import AssemblyParameterRequestDTO
from app.llm.parameters.assembly.response import parse_parameter_submission
from app.llm.recommender import recommendation_arguments
from app.schemas.artifacts import ASSEMBLY_PARAMETER_MODEL_REQUEST
from app.schemas.parameter_catalog import MethodParameterCatalog
from app.schemas.parameter_recommendation import (
    RecommendationInputSnapshotV3,
)
from app.stages.assembly.command_builder import resolve_assembly_parameters
from app.stages.assembly.parameters.catalog import load_parameter_catalog
from app.storage.parameter_evidence import read_parameter_json
from app.storage.paths import SessionPaths


def load_request_artifact(path: str | Path) -> dict[str, Any]:
    """Read a durable manifest or request artifact and return its exact DTO."""

    request_path = Path(path).expanduser().resolve(strict=True)
    payload = json.loads(request_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"model request artifact is not an object: {request_path}")

    refs = payload.get("refs")
    if isinstance(refs, dict):
        paths = SessionPaths.from_run_dir(request_path.parent.parent.parent.parent)
        request_payload = read_parameter_json(
            {"data_dir": str(paths.run_dir), "session_id": paths.session_id},
            refs["model_request_ref"],
            expected_type=ASSEMBLY_PARAMETER_MODEL_REQUEST,
        )
    else:
        request_payload = payload

    messages = request_payload.get("messages")
    if (
        not isinstance(messages, list)
        or len(messages) != 2
        or any(not isinstance(item, dict) for item in messages)
    ):
        raise ValueError("model request artifact has no complete message pair")
    try:
        user_message = str(messages[1]["content"])
        request_dto = json.loads(user_message)
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("model request user message is invalid") from exc
    if not isinstance(request_dto, dict):
        raise ValueError("model request DTO must be an object")
    return request_dto


def evaluate_parameter_request(
    request_dto: dict[str, Any],
    *,
    input_snapshot: RecommendationInputSnapshotV3,
    decision_maker: Callable[[dict[str, Any]], AssemblyParameterDecision] | None = None,
    catalog: MethodParameterCatalog | None = None,
    response_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one exact request through parsing, membership, and value checks."""

    method_id = str(request_dto.get("method_id") or "")
    if not method_id:
        raise ValueError("parameter request is missing method_id")
    request = AssemblyParameterRequestDTO.model_validate(request_dto)
    if (
        input_snapshot.method_id != request.method_id
        or input_snapshot.task != request.task
        or input_snapshot.facts != request.facts
        or input_snapshot.stage_context != request.assembly_context
    ):
        raise ValueError("model request does not match its input snapshot")
    catalog = catalog or load_parameter_catalog(method_id)
    if catalog.method_id != method_id:
        raise ValueError("parameter catalog does not match request")

    if response_record is not None:
        decision = restore_assembly_parameter_decision(
            response_record, request_dto, catalog=catalog
        )
        # Normal recovery preserves the original failure. Diagnostics instead
        # exercise today's parser on the saved client fields, without a model.
        if not decision.valid and decision.raw_message:
            try:
                decision.raw_response = recommendation_arguments(decision.raw_message)
                decision.parsed = parse_parameter_submission(
                    json.loads(decision.raw_response), request_dto, catalog
                )
                decision.valid, decision.error = True, None
            except ValueError as exc:
                decision.error = f"{type(exc).__name__}: {exc}"
    elif decision_maker is not None:
        decision = decision_maker(request_dto)
    else:
        decision = recommend_assembly_parameters(request_dto, catalog=catalog)

    validation: dict[str, Any] = {
        "valid": False,
        "method_id": method_id,
        "violations": [],
        "warnings": [],
    }
    error = None
    if not decision.valid:
        error = decision.error or "model response was invalid"
    else:
        # Match the method's declared L0 bindings. These paths are placeholders
        # for resolution only; this probe never constructs or executes a job.
        bindings: dict[str, Any] = {
            "assembly_input_reads": ["/tmp/diagnostic_replay/reads.fastq"],
        }
        if method_id in {FLYE_METHOD, NEXTDENOVO_METHOD}:
            bindings["assembly_method_read_type"] = method_read_type(
                method_id, request.assembly_context.read_type
            )
            bindings["assembly_output_dir"] = "/tmp/diagnostic_replay/out"
            if method_id == NEXTDENOVO_METHOD:
                bindings["assembly_input_reads"] = "/tmp/diagnostic_replay/reads.fofn"
        else:
            bindings["assembly_output_prefix"] = "diagnostic_replay"
        try:
            resolved = resolve_assembly_parameters(
                catalog=catalog,
                l0_executor_values=bindings,
                snapshot=input_snapshot,
                approved_l2=dict((decision.parsed or {}).get("parameters") or {}),
            )
            validation.update(
                valid=True,
                effective_parameters=resolved.effective_parameters,
                effective_sources=resolved.effective_source_by_parameter,
            )
        except ValueError as exc:
            error = f"{type(exc).__name__}: {exc}"
    if error:
        validation["violations"].append(
            {"parameter": None, "value": None, "reason": error}
        )

    return {
        "schema_version": 1,
        "method_id": catalog.method_id,
        "task": request_dto.get("task"),
        "decision": decision.model_dump(mode="json"),
        "validation": validation,
        "passed": bool(decision.valid and validation["valid"]),
    }


def run_probe(
    *,
    model_request_ref: str | Path,
    output_dir: str | Path,
    offline: bool = False,
) -> tuple[dict[str, Any], Path]:
    """Replay saved evidence offline or send one request and save the result."""

    request_path = Path(model_request_ref).expanduser().resolve(strict=True)
    destination = Path(output_dir).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    request_dto = load_request_artifact(request_path)
    input_snapshot = RecommendationInputSnapshotV3.model_validate_json(
        request_path.with_name("input_snapshot.json").read_text(encoding="utf-8")
    )
    response = None
    catalog = None
    if offline:
        response = json.loads(
            request_path.with_name("model_response.json").read_text(encoding="utf-8")
        )
        if not isinstance(response, dict):
            raise ValueError("invalid offline response record")
        basis = json.loads(
            request_path.with_name("basis_snapshot.json").read_text(encoding="utf-8")
        )
        catalog = MethodParameterCatalog.model_validate(basis["catalog_snapshot"])
    result = evaluate_parameter_request(
        request_dto,
        input_snapshot=input_snapshot,
        catalog=catalog,
        response_record=response,
    )
    result["offline"] = offline
    result["source_model_request"] = str(request_path)
    summary_path = destination / "summary.json"
    summary_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return result, summary_path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Replay one persisted Assembly parameter model request through "
            "the configured LLM."
        )
    )
    parser.add_argument("--model-request", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Reparse model_response.json and its frozen catalog without a model.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if not args.offline:
            dotenv_ref = load_dotenv_without_override()
            llm_profile = load_llm_profile()
            if not llm_profile.api_key:
                raise ValueError(
                    "GENE_AGENT_LLM_API_KEY was neither exported nor found in .env"
                )
        summary, summary_ref = run_probe(
            model_request_ref=args.model_request,
            output_dir=args.output_dir,
            offline=args.offline,
        )
    except Exception as exc:
        print(
            f"error: parameter LLM smoke setup failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2

    print(f"method_id: {summary['method_id']}")
    if not args.offline:
        print(f"llm_model: {llm_profile.model}")
        print(f"llm_base_url_configured: {bool(llm_profile.base_url)}")
        print(f"dotenv_ref: {dotenv_ref or 'none (exported environment only)'}")
    print(f"offline: {args.offline}")
    print(f"output_method: {summary['decision']['model_call']['output_method']}")
    print(f"passed: {summary['passed']}")
    print(f"summary_ref: {summary_ref}")
    if not summary["passed"]:
        for violation in summary["validation"]["violations"]:
            reason = violation.get("reason") or "validation failed"
            print(f"violation: {reason}", file=sys.stderr)
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
