import asyncio
import json
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from .contracts import SearchSamples


class ModelUnavailable(Exception):
    pass


class ModelOutputInvalid(Exception):
    pass


SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search_samples",
        "description": "用简短中文关键词补充商品证据，可指定闲鱼 xianyu 或 1688 数据源。",
        "parameters": SearchSamples.model_json_schema(),
    },
}


class DeepSeek:
    def __init__(self, client: httpx.AsyncClient, api_key: str, model: str):
        self.client = client
        self.api_key = api_key
        self.model = model

    async def complete(self, messages: list[dict], *, allow_search: bool = False) -> dict[str, Any]:
        body = {
            "model": self.model,
            "messages": messages,
            "thinking": {"type": "disabled"},
            "response_format": {"type": "json_object"},
            "max_tokens": 1200,
        }
        if allow_search or any(message["role"] == "tool" for message in messages):
            body["tools"] = [SEARCH_TOOL]
            body["tool_choice"] = "auto" if allow_search else "none"
        for attempt in range(3):
            try:
                response = await self.client.post(
                    "https://api.deepseek.com/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"}, json=body,
                )
            except httpx.RequestError:
                if attempt == 2:
                    raise ModelUnavailable("DeepSeek 请求失败，请检查网络连接") from None
            else:
                if response.is_success:
                    try:
                        choice = response.json()["choices"][0]
                        message = choice["message"]
                        if isinstance(message, dict) and (message.get("content") or message.get("tool_calls")):
                            return message
                    except (ValueError, KeyError, IndexError, TypeError):
                        pass
                    if attempt == 2:
                        raise ModelOutputInvalid("DeepSeek 返回空内容或响应格式无效")
                elif response.status_code not in (408, 429, 500, 502, 503, 504):
                    raise ModelUnavailable(f"DeepSeek 请求被拒绝（HTTP {response.status_code}）")
                elif attempt == 2:
                    raise ModelUnavailable(f"DeepSeek 暂不可用（HTTP {response.status_code}）")
            await asyncio.sleep(0.5 * 2**attempt)


def parse_output[T: BaseModel](message: dict, contract: type[T]) -> T:
    try:
        return contract.model_validate_json(message.get("content") or "")
    except (ValidationError, TypeError):
        raise ModelOutputInvalid("DeepSeek 的结构化结果未通过字段校验") from None


def as_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)
