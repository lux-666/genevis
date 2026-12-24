"""Genome survey stage nodes for Jellyfish/GenomeScope survey contracts."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Literal, cast

from typing_extensions import TypedDict

from app.configuration import load_descriptor_registry
from app.control.workflow_plan import (
    advance_workflow_step,
    current_workflow_step_id,
    fail_workflow_step,
)
from app.domains.genome_size import resolve_explicit_genome_size
from app.schemas.artifacts import (
    ArtifactRefJson,
    GenomeSurveyResult,
)
from app.schemas.manifest import Compression
from app.schemas.state import StateUpdate, TopLevelState, validate_stage_outputs
from app.stages.base import (
    append_route_trace,
    publish_stage_json,
    resolve_run_ref,
    stage_artifacts_dir,
)
from app.stages.genome_survey.constants import (
    GENOMESCOPE_METHOD,
    JELLYFISH_METHOD,
    SURVEY_METHODS,
)
from app.stages.genome_survey.expert import review_survey
from app.stages.genome_survey.inputs import survey_members
from app.stages.genome_survey.profiles import (
    needs_assembly_profiles,
    primary_profiles,
    read_fit,
)
from app.stages.genome_survey.state import (
    EstimateSource,
    EstimateValue,
    GenomeSurveyCursor,
    ResolvedSurveyAssetsCursor,
    SurveyAssetCursor,
    SurveyInputFamily,
    SurveyParametersCursor,
    genome_survey_output,
    update_genome_survey_output,
)
from app.stages.read_resolution import (
    RuntimeReadMember,
    resolve_long_read_members,
    resolve_short_read_members,
)
from app.stages.resource_resolution import ResourceResolution, resolve_stage_resource
from app.stages.resource_specs import LONG_READS_SPEC, SHORT_READS_SPEC
from app.storage.artifacts import record_registered_artifacts

FULL_SURVEY_METHODS = list(SURVEY_METHODS)
GENOME_SURVEY_METHOD = "genome_survey.contract"
GENOME_SIZE_UNAVAILABLE = "GENOME_SIZE_UNAVAILABLE"
EstimateMap = dict[str, EstimateValue]
COMMITTED_CURSOR_KEYS = frozenset(
    {
        "artifact_refs",
        "candidate_methods",
        "confidence",
        "env_target",
        "error_code",
        "estimate_source_paths",
        "estimate_sources",
        "estimates",
        "survey_assessment",
        "expert_review_ref",
        "genomescope_model_ref",
        "executed_methods",
        "genomescope_summary_ref",
        "genome_size_prior",
        "genome_size_source",
        "genome_size_source_path",
        "kmer_db_artifact_ref",
        "kmer_hist_artifact_ref",
        "kmer_stats_ref",
        "long_read_profiles",
        "short_read_spectrum",
        "method_name",
        "missing_tools",
        "mode",
        "measured_estimates",
        "notes",
        "provided_overrides",
        "reason",
        "result_artifact_ref",
        "survey_input_family",
        "survey_input_refs",
        "skip_reason",
        "status",
        "substeps",
    }
)


class GenomeSizePriorUpdate(TypedDict, total=False):
    status: str
    error_code: str
    genome_size_prior: int | None
    genome_size_source: EstimateSource | None
    genome_size_source_path: str
    reason: str


def _genome_survey_output(state: TopLevelState) -> GenomeSurveyCursor:
    return genome_survey_output(state)


def _update_genome_survey_output(
    state: TopLevelState, payload: Mapping[str, object]
) -> StateUpdate:
    return update_genome_survey_output(state, payload)


def _fail_update(state: TopLevelState, reason: str) -> StateUpdate:
    return _update_genome_survey_output(state, {"status": "failed", "reason": reason})


def _survey_input_family(
    assets: ResolvedSurveyAssetsCursor,
) -> SurveyInputFamily | None:
    if assets.get("short_reads"):
        return "short_reads"
    if assets.get("long_reads"):
        return "long_reads"
    return None


def _survey_input_assets(
    assets: ResolvedSurveyAssetsCursor,
) -> list[SurveyAssetCursor]:
    family = _survey_input_family(assets)
    if family is not None:
        return list(assets.get(family) or [])
    return []


def enter_genome_survey(state: TopLevelState) -> StateUpdate:
    """Mark genome survey as running."""
    return {"supervision_state": "running_stage"}


def resolve_survey_inputs(state: TopLevelState) -> StateUpdate:
    """Resolve survey reads from the central table, then the initial registry."""

    resource_refs = state.get("resource_refs") or {}
    if not state.get("asset_registry_ref") and not any(
        resource_type in resource_refs
        for resource_type in ("short_reads", "long_reads")
    ):
        return _update_genome_survey_output(
            state,
            {
                "status": "resolved",
                "resolved_assets": {
                    "short_reads": [],
                    "long_reads": [],
                },
            },
        )
    try:
        short_resolution = resolve_stage_resource(state, resource_spec=SHORT_READS_SPEC)
        long_resolution = resolve_stage_resource(state, resource_spec=LONG_READS_SPEC)
    except (OSError, ValueError) as exc:
        return _fail_update(state, f"genome survey input resolution failed: {exc}")
    short_assets, short_error = _resolution_assets(short_resolution, "short_reads")
    _, long_error = _resolution_assets(long_resolution, "long_reads")
    if short_error or long_error:
        return _fail_update(state, short_error or long_error or "survey input error")
    try:
        long_members = resolve_long_read_members(state) if long_resolution.found else []
        if short_resolution.metadata.get("read_set_manifest_ref") is not None:
            short_assets = _runtime_read_assets(
                resolve_short_read_members(state),
                short_resolution.source,
                resource_type="short_reads",
            )
    except (OSError, ValueError) as exc:
        return _fail_update(state, f"genome survey input resolution failed: {exc}")
    long_assets = _runtime_read_assets(long_members, long_resolution.source)

    return _update_genome_survey_output(
        state,
        {
            "status": "resolved",
            "resolved_assets": {
                "short_reads": short_assets,
                "long_reads": long_assets,
            },
        },
    )


def _resolution_assets(
    resolution: ResourceResolution, resource_type: str
) -> tuple[list[SurveyAssetCursor], str | None]:
    """Adapt a logical resource to the survey stage's private asset cursor."""

    if not resolution.found:
        return [], None
    missing = [path for path in resolution.paths if not Path(path).is_file()]
    if missing:
        return [], f"{resource_type} resource path not found: {missing[0]}"
    metadata = resolution.metadata
    asset_ids = [
        str(value)
        for value in (
            metadata.get("asset_ids") or metadata.get("input_asset_ids") or []
        )
    ]
    platforms = [str(value) for value in (metadata.get("platforms") or [])]
    formats = [str(value) for value in (metadata.get("formats") or [])]
    compressions = [str(value) for value in (metadata.get("compressions") or [])]
    platform = platforms[0] if platforms else _optional_string(metadata.get("platform"))
    file_format = formats[0] if formats else _optional_string(metadata.get("format"))
    compression = str(metadata.get("compression") or "unknown")
    assets: list[SurveyAssetCursor] = []
    for index, path in enumerate(resolution.paths):
        assets.append(
            {
                "asset_id": asset_ids[index]
                if index < len(asset_ids)
                else f"{resource_type}:{index}",
                "asset_type": resource_type,
                "path": path,
                "platform": platform,
                "format": file_format,
                "compression": cast(
                    Compression,
                    compressions[index] if index < len(compressions) else compression,
                ),
                "source": resolution.source,
            }
        )
    return assets, None


def _runtime_read_assets(
    members: list[RuntimeReadMember],
    source: str,
    *,
    resource_type: SurveyInputFamily = "long_reads",
) -> list[SurveyAssetCursor]:
    assets: list[SurveyAssetCursor] = []
    for member in members:
        asset: SurveyAssetCursor = {
            "asset_id": member.source_asset_id,
            "member_id": member.member_id,
            "asset_type": resource_type,
            "path": member.path,
            "platform": member.platform,
            "format": member.format,
            "compression": member.compression,
            "source": source,
        }
        if member.read_artifact_ref is not None:
            asset["read_artifact_ref"] = cast(
                ArtifactRefJson,
                member.read_artifact_ref.model_dump(mode="json"),
            )
        assets.append(asset)
    return assets


def _optional_string(value: object) -> str | None:
    return None if value is None else str(value)


def select_survey_mode(state: TopLevelState) -> StateUpdate:
    """Run a full survey whenever short or long genomic reads are available."""
    survey_out = _genome_survey_output(state)
    if survey_out.get("status") != "resolved":
        return {}

    assets = survey_out.get("resolved_assets") or {}
    input_family = _survey_input_family(assets)
    if input_family:
        input_ids = _asset_ids(_survey_input_assets(assets))
        try:
            members, warnings = survey_members(state, input_ids)
        except (OSError, ValueError) as exc:
            return _fail_update(state, f"genome survey input identity error: {exc}")
        return _update_genome_survey_output(
            state,
            {
                "status": "selected",
                "selected_mode": "full",
                "survey_input_family": input_family,
                "survey_input_refs": input_ids,
                "input_members": members,
                "input_warnings": warnings,
            },
        )

    explicit = resolve_explicit_genome_size(state)
    if explicit is not None:
        return _update_genome_survey_output(
            state,
            {
                "status": "selected",
                "selected_mode": "skipped_no_usable_reads",
                "genome_size_prior": explicit["value_bp"],
                "genome_size_source": "provided",
                "genome_size_source_path": explicit["source_path"],
            },
        )

    return _update_genome_survey_output(
        state,
        {
            "status": "failed",
            "error_code": GENOME_SIZE_UNAVAILABLE,
            "genome_size_prior": None,
            "reason": (
                "genome survey requires usable short or long genomic reads when "
                "no explicit genome size is provided"
            ),
        },
    )


def plan_full_kmer_survey(state: TopLevelState) -> StateUpdate:
    """Plan or start a full k-mer survey for available short or long genomic reads."""
    survey_out = _genome_survey_output(state)
    if survey_out.get("selected_mode") != "full":
        return {}

    descriptor_error = _validate_methods(FULL_SURVEY_METHODS)
    if descriptor_error:
        return _fail_update(state, descriptor_error)

    assets = survey_out.get("resolved_assets") or {}
    input_family = survey_out.get("survey_input_family") or _survey_input_family(assets)
    input_refs = survey_out.get("survey_input_refs") or _asset_ids(
        _survey_input_assets(assets)
    )
    local = survey_out.get("execution_mode") == "local"
    ploidy = _effective_ploidy(state, survey_out)
    diploid = ploidy == 2
    if local and diploid:
        params, error = _survey_parameters(survey_out, default_ploidy=ploidy)
        if error:
            return _fail_update(state, error)
        substeps = dict(survey_out.get("substeps") or {})
        substeps["kmer_count"] = {
            "name": "kmer_count",
            "status": "planned",
            "method_name": JELLYFISH_METHOD,
        }
        substeps["genome_model"] = {
            "name": "genome_model",
            "status": "planned",
            "method_name": GENOMESCOPE_METHOD,
        }
        return _update_genome_survey_output(
            state,
            {
                "status": "local_execution_planned",
                "mode": "full",
                "confidence": "none",
                "candidate_methods": FULL_SURVEY_METHODS,
                "executed_methods": FULL_SURVEY_METHODS,
                "survey_parameters": params,
                "survey_input_family": input_family,
                "survey_input_refs": input_refs,
                "substeps": substeps,
                "skip_reason": None,
            },
        )

    measured_estimates: EstimateMap = {
        "genome_size": None,
        "heterozygosity": None,
        "repeat_fraction": None,
    }
    estimates, provided_overrides, estimate_sources, estimate_source_paths = (
        _merge_provided_overrides(
            state,
            measured_estimates,
        )
    )
    skip_reason = (
        "genomescope_requires_diploid_input" if local else "local_execution_not_enabled"
    )
    prior_update = _genome_size_prior_update(
        estimates,
        skip_reason,
        estimate_sources=estimate_sources,
        estimate_source_paths=estimate_source_paths,
    )
    if prior_update.get("status") == "failed":
        return _update_genome_survey_output(state, prior_update)
    notes = [
        "provided_only_result_uses_explicit_genome_size",
        skip_reason,
    ]
    if provided_overrides:
        notes.append("provided_values_override_corresponding_survey_estimates")

    result = GenomeSurveyResult(
        session_id=state["session_id"],
        mode="full",
        status="completed",
        confidence="high",
        input_asset_refs=input_refs,
        candidate_methods=FULL_SURVEY_METHODS,
        estimates=estimates,
        measured_estimates=measured_estimates,
        provided_overrides=provided_overrides,
        estimate_sources=estimate_sources,
        estimate_source_paths=estimate_source_paths,
        genome_size_prior=prior_update.get("genome_size_prior"),
        genome_size_source=prior_update.get("genome_size_source"),
        genome_size_source_path=prior_update.get("genome_size_source_path"),
        notes=notes,
        metadata={
            "input_family": input_family,
            "result_kind": "provided_only",
        },
    )
    return _record_result(
        state,
        result,
        {
            "status": "completed",
            "mode": result.mode,
            "confidence": result.confidence,
            **prior_update,
            "skip_reason": None,
            "candidate_methods": result.candidate_methods,
            "executed_methods": [],
            "substeps": {
                "kmer_count": {
                    "name": "kmer_count",
                    "status": "skipped",
                    "skip_reason": skip_reason,
                    "method_name": JELLYFISH_METHOD,
                },
                "genome_model": {
                    "name": "genome_model",
                    "status": "skipped",
                    "skip_reason": skip_reason,
                    "method_name": GENOMESCOPE_METHOD,
                },
            },
            "estimates": result.estimates,
            "measured_estimates": result.measured_estimates,
            "provided_overrides": result.provided_overrides,
            "estimate_sources": result.estimate_sources,
            "estimate_source_paths": result.estimate_source_paths,
            "notes": result.notes,
            "survey_input_family": input_family,
            "survey_input_refs": input_refs,
        },
    )


def write_full_survey_result(state: TopLevelState) -> StateUpdate:
    """Write completed full survey result after local execution."""
    survey_out = _genome_survey_output(state)
    if survey_out.get("status") != "genomescope_collected":
        return {}

    explicit = resolve_explicit_genome_size(state)
    fit = read_fit(
        state, survey_out, provided=explicit["value_bp"] if explicit else None
    )
    parsed, fit_parameters, audit = fit.summary, fit.parameters, fit.audit
    assessment, selected = fit.assessment, fit.selected
    input_family = survey_out.get("survey_input_family")
    stats_ref = survey_out.get("kmer_stats_ref")
    totals = survey_out.get("survey_read_counts")
    review = review_survey(
        state,
        survey_out,
        parsed,
        assessment,
        fit_parameters,
        audit=audit,
        peaks=fit.peaks,
    )
    # The expert chooses the working size. Keep the underlying GenomeScope
    # measurement and its diagnostics intact in the result artifact.
    fit_warnings = assessment["warnings"]
    if review["status"] == "estimated" and not explicit:
        selected = review["genome_size_bp"]
        review["fit_validation"] = assessment["validation"]
        assessment["decision_reason"] = "expert_estimate"
        assessment["validation"] = "usable"
        assessment["warnings"] = []
    elif review["status"] == "unavailable" and not explicit:
        selected = None
        assessment["decision_reason"] = "unavailable"
        assessment["validation"] = "unavailable"
    profiles = (
        primary_profiles(survey_out, fit)
        if needs_assembly_profiles(state, survey_out)
        else {}
    )
    review_refs = {"expert_review_ref": review["ref"]} if "ref" in review else {}
    candidate = dict(parsed.estimates)
    candidate["genome_size"] = (
        selected if assessment["validation"] == "usable" else None
    )
    if assessment["validation"] == "review_required":
        candidate["heterozygosity"] = None
        candidate["repeat_fraction"] = None
    estimates, provided_overrides, estimate_sources, estimate_source_paths = (
        _merge_provided_overrides(state, candidate)
    )
    if review["status"] == "unavailable" and not explicit:
        prior_update: GenomeSizePriorUpdate = {
            "status": "failed",
            "error_code": GENOME_SIZE_UNAVAILABLE,
            "genome_size_prior": None,
            "genome_size_source": None,
            "reason": "survey_expert_size_unavailable",
        }
    elif assessment["decision_reason"] == "withheld":
        prior_update = {
            "genome_size_prior": None,
            "genome_size_source": None,
            "reason": "survey_genome_size_requires_review",
        }
    else:
        prior_update = _genome_size_prior_update(
            estimates,
            "genomescope_genome_size_unavailable",
            estimate_sources=estimate_sources,
            estimate_source_paths=estimate_source_paths,
        )
    confidence: Literal["low", "none"] = (
        "none" if assessment["validation"] == "unavailable" else "low"
    )
    notes = [
        "full_mode_uses_available_short_or_long_genomic_reads",
        "executed_jellyfish_and_genomescope",
        *fit_warnings,
    ]
    if input_family == "long_reads":
        notes.append("long_read_kmer_survey_low_confidence")
    if provided_overrides:
        notes.append("provided_values_override_corresponding_survey_estimates")

    short_spectrum = fit.spectrum if input_family == "short_reads" else None
    result = GenomeSurveyResult(
        session_id=state["session_id"],
        mode="full",
        status="completed",
        confidence=confidence,
        input_asset_refs=survey_out.get("survey_input_refs", []),
        candidate_methods=FULL_SURVEY_METHODS,
        estimates=estimates,
        measured_estimates=parsed.estimates,
        survey_assessment=assessment,
        provided_overrides=provided_overrides,
        estimate_sources=estimate_sources,
        estimate_source_paths=estimate_source_paths,
        genome_size_prior=prior_update.get("genome_size_prior"),
        genome_size_source=prior_update.get("genome_size_source"),
        genome_size_source_path=prior_update.get("genome_size_source_path"),
        notes=notes,
        metadata={
            "input_family": input_family,
            "input_members": survey_out.get("input_members", []),
            "expert_review": review,
            "model_parameters": fit_parameters,
            "long_read_profiles": profiles,
            "short_read_spectrum": short_spectrum,
            "kmer_stats_ref": stats_ref,
            "count_audit": audit,
            "read_counts": totals,
            "genomescope_model_ref": survey_out.get("genomescope_model_ref"),
            "survey_parameters": survey_out.get("survey_parameters", {}),
            "executed_methods": FULL_SURVEY_METHODS,
            "kmer_hist_ref": survey_out.get("kmer_hist_artifact_ref"),
            "genomescope_summary_ref": survey_out.get("genomescope_summary_ref"),
        },
    )
    if prior_update.get("status") == "failed":
        return _update_genome_survey_output(
            state,
            {
                **prior_update,
                **review_refs,
                "survey_assessment": assessment,
                "estimates": result.estimates,
                "measured_estimates": result.measured_estimates,
                "provided_overrides": result.provided_overrides,
                "estimate_sources": result.estimate_sources,
                "estimate_source_paths": result.estimate_source_paths,
                "notes": result.notes,
            },
        )
    return _record_result(
        state,
        result,
        {
            "status": "completed",
            "mode": result.mode,
            "confidence": result.confidence,
            **prior_update,
            **review_refs,
            "skip_reason": None,
            "candidate_methods": result.candidate_methods,
            "executed_methods": FULL_SURVEY_METHODS,
            "long_read_profiles": profiles,
            "short_read_spectrum": short_spectrum,
            "survey_assessment": assessment,
            "estimates": result.estimates,
            "measured_estimates": result.measured_estimates,
            "provided_overrides": result.provided_overrides,
            "estimate_sources": result.estimate_sources,
            "estimate_source_paths": result.estimate_source_paths,
            "notes": result.notes,
        },
        preserve_artifact_refs=True,
    )


def write_survey_skip(state: TopLevelState) -> StateUpdate:
    """Use an explicit size only when no usable survey reads exist."""
    survey_out = _genome_survey_output(state)
    if survey_out.get("selected_mode") != "skipped_no_usable_reads":
        return {}

    genome_size = survey_out.get("genome_size_prior")
    source_path = survey_out.get("genome_size_source_path")
    result = GenomeSurveyResult(
        session_id=state["session_id"],
        mode="skipped",
        status="skipped",
        confidence="none",
        input_asset_refs=[],
        candidate_methods=[],
        estimates={"genome_size": genome_size},
        measured_estimates={},
        provided_overrides={"genome_size": genome_size},
        estimate_sources={"genome_size": "provided"},
        estimate_source_paths={"genome_size": source_path} if source_path else {},
        genome_size_prior=genome_size,
        genome_size_source="provided",
        genome_size_source_path=source_path,
        skip_reason="no_usable_survey_reads",
        notes=[
            "genome_survey_skipped_because_no_usable_short_or_long_genomic_reads_exist"
        ],
    )
    update = _record_result(
        state,
        result,
        {
            "status": "skipped",
            "mode": result.mode,
            "confidence": result.confidence,
            "genome_size_prior": survey_out.get("genome_size_prior"),
            "genome_size_source": "provided",
            "genome_size_source_path": survey_out.get("genome_size_source_path"),
            "skip_reason": result.skip_reason,
            "candidate_methods": [],
            "estimates": result.estimates,
            "measured_estimates": result.measured_estimates,
            "provided_overrides": result.provided_overrides,
            "estimate_sources": result.estimate_sources,
            "estimate_source_paths": result.estimate_source_paths,
            "notes": result.notes,
        },
    )
    skip_reason = result.skip_reason or "no_usable_survey_reads"
    step_id = current_workflow_step_id(state, expected_stage="genome_survey")
    update["skip_reasons"] = {
        **(state.get("skip_reasons") or {}),
        step_id: skip_reason,
    }
    return update


def commit_genome_survey(state: TopLevelState) -> StateUpdate:
    """Advance to assembly after survey planning, execution, or skip."""
    survey_out = _genome_survey_output(state)
    raw_cursor: dict[str, object] = dict(survey_out)
    committed_cursor = {
        key: value for key, value in raw_cursor.items() if key in COMMITTED_CURSOR_KEYS
    }
    outputs: dict[str, object] = {}
    for stage, cursor in (state.get("stage_outputs") or {}).items():
        outputs[stage] = cursor
    outputs["genome_survey"] = committed_cursor
    trace = append_route_trace(state, "genome_survey_stage")
    return {
        **advance_workflow_step(
            state,
            "genome_survey",
            outcome=(
                "skipped" if survey_out.get("status") == "skipped" else "completed"
            ),
            reason=(
                str(survey_out.get("skip_reason") or "no_usable_survey_reads")
                if survey_out.get("status") == "skipped"
                else None
            ),
        ),
        "route_trace": trace,
        "stage_outputs": validate_stage_outputs(outputs),
    }


def fail_genome_survey(state: TopLevelState) -> StateUpdate:
    """Stop the workflow on genome survey setup failure or preflight block."""
    survey_out = _genome_survey_output(state)
    status = survey_out.get("status", "failed")
    default_reason = {
        "blocked_env": "genome_survey blocked on missing conda environment",
        "missing_tool": "genome_survey blocked on missing tool",
    }.get(status, "genome_survey failed")
    return fail_workflow_step(
        state,
        "genome_survey",
        str(survey_out.get("reason", default_reason)),
    )


def _record_result(
    state: TopLevelState,
    result: GenomeSurveyResult,
    stage_payload: Mapping[str, object],
    *,
    preserve_artifact_refs: bool = False,
) -> StateUpdate:
    data_dir = Path(state.get("data_dir", "data"))
    # Expose the actual decision in inspect's existing artifact list, separate
    # from the configured expert flag. Keep model prose in the result file.
    assessment = result.survey_assessment
    provenance = {
        "genome_size_source": result.genome_size_source,
        "expert_status": result.metadata.get("expert_review", {}).get(
            "status", "skipped"
        ),
    }
    if assessment:
        provenance.update(
            producer=assessment["producer"],
            validation=assessment["validation"],
            decision_reason=assessment["decision_reason"],
            genome_size_bp=result.genome_size_prior,
        )
    published = publish_stage_json(
        state,
        "genome_survey",
        stage_artifacts_dir(state, "genome_survey", "genome_survey_result.json"),
        result.model_dump(mode="json"),
        method_name=GENOME_SURVEY_METHOD,
        artifact_type="genome_survey_result",
        metadata={
            "mode": result.mode,
            "confidence": result.confidence,
            "skip_reason": result.skip_reason,
            "provenance": provenance,
        },
    )
    record_registered_artifacts(data_dir, state["session_id"], [published.ref])
    artifact_refs = [str(published.path)]
    review_ref = stage_payload.get("expert_review_ref")
    if isinstance(review_ref, dict):
        artifact_refs.insert(0, str(resolve_run_ref(state, review_ref["path_ref"])))
    if preserve_artifact_refs:
        artifact_refs = [
            *list(_genome_survey_output(state).get("artifact_refs") or []),
            *artifact_refs,
        ]

    return _update_genome_survey_output(
        state,
        {
            **stage_payload,
            "result_artifact_ref": str(published.path),
            "artifact_refs": artifact_refs,
        },
    )


def _validate_methods(method_names: list[str]) -> str | None:
    registry = load_descriptor_registry()
    for method_name in method_names:
        if method_name not in registry.methods:
            return f"descriptor missing: {method_name}"
    return None


def _effective_ploidy(state: TopLevelState, survey_out: GenomeSurveyCursor) -> object:
    """Resolve explicit survey ploidy, falling back to shared species facts."""
    raw_params = survey_out.get("survey_parameters") or {}
    if "ploidy" in raw_params and raw_params["ploidy"] is not None:
        return raw_params["ploidy"]
    shared = state.get("shared_parameters")
    if hasattr(shared, "species_facts"):
        facts = getattr(shared, "species_facts", None)
        if facts is not None and getattr(facts, "ploidy", None) is not None:
            return facts.ploidy
    elif isinstance(shared, Mapping):
        facts = shared.get("species_facts")
        if isinstance(facts, Mapping) and facts.get("ploidy") is not None:
            return facts["ploidy"]
    return 2


def _survey_parameters(
    survey_out: GenomeSurveyCursor,
    *,
    default_ploidy: object = 2,
) -> tuple[SurveyParametersCursor, str | None]:
    raw_params = survey_out.get("survey_parameters") or {}
    kmer_size = raw_params.get("kmer_size")
    if kmer_size is None:
        return (
            {},
            "genome_survey local execution requires explicit "
            "survey_parameters.kmer_size",
        )
    hash_size = raw_params.get("hash_size")
    if hash_size is None:
        return (
            {},
            "genome_survey local execution requires explicit "
            "survey_parameters.hash_size",
        )
    threads = raw_params.get("threads", 1)
    ploidy = raw_params.get("ploidy", default_ploidy)
    if (
        not isinstance(kmer_size, int)
        or isinstance(kmer_size, bool)
        or not isinstance(threads, int)
        or isinstance(threads, bool)
        or kmer_size <= 0
        or threads <= 0
    ):
        return (
            {},
            "genome_survey local execution requires positive kmer_size and threads",
        )
    if not isinstance(ploidy, int) or isinstance(ploidy, bool) or not 1 <= ploidy <= 6:
        return (
            {},
            "genome_survey local execution requires integer ploidy between 1 and 6",
        )
    return {
        "kmer_size": kmer_size,
        "threads": threads,
        "hash_size": hash_size,
        "ploidy": ploidy,
    }, None


def _asset_ids(assets: list[SurveyAssetCursor]) -> list[str]:
    return [asset.get("asset_id", "") for asset in assets if asset.get("asset_id")]


def _merge_provided_overrides(
    state: TopLevelState,
    measured_estimates: EstimateMap,
) -> tuple[
    EstimateMap,
    EstimateMap,
    dict[str, EstimateSource],
    dict[str, str],
]:
    """Overlay TUI/operator values while retaining raw survey measurements."""

    estimates = dict(measured_estimates)
    provided_overrides: EstimateMap = {}
    estimate_sources: dict[str, EstimateSource] = {
        key: "survey" for key, value in measured_estimates.items() if value is not None
    }
    estimate_source_paths: dict[str, str] = {}

    explicit = resolve_explicit_genome_size(state)
    if explicit is not None:
        estimates["genome_size"] = explicit["value_bp"]
        provided_overrides["genome_size"] = explicit["value_bp"]
        estimate_sources["genome_size"] = "provided"
        estimate_source_paths["genome_size"] = explicit["source_path"]

    return estimates, provided_overrides, estimate_sources, estimate_source_paths


def _genome_size_prior_update(
    estimates: EstimateMap,
    reason: str,
    *,
    estimate_sources: dict[str, EstimateSource] | None = None,
    estimate_source_paths: dict[str, str] | None = None,
) -> GenomeSizePriorUpdate:
    survey_size = estimates.get("genome_size")
    if survey_size:
        source = (estimate_sources or {}).get("genome_size", "survey")
        update: GenomeSizePriorUpdate = {
            "genome_size_prior": int(survey_size),
            "genome_size_source": source,
        }
        source_path = (estimate_source_paths or {}).get("genome_size")
        if source_path:
            update["genome_size_source_path"] = source_path
        return update

    return {
        "status": "failed",
        "error_code": GENOME_SIZE_UNAVAILABLE,
        "genome_size_prior": None,
        "genome_size_source": None,
        "reason": reason,
    }
