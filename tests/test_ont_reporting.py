"""Offline regressions for ONT report evidence, with synthetic sequences and logs."""

from pathlib import Path

import pytest

from app.domains.assembly.attribution import branch_evidence
from app.domains.assembly.constants import HIFIASM_ONT_METHOD
from app.domains.assembly.quality import quality_markdown, tool_quality
from app.reports.assembly_comparison import RunEvidence, _read_run, compare_evidence
from app.schemas.artifacts import ASSEMBLY_DRAFT_ASSEMBLY
from app.stages.assembly.parameters.audit import bound_minimum, parameter_effects
from app.stages.assembly.parameters.catalog import load_parameter_catalog
from app.stages.sequence_changes import sequence_changes, sequence_inventory
from app.storage.ledger import Ledger
from tests import test_assembly_dedup as fixtures

VERSION = "0.25.0-r726"


def _inputs():
    catalog = load_parameter_catalog(HIFIASM_ONT_METHOD)
    values = {
        "low_heterozygosity_mode": True,
        "purge_level": 1,
        "read_length_cutoff": 10000,
        "score_cutoff": 10,
    }
    applications = {
        name: catalog.parameters[name].application.model_dump() for name in values
    }
    basis = {
        "shortest_read_bp": 122878,
        "versions": {
            name: {
                VERSION: catalog.parameters[name].version_evidence[VERSION].model_dump()
            }
            for name in values
        },
    }
    return (
        {
            "l2_approved": values,
            "effective_parameters": dict(values),
            "applications": applications,
        },
        [
            "hifiasm",
            "--ont",
            "--low-het",
            "-l",
            "1",
            "--rl-cut",
            "10000",
            "--sc-cut",
            "10",
        ],
        basis,
    )


def test_four_explicit_flags_only_confirm_one_configuration_change():
    sources, argv, basis = _inputs()
    rows = parameter_effects(sources, argv, basis, VERSION)
    assert {row["flag"]: row["status"] for row in rows} == {
        "--low-het": "implementation_uncertain",
        "-l": "effective_change",
        "--rl-cut": "data_noop",
        "--sc-cut": "explicit_default",
    }
    assert rows[1]["default"] == 3
    assert rows[3]["default"] == 10
    assert sources["effective_parameters"] == sources["l2_approved"]
    assert parameter_effects({}, argv, basis, VERSION) == []


@pytest.mark.parametrize("version", [None, "0.25.0", "0.25.0-r725"])
def test_versions_are_exact(version):
    rows = parameter_effects(*_inputs(), version)
    assert {r["status"] for r in rows} == {"unknown"}


def test_require_positive_evidence_for_every_classification():
    sources, argv, basis = _inputs()
    basis["versions"]["low_heterozygosity_mode"][VERSION]["behavior"] = "unsupported"
    basis["shortest_read_bp"] = None
    argv[4] = "2"
    argv.extend(["--sc-cut", "10"])
    rows = parameter_effects(sources, argv, basis, VERSION)
    assert [r["status"] for r in rows] == [
        "unsupported",
        "unknown",
        "unknown",
        "unknown",
    ]
    assert not rows[1]["emitted"]
    assert not rows[3]["emitted"]
    assert all(
        row["status"] == "unknown"
        for row in parameter_effects(sources, [], {}, VERSION)
    )


def test_qc_minimum_is_bound_to_the_matching_read_set_only():
    qc = {"summary": {"min_len": 122878}, "raw_long_reads_paths": ["a", "b"]}
    assert bound_minimum(qc, ["b", "a"]) == 122878
    assert bound_minimum(qc, ["a"]) is None
    assert bound_minimum(qc, ["a", "a"]) is None
    assert bound_minimum({}, ["b", "a"]) is None
    qc.update(read_set="post_filter", filtered_long_reads_paths=["c"])
    assert bound_minimum(qc, ["b", "a"]) is None
    assert bound_minimum(qc, ["c"]) == 122878


@pytest.mark.parametrize(
    "line",
    [
        "# WARNING 169 of 1010 Complete BUSCOs contain internal stop codons",
        "169 / 1010 complete markers have internal stop codons",
        "169\tComplete BUSCOs with internal stop codons",
    ],
)
def test_stop_codon_warning_preserves_original_and_complete_denominator(tmp_path, line):
    path = tmp_path / "short_summary.txt"
    path.write_text(f"C:99.7%,n:1013\n{line}\n")
    quality = tool_quality(
        "busco",
        {"summary": path},
        candidate_id="raw",
        attempt_id="a",
        complete_buscos=1010,
    )
    assert quality["execution_status"] == "success"
    assert quality["quality_status"] == "warning"
    assert quality["warnings"] == [
        {
            "code": "busco_internal_stop_codons",
            "text": line,
            "source_ref": "summary",
            "numerator": 169,
            "denominator": 1010,
        }
    ]
    assert "169/1010" in "\n".join(quality_markdown([quality]))


def test_warning_absence_missing_and_explicit_zero(tmp_path):
    path = tmp_path / "missing"

    def check():
        return tool_quality(
            "busco", {"summary": path}, candidate_id="a", attempt_id="b"
        )

    assert check()["quality_status"] == "unknown"
    path.write_text("")
    assert check()["quality_status"] == "unknown"
    path.write_text("0 of 100 Complete BUSCOs contain internal stop codons\n")
    assert check()["quality_status"] == "no_known_warning"
    path.write_text("WARNING internal stop codons detected\n")
    assert check()["warnings"][0]["numerator"] is None


def test_offline_changes_include_all_renames_edits_and_copies(tmp_path):
    before, after = tmp_path / "raw.fa", tmp_path / "purged.fa"
    before.write_text(">a\nAAAA\n>b\nAAAA\n>c\nCCC\n>d\nT\n")
    after.write_text(">c\nGGG\n>new_name\naa\naa\n")
    delta = sequence_changes(sequence_inventory(before), sequence_inventory(after))
    assert (delta["before_bp"], delta["after_bp"], delta["delta_bp"]) == (12, 7, -5)
    assert delta["removed"]["count"] == 3
    assert delta["removed"]["bases_bp"] == 8
    assert len(delta["removed"]["sequences"]) == 3
    assert not delta["removed"]["truncated"]
    assert delta["removed"]["sequences"][0]["copies"] == 1
    assert delta["added"]["bases_bp"] == 3
    assert delta["added"]["sequences"][0]["source_ids"] == ["c"]


def test_same_primary_record_removed_only_from_baseline():
    common = {(100, "same"): ["one"]}
    baseline = {**common, (2155572, "identical"): ["two"]}
    advisor = {**common, (2155572, "identical"): ["renamed"], (250, "other"): ["other"]}
    report = compare_evidence(
        RunEvidence({}, baseline, common), RunEvidence({}, advisor, advisor)
    )
    assert report["primary"]["delta_bp"] == 250
    assert report["final"]["delta_bp"] == 2155822
    assert report["postprocessing_delta_bp"] == 2155572
    [retention] = report["different_retention"]
    assert retention["left_final_ids"] == []
    assert retention["right_final_ids"] == ["renamed"]
    assert report["conclusion"] == "descriptive_only"
    missing = compare_evidence(
        RunEvidence({}, None, common), RunEvidence({}, advisor, advisor)
    )
    assert missing["postprocessing_delta_bp"] is None
    assert missing["different_retention"] is None


def test_coverage_binds_output_identity_even_for_repeated_candidate_names():
    records = [
        {
            "artifact_id": key,
            "artifact_type": ASSEMBLY_DRAFT_ASSEMBLY,
            "path_ref": key,
            "stage": "assembly",
            "method_id": "method",
        }
        for key in ("original", "retry")
    ]
    reviews = [
        {
            "artifact_id": "original",
            "candidate_id": "same",
            "signals": {"failed": ["busco"]},
        }
    ]
    data = branch_evidence(
        records, reviews, delivery={"primary_output_ref": {"artifact_id": "retry"}}
    )
    first, second = data["branches"]
    assert first["reviews"] == reviews and not first["is_final_delivery"]
    assert not second["reviews"] and second["is_final_delivery"]


def test_comparison_requires_verified_terminal_delivery(tmp_path, capsys):
    import json

    from app.entrypoints.run import main

    fixture = fixtures.AssemblyDedupStageTests()
    state = fixture._state(str(tmp_path))
    draft = tmp_path / "draft.fa"
    draft.write_text(">a\nACGT\n")
    bundle, primary = fixture._publish_candidate(
        state,
        candidate_id="raw",
        method_name="assembly.candidate.flye",
        draft=draft,
        member_id="member",
    )
    run = Path(state["data_dir"])
    ledger = Ledger(run)
    ledger.create_session("s1", state["input_manifest_ref"])
    ledger.record_resource_delivered(
        "s1",
        stage="assembly",
        workflow_step_id="step-001-assembly",
        resource_type="assembly",
        delivery_mode="materialized",
        candidate_bundle_ref=bundle,
        primary_output_ref=primary,
    )
    ledger.record_stage_completed(
        "s1", "assembly", workflow_step_id="step-001-assembly"
    )
    with pytest.raises(ValueError, match="no verified"):
        _read_run(run)
    ledger.record_session_terminal("s1", outcome="completed", stage="assembly")
    completed = _read_run(run)
    assert completed.primary == completed.final
    assert completed.summary["primary_ref"] == primary["path_ref"]
    command = ["compare-assemblies", str(run), str(run)]
    capsys.readouterr()
    assert main(command) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["final"]["delta_bp"] == report["primary"]["delta_bp"] == 0
    (run / primary["path_ref"]).write_text(">changed\nAGCT\n")
    assert main(command) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_evidence"
    with pytest.raises(ValueError, match="no verified"):
        _read_run(run)
