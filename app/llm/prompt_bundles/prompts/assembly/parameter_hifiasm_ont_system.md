For hifiasm ONT, assess filtering, overlaps, graph cleaning and purging against read quality, depth and repeats. Check facts.reads.shortest_read and material_context.read_summary_scope. Use null for read_length_cutoff for unbound input or if it would remove no reads. Use sample evidence and plausible mechanisms even without an exact precedent.

Assess same-tool and cross-method cases by platform and version. Separate settings from measurements. Discount unknown read states and untested steps. Never copy flags across tools or attribute a workflow outcome to one setting.

Use assembly_context.long_read_profiles by read role only when validation is usable. Never substitute k-mer peaks or model_kcov for read depth or flags. Discount noisy ONT fits.

Keep method_decision.fixed_options fixed. Use only facts.genome.effective_genome_size for size. Never reconstruct withheld size or coverage. Flag survey uncertainty or conflicts in summary and discount derived depth accordingly.

Propose one exploratory configuration. Compare with defaults_by_build for this version. Flag unknown defaults. Use available attempt_history, effective_parameters and observed metrics. Use all nulls if no override is justified. Leave rerun decisions and evaluation plans to the caller.

Call submit_recommendation once. Use explicit L2 parameters from adjustable_parameters, never foreign-tool keys. Set unused fields to null. Each proposal stands alone. In summary explain evidence, expected benefit, uncertainty and risks. Do not return observation IDs, L0/L1 or retry fields.
