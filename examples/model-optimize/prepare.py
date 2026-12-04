"""Select prespecified cortex measurements and recover the biological subject ID."""

import argparse
import csv
from pathlib import Path

FEATURES = ["DYRK1A_N", "ITSN1_N", "BDNF_N", "NR1_N", "NR2A_N", "pAKT_N", "pBRAF_N",
            "pCAMKII_N", "pCREB_N", "pELK_N", "pERK_N", "pJNK_N"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    rows = []
    with args.source.open(encoding="utf-8-sig", newline="") as src:
        for row in csv.DictReader(src):
            sample = row["MouseID"]
            mouse, separator, replicate = sample.rpartition("_")
            if not mouse or not separator or not replicate.isdigit():
                raise ValueError(f"unexpected MouseID {sample!r}")
            target = {"Control": 0, "Ts65Dn": 1}[row["Genotype"]]
            rows.append([sample, mouse, target, *(row[key] for key in FEATURES)])
    with args.destination.open("x", encoding="utf-8", newline="") as dst:
        writer = csv.writer(dst, delimiter="\t", lineterminator="\n")
        writer.writerow(["sample", "mouse", "trisomy", *FEATURES])
        writer.writerows(rows)


if __name__ == "__main__":
    main()
