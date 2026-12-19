"""Assembly deduplication stage nodes."""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from langgraph.graph.state import CompiledStateGraph

from app.configuration import load_descriptor_registry
from app.control.workflow_plan import (
    advance_workflow_step,
    assembly_delivery,
    current_workflow_step_id,
    fail_workflow_step,
)
from app.domains.assembly.quality import tool_quality
from app.domains.read_inputs import depth_mapping_preset as _minimap2_preset
from app.execution.env_dispatch import resolve_method_env
from app.execution.evidence import execution_log_paths
from app.execution.input_integrity import (
    artifact_input_dependency,
    asset_input_dependencies,
)
from app.execution.lifecycle import (
    MethodExecutionLifecycle,
    build_method_graph,
    freeze_method_attempts,
    load_method_executions,
)
from app.execution.method_outcomes import MethodOutcome, has_execution_result
from app.execution.method_runner import build_frozen_attempt
from app.schemas.artifacts import (
    ASSEMBLY_CANDIDATE_BUNDLE,
    ASSEMBLY_DRAFT_ASSEMBLY,
    ArtifactMeta,
    ArtifactRef,
    AssemblyCandidateBundle,
)
from app.schemas.execution import InputDependency
from app.schemas.state import StateUpdate, TopLevelState
from app.stages.assembly_dedup.state import (
    AssemblyDedupCursor,
    assembly_dedup_output,
    update_assembly_dedup_output,
)
from app.stages.base import (
    absolute_data_dir,
    append_route_trace,
    stage_artifacts_dir,
    stage_work_dir,
)
from app.stages.read_resolution import RuntimeReadMember, resolve_long_read_members
from app.stages.resource_resolution import resolve_stage_resource, update_resource_ref
from app.stages.resource_specs import ASSEMBLY_CANDIDATES_SPEC
from app.stages.sequence_changes import sequence_changes, sequence_inventory
from app.storage.artifacts import (
    publish_artifact_record,
    record_registered_artifacts,
    register_artifact_records,
)
from app.storage.assembly_candidates import (
    VerifiedExecutedCandidate,
    load_executed_candidate_bundle,
)
from app.storage.ledger import Ledger
from app.storage.paths import DataLayoutError
from app.storage.publish import shell_publish_file

ASSEMBLY_DEDUP_METHOD = "assembly_dedup.purge_dups"
PURGE_DUPS_LIFECYCLE = MethodExecutionLifecycle(
    stage="assembly_dedup",
    name="assembly_dedup purge_dups",
    method_name=ASSEMBLY_DEDUP_METHOD,
    frozen_status="dedup_frozen",
    ran_status="dedup_ran",
    cleanup_outputs=False,
    outcome_policy=lambda state: purge_dups_method_outcome_policy(state),
)


def build_purge_dups_graph() -> CompiledStateGraph[
    TopLevelState,
    None,
    TopLevelState,
    TopLevelState,
]:
    """Build the shared purge_dups execution lifecycle."""

    return build_method_graph(
        PURGE_DUPS_LIFECYCLE,
        freeze_purge_dups_attempt,
        collect_purge_dups_attempt,
    )


def _output(state: TopLevelState) -> AssemblyDedupCursor:
    return assembly_dedup_output(state)


def _update_output(
    state: TopLevelState,
    payload: Mapping[str, object],
) -> StateUpdate:
    return update_assembly_dedup_output(state, payload)


def _fail(
    state: TopLevelState,
    reason: str,
    *,
    purge_dups_status: str = "failed",
) -> StateUpdate:
    return _update_output(
        state,
        {
            "status": "failed",
            "reason": reason,
            "purge_dups_status": purge_dups_status,
        },
    )


def purge_dups_method_outcome_policy(state: TopLevelState) -> MethodOutcome | None:
    """Map durable purge_dups collect/failure facts to one method outcome."""

    output = _output(state)
    if output.get("status") == "failed" and has_execution_result(
        output, ASSEMBLY_DEDUP_METHOD
    ):
        executions = load_method_executions(state, PURGE_DUPS_LIFECYCLE)
        ledger = Ledger(absolute_data_dir(state))
        if any(
            not execution.evidence.success
            or not ledger.has_attempt_success(
                state["session_id"], execution.attempt.attempt_id
            )
            for execution in executions
        ):
            return MethodOutcome(
                method_name=ASSEMBLY_DEDUP_METHOD,
                disposition="failed",
                reason=str(
                    output.get("reason") or "purge_dups execution/collect failed"
                ),
                refs=tuple(execution.execution_ref for execution in executions),
            )
    if output.get("recommendation_mode") == "advisor":
        if output.get("status") not in {"failed", "pass_through", "dedup_selected"}:
            return None
        if output.get("history_refs"):
            return MethodOutcome(
                method_name=ASSEMBLY_DEDUP_METHOD,
                disposition="completed",
                refs=tuple(
                    ArtifactRef.model_validate(ref) for ref in output["history_refs"]
                ),
            )
    skipped = purge_dups_planner_outcome_policy(state)
    if skipped is not None:
        return skipped
    if (
        output.get("purged_candidate_bundle_ref") is not None
        and output.get("purged_primary_output_ref") is not None
    ):
        try:
            verified = load_executed_candidate_bundle(
                absolute_data_dir(state),
                state["session_id"],
                ArtifactRef.model_validate(output.get("purged_candidate_bundle_ref")),
                expected_method_name=ASSEMBLY_DEDUP_METHOD,
            )
            if ArtifactRef.model_validate(output.get("purged_primary_output_ref")) != (
                verified.primary_output_ref
            ):
                raise ValueError("purged candidate primary output ref drifted")
        except (OSError, TypeError, ValueError):
            if output.get("status") == "failed":
                return None
            raise
        return MethodOutcome(
            method_name=ASSEMBLY_DEDUP_METHOD,
            disposition="completed",
            refs=(
                verified.ref,
                verified.primary_output_ref,
            ),
        )
    if output.get("status") != "failed":
        return None
    attempts = [
        attempt
        for attempt in output.get("execution_attempts") or []
        if isinstance(attempt, dict)
        and attempt.get("method_id") == ASSEMBLY_DEDUP_METHOD
    ]
    started = any(
        attempt.get("status") in {"executed", "execution_failed"}
        for attempt in attempts
    )
    return MethodOutcome(
        method_name=ASSEMBLY_DEDUP_METHOD,
        disposition="failed" if started else "not_started",
        reason=str(output.get("reason") or "assembly_dedup failed"),
    )


def purge_dups_planner_outcome_policy(state: TopLevelState) -> MethodOutcome | None:
    """Return the deliberate no-local-execution disposition, if selected."""

    output = _output(state)
    if output.get("recommendation_mode") == "advisor" and output.get("history_refs"):
        return None
    if (
        output.get("status") != "pass_through"
        and output.get("purge_dups_status") != "skipped"
    ):
        return None
    return MethodOutcome(
        method_name=ASSEMBLY_DEDUP_METHOD,
        disposition="skipped",
        reason=str(output.get("purge_dups_skip_reason") or "purge_dups_skipped"),
        refs=(
            ArtifactRef.model_validate(output.get("candidate_bundle_ref")),
            ArtifactRef.model_validate(output.get("input_primary_output_ref")),
        ),
    )


def _fail_workflow_occurrence(
    state: TopLevelState,
    dedup_out: AssemblyDedupCursor,
) -> StateUpdate:
    """Settle a failed occurrence after its cursor has recorded the method fact."""

    reason = str(dedup_out.get("reason") or "assembly_dedup failed")
    return fail_workflow_step(state, "assembly_dedup", reason)


def enter_assembly_dedup(state: TopLevelState) -> StateUpdate:
    if _output(state).get("status"):
        return {}
    return {"supervision_state": "running_stage"}


def plan_purge_dups(state: TopLevelState) -> StateUpdate:
    output = _output(state)
    if output.get("recommendation_mode") == "advisor" and output.get("status"):
        return {}
    try:
        candidate = _selected_assembly_candidate(state)
    except (OSError, TypeError, ValueError) as exc:
        return _fail(
            state,
            f"assembly candidate handoff is invalid: {exc}",
            purge_dups_status="not_started",
        )
    if candidate is None:
        return _fail(
            state,
            "no_materialized_assembly",
            purge_dups_status="not_started",
        )

    threads = output.get("threads", 8)
    if not isinstance(threads, int) or isinstance(threads, bool) or threads <= 0:
        return _fail(
            state,
            "assembly_dedup.threads must be a positive integer",
            purge_dups_status="not_started",
        )
    candidate_payload: dict[str, object] = {
        "candidate_bundle_ref": candidate.ref.model_dump(mode="json"),
        "candidate_id": candidate.bundle.candidate_id,
        "input_primary_output_ref": candidate.primary_output_ref.model_dump(
            mode="json"
        ),
        "method_name": ASSEMBLY_DEDUP_METHOD,
        "input_assembly_ref": str(candidate.primary_output_path),
        "input_member_ids": list(candidate.bundle.input_member_ids["primary"]),
        "input_member_platforms": list(
            candidate.bundle.input_member_platforms["primary"]
        ),
        "cutoffs_strategy": (
            "none"
            if output.get("coverage_mode") == "self_alignment"
            else "calcuts_auto"
        ),
        "automatic_purge_approved": bool(output.get("automatic_purge_approved", False)),
        "threads": threads,
        "get_seqs_exclude_haplotigs": bool(
            output.get("get_seqs_exclude_haplotigs", True)
        ),
    }
    if output.get("execution_mode") != "local":
        return _update_output(
            state,
            {
                **candidate_payload,
                "status": "pass_through",
                "purge_dups_status": "skipped",
                "purge_dups_skip_reason": "local_execution_not_enabled",
            },
        )
    if not candidate_payload["automatic_purge_approved"]:
        return _update_output(
            state,
            {
                **candidate_payload,
                "status": "pass_through",
                "purge_dups_status": "skipped",
                "purge_dups_skip_reason": "automatic_purge_not_approved",
            },
        )

    dedup_dir = stage_artifacts_dir(state, "assembly_dedup")
    dedup_dir.mkdir(parents=True, exist_ok=True)
    return _update_output(
        state,
        {
            **candidate_payload,
            "status": (
                "evaluate_dedup"
                if output.get("recommendation_mode") == "advisor"
                else "ready_to_run"
            ),
            "purge_dups_status": "pending",
            "output_assembly_ref": str(dedup_dir / "purged_assembly.fasta"),
        },
    )


def freeze_purge_dups_attempt(state: TopLevelState) -> StateUpdate:
    dedup_out = _output(state)
    if dedup_out.get("status") != "ready_to_run":
        return {}

    if dedup_out.get("recommendation_mode") == "advisor":
        from app.stages.assembly_dedup.review import validate_approved_attempt

        try:
            validate_approved_attempt(state)
        except (OSError, TypeError, ValueError, KeyError) as exc:
            return _fail(state, f"dedup approval is invalid: {exc}")

    session_id = state["session_id"]
    data_dir = absolute_data_dir(state)
    registry = load_descriptor_registry()
    if ASSEMBLY_DEDUP_METHOD not in registry.methods:
        return _fail(
            state,
            f"assembly dedup descriptor missing: {ASSEMBLY_DEDUP_METHOD}",
            purge_dups_status="not_started",
        )

    env_spec, _packages, blocked = resolve_method_env(
        dict(dedup_out),
        stage="assembly_dedup",
        method_name=ASSEMBLY_DEDUP_METHOD,
        workflow_step_id=current_workflow_step_id(
            state, expected_stage="assembly_dedup"
        ),
        session_id=session_id,
        data_dir=data_dir,
        input_manifest_ref=state.get("input_manifest_ref", ""),
    )
    if blocked is not None:
        return _update_output(
            state,
            {**blocked, "purge_dups_status": "not_started"},
        )

    try:
        source_candidate = _dedup_source_candidate(state, dedup_out)
        if dedup_out.get("coverage_mode") == "self_alignment":
            selected_members = []
        else:
            selected_members = read_depth_members(state, dedup_out)
        mapping_presets = [
            _minimap2_preset(member.platform) for member in selected_members
        ]
    except (OSError, TypeError, ValueError) as exc:
        return _fail(
            state,
            f"purge_dups frozen input is invalid: {exc}",
            purge_dups_status="not_started",
        )

    input_assembly_ref = source_candidate.primary_output_path
    output_assembly_ref = Path(dedup_out["output_assembly_ref"])
    work_dir = stage_work_dir(state, "assembly_dedup")
    artifact_dir = stage_artifacts_dir(state, "assembly_dedup")
    if dedup_out.get("recommendation_mode") == "advisor":
        part = f"{dedup_out.get('current_attempt', 0):03d}"
        work_dir = work_dir / "attempts" / part
        artifact_dir = artifact_dir / "attempts" / part
    work_dir.mkdir(parents=True, exist_ok=True)
    artifact_dir.mkdir(parents=True, exist_ok=True)

    script_path = work_dir / "run_purge_dups.sh"
    read_paf = artifact_dir / "reads_to_raw_assembly.paf.gz"
    split_assembly = artifact_dir / "raw_assembly.split.fasta"
    base_cov = artifact_dir / "PB.base.cov"
    pb_stat = artifact_dir / "PB.stat"
    cutoffs = artifact_dir / "cutoffs"
    self_paf = artifact_dir / "self.paf.gz"
    dups_bed = artifact_dir / "dups.bed"
    get_seqs_prefix = work_dir / "purged_assembly"
    get_seqs_primary = Path(f"{get_seqs_prefix}.purged.fa")
    get_seqs_haplotigs = Path(f"{get_seqs_prefix}.hap.fa")
    haplotigs = artifact_dir / "purged_assembly.hap.fa"
    member_pafs = [
        work_dir / f"primary_member_{index:03d}.paf.gz"
        for index in range(len(selected_members))
    ]
    threads = int(dedup_out.get("threads", 8))
    get_seqs_exclude_flag = (
        "-e " if dedup_out.get("get_seqs_exclude_haplotigs", True) else ""
    )
    mapping_commands: list[str] = []
    for member, preset, member_paf in zip(
        selected_members,
        mapping_presets,
        member_pafs,
        strict=True,
    ):
        mapping_commands.append(
            f"minimap2 -t {threads} -x {shlex.quote(preset)} "
            f"{shlex.quote(str(input_assembly_ref))} "
            f"{shlex.quote(member.path)} "
            f"| gzip -c > {shlex.quote(str(member_paf))}"
        )
    if len(selected_members) == 1:
        mapping_commands.append(shell_publish_file(member_pafs[0], read_paf))
    elif selected_members:
        merged_paf = work_dir / "reads_to_raw_assembly.merged.paf.gz"
        mapping_commands.extend(
            [
                (
                    "cat "
                    + " ".join(shlex.quote(str(path)) for path in member_pafs)
                    + f" > {shlex.quote(str(merged_paf))}"
                ),
                shell_publish_file(merged_paf, read_paf),
            ]
        )
    coverage_commands = (
        "\n".join(mapping_commands) + "\n"
        f"pbcstat {shlex.quote(str(read_paf))}\n"
        "test -s PB.base.cov && test -s PB.stat\n"
        f"calcuts {shlex.quote(str(pb_stat))} > {shlex.quote(str(cutoffs))}\n"
        if selected_members
        else ""
    )
    purge_flags = (
        f"-2 -T {shlex.quote(str(cutoffs))} -c {shlex.quote(str(base_cov))} "
        if selected_members
        else ""
    )
    self_preset = shlex.quote(dedup_out.get("self_alignment_preset", "asm5"))
    script_path.write_text(
        "set -euo pipefail\n"
        f"cd {shlex.quote(str(artifact_dir))}\n"
        + coverage_commands
        + f"split_fa {shlex.quote(str(input_assembly_ref))} > "
        f"{shlex.quote(str(split_assembly))}\n"
        f"test -s {shlex.quote(str(split_assembly))}\n"
        f"minimap2 -t {threads} -x {self_preset} -DP "
        f"{shlex.quote(str(split_assembly))} "
        f"{shlex.quote(str(split_assembly))} "
        f"| gzip -c > {shlex.quote(str(self_paf))}\n"
        f"purge_dups {purge_flags}"
        f"{shlex.quote(str(self_paf))} > {shlex.quote(str(dups_bed))}\n"
        f"get_seqs {get_seqs_exclude_flag}-p {shlex.quote(str(get_seqs_prefix))} "
        f"{shlex.quote(str(dups_bed))} "
        f"{shlex.quote(str(input_assembly_ref))}\n"
        f"{shell_publish_file(get_seqs_primary, output_assembly_ref)}\n"
        f"if test -f {shlex.quote(str(get_seqs_haplotigs))}; then\n"
        f"  {shell_publish_file(get_seqs_haplotigs, haplotigs)}\nfi\n"
        f"test -s {shlex.quote(str(output_assembly_ref))}\n",
        encoding="utf-8",
    )
    script_path.chmod(0o755)

    input_dependencies: list[InputDependency] = [
        artifact_input_dependency(
            state,
            source_candidate.primary_output_ref,
            input_assembly_ref,
        )
    ]
    if dedup_out.get("recommendation_mode") == "advisor":
        from app.storage.artifacts import resolve_artifact_ref

        for raw_ref in (dedup_out["recommendation_ref"], dedup_out["decision_ref"]):
            ref = ArtifactRef.model_validate(raw_ref)
            input_dependencies.append(
                artifact_input_dependency(
                    state,
                    ref,
                    resolve_artifact_ref(data_dir, session_id, ref),
                )
            )
    for member in selected_members:
        if member.read_artifact_ref is not None:
            input_dependencies.append(
                artifact_input_dependency(
                    state,
                    member.read_artifact_ref,
                    member.path,
                )
            )
        else:
            input_dependencies.extend(
                asset_input_dependencies(
                    state,
                    [member.member_id],
                    [member.path],
                )
            )

    attempt = build_frozen_attempt(
        attempt_id=(
            f"{session_id}:assembly_dedup:purge_dups"
            + (
                f":{dedup_out.get('current_attempt', 0)}"
                if dedup_out.get("recommendation_mode") == "advisor"
                else ""
            )
        ),
        session_id=session_id,
        stage="assembly_dedup",
        method_name=ASSEMBLY_DEDUP_METHOD,
        script_path=script_path,
        working_dir=work_dir,
        expected_outputs=(
            [read_paf, base_cov, pb_stat, cutoffs] if selected_members else []
        )
        + [split_assembly, self_paf, dups_bed, output_assembly_ref],
        env=dedup_out.get("env"),
        env_spec=env_spec,
        input_dependencies=input_dependencies,
        metadata={
            "coverage_mode": dedup_out.get("coverage_mode", "read_depth"),
            "self_alignment_preset": dedup_out.get("self_alignment_preset", "asm5"),
            "recommendation_ref": dedup_out.get("recommendation_ref"),
            "decision_ref": dedup_out.get("decision_ref"),
            "candidate_bundle_ref": source_candidate.ref.model_dump(mode="json"),
            "input_primary_output_ref": (
                source_candidate.primary_output_ref.model_dump(mode="json")
            ),
            "candidate_id": dedup_out.get("candidate_id"),
            "input_assembly_ref": str(input_assembly_ref),
            "output_assembly_ref": str(output_assembly_ref),
            "input_member_ids": [member.member_id for member in selected_members],
            "input_member_platforms": [member.platform for member in selected_members],
            "read_mapping_presets": mapping_presets,
            "threads": threads,
            "get_seqs_exclude_haplotigs": bool(
                dedup_out.get("get_seqs_exclude_haplotigs", True)
            ),
            "read_paf_ref": str(read_paf),
            "split_assembly_ref": str(split_assembly),
            "base_cov_ref": str(base_cov),
            "pb_stat_ref": str(pb_stat),
            "cutoffs_ref": str(cutoffs),
            "self_paf_ref": str(self_paf),
            "dups_bed_ref": str(dups_bed),
            "haplotigs_ref": str(haplotigs),
        },
    )
    return freeze_method_attempts(state, PURGE_DUPS_LIFECYCLE, [attempt])


def collect_purge_dups_attempt(state: TopLevelState) -> StateUpdate:
    """Validate the completed purge_dups attempt before stage commit."""

    executions = load_method_executions(state, PURGE_DUPS_LIFECYCLE)
    if len(executions) != 1:
        return _fail(state, "purge_dups requires exactly one execution attempt")
    return _collect_purge_dups_result(state, executions[0])


def commit_assembly_dedup(state: TopLevelState) -> StateUpdate:
    """Deliver an already-collected purge_dups or pass-through candidate."""

    try:
        return _commit_assembly_dedup(state)
    except (OSError, TypeError, ValueError) as exc:
        return _fail(state, f"assembly dedup commit failed: {exc}")


def _commit_assembly_dedup(state: TopLevelState) -> StateUpdate:
    dedup_out = _output(state)
    if dedup_out.get("status") not in {"dedup_ran", "pass_through", "dedup_selected"}:
        return {}

    source_candidate = None
    if dedup_out.get("candidate_bundle_ref") is not None:
        try:
            source_candidate = _dedup_source_candidate(state, dedup_out)
        except (OSError, TypeError, ValueError) as exc:
            return _fail(state, f"dedup source candidate is invalid: {exc}")

    if dedup_out.get("status") == "pass_through":
        if source_candidate is None:
            return _fail(state, "dedup pass-through has no verified source candidate")
        stage_update = _update_output(
            state,
            {
                "status": "completed",
                "purged_assembly_ref": None,
                "purged_candidate_bundle_ref": None,
                "purged_primary_output_ref": None,
                "artifact_refs": [],
            },
        )
        update: StateUpdate = {
            **advance_workflow_step(
                state,
                "assembly_dedup",
                outcome="completed",
                deliveries=(
                    assembly_delivery(
                        source_candidate.ref.model_dump(mode="json"),
                        source_candidate.primary_output_ref.model_dump(mode="json"),
                        delivery_mode="reused",
                    ),
                ),
            ),
            "route_trace": append_route_trace(state, "assembly_dedup_stage"),
            **stage_update,
        }
        update["resource_refs"] = update_resource_ref(
            state,
            "assembly",
            [str(source_candidate.primary_output_path)],
            "assembly_dedup",
            {
                "candidate_bundle_ref": source_candidate.ref.model_dump(mode="json"),
                "primary_output_ref": source_candidate.primary_output_ref.model_dump(
                    mode="json"
                ),
                "raw_candidate_bundle_ref": source_candidate.ref.model_dump(
                    mode="json"
                ),
                "raw_primary_output_ref": (
                    source_candidate.primary_output_ref.model_dump(mode="json")
                ),
                "deduplicated": False,
            },
        )
        return update

    if source_candidate is None:
        return _fail(state, "purge_dups has no verified source candidate")
    verified_purged = load_executed_candidate_bundle(
        absolute_data_dir(state),
        state["session_id"],
        ArtifactRef.model_validate(dedup_out.get("purged_candidate_bundle_ref")),
        expected_method_name=ASSEMBLY_DEDUP_METHOD,
    )
    if ArtifactRef.model_validate(dedup_out.get("purged_primary_output_ref")) != (
        verified_purged.primary_output_ref
    ):
        return _fail(state, "purged candidate primary output ref drifted")
    stage_update = _update_output(
        state,
        {
            "status": "completed",
            "purged_assembly_ref": str(verified_purged.primary_output_path),
        },
    )
    completed_update: StateUpdate = {
        **advance_workflow_step(
            state,
            "assembly_dedup",
            outcome="completed",
            deliveries=(
                assembly_delivery(
                    verified_purged.ref.model_dump(mode="json"),
                    verified_purged.primary_output_ref.model_dump(mode="json"),
                    delivery_mode="materialized",
                ),
            ),
        ),
        "route_trace": append_route_trace(state, "assembly_dedup_stage"),
        **stage_update,
    }
    completed_update["resource_refs"] = update_resource_ref(
        state,
        "assembly",
        [str(verified_purged.primary_output_path)],
        "assembly_dedup",
        {
            "candidate_bundle_ref": verified_purged.ref.model_dump(mode="json"),
            "primary_output_ref": verified_purged.primary_output_ref.model_dump(
                mode="json"
            ),
            "raw_candidate_bundle_ref": source_candidate.ref.model_dump(mode="json"),
            "raw_primary_output_ref": source_candidate.primary_output_ref.model_dump(
                mode="json"
            ),
            "deduplicated": True,
        },
    )
    return completed_update


def _collect_purge_dups_result(
    state: TopLevelState,
    execution: Any,
) -> StateUpdate:
    """Publish and verify the candidate before lifecycle outcome settlement."""

    dedup_out = _output(state)
    if dedup_out.get("status") != PURGE_DUPS_LIFECYCLE.ran_status:
        return {}
    source_candidate = _dedup_source_candidate(state, dedup_out)
    attempt = execution.attempt
    data_dir = absolute_data_dir(state)
    session_id = state["session_id"]
    output_assembly_ref = Path(str(dedup_out["output_assembly_ref"]))
    if not output_assembly_ref.is_file() or output_assembly_ref.stat().st_size <= 0:
        raise DataLayoutError("purge_dups primary assembly output is missing or empty")
    try:
        after = sequence_inventory(output_assembly_ref)
    except ValueError as exc:
        raise DataLayoutError(f"invalid purge_dups FASTA: {exc}") from exc

    candidate_id = f"{source_candidate.bundle.candidate_id}:{ASSEMBLY_DEDUP_METHOD}"
    attempt_index = dedup_out.get("current_attempt", 0)
    if dedup_out.get("recommendation_mode") == "advisor":
        candidate_id += f":{attempt_index}"
    provenance: dict[str, Any] = {}
    try:
        before = sequence_inventory(source_candidate.primary_output_path)
        provenance["sequence_changes"] = sequence_changes(before, after)
    except (OSError, ValueError):
        provenance["sequence_changes"] = {"status": "unavailable"}
    if dedup_out.get("cutoffs_strategy") == "calcuts_auto":
        evidence = execution.evidence
        stdout, stderr = execution_log_paths(state, evidence)
        provenance["quality"] = tool_quality(
            "calcuts",
            {
                evidence.stderr_ref.path_ref: stderr,
                evidence.stdout_ref.path_ref: stdout,
            },
            candidate_id=candidate_id,
            attempt_id=attempt.attempt_id,
        )
    artifacts: list[ArtifactMeta] = []
    artifacts.append(
        ArtifactMeta.from_file(
            output_assembly_ref,
            stage="assembly_dedup",
            method_name=ASSEMBLY_DEDUP_METHOD,
            artifact_type=ASSEMBLY_DRAFT_ASSEMBLY,
            metadata={
                "candidate_id": candidate_id,
                "attempt_id": attempt.attempt_id,
                "provenance": provenance,
                "dependency_refs": [
                    source_candidate.primary_output_ref.model_dump(mode="json")
                ],
            },
        )
    )
    attempt_metadata = dict(attempt.metadata)
    # The default freeze path deliberately omits ``read_bam_ref``. Alternate
    # diagnostic attempts may attach one, and collection treats it as optional
    # rather than making BAM/samtools part of the purge_dups execution contract.
    for key, artifact_type in [
        ("read_bam_ref", "assembly_dedup.read_alignment_bam"),
        ("read_paf_ref", "assembly_dedup.read_alignment_paf"),
        ("split_assembly_ref", "assembly_dedup.split_assembly"),
        ("base_cov_ref", "assembly_dedup.base_coverage"),
        ("pb_stat_ref", "assembly_dedup.pb_stat"),
        ("cutoffs_ref", "assembly_dedup.cutoffs"),
        ("self_paf_ref", "assembly_dedup.self_paf"),
        ("dups_bed_ref", "assembly_dedup.dups_bed"),
        ("haplotigs_ref", "assembly_dedup.haplotigs"),
    ]:
        path_ref = attempt_metadata.get(key)
        if path_ref and Path(str(path_ref)).exists():
            artifacts.append(
                ArtifactMeta.from_file(
                    Path(str(path_ref)),
                    stage="assembly_dedup",
                    method_name=ASSEMBLY_DEDUP_METHOD,
                    artifact_type=artifact_type,
                    metadata={
                        "candidate_id": dedup_out.get("candidate_id"),
                        "dependency_refs": [
                            source_candidate.primary_output_ref.model_dump(mode="json")
                        ],
                    },
                )
            )
    output_artifact_refs = register_artifact_records(
        data_dir,
        session_id,
        artifacts,
    )
    artifact_ref_by_path = {
        Path(artifact.file_path).resolve(strict=False): ref
        for artifact, ref in zip(artifacts, output_artifact_refs, strict=True)
    }
    primary_output = artifact_ref_by_path[output_assembly_ref.resolve(strict=False)]
    planned_candidate = AssemblyCandidateBundle(
        session_id=session_id,
        candidate_id=candidate_id,
        method_name=ASSEMBLY_DEDUP_METHOD,
        status="planned",
        input_type=source_candidate.bundle.input_type,
        input_member_ids={"primary": list(dedup_out.get("input_member_ids") or [])},
        input_member_platforms={
            "primary": list(dedup_out.get("input_member_platforms") or [])
        },
        parameter_attempt_id=attempt_index,
        genome_size_prior=source_candidate.bundle.genome_size_prior,
        expected_outputs=["primary_assembly"],
    )
    plan_path = output_assembly_ref.with_name("purged_candidate.planned.json")
    plan_source = stage_work_dir(
        state,
        "assembly_dedup",
        "purged_candidate.planned.json",
    )
    if dedup_out.get("recommendation_mode") == "advisor":
        plan_source = attempt.working_dir / plan_source.name
    plan_source.write_text(
        json.dumps(planned_candidate.model_dump(mode="json"), indent=2),
        encoding="utf-8",
    )
    plan_artifact = ArtifactMeta.from_file(
        plan_source,
        stage="assembly_dedup",
        method_name=ASSEMBLY_DEDUP_METHOD,
        artifact_type=ASSEMBLY_CANDIDATE_BUNDLE,
        metadata={
            "candidate_id": candidate_id,
            "dependency_refs": [
                source_candidate.ref.model_dump(mode="json"),
                source_candidate.primary_output_ref.model_dump(mode="json"),
            ],
        },
    )
    published_plan = publish_artifact_record(
        data_dir,
        session_id,
        plan_artifact,
        destination=plan_path,
    )
    executed_data = planned_candidate.model_dump(mode="json")
    executed_data.update(
        {
            "status": "executed",
            "plan_ref": published_plan.ref.model_dump(mode="json"),
            "primary_output": primary_output.model_dump(mode="json"),
            "log_refs": {
                "stdout": execution.evidence.stdout_ref.model_dump(mode="json"),
                "stderr": execution.evidence.stderr_ref.model_dump(mode="json"),
            },
        }
    )
    purged_candidate = AssemblyCandidateBundle.model_validate(executed_data)
    bundle_path = output_assembly_ref.with_name("purged_candidate.executed.json")
    bundle_source = stage_work_dir(
        state,
        "assembly_dedup",
        "purged_candidate.executed.json",
    )
    if dedup_out.get("recommendation_mode") == "advisor":
        bundle_source = attempt.working_dir / bundle_source.name
    bundle_source.write_text(
        json.dumps(purged_candidate.model_dump(mode="json"), indent=2),
        encoding="utf-8",
    )
    bundle_artifact = ArtifactMeta.from_file(
        bundle_source,
        stage="assembly_dedup",
        method_name=ASSEMBLY_DEDUP_METHOD,
        artifact_type=ASSEMBLY_CANDIDATE_BUNDLE,
        metadata={
            "candidate_id": purged_candidate.candidate_id,
            "dependency_refs": [
                published_plan.ref.model_dump(mode="json"),
                primary_output.model_dump(mode="json"),
                execution.evidence.stdout_ref.model_dump(mode="json"),
                execution.evidence.stderr_ref.model_dump(mode="json"),
            ],
        },
    )
    published_bundle = publish_artifact_record(
        data_dir,
        session_id,
        bundle_artifact,
        destination=bundle_path,
    )
    verified_purged = load_executed_candidate_bundle(
        data_dir,
        session_id,
        published_bundle.ref,
        expected_method_name=ASSEMBLY_DEDUP_METHOD,
        expected_candidate_id=candidate_id,
        expected_parameter_attempt_id=attempt_index,
    )
    if verified_purged.primary_output_ref != primary_output:
        return _fail(state, "purged candidate primary output ref drifted")
    artifacts.extend([plan_artifact, bundle_artifact])
    register_artifact_records(data_dir, session_id, artifacts)
    artifact_payloads = [artifact.model_dump(mode="json") for artifact in artifacts]
    ledger = Ledger(data_dir)
    attempt_id = attempt.attempt_id
    ledger.record_attempt_succeeded(session_id, attempt, artifacts=artifact_payloads)
    record_registered_artifacts(
        data_dir,
        session_id,
        artifact_payloads,
        attempt_id=attempt_id,
    )
    return _update_output(
        state,
        {
            "status": "dedup_ran",
            "purge_dups_status": "completed",
            "purged_assembly_ref": str(verified_purged.primary_output_path),
            "purged_candidate_bundle_ref": verified_purged.ref.model_dump(mode="json"),
            "purged_primary_output_ref": (
                verified_purged.primary_output_ref.model_dump(mode="json")
            ),
            "artifact_refs": [str(artifact.file_path) for artifact in artifacts],
        },
    )


def fail_assembly_dedup(state: TopLevelState) -> StateUpdate:
    return _fail_workflow_occurrence(state, _output(state))


def route_after_dedup_commit(state: TopLevelState) -> str:
    """Route commit validation failures through the terminal settlement node."""

    return "fail" if _output(state).get("status") == "failed" else "done"


def _selected_assembly_candidate(
    state: TopLevelState,
) -> VerifiedExecutedCandidate | None:
    resolution = resolve_stage_resource(
        state,
        resource_spec=ASSEMBLY_CANDIDATES_SPEC,
    )
    if not resolution.found:
        return None
    raw_ref = resolution.metadata.get("candidate_bundle_ref")
    if raw_ref is None:
        raise ValueError("assembly resource has no candidate_bundle_ref")
    verified = load_executed_candidate_bundle(
        absolute_data_dir(state),
        state["session_id"],
        ArtifactRef.model_validate(raw_ref),
    )
    projected_primary = resolution.metadata.get("primary_output_ref")
    if projected_primary is None:
        raise ValueError("assembly resource has no primary_output_ref")
    if ArtifactRef.model_validate(projected_primary) != verified.primary_output_ref:
        raise ValueError(
            "assembly resource primary_output_ref does not match candidate bundle"
        )
    if list(resolution.paths) != [str(verified.primary_output_path)]:
        raise ValueError(
            "assembly resource paths do not match candidate primary output"
        )
    return verified


def _dedup_source_candidate(
    state: TopLevelState,
    output: AssemblyDedupCursor,
) -> VerifiedExecutedCandidate:
    raw_ref = output.get("candidate_bundle_ref")
    if raw_ref is None:
        raise ValueError("dedup cursor has no candidate_bundle_ref")
    verified = load_executed_candidate_bundle(
        absolute_data_dir(state),
        state["session_id"],
        ArtifactRef.model_validate(raw_ref),
        expected_candidate_id=output.get("candidate_id"),
    )
    if (
        ArtifactRef.model_validate(output.get("input_primary_output_ref"))
        != verified.primary_output_ref
    ):
        raise ValueError(
            "dedup input_primary_output_ref does not match candidate bundle"
        )
    if Path(str(output.get("input_assembly_ref"))).resolve(strict=False) != (
        verified.primary_output_path.resolve(strict=False)
    ):
        raise ValueError(
            "dedup input assembly path does not match candidate primary output"
        )
    if (
        list(output.get("input_member_ids") or [])
        != verified.bundle.input_member_ids["primary"]
        or list(output.get("input_member_platforms") or [])
        != verified.bundle.input_member_platforms["primary"]
    ):
        raise ValueError("dedup primary member intent drifted from candidate bundle")
    return verified


def _registered_assembly_read_members(
    state: TopLevelState,
) -> list[RuntimeReadMember]:
    """Bind current reads for depth evaluation of a registered external assembly.

    Its primary member identifies the FASTA asset, not the original assembly reads.
    Current reads provide mapping evidence only, never inferred assembly provenance.
    """

    members = resolve_long_read_members(state)
    if not members:
        raise ValueError(
            "registered assembly read_depth requires registered long reads"
        )
    if len({member.member_id for member in members}) != len(members):
        raise ValueError("runtime long-read member ID is duplicated")
    return members


def _selected_primary_members(
    state: TopLevelState,
    member_ids: list[str],
    member_platforms: list[str],
) -> list[RuntimeReadMember]:
    if not member_ids or len(member_ids) != len(member_platforms):
        raise ValueError("dedup primary member IDs/platforms are empty or mismatched")
    resolved = resolve_long_read_members(state)
    by_id: dict[str, RuntimeReadMember] = {}
    for resolved_member in resolved:
        if resolved_member.member_id in by_id:
            raise ValueError(
                "runtime long-read member ID is duplicated: "
                f"{resolved_member.member_id!r}"
            )
        by_id[resolved_member.member_id] = resolved_member
    selected: list[RuntimeReadMember] = []
    for member_id, platform in zip(member_ids, member_platforms, strict=True):
        selected_member: RuntimeReadMember | None = by_id.get(member_id)
        if selected_member is None:
            raise ValueError(
                f"candidate primary read member is unavailable: {member_id!r}"
            )
        if selected_member.platform != platform:
            raise ValueError(
                f"candidate primary read platform drifted for {member_id!r}: "
                f"{selected_member.platform!r} != {platform!r}"
            )
        selected.append(selected_member)
    return selected


def read_depth_members(
    state: TopLevelState, output: AssemblyDedupCursor
) -> list[RuntimeReadMember]:
    """Resolve depth evidence for both advice and execution."""
    candidate = _dedup_source_candidate(state, output)
    if candidate.bundle.input_type == "assembly_fasta_registered":
        return _registered_assembly_read_members(state)
    return _selected_primary_members(
        state,
        list(output.get("input_member_ids") or []),
        list(output.get("input_member_platforms") or []),
    )
