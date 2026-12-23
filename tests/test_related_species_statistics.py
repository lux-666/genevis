"""Tests for local NCBI related-species statistics pack."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from app.reference.ncbi import build_related_species_statistics_pack

_HEADERS = [
    "Assembly Accession",
    "Current Accession",
    "Assembly Name",
    "Organism Name",
    "Organism Taxonomic ID",
    "Source Database",
    "Assembly Assembly Method",
    "Assembly Stats Total Number of Chromosomes",
    "Assembly Stats Total Sequence Length",
    "Assembly Stats Number of Contigs",
    "Assembly Stats Number of Scaffolds",
    "Assembly Stats Contig N50",
    "Assembly Stats Scaffold N50",
    "Assembly Stats GC Percent",
    "Annotation BUSCO Lineage",
    "Annotation BUSCO Complete",
    "Annotation BUSCO Duplicated",
    "Annotation BUSCO Single Copy",
    "Annotation BUSCO Fragmented",
    "Annotation BUSCO Missing",
    "Assembly Type",
    "Assembly Level",
]


class RelatedSpeciesStatisticsTests(unittest.TestCase):
    def _reference_dir(self, tmpdir: str) -> Path:
        root = Path(tmpdir) / "ncbi_metazoa"
        root.mkdir()
        return root

    def _write_records(
        self,
        root: Path,
        rows: list[dict[str, str]],
        lineage: dict[str, str],
        *,
        lineage_header: str = "Organism Taxonomic ID",
    ) -> None:
        with (root / "Metazoa.ncbi.tsv").open(
            "w", encoding="utf-8", newline=""
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=_HEADERS, delimiter="\t")
            writer.writeheader()
            writer.writerows(rows)
        lineage_text = (
            lineage_header
            + "\n"
            + "".join(f"{taxid} {value}\n" for taxid, value in lineage.items())
        )
        (root / "Metazoa.ncbi.lineage").write_text(lineage_text, encoding="utf-8")
        (root / "Metazoa.ncbi.lineage2").write_text(lineage_text, encoding="utf-8")
        (root / "Metazoa.ncbi.json").write_text("{}\n", encoding="utf-8")

    def _row(
        self,
        accession: str,
        organism: str,
        taxid: str,
        *,
        assembly: str = "primary",
        scaffold_n50: str = "100",
        contig_n50: str = "10",
        total_length: str = "600",
        gc_percent: str = "41",
        chromosome_count: str = "21",
        assembly_level: str = "Chromosome",
    ) -> dict[str, str]:
        return {
            "Assembly Accession": accession,
            "Current Accession": accession,
            "Assembly Name": assembly,
            "Organism Name": organism,
            "Organism Taxonomic ID": taxid,
            "Source Database": "SOURCE_DATABASE_GENBANK",
            "Assembly Assembly Method": "assembler",
            "Assembly Stats Total Number of Chromosomes": chromosome_count,
            "Assembly Stats Total Sequence Length": total_length,
            "Assembly Stats Number of Contigs": "20",
            "Assembly Stats Number of Scaffolds": "10",
            "Assembly Stats Contig N50": contig_n50,
            "Assembly Stats Scaffold N50": scaffold_n50,
            "Assembly Stats GC Percent": gc_percent,
            "Annotation BUSCO Lineage": "actinopterygii_odb10",
            "Assembly Level": assembly_level,
        }

    def test_four_file_set_missing_is_unavailable_with_empty_cohorts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "ncbi_metazoa"
            root.mkdir()

            pack = build_related_species_statistics_pack(
                "Targetus absentus", reference_dir=root
            )

            self.assertEqual(pack["status"], "unavailable")
            self.assertEqual(pack["schema_version"], 2)
            self.assertEqual(
                pack["metric_definitions"]["gc_percent"]["unit"], "percent"
            )
            self.assertEqual(
                pack["computed_summary"]["metric_counts"]["gc_percent"]["valid"], 0
            )
            self.assertEqual(pack["display_cohort"]["records"], [])
            self.assertEqual(pack["analysis_cohort"]["records"], [])
            self.assertTrue(
                any(
                    note.startswith("reference_four_file_set_invalid")
                    for note in pack["notes"]
                )
            )
            self.assertEqual(
                pack["tier_counts"],
                {"exact": 0, "same_genus": 0, "same_family": 0, "same_order": 0},
            )

    def test_json_lines_source_is_not_parsed_as_one_json_value(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            self._write_records(
                root,
                [self._row("GCA_000000001.1", "Targetus absentus", "1")],
                {"1": "Metazoa;Targetiformes;Targetidae;Targetus;Targetus absentus"},
            )
            (root / "Metazoa.ncbi.json").write_text("{}\n{}\n", encoding="utf-8")

            pack = build_related_species_statistics_pack(
                "Targetus absentus", reference_dir=root
            )

            self.assertEqual(pack["status"], "available")

    def test_alias_resolution_and_cross_tier_collection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            self._write_records(
                root,
                [
                    self._row("GCA_000000001.1", "Targetus absentus", "1"),
                    self._row("GCA_000000002.1", "Targetus relative", "2"),
                    self._row("GCA_000000003.1", "Otherus familymember", "3"),
                    self._row("GCA_000000004.1", "Yetanother ordermember", "4"),
                ],
                {
                    "1": "Metazoa;Targetiformes;Targetidae;Targetus;Targetus absentus",
                    "2": "Metazoa;Targetiformes;Targetidae;Targetus;Targetus relative",
                    "3": (
                        "Metazoa;Targetiformes;Targetidae;Otherus;Otherus familymember"
                    ),
                    "4": (
                        "Metazoa;Targetiformes;Otheridae;"
                        "Yetanother;Yetanother ordermember"
                    ),
                },
            )

            pack = build_related_species_statistics_pack(
                "Targetus absentus", reference_dir=root
            )

            self.assertEqual(pack["status"], "available")
            self.assertEqual(pack["target"]["resolution"], "scientific_name_input")
            self.assertEqual(
                pack["tier_counts"],
                {"exact": 1, "same_genus": 1, "same_family": 1, "same_order": 1},
            )
            taxids_by_tier = {
                r["tier"]: r["taxid"] for r in pack["analysis_cohort"]["records"]
            }
            self.assertEqual(
                taxids_by_tier,
                {
                    "exact": "1",
                    "same_genus": "2",
                    "same_family": "3",
                    "same_order": "4",
                },
            )

    def test_single_field_header_preserves_cross_tier_collection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            self._write_records(
                root,
                [
                    self._row("GCA_000000001.1", "Targetus absentus", "1"),
                    self._row("GCA_000000002.1", "Targetus relative", "2"),
                    self._row("GCA_000000003.1", "Otherus familymember", "3"),
                    self._row("GCA_000000004.1", "Yetanother ordermember", "4"),
                ],
                {
                    "1": "Metazoa;Targetiformes;Targetidae;Targetus;Targetus absentus",
                    "2": "Metazoa;Targetiformes;Targetidae;Targetus;Targetus relative",
                    "3": (
                        "Metazoa;Targetiformes;Targetidae;Otherus;Otherus familymember"
                    ),
                    "4": (
                        "Metazoa;Targetiformes;Otheridae;Yetanother;"
                        "Yetanother ordermember"
                    ),
                },
            )

            pack = build_related_species_statistics_pack(
                "Targetus absentus", reference_dir=root
            )

            self.assertEqual(
                pack["tier_counts"],
                {"exact": 1, "same_genus": 1, "same_family": 1, "same_order": 1},
            )

    def test_duplicate_taxid_uses_last_lineage_row(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            self._write_records(
                root,
                [self._row("GCA_000000003.1", "Otherus familymember", "3")],
                {"3": "Metazoa;Otheridae;Otherus"},
            )
            (root / "Metazoa.ncbi.lineage").write_text(
                "Organism Taxonomic ID\n"
                "3 Metazoa;Targetiformes;Targetidae;Otherus\n"
                "3 Metazoa;Otheridae;Otherus\n",
                encoding="utf-8",
            )

            pack = build_related_species_statistics_pack(
                "Targetus absentus", reference_dir=root
            )

            self.assertEqual(pack["tier_counts"]["same_family"], 0)
            self.assertEqual(pack["tier_counts"]["same_order"], 0)

    def test_malformed_lineage_headers_are_unreadable(self):
        malformed_headers = {
            "empty_file": ("", "reference_source_empty:Metazoa.ncbi.lineage"),
            "wrong_first_header": (
                "Wrong Taxonomic ID\n",
                "reference_source_unreadable:ValueError",
            ),
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            self._write_records(
                root,
                [self._row("GCA_000000003.1", "Otherus familymember", "3")],
                {"3": "Metazoa;Targetiformes;Targetidae;Otherus"},
            )
            for label, (contents, expected_note) in malformed_headers.items():
                with self.subTest(header=label):
                    (root / "Metazoa.ncbi.lineage").write_text(
                        contents, encoding="utf-8"
                    )
                    pack = build_related_species_statistics_pack(
                        "Targetus absentus", reference_dir=root
                    )

                    self.assertEqual(pack["status"], "unavailable")
                    self.assertIn(expected_note, pack["notes"])

    def test_taxid_priority_dedup_across_tiers(self):
        # Taxid 2 organism name also matches genus criterion; it must be assigned to
        # the most specific tier (exact-equivalent handling doesn't apply here since
        # organism name differs, so it lands in same_genus) and not reappear in
        # same_family/same_order even though its lineage also matches those terms.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            self._write_records(
                root,
                [
                    self._row("GCA_000000002.1", "Targetus relative", "2"),
                ],
                {
                    "2": "Metazoa;Targetiformes;Targetidae;Targetus;Targetus relative",
                },
            )

            pack = build_related_species_statistics_pack(
                "Targetus absentus", reference_dir=root
            )

            self.assertEqual(
                pack["tier_counts"],
                {"exact": 0, "same_genus": 1, "same_family": 0, "same_order": 0},
            )
            tiers_seen = {r["tier"] for r in pack["analysis_cohort"]["records"]}
            self.assertEqual(tiers_seen, {"same_genus"})
            taxids = [r["taxid"] for r in pack["analysis_cohort"]["records"]]
            self.assertEqual(taxids.count("2"), 1)

    def test_alternate_haplotype_exclusion(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            self._write_records(
                root,
                [
                    self._row(
                        "GCA_000000011.1",
                        "Abia aenea",
                        "11",
                        assembly="Abia_aenea.primary",
                    ),
                    self._row(
                        "GCA_000000012.1",
                        "Abia aenea",
                        "11",
                        assembly="Abia_aenea.hap1",
                    ),
                    self._row(
                        "GCA_000000013.1",
                        "Abia aenea",
                        "11",
                        assembly="Abia_aenea_hap2",
                    ),
                    self._row(
                        "GCA_000000014.1",
                        "Abia aenea",
                        "11",
                        assembly="Abia aenea maternal haplotype",
                    ),
                    self._row(
                        "GCA_000000015.1",
                        "Abia aenea",
                        "11",
                        assembly="Abia aenea paternal haplotype",
                    ),
                    {
                        **self._row(
                            "GCA_000000016.1",
                            "Abia aenea",
                            "11",
                            assembly="Abia_aenea.clean_name",
                        ),
                        "Assembly Type": "alternate-pseudohaplotype",
                    },
                ],
                {"11": "Metazoa;Hymenoptera;Tenthredinidae;Abia;Abia aenea"},
            )

            pack = build_related_species_statistics_pack(
                "Abia aenea", reference_dir=root
            )

            self.assertEqual(
                [r["accession"] for r in pack["analysis_cohort"]["records"]],
                ["GCA_000000011.1"],
            )
            self.assertEqual(
                {
                    r["accession"]
                    for r in pack["analysis_cohort"][
                        "excluded_alternate_haplotype_records"
                    ]
                },
                {
                    "GCA_000000012.1",
                    "GCA_000000013.1",
                    "GCA_000000014.1",
                    "GCA_000000015.1",
                    "GCA_000000016.1",
                },
            )

    def test_display_cohort_truncates_to_25_analysis_holds_more(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            rows = [
                self._row(f"GCA_0000000{i:02d}.1", "Targetus absentus", str(i))
                for i in range(1, 31)
            ]
            lineage = {
                str(i): "Metazoa;Targetiformes;Targetidae;Targetus;Targetus absentus"
                for i in range(1, 31)
            }
            self._write_records(root, rows, lineage)

            pack = build_related_species_statistics_pack(
                "Targetus absentus", reference_dir=root
            )

            self.assertEqual(len(pack["display_cohort"]["records"]), 25)
            self.assertEqual(len(pack["analysis_cohort"]["records"]), 30)

    def test_computed_summary_quartiles_mode_and_composition(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            rows = [
                self._row(
                    "GCA_000000001.1",
                    "Targetus absentus",
                    "1",
                    total_length="100",
                    chromosome_count="10",
                ),
                self._row(
                    "GCA_000000002.1",
                    "Targetus absentus2",
                    "2",
                    total_length="200",
                    chromosome_count="10",
                ),
                self._row(
                    "GCA_000000003.1",
                    "Targetus absentus3",
                    "3",
                    total_length="300",
                    chromosome_count="12",
                ),
                self._row(
                    "GCF_000000004.1",
                    "Targetus absentus4",
                    "4",
                    total_length="400",
                    chromosome_count="12",
                ),
            ]
            lineage = {
                str(i): "Metazoa;Targetiformes;Targetidae;Targetus;Targetus absentusX"
                for i in range(1, 5)
            }
            self._write_records(root, rows, lineage)

            pack = build_related_species_statistics_pack(
                "Targetus absentus", reference_dir=root
            )

            values = [100, 200, 300, 400]
            expected_q1, expected_median, expected_q3 = self._hand_quantiles(values)
            summary = pack["computed_summary"]["metrics"]["total_sequence_length_bp"]
            self.assertEqual(summary["min"], 100)
            self.assertEqual(summary["max"], 400)
            self.assertAlmostEqual(summary["q1"], expected_q1, places=2)
            self.assertAlmostEqual(summary["median"], expected_median, places=2)
            self.assertAlmostEqual(summary["q3"], expected_q3, places=2)

            # chromosome counts: 10, 10, 12, 12 -> tie -> pick smaller value (10)
            self.assertEqual(pack["computed_summary"]["chromosome_count_mode"], 10)

            composition = pack["computed_summary"]["cohort_composition"]
            self.assertEqual(composition["by_accession_type"], {"GCF": 1, "GCA": 3})
            self.assertEqual(composition["by_assembly_level"]["chromosome"], 4)
            self.assertEqual(sum(composition["by_tier"].values()), 4)

    def _hand_quantiles(self, values: list[float]) -> tuple[float, float, float]:
        import statistics

        return tuple(statistics.quantiles(sorted(values), n=4, method="inclusive"))

    def test_target_position_percentiles_and_unavailable_without_target_metrics(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            rows = [
                self._row(
                    "GCA_000000001.1",
                    "Targetus absentus",
                    "1",
                    scaffold_n50="100",
                    contig_n50="10",
                ),
                self._row(
                    "GCA_000000002.1",
                    "Targetus absentus2",
                    "2",
                    scaffold_n50="200",
                    contig_n50="20",
                ),
                self._row(
                    "GCA_000000003.1",
                    "Targetus absentus3",
                    "3",
                    scaffold_n50="300",
                    contig_n50="30",
                ),
                self._row(
                    "GCA_000000004.1",
                    "Targetus absentus4",
                    "4",
                    scaffold_n50="400",
                    contig_n50="40",
                ),
            ]
            lineage = {
                str(i): "Metazoa;Targetiformes;Targetidae;Targetus;Targetus absentusX"
                for i in range(1, 5)
            }
            self._write_records(root, rows, lineage)

            pack_no_metrics = build_related_species_statistics_pack(
                "Targetus absentus", reference_dir=root
            )
            self.assertFalse(pack_no_metrics["target_position"]["available"])
            self.assertIn(
                "target_metrics_not_provided",
                pack_no_metrics["target_position"]["notes"],
            )

            # target n50 of 25 -> 2 values below (10, 20), 0 equal, out of 4 -> 50.0
            pack = build_related_species_statistics_pack(
                "Targetus absentus",
                reference_dir=root,
                target_metrics={"n50_bp": 25},
            )
            self.assertTrue(pack["target_position"]["available"])
            self.assertEqual(pack["target_position"]["basis"]["n50"], "contig_n50_bp")
            self.assertEqual(pack["target_position"]["n50_percentile"], 50.0)
            self.assertIsNone(pack["target_position"]["gc_percentile"])
            self.assertTrue(
                any(
                    note.startswith("gc_percentile_unavailable:no_target_gc_percent")
                    for note in pack["target_position"]["notes"]
                )
            )

    def test_n50_denominator_excludes_scaffolds_and_counts_ties(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            rows = [
                self._row(
                    f"GCA_{i:09d}.1",
                    "Targetus test",
                    str(i),
                    contig_n50=c,
                    scaffold_n50=s,
                )
                for i, (c, s) in enumerate([("10", ""), ("20", "150"), ("", "500")], 1)
            ]
            self._write_records(root, rows, {})
            pack = build_related_species_statistics_pack(
                "Targetus test", reference_dir=root, target_metrics={"n50_bp": 20}
            )
            self.assertEqual(pack["target_position"]["n50_percentile"], 75)
            summary = pack["computed_summary"]
            self.assertEqual(
                summary["metric_counts"]["contig_n50_bp"],
                {"valid": 2, "missing": 1, "excluded": 0},
            )
            self.assertEqual(summary["metrics"]["scaffold_n50_bp"]["median"], 325)
            self.assertEqual(summary["metrics"]["contig_n50_bp"]["median"], 15)
            self.assertEqual(pack["metric_definitions"]["contig_n50_bp"]["unit"], "bp")
            self._write_records(root, rows[-1:], {})
            pack = build_related_species_statistics_pack(
                "Targetus test", reference_dir=root, target_metrics={"n50_bp": 20}
            )
            self.assertIsNone(pack["target_position"]["n50_percentile"])
            self.assertNotIn("contig_n50_bp", pack["computed_summary"]["metrics"])

    def test_invalid_reference_values_do_not_become_percentages_or_zero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            row = self._row(
                "GCA_000000001.1",
                "Targetus test",
                "1",
                contig_n50="Inf",
                gc_percent="NaN",
            )
            row["Annotation BUSCO Complete"] = "95"
            self._write_records(root, [row], {})
            pack = build_related_species_statistics_pack(
                "Targetus test", reference_dir=root
            )
            record = pack["analysis_cohort"]["records"][0]
            self.assertIsNone(record["contig_n50_bp"])
            self.assertIsNone(record["gc_percent"])
            self.assertIsNone(record["busco"]["complete"])
            self.assertIn("invalid_ncbi_busco_fraction_excluded", pack["notes"])

    def test_busco_percentages_are_compared_only_with_matching_lineage(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = self._reference_dir(tmpdir)
            rows = [
                {
                    **self._row(f"GCA_{i:09d}.1", "Targetus test", str(i)),
                    "Annotation BUSCO Lineage": lineage,
                    "Annotation BUSCO Complete": complete,
                    "Annotation BUSCO Duplicated": "0.003",
                    "Annotation BUSCO Single Copy": "0.967",
                    "Annotation BUSCO Fragmented": "0",
                    "Annotation BUSCO Missing": "0.03",
                }
                for i, (lineage, complete) in enumerate(
                    [
                        ("fish_odb10", "0.97"),
                        ("fish_odb10", ""),
                        ("fish_odb12", "0.8"),
                        ("", "0.7"),
                    ],
                    1,
                )
            ]
            self._write_records(root, rows, {})
            target = {"busco_complete_percent": 95, "busco_duplicated_percent": 0.3}
            pack = build_related_species_statistics_pack(
                "Targetus test",
                reference_dir=root,
                target_metrics=target,
                target_busco_lineage="fish_odb10",
            )
            record = next(
                r for r in pack["analysis_cohort"]["records"] if r["taxid"] == "1"
            )
            self.assertEqual(record["busco"]["complete"], 97)
            self.assertEqual(record["busco"]["fragmented"], 0)
            self.assertAlmostEqual(record["busco"]["single_copy"], 96.7)
            self.assertEqual(record["busco"]["missing"], 3)
            definition = pack["metric_definitions"]["busco_complete_percent"]
            self.assertEqual(definition["record_field"], "busco.complete")
            self.assertEqual(definition["candidate_field"], "busco.complete_percent")
            self.assertEqual(definition["unit"], "percent")
            summary = pack["computed_summary"]
            self.assertEqual(summary["busco_lineage"], "fish_odb10")
            self.assertEqual(
                summary["metric_counts"]["busco_complete_percent"],
                {"valid": 1, "missing": 1, "excluded": 2},
            )
            self.assertEqual(summary["metrics"]["busco_complete_percent"]["median"], 97)
            position = pack["target_position"]
            self.assertEqual(position["busco_complete_percentile"], 0)
            self.assertEqual(position["busco_duplicated_percentile"], 50)
            self.assertEqual(position["busco_lineage"], "fish_odb10")
            for lineage in (None, "fish_odb11"):
                pack = build_related_species_statistics_pack(
                    "Targetus test",
                    reference_dir=root,
                    target_metrics=target,
                    target_busco_lineage=lineage,
                )
                self.assertIsNone(pack["target_position"]["busco_complete_percentile"])
                self.assertNotIn(
                    "busco_complete_percent", pack["computed_summary"]["metrics"]
                )
                self.assertTrue(
                    any("lineage" in n for n in pack["target_position"]["notes"])
                )
            self._write_records(root, rows[:1], {})
            pack = build_related_species_statistics_pack(
                "Targetus test", reference_dir=root, target_metrics=target
            )
            self.assertEqual(pack["computed_summary"]["busco_lineage"], "fish_odb10")
            self.assertIsNone(pack["target_position"]["busco_complete_percentile"])


if __name__ == "__main__":
    unittest.main()
