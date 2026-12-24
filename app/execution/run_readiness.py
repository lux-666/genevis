"""Read-only readiness checks for one confirmed run before input freeze."""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from app.configuration import load_descriptor_registry
from app.execution.database_resolution import (
    DatabaseResolutionError,
    validate_review_databases,
)
from app.execution.env_resolver import (
    EnvResolver,
    EnvSpec,
    run_probe,
)
from app.execution.method_capabilities import method_version_check
from app.execution.method_preflight import probe_requirements
from app.llm.recommender import (
    OutputMethod,
    RecommendationResult,
    StructuredRecommender,
    redact_text,
)
from app.schemas.run_config import RunConfig


class RunReadinessError(ValueError):
    """Raised when the confirmed run cannot start on the current machine."""


def assembly_candidate_method_scope() -> tuple[str, ...]:
    """Return every registry Assembly candidate available for deferred runs.

    This is a dependency-capture scope, not an execution or readiness scope.
    In particular, callers must not interpret it as consent to preflight or
    execute every candidate.
    """

    registry = load_descriptor_registry()
    return tuple(registry.by_stage.get("assembly", ()))


_NON_EXECUTABLE_METHODS = {"read_qc.length_filter.skip"}
_BUSCO_METHOD = "assembly_review.eval.busco"


def effective_method_closure(
    run_config: RunConfig,
    *,
    selected_methods: Mapping[str, str | Sequence[str]] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Return the canonical local-method closure for readiness and freeze."""

    from app.control.workflow_plan import workflow_steps_from_run_config

    # Explicit mappings remain validation inputs; rosters belong to the plan.
    _normalize_selected_methods(selected_methods)
    closure: dict[str, list[str]] = {}
    for step in workflow_steps_from_run_config(run_config):
        if not step["allow_local_execution"]:
            continue
        for method_name in step.get("selected_method_names", []):
            if method_name in _NON_EXECUTABLE_METHODS:
                continue
            methods = closure.setdefault(step["stage"], [])
            if method_name not in methods:
                methods.append(method_name)
    return {stage: tuple(methods) for stage, methods in closure.items()}


def run_requires_llm(run_config: RunConfig) -> bool:
    """Return whether the confirmed workflow reaches a mandatory LLM boundary."""

    return bool(required_llm_output_methods(run_config))


def required_llm_output_methods(run_config: RunConfig) -> tuple[OutputMethod, ...]:
    """Select transport protocols from the same frozen advisor choices."""
    methods: list[OutputMethod] = []
    for stage in run_config.requested_stage_names():
        config = getattr(run_config, stage, None)
        if stage == "genome_survey" and run_config.survey_expert_enabled():
            methods.append("prompt_json")
        elif stage == "assembly":
            if config is None or config.method_route_advisor == "advisor":
                methods.append("prompt_json")
            if config is None or config.parameter_advisor == "advisor":
                methods.append("function_calling")
        elif stage == "hic_scaffolding":
            if config is None or config.parameter_advisor == "advisor":
                methods.append("prompt_json")
        elif stage in {"assembly_dedup", "gapcloser", "t2t", "base_polish"}:
            if stage == "assembly_dedup" and (
                config is None or not config.automatic_purge_approved
            ):
                continue
            if config is None or config.recommendation_mode == "advisor":
                methods.append(
                    config.recommendation_output_method if config else "json_schema"
                )
                # T2T motif resolution is a separate prompt-JSON call only
                # when no motif was supplied in the frozen shared facts.
                if stage == "t2t" and not _t2t_motif_is_supplied(run_config):
                    methods.append("prompt_json")
    return tuple(dict.fromkeys(methods))


def _t2t_motif_is_supplied(run_config: RunConfig) -> bool:
    """Return whether T2T can skip its optional motif resolver model."""

    shared = run_config.shared_parameters
    facts = shared.species_facts if shared is not None else None
    return facts is not None and facts.telomere_motif is not None


def preflight_run_readiness(
    run_config: RunConfig,
    *,
    effective_methods: Mapping[str, str | Sequence[str]],
    assembly_options: Sequence[str] = (),
    species_name: str | None = None,
    config_path: str | Path | None = None,
    runner: Callable[..., Any] | None = None,
    llm_probe: Callable[[], None] | None = None,
    progress: Callable[[str], None] | None = None,
) -> list[str]:
    """Check the executor, selected stage dependencies, local tools and LLM."""

    methods = _flatten_effective_methods(effective_methods)
    try:
        # Every public run uses SQLite and registers the same stage factories.
        from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: F401

        from app.graph.builder import load_stage_builders

        load_stage_builders()
        stages = run_config.requested_stage_names()
        if "assembly" in stages:
            from app.domains.assembly.method_guidance import load_method_guidance
            from app.knowledge.packs import load_assembly_route_knowledge

            load_method_guidance()
            if (
                run_config.assembly is None
                or run_config.assembly.method_route_advisor == "advisor"
            ):
                load_assembly_route_knowledge()
        if "assembly_review" in stages:
            from app.stages.assembly_review import notebook  # noqa: F401
        if run_config.any_occurrence_allows_local_execution("t2t"):
            from spoa import poa  # type: ignore[import-not-found]  # noqa: F401
    except Exception as exc:
        raise RunReadinessError(
            f"workflow Python dependencies could not load: {type(exc).__name__}: {exc}"
        ) from exc
    failures: list[str] = []
    try:
        # The dependency snapshot loads the same configuration even for an
        # Inventory-only run. Validate it here before freeze creates the layout.
        resolver = EnvResolver(config_path)
    except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
        raise RunReadinessError(
            f"dependency configuration is not ready: {exc}. "
            "Run 'gene-agent bootstrap' to check the host configuration."
        ) from exc
    try:
        review_database_projection = validate_review_databases(
            run_config,
            resolver,
            species_name=species_name,
        )
    except DatabaseResolutionError as exc:
        raise RunReadinessError(f"database readiness failed: {exc}") from exc
    checks = probe_requirements(
        resolver, [*methods, *assembly_options], config=run_config, runner=runner
    )
    option_available = any(checks[m].status == "ok" for m in assembly_options)
    for index, (method_name, result) in enumerate(checks.items(), 1):
        if progress:
            progress(
                f"Environment {index}/{len(checks)}: {method_name} {result.status}"
            )
        if result.status != "ok":
            if method_name in methods or not option_available:
                failures.append(f"{method_name}: {result.detail or result.status}")
            continue
        warning = result.detail if result.version_check == "mismatch" else ""
        if method_name == _BUSCO_METHOD:
            lineage = review_database_projection.get("busco_parameters", {}).get(
                "lineage_version"
            )
            executable_warning = _busco_version_warning(
                resolver.resolve(stage=result.stage, method_name=method_name),
                runner=runner,
                lineage_version=lineage,
            )
            warning = executable_warning or warning
        if warning:
            (progress or logging.getLogger(__name__).warning)(f"warning: {warning}")

    if failures:
        raise RunReadinessError("local method readiness failed: " + "; ".join(failures))

    if run_requires_llm(run_config):
        try:
            if progress:
                progress("Checking model endpoint capabilities")
            if llm_probe is not None:
                llm_probe()
            else:
                for method in required_llm_output_methods(run_config):
                    probe_llm_endpoint(method)
        except Exception as exc:
            raise RunReadinessError(f"mandatory LLM readiness failed: {exc}") from exc
    return methods


def _busco_version_warning(
    spec: EnvSpec,
    *,
    runner: Callable[..., Any] | None,
    lineage_version: str | None,
) -> str:
    """Apply the same advisory policy to BUSCO's dataset-specific reference."""
    unknown = f"version_unverified {_BUSCO_METHOD} (busco --version)"
    try:
        result = run_probe([*spec.conda_run_prefix(), "busco", "--version"], runner)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return unknown
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    match = re.search(r"(?im)^\s*BUSCO\s+v?(\d+(?:\.\d+)+)\b", output)
    if result.returncode or not match:
        return unknown
    _, detail = method_version_check(
        _BUSCO_METHOD,
        {"busco": match[1]},
        selector=f"lineage_version={lineage_version}",
    )
    return detail


def _probe_diagnostics(
    method: OutputMethod, result: RecommendationResult[dict[str, Any]]
) -> str:
    """Summarize redacted response fields so endpoint failures are diagnosable."""
    parts: list[str] = []
    model = result.model_call.returned_model or result.model_call.configured_model
    if model:
        parts.append(f"model={redact_text(model)}")
    raw_msg = result.raw_message
    finish_reason = raw_msg.get("finish_reason")
    if not isinstance(finish_reason, str):
        meta = raw_msg.get("response_metadata")
        if isinstance(meta, Mapping) and isinstance(meta.get("finish_reason"), str):
            finish_reason = meta["finish_reason"]
    if isinstance(finish_reason, str) and finish_reason:
        parts.append(f"finish_reason={redact_text(finish_reason)}")
    if method == "function_calling" and raw_msg:
        calls = raw_msg.get("tool_calls")
        invalid = raw_msg.get("invalid_tool_calls")
        extra = raw_msg.get("additional_kwargs")
        legacy = extra.get("tool_calls") if isinstance(extra, Mapping) else None
        count = len(calls) if isinstance(calls, list) else type(calls).__name__
        parts.append(f"tool_calls={count}")
        if isinstance(legacy, list):
            parts.append(f"legacy_tool_calls={len(legacy)}")
        if isinstance(invalid, list) and invalid:
            parts.append(f"invalid_tool_calls={len(invalid)}")
        if isinstance(extra, Mapping) and extra.get("function_call"):
            parts.append("legacy_function_call=present")
        if isinstance(extra, Mapping) and extra.get("refusal"):
            refusal = redact_text(str(extra["refusal"]))[:120]
            parts.append(f"refusal={refusal!r}")
        content = raw_msg.get("content")
    else:
        content = result.raw_response
    if content:
        preview = redact_text(str(content)).replace("\n", " ").strip()
        if len(preview) > 160:
            preview = preview[:157] + "..."
        parts.append(f"content={preview!r}")
    return f" ({', '.join(parts)})" if parts else ""


def probe_llm_endpoint(method: OutputMethod = "prompt_json") -> None:
    """Prove the configured model can return the structured output we consume."""

    from app.llm.factory import build_chat_model

    def parse(payload: dict[str, Any]) -> dict[str, Any]:
        if payload != {"ready": True}:
            raise ValueError("LLM endpoint failed the structured-output probe")
        return payload

    messages = (
        [
            (
                "system",
                "This is a function-calling readiness probe. "
                'Call submit_recommendation once with {"ready":true}. '
                "Do not reply with plain text.",
            ),
            ("human", 'Call submit_recommendation with {"ready":true}.'),
        ]
        if method == "function_calling"
        else [
            (
                "system",
                'This is a structured-output probe. Reply exactly {"ready":true}.',
            ),
            ("human", "Return the requested JSON object."),
        ]
    )
    result = StructuredRecommender(
        parse,
        method=method,
        schema={
            "type": "object",
            "properties": {"ready": {"type": "boolean", "enum": [True]}},
            "required": ["ready"],
            "additionalProperties": False,
        },
    ).invoke(
        messages,
        model_factory=build_chat_model,
    )
    if not result.valid:
        raise ValueError(
            f"LLM {method} readiness probe failed: "
            f"{redact_text(str(result.error or 'unknown error'))}"
            f"{_probe_diagnostics(method, result)}"
        )


def _normalize_selected_methods(
    selected_methods: Mapping[str, str | Sequence[str]] | None,
) -> dict[str, tuple[str, ...]]:
    normalized: dict[str, tuple[str, ...]] = {}
    for raw_stage, raw_methods in (selected_methods or {}).items():
        stage = str(raw_stage).strip()
        values = [raw_methods] if isinstance(raw_methods, str) else list(raw_methods)
        methods = tuple(str(value).strip() for value in values)
        if not stage or any(not method for method in methods):
            raise RunReadinessError("selected method scope contains an empty name")
        if any(not method.startswith(f"{stage}.") for method in methods):
            raise RunReadinessError(
                f"selected method does not belong to stage {stage!r}"
            )
        normalized[stage] = methods
    return normalized


def _flatten_effective_methods(
    effective_methods: Mapping[str, str | Sequence[str]],
) -> list[str]:
    normalized = _normalize_selected_methods(effective_methods)
    methods: list[str] = []
    for stage_methods in normalized.values():
        for method in stage_methods:
            if method not in _NON_EXECUTABLE_METHODS and method not in methods:
                methods.append(method)
    return methods
