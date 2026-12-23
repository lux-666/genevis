"""Related-species evidence, statistics and notebook production."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import yaml

from app.control.workflow_plan import current_workflow_step_id
from app.domains.assembly.constants import ASSEMBLY_CANDIDATES
from app.execution.database_resolution import (
    DatabaseResolutionError,
    resolve_ncbi_reference_dir,
)
from app.reference.ncbi import BUSCO_COMPONENTS, species_name_from_metadata
from app.reference.ncbi import (
    build_related_species_evidence_pack as _build_related_species_evidence_pack,
)
from app.reference.ncbi import (
    build_related_species_statistics_pack as _build_related_species_statistics_pack,
)
from app.schemas.artifacts import (
    ASSEMBLY_DRAFT_ASSEMBLY,
    ASSEMBLY_REVIEW_COMPARATIVE_NOTEBOOK,
    ASSEMBLY_REVIEW_RELATED_SPECIES_EVIDENCE_PACK,
    ASSEMBLY_REVIEW_RELATED_SPECIES_STATISTICS_PACK,
    ArtifactMeta,
    ArtifactRef,
)
from app.schemas.state import (
    StateUpdate,
    TopLevelState,
)
from app.stages.assembly_review.method_application.support import (
    ASSEMBLY_REVIEW_CONTRACT_METHOD,
)
from app.stages.assembly_review.method_application.support import (
    write_json_artifact as _write_json_artifact,
)
from app.stages.assembly_review.state import (
    AssemblyCandidateCursor,
    AssemblyEvalSignalCursor,
    AssemblyReviewCursor,
    assembly_review_output,
    update_assembly_review_output,
)
from app.stages.base import (
    absolute_data_dir,
    resolve_run_ref,
    stage_artifacts_dir,
    stage_work_dir,
)
from app.storage.artifacts import (
    artifact_ref_for_path,
    publish_artifact_record,
    read_artifact_index_view,
    record_registered_artifacts,
    register_artifact_records,
)
from app.workflow import is_terminal_failure

logger = logging.getLogger(__name__)


def build_related_species_evidence_pack(state: TopLevelState) -> StateUpdate:
    """Build non-blocking local NCBI evidence for the review report and LLM."""
    ar_out = assembly_review_output(state)
    if is_terminal_failure(ar_out.get("status")):
        return {}

    species_name = _target_species_name(state)
    reference_dir = _related_species_reference_dir(state, species_name)
    if reference_dir is None:
        return update_assembly_review_output(
            state,
            {
                "status": "failed",
                "reason": "frozen NCBI reference database is unavailable",
            },
        )
    evidence_pack = _build_related_species_evidence_pack(
        species_name, reference_dir=reference_dir
    )
    existing_ref = ar_out.get("related_species_evidence_pack_ref")
    if existing_ref and _json_artifact_payload_matches(existing_ref, evidence_pack):
        return {}

    evidence_ref = _write_json_artifact(
        state,
        "related_species_evidence_pack.json",
        evidence_pack,
        artifact_type=ASSEMBLY_REVIEW_RELATED_SPECIES_EVIDENCE_PACK,
    )
    return update_assembly_review_output(
        state,
        {
            "related_species_evidence_pack": evidence_pack,
            "related_species_evidence_pack_ref": evidence_ref,
        },
    )


def _related_species_reference_dir(
    state: TopLevelState,
    species_name: str | None,
) -> str | None:
    """Resolve NCBI evidence exclusively from the frozen dependency contract."""
    from app.execution.dependency_snapshot import load_frozen_dependency_resolver

    try:
        resolver = load_frozen_dependency_resolver(state["data_dir"])
        return resolve_ncbi_reference_dir(resolver, species_name=species_name)
    except (DatabaseResolutionError, OSError, TypeError, ValueError) as exc:
        logger.error("frozen NCBI database unavailable: %s", exc)
        return None


def statistics_pack_ref(state: TopLevelState, path: str) -> ArtifactRef:
    """Verify both the immutable bytes and ownership by this review step."""
    data_dir = absolute_data_dir(state)
    session_id = state["session_id"]
    index = read_artifact_index_view(data_dir, session_id)
    ref = artifact_ref_for_path(
        data_dir,
        session_id,
        path,
        index_view=index,
        expected_type=ASSEMBLY_REVIEW_RELATED_SPECIES_STATISTICS_PACK,
    )
    step_id = current_workflow_step_id(state, expected_stage="assembly_review")
    if index.record_for_ref(ref).get("workflow_step_id") != step_id:
        raise ValueError("statistics pack belongs to another review step")
    return ref


def build_related_species_statistics_and_notebook(
    state: TopLevelState,
) -> StateUpdate:
    """Build statistics pack and comparative notebook for assembly review."""
    ar_out = assembly_review_output(state)
    if is_terminal_failure(ar_out.get("status")):
        return {}

    species_name = _target_species_name(state)
    reference_dir = _related_species_reference_dir(state, species_name)
    if reference_dir is None:
        return update_assembly_review_output(
            state,
            {
                "status": "failed",
                "reason": "frozen NCBI reference database is unavailable",
            },
        )

    target_metrics, target_busco_lineage = _target_measurements(ar_out)

    statistics_pack = _build_related_species_statistics_pack(
        species_name,
        reference_dir=reference_dir,
        target_metrics=target_metrics,
        target_busco_lineage=target_busco_lineage,
    )

    candidates = ar_out.get("candidates", [])
    if len(candidates) > 1:
        statistics_pack["target_position"]["notes"].append("multiple_review_candidates")
    elif candidates and not _is_direct_assembly(candidates[0]):
        statistics_pack["target_position"]["notes"].append(
            "n50_percentile_unavailable:contig_level_unconfirmed"
        )

    data_dir = absolute_data_dir(state)
    session_id = state["session_id"]
    out_dir = stage_artifacts_dir(state, "assembly_review")
    notebook_path = out_dir / "assembly_review_report.ipynb"
    statistics_ref = ar_out.get("related_species_statistics_pack_ref")
    if statistics_ref and _json_artifact_payload_matches(
        statistics_ref, statistics_pack
    ):
        unchanged = True
    else:
        unchanged = False
        statistics_ref = _write_json_artifact(
            state,
            "related_species_statistics_pack.json",
            statistics_pack,
            artifact_type=ASSEMBLY_REVIEW_RELATED_SPECIES_STATISTICS_PACK,
        )
    statistics_artifact_ref = statistics_pack_ref(state, statistics_ref)

    existing_notebook = ar_out.get("assembly_review_comparative_notebook_ref")
    figures = ar_out.get("comparative_figures", {})
    reuse = False
    if unchanged and existing_notebook:
        if Path(existing_notebook).resolve() != notebook_path or any(
            Path(path).resolve().parent != out_dir / "figures"
            or Path(path).name != f"{name}.png"
            for name, path in figures.items()
        ):
            raise ValueError("comparative report paths do not match this review step")
        reuse = notebook_path.is_file() and all(
            Path(p).is_file() for p in figures.values()
        )

    if reuse:
        notebook_source = notebook_path
        figure_sources = figures
    else:
        from app.stages.assembly_review.notebook import (
            build_assembly_review_notebook,
            render_statistics_figures,
            write_notebook,
        )

        figure_sources = render_statistics_figures(
            statistics_pack,
            stage_work_dir(state, "assembly_review", "figures"),
            target_metrics=target_metrics,
        )
        notebook = build_assembly_review_notebook(
            statistics_pack=statistics_pack,
            evidence_pack=ar_out.get("related_species_evidence_pack", {}),
            target_metrics=target_metrics,
            session_id=session_id,
            statistics_pack_relpath=str(Path(statistics_ref).relative_to(out_dir)),
            figures_relpaths={
                name: f"figures/{Path(path).name}"
                for name, path in figure_sources.items()
            },
        )
        notebook_source = stage_work_dir(state, "assembly_review", notebook_path.name)
        write_notebook(notebook, notebook_source)

    figure_paths = {
        name: str(out_dir / "figures" / Path(path).name)
        for name, path in figure_sources.items()
    }
    artifacts = {
        Path(figure_paths[name]): ArtifactMeta.from_file(
            Path(path),
            stage="assembly_review",
            method_name=ASSEMBLY_REVIEW_CONTRACT_METHOD,
            artifact_type=f"assembly_review.figure.{name}",
            metadata={"figure_type": name},
        )
        for name, path in figure_sources.items()
    }
    artifacts[notebook_path] = ArtifactMeta.from_file(
        notebook_source,
        stage="assembly_review",
        method_name=ASSEMBLY_REVIEW_CONTRACT_METHOD,
        artifact_type=ASSEMBLY_REVIEW_COMPARATIVE_NOTEBOOK,
        metadata={"session_id": session_id, "figure_count": len(figure_sources)},
    )
    if reuse:
        refs = register_artifact_records(data_dir, session_id, list(artifacts.values()))
    else:
        refs = [
            publish_artifact_record(
                data_dir, session_id, artifact, destination=destination
            ).ref
            for destination, artifact in artifacts.items()
        ]
    if unchanged:
        # Fresh JSON publication already records its own event.
        refs.insert(0, statistics_artifact_ref)
    record_registered_artifacts(data_dir, session_id, refs)
    if reuse:
        return {}

    return update_assembly_review_output(
        state,
        {
            "related_species_statistics_pack_ref": statistics_ref,
            "assembly_review_comparative_notebook_ref": str(notebook_path),
            "comparative_figures": figure_paths,
        },
    )


def _is_direct_assembly(candidate: AssemblyCandidateCursor) -> bool:
    primary = candidate.get("primary_output_ref")
    return (
        candidate.get("method_name") in ASSEMBLY_CANDIDATES
        and isinstance(primary, dict)
        and primary.get("artifact_type") == ASSEMBLY_DRAFT_ASSEMBLY
    )


def _target_measurements(
    ar_out: AssemblyReviewCursor,
) -> tuple[dict[str, float] | None, str | None]:
    """A comparison target needs one candidate and its own measured lineage."""
    candidates = ar_out.get("candidates", [])
    if len(candidates) != 1 or not (candidate_id := candidates[0].get("candidate_id")):
        return None, None

    metrics, lineage = _candidate_measurements(candidate_id, ar_out.get("signals", []))
    target: dict[str, float] = {}
    quast = metrics.get("quast", {})
    if _is_direct_assembly(candidates[0]) and quast.get("n50") is not None:
        target["n50_bp"] = float(quast["n50"])
    if quast.get("total_length") is not None:
        target["assembly_size_bp"] = float(quast["total_length"])
    if quast.get("gc_percent") is not None:
        target["gc_percent"] = float(quast["gc_percent"])

    busco = metrics.get("busco", {})
    for component in BUSCO_COMPONENTS:
        value = busco.get(f"{component}_percent")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            target[f"busco_{component}_percent"] = float(value)
    return target or None, lineage


def _json_artifact_payload_matches(artifact_ref: Any, payload: dict[str, Any]) -> bool:
    path = Path(str(artifact_ref))
    if not path.exists():
        return False
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    return bool(existing == payload)


def _target_species_name(state: TopLevelState) -> str | None:
    """Read optional species metadata without making manifest parsing a gate."""
    manifest_ref = state.get("input_manifest_ref")
    if not manifest_ref:
        return None
    path = resolve_run_ref(state, str(manifest_ref))
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        raw = (
            json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
        )
    except (OSError, json.JSONDecodeError, yaml.YAMLError):
        return None
    if not isinstance(raw, dict):
        return None
    metadata = dict(raw.get("user_metadata") or {})
    return species_name_from_metadata(metadata)


def _candidate_measurements(
    candidate_id: str, signals: list[AssemblyEvalSignalCursor]
) -> tuple[dict[str, Any], str | None]:
    """Keep each reported measurement and its provenance from the same signal."""
    metrics: dict[str, Any] = {}
    lineage = None
    for signal in signals:
        if (
            signal.get("candidate_id") != candidate_id
            or signal.get("status") != "available"
        ):
            continue
        name = signal.get("signal_name")
        metadata = signal.get("metadata") or {}
        values = metadata.get("metrics")
        if not name or not isinstance(values, dict) or not values:
            continue
        metrics[name] = values
        if name == "busco":
            source = metadata.get("provenance")
            label = source.get("lineage_name") if isinstance(source, dict) else None
            lineage = label.strip() if isinstance(label, str) else None
    return metrics, lineage or None
