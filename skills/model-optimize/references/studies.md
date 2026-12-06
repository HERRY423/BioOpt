# 深度学习模型实验

从源码运行 `python -m pip install .` 可获得 `bioopt model` 命令。通过客户端安装技能时可以直接运行 `python "<技能目录>/scripts/model_opt.py" --help`。在同一解释器运行 `python -m pip install ".[model]"` 可安装 NumPy 和 PyTorch。CPU 可完成全流程，CUDA 训练和推理需要相应的 PyTorch 构建与设备。[PyTorch 安装选择器](https://pytorch.org/get-started/locally/)

## 按生物学分组划分

```console
bioopt model split samples.tsv --id sample --group donor --stratify label --block-by family_cluster --seed 17 --out split
bioopt model split intervals.csv --id interval --group chromosome --validation-group chr8 --test-group chr9 --test-group chr10 --out chromosome-split
```

输入为带表头的 UTF-8 CSV 或 TSV，每行一个样本，ID 唯一。可以按供体、动物、染色体，或已有的蛋白家族及相似度簇分组。默认按种子与组名称的哈希排序，验证集和测试集各取约 20% 的组，其余用于训练。指定具体留出组时应同时指定验证组和测试组。组的归属与输入行序无关。训练、验证和测试的行数取决于各组大小。`--stratify label` 尽量平衡样本数和类别数，并检查每折均覆盖各类。每类至少要出现在三个可独立划分的组中，遇到无法满足的约束会报告错误。

输出目录含三个 TSV 和 `split.json`。该清单记录源数据哈希、每折样本 ID、组归属、行数和文件 SHA-256。划分阶段会读取全表。训练阶段仅打开训练与验证 TSV，测试集的行值和标签仅由最终评估读取。对可能跨供体重复的家族或序列簇，可重复指定 `--block-by`。供体与这些列中共享的标识按传递关系联成整体，清单记录每折的簇值。外部工具负责生成簇标识，阈值和来源应随输入冻结。

## 训练、选择与推理

```console
bioopt model search --split split --config study.json --out run
bioopt model predict new-samples.tsv --study run --out predictions.npz
bioopt model finalize --study run
```

内置训练器接受数值特征，支持单输出以及同一任务类型的多输出二分类或回归。单输出的 `target` 用列名，多输出用含至少两个唯一列名的数组。配置例子如下。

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
  "training_device": "cpu",
  "bootstrap_repeats": 1000,
  "candidates": [
    {"name": "small", "hidden": [16], "lr": 0.003, "batch_size": 32},
    {"name": "deep", "hidden": [32, 8], "lr": 0.001, "batch_size": 64, "dropout": 0.1, "layer_norm": true, "weight_decay": 0.001}
  ],
  "inference": {"device": "cpu", "batch_sizes": [32, 128], "precisions": ["fp32", "bf16"], "warmup": 2, "repeats": 7}
}
```

- **训练数据。** ID、组和目标列均排除在特征外。缺失特征用训练集列中位数填充，再按训练集均值和标准差缩放。常数列的缩放因子为 1。预处理参数与权重一起冻结。表格和张量在内存中处理。
- **模型选择。** `training_device` 默认为 `inference.device`，取值为 `cpu` 或 `cuda`。`threads` 控制 CPU 线程。每个种子使用验证分数早停，保留最佳轮次的权重。二分类按 AUROC，回归按 Pearson，多输出按各输出指标的算术平均选优。候选按各个种子得分的中位数排名，最终交付排序中居中的实际检查点。偶数个种子有两个中间值，按配置中的种子顺序打破平局。候选之间同分也使用配置顺序。
- **计分单位。** `sample` 对每行计分。`group` 要求同组每个输出的真实标签一致，每个独立组贡献一次。二分类先将每个重复测量的 logit 变为概率，再在组内平均。AUROC 要求两类均存在，Pearson 要求两个向量都有变异。
- **简单基线。** 如需检验模型是否优于简单预测器，在顶层显式设定 `baseline_min_gain`。训练折拟合常数均值和带截距的最小二乘模型，分组计分时每组等权。备选权重和推理档位须在验证集逐输出优于两条基线，最终测试再使用冻结的系数和相同门槛。二分类比较 Brier，回归比较原始单位的 RMSE。`0` 要求严格改善，正值是最小绝对改善量。
- **推理测量。** 参考为指定设备上第一个批大小的 FP32 预测。使用 `eval()` 与 `inference_mode()`，逐档预热并轮换计时顺序。每次计时覆盖整个已驻留设备的验证集，包括末尾短批次。读盘、模型加载、预处理及设备传输在计时外。CUDA 在计时边界同步。每档保留原始耗时、中位数、P95 和样本/秒。BF16 使用 autocast，导出的预测值为 FP32。选择通过门禁的档位中实测中位数最小者。
- **精度契约。** 默认比较按 ID 对齐的预测位模式。若在 `inference` 中预设 `max_drop`，二分类同时检查 AUROC、average precision、Brier 和 10 箱 ECE。回归同时检查 Pearson 及原始单位的 RMSE，默认允许的 RMSE 增量为零。`inference.quality_limits` 可分别设置 `average_precision`、`brier`、`ece` 或 `rmse` 的绝对容差。每个输出在验证和测试都必须满足所有适用阈值。

`study.json` 保存完整配置、种子、每轮分数、候选排名依据、计时、设备与软件版本。`weights.npz` 保存选中权重和预处理参数。验证集参考预测、选中档位预测和真实目标分别写入 `validation-reference.npz`、`validation-selected.npz` 和 `validation-targets.npz`。

## 独立测试

`finalize` 先验证划分与权重指纹、测试特征、目标和计分单位能否评估，然后把测试折绑定到冻结实验的 SHA-256，再计算预测。SQLite 保存唯一回执，操作系统锁防止两个进程同时评估。相同实验可以重导出最终结果。进程被终止或设备发生临时错误后，原实验可以重试，其他实验会被拒绝。已计算但指标无定义的预测产生终局回执。移动划分时应复制整个目录和回执，并可通过 `--split` 指定其位置。

最终得分使用冻结的计分单位和推理策略。可选的 `bootstrap_repeats` 用第一个训练种子、按独立组有放回重采样，对固定模型预测给出 95% 百分位区间。报告列出请求次数与指标有定义的次数。区间反映这批留出组上的抽样不确定性。直接调用 `predict` 需要输入 ID、分组和所用特征，可用于验证集或新样本。保留的测试 ID 和组由 `finalize` 处理。

## 为其他模型接入张量门禁

```console
bioopt model compare baseline.npz candidate.npz
bioopt model compare baseline.npz candidate.npz --targets labels.npz --metric auroc --max-drop 0.005 --unit group --prediction-space logits --max-brier-increase 0.002
bioopt model compare baseline.npz candidate.npz --targets labels.npz --metric pearson --max-drop 0.01 --max-rmse-increase 0.001
```

用 `numpy.savez` 写入一维字符串数组 `ids` 和以样本为首轴的有限数值张量 `values`。命名的末轴可附 `outputs`。独立标签文件使用相同约定，按组计分时再提供每行的 `groups`。读取时禁用 pickle。比较器按 ID 对齐，重复 ID、缺失样本、输出名和顺序变化均会阻止通过。严格门禁检查任意阶张量的形状、dtype 和数值位模式。统计门禁支持形状 `(N,)` 和 `(N,K)`，每个输出都必须满足允许下降值。AUROC 对同分预测取平均秩，average precision 按相同分数的整组阈值计算。外部二分类模型如已导出概率，应传 `--prediction-space probability`。Brier 和 ECE 描述整体概率误差与校准，特定生物亚群的质量需要该亚群自己的验证数据。

自有 PyTorch、JAX 或其他模型可以在冻结驱动中导出这些数组，并把 `compare` 的退出码传给便携运行器的 `gate` 或 Linux 运行器的 `checks.compare`。退出码 0 为通过，1 为输出差异，2 为数据、依赖或执行错误。耗时测量和训练调参使用开发划分，同一个实验的封存测试留到最终确认。


## Matched-control expression changes

Use independently observed targets and matched controls in the same expression units as both predictions. Each NPZ holds a sample-by-gene `values` matrix and unique string `ids` and `outputs` naming both axes. The target NPZ additionally holds `groups` naming each sample's condition. A control row is the matched control for that target sample ID. The comparator aligns both axes by name.

```console
bioopt model response original.npz candidate.npz --targets observations.npz --controls matched.npz --panel panel.json
```

Freeze the responsive genes and the three thresholds using independent evidence before evaluating candidates. An example panel is `{"genes":["g1","g2","g3"],"min_delta_pearson":0.9,"max_delta_rmse":0.25,"min_direction_agreement":0.9}`. Each condition contributes its own mean expression change from matched controls. Both predictions must meet every threshold in every condition. The direction score covers genes with a nonzero observed change. A flat prediction fails correlation, and a flat observed panel makes the requested statistic undefined. The receipt includes both predictions' scores, sample counts and the digests of the targets, controls and panel. This check measures panel-level mean responses within the supplied conditions.

### 扰动响应研究

对有匹配对照的表达预测，在研究配置中声明 `"task": "perturbation"`。观测列、对照列和条件列随样本进入同一分组切分，验证和封存测试分别使用本折的对照。下面是并入常规模型配置的字段。

```json
{
  "task": "perturbation",
  "target": ["g1", "g2", "g3", "background"],
  "response": {
    "condition": "arm",
    "controls": {"g1": "ctrl_g1", "g2": "ctrl_g2", "g3": "ctrl_g3"},
    "panel": {
      "genes": ["g1", "g2", "g3"],
      "min_delta_pearson": 0.9,
      "min_delta_spearman": 0.9,
      "max_delta_rmse": 0.25,
      "min_direction_agreement": 0.9
    }
  }
}
```

每个条件单独扣除匹配对照，在预注册基因上检验变化的相关、秩相关、原始单位误差及方向。相等值使用平均秩。按组计分时，在每个条件内先平均供体的重复观测，再给各供体相同权重。阈值适用于每个条件。选优用通过全部检查的各条件 delta Pearson 均值，同一候选跨训练种子再取中位数。FP32 参考、每个可交付推理档位和一次性测试都要过门禁。对观察值恒定的背景基因，逐基因 Pearson 在回执中记为 null，容差比较仍逐输出核对 RMSE。

启用 `baseline_min_gain` 时，还须预设 `response.min_delta_gain`。均值和线性预测器只用训练折拟合。模型须在各输出的全局 RMSE 和各条件的 delta Pearson 上都胜过这两条基线。零门槛也要求严格改善。常量预测导致某条基线的 delta Pearson 无定义时，增益无法证实。独立的 `bioopt model response` 命令也接受 `min_delta_spearman`。已有普通回归研究仍可用原有配置；仅有连续结局而没有匹配对照的资料无法识别扰动响应。

### 同一条件下的供体错配

在 `response.panel` 中可预设 `"required_conditions":["treated"]` 和 `"donor_gate":{"min_donors":3,"min_passing_fraction":1.0}`。独立命令在 `--targets` 的 NPZ 中读取对应各行的 `donors` 字符串向量，训练研究则读取划分清单的生物学分组列。每个条件先通过原有汇总门槛，再将同一供体的重复观测合为一条匹配对照响应，要求指定比例的供体通过同一组指标。有基线增益声明时，每位通过的供体也须胜过两条训练基线。观察响应或预测为常量的供体仍在分母内。缺少登记条件或供体支持不足时，返回无法评估。

`unit: sample` 保留按样本计算的总体分数。启用供体门禁且选择 `unit: group` 时，绝对表达比较和简单模型拟合先在每个「条件 × 供体」内平均，允许同一供体在不同条件有不同观察值。响应指标在每个条件内给各供体同权。绝对表达指标的重采样仍以整个供体为单位，一次取入该供体的全部条件。验证集推理档位和封存测试的 JSON 均保留逐供体结果。四供体公开数据的身份交换反例可独立重放。[气道表达示例](../../../examples/model-optimize/README.md)

### 独立供体通过率的置信下界

要让目标通过率同时约束抽样不确定性，可在面板中登记下列字段。训练选择、推理比较和封存测试均沿用这个设定。缺省 `confidence` 时以实测供体比例判定。

```json
{
  "required_conditions": ["dex"],
  "donor_gate": {"min_donors": 4, "min_passing_fraction": 0.8, "confidence": 0.95}
}
```

每个条件内，每位供体对一个预测器投一票，须通过面板的所有指标以及已登记的简单基线增益。对冻结的参考和候选分别计算单侧 Clopper–Pearson 下界。若有 C 个预登记条件，每个下界使用 α = (1 − confidence) / (2C)，由 Bonferroni 控制这两组预测在全部条件上的同时覆盖。两套预测可以来自相同供体，单个条件内的总体推断要求独立、可代表目标群体的供体。反复调参时验证折上的下界仅用于筛选，确认解释需要冻结模型和独立测试供体。

报告包含实测比例、置信下界、当前供体数即使全过能达到的最高下界，以及设计是否能支持门槛。一个条件、同时置信度 95% 时，4/4 的下界为 0.398，至少需要 17/17 才能支持 0.80。置信模式要求列全条件，目标比例严格小于 1。搜索会在训练前识别无法达到门槛的验证设计；独立比较和封存测试保留实测分数与未通过的回执。
