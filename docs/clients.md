# 在 Codex、Antigravity 和 Claude Code 中使用 BioOpt

三个客户端在 Windows、Ubuntu 和 macOS 上都可以运行便携技能 `auto-optimize`。它依赖 Python 3.9+ 和 Git，使用本机文件锁、独立 Git 工作树和参数数组启动基准程序。Windows 可以使用 Git for Windows，macOS 可以使用 Xcode Command Line Tools 提供的 Git。CPU 工作负载仅需要 Python 和 Git。NVIDIA 监控按需启用。

## 安装到客户端

在本仓库根目录和已激活的 Python 虚拟环境中运行 `python -m pip install .`，然后按下表选择命令。项目级安装可追加 `--project` 或 `--project "项目路径"`。表中的 `~` 是当前用户的主目录，Windows 上通常是 `%USERPROFILE%`。

| 客户端 | 安装命令 | 用户级技能目录 | 项目级技能目录 |
| --- | --- | --- | --- |
| Codex | `auto-optimize install --client codex` | `~/.agents/skills` | `.agents/skills` |
| Antigravity | `auto-optimize install --client antigravity` | `~/.gemini/config/skills` | `.agents/skills` |
| Claude Code | `auto-optimize install --client claude` | `~/.claude/skills`，支持 `CLAUDE_CONFIG_DIR` | `.claude/skills` |

Codex 和 Antigravity 共用同一项目里的技能副本。安装一次即可供两者读取，从这一项目卸载该技能也会影响两个客户端。用户级安装各自独立。[Codex 技能发现](https://developers.openai.com/codex/skills/) · [Antigravity 技能发现](https://antigravity.google/docs/skills/) · [Claude Code 技能发现](https://code.claude.com/docs/en/skills)

Claude Code 在 Ubuntu 上默认使用原有的 `auto-optimize-code`（Python 3.9+、Git、tar）。在 Windows 和 macOS 上默认使用便携技能。希望在三个系统上运行同一种工作流时，可在 Claude Code 中显式安装 `auto-optimize install --client claude auto-optimize`。复查旧实验时使用创建该实验的运行器。便携实验根目录含 `state.json`，原有 Linux 实验含 `autooptimize/config.json`。

计算生物学门禁可以独立安装。使用 `auto-optimize install --client codex bio-gates`，或将客户端名换成 `antigravity` 或 `claude`。用 `auto-optimize doctor --client codex bio-gates` 可检查解释器和可选的 AnnData、VCF 依赖。原生插件直接提供 `bio-gates`。[门禁、数据清单和接线方式](../skills/bio-gates/references/gates.md)

源码安装可按用途选择依赖。例如 `python -m pip install ".[anndata,spatial,resources]"` 安装矩阵、列式数据与资源采集所需库。另有 `model`、`vcf` 和 `bio-all`。Windows 的 VCF 规范化可调用 WSL 中的 bcftools。

基因组区间核与工作流实验使用 `pipeline-optimize`。三个客户端都可通过安装器选择该技能，例如 `auto-optimize install --client codex pipeline-optimize`。运行 `auto-optimize doctor --client codex pipeline-optimize` 可检查 pysam、工作流引擎和 Docker。[流程调优示例](../examples/genome-pipeline/README.md)

深度学习模型实验使用 `model-optimize`。通过 Python 安装器运行 `auto-optimize install --client codex model-optimize`，或替换为所用客户端。运行 `auto-optimize doctor --client codex model-optimize` 可检查 NumPy 和 PyTorch。三个原生插件均包含该技能。[模型划分、训练与最终评估](../skills/model-optimize/references/studies.md)

## 验证和使用

从目标项目目录运行以下命令，将 `codex` 替换成所用客户端。显式安装某个技能时，`path`、`doctor` 和 `uninstall` 也接受它的完整名称。

```console
auto-optimize list --client codex
auto-optimize path --client codex
auto-optimize doctor --client codex
```

在 Codex 中输入 `$auto-optimize`。在 Antigravity 或 Claude Code 中输入 `/auto-optimize`，Claude Code 的原有 Linux 技能使用 `/auto-optimize-code`。例如可以要求“减少这个解析器的峰值内存，用相同输入核对输出，最后给我基线和候选版本的配对结果”。便携运行器会把配对记录、补丁和 HTML 报告写入实验目录。[运行器配置和示例](../skills/auto-optimize/references/runner.md)

## 原生插件安装

从仓库根目录选择相应客户端的命令。原生插件和上述技能安装是两条独立的加载路径，选择其中一条即可。

| 客户端 | 从本地仓库安装 | 便携技能 |
| --- | --- | --- |
| Codex CLI | `codex plugin marketplace add .`，然后 `codex plugin add bioopt@bioopt-local`。桌面客户端也可从仓库的 BioOpt 插件市场安装。 | 在技能选择器中选择 `bioopt:auto-optimize` |
| Antigravity | `agy plugin validate .`，然后 `agy plugin install .`。App 和 IDE 也支持将插件目录放入 `.agents/plugins/` 或 `~/.gemini/config/plugins/`。 | `/auto-optimize` |
| Claude Code | 会话中运行 `/plugin marketplace add ./`，然后 `/plugin install auto-optimize@auto-optimize`。 | `/auto-optimize:auto-optimize` |

安装器会检查 Codex 插件缓存、Antigravity 用户与项目插件目录，以及 Claude Code 的插件回执。
`list` 与 `doctor` 能核实本地技能文件，当前会话是否启用由对应客户端的插件管理器确认。Codex 清单列出三个跨平台技能。Claude Code 和 Antigravity 的清单会额外发现默认的 `skills/` 目录，经典 Linux 技能使用手动调用标记，可显式输入旧命令。

原生插件通过各自管理器卸载。Python 安装使用相同的 `--client` 和目录选项执行 `auto-optimize uninstall`。省略技能名时仅卸载运行器，卸载伴随技能需要显式指定 `bio-gates`、`model-optimize` 或 `pipeline-optimize`。[Codex 插件](https://developers.openai.com/plugins/build/plugins) · [Antigravity 插件](https://antigravity.google/docs/plugins/) · [Claude Code 插件](https://code.claude.com/docs/en/plugins)
