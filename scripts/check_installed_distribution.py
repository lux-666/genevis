"""Smoke-test the installed wheel through its CLI, away from the checkout."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

import app
from app.domains.assembly.constants import ASSEMBLY_CANDIDATES
from app.execution.project_bootstrap import build_project_bootstrap_plan
from app.knowledge.assembly_runtime import load_knowledge
from app.knowledge.packs import load_assembly_route_knowledge


def main() -> None:
    repo = Path(__file__).resolve().parents[1]
    assert not Path(app.__file__).resolve().is_relative_to(repo), (
        "Use an installed wheel"
    )
    executable = Path(sys.executable).with_name("gene-agent")
    knowledge = load_knowledge()
    assert set(knowledge.software) == set(ASSEMBLY_CANDIDATES)
    assert not knowledge.papers
    assert load_assembly_route_knowledge()["skill_text"].strip()

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        envs = root / "envs.yaml"
        plan = build_project_bootstrap_plan(
            envs, configure_databases=False, configure_autohic=False
        )
        assert "assembly.candidate.hifiasm" in plan.config_data["methods"]
        assert "assembly_dedup.purge_dups" in plan.config_data["methods"]
        env = {k: v for k, v in os.environ.items() if not k.startswith("GENE_AGENT_")}
        env["GENE_AGENT_ENVS_CONFIG"] = str(envs)

        def cli(
            *args: str, cwd: Path = root, answers: str = ""
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(executable), *args],
                cwd=cwd,
                env=env,
                input=answers,
                capture_output=True,
                text=True,
            )

        installed = cli("--version")
        assert installed.returncode == 0 and installed.stdout.strip() == version(
            "gene-agent"
        ), installed
        (root / "run.json").write_text(
            json.dumps(
                {
                    "requested_stages": [
                        {"stage": "read_qc", "allow_local_execution": True}
                    ],
                    "review_policy": {"max_blocked_seconds": 0},
                }
            ),
            encoding="utf-8",
        )
        (root / "manifest.yaml").write_text(
            "session_id: installed-smoke\n"
            "assets:\n"
            "  - asset_type: raw_long_reads\n"
            "    platform: pacbio_hifi\n"
            "    paths: [reads.fastq]\n",
            encoding="utf-8",
        )
        input_args = ("--manifest", "manifest.yaml", "--run-config", "run.json")
        invalid = cli("validate", *input_args)
        assert invalid.returncode == 1 and json.loads(invalid.stdout)["error"], invalid
        (root / "reads.fastq").write_text("@read\nACGT\n+\nIIII\n", encoding="utf-8")
        valid = cli("validate", *input_args)
        assert valid.returncode == 0 and json.loads(valid.stdout)["valid"], valid
        # The shell still sees a tool after its target environment loses it.
        tool = root / "seqkit"
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
        env["PATH"] = str(root) + os.pathsep + env["PATH"]
        conda = root / "conda"
        conda.write_text(
            "#!/bin/sh\n"
            """[ "$1" = list ] && echo '[{"name":"seqkit","version":"1.0"}]'\n"""
            "exit 0\n"
        )
        conda.chmod(0o755)
        envs.write_text(
            json.dumps(
                {
                    "default": {
                        "conda_bin": str(conda),
                        "fallback_env": "fixture",
                    },
                    "methods": {
                        "read_qc.long_read_stats.seqkit_stats": {
                            "required_tools": ["seqkit"]
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        preview = ("plan", *input_args, "--through", "read_qc", "--json")
        checked = json.loads(cli(*preview).stdout)
        assert checked["status"] == "ready_for_review" and not checked["blockers"]
        assert checked["method_candidates"][0]["runtime_available"]
        assert any(
            "version_mismatch" in note and "seqkit 1.0" in note
            for note in checked["warnings"]
        )
        # A fresh Agent has only the user's binding, not the original shell.
        del env["GENE_AGENT_ENVS_CONFIG"]
        env["XDG_CONFIG_HOME"] = str(root / "first-use")
        expected = root / "first-use/gene-agent/envs.yaml"
        first = cli("bootstrap", "--check")
        assert first.returncode == 1 and json.loads(first.stdout)["status"] == "missing"
        assert json.loads(first.stdout)["envs_config"] == str(expected.resolve())
        assert not expected.parent.exists()
        answers = "fixture\nn\nn\nn\n"
        cancelled = cli("bootstrap", answers=answers)
        assert cancelled.returncode == 1 and not expected.exists()
        conda.write_text("#!/bin/sh\nexit 1\n")
        unavailable = cli("bootstrap", answers=answers + "\n")
        assert unavailable.returncode == 1 and not expected.exists()
        assert json.loads(cli("bootstrap", "--check").stdout)["status"] == "missing"
        conda.write_text("#!/bin/sh\nexit 0\n")
        applied = cli("bootstrap", answers=answers + "\n")
        assert applied.returncode == 0 and expected.is_file(), applied
        check = cli("bootstrap", "--check", cwd=expected.parent)
        assert (
            check.returncode == 0 and json.loads(check.stdout)["status"] == "configured"
        )
        assert json.loads(check.stdout)["runtime_status"] == "not_checked"
        assert json.loads(cli(*preview).stdout)["configuration"]["envs_config"] == str(
            expected.resolve()
        )

        env["XDG_CONFIG_HOME"] = str(root / "xdg")
        binding = root / "xdg/gene-agent/envs.yaml"
        binding.parent.mkdir(parents=True)
        binding.symlink_to(envs)
        (root / ".env").write_text("GENE_AGENT_LLM_MODEL=host-model\n")
        workspace = root / "empty-workspace"
        workspace.mkdir()
        (workspace / ".env").write_text("GENE_AGENT_LLM_MODEL=wrong\n")
        other = cli(
            "plan",
            "--through",
            "read_qc",
            "--json",
            "--manifest",
            str(root / "manifest.yaml"),
            "--run-config",
            str(root / "run.json"),
            cwd=workspace,
        )
        assert other.returncode == 0, other
        discovered = json.loads(other.stdout)
        assert discovered["status"] == "ready_for_review"
        config = discovered["configuration"]
        assert config["envs_config_source"] == "user"
        assert config["envs_config"] == str(envs.resolve())
        assert config["model_source"] == "dotenv" and config["model"] == "host-model"
        draft = json.loads((root / "run.json").read_text())
        draft["review_policy"]["max_blocked_seconds"] = 5
        (root / "terminal.json").write_text(json.dumps(draft))
        terminal_inputs = (
            "--manifest",
            "manifest.yaml",
            "--run-config",
            "terminal.json",
        )
        terminal = ("plan", *terminal_inputs, "--through", "read_qc", "--json")
        captured = json.loads(cli(*terminal).stdout)
        assert captured["blockers"][0]["code"] == "tty_required"
        attached = json.loads(cli(*terminal, "--launch-context", "terminal").stdout)
        assert attached["status"] == "ready_for_review"
        assert attached["launch"]["requires_tty"]
        refused = cli("run", *terminal_inputs, "--data-dir", "runs-data")
        assert refused.returncode == 1 and "TTY" in refused.stderr
        assert not (root / "runs-data").exists()
        conda.write_text('#!/bin/sh\ncase "$*" in *seqkit) exit 1;; esac\nexit 0\n')
        failed = cli("run", *input_args, "--data-dir", "runs-data")
        assert failed.returncode == 1, failed
        assert "read_qc.long_read_stats.seqkit_stats" in failed.stderr, failed
        blocked = json.loads(cli(*preview).stdout)
        assert blocked["status"] == "blocked"
        assert blocked["method_candidates"][0]["missing_tools"] == ["seqkit"]
        assert not (root / "runs-data").exists()

        (root / "unmarked/runs/s1").mkdir(parents=True)
        missing = cli(
            "inspect", "--session-id", "s1", "--data-dir", "unmarked", "--json"
        )
        assert missing.returncode == 1 and "Traceback" not in missing.stderr
        assert json.loads(missing.stdout)["error"] == "invalid_data_layout"
        assert not (root / "unmarked/layout.json").exists()

        (root / "run.json").write_text(
            '{"requested_stages":[],"review_policy":{"max_blocked_seconds":0}}',
            encoding="utf-8",
        )
        completed = cli("run", *input_args, "--data-dir", "runs-data")
        assert completed.returncode == 0, completed
        inspected = cli(
            "inspect",
            "--session-id",
            "installed-smoke",
            "--data-dir",
            "runs-data",
            "--json",
        )
        assert (
            inspected.returncode == 0
            and json.loads(inspected.stdout)["supervision_state"] == "completed"
        ), inspected

    print(f"Installed Gene Agent {installed.stdout.strip()} passed the CLI smoke test")


if __name__ == "__main__":
    main()
