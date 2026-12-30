"""Streaming OpenAI-compatible vLLM client with instant asyncio cancellation."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from skydive.config import LLMConfig


@dataclass
class ToolCall:
    id: str
    name: str
    arguments_raw: str
    arguments: dict[str, Any]


@dataclass
class LLMResponse:
    content: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    ttft_ms: float | None = None
    total_ms: float = 0.0
    finish_reason: str | None = None


def parse_sse_data_line(line: str) -> dict[str, Any] | None:
    """Parse a single SSE `data: ...` line; returns None for comments, blank lines, or [DONE]."""
    stripped = line.strip()
    if not stripped or not stripped.startswith("data:"):
        return None
    payload = stripped[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        return None


def assemble_tool_calls(acc: dict[int, dict[str, str]]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for idx in sorted(acc.keys()):
        entry = acc[idx]
        raw_args = entry.get("arguments", "").strip() or "{}"
        try:
            parsed = json.loads(raw_args)
            if not isinstance(parsed, dict):
                parsed = {"value": parsed}
        except json.JSONDecodeError:
            parsed = {"_raw": raw_args}
        calls.append(
            ToolCall(
                id=entry.get("id") or f"call_{idx}",
                name=entry.get("name", ""),
                arguments_raw=raw_args,
                arguments=parsed,
            )
        )
    return calls


class VLLMClient:
    """Async streaming client for local vLLM OpenAI-compatible endpoints (Qwen3.5-397B-A17B)."""

    def __init__(self, config: LLMConfig) -> None:
        self.config = config
        self._client = httpx.AsyncClient(
            base_url=config.base_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(config.timeout_seconds, connect=10.0),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def list_models(self) -> list[str]:
        resp = await self._client.get("/models")
        resp.raise_for_status()
        data = resp.json()
        return [str(m.get("id", "")) for m in data.get("data", []) if m.get("id")]

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_reasoning_delta: Callable[[str], None] | None = None,
        on_content_delta: Callable[[str], None] | None = None,
    ) -> LLMResponse:
        """Stream a chat completion; supports immediate cancellation via asyncio.Task.cancel()."""
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
            "stream": True,
        }
        if self.config.fast_mode:
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        start = time.perf_counter()
        result = LLMResponse()
        tool_acc: dict[int, dict[str, str]] = {}

        async with self._client.stream("POST", "/chat/completions", json=payload) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")
                raise RuntimeError(f"vLLM HTTP {resp.status_code}: {body[:500]}")

            async for line in resp.aiter_lines():
                chunk = parse_sse_data_line(line)
                if chunk is None:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                if choice.get("finish_reason"):
                    result.finish_reason = str(choice["finish_reason"])
                delta = choice.get("delta") or {}

                # Reasoning stream (vLLM qwen3 reasoning parser uses `reasoning_content` or `reasoning`)
                r_delta = delta.get("reasoning_content") or delta.get("reasoning")
                if r_delta:
                    if result.ttft_ms is None:
                        result.ttft_ms = (time.perf_counter() - start) * 1000.0
                    result.reasoning += r_delta
                    if on_reasoning_delta:
                        on_reasoning_delta(r_delta)

                # Content stream
                c_delta = delta.get("content")
                if c_delta:
                    if result.ttft_ms is None:
                        result.ttft_ms = (time.perf_counter() - start) * 1000.0
                    result.content += c_delta
                    if on_content_delta:
                        on_content_delta(c_delta)

                # Tool call deltas
                for tc in delta.get("tool_calls") or []:
                    if result.ttft_ms is None:
                        result.ttft_ms = (time.perf_counter() - start) * 1000.0
                    idx = int(tc.get("index", 0))
                    entry = tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        entry["id"] = str(tc["id"])
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        entry["arguments"] += str(fn["arguments"])

        result.total_ms = (time.perf_counter() - start) * 1000.0
        result.tool_calls = assemble_tool_calls(tool_acc)
        return result
