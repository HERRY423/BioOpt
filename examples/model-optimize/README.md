# 小鼠皮层蛋白表达的分组模型实验

公开的 UCI Mice Protein Expression 数据含 72 只小鼠，每只小鼠有 15 次测量，标签为对照或三体。本例从 77 种蛋白及修饰中预选 12 个数值特征，用 PyTorch MLP 做二分类。同一只小鼠的重复测量始终分在同一折，计分时每只小鼠权重相同。

在仓库根目录和已激活的虚拟环境中运行下列命令。已安装平台对应 PyTorch 时，第一行可直接使用 `python -m pip install . numpy`。

```console
python -m pip install . numpy torch
bioopt fixture fetch mice-cortex --dir ../cortex/input
python examples/model-optimize/prepare.py ../cortex/input/cortex.csv ../cortex/input/samples.tsv
bioopt model split ../cortex/input/samples.tsv --id sample --group mouse --seed 17 --out ../cortex/split
bioopt model search --config examples/model-optimize/study.json --split ../cortex/split --out ../cortex/run
bioopt model compare ../cortex/run/validation-reference.npz ../cortex/run/validation-selected.npz
bioopt model finalize --study ../cortex/run
```

训练、验证和测试分别为 44、14、14 只小鼠。配置比较三种网络和三个固定种子，并在验证集上对 FP32/BF16 与三个批大小计时。默认门禁要求输出逐位一致。最终查看 `../cortex/run/report.md`，其中包含验证结果、冻结策略、独立测试 AUROC 和按小鼠重采样的区间。原始权重在 `weights.npz`。运行新实验前可更换开发配置，保留原划分目录中的最终评估回执。

数据来自 Higuera、Gardiner 与 Cios 于 2015 年发布的 Mice Protein Expression，许可为 CC BY 4.0。清单锁定了教学镜像的具体版本和 CSV 哈希。准备脚本从测量编号还原小鼠 ID，转换二分类标签并提取预选列。[UCI 数据集](https://doi.org/10.24432/C50S3Z) · [固定的 CSV 镜像](https://github.com/marcel-goldschen-ohm/NEU-365P-385P-Spring-2024/blob/5f2685fd567c6c9df6140f4578b1ebd682d7fb92/assignments/Data_Cortex_Nuclear.csv)

## 历史封存测试与本次验证集复核

在 Linux x86-64、PyTorch 2.15.0+cpu、单线程条件下，`mlp-32-8` 和 `mlp-32-16` 的三种子验证 AUROC 中位数均为 0.9167。按配置顺序选中 `mlp-32-8`，冻结种子 11 的第 20 轮权重。将 FP32 推理批大小从 32 调至 128，完整验证集 210 条测量的中位推理耗时从 0.190 ms 降至 0.117 ms。两档输出逐位一致，各 BF16 档位在验证集都产生了数值差异。

一次性独立测试包含 6 只三体小鼠和 8 只对照小鼠。冻结模型的动物级 AUROC 为 0.9583，严格预测门禁通过。按动物重采样 1,000 次，95% 百分位区间为 0.8125 至 1.0000。这个区间反映了仅有 14 只独立测试动物带来的不确定性。

按当前的概率聚合与中位种子规则重新搜索相同开发划分后，选中 `mlp-32-8`，其三种子验证 AUROC 中位数为 0.9375，交付种子为 11。上文的 0.9583 属于先前已封存的测试回执，本次复核只使用训练与验证折。
