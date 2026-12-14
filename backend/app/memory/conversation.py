"""One dialog ledger plus durable incremental summaries (never a second full transcript)."""

from pydantic import BaseModel, Field

from backend.app.integrations.llm import IntentExtractionError


class ConversationDigest(BaseModel):
    summary: str = Field(min_length=1, max_length=4000)


SUMMARY_PROMPT = """压缩 TripFlow 的早期对话，只输出 JSON 对象 {"summary":"..."}。
合并已有摘要与本批新消息；保留明确要求、否定条件、临时限制、已确认选择、
备选方案名称/ID与重要指代对象。保留“本次/以后”的作用域及变更先后。
用户原话与助手建议必须区分，不把助手建议当作用户确认，不增加新事实。
尽量精炼，优先保留影响后续规划的约束。摘要只用于当前会话，不授权写长期偏好。"""


def load_conversation(state, store):
    through = int(state.get("summary_through", 0))
    return {"summary": state.get("conversation_summary", ""), "through": through,
        "messages": [m.model_dump() for m in store.list(state["thread_id"], after=through)]}


def summary_update(conversation):
    return {"conversation_summary": conversation.get("summary", ""),
        "summary_through": conversation.get("through", 0)}


async def summarize_older(client, conversation, *, keep, input_budget, estimate):
    messages = conversation.get("messages", [])
    older = messages[:max(0, len(messages) - keep)]
    if not older:
        return False
    batch = []
    for message in older:
        trial = {"previous_summary": conversation.get("summary", ""), "new_messages": [*batch, message]}
        if estimate(SUMMARY_PROMPT) + estimate(trial) > input_budget:
            break
        batch.append(message)
    if not batch:
        raise IntentExtractionError("context_budget_exceeded", "单条历史消息超过摘要输入预算，请提高上下文预算。")
    digest = await client.request(SUMMARY_PROMPT,
        {"previous_summary": conversation.get("summary", ""), "new_messages": batch}, ConversationDigest)
    conversation.update(summary=digest.summary, through=batch[-1]["seq"],
        messages=messages[len(batch):])
    return True
