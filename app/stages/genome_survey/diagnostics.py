"""Extract bounded diagnostics from existing GenomeScope and Jellyfish files."""

from __future__ import annotations

import math
from pathlib import Path


def model_parameters(path: Path) -> tuple[dict[str, dict[str, float]], list[str]]:
    """Read estimate and standard error from the R parameter table only."""
    parameters: dict[str, dict[str, float]] = {}
    warnings: list[str] = []
    in_table = False
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        columns = line.split()
        if columns[:3] == ["Estimate", "Std.", "Error"]:
            in_table = True
            continue
        if (
            not in_table
            or not columns
            or columns[0] not in {"r1", "length", "kmercov", "kcov", "err", "bias", "d"}
        ):
            continue
        name = columns[0]
        try:
            value, se = float(columns[1]), float(columns[2])
            if not math.isfinite(value) or not math.isfinite(se) or se < 0:
                raise ValueError
        except (ValueError, IndexError):
            warnings.append(f"model_{name}_unparsed")
            continue
        parameters[name] = {"estimate": value, "std_error": se}
        # r1 may legitimately sit at zero. Flag error spanning its entire
        # fraction scale, not every positive error near that boundary.
        if (name == "r1" and se >= 1) or (
            name in {"length", "kmercov"} and (value <= 0 or se > value)
        ):
            warnings.append(f"model_{name}_unstable")
    if not parameters:
        warnings.append("model_parameters_unavailable")
    return parameters, warnings


def histogram_peaks(path: Path) -> list[dict[str, int]]:
    """Describe interior modes, without assigning error, copy number or zygosity.

    The terminal Jellyfish bin may be an overflow bucket. Its contribution to
    the binned mass is approximate. The ratio is a diagnostic hypothesis only.
    """
    bins: dict[int, int] = {}
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if not line.strip() or line.startswith("#"):
                continue
            try:
                depth, count = map(int, line.split())
            except ValueError:
                return []
            if depth < 0 or count < 0 or depth in bins:
                return []
            if depth:
                bins[depth] = count
    if len(bins) < 3:
        return []
    mass = sum(depth * count for depth, count in bins.items())
    first, last = min(bins), max(bins)
    # Keep separated maxima only. A plateau is represented by its first bin.
    peaks: list[dict[str, int]] = []
    for depth in sorted(bins, key=lambda d: (-bins[d], d)):
        count = bins[depth]
        if depth <= first or depth >= last or not count:
            continue
        if any(
            bins.get(depth - i, 0) >= count or bins.get(depth + i, 0) > count
            for i in (1, 2)
        ):
            continue
        if any(
            abs(peak["multiplicity"] - depth) <= max(3, depth // 20) for peak in peaks
        ):
            continue
        peaks.append(
            {
                "multiplicity": depth,
                "distinct_kmers": count,
                "binned_mass_over_depth_bp": round(mass / depth),
            }
        )
        if len(peaks) == 6:
            break
    return peaks
