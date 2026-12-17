"""Read-only method probes for bootstrap, planning and execution."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from app.execution.env_resolver import (
    DependencyResolver,
    EnvResolver,
    EnvSpec,
    PreflightStatus,
    conda_versions,
    package_preflight,
    preflight,
)
from app.execution.method_capabilities import (
    augment_method_env_spec,
    method_version_check,
)
from app.schemas.run_config import RunConfig


@dataclass
class MethodPreflightResult:
    """Detailed outcome for one configured method."""

    method_name: str
    stage: str
    conda_bin: str
    env_target: str
    status: PreflightStatus
    required_tools: list[str] = field(default_factory=list)
    missing_tools: list[str] = field(default_factory=list)
    package_tools: list[str] = field(default_factory=list)
    detail: str = ""
    timed_out: bool = False
    version_check: str = "unverified"
    missing_package: bool = False

    @property
    def public_reason(self) -> str:
        # Environment stderr and YAML parsing exceptions may contain secrets.
        if self.timed_out:
            return "probe_timeout"
        if (
            self.missing_package
            or self.version_check == "mismatch"
            or self.missing_tools
        ):
            return self.detail
        return self.status


def preflight_methods(
    resolver: EnvResolver,
    *,
    runner: Callable[..., Any] | None = None,
) -> list[MethodPreflightResult]:
    """Bootstrap the full inventory before applying any run-specific conditions."""
    return _probe_groups(resolver.configured_method_specs(), runner)


def probe_requirements(
    resolver: DependencyResolver,
    methods: Iterable[str],
    *,
    config: RunConfig | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, MethodPreflightResult]:
    """Frozen specs already include conditional tools."""
    specs = []
    results = {}
    for name in dict.fromkeys(methods):
        stage = name.split(".", 1)[0]
        spec = None
        missing_package = False
        try:
            spec = resolver.resolve(stage=stage, method_name=name)
            if config:
                spec = augment_method_env_spec(
                    spec, run_config=config, method_name=name
                )
            if not spec.required_tools and not spec.package_tools:
                raise ValueError(
                    "resolved env mapping declares no required_tools or package_tools"
                )
            for package in resolver.packages_for_spec(spec):
                check = package_preflight(package)
                if check.status != "ok":
                    missing_package = True
                    raise ValueError(
                        f"package {package.name} is not ready: {check.detail}"
                    )
            specs.append((name, spec))
        except (OSError, TypeError, ValueError) as exc:
            results[name] = MethodPreflightResult(
                method_name=name,
                stage=stage,
                status="blocked_env",
                conda_bin=spec.conda_bin if spec else "",
                env_target=spec.display_target() if spec else "unknown",
                detail=str(exc),
                missing_package=missing_package,
            )
    results.update((r.method_name, r) for r in _probe_groups(specs, runner))
    return results


def _probe_groups(
    method_specs: list[tuple[str, EnvSpec]], runner: Callable[..., Any] | None
) -> list[MethodPreflightResult]:
    grouped: dict[tuple[str, ...], list[tuple[str, EnvSpec]]] = {}
    for name, spec in method_specs:
        grouped.setdefault(tuple(spec.conda_run_prefix()), []).append((name, spec))

    results_by_method = {}
    for group in grouped.values():
        tools = [tool for _, spec in group for tool in spec.required_tools]
        grouped_spec = group[0][1].with_required_tools(tools)
        group_result = preflight(grouped_spec, runner=runner)
        versions = (
            conda_versions(grouped_spec, runner)
            if group_result.status != "blocked_env"
            else {}
        )
        missing = set(group_result.missing_tools)
        for method_name, spec in group:
            version_check = "unverified"
            method_missing = [tool for tool in spec.required_tools if tool in missing]
            if group_result.status == "blocked_env":
                status: PreflightStatus = "blocked_env"
                detail = group_result.detail
            elif method_missing:
                status = "missing_tool"
                detail = (
                    f"tools missing in {spec.display_target()}: "
                    f"{', '.join(method_missing)}"
                )
            else:
                version_check, detail = method_version_check(method_name, versions)
                status = "blocked_env" if version_check == "mismatch" else "ok"
            results_by_method[method_name] = MethodPreflightResult(
                method_name=method_name,
                stage=method_name.split(".", 1)[0],
                conda_bin=spec.conda_bin,
                env_target=spec.display_target(),
                status=status,
                required_tools=list(spec.required_tools),
                missing_tools=method_missing,
                package_tools=list(spec.package_tools),
                detail=detail,
                timed_out=group_result.timed_out,
                version_check=version_check,
            )
    return [results_by_method[method_name] for method_name, _ in method_specs]
