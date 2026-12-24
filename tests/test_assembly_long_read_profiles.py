"""Offline Survey graph through Assembly parameter approval and command freeze."""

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


def _state(
    tmp_path,
    platforms=("illumina", "pacbio_hifi", "ont"),
    *,
    ont_id="one",
    hifi_id="one",
):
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
                    "individual_id": {"ont": ont_id, "pacbio_hifi": hifi_id}.get(
                        platform, "one"
                    ),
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
            "ultralong": ["private-ont"] if ultra else [],
        },
        "assembly_input_member_platforms": {
            "primary": [platform],
            "ultralong": ["ont"] if ultra else [],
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
    basis = build_parameter_basis_snapshot(**args, material_query=query, state=result)
    dto = build_parameter_request_dto(
        **args, task="recommend_initial", basis_snapshot=basis
    )
    return json.loads(render_assembly_parameter_messages(dto)[1]["content"])


@pytest.mark.parametrize("phase", ["hic", "trio"])
def test_output_mode_tracks_the_bound_route_separately_from_requested_goal(phase):
    assembly = _assembly()
    assembly.update(
        use_hic_phasing=phase == "hic",
        trio_enabled=phase == "trio",
        output_goal="collapsed_primary",
    )
    request = _request({}, assembly)
    context = request["assembly_context"]
    assert context["output_mode"] == "phased_haplotypes"
    assert context["output_goal"] == "collapsed_primary"
    assert "output_mode" not in request["method_decision"]


def _run_strawberry(tmp_path, monkeypatch, args):
    """Reported strawberry ranges with synthetic tools, review and paper evidence."""
    from app.control.stage_seeds import stage_seeds_from_run_config
    from app.control.workflow_plan import workflow_steps_from_run_config
    from app.domains.assembly.software_knowledge import capture_software_knowledge
    from app.knowledge.assembly_cases import AssemblyKnowledge
    from app.schemas.run_config import RunConfig
    from app.stages.assembly.builder import build_stage as build_assembly
    from app.storage.parameter_evidence import publish_parameter_json
    from tests.test_assembly_case_consumption import paper
    from tests.test_assembly_parameter_transport import _offline_model

    state = _state(tmp_path, ("illumina", "pacbio_hifi"), hifi_id="two")
    config = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": stage, "allow_local_execution": True}
                for stage in ("read_qc", "genome_survey", "assembly")
            ],
            "shared_parameters": {
                "species_facts": {"scientific_name": "Fragaria vesca", "ploidy": 2}
            },
            "genome_survey": {
                "expert_review": True,
                "survey_parameters": {"kmer_size": 21, "hash_size": "1M", "threads": 1},
            },
            "assembly": {
                "parameter_advisor": "advisor",
                "threads": 8,
                "memory_gb": 48,
                "output_goal": "collapsed_primary",
                "sample_evidence": {
                    "inbred": False,
                    "adapter_positive_read_fraction": 0,
                },
            },
        }
    )
    state["workflow_steps"] = workflow_steps_from_run_config(config)
    state["shared_parameters"] = config.shared_parameters.model_dump(exclude_none=True)
    state["stage_seeds"] = stage_seeds_from_run_config(
        config, shared_parameters=state["shared_parameters"]
    )
    state["current_stage"] = "read_qc"
    summary = {
        "num_seqs": 2139796,
        "total_bases": 27310000000,
        "n50": 12716,
        "avg_qual": 27.98,
        "q20_percent": 99,
        "q30_percent": 53,
        "q40_percent": 12,
        "length_p25": 10201,
        "read_mean_phred_p50": 28,
        "reads_lt_1000_fraction": 0.001,
    }
    qc_ref = publish_parameter_json(
        state,
        stage="read_qc",
        scope="recommendation",
        identifier=0,
        filename="summary.json",
        payload={"schema_version": 2, **summary},
        artifact_type="read_qc.summary",
        method_name="read_qc.test_fixture",
    )
    state["stage_outputs"]["read_qc"] = {
        "raw_long_reads_paths": [str(tmp_path / "pacbio_hifi.fq")],
        "input_member_platforms": ["pacbio_hifi"],
        "summary": summary,
        "summary_artifact_ref": qc_ref.model_dump(mode="json"),
    }
    state.update(
        current_stage="genome_survey",
        workflow_step_index=2,
        entered_workflow_step_index=2,
    )
    state["stage_outputs"]["genome_survey"].update(
        state["stage_seeds"]["genome_survey"]
    )
    # One 1,340-base synthetic read contributes 1,320 windows at k=21.
    seqkit = tmp_path / "bin" / "seqkit"
    seqkit.write_text(seqkit.read_text().replace(r"\t40\n", r"\t1340\n"))
    jellyfish = tmp_path / "bin" / "jellyfish"
    jellyfish.write_text(
        jellyfish.read_text()
        .replace("Total: 20", "Total: 1320")
        .replace(
            r"printf '1\t10\n2\t5\n'",
            r"""case "$*" in
  *pacbio_hifi*) printf '1 79\n124 8\n249 1\n' ;;
  *) printf '1 209\n111 8\n223 1\n' ;;
esac""",
        )
    )
    (tmp_path / "bin" / "genomescope.R").write_text("""#!/bin/sh
case "$4" in
  */genomescope_pacbio_hifi/*)
    kcov=62.02
    cat > "$4/summary.txt" <<EOF
Genome Haploid Length 212080000 bp 212180000 bp
Genome Repeat Length 68260000 bp 68290000 bp
Genome Unique Length 143820000 bp 143890000 bp
Heterozygosity 0.14074% 0.14574%
Read Error Rate 0.16595%
Model Fit 81.13% 84.06%
EOF
    ;;
  *)
    kcov=55.77
    cat > "$4/summary.txt" <<EOF
Genome Haploid Length 241460000 bp 241490000 bp
Genome Repeat Length 91780000 bp 91790000 bp
Genome Unique Length 149680000 bp 149700000 bp
Heterozygosity 0.04368% 0.04524%
Read Error Rate 0.152415%
Model Fit 90.90% 94.47%
EOF
    ;;
esac
printf 'Estimate Std. Error t value\\nkmercov %s 0.01\\n' "$kcov" > "$4/model.txt"
""")
    with patch(MODEL_FACTORY) as factory:
        model = factory.return_value
        model.invoke.return_value = json.dumps(opinion(241_470_000))
        result = build_stage().invoke(state)
    review = json.loads(model.invoke.call_args.args[0][1]["content"])
    assert review["species"]["ploidy"] == review["survey"]["model_ploidy"] == 2
    comparison = review["long_read_comparisons"]["pacbio_hifi"]
    assert comparison["genome_size_interval"]["lower"] == 212080000
    assert result["stage_outputs"]["genome_survey"]["genome_size_prior"] == 241470000

    source = paper("test", "hifiasm", 241e6, settings=("-l 2",))
    case = source.cases[0].model_copy(
        update={
            "input_platforms": ("hifi",),
            "content": {"action": "Fragaria vesca assembly"},
        }
    )
    knowledge = AssemblyKnowledge(
        software=capture_software_knowledge(),
        papers=(source.model_copy(update={"cases": (case,)}),),
    )
    result.update(
        current_stage="assembly", workflow_step_index=3, entered_workflow_step_index=3
    )
    result["stage_outputs"]["assembly"] = {
        **result["stage_seeds"]["assembly"],
        "assembly_selection": _assembly()["assembly_selection"],
        "execution_mode": "local",
    }
    with (
        patch(
            "app.stages.assembly.parameters.basis.current_knowledge",
            return_value=knowledge,
        ),
        _offline_model(monkeypatch, args) as sent,
    ):
        outcome = build_assembly().invoke(result)
    (body,) = sent
    return outcome, body, comparison


@pytest.fixture
def strawberry_recommendation(tmp_path, monkeypatch):
    from jsonschema import Draft202012Validator

    from tests.test_assembly_parameter_transport import _args

    args = {
        "recommended": {
            **_args({"hom_cov": 124, "purge_level": 1, "bloom_filter_bits": 0}),
            "summary": "对照",
        },
        "exploratory": {
            **_args({"minimizer_window": 41, "purge_level": 2}),
            "summary": "探索",
        },
    }
    blocked, body, comparison = _run_strawberry(tmp_path, monkeypatch, args)
    assert blocked["active_interrupt"]["gate_id"] == "parameter_approval"
    Draft202012Validator(body["tools"][0]["function"]["parameters"]).validate(args)
    request = json.loads(body["messages"][1]["content"])
    return blocked, request, comparison


def test_strawberry_empty_exploratory_never_inherits_recommended(tmp_path, monkeypatch):
    from tests.test_assembly_parameter_transport import _args
    from tests.test_route_selection_timeout import _request_payload

    args = {"recommended": _args({"purge_level": 2}), "exploratory": _args({})}
    outcome, _, _ = _run_strawberry(tmp_path, monkeypatch, args)
    payload = _request_payload(outcome)
    assert payload["selected_track"] == "exploratory"
    assert payload["parameter_decision"] == "defaults"
    assert payload["parameters"] == {}
    argv = _approve_and_freeze(outcome)
    assert "-w" not in argv and "-l" not in argv
    assert "--hom-cov" not in argv and "-f" not in argv


def test_invalid_exploratory_stops_before_approval(tmp_path, monkeypatch):
    from tests.test_assembly_parameter_transport import _args

    args = {
        "recommended": _args({"purge_level": 2}),
        "exploratory": _args({"minimizer_window": 256}),
    }
    outcome, _, _ = _run_strawberry(tmp_path, monkeypatch, args)
    assembly = outcome["stage_outputs"]["assembly"]
    assert assembly["status"] == "parameter_response_invalid"
    assert "exploratory" in assembly["reason"]
    assert not assembly.get("parameter_attempts")


def test_strawberry_surveys_qc_and_case_reach_one_request_across_individuals(
    strawberry_recommendation,
):
    _, request, comparison = strawberry_recommendation
    genome = request["facts"]["genome"]
    short = genome["survey_assessment"]
    long = request["assembly_context"]["long_read_profiles"]["primary"]
    ctx = request["assembly_context"]
    assert request["proposal_mode"] == "pqf_v5_1"
    assert request["kmer_spectrum"]["short_reads"]["main_depth"] == 111
    assert request["kmer_spectrum"]["pacbio_hifi"]["main_depth"] == 124
    assert (ctx["threads"], ctx["memory_gb"]) == (8, 48)
    assert ctx["output_goal"] == "collapsed_primary"
    assert ctx["output_mode"] == "collapsed_primary"
    assert ctx["sample_evidence"] == {
        "inbred": False,
        "adapter_positive_read_fraction": 0,
    }
    assert "read_error_rate" not in long["intervals"]
    assert long["read_error_rate"] == pytest.approx(0.0016595)
    reads = request["facts"]["reads"]
    assert reads["q30_fraction"]["value"] == 0.53
    assert reads["q40_fraction"]["value"] == 0.12
    assert reads["reads_lt_1000_fraction"]["value"] == 0.001
    assert reads["length_p25"]["value"] == 10201
    assert reads["read_mean_phred_p50"]["value"] == 28
    assert short["decision_reason"] == "expert_estimate"
    assert short["intervals"]["genome_size"]["upper"] == 241490000
    assert short["intervals"]["read_error_rate"]["lower"] == pytest.approx(0.00152415)
    assert short["model_kcov"] == 55.77
    assert long["intervals"]["genome_size"] == comparison["genome_size_interval"]
    assert long["intervals"]["repeat_length"]["upper"] == 68290000
    assert long["intervals"]["unique_length"]["lower"] == 143820000
    assert long["intervals"]["heterozygosity"]["lower"] == pytest.approx(0.0014074)
    assert long["model_kcov"] == 62.02
    assert request["material_context"]["platforms"] == ["hifi"]
    assert request["facts"]["reads"]["read_n50"]["value"] == 12716
    assert request["facts"]["reads"]["mean_quality"]["value"] == 27.98
    assert request["knowledge_evidence"]["cases"] and request["method_guidance"]
    assert genome["effective_genome_size"]["value"] == 241470000
    assert genome["heterozygosity"]["value"] == pytest.approx(0.0004446)
    assert genome["repeat_fraction"]["value"] == pytest.approx(91785000 / 241475000)
    assert request["facts"]["sequencing"]["raw_coverage"]["value"] == pytest.approx(
        27310000000 / 241470000
    )
    assert request["method_decision"]["fixed_options"]["--hg-size"] == "241.47m"
    assert request["method_decision"]["fixed_options"]["--n-hap"] == 2
    assert "private-" not in json.dumps(request)
    assert "questionable" not in json.dumps(request)


def test_strawberry_expert_size_ploidy_and_sparse_settings_render_together(
    strawberry_recommendation,
):
    from tests.test_route_selection_timeout import _request_payload

    blocked, request, _ = strawberry_recommendation
    payload = _request_payload(blocked)
    assert payload["selected_track"] == "exploratory"
    assert payload["rationale"] == "探索"
    from app.control.advisor_evidence import advisor_calls
    from app.storage.artifacts import read_artifact_index_view

    calls = advisor_calls(
        read_artifact_index_view(Path(blocked["data_dir"]), blocked["session_id"])
    )
    assert calls[-1]["selected_track"] == "exploratory"
    assert calls[-1]["parameter_count"] == 2
    assert calls[-1]["recommended_parameter_count"] == 3
    from app.llm.parameters.assembly.recommender import (
        restore_assembly_parameter_decision,
    )
    from tests.test_assembly import _ref_json

    manifest = _ref_json(blocked, payload["recommendation_manifest_ref"])
    refs = manifest["refs"]
    recorded = _ref_json(blocked, refs["recommendation_ref"])["recommendation"]
    assert recorded["recommended"]["parameters"]["hom_cov"] == 124
    response = _ref_json(blocked, refs["model_response_ref"])
    assert restore_assembly_parameter_decision(response, request).parsed == recorded
    assert payload["parameter_decision"] == "explicit"
    assert payload["parameters"] == {"minimizer_window": 41, "purge_level": 2}
    assert request["facts"]["genome"]["effective_genome_size"]["value"] == 241470000
    argv = _approve_and_freeze(blocked)
    assert "--hom-cov" not in argv and "-f" not in argv
    for option, expected in (("-w", "41"), ("-l", "2")):
        assert argv.count(option) == 1 and argv[argv.index(option) + 1] == expected


def test_b2_exploratory_combination_reaches_frozen_command(tmp_path, monkeypatch):
    from tests.test_assembly_parameter_transport import _args
    from tests.test_route_selection_timeout import _request_payload

    common = dict(
        bloom_filter_bits=0, hom_cov=124, purge_level=1, duplicate_overlap_min_reads=3
    )
    settings = dict(**common, kmer_length=61, minimizer_window=41)
    blocked, body, _ = _run_strawberry(
        tmp_path,
        monkeypatch,
        {"recommended": _args(common), "exploratory": _args(settings)},
    )
    assert "free of the low-risk constraint" in body["messages"][0]["content"]
    assert "Propose one exploratory configuration" not in body["messages"][0]["content"]
    assert _request_payload(blocked)["parameters"] == settings
    argv = _approve_and_freeze(blocked)
    for flag, value in (
        ("-f", "0"),
        ("--hom-cov", "124"),
        ("-k", "61"),
        ("-w", "41"),
        ("-l", "1"),
        ("-O", "3"),
    ):
        assert argv.count(flag) == 1 and argv[argv.index(flag) + 1] == value


def _approve_and_freeze(blocked):
    from datetime import datetime, timedelta, timezone

    from app.stages.assembly.method_application.hifiasm import freeze_hifiasm_attempt
    from app.stages.assembly.nodes import plan_candidate_attempts
    from tests.test_assembly import _ref_json
    from tests.test_parameter_persistence_v2 import _apply_review_application
    from tests.test_route_selection_timeout import _auto_request, _request_payload

    payload = _request_payload(blocked)
    now = datetime.now(timezone.utc)
    timeout = payload["max_blocked_seconds"]
    blocked["active_interrupt"]["blocked_at"] = (
        now - timedelta(seconds=timeout)
    ).isoformat()
    approval, _ = _apply_review_application(
        blocked,
        _auto_request(blocked),
        source="foreground_countdown",
        blocked_timeout_seconds=timeout,
        now=now,
    )
    state = {**blocked, **approval}
    state.update(plan_candidate_attempts(state))
    with patch(
        "app.stages.assembly.method_application.hifiasm.resolve_method_env",
        return_value=(None, [], None),
    ):
        state.update(freeze_hifiasm_attempt(state))
    assembly = state["stage_outputs"]["assembly"]
    assert assembly["status"] == "hifiasm_frozen", assembly.get("reason")
    attempt = assembly["parameter_attempts"][0]
    decision = _ref_json(state, attempt["approval_decision_ref"])["decision"]
    assert decision["decided_by"] == "auto_rule"
    assert (
        decision["validated_recommendation_hash"]
        == payload["recommendation_manifest_hash"]
    )
    frozen = _ref_json(state, attempt["frozen_parameters_ref"])
    assert frozen["approval_decision_ref"] == attempt["approval_decision_ref"]
    assert frozen["l2_approved"] == payload["parameters"]
    assert frozen["l1_facts"] == {"hg_size": "241.47m", "n_hap": 2}
    argv = _ref_json(state, attempt["command_ref"])["argv"]
    assert assembly["assembly_input_member_ids"]["primary"] == ["private-pacbio_hifi"]
    assert argv[-1] == assembly["hifi_reads_ref"]
    for option, expected in (
        ("--hg-size", "241.47m"),
        ("--n-hap", "2"),
    ):
        assert argv.count(option) == 1 and argv[argv.index(option) + 1] == expected
    return argv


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
    assert profiles["primary"]["intervals"]["genome_size"]["lower"] == 22222
    assert profiles["ultralong"]["intervals"]["genome_size"]["upper"] == 33333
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


@pytest.mark.parametrize(
    "ont", ["usable", "failed", "other_individual", "unknown_individual"]
)
def test_expert_uses_only_usable_supplementary_fits_once(tmp_path, ont):
    ont_id = {"other_individual": "two", "unknown_individual": None}.get(ont, "one")
    state = _state(tmp_path, ont_id=ont_id)
    state["stage_outputs"]["genome_survey"]["expert_review"] = True
    if ont == "failed":
        tool = tmp_path / "bin" / "genomescope.R"
        tool.write_text(tool.read_text().replace("kcov=19", "exit 9"))
    with patch(MODEL_FACTORY) as factory:
        model = factory.return_value
        model.invoke.return_value = json.dumps(opinion(15555))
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
    if ont == "failed":
        assert "ont" not in comparisons
    else:
        assert comparisons["ont"]["genome_size_interval"]["lower"] == 33333
    out = result["stage_outputs"]["genome_survey"]
    assert out["genome_size_prior"] == 15555
    assert out["survey_assessment"]["decision_reason"] == "expert_estimate"
    assert "expert_size_intervals" not in out
    request = _request(result, _assembly(ultra=True))
    profiles = request["assembly_context"]["long_read_profiles"]
    assert profiles["primary"]["intervals"]["genome_size"]["lower"] == 22222
    if ont != "failed":
        assert profiles["ultralong"]["intervals"]["genome_size"]["lower"] == 33333
        assert "sample_metadata_incomplete" not in profiles["ultralong"]["warnings"]
    assert request["facts"]["genome"]["effective_genome_size"]["value"] == 15555
    assert "raw_coverage" not in request["facts"]["sequencing"]
    assert len(list(Path(result["data_dir"]).rglob("run_jellyfish.sh"))) == 3


@pytest.mark.parametrize("failure", ["bad_fit", "exit"])
def test_secondary_failure_preserves_primary_and_marks_diagnostics(tmp_path, failure):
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
    assert "model_kcov" not in profile and "read_error_rate" not in profile
    if failure == "exit":
        assert "intervals" not in profile
    else:
        assert "poor_model_fit" in profile["warnings"]
        assert profile["intervals"]["genome_size"]["lower"] == 33333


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


def test_unsuitable_supplementary_read_length_preserves_primary(tmp_path):
    state = _state(tmp_path, ("illumina", "ont"))
    seqkit = tmp_path / "bin" / "seqkit"
    seqkit.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *ont.fq*) printf "file\\tnum_seqs\\tsum_len\\nont.fq\\t10\\t100\\n" ;;\n'
        '  *) printf "file\\tnum_seqs\\tsum_len\\nreads\\t1\\t40\\n" ;;\n'
        "esac\n"
    )
    seqkit.chmod(0o755)
    result = build_stage().invoke(state)
    out = result["stage_outputs"]["genome_survey"]
    assert out["status"] == "completed", out.get("reason")
    assert out["genome_size_prior"] == 12345
    assert out["long_read_profiles"]["ont"]["profile"]["validation"] == "unavailable"


def test_pooled_long_read_primary_marks_overlapping_expert_comparisons(tmp_path):
    state = _state(tmp_path, ("pacbio_hifi", "ont"))
    state["stage_outputs"]["genome_survey"]["expert_review"] = True
    with patch(MODEL_FACTORY) as factory:
        model = factory.return_value
        model.invoke.return_value = json.dumps(opinion(12345))
        result = build_stage().invoke(state)
    model.invoke.assert_called_once()
    evidence = json.loads(model.invoke.call_args.args[0][1]["content"])
    comparisons = evidence["long_read_comparisons"]
    assert set(comparisons) == {"pacbio_hifi", "ont"}
    assert comparisons["pacbio_hifi"]["overlaps_primary"] is True
    assert comparisons["ont"]["overlaps_primary"] is True
    assert result["stage_outputs"]["genome_survey"]["genome_size_prior"] == 12345
