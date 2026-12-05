"""Measure a local benchmark process tree and compare its resource trade-offs."""

import argparse
import ctypes
import json
import math
import os
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from functools import lru_cache
from pathlib import Path

COSTS = ("wall_seconds", "peak_rss_bytes", "peak_vram_bytes", "read_bytes", "write_bytes")


def configure(spec):
    if "resources" not in spec:
        return
    cfg = spec["resources"]
    if not isinstance(cfg, dict) or cfg.keys() - {"collect", "sample_ms", "limits", "evict_files"}:
        raise ValueError("resources accepts collect, sample_ms, limits and evict_files")
    default = ["wall_seconds", "peak_rss_bytes"]
    if spec["metric"] in COSTS and spec["metric"] not in default:
        default.append(spec["metric"])
    collect = cfg.setdefault("collect", default)
    if (not isinstance(collect, list) or not collect or any(name not in COSTS for name in collect)
            or len(set(collect)) != len(collect)):
        raise ValueError(f"resources.collect must list distinct costs from {COSTS}")
    if "wall_seconds" not in collect:
        collect.insert(0, "wall_seconds")
    if spec["metric"] in COSTS and spec["metric"] not in collect:
        raise ValueError("include the selected resource objective in collect")
    ms = cfg.setdefault("sample_ms", 10)
    if type(ms) is not int or not 1 <= ms <= 1000:
        raise ValueError("sample_ms must be an integer from 1 to 1000")
    limits = cfg.setdefault("limits", {})
    if (not isinstance(limits, dict) or limits.keys() - set(collect)
            or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in limits.values())):
        raise ValueError("resource limits must be nonnegative finite caps on collected costs")
    if spec["metric"] in collect and spec["direction"] != "min":
        raise ValueError("resource objectives must be minimized")
    files = cfg.get("evict_files", [])
    if not isinstance(files, list) or any(not isinstance(f, str) or f not in spec.get("files", []) for f in files):
        raise ValueError("evict_files must name explicitly frozen input files")
    if files and not (hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED")):
        raise ValueError("per-file page-cache advice is unavailable on this system")
    for name in collect:
        if name != spec["metric"] and name not in spec["observe"]:
            spec["observe"].append(name)


def advise_eviction(folder, files):
    for name in files:
        path = Path(folder) / name
        if not path.is_file():
            raise ValueError(f"cache advice requires a regular file: {path}")
        with path.open("rb") as stream:
            os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def violations(metrics, limits):
    return {name: {"max": max(metrics[name]), "limit": cap} for name, cap in limits.items()
            if max(metrics[name]) > cap}


def pareto(rows, settings):
    cfg = settings.get("resources")
    if not cfg:
        return {}
    axes = cfg["collect"]
    points = []
    for row in rows:
        if row.get("status") != "ok" or row.get("gate") != "pass":
            continue
        values = {**row.get("observed", {}), settings["metric"]: row["values"]}
        if any(not values.get(name) for name in axes):
            continue
        costs = {name: statistics.median(values[name]) for name in axes}
        points.append({"id": row["id"], "costs": costs, "violations": violations(values, cfg.get("limits", {}))})
    eligible = [p for p in points if not p["violations"]]

    def front(dims):
        def dominates(a, b):
            pairs = [(a["costs"][k], b["costs"][k]) for k in dims]
            return all(x <= y for x, y in pairs) and any(x < y for x, y in pairs)
        return [b["id"] for b in eligible if not any(dominates(a, b) for a in eligible)]

    return {"axes": axes, "points": points, "front": front(axes),
            "versus_time": {k: front(("wall_seconds", k)) for k in axes if k != "wall_seconds"}}


class GpuMemory:
    def __init__(self, stack):
        import pynvml as nv
        self.nv = nv
        nv.nvmlInit()
        stack.callback(nv.nvmlShutdown)
        self.devices = [nv.nvmlDeviceGetHandleByIndex(i) for i in range(nv.nvmlDeviceGetCount())]
        if not self.devices:
            raise ValueError("no NVIDIA devices available for per-process VRAM measurement")

    def usage(self, pids):
        total = 0
        for dev in self.devices:
            for proc in self.nv.nvmlDeviceGetComputeRunningProcesses(dev):
                if proc.pid in pids:
                    if proc.usedGpuMemory is None or proc.usedGpuMemory >= 2**63:
                        raise ValueError("NVML cannot report per-process VRAM on this device")
                    total += proc.usedGpuMemory
        return total


@lru_cache(maxsize=1)
def mac_reader():
    # Darwin rusage_info_v2: UUID, 16 uint64 accounting fields, disk I/O pair.
    class Usage(ctypes.Structure):
        _fields_ = [("uuid", ctypes.c_ubyte * 16), ("accounting", ctypes.c_uint64 * 16),
                    ("read", ctypes.c_uint64), ("written", ctypes.c_uint64)]
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    return lib.proc_pid_rusage, Usage


def mac_io(pid):
    read, Usage = mac_reader()
    data = Usage()
    if read(pid, 2, ctypes.byref(data)) != 0:
        raise OSError(ctypes.get_errno(), "proc_pid_rusage failed")
    return data.read, data.written


def windows_final(process, sampler, root_key):
    # Popen owns a valid process handle after exit. Includes the last sample's
    # tail and the OS peak working set even for sub-interval benchmarks.
    from ctypes import wintypes as w
    handle = w.HANDLE(int(process._handle))
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    if sampler.io:
        io = (ctypes.c_uint64 * 6)()
        if not kernel.GetProcessIoCounters(handle, ctypes.byref(io)):
            raise ctypes.WinError(ctypes.get_last_error())
        sampler.counters[root_key] = (io[3], io[4])
    if "peak_rss_bytes" in sampler.collect:
        class Memory(ctypes.Structure):
            _fields_ = [("cb", w.DWORD), ("faults", w.DWORD), ("peak", ctypes.c_size_t),
                        ("rest", ctypes.c_size_t * 7)]
        mem = Memory()
        mem.cb = ctypes.sizeof(mem)
        if not kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(mem), mem.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        sampler.peak = max(sampler.peak, mem.peak)


def linux_resident(pid):
    # VmHWM belongs to the current address space, which is replaced by exec.
    # VmRSS measures simultaneous residency when summing a process tree.
    rss = high = 0
    with open(f"/proc/{pid}/status", "rb") as status:
        for line in status:
            if line.startswith(b"VmHWM:"):
                high = int(line.split()[1]) * 1024
            elif line.startswith(b"VmRSS:"):
                rss = int(line.split()[1]) * 1024
                if high:
                    break
    return rss, high


class Sampler:
    def __init__(self, collect, stack):
        self.collect = set(collect)
        self.io = bool(self.collect & {"read_bytes", "write_bytes"})
        self.linux_blocks = sys.platform.startswith("linux") and hasattr(os, "wait4")
        self.ps = None
        if self.collect & {"peak_rss_bytes", "peak_vram_bytes"} or self.io and not self.linux_blocks:
            import psutil
            self.ps = psutil
        self.gpu = None
        if "peak_vram_bytes" in self.collect:
            import pynvml
            try:
                self.gpu = GpuMemory(stack)
            except pynvml.NVMLError as exc:
                raise ValueError(f"NVML per-process VRAM unavailable: {exc}") from exc
        self.peak = self.vram = 0
        self.launcher_peak = 0
        self.counters = {}

    def sample(self, root):
        ps = self.ps
        if ps is None or root is None:
            return
        try:
            procs = [root, *root.children(recursive=True)]
        except ps.NoSuchProcess:
            procs = [root]
        rss = 0
        pids = set()
        for p in procs:
            try:
                with p.oneshot():
                    pids.add(p.pid)
                    if "peak_rss_bytes" in self.collect:
                        if self.linux_blocks:
                            current, high = linux_resident(p.pid)
                        else:
                            mem = p.memory_info()
                            current, high = mem.rss, getattr(mem, "peak_wset", 0)
                        rss += current
                        self.peak = max(self.peak, high)
                    if self.io and not self.linux_blocks:
                        if sys.platform == "darwin":
                            counts = mac_io(p.pid)
                        else:
                            counter = p.io_counters()
                            counts = (counter.read_bytes, counter.write_bytes)
                        if min(counts) < 0:
                            raise ValueError("per-process I/O counters are unavailable")
                        self.counters[p.pid, p.create_time()] = counts
            except (ps.NoSuchProcess, ProcessLookupError, FileNotFoundError):
                continue
            except ps.AccessDenied as exc:
                raise ValueError(f"cannot read resource counters for PID {p.pid}") from exc
        self.peak = max(self.peak, rss)
        if self.gpu:
            try:
                self.vram = max(self.vram, self.gpu.usage(pids))
            except self.gpu.nv.NVMLError as exc:
                raise ValueError(f"NVML per-process VRAM unavailable: {exc}") from exc

    def result(self, seconds, usage):
        if self.io and self.linux_blocks and usage is not None:
            # Linux task I/O accounting expresses these in 512-byte blocks.
            # wait4 includes the benchmark and the descendants it waited for.
            self.counters["wait4"] = (usage.ru_inblock * 512, usage.ru_oublock * 512)
        if self.io and not self.counters:
            raise ValueError("no process I/O counters were available")
        if usage:
            waited_peak = usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
            # Linux wait4 can include the parent's resident footprint copied at fork,
            # even when the exec'd workload uses far less. Only peaks above that
            # bound can supplement post-exec samples unambiguously.
            if not self.linux_blocks or waited_peak > self.launcher_peak:
                self.peak = max(self.peak, waited_peak)
        if "peak_rss_bytes" in self.collect and not self.peak:
            raise ValueError("no resident memory measurement was available")
        values = {"wall_seconds": seconds, "peak_rss_bytes": self.peak, "peak_vram_bytes": self.vram,
                  "read_bytes": sum(v[0] for v in self.counters.values()),
                  "write_bytes": sum(v[1] for v in self.counters.values())}
        return {k: values[k] for k in self.collect}


def measure(argv, cfg, *, cwd, env, timeout, stdout, stderr):
    with ExitStack() as stack:
        sampler = Sampler(cfg["collect"], stack)
        start = time.perf_counter()
        if os.name == "nt":
            from autoopt_windows import start as start_job
            process = start_job(argv, cwd, env, stdout, stderr, stack)
        else:
            process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stdout, stderr=stderr, start_new_session=True)
        if sampler.linux_blocks and "peak_rss_bytes" in sampler.collect:
            import resource
            sampler.launcher_peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        # A blocking waiter timestamps exit independently of the sampling interval.
        done = threading.Event()
        ended = []
        errors = []
        usage = None

        def wait():
            nonlocal usage
            try:
                if hasattr(os, "wait4"):
                    _, status, usage = os.wait4(process.pid, 0)
                    process.returncode = os.waitstatus_to_exitcode(status)
                else:
                    process.wait()
            except OSError as exc:
                errors.append(exc)
            finally:
                ended.append(time.perf_counter())
                done.set()

        waiter = threading.Thread(target=wait, daemon=True)
        try:
            root = None
            root_key = (process.pid, None)
            if sampler.ps:
                try:
                    root = sampler.ps.Process(process.pid)
                    if os.name == "nt":
                        root_key = (root.pid, root.create_time())
                except sampler.ps.NoSuchProcess:
                    root = None
            waiter.start()
            while True:
                sampler.sample(root)
                remaining = timeout - (time.perf_counter() - start)
                if remaining <= 0 and not done.is_set():
                    raise subprocess.TimeoutExpired(argv, timeout)
                if done.wait(min(cfg["sample_ms"] / 1000, max(0, remaining))):
                    break
            if errors:
                raise errors[0]
            if ended[0] - start > timeout:
                raise subprocess.TimeoutExpired(argv, timeout)
            if os.name == "nt":
                windows_final(process, sampler, root_key)
            return process.returncode, sampler.result(ended[0] - start, usage)
        finally:
            if os.name == "posix":
                # The parent may have exited while a worker still holds the process group.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if process.returncode is None:
                if os.name == "nt":
                    process.kill()
                if waiter.ident is not None:
                    waiter.join()
                process.wait()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Measure local wall time, process-tree memory and I/O.")
    parser.add_argument("--collect", nargs="+", choices=COSTS, default=["wall_seconds", "peak_rss_bytes"])
    parser.add_argument("--sample-ms", type=int, default=10)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--objective", choices=COSTS, help="also emit the classic runner's objective field")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd or not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("supply a positive timeout and a command after --")
    spec = {"metric": "wall_seconds", "direction": "min", "observe": [],
            "resources": {"collect": args.collect, "sample_ms": args.sample_ms}}
    try:
        configure(spec)
        if args.objective and args.objective not in spec["resources"]["collect"]:
            raise ValueError("--objective must be collected")
        with tempfile.TemporaryFile() as out:
            rc, costs = measure(cmd, spec["resources"], cwd=None, env=None, timeout=args.timeout,
                                stdout=out, stderr=sys.stderr)
        if rc:
            raise ValueError(f"workload exited with status {rc}")
    except (ImportError, OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.objective:
        costs["objective"] = costs[args.objective]
    print(json.dumps(costs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
