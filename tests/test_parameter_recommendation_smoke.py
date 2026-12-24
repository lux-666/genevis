from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from app.diagnostics.parameter_recommendation_smoke import (
    load_request_artifact,
    run_probe,
)
from app.llm.config import load_llm_profile
from app.stages.assembly.parameters.workflow import recommend_assembly_parameters
from tests.test_parameter_persistence_v2 import _Model, _state


def _make_request(tmp_path: Path) -> Path:
    state = _state(tmp_path)
    model = _Model(
        {
            "parameters": [{"name": "purge_level", "value": 1}],
            "summary": "Use conservative purging.",
        }
    )
    with patch(
        "app.llm.parameters.assembly.recommender.build_chat_model",
        return_value=model,
    ):
        update = recommend_assembly_parameters(state)
    assembly = update["stage_outputs"]["assembly"]
    cursor = assembly["current_parameter_recommendation"]
    manifest_ref = cursor["manifest_ref"]
    from app.schemas.artifacts import ASSEMBLY_PARAMETER_RECOMMENDATION_MANIFEST
    from app.storage.parameter_evidence import read_parameter_json
    from app.storage.paths import SessionPaths

    merged_state = {**state, "stage_outputs": update["stage_outputs"]}
    manifest = read_parameter_json(
        merged_state,
        manifest_ref,
        expected_type=ASSEMBLY_PARAMETER_RECOMMENDATION_MANIFEST,
    )
    paths = SessionPaths.from_run_dir(state["data_dir"])
    request_ref = manifest["refs"]["model_request_ref"]
    request_path = paths.resolve_ref(request_ref["path_ref"])

    return request_path


def test_live_smoke_replays_request_without_approval_or_execution(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("GENE_AGENT_LLM_API_KEY", "smoke-key")
    request_path = _make_request(tmp_path)
    request_dto = load_request_artifact(request_path)

    class LiveLikeModel(_Model):
        def invoke(self, messages):
            assert messages == [
                {
                    "role": "system",
                    "content": messages[0]["content"],
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        request_dto, ensure_ascii=False, separators=(",", ":")
                    ),
                },
            ]
            return super().invoke(messages)

    with patch(
        "app.llm.parameters.assembly.recommender.build_chat_model",
        return_value=LiveLikeModel(
            {
                "parameters": [{"name": "purge_level", "value": 1}],
                "summary": "Fixture",
            }
        ),
    ):
        result, _ = run_probe(
            model_request_ref=request_path, output_dir=tmp_path / "probe"
        )

    assert result["method_id"] == "assembly.candidate.hifiasm_ont"
    assert result["passed"] is True
    assert result["validation"]["valid"] is True


def test_live_smoke_rejects_unknown_parameter(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GENE_AGENT_LLM_API_KEY", "smoke-key")
    request_path = _make_request(tmp_path)

    with patch(
        "app.llm.parameters.assembly.recommender.build_chat_model",
        return_value=_Model(
            {
                "parameters": [{"name": "not_a_parameter", "value": 1}],
                "summary": "Fixture",
            }
        ),
    ):
        result, _ = run_probe(
            model_request_ref=request_path, output_dir=tmp_path / "probe"
        )

    assert result["passed"] is False
    assert (
        "is not cataloged as L2-adjustable"
        in (result["validation"]["violations"][0]["reason"])
    )


def test_load_llm_profile_sees_dotenv_value(tmp_path: Path, monkeypatch) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text("GENE_AGENT_LLM_MODEL=dotenv-model\n", encoding="utf-8")
    monkeypatch.delenv("GENE_AGENT_LLM_MODEL", raising=False)

    from app.entrypoints.environment import load_dotenv_without_override

    loaded = load_dotenv_without_override([dotenv])

    try:
        assert loaded == dotenv
        assert os.environ["GENE_AGENT_LLM_MODEL"] == "dotenv-model"
        assert load_llm_profile().model == "dotenv-model"
    finally:
        monkeypatch.delenv("GENE_AGENT_LLM_MODEL", raising=False)


@pytest.mark.parametrize("removed_option", ["--prepare-pair", "--paired"])
def test_cli_rejects_removed_pair_options(removed_option):
    from app.diagnostics.parameter_recommendation_smoke import main

    with pytest.raises(SystemExit) as exc_info:
        main([removed_option, "--model-request", "request.json", "--output-dir", "out"])

    assert exc_info.value.code == 2


@pytest.mark.parametrize("conflict", [False, True])
def test_offline_smoke_reparses_both_saved_fields_without_credentials(
    tmp_path, monkeypatch, conflict
):
    from types import SimpleNamespace

    from app.diagnostics.parameter_recommendation_smoke import main

    class Mirrored(_Model):
        def invoke(self, messages):
            call = super().invoke(messages).tool_calls[0]
            legacy = (
                {**call["args"], "summary": "changed"} if conflict else call["args"]
            )
            return SimpleNamespace(
                content="",
                tool_calls=[call],
                additional_kwargs={
                    "headers": {"Authorization": "Bearer private-key"},
                    "tool_calls": [
                        {
                            "id": call["id"],
                            "function": {
                                "name": call["name"],
                                "arguments": json.dumps(legacy),
                            },
                        }
                    ],
                },
            )

    state = _state(tmp_path)
    payload = {
        "parameters": [{"name": "minimizer_window", "value": 41}],
        "summary": "Fixture",
    }
    with patch(
        "app.llm.parameters.assembly.recommender.build_chat_model",
        return_value=Mirrored(payload),
    ):
        update = recommend_assembly_parameters(state)
    out = update["stage_outputs"]["assembly"]
    assert out["status"] == (
        "parameter_response_invalid" if conflict else "blocked_human"
    )
    (path,) = Path(state["data_dir"]).rglob("model_request.json")
    response = json.loads(path.with_name("model_response.json").read_text())
    assert "private-key" not in json.dumps(response)
    assert response["raw_message"]["tool_calls"]
    assert response["raw_message"]["additional_kwargs"]["tool_calls"]
    if conflict:
        assert "conflicting" in out["reason"]
        assert "conflicting" in response["error"]
        # Distinguish real re-parsing from copying a saved failure.
        response["error"] = "historical result"
        path.with_name("model_response.json").write_text(json.dumps(response))

    monkeypatch.delenv("GENE_AGENT_LLM_API_KEY", raising=False)
    with patch("app.llm.parameters.assembly.recommender.build_chat_model") as factory:
        code = main(
            ["--offline", "--model-request", str(path), "--output-dir", str(tmp_path)]
        )
        factory.assert_not_called()
    result = json.loads((tmp_path / "summary.json").read_text())
    assert code == int(conflict)
    assert result["offline"]
    if conflict:
        assert "conflicting" in result["decision"]["error"]
    else:
        assert result["decision"]["parsed"]["parameters"] == {"minimizer_window": 41}
