"""Invoke the Assembly parameter model and parse its strict response."""

from __future__ import annotations

from typing import Any, Mapping

from pydantic import BaseModel, Field

from app.domains.parameter_recommendation.catalog import load_method_parameter_catalog
from app.llm.factory import build_chat_model
from app.llm.json_response import (
    parse_json_object,
    validate_model_response_record,
)
from app.llm.parameters.assembly.prompt import render_assembly_parameter_messages
from app.llm.parameters.assembly.response import (
    normalize_parameter_recommendation,
    parameter_schema,
    parse_parameter_submission,
)
from app.llm.provenance import ModelCallProvenance
from app.llm.recommender import StructuredRecommender, recommendation_arguments
from app.schemas.parameter_catalog import MethodParameterCatalog


class AssemblyParameterDecision(BaseModel):
    """Raw provider output and its syntactically parsed recommendation."""

    raw_response: str
    raw_message: dict[str, Any] = Field(default_factory=dict)
    parsed: dict[str, Any] | None = None
    valid: bool = False
    error: str | None = None
    model_id: str | None = None
    model_call: ModelCallProvenance = Field(default_factory=ModelCallProvenance)


def recommend_assembly_parameters(
    request_dto: Mapping[str, Any],
    *,
    catalog: MethodParameterCatalog | None = None,
    messages: list[dict[str, str]] | None = None,
) -> AssemblyParameterDecision:
    """Invoke once; parameter semantics remain for the human reviewer."""

    invocation_messages = (
        messages
        if messages is not None
        else render_assembly_parameter_messages(request_dto)
    )
    catalog = catalog or load_method_parameter_catalog(request_dto["method_id"])
    result = StructuredRecommender(
        lambda payload: parse_parameter_submission(payload, request_dto, catalog),
        schema=parameter_schema(request_dto, catalog),
        method="function_calling",
    ).invoke(invocation_messages, model_factory=build_chat_model)
    return AssemblyParameterDecision(
        raw_response=result.raw_response,
        raw_message=result.raw_message,
        parsed=result.parsed,
        valid=result.valid,
        error=result.error,
        model_id=result.model_id,
        model_call=result.model_call,
    )


def restore_assembly_parameter_decision(
    record: Mapping[str, Any],
    request_dto: Mapping[str, Any],
    *,
    catalog: MethodParameterCatalog | None = None,
) -> AssemblyParameterDecision:
    """Rehydrate a decision from immutable model-response evidence."""

    envelope = validate_model_response_record(
        record,
        expected_schema_version=2,
        label="persisted Assembly model response",
    )
    raw = envelope["raw_response"]
    message = envelope.get("raw_message", {})
    parsed = None
    if envelope["validity"] == "parsed":
        payload = parse_json_object(raw)
        if envelope["model_call"]["output_method"] == "function_calling":
            if parse_json_object(recommendation_arguments(message)) != payload:
                raise ValueError(
                    "persisted function arguments differ from raw_response"
                )
            parsed = parse_parameter_submission(
                payload,
                request_dto,
                catalog or load_method_parameter_catalog(request_dto["method_id"]),
            )
        else:
            if request_dto.get("proposal_mode") == "pqf_v5_1":
                raise ValueError("PQF V5.1 requires a dual-track function call")
            # Legacy prompt JSON allowed empty mappings and optional summaries.
            parsed = normalize_parameter_recommendation(payload, dict(request_dto))
    return AssemblyParameterDecision(
        raw_response=raw,
        raw_message=message,
        parsed=parsed,
        valid=parsed is not None,
        error=envelope["error"],
        model_id=envelope["model_id"],
        model_call=ModelCallProvenance.model_validate(envelope["model_call"]),
    )
