# Working with Gene Agent results

## Start from the figure

Read the request, figure and caption together. Separate the visual style to borrow from the quantities to measure in the user's data. For each panel identify the observation, groups, axes, units and denominator. One panel can draw on several steps. Use the paper's values only for an explicitly requested comparison.

Use published measurements or derive the requested values from source records. An aggregate cannot recover an individual distribution. If evidence is missing or incompatible, complete the supported parts, explain the gap and obtain authorization before running any additional analysis stage. Render and inspect the figure. Identify the sources and calculations briefly alongside the output.

## Find the data

For “compare my recent assemblies”, run `gene-agent list --json`. If the user named roots, restrict the search with `--data-dir DATA_ROOT` for each. If the run is already identified, go straight to inspect. Check `warnings` for missing projects. Use timestamps in the user's time zone. An assembly may have later steps. Keep each `(data_root, session_id)` together and inspect each candidate before comparing. If projects or samples leave the selection ambiguous, ask which runs to include.

Run `gene-agent inspect --session-id SESSION --data-dir DATA_ROOT --json`. Check `supervision_state`, `workflow_progress` and any error or pending review. Only a completed session with verified `final_assembly` establishes the final delivery. If it is null, describe the available stage evidence. Stop on a delivery integrity error.

Search `DATA_ROOT/runs/SESSION/artifacts/index.jsonl` by `artifact_type` across the run. `latest_relevant_artifacts` is a partial preview. Resolve `path_ref` from the run root. Distinguish repeated steps by `workflow_step_id`. Match references by `artifact_id` within the run and check the indexed path and digest. Follow `dependency_refs` where present. A shared session, filename or method alone cannot establish a shared sample or assembly version.

| Data needed | Published sources and how to connect them |
| --- | --- |
| Inputs and read lengths | Use `asset_registry` for raw files. For filtered reads, open `read_qc.read_set_manifest` (long), `read_qc.cleaned_short_reads.read_set_manifest` or `read_qc.cleaned_hic_reads.read_set_manifest`. Resolve each `members[].output_ref` through the index. Follow `source_registry_ref` and join `members[].source_asset_id` to `assets[].asset_id` for the original `sample_id` and `path`. Measure lengths in the selected files. |
| Read quality and totals | `read_qc.long_read_summary` contains `summary.num_seqs`, `summary.total_bases` and `summary.n50`. Check `read_set=post_filter` and follow `aggregate_stats_artifact_ref` for the SeqKit TSV. Paired reads may have `read_qc.fastp.json`. |
| k-mer counts and genome size | `genome_survey_result`, `genome_survey.kmer_hist`, `genome_survey.kmer_stats`, `genome_survey.read_stats`, `genome_survey.model_summary`, `genome_survey.model_parameters`, `genome_survey.expert_review` and [survey measurements and adopted estimates](#survey-results). |
| Assembly sequences, graphs and haplotypes | [Executed candidate](#viewing-an-assembly) (`draft_assembly.candidate`, `status=executed`), its `primary_output` and `native_outputs`. A draft FASTA has type `assembly.draft_assembly`. |
| Duplicated regions and retained sequences | `assembly_dedup.dups_bed`, `assembly_dedup.haplotigs` and optional `assembly_dedup.quast_report`. Check the delivery before attributing a change. |
| Candidate quality | Match `assembly_review.review_packet` → `candidates[].primary_output_ref.artifact_id` to the requested FASTA. Read that candidate's `metrics`, `signals` and `metric_refs_by_signal`. Reports include `assembly_review.quast_summary` and `assembly_review.busco_short_summary`. |
| Contacts and scaffolds | `hic_scaffolding.review_bundle`, `hic_scaffolding.qc_report`, `hic_scaffolding.contact_map`, `hic_scaffolding.chromosome_scaffolded_assembly`. |
| Gap changes | `gapcloser.details`, `gapcloser.validation`, `gapcloser.assembly`. |
| Telomeres and patches | `t2t.status_summary`, `t2t.assembly_telomere_scan`, `t2t.patch_records`, `t2t.patched_assembly`. |
| Polishing and alignments | `base_polish.comparison`, `base_polish.before_paf`, `base_polish.after_paf`, `base_polish.assembly`. |

## Viewing an assembly

For the final delivery, use `final_assembly.primary_output_path` and `final_assembly.candidate_bundle_path`. For an earlier delivery, match the completed step's `resource_delivered` event for `summary.resource_type=assembly` in `ledger/events.jsonl` to the index using the `primary_output_ref` and `candidate_bundle_ref` roles. A `reused` delivery retained an earlier assembly. Do not count it as a new measurement.

The candidate's `input_member_ids.primary` may refer to registry assets or filtered read artifact IDs. For the latter, follow the read-set manifest back to the source assets. Use `native_outputs[].native_role` and `artifact_ref.path_ref` for associated files. Phased Hifiasm uses hap1 as primary. Keep hap2 separate.

Read the FASTA directly for record lengths and counts. State any length cutoff. Label N50 by the actual record type. Use “sequence N50” if contig or scaffold status is unknown. Viewing requires no Review or species database.

## Survey results

In `genome_survey_result`, check `input_asset_refs` for the source inputs. Distinguish `measured_estimates` and `survey_assessment` (`producer`, `validation`, `decision_reason`, `warnings`, `model_fit`, `intervals`) from the adopted `genome_size_prior` and `genome_size_source`. A `review_required` measurement may be withheld even after stage completion, while an explicit manifest prior can still apply. Non-diploid runs with an explicit prior skip GenomeScope 1 (`genomescope_requires_diploid_input`, `metadata.result_kind=provided_only`). Keep the original measurements separate from the expert estimate.

To explain fit reliability or warnings, inspect `metadata.read_counts`, `metadata.count_audit` (expected k-mer windows, Jellyfish `Total`, histogram mass, tail loss, detected peak pair) and `metadata.model_parameters` (fitted `kmercov`, `r1`, `length` and standard errors). `metadata.long_read_profiles` holds optional per-platform HiFi/ONT profiles bound to Assembly reads by exact member IDs. Compare their size, repeat and heterozygosity intervals with the primary survey even across individuals. Keep these advisory ranges separate from adopted genome size and read depth.

For expert review, compare `execution.survey_expert_enabled` with the published `genome_survey_result` provenance and `metadata.expert_review`. The expert returns a positive integer `genome_size_bp` and rationale. An adopted estimate has `decision_reason=expert_estimate`. Operator size takes precedence. For a diploid, use the size of one haplotype and pass the ploidy separately. Missing or invalid expert output without an operator size fails the stage. Check `notes` and `metadata.expert_review.fit_validation` for the original fit diagnostics.

For Assembly parameter calls, check `assembly_advisors.parameters.calls[]` in `inspect --json`. A parsed proposal reports `parameter_decision=explicit` for specified settings or `defaults` for zero overrides. Read `summary` for the working assumptions and rationale, then report any `missing_info` as optional follow-up questions. Both proposals use the existing approval process. Report `failed` and `not_called` separately.

## Related-species comparisons only

Follow the review packet's `raw_refs.related_species_statistics_pack_ref` to `assembly_review.related_species_statistics_pack` for that step. For older packets without the link, require a unique match for the step and type. Check `status`, `source` and `notes`. In v2 use `metric_definitions` and `field_roots` for units and paths, `analysis_cohort.records` for data, and `computed_summary.metric_counts` and `target_position` for denominators and exclusions. `display_cohort` is a preview. Unavailable ranks are unknown. Do not apply v2 N50 or BUSCO conventions to v1.

## Optional diagnostics

For external cases, check `assembly_advisors` in `inspect --json`. A positive `calls[].case_count` means cases entered a request. A response alone does not establish adoption.

For a requested diagnostic report, `gene-agent inspect --session-id SESSION --data-dir DATA_ROOT --trace --json` writes session reports. Read `trace.stages[].quality_observations` by `workflow_step_id`. Success or missing warnings do not certify quality.
