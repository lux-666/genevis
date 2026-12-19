"""Project branch provenance without choosing a winner or inferring causation."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from app.schemas.artifacts import (
    ASSEMBLY_DRAFT_ASSEMBLY,
    BASE_POLISH_ASSEMBLY,
    GAPCLOSER_ASSEMBLY,
    HIC_SCAFFOLDED_ASSEMBLY,
    T2T_PATCHED_ASSEMBLY,
)

_PRODUCTS = {
    ASSEMBLY_DRAFT_ASSEMBLY,
    BASE_POLISH_ASSEMBLY,
    GAPCLOSER_ASSEMBLY,
    HIC_SCAFFOLDED_ASSEMBLY,
    T2T_PATCHED_ASSEMBLY,
}


def branch_evidence(
    records: Iterable[dict[str, Any]],
    reviews: list[dict[str, Any]],
    *,
    delivery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    final = (delivery or {}).get("primary_output_ref")
    branches = []
    for record in records:
        if record.get("artifact_type") not in _PRODUCTS:
            continue
        key = record["artifact_id"]
        provenance = record.get("provenance", {})
        branches.append(
            {
                "stage": record["stage"],
                "workflow_step_id": record.get("workflow_step_id"),
                "method_id": record["method_id"],
                "artifact_id": key,
                "path_ref": record["path_ref"],
                "input_artifact_ids": [
                    r["artifact_id"]
                    for r in record.get("dependency_refs", [])
                    if isinstance(r, dict)
                    and r.get("artifact_id")
                    and r.get("artifact_type") in _PRODUCTS
                ],
                "reviews": [item for item in reviews if item["artifact_id"] == key],
                "is_final_delivery": key == final["artifact_id"] if final else None,
                "sequence_changes": provenance.get("sequence_changes"),
                "parameter_audit": provenance.get("parameter_audit"),
            }
        )
    return {
        "branches": branches,
        "final_delivery_ref": final,
        "conclusion": "descriptive_only",
    }


def attribution_markdown(attribution: dict[str, Any]) -> list[str]:
    branches = attribution.get("branches") or []
    if not branches:
        return []
    lines = [
        "## Assembly stages and review coverage",
        "",
        "Length and completeness alone cannot establish which method improved quality.",
        "",
    ]
    for branch in branches:
        stage = branch["stage"]
        label = "Primary assembly" if stage == "assembly" else stage
        final = " (final delivery)" if branch["is_final_delivery"] else ""
        lines.append(f"- {label}{final} — `{branch['path_ref']}`")
        if not branch["reviews"]:
            lines.append("  - No linked review evidence.")
        for review in branch["reviews"]:
            statuses = [
                f"{name} ({status})"
                for status, names in review["signals"].items()
                for name in names
            ]
            detail = ", ".join(statuses) or "no metrics recorded"
            lines.append(f"  - {review['candidate_id']} — {detail}")
        if changes := branch.get("sequence_changes"):
            if "delta_bp" not in changes:
                lines.append("  - Sequence comparison unavailable.")
            else:
                lines.append(
                    f"  - {changes['before_bp']:,} → {changes['after_bp']:,} bp "
                    f"({changes['delta_bp']:+,} bp). Exact content and copy counts."
                )
                for action in ("removed", "added"):
                    group = changes[action]
                    lines.append(
                        f"  - {action} — {group['count']:,} records / "
                        f"{group['bases_bp']:,} bp"
                    )
                    for item in group["sequences"]:
                        lines.append(
                            f"    - {', '.join(item['source_ids'])} — "
                            f"{item['length_bp']:,} bp × {item['copies']}"
                        )
                    if group["truncated"]:
                        lines.append("    - Only the largest examples are shown.")
        if audit := branch.get("parameter_audit"):
            policy = audit["recommendation"].get("policy", "unknown")
            lines.append(
                f"  - {policy} / build {audit['version'] or 'unknown'} — "
                f"{audit['confirmed_configuration_changes']} confirmed "
                "configuration changes"
            )
            if audit.get("shortest_read_bp") is not None:
                lines.append(
                    f"    - Shortest input read — {audit['shortest_read_bp']:,} bp"
                )
            for row in audit["parameters"]:
                option = row["flag"] or row["name"]
                default = row.get("default")
                suffix = f" (default {default})" if default is not None else ""
                lines.append(
                    f"    - `{option}` = {row['value']} — {row['status']}{suffix}"
                )
    if final_ref := attribution.get("final_delivery_ref"):
        lines.append(f"- Verified final delivery — `{final_ref['path_ref']}`")
    else:
        lines.append("- Final delivery has not been verified.")
    return [*lines, ""]
