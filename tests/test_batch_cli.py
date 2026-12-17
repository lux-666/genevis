"""Separate CLI processes with SQLite, real filesystem and synthetic tools only."""

import json
import os
import subprocess
import sys

import pytest

from tests import test_assembly as assembly
from tests import test_read_qc as qc
from tests.conda_fixture import write_fake_conda
from tests.test_assembly_dedup_parent_recovery import DEDUP_TOOLS
from tests.test_dedup_recommendation_loop import _write_dedup_tools


def fixture_main(interrupt):
    # Crash after the last durable request, before its automatic decision.
    from unittest.mock import patch

    from langchain_core.messages import AIMessage

    from app.control.resume import foreground_automatic_decision_label
    from app.entrypoints.run import main
    from tests.test_dedup_recommendation_loop import Model, proposal

    gates = 0

    def at_gate(summary):
        nonlocal gates
        if summary["decision_requirements"]["stage"] == "assembly_dedup":
            gates += 1
            if interrupt and gates == 2:
                os._exit(75)
        return foreground_automatic_decision_label(summary)

    model = Model(
        [
            AIMessage(content=json.dumps(proposal())),
            AIMessage(content=json.dumps(proposal("accept", selected=0))),
        ]
    )
    with (
        patch("app.execution.run_readiness.probe_llm_endpoint"),
        patch(
            "app.llm.parameters.assembly.recommender.build_chat_model",
            return_value=assembly._ParameterModel(),
        ),
        patch("app.llm.recommender.build_chat_model", return_value=model),
        patch(
            "app.control.resume.foreground_automatic_decision_label",
            side_effect=at_gate,
        ),
    ):
        sys.exit(main())


@pytest.mark.parametrize("interrupt", [False, True])
def test_noninteractive_parent_delivers_once(tmp_path, interrupt):
    bins = qc.ReadQCSeqKitStageTests()._fake_seqkit_bin(str(tmp_path))
    assembly.AssemblyStageTests()._fake_hifiasm_bin(str(tmp_path))
    _write_dedup_tools(bins)
    for name in ("hifiasm", "purge_dups"):
        path = bins / name
        path.write_text(
            path.read_text().replace(
                "#!/bin/sh\n", f'#!/bin/sh\necho {name} >> "{tmp_path}/calls"\n', 1
            )
        )
    envs = tmp_path / "envs.yaml"
    methods = {
        "read_qc.long_read_stats.seqkit_stats": ["seqkit"],
        "assembly.candidate.hifiasm": ["hifiasm"],
        "assembly_dedup.purge_dups": DEDUP_TOOLS,
        "assembly_dedup.eval.quast": ["quast.py"],
    }
    envs.write_text(
        json.dumps(
            {
                "default": {
                    "conda_bin": str(write_fake_conda(tmp_path)),
                    "fallback_prefix": str(tmp_path),
                },
                "methods": {k: {"required_tools": v} for k, v in methods.items()},
            }
        )
    )
    (tmp_path / "reads.fq").write_text("@r\nACGT\n+\nIIII\n")
    manifest = tmp_path / "m.json"
    manifest.write_text(
        json.dumps(
            {
                "session_id": "batch",
                "genome_size_estimate": 1200,
                "assets": [
                    {
                        "asset_type": "raw_long_reads",
                        "platform": "pacbio_hifi",
                        "paths": ["reads.fq"],
                    }
                ],
            }
        )
    )
    config = tmp_path / "c.json"
    config.write_text(
        json.dumps(
            {
                "requested_stages": [
                    {"stage": s, "allow_local_execution": True}
                    for s in ("read_qc", "assembly", "assembly_dedup")
                ],
                "assembly": {
                    "method_route_advisor": "deterministic_baseline",
                    "parameter_advisor": "advisor",
                    "threads": 1,
                    "disable_cases": True,
                },
                "assembly_dedup": {
                    "automatic_purge_approved": True,
                    "threads": 1,
                    "recommendation_mode": "advisor",
                    "max_attempts": 1,
                },
                "review_policy": {"max_blocked_seconds": 0},
            }
        )
    )

    def cli(*args, crash=False, model="fixture-model"):
        command = (
            [
                "-c",
                f"from tests.test_batch_cli import fixture_main; fixture_main({crash})",
            ]
            if args[0] in ("run", "resume")
            else ["-m", "app.entrypoints.run"]
        )
        return subprocess.run(
            [sys.executable, *command, *args],
            env={
                **os.environ,
                "GENE_AGENT_ENVS_CONFIG": str(envs),
                "GENE_AGENT_LLM_MODEL": model,
                "GENE_AGENT_LLM_API_KEY": "fixture-only",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )

    inputs = ("--manifest", str(manifest), "--run-config", str(config))
    root = ("--data-dir", str(tmp_path / "out"))
    run_dir = tmp_path / "out/runs/batch"
    audit_args = ("audit-route", "--run-dir", str(run_dir))
    first = cli("run", *inputs, *root, crash=interrupt)
    if interrupt:
        assert first.returncode == 75, first.stdout + first.stderr
        decision = str(tmp_path / "decision.json")
        result = cli(
            "inspect",
            "--session-id",
            "batch",
            "--json",
            "--write-decision-template",
            decision,
            *root,
        )
        assert result.returncode == 0, result.stderr
        partial = json.loads(result.stdout)
        assert partial["supervision_state"] == "blocked_human"
        assert partial["final_assembly"] is None
        pending = cli(*audit_args)
        assert pending.returncode == 2, pending.stdout + pending.stderr
        before = json.loads(pending.stdout)
        assert before["session_state"] == "blocked_human"
        assert (tmp_path / "calls").read_text().splitlines() == [
            "hifiasm",
            "purge_dups",
        ]
        resume = (
            "resume",
            "--session-id",
            "batch",
            "--decision-file",
            decision,
            "--checkpointer",
            "sqlite",
            *root,
        )
        for args in [resume, ("run", *inputs, *root)]:
            drift = cli(*args, model="different-model")
            assert drift.returncode == 1
            assert "Model binding changed" in drift.stderr
            assert "fixture-only" not in drift.stderr
        first = cli(*resume)
    assert first.returncode == 0, first.stdout + first.stderr
    inspect = cli("inspect", "--session-id", "batch", "--json", *root)
    assert inspect.returncode == 0, inspect.stderr
    summary = json.loads(inspect.stdout)
    assert summary["supervision_state"] == "completed", first.stdout + first.stderr
    assert summary["final_assembly"]["stage"] == "assembly_dedup"
    assert summary["workflow_progress"]["completed_steps"] == 4
    advisors = summary["assembly_advisors"]
    assert advisors["method"]["status"] == "not_called"
    (call,) = advisors["parameters"]["calls"]
    assert call["status"] == "parsed" and call["case_count"] == 0
    assert "raw_response" not in call
    audit = cli(*audit_args)
    assert audit.returncode == 0, audit.stdout + audit.stderr
    after = json.loads(audit.stdout)
    assert after["status"] == "complete_execution_coverage"
    if interrupt:
        assert before["frozen_input_hashes"] == after["frozen_input_hashes"]
        assert [s["attempt_starts"] for s in before["occurrences"]] == [
            s["attempt_starts"] for s in after["occurrences"]
        ]
    calls = (tmp_path / "calls").read_text().splitlines()
    assert len(calls) == 2 and calls[-1] == "purge_dups"
    assert cli("run", *inputs, *root).returncode == 0
    assert (tmp_path / "calls").read_text().splitlines() == calls
    if interrupt:
        (run_dir / call["response_ref"]).write_text("{}")
        result = cli("inspect", "--session-id", "batch", "--json", *root)
        assert result.returncode == 0, result.stderr
        (damaged,) = json.loads(result.stdout)["assembly_advisors"]["parameters"][
            "calls"
        ]
        assert damaged["status"] == "unknown" and "model_call" not in damaged
