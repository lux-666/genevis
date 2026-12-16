---
name: gene-agent
description: Plan, clarify, validate and run a local Gene Agent task, inspect a session, submit a bound review decision or verify its delivered result. Use the installed public CLI, not Python internals.
---

# Gene Agent on this host

Check `gene-agent --version` against `VERSION`. Stop on mismatch. Use only public commands and this folder; no checkout, developer imports or guessing missing templates. The data root is the directory **above** `runs/`.

## New request

1. Read [Inputs and configuration](references/inputs-and-config.md). Establish the exact endpoint, input roles, sample grouping and platform. Ask about ambiguous facts, never infer them from filenames. Prepare the manifest in the user's workspace, not inside the Skill.
2. Run `gene-agent plan --manifest MANIFEST --through ENDPOINT --json`. If a draft exists add `--run-config CONFIG`. Retain an explicit `--start-from reads|assembly` on every re-plan when both starts exist. Do not discard supporting files.
3. Read `status`, not just exit code. For `clarification_required`, ask one short grouped set of questions in the user's language from `decisions_required`. Explain the effect of each option; permit custom seconds. For `blocked`, report the exact blockers and also collect outstanding decisions. Never silently switch routes, models, case sources, waits, budgets or endpoints. `error` requires correction. A single unavailable alternative need not block other candidates.
4. Keep confirmed answers, including explicit refusals. Reuse a batch decision only within its stated scope. Distinguish a user-approved setting from an example or software default. Ask about intended strategy, case sources, budget and optional filtering when relevant; do not ask for data the system can establish. Never turn a plan-only request into a run.
5. Fill the appropriate draft. Check `gene-agent validate --manifest MANIFEST --run-config CONFIG` and repeat `plan` with the final config. Present start, inputs, exact ordered steps, assumptions, strategies, model/case source, effective waits and per-step permissions. `ready_for_review` is not authorization. If the request is plan-only, stop here. If execution is already authorized for this exact summary, do not ask twice.
6. Only for the approved scope, run `gene-agent run --manifest MANIFEST --run-config CONFIG --data-dir DATA_ROOT`. Use an attached terminal when required. A preflight failure is not a session; inspect before deciding to retry. Never alter the user's policy to fit a noninteractive shell.

## Existing session

- Use `gene-agent inspect --session-id SESSION --data-dir DATA_ROOT --json`. Report the durable state, progress, active gate or failure. Do not launch a second worker or restart a countdown. If an active process owns execution, observe it.
- At a waiting gate ask for any unresolved decision. Use `gene-agent review --session-id SESSION --data-dir DATA_ROOT` interactively or obtain a fresh bound template with `inspect --write-decision-template DECISION.json`. Preserve its identity and hashes; fill the user's decision, never submit a template default as consent. Use `gene-agent resume --session-id SESSION --data-dir DATA_ROOT --decision-file DECISION.json --checkpointer sqlite` and inspect again. Omit the decision file only to recover an already committed intent when instructed by durable state.
- Only report a final assembly for `completed` with verified `final_assembly`. See [results and evidence](references/stage-results.md). Run `gene-agent audit-route --run-dir DATA_ROOT/runs/SESSION` to check frozen execution coverage. Exit 0 means complete coverage, 2 incomplete or skipped, 1 invalid evidence. None certifies biological quality.
