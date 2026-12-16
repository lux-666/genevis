"""Build the runtime wheel and its matching Codex skill archive."""

from __future__ import annotations

import argparse
import runpy
import shutil
import subprocess
import sys
import tempfile
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "gene-agent"


def check_wheel(wheel: Path, version: str) -> None:
    tracked = set(
        subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
        .decode()
        .split("\0")
    )
    descriptor_prefix = "app/_descriptors/"
    with ZipFile(wheel) as package:
        names = package.namelist()
        metadata = next(name for name in names if name.endswith(".dist-info/METADATA"))
        if BytesParser().parsebytes(package.read(metadata))["Version"] != version:
            raise ValueError("Wheel version differs from app/version.py")
        for name in names:
            if name.startswith(metadata.rsplit("/", 1)[0] + "/"):
                continue
            if "/cases/" in name or name == "app/knowledge/v5_projection.py":
                raise ValueError(f"Developer data or code in wheel: {name}")
            if name == descriptor_prefix + "envs.yaml.example":
                source = "docs/examples/envs.yaml.example"
            elif name.startswith(descriptor_prefix) and name not in tracked:
                source = "descriptors/" + name.removeprefix(descriptor_prefix)
            else:
                source = name
            if not name.startswith("app/") or source not in tracked:
                raise ValueError(f"Unexpected runtime wheel file: {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    output = args.output_dir.resolve()
    version = runpy.run_path(str(ROOT / "app" / "version.py"))["__version__"]
    output.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as temporary:
        staging = Path(temporary)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "hatchling",
                "build",
                "-t",
                "wheel",
                "-d",
                temporary,
            ],
            cwd=ROOT,
            check=True,
        )
        (wheel,) = staging.glob("*.whl")
        check_wheel(wheel, version)
        skill_archive = staging / f"gene-agent-skill-{version}.zip"
        with ZipFile(skill_archive, "w", compression=ZIP_DEFLATED) as archive:
            for relative in (
                "SKILL.md",
                "references/inputs-and-config.md",
                "references/stage-results.md",
            ):
                archive.write(SKILL / relative, f"gene-agent/{relative}")
            archive.writestr("gene-agent/VERSION", version + "\n")
            archive.write(
                ROOT / "docs/examples/envs.yaml.example",
                "gene-agent/templates/envs.yaml.example",
            )
            for name in (
                "reads.yaml",
                "assembly.yaml",
                "through-dedup.json",
                "dedup.json",
            ):
                archive.write(
                    SKILL / "templates" / name, f"gene-agent/templates/{name}"
                )
        for artifact in (wheel, skill_archive):
            print(shutil.copyfile(artifact, output / artifact.name))


if __name__ == "__main__":
    main()
