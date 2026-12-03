# Runner

## Start and score

Run commands from a native Codex session. The runner accepts arrays of arguments. Use a short run path on Windows and keep the run and all frozen files outside the source repository.

~~~powershell
$ao = Join-Path ([Environment]::GetFolderPath('UserProfile')) '.agents\skills\auto-optimize\scripts\autoopt.py'
python -B $ao doctor --gpu
python -B $ao --run $run init --source $repo --config $config
# Standalone mode instead: init --file $file1 --file $file2 --config $config
python -B $ao --run $run baseline
python -B $ao --run $run idea 'Avoid repeated parsing' --category algorithm
python -B $ao --run $run start --idea 'Avoid repeated parsing' --category algorithm
# Edit and commit once in the active trial worktree under $run.
python -B $ao --run $run score
python -B $ao --run $run finish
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

The last benchmark stdout line is UTF-8 JSON. It contains a finite number for the objective and for each configured observation. Exit zero on a successful gate; check all edge cases relevant to the claimed equivalence. Arguments expand {python}, {spec}, {tree} and {seed}. The driver runs in the revision worktree with AUTOOPT_SEED and AUTOOPT_TREE. Use an absolute interpreter path for a different environment. Write logs and generated files outside the tree. Launch commands in the foreground; the timeout targets the direct subprocess. For large data, pin content hashes or an immutable manifest and freeze the manifest.

| Optional key | Behavior |
|---|---|
| observe | Additional numeric JSON fields recorded for each run, for example peak_mb and cold_seconds |
| checks | Names mapped to argument arrays for tests and independent checks, executed before measurement |
| gate_each_seed | Runs the primary gate against each benchmark seed |
| profile | Argv to capture profiling output on A0 and the retained candidate |
| heldout | Separate benchmark argv compared only at finish, with its own results in state.json |
| launcher | Argv prefix for each main and held-out benchmark, for example a cluster allocator executable with its required argument separator |
| monitor_gpu | Capture NVIDIA utilization and memory before measurement; requires nvidia-smi |
| max_hours, max_stages | Elapsed-hour or idea-stage limits for starting new trials |

Define correctness against reference outputs, an independent implementation, or explicit invariants and tolerances. For setup, verify a planted fault is caught before starting search. Include the configured drivers, profiles, tests, and fixture manifests in files. Verify device availability and contention with doctor --gpu on NVIDIA hosts; use your own system commands for other accelerators. Use the launcher only when the allocator actually exists in your environment. The runner keeps measurements sequential and does not schedule or reserve devices by itself.

## Inspect and resume

~~~powershell
python -B $ao --run $run status
python -B $ao --run $run table --status ok --sort best --limit 5
python -B $ao --run $run show A1 --diff
python -B $ao --run $run path --markdown
python -B $ao --run $run dashboard
python -B $ao --run $run dashboard --live
python -B $ao --run $run note 'Short inputs cost more at startup' --kind measurement --id A1
python -B $ao --run $run tokens
python -B $ao --run $run reopen --reason 'Check a new algorithm'
python -B $ao --run $run config --set max_trials=8 --reason 'Extend the agreed budget'
python -B $ao --run $run restore --id A1
python -B $ao --run $run prune
~~~

The dashboard exports a static HTML file or serves changing state on localhost while the command is running. Stop the server with Ctrl+C. Send recipients an export only after checking that intended trial notes and source diffs are shareable. Record exact observed usage with tokens --record <phase> and optional --model, --input, --cached-input and --output. Import exact counts from a Codex CLI JSON event log with tokens --record <phase> --from-jsonl <file> (from codex exec --json). Only completed-turn usage and a deduplication hash are retained. Missing Codex Work counts stay unknown. A reopened search archives previous final evidence. Prune is a preview unless --yes is supplied. Clean rejected worktrees are recoverable via their recorded commits.

The trial noise band is 1.4826 times the parent's median absolute deviation times noise_multiplier. The paired comparison also reports the number of favorable pairs and a two-sided sign-test value. Each seed is measured twice in reverse order. Repeated seeds and a benchmark selected during the search limit formal inference. Treat the sign test as descriptive and inspect the held-out workload and CI separately. Read state.json for machine-readable data and report for Markdown and HTML. Logs and patches are retained under the run.

## Deliver

~~~powershell
python -B $ao --run $run ship --mode patch
python -B $ao --run $run ship --mode branch --branch optimize-parser
python -B $ao --run $run ship --mode copy
python -B $ao --run $run ship --mode pr
python -B $ao --run $run ship --mode issue
python -B $ao --run $run archive
~~~

Use --apply --review <preview digest> to write a reviewed local result. Inspect ship --help and archive --help for output locations and options. The branch route prepares a local branch without checking it out. Copy works for already mapped standalone files and verifies original content; additional file creation or deletion requires manual review and application of the patch. For GitHub, present the intended branch, destination, draft and diff, then post only with the user's authorization. For separate test updates, use a test-only Git branch and independent review. Issue previews use saved reproducible findings, and code delivery requires confirmed paired results.

