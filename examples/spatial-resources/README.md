# 空间算法校验与内存优化

在已激活的 Python 3.11+ 环境里，从仓库根目录运行以下示例。聚类、空间图与存储比较使用 CPU。

```console
python -m pip install . numpy scipy scikit-learn pyarrow psutil anndata
python examples/spatial-resources/run.py --out ../spatial-demo
```

第一条实验使用确定性生成的 1,048,576 条测量、1,024 个空间点和八个辅助通道。基线读入整张 Parquet 表。候选只读取参与计算的两列，每次处理 8192 行，逐点累加。相同的聚类代码使用每个点的坐标与聚合信号运行 seeded K-means。可用 `--rows` 改变测量数，最少 1024。

每个候选先在八个固定种子上与参考比较。配置要求 ARI、NMI、8 近邻保真度、空间边界 F1 和排名前 10% 的热点位置重叠度的联合单侧下界均为 1，全局和逐点局部 Moran’s I 绝对差上界均为 0。通过后运行器以进程树峰值 RSS 为主目标，观察耗时和物理读写字节。搜索使用三个性能种子，最终确认另取六个互异种子，每个种子轮流以 A0 或 A1 先运行。独立目录中的图、配置、种子预测与 Parquet 输入全部写入冻结清单。

Linux 上可再次运行同一负载，请求内核在每次计时前回收输入文件的页缓存，以测量物理读取量。

```console
python examples/spatial-resources/run.py --out ../spatial-disk-demo --evict-input
```

以下是 Linux CPU 上同一负载的实测中位数。新确认运行中，六个独立种子均降低峰值 RSS，双侧精确符号检验 p = 0.03125。读取量和耗时为同批次的观测指标。

| 输入文件缓存条件 | 配对设计 | 峰值 RSS（A0 → A1） | 物理读取（A0 → A1） | 耗时（A0 → A1） |
| --- | --- | --- | --- | --- |
| 每轮请求回收 | 六个独立确认种子 | 328.99 → 203.73 MiB | 40.95 → 0.89 MiB | 3.032 → 2.976 s |
| 已缓存，历史运行 | 三个搜索种子各重复两次 | 345.37 → 219.58 MiB | 0 → 0 MiB | 1.882 → 1.817 s |
| 每轮请求回收，历史运行 | 三个搜索种子各重复两次 | 343.54 → 217.90 MiB | 40.95 → 0.89 MiB | 2.231 → 1.849 s |

历史运行合并同种子重复后只有三个投票，全部同方向时双侧 p = 0.25。三个性能种子与正确性门禁的八个种子承担不同用途。

可在各输出目录的 `run/final/dashboard.html` 查看帕累托图，或在 `run/logs/A1/gate.stdout.log` 查看完整区间与逐种子得分。

## PBMC3k 实测

```console
bioopt fixture fetch pbmc3k-raw --dir ../inputs
python examples/spatial-resources/pbmc_check.py ../inputs/pbmc3k_raw.h5ad --out ../pbmc-gate
```

第二条实验先验证输入的 SHA-256，然后在真实 PBMC3k 的 2700 个细胞上做总量归一化、log1p 和预先固定的 512 个基因选择。参考走 CSR，候选走 CSC。两者分别用八个配对种子做八维随机截断 SVD 和六类 K-means。配置预设 ARI、NMI 下界 0.90，15 近邻保真度下界 0.85。实测三项在 95% 联合置信度下的下界均为 1。输出目录中的 `result.json` 包含所有种子、阈值和数据指纹。结果衡量两种存储表示下的重复性，生物学细胞类型注释可另用独立标签评价。[Scanpy PBMC3k](https://scanpy.readthedocs.io/en/stable/api/generated/scanpy.datasets.pbmc3k.html)

## 在两份人脑皮层切片上复核热点门禁

`hotspot_check.py` 使用 spatialLIBD 公开的 DLPFC Visium 测试子集。上游保留了两份样本各 24 个点位的原始测量和空间标注。脚本固定输入 SHA-256，在各切片的图像坐标上建立对称三近邻图，用每个点的实测 UMI 总数作为信号，沿用原有的 BayesSpace 分区。八个种子独立抽稀计数，用于检查同一张切片上的技术波动。读取这个 RDS 示例需要额外安装 `rdata==1.1.0`。[数据准备代码](https://github.com/LieberInstitute/spatialLIBD/blob/58d042f3bd6647cf85ff5a1244f9b9dda0814558/tests/testthat/fixtures/prepare-app-fixture.R)

```console
curl -fL https://raw.githubusercontent.com/LieberInstitute/spatialLIBD/58d042f3bd6647cf85ff5a1244f9b9dda0814558/tests/testthat/fixtures/app-spatialDLPFC.rds -o app-spatialDLPFC.rds
python examples/spatial-resources/hotspot_check.py app-spatialDLPFC.rds
```

仅调整行序时，两份切片的所有门禁均通过。把高信号与低信号反转，同时保持图、点位 ID 和分区，边界 F1 仍为 1，全局 Moran’s I 的误差上界小于 1.2 × 10⁻¹⁶，热点位置的 Jaccard 下界均降到 0。输出保留每份切片的独立结果。

在人类切片测试中，交换第 10 和第 75 百分位附近的两个实测点仍保留高值集合，局部 Moran 门禁应拒绝；整体翻转信号仍由热点门禁发现。回执同时给出每张切片的有效点数和局部邻接数。

运行 `python local_scale.py --sites 1000000 --anchors 4096` 可在百万点合成链上重放五个独立算法种子。脚本通过与命令行相同的比较器读取、校验和对齐两个输出目录，对最后一个种子还用链上的直接公式逐点核对。输出的耗时包含图和 NPZ 的验证及读取，不含生成输入或最后的独立公式核对。

## 已注释区域与批次整合

`python examples/spatial-resources/local_scale.py --sites 1000000 --anchors 4096 --rare-anchors 64` 在百万点稀疏链上把 64 个锚点分配给仅占 0.1% 的区域，同时用完整邻居的直接公式核对抽样结果。`bioopt prove stochastic` 另有两个独立环的反例。小环占 1,024 个点中的 8 个，转动其信号后全局 Moran 和热点集合保持；16 个全图均匀锚点漏过改动，相同预算按区分配后检出。

Harmony 的固定数据文件包含 2,370 个真实人类 Jurkat 和 293T 细胞、20 个公开主成分，以及纯样本和混合样本的来源注释。例程只把主成分与技术批次交给 Harmony，固定训练种子 23。四个有共同支持的「类型 × 批次」分别评估，k 为 20。安装 BioOpt 后可用以下命令重放。示例的 R 数据读取和 Harmony 拟合依赖只用于重放。

```console
python -m pip install "rdata==1.1.0" "harmonypy==0.0.10" scipy scikit-learn
python examples/spatial-resources/integration_check.py --cache fixtures --out integration-check
bioopt gate integration integration-check/reference.npz integration-check/uncorrected.npz --config integration-check/integration.json
```

`results.json` 记录等距变换加行重排、原始主成分、植入的批次分离和细胞身份置换四次比较。`provenance.json` 记录源文件指纹、拟合设置和依赖版本。参考嵌入由同一份队列拟合，本实验评估技术改动在这些细胞上的影响。[Harmony 数据来源](https://github.com/immunogenomics/harmony/blob/7e21bd6629b628099735395f57a47d11f873b2ee/R/data.R) · [门禁定义](../../skills/bio-gates/references/integration.md)

## 人胰腺稀有细胞群的跨研究复核

Baron 与 Muraro 两项人胰腺研究都含少量已注释的 ε 细胞。脚本分别读取锁定 SHA-256 的 Loom 计数矩阵，在每项研究内独立做一万计数归一化、log1p、前 512 个高方差基因筛选和 12 维 PCA。选基因与估计坐标时只用表达量。参考分群取公开细胞类型注释。实验包括保持分群的重编号与行重排、将 ε 并入 γ 群的已知错误，以及在同一坐标上直接运行的 12 类 K-means。

```console
python -m pip install ".[spatial,anndata]"
python examples/spatial-resources/pancreas_audit.py --cache fixtures --out pancreas-check
bioopt audit clusters pancreas-check/baron/reference.npz pancreas-check/baron/epsilon_merged.npz --config pancreas-check/baron/audit.json
```

| 研究 | ε 细胞 / 全部 | 合并后 ARI | 合并后 NMI | ε 群最佳 F1 | 加权平均 silhouette，合并前 → 后 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Baron | 18 / 8,569 | 0.999605 | 0.997941 | 0.124 | 0.223 → 0.252 |
| Muraro | 3 / 2,126 | 0.999616 | 0.998150 | 0.056 | 0.399 → 0.462 |

两次合并都满足本实验预设的全局 ARI/NMI 0.95 下限，ε 群都低于预设 F1 下限 0.80。等价重编号时两项一致性和 ε 群 F1 均为 1。独立拟合的 K-means 与公开注释的 ARI 分别为 0.570 和 0.602。轮廓系数按注释每类最多取 32 个锚点，稀有 ε 细胞全部参与，各锚点使用该研究的所有细胞计算距离。

每个导出文件只有一个批次值，缺少供体与条形码。脚本用冻结文件中的列号标识细胞，分别报告两个队列，并保留原始文件、坐标和分群指纹。跨供体通过率需另有供体信息的资料。完整逐类结果见各输出子目录的 `results.json`。[Baron 原文](https://doi.org/10.1016/j.cels.2016.08.011) · [Muraro 原文](https://doi.org/10.1016/j.cels.2016.09.002) · [固定导出](https://github.com/YosefLab/scVI-data/tree/9a647afc8893604fa11024ddcd5fc5bb22b8e50e) · [复核定义](../../skills/bio-gates/references/cluster-audit.md)
