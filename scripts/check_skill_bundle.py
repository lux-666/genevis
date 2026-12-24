"""Exercise the unpacked Skill as a CLI client; no source checkout or services."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile

import yaml


def main() -> None:
    archive = Path(sys.argv[1]).resolve()
    cli = Path(sys.executable).with_name("gene-agent")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with ZipFile(archive) as bundle:
            bundle.extractall(root)
        skill = root / "gene-agent"
        forms = skill / "templates"
        assert (skill / "VERSION").read_text().strip() == subprocess.check_output(
            [cli, "--version"], text=True, cwd=root
        ).strip()
        for page in (
            "SKILL.md",
            "references/inputs-and-config.md",
            "references/stage-results.md",
        ):
            text = (skill / page).read_text()
            assert "from app." not in text and "docs/examples" not in text
            assert "baseline" not in text.lower()
        guide = (skill / "SKILL.md").read_text()
        results = (skill / "references/stage-results.md").read_text()
        assert all(
            key in results
            for key in (
                "gene-agent list --json",
                "(data_root, session_id)",
                "final_assembly.primary_output_path",
                "final_assembly.candidate_bundle_path",
                "native_outputs",
                "members[].output_ref",
                "members[].source_asset_id",
                "assets[].asset_id",
                "draft_assembly.candidate",
                "assembly_review.review_packet",
                "primary_output_ref.artifact_id",
            )
        )
        assert "related_species_statistics_pack.json" not in results
        assert all(
            word in guide
            for word in (
                "incompatible_input",
                "FASTQ",
                "version_check",
                "version_mismatch",
                "survey_expert_enabled",
                "assembly.threads",
                "assembly.memory_gb",
            )
        )
        mapping = root / "envs.yaml"
        mapping.write_text(
            json.dumps(
                {
                    "default": {
                        "conda_bin": str(root / "absent-conda"),
                        "fallback_env": "fixture",
                    },
                    "stages": {
                        stage: {"required_tools": ["fixture"]}
                        for stage in (
                            "read_qc",
                            "genome_survey",
                            "assembly",
                            "assembly_dedup",
                        )
                    },
                }
            )
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith("GENE_AGENT_")}
        env["GENE_AGENT_ENVS_CONFIG"] = str(mapping)
        env["XDG_STATE_HOME"] = str(root / "state")

        def call(*args: str, expected: int = 0) -> dict:
            result = subprocess.run(
                [cli, *args],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=60,
            )
            assert result.returncode == expected, result
            return json.loads(result.stdout)

        assert call("list", "--json") == {"runs": [], "warnings": []}
        assert not (root / "state").exists()
        (root / "reads.fq").write_text("@r\nACGT\n+\nIIII\n")
        (root / "source.fa").write_text(">a\nACGT\n")
        reads = yaml.safe_load((forms / "reads.yaml").read_text())
        reads["session_id"] = "skill-check"
        reads["assets"][0].update(platform="pacbio_hifi", paths=["reads.fq"])
        assembly = yaml.safe_load((forms / "assembly.yaml").read_text())
        assembly["assets"][0]["paths"] = ["source.fa"]
        combined = dict(
            reads,
            genome_size_estimate=1200,
            assets=reads["assets"] + assembly["assets"],
        )
        (root / "m.json").write_text(json.dumps(combined))
        args = ("--manifest", "m.json")
        plan = ("plan", *args, "--through", "assembly_dedup", "--json")
        ambiguous = call(*plan)
        assert ambiguous["status"] == "clarification_required"
        (question,) = ambiguous["decisions_required"]
        assert question["code"] == "ambiguous_start"
        assert question["phase"] == "planning"
        path = root / "c.json"
        draft = ("--run-config", path.name)
        for start, filename in (
            ("reads", "through-dedup.json"),
            ("assembly", "dedup.json"),
        ):
            config = json.loads((forms / filename).read_text())
            assert "method_route_advisor" not in config.get("assembly", {})
            assert "parameter_advisor" not in config.get("assembly", {})
            assert "recommendation_mode" not in config["assembly_dedup"]
            assert config["review_policy"]["max_blocked_seconds"] is None
            assert config["assembly_dedup"]["automatic_purge_approved"] is None
            assert all(
                s["allow_local_execution"] is None for s in config["requested_stages"]
            )
            path.write_text(json.dumps(config))
            assert not call("validate", *args, *draft, expected=1)["valid"]
            preview = call(*plan, "--start-from", start)
            assert all(
                q["code"] != "advisor_choice" for q in preview["decisions_required"]
            )
            assert "review_wait_policy_required" in {
                q["code"]
                for q in preview["decisions_required"]
                if q["phase"] == "before_run"
            }
            sequence = [s["stage"] for s in preview["stages"]]
            assert sequence == (
                ["read_qc", "assembly", "assembly_dedup"]
                if start == "reads"
                else ["assembly_dedup"]
            )
            config["requested_stages"] = [
                {"stage": s, "allow_local_execution": True} for s in sequence
            ]
            if start == "reads":
                del config["genome_survey"], config["shared_parameters"]
                config["assembly"] = {
                    "disable_cases": True,
                    "threads": 8,
                    "memory_gb": 48,
                }
            config["assembly_dedup"].update(
                automatic_purge_approved=True,
                coverage_mode="read_depth",
            )
            config["review_policy"]["max_blocked_seconds"] = 0
            path.write_text(json.dumps(config))
            assert call("validate", *args, *draft)["valid"]
            reply = call(*plan, "--start-from", start, *draft)
            assert reply["status"] == "blocked" and not reply["decisions_required"], (
                reply
            )
            codes = {b["code"] for b in reply["blockers"]}
            assert "missing_tool" in codes
            assert ("model_configuration" in codes) == (start == "reads")
            if start == "reads":
                (root / "input.fa").write_text(">r\nACGT\n")
                bad = {
                    "session_id": "bad-format",
                    "genome_size_estimate": 1200,
                    "assets": [
                        {
                            "asset_type": "raw_long_reads",
                            "paths": ["input.fa"],
                            "platform": "ont",
                        }
                    ],
                }
                (root / "bad.json").write_text(json.dumps(bad))
                invalid = ("--manifest", "bad.json", *draft)
                checked = call("validate", *invalid)
                assert any("FASTQ" in warning for warning in checked["warnings"])
                planned = call(
                    "plan", *invalid, "--through", "assembly_dedup", "--json"
                )
                assert any(
                    not row["input_compatible"] and "FASTQ" in row["reason"]
                    for row in planned["method_candidates"]
                )
        # Use the distributed draft as a client, with no checkout or model.
        reads["assets"][0].update(
            sample_id="sample", metadata={"individual_id": "a", "sample_role": "target"}
        )
        (root / "m.json").write_text(json.dumps(reads))
        config = json.loads((forms / "through-dedup.json").read_text())
        config["requested_stages"] = config["requested_stages"][:2]
        for step in config["requested_stages"]:
            step["allow_local_execution"] = True
        del config["assembly_dedup"]
        config["review_policy"]["max_blocked_seconds"] = 0
        config["shared_parameters"]["species_facts"]["ploidy"] = 2
        survey = config["genome_survey"]
        assert survey["expert_review"] is False
        survey["survey_parameters"].update(kmer_size=21, hash_size="1M")
        for enabled in (False, True):
            survey["expert_review"] = enabled
            path.write_text(json.dumps(config))
            valid = call("validate", *args, *draft)
            planned = call(
                "plan", *args, *draft, "--through", "genome_survey", "--json"
            )
            assert valid["summary"]["survey_expert_enabled"] is enabled
            assert planned["draft"]["survey_expert_enabled"] is enabled
            blockers = {issue["code"] for issue in planned["blockers"]}
            assert ("model_configuration" in blockers) is enabled
        assert not (root / "runs").exists()
        assert (
            call("audit-route", "--run-dir", "absent", expected=1)["status"]
            == "invalid_evidence"
        )
    print("Installed CLI + Skill passed both starts, blockers and Survey policies")


if __name__ == "__main__":
    main()
