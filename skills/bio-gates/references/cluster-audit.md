# 稀有细胞群的聚类复核

`bioopt audit clusters` 在同一组细胞上比较两份分群，量化两个分群有多接近、各自多大程度复现外部注释，以及指定细胞类型能否被某个簇单独找回。安装 `python -m pip install ".[spatial]"` 后运行以下命令。

```console
bioopt audit clusters reference.npz candidate.npz --config audit.json
```

两份 NPZ 均需唯一的字符串 `ids` 和一维整数或字符串 `labels`。独立的元数据 NPZ 提供相同的 `ids`、非空字符串生物学 `labels`，可提供字符串 `batches`。所有输入按 ID 对齐。以下配置为两个类型输出逐类结果，并在元数据的有限数值矩阵 `embedding` 上计算欧氏轮廓系数。省略 `silhouette` 可只使用注释和分群。

```json
{
  "metadata": "metadata.npz",
  "labels": ["epsilon", "gamma"],
  "silhouette": {"max_sites_per_label": 32, "seed": 73}
}
```

- `partition_agreement` 给出参考和候选之间的 ARI、NMI。`against_annotations` 分别把它们与生物学注释比较。簇编号可以任意重命名。
- 对每个登记类型，在当前分群的全部簇中取 F1 最高者。分子为两倍交集细胞数，分母为该类型与该簇各自的细胞数之和。回执给出最佳簇、TP、FP、FN、精确率和召回率。并列时取排序最前的簇。可选批次注释提供每类的实际支持数。
- 轮廓系数对每类抽取固定的锚点，同一批锚点用于两份分群。每个锚点到簇内其余细胞、各其他簇全部细胞的平均距离使用完整队列分块计算。各类型均值按原细胞数加权得到总体估计。锚点覆盖所有细胞时即为全量均值。单细胞簇取 0，全体仅一个簇或每个细胞自成一簇时报告未定义。

成功时返回状态 `evaluated`、四个输入指纹和实测值，退出码 0。输入、依赖或配置无效时退出码为 2。该命令用于描述冻结队列，生产流程的多种子判定和阈值见[随机算法门禁](stochastic.md)。

scIB 将一般分群一致性和稀有标签保留分别计分，其 isolated-label F1 会选择分辨率。本命令计算已给定分群对指定类型的最佳 F1，适合回答某次改动是否丢失了一个已知类型。两项独立人胰腺研究及可重放的合并反例见[实验与来源](../../../examples/spatial-resources/README.md)。[scIB 方法](https://doi.org/10.1038/s41592-021-01336-8) · [isolated-label 指标定义](https://scib.readthedocs.io/en/latest/api/scib.metrics.isolated_labels_f1.html)

在后续的多样本整合研究中，作者同时使用了类型轮廓系数、孤立标签 F1、孤立标签轮廓系数、NMI 和 ARI。2026 年的半监督整合基准又对批次特异注释、边界混合标签和不同注释粒度等情形进行了检验。这些研究说明比较结果依赖注释与任务设定。两个人胰腺合并实验给出的数值来自本项目实际重放。[多样本整合研究](https://doi.org/10.1038/s41592-023-02035-2) · [2026 年半监督整合基准](https://pubmed.ncbi.nlm.nih.gov/41838767/)
