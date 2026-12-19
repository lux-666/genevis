"""Unified session-summary projection from ledger v2 and the artifact index."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.control.inspection import inspect_session
from app.control.workflow_plan import workflow_steps_from_run_config
from app.domains.assembly.attribution import attribution_markdown, branch_evidence
from app.domains.assembly.quality import quality_markdown
from app.reports._projection import atomic_write_text, source_watermark
from app.reports.review_report import _pending_review_requests
from app.review.records import counts_by_origin
from app.schemas.artifacts import ASSEMBLY_REVIEW_PACKET
from app.storage.artifacts import read_artifact_records
from app.storage.frozen_inputs import validate_frozen_inputs
from app.storage.ledger import (
    Ledger,
    project_attempt_terminal_events,
    project_stage_terminal_events,
)
from app.storage.paths import SessionPaths

# Stable stage-status vocabulary. Keep this small and durable; the trace
# JSON and any downstream tooling depend on these exact strings.
STAGE_STATUS_EXECUTED = "executed"
STAGE_STATUS_PLANNED_ONLY = "planned_only"
STAGE_STATUS_BLOCKED_HUMAN = "blocked_human"
STAGE_STATUS_FAILED = "failed"
STAGE_STATUS_COMPLETED = "completed"
STAGE_STATUS_SKIPPED = "skipped"
STAGE_STATUS_NO_EVIDENCE = "no_durable_evidence"

# Durable-record gap vocabulary. Each gap names a fact the trace could not
# reconstruct and why, so operators do not mistake "unavailable" for "absent".
GAP_UNAVAILABLE = "unavailable"  # no durable record carries this fact

SESSION_SUMMARY_JSON_FILENAME = "session_summary.json"
SESSION_SUMMARY_MARKDOWN_FILENAME = "session_summary.md"

# Artifact types that are workflow plumbing, not operator-facing evidence.
_NOISE_ARTIFACT_TYPES = frozenset({"command.stdout", "command.stderr"})
# Artifact-type prefixes the operator should open first, in priority order.
_OPEN_FIRST_PREFIXES = ("assembly_review.",)
# Terminal traces accept only references emitted by an explicit successful
# publication, registration, review, or completed-stage semantic boundary.
# Generic and failure diagnostics can carry refs for recovery, but never prove
# that an indexed artifact belongs in the terminal evidence projection.
_ARTIFACT_PROVING_EVENT_TYPES = frozenset(
    {
        "artifact_registered",
        "assets_registered",
        "attempt_succeeded",
        "review_requested",
        "review_decision",
        "review_applied",
        "registered_assembly_candidate_bound",
        "resource_delivered",
        "stage_completed",
    }
)
ArtifactIdentity = tuple[str, str, str, int, str]


def build_session_trace(data_dir: str | Path, session_id: str) -> dict[str, Any]:
    """Reconstruct the structured session-summary model from durable facts."""

    paths = SessionPaths.from_run_dir(data_dir)
    paths.require_session_id(session_id)
    ledger = Ledger(paths.run_dir)
    session = ledger.read_session(session_id)
    events = ledger.read_events(session_id)
    authoritative_events, post_terminal_events, canonical_terminal = (
        _authoritative_event_boundary(ledger, session_id, events)
    )
    artifacts = _authoritative_artifacts(
        read_artifact_records(paths.run_dir, session_id),
        authoritative_events,
        canonical_terminal,
    )
    summary = inspect_session(session_id, paths.run_dir)
    review_occurrences = _authoritative_review_occurrences(
        summary.get("review_occurrences") or [],
        canonical_terminal,
    )
    verified_decision_sequences = {
        occurrence.get("decision_sequence")
        for occurrence in review_occurrences
        if occurrence.get("integrity_error") is None
        and type(occurrence.get("decision_sequence")) is int
    }

    raw_decisions = [
        event
        for event in authoritative_events
        if event.get("event_type") == "review_decision"
    ]
    decisions = [
        event
        for event in raw_decisions
        if _event_sequence(event) in verified_decision_sequences
    ]
    stages = _build_stage_records(
        paths,
        authoritative_events,
        artifacts,
        summary,
        review_occurrences,
    )
    gaps = _build_gaps(
        session,
        authoritative_events,
        raw_decisions,
        decisions,
        review_occurrences,
        summary,
    )
    route = _route_records(authoritative_events)
    # Attempt outcomes, method dispositions, and failure rows are all business
    # facts.  They must share the session-terminal boundary: a retry appended
    # after ``session_terminal`` is diagnostic history, not a new method result.
    _canonical_attempts, attempt_terminal_integrity = project_attempt_terminal_events(
        authoritative_events
    )
    observed_path = [
        record["stage"] for record in route if record["event_type"] == "stage_entered"
    ]
    if not observed_path:
        observed_path = [
            stage["stage"]
            for stage in stages
            if stage["status"] != STAGE_STATUS_NO_EVIDENCE
        ]

    trace: dict[str, Any] = {
        "schema_version": 4,
        "report_type": "session_summary",
        "session_id": session_id,
        "session_found": session is not None,
        "source_watermark": source_watermark(paths, ledger),
        "input_manifest_ref": (session or {}).get("input_manifest_ref"),
        "created_at": (session or {}).get("created_at"),
        "supervision_state": summary.get("supervision_state"),
        "checkpoint_persistence": summary.get("checkpoint_persistence"),
        "durable_resume_available": summary.get("durable_resume_available"),
        "final_or_current_stage": _final_or_current_stage(stages, summary),
        "route": route,
        "stage_path_observed": observed_path,
        "stages": stages,
        "assembly_attribution": branch_evidence(
            artifacts,
            [
                {**item, "review_step_id": artifact.get("workflow_step_id")}
                for artifact in artifacts
                if artifact["artifact_type"] == ASSEMBLY_REVIEW_PACKET
                for item in artifact.get("provenance", {}).get("review_coverage", [])
            ],
            delivery=summary.get("final_assembly"),
        ),
        "quality_observations": [
            item for stage in stages for item in stage.get("quality_observations", [])
        ],
        "decisions": [_decision_record(decision) for decision in decisions],
        "decisions_by_origin": counts_by_origin(decisions),
        "pending_review_requests": _pending_review_requests(review_occurrences),
        "open_first": _open_first_artifacts(artifacts),
        "failures": _failures(authoritative_events),
        "blocked": _blocked_summary(summary),
        "next_action": summary.get("next_action"),
        "ledger_event_count": len(events),
        "authoritative_ledger_event_count": len(authoritative_events),
        "terminal_integrity": _terminal_integrity_diagnostic(
            canonical_terminal,
            post_terminal_events,
            summary.get("terminal_integrity"),
        ),
        "stage_terminal_integrity": summary.get("stage_terminal_integrity") or [],
        "attempt_terminal_integrity": attempt_terminal_integrity,
        "artifact_count": len(artifacts),
        "gaps": gaps,
    }
    if session is None:
        trace["error"] = "session_not_found"
    return trace


def _authoritative_event_boundary(
    ledger: Ledger,
    session_id: str,
    events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Split business facts from immutable-history terminal diagnostics."""

    terminal_read = ledger.read_canonical_terminal(session_id)
    canonical_terminal = (
        terminal_read.get("canonical") if terminal_read is not None else None
    )
    terminal_sequence = _event_sequence(canonical_terminal)
    if terminal_sequence is None:
        return list(events), [], canonical_terminal
    return (
        [
            event
            for event in events
            if (_event_sequence(event) or 0) <= terminal_sequence
        ],
        [
            event
            for event in events
            if (_event_sequence(event) or 0) > terminal_sequence
            and not _is_post_terminal_maintenance_event(event)
        ],
        canonical_terminal,
    )


def _authoritative_artifacts(
    artifacts: list[dict[str, Any]],
    authoritative_events: list[dict[str, Any]],
    canonical_terminal: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Keep terminal traces to index artifacts proven before the terminal.

    A v2 artifact index has no Ledger sequence, so its own order cannot prove
    whether an item predates a terminal. A complete artifact ref in a
    successful semantic event (including ``attempt_succeeded`` or
    ``artifact_registered``) is the causal link. Failed-attempt and failed-stage
    refs deliberately cannot prove an artifact: collection may leave those as
    index-only orphans. Report projections use their fixed report paths rather
    than this index, so there is deliberately no broad report-artifact exception.
    """

    if _event_sequence(canonical_terminal) is None:
        return list(artifacts)

    terminal_sequence = _event_sequence(canonical_terminal)
    assert terminal_sequence is not None

    proven_identities: set[ArtifactIdentity] = set()
    for event in authoritative_events:
        # The terminal row is a boundary, never publication evidence. A ref on
        # that row cannot establish when its indexed artifact was produced.
        event_sequence = _event_sequence(event)
        if event_sequence is None or event_sequence >= terminal_sequence:
            continue
        if event.get("event_type") not in _ARTIFACT_PROVING_EVENT_TYPES:
            continue
        for ref in event.get("refs") or []:
            identity = _complete_artifact_identity(ref)
            if identity is None:
                continue
            proven_identities.add(identity)

    return [
        artifact
        for artifact in artifacts
        if _complete_artifact_identity(artifact) in proven_identities
    ]


def _complete_artifact_identity(value: Any) -> ArtifactIdentity | None:
    """Return an index-joinable identity only for a complete ArtifactRef."""

    if not isinstance(value, dict):
        return None
    artifact_id = value.get("artifact_id")
    path_ref = value.get("path_ref")
    sha256 = value.get("sha256")
    size_bytes = value.get("size_bytes")
    artifact_type = value.get("artifact_type")
    if not (
        isinstance(artifact_id, str)
        and artifact_id
        and isinstance(path_ref, str)
        and path_ref
        and isinstance(sha256, str)
        and sha256
        and type(size_bytes) is int
        and size_bytes >= 0
        and isinstance(artifact_type, str)
        and artifact_type
    ):
        return None
    return artifact_id, path_ref, sha256, size_bytes, artifact_type


def _is_post_terminal_maintenance_event(event: dict[str, Any]) -> bool:
    """Accept only finalizer-shaped compaction facts after a terminal row."""

    event_type = event.get("event_type")
    if not isinstance(event_type, str):
        return False
    expected_key = {
        "terminal_compaction_completed": "terminal-compaction:completed",
        "terminal_compaction_skipped": "terminal-compaction:skipped",
    }.get(event_type)
    if expected_key is None or event.get("idempotency_key") != expected_key:
        return False
    if any(
        event.get(field) is not None
        for field in ("stage", "workflow_step_id", "subject_id")
    ):
        return False
    if event.get("refs") not in (None, []):
        return False
    summary = event.get("summary")
    if not isinstance(summary, dict):
        return False
    if event_type == "terminal_compaction_completed":
        return summary == {"checkpoint_count": 1}
    return (
        set(summary) == {"error"}
        and isinstance(summary["error"], str)
        and bool(summary["error"])
    )


def _authoritative_review_occurrences(
    occurrences: list[dict[str, Any]],
    canonical_terminal: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Exclude requests appended after the irreversible session outcome."""

    terminal_sequence = _event_sequence(canonical_terminal)
    if terminal_sequence is None:
        return list(occurrences)
    return [
        occurrence
        for occurrence in occurrences
        if (_event_sequence(occurrence, key="request_sequence") or 0)
        <= terminal_sequence
    ]


def _terminal_integrity_diagnostic(
    canonical_terminal: dict[str, Any] | None,
    post_terminal_events: list[dict[str, Any]],
    terminal_integrity: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Expose terminal-after rows without granting them projection authority."""

    if not post_terminal_events and terminal_integrity is None:
        return None
    diagnostic: dict[str, Any] = {
        "canonical_terminal_sequence": _event_sequence(canonical_terminal),
        "post_terminal_event_count": len(post_terminal_events),
    }
    if terminal_integrity is not None:
        diagnostic["terminal_history"] = terminal_integrity
    if post_terminal_events:
        diagnostic["post_terminal_events"] = [
            {
                "sequence": event.get("sequence"),
                "event_type": event.get("event_type"),
                "stage": event.get("stage"),
                "workflow_step_id": event.get("workflow_step_id"),
            }
            for event in post_terminal_events
        ]
    return diagnostic


def _build_stage_records(
    paths: SessionPaths,
    events: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
    summary: dict[str, Any],
    review_occurrences: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    steps = _workflow_steps_for_trace(paths, events, artifacts)
    methods_by_step = _methods_by_workflow_step(events)
    artifacts_by_step = _artifact_refs_by_workflow_step(artifacts)
    candidate_methods_by_step = _candidate_methods_by_workflow_step(artifacts)
    reviews_by_step = _review_events_by_workflow_step(events, review_occurrences)
    lifecycle_by_occurrence = _stage_lifecycle_by_workflow_step(events)
    blocked_step_id = _blocked_workflow_step_id(summary, events)
    failed_step_id = _failed_workflow_step_id(events, summary)

    quality_by_step: dict[str, list[dict[str, Any]]] = {}
    for artifact in artifacts:
        quality = artifact.get("provenance", {}).get("quality")
        if isinstance(quality, dict) and quality.get("stage") == artifact["stage"]:
            quality_by_step.setdefault(artifact.get("workflow_step_id", ""), []).append(
                quality
            )
    records: list[dict[str, Any]] = []
    for step in steps:
        step_id = step["step_id"]
        stage = step["stage"]
        methods = methods_by_step.get(step_id, [])
        stage_artifacts = artifacts_by_step.get(step_id, [])
        reviews = reviews_by_step.get(step_id, [])
        candidate_methods = candidate_methods_by_step.get(step_id, [])
        lifecycle = lifecycle_by_occurrence.get((step_id, stage))
        status = _stage_status(
            step_id,
            methods=methods,
            stage_artifacts=stage_artifacts,
            candidate_methods=candidate_methods,
            reviews=reviews,
            blocked_step_id=blocked_step_id,
            failed_step_id=failed_step_id,
            lifecycle=lifecycle,
        )
        record: dict[str, Any] = {
            "workflow_step_id": step_id,
            "stage": stage,
            "status": status,
            "methods": methods,
            "artifact_refs": _stage_artifacts_for_trace(stage_artifacts),
            "timing": _stage_timing(methods, reviews, lifecycle),
        }
        if step_id in quality_by_step:
            record["quality_observations"] = quality_by_step[step_id]
        if candidate_methods:
            record["candidate_methods"] = candidate_methods
        if reviews:
            record["reviews"] = reviews
        if lifecycle:
            record["lifecycle"] = lifecycle
        records.append(record)
    return records


def _workflow_steps_for_trace(
    paths: SessionPaths,
    events: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Load the frozen plan, falling back to occurrence-bearing durable facts.

    The frozen RunConfig is authoritative whenever it is available.  The
    fallback keeps trace inspection useful for partially migrated or damaged
    sessions without inventing a stage order from a global registry.
    """

    try:
        bundle = validate_frozen_inputs(paths)
        return [
            dict(step) for step in workflow_steps_from_run_config(bundle.run_config)
        ]
    except (OSError, ValueError, TypeError):
        pass

    steps: dict[str, dict[str, Any]] = {}
    conflicted_step_ids: set[str] = set()
    for record in [*events, *artifacts]:
        step_id = record.get("workflow_step_id")
        stage = record.get("stage")
        if not isinstance(step_id, str) or not step_id:
            continue
        if not isinstance(stage, str) or not stage:
            continue
        if step_id in conflicted_step_ids:
            continue
        existing = steps.get(step_id)
        if existing is None:
            steps[step_id] = {
                "step_id": step_id,
                "stage": stage,
                "allow_local_execution": False,
            }
        elif existing["stage"] != stage:
            # A conflicting durable occurrence cannot be safely projected.
            del steps[step_id]
            conflicted_step_ids.add(step_id)
    return [steps[step_id] for step_id in sorted(steps)]


def _methods_by_workflow_step(
    events: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Project attempt outcome and method disposition without conflating them.

    An occurrence-level delivery can succeed when its selected method was
    deliberately not run (for example Assembly Dedup pass-through).  Attempt
    terminals therefore remain attempt facts, while
    ``method_disposition_recorded`` is attached as an orthogonal immutable
    method fact.  The Ledger rejects conflicting typed writes; this projector
    additionally remains deterministic for corrupt duplicate rows by
    selecting the earliest sequenced disposition rather than letting the last
    row overwrite the result.
    """

    canonical_terminals, _diagnostics = project_attempt_terminal_events(events)
    attempts: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for event in events:
        event_type = event.get("event_type")
        if event_type not in {"attempt_started", "attempt_succeeded", "attempt_failed"}:
            continue
        attempt_id = (
            event.get("attempt_id")
            or f"{event.get('stage')}:{event.get('method_name')}"
        )
        record = attempts.get(attempt_id)
        if record is None:
            record = {
                "attempt_id": attempt_id,
                "workflow_step_id": event.get("workflow_step_id"),
                "stage": event.get("stage"),
                "method_name": event.get("method_name"),
                "outcome": "started",
                "started_at": None,
                "finished_at": None,
                "error": None,
                "return_code": None,
            }
            attempts[attempt_id] = record
            order.append(attempt_id)
        if event_type == "attempt_started":
            # A duplicate start must not overwrite the first immutable
            # attempt observation merely because it was appended later.
            if record["started_at"] is None:
                record["started_at"] = event.get("timestamp")

    # Canonical terminal selection is centralized in the Ledger projector.  Do
    # not mutate the outcome while scanning raw rows; that used to make the
    # final event in the file decide the reported method result.
    for attempt_id in order:
        record = attempts[attempt_id]
        terminal = canonical_terminals.get(attempt_id)
        if terminal is None:
            continue
        if terminal.get("event_type") == "attempt_succeeded":
            record["outcome"] = "succeeded"
            record["finished_at"] = terminal.get("timestamp")
        elif terminal.get("event_type") == "attempt_failed":
            record["outcome"] = "failed"
            record["finished_at"] = terminal.get("timestamp")
            record["error"] = _first_error_line(terminal.get("error"))
            record["return_code"] = terminal.get("return_code")

    dispositions: dict[tuple[str, str, str], dict[str, Any]] = {}
    for event in events:
        if event.get("event_type") != "method_disposition_recorded":
            continue
        step_id = event.get("workflow_step_id")
        stage = event.get("stage")
        method_name = event.get("method_name")
        if (
            not isinstance(step_id, str)
            or not step_id
            or not isinstance(stage, str)
            or not stage
            or not isinstance(method_name, str)
            or not method_name
        ):
            continue
        key = (step_id, stage, method_name)
        # Ledger sequence is the immutable causal order.  Preserve the first
        # observed row for duplicate/conflict tolerance.
        if key not in dispositions:
            dispositions[key] = event

    attempts_by_method: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for attempt_id in order:
        record = attempts[attempt_id]
        step_id = record.get("workflow_step_id")
        stage = record.get("stage")
        method_name = record.get("method_name")
        if (
            isinstance(step_id, str)
            and step_id
            and isinstance(stage, str)
            and stage
            and isinstance(method_name, str)
            and method_name
        ):
            attempts_by_method.setdefault((step_id, stage, method_name), []).append(
                record
            )

    disposition_only_records: list[tuple[int, dict[str, Any]]] = []
    for key, disposition_event in dispositions.items():
        disposition = disposition_event.get("disposition")
        if not isinstance(disposition, str) or not disposition:
            continue
        disposition_fields = {
            "disposition": disposition,
            "disposition_reason": disposition_event.get("reason"),
            "disposition_recorded_at": disposition_event.get("timestamp"),
        }
        records = attempts_by_method.get(key)
        if records:
            for record in records:
                record.update(disposition_fields)
            continue
        step_id, stage, method_name = key
        disposition_only_records.append(
            (
                _event_sequence(disposition_event) or 0,
                {
                    "attempt_id": None,
                    "workflow_step_id": step_id,
                    "stage": stage,
                    "method_name": method_name,
                    # No attempt occurred.  Keep that fact distinct from a
                    # skipped/completed disposition rather than fabricating an
                    # attempt outcome.
                    "outcome": "not_started",
                    "started_at": None,
                    "finished_at": None,
                    "error": None,
                    "return_code": None,
                    **disposition_fields,
                },
            )
        )

    by_step: dict[str, list[dict[str, Any]]] = {}
    for attempt_id in order:
        record = attempts[attempt_id]
        step_id = record.get("workflow_step_id")
        if isinstance(step_id, str) and step_id:
            by_step.setdefault(step_id, []).append(record)
    for _sequence, record in sorted(disposition_only_records, key=lambda item: item[0]):
        by_step.setdefault(record["workflow_step_id"], []).append(record)
    return by_step


def _artifact_refs_by_workflow_step(
    artifacts: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    by_step: dict[str, list[dict[str, Any]]] = {}
    for artifact in artifacts:
        artifact_type = str(artifact.get("artifact_type", ""))
        if artifact_type in _NOISE_ARTIFACT_TYPES:
            continue
        step_id = artifact.get("workflow_step_id")
        if not isinstance(step_id, str) or not step_id:
            continue
        by_step.setdefault(step_id, []).append(
            {
                "artifact_type": artifact_type,
                "method_name": artifact.get("method_id") or artifact.get("method_name"),
                "path_ref": artifact.get("path_ref") or artifact.get("file_path"),
            }
        )
    return by_step


def _stage_artifacts_for_trace(
    stage_artifacts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return list(stage_artifacts[:5])


def _candidate_methods_by_workflow_step(
    artifacts: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    by_step: dict[str, list[dict[str, Any]]] = {}
    for artifact in artifacts:
        if artifact.get("artifact_type") != "draft_assembly.candidate":
            continue
        step_id = artifact.get("workflow_step_id")
        if not isinstance(step_id, str) or not step_id:
            continue
        by_step.setdefault(step_id, []).append(
            {
                "method_name": artifact.get("method_id") or artifact.get("method_name"),
                "candidate_id": artifact.get("candidate_id"),
                "execution_enabled": (artifact.get("provenance") or {}).get(
                    "execution_enabled"
                ),
            }
        )
    return by_step


def _review_events_by_workflow_step(
    events: list[dict[str, Any]],
    review_occurrences: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Group full occurrence identities without stage/request-ID merging."""

    requests: dict[tuple[str, str, str], dict[str, Any]] = {}
    for occurrence in review_occurrences:
        step_id = occurrence.get("workflow_step_id")
        request_id = occurrence.get("review_request_id")
        request_hash = occurrence.get("request_hash")
        if not all(
            isinstance(value, str) and value
            for value in (step_id, request_id, request_hash)
        ):
            continue
        key = (str(step_id), str(request_id), str(request_hash))
        requests[key] = {
            key_name: occurrence.get(key_name)
            for key_name in (
                "workflow_step_id",
                "stage",
                "gate_id",
                "review_request_id",
                "request_hash",
                "reason",
                "review_request_artifact_ref",
                "status",
                "resolved",
                "resolution_basis",
                "integrity_error",
                "request_sequence",
                "decision_sequence",
                "applied_sequence",
                "application_ref",
                "application_id",
            )
            if occurrence.get(key_name) is not None
        }
        requests[key]["requested_at"] = occurrence.get("timestamp")

    for event in events:
        if event.get("event_type") not in {"review_decision", "review_applied"}:
            continue
        step_id = str(event.get("workflow_step_id") or "")
        request_id = str(
            event.get("review_request_id") or event.get("subject_id") or ""
        )
        request_hash = str(event.get("request_hash") or "")
        if not step_id or not request_id or not request_hash:
            continue
        entry = requests.get((step_id, request_id, request_hash))
        if entry is None:
            continue
        if event.get("event_type") == "review_applied":
            if entry.get("integrity_error") is not None or event.get(
                "application_id"
            ) != entry.get("application_id"):
                continue
            if _event_sequence(event) != entry.get("applied_sequence"):
                continue
            entry["applied_at"] = event.get("timestamp")
            entry["application_id"] = event.get("application_id")
            continue
        if _event_sequence(event) != entry.get("decision_sequence"):
            continue
        entry["decided_at"] = event.get("timestamp")
        entry["decision"] = event.get("decision")
        entry["decided_by"] = event.get("decided_by") or "human"
        entry["candidate_id"] = event.get("candidate_id")
        entry["method_name"] = event.get("method_name")
        entry["rationale_artifact_ref"] = event.get("rationale_artifact_ref")
        entry["decision_artifact_ref"] = event.get("artifact_ref")

    by_step: dict[str, list[dict[str, Any]]] = {}
    for (step_id, _request_id, _request_hash), entry in requests.items():
        by_step.setdefault(step_id, []).append(entry)
    for entries in by_step.values():
        entries.sort(key=lambda entry: int(entry.get("request_sequence") or 0))
    return by_step


def _stage_lifecycle_by_workflow_step(
    events: list[dict[str, Any]],
) -> dict[tuple[str, str], dict[str, Any]]:
    by_occurrence: dict[tuple[str, str], dict[str, Any]] = {}
    for event in events:
        if event.get("event_type") != "stage_entered":
            continue
        step_id = event.get("workflow_step_id")
        stage = event.get("stage")
        if not isinstance(step_id, str) or not step_id or not isinstance(stage, str):
            continue
        by_occurrence.setdefault((step_id, stage), {})["entered_at"] = event.get(
            "timestamp"
        )

    terminals, _diagnostics = project_stage_terminal_events(events)
    for occurrence, event in terminals.items():
        entry = by_occurrence.setdefault(occurrence, {})
        event_type = event.get("event_type")
        entry["terminal_event_type"] = event_type
        if event_type == "stage_failed":
            entry["failed_at"] = event.get("timestamp")
            entry["error"] = event.get("error")
        elif event_type == "stage_skipped":
            entry["skipped_at"] = event.get("timestamp")
            entry["skip_reason"] = event.get("reason")
        elif event_type == "stage_completed":
            entry["completed_at"] = event.get("timestamp")
    return by_occurrence


def _stage_status(
    workflow_step_id: str,
    *,
    methods: list[dict[str, Any]],
    stage_artifacts: list[dict[str, Any]],
    candidate_methods: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    blocked_step_id: str | None,
    failed_step_id: str | None,
    lifecycle: dict[str, Any] | None,
) -> str:
    if workflow_step_id == failed_step_id:
        return STAGE_STATUS_FAILED
    if workflow_step_id == blocked_step_id:
        return STAGE_STATUS_BLOCKED_HUMAN
    if lifecycle and lifecycle.get("terminal_event_type") == "stage_failed":
        return STAGE_STATUS_FAILED
    if lifecycle and lifecycle.get("terminal_event_type") == "stage_skipped":
        return STAGE_STATUS_SKIPPED
    if any(method["outcome"] == "succeeded" for method in methods):
        return STAGE_STATUS_EXECUTED
    if any(method["outcome"] == "failed" for method in methods):
        return STAGE_STATUS_FAILED
    if lifecycle and lifecycle.get("completed_at"):
        return STAGE_STATUS_COMPLETED
    if any(review.get("status") == "applied" for review in reviews):
        return STAGE_STATUS_COMPLETED
    if candidate_methods or stage_artifacts:
        return STAGE_STATUS_PLANNED_ONLY
    return STAGE_STATUS_NO_EVIDENCE


def _stage_timing(
    methods: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    lifecycle: dict[str, Any] | None,
) -> dict[str, Any]:
    timestamps = [
        value
        for method in methods
        if isinstance(value := method.get("started_at"), str) and value
    ]
    finished = [
        value
        for method in methods
        if isinstance(value := method.get("finished_at"), str) and value
    ]
    timing: dict[str, Any] = {}
    if timestamps:
        timing["started_at"] = min(timestamps)
    if finished:
        timing["finished_at"] = max(finished)
    requested = [
        review["requested_at"]
        for review in reviews
        if isinstance(review.get("requested_at"), str)
    ]
    decided = [
        review["decided_at"]
        for review in reviews
        if isinstance(review.get("decided_at"), str)
    ]
    applied = [
        review["applied_at"]
        for review in reviews
        if isinstance(review.get("applied_at"), str)
    ]
    if requested:
        timing["review_requested_at"] = min(requested)
    if decided:
        timing["review_decided_at"] = max(decided)
    if applied:
        timing["review_applied_at"] = max(applied)
    if lifecycle:
        for key in ("entered_at", "failed_at", "skipped_at", "completed_at"):
            if lifecycle.get(key):
                timing[key] = lifecycle[key]
    return timing


def _decision_record(decision: dict[str, Any]) -> dict[str, Any]:
    return {
        "review_request_id": decision.get("review_request_id")
        or decision.get("subject_id"),
        "request_hash": decision.get("request_hash"),
        "workflow_step_id": decision.get("workflow_step_id"),
        "stage": decision.get("stage"),
        "gate_id": decision.get("gate_id"),
        "decision": decision.get("decision"),
        "decided_by": decision.get("decided_by"),
        "candidate_id": decision.get("candidate_id"),
        "method_name": decision.get("method_name"),
        "rationale_artifact_ref": decision.get("rationale_artifact_ref"),
        "decision_artifact_ref": decision.get("artifact_ref"),
        "timestamp": decision.get("timestamp"),
    }


def _open_first_artifacts(artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for prefix in _OPEN_FIRST_PREFIXES:
        for artifact in reversed(artifacts):
            artifact_type = str(artifact.get("artifact_type", ""))
            if not artifact_type.startswith(prefix) or artifact_type in seen:
                continue
            selected.append(
                {
                    "artifact_type": artifact_type,
                    "stage": artifact.get("stage"),
                    "path_ref": artifact.get("path_ref") or artifact.get("file_path"),
                }
            )
            seen.add(artifact_type)
            break
        if len(selected) >= 6:
            break
    return selected


def _failures(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    canonical_attempts, _diagnostics = project_attempt_terminal_events(events)
    canonical_failures = {
        event.get("event_id")
        for event in canonical_attempts.values()
        if event.get("event_type") == "attempt_failed"
    }
    for event in events:
        if (
            event.get("event_type") == "attempt_failed"
            and event.get("event_id") in canonical_failures
        ):
            failures.append(
                {
                    "workflow_step_id": event.get("workflow_step_id"),
                    "stage": event.get("stage"),
                    "method_name": event.get("method_name"),
                    "return_code": event.get("return_code"),
                    "error": _first_error_line(event.get("error")),
                    "timestamp": event.get("timestamp"),
                }
            )
        elif event.get("event_type") == "env_preflight_blocked":
            failures.append(
                {
                    "workflow_step_id": event.get("workflow_step_id"),
                    "stage": event.get("stage"),
                    "method_name": event.get("method_name"),
                    "env_target": event.get("env_target"),
                    "missing_tools": event.get("missing_tools"),
                    "detail": event.get("detail"),
                    "timestamp": event.get("timestamp"),
                }
            )
    return failures


def _blocked_summary(summary: dict[str, Any]) -> dict[str, Any] | None:
    if summary.get("supervision_state") != "blocked_human":
        return None
    requirements = summary.get("decision_requirements") or {}
    next_action = summary.get("next_action") or {}
    return {
        "workflow_step_id": (summary.get("active_interrupt") or {}).get(
            "workflow_step_id"
        ),
        "stage": requirements.get("stage") or next_action.get("stage"),
        "decisions_allowed": requirements.get("decisions_allowed") or [],
        "pending_human_action": next_action.get("summary"),
        "resume_command": next_action.get("resume_command")
        or next_action.get("command"),
        "review_status": (summary.get("latest_review_status") or {}).get("status"),
        "integrity_error": (summary.get("latest_review_status") or {}).get(
            "integrity_error"
        ),
        "review_request_artifact_ref": (
            summary.get("latest_review_request_artifact") or {}
        ).get("path_ref")
        or (summary.get("latest_review_request_artifact") or {}).get("file_path"),
    }


def _blocked_workflow_step_id(
    summary: dict[str, Any], events: list[dict[str, Any]]
) -> str | None:
    if summary.get("supervision_state") != "blocked_human":
        return None
    active_interrupt = summary.get("active_interrupt") or {}
    step_id = active_interrupt.get("workflow_step_id")
    if isinstance(step_id, str) and step_id:
        return step_id
    for event in reversed(events):
        if event.get("event_type") == "review_requested":
            step_id = event.get("workflow_step_id")
            if isinstance(step_id, str) and step_id:
                return step_id
    return None


def _failed_workflow_step_id(
    events: list[dict[str, Any]], summary: dict[str, Any]
) -> str | None:
    if summary.get("supervision_state") != "failed_terminal":
        return None
    for event in reversed(events):
        if event.get("event_type") in {"stage_failed", "attempt_failed"}:
            step_id = event.get("workflow_step_id")
            if isinstance(step_id, str) and step_id:
                return step_id
    return None


def _final_or_current_stage(
    stages: list[dict[str, Any]], summary: dict[str, Any]
) -> dict[str, Any]:
    terminal = summary.get("latest_terminal_event") or {}
    if terminal.get("stage"):
        return {"stage": terminal["stage"], "source": "ledger"}
    if summary.get("current_stage"):
        return {"stage": summary["current_stage"], "source": "ledger"}
    last_active = None
    for stage in stages:
        if stage["status"] != STAGE_STATUS_NO_EVIDENCE:
            last_active = stage["stage"]
    if last_active:
        return {"stage": last_active, "source": "durable_evidence"}
    return {"stage": None, "source": GAP_UNAVAILABLE}


def _build_gaps(
    session: dict[str, Any] | None,
    events: list[dict[str, Any]],
    raw_decisions: list[dict[str, Any]],
    verified_decisions: list[dict[str, Any]],
    review_occurrences: list[dict[str, Any]],
    summary: dict[str, Any],
) -> list[dict[str, Any]]:
    gaps: list[dict[str, Any]] = []
    if session is None:
        gaps.append(
            {
                "field": "session",
                "kind": GAP_UNAVAILABLE,
                "detail": "No session_created event was found for this run.",
            }
        )
    route_events = [
        event
        for event in events
        if event.get("event_type")
        in {"stage_entered", "stage_skipped", "stage_completed"}
    ]
    if session is not None and len(events) > 1 and not route_events:
        gaps.append(
            {
                "field": "route",
                "kind": GAP_UNAVAILABLE,
                "detail": (
                    "No explicit stage_entered/stage_skipped/stage_completed events "
                    "were recorded."
                ),
            }
        )
    request_occurrences = {
        (
            str(occurrence.get("workflow_step_id") or ""),
            str(occurrence.get("review_request_id") or ""),
            str(occurrence.get("request_hash") or ""),
        )
        for occurrence in review_occurrences
    }
    orphan_decisions = [
        decision
        for decision in raw_decisions
        if (
            str(decision.get("workflow_step_id") or ""),
            str(decision.get("review_request_id") or decision.get("subject_id") or ""),
            str(decision.get("request_hash") or ""),
        )
        not in request_occurrences
    ]
    verified_sequences = {
        sequence
        for decision in verified_decisions
        if (sequence := _event_sequence(decision)) is not None
    }
    unverified_bound_decisions = [
        decision
        for decision in raw_decisions
        if decision not in orphan_decisions
        and _event_sequence(decision) not in verified_sequences
    ]
    binding_details: list[str] = []
    if orphan_decisions:
        binding_details.append(
            f"{len(orphan_decisions)} review decision event(s) have no matching "
            "workflow occurrence, request ID, and request hash"
        )
    if unverified_bound_decisions:
        binding_details.append(
            f"{len(unverified_bound_decisions)} review decision event(s) failed "
            "immutable intent/application binding"
        )
    if binding_details:
        gaps.append(
            {
                "field": "review_bindings",
                "kind": GAP_UNAVAILABLE,
                "detail": "; ".join(binding_details) + ".",
            }
        )
    review_errors = [
        str(error)
        for error in summary.get("review_status_integrity_errors") or []
        if error
    ]
    review_errors.extend(
        str(occurrence["integrity_error"])
        for occurrence in review_occurrences
        if occurrence.get("integrity_error")
    )
    if review_errors:
        gaps.append(
            {
                "field": "review_status",
                "kind": GAP_UNAVAILABLE,
                "detail": "; ".join(dict.fromkeys(review_errors))[:4096],
            }
        )
    return gaps


def _route_records(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    route: list[dict[str, Any]] = []
    for event in events:
        if event.get("event_type") not in {
            "stage_entered",
            "stage_skipped",
            "stage_completed",
        }:
            continue
        record = {
            "sequence": event.get("sequence"),
            "event_type": event.get("event_type"),
            "stage": event.get("stage"),
            "workflow_step_id": event.get("workflow_step_id"),
            "timestamp": event.get("timestamp"),
        }
        if event.get("reason"):
            record["reason"] = event["reason"]
        if event.get("route_node"):
            record["route_node"] = event["route_node"]
        route.append(record)
    return route


def _event_sequence(
    record: dict[str, Any] | None,
    *,
    key: str = "sequence",
) -> int | None:
    if not isinstance(record, dict):
        return None
    sequence = record.get(key)
    if isinstance(sequence, int):
        return sequence
    if isinstance(sequence, str) and sequence.isdigit():
        return int(sequence)
    return None


def _first_error_line(error: Any) -> str | None:
    if not error:
        return None
    text = str(error).strip()
    if not text:
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return text
    # The LocalRunner conda wrapper appends a generic "conda run ... failed"
    # line that buries the real tool error; prefer the last meaningful line.
    meaningful = [line for line in lines if "conda.cli.main_run" not in line]
    return (meaningful or lines)[-1]


def render_trace_markdown(trace: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"# Session Summary: {trace.get('session_id')}")
    lines.append("")
    if trace.get("error"):
        lines.append(f"> {trace['error']}: no durable ledger session was found.")
        lines.append("")
    lines.append(f"- supervision_state: {trace.get('supervision_state')}")
    final_stage = trace.get("final_or_current_stage") or {}
    lines.append(
        f"- final_or_current_stage: {final_stage.get('stage')} "
        f"(source: {final_stage.get('source')})"
    )
    lines.append(f"- manifest: {trace.get('input_manifest_ref')}")
    lines.append(f"- checkpoint_persistence: {trace.get('checkpoint_persistence')}")
    lines.append(f"- created_at: {trace.get('created_at')}")
    lines.append(
        f"- ledger_events: {trace.get('ledger_event_count')}, "
        f"artifacts: {trace.get('artifact_count')}"
    )
    by_origin = trace.get("decisions_by_origin") or {}
    lines.append(f"- decisions_by_origin: {by_origin}")
    watermark = trace.get("source_watermark") or {}
    lines.append(
        "- source_watermark: "
        f"ledger_sequence={watermark.get('last_ledger_sequence')}, "
        f"artifact_index_sha256={watermark.get('artifact_index_sha256')}"
    )
    lines.append("")

    lines.extend(quality_markdown(trace.get("quality_observations", [])))
    lines.extend(attribution_markdown(trace.get("assembly_attribution", {})))
    stage_terminal_integrity = trace.get("stage_terminal_integrity") or []
    if stage_terminal_integrity:
        lines.append("## Stage Terminal Integrity Warning")
        lines.append("")
        lines.append(
            "> **Progress is a degraded projection, not authoritative.** "
            "One or more workflow occurrences have conflicting terminal "
            "history."
        )
        for diagnostic in stage_terminal_integrity:
            lines.append(
                "- "
                f"{diagnostic.get('workflow_step_id')} / {diagnostic.get('stage')}: "
                f"{diagnostic.get('kind')} "
                f"(selected={diagnostic.get('selected_event_type')}, "
                f"count={diagnostic.get('terminal_count')})"
            )
        lines.append("")

    attempt_terminal_integrity = trace.get("attempt_terminal_integrity") or []
    if attempt_terminal_integrity:
        lines.append("## Attempt Terminal Integrity Warning")
        lines.append("")
        lines.append(
            "> **Method outcomes are a conservative projection.** "
            "Conflicting attempt history is projected as failed."
        )
        for diagnostic in attempt_terminal_integrity:
            lines.append(
                "- "
                f"{diagnostic.get('attempt_id')}: {diagnostic.get('kind')} "
                f"(selected={diagnostic.get('selected_event_type')}, "
                f"count={diagnostic.get('terminal_count')})"
            )
        lines.append("")

    lines.append("## Stages")
    lines.append("")
    for stage in trace.get("stages", []):
        lines.append(
            f"### {stage['workflow_step_id']} / {stage['stage']} — {stage['status']}"
        )
        timing = stage.get("timing") or {}
        if timing:
            span = " ".join(f"{key}={value}" for key, value in timing.items())
            lines.append(f"- timing: {span}")
        for method in stage.get("methods", []):
            suffix = (
                f" (rc={method['return_code']})"
                if method.get("return_code") is not None
                else ""
            )
            line = (
                f"- method {method.get('method_name')}: {method.get('outcome')}{suffix}"
            )
            if method.get("error"):
                line += f" — {method['error']}"
            if method.get("disposition"):
                line += f" [disposition={method['disposition']}]"
            if method.get("disposition_reason"):
                line += f" — {method['disposition_reason']}"
            lines.append(line)
        for candidate in stage.get("candidate_methods", []):
            enabled = candidate.get("execution_enabled")
            lines.append(
                f"- candidate {candidate.get('method_name')}: "
                f"execution_enabled={enabled}"
            )
        for review in stage.get("reviews") or []:
            if review.get("decision"):
                lines.append(
                    f"- review {review.get('review_request_id')}: "
                    f"{review.get('decision')} by {review.get('decided_by')} "
                    f"[{review.get('status')}]"
                    + (
                        f" (candidate {review['candidate_id']})"
                        if review.get("candidate_id")
                        else ""
                    )
                )
            elif review.get("reason"):
                lines.append(
                    f"- review {review.get('review_request_id')}: requested "
                    f"({review.get('reason')}) [{review.get('status')}]"
                )
            for ref_key in (
                "review_request_artifact_ref",
                "rationale_artifact_ref",
                "decision_artifact_ref",
            ):
                if review.get(ref_key):
                    lines.append(f"  - {ref_key}: {review[ref_key]}")
        for ref in stage.get("artifact_refs", []):
            lines.append(
                f"- artifact {ref.get('artifact_type')}: {ref.get('path_ref')}"
            )
        lines.append("")

    blocked = trace.get("blocked")
    if blocked:
        lines.append("## Pending Human Action")
        lines.append("")
        lines.append(f"- stage: {blocked.get('stage')}")
        lines.append(f"- decisions_allowed: {blocked.get('decisions_allowed')}")
        if blocked.get("pending_human_action"):
            lines.append(f"- action: {blocked['pending_human_action']}")
        if blocked.get("resume_command"):
            lines.append(f"- resume_command: {blocked['resume_command']}")
        if blocked.get("review_request_artifact_ref"):
            lines.append(f"- review_request: {blocked['review_request_artifact_ref']}")
        lines.append("")

    failures = trace.get("failures") or []
    if failures:
        lines.append("## Failures")
        lines.append("")
        for failure in failures:
            detail = failure.get("error") or failure.get("detail") or ""
            lines.append(
                f"- {failure.get('stage')} / {failure.get('method_name')}: {detail}"
            )
        lines.append("")

    open_first = trace.get("open_first") or []
    if open_first:
        lines.append("## Open First")
        lines.append("")
        for artifact in open_first:
            lines.append(
                f"- {artifact.get('artifact_type')}: {artifact.get('path_ref')}"
            )
        lines.append("")

    gaps = trace.get("gaps") or []
    if gaps:
        lines.append("## Durable-Record Gaps")
        lines.append("")
        for gap in gaps:
            lines.append(
                f"- {gap.get('field')} [{gap.get('kind')}]: {gap.get('detail')}"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_session_trace(data_dir: str | Path, session_id: str) -> dict[str, Any]:
    """Regenerate JSON and Markdown views under ``reports/`` only."""
    paths = SessionPaths.from_run_dir(data_dir)
    paths.require_session_id(session_id)
    trace = build_session_trace(data_dir, session_id)
    markdown_text = render_trace_markdown(trace)

    if not trace.get("session_found"):
        return {
            "trace": trace,
            "json_ref": None,
            "markdown_ref": None,
            "markdown": markdown_text,
        }

    json_ref = paths.report_path(SESSION_SUMMARY_JSON_FILENAME)
    markdown_ref = paths.report_path(SESSION_SUMMARY_MARKDOWN_FILENAME)
    json_text = json.dumps(trace, ensure_ascii=False, indent=2, default=str) + "\n"
    atomic_write_text(json_ref, json_text)
    atomic_write_text(markdown_ref, markdown_text)

    return {
        "trace": trace,
        "json_ref": str(json_ref),
        "markdown_ref": str(markdown_ref),
        "markdown": markdown_text,
    }
