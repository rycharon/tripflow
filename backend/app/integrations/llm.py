"""Validated asynchronous requests to an OpenAI-compatible model API."""

import asyncio
import json
from typing import TypeVar
from urllib.parse import urlsplit

import httpx2
from pydantic import BaseModel


class IntentExtractionError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code



Output = TypeVar("Output", bound=BaseModel)


class ChatJsonClient:
    """Validate OpenAI-compatible JSON output before it reaches the planner."""

    def __init__(self, base_url: str, api_key: str, model: str, *, direct: bool = False):
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("LLM_BASE_URL must be an HTTPS API base URL without credentials or query")
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self.model = model
        self._direct = direct

    async def request(self, system_prompt: str, payload: dict, output: type[Output]) -> Output:
        prompt = json.dumps(payload, ensure_ascii=False)
        headers = {"Authorization": f"Bearer {self._api_key}"}
        request = {
            "model": self.model,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system_prompt},
                         {"role": "user", "content": prompt}],
        }
        for attempt in range(2):
            try:
                async with httpx2.AsyncClient(trust_env=not self._direct, follow_redirects=False, timeout=35) as client:
                    response = await client.post(self._url, headers=headers, json=request)
                    response.raise_for_status()
            except httpx2.HTTPStatusError as error:
                raise IntentExtractionError("model_http_error",
                                            f"模型服务返回 HTTP {error.response.status_code}。") from None
            except httpx2.RequestError as error:
                retryable = isinstance(error, (httpx2.ConnectError, httpx2.TimeoutException))
                if attempt == 0 and retryable:
                    await asyncio.sleep(1.0)
                    continue
                raise IntentExtractionError("model_unavailable",
                                            f"模型服务暂时不可用。{type(error).__name__}") from None
            break
        try:
            content = response.json()["choices"][0]["message"]["content"]
            return output.model_validate_json(content)
        except (ValueError, KeyError, IndexError, TypeError):
            raise IntentExtractionError("invalid_model_output", "模型返回的数据不符合结构约定。") from None
