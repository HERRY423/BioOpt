"""Baseline for a lossless table serialization benchmark. The objective is bytes."""

import csv
import sys


def write_table(source, destination):
    with open(source, encoding="utf-8", newline="") as src, open(
        destination, "w", encoding="utf-8", newline=""
    ) as dst:
        writer = csv.writer(dst, delimiter="\t", quoting=csv.QUOTE_ALL, lineterminator="\n")
        writer.writerows(csv.reader(src, delimiter="\t"))


if __name__ == "__main__":
    write_table(*sys.argv[1:])
