"""LLM-слой: OpenAI-совместимый клиент, function calling, fallback-модель.

Правила: секреты и полные дамп MCP-ответов в messages не попадают
(усечённые поля готовит агентский цикл), provider — из env (base_url).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


@dataclass
class ToolCall:
    """Один вызов инструмента, запрошенный моделью."""

    id: str
    name: str
    arguments: dict


class LLMError(Exception):
    """Все попытки (модель + fallback) завершились ошибкой."""


class LLMClient:
    """Провайдер-агностичный клиент (любой OpenAI-совместимый endpoint)."""

    def __init__(self, base_url: str, api_key: str, model: str,
                 fallback_model: str = "", timeout: float = 90.0) -> None:
        self._models = [m for m in (model, fallback_model) if m]
        self.timeout = timeout
        if not self._models:
            raise LLMError("LLM_MODEL не задан")
        from openai import AsyncOpenAI
        self._client = AsyncOpenAI(
            base_url=base_url or None,
            api_key=api_key or "none",
            timeout=timeout,
        )

    @property
    def model(self) -> str:
        """Первичная модель (для логирования/админки)."""
        return self._models[0]

    async def chat(self, messages: list[dict],
                   tools: list[dict] | None = None) -> dict:
        """Один ход: {"role","content","tool_calls":[ToolCall]}.

        Одна попытка на каждую модель в цепочке (основная → fallback).
        """
        last: Exception | None = None
        for model in self._models:
            try:
                kwargs: dict[str, Any] = {
                    "model": model,
                    "messages": messages,
                    "temperature": 0.2,
                }
                if tools:
                    kwargs["tools"] = tools
                resp = await self._client.chat.completions.create(**kwargs)
                msg = resp.choices[0].message
                calls: list[ToolCall] = []
                for tc in msg.tool_calls or []:
                    raw = tc.function.arguments or "{}"
                    try:
                        args = json.loads(raw)
                    except json.JSONDecodeError:
                        args = {"_raw": raw}
                    calls.append(ToolCall(tc.id or f"call_{len(calls)}",
                                         tc.function.name, args))
                return {"role": "assistant",
                        "content": msg.content or "",
                        "tool_calls": calls}
            except Exception as e:
                last = e
        raise LLMError(f"LLM недоступна (модели {self._models}): {last}")

    async def close(self) -> None:
        """Закрыть HTTP-клиент."""
        await self._client.close()
