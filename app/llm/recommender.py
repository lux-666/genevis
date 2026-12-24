"""One-shot structured recommendations; workflow and approval stay with callers."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel

from app.llm.factory import build_chat_model
from app.llm.json_response import parse_json_object, response_text
from app.llm.provenance import (
    ModelCallProvenance,
    model_call_provenance,
    returned_model_provenance,
)

T = TypeVar("T")
OutputMethod = Literal["prompt_json", "json_schema", "function_calling"]


def redact_text(text: str) -> str:
    # Keep diagnostics and malformed argument strings replayable, but never
    # retain bearer credentials, API keys or common secret assignments.
    text = re.sub(r"(?i)\b(bearer\s+|sk-)[\w.-]+", r"\1[redacted]", text)
    return re.sub(
        r"""(?i)(["']?(?:api[_-]?key|access_token|authorization|password|secret|token)["']?\s*[:=]\s*["']?)([^\s,"'}]+)""",
        r"\1[redacted]",
        text,
    )


def _tool_message(response: Any) -> dict[str, Any]:
    """Capture both client representations before attempting to parse either."""
    extra = getattr(response, "additional_kwargs", {})
    metadata = getattr(response, "response_metadata", None)
    kept_extra: Any = (
        {
            key: extra[key]
            for key in ("tool_calls", "function_call", "refusal")
            if key in extra
        }
        if isinstance(extra, Mapping)
        else extra
    )
    fields: dict[str, Any] = {
        "content": getattr(response, "content", ""),
        "tool_calls": getattr(response, "tool_calls", []),
        "invalid_tool_calls": getattr(response, "invalid_tool_calls", []),
        "additional_kwargs": kept_extra,
    }
    if isinstance(metadata, Mapping) and isinstance(metadata.get("finish_reason"), str):
        fields["finish_reason"] = metadata["finish_reason"]

    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                k: "[redacted]"
                if re.fullmatch(
                    r"api[_-]?key|access_token|authorization|password|secret|token|headers",
                    k,
                    re.I,
                )
                else clean(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [clean(v) for v in value]
        if isinstance(value, str):
            return redact_text(value)
        return value

    return {k: clean(v) for k, v in fields.items()}


def recommendation_arguments(message: Mapping[str, Any]) -> str:
    """Read exactly one submission, including mirrored LangChain calls."""
    if message.get("invalid_tool_calls"):
        raise ValueError("invalid_tool_calls present in recommendation response")
    extra = message.get("additional_kwargs", {})
    if not isinstance(extra, Mapping):
        raise ValueError("additional_kwargs must be an object")
    raw = None
    previous_id = previous_args = None
    for source, legacy in ((message, False), (extra, True)):
        calls = source.get("tool_calls", [])
        if not isinstance(calls, list):
            raise ValueError("tool_calls must be a list")
        if not calls:
            continue
        if len(calls) != 1:
            raise ValueError(
                f"expected exactly one recommendation function call, got {len(calls)}"
            )
        call = calls[0]
        if not isinstance(call, dict):
            raise ValueError("recommendation tool call must be an object")
        expected = "function" if legacy else "tool_call"
        if call.get("type", expected) != expected:
            raise ValueError("unexpected recommendation tool call type")
        function = call.get("function") if legacy else call
        if (
            not isinstance(function, dict)
            or function.get("name") != "submit_recommendation"
        ):
            raise ValueError("unexpected recommendation function")
        if legacy:
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                raise ValueError("function arguments must be a JSON string")
            try:
                args = json.loads(arguments)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid function arguments JSON: {exc}") from exc
        else:
            args = function.get("args")
            arguments = json.dumps(args, ensure_ascii=False, allow_nan=False)
        if not isinstance(args, dict):
            raise ValueError("function arguments must be a JSON object")
        # Compare JSON types too: Python considers True == 1.
        canonical = json.dumps(args, sort_keys=True, allow_nan=False)
        if "[redacted]" in canonical:
            raise ValueError("cannot accept redacted recommendation arguments")
        if raw is not None and (
            canonical != previous_args
            or (previous_id and call.get("id") and previous_id != call["id"])
        ):
            raise ValueError("conflicting recommendation tool_calls")
        raw, previous_id, previous_args = arguments, call.get("id"), canonical
    if raw is None:
        raise ValueError("expected exactly one recommendation function call")
    return raw


@dataclass(frozen=True)
class RecommendationResult(Generic[T]):
    raw_response: str
    parsed: T | None = None
    error: str | None = None
    model_id: str | None = None
    raw_message: dict[str, Any] = field(default_factory=dict)

    model_call: ModelCallProvenance = field(default_factory=ModelCallProvenance)

    @property
    def valid(self) -> bool:
        return self.error is None and self.parsed is not None


class StructuredRecommender(Generic[T]):
    """Reusable model boundary with a task-owned schema and normalizer.

    Subclasses may provide prompts and business validation. A forced function
    call submits structured data; this class never executes a model-named tool.
    Sparse contracts can retain prompt JSON and their existing parser.
    """

    def __init__(
        self,
        parse: Callable[[dict[str, Any]], T],
        *,
        schema: type[BaseModel] | Mapping[str, Any] | None = None,
        method: OutputMethod = "prompt_json",
    ) -> None:
        if method not in {"prompt_json", "json_schema", "function_calling"}:
            raise ValueError(f"unsupported structured output method: {method}")
        if method != "prompt_json" and schema is None:
            raise ValueError("structured output requires a response schema")
        self.parse = parse
        self.schema = schema.model_json_schema() if isinstance(schema, type) else schema
        self.method = method

    def invoke(
        self,
        messages: Any,
        *,
        model_factory: Callable[[], Any] | None = None,
    ) -> RecommendationResult[T]:
        raw = ""
        raw_message: dict[str, Any] = {}
        model_id = None
        model_call = ModelCallProvenance()
        try:
            model = (model_factory or build_chat_model)()
            model_call = model_call_provenance(model, self.method)
            model_id = model_call.configured_model
            if self.method == "json_schema":
                model = model.bind(
                    response_format={
                        "type": "json_schema",
                        "json_schema": {
                            "name": "recommendation",
                            "schema": self.schema,
                            "strict": True,
                        },
                    }
                )
            elif self.method == "function_calling":
                model = model.bind(
                    tools=[
                        {
                            "type": "function",
                            "function": {
                                "name": "submit_recommendation",
                                "description": "Submit a proposal for review.",
                                "parameters": self.schema,
                                "strict": True,
                            },
                        }
                    ],
                    tool_choice={
                        "type": "function",
                        "function": {
                            "name": "submit_recommendation",
                        },
                    },
                    parallel_tool_calls=False,
                )
            response = model.invoke(messages)
            model_call = returned_model_provenance(model_call, response)
            model_id = model_call.returned_model or model_call.configured_model
            if self.method == "function_calling":
                raw_message = _tool_message(response)
                raw = recommendation_arguments(raw_message)
            else:
                if isinstance(response, BaseModel):
                    raw_message = response.model_dump(mode="json")
                raw = response_text(response)
            parsed = self.parse(parse_json_object(raw))
            return RecommendationResult(
                raw, parsed, None, model_id, raw_message, model_call
            )
        except Exception as exc:
            detail = (
                redact_text(str(exc)) if self.method == "function_calling" else str(exc)
            )
            return RecommendationResult(
                raw if isinstance(raw, str) else "",
                None,
                f"{type(exc).__name__}: {detail}",
                model_id,
                raw_message,
                model_call,
            )
