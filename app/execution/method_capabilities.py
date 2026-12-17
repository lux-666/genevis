"""Conditional executable capabilities for frozen method environments."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from app.configuration import load_descriptor_registry
from app.execution.env_resolver import EnvSpec
from app.schemas.run_config import RunConfig

_TRIO_HIFIASM_METHOD = "assembly.candidate.hifiasm"
_AUTOHIC_METHOD = "hic_scaffolding.candidate.autohic"
_TGS_GAPCLOSER_METHOD = "gapcloser.tgs_gapcloser"
_BASE_POLISH_METHOD = "base_polish.racon"


def method_version_check(
    method_name: str, versions: Mapping[str, str], *, selector: str = ""
) -> tuple[str, str]:
    """Compare against advisory versions independently of tool availability."""
    registry = load_descriptor_registry()
    descriptor = registry.methods.get(method_name)
    if not descriptor:
        return "unverified", ""
    package = registry.packages[descriptor.package_ref]
    conda_name = package.conda_package or package.package_name
    found = versions.get(conda_name.lower())
    if package.install_channel != "conda" or not found:
        return "unverified", ""
    reference = package.version_constraint
    conditional = package.conditional_version_constraints.get(selector)
    if conditional:
        reference = f"{reference},{conditional}"
    try:
        version = Version(found)
        if version in SpecifierSet(reference):
            return "matched", ""
    except ValueError:
        return "unverified", ""
    context = f" for {selector}" if conditional else ""
    return "mismatch", (
        f"version_mismatch {method_name} ({conda_name} {version}, "
        f"reference {reference}{context})"
    )


def trio_enabled(run_config: RunConfig) -> bool:
    """Return whether the confirmed run supplies both explicit Trio roles."""

    assembly = run_config.assembly
    return bool(
        assembly and assembly.hifiasm_inputs and assembly.hifiasm_inputs.trio_enabled
    )


def conditional_required_tools(
    run_config: RunConfig,
    method_name: str,
) -> tuple[str, ...]:
    """Return executable tools activated by this run's configuration."""

    if method_name == _AUTOHIC_METHOD:
        hic = run_config.hic_scaffolding
        parameters = hic.autohic_parameters if hic else None
        return (parameters.python_command,) if parameters else ()
    if method_name == _TGS_GAPCLOSER_METHOD:
        gapcloser = run_config.gapcloser
        if gapcloser and gapcloser.route == "ont_racon":
            return ("tgsgapcloser", "minimap2", "getopt", "racon")
    if method_name == _BASE_POLISH_METHOD:
        base_polish = run_config.base_polish
        if base_polish and base_polish.read_platform is not None:
            return ("minimap2", "racon")
    if method_name != _TRIO_HIFIASM_METHOD or not trio_enabled(run_config):
        return ()
    registry = load_descriptor_registry()
    descriptor = registry.methods[method_name]
    package = registry.packages[descriptor.package_ref]
    return tuple(package.conditional_required_tools.get("trio", ()))


def augment_method_env_spec(
    spec: EnvSpec,
    *,
    run_config: RunConfig,
    method_name: str,
) -> EnvSpec:
    """Add conditional tools to the immutable method environment contract."""

    return spec.with_required_tools(conditional_required_tools(run_config, method_name))


def required_tools_by_method(run_config: RunConfig) -> Mapping[str, Sequence[str]]:
    """Return conditional tool additions needed in a dependency snapshot."""

    return {
        method: additions
        for method in load_descriptor_registry().methods
        if (additions := conditional_required_tools(run_config, method))
    }
