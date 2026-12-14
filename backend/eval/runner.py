"""Run single live traces or the full multi-scenario live evaluation suite."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from statistics import median
from time import perf_counter

from backend.app.core.config import Settings
from backend.app.main import create_app
from backend.app.storage.pg import ensure_windows_selector_loop
from backend.eval.cases import LIVE_CASES, LiveEvalCase
from backend.scripts.plan_trip import run as run_single_cli


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return ordered[idx]


def _turn_metrics(snapshot) -> dict:
    trace = snapshot.run.trace
    tool_steps = [step for step in trace if step.kind == "tool"]
    tool_breakdown: dict[str, int] = {}
    for step in tool_steps:
        name = step.tool_name or "unknown"
        tool_breakdown[name] = tool_breakdown.get(name, 0) + 1
    format_failures = sum(
        1 for step in trace if step.kind == "decision" and step.status == "rejected" and "格式不符" in (step.summary or "")
    )
    action_rejections = sum(
        1 for step in trace if step.kind == "decision" and step.status == "rejected" and "动作条件" in (step.summary or "")
    )
    ctx = snapshot.run.context_metrics or {}
    return {
        "run_kind": snapshot.run.kind,
        "status": snapshot.run.status,
        "version": snapshot.version,
        "repair_rounds": snapshot.run.repair_rounds,
        "format_failures": format_failures,
        "action_rejections": action_rejections,
        "tool_calls": len(tool_steps),
        "tool_breakdown": tool_breakdown,
        "raw_tokens": ctx.get("raw_tokens", 0),
        "final_tokens": ctx.get("final_tokens", 0),
        "compaction_ratio": ctx.get("compaction_ratio", 1.0),
    }


def _aggregate_summary(results: list[dict], settings: Settings) -> dict:
    total_cases = len(results)
    passed_cases = sum(1 for item in results if item["passed"])
    all_turns = [turn for item in results for turn in item["turns"]]
    completed_turns = [t for t in all_turns if t["status"] in ("completed", "awaiting_confirmation")]
    zero_repair_turns = sum(1 for t in completed_turns if t["repair_rounds"] == 0)
    elapsed_list = [item["elapsed_ms"] for item in results]
    tool_list = [item["tool_calls"] for item in results]
    final_tokens = [t["final_tokens"] for t in all_turns if t["final_tokens"] > 0]
    ratios = [t["compaction_ratio"] for t in all_turns if t["raw_tokens"] > 0]
    return {
        "protocol": "tripflow-live-eval-v5",
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "configuration": {
            "model_id": settings.model_id,
            "enable_thinking": settings.model_enable_thinking,
            "max_output_tokens": settings.context_output_reserve,
            "context_budget_tokens": settings.context_budget_tokens,
            "workflow_version": "5",
        },
        "summary": {
            "total_cases": total_cases,
            "passed_cases": passed_cases,
            "pass_rate": round(passed_cases / total_cases, 4) if total_cases else 0.0,
            "total_turns": len(all_turns),
            "planning_or_replan_turns": len(completed_turns),
            "first_pass_turns": zero_repair_turns,
            "first_pass_rate": round(zero_repair_turns / len(completed_turns), 4) if completed_turns else 0.0,
            "format_failures": sum(item["format_failures"] for item in results),
            "action_rejections": sum(item["action_rejections"] for item in results),
            "avg_elapsed_ms": round(sum(elapsed_list) / len(elapsed_list)) if elapsed_list else 0,
            "p50_elapsed_ms": int(median(elapsed_list)) if elapsed_list else 0,
            "p95_elapsed_ms": _percentile(elapsed_list, 0.95),
            "avg_tool_calls": round(sum(tool_list) / len(tool_list), 2) if tool_list else 0.0,
            "avg_final_tokens": round(sum(final_tokens) / len(final_tokens)) if final_tokens else 0,
            "avg_compaction_ratio": round(sum(ratios) / len(ratios), 3) if ratios else 1.0,
        },
        "cases": results,
    }


def _render_markdown(report: dict) -> str:
    cfg = report["configuration"]
    summary = report["summary"]
    lines = [
        "# TripFlow Live 评测报告",
        "",
        f"- **生成时间**：`{report['generated_at']}`",
        f"- **协议 / 工作流**：`{report['protocol']}`（`workflow_version={cfg['workflow_version']}`）",
        f"- **模型配置**：`{cfg['model_id']}`，`enable_thinking={cfg['enable_thinking']}`，`max_output_tokens={cfg['max_output_tokens']}`",
        "",
        "## 汇总指标",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 用例通过率 | {summary['passed_cases']} / {summary['total_cases']} ({summary['pass_rate'] * 100:.1f}%) |",
        f"| 一次校验通过率 (`repair_rounds == 0`) | {summary['first_pass_turns']} / {summary['planning_or_replan_turns']} ({summary['first_pass_rate'] * 100:.1f}%) |",
        f"| 模型 JSON 格式失败次数 | {summary['format_failures']} |",
        f"| 动作门控拦截次数 | {summary['action_rejections']} |",
        f"| 端到端耗时 (Mean / P50 / P95) | {summary['avg_elapsed_ms']} ms / {summary['p50_elapsed_ms']} ms / {summary['p95_elapsed_ms']} ms |",
        f"| 平均每用例工具调用次数 | {summary['avg_tool_calls']} |",
        f"| 平均上下文输入 Tokens / 压缩比 | {summary['avg_final_tokens']} / {summary['avg_compaction_ratio']} |",
        "",
        "## 分用例明细",
        "",
        "| Case ID | 类别 | 结果 | 耗时 (ms) | 自修轮次 | 格式失败 | 工具调用 | 终态 / 版本 | 失败原因 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for item in report["cases"]:
        status = "PASS" if item["passed"] else "FAIL"
        reason = "; ".join(item["failures"]) if item["failures"] else "-"
        lines.append(
            f"| `{item['case_id']}` | {item['category']} | {status} | {item['elapsed_ms']} | "
            f"{item['repair_rounds']} | {item['format_failures']} | {item['tool_calls']} | "
            f"`{item['final_status']}` / v{item['version']} | {reason} |"
        )
    lines.append("")
    return "\n".join(lines)


async def run_suite(args) -> dict:
    settings = Settings.from_env(args.env_file)
    if args.direct:
        settings = replace(settings, direct=True)
    selected: list[LiveEvalCase] = LIVE_CASES
    if args.cases:
        wanted = {name.strip() for name in args.cases.split(",") if name.strip()}
        selected = [case for case in LIVE_CASES if case.case_id in wanted]
        if not selected:
            raise ValueError(f"No matching cases found for: {args.cases}")

    app = create_app(settings)
    results: list[dict] = []
    async with app.router.lifespan_context(app):
        sessions = app.state.sessions
        for index, case in enumerate(selected):
            if index > 0:
                await asyncio.sleep(0.5)
            started = perf_counter()
            turns_raw = []
            failures: list[str] = []
            try:
                turns_raw, failures = await case.runner(sessions, settings)
            except Exception as error:
                failures = [f"exception:{type(error).__name__}:{error}"]
            elapsed_ms = round((perf_counter() - started) * 1000)
            turns = [_turn_metrics(snap) for snap in turns_raw]
            last = turns_raw[-1] if turns_raw else None
            results.append({
                "case_id": case.case_id,
                "category": case.category,
                "description": case.description,
                "passed": not failures,
                "failures": failures,
                "elapsed_ms": elapsed_ms,
                "final_status": last.run.status if last else "error",
                "last_issues": [i.model_dump(mode="json") for i in last.run.issues] if last else [],
                "version": last.version if last else 0,
                "thread_id": last.thread_id if last else None,
                "repair_rounds": sum(t["repair_rounds"] for t in turns),
                "format_failures": sum(t["format_failures"] for t in turns),
                "action_rejections": sum(t["action_rejections"] for t in turns),
                "tool_calls": sum(t["tool_calls"] for t in turns),
                "turns": turns,
            })
    return _aggregate_summary(results, settings)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", action="store_true", help="运行完整多场景 Live 评测集并生成 JSON 与 Markdown 报告")
    parser.add_argument("--cases", help="逗号分隔的 case_id 列表（仅在 --suite 下生效）")
    parser.add_argument("--out-dir", type=Path, default=Path("backend/eval/results"))
    parser.add_argument("--message", help="单次 Live 运行的旅行需求")
    parser.add_argument("--follow-up", action="append", default=[])
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--direct", action="store_true")
    parser.add_argument("--output", type=Path, default=Path(".tripflow/eval/live-run.json"))
    return parser


def main() -> int:
    ensure_windows_selector_loop()
    args = build_parser().parse_args()
    logging.disable(logging.CRITICAL)
    if args.suite:
        report = asyncio.run(run_suite(args))
        args.out_dir.mkdir(parents=True, exist_ok=True)
        json_path = args.out_dir / "live-eval-suite.json"
        md_path = args.out_dir / "live-eval-suite.md"
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(_render_markdown(report), encoding="utf-8")
        print(json.dumps({
            "summary": report["summary"],
            "json_report": str(json_path),
            "md_report": str(md_path),
        }, ensure_ascii=False, indent=2))
        return int(report["summary"]["passed_cases"] != report["summary"]["total_cases"])

    start = perf_counter()
    try:
        snapshot = asyncio.run(run_single_cli(args))
    except Exception as error:
        print(json.dumps({"error": "live_run_failed", "exception_type": type(error).__name__}))
        return 1
    report = {"protocol": "tripflow-live-run-v5", "elapsed_ms": round((perf_counter() - start) * 1000),
        "snapshot": snapshot.model_dump(mode="json")}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": snapshot.run.status, "report": str(args.output)}, ensure_ascii=False))
    return int(snapshot.run.status == "upstream_unavailable")


if __name__ == "__main__":
    raise SystemExit(main())
