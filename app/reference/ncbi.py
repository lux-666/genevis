"""Build bounded related-species evidence from local NCBI taxonomy exports."""

from __future__ import annotations

import csv
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
from pathlib import Path
from statistics import median, quantiles
from typing import Any

from app.integrity import sha256_file

MAX_SELECTED_RECORDS = 5
DISPLAY_COHORT_SIZE = 25
ANALYSIS_COHORT_SIZE = 150

MATCHING_TIERS = ("exact", "same_genus", "same_family", "same_order")
MATCHING_TIER_RANK = {tier: rank for rank, tier in enumerate(MATCHING_TIERS)}
STATISTICS_CONTIG_N50_FIELD = "contig_n50_bp"
BUSCO_COMPONENTS = ("complete", "duplicated", "single_copy", "fragmented", "missing")

# Percentile name -> (reference metric, target measurement).
POSITION_METRICS = {
    "n50": (STATISTICS_CONTIG_N50_FIELD, "n50_bp"),
    "assembly_size": ("total_sequence_length_bp", "assembly_size_bp"),
    "gc": ("gc_percent", "gc_percent"),
    "busco_complete": ("busco_complete_percent", "busco_complete_percent"),
    "busco_duplicated": ("busco_duplicated_percent", "busco_duplicated_percent"),
}


def _metric_definitions() -> dict[str, dict[str, str]]:
    """Paths are relative to a cohort record and to review candidate.metrics."""
    definitions = {
        STATISTICS_CONTIG_N50_FIELD: {
            "unit": "bp",
            "level": "contig",
            "candidate_field": "quast.n50",
            "condition": "confirmed_contig_assembly_only",
        },
        "scaffold_n50_bp": {"unit": "bp", "level": "scaffold"},
        "total_sequence_length_bp": {
            "unit": "bp",
            "candidate_field": "quast.total_length",
        },
        "gc_percent": {"unit": "percent", "candidate_field": "quast.gc_percent"},
        "contig_count": {"unit": "count"},
        "scaffold_count": {"unit": "count"},
        "chromosome_count": {"unit": "count", "source": "assembly_metadata"},
    }
    for field, spec in definitions.items():
        spec["record_field"] = field
    for component in BUSCO_COMPONENTS:
        definitions[f"busco_{component}_percent"] = {
            "unit": "percent",
            "record_field": f"busco.{component}",
            "candidate_field": f"busco.{component}_percent",
            "source": "NCBI Annotation BUSCO fraction x 100",
            "condition": "same_busco_lineage",
        }
    return definitions


_PLANT_TAXONOMY_MARKERS = frozenset({"viridiplantae", "embryophyta"})
_PLANT_BUSCO_LINEAGE = "embryophyta_odb10"

_ACCESSION_RE = re.compile(r"^(GC[AF])_(\d+)(?:\.\d+)?$", re.IGNORECASE)
_ALTERNATE_NAME_RE = re.compile(
    r"(?:\balternate\b|\balt(?:ernative)?\b|\.alt\b|"
    r"(?:^|[._ -])hap(?:lotype)?[._ -]?[12](?=$|[._ -])|"
    r"\b(?:maternal|paternal)(?:[._ -]+haplotype)?\b)",
    re.IGNORECASE,
)
_ALTERNATE_METADATA_RE = re.compile(
    r"\b(?:alternate|maternal|paternal|hap[._ -]?[12])\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _ReferenceTables:
    rows: list[dict[str, str]]
    lineage_by_taxid: dict[str, set[str]]
    ranked_lineage_by_taxid: dict[str, list[str]]


_NATIVE_REFERENCE_SUFFIXES = {
    "json": ".ncbi.json",
    "lineage": ".ncbi.lineage",
    "lineage2": ".ncbi.lineage2",
    "tsv": ".ncbi.tsv",
}
_FOUR_FILE_SET_INVALID = (
    "reference_four_file_set_invalid: expected exactly one same-prefix "
    "*.ncbi.json, *.ncbi.lineage, *.ncbi.lineage2, and *.ncbi.tsv"
)


def _native_reference_names(reference_dir: Path) -> dict[str, str] | None:
    names: dict[str, str] = {}
    prefixes: set[str] = set()
    for role, suffix in _NATIVE_REFERENCE_SUFFIXES.items():
        matches = sorted(reference_dir.glob(f"*{suffix}"))
        if len(matches) != 1:
            return None
        names[role] = matches[0].name
        prefixes.add(matches[0].name.removesuffix(suffix))
    return names if len(prefixes) == 1 else None


def _reference_sources(reference_dir: Path) -> dict[str, str]:
    native = _native_reference_names(reference_dir)
    if native is not None:
        return {role: str(reference_dir / name) for role, name in native.items()}
    return {
        role: str(reference_dir / f"*{suffix}")
        for role, suffix in _NATIVE_REFERENCE_SUFFIXES.items()
    }


def _load_reference_snapshot(
    reference_dir: Path,
    sources: dict[str, str],
) -> tuple[dict[str, Any], _ReferenceTables | None, str | None]:
    """Load one verified snapshot with shared, stable failure classification."""

    provenance, source_bytes, provenance_error = _reference_provenance(
        reference_dir, sources
    )
    if provenance_error:
        return provenance, None, provenance_error
    assert source_bytes is not None
    try:
        tsv_name = Path(str(provenance["tsv"])).name
        lineage_name = Path(str(provenance["lineage"])).name
        lineage2_name = Path(str(provenance.get("lineage2") or "")).name
        tables = _ReferenceTables(
            rows=_load_tsv(source_bytes[tsv_name]),
            lineage_by_taxid=_load_lineage(source_bytes[lineage_name]),
            ranked_lineage_by_taxid=(
                _load_lineage_terms(source_bytes[lineage2_name])
                if lineage2_name in source_bytes
                else {}
            ),
        )
    except OSError as exc:
        return provenance, None, f"reference_source_unavailable:{exc.filename or exc}"
    except (csv.Error, UnicodeDecodeError, ValueError) as exc:
        return provenance, None, f"reference_source_unreadable:{type(exc).__name__}"
    return provenance, tables, None


def _tables_for_pack(
    species_name: str | None,
    reference_dir: Path,
    sources: dict[str, str],
    base: dict[str, Any],
) -> _ReferenceTables | None:
    if not species_name or not species_name.strip():
        base["notes"].append("target_species_not_provided")
        return None
    provenance, tables, error = _load_reference_snapshot(reference_dir, sources)
    base["source"] = provenance
    if error:
        base["notes"].append(error)
    return tables


def _set_pack_target(
    species_name: str | None, base: dict[str, Any], tables: _ReferenceTables
) -> dict[str, Any]:
    target = _resolve_target(species_name or "", tables.ranked_lineage_by_taxid)
    base["target"] = target
    if not target["canonical_scientific_name"]:
        base["notes"].append("target_species_unresolved")
    return target


def validate_reference_snapshot(reference_dir: Path | str) -> dict[str, Any]:
    """Verify one same-prefix NCBI four-file snapshot."""

    root = Path(reference_dir)
    sources = _reference_sources(root)
    provenance, _tables, error = _load_reference_snapshot(root, sources)
    if error is not None:
        raise ValueError(error)
    return provenance


def reference_snapshot_sha256(reference_dir: Path | str) -> str:
    """Hash the verified source-file identity for dependency freezing."""

    return _snapshot_identity(validate_reference_snapshot(reference_dir))


def _snapshot_identity(provenance: dict[str, Any]) -> str:
    files = provenance.get("files")
    if not isinstance(files, dict):
        raise ValueError("reference source identity is unavailable")
    identity = [
        (name, entry.get("sha256"), entry.get("size_bytes"))
        for name, entry in sorted(files.items())
        if isinstance(entry, dict)
    ]
    return sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def reference_files(reference_dir: Path | str) -> tuple[str, ...]:
    """Return the four source files copied for one supported snapshot."""

    root = Path(reference_dir)
    native = _native_reference_names(root)
    if native is not None:
        return tuple(native.values())
    raise ValueError(_FOUR_FILE_SET_INVALID)


def discover_reference_snapshots(reference_root: Path | str) -> dict[str, Path]:
    """Return immediate, non-hidden snapshot directories under one NCBI root."""

    root = Path(reference_root)
    native = _native_reference_names(root)
    if native is not None:
        return {native["tsv"].removesuffix(".ncbi.tsv").lower(): root}
    if not root.is_dir():
        raise ValueError(f"NCBI reference root is not a directory: {root}")
    if any(root.glob("*.ncbi.*")):
        raise ValueError(_FOUR_FILE_SET_INVALID)
    snapshots = {
        path.name: path
        for path in sorted(root.iterdir())
        if path.is_dir() and not path.name.startswith(".")
    }
    if not snapshots:
        raise ValueError(f"NCBI reference root contains no snapshots: {root}")
    return snapshots


def build_related_species_evidence_pack(
    species_name: str | None,
    *,
    reference_dir: Path | str,
) -> dict[str, Any]:
    """Resolve a target and return non-blocking, locally sourced evidence.

    All failure paths return a valid, explainable pack; callers should never
    need to suppress an exception simply because optional reference data are
    absent or incomplete.
    """
    reference_dir = Path(reference_dir)
    sources = _reference_sources(reference_dir)
    base = _empty_pack(species_name, sources)
    tables = _tables_for_pack(species_name, reference_dir, sources, base)
    if tables is None:
        return base
    return _match_species(species_name, base, tables)


def _match_species(
    species_name: str | None, base: dict[str, Any], tables: _ReferenceTables
) -> dict[str, Any]:
    target = _set_pack_target(species_name, base, tables)
    canonical = target["canonical_scientific_name"]
    if not canonical:
        return base
    rows, lineage_by_taxid = tables.rows, tables.lineage_by_taxid

    exact = _select_evidence(
        [
            row
            for row in rows
            if _normalise(row.get("Organism Name")) == _normalise(canonical)
        ]
    )
    if exact["selected_records"]:
        return _complete_pack(base, "exact", exact)

    genus = target["taxonomic_hints"].get("genus") or canonical.split()[0]
    same_genus = _select_evidence(
        [row for row in rows if _organism_genus(row) == _normalise(genus)]
    )
    if same_genus["selected_records"]:
        return _complete_pack(base, "same_genus", same_genus)

    family = target["taxonomic_hints"].get("family")
    if family:
        same_family = _select_evidence(
            _rows_with_lineage_term(rows, lineage_by_taxid, family)
        )
        if same_family["selected_records"]:
            return _complete_pack(base, "same_family", same_family)
    else:
        base["notes"].append("same_family_unavailable_without_taxonomic_hint")

    order = target["taxonomic_hints"].get("order")
    if order:
        same_order = _select_evidence(
            _rows_with_lineage_term(rows, lineage_by_taxid, order)
        )
        if same_order["selected_records"]:
            return _complete_pack(base, "same_order", same_order)
    else:
        base["notes"].append("same_order_unavailable_without_taxonomic_hint")

    base["notes"].append("no_useful_related_species_assemblies_found")
    return base


def build_related_species_statistics_pack(
    species_name: str | None,
    *,
    reference_dir: Path | str,
    target_metrics: dict[str, float] | None = None,
    target_busco_lineage: str | None = None,
) -> dict[str, Any]:
    """Collect cross-tier related-species evidence for comparative statistics.

    Unlike ``build_related_species_evidence_pack``, this collects candidates
    across all four tiers (exact/same_genus/same_family/same_order) instead of
    stopping at the first tier with a hit, so callers can build cohort-level
    statistics and plots. Never raises; failure paths return a valid
    "unavailable" pack.
    """
    reference_dir = Path(reference_dir)
    sources = _reference_sources(reference_dir)
    base = _empty_statistics_pack(
        species_name, sources, target_metrics, target_busco_lineage
    )
    tables = _tables_for_pack(species_name, reference_dir, sources, base)
    if tables is None:
        return base
    target = _set_pack_target(species_name, base, tables)
    canonical = target["canonical_scientific_name"]
    if not canonical:
        return base
    rows, lineage_by_taxid = tables.rows, tables.lineage_by_taxid

    seen_taxids: set[str] = set()
    tier_rows: dict[str, list[dict[str, str]]] = {}

    exact_candidates = [
        row
        for row in rows
        if _normalise(row.get("Organism Name")) == _normalise(canonical)
    ]
    tier_rows["exact"] = _unseen_rows(exact_candidates, seen_taxids)
    _remember_taxids(tier_rows["exact"], seen_taxids)

    genus = target["taxonomic_hints"].get("genus") or canonical.split()[0]
    genus_candidates = [
        row for row in rows if _organism_genus(row) == _normalise(genus)
    ]
    tier_rows["same_genus"] = _unseen_rows(genus_candidates, seen_taxids)
    _remember_taxids(tier_rows["same_genus"], seen_taxids)

    family = target["taxonomic_hints"].get("family")
    if family:
        family_candidates = _rows_with_lineage_term(rows, lineage_by_taxid, family)
        tier_rows["same_family"] = _unseen_rows(family_candidates, seen_taxids)
        _remember_taxids(tier_rows["same_family"], seen_taxids)
    else:
        tier_rows["same_family"] = []
        base["notes"].append("same_family_unavailable_without_taxonomic_hint")

    order = target["taxonomic_hints"].get("order")
    if order:
        order_candidates = _rows_with_lineage_term(rows, lineage_by_taxid, order)
        tier_rows["same_order"] = _unseen_rows(order_candidates, seen_taxids)
        _remember_taxids(tier_rows["same_order"], seen_taxids)
    else:
        tier_rows["same_order"] = []
        base["notes"].append("same_order_unavailable_without_taxonomic_hint")

    tier_counts = {tier: len(tier_rows[tier]) for tier in MATCHING_TIERS}

    condensed: list[dict[str, Any]] = []
    for tier in MATCHING_TIERS:
        for row in tier_rows[tier]:
            record = _condense_record(row)
            record["assembly_level"] = (
                _value(row, "Assembly Level", "Assembly Info Assembly Level") or None
            )
            record["tier"] = tier
            condensed.append(record)

    primary = _deduplicate_by_key(
        [r for r in condensed if not r["is_alternate_haplotype"]], _statistics_sort_key
    )
    alternates = _deduplicate_by_key(
        [r for r in condensed if r["is_alternate_haplotype"]], _statistics_sort_key
    )

    analysis_records = primary[:ANALYSIS_COHORT_SIZE]
    # Native NCBI Annotation BUSCO columns are fractions. Convert only the
    # published statistical records, leaving the raw evidence pack unchanged.
    invalid_fraction = False
    for record in analysis_records + alternates[:ANALYSIS_COHORT_SIZE]:
        busco = record.get("busco")
        if not busco:
            continue
        for component in BUSCO_COMPONENTS:
            fraction = busco.get(component)
            if fraction is None:
                continue
            if not 0 <= fraction <= 1:
                invalid_fraction = True
                busco[component] = None
            else:
                busco[component] = round(fraction * 100, 10)

    notes = list(base["notes"])
    if invalid_fraction:
        notes.append("invalid_ncbi_busco_fraction_excluded")
    if not primary:
        notes.append("no_related_species_assemblies_found_across_any_tier")
    notes.extend(
        [
            "related_species_statistics_is_comparative_only",
            "not_an_automatic_threshold",
            "not_an_assembly_prior",
            "chromosome_count_is_ncbi_assembly_metadata_not_true_karyotype",
            "busco_annotation_and_run_measurements_are_descriptive_only",
        ]
    )

    return {
        **base,
        "status": "available",
        "tier_counts": tier_counts,
        "display_cohort": {
            "size_limit": DISPLAY_COHORT_SIZE,
            "records": primary[:DISPLAY_COHORT_SIZE],
            "excluded_alternate_haplotype_records": alternates[:DISPLAY_COHORT_SIZE],
        },
        "analysis_cohort": {
            "size_limit": ANALYSIS_COHORT_SIZE,
            "records": analysis_records,
            "excluded_alternate_haplotype_records": alternates[:ANALYSIS_COHORT_SIZE],
        },
        **_statistics(analysis_records, target_metrics, target_busco_lineage),
        "notes": notes,
    }


def species_name_from_metadata(metadata: dict[str, Any]) -> str | None:
    """Return the sole manifest-owned target-species value."""
    value = metadata.get("target_species")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


@dataclass(frozen=True)
class SpeciesReferenceEvidence:
    pack: dict[str, Any]
    taxonomy_terms: tuple[str, ...]


def read_species_reference(
    reference_dir: Path,
    species_name: str | None,
    *,
    expected_sha256: str | None = None,
) -> SpeciesReferenceEvidence:
    """Check the snapshot identity and match species using the same parsed bytes."""
    sources = _reference_sources(reference_dir)
    provenance, tables, error = _load_reference_snapshot(reference_dir, sources)
    if error is not None:
        raise ValueError(error)
    assert tables is not None
    if (
        expected_sha256 is not None
        and _snapshot_identity(provenance) != expected_sha256
    ):
        raise ValueError("NCBI reference snapshot changed after dependency freeze")
    pack = _empty_pack(species_name, provenance)
    if not species_name or not species_name.strip():
        pack["notes"].append("target_species_not_provided")
        return SpeciesReferenceEvidence(pack, ())
    pack = _match_species(species_name, pack, tables)
    terms = (
        _target_taxonomy_terms(species_name, tables)
        if pack["status"] == "available"
        else ()
    )
    return SpeciesReferenceEvidence(pack, terms)


def resolve_busco_lineage_for_species(
    species_name: str,
    *,
    reference_dir: Path | str,
    configured_lineages: set[str],
) -> str:
    """Resolve one configured BUSCO lineage from verified related-species data."""
    evidence = read_species_reference(Path(reference_dir), species_name)
    return busco_lineage_from_evidence(evidence, configured_lineages)


def busco_lineage_from_evidence(
    evidence: SpeciesReferenceEvidence, configured_lineages: set[str]
) -> str:
    pack = evidence.pack
    species_name = pack["target"]["input_name"]
    if pack["status"] != "available":
        notes = ", ".join(pack.get("notes") or ["no related-species evidence"])
        raise ValueError(
            f"cannot resolve BUSCO lineage for species {species_name!r}: {notes}"
        )
    taxonomy = {_normalise(term) for term in evidence.taxonomy_terms}
    if _PLANT_TAXONOMY_MARKERS & taxonomy:
        if _PLANT_BUSCO_LINEAGE not in configured_lineages:
            raise ValueError(
                f"plant taxonomy for species {species_name!r} requires installed "
                f"BUSCO lineage {_PLANT_BUSCO_LINEAGE!r}; configured lineages="
                f"{sorted(configured_lineages)}"
            )
        return _PLANT_BUSCO_LINEAGE
    observed = {
        str(record["busco"]["lineage"])
        for record in pack["selected_records"]
        if record.get("busco") and record["busco"].get("lineage")
    }
    exact = observed & configured_lineages
    if len(exact) == 1:
        return next(iter(exact))
    observed_families = {_busco_lineage_family(name) for name in observed}
    compatible = {
        name
        for name in configured_lineages
        if _busco_lineage_family(name) in observed_families
    }
    if len(compatible) == 1:
        return next(iter(compatible))
    # Unannotated assemblies need not have BUSCO metrics; their verified
    # taxonomy can still identify one installed evaluation dataset.
    taxonomy_matches = {
        name for name in configured_lineages if _busco_lineage_family(name) in taxonomy
    }
    if not observed and len(taxonomy_matches) == 1:
        return next(iter(taxonomy_matches))
    raise ValueError(
        f"cannot resolve one configured BUSCO lineage for species {species_name!r}; "
        f"reference lineages={sorted(observed)}, "
        f"configured matches={sorted(compatible)}, "
        f"taxonomy matches={sorted(taxonomy_matches)}"
    )


def _busco_lineage_family(name: str) -> str:
    return _normalise(name).partition("_odb")[0]


def _target_taxonomy_terms(
    species_name: str, tables: _ReferenceTables
) -> tuple[str, ...]:
    """Return common full-lineage taxonomy for exact or same-genus rows."""
    target = _normalise(species_name)
    taxids = [
        _value(row, "Organism Taxonomic ID")
        for row in tables.rows
        if _normalise(row.get("Organism Name")) == target
    ]
    if not taxids:
        genus = _normalise(species_name.split()[0])
        taxids = [
            _value(row, "Organism Taxonomic ID")
            for row in tables.rows
            if _organism_genus(row) == genus
        ]
    matches = [
        tables.lineage_by_taxid[taxid]
        for taxid in taxids
        if tables.lineage_by_taxid.get(taxid)
    ]
    return tuple(set.intersection(*matches)) if matches else ()


def _empty_pack(species_name: str | None, sources: dict[str, str]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "status": "unavailable",
        "target": {
            "input_name": species_name,
            "canonical_scientific_name": None,
            "resolution": "unresolved",
            "taxonomic_hints": {},
        },
        "matching_mode": "unavailable",
        "selected_records": [],
        "excluded_alternate_haplotype_records": [],
        "computed_summary": _computed_summary([]),
        "source": sources,
        "notes": [],
    }


def _complete_pack(
    base: dict[str, Any], matching_mode: str, selection: dict[str, Any]
) -> dict[str, Any]:
    return {
        **base,
        "status": "available",
        "matching_mode": matching_mode,
        "selected_records": selection["selected_records"],
        "excluded_alternate_haplotype_records": selection[
            "excluded_alternate_haplotype_records"
        ],
        "computed_summary": _computed_summary(selection["selected_records"]),
        "notes": [
            *base["notes"],
            "related_species_evidence_is_comparative_only",
            "alternate_haplotype_assemblies_are_not_primary_evidence",
        ],
    }


def _reference_provenance(
    reference_dir: Path,
    sources: dict[str, str],
) -> tuple[dict[str, Any], dict[str, bytes] | None, str | None]:
    """Read and verify the exact snapshot bytes later consumed by parsers."""
    provenance: dict[str, Any] = {
        **sources,
        "verification": "unverified",
    }
    native = _native_reference_names(reference_dir)
    if native is None:
        return provenance, None, _FOUR_FILE_SET_INVALID
    sources = {role: str(reference_dir / name) for role, name in native.items()}
    provenance.update(
        {
            **sources,
            "dataset_id": native["tsv"].removesuffix(".ncbi.tsv").lower(),
            "source_provider": "NCBI export",
            "files": {},
        }
    )
    source_bytes: dict[str, bytes] = {}
    for role, name in native.items():
        path = reference_dir / name
        try:
            size = path.stat().st_size
            if role == "json":
                digest = sha256_file(path)
            else:
                contents = path.read_bytes()
                source_bytes[name] = contents
                digest = sha256(contents).hexdigest()
        except OSError:
            return provenance, None, f"reference_source_unavailable:{name}"
        if not size:
            return provenance, None, f"reference_source_empty:{name}"
        provenance["files"][name] = {
            "path": str(path),
            "sha256": digest,
            "size_bytes": size,
        }
    provenance["verification"] = "verified"
    return provenance, source_bytes, None


def _load_tsv(contents: bytes) -> list[dict[str, str]]:
    with StringIO(contents.decode("utf-8"), newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle, delimiter="\t")]


def _load_lineage(contents: bytes) -> dict[str, set[str]]:
    return {
        taxid: {_normalise(term) for term in terms}
        for taxid, terms in _load_lineage_terms(contents).items()
    }


def _load_lineage_terms(contents: bytes) -> dict[str, list[str]]:
    lines = contents.decode("utf-8").splitlines()
    if not lines or lines[0].split("\t", 1)[0].strip() != "Organism Taxonomic ID":
        raise ValueError("NCBI lineage table has an invalid taxid header")
    result: dict[str, list[str]] = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        fields = line.split(maxsplit=1)
        if not fields[0].isdigit():
            raise ValueError("NCBI lineage row has an invalid taxid")
        result[fields[0]] = [
            term.strip()
            for term in (fields[1] if len(fields) == 2 else "").split(";")
            if term.strip()
        ]
    return result


def _resolve_target(
    species_name: str,
    ranked_lineage_by_taxid: dict[str, list[str]],
) -> dict[str, Any]:
    tokens = species_name.split()
    hints = {"genus": tokens[0]} if len(tokens) >= 2 else {}
    if hints:
        genus = _normalise(tokens[0])
        species = _normalise(species_name)
        ranked = list(ranked_lineage_by_taxid.values())
        terms = next(
            (
                values
                for values in ranked
                if values and _normalise(values[-1]) == species
            ),
            None,
        ) or next(
            (values for values in ranked if genus in map(_normalise, values)), None
        )
        if terms:
            normalised = [_normalise(term) for term in terms]
            genus_index = max(
                (index for index, value in enumerate(normalised) if value == genus),
                default=-1,
            )
            if genus_index >= 1:
                hints["family"] = terms[genus_index - 1]
            if genus_index >= 2:
                hints["order"] = terms[genus_index - 2]
    return {
        "input_name": species_name,
        "canonical_scientific_name": species_name if len(tokens) >= 2 else None,
        "resolution": "scientific_name_input" if len(tokens) >= 2 else "unresolved",
        "taxonomic_hints": hints,
    }


def _select_evidence(rows: list[dict[str, str]]) -> dict[str, list[dict[str, Any]]]:
    condensed = [_condense_record(row) for row in rows]
    primary = _deduplicate(
        [record for record in condensed if not record["is_alternate_haplotype"]]
    )
    alternates = _deduplicate(
        [record for record in condensed if record["is_alternate_haplotype"]]
    )
    return {
        "selected_records": primary[:MAX_SELECTED_RECORDS],
        "excluded_alternate_haplotype_records": alternates[:MAX_SELECTED_RECORDS],
    }


def _deduplicate(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: dict[str, dict[str, Any]] = {}
    for record in sorted(records, key=_record_sort_key):
        selected.setdefault(_accession_numeric_core(record["accession"]), record)
    return sorted(selected.values(), key=_record_sort_key)


def _record_sort_key(record: dict[str, Any]) -> tuple[Any, ...]:
    return (
        record["is_alternate_haplotype"],
        not record["accession"].upper().startswith("GCF_"),
        -(record["scaffold_n50_bp"] or -1),
        -(record["contig_n50_bp"] or -1),
        record["scaffold_count"]
        if record["scaffold_count"] is not None
        else float("inf"),
        record["contig_count"] if record["contig_count"] is not None else float("inf"),
        record["accession"],
    )


def _condense_record(row: dict[str, str]) -> dict[str, Any]:
    accession = _value(row, "Current Accession", "Assembly Accession") or "unknown"
    assembly_name = _value(row, "Assembly Name")
    alternate_reason = _alternate_haplotype_reason(row, assembly_name)
    return {
        "accession": accession,
        "assembly_name": assembly_name or None,
        "organism_name": _value(row, "Organism Name") or None,
        "taxid": _value(row, "Organism Taxonomic ID") or None,
        "assembly_method": _value(row, "Assembly Assembly Method") or None,
        "total_sequence_length_bp": _integer(
            _value(row, "Assembly Stats Total Sequence Length")
        ),
        "chromosome_count": _integer(
            _value(row, "Assembly Stats Total Number of Chromosomes")
        ),
        "contig_count": _integer(_value(row, "Assembly Stats Number of Contigs")),
        "scaffold_count": _integer(_value(row, "Assembly Stats Number of Scaffolds")),
        "contig_n50_bp": _integer(_value(row, "Assembly Stats Contig N50")),
        "scaffold_n50_bp": _integer(_value(row, "Assembly Stats Scaffold N50")),
        "gc_percent": _number(_value(row, "Assembly Stats GC Percent")),
        "busco": _busco(row),
        "is_alternate_haplotype": alternate_reason is not None,
        "alternate_haplotype_reason": alternate_reason,
    }


def _busco(row: dict[str, str]) -> dict[str, Any] | None:
    values = {
        "lineage": _value(row, "Annotation BUSCO Lineage") or None,
        "complete": _number(_value(row, "Annotation BUSCO Complete")),
        "single_copy": _number(_value(row, "Annotation BUSCO Single Copy")),
        "duplicated": _number(_value(row, "Annotation BUSCO Duplicated")),
        "fragmented": _number(_value(row, "Annotation BUSCO Fragmented")),
        "missing": _number(_value(row, "Annotation BUSCO Missing")),
        "total_count": _integer(_value(row, "Annotation BUSCO Total Count")),
        "version": _value(row, "Annotation BUSCO Version") or None,
    }
    return values if any(value is not None for value in values.values()) else None


def _alternate_haplotype_reason(row: dict[str, str], assembly_name: str) -> str | None:
    "Return exclusion reason if this record represents an alternate haplotype assembly."

    # Check assembly name first (more reliable for alternates)
    if _ALTERNATE_NAME_RE.search(assembly_name or ""):
        return "assembly_name"

    # Check Assembly Type and Diploid Role fields with refined pattern
    metadata = _value(
        row,
        "Assembly Type",
        "Assembly Info Assembly Type",
        "Assembly Info Diploid Role",
        "Diploid Role",
    )
    if _ALTERNATE_METADATA_RE.search(metadata):
        return "assembly_metadata"

    return None


def _computed_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {"selected_record_count": len(records)}
    for field in (
        "total_sequence_length_bp",
        "chromosome_count",
        "contig_count",
        "scaffold_count",
        "contig_n50_bp",
        "scaffold_n50_bp",
        "gc_percent",
    ):
        values = [record[field] for record in records if record.get(field) is not None]
        if values:
            summary[field] = {
                "min": min(values),
                "median": median(values),
                "max": max(values),
            }
    chromosome_values = [
        record["chromosome_count"]
        for record in records
        if record.get("chromosome_count") is not None
    ]
    if chromosome_values:
        counts = Counter(chromosome_values)
        summary["chromosome_count"]["mode"] = min(
            value for value, count in counts.items() if count == max(counts.values())
        )
    busco_lineages = sorted(
        {
            record["busco"]["lineage"]
            for record in records
            if record.get("busco") and record["busco"].get("lineage")
        }
    )
    if busco_lineages:
        summary["busco_lineages"] = busco_lineages
    return summary


def _empty_statistics_pack(
    species_name: str | None,
    sources: dict[str, str],
    target_metrics: dict[str, float] | None,
    target_busco_lineage: str | None,
) -> dict[str, Any]:
    empty_cohort = {
        "size_limit": DISPLAY_COHORT_SIZE,
        "records": [],
        "excluded_alternate_haplotype_records": [],
    }
    analysis_cohort = {
        "size_limit": ANALYSIS_COHORT_SIZE,
        "records": [],
        "excluded_alternate_haplotype_records": [],
    }
    return {
        "schema_version": 2,
        "observation_unit": "reference_assembly",
        "field_roots": {
            "record_field": "analysis_cohort.records[]",
            "candidate_field": "assembly_review.review_packet:candidates[].metrics",
        },
        "status": "unavailable",
        "target": {
            "input_name": species_name,
            "canonical_scientific_name": None,
            "resolution": "unresolved",
            "taxonomic_hints": {},
        },
        "source": sources,
        "tier_counts": {tier: 0 for tier in MATCHING_TIERS},
        "display_cohort": empty_cohort,
        "analysis_cohort": analysis_cohort,
        **_statistics([], target_metrics, target_busco_lineage),
        "notes": [],
    }


def _unseen_rows(
    rows: list[dict[str, str]], seen_taxids: set[str]
) -> list[dict[str, str]]:
    return [
        row
        for row in rows
        if str(row.get("Organism Taxonomic ID") or "").strip() not in seen_taxids
    ]


def _remember_taxids(rows: list[dict[str, str]], seen_taxids: set[str]) -> None:
    for row in rows:
        taxid = str(row.get("Organism Taxonomic ID") or "").strip()
        if taxid:
            seen_taxids.add(taxid)


def _deduplicate_by_key(
    records: list[dict[str, Any]],
    sort_key: Any,
) -> list[dict[str, Any]]:
    selected: dict[str, dict[str, Any]] = {}
    for record in sorted(records, key=sort_key):
        selected.setdefault(_accession_numeric_core(record["accession"]), record)
    return sorted(selected.values(), key=sort_key)


def _assembly_level_rank(value: str | None) -> int:
    text = (value or "").casefold()
    if "complete genome" in text or "chromosome" in text:
        return 0
    if "scaffold" in text:
        return 1
    if "contig" in text:
        return 2
    return 3


def _metrics_completeness_score(record: dict[str, Any]) -> int:
    score = 0
    if (
        record.get("scaffold_n50_bp") is not None
        or record.get("contig_n50_bp") is not None
    ):
        score += 1
    if record.get("gc_percent") is not None:
        score += 1
    if record.get("busco") is not None:
        score += 1
    if record.get("chromosome_count") is not None:
        score += 1
    return score


def _statistics_sort_key(record: dict[str, Any]) -> tuple[Any, ...]:
    n50 = (
        record["scaffold_n50_bp"]
        if record["scaffold_n50_bp"] is not None
        else record["contig_n50_bp"]
    )
    return (
        MATCHING_TIER_RANK[record["tier"]],
        0 if record["accession"].upper().startswith("GCF_") else 1,
        _assembly_level_rank(record.get("assembly_level")),
        -_metrics_completeness_score(record),
        -(n50 if n50 is not None else -1),
        record["accession"],
    )


def _quartile_summary(values: list[float | int]) -> dict[str, float] | None:
    if not values:
        return None
    if len(values) == 1:
        value = values[0]
        return {"min": value, "q1": value, "median": value, "q3": value, "max": value}
    all_ints = all(isinstance(value, int) for value in values)
    ordered = sorted(values)
    q1, median_value, q3 = quantiles(ordered, n=4, method="inclusive")
    result = {
        "min": min(values),
        "q1": q1,
        "median": median_value,
        "q3": q3,
        "max": max(values),
    }
    if all_ints:
        return {
            key: value if key in ("min", "max") else round(value, 2)
            for key, value in result.items()
        }
    return {key: round(float(value), 2) for key, value in result.items()}


def busco_matches_lineage(record: dict[str, Any], lineage: str | None) -> bool:
    """Require the complete versioned lineage name, never just the family."""
    return bool(lineage) and (record.get("busco") or {}).get("lineage") == lineage


def _statistics(
    analysis_records: list[dict[str, Any]],
    target_metrics: dict[str, float] | None,
    target_busco_lineage: str | None,
) -> dict[str, Any]:
    """Use the same non-missing, comparable observations for summaries and ranks."""
    observed = sorted(
        {
            r["busco"]["lineage"]
            for r in analysis_records
            if (r.get("busco") or {}).get("lineage")
        }
    )
    lineage = target_busco_lineage or (observed[0] if len(observed) == 1 else None)
    columns: dict[str, list[float]] = {}
    counts: dict[str, dict[str, int]] = {}
    metrics = {}
    definitions = _metric_definitions()
    for metric, definition in definitions.items():
        path = definition["record_field"]
        is_busco = path.startswith("busco.")
        values: list[float] = []
        missing = excluded = 0
        for record in analysis_records:
            value = (
                (record.get("busco") or {}).get(path.removeprefix("busco."))
                if is_busco
                else record.get(path)
            )
            if value is None:
                missing += 1
            elif is_busco and not busco_matches_lineage(record, lineage):
                excluded += 1
            else:
                values.append(value)
        columns[metric] = values
        counts[metric] = {
            "valid": len(values),
            "missing": missing,
            "excluded": excluded,
        }
        if summary := _quartile_summary(values):
            metrics[metric] = summary

    chromosome_counts = Counter(columns["chromosome_count"])
    chromosome_count_mode = min(
        chromosome_counts,
        key=lambda value: (-chromosome_counts[value], value),
        default=None,
    )
    computed = {
        "cohort": "analysis_cohort",
        "record_count": len(analysis_records),
        "metrics": metrics,
        "metric_counts": counts,
        "chromosome_count_mode": chromosome_count_mode,
        "busco_lineages": observed,
        "busco_lineage": lineage,
        "cohort_composition": _cohort_composition(analysis_records),
    }
    return {
        "metric_definitions": definitions,
        "computed_summary": computed,
        "target_position": _statistics_target_position(
            columns, target_metrics, target_busco_lineage
        ),
    }


def _cohort_composition(analysis_records: list[dict[str, Any]]) -> dict[str, Any]:
    by_tier = {tier: 0 for tier in MATCHING_TIERS}
    by_accession_type = {"GCF": 0, "GCA": 0}
    by_assembly_level = {"chromosome": 0, "scaffold": 0, "contig": 0, "unknown": 0}
    level_bucket_by_rank = {0: "chromosome", 1: "scaffold", 2: "contig", 3: "unknown"}
    for record in analysis_records:
        by_tier[record["tier"]] += 1
        if record["accession"].upper().startswith("GCF_"):
            by_accession_type["GCF"] += 1
        elif record["accession"].upper().startswith("GCA_"):
            by_accession_type["GCA"] += 1
        by_assembly_level[
            level_bucket_by_rank[_assembly_level_rank(record.get("assembly_level"))]
        ] += 1

    return {
        "by_tier": by_tier,
        "by_accession_type": by_accession_type,
        "by_assembly_level": by_assembly_level,
    }


def _percentile_rank(values: list[float], target: float) -> float | None:
    if not values:
        return None
    less = sum(1 for value in values if value < target)
    equal = sum(1 for value in values if value == target)
    return round((less + 0.5 * equal) / len(values) * 100, 1)


def _statistics_target_position(
    columns: dict[str, list[float]],
    target_metrics: dict[str, float] | None,
    target_busco_lineage: str | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "available": False,
        "basis": {name: field for name, (field, _) in POSITION_METRICS.items()},
        "percentile_method": "100 * (below + 0.5 * equal) / valid, 1 decimal",
        "busco_lineage": target_busco_lineage,
        "notes": ["target_metrics_not_provided"] if target_metrics is None else [],
    }
    for name, (field, target_key) in POSITION_METRICS.items():
        key = f"{name}_percentile"
        result[key] = None
        if target_metrics is None:
            continue
        target = target_metrics.get(target_key)
        values = columns[field]
        if target is None and name == "n50":
            reason = "no_comparable_target_n50_bp"
        elif target is None:
            reason = f"no_target_{target_key}"
        elif name.startswith("busco_") and not target_busco_lineage:
            reason = "target_busco_lineage_unknown"
        elif not values:
            reason = f"no_cohort_{field}_data"
            if name.startswith("busco_"):
                reason += "_with_matching_lineage"
        else:
            result[key] = _percentile_rank(values, target)
            result["available"] = True
            continue
        result["notes"].append(f"{key}_unavailable:{reason}")
    return result


def _rows_with_lineage_term(
    rows: list[dict[str, str]], lineage_by_taxid: dict[str, set[str]], term: str
) -> list[dict[str, str]]:
    wanted = _normalise(term)
    return [
        row
        for row in rows
        if wanted
        in lineage_by_taxid.get(
            str(row.get("Organism Taxonomic ID") or "").strip(), set()
        )
    ]


def _organism_genus(row: dict[str, str]) -> str:
    organism = _value(row, "Organism Name")
    return _normalise(organism.split()[0]) if organism else ""


def _accession_numeric_core(accession: str) -> str:
    match = _ACCESSION_RE.match(accession)
    return match.group(2) if match else accession.upper()


def _value(row: dict[str, str], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _integer(value: str) -> int | None:
    try:
        return int(float(value)) if value else None
    except (OverflowError, ValueError):
        return None


def _number(value: str) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except ValueError:
        return None


def _normalise(value: str | None) -> str:
    return " ".join((value or "").strip().casefold().split())
