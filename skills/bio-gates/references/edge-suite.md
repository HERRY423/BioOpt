# 分布边缘追踪集

`fixture edge-suite` 在新目录下生成小规模固定输入、参考输出和已知错误的候选。使用与实际搜索相同的解释器及 `auto-optimize[spatial]` 依赖。独立安装技能时，响应案例还需同级的 model-optimize 技能。运行命令可复核参考、反例和自行生成的结果。

```sh
bioopt fixture edge-suite --dir frozen/edge
bioopt prove edge-suite
bioopt gate edge-suite frozen/edge measured
bioopt gate edge-suite frozen/edge measured --case clustering
```

| 案例 | 候选目录中的输出 | 错误如何触发门禁 |
| --- | --- | --- |
| variants | calls.vcf | 同一规范化表示下保存单例插入、同聚物缺失和缺失基因型。漏掉一个等位基因或更改缺失调用会失败。小型人工序列在 inputs/reference.fa。 |
| population | chr22-population-frequencies.tsv | 核对染色体、位置、REF、ALT、人群和原始频率。交换频率标签会失败。 |
| clustering | clustering/seed-N.npz | 对 243 个细胞及预先登记的六个细胞分别运行相同的 ARI/NMI 门禁。六个细胞含三个稀有细胞和三个对照细胞，合并稀有簇可逃过全局阈值。 |
| spatial | spatial/seed-N.npz | 冻结 18 个点的稀疏邻接图，移动局部信号保留全局自相关和高值集合，局部 Moran 差值超限。 |
| response | predictions.npz | 两个条件有不同的样本数，较小条件仅一个样本。基因面板和匹配对照固定，将该条件预测退回对照水平会失败。 |

模型输出为按样本和基因命名的 NPZ。聚类输出包含 ids 与 labels，空间输出包含 ids 与 signal。八个预设种子和门槛见 inputs 下各 JSON。三个随机比较（全体聚类、少数分层、空间）各使用联合置信度 98.75%，分别在比较内按指标数校正。呈交真实候选时，将应用在固定输入上产生的输出写到独立目录。将生成这些输出并运行 `gate edge-suite --case …` 的驱动登记为 `heldout_checks`，在便携运行器的 `files` 中冻结驱动和整个追踪集。每个相关案例均可阻止交付。退出码 0 表示通过，1 表示结果有差异，2 表示数据缺失或配置无效。

人群表来自 Bioconductor VariantAnnotation 中公开的 1000 Genomes 染色体 22 VCF。保留原数据的 AFR、AMR、ASN、EUR 四个汇总标签。对每个唯一最高频组，按原顺序选取三个具备四组频率、最高与最低频率差至少 0.10 的双等位 SNP，共 12 个位点、48 个频率。只分发汇总值。上游压缩文件及投影表指纹随 `bioopt fixture list` 提供。其余案例为人工反例，人口标签、罕见性和每个条件仅一例的检查各自限定了可支持的结论。具体队列和变异检测的准确性仍需独立的样本、真值集与适用的高置信区间。[固定数据来源](https://github.com/Bioconductor/VariantAnnotation/blob/944776cce3bcc4323cfe51e0008e5fc1e32a7909/inst/extdata/chr22.vcf.gz)
