---
name: bio-gates
description: Check expression tables, AnnData, VCF, Parquet/Arrow and SpatialData Zarr outputs. Evaluate stochastic clustering, embedding and spatial-domain algorithms with paired-seed confidence bounds and prove equivalence checks against planted faults.
---

# Bio Gates

For learned predictions, the companion `model-optimize` skill provides exact tensor checks and explicit AUROC or Pearson quality gates through `bioopt model compare`.

Run `scripts/bio_gate.py` relative to this loaded skill with Python 3.9+. A Python package install also exposes the same commands as `bioopt`. See `references/gates.md` for comparison rules, dependencies, fixture provenance and runner integration.

Use `references/stochastic.md` for the clustering, embedding and spatial templates. Freeze the seed list, joint confidence, biological identifiers, limits and spatial neighbor graph before evaluating a change. Exercise the controls with `bioopt prove stochastic`.

For fixed-cohort single-cell integration comparisons, use `references/integration.md` and exercise `bioopt prove integration` before comparing embeddings. Use batch and biological annotations from the frozen independent metadata.

Use `bioopt audit clusters` and `references/cluster-audit.md` to measure how a fixed partition recovers individual annotated cell types, including rare populations.

1. Select the format and identify precisely which outputs belong to the contract. Record the table key and numeric columns, AnnData slot rules, or the VCF normalization reference and its checksum. For haplotype or SV truth evaluation, freeze the single-sample callsets, confident BED, reference, indexes, engine version and minimum precision and recall. Use independent expected outputs. Record explicit user agreement and thresholds in the run specification before introducing a statistical comparison.
2. Run `bioopt prove table`, `bioopt prove anndata` or `bioopt prove vcf` with the same interpreter and VCF mode as the benchmark. Prove the actual workload driver on a known-good output and a domain-relevant incorrect candidate too.
3. Select inputs with `bioopt fixture list`. Fetch into the frozen spec directory or verify a local copy. Reserve the held-out input for the final comparison. Freeze all driver, fixture and reference files used by the run.
4. Use the comparator exit status for the optimization gate. A malformed artifact or missing dependency invalidates the check. Consult `references/ideas.yaml` when the measured profile matches a listed bottleneck.

Run `bioopt prove edge-suite` to exercise the rare-call, population-frequency, minority-cluster, local spatial and perturbation-response tracking cases. Materialize them with `bioopt fixture edge-suite --dir DIR`, freeze the relevant drivers, and run `bioopt gate edge-suite DIR OUTPUTS --case NAME` against the candidate's measured outputs. See `references/edge-suite.md` for the candidate file layouts.
