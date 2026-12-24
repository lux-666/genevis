"""Routing helpers for the genome survey stage."""

from __future__ import annotations

from app.execution.evidence import recover_execution_result
from app.schemas.state import TopLevelState
from app.stages.genome_survey.profiles import needs_assembly_profiles
from app.stages.genome_survey.state import (
    GenomeSurveyCursor,
    genome_survey_output,
)
from app.workflow import is_terminal_failure


def _output(state: TopLevelState) -> GenomeSurveyCursor:
    return genome_survey_output(state)


def route_after_resolve(state: TopLevelState) -> str:
    """Route after resolving survey inputs."""
    return "fail" if is_terminal_failure(_output(state).get("status")) else "select"


def route_after_select(state: TopLevelState) -> str:
    """Route to the selected survey contract writer."""
    survey_out = _output(state)
    if is_terminal_failure(survey_out.get("status")):
        return "fail"
    mode = survey_out.get("selected_mode")
    if mode == "full":
        return "full"
    return "skip"


def route_after_full_plan(state: TopLevelState) -> str:
    """Route after planning full survey."""
    status = _output(state).get("status")
    if is_terminal_failure(status):
        return "fail"
    if status == "local_execution_planned":
        return "jellyfish"
    return "commit"


def _profile_failure_route(state: TopLevelState) -> str:
    """Unsuitable-read or recorded tool failures are optional; integrity stays fatal."""
    output = _output(state)
    if output.get("profile_platform"):
        if output.get("failure_kind") == "unsuitable_reads":
            return "profiles"
        for attempt in output.get("execution_attempts", []):
            ref = attempt.get("frozen_attempt_ref")
            if attempt.get("status") == "execution_failed" and isinstance(ref, dict):
                result = recover_execution_result(
                    state,
                    stage="genome_survey",
                    method_name=str(attempt["method_id"]),
                    attempt_id=str(attempt["attempt_id"]),
                    frozen_attempt_ref=ref,
                )
                if (
                    result
                    and not result.boundary_failure
                    and not result.evidence.success
                ):
                    return "profiles"
    return "fail"


def route_after_profile(state: TopLevelState) -> str:
    return "jellyfish" if _output(state).get("profile_platform") else "write_result"


def route_after_jellyfish(state: TopLevelState) -> str:
    """Route after the Jellyfish method subgraph returns."""
    status = _output(state).get("status")
    if is_terminal_failure(status):
        return _profile_failure_route(state)
    return "genomescope" if status == "jellyfish_collected" else "fail"


def route_after_genomescope(state: TopLevelState) -> str:
    """Route after the GenomeScope method subgraph returns."""
    run = _output(state)
    if is_terminal_failure(run.get("status")):
        return _profile_failure_route(state)
    if run.get("status") != "genomescope_collected":
        return "fail"
    if run.get("profile_platform") or needs_assembly_profiles(state, run):
        return "profiles"
    return "write_result"


def route_after_plan(state: TopLevelState) -> str:
    """Route after writing a survey result or skip record."""
    return "fail" if is_terminal_failure(_output(state).get("status")) else "commit"
