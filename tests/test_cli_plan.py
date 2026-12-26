import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import jsonschema
import pytest

from app.entrypoints.run import main

SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[1]
        / "docs/architecture/reference/data-contract.md"
    )
    .read_text()
    .split('<a id="cli-plan-response"></a>')[1]
    .split("```json")[1]
    .split("```")[0]
)


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path("config").mkdir()
    Path("config/envs.yaml").write_text(
        json.dumps(
            {
                "default": {"conda_bin": "/bin/echo", "fallback_env": "fixture"},
                "stages": {
                    name: {"required_tools": ["stub"]}
                    for name in (
                        "read_qc",
                        "assembly",
                        "genome_survey",
                        "assembly_dedup",
                    )
                },
            }
        )
    )
    monkeypatch.setenv("GENE_AGENT_ENVS_CONFIG", str(tmp_path / "config/envs.yaml"))
    monkeypatch.delenv("GENE_AGENT_CASE_DIRECTORY", raising=False)
    monkeypatch.setenv("GENE_AGENT_LLM_API_KEY", "not-for-output")
    Path("reads.fq").write_text("@r\nAC\n+\nII\n")
    Path("source.fa").write_text(">a\nAC\n")

    def invoke(
        *args,
        reads=True,
        platform="pacbio_hifi",
        path="reads.fq",
        existing=False,
        size=None,
        config=None,
        through="assembly_dedup",
    ):
        assets = []
        if reads:
            assets.append(
                {
                    "asset_type": "raw_long_reads",
                    "paths": [path],
                    "platform": platform,
                }
            )
        if existing:
            assets.append(
                {"asset_type": "assembly_fasta_registered", "paths": ["source.fa"]}
            )
        Path("m.json").write_text(
            json.dumps(
                {"session_id": "plan", "assets": assets, "genome_size_estimate": size}
            )
        )
        argv = ["plan", "--manifest", "m.json", "--through", through, "--json", *args]
        if config is not None:
            Path("c.json").write_text(json.dumps(config))
            argv += ["--run-config", "c.json"]
        before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
        with (
            patch(
                "app.storage.frozen_inputs.freeze_session_inputs",
                side_effect=AssertionError,
            ),
            patch(
                "app.entrypoints.run._foreground_review_available", return_value=False
            ),
        ):
            code = main(argv)
        stdout = capsys.readouterr().out
        assert "not-for-output" not in stdout
        result = json.loads(stdout)
        jsonschema.validate(result, SCHEMA)
        assert code == int(result["status"] == "error")
        assert not (tmp_path / "runs").exists()
        assert all(p.read_bytes() == data for p, data in before.items())
        return result

    return invoke


def test_probe_timeout_is_not_a_missing_tool(cli):
    with patch(
        "app.execution.env_resolver.subprocess.run",
        side_effect=subprocess.TimeoutExpired(["probe"], 120),
    ):
        result = cli(through="read_qc")
    assert result["status"] == "blocked"
    assert result["blockers"][0]["code"] == "probe_timeout"


def test_plan_exact_scope_and_questions(cli):
    p = cli()
    assert p["next_action"] == {"type": "ask_user", "phase": "before_run"}
    assert {q["phase"] for q in p["decisions_required"]} == {"before_run"}
    assert [s["stage"] for s in p["stages"]] == [
        "read_qc",
        "genome_survey",
        "assembly",
        "assembly_dedup",
    ]
    assert {
        "review_wait_policy_required",
        "execution_consent",
        "ploidy_required",
        "purge_consent",
    } <= {q["code"] for q in p["decisions_required"]}
    assert [s["stage"] for s in cli(size=100, through="assembly")["stages"]] == [
        "read_qc",
        "assembly",
    ]
    p = cli(existing=True)
    assert p["next_action"] == {"type": "ask_user", "phase": "planning"}
    assert len(p["decisions_required"]) == 1
    assert (
        p["status"] == "clarification_required"
        and p["decisions_required"][0]["code"] == "ambiguous_start"
    )
    p = cli("--start-from", "assembly", existing=True)
    assert len(p["inputs"]) == 2 and [s["stage"] for s in p["stages"]] == [
        "assembly_dedup"
    ]
    unsupported = cli(through="t2t")
    assert unsupported["status"] == "blocked" and not unsupported["stages"]
    assert unsupported["blockers"][0]["code"] == "unsupported_route"
    assert cli("--manifest", "missing")["error"]["code"] == "invalid_manifest"
    assert cli("--start-from", "other")["error"]["code"] == "invalid_arguments"


def test_explicit_wait_and_draft_scope(cli):
    draft = {
        "requested_stages": [
            {"stage": "assembly_dedup", "allow_local_execution": True}
        ],
        "assembly_dedup": {
            "automatic_purge_approved": True,
            "coverage_mode": "self_alignment",
        },
        "review_policy": {"max_blocked_seconds": 0},
    }
    p = cli(reads=False, existing=True, config=draft)
    assert p["status"] == "ready_for_review"
    draft["review_policy"]["max_blocked_seconds"] = 300
    p = cli(reads=False, existing=True, config=draft)
    assert p["blockers"][0]["code"] == "tty_required"
    p = cli("--launch-context", "terminal", reads=False, existing=True, config=draft)
    assert p["status"] == "ready_for_review"
    assert p["launch"]["planner_has_tty"] is False
    assert p["launch"]["requires_tty"] is True
    assert p["launch"]["review_waits"]["inventory"]["seconds"] == 300
    assert p["launch"]["context"] == "terminal"
    p = cli(
        "--launch-context", "noninteractive", reads=False, existing=True, config=draft
    )
    assert p["blockers"][0]["code"] == "tty_required"
    del draft["review_policy"]
    draft["requested_stages"].append(
        {"stage": "assembly_review", "allow_local_execution": True}
    )
    p = cli(reads=False, existing=True, config=draft)
    assert {"review_wait_policy_required", "scope_conflict"} <= {
        q["code"] for q in p["decisions_required"]
    }
    assert p["next_action"]["phase"] == "planning"
    phases = {q["code"]: q["phase"] for q in p["decisions_required"]}
    assert phases["scope_conflict"] == "planning"
    assert phases["review_wait_policy_required"] == "before_run"


def test_probe_only_compatible_candidates_and_block_only_exhausted_routes(cli):
    from app.execution.env_resolver import PreflightResult

    envs = Path("config/envs.yaml")
    raw = json.loads(envs.read_text())
    raw["methods"] = {
        f"assembly.candidate.{name}": {"required_tools": [name]}
        for name in ("flye", "hifiasm", "nextdenovo", "hifiasm_ont")
    }
    envs.write_text(json.dumps(raw))
    missing = ["flye"]
    with patch("app.execution.method_preflight.preflight") as probe:
        probe.side_effect = lambda spec, runner: PreflightResult(
            status="missing_tool", env_target="fixture", missing_tools=missing
        )
        p = cli(through="assembly", size=100)
        assert not p["blockers"]
        assert "hifiasm_ont" not in probe.call_args.args[0].required_tools
        assert any(
            m["selection_state"] == "deferred" and m["runtime_available"]
            for m in p["method_candidates"]
        )
        missing.append("hifiasm")
        draft = {
            "requested_stages": [
                {"stage": s, "allow_local_execution": True}
                for s in ("read_qc", "assembly")
            ],
            "review_policy": {"max_blocked_seconds": 0},
            "assembly": {
                "method_route_advisor": "deterministic_baseline",
                "parameter_advisor": "deterministic_baseline",
            },
        }
        baseline = cli(through="assembly", size=100, config=draft)
        assert baseline["status"] == "blocked"
        assert [b["method"] for b in baseline["blockers"]] == [
            "assembly.candidate.hifiasm"
        ]
        assert not cli(through="assembly", size=100)["blockers"]
        missing.append("nextdenovo")
        assert cli(through="assembly", size=100)["status"] == "blocked"
    raw["default"]["conda_bin"] = "/missing/conda"
    envs.write_text(json.dumps(raw))
    assert cli(through="read_qc")["blockers"][0]["code"] == "missing_tool"


@pytest.mark.parametrize(
    "source,parameters",
    [("environment", "deterministic_baseline"), ("dotenv", "advisor")],
)
def test_plan_keeps_cases_disabled_when_sequence_differs(
    cli, monkeypatch, source, parameters
):
    if source == "environment":
        monkeypatch.setenv("GENE_AGENT_CASE_DIRECTORY", "/missing/astra")
    else:
        Path(".env").write_text("GENE_AGENT_CASE_DIRECTORY=/missing/astra\n")
    draft = {
        "requested_stages": [{"stage": "assembly", "allow_local_execution": True}],
        "assembly": {
            "method_route_advisor": "deterministic_baseline",
            "parameter_advisor": parameters,
            "disable_cases": True,
        },
        "review_policy": {"max_blocked_seconds": 0},
    }
    result = cli(through="assembly", size=100, config=draft)
    assert result["configuration"]["case_source"] == "disabled"
    assert result["configuration"]["case_directory"] is None
    assert not result["blockers"]
    assert any(q["code"] == "sequence_differs" for q in result["decisions_required"])
    # A subsequent advisor plan must still see the original host configuration.
    assert cli(through="assembly", size=100)["blockers"][0]["code"] == (
        "case_source_unavailable"
    )


def test_plan_reports_model_and_case_choices_without_polluting_host(cli, monkeypatch):
    import os

    monkeypatch.delenv("GENE_AGENT_LLM_MODEL", raising=False)
    Path(".env").write_text("GENE_AGENT_LLM_MODEL=fixture\n")
    for _ in range(2):
        reply = cli(through="assembly", size=100)
        assert reply["configuration"]["model_source"] == "dotenv"
        questions = reply["decisions_required"]
        assert any(q.get("field") == "assembly.case_source" for q in questions)
        assert not any(q["code"] == "advisor_choice" for q in questions)
        assert "deterministic_baseline" not in json.dumps(questions)
        assert "GENE_AGENT_LLM_MODEL" not in os.environ
    monkeypatch.setenv("GENE_AGENT_LLM_MODEL", "explicit")
    monkeypatch.setenv("GENE_AGENT_CASE_DIRECTORY", "/missing/cases")
    assert cli(through="assembly", size=100)["status"] == "blocked"
    draft = {
        "requested_stages": [
            {"stage": s, "allow_local_execution": True} for s in ("read_qc", "assembly")
        ],
        "review_policy": {"max_blocked_seconds": 0},
        "assembly": {"disable_cases": True},
    }
    reply = cli(through="assembly", size=100, config=draft)
    assert reply["status"] == "ready_for_review"
    assert reply["configuration"]["model_source"] == "environment"
    assert reply["configuration"]["case_source"] == "disabled"
    monkeypatch.delenv("GENE_AGENT_LLM_MODEL")
    Path(".env").unlink()
    reply = cli(through="assembly", size=100, config=draft)
    assert reply["configuration"]["model_source"] == "default"
    assert reply["status"] == "clarification_required"
    assert reply["decisions_required"][0]["code"] == "model_confirmation"
    monkeypatch.delenv("GENE_AGENT_LLM_API_KEY")
    assert (
        cli(through="assembly", size=100, config=draft)["blockers"][0]["code"]
        == "model_configuration"
    )


@pytest.mark.parametrize("platform", ["ont", "cycloneseq"])
def test_format_exclusion_is_not_a_missing_tool_or_a_global_fasta_ban(
    cli, capsys, platform
):
    config = {
        "requested_stages": [
            {"stage": s, "allow_local_execution": True} for s in ("read_qc", "assembly")
        ],
        "assembly": {"method_route_advisor": "deterministic_baseline"},
    }
    args = dict(through="assembly", size=100, platform=platform, path="source.fa")
    plan = cli(**args, config=config)
    assert plan["status"] == "blocked"
    assert plan["blockers"][0]["code"] == "incompatible_input"
    assert not any(q["code"] == "draft_conflict" for q in plan["decisions_required"])
    check = ["validate", "--manifest", "m.json", "--run-config", "c.json"]
    assert main(check) == 1
    assert "FASTQ" in json.loads(capsys.readouterr().out)["error"]
    config["assembly"]["method_route_advisor"] = "advisor"
    plan = cli(**args, config=config)
    assert not plan["blockers"]
    rows = {m["method"]: m for m in plan["method_candidates"]}
    excluded = rows["assembly.candidate.hifiasm_ont"]
    assert excluded["input_compatible"] is False
    assert excluded["selection_state"] == "ineligible"
    assert excluded["runtime_available"] is None
    assert "FASTQ" in excluded["reason"]
    assert rows["assembly.candidate.flye"]["input_compatible"]
    assert main(check) == 0
    validated = json.loads(capsys.readouterr().out)
    assert validated["valid"]
    assert any("FASTQ" in w for w in validated["warnings"])


def test_companion_must_resolve_to_registered_ont(cli):
    plan = cli(
        through="assembly",
        size=100,
        config={
            "requested_stages": [
                {"stage": s, "allow_local_execution": True}
                for s in ("read_qc", "assembly")
            ],
            "assembly": {"hifiasm_inputs": {"ultralong_ont_reads_ref": "reads.fq"}},
        },
    )
    assert any("registered ONT" in q["message"] for q in plan["decisions_required"])
    assert [
        m["method"]
        for m in plan["method_candidates"]
        if m["selection_state"] == "deferred"
    ] == ["assembly.candidate.hifiasm"]


@pytest.mark.parametrize("reads", [False, True])
def test_depth_requires_typed_reads_only_when_committed(cli, capsys, reads):
    config = {
        "requested_stages": [
            {"stage": "assembly_dedup", "allow_local_execution": True}
        ],
        "assembly_dedup": {"automatic_purge_approved": True},
    }
    kwargs = dict(reads=reads, existing=True, platform="unknown", config=config)
    plan = cli("--start-from", "assembly", **kwargs)
    assert any(q["code"] == "missing_depth_reads" for q in plan["decisions_required"])
    check = ["validate", "--manifest", "m.json", "--run-config", "c.json"]
    assert main(check) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert (
        "unsupported long-read platform" if reads else "requires registered long reads"
    ) in error
    config["assembly_dedup"]["recommendation_mode"] = "advisor"
    plan = cli("--start-from", "assembly", **kwargs)
    assert not any(
        q["code"] == "missing_depth_reads" for q in plan["decisions_required"]
    )
    assert main(check) == 0


@pytest.mark.parametrize(
    "version, expected",
    [("0.20.0", "mismatch"), ("0.21.0", "matched"), ("vendor", "unverified")],
)
def test_plan_checks_package_metadata_once_per_environment(cli, version, expected):
    calls = []

    def probe(command, **kwargs):
        assert kwargs["timeout"] == 120
        records = []
        if command[1] == "list":
            calls.append(command)
            records.append({"name": "hifiasm", "version": version})
        return subprocess.CompletedProcess(command, 0, json.dumps(records), "")

    with patch("app.execution.env_resolver.subprocess.run", side_effect=probe):
        plan = cli(
            through="assembly",
            size=100,
            config={
                "requested_stages": [
                    {"stage": stage, "allow_local_execution": True}
                    for stage in ("read_qc", "assembly")
                ],
                "assembly": {"method_route_advisor": "deterministic_baseline"},
            },
        )
    assert calls == [["/bin/echo", "list", "-n", "fixture", "--json"]]
    row = next(m for m in plan["method_candidates"] if m["method"].endswith(".hifiasm"))
    assert row["version_check"] == expected
    assert row["runtime_available"] and not plan["blockers"]
    warnings = [w for w in plan["warnings"] if "version_mismatch" in w]
    if expected == "mismatch":
        assert warnings == [row["reason"]]
        assert "0.20.0" in row["reason"] and ">=0.21.0" in row["reason"]
    else:
        assert not warnings


def test_native_path_rule_filters_only_the_affected_candidate(cli):
    Path("space name.fq").write_bytes(Path("reads.fq").read_bytes())
    plan = cli(through="assembly", path="space name.fq", size=100)
    rows = {m["method"]: m for m in plan["method_candidates"]}
    excluded = rows["assembly.candidate.nextdenovo"]
    assert "native paths" in excluded["reason"]
    assert excluded["runtime_available"] is None
    assert rows["assembly.candidate.hifiasm"]["runtime_available"]
    assert not plan["blockers"]


def test_ordinary_paired_reads_cannot_fill_a_hic_role(cli, capsys):
    cli(through="assembly", size=100)
    for name in ("r1.fq", "r2.fq"):
        Path(name).write_bytes(Path("reads.fq").read_bytes())
    manifest = json.loads(Path("m.json").read_text())
    manifest["assets"].append(
        {
            "asset_type": "raw_short_dna_reads",
            "paired_reads": [{"r1": "r1.fq", "r2": "r2.fq"}],
        }
    )
    Path("m.json").write_text(json.dumps(manifest))
    Path("c.json").write_text(
        json.dumps(
            {
                "requested_stages": [
                    {"stage": "assembly", "allow_local_execution": True}
                ],
                "assembly": {"hifiasm_inputs": {"hic_reads_ref": "r1.fq"}},
            }
        )
    )
    assert main(["validate", "--manifest", "m.json", "--run-config", "c.json"]) == 1
    assert "hic_reads_registered" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize(
    "clean, raw, valid",
    [("reads.fq", "source.fa", True), ("source.fa", "reads.fq", False)],
)
def test_format_uses_the_same_preferred_group_as_execution(
    cli, capsys, clean, raw, valid
):
    cli(through="assembly", size=100, platform="ont", path=raw)
    manifest = json.loads(Path("m.json").read_text())
    manifest["assets"].append(
        {"asset_type": "clean_long_reads", "paths": [clean], "platform": "ont"}
    )
    Path("m.json").write_text(json.dumps(manifest))
    Path("c.json").write_text(
        json.dumps(
            {
                "requested_stages": [
                    {"stage": s, "allow_local_execution": True}
                    for s in ("read_qc", "assembly")
                ],
                "assembly": {"method_route_advisor": "deterministic_baseline"},
            }
        )
    )
    args = ["--manifest", "m.json", "--run-config", "c.json"]
    assert main(["validate", *args]) == int(not valid)
    assert json.loads(capsys.readouterr().out)["valid"] is valid
    assert main(["plan", *args, "--through", "assembly", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert (not plan["blockers"]) is valid


def test_missing_package_reports_the_specific_canary(cli):
    mapping = Path("config/envs.yaml")
    config = json.loads(mapping.read_text())
    config["stages"]["read_qc"]["package_tools"] = ["fixture"]
    config["packages"] = {
        "fixture": {"install_root": str(Path.cwd()), "canary_paths": ["absent.txt"]}
    }
    mapping.write_text(json.dumps(config))
    blocker = cli(through="read_qc")["blockers"][0]
    assert blocker["code"] == "missing_package"
    assert "fixture" in blocker["message"] and "absent.txt" in blocker["message"]


def test_jellyfish_reference_warning_keeps_fixed_survey_available(cli):
    versions = {"kmer-jellyfish": "2.2.10", "jellyfish": "1.2.1"}
    with patch("app.execution.method_preflight.conda_versions", return_value=versions):
        plan = cli(through="genome_survey")
    row = next(
        m for m in plan["method_candidates"] if m["method"].endswith(".jellyfish")
    )
    assert row["selection_state"] == "fixed" and row["runtime_available"]
    assert not plan["blockers"] and row["version_check"] == "mismatch"
    assert (
        row["reason"] in plan["warnings"] and "kmer-jellyfish 2.2.10" in row["reason"]
    )


def test_plan_checks_diploid_survey_settings_and_non_diploid_preconditions(cli):
    diploid_missing = {
        "requested_stages": [
            {"stage": s, "allow_local_execution": True}
            for s in ("read_qc", "genome_survey")
        ],
        "shared_parameters": {"species_facts": {"ploidy": 2}},
        "review_policy": {"max_blocked_seconds": 0},
    }
    reply = cli(through="genome_survey", size=500_000_000, config=diploid_missing)
    codes = {q["code"] for q in reply["decisions_required"]}
    assert "survey_settings" in codes

    polyploid = {
        "requested_stages": [
            {"stage": s, "allow_local_execution": True}
            for s in ("read_qc", "genome_survey")
        ],
        "shared_parameters": {"species_facts": {"ploidy": 4}},
        "genome_survey": {"expert_review": True},
        "review_policy": {"max_blocked_seconds": 0},
    }
    non_diploid = cli(through="genome_survey", config=polyploid)
    non_diploid_codes = {q["code"] for q in non_diploid["decisions_required"]}
    assert "survey_settings" not in non_diploid_codes
    assert any(
        "GenomeScope 1 requires diploid input" in q["message"]
        for q in non_diploid["decisions_required"]
    )
    assert any("expert_review will be skipped" in w for w in non_diploid["warnings"])
    assert non_diploid["draft"]["survey_expert_enabled"] is False
