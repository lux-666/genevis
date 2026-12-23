"""Jellyfish count/histogram method subgraph and implementation."""

from __future__ import annotations

import csv
import shlex
from pathlib import Path
from typing import cast

from langgraph.graph.state import CompiledStateGraph

from app.control.workflow_plan import current_workflow_step_id
from app.execution.env_dispatch import resolve_method_env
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
from app.execution.method_outcomes import (
    MethodOutcome,
    has_execution_result,
    method_is_selected,
)
from app.execution.method_runner import build_frozen_attempt
from app.schemas.artifacts import (
    GENOME_SURVEY_KMER_DB,
    GENOME_SURVEY_KMER_HIST,
    GENOME_SURVEY_KMER_STATS,
    GENOME_SURVEY_READ_STATS,
    ArtifactRefJson,
)
from app.schemas.execution import ArtifactInputDependency, AssetInputDependency
from app.schemas.state import StateUpdate, TopLevelState
from app.stages.base import absolute_data_dir, record_attempt_success, stage_work_dir
from app.stages.genome_survey.constants import JELLYFISH_METHOD
from app.stages.genome_survey.inputs import matching_read_counts
from app.stages.genome_survey.method_application.support import (
    attempt_artifacts,
    survey_output,
    update_survey_output,
)
from app.stages.genome_survey.state import (
    ResolvedSurveyAssetsCursor,
    SurveyAssetCursor,
    SurveyInputFamily,
)
from app.storage.artifacts import artifact_ref_for_path
from app.workflow import is_terminal_failure

METHOD_NAME = JELLYFISH_METHOD
FROZEN_STATUS = "jellyfish_frozen"
RAN_STATUS = "jellyfish_ran"
COLLECTED_STATUS = "jellyfish_collected"


def jellyfish_outcome(state: TopLevelState) -> MethodOutcome | None:
    """Return Jellyfish's disposition when its selected lifecycle is terminal."""

    if not method_is_selected(state, METHOD_NAME):
        return None
    output = survey_output(state)
    if output.get("profile_platform"):
        return None  # The primary run owns the method disposition.
    substep = (output.get("substeps") or {}).get("kmer_count") or {}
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
    if is_terminal_failure(output.get("status")):
        if not has_execution_result(output, METHOD_NAME):
            return MethodOutcome(METHOD_NAME, "not_started")
        return MethodOutcome(
            METHOD_NAME,
            "failed",
            reason=str(output.get("reason") or "jellyfish_failed"),
        )
    return None


LIFECYCLE = MethodExecutionLifecycle(
    stage="genome_survey",
    name="jellyfish",
    method_name=METHOD_NAME,
    frozen_status=FROZEN_STATUS,
    ran_status=RAN_STATUS,
    outcome_policy=jellyfish_outcome,
)


def build_jellyfish_graph() -> CompiledStateGraph[
    TopLevelState, None, TopLevelState, TopLevelState
]:
    return build_method_graph(
        LIFECYCLE,
        freeze_jellyfish_attempt,
        collect_jellyfish_artifacts,
    )


def freeze_jellyfish_attempt(state: TopLevelState) -> StateUpdate:
    """Freeze the Jellyfish count/histo attempt."""
    output = survey_output(state)
    if output.get("status") != "local_execution_planned":
        return {}

    params = output["survey_parameters"]
    input_family: SurveyInputFamily = output.get("survey_input_family") or "short_reads"
    resolved_assets = output.get("resolved_assets") or {}
    assets = _assets_for_family(resolved_assets, input_family)
    read_paths = [str(Path(asset["path"])) for asset in assets if asset.get("path")]
    if not read_paths:
        return update_survey_output(
            state,
            {
                "status": "failed",
                "reason": (
                    f"genome_survey jellyfish has no readable input paths for family "
                    f"{input_family!r} (survey_input_refs="
                    f"{output.get('survey_input_refs') or []})"
                ),
            },
        )
    missing = [path for path in read_paths if not Path(path).exists()]
    if missing:
        preview = ", ".join(missing[:3])
        more = f" (+{len(missing) - 3} more)" if len(missing) > 3 else ""
        return update_survey_output(
            state,
            {
                "status": "failed",
                "reason": (
                    f"genome_survey jellyfish input paths missing on disk: "
                    f"{preview}{more}"
                ),
            },
        )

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
    run_name = f"jellyfish_{platform}" if platform else "jellyfish"
    working_dir = stage_work_dir(state, "genome_survey", run_name)
    working_dir.mkdir(parents=True, exist_ok=True)

    kmer_db = working_dir / "jellyfish_kmers.jf"
    stats = working_dir / "jellyfish_stats.txt"
    kmer_hist = working_dir / "kmer_hist.tsv"
    script_path = working_dir / "run_jellyfish.sh"
    try:
        reads_arg = " ".join(
            _jellyfish_read_arg(asset, path)
            for asset, path in zip(assets, read_paths, strict=True)
        )
    except ValueError as exc:
        return update_survey_output(
            state,
            {"status": "failed", "reason": f"jellyfish input compression error: {exc}"},
        )
    expected = [kmer_db, kmer_hist, stats]
    counts = matching_read_counts(state, output)
    measure = ""
    if not counts:
        read_stats = working_dir / "read_stats.tsv"
        expected.append(read_stats)
        measure = (
            f"seqkit stats -T -j {int(params['threads'])} {shlex.join(read_paths)} "
            f"> {shlex.quote(str(read_stats))}\n"
        )
    script_path.write_text(
        f"set -e\n{measure}"
        f"jellyfish count -C -m {int(params['kmer_size'])} "
        f"-s {shlex.quote(str(params['hash_size']))} "
        f"-t {int(params['threads'])} {reads_arg} -o {shlex.quote(str(kmer_db))}\n"
        f"jellyfish stats {shlex.quote(str(kmer_db))} > {shlex.quote(str(stats))}\n"
        # Bound per-thread histogram allocation even for extreme repeats.
        f"jellyfish histo -h 1000000 -t {int(params['threads'])} "
        f"{shlex.quote(str(kmer_db))} > {shlex.quote(str(kmer_hist))}\n",
        encoding="utf-8",
    )
    script_path.chmod(0o755)

    try:
        input_dependencies: list[ArtifactInputDependency | AssetInputDependency] = []
        for asset, path in zip(assets, read_paths, strict=True):
            read_artifact_ref = asset.get("read_artifact_ref")
            if read_artifact_ref is not None:
                input_dependencies.append(
                    artifact_input_dependency(state, read_artifact_ref, path)
                )
            else:
                input_dependencies.extend(
                    asset_input_dependencies(state, [str(asset["asset_id"])], [path])
                )
    except (OSError, ValueError) as exc:
        return update_survey_output(
            state,
            {"status": "failed", "reason": f"jellyfish input dependency error: {exc}"},
        )
    attempt = build_frozen_attempt(
        attempt_id=f"{session_id}:genome_survey:{run_name}",
        session_id=session_id,
        stage="genome_survey",
        method_name=METHOD_NAME,
        script_path=script_path,
        working_dir=working_dir,
        expected_outputs=expected,
        env=output.get("env"),
        env_spec=env_spec,
        input_dependencies=input_dependencies,
        metadata={
            "input_asset_refs": output.get("survey_input_refs", []),
            "input_family": input_family,
            "read_counts": counts,
            "kmer_size": params["kmer_size"],
            "kmer_db_path": str(kmer_db),
            "kmer_hist_path": str(kmer_hist),
        },
    )
    return freeze_method_attempts(
        state,
        LIFECYCLE,
        [attempt],
        stage_updates={
            "kmer_db_path": str(kmer_db),
            "kmer_hist_path": str(kmer_hist),
        },
    )


def collect_jellyfish_artifacts(state: TopLevelState) -> StateUpdate:
    """Collect Jellyfish k-mer database and histogram outputs."""
    output = survey_output(state)
    if output.get("status") != RAN_STATUS:
        return {}

    executions = load_method_executions(state, LIFECYCLE)
    if len(executions) != 1:
        raise ValueError("Jellyfish requires one execution attempt")
    attempt = executions[0].attempt
    artifacts = attempt_artifacts(
        state,
        attempt,
        {
            str(attempt.working_dir / "jellyfish_stats.txt"): GENOME_SURVEY_KMER_STATS,
            str(attempt.working_dir / "read_stats.tsv"): GENOME_SURVEY_READ_STATS,
            str(Path(output["kmer_db_path"])): GENOME_SURVEY_KMER_DB,
            str(Path(output["kmer_hist_path"])): GENOME_SURVEY_KMER_HIST,
        },
    )
    paths = {artifact.artifact_type: artifact.file_path for artifact in artifacts}
    counts = attempt.metadata.get("read_counts")
    if read_stats := paths.get(GENOME_SURVEY_READ_STATS):
        with Path(read_stats).open(encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        if not rows or any(
            not (row.get(key) or "").isdigit()
            for row in rows
            for key in ("sum_len", "num_seqs")
        ):
            raise OSError("SeqKit returned invalid GenomeScope read totals")
        counts = {
            "bases": sum(int(row["sum_len"]) for row in rows),
            "reads": sum(int(row["num_seqs"]) for row in rows),
            "source": "seqkit",
        }
    record_attempt_success(state, attempt, artifacts)
    kmer_db_path = str(paths[GENOME_SURVEY_KMER_DB])
    kmer_hist_path = str(paths[GENOME_SURVEY_KMER_HIST])
    kmer_db_ref = cast(
        ArtifactRefJson,
        artifact_ref_for_path(
            absolute_data_dir(state),
            state["session_id"],
            kmer_db_path,
            expected_type=GENOME_SURVEY_KMER_DB,
        ).model_dump(mode="json"),
    )
    kmer_hist_ref = cast(
        ArtifactRefJson,
        artifact_ref_for_path(
            absolute_data_dir(state),
            state["session_id"],
            kmer_hist_path,
            expected_type=GENOME_SURVEY_KMER_HIST,
        ).model_dump(mode="json"),
    )

    # Previously frozen attempts have only a database and histogram.
    extra: dict[str, object] = {}
    if counts:
        extra["survey_read_counts"] = counts
    if stats := paths.get(GENOME_SURVEY_KMER_STATS):
        extra["kmer_stats_ref"] = artifact_ref_for_path(
            absolute_data_dir(state),
            state["session_id"],
            stats,
            expected_type=GENOME_SURVEY_KMER_STATS,
        ).model_dump(mode="json")
    substeps = dict(output.get("substeps") or {})
    kmer_count = substeps.get("kmer_count") or {}
    substeps["kmer_count"] = {
        **kmer_count,
        "name": "kmer_count",
        "status": "executed",
        "method_name": attempt.method_name,
        "kmer_db_ref": kmer_db_ref,
        "kmer_hist_ref": kmer_hist_ref,
    }
    return update_survey_output(
        state,
        {
            "status": COLLECTED_STATUS,
            **extra,
            "kmer_db_path": kmer_db_path,
            "kmer_hist_path": kmer_hist_path,
            "kmer_db_artifact_ref": kmer_db_ref,
            "kmer_hist_artifact_ref": kmer_hist_ref,
            "artifact_refs": [
                *list(output.get("artifact_refs") or []),
                *[str(artifact.file_path) for artifact in artifacts],
            ],
            "substeps": substeps,
        },
    )


def _assets_for_family(
    assets: ResolvedSurveyAssetsCursor,
    family: SurveyInputFamily,
) -> list[SurveyAssetCursor]:
    return list(assets.get(family) or [])


def _jellyfish_read_arg(asset: SurveyAssetCursor, path: str) -> str:
    """Render one Jellyfish input from its frozen compression fact."""

    compression = str(asset.get("compression") or "unknown")
    if compression == "gzip":
        return f"<(gzip -cd -- {shlex.quote(path)})"
    if compression in {"none", "unknown"}:
        return shlex.quote(path)
    raise ValueError(f"unsupported compression {compression!r} for {path}")
