"""Offline regressions for ONT report evidence, with synthetic inputs and logs."""

import pytest

from app.domains.assembly.constants import HIFIASM_ONT_METHOD
from app.domains.assembly.quality import quality_markdown, tool_quality
from app.stages.assembly.parameters.audit import bound_minimum, parameter_effects
from app.stages.assembly.parameters.catalog import load_parameter_catalog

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
