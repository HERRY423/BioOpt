# 高通量 VCF 区间核与流程调优

从仓库根目录运行。Linux 或 macOS 使用带 pysam 的环境。Windows 可在 WSL2 内安装相同的 Linux 工具。以下示例验证过 Nextflow 25.10.4、Java 21 和 Snakemake 9.27.0。Docker 只在运行真值门禁时使用。

```sh
python -m pip install '.[vcf]' 'snakemake==9.27.0'
python examples/genome-pipeline/make_fixture.py --sites 4096 --out inputs
bioopt pipeline tune --engine snakemake --input inputs --expected inputs/small-truth.vcf.gz \
  --baseline 4,0 --trial 4,4096 --trial 2,4096 --rounds 3 --out snakemake-study
bioopt pipeline tune --engine nextflow --input inputs --expected inputs/small-truth.vcf.gz \
  --baseline 4,0 --trial 4,4096 --trial 2,4096 --rounds 3 --out nextflow-study
```

合成输入含 4,096 条目标 SNP 和等量区间外 SNP，另有单独的 SV 正反例。每对参数分别给出分片数和可合并读取的最大间隔（bp）。`gap=0` 逐段寻址。放宽间隔减少索引请求，同时会解码更多区间外记录。每轮使用新的工作目录，按独立期望文件严格核对完整 VCF。端到端时间、任务峰值 RSS 中的最大值、读写量、中位数及帕累托前沿保存在 `study.json`。本机小样本的结果只代表本次文件、存储和执行器。

## 已有工作流

```sh
bioopt pipeline profile --nextflow trace.tsv --cores 16 --memory-mib 32768 --out nf-profile
bioopt pipeline profile --snakemake bench --cores 16 --memory-mib 32768 --out sm-profile
```

Nextflow 的进程执行时长使用 `realtime`，可选的 `duration` 单列。Snakemake 每个作业保留一份 benchmark，可加 `--benchmark-extended`。已有流程可分别通过 `nextflow -c nf-profile/trial.config run ...` 或 `snakemake --profile sm-profile ...` 复测。加入实际单价 `--usd-per-vcpu-hour`、`--usd-per-gib-hour` 和样本数 `--samples` 可计算每样本计算成本估计。[工作流模板](../../skills/pipeline-optimize/workflows) · [指标、单位与资源配置](../../skills/pipeline-optimize/references/workflows.md)

## 跑通分层真值门禁

```sh
docker pull jmcdani20/hap.py@sha256:0812d37e7210011e407914deb3da2094ec8258077b21d3211e694e5ca303b489
docker pull quay.io/biocontainers/truvari@sha256:022be7a2dfe5decf1aff8d007a914f56ed68d0bc224888e1764820922bc11935
bioopt pipeline lock --preset custom --sample DEMO --reference inputs/reference.fa \
  --small-truth inputs/small-truth.vcf.gz --small-bed inputs/small.bed \
  --sv-truth inputs/sv-truth.vcf.gz --sv-bed inputs/sv.bed \
  --stratum first_half=inputs/demo-stratum.bed --out truth
bioopt pipeline evaluate --bundle truth --manifest-sha256 "$(cat truth/manifest.sha256)" \
  --small-query snakemake-study/round-1-trial-1/gathered/calls.vcf.gz \
  --sv-query inputs/sv-calls.vcf.gz --out quality
```

`sv-calls.vcf.gz` 在同一缺失前多保留一个参考碱基。Truvari 可接受这种等价表示。把 `--sv-query` 改成 `inputs/sv-wrong-genotype.vcf.gz` 并选用新输出目录，可以验证基因型错误会被拒绝。总体及每个指定分层都需通过。默认精确率、召回率下界均为 1，可在锁定时通过 `--small-min-precision`、`--small-min-recall`、`--sv-min-precision`、`--sv-min-recall` 指定研究所需下界。退出码 0 表示通过、1 表示质量门禁未过、2 表示输入或执行错误。独立保存的 manifest SHA-256 可用于复核后续实验。

## 对接真实的 HG002 Q100

准备 GIAB HG002 v5.0q 的 GRCh38 发布文件及索引、匹配的索引 FASTA、发布方的校验清单。小变异和 SV 各有自己的 VCF 和置信 BED。下例的环境变量分别指向本地原件、选定的分层 BED 和独立 HG002 调用结果。设定为同一坐标系。[NIST 基准说明](https://www.nist.gov/programs-projects/genome-bottle) · [发布目录及生成配置](https://github.com/usnistgov/defrabb#benchmarks-produced-with-defrabb)

```sh
bioopt pipeline lock --preset q100-grch38 --reference "$GRCH38_FASTA" \
  --small-truth "$Q100_SMALL_VCF" --small-bed "$Q100_SMALL_BED" \
  --sv-truth "$Q100_SV_VCF" --sv-bed "$Q100_SV_BED" \
  --checksums "$GIAB_CHECKSUMS" --checksums "$REFERENCE_CHECKSUMS" \
  --stratum "segdup=$GRCH38_SEGDUP_BED" --out q100-lock
bioopt pipeline evaluate --bundle q100-lock --manifest-sha256 "$(cat q100-lock/manifest.sha256)" \
  --small-query "$HG002_CALLED_SMALL_VCF" --sv-query "$HG002_CALLED_SV_VCF" --out q100-evaluation
```

真值比较在完整调用结果汇总后执行，以便保留单倍型匹配上下文。做定向区间提取时要事先定义业务目标，保持基准、候选和置信区域的适用范围一致。分片内按 POS 归属的 VCF 提取器适用于已生成的记录。需要局部组装、读段比对或跨边界重新调用时，要使用相应调用器的上下文扩展与裁剪规则。在调参命令加入 `--bundle q100-lock --kind small --companion-query "$HG002_CALLED_SV_VCF"` 可把相同的双门禁接入每个候选。记录相同的输出可复用已完成的真值回执。
