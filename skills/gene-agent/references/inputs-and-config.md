# Inputs and configuration

Use `manifest.yaml` to register sample facts and files. Use `run.json` to request stages in order and set their execution, parameters, and review policy. The CLI adds Inventory as the first step. Repeated stages in `requested_stages` are separate steps. Resolve relative paths from the directory of the file that declares them.

## Pick a starting point

Start with the release Skill's `templates/` directory. It contains the contig pair, the existing assembly manifest, the Dedup config, and the host environment example. A source checkout matching the CLI version provides the same files and the remaining templates below under `docs/examples/`. Copy the chosen files to the user's working directory and replace sample values. The minimal drafts below cover common starting points when a template is unavailable.

| Starting material and goal | Manifest template | RunConfig template |
| --- | --- | --- |
| Raw long reads to contigs | `contig_manifest.template.yaml` | `contig_run_config.template.json` |
| Existing assembly for quality review | `existing_assembly_manifest.template.yaml` | `assembly_review_run_config.template.json` |
| Existing assembly for Dedup | `existing_assembly_manifest.template.yaml` | `dedup_run_config.template.json` |
| Existing assembly and Hi-C pairs for scaffolding | `hic_manifest.template.yaml` | `hic_run_config.template.json` |
| Existing assembly and long reads for GapCloser | `gapcloser_manifest.template.yaml` | `gapcloser_run_config.template.json` |
| Existing assembly and HiFi reads for T2T or Base Polish | `hifi_finishing_manifest.template.yaml` | `t2t_run_config.template.json`, `base_polish_run_config.template.json`, or `finishing_run_config.template.json` |
| HiFi reads and Hi-C pairs for the complete route | `hifi_complete_manifest.template.yaml` | `hifi_complete_run_config.template.json` |

- Confirm the sequencing platform and the role of each input. Register Illumina or Hi-C pairs by lane with `paired_reads: [{r1: PATH, r2: PATH}]`. Ask the user for ambiguous mate pairing. For mixed, joint, or Trio inputs consult `docs/user_guide/materials-and-assembly.md` in the matching source checkout.
- Assembly needs a genome-size estimate from the manifest or a preceding locally executed Genome Survey. The Assembly stage selects and approves its method. For a contig run through Dedup, stop the template's stage list at `assembly_dedup` and omit the unused `assembly_review` block. When Review is requested, provide the NCBI scientific name in `user_metadata.target_species` and configure its databases on the host.
- Dedup `read_depth` needs the corresponding long reads. With only a FASTA, discuss `self_alignment` and obtain explicit purge approval if the user wants an actual purge attempt. A template can contain approvals or stages beyond what the user requested, so confirm them before use.
- Use `gene-agent validate --manifest MANIFEST --run-config RUN_CONFIG` on the finished drafts. Preserve the user's review waits when preparing the launch.

## Assembly knowledge

For a run containing `assembly`, report `assembly.method_route_advisor` and `assembly.parameter_advisor` separately. Both default to `advisor`. Preserve explicit `deterministic_baseline` settings. Skip the case-source question for runs without Assembly or with both advisors disabled.

The wheel includes software guidance. Paper cases are a separate host directory. For an advisor run, preserve the configured `assembly.case_source`, resolving it relative to the RunConfig file. When drafting a config, reuse the user's established case directory for this project if known. If the choice is unspecified, ask for the local directory or an explicit run with built-in guidance alone. Honor a deliberate no-cases control. Never silently drop a missing or broken source, or choose a directory just because it exists.

Before launch, check the resolved directory with the Python environment that provides `gene-agent`, from outside the source checkout. Pass its absolute path as the last argument.

```bash
python -c 'import sys; from app.knowledge.assembly_cases import load_case_papers; papers = load_case_papers(sys.argv[1]); print(len(papers), "papers", sum(len(p.cases) for p in papers), "cases", sum(c.parameter_eligible for p in papers for c in p.cases), "parameter-eligible")' "/absolute/path/to/cases"
```

For a case-backed run, resolve load errors or an empty library before starting. If zero cases are parameter-eligible, explain that limitation. Record the resolved path in the draft's `assembly.case_source` when enabling cases. The live directory is read again for each new recommendation.

## Host setup

Use the same absolute path for the active machine config in both bootstrap and later runs. Set `GENE_AGENT_ENVS_CONFIG` to that path. With the required external tools installed, use `gene-agent bootstrap --config PATH` or copy and edit the supplied `envs.yaml.example`. Host paths and tools belong in this config. Enable database and AutoHiC groups only for hardware and data already configured on this host. The CLI checks dependencies for the requested workflow before it freezes the run.

## Minimal drafts without a source checkout

For an existing FASTA, use this manifest shape. Replace the example session ID and file path.

```yaml
session_id: existing-assembly-01
assets:
  - asset_type: assembly_fasta_registered
    paths: [./assembly.fasta]
```

For explicitly approved, FASTA-only Dedup using the deterministic self-alignment route, pair that manifest with this RunConfig. The example waits for human input. Set the wait to the user's chosen policy.

```json
{
  "requested_stages": [{"stage": "assembly_dedup", "allow_local_execution": true}],
  "assembly_dedup": {
    "automatic_purge_approved": true,
    "coverage_mode": "self_alignment",
    "recommendation_mode": "deterministic_baseline"
  },
  "review_policy": {"max_blocked_seconds": -1}
}
```

For Review instead, add the user's `user_metadata.target_species` to the existing-assembly manifest and request `assembly_review` with confirmed local execution and review settings.

For Read QC starting from raw long reads, use the manifest below. The example assumes the user confirmed PacBio HiFi. Request `read_qc` with confirmed local execution. Add later stages according to the goal and ask for their required inputs.

```yaml
session_id: reads-qc-01
assets:
  - asset_type: raw_long_reads
    paths: [./reads.fastq.gz]
    platform: pacbio_hifi
```
