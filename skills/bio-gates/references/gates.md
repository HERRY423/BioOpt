# 生物学输出校验

从 BioOpt 源码安装 `python -m pip install .` 后，下列命令可在 Windows、Ubuntu 和 macOS 的终端运行。通过客户端插件或单独复制技能时，把命令里的 `bioopt` 换成 `python "<技能目录>/scripts/bio_gate.py"`。用同一个 Python 解释器安装可选依赖并运行门禁。

## 比较规则

| 命令 | 严格比较的内容 | 依赖 |
| --- | --- | --- |
| `gate table` | TSV/CSV 按一个或多个文本主键对齐，可换行序和列序。默认逐字段比较文字，显式声明的数值列按十进制精确值比较。接受 gzip。 | Python 标准库 |
| `gate anndata` | 比较细胞与基因的顺序、注释、类别、数据类型，以及 X、obsm、varm、layers、obsp、varp、uns 和 raw。CSR/CSC 分别比较索引和数据，保留显式零，允许同一行或列内部的索引重新排序。 | `python -m pip install anndata` |
| `gate vcf` | 使用同一份已建索引的 FASTA，通过 `bcftools norm -f REF -m -any` 左对齐并拆分多等位变异。比较完整记录及其出现次数，含 QUAL、FILTER、INFO、FORMAT、样本顺序、基因型和相位。 | PATH 中的 bcftools，或当前解释器安装的 pysam |

```console
bioopt gate table baseline.tsv result.tsv --key gene --numeric log2FC --numeric padj
bioopt gate table baseline.csv.gz result.csv.gz --key sample --key gene --numeric count
bioopt gate anndata baseline.h5ad result.h5ad
bioopt gate vcf baseline.vcf.gz result.vcf.gz --reference genome.fa
bioopt gate vcf baseline.norm.vcf.gz result.norm.vcf.gz --pre-normalized
```

### 表格与显著集合

两份表逐行写入临时 SQLite，按完整文本主键对齐。换行序和列序可以通过，空或重复主键会报错，非主键的空基因注释可以保留。数值列默认按十进制值精确比较，空串、`NA`、`NaN` 和 `.` 是不同的缺失标记。`--allow-nonfinite` 允许有符号无穷和忽略大小写的 NaN。磁盘空间随行数和行宽增长。

```console
bioopt gate table ref.tsv new.tsv --key gene --numeric abundance --atol 0.00001 --rtol 0.0001
bioopt gate table ref.tsv new.tsv --key gene --numeric log2FC --numeric padj --correlation-column log2FC --min-correlation 0.99 --fdr-column padj --fdr-threshold 0.05 --min-jaccard 0.98
```

容差以参考值的绝对值为基准。指定相关性的列在有限成对观测上计算 Pearson，指定 FDR 的列比较小于等于阈值的基因 ID 集合，两份显著集都为空时 Jaccard 为 1。这两种汇总规则取代对应列的逐值检查。若效应量的单位或大小本身重要，应另做逐值容差比较。其余列和主键仍逐项核对。

### AnnData 的存储和生物学语义

`gate anndata` 可直接比较 H5AD 与本地 AnnData Zarr。稠密载荷按逻辑块读取，严格稀疏比较按行或列块读取，保留 dtype、索引、显式零及数值位模式。单条极长稀疏行或列、底层压缩块和类型元数据仍可占用额外内存。早期无编码标记的 H5AD 通过 AnnData 的 backed 解码器转存临时文件，所需空间依布局和注释规模而定。对带掩码的可空数值列，门禁核对缺失位置与可见值。写入端是否支持 pandas 可空浮点取决于其 AnnData 版本。

允许特定差异时，为每个逻辑字段冻结规则。以下为 `contract.json` 的完整示例。

```json
{
  "X": {"kind": "numeric", "rtol": 0.00001, "atol": 0.000001, "sparse_layout": true},
  "obsm/X_pca": {"kind": "pca", "rtol": 0.00001, "atol": 0.000001},
  "var/highly_variable": {"kind": "hvg", "min_jaccard": 0.99},
  "obs/leiden": {"kind": "clusters", "min_ari": 0.95, "min_nmi": 0.95},
  "obsm/X_umap": {"kind": "knn", "k": 15, "min": 0.90}
}
```

```console
bioopt gate anndata baseline.h5ad result.zarr --mode semantic --config contract.json
```

每个规则必须命中已存在的字段，结果记录规则和配置 SHA-256。未声明的字段与细胞、基因 ID 的顺序仍严格核对。`sparse_layout` 用磁盘坐标索引比较 CSR 与 CSC 的数学值，允许重复坐标求和。PCA 允许每个分量整体翻转符号。近简并分量之间的任意旋转需要单独定义子空间比较。严格模式会保留文件内异类元数据的类型，写入端已将整数转换为字符串时，文件中已无原始类型信息。kNN 按欧氏距离比较邻集合，并需要将指定的两个嵌入读入内存。ARI/NMI 需 scikit-learn，kNN 需 SciPy。多次随机实验可把各个种子的输出交给独立的统计门禁。[多种子输入及下界](stochastic.md)

### VCF 记录与基因型

`--reference` 使用同一份 FASTA 和相邻的 `.fai` 做左对齐和拆分，临时输出采用 BGZF。两份文件已按同一规则规范化时可使用 `--pre-normalized`。两种模式都用 SHA-256、首次位置和计数比较记录多重集，允许记录及 FILTER、INFO 项换序。严格模式核对 FORMAT、各样本及保留的头元数据，跳过 fileDate、source 和 bcftools 的运行记录。

```console
bioopt gate vcf baseline.vcf.gz result.vcf.gz --reference genome.fa --mode semantic --atomize
bioopt gate vcf baseline.vcf.gz result.vcf.gz --reference genome.fa --normalizer wsl
```

语义模式允许 QUAL 等值小数格式、FORMAT 与样本子字段的同步置换，以及完全未定相基因型的等位顺序变化。它忽略已知工具命令头，只有在显式使用同一 FASTA 时才忽略 `##reference` 中的路径差异。样本顺序、定相、等位、PL、GQ 和其他注释仍参与比较。`--atomize` 调用 bcftools 拆分复合记录。Windows 的 WSL 路径需要发行版内可用的 bcftools 及可访问的挂载目录。需要按单倍型或结构变异真值计分的研究，应独立运行相应的基准评估器。[bcftools norm 选项](https://samtools.github.io/bcftools/bcftools.html#norm)

### 小变异和结构变异真值评估

当同一单倍型允许有不同的 VCF 表示时，可使用单独的 `variant-truth` 命令。输入为同一样本的两个带 TBI/CSI 索引的 BGZF VCF、已索引 FASTA 和可信区域 BED。请用运行器的 `files` 冻结这些文件、索引及调用参数。hap.py 需要可用的 RTG vcfeval，Truvari 需要兼容的 5.x 版本。本地可用 `--engine-version` 锁定实际引擎版本。对于版本标识不完整的构建，可改用已安装的 Docker 镜像及不可变内容摘要。容器离线运行，输入文件和索引按文件只读挂载，临时结果目录可写。

```console
bioopt gate variant-truth truth.vcf.gz calls.vcf.gz --engine hap.py --container jmcdani20/hap.py@sha256:0812d37e7210011e407914deb3da2094ec8258077b21d3211e694e5ca303b489 --container-executable /opt/hap.py/bin/hap.py --reference genome.fa --regions confident.bed
bioopt gate variant-truth truth-sv.vcf.gz calls-sv.vcf.gz --engine truvari --engine-version 5.3.0 --reference genome.fa --regions confident.bed --min-precision 0.99 --min-recall 0.99
```

两项阈值默认均为 1。hap.py 分别核对可信区域内 SNP 与 INDEL 的 PASS 统计，所有有观测的类别必须达标。Truvari 使用该版本默认的 SV 大小和匹配参数、PASS 过滤和一对一匹配。已匹配但基因型错误的 SV 同时计入漏检与误报。若所有类别都没有可评估记录，返回输入错误。真值门禁衡量该样本、可信区域和过滤范围内的检测质量。需要保持样本相位或 PL/GQ 等注释时应同时运行上面的 VCF 记录门禁。[hap.py](https://github.com/Illumina/hap.py) · [Truvari bench](https://github.com/ACEnglish/truvari/wiki/bench)

各命令输出一行 JSON。退出码 `0` 表示通过，`1` 表示结果不同，`2` 表示输入、依赖或执行错误。

## 校验数据与证明门禁

```console
bioopt fixture list
bioopt fixture fetch de-search --dir fixtures
bioopt fixture fetch de-holdout --dir fixtures
bioopt fixture fetch pbmc3k-raw --dir fixtures
bioopt fixture verify pbmc3k-raw fixtures/pbmc3k_raw.h5ad
bioopt prove table
bioopt prove anndata
bioopt prove vcf
bioopt prove vcf --pre-normalized
```

`de-search` 和 `de-holdout` 是随包发布的两张合成差异表达表，基因 ID 互不重叠。适合校验序列化、聚合结果的读取与门禁接线。PBMC3k 是 10x Genomics 的公开人类外周血单个核细胞计数数据，含 2,700 个细胞、32,738 个基因，清单固定了 Scanpy 登记的 SHA-256。这份矩阵未预先划分。已有本地文件时可为 `fetch` 增加 `--source PATH`。首次获取成功后原子写入，再次使用缓存时重新校验哈希。[Scanpy 数据说明](https://scanpy.readthedocs.io/en/stable/api/generated/scanpy.datasets.pbmc3k.html) · [上游校验清单](https://github.com/scverse/scanpy/blob/19e4da66038d117b0d2c1913ab124803dbf808ef/src/scanpy/datasets/registry.yaml)

`prove` 同时运行应当通过的等价样例和应当被拒绝的错误样例。结果包含每种植入错误及检出原因。新项目还应使用实际驱动程序做一次正反对照。

## 接入优化流程

便携运行器的 `gate` 在每个候选工作树中运行。冻结的驱动应执行该工作树的程序，在临时目录生成本次输出，调用比较器并传回退出码。把驱动、主数据、留出数据和参考索引列入配置的 `files`。用 `heldout` 配置留出基准，用 `heldout_gate` 独立验证留出输出。两者仅在最终确认时使用。随仓库提供的 `examples/bio-gates` 演示了完整的表格序列化工作流。

Claude Code 的原有 Linux 运行器可从 `checks.compare` 驱动调用同一条命令。驱动在 `AUTOOPT_WRITE_REFERENCE=1` 时将 A0 的产物写入运行器传入的参考目录，普通比较时运行导出的候选代码并将产物与该目录中的文件比较。将比较器的退出码原样返回。

## Arrow、Parquet 和 SpatialData

```console
bioopt gate parquet reference.parquet candidate.arrow
bioopt gate arrow reference.arrow candidate.parquet
bioopt gate spatialdata reference.zarr candidate.zarr
bioopt prove parquet
bioopt prove spatialdata
```

Arrow 与 Parquet 共用逻辑表比较器，需要 PyArrow 和 NumPy。它接受单个 Parquet 文件、Arrow IPC 文件或流，也支持 Dask 使用的平坦 Parquet 分片目录。分片按文件名中的自然数字顺序连接。Hive 分区目录需要先按明确的行序导出。比较器核对行序、列名与顺序、类型、可空性、元数据、空值位置及逻辑值。浮点 NaN 对 NaN，正负零数值相等，纳秒时间保留原精度。更换压缩、行组大小或 IPC batch 边界可以通过。每次最多比较 8192 行，读取 IPC 时还需容纳写入方的单个记录批。

SpatialData 比较器针对本地 Zarr 目录，需要 Zarr、NumPy，点或形状的 Parquet 载荷还需要 PyArrow。它逐层检查元素名称、属性、坐标变换、维名、形状、dtype 和数组内容。数值像素和标签按位比较。它还读取 points.parquet 与 shapes.parquet，包含 GeoParquet 坐标系元数据和几何载荷。压缩方式、Zarr 分块和合并元数据缓存可不同。分块比较逻辑切片约 1 MiB，解压时仍需容纳底层存储块。严格模式会报告未识别的组载荷和坐标变动。便携运行器的 `files` 可直接列出 Zarr 或参考种子目录，目录内文件路径和内容均参与指纹。
