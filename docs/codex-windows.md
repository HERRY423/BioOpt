# Auto Optimize for Codex on Windows

The [Codex skill](../skills/auto-optimize/SKILL.md) runs optimization experiments on native Windows using Python and Git for Windows. Use it to improve a measurable property of an implementation while checking its behavior against a fixed reference. The original Claude Code skill is also available in this fork. [Upstream project](https://github.com/jmschrei/auto-optimize)

## Install the Codex skill

You need Python 3.11 or later and Git on PATH. Run these commands in PowerShell from a clone of this repository:

~~~powershell
$source = (Resolve-Path '.\skills\auto-optimize').Path
python -B (Join-Path $source 'scripts\autoopt.py') doctor
if ($LASTEXITCODE -ne 0) { throw 'Auto Optimize requires Python 3.11+ and Git.' }

$skills = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.agents\skills'
$target = Join-Path $skills 'auto-optimize'
New-Item -ItemType Directory -Path $skills -Force | Out-Null

$parent = Split-Path -Parent $skills
$id = [guid]::NewGuid().ToString('N')
$stage = Join-Path $parent ('.auto-optimize-staging-' + $id)
Copy-Item -LiteralPath $source -Destination $stage -Recurse -ErrorAction Stop

$backup = $null
if (Test-Path -LiteralPath $target) {
    $backups = Join-Path $parent 'auto-optimize-backups'
    New-Item -ItemType Directory -Path $backups -Force | Out-Null
    $backup = Join-Path $backups ('auto-optimize-' + $id)
    Move-Item -LiteralPath $target -Destination $backup -ErrorAction Stop
}

try {
    Move-Item -LiteralPath $stage -Destination $target -ErrorAction Stop
} catch {
    if ($backup -and -not (Test-Path -LiteralPath $target)) {
        Move-Item -LiteralPath $backup -Destination $target -ErrorAction Stop
    }
    throw
}
python -B (Join-Path $target 'scripts\autoopt.py') doctor
~~~

Open a Codex session in the repository you want to optimize and select the `$auto-optimize` skill. You can start with this prompt:

> Use $auto-optimize to speed up the graph construction step. Measure end-to-end runtime on a fixed synthetic workload. Verify the edge list and node degrees against a reference, document any floating-point tolerances, and test a larger held-out workload. Try at most four changes and show the final paired results and patch.

See the [runner reference](../skills/auto-optimize/references/runner.md) for the benchmark configuration, file layout and commands.

## What the port provides

| Area | Codex and Windows support |
| --- | --- |
| Worktrees | The runner snapshots a committed Git HEAD or a set of standalone files and creates detached worktrees for trials. It uses native Windows file locking and Python argument arrays to launch drivers. |
| Search and validation | Codex defines the objective, profiles the baseline and proposes changes. The runner freezes the listed drivers and fixtures, scores one trial at a time and repeats the final comparison in paired runs. Optional checks, secondary metrics and a held-out driver are available. |
| Codex sessions | The active session owns the run and can delegate distinct work when its settings permit. Token accounting can import completed-turn usage from Codex CLI JSONL or record available counts manually. |
| Inspection and recovery | Inspect per-trial logs, diffs and the kept lineage. Export a Markdown report and HTML dashboard, or serve a live dashboard on localhost. Resume or reopen a run from its saved state. |
| Delivery | Review a patch, create a local Git branch, write back eligible standalone files, or draft GitHub issues and pull requests. Publishing a draft requires a separate authorized GitHub action. |
| Hardware | The optional NVIDIA monitor records device snapshots with `nvidia-smi`. A configured launcher can prefix benchmark commands when an external allocator is available. |

## Validation

The port was exercised on native Windows with Python 3.13 and Git for Windows. The checks covered legacy run-state compatibility, rejection of an incorrect candidate, paired confirmation, a larger held-out fixture, recovery, and reviewed local delivery. Live HTTP request handling was tested separately from browser access. GPU telemetry on NVIDIA hardware and GitHub posting were outside these checks.
