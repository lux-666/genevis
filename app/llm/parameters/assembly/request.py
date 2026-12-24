"""One Assembly model contract: target parameters with cross-method evidence."""

from __future__ import annotations

import json
from collections.abc import Mapping
from copy import deepcopy
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domains.assembly.constants import HIFIASM_METHOD, HIFIASM_ONT_METHOD
from app.domains.assembly.material_query import visible_query
from app.domains.assembly.selection import method_read_type
from app.domains.parameter_recommendation.resolution import resolve_l1_fact
from app.knowledge.assembly_cases import canonical_tool
from app.knowledge.assembly_retrieval import project_assembly_evidence
from app.schemas.artifacts import ParameterAttemptTask
from app.schemas.parameter_catalog import (
    CliOptionApplication,
    CliSwitchApplication,
    ConfigKeyApplication,
    FixedExecutorSource,
    MaterializedDefaultExecutorSource,
    MethodParameterCatalog,
    ParameterSpec,
)
from app.schemas.parameter_recommendation import (
    AssemblyRecommendationContext,
    CanonicalRecommendationFacts,
    RecommendationInputSnapshotV3,
)


class AssemblyParameterRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[3]
    recommendation_contract: Literal["parameter_recommendation_v1"]
    method_id: str = Field(min_length=1)
    task: ParameterAttemptTask
    facts: CanonicalRecommendationFacts
    assembly_context: AssemblyRecommendationContext
    adjustable_parameters: dict[str, dict[str, Any]]
    knowledge_evidence: dict[str, Any]
    material_context: dict[str, Any]
    method_decision: dict[str, Any]
    method_guidance: list[dict[str, Any]]

    @model_validator(mode="after")
    def validate_retry_context(self) -> AssemblyParameterRequestDTO:
        if (self.task != "recommend_initial") != (
            self.assembly_context.retry is not None
        ):
            raise ValueError(
                "Assembly retry tasks require typed assembly_context.retry"
            )
        return self


def validate_parameter_basis(
    *,
    method_id: str,
    catalog: MethodParameterCatalog,
    basis_snapshot: Mapping[str, Any],
) -> None:
    """Shared new-request/recovery guard; independent of prompt projection."""
    if (
        not isinstance(basis_snapshot, Mapping)
        or basis_snapshot.get("schema_version") != 3
    ):
        raise ValueError("Assembly parameter basis requires schema 3")
    if method_id != catalog.method_id or basis_snapshot.get("method_id") != method_id:
        raise ValueError("parameter request basis method does not match the catalog")
    if basis_snapshot.get("consumer_version") != 5:
        raise ValueError("pre-v5 Assembly basis cannot be used; start a new run")
    evidence = basis_snapshot.get("knowledge_evidence")
    if (
        not isinstance(evidence, Mapping)
        or evidence.get("purpose") != "parameters"
        or not isinstance(evidence.get("target_method"), str)
        or canonical_tool(evidence["target_method"]) != canonical_tool(catalog.tool)
    ):
        raise ValueError("parameter evidence purpose or target does not match catalog")


def validate_recorded_parameter_request(
    record: Mapping[str, Any],
    *,
    input_snapshot: RecommendationInputSnapshotV3,
    input_snapshot_sha256: str,
    basis_snapshot: Mapping[str, Any],
    basis_sha256: str,
    catalog: MethodParameterCatalog,
) -> dict[str, Any]:
    """Validate persisted evidence without rebuilding a prompt or reading live cases.

    Recovery and the shared approval/execution loader use this same contract.
    """
    validate_parameter_basis(
        method_id=input_snapshot.method_id,
        catalog=catalog,
        basis_snapshot=basis_snapshot,
    )
    if (
        record.get("schema_version") != 3
        or record.get("parameter_request_schema_version") != 3
    ):
        raise ValueError("invalid recorded Assembly parameter request schema")
    if (
        not input_snapshot_sha256
        or not basis_sha256
        or record.get("input_snapshot_sha256") != input_snapshot_sha256
        or record.get("basis_sha256") != basis_sha256
    ):
        raise ValueError("recorded parameter request evidence binding mismatch")
    messages = record.get("messages")
    if (
        not isinstance(messages, list)
        or len(messages) != 2
        or not all(isinstance(m, dict) for m in messages)
        or messages[0].get("role") != "system"
        or messages[1].get("role") != "user"
        or not all(isinstance(m.get("content"), str) for m in messages)
    ):
        raise ValueError("invalid recorded Assembly parameter messages")
    request_dto = json.loads(messages[1]["content"])
    saved_dto = AssemblyParameterRequestDTO.model_validate(request_dto)
    if (
        saved_dto.method_id != catalog.method_id
        or saved_dto.task != input_snapshot.task
        or saved_dto.facts != input_snapshot.facts
        or saved_dto.assembly_context != input_snapshot.stage_context
    ):
        raise ValueError("recorded parameter request input binding mismatch")
    return dict(request_dto)


def _applicable(
    name: str, method_id: str, context: AssemblyRecommendationContext
) -> bool:
    """Narrow only the model view. Execution retains the full frozen catalog."""
    if method_id not in {HIFIASM_METHOD, HIFIASM_ONT_METHOD}:
        return True
    inputs = context.material_inputs
    # Cached-overlap read extraction can exit before assembly. It is not tuning.
    if name in {"exact_list", "exact_iterations"}:
        return False
    if name.startswith("trio_") or name in {"skip_triobin", "kpt_rate"}:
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


def _parameter_description(spec: ParameterSpec) -> dict[str, Any]:
    fields = {
        "value_type",
        "allowed_values",
        "min",
        "max",
        "exclusive_min",
        "exclusive_max",
        "description",
        "notes",
    }
    view = spec.model_dump(mode="json", include=fields, exclude_none=True)
    if isinstance(spec.application, (CliOptionApplication, CliSwitchApplication)):
        view["flag"] = spec.application.flag
    elif isinstance(spec.application, ConfigKeyApplication):
        view["config_key"] = spec.application.key
    defaults = {
        build: evidence.default
        for build, evidence in spec.version_evidence.items()
        if evidence.default is not None
    }
    if defaults:
        view["defaults_by_build"] = defaults
    behaviors = {
        build: evidence.default_behavior
        for build, evidence in spec.version_evidence.items()
        if evidence.default_behavior
    }
    if behaviors:
        view["default_behavior_by_build"] = behaviors
    return view


def _fixed_options(
    catalog: MethodParameterCatalog,
    facts: CanonicalRecommendationFacts,
    context: AssemblyRecommendationContext,
) -> dict[str, Any]:
    """Show known non-adjustable options without runtime paths or resource guesses."""
    options = {}
    for name, spec in catalog.parameters.items():
        if spec.layers.l2 is not None or spec.value_type in {"path", "path_list"}:
            continue
        value = None
        if spec.layers.l1 is not None:
            value = resolve_l1_fact(spec.layers.l1, facts, context)
        if value is None and isinstance(
            spec.layers.l0, (FixedExecutorSource, MaterializedDefaultExecutorSource)
        ):
            value = spec.layers.l0.value
        if name == "read_type":
            value = method_read_type(catalog.method_id, context.read_type)
        if value is None or value is False:
            continue
        app = spec.application
        if isinstance(app, (CliOptionApplication, CliSwitchApplication)):
            options[app.flag] = value
        elif isinstance(app, ConfigKeyApplication):
            options[app.key] = value
        else:
            options[name] = value
    return options


def build_parameter_request_dto(
    *,
    method_id: str,
    catalog: MethodParameterCatalog,
    facts: CanonicalRecommendationFacts,
    context: AssemblyRecommendationContext,
    task: ParameterAttemptTask,
    basis_snapshot: Mapping[str, Any],
) -> dict[str, Any]:
    validate_parameter_basis(
        method_id=method_id, catalog=catalog, basis_snapshot=basis_snapshot
    )
    evidence = basis_snapshot["knowledge_evidence"]
    adjustable = {
        name: _parameter_description(spec)
        for name, spec in catalog.parameters.items()
        if spec.layers.l2 is not None and _applicable(name, method_id, context)
    }
    if (
        method_id == HIFIASM_METHOD
        and context.material_inputs.phasing_mode == "trio"
        and "purge_level" in adjustable
    ):
        # hifiasm 0.25.0 CommandLines.cpp check_option restricts -l with trio bins.
        purge = adjustable["purge_level"]
        purge["allowed_values"] = [v for v in purge["allowed_values"] if v in (0, 1)]
        purge["description"] = "Trio purging (0 off, 1 remove contained haplotigs)."
        if "0.25.0-r726" in purge.get("defaults_by_build", {}):
            purge["defaults_by_build"]["0.25.0-r726"] = 0
    decision = deepcopy(basis_snapshot["method_decision"])
    decision["fixed_options"] = _fixed_options(catalog, facts, context)
    guidance = [
        {
            key: card[key]
            for key in ("parameters", "guidance", "caveats")
            if card.get(key)
        }
        for card in basis_snapshot["method_guidance"]
        if task == "retry_after_review_failure"
        or not any(
            m.startswith("assembly_review.") for m in card.get("relevant_metrics", [])
        )
    ]
    material = visible_query(basis_snapshot["material_query"])
    material.pop("material_inputs", None)  # already bound in assembly_context
    return AssemblyParameterRequestDTO(
        schema_version=3,
        recommendation_contract="parameter_recommendation_v1",
        method_id=method_id,
        task=task,
        facts=facts,
        assembly_context=context,
        adjustable_parameters=adjustable,
        knowledge_evidence=project_assembly_evidence(evidence),
        material_context=material,
        method_decision=decision,
        method_guidance=guidance,
    ).model_dump(mode="json", exclude_none=True)
