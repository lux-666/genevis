"""Inspect the provider request after LangChain and OpenAI SDK serialization."""

import json

import httpx
import pytest
from jsonschema import Draft202012Validator
from langchain_openai import ChatOpenAI

from app.domains.assembly.constants import FLYE_METHOD, NEXTDENOVO_METHOD
from app.llm.config import load_llm_profile
from app.llm.factory import build_chat_model
from app.llm.parameters.assembly import recommender
from tests.test_assembly_parameter_request import _initial_request


def _submit_offline(monkeypatch, dto, args):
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
        monkeypatch.setattr(recommender, "build_chat_model", lambda: model)
        result = recommender.recommend_assembly_parameters(dto)

    (body,) = sent
    (tool,) = body["tools"]
    function = tool["function"]
    assert function["strict"] is True
    assert function["name"] == "submit_recommendation"
    assert body["parallel_tool_calls"] is False
    schema = function["parameters"]
    prompt = json.loads(body["messages"][1]["content"])["adjustable_parameters"]
    fields = schema["properties"]["parameters"]["properties"]
    assert prompt.keys() == fields.keys() == dto["adjustable_parameters"].keys()
    assert all(
        field["description"] == prompt[k]["description"] for k, field in fields.items()
    )
    Draft202012Validator.check_schema(schema)
    return result, Draft202012Validator(schema)


@pytest.mark.parametrize("window", [None, -999])
def test_serialized_hifi_tool_contract(monkeypatch, window):
    _, dto = _initial_request()
    args = {
        "parameters": dict.fromkeys(dto["adjustable_parameters"]),
        "summary": "Keep defaults.",
    }
    args["parameters"]["minimizer_window"] = window
    result, validator = _submit_offline(monkeypatch, dto, args)
    assert validator.is_valid(args) == result.valid == (window is None), result.error
    if window is not None:
        assert "below minimum" in result.error
        return
    assert result.parsed["parameters"] == {}
    for override in (
        {"minimizer_window": 1},
        {"minimizer_window": 255},
        {"fast_mode": False, "purge_level": 0, "max_overlap_drop_ratio": 0.99},
    ):
        validator.validate({**args, "parameters": args["parameters"] | override})
    for override in (
        {"minimizer_window": 256},
        {"minimizer_window": True},
        {"max_overlap_drop_ratio": 0},
        {"max_overlap_drop_ratio": 1},
        {"purge_level": 9},
        {"unskew": True},
        {"threads": 4},
    ):
        assert not validator.is_valid(
            {**args, "parameters": args["parameters"] | override}
        )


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
        assert visible["read_cutoff"]["defaults_by_build"] == {"2.5.2": 1000}
        assert "seed_cutoff" in visible["read_cutoff"]["notes"]
    args = {
        "parameters": dict.fromkeys(visible) | overrides,
        "summary": "Offline test.",
    }
    result, validator = _submit_offline(monkeypatch, dto, args)
    assert result.valid == validator.is_valid(args) == valid, result.error
    if valid:
        assert result.parsed["parameters"] == overrides
