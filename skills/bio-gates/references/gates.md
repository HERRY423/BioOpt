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

表格会拒绝重复或空主键、重复列名和行宽错误。数值列中的空串、`NA`、`NaN` 和 `.` 分别是独立的缺失标记。基因编号中的前导零始终保留。

AnnData 会把两份对象读入内存，稀疏矩阵全程保持稀疏。数组的数据类型、形状和数值位模式都参与比较。HDF5 分块方式和压缩级别可以不同。

VCF 的 `--reference` 使用与 FASTA 配套的 `.fai`（如需创建可用 `samtools faidx genome.fa`）。两份文件已经按同一参考和规则规范化时，可显式选用 `--pre-normalized`，直接用 Python 标准库比较 VCF 文本或 gzip/BGZF 文件。记录顺序以及 FILTER、INFO 项的排列不影响结果。比较器检查其余头部元数据，跳过 fileDate、source 和 bcftools 的运行记录。FORMAT 字段及样本值按原顺序严格比较。记录计数使用临时磁盘，预留与输入规模相称的空间。

命令在标准输出写入一行 JSON。退出码 `0` 表示通过，`1` 表示发现差异，`2` 表示数据、参数、依赖或执行错误。命令行参数错误由 argparse 在标准错误流提示。内置比较器使用严格模式。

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
