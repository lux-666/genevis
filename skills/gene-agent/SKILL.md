---
name: gene-agent
description: Operate Gene Agent on the current host. Use when the user wants to prepare or validate a manifest and RunConfig, start an analysis, inspect an existing session, submit a review decision, or locate its assembly and evidence.
---

# Gene Agent

Use the installed `gene-agent` CLI in the intended local environment. Run `gene-agent --version` to identify the executable. In a release bundle, compare its output with this folder's `VERSION` file. The distributed folder also provides the official starting templates. The data root is the directory above `runs/`. The manifest supplies the session ID.

## Prepare and start

1. For a new configuration, read [Inputs and configuration](references/inputs-and-config.md). Choose templates that match the starting material and goal. Confirm missing sample facts, the ordered stages, local execution consent, and the review policy. Use a fresh session ID for a new run.
2. Before starting Assembly, even from an existing config, check [Assembly knowledge](references/inputs-and-config.md#assembly-knowledge). Report the advisor modes and the external case source. If the intended source is unclear, resolve it with the user before launch. A successful draft validation alone says nothing about case loading.
3. Save the manifest and RunConfig. Each file resolves its relative paths from its own directory. Run `gene-agent validate --manifest MANIFEST --run-config RUN_CONFIG`. Read the JSON `error` or `warnings` and resolve them with the user's inputs. Validation checks the drafts. The run command also checks host readiness before freezing them.
4. Once the user has authorized the run, use `gene-agent run --manifest MANIFEST --run-config RUN_CONFIG --data-dir DATA_ROOT`. Preserve the chosen review policy. Any nonzero review wait requires real stdin and stdout TTYs. Use an attached terminal when needed.

## Inspect, review, and find results

- Inspect with `gene-agent inspect --session-id SESSION --data-dir DATA_ROOT --json`. Use `supervision_state` and `workflow_progress` to identify the current state. If the run is blocked, surface the current review and available decisions.
- For a startup failure, report the CLI error and distinguish an invalid draft, a missing host dependency, and an existing failed run. If no run was frozen, correct the failed preflight before retrying. For a frozen run, inspect its existing session before deciding how to proceed.
- For a user's decision at a blocked gate, use `gene-agent review --session-id SESSION --data-dir DATA_ROOT` in an interactive terminal, or generate a fresh bound template with `inspect --write-decision-template DECISION.json`. Keep its session and request bindings and fill only the decision fields that express the user's choice. Submit with `gene-agent resume --session-id SESSION --data-dir DATA_ROOT --decision-file DECISION.json`. Reinspect after submitting.
- Read [Finding stage results](references/stage-results.md) to locate the adopted assembly and check case evidence after an Assembly advisor run. Start with `final_assembly.primary_output_path` for the final FASTA and the artifact index for individual stage results.
