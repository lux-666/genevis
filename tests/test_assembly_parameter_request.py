"""Focused tests for the direct assembly parameter request DTO."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from app.domains.assembly.constants import (
    FLYE_METHOD,
    HIFIASM_METHOD,
    HIFIASM_ONT_METHOD,
    NEXTDENOVO_METHOD,
)
from app.llm.parameters.assembly.request import (
    AssemblyParameterRequestDTO,
    build_parameter_request_dto,
)
from app.llm.parameters.assembly.response import (
    PARAMETER_RECOMMENDATION_CONTRACT,
    parameter_schema,
    parse_parameter_submission,
)
from app.schemas.parameter_recommendation import (
    AssemblyMaterialContext,
    AssemblyRecommendationContext,
    CanonicalAssetPresence,
    CanonicalGenomeFacts,
    CanonicalReadFacts,
    CanonicalRecommendationFacts,
    CanonicalSequencingFacts,
    CanonicalSpeciesFacts,
    ExecutionFailureTrigger,
    ParameterAttemptEvidenceV3,
    ParameterExecutionEvidence,
    QuantityFact,
    QuantityOrigin,
    RecommendationRetryContext,
)
from app.stages.assembly.parameters.basis import build_parameter_basis_snapshot
from app.stages.assembly.parameters.catalog import load_parameter_catalog


def _quantity(
    value: int | float,
    unit: str,
    *,
    kind: str,
    producer: str,
) -> QuantityFact:
    return QuantityFact(
        value=value,
        unit=unit,
        origin=QuantityOrigin(kind=kind, producer=producer),
    )


def _facts(*, ont: bool = False) -> CanonicalRecommendationFacts:
    return CanonicalRecommendationFacts(
        species=CanonicalSpeciesFacts(
            scientific_name="novel species",
            ploidy=_quantity(2, "count", kind="provided", producer="run_config"),
        ),
        reads=CanonicalReadFacts(
            read_type="ont_raw" if ont else "pacbio_hifi",
            total_bases=_quantity(
                32_000_000_000,
                "bp",
                kind="measured",
                producer="read_qc",
            ),
            read_n50=_quantity(
                20_000,
                "bp",
                kind="measured",
                producer="read_qc",
            ),
        ),
        genome=CanonicalGenomeFacts(
            effective_genome_size=_quantity(
                1_000_000_000,
                "bp",
                kind="resolved",
                producer="genome_survey",
            ),
            heterozygosity=_quantity(
                0.012,
                "fraction",
                kind="measured",
                producer="genome_survey",
            ),
            repeat_fraction=_quantity(
                0.45,
                "fraction",
                kind="measured",
                producer="genome_survey",
            ),
        ),
        sequencing=CanonicalSequencingFacts(
            raw_coverage=_quantity(
                32,
                "x",
                kind="derived",
                producer="parameter_recommendation",
            )
        ),
        asset_presence=CanonicalAssetPresence(has_hifi=not ont, has_ont=ont),
    )


def _context(
    method_id: str = HIFIASM_METHOD,
    *,
    retry: RecommendationRetryContext | None = None,
) -> AssemblyRecommendationContext:
    if method_id == HIFIASM_METHOD:
        route, read_type = "hifi", "pacbio_hifi"
    else:
        route, read_type = "cyclone", "ont_hq"
    return AssemblyRecommendationContext(
        stage="assembly",
        assembly_route=route,
        read_type=read_type,
        target_level="draft",
        retry=retry,
    )


def _initial_request(method_id: str = HIFIASM_METHOD) -> tuple[dict, dict]:
    catalog = load_parameter_catalog(method_id)
    facts = _facts()
    context = _context()
    basis = build_parameter_basis_snapshot(
        method_id=method_id,
        catalog=catalog,
        facts=facts,
        context=context,
    )
    request = build_parameter_request_dto(
        method_id=method_id,
        catalog=catalog,
        facts=facts,
        context=context,
        task="recommend_initial",
        basis_snapshot=basis,
    )
    return basis, request


def _retry_context(
    *, include_locator_fields: bool = False
) -> RecommendationRetryContext:
    execution = ParameterExecutionEvidence(
        status="failed",
        failure_class="memory_exhausted",
        stderr_tail=(
            "unknown option --purge-level" if include_locator_fields else None
        ),
    )
    previous = ParameterAttemptEvidenceV3(
        attempt_id=0,
        task="recommend_initial",
        status="execution_failed",
        recommended_parameters={"purge_level": 1},
        approved_parameters={"purge_level": 1},
        effective_parameters={"purge_level": 1},
        effective_sources={"purge_level": "l2"},
        execution=execution,
    )
    return RecommendationRetryContext(
        trigger=ExecutionFailureTrigger(
            status="failed",
            failure_class="memory_exhausted",
        ),
        attempt_history=(previous,),
    )


def test_initial_builder_returns_only_the_strict_model_dto() -> None:
    _, request = _initial_request()

    assert request["schema_version"] == 3
    assert request["recommendation_contract"] == PARAMETER_RECOMMENDATION_CONTRACT
    assert request["knowledge_evidence"]["cases"] == []
    assert request["method_guidance"]
    assert set(request) == {
        "schema_version",
        "recommendation_contract",
        "method_id",
        "task",
        "facts",
        "assembly_context",
        "method_guidance",
        "adjustable_parameters",
        "knowledge_evidence",
        "material_context",
        "method_decision",
    }
    assert {
        "input_profile_hash",
        "prompt_profile",
        "evidence_registry",
        "baseline_overrides",
        "payload_hash",
        "dependency_refs",
    }.isdisjoint(request)
    parameter_specs = list(request["adjustable_parameters"].values())
    for spec in parameter_specs:
        assert set(spec).issubset(
            {
                "value_type",
                "allowed_values",
                "min",
                "max",
                "exclusive_min",
                "exclusive_max",
                "description",
                "notes",
                "flag",
                "defaults_by_build",
                "default_behavior_by_build",
            }
        )


def test_request_dto_rejects_accidental_audit_fields() -> None:
    _, request = _initial_request()

    with pytest.raises(ValidationError):
        AssemblyParameterRequestDTO.model_validate(
            {**request, "session_id": "must-not-enter-model-input"}
        )
    assert "sample-1" not in json.dumps(request, ensure_ascii=False)


def test_full_basis_and_model_case_have_separate_explicit_owners() -> None:
    basis, request = _initial_request()

    assert request["knowledge_evidence"]["cases"] == []
    assert "target_method" in basis["knowledge_evidence"]
    assert "target_method" not in request["knowledge_evidence"]
    assert request["knowledge_evidence"] is not basis["knowledge_evidence"]
    assert "knowledge_sha256" not in request
    assert "retrieval_trace" not in request
    assert "methods_path" not in json.dumps(request, ensure_ascii=False)


@pytest.mark.parametrize(
    "change", [{"target_method": "NextDenovo"}, {"purpose": "method_choice"}]
)
def test_request_rejects_evidence_for_another_task_or_target(change) -> None:
    basis, _ = _initial_request()
    basis["knowledge_evidence"].update(change)
    with pytest.raises(ValueError, match="purpose or target"):
        build_parameter_request_dto(
            method_id=HIFIASM_METHOD,
            catalog=load_parameter_catalog(HIFIASM_METHOD),
            facts=_facts(),
            context=_context(),
            task="recommend_initial",
            basis_snapshot=basis,
        )


def test_retry_reuses_basis_and_exposes_typed_attempt_history() -> None:
    catalog = load_parameter_catalog(HIFIASM_METHOD)
    facts = _facts()
    initial_context = _context()
    basis = build_parameter_basis_snapshot(
        method_id=HIFIASM_METHOD,
        catalog=catalog,
        facts=facts,
        context=initial_context,
    )

    retry = build_parameter_request_dto(
        method_id=HIFIASM_METHOD,
        catalog=catalog,
        facts=facts,
        context=_context(retry=_retry_context()),
        task="retry_after_execution_failure",
        basis_snapshot=basis,
    )
    initial = build_parameter_request_dto(
        method_id=HIFIASM_METHOD,
        catalog=catalog,
        facts=facts,
        context=initial_context,
        task="recommend_initial",
        basis_snapshot=basis,
    )

    assert retry["knowledge_evidence"] == initial["knowledge_evidence"]
    assert "baseline_params" not in retry
    history = retry["assembly_context"]["retry"]["attempt_history"]
    assert history[0]["recommended_parameters"] == {"purge_level": 1}
    assert history[0]["execution"]["failure_class"] == "memory_exhausted"


def test_retry_dto_exposes_only_bounded_attempt_evidence() -> None:
    catalog = load_parameter_catalog(HIFIASM_METHOD)
    facts = _facts()
    initial_context = _context()
    basis = build_parameter_basis_snapshot(
        method_id=HIFIASM_METHOD,
        catalog=catalog,
        facts=facts,
        context=initial_context,
    )

    request = build_parameter_request_dto(
        method_id=HIFIASM_METHOD,
        catalog=catalog,
        facts=facts,
        context=_context(retry=_retry_context(include_locator_fields=True)),
        task="retry_after_execution_failure",
        basis_snapshot=basis,
    )

    serialized = json.dumps(request, ensure_ascii=False)
    assert "command_argv" not in serialized
    assert "/private/run/work/out" not in serialized
    assert "stderr_ref" not in serialized
    assert "stdout_ref" not in serialized
    assert "unknown option --purge-level" in serialized
    attempt = request["assembly_context"]["retry"]["attempt_history"][0]
    assert set(attempt) == {
        "attempt_id",
        "task",
        "status",
        "recommended_parameters",
        "approved_parameters",
        "effective_parameters",
        "effective_sources",
        "execution",
    }


def test_basis_and_request_omit_redundant_selection_identity_and_audit_locators() -> (
    None
):
    basis, request = _initial_request()

    assert "knowledge_sha256" not in basis
    assert "knowledge_sha256" not in request
    request_text = json.dumps(request, ensure_ascii=False)
    assert "retrieval_query_ref" not in request_text
    assert "retrieval_trace_ref" not in request_text


def test_other_methods_receive_only_their_own_guidance_without_cases() -> None:
    facts = _facts()
    for method_id in (FLYE_METHOD, NEXTDENOVO_METHOD):
        catalog = load_parameter_catalog(method_id)
        context = _context(method_id)
        basis = build_parameter_basis_snapshot(
            method_id=method_id,
            catalog=catalog,
            facts=facts,
            context=context,
        )
        request = build_parameter_request_dto(
            method_id=method_id,
            catalog=catalog,
            facts=facts,
            context=context,
            task="recommend_initial",
            basis_snapshot=basis,
        )

        json.dumps(request)
        assert request["method_guidance"]
        for card in request["method_guidance"]:
            assert set(card["parameters"]) <= request["adjustable_parameters"].keys()
            assert "methods" not in card
        if method_id == NEXTDENOVO_METHOD:
            assert (
                request["adjustable_parameters"]["read_cutoff"]["config_key"]
                == "read_cutoff"
            )
        else:
            assert (
                request["adjustable_parameters"]["min_overlap"]["flag"]
                == "--min-overlap"
            )
        assert "literature_cases" not in request


@pytest.mark.parametrize("method", [HIFIASM_METHOD, HIFIASM_ONT_METHOD])
def test_initial_request_is_mode_specific_bounded_and_shows_fixed_options(method):
    ont = method == HIFIASM_ONT_METHOD
    catalog = load_parameter_catalog(method)
    ctx = AssemblyRecommendationContext(
        stage="assembly",
        assembly_route="ont" if ont else "hifi",
        read_type="ont_raw" if ont else "pacbio_hifi",
        target_level="draft",
    )
    args = dict(method_id=method, catalog=catalog, facts=_facts(ont=ont), context=ctx)
    basis = build_parameter_basis_snapshot(**args)
    request = build_parameter_request_dto(
        **args, task="recommend_initial", basis_snapshot=basis
    )
    params = request["adjustable_parameters"]
    assert not any(k.startswith(("trio_", "hic_", "ul_")) for k in params)
    assert {"hg_size", "n_hap", "threads", "seed", "skip_triobin"}.isdisjoint(params)
    assert {
        "unskew",
        "integer_correct",
        "kpt_rate",
        "path_max_drop_ratio",
        "path_min_drop_ratio",
        "exact_list",
        "exact_iterations",
    }.isdisjoint(params)
    assert params["minimizer_window"]["max"] == 255
    assert params["fast_mode"]["defaults_by_build"] == {"0.25.0-r726": False}
    build = "0.25.0-r726"
    assert "ploidy" in params["somatic_coverage"]["notes"]
    assert params["short_unitig_read_count"]["defaults_by_build"][build] == 3
    assert params["telomere_penalty"]["defaults_by_build"][build] == 1
    assert params["telomere_min_score"]["defaults_by_build"][build] == 500
    assert params["telomere_drop"]["defaults_by_build"][build] == 2000
    assert "0.55" in params["purge_similarity"]["default_behavior_by_build"][build]
    assert "defaults_by_build" not in params["hom_cov"]
    assert all(
        (build in field.get("defaults_by_build", {}))
        != (build in field.get("default_behavior_by_build", {}))
        for field in params.values()
    )
    assert ("read_length_cutoff" in params) == ont
    assert ("score_cutoff" in params) == ont
    assert params["bloom_filter_bits"]["flag"] == "-f"
    assert params["max_overlap_diff_ec"]["defaults_by_build"] == {
        "0.25.0-r726": 0.07 if ont else 0.04
    }
    if ont:
        assert params["read_length_cutoff"]["defaults_by_build"] == {
            "0.25.0-r726": 1000
        }
    fixed = request["method_decision"]["fixed_options"]
    assert fixed == {
        "--hg-size": "1g",
        "--n-hap": 2,
        "--seed": 11,
        **({"--ont": True} if ont else {}),
    }
    assert "fixed_options" not in basis["method_decision"]
    assert "hic_weight_rounds" in basis["catalog_snapshot"]["parameters"]
    guidance = request["method_guidance"]
    seed_card = next(c for c in guidance if "fast_mode" in c["parameters"])
    assert "minimizer_window" in seed_card["parameters"]
    assert "fewer seeds" in seed_card["guidance"]
    assert "0.25.0-r726" in str(seed_card["caveats"])
    assert all(set(c["parameters"]) <= params.keys() for c in guidance)
    assert any("score_cutoff" in c["parameters"] for c in guidance) == ont
    assert any("correction_rounds" in c["parameters"] for c in guidance) != ont
    assert not any("previous" in c["guidance"] for c in guidance)
    # Includes per-build defaults or behavior for all 42 HiFi / 44 ONT fields.
    assert len(json.dumps([params, guidance, fixed], separators=(",", ":"))) < 11_000


@pytest.mark.parametrize("phase", ["hic", "trio"])
def test_joint_inputs_expose_only_bound_parameter_groups(phase):
    ctx = _context().model_copy(
        update={
            "material_inputs": AssemblyMaterialContext(
                phasing_mode=phase,
                ultralong_ont_files=1,
                hic_pairs=int(phase == "hic"),
                trio_maternal_files=int(phase == "trio"),
                trio_paternal_files=int(phase == "trio"),
            )
        }
    )
    args = dict(
        method_id=HIFIASM_METHOD,
        catalog=load_parameter_catalog(HIFIASM_METHOD),
        facts=_facts(),
        context=ctx,
    )
    request = build_parameter_request_dto(
        **args,
        task="recommend_initial",
        basis_snapshot=build_parameter_basis_snapshot(**args),
    )
    params = request["adjustable_parameters"]
    assert "ul_cut" in params and "score_cutoff" not in params
    assert {
        "integer_correct",
        "path_min_drop_ratio",
        "path_max_drop_ratio",
    } <= params.keys()
    assert ("unskew" in params) == (phase == "hic")
    assert ("kpt_rate" in params) == (phase == "trio")
    choices = parameter_schema(request)["properties"]["parameters"]["items"]["anyOf"]
    fields = {
        c["properties"]["name"]["enum"][0]: c["properties"]["value"] for c in choices
    }
    levels = [0, 1] if phase == "trio" else [0, 1, 2, 3]
    assert fields["purge_level"]["enum"] == levels
    if phase == "trio":
        assert params["purge_level"]["defaults_by_build"]["0.25.0-r726"] == 0
        assert "unconfirmed" in params["kpt_rate"]["notes"]
        assert (
            args["catalog"]
            .parameters["kpt_rate"]
            .version_evidence["0.25.0-r726"]
            .behavior
            == "implementation_uncertain"
        )
        with pytest.raises(ValueError, match="allowed_values for current inputs"):
            parse_parameter_submission(
                {
                    "parameters": [{"name": "purge_level", "value": 2}],
                    "summary": "invalid for trio",
                },
                request,
                args["catalog"],
            )
        assert args["catalog"].parameters["purge_level"].allowed_values == [0, 1, 2, 3]
    assert ("hic_weight_rounds" in params) == (phase == "hic")
    assert ("trio_dual" in params) == (phase == "trio")
    assert ("skip_triobin" in params) == (phase == "trio")


def test_only_supplied_review_context_exposes_prior_configuration_and_metrics():
    from app.schemas.parameter_recommendation import (
        AssemblyReviewEvidence,
        ReviewFailureTrigger,
    )

    basis, initial = _initial_request()
    assert "retry" not in initial["assembly_context"]
    review = AssemblyReviewEvidence(contig_count=11)
    previous = (
        _retry_context()
        .attempt_history[0]
        .model_copy(
            update={
                "status": "review_failed",
                "execution": None,
                "review": review,
                "effective_parameters": {"purge_level": 1, "threads": 4},
                "effective_sources": {"purge_level": "l2", "threads": "l0"},
            }
        )
    )
    retry = RecommendationRetryContext(
        trigger=ReviewFailureTrigger(review=review), attempt_history=(previous,)
    )
    request = build_parameter_request_dto(
        method_id=HIFIASM_METHOD,
        catalog=load_parameter_catalog(HIFIASM_METHOD),
        facts=_facts(),
        context=_context(retry=retry),
        task="retry_after_review_failure",
        basis_snapshot=basis,
    )
    (attempt,) = request["assembly_context"]["retry"]["attempt_history"]
    assert attempt["effective_parameters"] == {"purge_level": 1, "threads": 4}
    assert attempt["review"]["contig_count"] == 11
    assert "threads" not in request["adjustable_parameters"]
