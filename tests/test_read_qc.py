"""Tests for the Phase 2 read_qc SeqKit stats slice."""

from __future__ import annotations

import csv
import inspect
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from app.control.stage_seeds import stage_seeds_from_run_config
from app.execution.lifecycle import load_method_executions, run_method_attempts
from app.graph.builder import build_graph
from app.integrity import sha256_file
from app.schemas.artifacts import ArtifactMeta
from app.schemas.descriptors import DescriptorRegistry
from app.schemas.resource_ref import ResourceRef
from app.schemas.run_config import RunConfig
from app.schemas.state import initial_state
from app.stages.read_qc.builder import build_stage
from app.stages.read_qc.method_application import seqkit_length_filter, seqkit_stats
from app.stages.read_qc.method_application.fastp import (
    collect_fastp_artifacts,
    fastp_lifecycle,
    freeze_fastp_attempt,
)
from app.stages.read_qc.method_application.seqkit_length_filter import (
    build_seqkit_length_filter_graph,
)
from app.stages.read_qc.method_application.seqkit_stats import build_seqkit_stats_graph
from app.stages.read_qc.pairs import resolve_qc_pairs
from app.stages.read_resolution import resolve_hic_pairs
from app.storage.artifacts import publish_artifact_record, read_artifact_records
from app.storage.audit import audit_run_storage
from app.storage.frozen_inputs import freeze_session_inputs
from app.storage.ledger import Ledger
from app.storage.paths import SessionPaths
from tests.data_v2 import v2_run_dir


def _read_qc_workflow_steps(
    *,
    include_genome_survey: bool = True,
    filter_method: str = "read_qc.length_filter.skip",
) -> list[dict]:
    steps = [
        {
            "step_id": "step-000-inventory",
            "stage": "inventory",
            "allow_local_execution": False,
            "selected_method_names": [],
        },
        {
            "step_id": "step-001-read_qc",
            "stage": "read_qc",
            "allow_local_execution": True,
            "selected_method_names": [
                "read_qc.long_read_stats.seqkit_stats",
                filter_method,
            ],
        },
    ]
    if include_genome_survey:
        steps.append(
            {
                "step_id": "step-002-genome_survey",
                "stage": "genome_survey",
                "allow_local_execution": False,
                "selected_method_names": [
                    "genome_survey.kmer_count.jellyfish",
                    "genome_survey.model.genomescope",
                ],
            }
        )
    return steps


def _write_phase4_smoke_fixture(root: Path) -> tuple[Path, Path]:
    fixture = root / "smoke.fastq"
    fixture.write_text(
        "@read_1\nACGTACGTACGTACGTACGTACGTACGTACGT\n+\n"
        "IIIIIIIIIIIIIIIIIIIIIIIIIIIIIIII\n"
        "@read_2\nACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGT\n+\n"
        "IIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIII\n"
        "@read_3\nACGTACGTACGTACGTACGTACGT\n+\n"
        "IIIIIIIIIIIIIIIIIIIIIIII\n",
        encoding="utf-8",
    )
    manifest = root / "read_qc_manifest.yaml"
    manifest.write_text(
        "session_id: phase4-readqc-smoke\n"
        "sample_id: phase4_smoke\n"
        "assets:\n"
        "  - asset_type: raw_long_reads\n"
        "    paths:\n"
        f"      - {json.dumps(str(fixture))}\n"
        "    platform: cycloneseq\n"
        "    layout: single\n"
        "    format: fastq\n"
        "    compression: none\n",
        encoding="utf-8",
    )
    return fixture, manifest


class ReadQCSeqKitDescriptorTests(unittest.TestCase):
    def test_descriptor_registry_loads_seqkit_stats_method(self):
        registry = DescriptorRegistry.load(Path("descriptors/registry.yaml"))

        self.assertIn("seqkit", registry.packages)
        self.assertIn("read_qc.long_read_stats.seqkit_stats", registry.methods)
        method = registry.methods["read_qc.long_read_stats.seqkit_stats"]
        self.assertEqual(method.stage, "read_qc")
        self.assertEqual(method.package_ref, "seqkit")
        self.assertIn(
            "read_qc.long_read_stats.seqkit_stats", registry.by_stage["read_qc"]
        )

    def test_descriptor_registry_loads_length_filter_candidates(self):
        registry = DescriptorRegistry.load(Path("descriptors/registry.yaml"))

        expected = {
            "read_qc.length_filter.seqkit_seq": "seqkit",
        }
        for method_name, package_name in expected.items():
            self.assertIn(package_name, registry.packages)
            self.assertIn(method_name, registry.methods)
            self.assertEqual(registry.methods[method_name].package_ref, package_name)
            self.assertIn(method_name, registry.by_stage["read_qc"])


class ReadQCSeqKitStageTests(unittest.TestCase):
    def test_outer_graph_routes_to_method_subgraphs(self):
        outer_nodes = set(build_stage().get_graph().nodes)
        stats_nodes = set(build_seqkit_stats_graph().get_graph().nodes)
        filter_nodes = set(build_seqkit_length_filter_graph().get_graph().nodes)

        self.assertIn("seqkit_stats", outer_nodes)
        self.assertIn("seqkit_length_filter", outer_nodes)
        self.assertNotIn("make_fofn", outer_nodes)
        self.assertNotIn("freeze_seqkit_attempt", outer_nodes)
        self.assertNotIn("maybe_run_length_filter", outer_nodes)
        self.assertIn("freeze", stats_nodes)
        self.assertIn("run", stats_nodes)
        self.assertIn("collect", stats_nodes)
        self.assertIn("freeze", filter_nodes)
        self.assertIn("run", filter_nodes)
        self.assertIn("collect", filter_nodes)

    def test_method_subgraphs_do_not_import_parent_stage_modules(self):
        for module in [seqkit_stats, seqkit_length_filter]:
            source = inspect.getsource(module)
            self.assertNotIn("app.stages.read_qc.nodes", source)
            self.assertNotIn("app.stages.read_qc.routing", source)

    def _write_registry(self, tmpdir: str, *, assets: list[dict]) -> Path:
        normalized_assets = []
        for asset in assets:
            normalized = dict(asset)
            source = Path(str(normalized["path"]))
            if source.is_file():
                normalized.setdefault("size_bytes", source.stat().st_size)
                normalized.setdefault("checksum", sha256_file(source))
                normalized.setdefault("checksum_status", "ready")
            normalized_assets.append(normalized)
        path = Path(tmpdir) / "registry.json"
        path.write_text(
            json.dumps({"session_id": "s1", "assets": normalized_assets}, indent=2),
            encoding="utf-8",
        )
        return path

    def _publish_registry_ref(
        self,
        data_dir: str,
        session_id: str,
        registry_path: str | Path,
    ) -> dict:
        paths = SessionPaths.from_run_dir(data_dir)
        source = paths.workflow_step_work_path(
            "step-000-inventory",
            "inventory",
            f"asset_registry_{os.urandom(4).hex()}.json",
        )
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            Path(str(registry_path)).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        artifact = ArtifactMeta.from_file(
            source,
            stage="inventory",
            method_name="inventory.register_assets",
            artifact_type="asset_registry",
        )
        published = publish_artifact_record(data_dir, session_id, artifact)
        return published.ref.model_dump(mode="json")

    def _state(self, tmpdir: str, registry_ref: str | None):
        state = initial_state(
            session_id="s1",
            input_manifest_ref="control/manifest.yaml",
            data_dir=str(v2_run_dir(tmpdir, "s1")),
            workflow_steps=_read_qc_workflow_steps(),
        )
        state["current_stage"] = "read_qc"
        state["workflow_step_index"] = 1
        state["entered_workflow_step_index"] = 1
        state["asset_registry_ref"] = (
            self._publish_registry_ref(state["data_dir"], "s1", registry_ref)
            if registry_ref is not None
            else None
        )
        return state

    @staticmethod
    def _set_filter_roster(state: dict, method_name: str) -> None:
        state["workflow_steps"][1]["selected_method_names"] = [
            "read_qc.long_read_stats.seqkit_stats",
            method_name,
        ]

    def _fake_seqkit_bin(self, tmpdir: str) -> Path:
        bin_dir = Path(tmpdir) / "bin"
        bin_dir.mkdir()
        seqkit = bin_dir / "seqkit"
        seqkit.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "stats" ] && [ "$2" = "-a" ] && [ "$3" = "-T" ]; then\n'
            "  printf 'file\\tformat\\ttype\\tnum_seqs\\tsum_len\\tmin_len"
            "\\tavg_len\\tmax_len\\tN50\\tQ20(%%)\\tQ30(%%)\\tAvgQual\\n'\n"
            "  shift 3\n"
            '  for input in "$@"; do\n'
            '    if [ "$input" = "-" ]; then\n'
            "      totals=$(awk '/^[@>]/ { count++; fastq=($0 ~ /^@/); "
            "getline; bases+=length($0); if (fastq) { getline; getline } } "
            "END { print count+0, bases+0, count ? bases/count : 0 }')\n"
            "      set -- $totals; reads=$1; bases=$2; avg=$3\n"
            '      if [ "$reads" -eq 0 ]; then min=0; avg=0.0; max=0; n50=0; '
            "q20=0.0; q30=0.0; avgqual=0.0; format=; seq_type=; else min=4; "
            "max=4; n50=4; q20=75.0; q30=50.0; avgqual=18.5; "
            "format=FASTQ; seq_type=DNA; fi\n"
            "      printf '%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s"
            '\\t%s\\t%s\\t%s\\n\' "$input" "$format" "$seq_type" "$reads" '
            '"$bases" "$min" "$avg" "$max" "$n50" "$q20" "$q30" "$avgqual"\n'
            "    else\n"
            '      if [ -s "$input" ]; then reads=1; bases=4; min=4; avg=4.0; '
            "max=4; n50=4; q20=75.0; q30=50.0; avgqual=18.5; format=FASTQ; "
            "seq_type=DNA; else reads=0; bases=0; min=0; avg=0.0; max=0; n50=0; "
            "q20=0.0; q30=0.0; avgqual=0.0; format=; seq_type=; fi\n"
            "      printf '%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s"
            '\\t%s\\t%s\\t%s\\n\' "$input" "$format" "$seq_type" "$reads" '
            '"$bases" "$min" "$avg" "$max" "$n50" "$q20" "$q30" "$avgqual"\n'
            "    fi\n"
            "  done\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "seq" ]; then\n'
            '  if [ "$2" = "-m" ]; then\n'
            "    shift 3\n"
            '    if [ "${SEQKIT_TEST_EMPTY_FILTER:-}" = "1" ]; then exit 0; fi\n'
            "  else\n"
            "    shift\n"
            "  fi\n"
            '  cat "$@"\n'
            "  exit 0\n"
            "fi\n"
            "exit 2\n",
            encoding="utf-8",
        )
        seqkit.chmod(0o755)
        return bin_dir

    def _fake_fastp_bin(self, tmpdir: str) -> Path:
        """Create a deterministic fastp stand-in for lifecycle tests."""
        bin_dir = Path(tmpdir) / "fastp-bin"
        bin_dir.mkdir()
        fastp = bin_dir / "fastp"
        fastp.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, shutil, sys\n"
            "args = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
            "shutil.copyfile(args['--in1'], args['--out1'])\n"
            "shutil.copyfile(args['--in2'], args['--out2'])\n"
            "after_reads = 0 if os.environ.get('FASTP_TEST_EMPTY') else 3\n"
            "after_bases = 0 if os.environ.get('FASTP_TEST_EMPTY') else 12\n"
            "with open(args['--json'], 'w', encoding='utf-8') as handle:\n"
            "    json.dump({'summary': {'before_filtering': {\n"
            "        'total_reads': 4, 'total_bases': 16},\n"
            "        'after_filtering': {'total_reads': after_reads,\n"
            "        'total_bases': after_bases}}}, handle)\n"
            "with open(args['--html'], 'w', encoding='utf-8') as handle:\n"
            "    handle.write('<html>fastp test report</html>')\n",
            encoding="utf-8",
        )
        fastp.chmod(0o755)
        return bin_dir

    def _short_pair_state(
        self,
        tmpdir: str,
        *,
        selected: bool = True,
        asset_type: str = "raw_short_dna_reads",
    ) -> dict:
        root = Path(tmpdir)
        assets = []
        for lane in (1, 2):
            for mate in ("R1", "R2"):
                path = root / f"lane{lane}_{mate}.fastq"
                path.write_text(
                    f"@lane{lane}_{mate}\nACGT\n+\n!!!!\n", encoding="utf-8"
                )
                assets.append(
                    {
                        "asset_id": f"s1:{asset_type}:lane{lane}:{mate}",
                        "asset_type": asset_type,
                        "path": str(path),
                        "platform": "illumina",
                        "format": "fastq",
                        "metadata": {
                            "manifest_entry_ordinal": 0,
                            "pair_index": lane - 1,
                            "mate": mate,
                        },
                    }
                )
        registry = self._write_registry(tmpdir, assets=assets)
        steps = _read_qc_workflow_steps(include_genome_survey=False)
        if selected:
            steps[1]["selected_method_names"] = [
                "read_qc.long_read_stats.seqkit_stats",
                "read_qc.length_filter.skip",
                "read_qc.short_reads.fastp",
            ]
        state = self._state(tmpdir, str(registry))
        state["workflow_steps"] = steps
        fake_bin = self._fake_fastp_bin(tmpdir)
        state["stage_outputs"] = {
            "read_qc": {
                "execution_mode": "local",
                "env": {"PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"},
                "short_reads_request": {
                    "threads": 2,
                    "length_required": 30,
                    "preserve_hic_junction": True,
                },
            }
        }
        return state

    def test_run_config_fastp_seed_is_frozen_into_read_qc_only(self):
        config = RunConfig.model_validate(
            {
                "requested_stages": [
                    {"stage": "read_qc", "allow_local_execution": True}
                ],
                "read_qc": {
                    "short_reads": {"threads": 8},
                    "hic_reads": {"preserve_hic_junction": True},
                },
            }
        )
        seed = stage_seeds_from_run_config(config, shared_parameters=None)
        self.assertEqual(seed["read_qc"]["short_reads_request"]["threads"], 8)
        self.assertTrue(seed["read_qc"]["hic_reads_request"]["preserve_hic_junction"])

    def test_short_only_multilane_fastp_delivers_clean_resource(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result = build_stage().invoke(self._short_pair_state(tmpdir))

            self.assertEqual(result["supervision_state"], "completed")
            output = result["stage_outputs"]["read_qc"]
            self.assertEqual(output["short_reads_summary"]["lanes"], 2)
            self.assertEqual(output["short_reads_summary"]["total_reads_after"], 6)
            clean_pairs = output["short_reads_clean_pairs"]
            self.assertEqual(len(clean_pairs), 2)
            self.assertEqual([pair["pair_index"] for pair in clean_pairs], [0, 1])
            resource = result["resource_refs"]["short_reads"]
            self.assertEqual(len(resource["paths"]), 4)
            self.assertEqual(
                [pair["r1"]["mate"] for pair in resource["metadata"]["paired_members"]],
                ["R1", "R1"],
            )
            self.assertNotIn("long_reads", result["resource_refs"])

    def test_fastp_collect_recovers_after_work_cleanup_without_rerun(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._short_pair_state(tmpdir)
            state["stage_outputs"]["read_qc"]["status"] = "short_reads_fastp_planned"
            lifecycle = fastp_lifecycle("short_reads")
            frozen = freeze_fastp_attempt(state, "short_reads", lifecycle)
            frozen_state = {**state, "stage_outputs": frozen["stage_outputs"]}
            ran = run_method_attempts(frozen_state, lifecycle)
            ran_state = {**frozen_state, "stage_outputs": ran["stage_outputs"]}

            # First collection publishes immutable outputs. The replay below
            # must recover those outputs after the mutable attempt directory is
            # removed, and must not invoke fastp again.
            first = collect_fastp_artifacts(ran_state, "short_reads", lifecycle)
            self.assertEqual(
                first["stage_outputs"]["read_qc"]["short_reads_summary"][
                    "total_reads_after"
                ],
                6,
            )
            attempt = load_method_executions(ran_state, lifecycle)[0].attempt
            import shutil

            shutil.rmtree(attempt.working_dir)
            replay = collect_fastp_artifacts(ran_state, "short_reads", lifecycle)
            self.assertEqual(
                replay["stage_outputs"]["read_qc"]["short_reads_summary"][
                    "total_bases_after"
                ],
                24,
            )

    def test_derived_pair_payload_rejects_non_object_lane(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._short_pair_state(tmpdir)
            state["resource_refs"] = {
                "short_reads": {
                    "resource_type": "short_reads",
                    "paths": ["/tmp/short_reads.fastq"],
                    "source_stage": "read_qc",
                    "workflow_step_id": "step-001-read_qc",
                    "metadata": {"paired_members": [None]},
                }
            }
            with self.assertRaisesRegex(
                ValueError, "paired_members require read_set_manifest_ref"
            ):
                resolve_qc_pairs(state, "short_reads")

    def test_hic_fastp_freeze_preserves_junction_by_default(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._short_pair_state(tmpdir)
            pairs = resolve_qc_pairs(state, "short_reads")
            state["resource_refs"] = {
                "hic_reads": {
                    "resource_type": "hic_reads",
                    "paths": [
                        member["path"]
                        for pair in pairs
                        for member in (pair["r1"], pair["r2"])
                    ],
                    "source_stage": "inventory",
                    "workflow_step_id": "step-000-inventory",
                    "metadata": {
                        "asset_registry_ref": state["asset_registry_ref"],
                        "asset_ids": [
                            member["source_asset_id"]
                            for pair in pairs
                            for member in (pair["r1"], pair["r2"])
                        ],
                    },
                }
            }
            state["stage_outputs"]["read_qc"] = {
                "execution_mode": "local",
                "env": state["stage_outputs"]["read_qc"]["env"],
                "status": "hic_reads_fastp_planned",
                "hic_reads_request": {},
            }
            frozen = freeze_fastp_attempt(
                state, "hic_reads", fastp_lifecycle("hic_reads")
            )
            work = next(
                path
                for path in Path(state["data_dir"]).rglob("run_fastp.sh")
                if "hic_reads" in str(path)
            )
            self.assertIn("--disable_adapter_trimming", work.read_text())
            self.assertEqual(
                frozen["stage_outputs"]["read_qc"]["status"],
                "hic_reads_fastp_frozen",
            )

    def test_hic_fastp_clean_pairs_are_consumed_by_read_resolution(self):
        """The downstream Hi-C consumer must receive QC artifacts, not raw paths."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._short_pair_state(tmpdir, asset_type="hic_reads_registered")
            raw_pairs = resolve_qc_pairs(state, "hic_reads")
            raw_resource = ResourceRef(
                resource_type="hic_reads",
                paths=[
                    member["path"]
                    for pair in raw_pairs
                    for member in (pair["r1"], pair["r2"])
                ],
                source_stage="inventory",
                workflow_step_id="step-000-inventory",
                metadata={
                    "asset_registry_ref": state["asset_registry_ref"],
                    "paired_members": raw_pairs,
                    "asset_ids": [
                        member["source_asset_id"]
                        for pair in raw_pairs
                        for member in (pair["r1"], pair["r2"])
                    ],
                },
            )
            state["resource_refs"] = {"hic_reads": raw_resource.to_dict()}
            raw = resolve_hic_pairs(state)
            state["workflow_steps"][1]["selected_method_names"] = [
                "read_qc.hic_reads.fastp"
            ]
            state["stage_outputs"]["read_qc"] = {
                **state["stage_outputs"]["read_qc"],
                "hic_reads_request": {"preserve_hic_junction": True},
            }

            result = build_stage().invoke(state)
            self.assertEqual(result["supervision_state"], "completed")
            clean_resource = result["resource_refs"]["hic_reads"]
            clean_members = clean_resource["metadata"]["paired_members"]
            self.assertEqual(len(clean_members), 2)
            raw_path = str(Path(tmpdir) / "lane1_R1.fastq")
            repeated_pairs = resolve_qc_pairs(result, "hic_reads")
            self.assertTrue(repeated_pairs[0]["r1"]["artifact_ref"])
            self.assertEqual(
                repeated_pairs[0]["r1"]["compression"],
                "gzip",
            )
            resolved = resolve_hic_pairs(result, selection_anchor=raw_path)
            self.assertEqual(len(resolved), 2)
            for before, after in zip(raw, resolved, strict=True):
                for source, clean in ((before.r1, after.r1), (before.r2, after.r2)):
                    self.assertEqual(
                        (source.member_id, source.pair_index, source.mate),
                        (clean.source_asset_id, clean.pair_index, clean.mate),
                    )
            self.assertTrue(resolved[0].r1.read_artifact_ref)
            self.assertNotEqual(resolved[0].r1.path, raw_path)
            self.assertEqual(
                resolved[0].r1.source_asset_id,
                clean_members[0]["r1"]["source_asset_id"],
            )

    def test_fastp_zero_retention_fails_without_delivering_clean_resource(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._short_pair_state(tmpdir)
            state["stage_outputs"]["read_qc"]["env"]["FASTP_TEST_EMPTY"] = "1"
            result = build_stage().invoke(state)
            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertEqual(
                result["stage_outputs"]["read_qc"]["reason"], "no_reads_retained"
            )
            self.assertNotIn("short_reads", result.get("resource_refs") or {})
            self.assertTrue(
                result["stage_outputs"]["read_qc"]["short_reads_report_artifact_refs"]
            )

    def test_fastp_execution_failure_fails_occurrence_without_replacing_raw_resource(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._short_pair_state(tmpdir)
            raw_pairs = resolve_qc_pairs(state, "short_reads")
            raw_resource = ResourceRef(
                resource_type="short_reads",
                paths=[
                    member["path"]
                    for pair in raw_pairs
                    for member in (pair["r1"], pair["r2"])
                ],
                source_stage="inventory",
                workflow_step_id="step-000-inventory",
                metadata={
                    "asset_registry_ref": state["asset_registry_ref"],
                    "asset_ids": [
                        member["source_asset_id"]
                        for pair in raw_pairs
                        for member in (pair["r1"], pair["r2"])
                    ],
                    "paired_members": raw_pairs,
                },
            )
            state["resource_refs"] = {"short_reads": raw_resource.to_dict()}
            fastp = Path(tmpdir) / "fastp-bin" / "fastp"
            fastp.write_text("#!/bin/sh\nexit 17\n", encoding="utf-8")
            fastp.chmod(0o755)

            result = build_stage().invoke(state)

            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertEqual(result["stage_outputs"]["read_qc"]["status"], "failed")
            self.assertEqual(
                result["resource_refs"]["short_reads"], raw_resource.to_dict()
            )

    def test_hic_derived_member_tampering_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._short_pair_state(tmpdir, asset_type="hic_reads_registered")
            raw_pairs = resolve_qc_pairs(state, "hic_reads")
            state["resource_refs"] = {
                "hic_reads": ResourceRef(
                    resource_type="hic_reads",
                    paths=[
                        member["path"]
                        for pair in raw_pairs
                        for member in (pair["r1"], pair["r2"])
                    ],
                    source_stage="inventory",
                    workflow_step_id="step-000-inventory",
                    metadata={"paired_members": raw_pairs},
                ).to_dict()
            }
            with self.assertRaisesRegex(
                ValueError, "paired_members require read_set_manifest_ref"
            ):
                resolve_hic_pairs(state)

    def test_missing_asset_registry_fails_terminally(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            graph = build_stage()
            result = graph.invoke(self._state(tmpdir, None))

            self.assertEqual(result["current_stage"], "read_qc")
            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertIn("long_reads resolution failed", result["last_error"])
            self.assertIn("asset_registry_ref is missing", result["last_error"])

    def test_registry_without_raw_long_reads_fails_terminally(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_short_dna_reads:R1.fq",
                        "asset_type": "raw_short_dna_reads",
                        "path": str(Path(tmpdir) / "R1.fq"),
                    }
                ],
            )
            graph = build_stage()
            result = graph.invoke(self._state(tmpdir, str(registry)))

            self.assertEqual(result["current_stage"], "read_qc")
            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertIn("raw_long_reads", result["last_error"])

    def test_parent_graph_missing_raw_read_returns_lifecycle_state_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            missing = Path(tmpdir) / "missing.fastq"
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:missing.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(missing),
                    }
                ],
            )
            state = initial_state(
                session_id="s1",
                input_manifest_ref="control/manifest.yaml",
                data_dir=str(v2_run_dir(data_dir, "s1")),
                workflow_steps=_read_qc_workflow_steps(include_genome_survey=False),
            )
            state["current_stage"] = "read_qc"
            state["workflow_step_index"] = 1
            state["entered_workflow_step_index"] = 1
            state["asset_registry_ref"] = self._publish_registry_ref(
                state["data_dir"], "s1", str(registry)
            )
            Ledger(state["data_dir"]).create_session("s1", "control/manifest.yaml")

            result = build_graph(backend="memory", data_dir=str(data_dir)).invoke(
                state,
                config={"configurable": {"thread_id": "s1"}},
            )

            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertIn("missing", result["last_error"])
            run_dir = Path(result["data_dir"])
            report_ref = run_dir / "reports" / "current_status.json"
            self.assertFalse(report_ref.exists())
            rows = Ledger(run_dir).read_event_rows("s1")
            failure = next(
                row
                for row in rows
                if row["event_type"] == "stage_failed" and row["stage"] == "read_qc"
            )
            self.assertIn("missing", failure["summary"]["error"])
            artifact_index = run_dir / "artifacts" / "index.jsonl"
            artifact_types = (
                [
                    json.loads(line)["artifact_type"]
                    for line in artifact_index.read_text(encoding="utf-8").splitlines()
                ]
                if artifact_index.exists()
                else []
            )
            self.assertNotIn("operator_report.failed_terminal", artifact_types)

    def test_seqkit_stats_success_writes_artifacts_and_ledger(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq = Path(tmpdir) / "BGI_CycloneSEQ_sample.fastq.gz"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:BGI_CycloneSEQ_sample.fastq.gz",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                        "platform": "cycloneseq",
                        "format": "fastq",
                    }
                ],
            )
            fake_bin = self._fake_seqkit_bin(tmpdir)
            state = self._state(tmpdir, str(registry))
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    },
                }
            }

            graph = build_stage()
            result = graph.invoke(state)

            self.assertEqual(result["current_stage"], "genome_survey")
            self.assertEqual(result["stage_outputs"]["read_qc"]["status"], "completed")
            self.assertEqual(
                result["stage_outputs"]["read_qc"]["method_name"],
                "read_qc.long_read_stats.seqkit_stats",
            )
            stats_ref = Path(result["stage_outputs"]["read_qc"]["stats_artifact_ref"])
            self.assertTrue(stats_ref.exists())
            self.assertIn("num_seqs", stats_ref.read_text(encoding="utf-8"))
            summary = result["stage_outputs"]["read_qc"]["summary"]
            self.assertEqual(summary["num_seqs"], 1)
            self.assertEqual(summary["sum_len"], 4)
            self.assertEqual(summary["n50"], 4)
            self.assertEqual(summary["q20_percent"], 75.0)
            self.assertEqual(summary["q30_percent"], 50.0)
            self.assertEqual(summary["avg_qual"], 18.5)
            self.assertNotIn("stats_table", result["stage_outputs"]["read_qc"])
            self.assertNotIn("raw_long_reads_path", result["stage_outputs"]["read_qc"])
            self.assertNotIn("frozen_attempt_ref", result["stage_outputs"]["read_qc"])
            self.assertNotIn("execution_result", result["stage_outputs"]["read_qc"])
            self.assertNotIn("stats_output_path", result["stage_outputs"]["read_qc"])

            artifact_index = Path(result["data_dir"]) / "artifacts" / "index.jsonl"
            self.assertTrue(artifact_index.exists())
            artifact_events = [
                json.loads(line) for line in artifact_index.read_text().splitlines()
            ]
            artifact_types = {event["artifact_type"] for event in artifact_events}
            self.assertIn("read_qc.long_read_aggregate_stats", artifact_types)
            self.assertNotIn("read_qc.long_read_stats", artifact_types)
            self.assertIn("read_qc.long_read_summary", artifact_types)
            self.assertIn("command.stdout", artifact_types)
            self.assertIn("command.stderr", artifact_types)

            summary_ref = Path(
                result["stage_outputs"]["read_qc"]["summary_artifact_ref"]
            )
            self.assertTrue(summary_ref.exists())
            summary_payload = json.loads(summary_ref.read_text(encoding="utf-8"))
            self.assertEqual(
                summary_payload["method_name"], "read_qc.long_read_stats.seqkit_stats"
            )
            self.assertEqual(summary_payload["summary"]["num_seqs"], 1)

            ledger_events = [
                json.loads(line)
                for line in (Path(result["data_dir"]) / "ledger" / "events.jsonl")
                .read_text()
                .splitlines()
            ]
            event_types = [event["event_type"] for event in ledger_events]
            self.assertIn("attempt_started", event_types)
            self.assertIn("attempt_succeeded", event_types)
            self.assertIn("artifact_registered", event_types)
            dispositions = {
                event["summary"]["method_name"]: event["summary"]["disposition"]
                for event in ledger_events
                if event["event_type"] == "method_disposition_recorded"
            }
            self.assertEqual(
                dispositions,
                {
                    "read_qc.long_read_stats.seqkit_stats": "completed",
                    "read_qc.length_filter.skip": "completed",
                },
            )
            audit = audit_run_storage(result["data_dir"])
            self.assertGreaterEqual(
                audit["artifact_index"]["reachable_record_count"], 2
            )

    def test_summary_uses_ont_aggregate_quality_without_per_file_stats(self):
        from app.stages.read_qc.method_application.support import parse_seqkit_summary

        with tempfile.TemporaryDirectory() as tmpdir:
            aggregate_path = Path(tmpdir) / "aggregate_seqkit_stats.tsv"
            aggregate_path.write_text(
                "file\tformat\tnum_seqs\tsum_len\tavg_len\tQ20(%)\tQ30(%)\n"
                "-\tFASTQ\t5516977\t146133400261\t26487.9\t69\t37\n",
                encoding="utf-8",
            )

            summary = parse_seqkit_summary(aggregate_path, input_count=4)

        self.assertEqual(summary["files"], 4)
        self.assertEqual(summary["num_seqs"], 5_516_977)
        self.assertEqual(summary["sum_len"], 146_133_400_261)
        self.assertEqual(summary["q20_percent"], 69.0)
        self.assertEqual(summary["q30_percent"], 37.0)

    def test_multi_file_summary_uses_whole_read_set_aggregate_n50(self):
        from app.stages.read_qc.method_application.support import parse_seqkit_summary

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            aggregate_stats = root / "aggregate_seqkit_stats.tsv"
            header = "file\tnum_seqs\tsum_len\tmin_len\tavg_len\tmax_len\tN50\n"
            aggregate_stats.write_text(
                header + "-\t101\t11000\t100\t108.91\t1000\t100\n",
                encoding="utf-8",
            )

            summary = parse_seqkit_summary(aggregate_stats, input_count=2)

        self.assertEqual(summary["files"], 2)
        self.assertEqual(summary["num_seqs"], 101)
        self.assertEqual(summary["sum_len"], 11_000)
        self.assertEqual(summary["n50"], 100)

    def test_summary_accepts_seqkit_one_decimal_avg_len_rounding(self):
        from app.stages.read_qc.method_application.support import parse_seqkit_summary

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            aggregate = root / "aggregate_seqkit_stats.tsv"
            header = "file\tnum_seqs\tsum_len\tmin_len\tavg_len\tmax_len\tN50\n"
            aggregate.write_text(
                header + "-\t964731\t21165397525\t1\t21939.2\t100000\t30000\n",
                encoding="utf-8",
            )

            summary = parse_seqkit_summary(aggregate, input_count=1)

        self.assertEqual(summary["avg_len"], 21939.2)

    def test_aggregate_helper_streams_exact_inputs_into_one_seqkit_stats_invocation(
        self,
    ):
        from app.stages.read_qc.method_application.support import (
            seqkit_aggregate_length_commands,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            first = root / "A.fastq"
            second = root / "B.fastq"
            first.write_text("@A\nACGT\n+\n!!!!\n", encoding="utf-8")
            second.write_text("@B\nTGCA\n+\n!!!!\n", encoding="utf-8")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_seqkit = bin_dir / "seqkit"
            fake_seqkit.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "seq" ]; then\n'
                "  shift\n"
                '  cat "$@"\n'
                "  exit 0\n"
                "fi\n"
                'if [ "$1" = "stats" ] && [ "$2" = "-a" ] '
                '&& [ "$3" = "-T" ] && [ "$4" = "-" ]; then\n'
                "  cat >/dev/null\n"
                "  printf 'file\\tformat\\tnum_seqs\\tsum_len\\tmin_len\\tavg_len"
                "\\tmax_len\\tN50\\tQ20(%%)\\tQ30(%%)\\tAvgQual\\n'\n"
                "  printf -- '-\\tFASTQ\\t2\\t8\\t4\\t4.0\\t4\\t4\\t75\\t50"
                "\\t18.5\\n'\n"
                "  exit 0\n"
                "fi\n"
                "exit 2\n",
                encoding="utf-8",
            )
            fake_seqkit.chmod(0o755)
            aggregate = root / "aggregate_seqkit_stats.tsv"
            script = "set -euo pipefail\n" + seqkit_aggregate_length_commands(
                f"{first} {second}",
                aggregate_stats_path=aggregate,
            )

            subprocess.run(
                ["/bin/bash", "-c", script],
                check=True,
                env={
                    **os.environ,
                    "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                },
            )

            rows = list(
                csv.DictReader(
                    aggregate.read_text(encoding="utf-8").splitlines(),
                    delimiter="\t",
                )
            )
        self.assertEqual(
            rows,
            [
                {
                    "file": "-",
                    "format": "FASTQ",
                    "num_seqs": "2",
                    "sum_len": "8",
                    "min_len": "4",
                    "avg_len": "4.0",
                    "max_len": "4",
                    "N50": "4",
                    "Q20(%)": "75",
                    "Q30(%)": "50",
                    "AvgQual": "18.5",
                    "reads_lt_1000_fraction": "1.0",
                    "reads_lt_5000_fraction": "1.0",
                    "q40_percent": "0.0",
                    "read_mean_phred_p25": "0.0",
                    "read_mean_phred_p50": "0.0",
                    "read_mean_phred_p75": "0.0",
                }
            ],
        )

    def test_multi_file_summary_rejects_missing_aggregate_row(self):
        from app.stages.read_qc.method_application.support import parse_seqkit_summary
        from app.storage.paths import DataLayoutError

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            aggregate_stats = root / "aggregate_seqkit_stats.tsv"
            header = "file\tnum_seqs\tsum_len\tmin_len\tavg_len\tmax_len\tN50\n"
            aggregate_stats.write_text(header, encoding="utf-8")

            with self.assertRaisesRegex(DataLayoutError, "exactly one row"):
                parse_seqkit_summary(aggregate_stats, input_count=2)

    def test_summary_rejects_inconsistent_aggregate_totals(self):
        from app.stages.read_qc.method_application.support import parse_seqkit_summary
        from app.storage.paths import DataLayoutError

        with tempfile.TemporaryDirectory() as tmpdir:
            aggregate = Path(tmpdir) / "aggregate_seqkit_stats.tsv"
            header = "file\tnum_seqs\tsum_len\tavg_len\n"
            for row, error in (
                ("-\t0\t4\t0\n", "invalid read totals"),
                ("-\t1\t4\t7\n", "avg_len"),
            ):
                with self.subTest(row=row):
                    aggregate.write_text(header + row, encoding="utf-8")
                    with self.assertRaisesRegex(DataLayoutError, error):
                        parse_seqkit_summary(aggregate, input_count=1)

    def test_fasta_seqkit_quality_metrics_are_not_applicable(self):
        from app.domains.parameter_recommendation.facts import build_canonical_facts
        from app.stages.read_qc.method_application.support import parse_seqkit_summary

        with tempfile.TemporaryDirectory() as tmpdir:
            aggregate_path = Path(tmpdir) / "fasta_aggregate.tsv"
            aggregate_path.write_text(
                "file\tformat\tnum_seqs\tsum_len\tmin_len\tavg_len\tmax_len"
                "\tN50\tQ20(%)\tQ30(%)\tAvgQual\n"
                "-\tFASTA\t1\t100\t100\t100\t100\t100\t0\t0\t0\n",
                encoding="utf-8",
            )
            summary = parse_seqkit_summary(aggregate_path, input_count=1)

        self.assertIsNone(summary["q20_percent"])
        self.assertIsNone(summary["q30_percent"])
        self.assertIsNone(summary["avg_qual"])
        facts = build_canonical_facts(
            shared_parameters=None,
            read_qc_output={"summary": summary},
            genome_survey_result=None,
        )
        self.assertIsNone(facts.reads.q20_fraction)
        self.assertIsNone(facts.reads.mean_quality)

    def test_empty_fastq_quality_metrics_are_canonicalized_from_blank_or_zero_cells(
        self,
    ):
        from app.stages.read_qc.method_application.support import parse_seqkit_summary

        header = (
            "file\tformat\tnum_seqs\tsum_len\tmin_len\tavg_len\tmax_len"
            "\tN50\tQ20(%)\tQ30(%)\tAvgQual\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            aggregate_stats = root / "aggregate_seqkit_stats.tsv"

            for raw_quality_cells in ("\t\t\t", "\t0\t0.0\t0"):
                with self.subTest(raw_quality_cells=raw_quality_cells):
                    aggregate_stats.write_text(
                        header
                        + "-\tFASTQ\t0\t0\t0\t0.0\t0\t0"
                        + raw_quality_cells
                        + "\n",
                        encoding="utf-8",
                    )
                    summary = parse_seqkit_summary(aggregate_stats, input_count=1)
                    self.assertEqual(summary["q20_percent"], 0.0)
                    self.assertEqual(summary["q30_percent"], 0.0)
                    self.assertEqual(summary["avg_qual"], 0.0)

    def test_empty_fasta_with_blank_seqkit_format_keeps_quality_inapplicable(self):
        from app.stages.read_qc.method_application.support import parse_seqkit_summary

        header = (
            "file\tformat\tnum_seqs\tsum_len\tmin_len\tavg_len\tmax_len"
            "\tN50\tQ20(%)\tQ30(%)\tAvgQual\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            aggregate_stats = root / "aggregate_seqkit_stats.tsv"
            aggregate_stats.write_text(
                header + "-\t\t0\t0\t0\t0.0\t0\t0\t0\t0.0\t0.00\n",
                encoding="utf-8",
            )
            summary = parse_seqkit_summary(
                aggregate_stats,
                input_count=1,
                sequence_format_hint="fasta",
            )

        self.assertIsNone(summary["q20_percent"])
        self.assertIsNone(summary["q30_percent"])
        self.assertIsNone(summary["avg_qual"])

    def _run_repeated_read_qc(self, tmpdir: str, *, local_consents: list[bool]) -> dict:
        fq = Path(tmpdir) / "reads.fastq"
        fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
        registry = self._write_registry(
            tmpdir,
            assets=[
                {
                    "asset_id": "s1:raw_long_reads:reads.fastq",
                    "asset_type": "raw_long_reads",
                    "path": str(fq),
                    "platform": "ont",
                    "format": "fastq",
                }
            ],
        )
        fake_bin = self._fake_seqkit_bin(tmpdir)
        steps = [
            {
                "step_id": "step-000-inventory",
                "stage": "inventory",
                "allow_local_execution": False,
                "selected_method_names": [],
            },
            *[
                {
                    "step_id": f"step-{index:03d}-read_qc",
                    "stage": "read_qc",
                    "allow_local_execution": consent,
                    "selected_method_names": [
                        "read_qc.long_read_stats.seqkit_stats",
                        "read_qc.length_filter.seqkit_seq",
                    ],
                }
                for index, consent in enumerate(local_consents, start=1)
            ],
        ]
        state = initial_state(
            session_id="s1",
            input_manifest_ref="control/manifest.yaml",
            data_dir=str(v2_run_dir(tmpdir, "s1")),
            workflow_steps=steps,
            stage_seeds={
                "read_qc": {
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    },
                    "length_filter_request": {
                        "approved": True,
                        "method_name": "read_qc.length_filter.seqkit_seq",
                        "thresholds": {"min_len": 1000},
                    },
                }
            },
        )
        state["current_stage"] = "read_qc"
        state["workflow_step_index"] = 1
        state["entered_workflow_step_index"] = 0
        state["workflow_step_outcome"] = {
            "workflow_step_id": "step-000-inventory",
            "stage": "inventory",
            "outcome": "completed",
        }
        state["asset_registry_ref"] = self._publish_registry_ref(
            state["data_dir"], "s1", registry
        )
        Ledger(state["data_dir"]).create_session("s1", "control/manifest.yaml")
        return build_graph(backend="memory", data_dir=state["data_dir"]).invoke(
            state,
            config={"configurable": {"thread_id": "s1"}},
        )

    def test_repeated_read_qc_false_true_applies_filter_only_to_local_occurrence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result = self._run_repeated_read_qc(tmpdir, local_consents=[False, True])

            paths = SessionPaths.from_run_dir(result["data_dir"])
            first_script = paths.workflow_step_work_path(
                "step-001-read_qc", "read_qc", "length_filter/run_length_filter.sh"
            )
            second_script = paths.workflow_step_work_path(
                "step-002-read_qc", "read_qc", "length_filter/run_length_filter.sh"
            )
            self.assertEqual(result["supervision_state"], "completed")
            self.assertFalse(first_script.exists())
            self.assertTrue(second_script.is_file())

    def test_repeated_read_qc_true_true_freezes_second_inputs_as_artifacts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result = self._run_repeated_read_qc(tmpdir, local_consents=[True, True])

            self.assertEqual(result["supervision_state"], "completed")
            frozen_attempts = [
                json.loads(
                    (Path(result["data_dir"]) / record["path_ref"]).read_text(
                        encoding="utf-8"
                    )
                )
                for record in read_artifact_records(result["data_dir"], "s1")
                if record["artifact_type"] == "read_qc.frozen_attempt"
                and "step-002-read_qc" in record["path_ref"]
            ]
            dependencies = [
                dependency
                for payload in frozen_attempts
                if payload.get("record_type") == "frozen_attempt"
                for dependency in payload["attempt"]["input_dependencies"]
            ]
            self.assertTrue(dependencies)
            self.assertEqual(
                {dependency["kind"] for dependency in dependencies}, {"artifact"}
            )

    def test_without_filter_thresholds_skips_filter_and_writes_raw_fofn(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq = Path(tmpdir) / "reads.fastq"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                    }
                ],
            )
            fake_bin = self._fake_seqkit_bin(tmpdir)
            state = self._state(tmpdir, str(registry))
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    },
                }
            }

            graph = build_stage()
            result = graph.invoke(state)

            read_qc = result["stage_outputs"]["read_qc"]
            self.assertEqual(
                read_qc["substeps"]["long_read_stats"]["status"], "executed"
            )
            self.assertEqual(read_qc["substeps"]["length_filter"]["status"], "skipped")
            self.assertEqual(read_qc["length_filter_method"], "skip")
            self.assertEqual(
                read_qc["length_filter_decision"], "skip filtering, use raw reads"
            )
            self.assertEqual(
                read_qc["substeps"]["length_filter"]["skip_reason"],
                "no_filtering_requested",
            )
            self.assertEqual(
                read_qc["substeps"]["length_filter"]["method_name"],
                "read_qc.length_filter.skip",
            )
            self.assertNotIn("filtered_long_reads_ref", read_qc)
            self.assertEqual(result["resource_refs"]["long_reads"]["paths"], [str(fq)])

            ledger_events = Ledger(result["data_dir"]).read_events("s1")
            dispositions = {
                event["summary"]["method_name"]: event["summary"]["disposition"]
                for event in ledger_events
                if event["event_type"] == "method_disposition_recorded"
            }
            self.assertEqual(
                dispositions,
                {
                    "read_qc.long_read_stats.seqkit_stats": "completed",
                    "read_qc.length_filter.skip": "completed",
                },
            )
            self.assertFalse(
                any(
                    event["event_type"].startswith("attempt_")
                    and event.get("summary", {}).get("method_name")
                    == "read_qc.length_filter.skip"
                    for event in ledger_events
                )
            )

            artifact_events = [
                json.loads(line)
                for line in (Path(result["data_dir"]) / "artifacts" / "index.jsonl")
                .read_text()
                .splitlines()
            ]
            artifact_types = {event["artifact_type"] for event in artifact_events}
            self.assertNotIn("read_qc.long_reads.fofn", artifact_types)

    def test_nonlocal_seqkit_stats_records_selected_method_as_skipped(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq = Path(tmpdir) / "reads.fastq"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                    }
                ],
            )
            state = self._state(tmpdir, str(registry))
            state["stage_outputs"] = {"read_qc": {}}

            result = build_stage().invoke(state)

            dispositions = {
                event["summary"]["method_name"]: event["summary"]["disposition"]
                for event in Ledger(result["data_dir"]).read_events("s1")
                if event["event_type"] == "method_disposition_recorded"
            }
            self.assertEqual(
                dispositions,
                {
                    "read_qc.long_read_stats.seqkit_stats": "skipped",
                    "read_qc.length_filter.skip": "completed",
                },
            )

    def test_multiple_raw_long_reads_write_multi_line_raw_fofn(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq1 = Path(tmpdir) / "reads_1.fastq"
            fq2 = Path(tmpdir) / "reads_2.fastq"
            fq1.write_text("@r1\twith-tab\nACGT\n+\n!!!!\n", encoding="utf-8")
            fq2.write_text("@r2\nTGCA\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads_1.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq1),
                    },
                    {
                        "asset_id": "s1:raw_long_reads:reads_2.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq2),
                    },
                ],
            )
            fake_bin = self._fake_seqkit_bin(tmpdir)
            state = self._state(tmpdir, str(registry))
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    },
                }
            }

            result = build_stage().invoke(state)

            read_qc = result["stage_outputs"]["read_qc"]
            self.assertEqual(read_qc["summary"]["files"], 2)
            self.assertEqual(read_qc["summary"]["num_seqs"], 2)
            self.assertEqual(read_qc["summary"]["sum_len"], 8)
            self.assertEqual(
                read_qc["input_asset_refs"],
                [
                    "s1:raw_long_reads:reads_1.fastq",
                    "s1:raw_long_reads:reads_2.fastq",
                ],
            )
            self.assertEqual(
                result["resource_refs"]["long_reads"]["paths"],
                [str(fq1), str(fq2)],
            )
            paths = SessionPaths.from_run_dir(result["data_dir"])
            stats_script = paths.workflow_step_work_path(
                "step-001-read_qc",
                "read_qc",
                "seqkit_stats/run_seqkit_stats.sh",
            )
            stats_script_text = stats_script.read_text(encoding="utf-8")
            self.assertIn(str(fq1), stats_script_text)
            self.assertIn(str(fq2), stats_script_text)
            self.assertIn("seqkit seq", stats_script_text)
            self.assertIn("seqkit stats -a -T -", stats_script_text)
            self.assertEqual(stats_script_text.count("seqkit stats -a -T"), 1)
            artifact_events = [
                json.loads(line)
                for line in (Path(result["data_dir"]) / "artifacts" / "index.jsonl")
                .read_text()
                .splitlines()
            ]
            aggregate = next(
                event
                for event in artifact_events
                if event["artifact_type"] == "read_qc.long_read_aggregate_stats"
            )
            self.assertTrue(
                (Path(result["data_dir"]) / aggregate["path_ref"]).is_file()
            )
            self.assertEqual(
                aggregate["provenance"]["kind"],
                "direct_whole_read_set",
            )
            self.assertEqual(aggregate["provenance"]["read_set"], "raw")
            self.assertEqual(
                [
                    entry["asset_id"]
                    for entry in aggregate["provenance"]["input_dependencies"]
                ],
                [
                    "s1:raw_long_reads:reads_1.fastq",
                    "s1:raw_long_reads:reads_2.fastq",
                ],
            )
            self.assertEqual(
                aggregate["dependency_refs"],
                [result["asset_registry_ref"]],
            )
            summary_payload = json.loads(
                Path(read_qc["summary_artifact_ref"]).read_text(encoding="utf-8")
            )
            self.assertEqual(
                summary_payload["aggregate_stats_artifact_ref"]["artifact_type"],
                "read_qc.long_read_aggregate_stats",
            )
            summary_event = next(
                event
                for event in artifact_events
                if event["artifact_type"] == "read_qc.long_read_summary"
            )
            self.assertEqual(
                summary_event["dependency_refs"][0],
                summary_payload["aggregate_stats_artifact_ref"],
            )

    def test_approved_min_length_filter_runs_and_writes_filtered_fofn(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq = Path(tmpdir) / "reads.fastq"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                    }
                ],
            )
            fake_bin = self._fake_seqkit_bin(tmpdir)
            state = self._state(tmpdir, str(registry))
            self._set_filter_roster(state, "read_qc.length_filter.seqkit_seq")
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    },
                    "length_filter_request": {
                        "approved": True,
                        "method_name": "read_qc.length_filter.seqkit_seq",
                        "thresholds": {"min_len": 1000},
                    },
                }
            }

            graph = build_stage()
            result = graph.invoke(state)

            read_qc = result["stage_outputs"]["read_qc"]
            self.assertEqual(read_qc["substeps"]["length_filter"]["status"], "executed")
            self.assertEqual(
                read_qc["substeps"]["length_filter"]["method_name"],
                "read_qc.length_filter.seqkit_seq",
            )
            self.assertEqual(
                read_qc["substeps"]["length_filter"]["thresholds"],
                {"min_len": 1000, "resolved_min_len": [1000]},
            )
            self.assertEqual(
                read_qc["length_filter_method"], "read_qc.length_filter.seqkit_seq"
            )
            self.assertEqual(read_qc["length_filter_decision"], "seqkit_seq")
            self.assertNotIn("length_filter_request", read_qc)
            filtered_ref = Path(read_qc["filtered_long_reads_ref"])
            self.assertTrue(filtered_ref.exists())
            self.assertEqual(
                filtered_ref.read_text(encoding="utf-8"), fq.read_text(encoding="utf-8")
            )
            self.assertEqual(
                result["resource_refs"]["long_reads"]["paths"],
                [str(filtered_ref)],
            )

            paths = SessionPaths.from_run_dir(result["data_dir"])
            filter_script = paths.workflow_step_work_path(
                "step-001-read_qc",
                "read_qc",
                "length_filter/run_length_filter.sh",
            )
            filter_script_text = filter_script.read_text(encoding="utf-8")
            self.assertIn("seqkit seq -m 1000", filter_script_text)
            self.assertIn("seqkit stats -a -T -", filter_script_text)
            self.assertEqual(filter_script_text.count("seqkit stats -a -T"), 1)
            post_filter_summary_ref = Path(read_qc["post_filter_summary_artifact_ref"])
            self.assertTrue(post_filter_summary_ref.exists())
            post_filter_summary = json.loads(
                post_filter_summary_ref.read_text(encoding="utf-8")
            )
            self.assertEqual(post_filter_summary["read_set"], "post_filter")
            self.assertEqual(post_filter_summary["thresholds"], {"min_len": 1000})
            self.assertEqual(post_filter_summary["summary"], read_qc["summary"])
            self.assertEqual(read_qc["post_filter_summary"], read_qc["summary"])
            self.assertEqual(
                read_qc["summary_artifact_ref"], str(post_filter_summary_ref)
            )
            self.assertEqual(read_qc["final_read_set"], "post_filter")
            self.assertIn("raw_summary_artifact_ref", read_qc)
            dispositions = {
                event["summary"]["method_name"]: event["summary"]["disposition"]
                for event in Ledger(result["data_dir"]).read_events("s1")
                if event["event_type"] == "method_disposition_recorded"
            }
            self.assertEqual(
                dispositions,
                {
                    "read_qc.long_read_stats.seqkit_stats": "completed",
                    "read_qc.length_filter.seqkit_seq": "completed",
                },
            )
            artifact_events = [
                json.loads(line)
                for line in (Path(result["data_dir"]) / "artifacts" / "index.jsonl")
                .read_text()
                .splitlines()
            ]
            artifact_types = {event["artifact_type"] for event in artifact_events}
            self.assertIn("read_qc.filtered_long_reads", artifact_types)
            self.assertNotIn("read_qc.long_read_stats", artifact_types)
            self.assertNotIn("read_qc.filtered_long_reads.fofn", artifact_types)
            post_filter_aggregate = next(
                event
                for event in artifact_events
                if event["artifact_type"] == "read_qc.long_read_aggregate_stats"
                and event["provenance"]["read_set"] == "post_filter"
            )
            filtered_read_ref = {
                key: next(
                    event
                    for event in artifact_events
                    if event["artifact_type"] == "read_qc.filtered_long_reads"
                )[key]
                for key in (
                    "schema_version",
                    "artifact_id",
                    "path_ref",
                    "sha256",
                    "size_bytes",
                    "artifact_type",
                )
            }
            self.assertEqual(
                post_filter_aggregate["dependency_refs"],
                [filtered_read_ref],
            )
            self.assertEqual(
                post_filter_aggregate["provenance"]["input_artifact_refs"],
                [filtered_read_ref],
            )
            post_filter_summary_event = next(
                event
                for event in artifact_events
                if event["artifact_type"] == "read_qc.long_read_summary"
                and event["path_ref"]
                == Path(read_qc["post_filter_summary_artifact_ref"])
                .relative_to(Path(result["data_dir"]))
                .as_posix()
            )
            self.assertEqual(
                post_filter_summary_event["dependency_refs"],
                [post_filter_summary["aggregate_stats_artifact_ref"]],
            )

    def test_multiple_raw_long_reads_filter_to_multi_line_filtered_fofn(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq1 = Path(tmpdir) / "reads_1.fastq"
            fq2 = Path(tmpdir) / "reads_2.fastq"
            fq1.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            fq2.write_text("@r2\nTGCA\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads_1.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq1),
                    },
                    {
                        "asset_id": "s1:raw_long_reads:reads_2.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq2),
                    },
                ],
            )
            fake_bin = self._fake_seqkit_bin(tmpdir)
            state = self._state(tmpdir, str(registry))
            self._set_filter_roster(state, "read_qc.length_filter.seqkit_seq")
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    },
                    "length_filter_request": {
                        "approved": True,
                        "method_name": "read_qc.length_filter.seqkit_seq",
                        "thresholds": {"min_len": 1000},
                    },
                }
            }

            result = build_stage().invoke(state)

            read_qc = result["stage_outputs"]["read_qc"]
            filtered_refs = [Path(ref) for ref in read_qc["filtered_long_reads_refs"]]
            self.assertEqual(
                [path.name for path in filtered_refs],
                [
                    "filtered_long_reads_1.fastq",
                    "filtered_long_reads_2.fastq",
                ],
            )
            self.assertEqual(
                filtered_refs[0].read_text(encoding="utf-8"),
                fq1.read_text(encoding="utf-8"),
            )
            self.assertEqual(
                filtered_refs[1].read_text(encoding="utf-8"),
                fq2.read_text(encoding="utf-8"),
            )
            self.assertEqual(
                result["resource_refs"]["long_reads"]["paths"],
                [str(path) for path in filtered_refs],
            )
            self.assertEqual(
                read_qc["substeps"]["length_filter"]["artifact_refs"],
                [str(path) for path in filtered_refs],
            )

    def test_multi_file_filter_with_no_retained_reads_writes_aggregate_zero_row(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            inputs = []
            assets = []
            for index in (1, 2):
                path = Path(tmpdir) / f"reads_{index}.fastq"
                path.write_text("@r\nACGT\n+\n!!!!\n", encoding="utf-8")
                inputs.append(path)
                assets.append(
                    {
                        "asset_id": f"s1:raw_long_reads:reads_{index}.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(path),
                    }
                )
            registry = self._write_registry(tmpdir, assets=assets)
            fake_bin = self._fake_seqkit_bin(tmpdir)
            state = self._state(tmpdir, str(registry))
            self._set_filter_roster(state, "read_qc.length_filter.seqkit_seq")
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                        "SEQKIT_TEST_EMPTY_FILTER": "1",
                    },
                    "length_filter_request": {
                        "approved": True,
                        "method_name": "read_qc.length_filter.seqkit_seq",
                        "thresholds": {"min_len": 1000},
                    },
                }
            }

            result = build_stage().invoke(state)

            read_qc = result["stage_outputs"]["read_qc"]
            self.assertEqual(read_qc["status"], "failed")
            self.assertEqual(read_qc["reason"], "no_reads_retained")
            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertEqual(
                result["workflow_step_outcome"]["outcome"],
                "failed",
            )
            self.assertNotIn("long_reads", result.get("resource_refs") or {})
            self.assertEqual(read_qc["post_filter_summary"]["num_seqs"], 0)
            self.assertEqual(read_qc["post_filter_summary"]["sum_len"], 0)
            self.assertEqual(read_qc["post_filter_summary"]["n50"], 0)
            self.assertEqual(read_qc["post_filter_summary"]["q20_percent"], 0.0)
            self.assertEqual(read_qc["post_filter_summary"]["q30_percent"], 0.0)
            self.assertEqual(read_qc["post_filter_summary"]["avg_qual"], 0.0)
            aggregate_path = Path(result["data_dir"]) / "artifacts"
            self.assertTrue(
                any(
                    json.loads(line)["artifact_type"]
                    == "read_qc.long_read_aggregate_stats"
                    for line in (aggregate_path / "index.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                )
            )

    def test_approved_min_length_filter_names_fasta_output_with_fasta_extension(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fasta = Path(tmpdir) / "reads.fna"
            fasta.write_text(">r1\nACGT\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads.fna",
                        "asset_type": "raw_long_reads",
                        "path": str(fasta),
                        "format": "fasta",
                    }
                ],
            )
            fake_bin = self._fake_seqkit_bin(tmpdir)
            state = self._state(tmpdir, str(registry))
            self._set_filter_roster(state, "read_qc.length_filter.seqkit_seq")
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    },
                    "length_filter_request": {
                        "approved": True,
                        "method_name": "read_qc.length_filter.seqkit_seq",
                        "thresholds": {"min_len": 1000},
                    },
                }
            }

            result = build_stage().invoke(state)

            filtered_ref = Path(
                result["stage_outputs"]["read_qc"]["filtered_long_reads_ref"]
            )
            self.assertEqual(filtered_ref.name, "filtered_long_reads.fasta")
            self.assertEqual(
                filtered_ref.read_text(encoding="utf-8"),
                fasta.read_text(encoding="utf-8"),
            )

    def test_unapproved_filter_thresholds_skip_filter_with_decision_reason(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq = Path(tmpdir) / "reads.fastq"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                    }
                ],
            )
            fake_bin = self._fake_seqkit_bin(tmpdir)
            state = self._state(tmpdir, str(registry))
            self._set_filter_roster(state, "read_qc.length_filter.seqkit_seq")
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    },
                    "length_filter_request": {
                        "method_name": "read_qc.length_filter.seqkit_seq",
                        "thresholds": {"min_len": 1000},
                    },
                }
            }

            graph = build_stage()
            result = graph.invoke(state)

            read_qc = result["stage_outputs"]["read_qc"]
            self.assertEqual(read_qc["substeps"]["length_filter"]["status"], "skipped")
            self.assertEqual(
                read_qc["substeps"]["length_filter"]["skip_reason"],
                "threshold_decision_missing",
            )
            self.assertEqual(
                read_qc["substeps"]["length_filter"]["method_name"],
                "read_qc.length_filter.skip",
            )
            self.assertNotIn("filtered_long_reads_ref", read_qc)
            self.assertNotIn("length_filter_request", read_qc)
            self.assertEqual(result["resource_refs"]["long_reads"]["paths"], [str(fq)])
            dispositions = {
                event["summary"]["method_name"]: event["summary"]["disposition"]
                for event in Ledger(result["data_dir"]).read_events("s1")
                if event["event_type"] == "method_disposition_recorded"
            }
            self.assertEqual(
                dispositions,
                {
                    "read_qc.long_read_stats.seqkit_stats": "completed",
                    "read_qc.length_filter.seqkit_seq": "skipped",
                },
            )

    def test_non_seqkit_filter_selection_does_not_run_without_executable_route(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq = Path(tmpdir) / "reads.fastq"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                    }
                ],
            )
            fake_bin = self._fake_seqkit_bin(tmpdir)
            state = self._state(tmpdir, str(registry))
            self._set_filter_roster(state, "read_qc.length_filter.filtlong")
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {
                        "PATH": f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"
                    },
                    "length_filter_request": {
                        "approved": True,
                        "method_name": "read_qc.length_filter.filtlong",
                        "thresholds": {"min_len": 1000},
                    },
                }
            }

            result = build_stage().invoke(state)

            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertIn("unsupported length filter method", result["last_error"])
            dispositions = {
                event["summary"]["method_name"]: event["summary"]["disposition"]
                for event in Ledger(result["data_dir"]).read_events("s1")
                if event["event_type"] == "method_disposition_recorded"
            }
            self.assertEqual(
                dispositions,
                {"read_qc.long_read_stats.seqkit_stats": "completed"},
            )

    def test_missing_seqkit_records_failed_attempt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq = Path(tmpdir) / "reads.fastq"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                    }
                ],
            )
            state = self._state(tmpdir, str(registry))
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "env": {"PATH": str(Path(tmpdir) / "empty-bin")},
                }
            }

            graph = build_stage()
            result = graph.invoke(state)

            self.assertEqual(result["current_stage"], "read_qc")
            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertIn("seqkit", result["last_error"])
            paths = SessionPaths.from_run_dir(result["data_dir"])
            stats_dir = paths.workflow_step_artifact_path(
                "step-001-read_qc", "read_qc", "outputs", "seqkit_stats"
            )
            self.assertFalse((stats_dir / "aggregate_seqkit_stats.tsv").exists())
            ledger_events = [
                json.loads(line)
                for line in (Path(result["data_dir"]) / "ledger" / "events.jsonl")
                .read_text()
                .splitlines()
            ]
            self.assertIn(
                "attempt_failed", [event["event_type"] for event in ledger_events]
            )
            dispositions = {
                event["summary"]["method_name"]: event["summary"]["disposition"]
                for event in ledger_events
                if event["event_type"] == "method_disposition_recorded"
            }
            self.assertEqual(
                dispositions,
                {
                    "read_qc.long_read_stats.seqkit_stats": "failed",
                    "read_qc.length_filter.skip": "not_started",
                },
            )


class Phase4ReadQCSmokeTests(unittest.TestCase):
    """Phase 4 task2 coverage: env resolver wiring and structured blocked states."""

    def _write_registry(self, tmpdir: str, *, assets: list[dict]) -> Path:
        normalized_assets = []
        for asset in assets:
            normalized = dict(asset)
            source = Path(str(normalized["path"]))
            if source.is_file():
                normalized.setdefault("size_bytes", source.stat().st_size)
                normalized.setdefault("checksum", sha256_file(source))
                normalized.setdefault("checksum_status", "ready")
            normalized_assets.append(normalized)
        path = Path(tmpdir) / "registry.json"
        path.write_text(
            json.dumps({"session_id": "s1", "assets": normalized_assets}, indent=2),
            encoding="utf-8",
        )
        return path

    def _publish_registry_ref(
        self,
        data_dir: str,
        session_id: str,
        registry_path: str | Path,
    ) -> dict:
        paths = SessionPaths.from_run_dir(data_dir)
        source = paths.workflow_step_work_path(
            "step-000-inventory",
            "inventory",
            f"asset_registry_{os.urandom(4).hex()}.json",
        )
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            Path(str(registry_path)).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        artifact = ArtifactMeta.from_file(
            source,
            stage="inventory",
            method_name="inventory.register_assets",
            artifact_type="asset_registry",
        )
        published = publish_artifact_record(data_dir, session_id, artifact)
        return published.ref.model_dump(mode="json")

    def _state(self, tmpdir: str, registry_ref: str | None):
        state = initial_state(
            session_id="s1",
            input_manifest_ref="control/manifest.yaml",
            data_dir=str(v2_run_dir(tmpdir, "s1")),
            workflow_steps=_read_qc_workflow_steps(),
        )
        state["current_stage"] = "read_qc"
        state["workflow_step_index"] = 1
        state["entered_workflow_step_index"] = 1
        state["asset_registry_ref"] = (
            self._publish_registry_ref(state["data_dir"], "s1", registry_ref)
            if registry_ref is not None
            else None
        )
        return state

    def _freeze_read_qc_dependencies(self, state: dict, fq: Path) -> None:
        """Commit the minimum dependency contract required by env preflight."""

        config_path = fq.parent / "envs.yaml"
        config_path.write_text(
            "default:\n"
            "  fallback_env: read-qc-test\n"
            "stages:\n"
            "  read_qc:\n"
            "    conda_env: read-qc-test\n"
            "    required_tools: [seqkit]\n"
            "packages: {}\n",
            encoding="utf-8",
        )
        freeze_session_inputs(
            SessionPaths.from_run_dir(state["data_dir"]),
            manifest_draft={
                "session_id": state["session_id"],
                "assets": [
                    {
                        "asset_type": "raw_long_reads",
                        "paths": [str(fq)],
                        "platform": "cycloneseq",
                        "format": "fastq",
                    }
                ],
            },
            run_config_draft={
                "requested_stages": [
                    {"stage": "read_qc", "allow_local_execution": True}
                ]
            },
            config_path=config_path,
        )

    def test_missing_fastq_path_blocks_with_blocked_input_status(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "missing.fastq"
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:missing.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(missing),
                    }
                ],
            )
            graph = build_stage()
            result = graph.invoke(self._state(tmpdir, str(registry)))

            self.assertEqual(result["current_stage"], "read_qc")
            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertEqual(
                result["stage_outputs"]["read_qc"]["status"], "blocked_input"
            )
            self.assertIn("missing.fastq", result["last_error"])

    def test_missing_conda_env_blocks_with_blocked_env_status(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq = Path(tmpdir) / "reads.fastq"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                    }
                ],
            )
            state = self._state(tmpdir, str(registry))
            state["workflow_steps"][1]["selected_method_names"] = [
                "read_qc.long_read_stats.seqkit_stats",
                "read_qc.length_filter.seqkit_seq",
            ]
            self._freeze_read_qc_dependencies(state, fq)
            # Empty PATH removes conda binary, which forces frozen env preflight
            # to report blocked_env. No PATH override is supplied on
            # stage_outputs.read_qc.env, so the resolver path is taken.
            state["stage_outputs"] = {
                "read_qc": {
                    "execution_mode": "local",
                    "length_filter_request": {
                        "approved": True,
                        "method_name": "read_qc.length_filter.seqkit_seq",
                        "thresholds": {"min_len": 1000},
                    },
                }
            }
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = ""
            try:
                graph = build_stage()
                result = graph.invoke(state)
            finally:
                os.environ["PATH"] = old_path

            self.assertEqual(result["current_stage"], "read_qc")
            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertEqual(
                result["stage_outputs"]["read_qc"]["status"], "blocked_env"
            )
            self.assertIn("conda", result["last_error"])
            ledger_events = [
                json.loads(line)
                for line in (Path(result["data_dir"]) / "ledger" / "events.jsonl")
                .read_text()
                .splitlines()
            ]
            event_types = [event["event_type"] for event in ledger_events]
            self.assertIn("env_preflight_blocked", event_types)
            dispositions = {
                event["summary"]["method_name"]: event["summary"]["disposition"]
                for event in ledger_events
                if event["event_type"] == "method_disposition_recorded"
            }
            self.assertEqual(
                dispositions,
                {
                    "read_qc.long_read_stats.seqkit_stats": "not_started",
                    "read_qc.length_filter.seqkit_seq": "not_started",
                },
            )

    def test_missing_tool_in_env_blocks_with_missing_tool_status(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fq = Path(tmpdir) / "reads.fastq"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:reads.fastq",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                    }
                ],
            )
            # Stub conda that reports env ok but tool probe fails.
            conda_stub_dir = Path(tmpdir) / "conda-stub-bin"
            conda_stub_dir.mkdir()
            conda_stub = conda_stub_dir / "conda"
            conda_stub.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "run" ]; then\n'
                "  shift\n"
                '  while [ "$#" -gt 0 ]; do\n'
                '    case "$1" in\n'
                "      --live-stream|--no-capture-output) shift ;;\n"
                "      -n|-p) shift 2 ;;\n"
                "      *) break ;;\n"
                "    esac\n"
                "  done\n"
                "  # Env probe is `true`; pretend it succeeded.\n"
                '  if [ "$1" = "true" ]; then exit 0; fi\n'
                '  # Tool probe is `sh -c command -v "$1" preflight TOOL`.\n'
                "  exit 1\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            conda_stub.chmod(0o755)
            state = self._state(tmpdir, str(registry))
            self._freeze_read_qc_dependencies(state, fq)
            state["stage_outputs"] = {"read_qc": {"execution_mode": "local"}}
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{conda_stub_dir}{os.pathsep}{old_path}"
            try:
                graph = build_stage()
                result = graph.invoke(state)
            finally:
                os.environ["PATH"] = old_path

            self.assertEqual(
                result["stage_outputs"]["read_qc"]["status"], "missing_tool"
            )
            self.assertEqual(result["supervision_state"], "failed_terminal")
            self.assertIn("seqkit", result["stage_outputs"]["read_qc"]["missing_tools"])

    def test_phase4_smoke_manifest_registers_generated_raw_long_reads(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fixture, manifest = _write_phase4_smoke_fixture(Path(tmpdir))

            self.assertGreater(fixture.stat().st_size, 0)
            text = manifest.read_text(encoding="utf-8")
            self.assertIn("raw_long_reads", text)
            self.assertIn(str(fixture), text)

    def test_relative_data_dir_resolves_to_absolute_paths_in_generated_script(self):
        # Regression: when --data-dir is relative, the generated seqkit_stats
        # The tool writes its TSV below work/ so collection can atomically
        # move and register it after successful execution.
        # The runner sets cwd to data_dir/work/.../seqkit_stats, so a raw
        # relative redirect target lands at a non-existent nested path. The
        # script must therefore embed an absolute work path.
        from app.stages.read_qc.method_application.seqkit_stats import (
            freeze_seqkit_attempt,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            fq = tmp / "BGI_CycloneSEQ_sample.fastq.gz"
            fq.write_text("@r1\nACGT\n+\n!!!!\n", encoding="utf-8")
            registry = self._write_registry(
                tmpdir,
                assets=[
                    {
                        "asset_id": "s1:raw_long_reads:BGI_CycloneSEQ_sample.fastq.gz",
                        "asset_type": "raw_long_reads",
                        "path": str(fq),
                        "platform": "cycloneseq",
                        "format": "fastq",
                    }
                ],
            )

            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                run_dir = v2_run_dir(tmp / "out", "s1")
                registry_ref = self._publish_registry_ref(
                    str(run_dir), "s1", str(registry)
                )
                state = {
                    "session_id": "s1",
                    "data_dir": "out/runs/s1",
                    "current_stage": "read_qc",
                    "workflow_steps": _read_qc_workflow_steps(),
                    "workflow_step_index": 1,
                    "entered_workflow_step_index": 1,
                    "asset_registry_ref": registry_ref,
                    "stage_outputs": {
                        "read_qc": {
                            "status": "planned",
                            "execution_mode": "local",
                            "raw_long_reads_path": str(fq),
                            "input_asset_ref": (
                                "s1:raw_long_reads:BGI_CycloneSEQ_sample.fastq.gz"
                            ),
                            "input_asset_refs": [
                                "s1:raw_long_reads:BGI_CycloneSEQ_sample.fastq.gz"
                            ],
                            "substeps": {
                                "long_read_stats": {
                                    "name": "long_read_stats",
                                    "status": "planned",
                                    "method_name": (
                                        "read_qc.long_read_stats.seqkit_stats"
                                    ),
                                }
                            },
                            # PATH bypass keeps env_dispatch happy without
                            # actually running anything.
                            "env": {"PATH": "/nonexistent"},
                        }
                    },
                }
                freeze_seqkit_attempt(state)
                work_dir = SessionPaths.from_run_dir(run_dir).workflow_step_work_dir(
                    "step-001-read_qc", "read_qc"
                )
                script_path = work_dir / "seqkit_stats/run_seqkit_stats.sh"
                self.assertTrue(script_path.exists())
                script_text = script_path.read_text(encoding="utf-8")
                expected_work_output = (
                    work_dir / "seqkit_stats/aggregate_seqkit_stats.tsv"
                )
                self.assertIn(str(expected_work_output), script_text)
                # And the script must NOT carry the bare relative form
                # that would resolve from the runner's cwd.
                self.assertNotIn(
                    " > out/runs/s1/work/steps/step-001-read_qc/read_qc/"
                    "seqkit_stats/aggregate_seqkit_stats.tsv",
                    script_text,
                )
            finally:
                os.chdir(old_cwd)


@pytest.mark.real_tool
class Phase4ReadQCRealSmokeTests(unittest.TestCase):
    """Real-tool smoke: generated fixture -> active registry -> frozen SeqKit run.

    Selected only with pytest -m real_tool. Tool prerequisites are checked
    during execution, never during collection.
    """

    def test_generated_fixture_smoke_produces_stats_summary_and_fofn(self):
        from app.entrypoints.run import main as run_main

        with tempfile.TemporaryDirectory() as tmpdir:
            session_id = "phase4-readqc-smoke"
            root = Path(tmpdir)
            _fixture, manifest = _write_phase4_smoke_fixture(root)
            run_config = root / "read_qc_only_run_config.json"
            run_config.write_text(
                json.dumps(
                    {
                        "requested_stages": [
                            {"stage": "read_qc", "allow_local_execution": True}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            argv = [
                "run",
                "--manifest",
                str(manifest),
                "--data-dir",
                tmpdir,
                "--run-config",
                str(run_config),
            ]
            with patch(
                "app.entrypoints.run._foreground_review_available",
                return_value=True,
            ):
                rc = run_main(argv)
            self.assertEqual(rc, 0)

            artifact_dir = SessionPaths(tmpdir, session_id).workflow_step_artifacts_dir(
                "step-001-read_qc", "read_qc"
            )
            stats = (
                artifact_dir / "outputs" / "seqkit_stats" / "aggregate_seqkit_stats.tsv"
            )
            summary = artifact_dir / "outputs" / "seqkit_stats" / "read_qc_summary.json"
            self.assertTrue(stats.exists(), f"aggregate SeqKit TSV missing at {stats}")
            self.assertTrue(
                summary.exists(), f"read_qc_summary.json missing at {summary}"
            )
            self.assertFalse((artifact_dir / "long_reads.fofn").exists())

            # SeqKit TSV header should be intact and we should see three reads.
            stats_text = stats.read_text(encoding="utf-8")
            self.assertIn("num_seqs", stats_text)
            summary_payload = json.loads(summary.read_text(encoding="utf-8"))
            self.assertEqual(summary_payload["summary"]["num_seqs"], 3)
            self.assertEqual(summary_payload["summary"]["sum_len"], 120)
            self.assertEqual(summary_payload["summary"]["q40_percent"], 100.0)
            self.assertEqual(summary_payload["summary"]["read_mean_phred_p50"], 40)


if __name__ == "__main__":
    unittest.main()


def test_streaming_distribution_uses_read_counts_and_phred33():
    from io import BytesIO

    from app.stages.read_qc.distribution import measure

    fastq = b"".join(
        b"@read\n" + b"A" * n + b"\n+\n" + q * n + b"\n"
        for n, q in [(90, b"!"), (1000, b"+"), (4999, b"@"), (5000, b"I")]
    )
    sink = BytesIO()
    dist = measure(BytesIO(fastq), sink)
    assert sink.getvalue() == fastq
    assert dist["reads_lt_1000_fraction"] == 0.25
    assert dist["reads_lt_5000_fraction"] == 0.75
    assert dist["read_mean_phred_p25"] == 0
    assert dist["read_mean_phred_p50"] == 10
    assert dist["read_mean_phred_p75"] == 31
    assert dist["q40_percent"] == 100 * 5000 / 11089
    mixed_hifi = b"@hifi\n" + b"A" * 100 + b"\n+\n" + b"~" * 95 + b"+" * 5 + b"\n"
    mixed_dist = measure(BytesIO(mixed_hifi), BytesIO())
    assert mixed_dist["read_mean_phred_p50"] == 23.0
    fasta = b">a\n" + b"A" * 500 + b"\n" + b"C" * 500 + b"\n>b\nTT\n"
    sink = BytesIO()
    assert measure(BytesIO(fasta), sink) == {
        "num_seqs": 2,
        "sum_len": 1002,
        "reads_lt_1000_fraction": 0.5,
        "reads_lt_5000_fraction": 1,
    }
    assert sink.getvalue() == fasta
    assert measure(BytesIO(), BytesIO()) == {"num_seqs": 0, "sum_len": 0}
