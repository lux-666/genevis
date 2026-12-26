"""Resolve external cases only for a new plan or launch, never on resume."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.schemas.run_config import AssemblyRunConfig, RunConfig


def resolve_cases(
    config: RunConfig, env: Mapping[str, str] | None = None
) -> tuple[RunConfig, dict[str, Any]]:
    if env is None:
        env = os.environ
    assembly = config.assembly or AssemblyRunConfig()
    uses_advisor = "advisor" in (
        assembly.method_route_advisor,
        assembly.parameter_advisor,
    )
    source = "unset"
    directory = None
    if "assembly" in config.requested_stage_names():
        if assembly.disable_cases:
            source = "disabled"
        elif assembly.case_source:
            directory = assembly.case_source
            source = "run_config"
        elif not uses_advisor:
            source = "disabled"
        elif host := env.get("GENE_AGENT_CASE_DIRECTORY"):
            if not Path(host).is_absolute():
                raise ValueError("GENE_AGENT_CASE_DIRECTORY must be an absolute path")
            directory = str(Path(host).resolve())
            source = "host"
            config = config.model_copy(
                update={
                    "assembly": assembly.model_copy(update={"case_source": directory})
                }
            )
    info: dict[str, Any] = {
        "case_directory": directory,
        "case_source": source,
        "case_count": None,
        "parameter_eligible_count": None,
    }
    if directory and uses_advisor:
        from app.knowledge.assembly_cases import load_case_papers

        try:
            papers = load_case_papers(directory)
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot load Assembly cases from {directory}") from exc
        if not any(p.cases for p in papers):
            raise ValueError(f"No Assembly cases in {directory}")
        info["case_count"] = sum(len(p.cases) for p in papers)
        info["parameter_eligible_count"] = sum(
            c.parameter_eligible for p in papers for c in p.cases
        )
    return config, info
