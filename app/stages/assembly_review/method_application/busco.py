"""BUSCO metric method subgraph and its implementation."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any

from langgraph.graph.state import CompiledStateGraph

from app.control.workflow_plan import current_workflow_step_id
from app.domains.assembly.quality import tool_quality
from app.execution.attempt_owners import DIRECT_ATTEMPTS_KEY
from app.execution.database_resolution import (
    DatabaseResolutionError,
    validate_frozen_busco_parameters,
)
from app.execution.dependency_snapshot import load_frozen_dependency_resolver
from app.execution.env_dispatch import resolve_method_env
from app.execution.evidence import execution_log_paths
from app.execution.input_integrity import (
    artifact_input_dependency,
    directory_input_dependency,
)
from app.execution.lifecycle import (
    MethodExecutionLifecycle,
    build_method_graph,
    freeze_method_attempts,
    load_method_executions,
)
from app.execution.method_outcomes import MethodOutcome
from app.execution.method_runner import build_frozen_attempt
from app.schemas.artifacts import (
    ASSEMBLY_REVIEW_BUSCO_SHORT_SUMMARY,
    ASSEMBLY_REVIEW_BUSCO_SUMMARY,
    ArtifactMeta,
    AssemblyEvalSignal,
)
from app.schemas.descriptors import FrozenAttemptSpec
from app.schemas.state import StateUpdate, TopLevelState
from app.stages.assembly_review.method_application.support import (
    evaluator_method_outcome,
    evaluator_selected,
    local_execution_enabled,
    mark_evaluator_not_started,
    mark_missing_signals,
    planner_evaluator_outcome,
    review_methods_error,
    review_output,
    rewrite_eval_bundle,
    safe_candidate_id,
    update_signal,
    verified_review_candidate,
)
from app.stages.assembly_review.state import AssemblyReviewCursor
from app.stages.base import absolute_data_dir, ordered_unique, stage_work_dir
from app.storage.artifacts import (
    publish_or_recover_work_artifact,
    record_registered_artifacts,
)
from app.storage.ledger import Ledger
from app.storage.paths import DataLayoutError

BUSCO_METHOD = "assembly_review.eval.busco"
FROZEN_STATUS = "busco_frozen"
RAN_STATUS = "busco_ran"
LIFECYCLE = MethodExecutionLifecycle(
    stage="assembly_review",
    name="BUSCO",
    method_name=BUSCO_METHOD,
    frozen_status=FROZEN_STATUS,
    ran_status=RAN_STATUS,
    cleanup_outputs=False,
    process_failure="collect",
    outcome_policy=lambda state: busco_method_outcome(state),
)


def build_busco_graph() -> CompiledStateGraph[
    TopLevelState, None, TopLevelState, TopLevelState
]:
    return build_method_graph(
        LIFECYCLE,
        freeze_busco_attempts,
        collect_busco_artifacts,
    )


def busco_planner_outcome(state: TopLevelState) -> MethodOutcome | None:
    return planner_evaluator_outcome(
        state,
        method_name=BUSCO_METHOD,
    )


def busco_method_outcome(state: TopLevelState) -> MethodOutcome | None:
    return evaluator_method_outcome(
        state,
        method_name=BUSCO_METHOD,
        signal_name="busco",
    )


def freeze_busco_attempts(state: TopLevelState) -> StateUpdate:
    """Freeze BUSCO attempts when offline lineage parameters are supplied."""
    output = review_output(state)
    review_plan = output.get("review_plan") or {}
    if review_plan.get("status") != "evaluating" or not local_execution_enabled(output):
        return {}
    if not evaluator_selected(state, BUSCO_METHOD):
        return {}
    descriptor_error = review_methods_error([BUSCO_METHOD])
    if descriptor_error:
        signals = mark_evaluator_not_started(
            output,
            method_name=BUSCO_METHOD,
            signal_name="busco",
            reason="busco_not_configured",
        )
        return rewrite_eval_bundle(
            state,
            {**output, "signals": signals},
            status="evaluating",
        )
    params, error = busco_parameters(state, output)
    candidates = output.get("candidates", [])
    signals = output.get("signals", [])
    if error:
        signals = mark_evaluator_not_started(
            output,
            method_name=BUSCO_METHOD,
            signal_name="busco",
            reason="busco_not_configured",
        )
        return rewrite_eval_bundle(
            state,
            {**output, "signals": signals},
            status="evaluating",
        )
    try:
        materialized = [
            (candidate, verified_review_candidate(state, candidate))
            for candidate in candidates
        ]
    except (OSError, TypeError, ValueError):
        signals = mark_evaluator_not_started(
            output,
            method_name=BUSCO_METHOD,
            signal_name="busco",
            reason="busco_candidate_dependency_invalid",
        )
        return rewrite_eval_bundle(
            state,
            {**output, "signals": signals},
            status="evaluating",
        )
    signals = mark_missing_signals(
        signals,
        candidates,
        signal_name="busco",
        method_name=BUSCO_METHOD,
        reason="busco_requires_materialized_draft_assembly",
        materialized_ids={
            candidate.get("candidate_id") for candidate, _verified in materialized
        },
    )
    if not materialized:
        return rewrite_eval_bundle(
            state, {**output, "signals": signals}, status="evaluating"
        )
    session_id = state["session_id"]
    data_dir = absolute_data_dir(state)
    env_spec, _packages, blocked = resolve_method_env(
        dict(output),
        stage="assembly_review",
        method_name=BUSCO_METHOD,
        workflow_step_id=current_workflow_step_id(
            state, expected_stage="assembly_review"
        ),
        session_id=session_id,
        data_dir=data_dir,
        input_manifest_ref=state.get("input_manifest_ref", ""),
    )
    if blocked is not None:
        signals = mark_evaluator_not_started(
            output,
            method_name=BUSCO_METHOD,
            signal_name="busco",
            reason="busco_environment_preflight_failed",
        )
        return rewrite_eval_bundle(
            state,
            {
                **output,
                "env_target": blocked["env_target"],
                "missing_tools": blocked["missing_tools"],
                "method_name": blocked["method_name"],
                "signals": signals,
            },
            status="evaluating",
        )
    attempts: list[FrozenAttemptSpec] = []
    lineage_path = Path(params["lineage_path"])
    lineage_dependency = directory_input_dependency(lineage_path)
    for candidate, verified in materialized:
        candidate_id = candidate.get("candidate_id", "unknown")
        safe_id = safe_candidate_id(candidate_id)
        working_dir = stage_work_dir(state, "assembly_review", "busco", safe_id)
        working_dir.mkdir(parents=True, exist_ok=True)
        script_path = working_dir / "run_busco.sh"
        out_name = f"busco_{safe_id}"
        output_dir = working_dir / "output"
        short_summary = (
            output_dir
            / out_name
            / f"short_summary.specific.{lineage_path.name}.{out_name}.txt"
        )
        assembly_ref = verified.primary_output_path
        script_path.write_text(
            "set -e\n"
            f"mkdir -p {shlex.quote(str(output_dir))}\n"
            f"cd {shlex.quote(str(output_dir))}\n"
            f"busco -i {shlex.quote(str(assembly_ref))} "
            f"-l {shlex.quote(str(lineage_path))} "
            f"-o {shlex.quote(out_name)} -m {shlex.quote(str(params['mode']))} "
            f"--offline --cpu {params['threads']}\n"
            f"test -f {shlex.quote(str(short_summary))}\n",
            encoding="utf-8",
        )
        script_path.chmod(0o755)
        attempt = build_frozen_attempt(
            attempt_id=f"{session_id}:assembly_review:busco:{safe_id}",
            session_id=session_id,
            stage="assembly_review",
            method_name=BUSCO_METHOD,
            script_path=script_path,
            working_dir=working_dir,
            expected_outputs=[short_summary],
            env=output.get("env"),
            env_spec=env_spec,
            input_dependencies=[
                artifact_input_dependency(
                    state,
                    verified.primary_output_ref,
                    assembly_ref,
                ),
                lineage_dependency,
            ],
            metadata={
                "candidate_id": candidate_id,
                "draft_assembly_ref": str(assembly_ref),
                "busco_output_dir": str(output_dir / out_name),
                "short_summary_ref": str(short_summary),
                "lineage_path": str(lineage_path),
                "lineage_name": params["lineage_name"],
                "lineage_version": params["lineage_version"],
                "lineage_source": params["lineage_source"],
                "mode": params["mode"],
                "threads": params["threads"],
            },
        )
        attempts.append(attempt)
    return freeze_method_attempts(
        state,
        LIFECYCLE,
        attempts,
        stage_updates={
            "signals": [
                AssemblyEvalSignal.model_validate(signal).model_dump(mode="json")
                for signal in signals
            ]
        },
    )


def collect_busco_artifacts(state: TopLevelState) -> StateUpdate:
    """Collect BUSCO artifacts and update review signals."""
    output = review_output(state)
    if output.get("status") != RAN_STATUS:
        return {}
    executions = load_method_executions(state, LIFECYCLE)
    signals = list(output.get("signals") or [])
    data_dir = Path(state.get("data_dir", "data"))
    session_id = state["session_id"]
    artifact_refs = list(output.get("artifact_refs") or [])
    ledger = Ledger(data_dir)
    for execution in executions:
        attempt = execution.attempt
        result = execution.evidence
        candidate_id = str(attempt.metadata.get("candidate_id"))
        artifacts: list[ArtifactMeta] = []
        metric_refs: list[str] = []
        metadata: dict[str, Any] = {
            "attempt_id": attempt.attempt_id,
            "draft_assembly_ref": attempt.metadata.get("draft_assembly_ref"),
            "busco_output_dir": attempt.metadata.get("busco_output_dir"),
            "provenance": busco_provenance(attempt),
        }
        if result.success:
            artifact_metadata = {
                "attempt_id": attempt.attempt_id,
                "candidate_id": candidate_id,
            }
            published_summary = publish_or_recover_work_artifact(
                data_dir,
                session_id,
                Path(attempt.metadata["short_summary_ref"]),
                stage="assembly_review",
                method_name=BUSCO_METHOD,
                artifact_type=ASSEMBLY_REVIEW_BUSCO_SHORT_SUMMARY,
                metadata=artifact_metadata,
            )
            short_summary = published_summary.path
            artifacts.append(
                ArtifactMeta.from_file(
                    short_summary,
                    stage="assembly_review",
                    method_name=BUSCO_METHOD,
                    artifact_type=ASSEMBLY_REVIEW_BUSCO_SHORT_SUMMARY,
                    metadata=artifact_metadata,
                )
            )
            metric_refs.append(str(short_summary))
            metrics = parse_busco_short_summary(short_summary)
            stdout, stderr = execution_log_paths(state, result)
            quality = tool_quality(
                "busco",
                {
                    published_summary.ref.path_ref: short_summary,
                    result.stdout_ref.path_ref: stdout,
                    result.stderr_ref.path_ref: stderr,
                },
                candidate_id=candidate_id,
                attempt_id=attempt.attempt_id,
                complete_buscos=metrics["complete_buscos"],
            )
            metadata["quality"] = quality
            summary_metadata = {**artifact_metadata, "provenance": {"quality": quality}}
            summary_source = Path(attempt.working_dir) / "busco_summary.json"
            summary_source.write_text(
                json.dumps(
                    {
                        "session_id": session_id,
                        "method_name": BUSCO_METHOD,
                        "candidate_id": candidate_id,
                        "attempt_id": attempt.attempt_id,
                        "draft_assembly_ref": attempt.metadata.get(
                            "draft_assembly_ref"
                        ),
                        "short_summary_ref": str(short_summary),
                        "lineage": busco_provenance(attempt),
                        "metrics": metrics,
                        "quality": quality,
                        "notes": ["quality_metrics_are_advisory"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            summary_path = publish_or_recover_work_artifact(
                data_dir,
                session_id,
                summary_source,
                stage="assembly_review",
                method_name=BUSCO_METHOD,
                artifact_type=ASSEMBLY_REVIEW_BUSCO_SUMMARY,
                metadata=summary_metadata,
            ).path
            artifacts.append(
                ArtifactMeta.from_file(
                    summary_path,
                    stage="assembly_review",
                    method_name=BUSCO_METHOD,
                    artifact_type=ASSEMBLY_REVIEW_BUSCO_SUMMARY,
                    metadata=summary_metadata,
                )
            )
            metric_refs.append(str(summary_path))
            payloads = [artifact.model_dump(mode="json") for artifact in artifacts]
            ledger.record_attempt_succeeded(session_id, attempt, artifacts=payloads)
            record_registered_artifacts(
                data_dir,
                session_id,
                payloads,
                attempt_id=attempt.attempt_id,
            )
            artifact_refs.extend(str(artifact.file_path) for artifact in artifacts)
            metadata.update(
                {"metrics": metrics, "busco_summary_ref": str(summary_path)}
            )
            signals = update_signal(
                signals,
                signal_name="busco",
                method_name=BUSCO_METHOD,
                candidate_id=candidate_id,
                status="available",
                metric_refs=metric_refs,
                notes=[
                    "quality_metrics_are_advisory",
                    "busco_executed",
                ],
                metadata=metadata,
            )
        else:
            metadata.update(
                {
                    "return_code": result.return_code,
                    "error": result.error,
                    "quality": {
                        "stage": "assembly_review",
                        "candidate_id": candidate_id,
                        "attempt_id": attempt.attempt_id,
                        "tool": "busco",
                        "execution_status": "failed",
                        "quality_status": "unknown",
                        "warnings": [],
                        "inspected_refs": [],
                    },
                }
            )
            signals = update_signal(
                signals,
                signal_name="busco",
                method_name=BUSCO_METHOD,
                candidate_id=candidate_id,
                status="failed",
                metric_refs=[],
                notes=["busco_execution_failed", "candidate_not_rejected_from_metrics"],
                metadata=metadata,
            )
    update = rewrite_eval_bundle(
        state,
        {**output, "signals": signals, "artifact_refs": ordered_unique(artifact_refs)},
        status="evaluating",
    )
    outputs = update["stage_outputs"]
    outputs["assembly_review"] = {
        **outputs["assembly_review"],
        DIRECT_ATTEMPTS_KEY: [],
    }
    return {"stage_outputs": outputs}


def busco_parameters(
    state: TopLevelState,
    output: AssemblyReviewCursor,
) -> tuple[dict[str, Any], str | None]:
    params = output.get("busco_parameters") or {}
    if not params:
        return {}, "busco_lineage_not_supplied"
    try:
        resolver = load_frozen_dependency_resolver(state.get("data_dir", "data"))
        return validate_frozen_busco_parameters(params, resolver), None
    except (DatabaseResolutionError, OSError, TypeError, ValueError) as exc:
        return {}, str(exc)


def parse_busco_short_summary(path: Path) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    key_map = {
        "complete buscos (c)": "complete_buscos",
        "complete and single-copy buscos (s)": "single_copy_buscos",
        "complete and duplicated buscos (d)": "duplicated_buscos",
        "fragmented buscos (f)": "fragmented_buscos",
        "missing buscos (m)": "missing_buscos",
        "total busco groups searched": "total_busco_groups_searched",
    }
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except UnicodeError as exc:
        raise DataLayoutError("BUSCO report is not valid UTF-8 text") from exc
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("C:"):
            metrics["summary_line"] = stripped
            for key, value in re.findall(r"([CSDFM]):([0-9.]+)%", stripped):
                metrics[
                    {
                        "C": "complete_percent",
                        "S": "single_copy_percent",
                        "D": "duplicated_percent",
                        "F": "fragmented_percent",
                        "M": "missing_percent",
                    }[key]
                ] = _busco_percentage(value)
        elif match := re.match(r"^(\d+)\s+(.+)$", stripped):
            if out_key := key_map.get(match.group(2).strip().lower()):
                metrics[out_key] = int(match.group(1))
    required_counts = set(key_map.values())
    required_percentages = {
        "complete_percent",
        "single_copy_percent",
        "duplicated_percent",
        "fragmented_percent",
        "missing_percent",
    }
    if not required_counts | required_percentages <= metrics.keys():
        raise DataLayoutError("BUSCO report lacks required counts or percentages")
    if any(not 0 <= metrics[key] <= 100 for key in required_percentages):
        raise DataLayoutError("BUSCO percentages must be finite and between 0 and 100")
    if (
        metrics["complete_buscos"]
        != metrics["single_copy_buscos"] + metrics["duplicated_buscos"]
        or metrics["total_busco_groups_searched"]
        != metrics["complete_buscos"]
        + metrics["fragmented_buscos"]
        + metrics["missing_buscos"]
    ):
        raise DataLayoutError("BUSCO counts are inconsistent")
    return metrics


def _busco_percentage(value: str) -> float:
    try:
        return float(value)
    except ValueError as exc:
        raise DataLayoutError(f"invalid BUSCO percentage: {value}") from exc


def busco_provenance(attempt: FrozenAttemptSpec) -> dict[str, Any]:
    return {
        key: attempt.metadata.get(key)
        for key in [
            "lineage_path",
            "lineage_name",
            "lineage_version",
            "lineage_source",
            "mode",
            "threads",
        ]
    }
