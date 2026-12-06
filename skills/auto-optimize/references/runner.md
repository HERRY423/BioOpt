# Runner

## Start and score

In Codex, Antigravity or Claude Code, locate the directory of the loaded `SKILL.md`. Set `skillDir` to that directory. Set `run` to a new run directory, `repo` to the source repository and `config` to your benchmark configuration. Keep the run and frozen files outside the source repository. The examples below use a shell function named `ao`.

~~~powershell
# Windows PowerShell. Use python in place of py -3 if it is your Python 3.9+ executable.
function ao { py -3 -B (Join-Path $skillDir 'scripts/autoopt.py') @args }
~~~

~~~sh
# Ubuntu or macOS, bash or zsh
ao() { python3 -B "$skillDir/scripts/autoopt.py" "$@"; }
~~~

~~~text
ao doctor
ao --run "$run" init --source "$repo" --config "$config"
# Standalone mode instead: init --file $file1 --file $file2 --config $config
ao --run "$run" baseline
ao --run "$run" idea 'Avoid repeated parsing' --category algorithm
ao --run "$run" start --idea 'Avoid repeated parsing' --category algorithm
# Edit and commit once in the active trial worktree under $run.
ao --run "$run" score
ao --run "$run" finish
~~~

Use `discard --reason` for an abandoned active trial. A Git source contributes its committed HEAD. Standalone mode snapshots regular files with unique basenames into a private Git repository. The run directory must be new. Use `-B` or set PYTHONDONTWRITEBYTECODE when launching Python from an implementation worktree.

## Config

~~~json
{
  "benchmark": ["{python}", "{spec}/bench.py", "{tree}", "{seed}"],
  "gate": ["{python}", "{spec}/gate.py", "{tree}", "{seed}"],
  "files": ["bench.py", "gate.py"],
  "metric": "seconds",
  "direction": "min",
  "seeds": [11, 23, 31, 53, 71],
  "min_gain_pct": 2,
  "noise_multiplier": 2,
  "timeout_seconds": 300,
  "max_trials": 4
}
~~~

The last benchmark stdout line is UTF-8 JSON. It contains a finite number for the objective and for each configured observation. Exit zero on a successful gate; check all edge cases relevant to the claimed equivalence. Arguments expand {python}, {spec}, {tree} and {seed}. The driver runs in the revision worktree with AUTOOPT_SEED and AUTOOPT_TREE. Use an absolute interpreter path for a different environment. Write logs and generated files outside the tree. Launch commands in the foreground. A timed-out stage terminates its process group on POSIX or its Job Object on Windows. For large data, freeze the input or an immutable data manifest. On POSIX, the runner reuses per-file SHA-256 values when identity, size, modification time and a usable change time agree. On Windows, two completed writes can have identical timestamps. Each verification reads the registered files in full and recomputes SHA-256, including for runs with an older digest cache. Finish starts with a full content check.

| Optional key | Behavior |
|---|---|
| observe | Additional numeric JSON fields recorded for each run, for example peak_mb and cold_seconds |
| checks | Names mapped to argument arrays for tests and independent checks, executed before measurement |
| gate_each_seed | Runs the primary gate against each search seed and each final confirmation seed |
| confirmation_seeds | Distinct integers reserved for confirmation, disjoint from search seeds. At initialization the default samples and freezes twice as many distinct confirmation seeds as search seeds. |
| confirmation_alpha | Predeclared two-sided significance level, default 0.05. |
| profile | Argv to capture profiling output on A0 and the retained candidate |
| heldout | Separate benchmark argv compared only at finish, with its own results in state.json |
| heldout_checks | Named correctness commands on the baseline and selected commit at finish. For example, freeze cases for a rare variant class, a low-complexity region, a small cohort and an independently collected platform. Include each driver and input in `files`. Every declared case must pass on both revisions for delivery. |
| max_reported_tokens | Bound on recorded input plus output tokens before starting another trial. Cached input is already included in input. With this limit enabled, supply complete usage records. In-flight and unreported provider usage require separate billing controls. |
| heldout_gate | Optional correctness argv for the held-out input. With `heldout` configured, both A0 and the winner must pass this gate before the held-out measurements. Defaults to `gate`. |
| launcher | Argv prefix for each main and held-out benchmark, for example a cluster allocator executable with its required argument separator |
| monitor_gpu | Capture NVIDIA utilization and memory before measurement; requires nvidia-smi |
| max_hours, max_stages | Elapsed-hour or idea-stage limits for starting new trials |

Define correctness against reference outputs, an independent implementation, or explicit invariants and tolerances. For setup, verify a planted fault is caught before starting search. Include the configured drivers, profiles, tests, and fixture manifests in files. Verify device availability and contention with doctor --gpu on NVIDIA hosts; use your own system commands for other accelerators. Use the launcher only when the allocator actually exists in your environment. The runner keeps measurements sequential and does not schedule or reserve devices by itself.

## Inspect and resume

~~~text
ao --run "$run" status
ao --run "$run" table --status ok --sort best --limit 5
ao --run "$run" show A1 --diff
ao --run "$run" path --markdown
ao --run "$run" dashboard
ao --run "$run" dashboard --live
ao --run "$run" note 'Short inputs cost more at startup' --kind measurement --id A1
ao --run "$run" tokens
ao --run "$run" reopen --reason 'Check a new algorithm'
ao --run "$run" config --set max_trials=8 --reason 'Extend the agreed budget'
ao --run "$run" restore --id A1
ao --run "$run" prune
~~~

The dashboard exports a static HTML file or serves changing state on localhost while the command is running. Stop the server with Ctrl+C. Send recipients an export only after checking that intended trial notes and source diffs are shareable. Record exact observed usage with tokens --record <phase> and optional --model, --input, --cached-input and --output. Import exact counts from a Codex CLI JSON event log with tokens --record <phase> --from-jsonl <file> (from codex exec --json). Only completed-turn usage and a deduplication hash are retained. Other clients can record the counts they expose with --record. Unavailable counts stay unknown. A reopened search archives previous final evidence. Prune is a preview unless --yes is supplied. Clean rejected worktrees are recoverable via their recorded commits.

The trial noise band is 1.4826 times the parent's median absolute deviation times `noise_multiplier`. Selection is exploratory. A finished selection receives one independent fixed-schedule confirmation. For a feasible search baseline, new runs test whether the median paired gain exceeds the registered floor. Each timed pair subtracts `abs(baseline) * min_gain_pct / 100` from its direction-adjusted improvement, then takes the median excess within each seed. A one-sided exact sign test counts strictly positive seed excesses. Ties count against exceeding the floor. The report includes an exact one-sided lower bound on the median excess in objective units, assuming independent seeds drawn from the same workload distribution. A short schedule can leave the bound unbounded below. The zero-gain p-value is descriptive. Historical runs retain their original two-sided zero-gain test and point-estimate requirement. When the measured search baseline exceeds a resource limit, the endpoint is restoration of feasibility. The selected candidate must meet the resource limits on every measured run. A configured held-out benchmark must also confirm. This controls a single run's final decision under independent paired signs. Shared samples, tuning on final seeds, or selecting a success across multiple searches require a separate study design.

The runner reserves the schedule before measuring. Reopening permits further exploration. Finishing the same revisions and decision rule reuses the recorded evidence, including a failed verdict. After a changed selection or interrupted confirmation, the runner can close with an exploratory candidate patch. For a new confirmatory study, freeze fresh independent cases and seeds before seeing their results.

On the target deployment, place the finished `state.json` from a new-format run, its config and frozen inputs, and two clean checkouts at the recorded commits. If the selected commit exists only in the run, use `git -C run/A1 bundle create code.bundle HEAD` with the actual selected iteration. The bundle contains both revisions for clean checkout on the target. The verification command checks the contract SHA-256, replays the correctness commands on both revisions and writes their outcomes and observed host details to a new directory. The receipt covers the host on which the command runs. Retain it with the search report.

```console
ao --run imported-run verify-deployment --config spec/config.json --baseline-tree original --candidate-tree selected --out deployment-check
```

Reports and delivery recheck the raw receipt. Repeated observations of the same seed count once, after taking their median. An older receipt lacking a recorded independent confirmation schedule needs fresh confirmation before shipping. Distinct seeds measure run-to-run variability under the frozen workload. Claims about new cohorts, hardware or a winner selected after viewing prior confirmation results need new held-out evidence. `report --lang en` and `report --lang zh` write Markdown beside the static dashboard. Raw runs, logs and patches remain in the experiment directory.

## Deliver

~~~text
ao --run "$run" ship --mode patch
ao --run "$run" ship --mode branch --branch optimize-parser
ao --run "$run" ship --mode copy
ao --run "$run" ship --mode pr
ao --run "$run" ship --mode issue
ao --run "$run" archive
~~~

Use --apply --review <preview digest> to write a reviewed local result. Inspect ship --help and archive --help for output locations and options. The branch route prepares a local branch without checking it out. Copy works for already mapped standalone files and verifies original content; additional file creation or deletion requires manual review and application of the patch. For GitHub, present the intended branch, destination, draft and diff, then post only with the user's authorization. For separate test updates, use a test-only Git branch and independent review. Issue previews use saved reproducible findings, and code delivery requires confirmed paired results.


## 内存、I/O 与帕累托前沿

便携运行器在配置中加入 `resources` 后，对基准进程及工作进程采样。任何采集指标都可以作为 `metric`，运行器负责填写其数值。仅使用内置指标时，基准程序正常退出即可。配置中的采集项自动进入每种子记录和最终配对报告。其他自定义指标仍由程序最后一行 JSON 提供。

```json
{
  "metric": "peak_rss_bytes",
  "direction": "min",
  "resources": {
    "collect": ["wall_seconds", "peak_rss_bytes", "read_bytes", "write_bytes"],
    "sample_ms": 10,
    "limits": {"peak_rss_bytes": 4294967296}
  }
}
```

| 指标 | 口径 |
| --- | --- |
| wall_seconds | 从本地启动基准到其退出，单位秒，包含初始化、导入与工作负载。 |
| peak_rss_bytes | 整棵进程树在同一采样时刻的 RSS 之和的最大值，结合操作系统可用的进程高水位。共享页可能在多个进程中计数，短命子进程的重叠峰值可能落在采样间隔内。需要 psutil。 |
| peak_vram_bytes | 对 NVIDIA 设备上的基准计算进程按 PID 归属，取跨设备显存和的采样峰值。需 psutil、nvidia-ml-py、可用的 NVML 和逐进程显存计数。驱动无法提供计数时此次测量报错。 |
| read_bytes、write_bytes | Linux 使用 wait4 的 512 字节块计数，包含基准及其已等待的子进程。页缓存命中可能产生零物理读取。Windows 使用进程 I/O 传输字节，macOS 使用进程磁盘 I/O 字节，子进程按采样期观察到的计数累计。跨操作系统的字节口径不同。 |

Linux 在程序启动后从 procfs 读取各进程的 RSS 高水位。只有 wait4 返回的高水位超过启动器自身的上界时，才用它补充采样结果，以免将 fork 时继承的内存算入基准。

每次本地测量应当由基准进程等待工作进程结束。远程调度器或容器外部的本地客户端只能观察到客户端自己的进程树，应在实际工作节点运行采集。每个采样日志旁的 `.resources.json` 保留原始值。NVIDIA 硬件快照仍可独立启用。

默认沿用系统当前的页缓存。要在 Linux 上观察列裁剪对物理读取的影响，可将输入文件列入配置的 `files`，并设置 `"evict_files": ["cells.parquet"]` 于 `resources` 内。每次计时前，运行器只对这些已冻结的普通文件发出 `POSIX_FADV_DONTNEED` 建议。内核和文件系统决定实际回收量，因此应连同缓存条件报告测得的 `read_bytes`。配置此选项的平台需支持该系统调用。

`limits` 的上限逐个种子验收。超限候选保留测量记录并退出可行集合。基线超限时，第一个可行候选可以成为选中项，此后继续按主目标与噪声规则比较。在最终配对和可选留出数据上重新验收资源上限。

```console
bioopt measure --collect wall_seconds peak_rss_bytes read_bytes write_bytes -- python analysis.py
python autoopt.py --run RUN pareto
python autoopt.py --run RUN start --from A2 --idea "Stream projected columns into bounded batches"
python autoopt.py --run RUN dashboard
```

`pareto` 返回所有通过正确性门禁的候选中位数、超限原因和可行前沿。A 支配 B 的条件是每个成本都不高于 B，且至少一项更低。并列点同时保留。Dashboard 可切换耗时对 RSS、VRAM、读量和写量的二维前沿。CLI 另外返回所有采集维度联合的前沿。每个前沿点都可作为新试验的父提交，交付仍按配置的主目标和配对确认决定。历史记录缺少某项测量时不作零值填充。

经典 Linux 运行器可在基准驱动中执行 `bioopt measure --objective peak_rss_bytes --collect wall_seconds peak_rss_bytes read_bytes -- python analysis.py`，将成功时输出的 JSON 存为该 run 的 `metrics.json`。配置同名 objective，并将其余成本列为 observers 或按需要设置 gates。结果校验可由 `checks.compare` 执行。经典 Dashboard 会从这些命名的成本中绘制耗时与资源的前沿。

### Byte-exact and tolerance-based deployment contracts

Freeze one of the following optional `equivalence` objects in the original config. Existing runs use their original correctness commands and recorded scope.

```json
{"equivalence":{"mode":"exact","outputs":{"counts":["{python}","{spec}/emit_counts.py","{tree}","{seed}"]}}}
```

The frozen emitter writes canonical output bytes to stdout. Use stderr for diagnostics. Register the emitter and its inputs in `files`. Every search seed must match A0 byte for byte. The runner compares both revisions again on each reserved confirmation seed. If the config declares a distinct held-out benchmark, also declare equivalence.heldout_outputs with named emitters for those inputs. Held-out emitters first run during final confirmation. A mismatch rejects the candidate even when its other checks pass. The receipt records SHA-256 per output and seed. The comparison is specific to the measured host and registered outputs.

```json
{"equivalence":{"mode":"tolerant","targets":["deployment-linux"]}}
```

A tolerant contract can also freeze an operating system and CPU architecture for each target. Add `"target_platforms":{"deployment-linux":{"platform":"linux","architecture":"x86_64"}}` within `equivalence`. Supported platform names are `linux`, `win32` and `darwin`. The verifier checks the local runtime before executing either revision. The importer checks the recorded environment again. AMD64 and x86_64 are equivalent names, as are AArch64 and arm64. A named target without a registered platform retains the original distinct-host check.

Put numerical tolerances in the frozen `gate`, `checks` and applicable held-out drivers. Search and paired measurements use the benchmark host. After local confirmation the runner retains a candidate patch until every named deployment passes. To reproduce the selection from its two Git snapshots, run the following commands on the search host, target, and search host in that order. Transfer the package to the target and return the receipt directory with its logs.

```console
python autoopt.py --run original-run export-verification --out transfer --include-inputs
python autoopt.py verify-package --package transfer --target deployment-linux --out verification
python autoopt.py --run original-run accept-verification --receipt verification/verification.json --logs verification
```

The default export contains both complete selected source trees, their tip commits, the Git checkout settings, and digests binding the workload and packed objects. The target reconstructs shallow checkouts with the original commit IDs. Earlier source trees and the search state stay on the search host. To include the frozen config and its listed files, use `--include-inputs` with portable relative file paths. For a separately provisioned workload omit that flag and pass `--config path/to/config.json` on the target. The target recomputes the content hashes before running the workload. Use the same version of the runner and the scientific checks on each machine.

Sites with both checkouts already provisioned can use the manual command on a copy of the run state.

```sh
python autoopt.py --run copied-run verify-deployment --target deployment-linux --config frozen/config.json --baseline-tree base --candidate-tree candidate --out verification
```

The target executes the declared scientific checks, including named held-out cases. Import checks the run identifier, workload digest, commit pair, check names, seed schedule, outcomes and distinct machine fingerprint. New searches require one passing record per scheduled seed and check on each revision. Each record binds stdout and stderr by SHA-256. A failed check records the seeds actually attempted. Passing `--logs` verifies the returned bytes. Historical searches still accept their original receipt format. Linux machine-id, Windows MachineGuid or macOS platform UUID is hashed with the contract digest. Receipts rely on a trusted operator or CI artifact channel. They document correctness on that deployment. Performance claims require measurements there. Reopening archives the receipts with the previous selection. [Cross-platform replay example](../../../examples/bio-gates/README.md#verify-the-selection-on-another-platform)

The English and Chinese reports distinguish exploratory iteration count from reserved confirmation. The hypothetical independent unadjusted family error is `1 − (1 − α)^n`. At 20 independent attempts with α = 0.05 it is 64.15%. Exploratory retention uses median gain and a noise band. The portable confirmation instead spends its single predeclared α on a fresh schedule. A reported bound assumes independent fair signs under the null. Legacy evidence without an identifiable reservation has no recorded allocation.

For an optional review attachment, redirect `python autoopt.py --run RUN review-log` to a JSON file. The record includes commit lineage, measured values, quantitative decisions, formal paired observations, held-out case outcomes and required deployments. It omits free-text notes, raw output and local paths. Portable PR and issue drafts include an expanded disclosure by default. `--compact-disclosure` keeps a one-line provenance footer.
