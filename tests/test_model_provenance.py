"""Provider identity survives binding, parse failures and response persistence."""

import pytest
from langchain_core.messages import AIMessage

from app.llm.json_response import model_response_record, validate_model_response_record
from app.llm.recommender import StructuredRecommender


class Client:
    temperature = 0.2
    max_tokens = 500
    api_key = "DO_NOT_RECORD"

    def __init__(self, model, returned=None, content='{"ok": true}'):
        self.model_name, self.returned, self.content = model, returned, content

    def bind(self, **kwargs):
        return self

    def invoke(self, messages):
        return AIMessage(
            content=self.content, response_metadata={"model_name": self.returned}
        )


@pytest.mark.parametrize("method", ["prompt_json", "json_schema"])
@pytest.mark.parametrize("content", ['{"ok": true}', "not JSON"])
def test_actual_model_and_sampling_survive_all_outcomes(method, content):
    result = StructuredRecommender(
        lambda obj: obj, schema={"type": "object"}, method=method
    ).invoke(
        [],
        model_factory=lambda: Client("configured-model", "returned-revision", content),
    )
    assert result.model_id == "returned-revision"
    call = result.model_call
    assert call.configured_model == "configured-model"
    assert call.returned_model == "returned-revision"
    assert call.output_method == method
    assert call.sampling == {"temperature": 0.2, "max_tokens": 500}
    assert "DO_NOT_RECORD" not in call.model_dump_json()
    record = model_response_record(
        schema_version=2,
        raw_response=result.raw_response,
        valid=result.valid,
        error=result.error,
        model_id=result.model_id,
        model_call=call.model_dump(mode="json"),
    )
    assert validate_model_response_record(
        record, expected_schema_version=2, label="test"
    )["model_call"] == call.model_dump(mode="json")


def test_same_class_different_model_different_identity():
    results = [
        StructuredRecommender(lambda obj: obj).invoke(
            [], model_factory=lambda name=name: Client(name)
        )
        for name in ("alpha", "beta")
    ]
    assert [item.model_id for item in results] == ["alpha", "beta"]
    assert (
        results[0].model_call.client_implementation
        == results[1].model_call.client_implementation
    )


def test_call_failure_still_records_configured_model():
    class Failing(Client):
        def invoke(self, messages):
            raise RuntimeError("connection failed")

    result = StructuredRecommender(lambda obj: obj).invoke(
        [], model_factory=lambda: Failing("alpha")
    )
    assert not result.valid
    assert result.model_call.configured_model == "alpha"
    assert result.model_call.returned_model is None


def _submit(response):
    from unittest.mock import Mock

    model = Mock()
    model.bind.return_value = model
    model.invoke.return_value = response
    result = StructuredRecommender(
        lambda obj: obj, schema={"type": "object"}, method="function_calling"
    ).invoke([], model_factory=lambda: model)
    model.invoke.assert_called_once()
    return result


def test_top_level_langchain_call_preserves_one_submission():
    args = {"parameters": {"minimizer_window": 41}, "summary": "Offline fixture"}
    message = AIMessage(
        content="",
        additional_kwargs={},
        tool_calls=[
            {
                "id": "offline-1",
                "type": "tool_call",
                "name": "submit_recommendation",
                "args": args,
            }
        ],
    )
    result = _submit(message)
    assert result.valid and result.parsed == args
    assert result.model_call.output_method == "function_calling"


@pytest.mark.parametrize(
    "mode",
    [
        "legacy",
        "both",
        "conflict",
        "id",
        "invalid",
        "duplicate",
        "none",
        "name",
        "string",
        "array",
        "malformed",
        "non_string",
    ],
)
def test_function_call_mirrors_and_failures(mode):
    import json
    from types import SimpleNamespace

    from app.llm.recommender import recommendation_arguments

    call = {"id": "c1", "name": "submit_recommendation", "args": {"v": 1, "t": False}}
    legacy = {
        "id": "c1",
        "function": {"name": call["name"], "arguments": '{"t":false, "v":1}'},
    }
    message = SimpleNamespace(
        content="",
        tool_calls=[call],
        invalid_tool_calls=[],
        additional_kwargs={
            "tool_calls": [legacy],
            "headers": {"api_key": "DO_NOT_RECORD"},
        },
    )
    if mode == "legacy":
        message.tool_calls = []
    if mode == "conflict":
        call["args"]["v"] = True
    if mode == "id":
        call["id"] = "different"
    if mode == "invalid":
        message.invalid_tool_calls = [{"args": '{"token":"DO_NOT_RECORD"}'}]
    if mode == "duplicate":
        message.tool_calls.append(call)
    if mode == "none":
        message.tool_calls = []
        message.additional_kwargs = {}
    if mode == "name":
        legacy["function"]["name"] = "wrong"
    if mode == "string":
        call["args"] = "{}"
    if mode == "array":
        legacy["function"]["arguments"] = "[]"
    if mode == "malformed":
        legacy["function"]["arguments"] = "{"
    if mode == "non_string":
        legacy["function"]["arguments"] = {}
    result = _submit(message)
    assert "DO_NOT_RECORD" not in json.dumps(result.raw_message)
    if mode in ("legacy", "both"):
        assert result.valid and result.parsed == call["args"]
        return
    assert not result.valid
    with pytest.raises(ValueError) as error:
        recommendation_arguments(result.raw_message)
    assert str(error.value) in result.error


def test_tool_credentials_are_redacted_and_never_approved_as_changed_values():
    from types import SimpleNamespace

    message = SimpleNamespace(
        tool_calls=[
            {"name": "submit_recommendation", "args": {"v": "Bearer private-key"}}
        ],
        content="sk-testsecret",
    )
    result = _submit(message)
    assert not result.valid and "redacted" in result.error
    assert "private-key" not in repr(result)
    assert "testsecret" not in repr(result)
