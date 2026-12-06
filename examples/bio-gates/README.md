# Lossless serialization of an expression table

The baseline writes a tab-separated table with quotes around every field. The objective is output bytes. The table gate checks gene identifiers, group labels, log2 fold changes and adjusted p-values. A separate final gate uses different genes and includes a high-precision decimal.

From this checkout, install the package in a Python 3.9+ environment with `python -m pip install .`. Materialize the two bundled fixtures into a new spec directory outside the checkout. Copy the example's `config.json` and `driver.py` into that directory. The following commands use a sibling directory named `bio-spec`.

```console
bioopt fixture fetch de-search --dir ../bio-spec
bioopt fixture fetch de-holdout --dir ../bio-spec
python -c "import shutil; shutil.copy('examples/bio-gates/config.json', '../bio-spec'); shutil.copy('examples/bio-gates/driver.py', '../bio-spec')"
bioopt prove table
python skills/auto-optimize/scripts/autoopt.py --run ../bio-run init --file examples/bio-gates/table_writer.py --config ../bio-spec/config.json
python skills/auto-optimize/scripts/autoopt.py --run ../bio-run baseline
python skills/auto-optimize/scripts/autoopt.py --run ../bio-run start --idea "Quote only fields that require escaping"
```

In `../bio-run/A1/table_writer.py`, replace `csv.QUOTE_ALL` with `csv.QUOTE_MINIMAL`. Commit the change inside that worktree using your configured Git identity, then score and finish from the checkout.

```console
git -C ../bio-run/A1 add table_writer.py
git -C ../bio-run/A1 commit -m "Use minimal TSV quoting"
python skills/auto-optimize/scripts/autoopt.py --run ../bio-run score
python skills/auto-optimize/scripts/autoopt.py --run ../bio-run finish
```

Inspect `logs/heldout/winner/gate.stdout.log` for the held-out row count and `final/final-report.md` for both sets of paired measurements. Dropping a gene fails the gate before the runner scores its smaller file.

To check a second schema with measured frequencies for four population groups, run `bioopt fixture edge-suite --dir SPEC/edge` before initialization. Add `edge` to `files` and add the following top-level config field. The frozen driver runs the current worktree's writer into a fresh directory and compares the resulting file at final confirmation.

```json
{"heldout_checks":{"population":["{python}","{spec}/driver.py","population","{spec}/edge"]}}
```

A writer that keeps expression values intact and swaps AFR and EUR population identifiers will fail this case even if its output is smaller. [Edge suite](../../skills/bio-gates/references/edge-suite.md)
