"""Platform-specific GenomeScope evidence for downstream Assembly parameters."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import get_args

from app.control.stage_seeds import assembly_parameter_policy
from app.domains.assembly.inputs import HifiasmInputConfig
from app.domains.assembly.selection import (
    PLATFORMS_BY_SHARED_READ_TYPE,
    normalize_read_type,
)
from app.schemas.shared_parameters import SharedParameters
from app.schemas.state import StateUpdate, TopLevelState, validate_stage_outputs
from app.schemas.survey import (
    BoundLongReadProfile,
    KmerSpectrum,
    LongReadProfile,
    SurveyAssessment,
    SurveyPlatform,
)
from app.stages.base import absolute_data_dir
from app.stages.genome_survey import diagnostics
from app.stages.genome_survey.diagnostics import (
    count_audit,
    fitted_coverage,
    model_parameters,
    summarize_spectrum,
)
from app.stages.genome_survey.inputs import survey_members, survey_role
from app.stages.genome_survey.state import (
    GenomeSurveyCursor,
    SurveyAssetCursor,
    SurveyRunCursor,
    genome_survey_output,
)
from app.stages.genome_survey.summary import (
    GenomeScopeSummary,
    assess_summary,
    parse_genomescope_summary,
)
from app.stages.read_resolution import resolve_long_read_members
from app.storage.artifacts import resolve_artifact_ref


@dataclass
class SurveyFit:
    summary: GenomeScopeSummary
    parameters: dict[str, dict[str, float]]
    audit: dict[str, int | float] | None
    assessment: SurveyAssessment
    selected: int | None
    peaks: list[dict[str, int]]
    spectrum: KmerSpectrum | None


def read_fit(
    state: TopLevelState, survey_out: GenomeSurveyCursor, *, provided: int | None = None
) -> SurveyFit:
    """Use the same summary, parameter and count checks for all read sets."""
    parsed = parse_genomescope_summary(Path(survey_out["genomescope_summary_ref"]))
    data_dir, session = absolute_data_dir(state), state["session_id"]
    fit_parameters: dict[str, dict[str, float]] = {}
    if model_ref := survey_out.get("genomescope_model_ref"):
        fit_parameters, warnings = model_parameters(
            resolve_artifact_ref(data_dir, session, dict(model_ref))
        )
        parsed.notes.extend(warnings)
    parameters = survey_out.get("survey_parameters", {})
    kcov = fitted_coverage(fit_parameters)
    stats_ref = survey_out.get("kmer_stats_ref")
    audit = None
    peaks: list[dict[str, int]] = []
    totals = survey_out.get("survey_read_counts")
    hist_ref = survey_out.get("kmer_hist_artifact_ref")
    spectrum = None
    if hist_ref:
        bins = diagnostics.histogram_bins(
            resolve_artifact_ref(data_dir, session, dict(hist_ref))
        )
        audit, warnings, peaks = count_audit(
            bins,
            resolve_artifact_ref(data_dir, session, dict(stats_ref))
            if stats_ref
            else None,
            depth=kcov * parameters.get("ploidy", 2) if kcov else None,
            read_counts=(totals["bases"], totals["reads"]) if totals else None,
            ploidy=parameters.get("ploidy", 2),
            k=parameters["kmer_size"],
            error_rate=parsed.estimates.get("read_error_rate"),
        )
        spectrum = summarize_spectrum(bins, peaks, parameters["kmer_size"])
        parsed.notes.extend(warnings)
    assessment, selected = assess_summary(
        parsed,
        survey_out.get("input_warnings", []),
        provided=provided,
    )
    # Represent single observations alongside ranges *after* the adoption checks.
    # A point here carries no additional confidence or authority as a size prior.
    intervals = dict(parsed.intervals)
    for key, value in parsed.estimates.items():
        if value is not None and key not in intervals:
            intervals[key] = {
                "lower": value,
                "upper": value,
                "unit": "bp"
                if key == "genome_size" or key.endswith("_length")
                else "fraction",
            }
    assessment["intervals"] = intervals
    if kcov is not None:
        assessment["model_kcov"] = kcov
    if peaks:
        # Retain the observed modes even when no diploid pair is supported.
        assessment["observed_peaks"] = [
            {"multiplicity": p["multiplicity"], "distinct_kmers": p["distinct_kmers"]}
            for p in peaks
        ]
    if audit and "lower_peak" in audit:
        assessment["lower_peak"] = int(audit["lower_peak"])
        assessment["dominant_peak"] = int(audit["dominant_peak"])
        heights = {p["multiplicity"]: p["distinct_kmers"] for p in peaks}
        assessment["lower_to_dominant_height_ratio"] = (
            heights[assessment["lower_peak"]] / heights[assessment["dominant_peak"]]
        )
    input_family = survey_out.get("survey_input_family")
    if input_family:
        assessment["input_family"] = input_family
    assessment["sample_roles"] = sorted(
        {survey_role(m.get("sample_role")) for m in survey_out.get("input_members", [])}
    )
    if "kmer_size" in parameters:
        assessment["kmer_size"] = parameters["kmer_size"]
    if "ploidy" in parameters:
        assessment["model_ploidy"] = parameters["ploidy"]
    return SurveyFit(
        parsed, fit_parameters, audit, assessment, selected, peaks, spectrum
    )


def _profile(
    run: SurveyRunCursor,
    platform: SurveyPlatform,
    fit: SurveyFit | None,
) -> BoundLongReadProfile:
    members = run["resolved_assets"]["long_reads"]
    profile: LongReadProfile = {
        "platform": platform,
        "kmer_size": run["survey_parameters"]["kmer_size"],
        "validation": "unavailable",
        "warnings": ["long_read_profile_failed"],
        "model_fit": {},
    }
    if fit:
        profile["validation"] = fit.assessment["validation"]
        profile["warnings"] = fit.assessment["warnings"]
        profile["model_fit"] = fit.assessment["model_fit"]
        # Advisory ranges stay scoped to this read set, never an execution prior.
        if profile["validation"] != "unavailable":
            profile["intervals"] = fit.assessment["intervals"]
            if "observed_peaks" in fit.assessment:
                profile["observed_peaks"] = fit.assessment["observed_peaks"]
        if profile["validation"] == "usable":
            for name in ("heterozygosity", "repeat_fraction", "read_error_rate"):
                if (value := fit.summary.estimates.get(name)) is not None:
                    profile[name] = value
            if "model_kcov" in fit.assessment:
                profile["model_kcov"] = fit.assessment["model_kcov"]
            if "lower_peak" in fit.assessment:
                profile["lower_peak"] = fit.assessment["lower_peak"]
                profile["dominant_peak"] = fit.assessment["dominant_peak"]
                if "lower_to_dominant_height_ratio" in fit.assessment:
                    profile["lower_to_dominant_height_ratio"] = fit.assessment[
                        "lower_to_dominant_height_ratio"
                    ]
    record: BoundLongReadProfile = {
        "member_ids": [m["member_id"] for m in members],
        "profile": profile,
    }
    if fit and fit.spectrum and profile["validation"] != "unavailable":
        record["spectrum"] = fit.spectrum
    return record


def primary_profiles(
    run: GenomeSurveyCursor, fit: SurveyFit
) -> dict[SurveyPlatform, BoundLongReadProfile]:
    """Reuse an exact single-platform primary measurement without a second fit."""
    profiles = dict(run.get("long_read_profiles", {}))
    if run.get("survey_input_family") == "long_reads":
        members = run.get("resolved_assets", {}).get("long_reads", [])
        for platform in get_args(SurveyPlatform):
            if members and all(
                m.get("platform") == platform and m.get("member_id") for m in members
            ):
                if platform not in profiles:
                    profiles[platform] = _profile(run, platform, fit)
    return profiles


def _profile_targets(state: TopLevelState) -> dict[SurveyPlatform, list[str] | None]:
    """Restrict work to configured materials. An open route can still select either."""
    seed = (state.get("stage_seeds") or {}).get("assembly") or {}
    joint = HifiasmInputConfig.model_validate(seed.get("hifiasm_inputs") or {})
    shared = state.get("shared_parameters") or {}
    read_type = normalize_read_type(seed.get("assembly_route")) or normalize_read_type(
        shared.read_type
        if isinstance(shared, SharedParameters)
        else shared.get("read_type")
    )
    allowed = (
        PLATFORMS_BY_SHARED_READ_TYPE[read_type]
        if read_type
        else get_args(SurveyPlatform)
    )
    targets: dict[SurveyPlatform, list[str] | None] = {}
    if "pacbio_hifi" in allowed:
        hifi = seed.get("hifi_reads_ref")
        targets["pacbio_hifi"] = [hifi] if isinstance(hifi, str) else None
    if joint.ultralong_ont_reads_ref or ("ont" in allowed and not joint.joint):
        targets["ont"] = joint.ultralong_ont_reads_ref
    return targets


def _profile_reads(
    state: TopLevelState,
    reads: list[SurveyAssetCursor],
    platform: SurveyPlatform,
    override: list[str] | None,
) -> list[SurveyAssetCursor]:
    group = [r for r in reads if r.get("platform") == platform]
    if group and override:
        # Reuse Assembly's registry-to-QC translation for explicit HiFi or UL subsets.
        chosen = {
            m.member_id
            for m in resolve_long_read_members(state, override_paths=override)
        }
        group = [r for r in group if r["member_id"] in chosen]
    if any(r.get("format") in {"bam", "cram"} for r in group):
        return []
    return group


def needs_assembly_profiles(state: TopLevelState, run: GenomeSurveyCursor) -> bool:
    """Only the Survey immediately upstream of an enabled advisor provides profiles."""
    if assembly_parameter_policy(state) != "advisor":
        return False
    reads = run.get("resolved_assets", {}).get("long_reads", [])
    if not reads:
        return False
    for step in state["workflow_steps"][state["workflow_step_index"] + 1 :]:
        if step["stage"] == "genome_survey":
            break
        if step["stage"] == "assembly" and step["allow_local_execution"]:
            targets = _profile_targets(state)
            return any(r.get("platform") in targets for r in reads)
    return False


def _replace_run(state: TopLevelState, run: SurveyRunCursor) -> StateUpdate:
    # A merge here could leak a previous platform's optional model.txt or counts.
    return {
        "stage_outputs": validate_stage_outputs(
            {**state.get("stage_outputs", {}), "genome_survey": run}
        )
    }


def next_long_read_profile(state: TopLevelState) -> StateUpdate:
    """Cycle the same two method graphs once per additional assembly platform."""
    current = genome_survey_output(state)
    primary: SurveyRunCursor = current.get("primary_run", current)
    if active := current.get("profile_platform"):
        fit = (
            read_fit(state, current)
            if current["status"] == "genomescope_collected"
            else None
        )
        primary.setdefault("long_read_profiles", {})[active] = _profile(
            current,
            active,
            fit,
        )
        primary.setdefault("artifact_refs", []).extend(current.get("artifact_refs", []))

    reads = primary.get("resolved_assets", {}).get("long_reads", [])
    for platform, override in _profile_targets(state).items():
        if platform in primary.get("long_read_profiles", {}):
            continue
        group = _profile_reads(state, reads, platform, override)
        if not group:
            continue
        if primary.get("survey_input_family") == "long_reads" and group == reads:
            continue
        ids = [r["asset_id"] for r in group]
        members, warnings = survey_members(state, ids)
        run = GenomeSurveyCursor(
            status="local_execution_planned",
            profile_platform=platform,
            primary_run=primary,
            execution_mode=primary["execution_mode"],
            survey_parameters=primary["survey_parameters"],
            resolved_assets={"long_reads": group},
            survey_input_family="long_reads",
            survey_input_refs=ids,
            input_members=members,
            input_warnings=warnings,
        )
        if "env" in primary:
            run["env"] = primary["env"]
        return _replace_run(state, run)
    return _replace_run(state, primary) if active else {}
