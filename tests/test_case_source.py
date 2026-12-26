from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.entrypoints.case_source import resolve_cases
from app.schemas.run_config import RunConfig


@pytest.mark.parametrize(
    "route,parameters,expected",
    [
        ("deterministic_baseline", "deterministic_baseline", "disabled"),
        ("deterministic_baseline", "advisor", "host"),
        ("advisor", "deterministic_baseline", "host"),
    ],
)
def test_only_active_advisors_inherit_host_cases(tmp_path, route, parameters, expected):
    draft = RunConfig.model_validate(
        {
            "requested_stages": [{"stage": "assembly", "allow_local_execution": True}],
            "assembly": {
                "method_route_advisor": route,
                "parameter_advisor": parameters,
            },
        }
    )
    with patch(
        "app.knowledge.assembly_cases.load_case_papers",
        return_value=[
            SimpleNamespace(cases=[SimpleNamespace(parameter_eligible=True)])
        ],
    ) as load:
        effective, info = resolve_cases(
            draft, {"GENE_AGENT_CASE_DIRECTORY": str(tmp_path)}
        )
    assert info["case_source"] == expected
    assert effective.assembly.case_source == info["case_directory"]
    if expected == "disabled":
        assert effective is draft and info["case_directory"] is None
        load.assert_not_called()
    else:
        load.assert_called_once_with(str(tmp_path))


def test_cases_resolve_without_mutating_drafts(tmp_path, monkeypatch):
    monkeypatch.setenv("GENE_AGENT_CASE_DIRECTORY", str(tmp_path))
    steps = [{"stage": "assembly", "allow_local_execution": True}]
    draft = RunConfig.model_validate({"requested_stages": steps})
    with pytest.raises(ValueError, match="No Assembly cases"):
        resolve_cases(draft)
    with patch(
        "app.knowledge.assembly_cases.load_case_papers",
        return_value=[
            SimpleNamespace(cases=[SimpleNamespace(parameter_eligible=True)])
        ],
    ):
        effective, info = resolve_cases(draft)
        assert info["case_source"] == "host" and info["parameter_eligible_count"] == 1
        assert (
            effective.assembly.case_source == str(tmp_path) and draft.assembly is None
        )
        override = RunConfig.model_validate(
            {"requested_stages": steps, "assembly": {"case_source": "/override"}}
        )
        assert resolve_cases(override)[1]["case_source"] == "run_config"
    disabled = RunConfig.model_validate(
        {"requested_stages": steps, "assembly": {"disable_cases": True}}
    )
    assert (
        resolve_cases(RunConfig.model_validate_json(disabled.model_dump_json()))[1][
            "case_source"
        ]
        == "disabled"
    )
    with pytest.raises(ValueError, match="conflicts"):
        RunConfig.model_validate(
            {
                "requested_stages": steps,
                "assembly": {"disable_cases": True, "case_source": "/override"},
            }
        )
    assert resolve_cases(RunConfig(requested_stages=[]))[1]["case_source"] == "unset"
