"""Read-only planning for distributed long-read and existing-assembly paths."""

from __future__ import annotations

import argparse
import os
import uuid
from typing import Any

from app.entrypoints.case_source import resolve_cases
from app.entrypoints.draft import declared_inputs, draft_error, draft_summary
from app.entrypoints.environment import load_dotenv_without_override
from app.entrypoints.plan_methods import plan_methods
from app.execution.env_resolver import active_config
from app.execution.project_bootstrap import project_root_for_config
from app.execution.run_readiness import run_requires_llm
from app.llm.config import load_llm_profile, model_binding_sha256
from app.schemas.run_config import (
    DEFAULT_REVIEW_MAX_BLOCKED_SECONDS,
    RunConfig,
    load_run_config,
)
from app.schemas.survey import NON_DIPLOID_SIZE_REQUIRED
from app.storage.frozen_inputs import prepare_session_inputs
from app.workflow import stages_through


def issue(code: str, message: str, recovery: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "recovery": recovery, **details}


def error(code: str, message: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "command": "plan",
        "status": "error",
        "next_action": {"type": "correct_input"},
        "error": issue(code, message, "Correct the input and rerun plan."),
    }


def plan(args: argparse.Namespace, *, tty: bool) -> dict[str, Any]:
    try:
        inputs = prepare_session_inputs(
            manifest_draft=args.manifest, run_config_draft={"requested_stages": []}
        )
    except (OSError, ValueError):
        return error(
            "invalid_manifest",
            "Check the manifest schema, session ID and relative input paths.",
        )
    try:
        draft = load_run_config(args.run_config) if args.run_config else None
    except (OSError, ValueError):
        return error(
            "invalid_run_config",
            "Check the RunConfig JSON, fields and explicit per-stage consent.",
        )
    manifest = inputs.manifest
    roles = {a.asset_type for a in manifest.assets}
    reads = {
        r.asset_type
        for r in inputs.declarations.read_declarations
        if r.metadata.get("intake_role")
        not in {"trio_maternal_reads", "trio_paternal_reads"}
    }
    existing = "assembly_fasta_registered" in roles
    target = args.through.strip()
    if not target:
        return error("invalid_arguments", "Specify a nonempty --through endpoint.")
    questions: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    stages: list[str] = []
    start = args.start_from
    if target not in {"read_qc", "genome_survey", "assembly", "assembly_dedup"}:
        blockers.append(
            issue(
                "unsupported_route",
                "This endpoint is outside the public planner scope.",
                "Use a separately reviewed configuration; do not shorten the target.",
            )
        )
    elif target == "assembly_dedup" and reads and existing and not start:
        questions.append(
            issue(
                "ambiguous_start",
                "Start from reads or the existing assembly?",
                "Pass --start-from with the confirmed choice.",
                field="--start-from",
                options=["reads", "assembly"],
            )
        )
    elif start == "assembly" or (
        not start and existing and not reads and target == "assembly_dedup"
    ):
        if existing and target == "assembly_dedup":
            start = "assembly"
            stages = [target]
        else:
            blockers.append(
                issue(
                    "unsupported_route",
                    "Requested assembly start does not match the inputs or target.",
                    "Check the declared assembly and endpoint.",
                )
            )
    elif not reads:
        blockers.append(
            issue(
                "unsupported_route",
                "No supported long-read start.",
                "Confirm input roles and the requested starting point.",
            )
        )
    else:
        start = "reads"
        stages = list(stages_through(target))
        if (
            "clean_long_reads" in reads
            and "raw_long_reads" not in reads
            and target != "read_qc"
        ):
            stages.remove("read_qc")
        if manifest.genome_size_estimate and "assembly" in stages:
            stages.remove("genome_survey")

    # This projection is never a runnable draft or a grant of local execution.
    scope = RunConfig.model_validate(
        {
            "requested_stages": [
                {"stage": s, "allow_local_execution": False} for s in stages
            ]
        }
    )
    summary = draft_summary(draft or scope)
    context = getattr(args, "launch_context", "current")
    launch_tty = tty if context == "current" else context == "terminal"
    conflict = None
    if draft and stages:
        actual = draft.requested_stage_names()
        if (
            not actual
            or actual[-1] != target
            or (start == "assembly" and actual != stages)
            or ("assembly" in stages and "assembly" not in actual)
        ):
            questions.append(
                issue(
                    "scope_conflict",
                    "Draft conflicts with the requested start or endpoint.",
                    "Confirm the scope before editing the draft.",
                    field="requested_stages",
                    actual=actual,
                    expected=stages,
                )
            )
        elif actual != stages:
            questions.append(
                issue(
                    "sequence_differs",
                    "The explicit sequence differs from the suggested route.",
                    "Review the exact order and repeats; do not rewrite silently.",
                    field="requested_stages",
                    actual=actual,
                    expected=stages,
                )
            )
        try:
            inputs = prepare_session_inputs(
                manifest_draft=manifest, run_config_draft=draft
            )
        except (ValueError, OSError) as exc:
            conflict = draft_error(exc)
    if stages:
        if not draft:
            questions.append(
                issue(
                    "execution_consent",
                    "Plan only, or allow local execution for the selected steps?",
                    "Record per-step consent. Planning never authorizes launch.",
                    field="requested_stages[].allow_local_execution",
                    options=[False, True],
                )
            )
        if any(w["source"] == "default" for w in summary["review_waits"].values()):
            questions.append(
                issue(
                    "review_wait_policy_required",
                    "How long should the foreground executor wait for review?",
                    "-1 waits for a person; 0 attempts permitted actions immediately; "
                    "positive seconds allow takeover and only eligible actions "
                    "at timeout.",
                    field="review_policy.max_blocked_seconds",
                    options=[-1, 0],
                    allow_custom_positive_integer=True,
                    runtime_default=DEFAULT_REVIEW_MAX_BLOCKED_SECONDS,
                )
            )
        elif draft and summary["requires_tty"] and not launch_tty:
            blockers.append(
                issue(
                    "tty_required",
                    "This launch needs real stdin and stdout terminals.",
                    "Use an attached terminal for run. If only plan output is "
                    "captured, plan with --launch-context terminal. "
                    "Never change waits without consent.",
                )
            )
    if "genome_survey" in stages:
        facts = (
            draft.shared_parameters.species_facts
            if draft and draft.shared_parameters
            else None
        )
        ploidy = facts.ploidy if facts else None
        local_survey = draft is None or draft.any_occurrence_allows_local_execution(
            "genome_survey"
        )
        if not ploidy and (not manifest.genome_size_estimate or local_survey):
            questions.append(
                issue(
                    "ploidy_required",
                    "What ploidy should Survey use?",
                    "Confirm the sample fact; do not copy the example.",
                    field="shared_parameters.species_facts.ploidy",
                )
            )
        if ploidy is not None and ploidy != 2:
            if not manifest.genome_size_estimate:
                conflict = NON_DIPLOID_SIZE_REQUIRED
        elif local_survey and (
            not draft
            or not draft.genome_survey
            or not draft.genome_survey.survey_parameters
        ):
            questions.append(
                issue(
                    "survey_settings",
                    "Which Survey settings are approved?",
                    "Supply confirmed settings or an existing genome-size estimate.",
                    field="genome_survey.survey_parameters",
                )
            )
    read_type = inputs.declarations.assembly_read_type(draft or scope)
    if "assembly" in stages and not read_type:
        questions.append(
            issue(
                "read_type_required",
                "Confirm the long-read platform and input selection.",
                "Declare the platform in the manifest and resolve mixed inputs.",
                field="assets[].platform",
            )
        )
    if target == "assembly_dedup" and stages:
        dedup = draft.assembly_dedup if draft else None
        if not dedup or "automatic_purge_approved" not in dedup.model_fields_set:
            questions.append(
                issue(
                    "purge_consent",
                    "Is automatic purge approved?",
                    "Do not infer approval from execution consent.",
                    field="assembly_dedup.automatic_purge_approved",
                    options=[False, True],
                )
            )
        if (
            start == "assembly"
            and (not dedup or dedup.requires_read_depth)
            and (reason := inputs.declarations.depth_input_error())
        ):
            questions.append(
                issue(
                    "missing_depth_reads",
                    reason,
                    "Supply reads or confirm a different supported route.",
                    field="assembly_dedup.coverage_mode",
                )
            )
    in_scope = draft is not None and draft.requested_stage_names() == stages
    env = dict(os.environ)
    mapping, mapping_source = active_config()
    dotenv = load_dotenv_without_override(
        [project_root_for_config(mapping) / ".env"], target=env
    )
    profile = load_llm_profile(env)
    model = profile.model.strip()
    model_source = "default"
    if "GENE_AGENT_LLM_MODEL" in os.environ:
        model_source = "environment"
    elif "GENE_AGENT_LLM_MODEL" in env:
        model_source = "dotenv"
    configuration: dict[str, Any] = {
        "scope": "run_config" if draft else "host_defaults",
        "envs_config": str(mapping),
        "envs_config_source": mapping_source,
        "dotenv_path": str(dotenv) if dotenv else None,
        "model": model or None,
        "model_source": model_source if model else "unset",
        "model_binding_sha256": model_binding_sha256(env),
    }
    if draft and in_scope and run_requires_llm(draft):
        if profile.provider != "openai_compatible":
            blockers.append(
                issue(
                    "model_configuration",
                    "Unsupported model provider.",
                    "Check the selected host configuration before continuing.",
                )
            )
        elif not ((profile.api_key or "").strip() and model):
            blockers.append(
                issue(
                    "model_configuration",
                    "Mandatory model or credentials missing.",
                    "Check the model and credentials configured on this host.",
                )
            )
        elif model_source == "default":
            questions.append(
                issue(
                    "model_confirmation",
                    "Only the software default model is available. Is it intended?",
                    "Check the host mapping and set GENE_AGENT_LLM_MODEL explicitly.",
                    field="GENE_AGENT_LLM_MODEL",
                )
            )
    try:
        _, cases = resolve_cases(draft if draft and in_scope else scope, env)
        configuration.update(cases)
    except (ValueError, OSError) as exc:
        configuration.update(case_source="unknown", case_directory=None)
        blockers.append(
            issue(
                "case_source_unavailable",
                str(exc),
                "Repair the selected case directory; do not silently disable it.",
            )
        )
    if "assembly" in stages:
        assembly = draft.assembly if draft else None
        if configuration["case_source"] == "unset" and (
            not assembly
            or "advisor" in (assembly.method_route_advisor, assembly.parameter_advisor)
        ):
            questions.append(
                issue(
                    "case_source_choice",
                    "Use external cases or built-in guidance alone?",
                    "Set assembly.case_source or set assembly.disable_cases to true.",
                    field="assembly.case_source",
                )
            )
    methods, failures = plan_methods(
        draft if draft and in_scope else scope,
        read_type,
        exclusions=inputs.declarations.exclusions(),
        proposed=not in_scope,
        mapping=mapping,
    )
    blockers.extend(failures)
    if conflict and not any(q["message"] == conflict for q in questions + blockers):
        questions.append(
            issue(
                "draft_conflict",
                conflict,
                "Resolve the input conflict and validate again.",
            )
        )
    # Only questions that change the route belong in a planning conversation.
    # Keep the single v1 decision list so older clients still see all approvals.
    for question in questions:
        question["phase"] = (
            "planning"
            if question["code"]
            in {
                "ambiguous_start",
                "scope_conflict",
                "sequence_differs",
                "draft_conflict",
                "read_type_required",
                "missing_depth_reads",
            }
            else "before_run"
        )
    questions.sort(key=lambda q: q["phase"] != "planning")
    status, action = (
        ("blocked", "resolve_blocker")
        if blockers
        else ("clarification_required", "ask_user")
        if questions
        else ("ready_for_review", "review_plan")
    )
    return {
        "schema_version": 1,
        "command": "plan",
        "plan_id": uuid.uuid4().hex,
        "status": status,
        "next_action": (
            {"type": action, "phase": questions[0]["phase"]}
            if action == "ask_user"
            else {"type": action}
        ),
        "target_stage": target,
        "start_from": start,
        "inputs": declared_inputs(manifest),
        "configuration": configuration,
        "launch": {
            "context": context,
            "planner_has_tty": tty,
            "requires_tty": summary["requires_tty"] if draft else None,
            "review_waits": summary["review_waits"] if draft else None,
        },
        "draft": summary if draft else None,
        "stages": [
            {
                "stage": s,
                "status": "planned",
                "reason": "Requested endpoint"
                if s == target
                else "Suggested upstream step",
            }
            for s in stages
        ],
        "method_candidates": methods,
        "decisions_required": questions,
        "blockers": blockers,
        "warnings": [
            *inputs.declarations.manifest_report["warnings"],
            *(
                [
                    "genome_survey.expert_review will be skipped. It requires a local "
                    "diploid Survey and is disabled by the Assembly parameter baseline."
                ]
                if draft
                and draft.genome_survey
                and draft.genome_survey.expert_review
                and not draft.survey_expert_enabled()
                else []
            ),
            *(
                row["reason"]
                for row in methods
                if row.get("version_check") == "mismatch"
            ),
        ],
    }
