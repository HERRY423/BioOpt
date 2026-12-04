"""CPU training and measured inference for tabular PyTorch MLPs."""

import math
import os
import random
import time

import numpy as np
import torch
from torch import nn

from .metrics import UndefinedScore, gate, quality, validate_drop


def positive(value, name):
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def options(obj, allowed, name):
    if not isinstance(obj, dict) or set(obj) - set(allowed):
        raise ValueError(f"invalid {name} fields, expected a subset of {sorted(allowed)}")


def sequence(obj, name):
    if not isinstance(obj, list) or not obj:
        raise ValueError(f"{name} must be a nonempty list")
    return obj


def settings(spec, manifest):
    options(spec, ("task", "features", "target", "unit", "seeds", "epochs", "patience", "threads",
                   "candidates", "inference", "bootstrap_repeats"), "study")
    if spec.get("task") not in ("binary", "regression"):
        raise ValueError("task must be binary or regression")
    features = sequence(spec.get("features"), "features")
    target = spec.get("target")
    identifiers = {manifest["id"], manifest["group"]}
    if (not isinstance(target, str) or not target or target in identifiers
            or not all(isinstance(f, str) and f for f in features) or len(set(features)) != len(features)
            or set(features).intersection(identifiers | {target})):
        raise ValueError("declare distinct feature names, separate from the target, sample ID and group")
    if spec.setdefault("unit", "sample") not in ("sample", "group"):
        raise ValueError("unit must be sample or group")
    seeds = sequence(spec.setdefault("seeds", [11, 23, 37]), "seeds")
    if any(type(s) is not int or not 0 <= s < 2**32 for s in seeds) or len(set(seeds)) != len(seeds):
        raise ValueError("seeds must be distinct 32-bit unsigned integers")
    for name, default in (("epochs", 25), ("patience", 5), ("threads", 1)):
        positive(spec.setdefault(name, default), name)
    repeats = spec.setdefault("bootstrap_repeats", 0)
    if type(repeats) is not int or repeats < 0:
        raise ValueError("bootstrap_repeats must be a nonnegative integer")
    names = set()
    for c in sequence(spec.get("candidates"), "candidates"):
        options(c, ("name", "hidden", "lr", "batch_size"), "candidate")
        name = c.get("name")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("candidate names must be unique nonempty strings")
        names.add(name)
        for width in sequence(c.get("hidden"), "hidden"):
            positive(width, "hidden width")
        lr = c.setdefault("lr", 0.001)
        if type(lr) not in (int, float) or not math.isfinite(lr) or lr <= 0:
            raise ValueError("lr must be finite and positive")
        positive(c.setdefault("batch_size", 64), "training batch_size")
    bench = spec.setdefault("inference", {})
    options(bench, ("batch_sizes", "precisions", "device", "warmup", "repeats", "max_drop"), "inference")
    for batch in sequence(bench.setdefault("batch_sizes", [64]), "inference batch_sizes"):
        positive(batch, "inference batch size")
    for precision in sequence(bench.setdefault("precisions", ["fp32"]), "precisions"):
        if precision not in ("fp32", "bf16"):
            raise ValueError("inference precision must be fp32 or bf16")
    if bench.setdefault("device", "cpu") not in ("cpu", "cuda"):
        raise ValueError("inference device must be cpu or cuda")
    for name, default in (("warmup", 2), ("repeats", 7)):
        positive(bench.setdefault(name, default), name)
    metric = "auroc" if spec["task"] == "binary" else "pearson"
    if "max_drop" in bench:
        validate_drop(metric, bench["max_drop"])
    return metric


def configure(spec):
    device = spec["inference"]["device"]
    if device == "cuda":
        os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
        if not torch.cuda.is_available():
            raise ValueError("CUDA inference requested but CUDA is unavailable")
    torch.set_num_threads(spec["threads"])
    torch.use_deterministic_algorithms(True)
    if device == "cuda":
        torch.backends.cudnn.benchmark = False
    return torch.device(device)


def features(rows, columns):
    missing = {"", "NA", "NaN", "."}
    values = np.asarray([[np.nan if row[col] in missing else float(row[col]) for col in columns]
                         for row in rows], dtype=np.float64)
    if np.isinf(values).any():
        raise ValueError("infinite feature value")
    return values


def preprocessing(x, columns):
    empty = np.isnan(x).all(axis=0)
    if empty.any():
        raise ValueError(f"entirely missing training features: {np.asarray(columns)[empty].tolist()}")
    median = np.nanmedian(x, axis=0)
    filled = np.where(np.isnan(x), median, x)
    constant = (filled == filled[0]).all(axis=0)
    mean = np.where(constant, filled[0], filled.mean(axis=0))
    scale = filled.std(axis=0)
    scale = np.where(constant | (scale == 0), 1.0, scale)
    if not all(np.isfinite(stat).all() for stat in (median, mean, scale)):
        raise ValueError("nonfinite training preprocessing statistics")
    return {"median": median, "mean": mean, "scale": scale}


def transform(x, stats):
    filled = np.where(np.isnan(x), stats["median"], x)
    result = ((filled - stats["mean"]) / stats["scale"]).astype(np.float32)
    if not np.isfinite(result).all():
        raise ValueError("nonfinite standardized features")
    return torch.from_numpy(result)


def labels(rows, spec):
    y = np.array([float(row[spec["target"]]) for row in rows], dtype=np.float64)
    if not np.isfinite(y).all() or not np.isfinite(y.astype(np.float32)).all():
        raise ValueError("targets must be finite and representable in training precision")
    if spec["task"] == "binary" and not np.isin(y, (0, 1)).all():
        raise ValueError("binary targets must be numeric 0/1")
    return y


def build(width, hidden):
    modules = []
    for next_width in hidden:
        modules.extend([nn.Linear(width, next_width), nn.ReLU()])
        width = next_width
    return nn.Sequential(*modules, nn.Linear(width, 1)).float()


@torch.inference_mode()
def forward(model, x, batch, precision):
    with torch.autocast(device_type=x.device.type, dtype=torch.bfloat16, enabled=precision == "bf16"):
        output = torch.cat([model(block).reshape(-1) for block in x.split(batch)])
    if precision == "bf16" and output.dtype != torch.bfloat16:
        raise ValueError("the backend did not produce the requested BF16 output")
    return output.float()


def predict(model, x, policy):
    return forward(model, x, policy["batch_size"], policy["precision"]).cpu().numpy()


def fit(candidate, seed, spec, metric, train_x, train_y, val_x, val_y, groups):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    model = build(train_x.shape[1], candidate["hidden"])
    optimizer = torch.optim.Adam(model.parameters(), lr=candidate["lr"])
    loss_fn = nn.BCEWithLogitsLoss() if spec["task"] == "binary" else nn.MSELoss()
    best_score, best_epoch, weights = None, 0, None
    history = []
    for epoch in range(1, spec["epochs"] + 1):
        model.train()
        for idx in torch.randperm(len(train_x)).split(candidate["batch_size"]):
            optimizer.zero_grad(set_to_none=True)
            loss = loss_fn(model(train_x[idx]).reshape(-1), train_y[idx])
            if not torch.isfinite(loss):
                return {"seed": seed, "best_epoch": 0, "validation_score": None, "history": history,
                        "reason": f"nonfinite training loss at epoch {epoch}"}, None
            loss.backward()
            optimizer.step()
        model.eval()
        output = forward(model, val_x, spec["inference"]["batch_sizes"][0], "fp32").numpy()
        if not np.isfinite(output).all():
            return {"seed": seed, "best_epoch": 0, "validation_score": None, "history": history,
                    "reason": f"nonfinite validation predictions at epoch {epoch}"}, None
        try:
            score = quality(metric, val_y, output, groups)[0]
        except UndefinedScore:
            score = None
        history.append(score)
        if score is not None and (best_score is None or score > best_score):
            best_score, best_epoch = score, epoch
            if seed == spec["seeds"][0]:
                weights = {k: v.detach().numpy().copy() for k, v in model.state_dict().items()}
        if epoch - best_epoch >= spec["patience"]:
            break
    return {"seed": seed, "best_epoch": best_epoch, "validation_score": best_score, "history": history}, weights


def policies(config):
    return [{"batch_size": batch, "precision": precision}
            for batch in dict.fromkeys(config["batch_sizes"])
            for precision in dict.fromkeys(["fp32", *config["precisions"]])]


def prediction_gate(ref, actual, y, groups, metric, config):
    if "max_drop" in config:
        return gate(ref, actual, metric, config["max_drop"], y, groups)
    return gate(ref, actual)


def benchmark(model, x, y, groups, metric, config):
    candidates = policies(config)
    reference = predict(model, x, candidates[0])
    profiles, runnable = [], []
    for policy in candidates:
        profile = {**policy, "times_ms": []}
        profiles.append(profile)
        try:
            if policy["precision"] == "bf16" and x.is_cuda and not torch.cuda.is_bf16_supported():
                raise ValueError("this CUDA device does not support BF16")
            output = predict(model, x, policy)
            profile["gate"] = prediction_gate(reference, output, y, groups, metric, config)
            for _ in range(config["warmup"]):
                forward(model, x, policy["batch_size"], policy["precision"])
        except (ValueError, RuntimeError) as exc:
            if policy == candidates[0]:
                raise
            profile["gate"] = {"passed": False, "reason": str(exc)}
            continue
        runnable.append(profile)
    if not profiles[0]["gate"]["passed"]:
        raise ValueError("the FP32 reference failed its repeated validation check")

    # Rotate order between repetitions. Time a whole resident validation fold
    # including its tail batch, with device completion at both boundaries.
    for repeat in range(config["repeats"]):
        offset = repeat % len(runnable)
        for profile in runnable[offset:] + runnable[:offset]:
            if x.is_cuda:
                torch.cuda.synchronize(x.device)
            start = time.perf_counter_ns()
            forward(model, x, profile["batch_size"], profile["precision"])
            if x.is_cuda:
                torch.cuda.synchronize(x.device)
            profile["times_ms"].append((time.perf_counter_ns() - start) / 1e6)
    for p in runnable:
        p["median_ms"] = float(np.median(p["times_ms"]))
        p["p95_ms"] = float(np.percentile(p["times_ms"], 95))
        p["samples_per_second"] = 1000 * len(x) / p["median_ms"]
    winner = min((p for p in profiles if p["gate"]["passed"]), key=lambda p: p["median_ms"])
    selected = {k: winner[k] for k in ("batch_size", "precision")}
    return profiles, selected, reference
