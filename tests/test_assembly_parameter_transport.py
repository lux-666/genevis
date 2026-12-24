"""Inspect the provider request after LangChain and OpenAI SDK serialization."""

import json
from contextlib import contextmanager

import httpx
import pytest
from jsonschema import Draft202012Validator
from langchain_openai import ChatOpenAI

from app.domains.assembly.constants import FLYE_METHOD, NEXTDENOVO_METHOD
from app.llm.config import load_llm_profile
from app.llm.factory import build_chat_model
from app.llm.parameters.assembly import recommender
from tests.test_assembly_parameter_request import _initial_request


@contextmanager
def _offline_model(monkeypatch, args):
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        call = {
            "id": "call_1",
            "type": "function",
            "function": {
                "name": "submit_recommendation",
                "arguments": json.dumps(args),
            },
        }
        return httpx.Response(
            200,
            json={
                "id": "offline",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4o",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [call],
                        },
                    }
                ],
            },
        )

    profile = load_llm_profile(
        {
            "GENE_AGENT_LLM_MODEL": "gpt-4o",
            "GENE_AGENT_LLM_API_KEY": "offline",
            "GENE_AGENT_LLM_BASE_URL": "https://offline.invalid/v1",
        }
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        model = build_chat_model(
            profile,
            chat_model_cls=lambda **kwargs: ChatOpenAI(**kwargs, http_client=http),
        )
        with monkeypatch.context() as scoped:
            scoped.setattr(recommender, "build_chat_model", lambda: model)
            yield sent


def _submit_offline(monkeypatch, dto, args):
    with _offline_model(monkeypatch, args) as sent:
        result = recommender.recommend_assembly_parameters(dto)

    (body,) = sent
    (tool,) = body["tools"]
    function = tool["function"]
    assert function["strict"] is True
    assert function["name"] == "submit_recommendation"
    assert body["parallel_tool_calls"] is False
    schema = function["parameters"]
    prompt = json.loads(body["messages"][1]["content"])["adjustable_parameters"]
    if dto.get("proposal_mode"):
        assert schema["required"] == ["recommended", "exploratory"]
        assert (
            schema["properties"]["recommended"] == schema["properties"]["exploratory"]
        )
        Draft202012Validator.check_schema(schema)
        schema = schema["properties"]["exploratory"]
    choices = schema["properties"]["parameters"]["items"]["anyOf"]
    fields = {
        name: c["properties"]["value"]
        for c in choices
        for name in c["properties"]["name"]["enum"]
    }
    assert prompt.keys() == fields.keys() == dto["adjustable_parameters"].keys()
    assert all(
        "description" not in field
        and prompt[k]["description"]
        and "value_type" not in prompt[k]
        for k, field in fields.items()
    )
    Draft202012Validator.check_schema(schema)
    return result, Draft202012Validator(schema)


def _args(values):
    return {
        "parameters": [{"name": k, "value": v} for k, v in values.items()],
        "summary": "Offline test.",
        "missing_info": [],
    }


@pytest.mark.parametrize("window", [41, -999])
def test_serialized_hifi_tool_contract(monkeypatch, window):
    _, dto = _initial_request()
    args = _args({"minimizer_window": window})
    result, validator = _submit_offline(
        monkeypatch, dto, {"recommended": _args({}), "exploratory": args}
    )
    assert validator.is_valid(args) == result.valid == (window == 41), result.error
    if not result.valid:
        assert "below minimum" in result.error
        return
    assert result.parsed["parameters"] == {"minimizer_window": 41}
    for override in (
        {},
        {"minimizer_window": 1},
        {"minimizer_window": 255},
        {"fast_mode": False, "purge_level": 0, "max_overlap_drop_ratio": 0.99},
    ):
        validator.validate(_args(override))
    for override in (
        {"minimizer_window": None},
        {"minimizer_window": 256},
        {"minimizer_window": True},
        {"max_overlap_drop_ratio": 0},
        {"max_overlap_drop_ratio": 1},
        {"purge_level": 9},
        {"unskew": True},
        {"threads": 4},
    ):
        assert not validator.is_valid(_args(override))


@pytest.mark.parametrize(
    "items, expected",
    [
        ([], {}),
        ({}, {}),
        ([{"name": "purge_level", "value": None}], {}),
        ({"purge_level": None, "fast_mode": False}, {"fast_mode": False}),
        ([{"name": "fast_mode", "value": False}], {"fast_mode": False}),
    ],
)
def test_legacy_recommendation_does_not_require_overrides(monkeypatch, items, expected):
    _, dto = _initial_request()
    dto.pop("proposal_mode")
    question = "确认资源上限，预算变化时重新评估配置。"
    args = {
        "parameters": items,
        "summary": "当前方案可执行。",
        "missing_info": [question],
    }
    result, validator = _submit_offline(monkeypatch, dto, args)
    assert result.valid, result.error
    assert result.parsed == {**args, "parameters": expected}
    validator.validate({**_args(expected), "missing_info": [question]})


@pytest.mark.parametrize(
    "items",
    [
        None,
        [{"name": "purge_level", "value": None}, {"name": "purge_level", "value": 2}],
        [{"name": "purge_level", "value": 1}] * 2,
        [{"name": "purge_level", "value": 1, "other": True}],
    ],
)
def test_ambiguous_submissions_are_invalid(monkeypatch, items):
    _, dto = _initial_request()
    result, _ = _submit_offline(
        monkeypatch,
        dto,
        {"recommended": _args({}), "exploratory": {**_args({}), "parameters": items}},
    )
    assert not result.valid and result.parsed is None


@pytest.mark.parametrize("questions", [None, "question", [12], ["   "]])
def test_missing_info_must_contain_only_questions(monkeypatch, questions):
    _, dto = _initial_request()
    result, _ = _submit_offline(
        monkeypatch,
        dto,
        {
            "recommended": _args({}),
            "exploratory": {**_args({}), "missing_info": questions},
        },
    )
    assert not result.valid and "missing_info" in result.error


@pytest.mark.parametrize(
    "method, overrides, valid",
    [
        (FLYE_METHOD, {}, True),
        (FLYE_METHOD, {"asm_coverage": 40, "min_overlap": 1000}, True),
        (FLYE_METHOD, {"min_overlap": 10000}, True),
        (FLYE_METHOD, {"min_overlap": 999}, False),
        (FLYE_METHOD, {"min_overlap": 10001}, False),
        (FLYE_METHOD, {"asm_coverage": 201}, False),
        (NEXTDENOVO_METHOD, {}, True),
        (NEXTDENOVO_METHOD, {"read_cutoff": 1000}, True),
        (NEXTDENOVO_METHOD, {"read_cutoff": 0}, False),
        (NEXTDENOVO_METHOD, {"seed_cutoff": 1000}, False),
    ],
)
def test_other_assembly_tools_use_their_own_limits(
    monkeypatch, method, overrides, valid
):
    _, dto = _initial_request(method)
    visible = dto["adjustable_parameters"]
    if method == FLYE_METHOD:
        assert set(visible) == {"asm_coverage", "min_overlap"}
        assert "N90" in visible["min_overlap"]["notes"]
        assert "disjointig" in visible["asm_coverage"]["description"]
    else:
        assert set(visible) == {"read_cutoff"}
        assert dto["defaults_build"] == "2.5.2"
        assert visible["read_cutoff"]["default"] == 1000
        assert "seed_cutoff" in visible["read_cutoff"]["notes"]
    args = _args(overrides)
    result, validator = _submit_offline(monkeypatch, dto, args)
    assert result.valid == validator.is_valid(args) == valid, result.error
    if valid:
        assert result.parsed["parameters"] == overrides


@pytest.mark.parametrize("omitted", ["recommended", "exploratory"])
def test_dual_request_never_accepts_a_single_track(monkeypatch, omitted):
    _, dto = _initial_request()
    args = {"recommended": _args({"purge_level": 1}), "exploratory": _args({})}
    del args[omitted]
    result, _ = _submit_offline(monkeypatch, dto, args)
    assert not result.valid and result.parsed is None


def test_dual_replay_rejects_legacy_text_envelope():
    from app.llm.json_response import model_response_record

    _, dto = _initial_request()
    record = model_response_record(
        schema_version=2,
        raw_response='{"parameters":{"purge_level":1}}',
        valid=True,
        error=None,
        model_id="offline",
    )
    with pytest.raises(ValueError, match="dual-track"):
        recommender.restore_assembly_parameter_decision(record, dto)
