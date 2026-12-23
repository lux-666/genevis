"""Offline Survey Expert fixtures. No provider, search service or real tools."""

import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from app.control.inspection import inspect_session
from app.control.stage_seeds import stage_seeds_from_run_config
from app.domains.genome_size import resolve_genome_size
from app.entrypoints.ask_interactive import _edit_draft_stage
from app.entrypoints.ask_planner import build_run_config_payload, build_run_plan_summary
from app.entrypoints.draft import draft_summary
from app.entrypoints.tui import _apply_llm_plan_draft
from app.execution.run_readiness import required_llm_output_methods
from app.schemas.ask_plan import AskPlanState
from app.schemas.run_config import RunConfig
from app.stages.genome_survey.builder import build_stage
from app.stages.genome_survey.diagnostics import histogram_peaks, model_parameters
from app.stages.genome_survey.expert import review_survey
from app.stages.genome_survey.summary import GenomeScopeSummary, assess_summary
from app.storage.artifacts import resolve_artifact_ref
from tests import test_genome_survey as fixtures

MODEL = """Formula: y ~ ...
Parameters:
         Estimate Std. Error t value Pr(>|t|)
r1      1.949e-01  1.316e+02   0.001  0.99
length  4.703e+07  1.718e+09   0.027  0.98
kmercov 1.966e+02  3.0e+00     65.53  0.01
"""
# Synthetic counts reproduce the two reported peak positions, not the raw data.
HIST = "1 9000\n126 12\n127 84\n128 50\n197 80\n198 91\n199 67\n10001 5000\n"
MEASUREMENT = {
    "scientific_name": "Drosophila melanogaster",
    "source": "Huang et al. 2014, DGRP",
    "method": "flow_cytometry",
    "lower_bp": 169700000,
    "upper_bp": 192800000,
}
MODEL_FACTORY = "app.llm.recommender.build_chat_model"


def opinion(verdict="questionable", candidate=None):
    return dict(
        verdict=verdict,
        candidate_id=candidate,
        reason="复核拟合与取样。",
        missing_evidence=[],
    )


def survey_config(mode="advisor"):
    config = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": stage, "allow_local_execution": True}
                for stage in ("genome_survey", "assembly")
            ],
            "shared_parameters": {
                "species_facts": {
                    "scientific_name": MEASUREMENT["scientific_name"],
                    "ploidy": 2,
                }
            },
            "genome_survey": {
                "expert_review": True,
                "survey_parameters": {"kmer_size": 21, "hash_size": "1M"},
                "size_evidence": [
                    MEASUREMENT,
                    {
                        **MEASUREMENT,
                        "scientific_name": "Other species",
                        "source": "excluded",
                    },
                ],
            },
            "assembly": {"parameter_advisor": mode},
        }
    )
    return stage_seeds_from_run_config(config, shared_parameters=None)


def test_real_stage_preserves_fit_and_selects_only_a_local_hypothesis(tmp_path):
    helper = fixtures.GenomeSurveyStageTests()
    assets = []
    for role in ("maternal", "paternal", "F1"):
        path = tmp_path / f"{role}.fq"
        path.write_text("@r\nACGT\n+\n!!!!\n")
        assets.append(
            dict(
                asset_id=role,
                path=str(path),
                asset_type="raw_short_dna_reads",
                metadata={"sample_role": role},
                platform="illumina",
            )
        )
    registry = helper._write_registry(str(tmp_path), assets=assets)
    state = helper._state(str(tmp_path), str(registry))
    bin_dir = helper._fake_survey_bin(str(tmp_path))
    jf = bin_dir / "jellyfish"
    jf.write_text(jf.read_text().replace(r"1\t10\n2\t5\n", HIST))
    gs = bin_dir / "genomescope.R"
    with gs.open("a") as script:
        script.write("""cat > "$outdir/summary.txt" <<'EOF'
Genome Haploid Length 54,813,940 bp 55,060,234 bp
Heterozygous (ab) 0% 100%
Model Fit 76.8893% 86.4479%
EOF
""")
        script.write("cat > \"$outdir/model.txt\" <<'EOF'\n" + MODEL + "EOF\n")
    seeds = survey_config()
    state["stage_seeds"] = seeds
    state["stage_outputs"] = {
        "genome_survey": {
            **seeds["genome_survey"],
            "execution_mode": "local",
            "env": {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        }
    }
    state["shared_parameters"] = {
        "species_facts": {
            "scientific_name": MEASUREMENT["scientific_name"],
            "ploidy": 2,
        }
    }
    model = Mock()
    model.invoke.return_value = json.dumps(opinion(candidate="measurement_1"))
    with patch(MODEL_FACTORY, return_value=model):
        output = build_stage().invoke(state)
    model.invoke.assert_called_once()
    messages = model.invoke.call_args.args[0]
    evidence = json.loads(messages[1]["content"])
    assert "GenomeScope 1" in messages[0]["content"]
    assert evidence["survey"]["producer"] == "genomescope1"
    assert evidence["read_counts_source"] == "seqkit"
    assert evidence["count_audit"]["mean_read_length_bp"] == 40
    assert evidence["count_audit"]["model_full_depth"] == 393.2
    assert evidence["count_audit"]["jellyfish_total"] == 20
    assert evidence["count_audit"]["expected_windows_approx"] == 20
    assert evidence["long_read_comparisons"] == {}
    assert "excluded" not in str(messages) and str(tmp_path) not in str(messages)
    assert set(evidence["candidates"]) == {"peak_127", "peak_198", "measurement_1"}
    assert evidence["model_parameters"]["r1"]["std_error"] == 131.6
    assert evidence["model_parameters"]["kmercov"]["estimate"] == 196.6
    assert evidence["model_parameters"]["length"]["std_error"] == 1718000000
    assert evidence["survey"]["sample_roles"] == ["maternal", "offspring", "paternal"]
    assert evidence["measured"]["heterozygosity"] is None
    assert "validation" not in evidence["survey"]
    assert "model_length_unstable" not in str(messages)
    assert resolve_genome_size(output) is None
    survey = output["stage_outputs"]["genome_survey"]
    assert "model_length_unstable" in survey["notes"]
    assert survey["survey_assessment"]["expert_verdict"] == "questionable"
    payload = json.loads(Path(survey["result_artifact_ref"]).read_text())
    review = payload["metadata"]["expert_review"]
    assert review["advisory_candidate"]["lower_bp"] == 169700000
    assert review["ref"] == survey["expert_review_ref"]
    saved = resolve_artifact_ref(output["data_dir"], "s1", review["ref"])
    assert str(saved) in survey["artifact_refs"]
    assert json.loads(saved.read_text())["messages"] == messages
    inspected = inspect_session("s1", output["data_dir"])
    refs = {
        r["artifact_type"]: r["path_ref"]
        for r in inspected["latest_relevant_artifacts"]
    }
    assert refs["genome_survey.expert_review"] == review["ref"]["path_ref"]
    decision = next(
        r["provenance"]
        for r in inspected["latest_relevant_artifacts"]
        if r["artifact_type"] == "genome_survey_result"
    )
    assert decision["expert_status"] == "reviewed"
    assert decision["expert_verdict"] == "questionable"
    assert decision["decision_reason"] == "withheld"
    assert decision["validation"] == "review_required"
    assert Path(output["data_dir"]) / refs["genome_survey_result"] == Path(
        survey["result_artifact_ref"]
    )
    assert (
        resolve_artifact_ref(
            output["data_dir"], "s1", survey["genomescope_model_ref"]
        ).read_text()
        == MODEL
    )


@pytest.mark.parametrize(
    "reply,validation,status",
    [
        (opinion(), "review_required", "reviewed"),
        (opinion("insufficient"), "review_required", "reviewed"),
        (opinion("supported"), "usable", "reviewed"),
        (opinion(candidate="invented"), "usable", "unavailable"),
        ({**opinion(), "genome_size": 180000000}, "usable", "unavailable"),
        ("malformed", "usable", "unavailable"),
    ],
)
def test_replays_once_and_never_executes_a_candidate(
    tmp_path, reply, validation, status
):
    state = fixtures.GenomeSurveyStageTests()._state(str(tmp_path), None)
    seed = survey_config()["genome_survey"]
    summary = GenomeScopeSummary(estimates={"genome_size": 123})
    model = Mock()
    model.invoke.return_value = json.dumps(reply)
    with patch(MODEL_FACTORY, return_value=model):
        for _ in range(2):
            assessment, _ = assess_summary(summary, [], provided=None)
            review = review_survey(state, seed, summary, assessment, {})
            assert review["status"] == status
            assert assessment["validation"] == validation
            assert review.get("advisory_candidate") is None
        with pytest.raises(ValueError, match="evidence or prompt changed"):
            review_survey(
                state, seed, summary, assessment, {"length": {"estimate": 456}}
            )
    model.invoke.assert_called_once()


def test_review_disabled_or_baseline_never_calls_provider(tmp_path):
    state = fixtures.GenomeSurveyStageTests()._state(str(tmp_path), None)
    summary = GenomeScopeSummary(estimates={"genome_size": 123})
    assessment, _ = assess_summary(summary, [], provided=None)
    with patch(MODEL_FACTORY) as factory:
        assert review_survey(state, {}, summary, assessment, {})["status"] == "disabled"
        state["stage_seeds"] = survey_config("deterministic_baseline")
        seed = state["stage_seeds"]["genome_survey"]
        assert (
            review_survey(state, seed, summary, assessment, {})["status"]
            == "deterministic_baseline"
        )
    factory.assert_not_called()


def test_interactive_review_survives_planning_and_obeys_ploidy(tmp_path):
    plan = AskPlanState(
        session_id="s1",
        data_dir=str(tmp_path),
        entry_request={},
        manifest_ref=str(tmp_path / "manifest.yaml"),
    )
    payload = {
        "selected_stage_occurrences": [
            {"stage": "genome_survey", "allow_local_execution": True}
        ],
        "stage_parameters": {"genome_survey": {"expert_review": True}},
    }
    enabled = _apply_llm_plan_draft(plan, payload)
    config = RunConfig.model_validate(build_run_config_payload(enabled))
    assert config.survey_expert_enabled()
    assert stage_seeds_from_run_config(config, shared_parameters=None)["genome_survey"][
        "expert_review"
    ]
    with patch("builtins.input", side_effect=["e", "b"]):
        disabled = _edit_draft_stage(enabled, 0)
    assert not RunConfig.model_validate(
        build_run_config_payload(disabled)
    ).survey_expert_enabled()
    with patch("builtins.input", side_effect=["e", "b"]):
        restored = _edit_draft_stage(disabled, 0)
    assert build_run_config_payload(restored) == build_run_config_payload(enabled)
    polyploid = _apply_llm_plan_draft(
        plan, {**payload, "shared_parameters": {"species_facts": {"ploidy": 4}}}
    )
    config = RunConfig.model_validate(build_run_config_payload(polyploid))
    assert not config.survey_expert_enabled()
    assert required_llm_output_methods(config) == ()
    assert (
        "expert_review"
        not in stage_seeds_from_run_config(config, shared_parameters=None)[
            "genome_survey"
        ]
    )
    assert "expert_review will be skipped" in str(
        build_run_plan_summary(polyploid)["warnings"]
    )
    for invalid in ({"expert_review": "true"}, {"size_evidence": [MEASUREMENT]}):
        with pytest.raises(ValueError):
            _apply_llm_plan_draft(
                plan, {**payload, "stage_parameters": {"genome_survey": invalid}}
            )


@pytest.mark.parametrize(
    "enabled,local,baseline,expected",
    [
        (True, True, False, ("prompt_json",)),
        (False, True, False, ()),
        (True, False, False, ()),
        (True, True, True, ()),
    ],
)
def test_expert_preflight_matches_execution_seed(enabled, local, baseline, expected):
    stages = [{"stage": "genome_survey", "allow_local_execution": local}]
    if baseline:
        stages.append({"stage": "assembly", "allow_local_execution": True})
    config = RunConfig.model_validate(
        {
            "requested_stages": stages,
            "genome_survey": {
                "survey_parameters": {"kmer_size": 21, "hash_size": "1G"},
                "expert_review": enabled,
            },
            "assembly": {
                "method_route_advisor": "deterministic_baseline",
                "parameter_advisor": "deterministic_baseline",
            }
            if baseline
            else None,
        }
    )
    assert draft_summary(config)["survey_expert_enabled"] == bool(expected)
    assert required_llm_output_methods(config) == expected
    seed = stage_seeds_from_run_config(config, shared_parameters=None)["genome_survey"]
    assert bool(seed.get("expert_review")) == bool(expected)


@pytest.mark.parametrize(
    "verdict,provided,reason",
    [
        ("supported", None, "withheld"),
        ("questionable", 987, "provided_prior"),
    ],
)
def test_no_model_vote_bypasses_rules_or_explicit_prior(
    tmp_path, verdict, provided, reason
):
    state = fixtures.GenomeSurveyStageTests()._state(str(tmp_path), None)
    summary = GenomeScopeSummary(estimates={"genome_size": 123})
    assessment, _ = assess_summary(
        summary, ["mixed_sample"] if not provided else [], provided=provided
    )
    with patch(MODEL_FACTORY) as factory:
        factory.return_value.invoke.return_value = json.dumps(opinion(verdict))
        review_survey(state, {"expert_review": True}, summary, assessment, {})
    assert assessment["validation"] == "review_required"
    assert assessment["decision_reason"] == reason


def test_parameter_and_peak_diagnostics_fail_closed(tmp_path):
    path = tmp_path / "data"
    path.write_text("length 3 4\n Estimate Std. Error\nlength 400 NA\n")
    assert "model_length_unparsed" in model_parameters(path)[1]
    path.write_text("Estimate Std. Error\nr1 0 0.0001\nlength 400 401\n")
    assert model_parameters(path)[1] == ["model_length_unstable"]
    path.write_text("1 50\n2 40\n3 10\n4 110\n")
    assert histogram_peaks(path) == []
    path.write_text("1 20\n2 10\ncorrupt\n")
    assert histogram_peaks(path) == []
