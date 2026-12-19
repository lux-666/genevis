# Finding stage results

1. Run `gene-agent inspect --session-id SESSION --data-dir DATA_ROOT --json`. Read `supervision_state`, `workflow_progress`, and the current review or error if reported. Only for a completed session with no delivery integrity error, use `final_assembly.primary_output_path` and report its `stage`, `workflow_step_id`, and `delivery_mode`. If `final_assembly` is null, report the available state and evidence.
2. For a specific stage result, use the step ID from the reported status or the frozen plan in `DATA_ROOT/runs/SESSION/control/run_config.json`. Look in `DATA_ROOT/runs/SESSION/artifacts/index.jsonl` for entries for that step under `artifacts/steps/<workflow_step_id>/<stage>/`. Match the registered `artifact_type` and resolve its `path_ref` from the run root. Use the index for a full lookup even if the inspect summary already lists some recent artifacts. The step ID distinguishes repeated stages.
3. For a result with multiple candidates, distinguish attempts from the delivered output. Follow the candidate and output references in the final delivery or the occurrence's `resource_delivered` event in `ledger/events.jsonl`. A `reused` delivery retained an existing assembly. A newer candidate file alone does not establish adoption.

## Survey results

`execution.survey_expert_enabled` reports the frozen policy when available. Find the relevant `genome_survey_result` in `latest_relevant_artifacts` or the step index. Read `measured_estimates`, `survey_assessment` (intervals, warnings, validation and decision reason) and `metadata.expert_review`. Explain whether the review took place and whether a usable opinion was returned. Missing evidence is unknown. Avoid quoting raw prompts or responses.

Report `genome_size_prior` and `genome_size_source` as the adopted value and source. A `review_required` measurement may be withheld even after a successful step. An explicit prior can still apply. Never promote `advisory_candidate` or treat a missing value as zero.

## Optional diagnostics

When asked whether external cases contributed, check `assembly_advisors` in `inspect --json`. A positive `calls[].case_count` means cases were included in the request. A response alone does not establish adoption. Report missing evidence as unknown.

For a requested diagnostic report, `gene-agent inspect --session-id SESSION --data-dir DATA_ROOT --trace --json` writes session reports. Read `trace.stages[].quality_observations` for each `workflow_step_id`. A successful execution may have warnings. Missing or unrecognized warnings do not certify quality.

## What to look for by stage

Available outputs depend on the methods actually run and the decisions recorded for that step.

| Stage | Common results to look for |
| --- | --- |
| `inventory` | Registered sample assets and input identities. |
| `read_qc` | Long-read summary (`read_qc.long_read_summary`), aggregate SeqKit TSV, approved filter outputs, and fastp reports when those methods ran. |
| `genome_survey` | k-mer histogram (`genome_survey.kmer_hist`) and GenomeScope2 model summary (`genome_survey.model_summary`). |
| `assembly` | Draft FASTA (`assembly.draft_assembly`), candidate bundle, and native outputs such as GFA where supported. |
| `assembly_dedup` | Candidate FASTAs and executed candidate bundles. QUAST comparisons may also be available. Check the delivery to see whether a candidate was adopted or the source retained. |
| `assembly_review` | Candidate comparison, QUAST/BUSCO summaries, `related_species_statistics_pack.json`, and available figures with types starting `assembly_review.figure.`. Use the statistics JSON for downstream plotting. |
| `hic_scaffolding` | Scaffold FASTA, review bundle, and available contact map and QC products. |
| `gapcloser` | Candidate FASTA and gap-fill details or a recorded decision to retain the source. |
| `t2t` | Candidate assembly, reconstruction or end-support evidence, and validation tables where produced. |
| `base_polish` | Polished candidate FASTA and paired source/candidate alignment evidence where produced. |

Stage products are published under `artifacts/`. `work/` holds temporary tool files, and `reports/` contains operator views. When citing results, give the registered path and describe whether it was a candidate, a comparison, or the delivered result.
