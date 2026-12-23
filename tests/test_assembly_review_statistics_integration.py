"""Integration test for assembly_review statistics pack + notebook generation."""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

import nbformat

from app.schemas.state import initial_state
from app.stages.assembly_review.statistics import (
    _target_measurements,
    build_related_species_statistics_and_notebook,
)
from app.storage.audit import audit_run_storage
from tests.data_v2 import v2_run_dir


def _candidate(candidate_id: str, method_name: str = "assembly.candidate.flye") -> dict:
    return {
        "candidate_id": candidate_id,
        "method_name": method_name,
        "source": "test_fixture",
        "status": "executed",
        "bundle_ref": {
            "schema_version": 2,
            "artifact_id": f"bundle:{candidate_id}",
            "path_ref": (
                "artifacts/steps/step-001-assembly/assembly/"
                f"{candidate_id}/candidate.json"
            ),
            "sha256": "0" * 64,
            "size_bytes": 0,
            "artifact_type": "draft_assembly.candidate",
        },
        "primary_output_ref": {
            "schema_version": 2,
            "artifact_id": f"primary:{candidate_id}",
            "path_ref": (
                f"artifacts/steps/step-001-assembly/assembly/{candidate_id}/draft.fa"
            ),
            "sha256": "1" * 64,
            "size_bytes": 0,
            "artifact_type": "assembly.draft_assembly",
        },
    }


def _empty_reference(root: str | Path) -> Path:
    reference = Path(root) / "empty_reference"
    reference.mkdir(exist_ok=True)
    files = {
        "Metazoa.ncbi.json": "{}\n",
        "Metazoa.ncbi.lineage": "Organism Taxonomic ID\n",
        "Metazoa.ncbi.lineage2": "Organism Taxonomic ID\n",
        "Metazoa.ncbi.tsv": "Organism Name\tOrganism Taxonomic ID\n",
    }
    for name, contents in files.items():
        (reference / name).write_text(contents, encoding="utf-8")
    return reference


def _run_statistics(state, reference):
    with patch(
        "app.stages.assembly_review.statistics._related_species_reference_dir",
        return_value=reference,
    ):
        return build_related_species_statistics_and_notebook(state)


class AssemblyReviewStatisticsIntegrationTests(unittest.TestCase):
    def _state(self, tmpdir: str, session_id: str, manifest_text: str) -> dict:
        run_dir = v2_run_dir(tmpdir, session_id)
        (run_dir / "control" / "manifest.yaml").write_text(
            manifest_text,
            encoding="utf-8",
        )
        state = initial_state(
            session_id=session_id,
            input_manifest_ref="control/manifest.yaml",
            data_dir=str(run_dir),
            workflow_steps=[
                {
                    "selected_method_names": [],
                    "step_id": "step-000-inventory",
                    "stage": "inventory",
                    "allow_local_execution": False,
                },
                {
                    "step_id": "step-001-assembly",
                    "stage": "assembly",
                    "allow_local_execution": False,
                },
                {
                    "step_id": "step-002-assembly_review",
                    "stage": "assembly_review",
                    "allow_local_execution": False,
                    "selected_method_names": [
                        "assembly_review.eval.quast",
                        "assembly_review.eval.busco",
                    ],
                    "review_target": {
                        "resource_type": "assembly",
                        "producer_step_id": "step-001-assembly",
                    },
                },
            ],
        )
        state.update(
            {
                "current_stage": "assembly_review",
                "workflow_step_index": 2,
                "entered_workflow_step_index": 2,
            }
        )
        return state

    def test_statistics_and_notebook_node_with_empty_snapshot(self):
        """Node handles a valid snapshot with no assembly rows."""
        with tempfile.TemporaryDirectory() as tmpdir:
            reference = _empty_reference(tmpdir)

            state = self._state(
                tmpdir,
                "s1",
                "session_id: s1\nuser_metadata:\n"
                "  target_species: Test species\nassets: []\n",
            )
            state["stage_outputs"] = {
                "assembly_review": {
                    "status": "evaluated",
                    "candidates": [_candidate("c1")],
                    "signals": [],
                    # Point to an empty but structurally valid snapshot.
                }
            }

            update = _run_statistics(state, reference)
            # A crash after publication can leave the original checkpoint in place.
            self.assertEqual(_run_statistics(state, reference), update)

            ar_out = update["stage_outputs"]["assembly_review"]
            self.assertNotIn("related_species_statistics_pack", ar_out)
            self.assertEqual(
                json.loads(
                    Path(ar_out["related_species_statistics_pack_ref"]).read_text(
                        encoding="utf-8"
                    )
                )["status"],
                "available",
            )
            self.assertIn("related_species_statistics_pack_ref", ar_out)
            self.assertIn("assembly_review_comparative_notebook_ref", ar_out)

            # Notebook exists and validates
            notebook_path = Path(ar_out["assembly_review_comparative_notebook_ref"])
            self.assertTrue(notebook_path.exists())
            notebook = nbformat.read(notebook_path, as_version=4)
            nbformat.validate(notebook)

            # Notebook has a title and explains that the cohort is empty.
            cell_sources = " ".join(cell.get("source", "") for cell in notebook.cells)
            self.assertIn("Assembly Review", cell_sources)
            self.assertIn("no related-species assemblies", cell_sources.lower())

    def test_statistics_and_notebook_node_with_metrics_available(self):
        """Node passes extracted metrics to the statistics percentile pack."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._state(
                tmpdir,
                "s2",
                "session_id: s2\nuser_metadata:\n"
                "  target_species: Solea ovata\nassets: []\n",
            )
            state["stage_outputs"] = {
                "assembly_review": {
                    "status": "evaluated",
                    "candidates": [_candidate("c1")],
                    "signals": [
                        {
                            "candidate_id": "c1",
                            "signal_name": "quast",
                            "status": "available",
                            "metadata": {
                                "metrics": {
                                    "n50": 123456,
                                    "total_length": 500000000,
                                    "gc_percent": 42.5,
                                }
                            },
                        },
                        {
                            "candidate_id": "c1",
                            "signal_name": "busco",
                            "status": "available",
                            "metadata": {
                                "metrics": {
                                    "complete_percent": 95.2,
                                    "duplicated_percent": 1.3,
                                }
                            },
                        },
                    ],
                }
            }

            update = _run_statistics(state, _empty_reference(tmpdir))

            ar_out = update["stage_outputs"]["assembly_review"]
            statistics_pack = json.loads(
                Path(ar_out["related_species_statistics_pack_ref"]).read_text(
                    encoding="utf-8"
                )
            )

            # target_position should reflect that target_metrics were provided
            target_position = statistics_pack.get("target_position", {})
            # Even with an unavailable snapshot (empty cohort), target_position
            # should record that target_metrics were provided, with notes
            # explaining why percentiles could not be computed.
            self.assertIn("notes", target_position)

            # Notebook written
            notebook_path = Path(ar_out["assembly_review_comparative_notebook_ref"])
            self.assertTrue(notebook_path.exists())
            notebook = nbformat.read(notebook_path, as_version=4)
            nbformat.validate(notebook)

    def test_large_statistics_pack_is_kept_out_of_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._state(
                tmpdir,
                "s-large",
                "session_id: s-large\nuser_metadata:\n"
                "  target_species: Test species\nassets: []\n",
            )
            state["stage_outputs"] = {
                "assembly_review": {
                    "status": "evaluated",
                    "candidates": [_candidate("c1")],
                    "signals": [],
                }
            }
            large_pack = {
                "status": "available",
                "analysis_cohort": {
                    "records": [{"record": "x" * 1_000} for _ in range(150)]
                },
            }

            with (
                patch(
                    "app.stages.assembly_review.statistics._build_related_species_statistics_pack",
                    return_value=large_pack,
                ),
                patch(
                    "app.stages.assembly_review.notebook.render_statistics_figures",
                    return_value={},
                ),
                patch(
                    "app.stages.assembly_review.notebook.build_assembly_review_notebook",
                    return_value=nbformat.v4.new_notebook(),
                ),
            ):
                update = _run_statistics(state, _empty_reference(tmpdir))

            review = update["stage_outputs"]["assembly_review"]
            self.assertNotIn("related_species_statistics_pack", review)
            self.assertEqual(
                json.loads(
                    Path(review["related_species_statistics_pack_ref"]).read_text(
                        encoding="utf-8"
                    )
                ),
                large_pack,
            )

    def test_statistics_and_notebook_node_skips_when_status_failed(self):
        """Node returns empty update when assembly_review status is a fail status."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._state(tmpdir, "s3", "session_id: s3\nassets: []\n")
            state["stage_outputs"] = {"assembly_review": {"status": "failed"}}

            update = _run_statistics(state, _empty_reference(tmpdir))

            self.assertEqual(update, {})

    def test_published_notebook_reads_indexed_comparison_data(self):
        """Use the published data and code cell with a populated reference."""
        with tempfile.TemporaryDirectory() as tmpdir:
            state = self._state(
                tmpdir,
                "figures",
                "session_id: figures\nassets: []\n"
                "user_metadata: {target_species: Fixture species}\n",
            )
            state["stage_outputs"] = {
                "assembly_review": {
                    "status": "evaluated",
                    "candidates": [_candidate("c1")],
                    "signals": [
                        {
                            "candidate_id": "c1",
                            "signal_name": "quast",
                            "status": "available",
                            "metadata": {"metrics": {"n50": 15, "total_length": 300}},
                        },
                        {
                            "candidate_id": "c1",
                            "signal_name": "busco",
                            "status": "available",
                            "metadata": {
                                "metrics": {"complete_percent": 95},
                                "provenance": {"lineage_name": "fish_odb10"},
                            },
                        },
                    ],
                }
            }
            ref = _empty_reference(tmpdir)
            (ref / "Metazoa.ncbi.tsv").write_text(
                "Current Accession\tOrganism Name\tOrganism Taxonomic ID\t"
                "Assembly Stats Contig N50\tAssembly Stats Scaffold N50\t"
                "Assembly Stats Total Sequence Length\tAnnotation BUSCO Lineage\t"
                "Annotation BUSCO Complete\n"
                "GCA_011.1\tFixture species\t1\t10\t100\t400\tfish_odb10\t0.97\n"
                "GCA_012.1\tFixture species\t2\t20\t200\t500\tfish_odb12\t0.89\n"
                "GCA_013.1\tFixture species\t3\t\t300\t500\tfish_odb10\t\n"
            )
            state.update(_run_statistics(state, ref))
            root = Path(state["data_dir"])
            index_path = root / "artifacts/index.jsonl"
            ledger_path = root / "ledger/events.jsonl"
            index = index_path.read_text().splitlines()
            events = ledger_path.read_bytes()
            self.assertEqual(_run_statistics(state, ref), {})
            self.assertEqual(index_path.read_text().splitlines(), index)
            self.assertEqual(ledger_path.read_bytes(), events)
            files = {
                entry["artifact_type"]: root / entry["path_ref"]
                for entry in map(json.loads, index)
                if entry["workflow_step_id"] == "step-002-assembly_review"
            }
            stats = files["assembly_review.related_species_statistics_pack"]
            nb = files["assembly_review.comparative_notebook"]
            self.assertTrue(files["assembly_review.figure.n50_distribution"].is_file())
            audit = audit_run_storage(root)
            self.assertEqual(
                audit["artifact_index"]["verified_record_count"], len(index)
            )
            pack = json.loads(stats.read_text())
            self.assertEqual(pack["target_position"]["n50_percentile"], 50)
            self.assertEqual(pack["target_position"]["busco_complete_percentile"], 0)
            notebook = nbformat.read(nb, as_version=4)
            (cell,) = [c for c in notebook.cells if c.cell_type == "code"]
            context = {}
            with chdir(nb.parent):
                exec(cell.source.replace("%matplotlib inline\n", ""), context)
            context["plt"].close(context["fig"])
            self.assertEqual(context["statistics_pack"], pack)
            self.assertEqual(sorted(context["contig_n50_bp"]), [10, 20])

            figures = state["stage_outputs"]["assembly_review"]["comparative_figures"]
            other = (
                root
                / "artifacts/steps/step-003-assembly_review"
                / "assembly_review/figures/n50_distribution.png"
            )
            other.parent.mkdir(parents=True)
            other.write_bytes(Path(figures["n50_distribution"]).read_bytes())
            figures["n50_distribution"] = str(other)
            with self.assertRaisesRegex(ValueError, "this review step"):
                _run_statistics(state, ref)
            self.assertEqual(index_path.read_text().splitlines(), index)
            self.assertEqual(ledger_path.read_bytes(), events)

    def test_multiple_candidates_have_no_single_target(self):
        self.assertEqual(
            _target_measurements({"candidates": [_candidate("c1"), _candidate("c2")]}),
            (None, None),
        )

    def test_extract_target_metrics_works_for_single_candidate(self):
        """Metric extraction returns metrics for exactly one candidate."""
        ar_out_single = {
            "candidates": [_candidate("c1")],
            "signals": [
                {
                    "candidate_id": "c1",
                    "signal_name": "quast",
                    "status": "available",
                    "metadata": {
                        "metrics": {
                            "n50": 123456,
                            "total_length": 500000000,
                            "gc_percent": 42.5,
                        }
                    },
                },
                {
                    "candidate_id": "c1",
                    "signal_name": "busco",
                    "status": "available",
                    "metadata": {
                        "metrics": {
                            "complete_percent": 95.2,
                            "duplicated_percent": 1.3,
                            "single_copy_percent": 93.9,
                            "fragmented_percent": 2.5,
                            "missing_percent": 2.3,
                        }
                    },
                },
            ],
        }

        result, lineage = _target_measurements(ar_out_single)
        self.assertIsNone(lineage)
        self.assertIsNotNone(result)
        self.assertEqual(result["n50_bp"], 123456.0)
        self.assertEqual(result["assembly_size_bp"], 500000000.0)
        self.assertEqual(result["gc_percent"], 42.5)
        self.assertEqual(result["busco_complete_percent"], 95.2)
        self.assertEqual(result["busco_duplicated_percent"], 1.3)

        self.assertEqual(result["busco_single_copy_percent"], 93.9)
        self.assertEqual(result["busco_fragmented_percent"], 2.5)
        self.assertEqual(result["busco_missing_percent"], 2.3)

    def test_busco_lineage_follows_the_measurement_used_for_the_candidate(self):
        def signal(value, lineage):
            return {
                "candidate_id": "c1",
                "signal_name": "busco",
                "status": "available",
                "metadata": {
                    "metrics": {"complete_percent": value},
                    "provenance": {"lineage_name": lineage},
                },
            }

        old, current = signal(10, "first_odb10"), signal(90, "last_odb12")
        state = {"candidates": [_candidate("c1")], "signals": [old, current]}
        self.assertEqual(
            _target_measurements(state), ({"busco_complete_percent": 90}, "last_odb12")
        )
        current["status"] = "failed"
        self.assertEqual(
            _target_measurements(state), ({"busco_complete_percent": 10}, "first_odb10")
        )
        old["metadata"] = {
            "lineage_name": "wrong_source",
            "metrics": {"complete_percent": 10},
        }
        self.assertIsNone(_target_measurements(state)[1])

    def test_unconfirmed_contig_level_keeps_length_without_ranking_n50(self):
        quast = {
            "candidate_id": "c1",
            "signal_name": "quast",
            "status": "available",
            "metadata": {"metrics": {"n50": 123456, "total_length": 500000000}},
        }
        scaffold = _candidate("c1", "hic_scaffolding")
        scaffold["primary_output_ref"]["artifact_type"] = (
            "hic_scaffolding.chromosome_scaffolded_assembly"
        )
        for candidate in (scaffold, _candidate("c1", "inventory.registered_assembly")):
            metrics, _ = _target_measurements(
                {"candidates": [candidate], "signals": [quast]}
            )
            self.assertEqual(metrics, {"assembly_size_bp": 500000000})


if __name__ == "__main__":
    unittest.main()
