---
name: auto-optimize
description: Optimize runtime, peak memory, throughput or output size with reproducible benchmarks, correctness gates and isolated Git worktrees. Start, resume, inspect or deliver a portable optimization run in Codex, Antigravity or Claude Code on Windows, Ubuntu or macOS.
---

# Auto Optimize

Adapted from [Jacob Schreiber's auto-optimize](https://github.com/jmschrei/auto-optimize).
Resolve `scripts/autoopt.py` relative to the **loaded** `SKILL.md`, including for plugin and project installs. Run it with Python 3.9+ and Git. Read `references/runner.md` for commands, benchmark configuration and delivery.

For expression tables, AnnData and VCF, use the companion `bio-gates` skill or the installed `bioopt` command to select and prove a strict gate. Its fixture catalog supplies checksum-pinned inputs. Use `heldout_gate` with `heldout` when the final input has its own expected output.
Match biological bottlenecks in the measured profile to the companion skill's `references/ideas.yaml` and carry the suggested output check into the trial.

For memory or I/O bottlenecks, configure native process measurements, choose the limiting cost as the objective and specify any resource caps. Inspect the feasible Pareto front before choosing the next parent. Try sparse reductions, streaming blocks, memory mapping, Zarr chunk alignment and Arrow column projection where they address the measured cost. Check output equivalence on every candidate.

Use the `model-optimize` skill for grouped deep-learning studies, validation-only architecture and inference selection, and a single sealed test evaluation. For code changes to existing models, its `bioopt model compare` command accepts prediction artifacts from a frozen driver.

1. **Set up.** Identify one workload, measurable objective and direction, output equivalence, dependency and hardware constraints, and budget. Use four trials and five seeded repetitions when unspecified. Ask only for decisions that affect semantics or permissions. Put drivers and fixtures outside the source tree; pass a committed repository or standalone source files. Record baseline commit, environment, fixture provenance, seed behavior and accepted tolerances.
2. **Prove the measurement.** Keep an immutable reference or expected outputs outside the candidate, and prove the gate passes A0 and fails an intentionally wrong output. Profile A0; time the work rather than start-up unless latency is the objective. Use optional independent tests, cold-start or memory observers, or a held-out driver when relevant. Freeze drivers and fixtures using the config file list. Record baseline and review variability before searching. Keep heavy work off the benchmark device while it measures.
3. **Search.** Mine concrete optimization ideas from the profile, log them, and select one idea per trial. The active session owns the state, commits, scoring and decisions. When the client and session permit delegation, give an implementation agent one active worktree, its parent ID, idea, gates, budget and file scope. A single session can perform every step. Use one writer and one benchmark at a time. Preserve behavior and measure with the same working conditions and interpreter. Record failed ideas, discoveries and observed usage.
4. **Evaluate.** Start one candidate, edit the indicated worktree, verify its diff and create exactly one child commit. Score it; keep only gate-passing improvements beyond noise and minimum gain. Use fresh held-out inputs when available. Finish with alternating paired A0–winner measurements. Read `paired.confirmed` and inspect pair sizes, directions, variation and observations before claiming an improvement. Use the report and dashboard to explain trade-offs. A review finding can block delivery even after a statistically favorable comparison.
5. **Deliver.** Prefer a patch plus the run evidence unless the user requests application or publishing. Preview the exact files, branch or GitHub drafts. Use the reviewed delivery digest for local write operations. Use the client's GitHub integration or authenticated GitHub CLI for specifically authorized publishing. Keep test changes distinct from the optimization when the user requests separate delivery. Preview any worktree cleanup and apply it only on explicit authorization.

Use `status` to find the active trial, and `table`, `show`, `path` and `dashboard` to inspect the evidence. Resume incomplete runs from saved state. Use `reopen` with a reason for finished runs, adjust the budget explicitly if needed, and consult the frozen final receipt. A different winner after reopening remains exploratory.


Use a frozen `equivalence` rule for byte-exact output comparisons or tolerance-based deployment. In tolerant mode, collect and import a correctness receipt for each declared target before delivering the selected change. Export a measured decision summary for reviewers with `review-log`. [Runner reference](references/runner.md)
