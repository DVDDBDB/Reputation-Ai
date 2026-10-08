"""Internal LLM client built on public litellm (no emergentintegrations).

Env precedence:
  key:    LLM_API_KEY  > EMERGENT_LLM_KEY
  gemini: LLM_GEMINI_API_KEY > key above
  base:   LLM_BASE_URL (OpenAI-compatible endpoint; unset = native provider APIs)
  model:  LLM_MODEL > AI_MODEL_NAME > "gpt-5.4";  LLM_MODEL_GEMINI > "gemini/gemini-2.5-flash"
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Optional

import litellm

logger = logging.getLogger("locallift.llm")
litellm.suppress_debug_info = True

LLM_MODEL = os.environ.get("LLM_MODEL") or os.environ.get("AI_MODEL_NAME") or "gpt-5.4"
LLM_MODEL_GEMINI = os.environ.get("LLM_MODEL_GEMINI") or "gemini/gemini-2.5-flash"


class ChatError(Exception):
    pass


def _api_key(model: str) -> str:
    key = os.environ.get("LLM_API_KEY") or os.environ.get("EMERGENT_LLM_KEY")
    if model.startswith("gemini/"):
        key = os.environ.get("LLM_GEMINI_API_KEY") or key
    if not key:
        raise ChatError("LLM_API_KEY is not configured")
    return key


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    raw_arguments: str


@dataclass
class ChatResponse:
    content: Optional[str]
    tool_calls: Optional[list[ToolCall]]
    finish_reason: Optional[str]
    raw: Any


class UserMessage:
    def __init__(self, text: str = None) -> None:
        self.text = text


class LlmChat:
    """Multi-turn chat session: system prompt + history, optional tool calling."""

    def __init__(self, session_id: str, system_message: str, model: Optional[str] = None):
        self.session_id = session_id
        self.model = model or LLM_MODEL
        self.messages: list[dict] = [{"role": "system", "content": system_message}]
        self.tools: Optional[list[dict]] = None
        self.tool_choice: Any = None

    def with_tools(self, tools: list[dict], tool_choice: Any = None) -> "LlmChat":
        self.tools, self.tool_choice = tools, tool_choice
        return self

    def add_tool_result(self, tool_call_id: str, content: str) -> "LlmChat":
        self.messages.append({"role": "tool", "tool_call_id": tool_call_id, "content": content})
        return self

    def _params(self, include_tools: bool) -> dict:
        params: dict[str, Any] = {"model": self.model, "messages": self.messages,
                                  "api_key": _api_key(self.model)}
        base = os.environ.get("LLM_BASE_URL")
        if base:
            # OpenAI-compatible gateway: route everything through its /chat/completions.
            params["api_base"] = base
            params["custom_llm_provider"] = "openai"
            params["model"] = self.model.removeprefix("openai/")
            app_id = os.environ.get("APP_URL") or os.environ.get("REACT_APP_BACKEND_URL")
            if app_id:
                params["extra_headers"] = {"X-App-ID": app_id}
        if include_tools and self.tools:
            params["tools"] = self.tools
            if self.tool_choice is not None:
                params["tool_choice"] = self.tool_choice
        return params

    async def _complete(self, include_tools: bool) -> Any:
        try:
            return await litellm.acompletion(**self._params(include_tools))
        except ChatError:
            raise
        except Exception as e:
            raise ChatError(f"Failed to generate chat completion: {e}") from e

    def _add_user(self, msg: UserMessage) -> None:
        self.messages.append({"role": "user", "content": [{"type": "text", "text": msg.text or ""}]})

    async def send_message(self, user_message: UserMessage) -> str:
        self._add_user(user_message)
        raw = await self._complete(include_tools=False)
        text = raw.choices[0].message.content
        self.messages.append({"role": "assistant", "content": text})
        return text

    async def send_message_with_tools(self, user_message: Optional[UserMessage] = None) -> ChatResponse:
        if user_message is not None:
            self._add_user(user_message)
        raw = await self._complete(include_tools=True)
        choice = raw.choices[0]
        tcs = [_parse_tool_call(tc) for tc in (getattr(choice.message, "tool_calls", None) or [])]
        hist: dict[str, Any] = {"role": "assistant", "content": choice.message.content}
        if tcs:
            hist["tool_calls"] = [{"id": t.id, "type": "function",
                                   "function": {"name": t.name, "arguments": t.raw_arguments}}
                                  for t in tcs]
        self.messages.append(hist)
        return ChatResponse(content=choice.message.content, tool_calls=tcs or None,
                            finish_reason=getattr(choice, "finish_reason", None), raw=raw)


def _parse_tool_call(tc: Any) -> ToolCall:
    raw_args = tc.function.arguments or ""
    try:
        args = json.loads(raw_args) if raw_args else {}
    except json.JSONDecodeError:
        logger.warning("Unparseable tool arguments for %s", tc.id)
        args = {}
    return ToolCall(id=tc.id, name=tc.function.name, arguments=args, raw_arguments=raw_args)
