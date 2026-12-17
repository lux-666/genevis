"""Probe only methods relevant to this read-only plan, never sample data."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from app.control.workflow_plan import workflow_steps_from_run_config
from app.domains.assembly.selection import (
    NormalizedReadType,
    default_primary_method,
    method_input_error,
)
from app.execution.env_resolver import EnvResolver
from app.execution.method_preflight import probe_requirements
from app.execution.run_readiness import assembly_candidate_method_scope
from app.schemas.run_config import RunConfig


def plan_methods(
    config: RunConfig,
    read_type: NormalizedReadType | None,
    *,
    non_fastq_platforms: set[str],
    proposed: bool,
    mapping: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    inputs = config.assembly.hifiasm_inputs if config.assembly else None
    candidates: dict[str, dict[str, Any]] = {}
    for step in workflow_steps_from_run_config(config):
        if step["stage"] == "inventory" or (
            not proposed and not step["allow_local_execution"]
        ):
            continue
        deferred = step["stage"] == "assembly"
        methods = (
            assembly_candidate_method_scope()
            if deferred
            else step.get("selected_method_names", [])
        )
        for name in methods:
            if name == "read_qc.length_filter.skip":
                continue
            reason = None
            if deferred and read_type:
                reason = method_input_error(
                    name,
                    read_type,
                    non_fastq_platforms=non_fastq_platforms,
                    joint=bool(inputs and inputs.joint),
                )
            compatible = None if deferred and not read_type else not reason
            candidates[name] = {
                "method": name,
                "registered": True,
                "input_compatible": compatible,
                "selection_state": "ineligible"
                if compatible is False
                else "deferred"
                if deferred
                else "fixed",
                "runtime_available": None,
                "reason": reason or "Not probed",
            }
    rows = list(candidates.values())
    if not rows:
        return [], []
    try:
        resolver = EnvResolver(mapping)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        return rows, [
            {
                "code": "host_configuration",
                "message": "Cannot read the active host mapping.",
                "recovery": "Run gene-agent bootstrap --check. If missing, ask "
                "before running gene-agent bootstrap.",
            }
        ]
    eligible = [
        name for name, row in candidates.items() if row["input_compatible"] is True
    ]
    for name, result in probe_requirements(resolver, eligible, config=config).items():
        candidates[name].update(
            environment=result.env_target,
            runtime_available=result.status == "ok",
            version_check=result.version_check,
            reason=result.detail
            if result.version_check == "mismatch"
            else "probe_timeout"
            if result.timed_out
            else result.status,
            missing_tools=result.missing_tools,
        )
    alternatives = [r for r in rows if r["selection_state"] == "deferred"]
    if (
        read_type
        and config.assembly
        and config.assembly.method_route_advisor == "deterministic_baseline"
    ):
        # Other compatible candidates cannot substitute for the baseline.
        primary = default_primary_method(read_type)
        alternatives = [r for r in rows if r["method"] == primary]
    failures = [
        r
        for r in rows
        if r["selection_state"] == "fixed" and r["runtime_available"] is False
    ]
    if alternatives and all(
        r["input_compatible"] is False or r["runtime_available"] is False
        for r in alternatives
    ):
        failures.extend(alternatives)
    return rows, [
        {
            "code": "incompatible_input"
            if r["input_compatible"] is False
            else "probe_timeout"
            if r["reason"] == "probe_timeout"
            else "version_mismatch"
            if r.get("version_check") == "mismatch"
            else "missing_tool",
            "method": r["method"],
            "environment": r.get("environment", "unknown"),
            "message": r["reason"],
            "recovery": "Review the input and method choice before resubmitting."
            if r["input_compatible"] is False
            else "Repair the selected environment and re-plan.",
        }
        for r in failures
    ]
