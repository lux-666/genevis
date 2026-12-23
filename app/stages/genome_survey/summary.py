"""Interpret GenomeScope summary columns before resolving an execution prior."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from app.schemas.survey import SurveyAssessment, SurveyInterval

_LABELS = {
    "genome haploid length": "genome_size",
    "genome_size": "genome_size",
    "genome size": "genome_size",
    "haploid_length": "genome_size",
    "genome repeat length": "repeat_length",
    "genome unique length": "unique_length",
    "heterozygosity": "heterozygosity",
    "heterozygous (ab)": "heterozygosity",
    "homozygous (aa)": "homozygosity",
    "het": "heterozygosity",
    "repeat_fraction": "repeat_fraction",
    "repeat": "repeat_fraction",
    "repetitiveness": "repeat_fraction",
    "model fit": "model_fit",
    "read error rate": "read_error_rate",
}
_ROW = re.compile(
    r"^(" + "|".join(map(re.escape, _LABELS)) + r")(?:\s*=\s*|\s+)(.+)$", re.I
)
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?"
_VALUE = re.compile(r"(" + _NUMBER + r")\s*(%|bp)?(?=\s|$)", re.I)


@dataclass
class GenomeScopeSummary:
    estimates: dict[str, int | float | None] = field(
        default_factory=lambda: dict(
            genome_size=None, heterozygosity=None, repeat_fraction=None
        )
    )
    intervals: dict[str, SurveyInterval] = field(default_factory=dict)
    model_fit: dict[Literal["all", "full"], float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def _values(text: str, bp: bool) -> list[int | float]:
    values: list[int | float] = []
    while text:
        match = _VALUE.match(text)
        if not match:
            raise ValueError
        raw, unit = match.groups()
        raw = raw.replace(",", "")
        if bp:
            if unit == "%" or not raw.isdigit():
                raise ValueError
            values.append(int(raw))
        else:
            value = float(raw) / (100 if unit == "%" else 1)
            if (
                unit not in (None, "%")
                or not math.isfinite(value)
                or not 0 <= value <= 1
            ):
                raise ValueError
            values.append(value)
        text = text[match.end() :].lstrip()
    return values


def parse_genomescope_summary(path: Path) -> GenomeScopeSummary:
    result = GenomeScopeSummary()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _ROW.fullmatch(line.strip())
        if not match:
            continue
        key = _LABELS[match[1].lower()]
        bp = key == "genome_size" or key.endswith("_length")
        try:
            values = _values(match[2], bp)
            if key == "model_fit":
                # GenomeScope scores two different parts of the spectrum.
                if len(values) != 2:
                    raise ValueError
                result.model_fit = {"all": float(values[0]), "full": float(values[1])}
                continue
            if len(values) > 3 or (key == "genome_size" and min(values) <= 0):
                raise ValueError
            point: int | float | None = values[0]
            if len(values) >= 2:
                # Legacy fixtures also carry an explicit estimate before min and max.
                lo, hi = values[-2:]
                if not lo <= values[0] <= hi:
                    raise ValueError
                result.intervals[key] = {
                    "lower": lo,
                    "upper": hi,
                    "unit": "bp" if bp else "fraction",
                }
                if len(values) == 2 and lo != hi:
                    point = None
                if not bp and lo == 0 and hi == 1:
                    result.notes.append(f"{key}_uninformative")
                    point = None
            if key in result.estimates or point is not None:
                result.estimates[key] = point
        except ValueError:
            result.notes.append(f"genomescope_{key}_unparsed")
    size = result.estimates["genome_size"]
    repeat = result.estimates.get("repeat_length")
    if (
        size
        and repeat is not None
        and result.estimates["repeat_fraction"] is None
        and "repeat_fraction" not in result.intervals
    ):
        if repeat <= size:
            result.estimates["repeat_fraction"] = repeat / size
        else:
            result.notes.append("repeat_length_exceeds_genome_size")
    if not result.intervals and not any(
        v is not None for v in result.estimates.values()
    ):
        result.notes.append("genomescope_estimates_unparsed")
    return result


def assess_summary(
    summary: GenomeScopeSummary, input_warnings: list[str], *, provided: int | None
) -> tuple[SurveyAssessment, int | None]:
    warnings = [*input_warnings, *summary.notes]
    size = summary.estimates["genome_size"]
    interval = summary.intervals.get("genome_size")
    if not summary.model_fit:
        warnings.append("model_fit_missing")
    elif min(summary.model_fit.values()) < 0.5:
        warnings.append("poor_model_fit")
    if interval and interval["upper"] >= 2 * interval["lower"]:
        warnings.append("genome_size_range_too_wide")
    if (
        provided is not None
        and interval
        and not interval["lower"] <= provided <= interval["upper"]
    ):
        warnings.append("provided_size_outside_survey_range")
    blockers = {
        "sample_role_conflict",
        "multiple_individuals",
        "unverified_sample_merge",
        "mixed_sample",
        "parental_sample",
        "heterozygosity_uninformative",
        "homozygosity_uninformative",
        "poor_model_fit",
        "ambiguous_genomescope_peaks",
        "histogram_mass_loss",
        "histogram_exceeds_database",
        "invalid_jellyfish_stats",
        "invalid_kmer_histogram",
        "qc_kmer_count_discrepancy",
        "model_kcov_unstable",
        "model_kcov_unparsed",
        "model_r1_unstable",
        "model_length_unstable",
        "model_kmercov_unstable",
        "model_r1_unparsed",
        "model_length_unparsed",
        "model_kmercov_unparsed",
        "genome_size_range_too_wide",
        "genomescope_model_fit_unparsed",
        "repeat_length_exceeds_genome_size",
    }
    if interval and not summary.model_fit:
        blockers.add("model_fit_missing")
    assessment: SurveyAssessment = {
        "producer": "genomescope1",
        "intervals": summary.intervals,
        "model_fit": summary.model_fit,
        "warnings": warnings,
        "validation": "usable",
        "decision_reason": "survey_point",
    }
    selected = None
    if not size and not interval:
        assessment["validation"] = "unavailable"
        assessment["decision_reason"] = "unavailable"
    elif blockers.intersection(warnings):
        assessment["validation"] = "review_required"
        assessment["decision_reason"] = "withheld"
    elif size is not None:
        selected = int(size)
    elif interval:
        selected = (int(interval["lower"]) + int(interval["upper"]) + 1) // 2
        assessment["decision_reason"] = "interval_midpoint"
    if provided is not None:
        assessment["decision_reason"] = "provided_prior"
    return assessment, selected
