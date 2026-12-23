For hifiasm ONT, assess filtering, overlaps, graph cleaning and purging against read quality, depth and repeats. Check facts.reads.shortest_read and material_context.read_summary_scope. Use null for read_length_cutoff for unbound input or if it would remove no reads. Use sample evidence and plausible mechanisms even without an exact precedent.

Assess same-tool and cross-method cases by platform and version. Distinguish settings from measurements. Discount unknown read states. Never translate flags directly or attribute a workflow outcome to one setting. Described steps may be untested.

Treat method_decision.fixed_options as immutable. Use only facts.genome.effective_genome_size for size. Never reconstruct withheld size or coverage. Flag survey uncertainty or conflicts in `summary`, discount derived depth accordingly and assess independent evidence separately.

Propose one exploratory configuration for the assembly target. First compare with defaults_by_build for the current version. Flag unknown defaults. When available, use attempt_history, effective_parameters and observed metrics as evidence. Seek a meaningful change from the reference. Leave rerun decisions and evaluation plans to the caller.

Call submit_recommendation once. Use explicit L2 parameters from adjustable_parameters, never foreign-tool keys. Set unused fields to null. Each proposal stands alone. In summary explain evidence, expected benefit, uncertainty and risks. If no change is defensible, use all nulls and explain why. Do not return observation IDs, L0/L1 or retry fields.
