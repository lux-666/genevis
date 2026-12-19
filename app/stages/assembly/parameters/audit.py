"""Observe approved ONT arguments without rewriting the execution contract."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from app.execution.attempt_owners import MethodExecution
from app.execution.evidence import read_execution_stderr_tail
from app.schemas.artifacts import ParameterAttempt
from app.schemas.state import TopLevelState
from app.storage.parameter_evidence import (
    ApprovedParameterBundleV3,
    ParameterEvidenceError,
    read_parameter_json,
)

_VERSION = re.compile(r"^\[M::main\]\s+Version:\s*(\S+)\s*$", re.M)


def bound_minimum(qc: dict[str, Any], reads: list[str]) -> int | None:
    """Only use statistics for exactly the same multiset of input files."""
    key = "filtered" if qc.get("read_set") == "post_filter" else "raw"
    paths = qc.get(f"{key}_long_reads_paths") or [qc.get(f"{key}_long_reads_path")]
    if (
        not reads
        or not isinstance(paths, list)
        or not all(isinstance(p, str) for p in paths)
    ):
        return None
    if sorted(paths) != sorted(reads):
        return None
    summary = qc.get("summary")
    length = summary.get("min_len") if isinstance(summary, dict) else None
    return length if type(length) is int and length > 0 else None


def freeze_audit_basis(
    state: TopLevelState, bundle: ApprovedParameterBundleV3, reads: list[str]
) -> dict[str, Any]:
    chain = bundle.chain
    snapshot = chain.input_snapshot
    minimum = None
    qc_ref = snapshot.dependency_refs.fact_source_refs.get("read_qc_summary")
    if qc_ref is not None:
        try:
            minimum = bound_minimum(read_parameter_json(state, qc_ref), reads)
        except ParameterEvidenceError:
            pass
    return {
        "shortest_read_bp": minimum,
        "qc_ref": qc_ref.path_ref if qc_ref else None,
        "versions": {
            name: {
                version: rule.model_dump(mode="json") for version, rule in rules.items()
            }
            for name in bundle.approved_l2
            if (rules := chain.catalog.parameters[name].version_evidence)
        },
    }


def parameter_effects(
    sources: Mapping[str, Any],
    argv: list[str],
    basis: Mapping[str, Any],
    version: str | None,
) -> list[dict[str, Any]]:
    rows = []
    minimum = basis.get("shortest_read_bp")
    for name, value in sources.get("l2_approved", {}).items():
        application = sources.get("applications", {}).get(name, {})
        flag = application.get("flag")
        emitted = False
        if flag and argv.count(flag) == 1:
            pos = argv.index(flag)
            emitted = (application["kind"] == "cli_switch" and value is True) or (
                application["kind"] == "cli_option"
                and argv[pos + 1 : pos + 2] == [str(value)]
            )
        rule = basis.get("versions", {}).get(name, {}).get(version, {})
        default = rule.get("default")
        behavior = rule.get("behavior")
        status = "unknown"
        if (
            emitted
            and version
            and sources.get("effective_parameters", {}).get(name) == value
        ):
            if behavior in {"unsupported", "implementation_uncertain"}:
                status = behavior
            elif default is not None and value == default:
                status = "explicit_default"
            elif (
                behavior == "read_length_filter"
                and minimum is not None
                and value <= minimum
            ):
                status = "data_noop"
            elif behavior == "configured" and default is not None:
                status = "effective_change"
        rows.append(
            {
                "name": name,
                "flag": flag,
                "value": value,
                "emitted": emitted,
                "default": default,
                "status": status,
                "source": rule.get("source"),
            }
        )
    return rows


def ont_parameter_audit(
    state: TopLevelState, execution: MethodExecution, attempt: ParameterAttempt
) -> dict[str, Any]:
    manifest = read_parameter_json(state, attempt.recommendation_manifest_ref)
    metadata = execution.attempt.metadata
    basis = metadata.get("audit_basis", {})
    stderr = read_execution_stderr_tail(state, execution.evidence) or ""
    versions = set(_VERSION.findall(stderr))
    version = next(iter(versions)) if len(versions) == 1 else None
    rows = parameter_effects(
        metadata.get("parameter_sources", {}), metadata.get("argv", []), basis, version
    )
    return {
        "attempt_id": execution.attempt.attempt_id,
        "method_id": attempt.method_id,
        "version": version,
        "version_ref": execution.evidence.stderr_ref.path_ref,
        "shortest_read_bp": basis.get("shortest_read_bp"),
        "qc_ref": basis.get("qc_ref"),
        "recommendation": manifest.get("summary", {}),
        "evidence_refs": {
            **{key: ref["path_ref"] for key, ref in manifest["refs"].items()},
            **{
                name: ref.path_ref
                for name, ref in {
                    "recommendation_manifest_ref": attempt.recommendation_manifest_ref,
                    "approval_decision_ref": attempt.approval_decision_ref,
                    "frozen_parameters_ref": attempt.frozen_parameters_ref,
                    "command_ref": attempt.command_ref,
                    "execution_ref": execution.execution_ref,
                }.items()
                if ref is not None
            },
        },
        "parameters": rows,
        "confirmed_configuration_changes": sum(
            row["status"] == "effective_change" for row in rows
        ),
    }
