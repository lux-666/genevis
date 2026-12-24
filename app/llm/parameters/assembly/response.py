"""Strict Assembly parameter-recommendation response contract.

The model returns the explicit L2 parameter mapping it recommends for the
current attempt. Application code does not merge catalog defaults, previous
attempts, or policy-derived values into that mapping. Omitted L2 parameters are
not emitted by Gene Agent and remain tool defaults. Clarifications are advisory
and stay separate from the executable settings.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from app.domains.assembly.constants import HIFIASM_METHOD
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

    allowed_fields = {"parameters", "summary", "missing_info"}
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

    result: dict[str, Any] = {
        "parameters": deepcopy(parameters),
        "summary": summary,
    }
    # Preserve the exact shape of historical recommendations on replay.
    if "missing_info" in response:
        questions = response["missing_info"]
        if not isinstance(questions, list) or any(
            not isinstance(item, str) or not item.strip() for item in questions
        ):
            raise ValueError("missing_info must be a list of non-empty strings")
        result["missing_info"] = [item.strip() for item in questions]
    return result


def parameter_schema(
    request: Mapping[str, Any], catalog: MethodParameterCatalog
) -> dict[str, Any]:
    """Each list item selects one named parameter with its own value domain."""
    types = {
        "int": "integer",
        "float": "number",
        "boolean": "boolean",
        "string": "string",
        "path": "string",
        "path_list": "array",
    }
    choices: list[dict[str, Any]] = []
    for name, visible in request["adjustable_parameters"].items():
        spec = catalog.parameters[name]
        value: dict[str, Any] = {"type": types[spec.value_type]}
        if value["type"] == "array":
            value["items"] = {"type": "string"}
        for source, key in (
            ("allowed_values", "enum"),
            ("min", "minimum"),
            ("max", "maximum"),
            ("exclusive_min", "exclusiveMinimum"),
            ("exclusive_max", "exclusiveMaximum"),
        ):
            constraint = visible.get(source, getattr(spec, source))
            if constraint is not None:
                value[key] = constraint
        # A shared name enum is exact only when every value constraint agrees.
        group = next(
            (c["properties"] for c in choices if c["properties"]["value"] == value),
            None,
        )
        if group is not None:
            group["name"]["enum"].append(name)
            continue
        choices.append(
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "value"],
                "properties": {
                    "name": {"type": "string", "enum": [name]},
                    "value": value,
                },
            }
        )
    proposal = {
        "type": "object",
        "additionalProperties": False,
        "required": ["parameters", "summary", "missing_info"],
        "properties": {
            "parameters": {
                "type": "array",
                "description": "One configuration. List each selected setting once.",
                "maxItems": len(request["adjustable_parameters"]),
                "items": {"anyOf": choices},
            },
            "summary": {
                "type": "string",
                "description": (
                    "Explain the executable proposal, working assumptions, "
                    "sample evidence, expected benefit and main tradeoff."
                ),
            },
            "missing_info": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Non-blocking questions that could change the proposal. "
                    "For each, state what would change. Use [] if none."
                ),
            },
        },
    }

    if request.get("proposal_mode") == "pqf_v5_1":
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["recommended", "exploratory"],
            "properties": {"recommended": proposal, "exploratory": deepcopy(proposal)},
        }
    return proposal


def submitted_settings(items: Any) -> dict[str, Any]:
    """Read current and historical submissions before filtering omitted values."""
    if isinstance(items, dict):
        # Older clients submit a mapping with nullable entries for unused options.
        return items
    if not isinstance(items, list):
        raise ValueError("submit_recommendation requires a parameter list or object")
    selected: dict[str, Any] = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"name", "value"}:
            raise ValueError("each parameter requires exactly name and value")
        name = item["name"]
        if not isinstance(name, str) or not name:
            raise ValueError("parameter name required")
        if name in selected:
            raise ValueError(f"duplicate parameter: {name}")
        selected[name] = item["value"]
    return selected


def parse_parameter_submission(
    payload: dict[str, Any],
    request: Mapping[str, Any],
    catalog: MethodParameterCatalog,
) -> dict[str, Any]:
    """Validate the selected settings, including a proposal with no overrides."""
    if request.get("proposal_mode") != "pqf_v5_1":
        return _parse_configuration(payload, request, catalog)
    if catalog.method_id != HIFIASM_METHOD or set(payload) != {
        "recommended",
        "exploratory",
    }:
        raise ValueError("PQF V5.1 requires recommended and exploratory")
    tracks = {}
    for name in ("recommended", "exploratory"):
        raw = payload[name]
        if not isinstance(raw, dict) or set(raw) != {
            "parameters",
            "summary",
            "missing_info",
        }:
            raise ValueError(f"{name} requires parameters, summary and missing_info")
        if not isinstance(raw["parameters"], list) or any(
            not isinstance(item, dict) or item.get("value") is None
            for item in raw["parameters"]
        ):
            raise ValueError(f"{name} requires a list of non-null settings")
        try:
            tracks[name] = _parse_configuration(raw, request, catalog)
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc
    # Only the independent exploratory mapping enters the normal approval chain.
    return {
        **tracks["exploratory"],
        "selected_track": "exploratory",
        "recommended": tracks["recommended"],
    }


def _parse_configuration(
    payload: dict[str, Any],
    request: Mapping[str, Any],
    catalog: MethodParameterCatalog,
) -> dict[str, Any]:
    parameters = submitted_settings(payload.get("parameters"))
    result = normalize_parameter_recommendation(
        {**payload, "parameters": parameters}, dict(request)
    )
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
    if request.get("proposal_mode") == "pqf_v5_1":
        # Check one-sided overrides against known companion defaults. Do not
        # materialize defaults into the sparse mapping used by the executor.
        bounds = {key for r in catalog.l2_comparisons for key in (r.left, r.right)}
        visible = request["adjustable_parameters"]
        validate_l2_parameters(
            catalog,
            {
                k: sparse.get(k, visible[k].get("default"))
                for k in bounds & visible.keys()
                if k in sparse or "default" in visible[k]
            },
        )
    result["parameters"] = sparse
    return result
