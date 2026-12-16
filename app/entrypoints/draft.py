"""Public, read-only views of the supplied drafts. No host configuration here."""

from __future__ import annotations

from typing import Any

import yaml
from pydantic import ValidationError

from app.review.gates import registered_review_stages
from app.schemas.manifest import InputManifest
from app.schemas.run_config import AssemblyDedupRunConfig, AssemblyRunConfig, RunConfig


def draft_error(exc: Exception) -> str:
    """Keep field diagnostics, not raw input values or YAML source excerpts."""
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, ValidationError):
            return "; ".join(
                f"{'.'.join(map(str, error['loc'])) or 'draft'}: {error['msg']}"
                for error in cause.errors(include_input=False)
            )
        if isinstance(cause, yaml.YAMLError):
            return "Invalid YAML in manifest draft. Check syntax and indentation."
        cause = cause.__cause__
    return str(exc)


def review_waits(config: RunConfig) -> dict[str, int]:
    return {
        stage: config.review_policy.effective_max_blocked_seconds(stage)
        for stage in ["inventory", *config.requested_stage_names()]
        if stage in registered_review_stages()
    }


def declared_inputs(manifest: InputManifest) -> list[dict[str, str]]:
    return [
        {"path": path, "role": asset.asset_type, "evidence": "manifest"}
        for asset in manifest.assets
        for path in asset.paths
    ]


def draft_summary(config: RunConfig) -> dict[str, Any]:
    waits = review_waits(config)
    policy = config.review_policy
    stages = config.requested_stage_names()
    settings: dict[str, Any] = {
        name: value
        for name in ["shared_parameters", *stages]
        if (value := getattr(config, name)) is not None
    }
    if "assembly" in stages:
        settings["assembly"] = config.assembly or AssemblyRunConfig()
    if "assembly_dedup" in stages:
        settings["assembly_dedup"] = config.assembly_dedup or AssemblyDedupRunConfig()
    return {
        "requested_stages": [item.model_dump() for item in config.requested_stages],
        "review_waits": {
            stage: {
                "seconds": seconds,
                "source": (
                    "stage"
                    if stage in policy.stages
                    and policy.stages[stage].max_blocked_seconds is not None
                    else "global"
                    if "max_blocked_seconds" in policy.model_fields_set
                    else "default"
                ),
            }
            for stage, seconds in waits.items()
        },
        "requires_tty": any(waits.values()),
        "settings": {
            name: {
                "values": value.model_dump(mode="json"),
                "explicit": sorted(value.model_fields_set),
            }
            for name, value in settings.items()
        },
    }
