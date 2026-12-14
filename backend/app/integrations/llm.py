"""Shared live ChatOpenAI client for structured extraction and native tool calling."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx
import openai
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, ValidationError


class IntentExtractionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


Output = TypeVar("Output", bound=BaseModel)


@dataclass
class ToolCallRequest:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""
    parse_error: str | None = None


@dataclass
class ChatToolResponse:
    content: str
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    raw_message: dict[str, Any] = field(default_factory=dict)


def _validate_https_base(base_url: str, label: str = "LLM_BASE_URL") -> str:
    parsed = urlsplit(base_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{label} must be an HTTPS API base URL without credentials or query")
    return base_url.rstrip("/")


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return "" if content is None else str(content)


class ChatJsonClient:
    """LangChain ChatOpenAI wrapper preserving JSON mode, Native Tool Calling, and IntentExtractionError."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        direct: bool = False,
        max_output_tokens: int = 4096,
        enable_thinking: bool = False,
    ):
        self._base = _validate_https_base(base_url, "LLM_BASE_URL")
        self.model = model
        self._direct = direct
        self.max_output_tokens = max_output_tokens
        self.enable_thinking = enable_thinking
        self._http_client = httpx.Client(
            trust_env=not direct, follow_redirects=False, timeout=45.0
        )
        self._http_async_client = httpx.AsyncClient(
            trust_env=not direct, follow_redirects=False, timeout=45.0
        )
        self.llm = ChatOpenAI(
            model=model,
            base_url=self._base,
            api_key=api_key,
            timeout=45.0,
            max_retries=1,
            extra_body={"enable_thinking": enable_thinking},
            http_socket_options=(),
            http_client=self._http_client,
            http_async_client=self._http_async_client,
        )

    async def aclose(self):
        await self._http_async_client.aclose()
        self._http_client.close()

    @staticmethod
    def _map_api_error(error: Exception) -> IntentExtractionError:
        if isinstance(error, openai.APIStatusError):
            return IntentExtractionError("model_http_error", f"模型服务返回 HTTP {error.status_code}。")
        if isinstance(error, (openai.APIConnectionError, openai.APITimeoutError, httpx.RequestError)):
            return IntentExtractionError("model_unavailable", f"模型服务暂时不可用。{type(error).__name__}")
        return IntentExtractionError("model_unavailable", f"模型服务请求异常。{type(error).__name__}")

    async def request(self, system_prompt: str, payload: dict, output: type[Output]) -> Output:
        """发送结构化 JSON 请求并校验为目标 Pydantic 模型；格式不符统一抛出 IntentExtractionError。"""
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
        ]
        response_formats = [
            {
                "type": "json_schema",
                "json_schema": {
                    "name": output.__name__,
                    "schema": output.model_json_schema(),
                    "strict": False,
                },
            },
            {"type": "json_object"},
        ]
        reply = None
        for index, fmt in enumerate(response_formats):
            runnable = self.llm.bind(response_format=fmt, max_tokens=self.max_output_tokens)
            try:
                reply = await runnable.ainvoke(messages)
                break
            except openai.BadRequestError as error:
                if index == len(response_formats) - 1:
                    raise self._map_api_error(error) from None
            except (openai.OpenAIError, httpx.HTTPError) as error:
                raise self._map_api_error(error) from None
        try:
            content = _message_text(reply.content if isinstance(reply, AIMessage) else reply)
            return output.model_validate_json(content)
        except ValidationError as error:
            details = "; ".join(
                f"{'.'.join(str(part) for part in item['loc']) or '<root>'}: {item['msg']}"
                for item in error.errors()[:3]
            )
            raise IntentExtractionError("invalid_model_output", f"模型返回的数据不符合结构约定：{details}") from None
        except (ValueError, KeyError, IndexError, TypeError) as error:
            finish_reason = getattr(reply, "response_metadata", {}).get("finish_reason") if isinstance(reply, AIMessage) else None
            hint = "输出达到上限被截断" if finish_reason == "length" else f"JSON 解析失败（{type(error).__name__}）"
            raise IntentExtractionError("invalid_model_output", f"模型返回的数据不符合结构约定：{hint}") from None

    async def chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        tool_choice: str = "auto",
    ) -> ChatToolResponse:
        """Execute one ChatOpenAI Native Tool Calling turn (supports parallel tool_calls)."""
        runnable = self.llm.bind_tools(tools, tool_choice=tool_choice, max_tokens=self.max_output_tokens) if tools else self.llm.bind(max_tokens=self.max_output_tokens)
        try:
            reply = await runnable.ainvoke(messages)
        except (openai.OpenAIError, httpx.HTTPError) as error:
            raise self._map_api_error(error) from None
        if not isinstance(reply, AIMessage):
            raise IntentExtractionError("invalid_model_output", "模型返回的消息结构无效。")

        text = _message_text(reply.content)
        parsed_calls: list[ToolCallRequest] = []
        raw_tool_calls: list[dict[str, Any]] = []

        for call in reply.tool_calls or []:
            call_id = str(call.get("id") or "")
            name = str(call.get("name") or "")
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            raw_args = json.dumps(args, ensure_ascii=False)
            parsed_calls.append(ToolCallRequest(id=call_id, name=name, arguments=args, raw_arguments=raw_args))
            raw_tool_calls.append({
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": raw_args},
            })

        for invalid in reply.invalid_tool_calls or []:
            call_id = str(invalid.get("id") or "")
            name = str(invalid.get("name") or "")
            raw_args = str(invalid.get("args") or "{}")
            parse_error = str(invalid.get("error") or "Invalid tool arguments")
            parsed_calls.append(ToolCallRequest(
                id=call_id, name=name, arguments={}, raw_arguments=raw_args, parse_error=parse_error,
            ))
            raw_tool_calls.append({
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": raw_args},
            })

        usage = reply.usage_metadata or {}
        raw_message: dict[str, Any] = {"role": "assistant", "content": text}
        if raw_tool_calls:
            raw_message["tool_calls"] = raw_tool_calls

        return ChatToolResponse(
            content=text,
            tool_calls=parsed_calls,
            prompt_tokens=int(usage.get("input_tokens") or 0),
            completion_tokens=int(usage.get("output_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
            raw_message=raw_message,
        )

