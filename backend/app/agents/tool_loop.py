"""Shared bounded tool-calling execution; specialists keep their own business logic."""

import asyncio
from dataclasses import dataclass
import json
from time import perf_counter

from backend.app.integrations.amap import MapToolError
from backend.app.integrations.llm import IntentExtractionError
from backend.app.services.progress import emit_progress


@dataclass
class ToolLoopResult:
    content: str | None = None
    error: Exception | None = None


def record_step(state, action, summary, started, *, agent, tool_name=None, status="ok", extra=None):
    step = {"action": action, "summary": summary, "tool_name": tool_name,
        "duration_ms": round((perf_counter() - started) * 1000), "status": status}
    task = state["task"]
    emit_progress("trace", summary, agent=agent, task_id=task["task_id"],
        parent_task_id=task["parent_task_id"], status=status, tool_name=tool_name, extra=extra,
        trace={**step, "step": state["steps"], "kind": "tool" if tool_name else "specialist_decision",
            "agent": agent, "task_id": task["task_id"]})
    state["trace"].append(step)


async def run_tool_loop(client, messages, tools, execute, state, step_limit, *, agent,
                        context_builder=None, context_args=None):
    history = []
    for step in range(1, step_limit + 1):
        state["steps"] = step
        started = perf_counter()
        try:
            if context_builder is not None:
                package = await context_builder.prepare(client=client, tools=tools, tool_messages=history, **context_args)
                messages = package.messages
            response = await client.chat_with_tools(messages, tools)
        except IntentExtractionError as error:
            record_step(state, "decide", str(error), started, agent=agent, status="error")
            return ToolLoopResult(error=error)
        if not response.tool_calls:
            record_step(state, "finish", "专家调查完成。", started, agent=agent)
            return ToolLoopResult(content=response.content.strip())
        target = history if context_builder is not None else messages
        target.append(response.raw_message)
        results = await asyncio.gather(*(execute(call) for call in response.tool_calls), return_exceptions=True)
        fatal = None
        for request, result in zip(response.tool_calls, results, strict=True):
            if isinstance(result, Exception):
                if not isinstance(result, MapToolError):
                    raise result
                fatal = result
                used, output, reused = request.name, {"error": result.code, "message": str(result)}, False
            else:
                _, used, output, reused = result
            is_error = "error" in output
            record_step(state, used, f"调用 {used}" + ("（返回错误）" if is_error else "（复用）" if reused else ""),
                started, agent=agent, tool_name=used, status="error" if isinstance(result, Exception) else "rejected" if is_error else "reused" if reused else "ok",
                extra={"tool_input": request.arguments, "tool_output": output,
                    "parallel_count": len(response.tool_calls), "tokens": response.total_tokens})
            target.append({"role": "tool", "tool_call_id": request.id,
                "content": json.dumps(output, ensure_ascii=False, default=str)})
        if fatal:
            return ToolLoopResult(error=fatal)
    return ToolLoopResult()
