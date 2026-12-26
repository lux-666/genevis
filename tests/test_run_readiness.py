"""Confirmed-run readiness checks before the create-only freeze boundary."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.execution.env_dispatch import resolve_method_env
from app.execution.run_readiness import (
    RunReadinessError,
    assembly_candidate_method_scope,
    effective_method_closure,
    preflight_run_readiness,
    probe_llm_endpoint,
    required_llm_output_methods,
    run_requires_llm,
)
from app.schemas.run_config import RunConfig
from tests.busco_fixture import ensure_busco_lineage, ensure_test_host_envs
from tests.conda_fixture import write_fake_conda


@pytest.mark.parametrize(
    ("missing_module", "review", "should_start"),
    [
        ("nbformat", True, False),
        ("nbformat", False, True),
        ("matplotlib.backends.backend_agg", True, False),
        ("app.stages.read_qc.builder", False, False),
        ("app.stages.finishing.workflow", False, False),
        ("langgraph.checkpoint.sqlite", False, False),
    ],
)
def test_cli_checks_runtime_imports_before_freeze(
    tmp_path: Path, missing_module: str, review: bool, should_start: bool
) -> None:
    envs = ensure_test_host_envs(tmp_path)
    (tmp_path / "assembly.fa").write_text(">contig\nACGT\n", encoding="utf-8")
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        "session_id: early-failure\n"
        "user_metadata: {target_species: Fixture species}\n"
        "assets: [{asset_type: assembly_fasta_registered, paths: [assembly.fa]}]\n",
        encoding="utf-8",
    )
    config = tmp_path / "run.json"
    config.write_text(
        json.dumps(
            {
                "requested_stages": [
                    {"stage": "assembly_review", "allow_local_execution": False}
                ]
                if review
                else [],
                "review_policy": {"max_blocked_seconds": 0},
            }
        ),
        encoding="utf-8",
    )
    data_dir = tmp_path / "data"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules[sys.argv.pop(1)] = None; "
            "from app.entrypoints.run import main; sys.exit(main())",
            missing_module,
            "run",
            "--manifest",
            str(manifest),
            "--run-config",
            str(config),
            "--data-dir",
            str(data_dir),
        ],
        env={**os.environ, "GENE_AGENT_ENVS_CONFIG": str(envs)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if should_start:
        assert result.returncode == 0, result.stderr
        assert (data_dir / "runs/early-failure/control/frozen_inputs.json").is_file()
        return
    assert result.returncode == 1
    assert "run preflight failed" in result.stderr
    assert missing_module in result.stderr
    assert not data_dir.exists()


def test_pyspoa_required_when_local_t2t_is_requested(tmp_path, monkeypatch) -> None:
    envs = ensure_test_host_envs(tmp_path)
    monkeypatch.setitem(sys.modules, "spoa", None)
    config = RunConfig.model_validate(
        {"requested_stages": [{"stage": "t2t", "allow_local_execution": False}]}
    )
    assert (
        preflight_run_readiness(
            config, effective_methods={}, config_path=envs, llm_probe=lambda: None
        )
        == []
    )
    local = RunConfig.model_validate(
        {"requested_stages": [{"stage": "t2t", "allow_local_execution": True}]}
    )
    with pytest.raises(RunReadinessError, match="spoa"):
        preflight_run_readiness(local, effective_methods={}, config_path=envs)


def test_assembly_guidance_is_checked_only_for_assembly(tmp_path: Path) -> None:
    envs = ensure_test_host_envs(tmp_path)
    assembly = RunConfig.model_validate(
        {"requested_stages": [{"stage": "assembly", "allow_local_execution": True}]}
    )
    inventory = RunConfig.model_validate({"requested_stages": []})
    with patch(
        "app.domains.assembly.method_guidance.load_method_guidance",
        side_effect=FileNotFoundError("guidance.yaml"),
    ) as load_guidance:
        assert (
            preflight_run_readiness(inventory, effective_methods={}, config_path=envs)
            == []
        )
        load_guidance.assert_not_called()
        with pytest.raises(RunReadinessError, match="guidance.yaml"):
            preflight_run_readiness(assembly, effective_methods={}, config_path=envs)
        load_guidance.assert_called_once_with()


def test_llm_probe_requires_the_structured_response_contract() -> None:
    model = SimpleNamespace(
        invoke=lambda _messages: SimpleNamespace(content='{"ready":true}')
    )
    with patch("app.llm.factory.build_chat_model", return_value=model):
        probe_llm_endpoint()


def test_llm_probe_rejects_non_json_connectivity_text() -> None:
    model = SimpleNamespace(invoke=lambda _messages: SimpleNamespace(content="READY"))
    with patch("app.llm.factory.build_chat_model", return_value=model):
        with pytest.raises(ValueError):
            probe_llm_endpoint()


@pytest.mark.parametrize("method", ["json_schema", "function_calling"])
def test_llm_probe_uses_selected_protocol(method) -> None:
    bindings = []
    sent_messages = []
    response = SimpleNamespace(content='{"ready":true}')
    if method == "function_calling":
        response.additional_kwargs = {
            "tool_calls": [
                {
                    "function": {
                        "name": "submit_recommendation",
                        "arguments": '{"ready":true}',
                    }
                }
            ]
        }

    def invoke(messages):
        sent_messages.append(messages)
        return response

    model = SimpleNamespace(invoke=invoke)
    model.bind = lambda **kwargs: bindings.append(kwargs) or model
    with patch("app.llm.factory.build_chat_model", return_value=model):
        probe_llm_endpoint(method)
    assert len(bindings) == 1
    assert ("tools" if method == "function_calling" else "response_format") in bindings[
        0
    ]
    prompt_text = " ".join(text for _role, text in sent_messages[0])
    if method == "function_calling":
        assert "submit_recommendation" in prompt_text
        assert "Reply exactly" not in prompt_text
    else:
        assert "Reply exactly" in prompt_text


def test_function_calling_probe_failure_reports_redacted_diagnostics() -> None:
    response = SimpleNamespace(
        content='{"ready":true} Bearer secret-token-123 sk-supersecret',
        tool_calls=[],
        invalid_tool_calls=[],
        additional_kwargs={
            "function_call": {"name": "submit_recommendation", "arguments": "{}"},
            "refusal": "api_key=DO_NOT_LEAK",
        },
        response_metadata={"model_name": "astra-model", "finish_reason": "stop"},
    )
    model = SimpleNamespace(invoke=lambda _messages: response)
    model.bind = lambda **_kwargs: model
    with patch("app.llm.factory.build_chat_model", return_value=model):
        with pytest.raises(ValueError) as exc_info:
            probe_llm_endpoint("function_calling")
    message = str(exc_info.value)
    assert "expected exactly one recommendation function call" in message
    assert "model=astra-model" in message
    assert "finish_reason=stop" in message
    assert "tool_calls=0" in message
    assert "legacy_function_call=present" in message
    assert "content=" in message
    assert "secret-token-123" not in message
    assert "supersecret" not in message
    assert "DO_NOT_LEAK" not in message
    assert "[redacted]" in message


@pytest.mark.parametrize("method", ["json_schema", "function_calling"])
def test_llm_probe_rejects_protocol_unsupported_by_endpoint(method) -> None:
    def reject(**_kwargs):
        raise ValueError("unsupported protocol")

    model = SimpleNamespace(bind=reject)
    with patch("app.llm.factory.build_chat_model", return_value=model):
        with pytest.raises(ValueError, match="unsupported protocol"):
            probe_llm_endpoint(method)


@pytest.mark.parametrize(
    "route,parameters,expected",
    [
        ("advisor", "advisor", ("prompt_json", "function_calling")),
        ("advisor", "deterministic_baseline", ("prompt_json",)),
        ("deterministic_baseline", "advisor", ("function_calling",)),
        ("deterministic_baseline", "deterministic_baseline", ()),
    ],
)
def test_assembly_preflight_probes_only_enabled_advisors(route, parameters, expected):
    config = RunConfig.model_validate(
        {
            "requested_stages": [{"stage": "assembly", "allow_local_execution": True}],
            "assembly": {
                "method_route_advisor": route,
                "parameter_advisor": parameters,
            },
        }
    )
    assert required_llm_output_methods(config) == expected


def test_llm_protocol_scope_preserves_distinct_advisor_contracts() -> None:
    config = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": "assembly", "allow_local_execution": True},
                {"stage": "assembly_dedup", "allow_local_execution": True},
                {"stage": "gapcloser", "allow_local_execution": True},
                {"stage": "base_polish", "allow_local_execution": True},
            ],
            "assembly_dedup": {
                "automatic_purge_approved": True,
                "recommendation_mode": "advisor",
                "recommendation_output_method": "function_calling",
            },
            "gapcloser": {"recommendation_output_method": "json_schema"},
            "base_polish": {"recommendation_mode": "deterministic_baseline"},
        }
    )
    assert required_llm_output_methods(config) == (
        "prompt_json",
        "function_calling",
        "json_schema",
    )


def test_t2t_readiness_only_requires_motif_protocol_when_motif_is_missing() -> None:
    base = {"requested_stages": [{"stage": "t2t", "allow_local_execution": True}]}
    missing = RunConfig.model_validate({**base, "t2t": {"mode": "auto_patch"}})
    supplied = RunConfig.model_validate(
        {
            **base,
            "shared_parameters": {
                "species_facts": {
                    "scientific_name": "Homo sapiens",
                    "telomere_motif": "TTAGGG",
                }
            },
            "t2t": {"mode": "auto_patch"},
        }
    )
    with pytest.raises(ValueError, match="deterministic_baseline requires"):
        RunConfig.model_validate(
            {**base, "t2t": {"recommendation_mode": "deterministic_baseline"}}
        )
    assert required_llm_output_methods(missing) == ("json_schema", "prompt_json")
    assert required_llm_output_methods(supplied) == ("json_schema",)
    baseline = RunConfig.model_validate(
        {
            **base,
            "shared_parameters": {"species_facts": {"telomere_motif": "TTAGGG"}},
            "t2t": {"recommendation_mode": "deterministic_baseline"},
        }
    )
    assert required_llm_output_methods(baseline) == ()


def test_preflight_checks_all_selected_protocols_and_stops_on_failure(tmp_path) -> None:
    config = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": "assembly", "allow_local_execution": True},
                {"stage": "gapcloser", "allow_local_execution": True},
            ],
            "gapcloser": {"recommendation_output_method": "function_calling"},
        }
    )
    with patch(
        "app.execution.run_readiness.probe_llm_endpoint",
        side_effect=[None, ValueError("unsupported function protocol")],
    ) as probe:
        with pytest.raises(RunReadinessError, match="unsupported function protocol"):
            preflight_run_readiness(
                config,
                effective_methods={},
                config_path=_env_config(tmp_path / "envs.yaml"),
            )
    assert [call.args for call in probe.call_args_list] == [
        ("prompt_json",),
        ("function_calling",),
    ]


def _write_ncbi_reference(root: Path) -> Path:
    reference = root / "ncbi_metazoa"
    reference.mkdir(parents=True, exist_ok=True)
    files = {
        "Metazoa.ncbi.json": "{}\n",
        "Metazoa.ncbi.tsv": "accession\n",
        "Metazoa.ncbi.lineage": "Organism Taxonomic ID\n",
        "Metazoa.ncbi.lineage2": "Organism Taxonomic ID\n",
    }
    for name, content in files.items():
        (reference / name).write_text(content, encoding="utf-8")
    return reference


def _assembly_config(
    *,
    review_local: bool = True,
) -> RunConfig:
    return RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": "assembly", "allow_local_execution": True},
                {"stage": "assembly_dedup", "allow_local_execution": True},
                {
                    "stage": "assembly_review",
                    "allow_local_execution": review_local,
                },
            ],
            "assembly_review": {
                "busco": {
                    "threads": 4,
                }
            },
        }
    )


def _env_config(path: Path, *, lineage_version: str = "odb10") -> Path:
    busco_root = path.parent / "busco"
    lineage_names = (
        "embryophyta_odb10",
        "embryophyta_odb12",
        "embryophyta_odb12.2",
    )
    for lineage_name in lineage_names:
        ensure_busco_lineage(busco_root, lineage_name=lineage_name)
    reference = _write_ncbi_reference(path.parent)
    lineage_yaml = "".join(
        f"      {name}:\n"
        f"        path: {busco_root / name}\n"
        f"        version: {name.removeprefix('embryophyta_')}\n"
        "        source: test_fixture\n"
        for name in lineage_names
    )
    path.write_text(
        "default:\n"
        "  conda_bin: /usr/bin/true\n"
        "  fallback_env: test-env\n"
        "stages: {}\n"
        "packages: {}\n"
        "databases:\n"
        "  busco:\n"
        f"    default_lineage: embryophyta_{lineage_version}\n"
        "    lineages:\n" + lineage_yaml + "  ncbi:\n"
        f"    reference_dir: {reference}\n"
        "methods:\n"
        "  assembly.candidate.flye:\n"
        "    conda_env: test-env\n"
        "    required_tools: [flye]\n"
        "  assembly.candidate.hifiasm:\n"
        "    conda_env: test-env\n"
        "    required_tools: [hifiasm]\n"
        "  assembly_dedup.purge_dups:\n"
        "    conda_env: test-env\n"
        "    required_tools: [purge_dups]\n"
        "  assembly_review.eval.quast:\n"
        "    conda_env: test-env\n"
        "    required_tools: [quast.py]\n"
        "  assembly_review.eval.busco:\n"
        "    conda_env: test-env\n"
        "    required_tools: [busco]\n",
        encoding="utf-8",
    )
    return path


def _append_database_registry(path: Path) -> None:
    """Add the same valid host database registry to a hand-written env fixture."""
    busco_root = path.parent / "busco"
    ensure_busco_lineage(busco_root)
    path.write_text(
        path.read_text(encoding="utf-8") + "databases:\n"
        "  busco:\n"
        "    default_lineage: embryophyta_odb10\n"
        "    lineages:\n"
        "      embryophyta_odb10:\n"
        f"        path: {busco_root / 'embryophyta_odb10'}\n"
        "        version: odb10\n"
        "        source: test_fixture\n"
        "  ncbi:\n"
        f"    reference_dir: {_write_ncbi_reference(path.parent)}\n",
        encoding="utf-8",
    )


def _assembly_selected_closure(run_config: RunConfig) -> dict[str, tuple[str, ...]]:
    """Inject a stage-local Assembly choice without putting it in RunConfig."""
    closure = effective_method_closure(run_config)
    closure["assembly"] = ("assembly.candidate.flye",)
    return closure


def test_local_method_closure_uses_only_selected_assembler() -> None:
    methods = [
        method
        for methods in _assembly_selected_closure(_assembly_config()).values()
        for method in methods
    ]

    assert "assembly.candidate.flye" in methods
    assert "assembly.candidate.hifiasm" not in methods
    assert "assembly.candidate.nextdenovo" not in methods
    assert "assembly_dedup.purge_dups" in methods
    assert "assembly_review.eval.quast" in methods
    assert "assembly_review.eval.busco" in methods


def test_deferred_assembly_closure_waits_for_stage_recommendation() -> None:
    run_config = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": "assembly", "allow_local_execution": True},
                {"stage": "assembly_dedup", "allow_local_execution": True},
            ]
        }
    )

    closure = effective_method_closure(run_config)

    assert "assembly" not in closure
    assert closure["assembly_dedup"] == ("assembly_dedup.purge_dups",)
    assert set(assembly_candidate_method_scope()) == {
        "assembly.candidate.flye",
        "assembly.candidate.nextdenovo",
        "assembly.candidate.hifiasm",
        "assembly.candidate.hifiasm_ont",
    }


@pytest.mark.parametrize(
    "families", [[], ["short_reads"], ["hic_reads"], ["short_reads", "hic_reads"]]
)
@pytest.mark.parametrize("filter_approved", [False, True])
def test_qc_dependency_closure_includes_configured_methods_once(
    families, filter_approved
):
    config = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": "read_qc", "allow_local_execution": local}
                for local in (False, True, True)
            ],
            "read_qc": {
                **{family: {} for family in families},
                "length_filter": {
                    "approved": filter_approved,
                    "thresholds": {"min_len": 1000} if filter_approved else {},
                },
            },
        }
    )
    closure = effective_method_closure(
        config, selected_methods={"read_qc": ["read_qc.long_read_stats.seqkit_stats"]}
    )
    assert closure == {
        "read_qc": (
            "read_qc.long_read_stats.seqkit_stats",
            *(("read_qc.length_filter.seqkit_seq",) if filter_approved else ()),
            *(f"read_qc.{family}.fastp" for family in families),
        )
    }


def test_full_deterministic_assembly_does_not_require_llm() -> None:
    run_config = RunConfig.model_validate(
        {
            "requested_stages": [{"stage": "assembly", "allow_local_execution": True}],
            "assembly": {
                "method_route_advisor": "deterministic_baseline",
                "parameter_advisor": "deterministic_baseline",
            },
        }
    )

    assert not run_requires_llm(run_config)


def test_partial_deterministic_assembly_still_requires_llm() -> None:
    run_config = RunConfig.model_validate(
        {
            "requested_stages": [{"stage": "assembly", "allow_local_execution": True}],
            "assembly": {
                "method_route_advisor": "advisor",
                "parameter_advisor": "deterministic_baseline",
            },
        }
    )

    assert run_requires_llm(run_config)


def test_full_deterministic_assembly_and_autohic_do_not_require_llm() -> None:
    run_config = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": "assembly", "allow_local_execution": True},
                {"stage": "hic_scaffolding", "allow_local_execution": True},
            ],
            "assembly": {
                "assembly_route": "hifi",
                "method_route_advisor": "deterministic_baseline",
                "parameter_advisor": "deterministic_baseline",
            },
            "hic_scaffolding": {
                "parameter_advisor": "deterministic_baseline",
                "autohic_parameters": {"restriction_enzyme": "MboI"},
            },
        }
    )

    assert not run_requires_llm(run_config)


def test_autohic_advisor_still_requires_llm() -> None:
    run_config = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": "hic_scaffolding", "allow_local_execution": True}
            ],
            "hic_scaffolding": {
                "parameter_advisor": "advisor",
                "autohic_parameters": {"restriction_enzyme": "MboI"},
            },
        }
    )

    assert run_requires_llm(run_config)


def test_deferred_assembly_does_not_preflight_all_candidates(tmp_path: Path) -> None:
    run_config = RunConfig.model_validate(
        {"requested_stages": [{"stage": "assembly", "allow_local_execution": True}]}
    )
    probed_commands: list[list[str]] = []

    preflight_run_readiness(
        run_config,
        effective_methods=effective_method_closure(run_config),
        config_path=_env_config(tmp_path / "envs.yaml"),
        runner=lambda command, **_kwargs: (
            probed_commands.append(command)
            or subprocess.CompletedProcess(command, 0, "", "")
        ),
        llm_probe=lambda: None,
    )

    assert probed_commands == []


def test_preflight_probes_selected_methods_then_mandatory_llm(tmp_path: Path) -> None:
    probed_commands: list[list[str]] = []
    llm_calls: list[str] = []
    messages: list[str] = []

    def runner(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        probed_commands.append(command)
        assert _kwargs["timeout"] == 120
        stdout = "BUSCO 6.1.0\n" if command[-2:] == ["busco", "--version"] else ""
        return subprocess.CompletedProcess(command, 0, stdout, "")

    run_config = _assembly_config()
    closure = _assembly_selected_closure(run_config)
    methods = preflight_run_readiness(
        run_config,
        effective_methods=closure,
        config_path=_env_config(tmp_path / "envs.yaml"),
        runner=runner,
        llm_probe=lambda: llm_calls.append("called"),
        progress=messages.append,
    )

    assert len(messages) == len(methods) + 1
    assert "model endpoint" in messages[-1]
    assert "assembly.candidate.flye" in methods
    assert all("hifiasm" not in command for command in probed_commands)
    assert any(command[-2:] == ["busco", "--version"] for command in probed_commands)
    assert llm_calls == ["called"]


def test_trio_hifiasm_preflight_requires_yak_only_when_trio_enabled(
    tmp_path: Path,
) -> None:
    probed_commands: list[list[str]] = []

    def runner(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        probed_commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    trio_config = RunConfig.model_validate(
        {
            "requested_stages": [{"stage": "assembly", "allow_local_execution": True}],
            "assembly": {
                "hifiasm_inputs": {
                    "trio_maternal_reads_ref": ["/tmp/maternal.fasta"],
                    "trio_paternal_reads_ref": ["/tmp/paternal.fasta"],
                }
            },
        }
    )
    preflight_run_readiness(
        trio_config,
        effective_methods={"assembly": ("assembly.candidate.hifiasm",)},
        config_path=_env_config(tmp_path / "trio-envs.yaml"),
        runner=runner,
        llm_probe=lambda: None,
    )
    hifiasm_commands = [
        command for command in probed_commands if command[-1] == "hifiasm"
    ]
    assert hifiasm_commands
    assert any(command[-1] == "yak" for command in probed_commands)

    probed_commands.clear()
    non_trio_config = RunConfig.model_validate(
        {"requested_stages": [{"stage": "assembly", "allow_local_execution": True}]}
    )
    preflight_run_readiness(
        non_trio_config,
        effective_methods={"assembly": ("assembly.candidate.hifiasm",)},
        config_path=_env_config(tmp_path / "non-trio-envs.yaml"),
        runner=runner,
        llm_probe=lambda: None,
    )
    hifiasm_commands = [
        command for command in probed_commands if command[-1] == "hifiasm"
    ]
    assert hifiasm_commands
    assert all("yak" not in command for command in hifiasm_commands)


@pytest.mark.parametrize("route", [None, "ont_racon"])
def test_gapcloser_preflight_requires_racon_for_ont(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str | None
) -> None:
    # Preflight resolves the launcher before calling the injected runner.
    write_fake_conda(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    env_config = tmp_path / "envs.yaml"
    env_config.write_text(
        "default: {fallback_env: finishing}\n"
        "methods:\n"
        "  gapcloser.tgs_gapcloser:\n"
        "    required_tools: [tgsgapcloser, minimap2, getopt]\n"
    )
    config = RunConfig.model_validate(
        {
            "requested_stages": [{"stage": "gapcloser", "allow_local_execution": True}],
            "gapcloser": {
                "route": route,
                "recommendation_mode": "deterministic_baseline",
            },
        }
    )

    def runner(command, **_kwargs):
        return subprocess.CompletedProcess(command, int(command[-1] == "racon"), "", "")

    def preflight():
        return preflight_run_readiness(
            config,
            effective_methods=effective_method_closure(config),
            config_path=env_config,
            runner=runner,
        )

    if route == "ont_racon":
        with pytest.raises(RunReadinessError, match="racon"):
            preflight()
    else:
        assert preflight() == ["gapcloser.tgs_gapcloser"]


@pytest.mark.parametrize(
    "lineage, output, expected",
    [
        ("odb12.2", "BUSCO 6.0.0", ">=6.1"),
        ("odb12.2", "BUSCO 6.1.0", None),
        ("odb12", "BUSCO 5.7.1", ">=5.8"),
        ("odb12", "BUSCO 5.8.0", None),
        ("odb10", "BUSCO 5.3.0", ">=5.4"),
        ("odb10", "BUSCO 5.4.0", None),
        ("odb10", "unexpected banner", "version_unverified"),
    ],
)
def test_busco_version_is_advisory_for_each_lineage(
    tmp_path, lineage, output, expected
):
    def runner(command, **_kwargs):
        stdout = output if command[-2:] == ["busco", "--version"] else ""
        return subprocess.CompletedProcess(command, 0, stdout, "")

    config = _assembly_config()
    messages = []
    methods = preflight_run_readiness(
        config,
        effective_methods=_assembly_selected_closure(config),
        config_path=_env_config(tmp_path / "envs.yaml", lineage_version=lineage),
        runner=runner,
        llm_probe=lambda: messages.append("model checked"),
        progress=messages.append,
    )
    assert "assembly_review.eval.busco" in methods
    assert messages[-1] == "model checked"
    warnings = [m for m in messages if m.startswith("warning:")]
    if expected is None:
        assert not warnings
    else:
        assert len(warnings) == 1 and expected in warnings[0]
        assert "unexpected banner" not in warnings[0]
        if lineage != "odb10":
            assert f"lineage_version={lineage}" in warnings[0]


def test_local_method_failure_stops_before_llm_probe(tmp_path: Path) -> None:
    llm_calls: list[str] = []

    def runner(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, "", "missing")

    with pytest.raises(RunReadinessError, match="local method readiness failed"):
        run_config = _assembly_config()
        preflight_run_readiness(
            run_config,
            effective_methods=_assembly_selected_closure(run_config),
            config_path=_env_config(tmp_path / "envs.yaml"),
            runner=runner,
            llm_probe=lambda: llm_calls.append("called"),
        )
    assert llm_calls == []


def test_selected_method_rejects_zero_requirement_stage_fallback(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "envs.yaml"
    config_path.write_text(
        "default:\n"
        "  conda_bin: /usr/bin/true\n"
        "  fallback_env: test-env\n"
        "stages:\n"
        "  assembly:\n"
        "    conda_env: test-env\n"
        "packages: {}\n"
        "methods:\n"
        "  assembly_dedup.purge_dups:\n"
        "    required_tools: [purge_dups]\n"
        "  assembly_review.eval.quast:\n"
        "    required_tools: [quast.py]\n"
        "  assembly_review.eval.busco:\n"
        "    required_tools: [busco]\n",
        encoding="utf-8",
    )
    _append_database_registry(config_path)
    run_config = _assembly_config()

    with pytest.raises(
        RunReadinessError,
        match=(
            "assembly\\.candidate\\.flye: resolved env mapping declares no "
            "required_tools or package_tools"
        ),
    ):
        preflight_run_readiness(
            run_config,
            effective_methods=_assembly_selected_closure(run_config),
            config_path=config_path,
            runner=lambda command, **_kwargs: subprocess.CompletedProcess(
                command, 0, "BUSCO 6.1.0\n", ""
            ),
            llm_probe=lambda: None,
        )


def test_selected_method_accepts_stage_level_requirement_mapping(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "envs.yaml"
    config_path.write_text(
        "default:\n"
        "  conda_bin: /usr/bin/true\n"
        "  fallback_env: test-env\n"
        "stages:\n"
        "  assembly:\n"
        "    conda_env: test-env\n"
        "    required_tools: [flye]\n"
        "packages: {}\n"
        "methods:\n"
        "  assembly_dedup.purge_dups:\n"
        "    required_tools: [purge_dups]\n"
        "  assembly_review.eval.quast:\n"
        "    required_tools: [quast.py]\n"
        "  assembly_review.eval.busco:\n"
        "    required_tools: [busco]\n",
        encoding="utf-8",
    )
    _append_database_registry(config_path)
    run_config = _assembly_config()

    methods = preflight_run_readiness(
        run_config,
        effective_methods=_assembly_selected_closure(run_config),
        config_path=config_path,
        runner=lambda command, **_kwargs: subprocess.CompletedProcess(
            command,
            0,
            "BUSCO 6.1.0\n" if command[-2:] == ["busco", "--version"] else "",
            "",
        ),
        llm_probe=lambda: None,
    )

    assert "assembly.candidate.flye" in methods


def test_selected_method_rejects_empty_resolved_requirement_mapping(
    tmp_path: Path,
) -> None:
    config_path = _env_config(tmp_path / "envs.yaml")
    document = config_path.read_text(encoding="utf-8").replace(
        "    required_tools: [flye]\n",
        "    required_tools: []\n",
    )
    config_path.write_text(document, encoding="utf-8")
    run_config = _assembly_config()

    with pytest.raises(
        RunReadinessError,
        match=(
            "assembly\\.candidate\\.flye: resolved env mapping declares no "
            "required_tools or package_tools"
        ),
    ):
        preflight_run_readiness(
            run_config,
            effective_methods=_assembly_selected_closure(run_config),
            config_path=config_path,
            runner=lambda command, **_kwargs: subprocess.CompletedProcess(
                command, 0, "BUSCO 6.1.0\n", ""
            ),
            llm_probe=lambda: None,
        )


def test_review_only_path_does_not_require_llm(tmp_path: Path) -> None:
    review_only = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": "assembly_review", "allow_local_execution": False}
            ],
            "assembly_review": {"busco": {"threads": 4}},
        }
    )
    assert not run_requires_llm(review_only)
    assert (
        preflight_run_readiness(
            review_only,
            effective_methods=effective_method_closure(review_only),
            config_path=_env_config(tmp_path / "envs.yaml"),
            llm_probe=lambda: pytest.fail(),
        )
        == []
    )
    assert run_requires_llm(_assembly_config(review_local=False))


def test_inventory_only_still_validates_dependency_configuration(
    tmp_path: Path,
) -> None:
    run_config = RunConfig(requested_stages=[])
    missing_config = tmp_path / "missing-envs.yaml"

    with pytest.raises(
        RunReadinessError,
        match="dependency configuration is not ready",
    ):
        preflight_run_readiness(
            run_config,
            effective_methods=_assembly_selected_closure(run_config),
            config_path=missing_config,
        )


def test_review_closure_canonicalizes_quast_only_selection_to_fixed_pipeline() -> None:
    run_config = _assembly_config()

    closure = effective_method_closure(
        run_config,
        selected_methods={"assembly_review": ["assembly_review.eval.quast"]},
    )

    assert closure["assembly_review"] == (
        "assembly_review.eval.quast",
        "assembly_review.eval.busco",
    )


def test_run_checks_only_viable_options_before_llm(tmp_path):
    config = RunConfig.model_validate(
        {
            "requested_stages": [{"stage": "assembly", "allow_local_execution": True}],
        }
    )
    calls = []

    def runner(command, **kwargs):
        return subprocess.CompletedProcess(command, int(command[-1] == "flye"), "", "")

    def check(*names):
        return preflight_run_readiness(
            config,
            effective_methods={},
            config_path=_env_config(tmp_path / "envs.yaml"),
            assembly_options=names,
            runner=runner,
            llm_probe=lambda: calls.append(1),
        )

    with pytest.raises(RunReadinessError, match="flye"):
        check("assembly.candidate.flye")
    assert not calls
    assert check("assembly.candidate.flye", "assembly.candidate.hifiasm") == []
    assert calls == [1]


@pytest.mark.parametrize("version", ["1.2.0", "1.2.2"])
def test_exact_gapcloser_reference_warns_at_launch_and_dispatch(
    tmp_path, caplog, version
):
    method = "gapcloser.tgs_gapcloser"
    mapping = tmp_path / "envs.yaml"
    mapping.write_text(
        "default: {conda_bin: /usr/bin/true, fallback_env: fixture}\n"
        "methods: {gapcloser.tgs_gapcloser: {required_tools: [tgsgapcloser]}}\n"
    )
    config = RunConfig.model_validate(
        {
            "requested_stages": [{"stage": "gapcloser", "allow_local_execution": True}],
            "gapcloser": {"recommendation_mode": "deterministic_baseline"},
        }
    )
    versions = {"tgsgapcloser": version}
    messages = []
    with patch("app.execution.method_preflight.conda_versions", return_value=versions):
        methods = preflight_run_readiness(
            config,
            effective_methods=effective_method_closure(config),
            config_path=mapping,
            progress=messages.append,
        )
    assert methods == [method]
    (warning,) = [m for m in messages if "version_mismatch" in m]
    assert version in warning and "==1.2.1" in warning
    with patch("app.execution.env_dispatch.conda_versions", return_value=versions):
        spec, _, blocked = resolve_method_env(
            {},
            stage="gapcloser",
            method_name=method,
            workflow_step_id="step-001-gapcloser",
            session_id="fixture",
            data_dir=tmp_path,
            input_manifest_ref="",
            config_path=mapping,
        )
    assert spec is not None and blocked is None
    assert warning in caplog.text
