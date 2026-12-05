---
name: pipeline-optimize
description: Optimize indexed VCF and BED workloads, profile Nextflow and Snakemake, run paired workflow trials and benchmark gathered variant calls against locked GIAB HG002 Q100 truth.
---

# Genome workflow optimization

Use `bioopt pipeline --help` from the package or `python scripts/pipeline_opt.py --help` from this skill directory. The profile reader uses the Python standard library. Install the package with the `vcf` extra for the HTSlib kernels. The local workflows in `workflows/` invoke the installed `bioopt` executable.

1. Capture the baseline on immutable inputs. Inspect a Nextflow trace with `bioopt pipeline profile --nextflow trace.tsv --out baseline-profile` or a Snakemake benchmark directory with `--snakemake bench`. Use `--benchmark-extended` for allocation and cost information.
2. For a POS-owned VCF projection, supply an input directory containing `calls.vcf.gz`, its index, `reference.fa.fai` and `targets.bed`. Run `bioopt pipeline tune --engine snakemake --input inputs --baseline 1,0 --trial 4,4096 --rounds 3 --out study`. It calibrates per-task reservations, runs fresh alternating trials and compares every gathered VCF with the baseline or a supplied independent expected output.
3. For a truth benchmark, lock both variant classes with `bioopt pipeline lock`. The `q100-grch38` preset fixes the GIAB HG002 v5.0q release based on T2T-HG002 Q100 v1.1. Provide the matching indexed FASTA, each published VCF/BED pair and publisher checksum lists. Freeze the manifest SHA-256 and thresholds. Use `--stratum NAME=BED` for each required region.
4. Run `bioopt pipeline evaluate --bundle truth --manifest-sha256 HASH --small-query small.vcf.gz --sv-query sv.vcf.gz --out quality`. Perform haplotype and SV matching once calls have been gathered. Optional `tune --bundle truth --kind small --companion-query sv.vcf.gz` applies both truth gates before a configuration enters the measured Pareto front.

Use the indexed POS projection for target extraction. Alignment, local assembly and calling across shard edges require each caller's context and trimming rules. In a workflow profile, task times sum across parallel workers and the largest task RSS measures one worker. Use end-to-end wall time for throughput claims. Local reservations need confirmation under the intended scheduler. Windows users can run the HTSlib kernels and workflow engines in WSL2 with a Linux installation of BioOpt.

The contract for interval ownership, trace units, workflow experiments and both truth evaluators is in `references/workflows.md`. Standalone truth evaluation and tuning also use the companion bio-gates modules, available in the installed BioOpt package or a sibling bio-gates skill.
