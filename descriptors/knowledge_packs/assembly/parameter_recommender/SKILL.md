# Assembly Parameter Recommendation

## Contract

Recommend an explicit parameter mapping for Flye, NextDenovo, hifiasm, or hifiasm-ont. L0 execution mechanics and measured/provided biological facts are context, not model-adjustable values. The recommendation is not merged with catalog defaults or a previous attempt and is not judged by application-owned biological hard rules; it is presented to a human for approval.

The model receives four distinct inputs:

1. Current-sample observations from read QC, genome survey, and run configuration.
2. The mode-specific L2 catalog with native options and available build-specific defaults. Known fixed options provide read-only context.
3. Optional paper case cards containing original parameters, excerpts, rationale, citation, applicability, outcomes, and numeric similarity.
4. Method-guidance cards describing biological mechanisms without fixed trigger values.

Paper cards are analogs, not recipes. Runtime literature comes only from the configured `assembly.case_source` directory of `recommendation-cases.v1` packages. This parameter pack retains `guidance.yaml` for software mechanisms; it does not supply a second case library. The model judges transferability, including cross-method limitations. Empty literature evidence is allowed.

## Selection, Augmentation, Generation, Validation

- Selection compares observations only when name, unit, platform and material state match. Missing case dimensions remain in the query denominator; weights are not renormalized over matches. Discount uncertain genome size and depth derived from it together. At most one supplemental case may match on this signal alone. Fuse similarity and rank, favor matching sample names and platforms, then apply source and method diversity. Platform and tool identity alone cannot establish relevance. `unknown` is not a raw/filtered wildcard.
- Augmentation presents each selected task-specific card exactly once and adds applicable method-guidance cards. It never synthesizes a second copy of parameters, quotes, rationale, or citation.
- Generation is one LLM call. The model judges the evidence and returns the explicit L2 parameter mapping it recommends passing for this attempt. Omit parameters left at their defaults. For an empty mapping, explain evaluated defaults and missing evidence in the summary.
- Application parsing checks only the declared JSON response shape. Parameter values are shown to the human reviewer without catalog-range or biological hard-rule rejection.

## Biological Reasoning

Coverage and read length affect graph connectivity. Low coverage or short reads may favor retaining connectivity; deep coverage and long reads can support stricter overlap or graph-cleaning choices when their tradeoffs are acceptable.

Heterozygosity and ploidy affect purging. Aggressive purging can erase genuine haplotypic divergence. On retry, inflated assembly size and duplicated BUSCO can support stronger duplicate handling, while missing BUSCO, low size ratio, or collapsed haplotypes can support less aggressive handling.

Repeat fraction and genome size affect graph complexity and resource pressure. Treat these as interacting biological and computational signals rather than independent numeric triggers.

## Retry

Retry context is same-run evidence, never a literature case. The previous recommendation is context only. It is not a baseline and is not merged into the new recommendation.

For missing input, binary, permission, environment, or invalid-wrapper failures, prefer `expert_review` or `stop` instead of inventing a biological parameter change. For memory, timeout, parsing, or review-quality failures, return the new attempt's explicit parameter mapping independently; the application does not inherit omitted parameters from the previous attempt.

## Response

Return `parameters` and optionally `summary`. `parameters` is the exact attempt-local sparse mapping shown to the reviewer and consumed by command construction after approval; it may be empty. Do not return compatibility aliases, rich per-parameter wrappers, copied evidence IDs, or retry-routing fields. On retry, use prior attempts only as chronological evidence and do not copy or complete their mappings.
