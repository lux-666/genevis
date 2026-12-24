"""Shared execution lifecycle for read-QC command method subgraphs."""

from __future__ import annotations

import csv
import math
import shlex
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

from app.schemas.artifacts import READ_QC_LONG_READ_STATS, ArtifactMeta
from app.schemas.execution import ArtifactInputDependency, InputDependency
from app.schemas.manifest import _detect_format
from app.schemas.state import StateUpdate, TopLevelState
from app.stages.read_qc import distribution
from app.stages.read_qc.constants import METHOD_NAME
from app.stages.read_qc.state import (
    ReadQCStageCursor,
    SeqkitSummaryJson,
    read_read_qc_stage_output,
    update_read_qc_stage_output,
)
from app.storage.artifacts import publish_or_recover_work_artifact
from app.storage.paths import DataLayoutError


def read_qc_output(state: TopLevelState) -> ReadQCStageCursor:
    return read_read_qc_stage_output(state)


def update_read_qc_output(
    state: TopLevelState,
    payload: Mapping[str, object],
) -> StateUpdate:
    return update_read_qc_stage_output(state, payload)


def fail_update(state: TopLevelState, reason: str) -> StateUpdate:
    return update_read_qc_output(state, {"status": "failed", "reason": reason})


def read_paths_from_output(output: ReadQCStageCursor) -> list[Path]:
    values = output.get("raw_long_reads_paths")
    if values:
        return [Path(str(value)) for value in values]
    value = output.get("raw_long_reads_path")
    return [Path(str(value))] if value else []


def read_input_dependencies(
    state: TopLevelState,
    output: ReadQCStageCursor,
    paths: list[Path],
) -> list[InputDependency]:
    """Freeze reads according to their authoritative asset/artifact source."""

    from app.execution.input_integrity import (
        artifact_input_dependency,
        asset_input_dependencies,
    )

    artifact_refs = list(output.get("input_artifact_refs") or [])
    if artifact_refs:
        if len(artifact_refs) != len(paths):
            raise ValueError(
                "artifact input dependency cardinality mismatch: "
                f"{len(artifact_refs)} refs vs {len(paths)} paths"
            )
        return [
            artifact_input_dependency(state, artifact_ref, path)
            for artifact_ref, path in zip(artifact_refs, paths, strict=True)
        ]
    return list(
        asset_input_dependencies(
            state,
            list(output.get("input_asset_refs") or []),
            paths,
        )
    )


def direct_read_set_provenance(
    input_dependencies: Iterable[InputDependency],
    *,
    read_set: str,
) -> dict[str, object]:
    """Return the durable direct-input proof for a whole-read-set aggregate.

    Artifact-index ``dependency_refs`` can only name run-owned artifacts.
    This provenance payload preserves the ordered asset/artifact byte evidence
    that the frozen command actually consumed, including external assets.
    """

    return {
        "kind": "direct_whole_read_set",
        "read_set": read_set,
        "input_dependencies": [
            dependency.model_dump(mode="json") for dependency in input_dependencies
        ],
    }


def direct_read_set_dependency_refs(
    input_dependencies: Iterable[InputDependency],
    *,
    asset_registry_ref: object | None = None,
) -> list[dict[str, object]]:
    """Return indexable direct-input refs in the same order as dependencies."""

    dependencies = list(input_dependencies)
    refs = [
        dependency.artifact_ref.model_dump(mode="json")
        for dependency in dependencies
        if isinstance(dependency, ArtifactInputDependency)
    ]
    if any(dependency.kind == "asset" for dependency in dependencies) and isinstance(
        asset_registry_ref, dict
    ):
        return [dict(asset_registry_ref), *refs]
    return refs


def filtered_long_reads_path(
    artifact_dir: Path, input_path: Path, *, index: int, total: int, fmt: str | None
) -> Path:
    resolved_format = fmt or _detect_format(input_path)
    ext = ".fasta" if resolved_format == "fasta" else ".fastq"
    return artifact_dir / (
        f"filtered_long_reads{ext}"
        if total == 1
        else f"filtered_long_reads_{index}{ext}"
    )


def seqkit_aggregate_length_commands(
    input_args: str,
    *,
    aggregate_stats_path: Path,
) -> str:
    """Return one direct whole-read-set SeqKit aggregate command.

    SeqKit emits a row per path when passed multiple inputs.  Streaming the
    exact declared paths through ``seqkit seq`` into one stdin-backed
    ``seqkit stats -a`` invocation produces one aggregate row for every
    cardinality and retains all SeqKit-derived fields, including quality.
    """

    quoted_aggregate = shlex.quote(str(aggregate_stats_path))
    # Freeze the worker alongside the command so recovery uses the original
    # implementation. The stream is consumed once, without a second FASTQ scan.
    worker = Path(distribution.__file__).read_text(encoding="utf-8")
    return (
        f"seqkit seq {input_args} | {shlex.quote(sys.executable)} -I -c "
        f"{shlex.quote(worker)} seqkit stats -a -T - > {quoted_aggregate}\n"
    )


def collect_legacy_seqkit_stats(
    data_dir: str,
    session_id: str,
    stats_path: object,
    metadata: dict[str, object],
) -> ArtifactMeta | None:
    """Keep the original artifact set when collecting an older frozen script."""
    if not isinstance(stats_path, str) or not stats_path:
        return None
    published = publish_or_recover_work_artifact(
        data_dir,
        session_id,
        stats_path,
        stage="read_qc",
        method_name=METHOD_NAME,
        artifact_type=READ_QC_LONG_READ_STATS,
        metadata=metadata,
    )
    return ArtifactMeta.from_file(
        published.path,
        stage="read_qc",
        method_name=METHOD_NAME,
        artifact_type=READ_QC_LONG_READ_STATS,
        metadata=metadata,
    )


def parse_seqkit_summary(
    aggregate_stats_path: Path,
    *,
    input_count: int,
    sequence_format_hint: str | None = None,
) -> SeqkitSummaryJson:
    """Parse the single SeqKit row measured over the whole read set."""

    with aggregate_stats_path.open("r", encoding="utf-8") as handle:
        aggregate_rows = list(csv.DictReader(handle, delimiter="\t"))
    if len(aggregate_rows) != 1:
        raise DataLayoutError(
            "SeqKit whole-read-set aggregate stats must contain exactly one row"
        )
    aggregate_row = aggregate_rows[0]
    num_seqs = parse_int(aggregate_row.get("num_seqs"))
    sum_len = parse_int(aggregate_row.get("sum_len"))
    avg_len = parse_float(aggregate_row.get("avg_len"))
    if (
        num_seqs is None
        or sum_len is None
        or num_seqs < 0
        or sum_len < 0
        or (num_seqs == 0 and sum_len != 0)
    ):
        raise DataLayoutError("SeqKit whole-read-set aggregate has invalid read totals")
    expected_avg_len = sum_len / num_seqs if num_seqs else 0.0
    if avg_len is None or not math.isclose(
        avg_len,
        expected_avg_len,
        rel_tol=0.0,
        abs_tol=0.05 + math.ulp(expected_avg_len),
    ):
        raise DataLayoutError(
            "SeqKit whole-read-set aggregate invariant failed: "
            f"avg_len={avg_len!r}, expected {expected_avg_len!r}"
        )
    return {
        "files": input_count,
        "num_seqs": num_seqs,
        "sum_len": sum_len,
        "total_bases": sum_len,
        "min_len": parse_int(aggregate_row.get("min_len")),
        "avg_len": avg_len,
        "max_len": parse_int(aggregate_row.get("max_len")),
        "n50": parse_int(row_value(aggregate_row, "N50", "n50")),
        "length_p25": parse_float(aggregate_row.get("Q1")),
        "length_p50": parse_float(aggregate_row.get("Q2")),
        "length_p75": parse_float(aggregate_row.get("Q3")),
        "reads_lt_1000_fraction": parse_float(
            aggregate_row.get("reads_lt_1000_fraction")
        ),
        "reads_lt_5000_fraction": parse_float(
            aggregate_row.get("reads_lt_5000_fraction")
        ),
        "read_mean_phred_p25": parse_float(aggregate_row.get("read_mean_phred_p25")),
        "read_mean_phred_p50": parse_float(aggregate_row.get("read_mean_phred_p50")),
        "read_mean_phred_p75": parse_float(aggregate_row.get("read_mean_phred_p75")),
        "q40_percent": parse_float(aggregate_row.get("q40_percent")),
        "q20_percent": quality_value(
            aggregate_row,
            "Q20(%)",
            "q20_percent",
            "Q20",
            sequence_format_hint=sequence_format_hint,
        ),
        "q30_percent": quality_value(
            aggregate_row,
            "Q30(%)",
            "q30_percent",
            "Q30",
            sequence_format_hint=sequence_format_hint,
        ),
        "avg_qual": quality_value(
            aggregate_row,
            "AvgQual",
            "avg_qual",
            sequence_format_hint=sequence_format_hint,
        ),
    }


def row_value(row: dict[str, str], *keys: str) -> str | None:
    return next((row[key] for key in keys if key in row), None)


def parse_int(value: str | None) -> int | None:
    return int(value.replace(",", "")) if value not in {None, ""} else None


def parse_float(value: str | None) -> float | None:
    return float(value.replace(",", "")) if value not in {None, ""} else None


def quality_value(
    row: dict[str, str],
    *keys: str,
    sequence_format_hint: str | None = None,
) -> float | None:
    """Normalize one SeqKit quality metric in the aggregate row.

    SeqKit 2.13.0 reports an empty FASTQ read set with zero quality values,
    while retained TSVs can also contain blank quality cells from older runs.
    Both encode the same no-read FASTQ result. FASTA quality remains
    inapplicable, including for an empty FASTA input.
    """

    sequence_format = _sequence_format(row) or (sequence_format_hint or "").lower()
    if sequence_format == "fasta":
        return None
    if parse_int(row.get("num_seqs")) == 0 and parse_int(row.get("sum_len")) == 0:
        return 0.0
    return parse_float(row_value(row, *keys))


def _sequence_format(row: dict[str, str]) -> str | None:
    """Recover formats that SeqKit 2.13 omits for zero-sequence files."""

    explicit = str(row_value(row, "format", "Format") or "").strip().lower()
    if explicit:
        return explicit
    source = str(row_value(row, "file", "File") or "").strip().lower()
    for suffix in (".gz", ".bz2", ".xz"):
        if source.endswith(suffix):
            source = source[: -len(suffix)]
            break
    if source.endswith((".fa", ".fasta", ".fna", ".ffn", ".faa", ".frn")):
        return "fasta"
    if source.endswith((".fq", ".fastq")):
        return "fastq"
    return None
