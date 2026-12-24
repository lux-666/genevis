# Inputs and configuration

## Scope and file ownership

For new plans this release supports **one confirmed long-read input family** through `read_qc`, `genome_survey`, `assembly` or `assembly_dedup`, and an existing assembly through `assembly_dedup`. For other goals, mixed or uncertain inputs, report the limitation. Do not shorten the task, force an unsupported method or invent a second workflow. Existing runs can still be inspected and reviewed.

Copy `templates/reads.yaml` or `templates/assembly.yaml` and fill `session_id` (fresh string), `assets[].paths` (nonempty list), and the confirmed roles. Relative paths resolve against the declaring file. Register `raw_long_reads` or `clean_long_reads` with explicit `platform` (`pacbio_hifi`, `ont`, `clr`, `cycloneseq`). An existing `assembly_fasta_registered` takes a single FASTA. Keep supporting reads as a separate asset if provided. Never assign a sample or platform based on the suffix.

Call `plan` first with just the manifest and endpoint. Use the resulting stages, not a default full pipeline. Inventory is implicit. `templates/through-dedup.json` and `templates/dedup.json` are **incomplete forms**, intentionally invalid until answered. Remove unused steps and their settings, including Survey settings when omitted. Never submit null placeholders. Do not insert an extra Review. Preserve explicit occurrence order; ask about any conflict.

## Questions to resolve

- For every retained step, `allow_local_execution` must be a boolean. A local run, filter, purge, and adoption are separate decisions. No approved length filter means omit it. Do not translate a request for a plan into authorization.
- Ask once for `review_policy.max_blocked_seconds`, including custom seconds. The default 300 needs confirmation. Use `-1` for indefinite human review and `0` to try permitted automatic decisions immediately. Positive seconds give a window to claim review with Enter. On expiry only eligible actions run. Without one the checkpoint stays pending and the process exits. Failed automatic review preserves the checkpoint for inspection. No wait limits tool runtime.
- Check every effective wait in `launch.review_waits`, including Inventory and `review_policy.stages.STAGE.max_blocked_seconds` overrides. Any nonzero wait requires attached stdin and stdout at launch. Piping `run` to another command breaks this requirement. A captured plan may target a separate terminal with `--launch-context terminal`. Keep the approved policy unchanged.
- Assembly requires a confirmed manifest `genome_size_estimate` in bases or prior locally executed Survey. Survey runs **GenomeScope 1.0**, which fits **diploid (`ploidy = 2`)** inputs only. Request confirmed `shared_parameters.species_facts.ploidy` (positive integer); do not assume diploidy. For local diploid Survey with reads, request `genome_survey.survey_parameters.kmer_size` (positive integer) and `hash_size` (nonempty string) — even when `genome_size_estimate` is also set — and do not pass a `read_length` field (mean read length is measured automatically from matching QC totals or SeqKit). For non-diploid samples (`ploidy != 2`), require a confirmed `genome_size_estimate` in the manifest and omit `genome_survey.survey_parameters`. Do not preselect Assembly tools or tool arguments; selection is deferred.
- For Dedup confirm `automatic_purge_approved` explicitly and `coverage_mode` (`read_depth` by default needs compatible supporting long reads; `self_alignment` may be requested for FASTA alone). Missing reads do not authorize a change. A refusal to purge does not constitute a successful purge.

For HiFi hifiasm parameter review, PQF V5.1 submits two standalone configurations. Approval covers only `exploratory`. Keep `recommended` for comparison. Never merge the lists or switch based on parameter counts. Report the selected track and the actual frozen settings when summarizing the run.

## Assembly resources

Before final validation, set the budget in the run config on plans that include Assembly. Preserve explicit user limits. For missing values, use the allocation for this job on the execution host. Check the scheduler allocation and any tighter container or process limits. A planning laptop, an entire shared node and a momentary free-memory reading cannot establish a job budget. If an explicit setting exceeds the allocation, report the conflict before launch.

- Set `assembly.threads` to the allowed positive integer thread count. This configures the executor.
- Set `assembly.memory_gb` to the positive total RAM budget in decimal GB. Convert per-CPU allocations to the job total before applying tighter limits. This guides the parameter advisor. It does not enforce a memory cap.
- Omit unknown values and empty blocks. Do not infer RAM from the sample size or use a default thread setting as proof of a CPU allocation. Include known budgets in the plan summary. Keep host identifiers, environment dumps and paths out of the model request.

If the user specified an output goal, set `assembly.output_goal` to `collapsed_primary` or `phased_haplotypes`. This conveys intent and does not change the chosen input roles. Optional `assembly.sample_evidence` accepts confirmed `inbred` (boolean), `adapter_status` (`untrimmed`, `trimmed`, `screened`) and measured `adapter_positive_read_fraction`, `organelle_read_fraction`, `contamination_read_fraction` (0–1) for the selected primary reads. Omit unknowns.

## Survey evidence and optional review

Preserve each confirmed asset's `sample_id` and `metadata.individual_id` and `metadata.sample_role` when known. Supported roles are `target`, `maternal`, `paternal`, `offspring` (also `F1`), `mixed`, and `unknown`. WGS and long-read surveys may come from different individuals. Use separate platform fits and compare them without requiring shared individual IDs.

Leave `genome_survey.expert_review` off unless requested. It runs once per local diploid Survey (`ploidy = 2` with `survey_parameters` and local execution enabled, when parameter recommendations are active) using the configured Gene Agent model on supplied local evidence only, without search. Check `summary.survey_expert_enabled` in `validate`, `draft.survey_expert_enabled` in `plan`, and any `plan.warnings` about skipped review. If a requested review is inactive, explain that it will be skipped and preserve the existing configuration. The expert returns one assembly size in bp with a rationale. Explicit operator size takes precedence. Keep species ploidy separate from the size of one haplotype for diploid assembly.

Optional `genome_survey.size_evidence` takes up to 32 user-supplied local records with `scientific_name`, `source`, `method` (`flow_cytometry` or `densitometry`), and positive integer `lower_bp` and `upper_bp` in haploid-equivalent bases, lower first. Only names matching `shared_parameters.species_facts.scientific_name` qualify. Keep these advisory records separate from an explicit `genome_size_estimate`. Omit unconfirmed measurements and sources.

## Host and knowledge

No environment variable or pre-existing YAML is required on first use. Check `gene-agent bootstrap --check` before host setup. The installed CLI normally creates `~/.config/gene-agent/envs.yaml` (under `XDG_CONFIG_HOME` if set) after confirmation in `gene-agent bootstrap`. Use `templates/envs.yaml.example` as the layout reference (Survey expects `genome_survey.kmer_count.jellyfish` with `jellyfish`/`seqkit`/`gzip` and `genome_survey.model.genomescope` with `Rscript`/`genomescope.R` from GenomeScope 1.0). For a known nonstandard mapping, use `GENE_AGENT_ENVS_CONFIG` with its absolute path; `--config PATH` only applies to that bootstrap invocation. Do not create or change bindings without consent. Never search the current workspace for credentials or copy a private configuration into it.

Check `plan.configuration.envs_config`, `envs_config_source`, `dotenv_path`, `model` and `model_source` before launch. Stop on an unexpected host or model. The user can enter optional model settings in the bootstrap wizard; secrets belong in the host's private environment, not the conversation. Never print secrets. A configured mapping does not prove tool or model availability. `plan` does not call the endpoint; `run` checks mandatory model readiness again.

Assembly uses built-in guidance. For optional paper cases, check `configuration` from `plan`: a run-specific `assembly.case_source` directory overrides host `GENE_AGENT_CASE_DIRECTORY` (absolute, also available via bootstrap update). Explicit `assembly.disable_cases: true` suppresses inheritance and cannot accompany a path. An unset source uses built-in guidance alone. Confirm the intended choice if unclear. Never drop an unreadable/empty library. Report the resolved source when relevant. Existing-assembly Dedup does not require a paper library.
