"""Compare existing FASTA records by exact content, retaining copy counts."""

from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from typing import Any

from app.stages.sequences import read_sequences

SequenceInventory = dict[tuple[int, str], list[str]]


def sequence_inventory(path: Path) -> SequenceInventory:
    seen: set[str] = set()
    records: SequenceInventory = defaultdict(list)
    for name, sequence in read_sequences(path, "fasta"):
        if name in seen:
            raise ValueError(f"duplicate scaffold identifier: {name}")
        seen.add(name)
        records[len(sequence), sha256(sequence.encode("ascii")).hexdigest()].append(
            name
        )
    return dict(records)


def _difference(
    first: SequenceInventory, second: SequenceInventory, limit: int | None
) -> dict[str, Any]:
    examples: list[dict[str, Any]] = []
    count = bases = 0
    for key in sorted(first, reverse=True):
        length, digest = key
        copies = len(first[key]) - len(second.get(key, []))
        if copies <= 0:
            continue
        count += copies
        bases += length * copies
        if limit is None or len(examples) < limit:
            examples.append(
                {
                    "sha256": digest,
                    "length_bp": length,
                    "copies": copies,
                    "source_ids": first[key][:limit],
                }
            )
    return {
        "count": count,
        "bases_bp": bases,
        "sequences": examples,
        "truncated": sum(item["copies"] for item in examples) < count
        or any(len(item["source_ids"]) < item["copies"] for item in examples),
    }


def total_bp(records: SequenceInventory) -> int:
    return sum(length * len(names) for (length, _), names in records.items())


def sequence_changes(
    before: SequenceInventory, after: SequenceInventory, *, limit: int | None = 10
) -> dict[str, Any]:
    source, result = total_bp(before), total_bp(after)
    return {
        "comparison": "exact_uppercase_sequence_multiset",
        "before_bp": source,
        "after_bp": result,
        "delta_bp": result - source,
        "removed": _difference(before, after, limit),
        "added": _difference(after, before, limit),
    }
