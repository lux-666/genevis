"""Assembly settings available to the advisor for the confirmed input roles."""

from app.domains.assembly.constants import HIFIASM_METHOD, HIFIASM_ONT_METHOD
from app.schemas.parameter_catalog import MethodParameterCatalog, ParameterSpec
from app.schemas.parameter_recommendation import AssemblyRecommendationContext


def adjustable_specs(
    catalog: MethodParameterCatalog, context: AssemblyRecommendationContext
) -> dict[str, ParameterSpec]:
    return {
        name: spec
        for name, spec in catalog.parameters.items()
        if spec.layers.l2 is not None
        and _applicable(name, catalog.method_id, context)
        and not any(
            v.behavior in {"implementation_uncertain", "unsupported"}
            for v in spec.version_evidence.values()
        )
    }


def _applicable(
    name: str, method_id: str, context: AssemblyRecommendationContext
) -> bool:
    """Narrow only the model view. Execution retains the full frozen catalog."""
    if method_id not in {HIFIASM_METHOD, HIFIASM_ONT_METHOD}:
        return True
    inputs = context.material_inputs
    # Cached-overlap read extraction can exit before assembly. It is not tuning.
    if name in {
        "exact_list",
        "exact_iterations",
        "low_quality_bed_threshold",
        "skip_triobin",
    }:
        return False
    if name.startswith("telomere_"):
        return context.target_level != "draft"
    if name in {"dual_scaffold", "scaffold_gap"}:
        return inputs.phasing_mode == "hic" or inputs.ultralong_ont_files > 0
    if name.startswith("trio_") or name == "kpt_rate":
        return inputs.phasing_mode == "trio"
    if name.startswith("hic_") or name == "unskew":
        return inputs.phasing_mode == "hic"
    if name.startswith("ul_") or name in {
        "integer_correct",
        "path_min_drop_ratio",
        "path_max_drop_ratio",
    }:
        return inputs.ultralong_ont_files > 0
    if name in {"read_length_cutoff", "score_cutoff"}:
        return method_id == HIFIASM_ONT_METHOD
    return True
