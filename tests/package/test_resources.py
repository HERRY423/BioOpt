import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from conftest import ROOT
SCRIPTS = Path(ROOT)/"skills/auto-optimize/scripts"
sys.path.insert(0, str(SCRIPTS))
import autoopt
import autoopt_control as control
import autoopt_resources as resources


def test_native_measurement_and_child_memory(tmp_path):
    pytest.importorskip("psutil")
    out = tmp_path/"io.bin"
    code = ("import os,sys,time; b=bytearray(24*1024**2); "
            "f=open(sys.argv[1],'wb'); f.write(b[:2*1024**2]); f.flush(); os.fsync(f.fileno()); "
            "f.close(); time.sleep(0.12)")
    parent = "import subprocess,sys; subprocess.run([sys.executable,'-c',sys.argv[1],sys.argv[2]],check=True)"
    cmd = [sys.executable, str(SCRIPTS/"autoopt_resources.py"), "--collect", "peak_rss_bytes", "write_bytes",
           "--sample-ms", "3", "--objective", "peak_rss_bytes", "--", sys.executable, "-c", parent, code, str(out)]
    p = subprocess.run(cmd, check=True, capture_output=True, text=True)
    data = json.loads(p.stdout)
    assert data["objective"] == data["peak_rss_bytes"] >= 24*1024**2
    assert data["wall_seconds"] >= 0.12 and data["write_bytes"] >= 2*1024**2


def test_pareto_includes_non_winners_and_excludes_failed_and_over_budget():
    settings = {"metric": "peak_rss_bytes", "resources": {"collect": ["wall_seconds", "peak_rss_bytes", "read_bytes"],
                                                          "limits": {"peak_rss_bytes": 130}}}
    def row(id_, sec, rss, read, **kwargs):
        return {"id": id_, "status": "ok", "gate": "pass", "values": [rss]*3,
                "observed": {"wall_seconds": [sec]*3, "read_bytes": [read]*3}, **kwargs}
    points = [row("A0", 10, 100, 50), row("A1", 8, 105, 40), row("A2", 12, 120, 60),
              row("A3", 10, 90, 80), row("A4", 7, 140, 10), row("A5", 5, 50, 2, status="error"),
              row("A6", 10, 90, 80)]
    answer = resources.pareto(points, settings)
    assert set(answer["front"]) == {"A0", "A1", "A3", "A6"}
    assert answer["versus_time"]["read_bytes"] == ["A1"]
    assert set(answer["versus_time"]["peak_rss_bytes"]) == {"A1", "A3", "A6"}
    assert "A5" not in [p["id"] for p in answer["points"]]
    assert answer["points"][4]["violations"]["peak_rss_bytes"]["max"] == 140
    assert resources.pareto(points, {"metric": "old"}) == {}


def test_limits_use_worst_repetition_and_paired_baseline_feasibility():
    spec = {"metric": "wall_seconds", "direction": "min", "min_gain_pct": 0, "observe": ["peak_rss_bytes"],
            "resources": {"limits": {"peak_rss_bytes": 100}}}
    rows = [{"seed": i, "baseline": 1, "winner": 2, "observed": {"baseline": {"peak_rss_bytes": 120},
                                                      "winner": {"peak_rss_bytes": 80}}} for i in range(6)]
    assert not control.assess(rows, spec)["confirmed"]  # Legacy choice between two endpoints.
    assert not control.assess(rows, {**spec, "confirmation_basis": "objective"})["confirmed"]
    spec["confirmation_basis"] = "feasibility"
    assert control.assess(rows, spec)["confirmed"]
    rows[-1]["observed"]["winner"]["peak_rss_bytes"] = 101
    assessed = control.assess(rows, spec)
    assert not assessed["confirmed"]
    assert assessed["resource_violations"]["winner"] == {"peak_rss_bytes": {"max":101, "limit":100}}


def test_native_costs_override_driver_and_gate_failure_never_enters_front(tmp_path):
    spec = {"benchmark": ["{python}", "-c", 'print(\'{"value":5,"wall_seconds":-9}\')'],
            "gate":["{python}","-c","pass"], "files":[], "seeds":[1,2,3], "metric":"value",
            "resources":{"collect":["wall_seconds"]}}
    config = tmp_path/"config.json"
    config.write_text(json.dumps(spec))
    parsed = autoopt.read_config(config)
    result = autoopt.invoke("benchmark", config, parsed, tmp_path, 1, tmp_path/"log")
    assert result["value"] == 5 and result["wall_seconds"] > 0
    assert json.loads((tmp_path/"log.resources.json").read_text())["wall_seconds"] == result["wall_seconds"]
    parsed["benchmark"] = ["{python}", "-c", "import time; time.sleep(5)"]
    parsed["timeout_seconds"] = 0.05
    with pytest.raises(autoopt.RunError, match="timeout"):
        autoopt.invoke("benchmark", config, parsed, tmp_path, 1, tmp_path/"slow")


def test_directory_fingerprints_cover_layout_and_payload(tmp_path):
    data = tmp_path/"input"
    data.mkdir()
    (data/"chunk").write_bytes(b"abc")
    initial = autoopt.digest(data)
    (data/"chunk").rename(data/"part")
    renamed = autoopt.digest(data)
    assert renamed != initial
    (data/"part").write_bytes(b"abd")
    assert autoopt.digest(data) != renamed
    (data/"part").write_bytes(b"abc")
    (data/"empty").mkdir()
    assert autoopt.digest(data) != renamed


def test_cache_advice_is_scoped_to_the_frozen_files(tmp_path, monkeypatch):
    file = tmp_path / "input.parquet"
    file.write_bytes(b"input")
    called = []
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)
    monkeypatch.setattr(os, "posix_fadvise", lambda fd, a, b, kind: called.append((os.fstat(fd).st_size, a, b, kind)),
                        raising=False)
    spec = {"resources": {"evict_files": [file.name]}, "metric": "read_bytes", "direction": "min",
            "observe": [], "files": [file.name]}
    resources.configure(spec)
    resources.advise_eviction(tmp_path, spec["resources"]["evict_files"])
    assert called == [(5, 0, 0, 4)]
    spec["resources"]["evict_files"] = ["other-file"]
    with pytest.raises(ValueError, match="frozen"):
        resources.configure(spec)


def test_vram_counts_only_workload_processes_and_rejects_missing_telemetry():
    from types import SimpleNamespace
    gpu = object.__new__(resources.GpuMemory)
    gpu.devices = ["GPU0", "GPU1"]
    stats = {"GPU0":[(2,128),(9,256),(99,2048)], "GPU1":[(9,64)]}
    gpu.nv = SimpleNamespace(nvmlDeviceGetComputeRunningProcesses=lambda d:
                             [SimpleNamespace(pid=p,usedGpuMemory=v) for p,v in stats[d]])
    assert gpu.usage({2,9}) == 448
    stats["GPU1"] = [(9,None)]
    with pytest.raises(ValueError, match="VRAM"):
        gpu.usage({9})


def test_start_from_measured_nonselected_pareto_parent(tmp_path, monkeypatch, capsys):
    pytest.importorskip("psutil")
    src, config, root = tmp_path/"code.py", tmp_path/"config.json", tmp_path/"run"
    src.write_text("import time\nx=bytearray(4*1024**2)\ntime.sleep(0.15)\n")
    spec = {"benchmark":["{python}","{tree}/code.py"], "gate":["{python}","-c","pass"],
            "metric":"peak_rss_bytes","resources":{"collect":["wall_seconds","peak_rss_bytes"]},
            "files":[],"seeds":[11,23,37]}
    config.write_text(json.dumps(spec))
    # This case exercises branch selection. Scheduler load must not decide its fixture's front.
    measured = resources.measure
    def fixed_duration(argv, cfg, **kwargs):
        rc, values = measured(argv, cfg, **kwargs)
        if argv[-1].endswith("code.py"):
            values["wall_seconds"] = 2.0 if kwargs["cwd"].name == "A0" else 1.0
        return rc, values
    monkeypatch.setattr(resources, "measure", fixed_duration)
    def action(*args):
        monkeypatch.setattr(sys, "argv", ["autoopt.py", "--run", str(root), *map(str,args)])
        autoopt.main()
        return json.loads(capsys.readouterr().out)
    def commit(where):
        subprocess.run(["git","-C",str(where),"add","code.py"],check=True)
        subprocess.run(["git","-C",str(where),"-c","user.name=Test","-c","user.email=test@example.invalid",
                        "-c","commit.gpgSign=false","commit","-qm","Change resource trade-off"],check=True)
    action("init","--file",src,"--config",config)
    action("baseline")
    action("start","--idea","Faster at higher RSS")
    (root/"A1/code.py").write_text("import time\nx=bytearray(52*1024**2)\ntime.sleep(0.15)\n")
    commit(root/"A1")
    action("score")
    result = action("pareto")
    assert result["front"] == ["A0","A1"]
    action("start","--from","A1","--idea","Reduce memory on the alternative branch")
    assert (root/"A2/code.py").read_text() == (root/"A1/code.py").read_text()
    (root/"A2/code.py").write_text("import time\nx=bytearray(20*1024**2)\ntime.sleep(0.15)\n")
    commit(root/"A2")
    scored = action("score")
    assert scored["trials"][-1]["parent"] == "A1" and scored["trials"][-1]["compared_to"] == "A0"
    with pytest.raises(autoopt.RunError, match="Pareto front"):
        action("start","--from","unknown","--idea","invalid")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux wait4 can retain pre-exec RSS")
def test_resident_peak_excludes_memory_inherited_from_launcher():
    pytest.importorskip("psutil")
    script = """import os, sys
sys.path.insert(0, sys.argv[1])
import autoopt_resources as res
parent = bytearray(96*1024**2)
child = 'import time; x=bytearray(8*1024**2); time.sleep(0.08)'
with open(os.devnull, 'wb') as log:
    code, result = res.measure([sys.executable, '-c', child],
        {'collect':['peak_rss_bytes'], 'sample_ms':3},
        cwd=None, env=None, timeout=10, stdout=log, stderr=log)
print(code, result['peak_rss_bytes'])
"""
    result = subprocess.run([sys.executable, "-c", script, str(SCRIPTS)], check=True,
                            capture_output=True, text=True)
    rc, observed = map(int, result.stdout.split())
    assert rc == 0 and 8 * 1024**2 <= observed < 80 * 1024**2
