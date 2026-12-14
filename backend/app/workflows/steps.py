"""LangGraph nodes for initial planning, bounded replanning and approval.

工作流节点共享的状态更新与排程辅助函数：统一记录 `Run.trace` 步骤、构造暂停等待请求（`_pause`）、
计算跨日移动集合，以及从已有补搜状态恢复下一步动作（`_discovery_next`）。
"""

from time import perf_counter
from uuid import uuid4

from langgraph.graph import END
from langgraph.types import Command

from backend.app.schemas.trips import Issue
from backend.app.schemas.workflow import Pending, Run, TraceStep
from backend.app.services.progress import emit_progress


def _run(
    state,
    kind,
    start,
    summary,
    *,
    step_status="ok",
    tool_name=None,
    agent=None,
    task_id=None,
    tool_input=None,
    tool_output=None,
    tokens=None,
    parallel_group=None,
    **changes,
):
    """向当前运行轨迹追加一条 TraceStep 并返回可更新到状态的 run 字典。"""
    run = Run.model_validate(state["run"])
    step = TraceStep(
        step=len(run.trace) + 1,
        kind=kind,
        status=step_status,
        summary=summary,
        tool_name=tool_name,
        duration_ms=round((perf_counter() - start) * 1000),
        agent=agent,
        task_id=task_id,
        tool_input=tool_input,
        tool_output=tool_output,
        tokens=tokens,
        parallel_group=parallel_group,
    )
    progress_summary = "正在保存经复核的行程。" if kind == "commit" else summary
    progress_status = "running" if kind == "commit" else step_status
    emit_progress(
        "trace",
        progress_summary,
        agent=agent or "planner",
        task_id=task_id,
        parent_task_id=run.run_id if task_id else None,
        status=progress_status,
        tool_name=tool_name,
        tokens=tokens,
        parallel_group=parallel_group,
        trace={
            **step.model_dump(mode="json"),
            "summary": progress_summary,
            "status": progress_status,
            "agent": agent or "planner",
            "task_id": task_id or run.run_id,
        },
    )
    updated = run.model_copy(update={**changes, "trace": [*run.trace, step]})
    return updated.model_dump(mode="json")


def _end(state, start, kind, status, issue, *, tool_name=None):
    return Command(update={
        "run": _run(state, kind, start, issue.message, step_status="error", tool_name=tool_name,
                    issues=[issue], pending=None, status=status),
    }, goto=END)


def _pause(state, start, issue, kind="clarification", **changes):
    """构造挂起的 Pending 请求（追问或确认）并切入对应等待状态。"""
    status = "needs_clarification" if kind == "clarification" else "awaiting_confirmation"
    pending = Pending(request_id=uuid4().hex, type=kind, message=issue.message)
    paused = _run(state, kind, start, issue.message, pending=pending, issues=[issue], status=status, **changes)
    emit_progress("awaiting_input", issue.message, task_id=state["run"]["run_id"], status="ok")
    return paused
