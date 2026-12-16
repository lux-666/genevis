---
name: gene-agent
description: Plan, clarify, validate and run a local Gene Agent task, inspect a session, submit a bound review decision or verify its delivered result. Use the installed public CLI, not Python internals.
---

# Gene Agent on this host

Check `gene-agent --version` against `VERSION`. Stop on mismatch. Use only public commands and this folder; no checkout, developer imports or guessing missing templates. The data root is the directory **above** `runs/`.

## New request

First run `gene-agent bootstrap --check` (read-only JSON, no manifest needed). If `configured`, reuse the mapping; do not ask for a path or reconfigure. If `missing`, ask whether to reuse an existing host mapping or initialize one. Only with consent, use interactive `gene-agent bootstrap`, let the user review the proposed changes, and recheck. If `invalid`, report the selected path and request review, never overwrite it automatically. For planning only, defer setup and report any host limitations. Do not require setup for inspecting an existing session.

1. Read [Inputs and configuration](references/inputs-and-config.md). Establish the exact endpoint, input roles, sample grouping and platform. Ask about ambiguous facts, never infer them from filenames. Prepare the manifest in the user's workspace, not inside the Skill.
2. Run `gene-agent plan --manifest MANIFEST --through ENDPOINT --json`. If a draft exists add `--run-config CONFIG`. Retain an explicit `--start-from reads|assembly` on every re-plan when both starts exist. Do not discard supporting files.
3. Read `status`, not just exit code. For `error`, correct the input. For `blocked`, report the specific blockers, not a generic failure. Never bypass one by silently changing routes, models, case sources, waits, budgets or endpoints. An unavailable alternative need not block the whole request.
4. Group `decisions_required` by `phase`. Ask only `planning` questions first, in the user's language, then re-plan. **For plan-only requests, present the route and stop**, even if `clarification_required` remains for `before_run`. Note deferred choices briefly, without asking for permissions, timeouts or a completed form. Only when execution is requested, resolve `before_run` choices together, explain their effects and allow custom seconds. Keep confirmed answers and refusals within their scope. Never infer consent from a default or ask for facts the system can establish.
5. Fill the appropriate draft. Check `gene-agent validate --manifest MANIFEST --run-config CONFIG` and repeat `plan` with the final config. Present start, inputs, exact ordered steps, assumptions, strategies, model/case source, effective waits and per-step permissions. `ready_for_review` is not authorization. If the request is plan-only, stop here. If execution is already authorized for this exact summary, do not ask twice.
6. Only for the approved scope, run `gene-agent run --manifest MANIFEST --run-config CONFIG --data-dir DATA_ROOT`. Use an attached terminal when required. A preflight failure is not a session; inspect before deciding to retry. Never alter the user's policy to fit a noninteractive shell.

## Existing session

- Use `gene-agent inspect --session-id SESSION --data-dir DATA_ROOT --json`. Report the durable state, progress, active gate or failure. Do not launch a second worker or restart a countdown. If an active process owns execution, observe it.
- Check `error` and `next_action.kind` before reporting success. For `inspect_unavailable`, check the data root and session identity; never fabricate a layout marker. For `final_assembly_integrity_error`, report a failed delivery verification even when the ledger says `completed`. Do not use the output or automatically rerun.
- At a waiting gate ask for any unresolved decision. Use `gene-agent review --session-id SESSION --data-dir DATA_ROOT` interactively or obtain a fresh bound template with `inspect --write-decision-template DECISION.json`. Preserve its identity and hashes; fill the user's decision, never submit a template default as consent. Use `gene-agent resume --session-id SESSION --data-dir DATA_ROOT --decision-file DECISION.json --checkpointer sqlite` and inspect again. Omit the decision file only to recover an already committed intent when instructed by durable state.
- Only report a final assembly for `completed` with verified `final_assembly`. See [results and evidence](references/stage-results.md). Run `gene-agent audit-route --run-dir DATA_ROOT/runs/SESSION` to check frozen execution coverage. Exit 0 means complete coverage, 2 incomplete or skipped, 1 invalid evidence. None certifies biological quality.
