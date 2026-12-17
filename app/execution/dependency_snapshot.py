"""Immutable snapshots of machine-level execution dependencies.

The active ``config/envs.yaml`` is intentionally mutable machine state.  A
workflow run must not consult it after its inputs have been confirmed, so the
freeze transaction stores the resolved environment/package contract in
``control/dependency_manifest.json``.  This module owns the portable snapshot
shape and a resolver that uses only that stored contract.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.execution.env_resolver import (
    BuscoLineageSpec,
    DatabaseRegistry,
    EnvResolver,
    EnvSpec,
    PackagePreflightResult,
    PackageSpec,
    PreflightResult,
    active_config_path,
    package_preflight,
    preflight,
)
from app.integrity import sha256_file, validate_sha256
from app.storage.paths import SessionPaths
from app.version import __version__

DEPENDENCY_MANIFEST_SCHEMA_VERSION = 2


class DependencySnapshotError(ValueError):
    """Raised when a dependency snapshot is malformed or cannot be trusted."""


class DependencyConfigIdentity(BaseModel):
    """Identity of the active machine configuration captured at freeze time."""

    model_config = ConfigDict(extra="forbid")

    source_path: str
    sha256: str

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str) -> str:
        return validate_sha256(value)


class RuntimeProvenance(BaseModel):
    """Source and installed-package identity captured at freeze time."""

    model_config = ConfigDict(extra="forbid")

    package_name: str = "gene-agent"
    source_version: str
    installed_version: str | None = None
    git_revision: str | None = None
    git_dirty: bool | None = None


class DependencySnapshot(BaseModel):
    """Serializable, secret-free machine dependency contract for one run."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = DEPENDENCY_MANIFEST_SCHEMA_VERSION
    captured_at: str
    config: DependencyConfigIdentity
    runtime: RuntimeProvenance
    model_binding_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    selected_methods: list[str] = Field(default_factory=list)
    default_environment: EnvSpec
    stage_environments: dict[str, EnvSpec] = Field(default_factory=dict)
    method_environments: dict[str, EnvSpec] = Field(default_factory=dict)
    packages: dict[str, PackageSpec] = Field(default_factory=dict)
    databases: DatabaseRegistry | None = None
    # NCBI snapshots are external directories, so their content identities are
    # frozen separately from the registry path.
    ncbi_manifest_sha256s: dict[str, str] = Field(default_factory=dict)
    environment_preflight: dict[str, PreflightResult] = Field(default_factory=dict)
    package_preflight: dict[str, PackagePreflightResult] = Field(default_factory=dict)

    @field_validator("schema_version")
    @classmethod
    def _validate_schema_version(cls, value: int) -> int:
        if value != DEPENDENCY_MANIFEST_SCHEMA_VERSION:
            raise ValueError(
                "unsupported dependency manifest schema "
                f"{value!r}; expected {DEPENDENCY_MANIFEST_SCHEMA_VERSION}"
            )
        return value


class FrozenDependencyResolver:
    """Resolve env/package dependencies solely from a frozen snapshot.

    The surface deliberately mirrors the two ``EnvResolver`` methods used by
    ``env_dispatch``.  It has no reference to an active config path and never
    reloads ``config/envs.yaml``.
    """

    def __init__(self, snapshot: DependencySnapshot) -> None:
        self.snapshot = snapshot
        self.config_path = Path(snapshot.config.source_path)
        self.packages = dict(snapshot.packages)
        self.databases = snapshot.databases
        self.ncbi_manifest_sha256s = dict(snapshot.ncbi_manifest_sha256s)

    def resolve(self, *, stage: str, method_name: str | None = None) -> EnvSpec:
        if method_name:
            try:
                return self.snapshot.method_environments[method_name]
            except KeyError as exc:
                raise DependencySnapshotError(
                    "requested method is absent from the frozen dependency "
                    f"snapshot: {method_name}"
                ) from exc
        if stage in self.snapshot.stage_environments:
            return self.snapshot.stage_environments[stage]
        return self.snapshot.default_environment

    def packages_for_spec(self, spec: EnvSpec) -> list[PackageSpec]:
        missing = [name for name in spec.package_tools if name not in self.packages]
        if missing:
            raise DependencySnapshotError(
                "frozen env spec references unavailable package_tools: "
                + ", ".join(missing)
            )
        return [self.packages[name] for name in spec.package_tools]

    def resolve_busco_lineage(self, name: str | None = None) -> BuscoLineageSpec:
        """Resolve a BUSCO lineage from the frozen database registry only."""
        if self.databases is None:
            raise DependencySnapshotError(
                "frozen dependency contract has no databases.busco registry"
            )
        lineage_name = (
            name if name is not None else self.databases.busco.default_lineage
        )
        try:
            return self.databases.busco.lineages[lineage_name]
        except KeyError as exc:
            raise DependencySnapshotError(
                "frozen databases.busco.lineages has no configured lineage: "
                f"{lineage_name}"
            ) from exc


def capture_dependency_snapshot(
    *,
    config_path: str | Path | None = None,
    stages: Iterable[str] | None = None,
    methods: Iterable[str] | None = None,
    preflight_runner: Callable[..., Any] | None = None,
    probe_environments: bool | None = None,
    resolver: EnvResolver | None = None,
    required_tools_by_method: Mapping[str, Sequence[str]] | None = None,
) -> DependencySnapshot:
    """Capture resolved environments and packages from active machine config.

    Assembly Review also captures the identity of configured NCBI snapshots.
    With no explicit scope, every configured stage and method is captured for
    compatibility. A freeze caller supplies the confirmed scope. Unconfigured
    names use the frozen default.

    Package filesystem outcomes are recorded for audit. Conda environment
    probes inside snapshot capture remain opt-in via ``probe_environments``;
    confirmed-run callers perform their read-only readiness pass before this
    function and pass the same canonical method scope here. A non-``ok`` result
    never causes a fallback to live configuration; the frozen executor repeats
    its normal probe against the stored specification.
    """

    source = (
        Path(config_path or active_config_path()).expanduser().resolve(strict=False)
    )
    config_sha256: str | None = None
    try:
        if resolver is None:
            resolver = EnvResolver(source)
        else:
            resolved_source = resolver.config_path.expanduser().resolve(strict=False)
            if resolved_source != source:
                raise DependencySnapshotError(
                    "provided env resolver does not match config_path"
                )
        config_sha256 = getattr(resolver, "config_sha256", None)
        raw = resolver._raw
        selected_stage_scope = (
            list(dict.fromkeys(str(stage).strip() for stage in stages))
            if stages is not None
            else None
        )
        selected_method_scope = (
            sorted(dict.fromkeys(str(method).strip() for method in methods))
            if methods is not None
            else None
        )
        if selected_stage_scope is not None and any(
            not stage for stage in selected_stage_scope
        ):
            raise DependencySnapshotError(
                "dependency stage scope contains an empty name"
            )
        if selected_method_scope is not None and any(
            not method for method in selected_method_scope
        ):
            raise DependencySnapshotError(
                "dependency method scope contains an empty name"
            )
        stage_names = _snapshot_names(raw.get("stages"), selected_stage_scope)
        method_names = _snapshot_method_names(
            raw.get("methods"),
            requested=selected_method_scope,
            stage_scope=selected_stage_scope,
        )
        default_environment = resolver.resolve(stage="__frozen_default__")
        stage_environments = {
            stage: resolver.resolve(stage=stage) for stage in stage_names
        }
        method_environments = {
            method: resolver.resolve(
                stage=_stage_for_method(method, stage_names), method_name=method
            )
            for method in method_names
        }
        for method, additions in (required_tools_by_method or {}).items():
            if method not in method_environments:
                continue
            spec = method_environments[method]
            method_environments[method] = spec.model_copy(
                update={
                    "required_tools": list(
                        dict.fromkeys([*spec.required_tools, *map(str, additions)])
                    )
                }
            )
        # Only Assembly Review consumes the BUSCO registry and NCBI snapshots.
        databases = (
            resolver.databases
            if selected_stage_scope is None
            or "assembly_review" in selected_stage_scope
            or any(name.startswith("assembly_review.") for name in method_names)
            else None
        )
    except (FileNotFoundError, OSError, ValueError, TypeError) as exc:
        raise DependencySnapshotError(
            f"could not capture dependency configuration from {source}: {exc}"
        ) from exc

    all_specs = [
        ("default", default_environment),
        *[(f"stage:{name}", spec) for name, spec in stage_environments.items()],
        *[(f"method:{name}", spec) for name, spec in method_environments.items()],
    ]
    should_probe_environments = (
        preflight_runner is not None
        if probe_environments is None
        else probe_environments
    )
    environment_preflight = (
        _capture_environment_preflight(all_specs, runner=preflight_runner)
        if should_probe_environments
        else {}
    )
    package_names = sorted(
        {
            package.name
            for _spec_name, spec in all_specs
            for package in resolver.packages_for_spec(spec)
        }
    )
    selected_packages = {name: resolver.packages[name] for name in package_names}
    package_results = {
        name: package_preflight(package) for name, package in selected_packages.items()
    }
    ncbi_manifest_sha256s = _capture_ncbi_manifest_sha256s(databases)
    return DependencySnapshot(
        captured_at=datetime.now(timezone.utc).isoformat(),
        config=DependencyConfigIdentity(
            source_path=str(source),
            sha256=config_sha256 or sha256_file(source),
        ),
        runtime=capture_runtime_provenance(),
        selected_methods=selected_method_scope or [],
        default_environment=default_environment,
        stage_environments=stage_environments,
        method_environments=method_environments,
        packages=selected_packages,
        databases=databases,
        ncbi_manifest_sha256s=ncbi_manifest_sha256s,
        environment_preflight=environment_preflight,
        package_preflight=package_results,
    )


def capture_runtime_provenance() -> RuntimeProvenance:
    """Capture the code/package identity without making it an execution input."""

    try:
        installed = installed_version("gene-agent")
    except PackageNotFoundError:
        installed = None
    source_root = Path(__file__).resolve().parents[2]
    revision: str | None = None
    dirty: bool | None = None
    try:
        if not (source_root / ".git").exists():
            raise FileNotFoundError("installed package has no source checkout")
        revision_result = subprocess.run(
            ["git", "-C", str(source_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
        revision = revision_result.stdout.strip() or None
        status_result = subprocess.run(
            [
                "git",
                "-C",
                str(source_root),
                "status",
                "--porcelain",
                "--untracked-files=normal",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
        dirty = bool(status_result.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return RuntimeProvenance(
        source_version=__version__,
        installed_version=installed,
        git_revision=revision,
        git_dirty=dirty,
    )


def _capture_ncbi_manifest_sha256s(
    databases: DatabaseRegistry | None,
) -> dict[str, str]:
    if databases is None:
        return {}
    from app.reference.ncbi import (
        discover_reference_snapshots,
        reference_snapshot_sha256,
    )

    hashes: dict[str, str] = {}
    try:
        references = discover_reference_snapshots(databases.ncbi.reference_dir)
    except (OSError, TypeError, ValueError):
        return hashes
    for name, reference in references.items():
        try:
            hashes[name] = reference_snapshot_sha256(reference)
        except (OSError, TypeError, ValueError):
            continue
    return hashes


def dependency_snapshot_bytes(snapshot: DependencySnapshot) -> bytes:
    """Return the canonical JSON bytes stored by the freeze transaction."""

    return (
        json.dumps(
            snapshot.model_dump(mode="json"),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")


def load_dependency_snapshot(
    path: str | Path,
    *,
    expected_sha256: str | None = None,
) -> DependencySnapshot:
    """Load a dependency snapshot without consulting the active configuration."""

    snapshot_path = Path(path)
    try:
        raw_bytes = snapshot_path.read_bytes()
    except OSError as exc:
        raise DependencySnapshotError(
            f"dependency manifest is not readable: {snapshot_path}: {exc}"
        ) from exc
    actual_sha256 = _sha256_bytes(raw_bytes)
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        raise DependencySnapshotError(
            "dependency manifest hash does not match frozen input marker: "
            f"{snapshot_path}"
        )
    try:
        raw = json.loads(raw_bytes)
    except json.JSONDecodeError as exc:
        raise DependencySnapshotError(
            f"dependency manifest is not valid JSON: {snapshot_path}: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise DependencySnapshotError("dependency manifest root must be an object")
    try:
        return DependencySnapshot.model_validate(raw)
    except ValidationError as exc:
        raise DependencySnapshotError(
            f"dependency manifest failed validation: {exc}"
        ) from exc


def load_frozen_dependency_resolver(
    data_dir: str | Path,
) -> FrozenDependencyResolver:
    """Return a resolver after verifying the run's frozen input commit marker."""

    paths = SessionPaths.from_run_dir(data_dir)
    # Import lazily to keep the freeze transaction's storage/execution boundary
    # acyclic at module import time.
    from app.storage.frozen_inputs import validate_frozen_inputs

    frozen = validate_frozen_inputs(paths)
    expected = frozen.file_sha256("dependency_manifest")
    snapshot = load_dependency_snapshot(
        paths.dependency_manifest_path,
        expected_sha256=expected,
    )
    return FrozenDependencyResolver(snapshot)


def _snapshot_names(
    raw_value: object,
    requested: Iterable[str] | None,
) -> list[str]:
    if raw_value is None:
        available: set[str] = set()
    elif isinstance(raw_value, Mapping):
        available = {str(name) for name in raw_value}
    else:
        raise DependencySnapshotError("config section must be a mapping")
    if requested is None:
        return sorted(available)
    return sorted(available.intersection(str(value) for value in requested))


def _snapshot_method_names(
    raw_value: object,
    *,
    requested: Iterable[str] | None,
    stage_scope: list[str] | None,
) -> list[str]:
    if requested is None:
        return _snapshot_names(raw_value, None)
    if raw_value is None:
        available: set[str] = set()
    elif isinstance(raw_value, Mapping):
        available = {str(name) for name in raw_value}
    else:
        raise DependencySnapshotError("config methods must be a mapping")

    requested_names = {str(value) for value in requested}
    closure = available.intersection(requested_names)
    # A canonical method may intentionally inherit its tools from a stage-level
    # env mapping. It still needs an explicit method snapshot so committed runs
    # can request that exact identity without falling back at runtime.
    from app.configuration import load_descriptor_registry

    registry = load_descriptor_registry()
    closure.update(requested_names.intersection(registry.methods))
    if stage_scope:
        planner_methods = {
            method
            for stage in stage_scope
            for method in (registry.by_stage.get(stage) or [])
        }
        explicitly_scoped_stages = {
            method.split(".", 1)[0] for method in requested_names
        }
        closure.update(
            method
            for method in available
            if method.split(".", 1)[0] in stage_scope
            and (
                method.split(".", 1)[0] not in explicitly_scoped_stages
                or method not in planner_methods
            )
        )
    return sorted(closure)


def _stage_for_method(method_name: str, configured_stages: list[str]) -> str:
    """Choose a stable stage fallback for a method-only config entry.

    Most method ids are ``<stage>.<family>.<name>``.  When that convention does
    not identify a configured stage, ``EnvResolver`` will correctly fall back to
    the default after consulting the method override, so a synthetic stage is
    sufficient and avoids filename/path guessing.
    """

    candidate = method_name.split(".", 1)[0]
    return candidate if candidate in configured_stages else "__frozen_method__"


def _capture_environment_preflight(
    specs: Iterable[tuple[str, EnvSpec]],
    *,
    runner: Callable[..., Any] | None,
) -> dict[str, PreflightResult]:
    cached: dict[str, PreflightResult] = {}
    result: dict[str, PreflightResult] = {}
    for name, spec in specs:
        identity = json.dumps(spec.model_dump(mode="json"), sort_keys=True)
        if identity not in cached:
            cached[identity] = preflight(spec, runner=runner)
        result[name] = cached[identity]
    return result


def _sha256_bytes(value: bytes) -> str:
    from hashlib import sha256

    return sha256(value).hexdigest()
