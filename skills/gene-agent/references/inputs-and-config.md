# Inputs and configuration

## Scope and file ownership

For new plans this release supports **one confirmed long-read input family** through `read_qc`, `genome_survey`, `assembly` or `assembly_dedup`, and an existing assembly through `assembly_dedup`. For other goals, mixed or uncertain inputs, report the limitation. Do not shorten the task, force an unsupported method or invent a second workflow. Existing runs can still be inspected and reviewed.

Copy `templates/reads.yaml` or `templates/assembly.yaml` and fill `session_id` (fresh string), `assets[].paths` (nonempty list), and the confirmed roles. Relative paths resolve against the declaring file. Register `raw_long_reads` or `clean_long_reads` with explicit `platform` (`pacbio_hifi`, `ont`, `clr`, `cycloneseq`). An existing `assembly_fasta_registered` takes a single FASTA. Keep supporting reads as a separate asset if provided. Never assign a sample or platform based on the suffix.

Call `plan` first with just the manifest and endpoint. Use the resulting stages, not a default full pipeline. Inventory is implicit. `templates/through-dedup.json` and `templates/dedup.json` are **incomplete forms**, intentionally invalid until answered. Remove unused steps and their settings, including Survey settings when omitted. Never submit null placeholders. Do not insert an extra Review. Preserve explicit occurrence order; ask about any conflict.

## Questions to resolve

- For every retained step, `allow_local_execution` must be a boolean. A local run, filter, purge, and adoption are separate decisions. No approved length filter means omit it. Do not translate a request for a plan into authorization.
- Ask once for `review_policy.max_blocked_seconds`, including custom seconds. The default 300 needs confirmation. Use `-1` for indefinite human review and `0` to try permitted automatic decisions immediately. Positive seconds give a window to claim review with Enter. On expiry only eligible actions run. Without one the checkpoint stays pending and the process exits. Failed automatic review preserves the checkpoint for inspection. No wait limits tool runtime.
- Check every effective wait in `launch.review_waits`, including Inventory and `review_policy.stages.STAGE.max_blocked_seconds` overrides. Any nonzero wait requires attached stdin and stdout at launch. Piping `run` to another command breaks this requirement. A captured plan may target a separate terminal with `--launch-context terminal`. Keep the approved policy unchanged.
- Assembly requires a confirmed manifest `genome_size_estimate` in bases or prior locally executed Survey. For Survey request the approved `genome_survey.survey_parameters.kmer_size` (positive integer), `hash_size` (nonempty string), and `shared_parameters.species_facts.ploidy` (positive integer). Do not assume diploidy. Do not preselect Assembly tools or tool arguments; selection is deferred.
- Confirm the intended `assembly.method_route_advisor` and `assembly.parameter_advisor` separately (`advisor` or `deterministic_baseline`, both default to `advisor`). `assembly_dedup.recommendation_mode` accepts the same choices but defaults to `deterministic_baseline`. Preserve any experiment controls. Record agreed resource limits; `threads` is a positive integer within each applicable settings block. Do not promise enforcement of unspecified host limits.
- For Dedup confirm `automatic_purge_approved` explicitly and `coverage_mode` (`read_depth` by default needs compatible supporting long reads; `self_alignment` may be requested for FASTA alone). Missing reads do not authorize a change. A refusal to purge does not constitute a successful purge.

## Survey evidence and optional review

Preserve each confirmed asset's `sample_id` and `metadata.individual_id` and `metadata.sample_role` when known. Supported roles are `target`, `maternal`, `paternal`, `offspring` (also `F1`), `mixed`, and `unknown`. Keep different individuals separate. Clarify uncertain grouping before combining inputs. Never fill an unknown size with a model guess.

Leave `genome_survey.expert_review` off unless requested. With a full local Survey it allows a review by the configured Gene Agent model using supplied evidence only, without search. A run including Assembly with `assembly.parameter_advisor=deterministic_baseline` skips this review even if requested. Compare `validate` → `summary.survey_expert_enabled` with `plan` → `draft.survey_expert_enabled`. Report a conflict without changing the experimental controls. Do not enable another model to work around a skipped review.

Optional `genome_survey.size_evidence` takes up to 32 user-supplied local records with `scientific_name`, `source`, `method` (`flow_cytometry` or `densitometry`), and positive integer `lower_bp` and `upper_bp` in haploid-equivalent bases, lower first. Only names matching `shared_parameters.species_facts.scientific_name` qualify. Keep these advisory records separate from an explicit `genome_size_estimate`. Omit unconfirmed measurements and sources.

## Host and knowledge

No environment variable or pre-existing YAML is required on first use. Check `gene-agent bootstrap --check` before host setup. The installed CLI normally creates `~/.config/gene-agent/envs.yaml` (under `XDG_CONFIG_HOME` if set) after confirmation in `gene-agent bootstrap`. For a known nonstandard mapping, use `GENE_AGENT_ENVS_CONFIG` with its absolute path; `--config PATH` only applies to that bootstrap invocation. Do not create or change bindings without consent. Never search the current workspace for credentials or copy a private configuration into it.

Check `plan.configuration.envs_config`, `envs_config_source`, `dotenv_path`, `model` and `model_source` before launch. Stop on an unexpected host or model. The user can enter optional model settings in the bootstrap wizard; secrets belong in the host's private environment, not the conversation. Never print secrets. A configured mapping does not prove tool or model availability. `plan` does not call the endpoint; `run` checks mandatory model readiness again.

Assembly advisors use built-in guidance. For optional paper cases, check `configuration` from `plan`: a run-specific `assembly.case_source` directory overrides host `GENE_AGENT_CASE_DIRECTORY` (absolute, also available via bootstrap update). Explicit `assembly.disable_cases: true` suppresses inheritance and cannot accompany a path. An unset source uses built-in guidance alone. Confirm the intended choice if unclear. Never drop an unreadable/empty library. Report the resolved source and counts; zero parameter-eligible cases is not evidence of a model call. No paper library is required for existing-assembly Dedup or when both Assembly advisors are off.
