from __future__ import annotations

import pytest

from app.domains.assembly.software_knowledge import (
    capture_software_knowledge,
    explain_settings,
)
from app.knowledge.assembly_cases import SourceMethod


@pytest.fixture(scope="module")
def software():
    return capture_software_knowledge()


def test_explains_typographic_long_flags_and_compact_short_options(software):
    method = SourceMethod(
        tool="hifiasm",
        settings=("–telo-m CCCTAA -l0 -D10 -telo-mist",),
    )
    assert set(explain_settings(method, software)["settings"]) == {
        "--telo-m",
        "-l",
        "-D",
    }


def test_setting_names_require_token_boundaries(software):
    method = SourceMethod(
        tool="hifiasm",
        settings=("-telo-m motif -DANGER -level -l0junk -l-extra --ont-test",),
    )
    assert explain_settings(method, software)["settings"] == {}
    prose = SourceMethod(
        tool="NextDenovo", settings=("Read cutoff based on genome size estimates.",)
    )
    assert explain_settings(prose, software)["settings"] == {}


@pytest.mark.parametrize(
    "mode,flags,ont",
    [
        (None, "", False),
        ("contig", "", False),
        ("HiFi + ONT", "", False),
        ("ONT simplex", "", True),
        (None, "--ont", True),
    ],
)
def test_hifiasm_notes_follow_explicit_source_mode(software, mode, flags, ont):
    method = SourceMethod(
        tool="hifiasm", mode=mode, settings=(f"{flags} --low-het --rl-cut 1000",)
    )
    for catalogs in (software, dict(reversed(software.items()))):
        settings = explain_settings(method, catalogs)["settings"]
        # Both modes document --low-het. Only ONT gives input-length guidance.
        assert "unconfirmed" in settings["--low-het"]["notes"]
        assert ("ONT" in (settings["--rl-cut"]["notes"] or "")) == ont


def test_numeric_suffixes_only_apply_to_numeric_options(software):
    method = SourceMethod(tool="hifiasm", settings=("-h1 R1.fq -h2 R2.fq -l0 -t32",))
    assert set(explain_settings(method, software)["settings"]) == {"-l", "-t"}
    help_only = SourceMethod(tool="hifiasm", settings=("-h",))
    assert set(explain_settings(help_only, software)["settings"]) == {"-h"}
