"""Freeze the confirmed method's direct and cross-method recommendation basis."""

from __future__ import annotations

from typing import Any

from app.domains.assembly.constants import HIFIASM_METHOD
from app.domains.assembly.material_query import prior_material_output
from app.domains.assembly.parameter_scope import adjustable_specs
from app.knowledge.assembly_cases import AssemblyKnowledge
from app.knowledge.assembly_retrieval import retrieve_assembly_cases
from app.knowledge.assembly_runtime import (
    current_knowledge,
    initial_material_query,
    load_knowledge,
)
from app.schemas.parameter_catalog import MethodParameterCatalog
from app.schemas.parameter_recommendation import (
    AssemblyRecommendationContext,
    CanonicalRecommendationFacts,
)


def build_parameter_basis_snapshot(
    *,
    method_id: str,
    catalog: MethodParameterCatalog,
    facts: CanonicalRecommendationFacts,
    context: AssemblyRecommendationContext,
    state: Any = None,
    knowledge: AssemblyKnowledge | None = None,
    material_query: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if method_id != catalog.method_id:
        raise ValueError("parameter basis method does not match catalog")
    library = knowledge or (
        current_knowledge(state) if state is not None else load_knowledge()
    )
    assembly = (
        ((state.get("stage_outputs") or {}).get("assembly") or {}) if state else {}
    )
    query = material_query or (
        initial_material_query(state, assembly)
        if state is not None
        else {
            "text": facts.species.scientific_name or "",
            "platforms": [],
            "observations": [],
            "target_level": context.target_level,
        }
    )
    # The frozen method query may list several available routes. Rank against
    # the confirmed inputs without rebinding the original QC observations.
    platforms: set[str] = {context.assembly_route}
    if context.material_inputs.ultralong_ont_files:
        platforms.add("ont")
    if context.material_inputs.phasing_mode == "hic":
        platforms.add("hic")
    retrieved = retrieve_assembly_cases(
        library,
        query,
        purpose="parameters",
        selected_method=method_id,
        selected_platforms=platforms,
        adjustable_names=set(adjustable_specs(catalog, context)),
    )
    selection = assembly.get("assembly_selection") or {}
    spectra = {}
    if method_id == HIFIASM_METHOD and state:
        survey = prior_material_output(state, "genome_survey") or {}
        if survey.get("status") == "completed":
            if short := survey.get("short_read_spectrum"):
                spectra["short_reads"] = short
            # Context contains only profiles matched to the exact read members.
            for profile in (context.long_read_profiles or {}).values():
                platform = profile["platform"]
                record = survey.get("long_read_profiles", {}).get(platform, {})
                if spectrum := record.get("spectrum"):
                    spectra[platform] = spectrum
    return {
        "schema_version": 3,
        "consumer_version": 5,
        **({"kmer_spectrum": spectra} if spectra else {}),
        "method_id": method_id,
        "catalog_snapshot": catalog.model_dump(mode="json"),
        "knowledge_evidence": retrieved["evidence"],
        "retrieval_trace": retrieved["trace"],
        "material_query": query,
        "method_decision": {
            "method_id": method_id,
            "rationale": selection.get("rationale", ""),
        },
        "method_guidance": library.software.get(method_id, {}).get("guidance", []),
    }
