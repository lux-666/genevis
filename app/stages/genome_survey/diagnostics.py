"""Extract bounded diagnostics from existing GenomeScope and Jellyfish files."""

from __future__ import annotations

import math
from pathlib import Path

from app.schemas.survey import KmerSpectrum


def mean_read_length(bases: int, reads: int) -> int:
    """Round the observed mean to the integer supplied to GenomeScope 1."""
    return (bases + reads // 2) // reads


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
            or columns[0]
            not in {"r", "r1", "length", "kmercov", "kcov", "err", "bias", "d"}
        ):
            continue
        name = "r1" if columns[0] == "r" else columns[0]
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
            name in {"length", "kmercov", "kcov"} and (value <= 0 or se > value)
        ):
            warnings.append(f"model_{name}_unstable")
    if not parameters:
        warnings.append("model_parameters_unavailable")
    return parameters, warnings


def fitted_coverage(params: dict[str, dict[str, float]]) -> float | None:
    return (params.get("kmercov") or params.get("kcov") or {}).get("estimate")


def histogram_bins(path: Path) -> dict[int, int]:
    bins: dict[int, int] = {}
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if not line.strip() or line.startswith("#"):
                continue
            try:
                depth, count = map(int, line.split())
            except ValueError:
                return {}
            if depth < 0 or count < 0 or depth in bins:
                return {}
            if depth:
                bins[depth] = count
    return bins


def histogram_peaks(hist: Path | dict[int, int]) -> list[dict[str, int]]:
    """Describe interior modes, without assigning error, copy number or zygosity.

    The terminal Jellyfish bin may be an overflow bucket. Its contribution to
    the binned mass is approximate. The ratio is a diagnostic hypothesis only.
    """
    bins = histogram_bins(hist) if isinstance(hist, Path) else hist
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


def diploid_peak_pair(
    bins: dict[int, int], peaks: list[dict[str, int]]
) -> tuple[int, int] | None:
    """Screen for a distinct, supported mode near half the dominant depth."""
    modes = [p for p in peaks if p["multiplicity"] >= 10]
    if len(modes) < 2:
        return None
    main = modes[0]["multiplicity"]
    for mode in modes[1:]:
        low = mode["multiplicity"]
        if abs(2 * low - main) > 0.1 * main or bins[low] < 0.05 * bins[main]:
            continue
        # Reject isolated spikes and shallow ripples on a broad peak.
        if any(
            min(bins.get(x - 1, 0), bins.get(x + 1, 0)) < 0.25 * bins[x]
            for x in (low, main)
        ):
            continue
        if min(bins.get(i, 0) for i in range(low + 1, main)) <= 0.9 * bins[low]:
            return low, main
    return None


def summarize_spectrum(
    bins: dict[int, int], peaks: list[dict[str, int]], k: int
) -> KmerSpectrum | None:
    """Sample the dominant interior mode; exclude the terminal overflow bin."""
    if not peaks:
        return None
    main = peaks[0]["multiplicity"]
    height = bins[main]
    end = max(bins)
    low = high = main
    while bins.get(low - 1, 0) * 2 >= height:
        low -= 1
    while high + 1 < end and bins.get(high + 1, 0) * 2 >= height:
        high += 1
    half = main // 2
    depths = {half - 10, half, half + 10}
    depths.update(
        round(main * n / 10)
        for n in (7, 8, 9, 10, 11, 12, 13, 15, 18, 20, 25, 30, 40, 50, 100)
    )
    result: KmerSpectrum = {
        "k": k,
        "main_depth": main,
        "main_height": height,
        "contiguous_half_max_depth_interval": [low, high],
        "height_over_main_by_depth": {
            str(d): round(bins[d] / height, 6)
            for d in sorted(depths)
            if d in bins and d < end
        },
    }
    # Do not infer unreported counts from sparse or truncated histograms.
    if 1 in bins:
        result["singleton_distinct"] = bins[1]
    if end > 5 and all(d in bins for d in range(2, 6)):
        result["distinct_at_depth_2_to_5"] = sum(bins[d] for d in range(2, 6))
    valley = [d for d in bins if 2 <= d <= half]
    if valley:
        d = min(valley, key=lambda x: (bins[x], x))
        result["min_height_between_2_and_half_depth"] = [d, bins[d]]
    window = [d for d in bins if d < end and 18 * main <= 10 * d <= 22 * main]
    if window:
        d = max(window, key=lambda x: (bins[x], -abs(x - 2 * main), -x))
        result["nearest_2x_window_max"] = [d, bins[d]]
    return result


def count_audit(
    hist: Path | dict[int, int],
    stats: Path | None,
    *,
    depth: float | None,
    read_counts: tuple[int, int] | None,
    k: int,
    error_rate: float | None,
    ploidy: int,
) -> tuple[dict[str, int | float], list[str], list[dict[str, int]]]:
    """Compare multiplicities, never distinct counts or bases divided by kcov."""
    bins = histogram_bins(hist) if isinstance(hist, Path) else hist
    peaks = histogram_peaks(bins)
    mass = sum(x * n for x, n in bins.items())
    audit: dict[str, int | float] = {"histogram_total": mass}
    if read_counts:
        bases, reads = read_counts
        audit.update(input_bases=bases, input_reads=reads)
        if reads > 0:
            audit["mean_read_length_bp"] = mean_read_length(bases, reads)
        # Approximate for trimmed reads, short reads and windows containing Ns.
        windows = bases - reads * (k - 1)
        if windows > 0:
            audit["expected_windows_approx"] = windows
    warnings = []
    if not mass:
        warnings.append("invalid_kmer_histogram")
    if depth and depth > 0:
        audit["model_full_depth"] = depth
        audit["histogram_size_ceiling_bp"] = round(mass / depth)
    if ploidy == 2 and (pair := diploid_peak_pair(bins, peaks)):
        low, main = pair
        audit.update(lower_peak=low, dominant_peak=main)
        if (
            not depth
            or abs(depth / 2 - low) > 0.1 * low
            or abs(depth - main) > 0.1 * main
        ):
            warnings.append("ambiguous_genomescope_peaks")
    if error_rate is not None:
        audit["model_non_error_kmers"] = round(mass * (1 - error_rate) ** k)
    if stats is None:
        return audit, [*warnings, "jellyfish_stats_unavailable"], peaks
    values = {}
    for line in stats.read_text(encoding="utf-8").splitlines():
        name, _, raw = line.partition(":")
        if raw.strip().isdigit():
            values[name.strip()] = int(raw)
    total = values.get("Total", 0)
    if total <= 0:
        return audit, [*warnings, "invalid_jellyfish_stats"], peaks
    if "Max_count" in values:
        audit["max_count"] = values["Max_count"]
    gap = total - mass
    audit.update(jellyfish_total=total, histogram_gap=gap, gap_fraction=gap / total)
    if gap < 0:
        warnings.append("histogram_exceeds_database")
    elif gap:
        warnings.append(
            "histogram_mass_loss"
            if gap / total >= 0.01
            else "minor_histogram_mass_loss"
        )
        if depth and depth > 0:
            audit["gap_equivalent_bp"] = round(gap / depth)
    if expected := audit.get("expected_windows_approx"):
        audit["window_gap"] = expected - total
        if abs(total - expected) > 0.05 * expected:
            warnings.append("qc_kmer_count_discrepancy")
    return audit, warnings, peaks
