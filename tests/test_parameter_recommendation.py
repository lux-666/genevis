from __future__ import annotations

import pytest

from app.llm.parameters.assembly.response import (
    PARAMETER_RECOMMENDATION_CONTRACT,
    normalize_parameter_recommendation,
)


def _request(*, task: str = "recommend_initial") -> dict:
    return {
        "recommendation_contract": PARAMETER_RECOMMENDATION_CONTRACT,
        "method_id": "hifiasm",
        "task": task,
        "adjustable_parameters": {
            "purge_level": {"value_type": "int"},
        },
    }


def test_exact_parameter_mapping_is_the_only_model_contract() -> None:
    result = normalize_parameter_recommendation(
        {
            "parameters": {"purge_level": 1},
            "summary": "Use conservative purging.",
        },
        _request(),
    )

    assert result == {
        "parameters": {"purge_level": 1},
        "summary": "Use conservative purging.",
    }


def test_parser_does_not_judge_parameter_names_or_values() -> None:
    result = normalize_parameter_recommendation(
        {
            "parameters": {
                "model_invented_name": "definitely-not-a-catalog-value",
                "purge_level": 999,
            }
        },
        _request(),
    )

    assert result["parameters"] == {
        "model_invented_name": "definitely-not-a-catalog-value",
        "purge_level": 999,
    }


@pytest.mark.parametrize(
    "response",
    [
        {"parameter_patch": {"purge_level": 1}},
        {"params": {"purge_level": 1}},
        {"recommended_params": {"purge_level": 1}},
        {"purge_level": 1},
        {
            "parameters": {"purge_level": 1},
            "sample_diagnosis": {"summary": "legacy envelope"},
        },
    ],
)
def test_compatibility_response_shapes_are_rejected(response: dict) -> None:
    with pytest.raises(ValueError):
        normalize_parameter_recommendation(response, _request())


def test_rich_parameter_wrappers_are_rejected() -> None:
    with pytest.raises(ValueError, match="not wrapper objects"):
        normalize_parameter_recommendation(
            {
                "parameters": {
                    "purge_level": {
                        "value": 1,
                        "confidence": "medium",
                    }
                }
            },
            _request(),
        )


def test_retry_uses_the_same_sparse_shape_without_model_routing() -> None:
    result = normalize_parameter_recommendation(
        {"parameters": {"purge_level": 1}},
        _request(task="retry_after_execution_failure"),
    )
    assert result == {"parameters": {"purge_level": 1}, "summary": None}

    with pytest.raises(ValueError, match="unsupported fields"):
        normalize_parameter_recommendation(
            {
                "parameters": {"purge_level": 1},
                "retry_disposition": "stop",
            },
            _request(task="retry_after_execution_failure"),
        )


def test_summary_is_optional_but_never_synthesized() -> None:
    result = normalize_parameter_recommendation(
        {"parameters": {}},
        _request(),
    )

    assert result["summary"] is None


@pytest.mark.parametrize("method", ["hifiasm", "hifiasm_ont", "flye", "nextdenovo"])
def test_strict_schema_tracks_the_visible_catalog(method):
    from app.llm.parameters.assembly.request import _parameter_description
    from app.llm.parameters.assembly.response import parameter_schema
    from app.stages.assembly.parameters.catalog import load_parameter_catalog

    catalog = load_parameter_catalog("assembly.candidate." + method)
    visible = {
        k: _parameter_description(spec)
        for k, spec in catalog.parameters.items()
        if spec.layers.l2 is not None
    }
    schema = parameter_schema({"adjustable_parameters": visible})
    params = schema["properties"]["parameters"]
    choices = params["items"]["anyOf"]
    assert params.get("minItems", 0) == 0 and params["type"] == "array"
    assert schema["required"] == ["parameters", "summary", "missing_info"]
    assert schema["properties"]["missing_info"]["items"] == {"type": "string"}
    for obj in [schema, *choices]:
        assert obj["additionalProperties"] is False
        assert obj["required"] == list(obj["properties"])
    assert [obj["properties"]["name"]["enum"][0] for obj in choices] == list(visible)
    assert "threads" not in visible
    for entry in choices:
        (k,) = entry["properties"]["name"]["enum"]
        value = entry["properties"]["value"]
        assert value["description"] == visible[k]["description"]
        assert value.get("minimum") == visible[k].get("min")
        assert value.get("maximum") == visible[k].get("max")
        assert value.get("exclusiveMinimum") == visible[k].get("exclusive_min")
        assert value.get("exclusiveMaximum") == visible[k].get("exclusive_max")
        assert value.get("enum") == visible[k].get("allowed_values")


@pytest.mark.parametrize(
    "values,reason",
    [
        ({"threads": 1}, "not cataloged"),
        ({"invented": None}, "unavailable"),
        ({"hg_size": "1m"}, "not cataloged"),
        ({"minimizer_window": -999}, "below minimum"),
        ({"minimizer_window": 256}, "above maximum"),
        ({"max_overlap_drop_ratio": 1}, "must be <"),
        ({"max_overlap_drop_ratio": 0}, "must be >"),
        ({"min_overlap_drop_ratio": 0.3, "max_overlap_drop_ratio": 0.3}, "require"),
        ({"max_overlap_diff_final": 0.05, "max_overlap_diff_ec": 0.04}, "require"),
        ({"max_overlap_diff_ec": 0.01}, "below minimum"),
        ({"assembly_cleaning_rounds": 0}, "below minimum"),
        ({"correction_rounds": 0}, "below minimum"),
        ({"minimizer_window": True}, "cannot be rendered"),
        ({"purge_level": 5}, "allowed_values"),
        ({"read_length_cutoff": 1000}, "unavailable"),
    ],
)
def test_invalid_function_submissions_never_reach_approval(values, reason):
    from app.llm.parameters.assembly.response import parse_parameter_submission
    from app.stages.assembly.parameters.catalog import load_parameter_catalog

    catalog = load_parameter_catalog("assembly.candidate.hifiasm")
    with pytest.raises(ValueError, match=reason):
        parse_parameter_submission(
            {
                "parameters": [{"name": k, "value": v} for k, v in values.items()],
                "summary": "test",
            },
            _request(),
            catalog,
        )
