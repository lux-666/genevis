"""Compact GenomeScope evidence shared by the survey cursor and recommendation DTO."""

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator, with_config
from typing_extensions import NotRequired, TypedDict

if TYPE_CHECKING:
    from app.schemas.run_config import RunConfigSharedParameters
    from app.schemas.shared_parameters import SharedParameters

SurveyRole = Literal["target", "maternal", "paternal", "offspring", "mixed", "unknown"]
SurveyVerdict = Literal["supported", "questionable", "insufficient"]


NON_DIPLOID_SIZE_REQUIRED = (
    "GenomeScope 1 requires diploid input. Supply "
    "input_manifest.genome_size_estimate for non-diploid samples."
)


def survey_ploidy(shared: "SharedParameters | RunConfigSharedParameters | None") -> int:
    """Use the same diploid default during planning, intake and execution."""
    species = shared.species_facts if shared else None
    return species.ploidy if species and species.ploidy is not None else 2


class SurveySizeEvidence(BaseModel):
    """A locally curated haploid-equivalent measurement, never an execution input."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    scientific_name: str = Field(min_length=1, max_length=200)
    source: str = Field(min_length=1, max_length=300)
    method: Literal["flow_cytometry", "densitometry"]
    lower_bp: int = Field(gt=0)
    upper_bp: int = Field(gt=0)

    @model_validator(mode="after")
    def check_bounds(self) -> "SurveySizeEvidence":
        if self.lower_bp > self.upper_bp:
            raise ValueError("size evidence bounds are reversed")
        return self


@with_config(ConfigDict(extra="forbid"))
class SurveyInterval(TypedDict):
    lower: int | float
    upper: int | float
    unit: Literal["bp", "fraction"]


@with_config(ConfigDict(extra="forbid"))
class ObservedKmerPeak(TypedDict):
    multiplicity: int
    distinct_kmers: int


@with_config(ConfigDict(extra="forbid"))
class SurveyAssessment(TypedDict):
    producer: Literal["genomescope1", "genomescope2"]
    input_family: NotRequired[Literal["short_reads", "long_reads"]]
    sample_roles: NotRequired[list[SurveyRole]]
    kmer_size: NotRequired[int]
    model_ploidy: NotRequired[int]
    model_kcov: NotRequired[float]
    observed_peaks: NotRequired[list[ObservedKmerPeak]]
    lower_to_dominant_height_ratio: NotRequired[float]
    lower_peak: NotRequired[int]
    dominant_peak: NotRequired[int]
    expert_verdict: NotRequired[SurveyVerdict]
    intervals: dict[str, SurveyInterval]
    model_fit: dict[Literal["all", "full"], float]
    validation: Literal["usable", "review_required", "unavailable"]
    decision_reason: Literal[
        "provided_prior",
        "survey_point",
        "interval_midpoint",
        "expert_estimate",
        "withheld",
        "unavailable",
    ]
    warnings: list[str]


SurveyPlatform = Literal["pacbio_hifi", "ont"]


@with_config(ConfigDict(extra="forbid"))
class LongReadProfile(TypedDict):
    """Advisory k-mer evidence for one exact set of assembly reads."""

    platform: SurveyPlatform
    kmer_size: int
    validation: Literal["usable", "review_required", "unavailable"]
    warnings: list[str]
    model_fit: dict[Literal["all", "full"], float]
    intervals: NotRequired[dict[str, SurveyInterval]]
    heterozygosity: NotRequired[float]
    repeat_fraction: NotRequired[float]
    read_error_rate: NotRequired[float]
    model_kcov: NotRequired[float]
    observed_peaks: NotRequired[list[ObservedKmerPeak]]
    lower_to_dominant_height_ratio: NotRequired[float]
    lower_peak: NotRequired[int]
    dominant_peak: NotRequired[int]


@with_config(ConfigDict(extra="forbid"))
class KmerSpectrum(TypedDict):
    """Bounded observations from one Jellyfish histogram, without peak labels."""

    k: int
    main_depth: int
    main_height: int
    contiguous_half_max_depth_interval: list[int]
    min_height_between_2_and_half_depth: NotRequired[list[int]]
    nearest_2x_window_max: NotRequired[list[int]]
    height_over_main_by_depth: dict[str, float]
    singleton_distinct: NotRequired[int]
    distinct_at_depth_2_to_5: NotRequired[int]


@with_config(ConfigDict(extra="forbid"))
class BoundLongReadProfile(TypedDict):
    member_ids: list[str]
    profile: LongReadProfile
    spectrum: NotRequired[KmerSpectrum]
