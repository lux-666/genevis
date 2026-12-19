"""Read-only, offline comparison of two completed runs with verified deliveries."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.reports.trace_writer import build_session_trace
from app.stages.sequence_changes import (
    SequenceInventory,
    sequence_changes,
    sequence_inventory,
)
from app.storage.artifacts import read_artifact_index_view
from app.storage.paths import SessionPaths


@dataclass(frozen=True)
class RunEvidence:
    summary: dict[str, Any]
    primary: SequenceInventory | None
    final: SequenceInventory


def _read_run(run_dir: Path) -> RunEvidence:
    paths = SessionPaths.from_run_dir(run_dir)
    trace = build_session_trace(paths.run_dir, paths.session_id)
    attribution = trace["assembly_attribution"]
    final_ref = attribution["final_delivery_ref"]
    if final_ref is None or trace.get("supervision_state") != "completed":
        raise ValueError(f"{run_dir} has no verified completed assembly delivery")
    index = read_artifact_index_view(paths.run_dir, paths.session_id)
    final = sequence_inventory(index.resolve(final_ref))
    branches = {row["artifact_id"]: row for row in attribution["branches"]}
    current = branches.get(final_ref["artifact_id"])
    primary = None
    postprocessing = []
    seen = set()
    previous = final
    while current and current["artifact_id"] not in seen:
        seen.add(current["artifact_id"])
        if current["stage"] == "assembly":
            primary = previous
            break
        parents = current["input_artifact_ids"]
        if len(parents) != 1 or parents[0] not in branches:
            break
        parent = branches[parents[0]]
        ref = index.ref_for_path(paths.resolve_ref(parent["path_ref"]))
        if ref.artifact_id != parent["artifact_id"]:
            raise ValueError("assembly input identity changed")
        before = sequence_inventory(index.resolve(ref))
        postprocessing.append(
            {
                "stage": current["stage"],
                "method_id": current["method_id"],
                "workflow_step_id": current["workflow_step_id"],
                "input_ref": parent["path_ref"],
                "output_ref": current["path_ref"],
                "changes": sequence_changes(before, previous),
            }
        )
        current, previous = parent, before
    return RunEvidence(
        {
            "session_id": paths.session_id,
            "primary_ref": current["path_ref"] if primary and current else None,
            "postprocessing": list(reversed(postprocessing)),
            "assembly_attribution": attribution,
            "quality_observations": trace["quality_observations"],
        },
        primary,
        final,
    )


def compare_evidence(left: RunEvidence, right: RunEvidence) -> dict[str, Any]:
    """Report right minus left, including losses of identical primary records."""
    final = sequence_changes(left.final, right.final)
    report: dict[str, Any] = {
        "left": left.summary,
        "right": right.summary,
        "direction": "right_minus_left",
        "primary": None,
        "final": final,
        "postprocessing_delta_bp": None,
        "different_retention": None,
        "conclusion": "descriptive_only",
    }
    if left.primary is None or right.primary is None:
        return report
    primary = sequence_changes(left.primary, right.primary)
    report["primary"] = primary
    report["postprocessing_delta_bp"] = final["delta_bp"] - primary["delta_bp"]
    differences = []
    for key in sorted(left.primary.keys() & right.primary.keys(), reverse=True):
        original = len(left.primary[key])
        a, b = left.final.get(key, []), right.final.get(key, [])
        if (
            original != len(right.primary[key])
            or len(a) == len(b)
            or max(len(a), len(b)) > original
        ):
            continue
        differences.append(
            {
                "sha256": key[1],
                "length_bp": key[0],
                "left_primary_ids": left.primary[key],
                "right_primary_ids": right.primary[key],
                "left_final_ids": a,
                "right_final_ids": b,
                "delta_bp": (len(b) - len(a)) * key[0],
            }
        )
    report["different_retention"] = differences
    return report


def run_comparison(left: Path, right: Path) -> int:
    try:
        result = compare_evidence(_read_run(left), _read_run(right))
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": "invalid_evidence", "message": str(exc)}))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    args = parser.parse_args()
    raise SystemExit(run_comparison(args.left, args.right))
