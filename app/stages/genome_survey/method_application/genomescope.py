"""GenomeScope model method subgraph and implementation."""

from __future__ import annotations

import shlex
from pathlib import Path

from langgraph.graph.state import CompiledStateGraph

from app.control.workflow_plan import current_workflow_step_id
from app.execution.env_dispatch import resolve_method_env
from app.execution.input_integrity import artifact_input_dependency
from app.execution.lifecycle import (
    MethodExecutionLifecycle,
    build_method_graph,
    freeze_method_attempts,
    load_method_executions,
)
from app.execution.method_outcomes import (
    MethodOutcome,
    has_execution_result,
    method_is_selected,
)
from app.execution.method_runner import build_frozen_attempt
from app.schemas.artifacts import (
    GENOME_SURVEY_KMER_DB,
    GENOME_SURVEY_KMER_HIST,
    GENOME_SURVEY_MODEL_PARAMETERS,
    GENOME_SURVEY_MODEL_SUMMARY,
    ArtifactMeta,
    ArtifactRefJson,
)
from app.schemas.execution import ArtifactInputDependency
from app.schemas.state import StateUpdate, TopLevelState
from app.stages.base import absolute_data_dir, record_attempt_success, stage_work_dir
from app.stages.genome_survey.constants import GENOMESCOPE_METHOD
from app.stages.genome_survey.diagnostics import mean_read_length
from app.stages.genome_survey.method_application.support import (
    attempt_artifacts,
    survey_output,
    update_survey_output,
)
from app.storage.artifacts import publish_or_recover_work_artifact
from app.workflow import is_terminal_failure

METHOD_NAME = GENOMESCOPE_METHOD
FROZEN_STATUS = "genomescope_frozen"
RAN_STATUS = "genomescope_ran"
COLLECTED_STATUS = "genomescope_collected"


def genomescope_outcome(state: TopLevelState) -> MethodOutcome | None:
    """Return GenomeScope's disposition without settling a retry path."""

    if not method_is_selected(state, METHOD_NAME):
        return None
    output = survey_output(state)
    if output.get("profile_platform"):
        return None  # The primary run owns the method disposition.
    substep = (output.get("substeps") or {}).get("genome_model") or {}
    if substep.get("status") == "executed":
        return MethodOutcome(METHOD_NAME, "completed")
    if substep.get("status") == "skipped":
        return MethodOutcome(
            METHOD_NAME,
            "skipped",
            reason=str(substep.get("skip_reason") or "local_execution_not_enabled"),
        )
    if output.get("status") == "skipped":
        return MethodOutcome(METHOD_NAME, "skipped", reason="no_usable_reads")
    if not is_terminal_failure(output.get("status")):
        return None
    if not has_execution_result(output, METHOD_NAME):
        return MethodOutcome(METHOD_NAME, "not_started")
    return MethodOutcome(
        METHOD_NAME,
        "failed",
        reason=str(output.get("reason") or "genomescope_failed"),
    )


LIFECYCLE = MethodExecutionLifecycle(
    stage="genome_survey",
    name="genomescope",
    method_name=METHOD_NAME,
    frozen_status=FROZEN_STATUS,
    ran_status=RAN_STATUS,
    outcome_policy=genomescope_outcome,
)


def build_genomescope_graph() -> CompiledStateGraph[
    TopLevelState, None, TopLevelState, TopLevelState
]:
    return build_method_graph(
        LIFECYCLE,
        freeze_genomescope_attempt,
        collect_genomescope_artifacts,
    )


def freeze_genomescope_attempt(state: TopLevelState) -> StateUpdate:
    """Freeze the GenomeScope model attempt."""
    output = survey_output(state)
    if output.get("status") != "jellyfish_collected":
        return {}

    session_id = state["session_id"]
    data_dir = absolute_data_dir(state)
    env_spec, _packages, blocked = resolve_method_env(
        dict(output),
        stage="genome_survey",
        method_name=METHOD_NAME,
        workflow_step_id=current_workflow_step_id(
            state, expected_stage="genome_survey"
        ),
        session_id=session_id,
        data_dir=data_dir,
        input_manifest_ref=state.get("input_manifest_ref", ""),
    )
    if blocked is not None:
        return update_survey_output(state, blocked)

    platform = output.get("profile_platform")
    run_name = f"genomescope_{platform}" if platform else "genomescope"
    working_dir = stage_work_dir(state, "genome_survey", run_name)
    working_dir.mkdir(parents=True, exist_ok=True)

    params = output["survey_parameters"]
    output_dir = working_dir / "output"
    summary_path = output_dir / "summary.txt"
    script_path = working_dir / "run_genomescope.sh"
    raw_histogram = shlex.quote(str(Path(output["kmer_hist_path"])))
    model_histogram = shlex.quote(str(working_dir / "kmer_hist.filtered.tsv"))
    k = int(params["kmer_size"])
    out = shlex.quote(str(output_dir))
    if params.get("ploidy", 2) != 2:
        return update_survey_output(
            state,
            {"status": "failed", "reason": "GenomeScope 1 requires diploid input"},
        )
    totals = output.get("survey_read_counts")
    if not totals or totals["reads"] <= 0:
        return update_survey_output(
            state,
            {
                "status": "failed",
                "failure_kind": "unsuitable_reads",
                "reason": "GenomeScope 1 needs read totals",
            },
        )
    read_length = mean_read_length(totals["bases"], totals["reads"])
    if read_length <= k:
        return update_survey_output(
            state,
            {
                "status": "failed",
                "failure_kind": "unsuitable_reads",
                "reason": "GenomeScope 1 requires mean read length > k",
            },
        )
    # v1 reads space-delimited rows and unconditionally drops the final row.
    # Append an empty end bin so the last real multiplicity is retained.
    normalize = "awk '$1 > 0 {print $1, $2; last=$1} END {if (last) print last+1, 0}'"
    command = f"genomescope.R {model_histogram} {k} {read_length} {out} -1"
    script_path.write_text(
        "set -e\n"
        f"mkdir -p {out}\n"
        f"{normalize} {raw_histogram} > {model_histogram}\n"
        f"{command}\n"
        f"test -s {shlex.quote(str(summary_path))}\n",
        encoding="utf-8",
    )
    script_path.chmod(0o755)

    try:
        db_dependency = _artifact_dependency(
            state,
            output["kmer_db_artifact_ref"],
            output["kmer_db_path"],
            expected_type=GENOME_SURVEY_KMER_DB,
        )
        input_dependency = _artifact_dependency(
            state,
            output["kmer_hist_artifact_ref"],
            output["kmer_hist_path"],
            expected_type=GENOME_SURVEY_KMER_HIST,
        )
    except (OSError, ValueError) as exc:
        return update_survey_output(
            state,
            {
                "status": "failed",
                "failure_kind": "invalid_input",
                "reason": f"GenomeScope artifact dependency is invalid: {exc}",
            },
        )
    attempt = build_frozen_attempt(
        attempt_id=f"{session_id}:genome_survey:{run_name}",
        session_id=session_id,
        stage="genome_survey",
        method_name=METHOD_NAME,
        script_path=script_path,
        working_dir=working_dir,
        expected_outputs=[summary_path],
        env=output.get("env"),
        env_spec=env_spec,
        input_dependencies=[input_dependency],
        metadata={
            "kmer_hist_path": output.get("kmer_hist_path"),
            "summary_path": str(summary_path),
            "engine": "genomescope1",
            "read_length": read_length,
        },
    )
    return freeze_method_attempts(
        state,
        LIFECYCLE,
        [attempt],
        stage_updates={
            "kmer_db_artifact_ref": db_dependency.artifact_ref.model_dump(mode="json"),
            "kmer_hist_artifact_ref": input_dependency.artifact_ref.model_dump(
                mode="json"
            ),
            "genomescope_summary_path": str(summary_path),
            "genomescope_output_dir": str(output_dir),
        },
    )


def collect_genomescope_artifacts(state: TopLevelState) -> StateUpdate:
    """Collect the GenomeScope summary output."""
    output = survey_output(state)
    if output.get("status") != RAN_STATUS:
        return {}

    executions = load_method_executions(state, LIFECYCLE)
    if len(executions) != 1:
        raise ValueError("GenomeScope requires one execution attempt")
    attempt = executions[0].attempt
    artifacts = attempt_artifacts(
        state,
        attempt,
        {str(Path(output["genomescope_summary_path"])): GENOME_SURVEY_MODEL_SUMMARY},
    )
    # Some installations only emit summary.txt.
    extra: dict[str, object] = {}
    metadata = {"attempt_id": attempt.attempt_id}
    try:
        model = publish_or_recover_work_artifact(
            absolute_data_dir(state),
            attempt.session_id,
            Path(attempt.expected_outputs[0]).with_name("model.txt"),
            stage="genome_survey",
            method_name=METHOD_NAME,
            artifact_type=GENOME_SURVEY_MODEL_PARAMETERS,
            metadata=metadata,
        )
    except FileNotFoundError:
        pass
    else:
        extra["genomescope_model_ref"] = model.ref.model_dump(mode="json")
        artifacts.append(
            ArtifactMeta.from_file(
                model.path,
                stage="genome_survey",
                method_name=METHOD_NAME,
                artifact_type=GENOME_SURVEY_MODEL_PARAMETERS,
                metadata=metadata,
            )
        )
    record_attempt_success(state, attempt, artifacts)
    summary_ref = str(artifacts[0].file_path)

    substeps = dict(output.get("substeps") or {})
    genome_model = substeps.get("genome_model") or {}
    substeps["genome_model"] = {
        **genome_model,
        "name": "genome_model",
        "status": "executed",
        "method_name": attempt.method_name,
        "summary_ref": summary_ref,
    }
    return update_survey_output(
        state,
        {
            "status": COLLECTED_STATUS,
            **extra,
            "genomescope_summary_path": summary_ref,
            "genomescope_summary_ref": summary_ref,
            "artifact_refs": [
                *list(output.get("artifact_refs") or []),
                *[str(artifact.file_path) for artifact in artifacts],
            ],
            "substeps": substeps,
        },
    )


def _artifact_dependency(
    state: TopLevelState,
    raw_ref: ArtifactRefJson,
    path: str,
    *,
    expected_type: str,
) -> ArtifactInputDependency:
    dependency = artifact_input_dependency(state, raw_ref, path)
    if dependency.artifact_ref.artifact_type != expected_type:
        raise ValueError(
            "artifact dependency has type "
            f"{dependency.artifact_ref.artifact_type!r}, expected {expected_type!r}"
        )
    return dependency
