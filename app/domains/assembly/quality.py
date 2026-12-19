"""Advisory observations from already completed tool invocations."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

_CUTOFF = re.compile(r"please\s+recheck\s+the\s+cutoffs", re.I)
_STOP = re.compile(r"internal\s+stop\s+codons?", re.I)
_COUNTS = re.compile(r"\b(\d+)\s*(?:/|of|out of)\s*(\d+)\b", re.I)
_COUNT = re.compile(r"\b(\d+)\s+(?:complete\s+)?BUSCOs?\b", re.I)


def tool_quality(
    tool: Literal["calcuts", "busco"],
    sources: Mapping[str, Path],
    *,
    candidate_id: str,
    attempt_id: str,
    complete_buscos: int | None = None,
) -> dict[str, Any]:
    """Keep one original line per source for each known warning, including comments."""
    warnings: list[dict[str, Any]] = []
    inspected: list[str] = []
    has_text = False
    for source, path in sources.items():
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    has_text = True
                    if tool == "calcuts":
                        if not _CUTOFF.search(line):
                            continue
                        warning: dict[str, Any] = {"code": "calcuts_recheck_cutoffs"}
                    else:
                        if not _STOP.search(line):
                            continue
                        counts = _COUNTS.search(line)
                        count = counts or _COUNT.search(line)
                        numerator = int(count[1]) if count else None
                        denominator = int(counts[2]) if counts else complete_buscos
                        if numerator == 0 or re.search(
                            r"\bno internal stop", line, re.I
                        ):
                            continue
                        warning = {
                            "code": "busco_internal_stop_codons",
                            "numerator": numerator,
                            "denominator": denominator,
                        }
                    warnings.append(
                        {**warning, "text": line.rstrip("\r\n"), "source_ref": source}
                    )
                    break
            inspected.append(source)
        except OSError:
            continue
    return {
        "stage": "assembly_review" if tool == "busco" else "assembly_dedup",
        "candidate_id": candidate_id,
        "attempt_id": attempt_id,
        "tool": tool,
        "execution_status": "success",
        "quality_status": (
            "warning"
            if warnings
            else "no_known_warning"
            if has_text and len(inspected) == len(sources)
            else "unknown"
        ),
        "inspected_refs": inspected,
        "warnings": warnings,
    }


def quality_markdown(observations: list[dict[str, Any]]) -> list[str]:
    if not observations:
        return []
    lines = ["## Tool quality observations", ""]
    for item in observations:
        lines.append(
            f"- {item['stage']} / {item['candidate_id']} / {item['tool']} "
            f"(execution {item['execution_status']}, quality {item['quality_status']})"
        )
        for warning in item["warnings"]:
            counts = ""
            if warning.get("numerator") is not None:
                counts = f"{warning['numerator']}/{warning.get('denominator') or '?'} "
            text = warning["text"].replace("`", "'")
            lines.append(f"  - {counts}`{text}` — `{warning['source_ref']}`")
    return [*lines, ""]
