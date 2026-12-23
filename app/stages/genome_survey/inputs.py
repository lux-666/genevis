"""Check biological identity against the original assets, including after QC."""

from typing import cast, get_args

from app.schemas.state import TopLevelState
from app.schemas.survey import SurveyRole
from app.stages.genome_survey.state import GenomeSurveyCursor, SurveyReadCounts
from app.storage.asset_registry import load_asset_registry


def survey_role(value: object) -> SurveyRole:
    """Only normalized biological roles may cross the model boundary."""
    role = str(value or "").strip().lower()
    if role == "f1":
        return "offspring"
    return cast(SurveyRole, role) if role in get_args(SurveyRole) else "unknown"


def survey_members(
    state: TopLevelState, ids: list[str]
) -> tuple[list[dict[str, str | int | None]], list[str]]:
    registry = (
        {row.asset_id: row for row in load_asset_registry(state).assets}
        if state.get("asset_registry_ref")
        else {}
    )
    members: list[dict[str, str | int | None]] = []
    roles = set()
    samples = set()
    individuals = set()
    groups = set()
    warnings = []
    for asset_id in ids:
        row = registry.get(asset_id)
        meta = row.metadata if row else {}
        raw = str(meta.get("sample_role") or "unknown").strip()
        role = survey_role(raw)
        individual = meta.get("individual_id")
        if not isinstance(individual, str) or not individual.strip():
            individual = None
        sample = row.sample_id if row else None
        entry = meta.get("manifest_entry_ordinal")
        pair = meta.get("pair_index")
        if type(entry) is not int or entry < 0:
            entry = None
        if type(pair) is not int or pair < 0:
            pair = None
        members.append(
            {
                "asset_id": asset_id,
                "sample_id": sample,
                "individual_id": individual,
                "sample_role": raw,
                "manifest_entry_ordinal": entry,
                "pair_index": pair,
            }
        )
        roles.add(role)
        individuals.add(individual)
        if sample:
            samples.add(sample)
        groups.add((entry if entry is not None else asset_id, pair))
    if not ids or "unknown" in roles or None in individuals:
        warnings.append("sample_metadata_incomplete")
    if len(roles - {"unknown"}) > 1:
        warnings.append("sample_role_conflict")
    if "mixed" in roles:
        warnings.append("mixed_sample")
    if roles & {"maternal", "paternal"}:
        warnings.append("parental_sample")
    if len(individuals - {None}) > 1 or (len(samples) > 1 and None in individuals):
        warnings.append("multiple_individuals")
    elif len(groups) > 1 and None in individuals:
        warnings.append("unverified_sample_merge")
    return members, warnings


def matching_read_counts(
    state: TopLevelState,
    survey: GenomeSurveyCursor,
) -> SurveyReadCounts | None:
    family = survey.get("survey_input_family")
    if not family:
        return None
    resource = (state.get("resource_refs") or {}).get(family, {})
    metadata = resource.get("metadata")
    paths = [
        a.get("path") for a in (survey.get("resolved_assets") or {}).get(family, [])
    ]
    if (
        not isinstance(metadata, dict)
        or resource.get("source_stage") != "read_qc"
        or resource.get("paths") != paths
    ):
        return None
    bases, reads = metadata.get("base_count"), metadata.get("read_count")
    if type(bases) is int and type(reads) is int and bases > 0 and reads > 0:
        return {"bases": bases, "reads": reads, "source": "read_qc"}
    return None
