# BioOpt 技术审阅与验证记录

审阅基线为 `74ece6f`。原报告第 1.2 节实际列有四个 P0 和三个 P1。旧运行器允许配对多数票直接交付，旧模型门禁又用排序指标单独约束预测质量。两者都能让有缺陷的候选通过。第 1.3 节还混合了旧版本缺口和当前工作树已有的能力，例如 SpatialData 和多种子空间门禁。以下结论按实际代码路径、反例和可复现实验核对。[基线代码](https://github.com/HERRY423/BioOpt/tree/74ece6f)

## 七个问题的处理结果

| 原报告条目 | 改动与可验证结果 |
| --- | --- |
| P0　配对确认 | 搜索外预留互异种子，交替 A0 与候选的执行顺序。每个种子只投一票，平局从双侧精确符号检验剔除。默认要求 p ≤ 0.05、方向正确并满足最小收益。配置资源预算时，可另行证明候选显著恢复预算可行性。配置留出负载时，交付同时核对两份回执。 |
| P0　模型与权重选择 | 各种子保留最佳轮次的真实权重，候选按中位验证分数选取，并交付排序居中的实际种子。对分数 0.52、0.94、0.95 的植入用例，检查点内逐个张量与 0.94 的种子一致。 |
| P0　封存测试折 | 先验证指纹、特征和目标可评估性，再持久绑定，随后才计算预测。操作系统锁处理并发，SQLite 保留绑定和终局结果。中断或临时设备错误允许同一冻结实验恢复，另一实验继续被拒绝。已完成的结果可原样重导出。 |
| P0　尺度与校准 | 将完美回归预测变为 `1000 × 预测 + 500`，Pearson 仍为 1，新门禁会因 RMSE 超限拒绝。二分类同时检查 AUROC、average precision、Brier 和十箱 ECE，分组时先对单条 logit 做 sigmoid，再按生物学个体平均。所有输出逐项达标。 |
| P1　训练能力 | 可分别设置 CPU/CUDA 训练、推理设备及 CPU 线程。内置 MLP 支持 dropout、LayerNorm、权重衰减和具名多输出。分层可兼顾类别和组大小，并支持把供体与外部相似度簇的连通分量整体划分。可预设训练折均值和线性模型的最小改善门槛，验证与封存测试均执行。 |
| P1　运行可靠性 | 状态文件原子替换，Windows 暂时共享冲突有界重试。POSIX 管理进程组，Windows 在首线程恢复前将进程加入 Job Object。冻结文件按可靠的文件身份和变化时间缓存 SHA-256，最终确认从完整哈希开始。NVIDIA 监控支持带小数的数字与不可用读数。 |
| P1　安装与交付 | `doctor` 识别三种客户端的本地安装记录与插件目录，默认卸载只选运行器。基础运行器兼容 Python 3.9，可选依赖按用途安装。新增预览、摘要不符拒绝、局部补丁交付、留出失败拒绝及中英文报告的测试。 |

旧版的 CPU 训练路径确实没有把模型和训练张量放上 CUDA，但已有 `threads` 设置，单线程是默认值。旧的 `finalize` 会把普通未定义指标异常写成持久错误回执。会留下永久空回执的是进程在绑定后、写结果前中断。两条路径已分别测试。插件方面，Claude Code 的自定义技能路径会补充默认目录，Antigravity 也会发现常规目录。照抄 Codex 的路径列表无法据此排除经典技能。当前 Codex 明确列出三个跨平台技能，经典 Linux 工作流有独立的手动调用入口。安装器的文件发现和客户端会话启用状态分别由对应工具核实。[Claude 插件清单](https://code.claude.com/docs/en/plugins/manifest-reference) · [Claude 技能调用](https://code.claude.com/docs/en/skills) · [Antigravity 插件清单](https://antigravity.google/docs/build-plugins/)

### 如何解读旧的加速结论

六个独立配对赢四个，双侧 p = 0.6875，旧规则会放行。三个搜索种子各重复两次，即使六次全赢，按种子合并后也只有三票，p = 0.25。历史结果的原始测量仍可用于描述。新报告会重算配对证据。缺少独立确认记录时，需要重新做最终确认才能交付。换一批随机种子能检验同一冻结负载下的稳定性，推广到新患者、供体或硬件仍需要对应的留出数据。[运行器配置、确认与交付](../skills/auto-optimize/references/runner.md)

## 三类生物数据的比较契约

| 数据 | 可放行的等价变化 | 仍要检测的错误与代价 |
| --- | --- | --- |
| AnnData | 默认按逻辑块严格核对 H5AD 和 AnnData Zarr。可以逐字段授权浮点容差、CSR/CSC 转换、PCA 各分量整体变号、HVG Jaccard、聚类 ARI/NMI 或嵌入近邻保真度。 | 细胞及基因轴错位、可空值缺失位置变化和未声明字段差异仍会失败。PCA 单行变号会被检出。跨布局稀疏转换需要坐标索引临时磁盘，精确 kNN 需要在内存中构建嵌入索引。 |
| VCF | 使用相同参考规范化为 BGZF，以固定长度摘要和计数比较全记录。显式语义模式接受 QUAL 等值格式、FORMAT 与样本子字段同步换序、完全未定相的等位顺序、已知工具命令头。可选拆原子和 WSL 规范化。 | 样本、相位、PL/GQ 和字段丢失仍会失败。只有共同给定已索引参考才忽略头中的参考路径。单倍型和结构变异使用独立真值门禁，另需固定可信区域、比较引擎、版本与阈值。 |
| 表格 | CSV/TSV 可使用复合主键，以磁盘 SQLite 对齐。数值可预设绝对或相对容差，也可按列比较效应相关性和 FDR 显著集合的 Jaccard。可显式接受有符号 Inf 和不同大小写的 NaN。 | 重复或空主键不能唯一识别对象，输入检查会拒绝。非主键注释可以为空。相关性会忽略仿射尺度变化，需要保持效应量时应另做逐值检查。临时磁盘随总数据量增长。 |

实测 HTSlib 1.24 拆分一个多等位记录时，`GT:GQ:PL` 从 `1/2:37:60,50,40,30,0,20` 变成 `1/0:37:60,50,40` 和 `0/1:37:60,30,20`。PL 按等位选取，两个输出的 GQ 都是 37。报告把 GQ 重算概括为必然行为，和这个反例冲突。调整过滤与规范化顺序时，仍需使用实际字段和过滤条件做正、反对照。[bcftools norm](https://samtools.github.io/bcftools/bcftools.html#norm) · [门禁命令及冻结规则](../skills/bio-gates/references/gates.md)

## 真实数据和规模验证

| 工作负载 | 条件与结果 |
| --- | --- |
| 百万行空间聚合 | 1,048,576 条合成测量，1,024 个空间点。候选按列读取 Parquet，以 8,192 行为一批聚合。正确性使用八个种子核对五个指标。性能另用六个互异确认种子，均降低峰值 RSS，配对中位数从 328.99 降至 203.73 MiB，下降 38.1%，双侧 p = 0.03125。请求回收输入页缓存后，物理读取中位数从 40.95 降至 0.89 MiB，耗时中位数从 3.032 降至 2.976 秒。正式确认的主目标是 RSS。 |
| 单倍型和结构变异 | 2 kb 合成参考与可信区域，固定 hap.py 镜像内容摘要，调用真实 RTG vcfeval。同一个纯合双碱基替换写成一条 MNV 或两条 SNP，真值侧 1 TP、候选侧 2 TP，precision 和 recall 均为 1。删去一个 SNP 后门禁拒绝。真实 Truvari 5.3.0 对同一 60 bp 缺失通过，把基因型从 0/1 改成 1/1 后计为 1 FN 和 1 FP。这些正反对照验证评估器接线，覆盖人类基因组困难区域的性能仍需 GIAB 等独立真值。 |
| 十万行 AnnData | 两份 100,000 × 4,096 的 float32 HDF5 矩阵合计逻辑大小 3.05 GiB。严格比较相同输入用时 4.48 秒，进程峰值 RSS 182.59 MiB。改动最后一个元素后在末块被检出。该合成文件大量使用 HDF5 填充值，只有最后一个分块实际写入，因此耗时仅适用于本存储布局。 |
| 人类 PBMC3k | 固定哈希的旧版 H5AD，2,700 个细胞 × 32,738 个基因，通过 backed 兼容读取和严格比较。此项验证了真实文件兼容性。 |
| 小鼠蛋白表达 | 使用原固定分组重新训练，在验证集选择 `mlp-32-8`、种子 11、第 26 轮，三种子动物级验证 AUROC 中位数为 0.9375。旧模型已有测试回执，复核只使用训练与验证数据。 |

空间实验可运行 `python examples/spatial-resources/run.py --out ../spatial-review --evict-input`。该命令会产生独立目录，内含配置、原始种子、测量日志和 Dashboard。真实数据的获取、校验和分组方法随示例提供。[空间与 PBMC 实验](../examples/spatial-resources/README.md) · [小鼠示例](../examples/model-optimize/README.md) · [样本分组及封存测试](../skills/model-optimize/references/studies.md)

### 重现 AnnData 内存实验

在有 AnnData、h5py 和 psutil 的空目录中运行以下 Python 代码创建一对样本。HDF5 压缩块为 64 × 512，最后一项显式写入。

```python
from pathlib import Path
from shutil import copyfile

import anndata as ad
import h5py

reference = Path("reference.h5ad")
ad.AnnData(shape=(100_000, 4096)).write_h5ad(reference)
with h5py.File(reference, "r+") as h:
    if "X" in h:
        del h["X"]
    x = h.create_dataset("X", shape=(100_000, 4096), dtype="float32",
                         chunks=(64, 512), compression="gzip", fillvalue=0)
    x.attrs.update({"encoding-type": "array", "encoding-version": "0.2.0"})
    x[-1, -1] = 1
copyfile(reference, "candidate.h5ad")
```

```console
bioopt measure --collect wall_seconds peak_rss_bytes -- bioopt gate anndata reference.h5ad candidate.h5ad
python -c "import h5py; f=h5py.File('candidate.h5ad','r+'); f['X'][-1,-1]=2; f.close()"
bioopt gate anndata reference.h5ad candidate.h5ad
```

第一条命令记录通过时的耗时和内存，最后一条应输出差异并返回退出码 1。

## 工程验证范围

完整依赖环境在 Linux、Python 3.12 下运行 `python -m pytest -q tests/package`，143 项通过。原有 Linux 运行器执行 `python tests/code/run_tests.py --jobs 1`，17 套脚本、1,285 项断言通过。另在 Ubuntu 24.04 容器核对真实 VCF 左对齐、参考错误、AnnData 及表格比较。Python 3.9 的基础环境通过 111 项，23 项因可选依赖跳过。干净 Python 3.9 环境安装构建的 wheel 后，Codex、Antigravity、Claude 三套目录均走通安装、运行器体检及默认卸载，两个伴随技能均被保留。

Windows 共享冲突和 WSL 参数传递有回归用例，原生 Windows Job Object、macOS 进程资源采集和真实 NVIDIA CUDA/VRAM 仍缺本次硬件实测。仓库 CI 已配置三系统任务，本文只列出实际执行的结果。

## 研究建议的证据边界

- **模型比较和自适应过拟合。** 简单基线与外部相似度簇能直接进入现有实验。聚类工具的阈值、逐样本最近训练邻居、指定亚群的最坏校准、独立选择折以及去偏扰动指标仍需对应人群和任务定义。一次性绑定约束单个测试折的使用。反复查看一个验证折仍可能高估改善。“Lock Before Reveal”原论文要求在结果揭示前锁定分析，包括分析本身的选择，比锁定检查点多一层约束。压缩可见信息的理论结果也有适用条件。[PerturBench](https://papers.nips.cc/paper_files/paper/2025/hash/8aee537279a66ced96319dfca3c00002-Abstract-Datasets_and_Benchmarks_Track.html) · [Lock Before Reveal 原文](https://arxiv.org/html/2611.39123v1) · [What Fits 原文](https://arxiv.org/html/2606.11045v1)
- **通用训练器与搜索策略。** 外部模型现可导出按样本命名的 NPZ，内置训练覆盖表格 MLP。任意训练器的检查点协议、DDP、多岛进化、外部先验注册表、Nextflow/Snakemake 联合调优、MCP 服务和自动撰写论文都是新增项目。已有资源 Pareto 前沿能展示同一工作负载的权衡，多岛搜索是否提高发现率仍需在同预算对照中检验。[BioML-bench](https://www.biorxiv.org/content/10.1101/2025.09.01.673319v3)
- **外部性能数字。** 报告列出的基础模型、TusoAI 和 GPU 加速数字来自其他团队、任务及硬件。本文未复算这些论文附录，也未用其数字作为 BioOpt 的收益。Fusion 与 FSx 的每样本账单、千万细胞 Zarr 与 TileDB-SOMA 的随机切片延迟，以及四个旗舰方向的生物学效应，均需专门的数据与测量。[报告所引 TusoAI 预印本](https://doi.org/10.64898/2026.12.01.770660)

## 赛道 4 后续实现

`bioopt pipeline` 已提供按覆盖碱基均分的 BED 核、面向碎片化区间的 BGZF/Tabix 批量读取，以及保留 GT、GQ、PL 的分片汇总。Nextflow 和 Snakemake 均可运行相同的流程。自动试验从真实 trace 或 benchmark 生成资源配置，交替重跑分片数和读取间隔，严格比对记录，也可用锁定的 HG002 双真值门禁筛选结果。已在合成调用上运行真实 hap.py/vcfeval 和 Truvari，并用 NIST 工作流的 GRCh38 chr21 重复区间做覆盖核对。整套 GIAB HG002 v5.0q 的准确率和商业云账单仍需对应的数据与执行环境。[可复现命令](../examples/genome-pipeline/README.md) · [NIST 重复区间](https://github.com/usnistgov/defrabb/tree/d13873ee7b347c18b83d5849b0078b249fa9b7bc/.tests/integration/resources/references)

本地 Debian 13、Java 21、4 个可调度 CPU、4 GiB 总内存预算。使用示例生成器的 `--sites 16384`，32,768 条原始 SNP 中有 16,384 条在目标区间。下表是每种配置三次新工作目录运行的端到端耗时中位数。各配置的完整输出都通过了独立期望 VCF 核对。

| 分片数与最大可合并间隔 | 索引读取次数 | 解码记录 | Nextflow 25.10.4 | Snakemake 9.27.0 |
| --- | ---: | ---: | ---: | ---: |
| 4 片，0 bp | 16,384 | 16,384 | 9.99 s | 4.51 s |
| 4 片，4,096 bp | 4 | 32,764 | 10.94 s | 3.21 s |
| 2 片，4,096 bp | 4 | 32,764 | 9.69 s | 3.39 s |

合并间隔增加了区间外解码量。减少索引请求对两个本地执行器的端到端收益不同。另一次分层真值验证在 4,096 个合成 SNP 和一个 SV 上通过，删除一个 SNP 后观察到一个 FN，错配 SV 基因型后观察到一个 FN 和一个 FP。NIST 工作流的 chr21 重复区间包含 23,537 条记录，独立的端点扫描复核了 3,442,911 个覆盖碱基，16 片的覆盖量相差最多 1 bp。
