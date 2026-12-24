"""One Assembly model contract: target parameters with cross-method evidence."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from app.domains.assembly.constants import HIFIASM_METHOD
from app.domains.assembly.material_query import visible_query
from app.domains.assembly.parameter_scope import adjustable_specs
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
from app.schemas.survey import KmerSpectrum


class AssemblyParameterRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[3]
    recommendation_contract: Literal["parameter_recommendation_v1"]
    proposal_mode: Literal["pqf_v5_1"] | None = None
    method_id: str = Field(min_length=1)
    task: ParameterAttemptTask
    facts: CanonicalRecommendationFacts
    assembly_context: AssemblyRecommendationContext
    defaults_build: str | None = None
    adjustable_parameters: dict[str, dict[str, Any]]
    knowledge_evidence: dict[str, Any]
    material_context: dict[str, Any]
    method_decision: dict[str, Any]
    method_guidance: list[dict[str, Any]]
    kmer_spectrum: (
        dict[Literal["short_reads", "pacbio_hifi", "ont"], KmerSpectrum] | None
    ) = None

    @field_serializer("facts", mode="wrap")
    def _group_origins(
        self, facts: CanonicalRecommendationFacts, serialize: Any
    ) -> dict[str, Any]:
        """Only share an origin when it applies to every quantity in the group."""
        groups: dict[str, Any] = serialize(facts)
        for group in groups.values():
            quantities = [
                v for v in group.values() if isinstance(v, dict) and "origin" in v
            ]
            if len(quantities) > 1 and all(
                v["origin"] == quantities[0]["origin"] for v in quantities
            ):
                group["origin"] = quantities[0]["origin"]
                for v in quantities:
                    del v["origin"]
        return groups

    @field_validator("facts", mode="before")
    @classmethod
    def _expand_origins(cls, facts: Any) -> Any:
        """Recover typed facts from either compact requests or legacy v3 records."""
        if not isinstance(facts, dict):
            return facts
        groups = dict(facts)
        for name, group in facts.items():
            if not isinstance(group, dict) or "origin" not in group:
                continue
            expanded = group.copy()
            origin = expanded.pop("origin")
            quantities = {
                k: v for k, v in expanded.items() if isinstance(v, dict) and "unit" in v
            }
            if not quantities or any("origin" in v for v in quantities.values()):
                raise ValueError(
                    "shared origin requires quantities without individual origins"
                )
            for key, quantity in quantities.items():
                expanded[key] = {**quantity, "origin": origin}
            groups[name] = expanded
        return groups

    @model_validator(mode="after")
    def validate_retry_context(self) -> AssemblyParameterRequestDTO:
        if self.proposal_mode and self.method_id != HIFIASM_METHOD:
            raise ValueError("PQF V5.1 requires HiFi hifiasm")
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
        or saved_dto.kmer_spectrum != basis_snapshot.get("kmer_spectrum")
    ):
        raise ValueError("recorded parameter request input binding mismatch")
    return dict(request_dto)


def _parameter_description(spec: ParameterSpec, build: str | None) -> dict[str, Any]:
    """The schema owns types and ranges. This view explains meaning and defaults."""
    view = spec.model_dump(
        mode="json", include={"description", "notes"}, exclude_none=True
    )
    if isinstance(spec.application, (CliOptionApplication, CliSwitchApplication)):
        view["flag"] = spec.application.flag
    elif isinstance(spec.application, ConfigKeyApplication):
        view["config_key"] = spec.application.key
    for version, evidence in spec.version_evidence.items():
        for key in ("default", "default_behavior"):
            value = getattr(evidence, key)
            if value is not None:
                if version == build:
                    view[key] = value
                else:
                    view.setdefault(key + "_by_build", {})[version] = value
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
    specs = adjustable_specs(catalog, context)
    builds = {v for spec in specs.values() for v in spec.version_evidence}
    build = next(iter(builds)) if len(builds) == 1 else None
    adjustable = {
        name: _parameter_description(spec, build) for name, spec in specs.items()
    }
    if (
        method_id == HIFIASM_METHOD
        and context.material_inputs.phasing_mode == "trio"
        and "purge_level" in adjustable
    ):
        # hifiasm 0.25.0 CommandLines.cpp check_option restricts -l with trio bins.
        purge = adjustable["purge_level"]
        purge["allowed_values"] = [0, 1]
        purge["description"] = "Trio purging (0 off, 1 remove contained haplotigs)."
        if build == "0.25.0-r726":
            purge["default"] = 0
        elif "0.25.0-r726" in purge.get("default_by_build", {}):
            purge["default_by_build"]["0.25.0-r726"] = 0
    decision = {"rationale": basis_snapshot["method_decision"].get("rationale", "")}
    decision["fixed_options"] = _fixed_options(catalog, facts, context)
    guidance = [
        {
            key: card[key]
            for key in ("parameters", "guidance", "caveats")
            if card.get(key)
        }
        for card in basis_snapshot["method_guidance"]
        if set(card["parameters"]) <= adjustable.keys()
        and (
            task == "retry_after_review_failure"
            or not any(
                m.startswith("assembly_review.")
                for m in card.get("relevant_metrics", [])
            )
        )
    ]
    material = visible_query(basis_snapshot["material_query"])
    material.pop("material_inputs", None)  # already bound in assembly_context
    return AssemblyParameterRequestDTO(
        schema_version=3,
        recommendation_contract="parameter_recommendation_v1",
        proposal_mode="pqf_v5_1" if method_id == HIFIASM_METHOD else None,
        method_id=method_id,
        task=task,
        facts=facts,
        assembly_context=context,
        defaults_build=build,
        adjustable_parameters=adjustable,
        knowledge_evidence=project_assembly_evidence(evidence),
        material_context=material,
        method_decision=decision,
        method_guidance=guidance,
        kmer_spectrum=basis_snapshot.get("kmer_spectrum"),
    ).model_dump(mode="json", exclude_none=True)
