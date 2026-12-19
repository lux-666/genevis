"""Compact GenomeScope evidence shared by the survey cursor and recommendation DTO."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator, with_config
from typing_extensions import NotRequired, TypedDict

SurveyRole = Literal["target", "maternal", "paternal", "offspring", "mixed", "unknown"]
SurveyVerdict = Literal["supported", "questionable", "insufficient"]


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
class SurveyAssessment(TypedDict):
    producer: Literal["genomescope2"]
    input_family: NotRequired[Literal["short_reads", "long_reads"]]
    sample_roles: NotRequired[list[SurveyRole]]
    kmer_size: NotRequired[int]
    model_ploidy: NotRequired[int]
    expert_verdict: NotRequired[SurveyVerdict]
    intervals: dict[str, SurveyInterval]
    model_fit: dict[Literal["all", "full"], float]
    validation: Literal["usable", "review_required", "unavailable"]
    decision_reason: Literal[
        "provided_prior", "survey_point", "interval_midpoint", "withheld", "unavailable"
    ]
    warnings: list[str]
