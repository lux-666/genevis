"""Stream SeqKit's normalized reads into stats and augment its single TSV row."""

from __future__ import annotations

import csv
import math
import subprocess
import sys
from collections import Counter
from typing import IO

_ERROR_BY_BYTE = [
    10.0 ** ((33 - byte) / 10.0) if byte >= 33 else 1.0 for byte in range(256)
]
_TILDE_ERROR = _ERROR_BY_BYTE[126]


def measure(source: IO[bytes], sink: IO[bytes]) -> dict[str, int | float]:
    """Use bounded counters. FASTQ mean Phred is per read, rounded to 0.1."""
    reads = bases = 0
    short_reads = Counter[int]()
    qualities = Counter[int]()
    q40_bases = 0
    below_q40 = bytes(range(33 + 40))
    header = source.readline()
    while header:
        sink.write(header)
        if header.startswith(b"@"):
            # seqkit seq emits unwrapped FASTQ, including quality lines that
            # can themselves start with @ or +.
            seq, plus, quality = source.readline(), source.readline(), source.readline()
            sink.writelines((seq, plus, quality))
            quality = quality.rstrip(b"\r\n")
            length = len(seq.rstrip(b"\r\n"))
            if not plus.startswith(b"+") or length != len(quality):
                raise ValueError("Invalid normalized FASTQ record")
            if length:
                non_max = quality.translate(None, b"~")
                error_sum = (length - len(non_max)) * _TILDE_ERROR + sum(
                    map(_ERROR_BY_BYTE.__getitem__, non_max)
                )
                mean_phred = -10.0 * math.log10(error_sum / length)
                qualities[round(mean_phred * 10)] += 1
                q40_bases += len(quality.translate(None, below_q40))
            header = source.readline()
        elif header.startswith(b">"):
            length = 0
            header = source.readline()
            while header and not header.startswith(b">"):
                sink.write(header)
                length += len(header.rstrip(b"\r\n"))
                header = source.readline()
        else:
            raise ValueError("Expected normalized FASTA or FASTQ")
        reads += 1
        bases += length
        short_reads[1000] += length < 1000
        short_reads[5000] += length < 5000

    result: dict[str, int | float] = {"num_seqs": reads, "sum_len": bases}
    if reads:
        for cutoff in (1000, 5000):
            result[f"reads_lt_{cutoff}_fraction"] = short_reads[cutoff] / reads
    if reads and qualities.total() == reads:
        result["q40_percent"] = 100 * q40_bases / bases
        cumulative = 0
        for score, count in sorted(qualities.items()):
            cumulative += count
            for percentile in (25, 50, 75):
                if cumulative * 100 >= percentile * reads:
                    result.setdefault(f"read_mean_phred_p{percentile}", score / 10)
    return result


def main() -> None:
    with subprocess.Popen(
        sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as stats:
        assert stats.stdin is not None and stats.stdout is not None
        with stats.stdin:
            extra = measure(sys.stdin.buffer, stats.stdin)
        lines = stats.stdout.read().decode().splitlines()
        if stats.wait():
            raise SystemExit(stats.returncode)
    (row,) = csv.DictReader(lines, delimiter="\t")
    for field in ("num_seqs", "sum_len"):
        if int(row[field].replace(",", "")) != extra.pop(field):
            raise ValueError("SeqKit and distribution read totals differ")
    writer = csv.DictWriter(
        sys.stdout, fieldnames=[*row, *extra], delimiter="\t", lineterminator="\n"
    )
    writer.writeheader()
    writer.writerow({**row, **extra})


if __name__ == "__main__":
    main()
