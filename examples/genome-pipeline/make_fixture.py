"""Build deterministic, nonclinical reference, truth and fragmented targets for both workflow examples."""

import argparse
import random
import tempfile
from pathlib import Path

import pysam


def generate(folder, sites):
    if sites < 8:
        raise ValueError("at least eight sites required")
    folder.parent.mkdir(parents=True, exist_ok=True)
    if folder.exists():
        raise ValueError(f"choose a new directory: {folder}")
    with tempfile.TemporaryDirectory(dir=folder.parent) as temporary:
        stage = Path(temporary) / "data"
        stage.mkdir()
        rng = random.Random(4702)
        length = sites * 48 + 300
        sequence = "".join(rng.choices("ACGT", k=length))
        reference = stage / "reference.fa"
        reference.write_text(
            ">chrDemo\n" + "\n".join(sequence[i : i + 80] for i in range(0, length, 80)) + "\n"
        )
        pysam.faidx(str(reference))
        header = (
            "##fileformat=VCFv4.2\n"
            + f"##contig=<ID=chrDemo,length={length}>\n"
            + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            + '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
            + '##FORMAT=<ID=PL,Number=G,Type=Integer,Description="Phred genotype likelihoods">\n'
            + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tDEMO\n"
        )

        def record(pos, ref, alt, genotype="0/1:40:40,0,60"):
            return f"chrDemo\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT:GQ:PL\t{genotype}\n"

        def compress(name, records):
            path = stage / (name + ".vcf")
            with path.open("w", newline="\n") as f:
                f.write(header)
                f.writelines(records)
            gz = str(path) + ".gz"
            pysam.tabix_compress(str(path), gz)
            pysam.tabix_index(gz, preset="vcf")
            path.unlink()

        positions = range(100, sites * 48 + 100, 48)

        def calls(include_off_target):
            for pos in positions:
                ref = sequence[pos - 1]
                alt = next(base for base in "ACGT" if base != ref)
                yield record(pos, ref, alt)
                if include_off_target:
                    ref = sequence[pos + 19]
                    yield record(pos + 20, ref, next(base for base in "TGCA" if base != ref))

        compress("calls", calls(True))
        compress("small-truth", calls(False))
        pos = 100
        ref = sequence[pos - 1 : pos + 60]
        deletion = record(pos, ref, ref[0])
        compress("sv-truth", [deletion])
        pad = sequence[pos - 2]
        compress("sv-calls", [record(pos - 1, pad + ref, pad + ref[0])])
        compress("sv-wrong-genotype", [record(pos, ref, ref[0], "1/1:40:60,40,0")])
        with (stage / "targets.bed").open("w", newline="\n") as f:
            for pos in positions:
                f.write(f"chrDemo\t{pos - 4}\t{pos + 4}\n")
        (stage / "small.bed").write_text(f"chrDemo\t0\t{length}\n")
        (stage / "sv.bed").write_text(f"chrDemo\t20\t{length - 20}\n")
        (stage / "demo-stratum.bed").write_text(f"chrDemo\t20\t{length // 2}\n")
        stage.rename(folder)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--sites", type=int, default=4096)
    args = parser.parse_args()
    generate(args.out.absolute(), args.sites)
