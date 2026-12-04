---
name: bio-gates
description: Compare computational biology outputs during optimization. Use for keyed expression tables, AnnData/h5ad or VCF equivalence, verifying pinned PBMC3k and table fixtures, and proving a correctness gate with planted faults.
---

# Bio Gates

For learned predictions, the companion `model-optimize` skill provides exact tensor checks and explicit AUROC or Pearson quality gates through `bioopt model compare`.

Run `scripts/bio_gate.py` relative to this loaded skill with Python 3.9+. A Python package install also exposes the same commands as `bioopt`. See `references/gates.md` for comparison rules, dependencies, fixture provenance and runner integration.

1. Select the format and identify precisely which outputs belong to the contract. Record the table key and numeric columns, or the VCF normalization reference and its checksum. Use independent expected outputs. Record explicit user agreement and thresholds in the run specification before introducing a statistical comparison.
2. Run `bioopt prove table`, `bioopt prove anndata` or `bioopt prove vcf` with the same interpreter and VCF mode as the benchmark. Prove the actual workload driver on a known-good output and a domain-relevant incorrect candidate too.
3. Select inputs with `bioopt fixture list`. Fetch into the frozen spec directory or verify a local copy. Reserve the held-out input for the final comparison. Freeze all driver, fixture and reference files used by the run.
4. Use the comparator exit status for the optimization gate. A malformed artifact or missing dependency invalidates the check. Consult `references/ideas.yaml` when the measured profile matches a listed bottleneck.
