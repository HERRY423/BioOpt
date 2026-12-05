# 空间算法校验与内存优化

在已激活的 Python 3.11+ 环境里，从仓库根目录运行以下示例。聚类、空间图与存储比较使用 CPU。

```console
python -m pip install . numpy scipy scikit-learn pyarrow psutil anndata
python examples/spatial-resources/run.py --out ../spatial-demo
```

第一条实验使用确定性生成的 1,048,576 条测量、1,024 个空间点和八个辅助通道。基线读入整张 Parquet 表。候选只读取参与计算的两列，每次处理 8192 行，逐点累加。相同的聚类代码使用每个点的坐标与聚合信号运行 seeded K-means。可用 `--rows` 改变测量数，最少 1024。

每个候选先在八个固定种子上与参考比较。配置要求 ARI、NMI、8 近邻保真度和空间边界 F1 的联合单侧下界均为 1，Moran’s I 绝对差上界为 0。通过后运行器以进程树峰值 RSS 为主目标，观察耗时和物理读写字节。搜索使用三个性能种子，最终确认另取六个互异种子，每个种子轮流以 A0 或 A1 先运行。独立目录中的图、配置、种子预测与 Parquet 输入全部写入冻结清单。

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
