"""Render the recorded model selection and sealed test result."""


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def number(value):
    return "—" if value is None else f"{value:.5g}"


def markdown(study, result, manifest):
    folds = manifest["folds"]
    selected, policy = study["selected"], study["policy"]
    lines = ["# 模型优化实验", "",
             f"模型为 {cell(selected['name'])}，训练种子 {selected['seed']}，采用第 {selected['epoch']} 轮权重。",
             f"训练、验证和测试分别含 {len(folds['train']['groups'])}、{len(folds['validation']['groups'])}、"
             f"{len(folds['test']['groups'])} 个独立分组。分组列为 {cell(manifest['group'])}。",
             "", "## 验证集模型选择", "",
             f"评价指标为 {study.get('selection_metric', study['metric']).upper()}，计分单位为 {study['spec']['unit']}。"
             "按各训练种子的验证分数中位数选择模型，同分时采用配置中排在前面的候选。",
             "", "| 候选 | 各训练种子的最佳验证分数 | 中位数 |", "| --- | --- | --- |"]
    for trial in study["trials"]:
        scores = ", ".join(f"{r['seed']} → {number(r['validation_score'])}" for r in trial["runs"])
        lines.append(f"| {cell(trial['candidate'])} | {scores} | {number(trial['median_validation'])} |")
    if "training_runtime" in study:
        lines.extend(["", f"训练设备为 {cell(study['training_runtime']['device'])}，"
                      f"交付种子的验证分数为 {number(selected['validation_score'])}。"])
    mode = study["spec"]["inference"].get("max_drop")
    rule = "逐位一致" if mode is None else f"{study['metric'].upper()} 允许下降 {mode}"
    lines.extend(["", "## 验证集推理测量", "",
                  f"门禁为{rule}。设备为 {study['runtime']['device']}，PyTorch {study['runtime']['torch']}。"
                  f"每个计时样本覆盖完整验证集。最终采用 {policy['precision']}，批大小 {policy['batch_size']}。",
                  "", "| 精度 | 批大小 | 门禁通过 | 中位数 ms | P95 ms | 样本/秒 |", "| --- | ---: | --- | ---: | ---: | ---: |"])
    for p in study["profiles"]:
        lines.append(f"| {p['precision']} | {p['batch_size']} | {'是' if p['gate']['passed'] else '否'} | "
                     f"{number(p.get('median_ms'))} | {number(p.get('p95_ms'))} | {number(p.get('samples_per_second'))} |")
    lines.extend(["", "## 独立测试", "", f"评估状态为 {result['status']}。"])
    if "score" in result:
        lines.append(f"{result['samples']} 条测量来自 {result['groups']} 个分组。"
                     f"{study['metric'].upper()} 为 {number(result['score'])}，FP32 参考分数为 {number(result['reference_score'])}。")
        if "positive_units" in result and not isinstance(result["positive_units"], list):
            lines.append(f"阳性计分单位 {result['positive_units']} 个，阴性计分单位 {result['negative_units']} 个。")
        ci = result.get("uncertainty")
        if ci and ci["interval"] is not None:
            lo, hi = ci["interval"]
            lines.append(f"按独立分组重采样的 95% 百分位区间为 [{number(lo)}, {number(hi)}]，"
                         f"{ci['requested']} 次重采样中有 {ci['defined']} 次指标有定义。")
    if result.get("outputs") and result.get("scores") is not None:
        lines.extend(["", "| 输出 | 参考分数 | 选中分数 | 分组重采样 95% 区间 |", "| --- | ---: | ---: | --- |"])
        for name, before, after in zip(result["outputs"], result["reference_scores"], result["scores"]):
            ci = result.get("uncertainty_by_output", {}).get(name, {}).get("interval")
            interval = f"[{number(ci[0])}, {number(ci[1])}]" if ci else "—"
            lines.append(f"| {cell(name)} | {number(before)} | {number(after)} | {interval} |")
    if result.get("gate", {}).get("quality_checks"):
        lines.append("")
    for name, scores in result.get("gate", {}).get("quality_checks", {}).items():
        lines.append(f"- {name}，参考 {scores['baseline']}，候选 {scores['candidate']}，"
                     f"允许退化 {scores['limit']}，判定为{'通过' if scores['passed'] else '未通过'}。")
    if "simple_baselines" in result:
        baseline = result["simple_baselines"]
        lines.append(f"独立测试 {baseline['metric']}，训练均值基线 {baseline['mean']}，"
                     f"线性基线 {baseline['linear']}，候选 {baseline['candidate']}。")
    if result["status"] != "pass":
        lines.append(cell(result.get("detail") or result.get("gate", {}).get("reason") or result.get("gate")))
    if result.get("response"):
        rows = result["response"]["selected"]["conditions"]
        lines += ["", "## 选中推理配置的匹配对照响应", "",
                  "| 条件 | 样本数 | Delta Pearson | Delta Spearman | Delta RMSE | 方向一致率 | 判定 |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | --- |"]
        for name, row in rows.items():
            lines.append(f"| {cell(name)} | {row['samples']} | {number(row['delta_pearson'])} | "
                         f"{number(row['delta_spearman'])} | {number(row['delta_rmse'])} | "
                         f"{number(row['direction_agreement'])} | {'通过' if row['passed'] else '未通过'} |")
        for name, row in rows.items():
            if "donor_gate" in row:
                d = row["donor_gate"]
                lines.append(f"- {cell(name)} 有 {d['passing']}/{d['count']} 位供体通过，"
                             f"预设最低通过率为 {d['min_passing_fraction']:.1%}。")
                if "lower_bound" in d:
                    lines.append(f"  同时置信水平 {d['confidence']:.1%}，独立供体通过概率下界为 {d['lower_bound']:.3f}。")
            for kind, evidence in row.get("baseline_comparisons", {}).items():
                lines.append(f"- {cell(name)} 相对 {kind} 简单基线的 Delta Pearson 增益为 {number(evidence['gain'])}。")
    lines.extend(["", f"划分时输入表的 SHA-256 为 `{manifest['source_sha256']}`。",
                  f"权重 SHA-256 为 `{study['weights_sha256']}`。",
                  "", "[训练与计时记录](study.json) · [最终评估回执](final.json) · [冻结权重和预处理参数](weights.npz)", ""])
    return "\n".join(lines)
