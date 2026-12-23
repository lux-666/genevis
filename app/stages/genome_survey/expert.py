"""Persist and replay an advisory interpretation of local Survey evidence."""

from __future__ import annotations

import json
from typing import Any

from app.control.stage_seeds import assembly_parameter_policy
from app.llm.json_response import (
    ModelResponseRecord,
    model_response_record,
    parse_json_object,
    validate_model_response_record,
)
from app.llm.survey import SurveyExpert, SurveyOpinion
from app.llm.transaction import recover_or_invoke_response
from app.schemas.artifacts import (
    GENOME_SURVEY_EXPERT_REVIEW,
    ArtifactRef,
)
from app.schemas.state import TopLevelState
from app.schemas.survey import SurveyAssessment, SurveySizeEvidence
from app.stages.base import absolute_data_dir, publish_stage_json, stage_artifacts_dir
from app.stages.genome_survey.state import GenomeSurveyCursor
from app.stages.genome_survey.summary import GenomeScopeSummary
from app.storage.artifacts import (
    record_registered_artifacts,
    recover_published_artifact,
)

_STAGE = "genome_survey"
_METHOD = "genome_survey.expert_review"
_FILE = "survey_expert_review.json"


def _review_once(
    state: TopLevelState, expert: SurveyExpert
) -> tuple[ArtifactRef, SurveyOpinion | None]:
    """Reuse a committed exchange after a stale checkpoint, including failures."""
    data_dir, session = absolute_data_dir(state), state["session_id"]
    destination = stage_artifacts_dir(state, _STAGE, _FILE)
    messages = expert.messages()

    def recover() -> tuple[ArtifactRef, dict[str, Any]] | None:
        previous = recover_published_artifact(
            data_dir,
            session,
            destination,
            stage=_STAGE,
            method_name=_METHOD,
            artifact_type=GENOME_SURVEY_EXPERT_REVIEW,
        )
        if previous is None:
            return None
        saved = json.loads(previous.path.read_text(encoding="utf-8"))
        if saved["messages"] != messages:
            raise ValueError("survey expert review evidence or prompt changed")
        return previous.ref, saved["response"]

    def invoke() -> ModelResponseRecord:
        result = expert.invoke(messages)
        return model_response_record(
            schema_version=1,
            raw_response=result.raw_response,
            valid=result.valid,
            error=result.error,
            model_id=result.model_id,
            model_call=result.model_call.model_dump(mode="json"),
        )

    ref, response = recover_or_invoke_response(
        recover=recover,
        invoke=invoke,
        restore=lambda saved: validate_model_response_record(
            saved, expected_schema_version=1, label="survey expert review"
        ),
        publish=lambda record: (
            publish_stage_json(
                state,
                _STAGE,
                destination,
                {"messages": messages, "response": record},
                method_name=_METHOD,
                artifact_type=GENOME_SURVEY_EXPERT_REVIEW,
            ).ref
        ),
    )
    if response["validity"] != "parsed":
        return ref, None
    return ref, expert.parse_opinion(parse_json_object(response["raw_response"]))


def _long_read_comparisons(survey: GenomeSurveyCursor) -> dict[str, Any]:
    """Only expose successful supplementary fits, without read IDs or verdicts."""
    comparisons: dict[str, Any] = {}
    for platform, size in survey.get("expert_size_intervals", {}).items():
        bound = survey.get("long_read_profiles", {}).get(platform)
        if not bound or bound["profile"]["validation"] != "usable":
            continue
        comparisons[platform] = {
            key: value
            for key, value in bound["profile"].items()
            if key
            in {
                "kmer_size",
                "model_fit",
                "intervals",
                "read_error_rate",
                "heterozygosity",
                "repeat_fraction",
                "model_kcov",
                "lower_peak",
                "dominant_peak",
            }
        }
        comparisons[platform]["genome_size_interval"] = size
        comparisons[platform]["overlaps_primary"] = (
            survey.get("survey_input_family") == "long_reads"
        )
    return comparisons


def review_survey(
    state: TopLevelState,
    survey: GenomeSurveyCursor,
    summary: GenomeScopeSummary,
    assessment: SurveyAssessment,
    parameters: dict[str, dict[str, float]],
    *,
    audit: dict[str, int | float] | None = None,
    peaks: list[dict[str, int]] | None = None,
) -> dict[str, Any]:
    """A review can withhold a measurement but cannot promote a candidate."""
    if assembly_parameter_policy(state) == "deterministic_baseline":
        return {"status": "deterministic_baseline"}
    if not survey.get("expert_review"):
        return {"status": "disabled"}
    shared = state.get("shared_parameters") or {}
    if not isinstance(shared, dict):
        shared = shared.model_dump(mode="json")
    species = shared.get("species_facts") or {}
    name = str(species.get("scientific_name") or "").strip()
    candidates: dict[str, Any] = {}
    for raw in survey.get("size_evidence", []):
        item = SurveySizeEvidence.model_validate(raw)
        if name and name.casefold() == item.scientific_name.casefold():
            candidates[f"measurement_{len(candidates) + 1}"] = {
                "basis": "local_haploid_measurement",
                **item.model_dump(mode="json"),
            }
    for peak in peaks or []:
        candidates[f"peak_{peak['multiplicity']}"] = {
            "basis": "unverified_peak_hypothesis",
            **peak,
        }
    counts = survey.get("survey_read_counts")
    evidence = {
        "species": {
            k: species[k]
            for k in ("scientific_name", "taxon_id", "ploidy")
            if species.get(k) is not None
        },
        "measured": summary.estimates,
        # Keep adoption decisions and rule-generated verdicts out of the
        # independent review. Only transmit observations and sample issues.
        "survey": {
            k: v
            for k, v in assessment.items()
            if k
            in {
                "producer",
                "input_family",
                "sample_roles",
                "kmer_size",
                "model_ploidy",
                "intervals",
                "model_fit",
            }
        },
        "input_warnings": survey.get("input_warnings", []),
        "model_parameters": parameters,
        "count_audit": audit,
        "read_counts_source": counts["source"] if counts else None,
        "long_read_comparisons": _long_read_comparisons(survey),
        "candidates": candidates,
    }
    ref, opinion = _review_once(state, SurveyExpert(evidence))
    record_registered_artifacts(absolute_data_dir(state), state["session_id"], [ref])
    review: dict[str, Any] = {"ref": ref.model_dump(mode="json")}
    if opinion is None:
        assessment["warnings"].append("expert_review_unavailable")
        return {**review, "status": "unavailable"}
    assessment["expert_verdict"] = opinion.verdict
    if opinion.verdict != "supported":
        assessment["warnings"].append(
            "expert_disputes_survey"
            if opinion.verdict == "questionable"
            else "expert_evidence_insufficient"
        )
        if assessment["validation"] == "usable":
            assessment["validation"] = "review_required"
            if assessment["decision_reason"] != "provided_prior":
                assessment["decision_reason"] = "withheld"
    return {
        **review,
        "status": "reviewed",
        **opinion.model_dump(mode="json"),
        "advisory_candidate": candidates.get(opinion.candidate_id or ""),
    }
