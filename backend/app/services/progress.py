"""Emit live AI-Native trace, tool, and context events over LangGraph custom stream."""

from langgraph.config import get_stream_writer


def emit_progress(
    kind: str,
    summary: str,
    *,
    agent: str = "planner",
    task_id: str | None = None,
    parent_task_id: str | None = None,
    status: str = "running",
    tool_name: str | None = None,
    trace: dict | None = None,
    candidates: list[dict] | None = None,
    extra: dict | None = None,
    **kwargs,
) -> None:
    try:
        writer = get_stream_writer()
    except RuntimeError:
        return
    if writer is None:
        return
    payload: dict = {"kind": kind, "summary": summary, "agent": agent or "planner", "status": status}
    for name, value in (
        ("task_id", task_id),
        ("parent_task_id", parent_task_id),
        ("tool_name", tool_name),
        ("trace", trace),
        ("candidates", candidates),
    ):
        if value is not None:
            payload[name] = value
    for name, value in kwargs.items():
        if value is not None:
            payload[name] = value
    if extra:
        payload.update(extra)
    writer(payload)
