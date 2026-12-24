"""Offline Survey to parameter request and execution regressions."""

import json
from unittest.mock import patch

import pytest

from app.domains.assembly.constants import HIFIASM_ONT_METHOD
from app.domains.assembly.material_query import build_material_query
from app.domains.genome_size import resolve_genome_size
from app.llm.parameters.assembly.prompt import render_assembly_parameter_messages
from app.llm.parameters.assembly.request import build_parameter_request_dto
from app.schemas.parameter_recommendation import (
    AssemblyRecommendationContext,
    RecommendationInputSnapshotV3,
)
from app.stages.assembly.command_builder import (
    ParameterCommandError,
    render_assembly_cli,
    resolve_assembly_parameters,
)
from app.stages.assembly.parameters.basis import build_parameter_basis_snapshot
from app.stages.assembly.parameters.catalog import load_parameter_catalog
from app.stages.genome_survey.nodes import (
    commit_genome_survey,
    resolve_survey_inputs,
    select_survey_mode,
    write_full_survey_result,
)
from app.stages.genome_survey.summary import parse_genomescope_summary
from tests import test_genome_survey as fixtures
from tests.test_parameter_recommendation_v3_contract import _ref


@pytest.mark.parametrize(
    "raw,point",
    [
        ("0%", 0),
        ("0%   0%", 0),
        ("0.12%   0.18%", None),
        ("0%   100%", None),
        ("", None),
        ("100%   0%", None),
        ("101%", None),
    ],
)
def test_heterozygosity_is_not_its_lower_bound(tmp_path, raw, point):
    path = tmp_path / "summary.txt"
    path.write_text("Genome Haploid Length  500 bp\nHeterozygous (ab)  " + raw + "\n")
    parsed = parse_genomescope_summary(path)
    assert parsed.estimates["heterozygosity"] == point
    if raw == "0.12%   0.18%":
        assert parsed.intervals["heterozygosity"]["upper"] == pytest.approx(0.0018)
    if raw == "0%   100%":
        assert "heterozygosity_uninformative" in parsed.notes


def survey_state(
    tmp_path,
    *,
    het="0%  100%",
    fit="76.8893%  86.4479%",
    roles=("target",),
    prior=None,
    expert=False,
):
    helper = fixtures.GenomeSurveyStageTests()
    assets = []
    for i, role in enumerate(roles):
        path = tmp_path / f"reads{i}.fq"
        path.write_text("@r1\nACGT\n+\n!!!!\n")
        assets.append(
            dict(
                asset_id=f"read-{i}",
                asset_type="raw_short_dna_reads",
                path=str(path),
                sample_id="shared",
                metadata={
                    "sample_role": role,
                    "manifest_entry_ordinal": i,
                    "individual_id": "one",
                },
            )
        )
    registry = helper._write_registry(str(tmp_path), assets=assets)
    state = helper._state(str(tmp_path), str(registry))
    state["shared_parameters"] = {
        "read_type": "ont_raw",
        "species_facts": {"ploidy": 2},
    }
    if prior:
        state["shared_parameters"]["estimated_genome_size"] = prior
    state.update(resolve_survey_inputs(state))
    state.update(select_survey_mode(state))
    path = tmp_path / "summary.txt"
    path.write_text(
        "property  min  max\nGenome Haploid Length  54,813,940 bp  55,060,234 bp\n"
        f"Heterozygous (ab)  {het}\nModel Fit  {fit}\n"
    )
    state["stage_outputs"]["genome_survey"].update(
        status="genomescope_collected",
        expert_review=expert,
        genomescope_summary_ref=str(path),
        survey_parameters={"kmer_size": 21, "ploidy": 2},
    )
    state.update(write_full_survey_result(state))
    state.update(commit_genome_survey(state))
    state["workflow_steps"][0]["stage"] = "read_qc"
    state["stage_outputs"]["read_qc"] = {
        "summary": {"min_len": 122878, "max_len": 492997, "total_bases": 10000066558},
        "input_member_platforms": ["ont"],
        "raw_long_reads_paths": ["ont.fq"],
    }
    return state


def project(state, l2):
    query = build_material_query(state, {"ont_reads_ref": "ont.fq"})
    ctx = AssemblyRecommendationContext(
        stage="assembly",
        assembly_route="ont",
        read_type="ont_raw",
        target_level="draft",
    )
    snap = RecommendationInputSnapshotV3(
        schema_version=3,
        method_id=HIFIASM_ONT_METHOD,
        task="recommend_initial",
        facts=query["facts"],
        stage_context=ctx,
        dependency_refs={
            "fact_source_refs": {
                "read_qc_summary": _ref("qc"),
                "genome_survey_result": _ref("survey"),
            }
        },
    )
    catalog = load_parameter_catalog(HIFIASM_ONT_METHOD)
    args = dict(
        method_id=HIFIASM_ONT_METHOD, catalog=catalog, facts=snap.facts, context=ctx
    )
    basis = build_parameter_basis_snapshot(**args, material_query=query)
    dto = build_parameter_request_dto(
        **args, task="recommend_initial", basis_snapshot=basis
    )
    request = json.loads(render_assembly_parameter_messages(dto)[1]["content"])
    resolved = resolve_assembly_parameters(
        catalog=catalog,
        l0_executor_values={
            "assembly_output_prefix": "draft",
            "assembly_input_reads": ["ont.fq"],
        },
        snapshot=snap,
        approved_l2=l2,
    )
    return query, request, render_assembly_cli(catalog, resolved)


def test_uninformative_survey_is_withheld_from_both_policies(tmp_path):
    state = survey_state(tmp_path)
    survey = state["stage_outputs"]["genome_survey"]
    assert resolve_genome_size(state) is None
    assert survey["confidence"] == "low" and survey["genome_size_prior"] is None
    artifact = json.loads(open(survey["result_artifact_ref"]).read())
    assert artifact["survey_assessment"] == survey["survey_assessment"]
    query, request, argv = project(state, {})
    assert "--hg-size" not in argv
    assert not {"genome_size", "heterozygosity", "coverage"}.intersection(
        o["name"] for o in query["observations"]
    )
    facts = request["facts"]
    assert facts["reads"]["shortest_read"] == {"value": 122878, "unit": "bp"}
    assert facts["reads"]["origin"] == {"producer": "read_qc", "kind": "measured"}
    assert "raw_coverage" not in facts["sequencing"]
    g = facts["genome"]
    assert "effective_genome_size" not in g and "heterozygosity" not in g
    assessment = g["survey_assessment"]
    assert assessment["validation"] == "review_required"
    assert assessment["intervals"]["genome_size"]["upper"] == 55060234
    assert assessment["model_fit"]["all"] == pytest.approx(0.768893)
    assert assessment["model_fit"]["full"] == pytest.approx(0.864479)
    updated, advisor, argv2 = project(state, {"purge_level": 1})
    assert query == updated and request == advisor
    assert "--hg-size" not in argv2 and "-l" in argv2


def test_model_can_review_survey_inputs_but_cannot_invent_a_size(tmp_path):
    state = survey_state(tmp_path, roles=("maternal", "paternal", "F1", "untrusted"))
    _, request, _ = project(state, {})
    assessment = request["facts"]["genome"]["survey_assessment"]
    assert assessment["input_family"] == "short_reads"
    assert assessment["sample_roles"] == [
        "maternal",
        "offspring",
        "paternal",
        "unknown",
    ]
    assert "sample_role_conflict" in assessment["warnings"]
    assert assessment["model_ploidy"] == 2 and assessment["kmer_size"] == 21
    assert "untrusted" not in json.dumps(request)
    assert "hg_size" not in request["adjustable_parameters"]
    assert "--hg-size" not in request["method_decision"]["fixed_options"]
    with pytest.raises(ParameterCommandError, match="hg_size.*not cataloged as L2"):
        project(state, {"hg_size": "200m"})


@pytest.mark.parametrize("prior", [None, 80000000])
def test_expert_estimate_reaches_execution_but_preserves_operator_prior(
    tmp_path, prior
):
    with patch("app.llm.recommender.build_chat_model") as factory:
        factory.return_value.invoke.return_value = json.dumps(
            {"genome_size_bp": 56_000_000, "reason": "Private explanation 999999999."}
        )
        state = survey_state(
            tmp_path, het="0.12%  0.18%", fit="92%  98%", prior=prior, expert=True
        )
    _, request, argv = project(state, {"purge_level": 1})
    genome = request["facts"]["genome"]
    size = prior or 56_000_000
    assert genome["effective_genome_size"]["value"] == size
    assert resolve_genome_size(state)["value_bp"] == size
    assert "999999999" not in json.dumps(request)
    assert argv[argv.index("--n-hap") + 1] == "2"
    assert argv[argv.index("-l") + 1] == "1"
    fixed = request["method_decision"]["fixed_options"]
    assert fixed["--hg-size"] == ("80m" if prior else "56m")
    assert argv[argv.index("--hg-size") + 1] == fixed["--hg-size"]
    assert request["facts"]["sequencing"]["raw_coverage"]["value"] == pytest.approx(
        10000066558 / size
    )


def test_empty_expert_result_cannot_silently_drop_size(tmp_path):
    with patch("app.llm.recommender.build_chat_model") as factory:
        factory.return_value.invoke.return_value = '{"reason":"uncertain"}'
        state = survey_state(tmp_path, het="0.12%  0.18%", expert=True)
    out = state["stage_outputs"]["genome_survey"]
    assert out["status"] == "failed"
    assert out["reason"] == "survey_expert_size_unavailable"
    assert out["estimates"]["genome_size"] is None


@pytest.mark.parametrize(
    "roles,fit,prior,expected",
    [
        (("maternal", "paternal", "F1"), "90%  96%", None, None),
        (("mixed",), "90%  96%", None, None),
        (("target", "target"), "90%  96%", None, 54937087),
        (("target",), "0%  20%", None, None),
        (("target",), "90%  96%", None, 54937087),
        (("target",), "0%  20%", 80000000, 80000000),
    ],
)
def test_validation_and_explicit_prior_are_independent(
    tmp_path, roles, fit, prior, expected
):
    state = survey_state(
        tmp_path, roles=roles, fit=fit, het="0.12%  0.18%", prior=prior
    )
    resolved = resolve_genome_size(state)
    assert (resolved["value_bp"] if resolved else None) == expected
    survey = state["stage_outputs"]["genome_survey"]
    payload = json.loads(open(survey["result_artifact_ref"]).read())
    assert [x["sample_role"] for x in payload["metadata"]["input_members"]] == list(
        roles
    )
    assert survey["measured_estimates"]["genome_size"] is None
    assert survey["genome_size_source"] == (
        "provided" if prior else "survey" if expected else None
    )
    for l2 in ({}, {"purge_level": 1}):
        _, request, argv = project(state, l2)
        genome = request["facts"]["genome"]
        assert genome.get("effective_genome_size", {}).get("value") == expected
        assert ("--hg-size" in argv) == bool(expected)
        assert argv[argv.index("--n-hap") + 1] == "2"
        if expected and not prior:
            assert genome["effective_genome_size"]["origin"]["kind"] == "derived"
            assert (
                request["method_decision"]["fixed_options"]["--hg-size"]
                == argv[argv.index("--hg-size") + 1]
            )
