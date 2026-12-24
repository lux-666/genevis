"""Public Assembly evidence from verified artifacts, never current host defaults."""

from __future__ import annotations

import json
from typing import Any

from app.llm.json_response import validate_model_response_record
from app.llm.parameters.assembly.response import submitted_settings
from app.schemas.artifacts import (
    ASSEMBLY_METHOD_MODEL_REQUEST,
    ASSEMBLY_METHOD_MODEL_RESPONSE,
    ASSEMBLY_PARAMETER_MODEL_REQUEST,
    ASSEMBLY_PARAMETER_MODEL_RESPONSE,
    ArtifactRef,
)
from app.storage.artifacts import ArtifactIndexView


def advisor_calls(index: ArtifactIndexView) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in index.records:
        kind = record["artifact_type"]
        if kind not in (
            ASSEMBLY_METHOD_MODEL_REQUEST,
            ASSEMBLY_PARAMETER_MODEL_REQUEST,
        ):
            continue
        method = kind == ASSEMBLY_METHOD_MODEL_REQUEST
        row: dict[str, Any] = {
            "workflow_step_id": record.get("workflow_step_id"),
            "purpose": "method" if method else "parameters",
            "recommendation_id": record.get("recommendation_id"),
            "request_ref": record["path_ref"],
            "status": "unknown",
            "case_count": None,
        }
        try:
            request_ref = ArtifactRef.model_validate(
                {key: record[key] for key in ArtifactRef.model_fields}
            )
            path = index.resolve(request_ref)
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError, TypeError):
            request = None
        # Baselines persist the same request shape for reproducibility.
        if (
            not method
            and isinstance(request, dict)
            and request.get("policy_skipped_model") is True
        ):
            continue
        rows.append(row)
        if not isinstance(request, dict):
            continue
        try:
            payload = json.loads(request["messages"][1]["content"])
            if method and (
                payload != request["prompt_payload"]
                or request["session_id"] != index.paths.session_id
            ):
                continue
            cases = payload["knowledge_evidence"]["cases"]
            if isinstance(cases, list):
                row["case_count"] = len(cases)
            response_ref = index.ref_for_path(
                path.with_name(
                    "method_model_response.json" if method else "model_response.json"
                ),
                expected_type=ASSEMBLY_METHOD_MODEL_RESPONSE
                if method
                else ASSEMBLY_PARAMETER_MODEL_RESPONSE,
            )
            response = json.loads(
                index.resolve(response_ref).read_text(encoding="utf-8")
            )
            if not isinstance(response, dict) or (
                method and response.get("request_sha256") != request_ref.sha256
            ):
                continue
            envelope = validate_model_response_record(
                response,
                expected_schema_version=1 if method else 2,
                label="Assembly response",
            )
            row.update(
                status="parsed" if envelope["validity"] == "parsed" else "failed",
                model_call=envelope["model_call"],
                response_ref=response_ref.path_ref,
            )
            if not method and envelope["validity"] == "parsed":
                submission = json.loads(envelope["raw_response"])
                if isinstance(submission, dict):
                    if payload.get("proposal_mode") == "pqf_v5_1":
                        row["selected_track"] = "exploratory"
                        row["recommended_parameter_count"] = len(
                            submitted_settings(submission["recommended"]["parameters"])
                        )
                        submission = submission["exploratory"]
                    settings = submitted_settings(submission.get("parameters"))
                    count = sum(value is not None for value in settings.values())
                    row["parameter_decision"] = "explicit" if count else "defaults"
                    row["parameter_count"] = count
                    if "missing_info" in submission:
                        row["missing_info"] = submission["missing_info"]
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            # A persisted request alone cannot establish that a model returned.
            continue
    return rows
