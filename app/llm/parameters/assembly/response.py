"""Strict Assembly parameter-recommendation response contract.

The model returns the explicit L2 parameter mapping it recommends for the
current attempt. Application code does not merge catalog defaults, previous
attempts, or policy-derived values into that mapping. Omitted L2 parameters are
not emitted by Gene Agent and remain tool defaults. Validate new function
submissions before review and preserve the original parser for historical records.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from app.domains.parameter_recommendation.resolution import validate_l2_parameters
from app.schemas.parameter_catalog import MethodParameterCatalog

PARAMETER_RECOMMENDATION_CONTRACT = "parameter_recommendation_v1"


def normalize_parameter_recommendation(
    response: dict[str, Any],
    request_dto: dict[str, Any],
) -> dict[str, Any]:
    """Parse the one accepted response shape without judging parameter values."""

    if not isinstance(response, dict):
        raise ValueError("parameter recommendation response must be an object")
    if request_dto.get("recommendation_contract") != PARAMETER_RECOMMENDATION_CONTRACT:
        raise ValueError("request does not use the Assembly parameter contract")

    allowed_fields = {"parameters", "summary"}
    unexpected = sorted(set(response) - allowed_fields)
    if unexpected:
        raise ValueError(
            f"parameter recommendation contains unsupported fields: {unexpected}"
        )

    parameters = response.get("parameters")
    if not isinstance(parameters, dict):
        raise ValueError("parameter recommendation requires a parameters object")
    wrapped = sorted(
        name for name, value in parameters.items() if isinstance(value, dict)
    )
    if wrapped:
        raise ValueError(
            "parameter values must be direct JSON values, not wrapper objects: "
            f"{wrapped}"
        )

    summary = response.get("summary")
    if summary is not None:
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("summary must be a non-empty string when provided")
        summary = summary.strip()

    return {
        "parameters": deepcopy(parameters),
        "summary": summary,
    }


def parameter_schema(request: Mapping[str, Any]) -> dict[str, Any]:
    """Strict tools require every property. Null denotes an omitted L2 option."""
    types = {
        "int": "integer",
        "float": "number",
        "boolean": "boolean",
        "string": "string",
        "path": "string",
        "path_list": "array",
    }
    properties = {}
    for name, spec in request["adjustable_parameters"].items():
        value: dict[str, Any] = {"type": types[spec["value_type"]]}
        if value["type"] == "array":
            value["items"] = {"type": "string"}
        for source, key in (
            ("allowed_values", "enum"),
            ("min", "minimum"),
            ("max", "maximum"),
            ("exclusive_min", "exclusiveMinimum"),
            ("exclusive_max", "exclusiveMaximum"),
        ):
            if spec.get(source) is not None:
                value[key] = spec[source]
        field: dict[str, Any] = {"anyOf": [value, {"type": "null"}]}
        if spec.get("description"):
            field["description"] = spec["description"]
        properties[name] = field
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["parameters", "summary"],
        "properties": {
            "parameters": {
                "type": "object",
                "description": "Set unused options to null. All nulls are valid.",
                "additionalProperties": False,
                "properties": properties,
                "required": list(properties),
            },
            "summary": {"type": "string"},
        },
    }


def parse_parameter_submission(
    payload: dict[str, Any], request: Mapping[str, Any], catalog: MethodParameterCatalog
) -> dict[str, Any]:
    """Convert strict nullable arguments to the existing sparse approval shape."""
    result = normalize_parameter_recommendation(payload, dict(request))
    if not result["summary"]:
        raise ValueError("submit_recommendation requires a non-empty summary")
    parameters = result["parameters"]
    sparse = {k: v for k, v in parameters.items() if v is not None}
    validate_l2_parameters(catalog, sparse)
    unavailable = sorted(parameters.keys() - request["adjustable_parameters"].keys())
    if unavailable:
        raise ValueError(f"parameters unavailable for current inputs: {unavailable}")
    # A mode-specific enum can be narrower than the full execution catalog.
    for name, value in sparse.items():
        allowed = request["adjustable_parameters"][name].get("allowed_values")
        if allowed is not None and value not in allowed:
            raise ValueError(f"{name} outside allowed_values for current inputs")
    result["parameters"] = sparse
    return result
