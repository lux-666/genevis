"""Contract tests for the upstream GenomeScope 1 interface, without R or a tool env."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from app.control.stage_seeds import stage_seeds_from_run_config
from app.domains.genome_size import resolve_genome_size
from app.schemas.run_config import RunConfig
from app.stages.genome_survey.builder import build_stage
from app.stages.genome_survey.diagnostics import count_audit, histogram_bins
from tests import test_genome_survey as fixtures
from tests.test_survey_expert import MODEL_FACTORY, opinion


def survey_input(tmp_path, *, ploidy=2):
    helper = fixtures.GenomeSurveyStageTests()
    reads = tmp_path / "sample R1.fq"
    reads.write_text("@read\n" + "A" * 150 + "\n+\n" + "I" * 150 + "\n")
    registry = helper._write_registry(
        str(tmp_path),
        assets=[
            {
                "asset_id": "sample",
                "asset_type": "raw_short_dna_reads",
                "path": str(reads),
                "platform": "illumina",
                "metadata": {"sample_role": "target", "individual_id": "one"},
            }
        ],
    )
    state = helper._state(str(tmp_path), str(registry))
    tools = helper._fake_survey_bin(str(tmp_path))
    state["stage_outputs"] = {
        "genome_survey": {
            "execution_mode": "local",
            "env": {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"},
            "survey_parameters": {
                "kmer_size": 21,
                "hash_size": "1M",
                "threads": 1,
                "ploidy": ploidy,
            },
        }
    }
    return state, tools


@pytest.mark.parametrize("expert", [False, True])
@pytest.mark.parametrize(
    "kcov,loss,warning",
    [
        (136.5, 0, None),
        (273, 0, "ambiguous_genomescope_peaks"),
        (136.5, 12_000_000_000, "histogram_mass_loss"),
    ],
)
def test_survey_gates_on_observed_peaks_and_database_total(
    tmp_path, kcov, loss, warning, expert
):
    state, tools = survey_input(tmp_path)
    # Reproduce a weak 140x mode, a dominant 273x mode and a high-copy tail.
    bins = {
        139: 800000,
        140: 1000000,
        141: 850000,
        272: 2800000,
        273: 3200000,
        274: 2900000,
        1000001: 6000,
    }
    total = 130 * 100_000_000
    bins[1] = total - sum(x * n for x, n in bins.items())
    hist = "".join(f"{x} {n}\n" for x, n in sorted(bins.items()))
    (tools / "seqkit").write_text(
        "#!/bin/sh\necho 'file\tnum_seqs\tsum_len\nreads\t100000000\t15000000000'\n"
    )
    jellyfish = tools / "jellyfish"
    jellyfish.write_text(
        jellyfish.read_text()
        .replace("Total: 20", f"Total: {total + loss}")
        .replace(r"1\t10\n2\t5\n", hist)
    )
    (tools / "genomescope.R").write_text(
        """#!/bin/sh
test "$#" -eq 5 && test "$2" = 21 && test "$3" = 150 && test "$5" = -1 || exit 10
test "$(tail -1 "$1")" = "1000002 0" || exit 11
cat > "$4/summary.txt" <<'EOF'
GenomeScope version 1.0
Heterozygosity                0.1%              0.2%
Genome Haploid Length         45,000,000 bp     46,000,000 bp
Model Fit                     97%               98%
Read Error Rate               0.2%              0.2%
EOF
"""
        + f"""cat > "$4/model.txt" <<'EOF'
Parameters:
          Estimate Std. Error t value Pr(>|t|)
r         0.0015   0.0001
kmercov   {kcov}   0.01
EOF
"""
    )
    state["stage_outputs"]["genome_survey"]["expert_review"] = expert
    with (
        patch(MODEL_FACTORY) as factory,
        patch(
            "app.stages.genome_survey.diagnostics.histogram_bins", wraps=histogram_bins
        ) as read_hist,
    ):
        factory.return_value.invoke.return_value = json.dumps(opinion(46_000_000))
        result = build_stage().invoke(state)
    read_hist.assert_called_once()
    survey = result["stage_outputs"]["genome_survey"]
    payload = json.loads(Path(survey["result_artifact_ref"]).read_text())
    assert survey["survey_assessment"]["producer"] == "genomescope1"
    audit = payload["metadata"]["count_audit"]
    assert audit["expected_windows_approx"] == audit["histogram_total"] == total
    assert audit["histogram_gap"] == loss
    assert (audit["lower_peak"], audit["dominant_peak"]) == (140, 273)
    assessment = survey["survey_assessment"]
    assert assessment["observed_peaks"] == [
        {"multiplicity": 273, "distinct_kmers": 3200000},
        {"multiplicity": 140, "distinct_kmers": 1000000},
    ]
    assert assessment["lower_to_dominant_height_ratio"] == 0.3125
    if expert:
        model = factory.return_value
        model.invoke.assert_called_once()
        evidence = json.loads(model.invoke.call_args.args[0][1]["content"])
        assert evidence["count_audit"] == audit
        assert set(evidence["candidates"]) == {"peak_140", "peak_273"}
        assert survey["survey_assessment"]["decision_reason"] == "expert_estimate"
    else:
        factory.assert_not_called()
    assert payload["metadata"]["model_parameters"]["r1"]["estimate"] == 0.0015
    if warning:
        assert warning in survey["notes"]
    if expert:
        assert resolve_genome_size(result)["value_bp"] == 46_000_000
    elif warning:
        assert survey["survey_assessment"]["validation"] == "review_required"
        assert resolve_genome_size(result) is None
    else:
        assert survey["genome_size_prior"] == 45_500_000


@pytest.mark.parametrize("prior", [None, 500_000_000])
def test_non_diploid_does_not_run_diploid_model(tmp_path, prior):
    state, tools = survey_input(tmp_path, ploidy=4)
    if prior:
        state["shared_parameters"] = {"estimated_genome_size": prior}
    (tools / "jellyfish").write_text("#!/bin/sh\nexit 42\n")
    result = build_stage().invoke(state)
    survey = result["stage_outputs"]["genome_survey"]
    if prior:
        assert survey["genome_size_prior"] == prior
        assert survey["executed_methods"] == []
        assert "genomescope_requires_diploid_input" in survey["notes"]
    else:
        assert result["last_error"] == "genomescope_requires_diploid_input"


def test_non_diploid_skips_without_survey_parameters_or_explicit_seed_ploidy(tmp_path):
    config = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": "genome_survey", "allow_local_execution": True}
            ],
            "shared_parameters": {"species_facts": {"ploidy": 4}},
        }
    )
    seeds = stage_seeds_from_run_config(config, shared_parameters=None)
    assert seeds["genome_survey"]["survey_parameters"]["ploidy"] == 4

    seeded_root = tmp_path / "seeded"
    seeded_root.mkdir()
    state, tools = survey_input(seeded_root)
    state["shared_parameters"] = {
        "estimated_genome_size": 500_000_000,
        "species_facts": {"ploidy": 4},
    }
    state["stage_outputs"]["genome_survey"] = {
        **seeds["genome_survey"],
        "execution_mode": "local",
        "env": state["stage_outputs"]["genome_survey"]["env"],
    }
    (tools / "jellyfish").write_text("#!/bin/sh\nexit 42\n")
    result = build_stage().invoke(state)
    survey = result["stage_outputs"]["genome_survey"]
    assert survey["status"] == "completed"
    assert survey["genome_size_prior"] == 500_000_000
    assert "genomescope_requires_diploid_input" in survey["notes"]

    # Direct stage calls without survey_parameters.ploidy still honor shared ploidy.
    direct_root = tmp_path / "direct"
    direct_root.mkdir()
    direct, _ = survey_input(direct_root)
    del direct["stage_outputs"]["genome_survey"]["survey_parameters"]["ploidy"]
    direct["shared_parameters"] = {
        "estimated_genome_size": 500_000_000,
        "species_facts": {"ploidy": 4},
    }
    direct_result = build_stage().invoke(direct)
    assert direct_result["stage_outputs"]["genome_survey"]["status"] == "completed"
    assert (
        "genomescope_requires_diploid_input"
        in direct_result["stage_outputs"]["genome_survey"]["notes"]
    )


def test_accounting_separates_windows_and_tail_loss(tmp_path):
    hist, stats = tmp_path / "hist", tmp_path / "stats"
    hist.write_text("1 10000000000\n1000000 100000\n")
    stats.write_text("Total: 112000000000\nMax_count: 2300000\n")
    audit, warnings, peaks = count_audit(
        hist,
        stats,
        depth=273,
        read_counts=(140_000_000_000, 1_400_000_000),
        k=21,
        ploidy=2,
        error_rate=0.003,
    )
    assert peaks == []
    assert audit["mean_read_length_bp"] == 100
    assert audit["window_gap"] == 0
    assert audit["histogram_gap"] == 2_000_000_000
    assert audit["gap_equivalent_bp"] == round(2_000_000_000 / 273)
    assert warnings == ["histogram_mass_loss"]


def test_spectrum_uses_observed_bins_and_excludes_overflow():
    from app.stages.genome_survey.diagnostics import histogram_peaks, summarize_spectrum

    bins = {
        1: 999,
        2: 40,
        3: 20,
        4: 10,
        5: 5,
        10: 3,
        19: 50,
        20: 100,
        21: 55,
        40: 9,
        42: 999,
    }
    spectrum = summarize_spectrum(bins, histogram_peaks(bins), 21)
    assert spectrum["main_depth"] == 20
    assert spectrum["contiguous_half_max_depth_interval"] == [19, 21]
    assert spectrum["min_height_between_2_and_half_depth"] == [10, 3]
    assert spectrum["nearest_2x_window_max"] == [40, 9]
    assert spectrum["singleton_distinct"] == 999
    assert spectrum["distinct_at_depth_2_to_5"] == 75
    assert spectrum["height_over_main_by_depth"] == {"10": 0.03, "20": 1.0, "40": 0.09}
    assert summarize_spectrum({1: 40}, [], 21) is None
