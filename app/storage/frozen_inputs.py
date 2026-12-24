"""Create-only freeze transaction for immutable workflow inputs.

Intake owns mutable drafts.  Execution owns an immutable manifest, run config,
and machine-dependency snapshot committed together by ``frozen_inputs.json``.
The marker is deliberately written last: without it, a partial set of control
files is not executable and must be repaired explicitly rather than overwritten.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.domains.assembly.selection import (
    PLATFORMS_BY_SHARED_READ_TYPE,
    NormalizedReadType,
    compatible_methods,
    default_primary_method,
    input_exclusions,
    method_input_error,
    normalize_read_type,
)
from app.domains.read_inputs import depth_mapping_preset
from app.integrity import sha256_file, validate_sha256
from app.schemas.manifest import (
    AssetEntryInference,
    Compression,
    Format,
    InputAssetSpec,
    InputManifest,
    Layout,
    Platform,
    validate_manifest,
)
from app.schemas.run_config import (
    RunConfig,
    canonicalize_run_config_paths,
)
from app.schemas.survey import NON_DIPLOID_SIZE_REQUIRED, survey_ploidy
from app.storage.paths import SessionPaths, ensure_run_layout, validate_session_id

FROZEN_INPUTS_SCHEMA_VERSION = 1
INPUT_MANIFEST_SCHEMA_VERSION = 1
RUN_CONFIG_SCHEMA_VERSION = 2

_FILE_KEYS = ("input_manifest", "run_config", "dependency_manifest")
_FILE_NAMES = {
    "input_manifest": "input_manifest.yaml",
    "run_config": "run_config.json",
    "dependency_manifest": "dependency_manifest.json",
}
_FILE_SCHEMA_VERSIONS = {
    "input_manifest": INPUT_MANIFEST_SCHEMA_VERSION,
    "run_config": RUN_CONFIG_SCHEMA_VERSION,
    "dependency_manifest": 2,
}


class FrozenInputError(ValueError):
    """Base error for frozen input creation or verification."""


class FrozenInputConflictError(FrozenInputError):
    """Raised when an existing frozen session is asked to change inputs."""


class FrozenInputIntegrityError(FrozenInputError):
    """Raised when the marker or one committed file is missing or changed."""


class FrozenInputValidationError(FrozenInputError):
    """Raised when a draft cannot become a valid frozen input contract."""


class FrozenExecutionActiveError(FrozenInputError):
    """Raised when another process owns the frozen execution lock."""


class FrozenExecutionRecoveryError(FrozenInputError):
    """Raised when partial execution has no resumable checkpoint."""


class FrozenInputFile(BaseModel):
    """Integrity metadata for one canonical control input."""

    model_config = ConfigDict(extra="forbid")

    path_ref: str
    sha256: str
    size_bytes: int = Field(ge=0)
    schema_version: int = Field(ge=1)

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str) -> str:
        return validate_sha256(value)


class FrozenInputsMarker(BaseModel):
    """Commit marker which makes a session eligible for execution."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = FROZEN_INPUTS_SCHEMA_VERSION
    session_id: str
    parent_session_id: str | None = None
    frozen_at: str
    files: dict[str, FrozenInputFile]

    @field_validator("schema_version")
    @classmethod
    def _validate_schema_version(cls, value: int) -> int:
        if value != FROZEN_INPUTS_SCHEMA_VERSION:
            raise ValueError(
                "unsupported frozen input marker schema "
                f"{value!r}; expected {FROZEN_INPUTS_SCHEMA_VERSION}"
            )
        return value


@dataclass(frozen=True)
class FrozenInputBundle:
    """Verified immutable control inputs ready for an executor to consume."""

    paths: SessionPaths
    marker: FrozenInputsMarker
    manifest: InputManifest
    run_config: RunConfig
    declarations: CanonicalInputDeclarations
    model_binding_sha256: str | None = None

    def file_sha256(self, key: str) -> str:
        try:
            return self.marker.files[key].sha256
        except KeyError as exc:
            raise FrozenInputIntegrityError(
                f"frozen input marker is missing {key!r}"
            ) from exc


@dataclass(frozen=True)
class ReadDeclarationSource:
    """One control-file field declaring a registered long-read path."""

    declaration_source: Literal["manifest", "run_config"]
    declaration_field: str
    declared_path: str


@dataclass(frozen=True)
class RegisteredReadDeclaration:
    """Canonical per-file facts shared by freeze validation and Inventory."""

    path: str
    asset_type: Literal["raw_long_reads", "clean_long_reads"]
    platform: Platform
    format: Format
    compression: Compression
    layout: Layout
    size_bytes: int | None
    sample_id: str | None
    metadata: dict[str, Any]
    manifest_entry_ordinal: int | None
    path_ordinal: int | None
    platform_resolution_source: str
    sources: tuple[ReadDeclarationSource, ...]


@dataclass(frozen=True)
class CanonicalInputDeclarations:
    """One canonical manifest plus its merged run-config read declarations."""

    manifest: InputManifest
    manifest_report: dict[str, Any]
    read_declarations: tuple[RegisteredReadDeclaration, ...]

    @property
    def primary_reads(self) -> tuple[RegisteredReadDeclaration, ...]:
        from app.stages.resource_resolution import preferred_records
        from app.stages.resource_specs import LONG_READS_SPEC

        return tuple(preferred_records(list(self.read_declarations), LONG_READS_SPEC))

    def depth_input_error(self) -> str | None:
        if not self.primary_reads:
            return "registered assembly read_depth requires registered long reads"
        try:
            for platform in {r.platform for r in self.primary_reads}:
                depth_mapping_preset(platform)
        except ValueError as error:
            return str(error)
        return None

    def assembly_read_type(self, config: RunConfig) -> NormalizedReadType | None:
        route = config.assembly.assembly_route if config.assembly else None
        shared = config.shared_parameters
        platforms = {r.platform for r in self.primary_reads}
        platform = next(iter(platforms)) if len(platforms) == 1 else None
        if platform == "unknown" and shared:
            platform = shared.platform
        return normalize_read_type(route) or normalize_read_type(
            shared.read_type if shared else None,
            platform=platform,
        )

    def exclusions(self, run_dir: str | None = None) -> dict[str, dict[str, str]]:
        return input_exclusions(
            ((r.platform, r.format, r.path) for r in self.primary_reads),
            run_dir=run_dir,
        )


@dataclass(frozen=True)
class PreparedSessionInputs:
    """Validated canonical inputs ready for a later create-only freeze.

    Preparation deliberately has no ``SessionPaths`` argument and never
    creates directories or control files.
    """

    manifest: InputManifest
    run_config: RunConfig
    declarations: CanonicalInputDeclarations

    def assembly_options(self, run_dir: str) -> list[str]:
        """Only a confirmed input group can constrain startup readiness."""
        config = self.run_config
        if not config.any_occurrence_allows_local_execution("assembly"):
            return []
        read_type = self.declarations.assembly_read_type(config)
        if not read_type:
            return []
        if (
            config.assembly
            and config.assembly.method_route_advisor == "deterministic_baseline"
        ):
            return [default_primary_method(read_type)]
        inputs = config.assembly.hifiasm_inputs if config.assembly else None
        return compatible_methods(
            read_type,
            joint=bool(inputs and inputs.joint),
            exclusions=self.declarations.exclusions(run_dir),
        )


def canonicalize_input_declarations(
    manifest: InputManifest,
    run_config: RunConfig,
) -> CanonicalInputDeclarations:
    """Merge manifest and supported run-config reads without inventing identities.

    The manifest remains the schema authority for manifest-owned assets.  The
    run config may add an Assembly HiFi selection and explicit T2T read inputs.
    Compatible aliases reuse the manifest path; conflicting platform claims and
    duplicate canonical paths within one run-config field fail the returned
    validation report.
    """

    canonical_manifest = manifest.model_copy(deep=True)
    shared_platform = (
        run_config.shared_parameters.platform
        if run_config.shared_parameters is not None
        else None
    )
    shared_platform_entry = _apply_shared_long_read_platform(
        canonical_manifest,
        shared_platform,
    )
    report = validate_manifest(canonical_manifest)
    errors = [
        str(error)
        for error in report["errors"]
        if not _is_manifest_platform_relation_error(str(error))
    ]
    warnings = [
        str(warning)
        for warning in report["warnings"]
        if not _is_manifest_unknown_platform_warning(str(warning))
    ]
    inferred = [AssetEntryInference.model_validate(item) for item in report["inferred"]]

    manifest_owners: dict[str, tuple[int, int, str]] = {}
    declarations: dict[str, dict[str, Any]] = {}
    for entry in inferred:
        entry_ordinal = entry.manifest_entry_ordinal
        asset = canonical_manifest.assets[entry_ordinal]
        for path_ordinal, fact in enumerate(entry.path_facts):
            canonical_path = fact.canonical_path
            manifest_owners[canonical_path] = (
                entry_ordinal,
                path_ordinal,
                str(asset.asset_type),
            )
            if asset.asset_type not in {"raw_long_reads", "clean_long_reads"}:
                continue
            platform_source = (
                "shared_parameters.platform"
                if shared_platform_entry == entry_ordinal
                else fact.platform_resolution_source
            )
            declarations[canonical_path] = {
                "path": canonical_path,
                "asset_type": asset.asset_type,
                "platform": fact.platform,
                "format": fact.format,
                "compression": fact.compression,
                "layout": entry.inferred_layout,
                "size_bytes": fact.size_bytes,
                "sample_id": asset.sample_id or canonical_manifest.sample_id,
                "metadata": dict(asset.metadata),
                "manifest_entry_ordinal": entry_ordinal,
                "path_ordinal": path_ordinal,
                "platform_resolution_source": platform_source,
                "sources": [
                    ReadDeclarationSource(
                        declaration_source="manifest",
                        declaration_field=(
                            f"assets[{entry_ordinal}].paths[{path_ordinal}]"
                        ),
                        declared_path=fact.declared_path,
                    )
                ],
            }

    run_declarations: list[tuple[str, Platform, str, str]] = []
    if run_config.assembly and run_config.assembly.hifi_reads_ref:
        run_declarations.append(
            (
                run_config.assembly.hifi_reads_ref,
                "pacbio_hifi",
                "assembly.hifi_reads_ref",
                "assembly.hifi_reads_ref",
            )
        )
    if run_config.t2t:
        run_declarations.extend(
            (
                item.path,
                item.platform,
                f"t2t.read_inputs[{index}].path",
                "t2t.read_inputs",
            )
            for index, item in enumerate(run_config.t2t.read_inputs)
        )

    seen_by_field: set[tuple[str, str]] = set()
    for (
        declared_path,
        declared_platform,
        declaration_field,
        source_group,
    ) in run_declarations:
        path = Path(declared_path).expanduser()
        if not path.is_absolute():
            errors.append(
                f"run-config {declaration_field} is not canonical absolute: "
                f"{declared_path}"
            )
            continue
        canonical_path = str(path.resolve(strict=False))
        source_key = (source_group, canonical_path)
        if source_key in seen_by_field:
            errors.append(
                f"run-config {source_group} repeats canonical path {canonical_path}"
            )
            continue
        seen_by_field.add(source_key)

        owner = manifest_owners.get(canonical_path)
        if owner is not None and owner[2] not in {
            "raw_long_reads",
            "clean_long_reads",
        }:
            errors.append(
                f"run-config {declaration_field} collides with manifest "
                f"{owner[2]} path {canonical_path}"
            )
            continue

        source = ReadDeclarationSource(
            declaration_source="run_config",
            declaration_field=declaration_field,
            declared_path=declared_path,
        )
        existing = declarations.get(canonical_path)
        if existing is not None:
            existing_platform = str(existing["platform"])
            if existing_platform not in {"unknown", declared_platform}:
                errors.append(
                    f"conflicting read platforms for {canonical_path}: "
                    f"{existing_platform} vs {declared_platform} from "
                    f"{declaration_field}"
                )
                continue
            if existing_platform == "unknown":
                existing["platform"] = declared_platform
                existing["platform_resolution_source"] = declaration_field
            existing["sources"].append(source)
            continue

        synthetic_manifest = InputManifest(
            session_id=canonical_manifest.session_id,
            sample_id=canonical_manifest.sample_id,
            assets=[
                InputAssetSpec(
                    asset_type="raw_long_reads",
                    paths=[canonical_path],
                    platform=declared_platform,
                )
            ],
        )
        synthetic_report = validate_manifest(synthetic_manifest)
        errors.extend(
            f"{declaration_field}: {error}" for error in synthetic_report["errors"]
        )
        warnings.extend(
            f"{declaration_field}: {warning}"
            for warning in synthetic_report["warnings"]
        )
        synthetic_entry = AssetEntryInference.model_validate(
            synthetic_report["inferred"][0]
        )
        fact = synthetic_entry.path_facts[0]
        declarations[canonical_path] = {
            "path": canonical_path,
            "asset_type": "raw_long_reads",
            "platform": declared_platform,
            "format": fact.format,
            "compression": fact.compression,
            "layout": synthetic_entry.inferred_layout,
            "size_bytes": fact.size_bytes,
            "sample_id": canonical_manifest.sample_id,
            "metadata": {},
            "manifest_entry_ordinal": None,
            "path_ordinal": None,
            "platform_resolution_source": declaration_field,
            "sources": [source],
        }

    for entry_ordinal, asset in enumerate(canonical_manifest.assets):
        if asset.asset_type not in {"raw_long_reads", "clean_long_reads"}:
            continue
        entry_declarations = [
            declaration
            for declaration in declarations.values()
            if declaration["manifest_entry_ordinal"] == entry_ordinal
        ]
        platforms = {str(declaration["platform"]) for declaration in entry_declarations}
        if len(platforms) > 1:
            errors.append(
                f"{asset.asset_type}: one manifest entry resolves to conflicting "
                f"platforms {sorted(platforms)}; split platforms into separate "
                "entries"
            )
        if asset.asset_type == "raw_long_reads" and "unknown" in platforms:
            warnings.append(f"{asset.asset_type}: platform unknown for {asset.paths}")

    declaration_groups = {
        (
            "manifest",
            declaration["manifest_entry_ordinal"],
        )
        if declaration["manifest_entry_ordinal"] is not None
        else ("run_config", declaration["path"])
        for declaration in declarations.values()
    }
    if len(declaration_groups) > 1:
        unresolved_groups = {
            (
                "manifest",
                declaration["manifest_entry_ordinal"],
            )
            if declaration["manifest_entry_ordinal"] is not None
            else ("run_config", declaration["path"])
            for declaration in declarations.values()
            if declaration["platform"] == "unknown"
        }
        if unresolved_groups:
            unresolved = [
                str(declaration["path"])
                for declaration in declarations.values()
                if declaration["platform"] == "unknown"
            ]
            errors.append(
                "mixed_long_read_platform_unresolved: explicit platform required "
                f"for {unresolved}"
            )

    merged_report = {
        **report,
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
    }
    return CanonicalInputDeclarations(
        manifest=canonical_manifest,
        manifest_report=merged_report,
        read_declarations=tuple(
            RegisteredReadDeclaration(
                path=str(item["path"]),
                asset_type=item["asset_type"],
                platform=item["platform"],
                format=item["format"],
                compression=item["compression"],
                layout=item["layout"],
                size_bytes=item["size_bytes"],
                sample_id=item["sample_id"],
                metadata=dict(item["metadata"]),
                manifest_entry_ordinal=item["manifest_entry_ordinal"],
                path_ordinal=item["path_ordinal"],
                platform_resolution_source=str(item["platform_resolution_source"]),
                sources=tuple(item["sources"]),
            )
            for item in declarations.values()
        ),
    )


def _is_manifest_platform_relation_error(message: str) -> bool:
    return message.startswith("mixed_long_read_platform_unresolved:") or (
        message.startswith(("raw_long_reads:", "clean_long_reads:"))
        and "one manifest entry resolves to conflicting platforms" in message
    )


def _is_manifest_unknown_platform_warning(message: str) -> bool:
    return message.startswith("raw_long_reads: platform unknown for ")


def _apply_shared_long_read_platform(
    manifest: InputManifest,
    platform: Platform | None,
) -> int | None:
    """Apply one shared hint only to one unresolved manifest read group."""

    if platform in {None, "unknown"}:
        return None
    long_read_entries = [
        (index, asset)
        for index, asset in enumerate(manifest.assets)
        if asset.asset_type in {"raw_long_reads", "clean_long_reads"}
    ]
    if len(long_read_entries) != 1:
        return None
    entry_ordinal, asset = long_read_entries[0]
    if asset.platform != "unknown":
        return None
    asset.platform = platform
    return entry_ordinal


def prepare_session_inputs(
    *,
    manifest_draft: str | Path | InputManifest | Mapping[str, Any],
    run_config_draft: str | Path | RunConfig | Mapping[str, Any],
) -> PreparedSessionInputs:
    """Validate and canonicalize drafts without creating any run-owned path."""

    try:
        manifest = _load_manifest_draft(manifest_draft)
        validate_session_id(manifest.session_id)
        run_config = _load_run_config_draft(run_config_draft)
        declarations = canonicalize_input_declarations(manifest, run_config)
        if not declarations.manifest_report["valid"]:
            raise FrozenInputValidationError(
                "input declarations cannot be frozen: "
                + "; ".join(declarations.manifest_report["errors"])
            )
        manifest = declarations.manifest
        _validate_new_survey_submission(declarations, run_config)
        _validate_input_contracts(declarations, run_config)
        _validate_new_submission(declarations, run_config)
    except FrozenInputValidationError:
        raise
    except (ValueError, RuntimeError) as exc:
        raise FrozenInputValidationError(
            f"input preparation failed validation: {exc}"
        ) from exc

    return PreparedSessionInputs(
        manifest=manifest,
        run_config=run_config,
        declarations=declarations,
    )


def freeze_session_inputs(
    paths: SessionPaths,
    *,
    manifest_draft: str | Path | InputManifest | Mapping[str, Any] | None = None,
    run_config_draft: str | Path | RunConfig | Mapping[str, Any] | None = None,
    prepared_inputs: PreparedSessionInputs | None = None,
    config_path: str | Path | None = None,
    parent_session_id: str | None = None,
    selected_methods: Mapping[str, str | Sequence[str]] | None = None,
    preflight_runner: Any | None = None,
    probe_environments: bool | None = None,
) -> FrozenInputBundle:
    """Validate and commit one run's execution inputs exactly once.

    Supply either raw manifest/run-config drafts or a prepared input bundle,
    but never both.  Raw drafts are prepared before layout creation; file-based
    drafts have their relative paths resolved once against their own directory.
    In-memory drafts must already use absolute paths, preventing accidental
    dependence on the process working directory.

    Repeating the same freeze returns the already verified bundle.  Any partial
    publication, a changed draft, a changed parent identity, or a tampered
    frozen file fails closed and never overwrites historical control files.
    """

    raw_mode = manifest_draft is not None or run_config_draft is not None
    if prepared_inputs is not None:
        if raw_mode:
            raise FrozenInputValidationError(
                "freeze_session_inputs accepts either prepared_inputs or raw drafts"
            )
        prepared = prepare_session_inputs(
            manifest_draft=prepared_inputs.manifest,
            run_config_draft=prepared_inputs.run_config,
        )
    elif manifest_draft is not None and run_config_draft is not None:
        prepared = prepare_session_inputs(
            manifest_draft=manifest_draft,
            run_config_draft=run_config_draft,
        )
    else:
        raise FrozenInputValidationError(
            "freeze_session_inputs requires prepared_inputs or both raw drafts"
        )

    if prepared.manifest.session_id != paths.session_id:
        raise FrozenInputValidationError(
            "prepared manifest session_id does not match its run directory"
        )
    _validate_parent_session_id(paths, parent_session_id)
    manifest = prepared.manifest
    run_config = prepared.run_config
    dependency_stages, dependency_methods = _dependency_scope(
        run_config,
        selected_methods=selected_methods,
    )
    manifest_bytes = _manifest_bytes(manifest)
    run_config_bytes = _run_config_bytes(run_config)

    # Keep the create-only freeze lock outside ``data_root``.  Creating
    # ``control/`` or ``runs/<session>/`` before validation would make an
    # invalid request mutate the data layout and look like an unmarked legacy
    # run.
    lock_path = (
        paths.data_root.parent
        / f".{paths.data_root.name}.{paths.session_id}.frozen-inputs.lock"
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            if paths.frozen_inputs_path.exists():
                bundle = validate_frozen_inputs(paths)
                _verify_idempotent_request(
                    bundle,
                    manifest_bytes=manifest_bytes,
                    run_config_bytes=run_config_bytes,
                    parent_session_id=parent_session_id,
                    selected_methods=dependency_methods,
                )
                return bundle

            partial = _partial_freeze_paths(paths)
            if partial:
                raise FrozenInputIntegrityError(
                    "refusing to overwrite incomplete frozen input transaction: "
                    + ", ".join(str(path) for path in partial)
                )

            # Load the active config once, under the freeze lock.  Database
            # readiness and dependency capture must use this same resolver;
            # otherwise envs.yaml can change between two independent reads.
            from app.execution.database_resolution import validate_review_databases
            from app.execution.env_resolver import EnvResolver

            try:
                resolver = EnvResolver(config_path)
                validate_review_databases(
                    run_config,
                    resolver,
                    species_name=_manifest_species_name(manifest),
                )
            except (FileNotFoundError, OSError, TypeError, ValueError) as exc:
                raise FrozenInputValidationError(
                    f"host database contract is not ready: {exc}"
                ) from exc
            ensure_run_layout(paths)

            # Kept inside the lock so a successful freeze binds the exact
            # dependency snapshot used to calculate the commit marker.
            from app.execution.dependency_snapshot import (
                capture_dependency_snapshot,
                dependency_snapshot_bytes,
            )
            from app.execution.method_capabilities import required_tools_by_method
            from app.execution.run_readiness import run_requires_llm
            from app.llm.config import model_binding_sha256

            dependency_snapshot = capture_dependency_snapshot(
                config_path=config_path,
                stages=dependency_stages,
                methods=dependency_methods,
                preflight_runner=preflight_runner,
                probe_environments=probe_environments,
                resolver=resolver,
                required_tools_by_method=required_tools_by_method(run_config),
            )
            if run_requires_llm(run_config):
                dependency_snapshot.model_binding_sha256 = model_binding_sha256()
            dependency_bytes = dependency_snapshot_bytes(dependency_snapshot)
            marker = _build_marker(
                paths,
                parent_session_id=parent_session_id,
                input_manifest_bytes=manifest_bytes,
                run_config_bytes=run_config_bytes,
                dependency_manifest_bytes=dependency_bytes,
            )
            _publish_freeze_transaction(
                paths,
                {
                    "input_manifest": manifest_bytes,
                    "run_config": run_config_bytes,
                    "dependency_manifest": dependency_bytes,
                    "frozen_inputs": _marker_bytes(marker),
                },
            )
            return validate_frozen_inputs(paths)
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def read_frozen_manifest(
    paths: SessionPaths,
) -> tuple[FrozenInputsMarker, InputManifest]:
    """Verify only the committed manifest for clients that need input identities."""
    marker = _load_marker(paths)
    if marker.session_id != paths.session_id:
        raise FrozenInputIntegrityError(
            "frozen input marker session_id does not match its run directory"
        )
    if set(marker.files) != set(_FILE_KEYS):
        raise FrozenInputIntegrityError(
            "frozen input marker must contain exactly " + ", ".join(_FILE_KEYS)
        )

    _verify_frozen_file(paths, marker, "input_manifest")

    manifest = _load_frozen_manifest(paths.input_manifest_path)
    if manifest.session_id != paths.session_id:
        raise FrozenInputIntegrityError(
            "frozen input manifest session_id does not match its run directory"
        )
    return marker, manifest


def validate_frozen_inputs(
    paths: SessionPaths, *, for_execution: bool = False
) -> FrozenInputBundle:
    """Verify a complete frozen input transaction without mutating it."""

    marker, manifest = read_frozen_manifest(paths)
    for key in _FILE_KEYS:
        if key != "input_manifest":
            _verify_frozen_file(paths, marker, key)
    run_config = _load_frozen_run_config(paths.run_config_path)
    declarations = canonicalize_input_declarations(manifest, run_config)
    if not declarations.manifest_report["valid"]:
        raise FrozenInputIntegrityError(
            "frozen manifest/run-config declarations are invalid: "
            + "; ".join(declarations.manifest_report["errors"])
        )
    if declarations.manifest != manifest:
        raise FrozenInputIntegrityError(
            "frozen manifest does not contain the canonical shared platform"
        )
    try:
        _validate_input_contracts(declarations, run_config)
    except (FrozenInputValidationError, ValueError) as exc:
        raise FrozenInputIntegrityError(
            f"frozen manifest/run-config biological validation is invalid: {exc}"
        ) from exc

    # Parse the dependency manifest using its own strict schema.  The local
    # import keeps storage usable without importing execution during module load.
    from app.execution.dependency_snapshot import load_dependency_snapshot

    try:
        snapshot = load_dependency_snapshot(
            paths.dependency_manifest_path,
            expected_sha256=marker.files["dependency_manifest"].sha256,
        )
    except ValueError as exc:
        raise FrozenInputIntegrityError(
            f"frozen dependency manifest is invalid: {exc}"
        ) from exc
    if for_execution and snapshot.model_binding_sha256:
        from app.llm.config import model_binding_sha256

        if snapshot.model_binding_sha256 != model_binding_sha256():
            raise FrozenInputConflictError(
                "Model binding changed. Restore the original provider, model, "
                "endpoint and credential availability before continuing this session."
            )
    return FrozenInputBundle(
        paths=paths,
        marker=marker,
        manifest=manifest,
        run_config=run_config,
        declarations=declarations,
        model_binding_sha256=snapshot.model_binding_sha256,
    )


def has_frozen_input_contract(paths: SessionPaths) -> bool:
    """Whether any transaction-owned frozen-control file is present.

    ``run_config.json`` alone is not a commit signal. If any unique transaction
    file exists, the executor validates the complete marker and fails closed on
    an interrupted or tampered freeze.
    """

    return any(
        path.exists()
        for path in (
            paths.input_manifest_path,
            paths.dependency_manifest_path,
            paths.frozen_inputs_path,
        )
    )


@dataclass
class FrozenExecutionLease:
    """In-memory proof that one session's execution lock is currently held."""

    session_id: str
    run_dir: Path
    active: bool = False

    def __post_init__(self) -> None:
        self.run_dir = self.run_dir.expanduser().resolve(strict=False)

    def require_active(self, paths: SessionPaths) -> None:
        """Fail unless this live lease belongs to ``paths``."""

        if not self.active:
            raise ValueError("frozen execution lease is inactive")
        if (
            self.session_id != paths.session_id
            or self.run_dir != paths.run_dir.expanduser().resolve(strict=False)
        ):
            raise ValueError(
                "frozen execution lease does not match the requested "
                "session/run directory"
            )


@contextmanager
def frozen_execution_lock(paths: SessionPaths) -> Iterator[FrozenExecutionLease]:
    """Own one complete frozen execution attempt or fail immediately."""

    paths.control_dir.mkdir(parents=True, exist_ok=True)
    with paths.execution_lock_path.open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise FrozenExecutionActiveError(
                f"session {paths.session_id} is already executing"
            ) from exc
        lease = FrozenExecutionLease(
            session_id=paths.session_id,
            run_dir=paths.run_dir,
            active=True,
        )
        try:
            yield lease
        finally:
            lease.active = False
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def frozen_execution_lock_held(paths: SessionPaths) -> bool:
    """Return whether another open file description owns execution."""

    lock_path = paths.execution_lock_path
    if not lock_path.exists():
        return False
    try:
        with lock_path.open("rb") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False
    except FileNotFoundError:
        return False


def frozen_execution_progress(
    paths: SessionPaths,
) -> Literal["fresh", "checkpoint", "partial"]:
    """Classify durable execution evidence without consulting mutable inputs."""

    checkpoint_path = paths.checkpoint_db_path
    if checkpoint_path.exists():
        try:
            connection = sqlite3.connect(
                f"file:{checkpoint_path}?mode=ro",
                uri=True,
            )
            try:
                table = connection.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'checkpoints'"
                ).fetchone()
                if table is not None:
                    checkpoint = connection.execute(
                        "SELECT 1 FROM checkpoints WHERE thread_id = ? LIMIT 1",
                        (paths.session_id,),
                    ).fetchone()
                    if checkpoint is not None:
                        return "checkpoint"
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise FrozenExecutionRecoveryError(
                f"checkpoint database is unreadable: {checkpoint_path}: {exc}"
            ) from exc
        return "partial"

    for evidence_path in (
        paths.ledger_events_path,
        paths.artifact_index_path,
        paths.report_path("current_status.json"),
        paths.report_path("session_summary.json"),
    ):
        try:
            if evidence_path.is_file() and evidence_path.stat().st_size > 0:
                return "partial"
        except OSError as exc:
            raise FrozenExecutionRecoveryError(
                f"execution evidence is unreadable: {evidence_path}: {exc}"
            ) from exc
    return "fresh"


def _dependency_scope(
    run_config: RunConfig,
    *,
    selected_methods: Mapping[str, str | Sequence[str]] | None,
) -> tuple[list[str], list[str]]:
    # The frozen RunConfig is the sole workflow-plan authority.  Environment
    # resolution needs only the distinct stage types represented by that plan,
    # so repeated occurrences are intentionally deduplicated here and nowhere
    # in runtime routing.
    stages = list(
        dict.fromkeys(str(stage) for stage in run_config.requested_stage_names())
    )
    methods: list[str] = []
    for stage, selected in (selected_methods or {}).items():
        normalized_stage = str(stage).strip()
        if normalized_stage not in stages:
            raise FrozenInputValidationError(
                f"selected methods reference an unselected stage: {stage}"
            )
        values = [selected] if isinstance(selected, str) else list(selected)
        for method in values:
            normalized = str(method).strip()
            if not normalized:
                raise FrozenInputValidationError(
                    f"selected methods for {stage} contain an empty method"
                )
            if not normalized.startswith(f"{normalized_stage}."):
                raise FrozenInputValidationError(
                    f"selected method {normalized!r} does not belong to "
                    f"stage {normalized_stage!r}"
                )
            if normalized not in methods:
                methods.append(normalized)
    # Fixed-stage defaults are system-owned, so callers must not have to copy
    # them into ``selected_methods`` merely to obtain a complete dependency
    # snapshot. Keep accepting the explicit mapping as a migration/input
    # validation seam, then union the canonical local closure derived from the
    # RunConfig and descriptor registry.
    from app.execution.run_readiness import effective_method_closure

    for method_names in effective_method_closure(
        run_config,
        selected_methods=selected_methods,
    ).values():
        for method in method_names:
            if method not in methods:
                methods.append(method)
    if run_config.any_occurrence_allows_local_execution("assembly"):
        from app.execution.run_readiness import assembly_candidate_method_scope

        # Deferred Assembly needs a complete immutable dependency snapshot so
        # the later recommendation never consults live envs.yaml. This is
        # capture scope only, not startup readiness or execution consent.
        for method in assembly_candidate_method_scope():
            if method not in methods:
                methods.append(method)
    return stages, methods


def _validate_parent_session_id(
    paths: SessionPaths, parent_session_id: str | None
) -> None:
    if parent_session_id is None:
        return
    if parent_session_id == paths.session_id:
        raise FrozenInputValidationError(
            "parent_session_id must differ from session_id"
        )
    try:
        SessionPaths(paths.data_root, parent_session_id)
    except ValueError as exc:
        raise FrozenInputValidationError(
            f"invalid parent_session_id: {parent_session_id!r}"
        ) from exc


def _load_manifest_draft(
    source: str | Path | InputManifest | Mapping[str, Any],
) -> InputManifest:
    payload, source_dir = _load_yaml_draft(source, label="manifest draft")
    try:
        manifest = InputManifest.model_validate(payload)
    except ValidationError as exc:
        raise FrozenInputValidationError(
            f"manifest draft failed validation: {exc}"
        ) from exc
    normalized_assets: list[dict[str, Any]] = []
    for asset in manifest.assets:
        asset_payload = asset.model_dump(mode="json")
        if asset.paired_reads:
            normalized_pairs = [
                {
                    "r1": _normalize_draft_path(
                        pair.r1,
                        source_dir,
                        field="manifest paired-read R1 path",
                    ),
                    "r2": _normalize_draft_path(
                        pair.r2,
                        source_dir,
                        field="manifest paired-read R2 path",
                    ),
                }
                for pair in asset.paired_reads
            ]
            # ``paired_reads`` is the source of truth for Hi-C pairing.  Keep
            # the compatibility ``paths`` projection in exactly the same order.
            asset_payload["paired_reads"] = normalized_pairs
            asset_payload["paths"] = [
                path for pair in normalized_pairs for path in (pair["r1"], pair["r2"])
            ]
        else:
            asset_payload["paths"] = [
                _normalize_draft_path(path, source_dir, field="manifest asset path")
                for path in asset.paths
            ]
        normalized_assets.append(asset_payload)
    try:
        manifest = InputManifest.model_validate(
            {**manifest.model_dump(mode="json"), "assets": normalized_assets}
        )
    except ValidationError as exc:
        raise FrozenInputValidationError(
            f"normalized manifest draft failed validation: {exc}"
        ) from exc
    return manifest


def _load_run_config_draft(
    source: str | Path | RunConfig | Mapping[str, Any],
) -> RunConfig:
    """Load and canonicalize the strict frozen RunConfig draft."""

    payload, source_dir = _load_json_draft(source, label="run-config draft")
    try:
        RunConfig.model_validate(payload)
        normalized = canonicalize_run_config_paths(
            payload,
            source_dir=source_dir,
        )
        return RunConfig.model_validate(normalized)
    except (ValidationError, ValueError) as exc:
        raise FrozenInputValidationError(
            f"run-config draft failed validation: {exc}"
        ) from exc


def _manifest_species_name(manifest: InputManifest) -> str | None:
    from app.reference.ncbi import species_name_from_metadata

    return species_name_from_metadata(manifest.user_metadata)


def _validate_review_input_contract(
    manifest: InputManifest,
    run_config: RunConfig,
) -> None:
    if "assembly_review" not in run_config.requested_stage_names():
        return
    species_name = _manifest_species_name(manifest)
    if species_name is None:
        raise FrozenInputValidationError(
            "assembly_review requires input_manifest.user_metadata.target_species "
            "to contain an NCBI Latin scientific name"
        )
    configured_species = None
    if (
        run_config.shared_parameters is not None
        and run_config.shared_parameters.species_facts is not None
    ):
        configured_species = run_config.shared_parameters.species_facts.scientific_name
    if configured_species is not None and configured_species != species_name:
        raise FrozenInputValidationError(
            "shared_parameters.species_facts.scientific_name conflicts with "
            "input_manifest.user_metadata.target_species"
        )


def _validate_input_contracts(
    declarations: CanonicalInputDeclarations, config: RunConfig
) -> None:
    manifest = declarations.manifest
    reads = declarations.primary_reads
    _validate_review_input_contract(manifest, config)
    _validate_assembly_input_contract(manifest, config, reads)
    _validate_workflow_input_contract(manifest, config, reads)


def _validate_new_survey_submission(
    declarations: CanonicalInputDeclarations, config: RunConfig
) -> None:
    """Reject unsupported GenomeScope 1 choices before generic stage checks."""
    local_step = next(
        (
            index
            for index, step in enumerate(config.requested_stages, start=1)
            if step.stage == "genome_survey" and step.allow_local_execution
        ),
        None,
    )
    if local_step is None:
        return
    ploidy = survey_ploidy(config.shared_parameters)
    if ploidy != 2:
        if declarations.manifest.genome_size_estimate is None:
            raise FrozenInputValidationError(NON_DIPLOID_SIZE_REQUIRED)
        return
    if config.genome_survey and config.genome_survey.survey_parameters:
        return
    from app.stages.resource_specs import SHORT_READS_SPEC

    has_survey_reads = bool(
        declarations.primary_reads
        or any(
            asset.asset_type in SHORT_READS_SPEC.asset_types
            and asset.metadata.get("intake_role")
            not in {"trio_maternal_reads", "trio_paternal_reads"}
            for asset in declarations.manifest.assets
        )
    )
    if has_survey_reads:
        raise FrozenInputValidationError(
            f"step-{local_step:03d}-genome_survey requires "
            "genome_survey.survey_parameters for configured local Survey execution "
            "on diploid reads"
        )


def _validate_new_submission(
    declarations: CanonicalInputDeclarations, config: RunConfig
) -> None:
    """Reject impossible new choices without reclassifying old runs as corrupt."""
    dedup = config.assembly_dedup
    if dedup and dedup.requires_read_depth:
        for step in config.requested_stages:
            if step.stage == "assembly":
                break  # Generated assemblies bind their own primary members.
            if step.stage == "assembly_dedup" and step.allow_local_execution:
                if reason := declarations.depth_input_error():
                    raise FrozenInputValidationError(reason)
                break
    if not config.any_occurrence_allows_local_execution("assembly"):
        return
    assembly = config.assembly
    reads = declarations.primary_reads
    platforms = {r.platform for r in reads}
    read_type = declarations.assembly_read_type(config)
    if (
        read_type
        and platforms - {"unknown"}
        and (PLATFORMS_BY_SHARED_READ_TYPE[read_type].isdisjoint(platforms))
    ):
        raise FrozenInputValidationError("No registered reads for the assembly route")
    inputs = assembly.hifiasm_inputs if assembly else None
    if inputs and inputs.joint:
        if inputs.ultralong_ont_reads_ref and not set(
            inputs.ultralong_ont_reads_ref
        ) <= {r.path for r in reads if r.platform == "ont"}:
            raise FrozenInputValidationError(
                "ultralong_ont_reads_ref must select registered ONT members"
            )
        if read_type not in {None, "pacbio_hifi"} or (
            "pacbio_hifi" not in platforms
            and not (platforms == {"unknown"} and read_type == "pacbio_hifi")
        ):
            raise FrozenInputValidationError(
                "Hifiasm joint assembly requires child HiFi reads"
            )
    fixed = assembly and assembly.method_route_advisor == "deterministic_baseline"
    if not read_type:
        if fixed:
            raise FrozenInputValidationError(
                "Deterministic assembly requires a known read type"
            )
        return
    exclusions = declarations.exclusions()
    for method in compatible_methods(read_type, joint=bool(inputs and inputs.joint)):
        reason = method_input_error(method, read_type, exclusions=exclusions)
        if reason and fixed and method == default_primary_method(read_type):
            raise FrozenInputValidationError(reason)
        if reason:
            declarations.manifest_report["warnings"].append(f"{method}: {reason}")


def _validate_workflow_input_contract(
    manifest: InputManifest,
    run_config: RunConfig,
    read_declarations: Sequence[RegisteredReadDeclaration],
) -> None:
    """Reject impossible input chains, without predicting conditional outputs.

    Read processing preserves input families; only an executed Assembly can
    introduce an assembly. Other assembly handoffs consume an existing one.
    Content-dependent requirements (e.g. reads for closing actual N gaps) stay
    with the stage that inspects the materialized input.
    """
    from app.stages.resource_specs import (
        ASSEMBLY_SPEC,
        HIC_READS_SPEC,
        LONG_READS_SPEC,
        SHORT_READS_SPEC,
    )
    from app.workflow import analyze_assembly_sequence

    assets = [
        asset
        for asset in manifest.assets
        if asset.metadata.get("intake_role")
        not in {"trio_maternal_reads", "trio_paternal_reads"}
    ]
    available = {
        spec.resource_type: [a for a in assets if a.asset_type in spec.asset_types]
        for spec in (ASSEMBLY_SPEC, LONG_READS_SPEC, SHORT_READS_SPEC, HIC_READS_SPEC)
    }
    long_read_platforms = {read.platform for read in read_declarations}
    # Pair requirements apply to the family selected by the runtime resolver.
    for group in SHORT_READS_SPEC.asset_type_priority_groups:
        preferred = [a for a in available["short_reads"] if a.asset_type in group]
        if preferred:
            available["short_reads"] = preferred
            break
    has_assembly = bool(available["assembly"])
    explicit_size = manifest.genome_size_estimate
    has_size = explicit_size is not None
    bindings = analyze_assembly_sequence(run_config.requested_stage_names())
    finishing_platforms = {
        "gapcloser": (
            run_config.gapcloser.read_platform if run_config.gapcloser else None
        ),
        "base_polish": (
            run_config.base_polish.read_platform if run_config.base_polish else None
        ),
    }
    for index, request in enumerate(run_config.requested_stages, start=1):
        stage = request.stage

        def require(present: bool, description: str) -> None:
            if not present:
                raise FrozenInputValidationError(
                    f"step-{index:03d}-{stage} requires {description}"
                )

        if index in bindings:
            require(
                has_assembly, "an input assembly or a prior locally executed Assembly"
            )
        selected_platform = finishing_platforms.get(stage)
        if request.allow_local_execution and selected_platform is not None:
            require(
                selected_platform in long_read_platforms,
                f"registered {selected_platform} long reads for its configured route",
            )
        if stage == "assembly":
            if request.allow_local_execution:
                require(bool(available["long_reads"]), "offspring long reads")
                require(
                    has_size,
                    "input_manifest.genome_size_estimate "
                    "or a prior locally executed Genome Survey occurrence",
                )
            # A non-executed Assembly cannot provide the occurrence-specific
            # handoff, even if Inventory registered a different assembly.
            has_assembly = request.allow_local_execution
        elif stage == "read_qc":
            require(
                bool(available["long_reads"])
                or any(
                    available[family] and all(a.paired_reads for a in available[family])
                    for family in ("short_reads", "hic_reads")
                ),
                "offspring long reads or paired short/Hi-C reads",
            )
            config = run_config.read_qc
            if config and request.allow_local_execution:
                for family in ("short_reads", "hic_reads"):
                    if getattr(config, family) is not None:
                        require(
                            bool(available[family])
                            and all(a.paired_reads for a in available[family]),
                            f"explicit paired {family} for fastp",
                        )
        elif stage == "genome_survey":
            can_measure = (
                request.allow_local_execution
                and bool(available["short_reads"] or available["long_reads"])
                and run_config.genome_survey is not None
                and run_config.genome_survey.survey_parameters is not None
            )
            require(
                explicit_size is not None or can_measure,
                "offspring genomic reads and configured local Survey execution, "
                "or an explicit genome size",
            )
            has_size = explicit_size is not None or can_measure
        elif stage == "hic_scaffolding":
            require(
                bool(available["hic_reads"])
                and all(a.paired_reads for a in available["hic_reads"]),
                "explicit paired Hi-C reads",
            )
        elif (
            stage == "base_polish"
            and request.allow_local_execution
            and selected_platform is None
        ):
            require(bool(available["long_reads"]), "offspring long reads for polishing")


def _validate_assembly_input_contract(
    manifest: InputManifest,
    run_config: RunConfig,
    read_declarations: Sequence[RegisteredReadDeclaration],
) -> None:
    """Cross-validate explicit Assembly input selectors before freezing."""

    assembly = run_config.assembly
    if assembly is None:
        return
    _validate_trio_parent_roles(manifest, assembly)
    if not run_config.any_occurrence_allows_local_execution("assembly"):
        return
    shared_read_type = (
        run_config.shared_parameters.read_type
        if run_config.shared_parameters is not None
        else None
    )
    registered_platforms = {
        declaration.platform
        for declaration in read_declarations
        if declaration.platform != "unknown"
    }
    if shared_read_type is not None and len(registered_platforms) == 1:
        registered_platform = next(iter(registered_platforms))
        if registered_platform not in PLATFORMS_BY_SHARED_READ_TYPE[shared_read_type]:
            raise FrozenInputValidationError(
                "shared_parameters.read_type conflicts with the registered "
                f"long-read platform: {shared_read_type!r} versus "
                f"{registered_platform!r}"
            )
    hifi_paths = {
        declaration.path
        for declaration in read_declarations
        if declaration.platform == "pacbio_hifi"
    }
    paired_entries = [
        asset
        for asset in manifest.assets
        if asset.paired_reads and asset.asset_type == "hic_reads_registered"
    ]
    if assembly.hifi_reads_ref:
        selected = str(Path(assembly.hifi_reads_ref).resolve(strict=False))
        if selected not in hifi_paths:
            raise FrozenInputValidationError(
                "assembly.hifi_reads_ref must select a registered HiFi member"
            )
    hifiasm_inputs = assembly.hifiasm_inputs
    if hifiasm_inputs and hifiasm_inputs.hic_reads_ref:
        for ref in hifiasm_inputs.hic_reads_ref:
            selected = str(Path(ref).resolve(strict=False))
            matching_entries = [
                asset
                for asset in paired_entries
                if selected
                in {str(Path(path).resolve(strict=False)) for path in asset.paths}
            ]
            if len(matching_entries) != 1:
                raise FrozenInputValidationError(
                    "assembly.hifiasm_inputs.hic_reads_ref must select exactly "
                    "one registered paired-read group of type hic_reads_registered"
                )


def _validate_trio_parent_roles(
    manifest: InputManifest,
    assembly: Any,
) -> None:
    """Require Trio selectors to resolve to explicitly role-tagged assets.

    Parent reads stay registered for the Trio execution path, but they are not
    ordinary offspring short-read resources.  Keeping this check at the freeze
    boundary prevents an untyped or cross-wired path from entering the graph.
    """

    hifiasm_inputs = assembly.hifiasm_inputs
    if hifiasm_inputs is None or not hifiasm_inputs.trio_enabled:
        return

    role_paths: dict[str, set[str]] = {
        "trio_maternal_reads": set(),
        "trio_paternal_reads": set(),
    }
    for asset in manifest.assets:
        role = asset.metadata.get("intake_role")
        if role not in role_paths:
            continue
        role_paths[role].update(
            str(Path(path).expanduser().resolve(strict=False)) for path in asset.paths
        )

    for field_name, role in (
        ("trio_maternal_reads_ref", "trio_maternal_reads"),
        ("trio_paternal_reads_ref", "trio_paternal_reads"),
    ):
        refs = getattr(hifiasm_inputs, field_name)
        # Keep both parent identities explicit at the immutable input boundary.
        if not refs:
            raise FrozenInputValidationError(
                "Trio hifiasm inputs require explicit maternal and paternal "
                "role references"
            )
        for ref in refs:
            selected = str(Path(ref).expanduser().resolve(strict=False))
            if selected not in role_paths[role]:
                raise FrozenInputValidationError(
                    f"assembly.hifiasm_inputs.{field_name} must select a "
                    f"registered asset tagged metadata.intake_role="
                    f"{role!r}: {selected}"
                )


def _load_yaml_draft(
    source: str | Path | InputManifest | Mapping[str, Any], *, label: str
) -> tuple[dict[str, Any], Path | None]:
    if isinstance(source, InputManifest):
        return source.model_dump(mode="json"), None
    if isinstance(source, Mapping):
        return dict(source), None
    source_path = Path(source).expanduser().resolve(strict=False)
    try:
        payload = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise FrozenInputValidationError(f"{label} is not readable: {exc}") from exc
    if not isinstance(payload, dict):
        raise FrozenInputValidationError(f"{label} root must be a mapping")
    return payload, source_path.parent


def _load_json_draft(
    source: str | Path | RunConfig | Mapping[str, Any], *, label: str
) -> tuple[dict[str, Any], Path | None]:
    if isinstance(source, RunConfig):
        return source.model_dump(mode="json", exclude_none=True), None
    if isinstance(source, Mapping):
        return dict(source), None
    source_path = Path(source).expanduser().resolve(strict=False)
    try:
        payload = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FrozenInputValidationError(
            f"{label} is not readable JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise FrozenInputValidationError(f"{label} root must be an object")
    return payload, source_path.parent


def _normalize_draft_path(
    path_value: str, source_dir: Path | None, *, field: str
) -> str:
    path = Path(path_value).expanduser()
    if path.is_absolute():
        return str(path.resolve(strict=False))
    if source_dir is None:
        raise FrozenInputValidationError(
            f"{field} must be absolute when freezing an in-memory draft: {path_value}"
        )
    return str((source_dir / path).resolve(strict=False))


def _manifest_bytes(manifest: InputManifest) -> bytes:
    return yaml.safe_dump(
        manifest.model_dump(mode="json", exclude_none=True),
        sort_keys=False,
        allow_unicode=True,
    ).encode("utf-8")


def _run_config_bytes(run_config: RunConfig) -> bytes:
    return (
        json.dumps(
            run_config.model_dump(mode="json", exclude_none=True),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")


def _build_marker(
    paths: SessionPaths,
    *,
    parent_session_id: str | None,
    input_manifest_bytes: bytes,
    run_config_bytes: bytes,
    dependency_manifest_bytes: bytes,
) -> FrozenInputsMarker:
    values = {
        "input_manifest": input_manifest_bytes,
        "run_config": run_config_bytes,
        "dependency_manifest": dependency_manifest_bytes,
    }
    files = {
        key: FrozenInputFile(
            path_ref=paths.to_ref(_path_for_key(paths, key)),
            sha256=_sha256_bytes(content),
            size_bytes=len(content),
            schema_version=_FILE_SCHEMA_VERSIONS[key],
        )
        for key, content in values.items()
    }
    return FrozenInputsMarker(
        session_id=paths.session_id,
        parent_session_id=parent_session_id,
        frozen_at=datetime.now(timezone.utc).isoformat(),
        files=files,
    )


def _marker_bytes(marker: FrozenInputsMarker) -> bytes:
    return (
        json.dumps(
            marker.model_dump(mode="json"),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")


def _publish_freeze_transaction(
    paths: SessionPaths, payloads: dict[str, bytes]
) -> None:
    temp_dir = Path(tempfile.mkdtemp(prefix=".freeze-inputs-", dir=paths.control_dir))
    try:
        staged = {
            key: _stage_bytes(
                temp_dir / _FILE_NAMES.get(key, "frozen_inputs.json"), value
            )
            for key, value in payloads.items()
        }
        for key in _FILE_KEYS:
            _publish_staged_create_only(staged[key], _path_for_key(paths, key))
        _fsync_directory(paths.control_dir)
        _publish_staged_create_only(staged["frozen_inputs"], paths.frozen_inputs_path)
        _fsync_directory(paths.control_dir)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def _stage_bytes(path: Path, content: bytes) -> Path:
    with path.open("xb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    return path


def _publish_staged_create_only(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
    except FileExistsError as exc:
        raise FrozenInputConflictError(
            f"frozen input destination already exists: {destination}"
        ) from exc


def _fsync_directory(directory: Path) -> None:
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _verify_idempotent_request(
    bundle: FrozenInputBundle,
    *,
    manifest_bytes: bytes,
    run_config_bytes: bytes,
    parent_session_id: str | None,
    selected_methods: Sequence[str],
) -> None:
    if bundle.marker.parent_session_id != parent_session_id:
        raise FrozenInputConflictError(
            "frozen session parent_session_id differs from this freeze request"
        )
    expected = {
        "input_manifest": manifest_bytes,
        "run_config": run_config_bytes,
    }
    for key, content in expected.items():
        if bundle.file_sha256(key) != _sha256_bytes(content):
            raise FrozenInputConflictError(
                f"frozen session {key} differs from this freeze request"
            )

    from app.execution.dependency_snapshot import load_dependency_snapshot

    snapshot = load_dependency_snapshot(
        bundle.paths.dependency_manifest_path,
        expected_sha256=bundle.file_sha256("dependency_manifest"),
    )
    if snapshot.selected_methods != sorted(selected_methods):
        raise FrozenInputConflictError(
            "frozen session selected methods differ from this freeze request"
        )


def _partial_freeze_paths(paths: SessionPaths) -> list[Path]:
    return [
        path
        for path in (
            paths.input_manifest_path,
            paths.run_config_path,
            paths.dependency_manifest_path,
            paths.frozen_inputs_path,
        )
        if path.exists()
    ]


def _load_marker(paths: SessionPaths) -> FrozenInputsMarker:
    try:
        raw = json.loads(paths.frozen_inputs_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise FrozenInputIntegrityError(
            f"frozen input marker is missing: {paths.frozen_inputs_path}"
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise FrozenInputIntegrityError(
            f"frozen input marker is invalid: {paths.frozen_inputs_path}: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise FrozenInputIntegrityError("frozen input marker root must be an object")
    try:
        return FrozenInputsMarker.model_validate(raw)
    except ValidationError as exc:
        raise FrozenInputIntegrityError(
            f"frozen input marker failed validation: {exc}"
        ) from exc


def _verify_frozen_file(
    paths: SessionPaths, marker: FrozenInputsMarker, key: str
) -> None:
    metadata = marker.files[key]
    expected_path = _path_for_key(paths, key)
    expected_ref = paths.to_ref(expected_path)
    if metadata.path_ref != expected_ref:
        raise FrozenInputIntegrityError(
            f"frozen marker {key} path_ref is not canonical: {metadata.path_ref!r}"
        )
    if metadata.schema_version != _FILE_SCHEMA_VERSIONS[key]:
        raise FrozenInputIntegrityError(
            f"frozen marker {key} has unsupported schema version "
            f"{metadata.schema_version!r}"
        )
    if not expected_path.is_file() or expected_path.is_symlink():
        raise FrozenInputIntegrityError(
            f"frozen input file is missing: {expected_path}"
        )
    if sha256_file(expected_path) != metadata.sha256:
        raise FrozenInputIntegrityError(f"frozen input hash mismatch: {expected_path}")
    if expected_path.stat().st_size != metadata.size_bytes:
        raise FrozenInputIntegrityError(f"frozen input size mismatch: {expected_path}")


def _load_frozen_manifest(path: Path) -> InputManifest:
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise FrozenInputIntegrityError(
            f"frozen manifest is unreadable: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise FrozenInputIntegrityError("frozen manifest root must be a mapping")
    try:
        return InputManifest.model_validate(payload)
    except ValidationError as exc:
        raise FrozenInputIntegrityError(
            f"frozen manifest failed validation: {exc}"
        ) from exc


def _load_frozen_run_config(path: Path) -> RunConfig:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FrozenInputIntegrityError(
            f"frozen run config is unreadable JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise FrozenInputIntegrityError("frozen run config root must be an object")
    try:
        return RunConfig.model_validate(payload)
    except ValidationError as exc:
        raise FrozenInputIntegrityError(
            f"frozen run config failed validation: {exc}"
        ) from exc


def _path_for_key(paths: SessionPaths, key: str) -> Path:
    if key == "input_manifest":
        return paths.input_manifest_path
    if key == "run_config":
        return paths.run_config_path
    if key == "dependency_manifest":
        return paths.dependency_manifest_path
    raise KeyError(key)


def _sha256_bytes(content: bytes) -> str:
    return sha256(content).hexdigest()
