"""Offline Survey graph through the actual Assembly parameter message builder."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from app.domains.assembly.constants import HIFIASM_METHOD, HIFIASM_ONT_METHOD
from app.domains.assembly.material_query import build_material_query
from app.llm.parameters.assembly.prompt import render_assembly_parameter_messages
from app.llm.parameters.assembly.request import build_parameter_request_dto
from app.schemas.parameter_recommendation import CanonicalRecommendationFacts
from app.stages.assembly.parameters.basis import build_parameter_basis_snapshot
from app.stages.assembly.parameters.catalog import load_parameter_catalog
from app.stages.assembly.parameters.context import build_assembly_recommendation_context
from app.stages.genome_survey.builder import build_stage
from app.stages.genome_survey.routing import route_after_genomescope
from tests import test_genome_survey as fixtures
from tests.test_survey_expert import MODEL_FACTORY, opinion


def _state(tmp_path, platforms=("illumina", "pacbio_hifi", "ont"), *, ont_id="one"):
    helper = fixtures.GenomeSurveyStageTests()
    assets = []
    for label in platforms:
        platform = label.split("-")[0]
        path = tmp_path / f"{label}.fq"
        path.write_text("@read\n" + "A" * 40 + "\n+\n" + "I" * 40 + "\n")
        assets.append(
            {
                "asset_id": f"private-{label}",
                "path": str(path),
                "asset_type": "raw_short_dna_reads"
                if platform == "illumina"
                else "raw_long_reads",
                "platform": platform,
                "metadata": {
                    "sample_role": "target",
                    "individual_id": ont_id if platform == "ont" else "one",
                },
            }
        )
    root = str(tmp_path)
    registry = helper._write_registry(root, assets=assets)
    state = helper._state(root, str(registry))
    state["workflow_steps"][2]["allow_local_execution"] = True
    state["stage_seeds"] = {"assembly": {"parameter_advisor": "advisor"}}
    tools = helper._fake_survey_bin(root)
    state["stage_outputs"] = {
        "genome_survey": {
            "execution_mode": "local",
            "env": {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"},
            "survey_parameters": {
                "kmer_size": 21,
                "hash_size": "1M",
                "threads": 1,
                "ploidy": 2,
            },
        }
    }
    (tools / "genomescope.R").write_text("""#!/bin/sh
case "$4" in
  */genomescope_pacbio_hifi/*) size=22222; kcov=32 ;;
  */genomescope_ont/*) size=33333; kcov=19 ;;
  *) size=12345; kcov=137 ;;
esac
cat > "$4/summary.txt" <<EOF
Genome Haploid Length  $size bp
Heterozygosity  0.1%  0.2%
Read Error Rate  0.3%  0.3%
Model Fit  96%  98%
EOF
cat > "$4/model.txt" <<EOF
Estimate Std. Error t value
kmercov $kcov 0.01
EOF
""")
    return state


def _assembly(platform="pacbio_hifi", ultra=False):
    hifi = platform == "pacbio_hifi"
    return {
        "assembly_route": "hifi" if hifi else "ont",
        "target_level": "draft",
        "assembly_selection": {
            "read_type": platform if hifi else "ont_raw",
            "primary_method": HIFIASM_METHOD if hifi else HIFIASM_ONT_METHOD,
            "source": "human",
            "rationale": "confirmed",
        },
        "assembly_input_member_ids": {
            "primary": [f"private-{platform}"],
            "ultralong": ["private-ont"],
        },
        "assembly_input_member_platforms": {
            "primary": [platform],
            "ultralong": ["ont"],
        },
        "ultralong_read_refs": ["ul.fq"] if ultra else [],
        "use_ultralong_ont": ultra,
    }


def _request(result, assembly):
    ctx = build_assembly_recommendation_context(result, assembly_out=assembly)
    query = build_material_query(result, assembly)
    method = assembly["assembly_selection"]["primary_method"]
    args = dict(
        method_id=method,
        context=ctx,
        catalog=load_parameter_catalog(method),
        facts=CanonicalRecommendationFacts.model_validate(query["facts"]),
    )
    basis = build_parameter_basis_snapshot(**args, material_query=query)
    dto = build_parameter_request_dto(
        **args, task="recommend_initial", basis_snapshot=basis
    )
    return json.loads(render_assembly_parameter_messages(dto)[1]["content"])


def test_mixed_reads_use_separate_fits_and_bind_only_confirmed_roles(tmp_path):
    result = build_stage().invoke(_state(tmp_path))
    out = result["stage_outputs"]["genome_survey"]
    assert out["status"] == "completed", out.get("reason")
    assert out["survey_input_family"] == "short_reads"
    assert out["genome_size_prior"] == 12345
    saved = json.loads(Path(out["result_artifact_ref"]).read_text())
    assert saved["metadata"]["long_read_profiles"] == out["long_read_profiles"]
    assert saved["metadata"]["model_parameters"]["kmercov"]["estimate"] == 137
    scripts = list(Path(result["data_dir"]).rglob("run_jellyfish.sh"))
    assert len(scripts) == 3
    for platform in ("pacbio_hifi", "ont", "illumina"):
        (script,) = [
            p.read_text() for p in scripts if f"{platform}.fq" in p.read_text()
        ]
        assert script.count(".fq") == 2  # SeqKit + Jellyfish, exactly one member
    req = _request(result, _assembly(ultra=True))
    profiles = req["assembly_context"]["long_read_profiles"]
    assert profiles["primary"]["model_kcov"] == 32
    assert profiles["primary"]["intervals"]["heterozygosity"]["upper"] == 0.002
    assert profiles["ultralong"]["model_kcov"] == 19
    assert profiles["ultralong"]["read_error_rate"] == 0.003
    assert "private-" not in json.dumps(req)
    assert req["facts"]["genome"]["effective_genome_size"]["value"] == 12345
    assert "22222" not in json.dumps(profiles)
    assert set(
        _request(result, _assembly())["assembly_context"]["long_read_profiles"]
    ) == {"primary"}
    ont = _request(result, _assembly("ont"))["assembly_context"]["long_read_profiles"]
    assert ont["primary"]["model_kcov"] == 19
    stale = _assembly()
    stale["assembly_input_member_ids"]["primary"] = ["different-after-qc"]
    assert "long_read_profiles" not in _request(result, stale)["assembly_context"]


@pytest.mark.parametrize(
    "skip", ["no_assembly", "no_local", "baseline", "later_survey", "no_target"]
)
def test_conditional_edge_skips_unneeded_profiles(tmp_path, skip):
    state = _state(tmp_path)
    state["stage_outputs"]["genome_survey"].update(
        status="genomescope_collected",
        resolved_assets={"long_reads": [{"platform": "ont"}]},
    )
    assert route_after_genomescope(state) == "profiles"
    if skip == "no_assembly":
        state["workflow_steps"] = state["workflow_steps"][:2]
    elif skip == "no_local":
        state["workflow_steps"][2]["allow_local_execution"] = False
    elif skip == "baseline":
        state["stage_seeds"]["assembly"]["parameter_advisor"] = "deterministic_baseline"
    elif skip == "later_survey":
        state["workflow_steps"].insert(2, dict(state["workflow_steps"][1]))
    else:
        state["stage_outputs"]["genome_survey"]["resolved_assets"] = {}
    assert route_after_genomescope(state) == "write_result"


def test_reuse_single_platform_primary(tmp_path):
    result = build_stage().invoke(_state(tmp_path, ("ont",)))
    out = result["stage_outputs"]["genome_survey"]
    assert out["long_read_profiles"]["ont"]["profile"]["model_kcov"] == 137
    assert len(list(Path(result["data_dir"]).rglob("run_jellyfish.sh"))) == 1


@pytest.mark.parametrize("ont", ["usable", "failed", "other_individual"])
def test_expert_uses_only_usable_supplementary_fits_once(tmp_path, ont):
    state = _state(tmp_path, ont_id="two" if ont == "other_individual" else "one")
    state["stage_outputs"]["genome_survey"]["expert_review"] = True
    if ont == "failed":
        tool = tmp_path / "bin" / "genomescope.R"
        tool.write_text(tool.read_text().replace("kcov=19", "exit 9"))
    with patch(MODEL_FACTORY) as factory:
        model = factory.return_value
        model.invoke.return_value = json.dumps(opinion("questionable"))
        result = build_stage().invoke(state)
    model.invoke.assert_called_once()
    messages = model.invoke.call_args.args[0]
    evidence = json.loads(messages[1]["content"])
    assert "private-" not in str(messages) and str(tmp_path) not in str(messages)
    assert evidence["measured"]["genome_size"] == 12345
    assert evidence["count_audit"]["model_full_depth"] == 274
    comparisons = evidence["long_read_comparisons"]
    assert comparisons["pacbio_hifi"]["genome_size_interval"] == {
        "lower": 22222,
        "upper": 22222,
        "unit": "bp",
    }
    assert comparisons["pacbio_hifi"]["model_kcov"] == 32
    assert comparisons["pacbio_hifi"]["overlaps_primary"] is False
    assert "validation" not in str(comparisons) and "warnings" not in str(comparisons)
    if ont != "usable":
        assert "ont" not in comparisons
    else:
        assert comparisons["ont"]["genome_size_interval"]["lower"] == 33333
    out = result["stage_outputs"]["genome_survey"]
    assert out["genome_size_prior"] is None
    assert out["survey_assessment"]["decision_reason"] == "withheld"
    assert "expert_size_intervals" not in out
    assert "22222" not in json.dumps(_request(result, _assembly(ultra=True)))
    assert len(list(Path(result["data_dir"]).rglob("run_jellyfish.sh"))) == 3


@pytest.mark.parametrize("failure", ["bad_fit", "exit"])
def test_secondary_failure_preserves_primary_and_withholds_estimates(tmp_path, failure):
    state = _state(tmp_path, ("illumina", "ont"))
    tool = tmp_path / "bin" / "genomescope.R"
    change = "exit 9" if failure == "exit" else "kcov=19"
    tool.write_text(
        tool.read_text()
        .replace("kcov=19", change)
        .replace(
            "Model Fit  96%  98%",
            'Model Fit  $(if [ "$kcov" = 19 ]; then echo 10%; else echo 96%; fi)  98%',
        )
    )
    result = build_stage().invoke(state)
    out = result["stage_outputs"]["genome_survey"]
    assert out["status"] == "completed", out.get("reason")
    assert out["genome_size_prior"] == 12345
    profile = _request(result, _assembly("ont"))["assembly_context"][
        "long_read_profiles"
    ]["primary"]
    assert profile["validation"] == (
        "unavailable" if failure == "exit" else "review_required"
    )
    assert "model_kcov" not in profile and "intervals" not in profile


@pytest.mark.parametrize("enabled", [True, False])
def test_only_parameter_advisor_triggers_additional_runs(tmp_path, enabled):
    state = _state(tmp_path)
    state["stage_seeds"]["assembly"].update(
        assembly_route="hifi",
        method_route_advisor="deterministic_baseline" if enabled else "advisor",
        parameter_advisor="advisor" if enabled else "deterministic_baseline",
    )
    result = build_stage().invoke(state)
    out = result["stage_outputs"]["genome_survey"]
    assert out["status"] == "completed"
    assert set(out.get("long_read_profiles", {})) == (
        {"pacbio_hifi"} if enabled else set()
    )
    assert len(list(Path(result["data_dir"]).rglob("run_jellyfish.sh"))) == (
        2 if enabled else 1
    )


def test_joint_profile_follows_declared_ultralong_subset(tmp_path):
    state = _state(tmp_path, ("illumina", "pacbio_hifi", "ont", "ont-other"))
    state["stage_seeds"]["assembly"].update(
        assembly_route="hifi",
        hifiasm_inputs={"ultralong_ont_reads_ref": [str(tmp_path / "ont.fq")]},
    )
    result = build_stage().invoke(state)
    out = result["stage_outputs"]["genome_survey"]
    assert out["long_read_profiles"]["ont"]["member_ids"] == ["private-ont"]
    request = _request(result, _assembly(ultra=True))
    assert (
        request["assembly_context"]["long_read_profiles"]["ultralong"]["model_kcov"]
        == 19
    )
    assert all(
        "ont-other.fq" not in script.read_text()
        for script in Path(result["data_dir"]).rglob("run_jellyfish.sh")
    )
