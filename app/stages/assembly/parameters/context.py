"""Build the typed Assembly parameter-recommendation context."""

from __future__ import annotations

from typing import Literal, cast

from pydantic import TypeAdapter

from app.domains.assembly.constants import HIFIASM_METHOD
from app.domains.assembly.inputs import AssemblySampleEvidence
from app.domains.assembly.material_query import (
    prior_material_output,
    resolved_material_context,
)
from app.domains.assembly.selection import (
    PLATFORMS_BY_SHARED_READ_TYPE,
    ROUTE_TO_READ_TYPE,
    AssemblySelection,
    SelectedAssemblyRoute,
    validate_assembly_selection,
)
from app.schemas.parameter_recommendation import (
    AssemblyRecommendationContext,
    RecommendationRetryContext,
)
from app.schemas.state import TopLevelState
from app.schemas.survey import BoundLongReadProfile, LongReadProfile, SurveyPlatform
from app.stages.assembly.state import AssemblyStageCursor, assembly_stage_output

AssemblyContextRoute = SelectedAssemblyRoute
AssemblyTargetLevel = Literal["draft", "near_t2t", "strict_t2t"]

_ASSEMBLY_ROUTES = frozenset(ROUTE_TO_READ_TYPE)
_TARGET_LEVELS = frozenset({"draft", "near_t2t", "strict_t2t"})


def build_assembly_recommendation_context(
    state: TopLevelState,
    *,
    assembly_out: AssemblyStageCursor | None = None,
    retry_context: RecommendationRetryContext | None = None,
) -> AssemblyRecommendationContext:
    """Build context only from the canonical selection and explicit stage fields."""

    if assembly_out is None:
        assembly_out = assembly_stage_output(state)

    selection = _require_selection(assembly_out.get("assembly_selection"))
    assembly_route = _require_route(
        assembly_out.get("selected_route") or assembly_out.get("assembly_route")
    )
    target_level = _require_target_level(assembly_out.get("target_level"))

    # Invalid legacy bindings still go through the executor's blocked_param path.
    threads = assembly_out.get("threads")
    material = resolved_material_context(assembly_out)
    phased = selection.primary_method == HIFIASM_METHOD and material.phasing_mode in {
        "hic",
        "trio",
    }
    return AssemblyRecommendationContext(
        stage="assembly",
        assembly_route=assembly_route,
        read_type=selection.read_type,
        target_level=target_level,
        threads=threads if threads is not None and threads > 0 else None,
        memory_gb=assembly_out.get("memory_gb"),
        output_mode="phased_haplotypes" if phased else "collapsed_primary",
        output_goal=assembly_out.get("output_goal"),
        sample_evidence=AssemblySampleEvidence.model_validate(
            assembly_out["sample_evidence"]
        )
        if assembly_out.get("sample_evidence")
        else None,
        material_inputs=material,
        long_read_profiles=_bound_long_read_profiles(state, assembly_out, selection),
        retry=retry_context,
    )


_PROFILES = TypeAdapter(dict[SurveyPlatform, BoundLongReadProfile])
_ReadRole = Literal["primary", "ultralong"]


def _bound_long_read_profiles(
    state: TopLevelState, assembly: AssemblyStageCursor, selection: AssemblySelection
) -> dict[_ReadRole, LongReadProfile] | None:
    """Match exact material identities after route selection, without exposing IDs."""
    survey = prior_material_output(state, "genome_survey")
    if (
        not survey
        or survey.get("status") != "completed"
        or not survey.get("long_read_profiles")
    ):
        return None
    profiles = _PROFILES.validate_python(survey["long_read_profiles"])
    ids = assembly.get("assembly_input_member_ids", {})
    platforms = assembly.get("assembly_input_member_platforms", {})
    bound: dict[_ReadRole, LongReadProfile] = {}
    for platform, record in profiles.items():
        if platform != record["profile"]["platform"]:
            raise ValueError("Survey long-read profile platform mismatch")
        role: _ReadRole
        if platform in PLATFORMS_BY_SHARED_READ_TYPE[selection.read_type]:
            role = "primary"
        elif platform == "ont" and assembly.get("use_ultralong_ont"):
            role = "ultralong"
        else:
            continue
        members = ids.get(role, [])
        if (
            members
            and sorted(members) == sorted(record["member_ids"])
            and platforms.get(role) == [platform] * len(members)
        ):
            profile = record["profile"].copy()
            # Identity diagnostics belong to the Survey artifact. Platform
            # comparisons do not require an individual ID in the manifest.
            profile["warnings"] = [
                warning
                for warning in profile["warnings"]
                if warning
                not in {
                    "sample_metadata_incomplete",
                    "multiple_individuals",
                    "unverified_sample_merge",
                }
            ]
            if "intervals" in profile:
                profile["intervals"] = {
                    name: interval
                    for name, interval in profile["intervals"].items()
                    if not (interval["lower"] == interval["upper"] == profile.get(name))
                }
            bound[role] = profile
    return bound or None


def _require_selection(raw: object) -> AssemblySelection:
    if raw is None:
        raise ValueError("assembly recommendation context requires assembly_selection")
    try:
        return validate_assembly_selection(raw)
    except ValueError as exc:
        raise ValueError(
            "assembly recommendation context has invalid assembly_selection"
        ) from exc


def _require_route(raw: object) -> AssemblyContextRoute:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(
            "assembly recommendation context requires explicit assembly_route"
        )
    route = raw.strip().lower()
    if route not in _ASSEMBLY_ROUTES:
        raise ValueError(
            f"assembly recommendation context has unknown assembly_route {raw!r}"
        )
    return route


def _require_target_level(raw: object) -> AssemblyTargetLevel:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(
            "assembly recommendation context requires explicit target_level"
        )
    target_level = raw.strip().lower()
    if target_level not in _TARGET_LEVELS:
        raise ValueError(
            f"assembly recommendation context has unknown target_level {raw!r}"
        )
    return cast(AssemblyTargetLevel, target_level)
