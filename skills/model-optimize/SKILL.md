---
name: model-optimize
description: Train, select and evaluate supervised deep learning models on grouped biological measurements. Use for leakage-aware splits, PyTorch MLP architecture and learning-rate searches, prediction quality gates, inference batching or BF16 measurements, and one final held-out evaluation.
---

# Model Optimize

Use `bioopt model` from the installed package or run `scripts/model_opt.py` relative to this loaded skill. The splitter uses the Python standard library. Tensor comparisons use NumPy. The built-in training, benchmark and deployment commands use PyTorch and NumPy. See `references/studies.md` for the study specification, artifact format and commands.

1. Identify the prediction target, biological unit and the grouping that prevents leakage. Keep replicates from each subject together. For genomic intervals or sequence-derived measurements, use preassigned chromosome or family/cluster IDs appropriate to the study.
2. Use `split` to freeze train, validation and test membership. Choose the objective, seeds, candidate architectures and inference contract before searching. Exact predictions are the default. For a metric contract, freeze the AUROC and calibration tolerances for binary outputs, or Pearson and native-unit RMSE tolerances for regression. Use the predeclared simple baseline margin when performance against a train-only mean and linear predictor matters.
3. Use `search` to fit preprocessing on training data, compare seeded fits on validation data and select a measured inference profile. Inspect per-seed scores, rejected profiles, median and P95 times and the saved checkpoint. For an existing model, export sample-keyed predictions and use `compare` from its frozen driver.
4. Use `predict` for development or new samples. Once the checkpoint and inference settings are fixed, use `finalize` to evaluate on the sealed groups. Report the independent group count, scoring unit, metric, gate outcome and uncertainty alongside runtime. A repeated finalization reads the stored result.

For matched-control expression changes, use `bioopt model response` with a prespecified responsive gene panel and independently held-out conditions. The study guide describes the required archives and absolute thresholds.

Use `task: perturbation` for matched-control response studies. Predeclare the condition, control columns and responsive gene panel. Require delta Pearson, delta Spearman, RMSE and direction agreement per condition throughout validation, inference selection and sealed testing. See [studies.md](references/studies.md).
