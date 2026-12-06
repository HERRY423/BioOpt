"""Read-only run queries and local dashboards for auto-optimize."""

import html
import json
import math
import re
import statistics
import subprocess
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Timer
from autoopt_resources import pareto
from autoopt_files import atomic_write
from autoopt_equivalence import pending
from autoopt_control import delivery_confirmed, evidence_scope, reviewed_record, statistical_summary

A_ID = re.compile(r"A[0-9]+\Z")
COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
FIELDS = (
    "id", "parent", "category", "round", "stage", "title", "status", "median", "std",
    "min", "max", "runs", "vs_parent_pct", "vs_base_pct", "gain", "noise_band",
    "minimum_gain", "keep", "commit",
)
DEFAULT_FIELDS = ("id", "parent", "category", "title", "status", "median", "vs_base_pct", "keep")


def register(sub):
    sub.add_parser("review-log", help="export measured decisions and frozen evidence as JSON")
    sub.add_parser("pareto", help="Show resource medians, limits and nondominated iterations as JSON")
    table = sub.add_parser("table", help="List and filter optimization iterations")
    table.add_argument("--status", action="append", help="Filter by ok, error, discarded, active or pending")
    table.add_argument("--category", action="append", help="Filter by idea category")
    table.add_argument("--round", dest="round_number", type=int, help="Filter by idea round")
    table.add_argument("--sort", choices=("id", "best", "worst"), default="id")
    table.add_argument("--limit", type=int)
    table.add_argument("--fields", default=",".join(DEFAULT_FIELDS), help="Comma-separated: " + ", ".join(FIELDS))
    output_format(table)

    show = sub.add_parser("show", help="Inspect one iteration, its runs and its change")
    show.add_argument("iteration")
    show.add_argument("--json", action="store_true")
    show.add_argument("--diff", action="store_true", help="Include the complete parent diff")

    output_format(sub.add_parser("path", help="Show the kept lineage from A0 to the winner"))
    dashboard = sub.add_parser("dashboard", help="Write a static dashboard or serve the current run locally")
    dashboard.add_argument("--live", action="store_true", help="Serve a dashboard that polls for updates")
    dashboard.add_argument("--port", type=int, default=8765, help="Loopback port for --live (0 selects a free port)")
    dashboard.add_argument("--open", action="store_true", help="Open the dashboard in the default browser")
    report = sub.add_parser("report", help="Write the Markdown report and static dashboard")
    report.add_argument("--lang", choices=("en", "zh"), default="en", help="language of the Markdown report")


def output_format(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--markdown", action="store_true")
    group.add_argument("--json", action="store_true")


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def text(value):
    if value is None:
        return ""
    return f"{value:.7g}" if type(value) is float else str(value)


def md(value):
    return html.escape(text(value), quote=False).replace("|", "&#124;").replace("\r", "").replace("\n", "<br>")


def settings_for(state):
    if isinstance(state.get("settings"), dict):
        return state["settings"]
    config = state.get("config")
    if config:
        try:
            with Path(config).open(encoding="utf-8-sig") as stream:
                spec = json.load(stream)
            return {key: spec[key] for key in (
                "metric", "direction", "min_gain_pct", "noise_multiplier", "max_trials", "observe", "resources"
            ) if key in spec}
        except (OSError, ValueError, TypeError):
            pass
    return {}


def pct(value, reference):
    if number(value) and number(reference) and reference:
        result = (value - reference) / abs(reference) * 100
        return result if number(result) else None
    return None


def iteration_rows(state):
    entries = [state["baseline"], *state.get("trials", [])]
    if state.get("active"):
        entries.append(state["active"])
    rows = []
    by_id = {}
    for entry in entries:
        row = dict(entry)
        iteration_id = row["id"]
        if "stage" in row:
            row.setdefault("round", row["stage"])
        notes = [item for item in state.get("notes", []) if item.get("id") == iteration_id]
        if notes:
            row["notes"] = notes
        row.setdefault("title", row.get("idea") or ("Baseline" if iteration_id == "A0" else iteration_id))
        values = row.get("values") or []
        measured = [value for value in values if number(value)]
        if measured:
            row.setdefault("median", statistics.median(measured))
            row.update({"std": statistics.pstdev(measured), "min": min(measured), "max": max(measured)})
            row.setdefault("gate", "pass")
        if state.get("active") and iteration_id == state["active"]["id"]:
            status = "active"
        elif row.get("error"):
            status = "error"
        elif "discard_reason" in row:
            status = "discarded"
        elif measured:
            status = "ok"
        else:
            status = "pending"
        row["status"] = row.get("status") or status
        row["runs"] = len(measured)
        row["keep"] = "pass" if row.get("kept") else "fail" if row.get("kept") is False else None
        parent = by_id.get(row.get("parent"), {})
        baseline = by_id.get("A0", row)
        row["vs_parent_pct"] = pct(row.get("median"), row.get("parent_median", parent.get("median")))
        row["vs_base_pct"] = pct(row.get("median"), baseline.get("median"))
        rows.append(row)
        by_id[iteration_id] = row
    return rows


def lineage(rows, winner):
    by_id = {row["id"]: row for row in rows}
    chain = []
    visited = set()
    while winner in by_id and winner not in visited:
        current = by_id[winner]
        chain.append(current)
        visited.add(winner)
        winner = current.get("parent")
    return list(reversed(chain))


def result_status(state):
    if state.get("finished"):
        return "Finished"
    if state.get("active"):
        return f"{state['active']['id']} active"
    return "Ready for an iteration" if state["baseline"].get("values") else "Waiting for baseline"


def frontier(rows, direction):
    comparable = [row for row in rows if row.get("status") == "ok" and number(row.get("median"))]
    sorter = max if direction == "max" else min
    return sorter(comparable, key=lambda row: row["median"], default={})


def query_rows(args, rows, settings):
    fields = tuple(field.strip() for field in args.fields.split(","))
    invalid = set(fields) - set(FIELDS)
    if invalid:
        raise ValueError("Unknown table fields: " + ", ".join(sorted(invalid)))
    if args.limit is not None and args.limit < 0:
        raise ValueError("--limit must be nonnegative.")
    if args.status:
        statuses = {part.strip().casefold() for item in args.status for part in item.split(",")}
        rows = [row for row in rows if row["status"].casefold() in statuses]
    if args.category:
        categories = {part.strip().casefold() for item in args.category for part in item.split(",")}
        rows = [row for row in rows if text(row.get("category")).casefold() in categories]
    if args.round_number is not None:
        rows = [row for row in rows if row.get("round") == args.round_number]
    if args.sort != "id":
        descending = (settings.get("direction") == "max") == (args.sort == "best")
        measured = [row for row in rows if number(row.get("median"))]
        measured.sort(key=lambda row: row["median"], reverse=descending)
        rows = measured + [row for row in rows if not number(row.get("median"))]
    return fields, rows[:args.limit]


def render_table(rows, fields, markdown=False):
    if markdown:
        lines = ["| " + " | ".join(fields) + " |", "| " + " | ".join("---" for _ in fields) + " |"]
        lines.extend("| " + " | ".join(md(row.get(field)) for field in fields) + " |" for row in rows)
        return "\n".join(lines)
    values = [[text(row.get(field)).replace("\r", " ").replace("\n", " ") for field in fields] for row in rows]
    widths = [max(map(len, column)) for column in zip(fields, *values)]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()
        for row in (fields, ["-" * width for width in widths], *values)
    )


def git_change(run, row, by_id, *, patch):
    parent = by_id.get(row.get("parent"), {})
    before = text(parent.get("commit"))
    after = text(row.get("commit"))
    store = run / "repo"
    if not (store.is_dir() and COMMIT.fullmatch(before) and COMMIT.fullmatch(after)):
        return ""
    view = "--patch" if patch else "--stat"
    try:
        result = subprocess.run(
            ["git", "-c", "core.longpaths=true", "-C", str(store), "diff",
             "--no-ext-diff", "--no-textconv", view, before, after, "--"],
            capture_output=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode:
        return ""
    limit = 500_000
    formatted = result.stdout[:limit].decode("utf-8", errors="replace").rstrip()
    if len(result.stdout) > limit:
        formatted += "\n[Change preview truncated]"
    return formatted


def notes_for(run, row):
    entry_id = text(row.get("id"))
    if not A_ID.fullmatch(entry_id):
        return ""
    paths = (run / "logs" / entry_id / "notes.md", run / "iterations" / entry_id / "notes.md")
    for path in paths:
        try:
            with path.open(encoding="utf-8-sig", errors="replace") as stream:
                return stream.read(100001)[:100000]
        except OSError:
            pass
    return ""


def details_for(run, row, by_id, *, patch):
    details = dict(row)
    notes = notes_for(run, row)
    if notes:
        details["written_notes"] = notes
    stat = git_change(run, row, by_id, patch=False)
    if stat:
        details["change"] = stat
    if patch:
        diff = git_change(run, row, by_id, patch=True)
        if diff:
            details["diff"] = diff
    return details


def describe(details, settings):
    title = f"{details['id']}  {details['title']}"
    lines = [title]
    for key, label in (
        ("category", "category"), ("round", "round"), ("parent", "parent"),
        ("commit", "commit"), ("status", "status"), ("median", settings.get("metric") or "median"),
        ("std", "standard deviation"), ("min", "minimum"), ("max", "maximum"),
        ("vs_parent_pct", "vs parent (%)"), ("vs_base_pct", "vs A0 (%)"), ("gain", "gain"),
        ("noise_band", "noise band"), ("minimum_gain", "minimum gain"), ("keep", "keep"),
        ("gate", "gate"), ("gates", "gates"), ("profile", "profile"), ("discard_reason", "reason"),
        ("error", "error"), ("values", "samples"), ("observed", "observers"), ("notes", "notes"),
        ("change", "change"), ("written_notes", "written notes"), ("diff", "diff"),
    ):
        value = details.get(key)
        if value is not None:
            formatted = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else text(value)
            lines.append(f"{label:20} {formatted}")
    return "\n".join(lines)


def write_text(path, contents):
    atomic_write(path, contents.encode("utf-8"))


def final_markdown(run, state, rows, settings):
    winner = state.get("winner", "A0")
    chain = lineage(rows, winner)
    winning = chain[-1] if chain else {}
    base = rows[0]
    best = frontier(rows, settings.get("direction"))
    lines = [
        f"# Optimization report · {md(run.name)}", "",
        f"- Status **{md(result_status(state))}**",
        f"- Objective **{md(settings.get('metric') or 'recorded metric')}** ({md(settings.get('direction', 'min'))})",
        f"- Selected iteration **{md(winner)}**",
        f"- Baseline median **{md(base.get('median')) or 'pending'}** · selected median **{md(winning.get('median')) or 'pending'}**",
    ]
    if winning.get("vs_base_pct") is not None:
        lines.append(f"- Change versus A0 **{winning['vs_base_pct']:+.4g}%**")
    if best and best["id"] != winner:
        lines.append(f"- Best measured median **{md(best['id'])}** ({md(best['median'])})")
    lines.extend(["", "## Paired validation", ""])
    paired = reviewed_record(state.get("paired"), settings)
    if paired:
        lines.extend(markdown_pair(paired))
    elif not state.get("finished"):
        lines.append("Paired validation is pending.")
    elif winner == "A0":
        lines.append("A0 remained the selected iteration.")
    else:
        lines.append("This run has no paired validation record.")

    if state.get("heldout"):
        lines.extend(["", "## Held-out validation", "", *markdown_pair(reviewed_record(state["heldout"], settings))])

    tradeoffs = pareto(rows, settings)
    if tradeoffs:
        fields = ["id", *tradeoffs["axes"], "eligible", "pareto"]
        points = [{"id": p["id"], **p["costs"], "eligible": not p["violations"],
                   "pareto": p["id"] in tradeoffs["front"]} for p in tradeoffs["points"]]
        lines.extend(["", "## Resource trade-offs", "", render_table(points, fields, markdown=True)])

    hardware = state.get("hardware")
    if hardware:
        lines.extend(["", "## Hardware snapshots", ""])
        lines.extend(markdown_hardware(hardware))

    lines.extend([
        "", "## Selected lineage", "",
        render_table(chain, ("id", "parent", "category", "title", "median", "vs_base_pct"), markdown=True),
        "", "## Iterations", "",
        render_table(rows, DEFAULT_FIELDS, markdown=True),
    ])
    for row in rows:
        detail = row.get("error") or row.get("discard_reason")
        if detail:
            lines.append(f"\n- **{md(row['id'])}** {md(detail)}")
        if row.get("observed"):
            lines.extend(["", f"### {md(row['id'])} observers", ""])
            lines.extend(markdown_records(row["observed"]))
    for key, title in (("ideas", "Ideas"), ("notes", "Run notes"), ("changes", "Run changes"),
                       ("usage", "Recorded agent usage")):
        if state.get(key):
            lines.extend(["", "## " + title, ""])
            lines.extend(markdown_records(state[key]))
    artifacts = ["[Dashboard](dashboard.html)", "[Run state](../state.json)"]
    if (run / "winner.patch").is_file() and delivery_confirmed(state):
        artifacts.append("[Winner patch](../winner.patch)")
    if (run / "candidate.patch").is_file() and not delivery_confirmed(state):
        artifacts.append("[Candidate patch](../candidate.patch)")
    lines.extend(["", "## Evidence and scope", "", *("- " + line for line in evidence_scope(state))])
    lines.extend(["", "## Artifacts", "", *("- " + link for link in artifacts), ""])
    return "\n".join(lines)


def markdown_pair(paired):
    lines = []
    confirmed = paired.get("confirmed")
    if confirmed is not None:
        lines.append(f"- Confirmation **{'passed' if confirmed else 'failed'}**")
    if paired.get("baseline_median") is not None and paired.get("winner_median") is not None:
        lines.append(f"- A0 median **{md(paired['baseline_median'])}** · selected median **{md(paired['winner_median'])}**")
    if paired.get("median_paired_gain") is not None:
        lines.append(f"- Median paired gain **{md(paired['median_paired_gain'])}**")
    rows = paired.get("runs") or []
    if paired.get("pairs_favoring_winner") is not None:
        lines.append(f"- Pairs favoring selection **{md(paired['pairs_favoring_winner'])} / {paired.get('independent_seeds', len(rows))}**")
    if paired.get("p_value") is not None:
        lines.append(f"- Paired sign-test p-value **{md(paired['p_value'])}**")
    if "alpha" in paired and "independent_seeds" in paired:
        side = "one-sided" if paired.get("minimum_effect") else "two-sided"
        lines.append(f"- Independent seeds **{paired['independent_seeds']}**, {side} alpha **{paired['alpha']}**")
    if paired.get("minimum_effect"):
        effect = paired["minimum_effect"]
        lines.append(f"- Seeds exceeding the {md(effect['min_gain_pct'])}% floor "
                     f"**{effect['pairs_above_minimum']}/{paired['independent_seeds']}**")
        lower = effect["lower_excess_bound"]
        lines.append(f"- {effect['confidence']:.1%} lower bound on median excess gain (objective units) "
                     f"**{md(lower) if lower is not None else 'unbounded below'}**")
    if paired.get("basis") == "feasibility" and "feasibility_p_value" in paired:
        lines.append(f"- Feasibility sign-test p-value **{md(paired['feasibility_p_value'])}**")
    if paired.get("error"):
        lines.append(f"- Error {md(paired['error'])}")
    if rows:
        lines.extend(["", render_table(rows, ("seed", "pass", "baseline", "winner"), markdown=True)])
    if paired.get("observed"):
        lines.extend(["", "Paired observer measurements", "", *markdown_records(paired["observed"])])
    return lines


def markdown_hardware(hardware):
    lines = []
    fields = ("Index", "GPU", "Utilization (%)", "Memory used (MiB)", "Total memory (MiB)")
    for snapshot in hardware:
        lines.extend([
            "### " + md(text(snapshot.get("phase") or "Sample").capitalize()),
            "",
            f"- Platform **{md(snapshot.get('platform')) or 'unknown'}**",
            f"- Logical CPUs **{md(snapshot.get('cpu_count')) or 'unknown'}**",
        ])
        gpu = snapshot.get("gpu")
        if isinstance(gpu, list) and gpu:
            keys = ("index", "name", "utilization_pct", "memory_used_mib", "memory_total_mib")
            rows = [{column: device.get(key) for column, key in zip(fields, keys)} for device in gpu]
            lines.extend(["", render_table(rows, fields, markdown=True)])
        elif isinstance(gpu, str) and gpu:
            lines.append(f"- GPU metrics {md(gpu)}")
        else:
            lines.append("- GPU metrics unavailable.")
        lines.append("")
    return lines


def markdown_records(value):
    records = value if isinstance(value, list) else [value]
    return ["- " + md(json.dumps(record, ensure_ascii=False)) for record in records]


def redact(data, run):
    locations = {str(Path.home()): "~", run.as_posix(): ".", str(run): ".", Path.home().as_posix(): "~"}
    locations.pop("", None)
    if not locations:
        return data
    pattern = re.compile(
        "|".join(re.escape(location) for location in sorted(locations, key=len, reverse=True)),
        re.IGNORECASE,
    )
    aliases = {location.casefold(): replacement for location, replacement in locations.items()}

    def mask(value):
        if isinstance(value, dict):
            return {key: mask(item) for key, item in value.items()}
        if isinstance(value, list):
            return [mask(item) for item in value]
        if isinstance(value, str):
            return pattern.sub(lambda match: aliases[match[0].casefold()], value)
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value

    return mask(data)


def dashboard_data(run, state, *, embed_diffs):
    rows = iteration_rows(state)
    by_id = {row["id"]: row for row in rows}
    settings = settings_for(state)
    winner = state.get("winner", "A0")
    return redact({
        "name": run.name,
        "status": result_status(state),
        "settings": settings,
        "winner": winner,
        "frontier": frontier(rows, settings.get("direction")).get("id"),
        "pareto": pareto(rows, settings),
        "path": [row["id"] for row in lineage(rows, winner)],
        "paired": reviewed_record(state.get("paired"), settings),
        "heldout": reviewed_record(state.get("heldout"), settings),
        "statistical_design": statistical_summary(state),
        "evidence": [fact.replace("`", "") for fact in evidence_scope(state)] if state.get("finished") else [],
        "hardware": state.get("hardware", []),
        "ideas": state.get("ideas", []),
        "notes": [item for item in state.get("notes", []) if not item.get("id")],
        "changes": state.get("changes", []),
        "usage": state.get("usage", []),
        "rows": [details_for(run, row, by_id, patch=True) for row in rows] if embed_diffs else rows,
    }, run)


def html_page(run, state, *, live=False):
    data = dashboard_data(run, state, embed_diffs=not live)
    payload = json.dumps(data, ensure_ascii=True, allow_nan=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return DASHBOARD.replace("{LIVE}", "true" if live else "false").replace("{RUN_DATA}", payload)


def chinese_report(run, state, rows, settings):
    winner = state.get("winner", "A0")
    lines = [f"# 优化实验报告 · {md(run.name)}", "", f"主目标 `{md(settings.get('metric'))}`，"
             f"优化方向 `{md(settings.get('direction'))}`，选中迭代 **{md(winner)}**。", "",
             "## 配对确认", ""]
    for key, title in (("paired", "确认数据"), ("heldout", "留出数据")):
        result = reviewed_record(state.get(key), settings)
        if not result:
            continue
        verdict = "通过" if result["confirmed"] else "未通过"
        endpoint = "超过最低收益的单侧符号检验" if result.get("minimum_effect") else "主目标双侧符号检验"
        lines += [f"### {title}", "", f"结论 **{verdict}**，独立种子 {md(result.get('independent_seeds'))} 个，"
                  f"{endpoint} p = {md(result.get('p_value'))}，α = {md(result.get('alpha'))}。",
                  f"基线中位数 {md(result.get('baseline_median'))}，候选中位数 {md(result.get('winner_median'))}。"]
        if result.get("minimum_effect"):
            effect = result["minimum_effect"]
            lower = effect["lower_excess_bound"]
            bound = md(lower) if lower is not None else "无有限下界"
            lines.append(f"{effect['pairs_above_minimum']}/{result['independent_seeds']} 个种子的收益严格超过 "
                         f"{md(effect['min_gain_pct'])}%，超额收益中位数的 {effect['confidence']:.1%} 单侧下界为 "
                         f"{bound}（主目标单位）。")
        if result.get("basis") == "feasibility":
            lines.append(f"以资源上限达标为确认依据，配对检验 p = {md(result['feasibility_p_value'])}。")
        if result.get("runs"):
            lines += ["", render_table(result["runs"], ("seed", "baseline", "winner"), markdown=True)]
        if result.get("observed"):
            lines += ["", "配对资源观测", "", *markdown_records(result["observed"])]
        if result.get("error"):
            lines.append(md(result["error"]))
    lines += ["", "## 验证范围", "", f"BioOpt 在 AI 辅助优化流程中生成本记录。搜索评估了 {len(state.get('trials', []))} 个候选。",
              "目标部署环境的正确性可通过 verify-deployment 单独复核。"]
    stats = statistical_summary(state)
    lines.append(f"假设每个候选都独立做一次未经校正的检验，α = {stats['nominal_alpha']:g} 时，至少一次误报的理论概率为 "
                 f"{stats['hypothetical_independent_uncorrected_fwer']:.2%}。实际候选筛选使用中位数与噪声带。")
    if stats["allocated_fwer_upper_bound"] is not None:
        lines.append(f"在独立公平配对符号的假设下，本次正式确认的家族误报率上界为 {stats['allocated_fwer_upper_bound']:.2%}。")
    rule = settings.get("equivalence", {})
    if rule.get("mode") == "tolerant":
        lines.append("容差模式要求的目标环境为 " + "、".join(rule["targets"]) + "。待验证环境为 "
                     + ("、".join(pending(state)) or "无") + "。")
    elif rule.get("mode") == "exact":
        lines.append("本机逐字节检查的输出为 " + "、".join(rule["outputs"]) + "。")
    if state.get("finished") and winner != "A0":
        lines.append("交付判定为" + ("当前工作负载已确认。" if delivery_confirmed(state) else "探索性候选。"))
    if state.get("contract_sha256"):
        lines.append(f"冻结工作负载的 SHA-256 为 `{state['contract_sha256']}`。")
    if state.get("confirmation", {}).get("status") == "spent":
        lines.append("本次搜索的独立确认机会已用完，当前候选只有探索性证据。")
    if not state.get("heldout"):
        lines.append("本次没有留出数据上的配对计时结果。")
    for name in settings.get("heldout_checks", []):
        case = state.get("heldout_checks", {}).get(name, {})
        lines.append(f"- 留出案例 `{name}`，基线 {case.get('baseline', '未记录')}，候选 {case.get('winner', '未记录')}。")
    lines += ["", "## 迭代记录", "", render_table(rows, DEFAULT_FIELDS, markdown=True)]
    archive = pareto(rows, settings)
    if archive:
        lines += ["", "## 资源帕累托前沿", "", "可行前沿为 " + "、".join(archive["front"]) + "。",
                  "", render_table([{"id": p["id"], **p["costs"], "超限": p["violations"]} for p in archive["points"]],
                                   ("id", *archive["axes"], "超限"), markdown=True)]
    for key, title in (("hardware", "硬件"), ("ideas", "候选思路"), ("notes", "实验备注"),
                       ("changes", "配置变动"), ("usage", "用量")):
        if state.get(key):
            lines += ["", "## " + title, "", *markdown_records(state[key])]
    lines += ["", "[交互仪表盘](dashboard.html) · [完整实验记录](../state.json)", ""]
    return "\n".join(lines)


def write_final(run, state, lang="en"):
    output = run / "final"
    report = output / ("final-report.zh.md" if lang == "zh" else "final-report.md")
    dashboard = output / "dashboard.html"
    settings = settings_for(state)
    rows = iteration_rows(state)
    renderer = chinese_report if lang == "zh" else final_markdown
    write_text(report, renderer(run, state, rows, settings))
    write_text(dashboard, html_page(run, state))
    return report, dashboard


def serve(run, state, port, open_browser):
    if not 0 <= port <= 65535:
        raise ValueError("--port must be between 0 and 65535.")

    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(400)
                return
            if self.path == "/":
                self.respond(html_page(run, state, live=True), "text/html")
                return
            if self.path != "/data.json" and not re.fullmatch(r"/iteration/A[0-9]+\.json", self.path):
                self.send_error(404)
                return
            try:
                with (run / "state.json").open(encoding="utf-8-sig") as stream:
                    latest = json.load(stream)
                if self.path == "/data.json":
                    data = dashboard_data(run, latest, embed_diffs=False)
                else:
                    iteration_id = self.path.removeprefix("/iteration/").removesuffix(".json")
                    by_id = {row["id"]: row for row in iteration_rows(latest)}
                    if iteration_id not in by_id:
                        self.send_error(404)
                        return
                    data = redact(details_for(run, by_id[iteration_id], by_id, patch=True), run)
                self.respond(json.dumps(data, ensure_ascii=True, allow_nan=False), "application/json")
            except (OSError, ValueError):
                self.send_error(503, "Run data temporarily unavailable")

        def respond(self, body, content_type):
            body = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", port), DashboardHandler) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"{url}\nPress Ctrl+C to stop the dashboard.", flush=True)
        if open_browser:
            opener = Timer(0.2, webbrowser.open, args=(url,))
            opener.daemon = True
            opener.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def print_text(value):
    try:
        print(value)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "utf-8"
        print(str(value).encode(encoding, errors="backslashreplace").decode(encoding))


def review_log(state):
    """Export quantitative decisions without free-text ideas, notes, paths or raw gate output."""
    decisions = []
    for trial in state.get("trials", []):
        if trial.get("error"):
            outcome = "measurement or correctness check failed"
        elif "discard_reason" in trial:
            outcome = "discarded before scoring"
        elif trial.get("violations"):
            outcome = "resource limit exceeded"
        else:
            outcome = "retained" if trial["kept"] else "gain criterion unmet"
        fields = ("id", "parent", "commit", "compared_to", "values", "median", "gain", "noise_band", "minimum_gain")
        decisions.append({**{k: trial[k] for k in fields if k in trial}, "decision": outcome})
    settings = state.get("settings", {})
    confirmations = {}
    for name in ("paired", "heldout"):
        if state.get(name):
            measured = reviewed_record(state[name], settings)
            confirmations[name] = {k: measured[k] for k in ("confirmed", "basis", "p_value", "feasibility_p_value", "alpha")
                                   if k in measured}
    return {"disclosure": "BioOpt generated this record for an AI-assisted optimization workflow.",
            "contract_sha256": state.get("contract_sha256"), "metric": settings.get("metric"),
            "direction": settings.get("direction"), "baseline": {k: state["baseline"].get(k) for k in ("id", "commit", "values")},
            "decisions": decisions, "winner": state["winner"], "finished": state.get("finished", False),
            "delivery_confirmed": bool(state.get("finished") and delivery_confirmed(state)),
            "statistical_design": statistical_summary(state),
            "reservation_status": (state.get("confirmation") or {}).get("status"), "confirmations": confirmations,
            "confirmation_seeds": settings.get("confirmation_seeds"),
            "paired": (state.get("paired") or {}).get("runs", []), "heldout": (state.get("heldout") or {}).get("runs", []),
            "heldout_checks": state.get("heldout_checks", {}),
            "equivalence": settings.get("equivalence"), "pending_targets": pending(state)}


def handle(args, run, state):
    action = args.action
    if action == "review-log":
        print_text(json.dumps(review_log(state), indent=2, ensure_ascii=True))
        return
    if action == "pareto":
        print(json.dumps(pareto(iteration_rows(state), settings_for(state)), indent=2))
        return
    if action == "report":
        for path in write_final(run, state, args.lang):
            print_text(path)
        return
    if action == "dashboard":
        if args.live:
            serve(run, state, args.port, args.open)
        else:
            path = run / "final" / "dashboard.html"
            write_text(path, html_page(run, state))
            print_text(path)
            if args.open:
                webbrowser.open(path.as_uri())
        return

    rows = iteration_rows(state)
    settings = settings_for(state)
    if action == "show":
        by_id = {row["id"]: row for row in rows}
        iteration_id = args.iteration.upper()
        if iteration_id not in by_id:
            raise ValueError(f"Unknown iteration {iteration_id}.")
        details = details_for(run, by_id[iteration_id], by_id, patch=args.diff)
        print_text(json.dumps(details, indent=2, ensure_ascii=True) if args.json else describe(details, settings))
        return
    if action == "table":
        fields, rows = query_rows(args, rows, settings)
    else:
        fields = ("id", "parent", "category", "title", "median", "gain", "vs_base_pct", "commit")
        rows = lineage(rows, state.get("winner", "A0"))
    if args.json:
        selected = [{field: row.get(field) for field in fields} for row in rows]
        print(json.dumps(selected, indent=2, ensure_ascii=True))
    else:
        print_text(render_table(rows, fields, markdown=args.markdown))


DASHBOARD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Optimization run</title>
<style>
:root { font-family: "Segoe UI", system-ui, sans-serif; color: #18253a; background: #f2f5f9;
  --muted: #52627a; --line: #dce3ec; --accent: #225dcc; --green: #007756; }
* { box-sizing: border-box; }
body { margin: 0; }
header { background: #152944; color: #fff; padding: 2rem max(1rem, calc((100vw - 1160px)/2)); }
h1 { margin: .45rem 0; overflow-wrap:anywhere; font-size: clamp(1.7rem, 5vw, 3rem); }
h2 { font-size: 1.1rem; margin: 0 0 .85rem; }
h3 { font-size: 1rem; }
p { color: var(--muted); }
header p { color: #c3d1e4; margin: .4rem 0 0; }
header small { color: #d4e1f2; }
main { max-width: 1200px; margin: 0 auto; padding: 1rem 1rem 2rem; }
section, .summary > div { background: #fff; border: 1px solid var(--line); border-radius: .65rem; padding: 1rem; margin: 0 0 1rem; }
.summary { display: grid; grid-template-columns: repeat(4, minmax(0,1fr)); gap: .8rem; }
.summary span { display: block; color: var(--muted); font-size: .85rem; }
.summary strong { display: block; margin-top: .4rem; overflow-wrap: anywhere; }
.head { display: flex; justify-content: space-between; gap: .75rem; flex-wrap: wrap; align-items: baseline; }
.chart { display: block; width: 100%; min-height: 200px; }
.point { cursor: pointer; stroke: #fff; stroke-width: 1.5; }
.point.selected, .point:focus { stroke: #152944; stroke-width: 3; }
.legend { display: flex; flex-wrap: wrap; gap: .45rem .95rem; padding: 0; list-style: none; color: var(--muted); font-size: .82rem; }
.key { display: inline-block; vertical-align: middle; width: .7em; height: .7em; margin-right: .3em; border-radius: 100%; }
.frontier { border-radius: 0; width: 1.1em; height: .18em; background: #a24888; }
.split { display: grid; grid-template-columns: minmax(13rem, 1fr) minmax(0, 3fr); gap: .8rem; }
.controls { display: flex; flex-wrap: wrap; align-items: center; gap: .7rem; margin: 0 0 .7rem; }
button, select { font: inherit; color: inherit; }
button { background: #fff; border: 1px solid var(--line); border-radius: .3rem; padding: .3rem .5rem; cursor:pointer; }
button[aria-pressed="true"] { background: #e8f0ff; border-color: var(--accent); color: #17489f; }
button:focus-visible, select:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.tree { list-style:none; margin: 0; padding: 0; }
.tree li { margin-bottom: .35rem; }
.tree p { margin: 0 .2rem; font-size: .72rem; display: inline-block; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; text-align: left; font-size: .88rem; }
th, td { border-bottom: 1px solid var(--line); padding: .45rem .55rem; vertical-align: top; }
th { color: var(--muted); white-space: nowrap; }
tr:last-child td { border-bottom: 0; }
details { padding: .45rem 0; border-top: 1px solid var(--line); }
summary { cursor: pointer; }
pre { overflow: auto; padding: .7rem; background: #f4f7fb; border-radius: .35rem; max-height: 28rem; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: .35rem .7rem; font-size: .89rem; }
dt { color: var(--muted); }
dd { margin: 0; overflow-wrap: anywhere; }
[hidden] { display: none; }
@media (max-width: 700px) { .summary {grid-template-columns: repeat(2, minmax(0,1fr)); } .split { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<header>
  <small>Auto-optimize</small>
  <h1 id="run-name">Optimization run</h1>
  <p id="run-status"></p>
</header>
<main>
  <div class="summary" id="summary"></div>
  <section>
    <div class="head">
      <h2>Objective by iteration</h2>
      <label><input type="checkbox" id="log"> Log scale</label>
    </div>
    <div id="chart"></div>
    <ul class="legend" id="legend"></ul>
  </section>
  <section id="resource-panel" hidden>
    <div class="head"><h2>Runtime and resource trade-offs</h2>
      <label>Resource <select id="resource-axis"></select></label></div>
    <div id="resource-plot"></div><div class="table-wrap" id="resource-table"></div>
  </section>
  <div class="split">
    <section><h2>Search tree</h2><ul class="tree" id="tree"></ul></section>
    <section><h2>Iteration details</h2><div id="detail" aria-live="polite"></div></section>
  </div>
  <section>
    <h2>Iterations</h2>
    <div class="controls">
      <label>Status <select id="status"><option value="">All</option></select></label>
      <label>Category <select id="category"><option value="">All</option></select></label>
    </div>
    <div class="table-wrap" id="table"></div>
  </section>
  <section id="evidence" hidden></section>
  <section id="paired" hidden></section>
  <section id="heldout" hidden></section>
  <section id="hardware" hidden></section>
  <section id="ideas" hidden></section>
  <section id="notes" hidden></section>
  <section id="changes" hidden></section>
  <section id="usage" hidden></section>
  <noscript>Enable JavaScript to inspect this dashboard.</noscript>
</main>
<script id="run-data" type="application/json">{RUN_DATA}</script>
<script>
"use strict";
const live = {LIVE};
let data = JSON.parse(document.getElementById("run-data").textContent);
let selected = data.winner;
let ticket = 0;
let online = true;
const categories = ["#225dcc", "#007756", "#ab521c", "#6c49a6", "#0e6b7b", "#ad335f", "#58632e"];
const byId = id => document.getElementById(id);
const hasNumber = value => typeof value === "number" && Number.isFinite(value);
const format = value => value === null || value === undefined ? "–" :
  hasNumber(value) ? (value === 0 ? "0" : Number(value.toPrecision(6)).toString()) :
  typeof value === "object" ? JSON.stringify(value) : String(value);
const percent = value => hasNumber(value) ? (value > 0 ? "+" : "") + format(value) + "%" : "–";
const rowFor = id => data.rows.find(row => row.id === id);
const groupFor = row => row.category || (row.id === "A0" ? "Baseline" : "Uncategorized");
const svgNamespace = "http://www.w3.org/2000/svg";

function node(tag, value) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  return element;
}
function svg(tag, attributes, value) {
  const element = document.createElementNS(svgNamespace, tag);
  Object.entries(attributes).forEach(([key, item]) => element.setAttribute(key, item));
  if (value !== undefined) element.textContent = value;
  return element;
}
function iterationButton(row) {
  const button = node("button", row.id);
  button.type = "button";
  button.setAttribute("aria-pressed", String(row.id === selected));
  button.addEventListener("click", () => selectIteration(row.id));
  return button;
}
function overview() {
  byId("run-name").textContent = data.name;
  byId("run-status").textContent = data.status +
    (live ? (online ? " · Live" : " · Reconnecting") : " · Snapshot");
  const base = rowFor("A0") || {};
  const winner = rowFor(data.winner) || {};
  const best = rowFor(data.frontier) || {};
  const end = data.settings.max_trials;
  const progress = data.rows.filter(row => row.id !== "A0" && row.status !== "active").length;
  const fields = [
    [data.settings.metric || "Baseline", format(base.median)],
    ["Selected", data.winner + " · " + format(winner.median)],
    ["Best measured", best.id ? best.id + " · " + format(best.median) : "–"],
    ["Iterations", end ? progress + " / " + end : progress],
  ];
  byId("summary").replaceChildren(...fields.map(([label, value]) => {
    const card = node("div");
    card.append(node("span", label), node("strong", value));
    return card;
  }));
}
function chart() {
  const host = byId("chart");
  const legend = byId("legend");
  const points = data.rows.filter(row => hasNumber(row.median));
  const log = byId("log");
  log.disabled = !points.length || points.some(row => row.median <= 0);
  const useLog = log.checked && !log.disabled;
  legend.replaceChildren();
  if (!points.length) {
    host.replaceChildren(node("p", "Waiting for benchmark measurements."));
    return;
  }
  const scale = useLog ? Math.log10 : value => value;
  const values = points.map(row => scale(row.median));
  const low = Math.min(...values);
  const high = Math.max(...values);
  const y = value => low === high ? 118 : 214 - (scale(value) - low) / (high - low) * 190;
  const last = Math.max(data.rows.length - 1, 1);
  const x = row => 76 + 740 * data.rows.indexOf(row) / last;
  const groups = [...new Set(points.map(groupFor))];
  const color = row => categories[groups.indexOf(groupFor(row)) % categories.length];
  const image = svg("svg", {viewBox: "0 0 850 250", class: "chart", "aria-label": "Objective by iteration"});
  [24, 71.5, 119, 166.5, 214].forEach((position, i) => {
    image.append(svg("line", {x1: 68, x2: 828, y1: position, y2: position, stroke: "#dce3ec"}));
    if (low !== high || i === 2) {
      const value = high - i * (high - low) / 4;
      image.append(svg("text", {x: 62, y: position + 4, "text-anchor": "end", fill: "#52627a",
        "font-size": 11}, format(useLog ? 10 ** value : value)));
    }
  });
  let best;
  let line = "";
  let lastRound;
  const stride = Math.ceil(data.rows.length / 12);
  points.forEach(row => {
    const position = x(row);
    const index = data.rows.indexOf(row);
    if (index % stride === 0 || index === data.rows.length - 1) {
      image.append(svg("text", {x: position, y: 235, "text-anchor": "middle", fill: "#52627a",
        "font-size": 11}, row.id));
    }
    if (row.round !== undefined && row.round !== null && row.round !== lastRound) {
      if (lastRound !== undefined) {
        image.append(svg("line", {x1: position - 8, x2: position - 8, y1: 24, y2: 214,
          stroke: "#8169a2", "stroke-dasharray": "3 4"}));
      }
      lastRound = row.round;
    }
    if (row.status === "ok") {
      const improves = best === undefined ||
        (data.settings.direction === "max" ? row.median > best : row.median < best);
      line += best === undefined ? "M" + position + " " + y(row.median) : " H" + position;
      if (improves && best !== undefined) line += " V" + y(row.median);
      if (improves) best = row.median;
    }
  });
  if (line) image.append(svg("path", {d: line, fill: "none", stroke: "#a24888", "stroke-width": "2",
    "stroke-dasharray": "4 3"}));
  points.forEach(row => {
    const point = svg("circle", {cx: x(row), cy: y(row.median), r: row.kept ? 6 : 4.5,
      class: "point" + (row.id === selected ? " selected" : ""), fill: color(row),
      tabindex: 0, role: "button", "aria-label": row.id + ", " + format(row.median)});
    point.append(svg("title", {}, row.id + " · " + row.title + " · " + format(row.median)));
    point.addEventListener("click", () => selectIteration(row.id, true));
    point.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        selectIteration(row.id, true);
      }
    });
    image.append(point);
  });
  host.replaceChildren(image);
  groups.concat("Best measured so far").forEach((label, index) => {
    const item = node("li");
    const key = node("span");
    key.className = index === groups.length ? "key frontier" : "key";
    if (index < groups.length) key.style.backgroundColor = categories[index % categories.length];
    item.append(key, node("span", label));
    legend.append(item);
  });
}
function resourcePlot() {
  const result = data.pareto || {};
  const names = Object.keys(result.versus_time || {});
  byId("resource-panel").hidden = !names.length;
  if (!names.length) return;
  const axis = byId("resource-axis");
  const labels = {peak_rss_bytes: "Peak RSS", peak_vram_bytes: "Peak VRAM",
    read_bytes: "Read I/O", write_bytes: "Write I/O"};
  const key = names.includes(axis.value) ? axis.value : names[0];
  axis.replaceChildren(...names.map(k => {
    const option = node("option", labels[k]);
    option.value = k;
    return option;
  }));
  axis.value = key;
  const points = result.points;
  const host = byId("resource-plot");
  const table = byId("resource-table");
  if (!points.length) {
    host.replaceChildren(node("p", "Waiting for gate-passing measurements."));
    table.replaceChildren();
    return;
  }
  const front = result.versus_time[key];
  const xmax = Math.max(...points.map(p => p.costs.wall_seconds)) || 1;
  const ymax = Math.max(...points.map(p => p.costs[key])) || 1048576;
  const x = p => 85 + 685 * p.costs.wall_seconds / xmax;
  const y = p => 185 - 145 * p.costs[key] / ymax;
  const fig = svg("svg", {viewBox:"0 0 830 233", class:"chart", role:"img",
    "aria-label":"Runtime and " + labels[key] + " with pairwise Pareto frontier"});
  for (let i = 0; i <= 4; i++) {
    const yy = 185 - i * 145 / 4;
    fig.append(svg("line", {x1:85, x2:775, y1:yy, y2:yy, stroke:"#dce3ec"}),
      svg("text", {x:79, y:yy+4, "text-anchor":"end", "font-size":11}, format(ymax*i/4/1048576)),
      svg("text", {x:85+685*i/4, y:202, "text-anchor":"middle", "font-size":11}, format(xmax*i/4)));
  }
  fig.append(svg("text", {x:85,y:19}, labels[key] + " (MiB)"),
    svg("text", {x:430,y:226,"text-anchor":"middle"}, "Wall time (s)"));
  const line = points.filter(p => front.includes(p.id)).sort((a,b) => x(a)-x(b));
  fig.append(svg("polyline", {points:line.map(p => x(p)+","+y(p)).join(" "),
    fill:"none",stroke:"#17766d","stroke-width":2}));
  points.forEach(p => {
    const color = Object.keys(p.violations).length ? "#9f433c" : front.includes(p.id) ? "#17766d" : "#808b9b";
    const mark = svg("circle", {cx:x(p),cy:y(p),r:6,fill:color});
    mark.append(svg("title", {}, p.id + " · " + format(p.costs[key]) + " bytes"));
    mark.addEventListener("click", () => selectIteration(p.id));
    fig.append(mark);
  });
  host.replaceChildren(fig);
  table.replaceChildren(makeTable(["Iteration", "Wall time (s)", labels[key] + " (MiB)", "Status"],
    points.map(p => [iterationButton(rowFor(p.id)), format(p.costs.wall_seconds), format(p.costs[key]/1048576),
      Object.keys(p.violations).length ? "Over limit" : front.includes(p.id) ? "Pareto" : "Dominated"])));
}
function tree() {
  const depths = new Map();
  byId("tree").replaceChildren(...data.rows.map(row => {
    const depth = row.parent ? (depths.get(row.parent) || 0) + 1 : 0;
    depths.set(row.id, depth);
    const item = node("li");
    item.style.marginLeft = Math.min(depth, 8) * .65 + "rem";
    const label = row.id === data.winner ? "selected" : data.path.includes(row.id) ? "kept" :
      row.parent ? "from " + row.parent : "";
    item.append(iterationButton(row), node("p", label));
    return item;
  }));
}
function makeTable(headers, rows) {
  const table = node("table");
  const head = table.createTHead().insertRow();
  for (const label of headers) {
    const heading = node("th", label);
    heading.scope = "col";
    head.append(heading);
  }
  const body = table.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    for (const value of values) {
      const cell = row.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = format(value);
    }
  }
  return table;
}
function fillFilter(id, values) {
  const control = byId(id);
  const previous = control.value;
  const available = ["", ...new Set(values)];
  control.replaceChildren(...available.map(value => {
    const option = node("option", value || "All");
    option.value = value;
    return option;
  }));
  control.value = available.includes(previous) ? previous : "";
}
function iterations() {
  const rows = data.rows.filter(row =>
    (!byId("status").value || byId("status").value === row.status) &&
    (!byId("category").value || byId("category").value === groupFor(row)));
  byId("table").replaceChildren(makeTable(
    ["Iteration", "Parent", "Category", "Idea", "Status", "Median", "vs A0", "Keep"],
    rows.map(row => [iterationButton(row), row.parent, groupFor(row), row.title, row.status,
      row.median, percent(row.vs_base_pct), row.keep]),
  ));
}
function block(label, value) {
  const disclosure = node("details");
  const displayed = typeof value === "object" ? JSON.stringify(value, null, 2) : value;
  disclosure.append(node("summary", label), node("pre", displayed));
  return disclosure;
}
function showDetail(row) {
  const host = byId("detail");
  if (!row) {
    host.replaceChildren(node("p", "Choose an iteration."));
    return;
  }
  const currentlyOpen = new Set([...host.querySelectorAll("details[open] summary")].map(item => item.textContent));
  const facts = node("dl");
  for (const [label, value] of Object.entries({
    Status: row.status, Parent: row.parent, Category: row.category, Round: row.round,
    Commit: row.commit, Median: row.median, "vs parent": percent(row.vs_parent_pct),
    "vs A0": percent(row.vs_base_pct), "Noise band": row.noise_band, "Minimum gain": row.minimum_gain,
    Verdict: row.keep, Profile: row.profile, Reason: row.discard_reason || row.error,
  })) {
    if (value !== undefined && value !== null && value !== "–") facts.append(node("dt", label), node("dd", format(value)));
  }
  const details = [];
  for (const [label, value] of Object.entries({
    Samples: row.values, Observers: row.observed, Gates: row.gates || row.gate,
    "Change summary": row.change, "Code diff": row.diff, Notes: row.notes || row.written_notes,
  })) {
    if (value !== undefined && value !== null && value !== "") {
      const item = block(label, value);
      item.open = currentlyOpen.has(label);
      details.push(item);
    }
  }
  host.replaceChildren(node("h3", row.id + " · " + row.title), facts, ...details);
  host.dataset.iteration = row.id;
}
async function reveal(id) {
  const request = ++ticket;
  const host = byId("detail");
  if (!live || host.dataset.iteration !== id) showDetail(rowFor(id));
  if (!live || !id) return;
  try {
    const response = await fetch("/iteration/" + encodeURIComponent(id) + ".json", {cache: "no-store"});
    if (!response.ok) return;
    const row = await response.json();
    if (request === ticket) showDetail(row);
  } catch {
    // The last recorded result remains visible while the server reconnects.
  }
}
function selectIteration(id, chartSelected = false) {
  selected = id;
  if (chartSelected) chart();
  else {
    for (const point of byId("chart").querySelectorAll(".point")) {
      point.classList.toggle("selected", point.getAttribute("aria-label").startsWith(id + ","));
    }
  }
  tree();
  iterations();
  reveal(id);
}
function pairedPanel(id, title, paired) {
  if (paired && !Object.keys(paired).length) paired = null;
  const host = byId(id);
  host.hidden = !paired;
  if (!paired) return;
  host.replaceChildren(node("h2", title));
  const summary = [];
  if (paired.confirmed !== undefined && paired.confirmed !== null) {
    summary.push(paired.confirmed ? "Confirmation passed" : "Confirmation failed");
  }
  if (hasNumber(paired.baseline_median) && hasNumber(paired.winner_median)) {
    summary.push("A0 median " + format(paired.baseline_median), "Selected median " + format(paired.winner_median));
  }
  if (hasNumber(paired.median_paired_gain)) summary.push("Median paired gain " + format(paired.median_paired_gain));
  if (paired.minimum_effect) {
   const effect = paired.minimum_effect;
   summary.push(effect.pairs_above_minimum + "/" + paired.independent_seeds + " above the " + format(effect.min_gain_pct) + "% floor");
   summary.push("Lower bound on excess gain " + (hasNumber(effect.lower_excess_bound) ? format(effect.lower_excess_bound) : "unbounded below"));
  }
  if (hasNumber(paired.p_value)) summary.push("Sign-test p " + format(paired.p_value));
  const rows = paired.runs || [];
  if (hasNumber(paired.pairs_favoring_winner)) {
    summary.push(paired.pairs_favoring_winner + " / " + (paired.independent_seeds || rows.length) + " seeds favor selected");
  }
  if (summary.length) host.append(node("p", summary.join(" · ")));
  if (paired.error) host.append(node("p", paired.error));
  if (rows.length) {
    const wrap = node("div");
    wrap.className = "table-wrap";
    wrap.append(makeTable(["Seed", "Pass", "A0", "Selected"],
      rows.map(row => [row.seed, row.pass, row.baseline, row.winner])));
    host.append(wrap);
  }
  if (paired.observed && Object.keys(paired.observed).length) host.append(block("Paired observers", paired.observed));
}
function hardwarePanel(snapshots) {
  const host = byId("hardware");
  host.hidden = !snapshots || !snapshots.length;
  if (host.hidden) return;
  host.replaceChildren(node("h2", "Hardware snapshots"));
  for (const {phase, platform, cpu_count: cpuCount, gpu} of snapshots) {
    const name = phase ? phase.charAt(0).toUpperCase() + phase.slice(1) : "Sample";
    host.append(node("h3", name), node("p", "Platform " + format(platform) + " · Logical CPUs " + format(cpuCount)));
    if (Array.isArray(gpu) && gpu.length) {
      const wrap = node("div");
      wrap.className = "table-wrap";
      wrap.append(makeTable(
        ["Index", "GPU", "Utilization (%)", "Memory used (MiB)", "Total memory (MiB)"],
        gpu.map(device => [device.index, device.name, device.utilization_pct, device.memory_used_mib, device.memory_total_mib]),
      ));
      host.append(wrap);
    } else {
      host.append(node("p", typeof gpu === "string" && gpu ? "GPU metrics · " + gpu : "GPU metrics unavailable."));
    }
  }
}
function extraPanels() {
  pairedPanel("paired", "Paired validation", data.paired);
  pairedPanel("heldout", "Held-out validation", data.heldout);
  hardwarePanel(data.hardware);
  for (const [key, title] of Object.entries({
    evidence: "Evidence and scope", ideas: "Ideas", notes: "Run notes", changes: "Run changes", usage: "Recorded agent usage",
  })) {
    const panel = byId(key);
    const values = data[key];
    panel.hidden = !values || !values.length;
    if (!panel.hidden) {
      const list = node("ul");
      for (const value of values) {
        const label = value && value.idea ? value.idea : format(value);
        const item = node("li", label);
        if (value && (value.category || value.notes)) {
          item.append(node("span", " · " + [value.category, value.notes].filter(Boolean).join(" · ")));
        }
        list.append(item);
      }
      panel.replaceChildren(node("h2", title), list);
    }
  }
}
function refreshView() {
  if (!rowFor(selected)) selected = data.winner;
  overview();
  chart();
  resourcePlot();
  tree();
  fillFilter("status", data.rows.map(row => row.status));
  fillFilter("category", data.rows.map(groupFor));
  iterations();
  reveal(selected);
  extraPanels();
}

byId("log").addEventListener("change", chart);
byId("resource-axis").addEventListener("change", resourcePlot);
byId("status").addEventListener("change", iterations);
byId("category").addEventListener("change", iterations);
refreshView();
if (live) {
  let previous;
  async function refresh() {
    try {
      const response = await fetch("/data.json", {cache: "no-store"});
      if (!response.ok) throw Error("Run data unavailable");
      const next = await response.text();
      online = true;
      if (next !== previous) {
        data = JSON.parse(next);
        previous = next;
        refreshView();
      } else {
        overview();
      }
    } catch {
      online = false;
      overview();
    } finally {
      setTimeout(refresh, 2500);
    }
  }
  refresh();
}
</script>
</body>
</html>
"""

