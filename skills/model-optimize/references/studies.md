# 深度学习模型实验

从源码运行 `python -m pip install .` 可获得 `bioopt model` 命令。通过客户端安装技能时可以直接运行 `python "<技能目录>/scripts/model_opt.py" --help`。按需在同一解释器安装 NumPy 和 PyTorch，CPU 可完成全流程。CUDA 推理需要带 CUDA 支持的 PyTorch 和可用设备。[PyTorch 安装选择器](https://pytorch.org/get-started/locally/)

## 按生物学分组划分

```console
bioopt model split samples.tsv --id sample --group donor --seed 17 --out split
bioopt model split intervals.csv --id interval --group chromosome --validation-group chr8 --test-group chr9 --test-group chr10 --out chromosome-split
```

输入为带表头的 UTF-8 CSV 或 TSV，每行一个样本，ID 唯一。可以按供体、动物、染色体，或已有的蛋白家族及相似度簇分组。默认按种子与组名称的哈希排序，验证集和测试集各取约 20% 的组，其余用于训练。指定具体留出组时应同时指定验证组和测试组。组的归属与输入行序无关。训练、验证和测试的行数取决于各组大小。

输出目录含三个 TSV 和 `split.json`。该清单记录源数据哈希、每折样本 ID、组归属、行数和文件 SHA-256。划分阶段会读取全表。训练阶段仅打开训练与验证 TSV，测试集的行值和标签仅由最终评估读取。一个分组列应当覆盖实验中需绑定的重复测量，序列相似度簇由上游提供。

## 训练、选择与推理

```console
bioopt model search --split split --config study.json --out run
bioopt model predict new-samples.tsv --study run --out predictions.npz
bioopt model finalize --study run
```

内置训练器接受数值特征，支持二分类和连续值回归。配置例子如下。

```json
{
  "task": "binary",
  "target": "label",
  "features": ["measurement_a", "measurement_b"],
  "unit": "group",
  "seeds": [11, 23, 37],
  "epochs": 30,
  "patience": 5,
  "threads": 1,
  "bootstrap_repeats": 1000,
  "candidates": [
    {"name": "small", "hidden": [16], "lr": 0.003, "batch_size": 32},
    {"name": "deep", "hidden": [32, 8], "lr": 0.001, "batch_size": 64}
  ],
  "inference": {"device": "cpu", "batch_sizes": [32, 128], "precisions": ["fp32", "bf16"], "warmup": 2, "repeats": 7}
}
```

- **训练数据。** ID、组和目标列均排除在特征外。缺失特征用训练集列中位数填充，再按训练集均值和标准差缩放。常数列的缩放因子为 1。预处理参数与权重一起冻结。表格和张量在内存中处理。
- **模型选择。** CPU 上使用 Linear/ReLU 网络和 Adam。二分类学习原始 logits 并以 AUROC 选优，回归以均方误差训练并以 Pearson 选优。每个候选使用相同的种子列表，以验证指标早停。按各个种子最佳验证分数的中位数选结构，同分时按配置顺序选取。交付权重固定取列表中第一个种子的最佳轮次。
- **计分单位。** 默认 `sample` 对每条测量计分。`group` 要求同组真实标签一致，先取该组所有预测的均值，再让每个生物学个体贡献一个分数。AUROC 要求两类均存在，Pearson 要求两个向量都有变异。
- **推理测量。** 参考为指定设备上第一个批大小的 FP32 预测。使用 `eval()` 与 `inference_mode()`，逐档预热并轮换计时顺序。每次计时覆盖整个已驻留设备的验证集，包括末尾短批次。读盘、模型加载、预处理及设备传输在计时外。CUDA 在计时边界同步。每档保留原始耗时、中位数、P95 和样本/秒。BF16 使用 autocast，导出的预测值为 FP32。选择通过门禁的档位中实测中位数最小者。
- **精度契约。** 默认对齐的预测值逐位一致。若研究明确接受指标下降，可在 `inference` 中预先设置 `max_drop`。它表示同一组真实标签上、相对 FP32 参考允许的绝对指标下降，验证与测试使用同一阈值。分数相同仍可能有不同的预测值。

`study.json` 保存完整配置、种子、每轮分数、候选排名依据、计时、设备与软件版本。`weights.npz` 保存选中权重和预处理参数。验证集参考预测、选中档位预测和真实目标分别写入 `validation-reference.npz`、`validation-selected.npz` 和 `validation-targets.npz`。

## 独立测试

`finalize` 验证划分和模型指纹，在解码测试标签之前将该测试折绑定到已选模型与推理配置。每个划分目录由 SQLite 保存一次最终评估回执，多个使用同一划分的实验共享该回执。重复命令可以重新导出相同的 `final.json` 和 `report.md`。若进程在开始评估后被终止且尚未写出结果，回执保留已开始状态。移动划分时应保留整个目录和回执，可通过 `--split` 指定新位置。

最终得分使用冻结的计分单位和推理策略。可选的 `bootstrap_repeats` 用第一个训练种子、按独立组有放回重采样，对固定模型预测给出 95% 百分位区间。报告列出请求次数与指标有定义的次数。区间反映这批留出组上的抽样不确定性。直接调用 `predict` 需要输入 ID、分组和所用特征，可用于验证集或新样本。保留的测试 ID 和组由 `finalize` 处理。

## 为其他模型接入张量门禁

```console
bioopt model compare baseline.npz candidate.npz
bioopt model compare baseline.npz candidate.npz --targets labels.npz --metric auroc --max-drop 0.005 --unit group
bioopt model compare baseline.npz candidate.npz --targets labels.npz --metric pearson --max-drop 0.01
```

用 `numpy.savez` 写入一维字符串数组 `ids` 和以样本为首轴的有限数值张量 `values`。命名的末轴可附 `outputs`。独立标签文件使用相同约定，按组计分时再提供每行的 `groups`。读取时禁用 pickle。比较器按 ID 对齐，重复 ID、缺失样本、输出名和顺序变化均会阻止通过。严格门禁检查任意阶张量的形状、dtype 和数值位模式。统计门禁支持形状 `(N,)` 和 `(N,K)`，每个输出都必须满足允许下降值。AUROC 对同分预测取平均秩。

自有 PyTorch、JAX 或其他模型可以在冻结驱动中导出这些数组，并把 `compare` 的退出码传给便携运行器的 `gate` 或 Linux 运行器的 `checks.compare`。退出码 0 为通过，1 为输出差异，2 为数据、依赖或执行错误。耗时测量和训练调参使用开发划分，同一个实验的封存测试留到最终确认。
