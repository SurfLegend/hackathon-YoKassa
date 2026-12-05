"""Коннектор MCP ЮKassa: транспорт, allowlist, аудит, один ретрай.

Правила: токен не логируется, не хранится в БД, не передаётся LLM.
Схемы аргументов — из tools/list в рантайме (кэш в клиенте).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass
from typing import Callable

import httpx

MCP_ALLOWLIST = (
    "create_payment", "get_payment", "get_payments",
    "create_refund", "get_refund", "get_refunds", "get_receipts",
)


@dataclass
class ToolSchema:
    """Схема MCP-инструмента (для передачи LLM и allowlist-фильтра)."""

    name: str
    description: str
    input_schema: dict


class MCPError(Exception):
    """Ошибка вызова MCP (инструмент или транспорт)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _result_text(result) -> str:
    """Текст ответа инструмента (все content-блоки)."""
    parts = []
    for block in result.content or []:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts)


def _parse_result(result) -> dict:
    """Разобрать JSON-ответ инструмента; fallback — {"raw": ...}."""
    text = _result_text(result)
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {"items": data}
    except (json.JSONDecodeError, TypeError):
        return {"raw": text}


def _object_id(data: dict) -> str | None:
    """Идентификатор созданного объекта (для аудита)."""
    value = data.get("id")
    return str(value) if value is not None else None


def _aexit(cm) -> None:
    """Безопасно завершить асинхронный контекст-менеджер."""
    with contextlib.suppress(Exception):
        cm.__aexit__(None, None, None)


class YooKassaMCP:
    """Клиент MCP для одного клиента (tenant). Один активный на процесс."""

    def __init__(self, tenant_id: str, url: str, token: str,
                 audit: Callable | None = None, timeout: float = 30.0,
                 transport: str = "auto") -> None:
        self.tenant_id = tenant_id
        self.url = url
        self._token = token
        self.audit = audit
        self.timeout = timeout
        self.transport_pref = transport
        self.connected = False
        self._session = None
        self._http: httpx.AsyncClient | None = None
        self._tools: list[ToolSchema] | None = None

    async def connect(self) -> None:
        """Подключиться: streamable-http; при неудаче (auto) — SSE.

        Все сбои транспорта (включая CancelledError из anyio/MCP-SDK)
        нормализуются в MCPError, чтобы стартовое подключение не роняло
        приложение и авто-reconnect работал единообразно.
        """
        names = (["streamable", "sse"] if self.transport_pref == "auto"
                 else [self.transport_pref])
        last: BaseException | None = None
        for name in names:
            try:
                await self._open(name)
                self.connected = True
                return
            except BaseException as e:
                last = e
        raise MCPError(f"Не удалось подключиться к MCP ({self.url}): {last}")

    async def _open(self, name: str) -> None:
        """Открыть транспорт и сессию для указанного транспорта."""
        from mcp import ClientSession

        headers = {"Authorization": f"Bearer {self._token}"}
        self._http = httpx.AsyncClient(headers=headers, timeout=self.timeout)
        if name == "sse":
            from mcp.client.sse import sse_client
            cm = sse_client(self.url, headers=headers,
                           sse_read_timeout=self.timeout)
        else:
            from mcp.client.streamable_http import streamable_http_client
            cm = streamable_http_client(self.url, http_client=self._http)
        session = None
        try:
            read, write = await cm.__aenter__()
            session = ClientSession(read, write)
            await session.__aenter__()
            await asyncio.wait_for(session.initialize(), timeout=self.timeout)
        except BaseException:
            _aexit(session)
            _aexit(cm)
            if self._http is not None:
                await self._http.aclose()
                self._http = None
            raise
        self._session = session

    async def ensure(self) -> bool:
        """Гарантировать подключение: одна попытка reconnect при обрыве."""
        if self.connected:
            return True
        try:
            await self.connect()
        except MCPError:
            pass
        return self.connected

    async def close(self) -> None:
        """Закрыть сессию, транспорт и httpx-клиент (сбои SDK-чистки не критичны)."""
        session, self._session = self._session, None
        http, self._http = self._http, None
        self.connected = False
        with contextlib.suppress(BaseException):
            _aexit(session)
        if http is not None:
            with contextlib.suppress(BaseException):
                await http.aclose()

    async def list_tools(self) -> list[ToolSchema]:
        """Список инструментов сервера (кэшируется в клиенте)."""
        if self._tools is None:
            if self._session is None:
                raise MCPError("MCP не подключён: сначала connect()")
            try:
                res = await self._session.list_tools()
            except BaseException as e:
                # Сбои MCP-SDK (anyio WouldBlock/CancelledError и пр.)
                # нормализуем в MCPError и сбиваем сессию — ensure() переподключит.
                await self.close()
                raise MCPError(f"MCP list_tools: {e}")
            self._tools = [
                ToolSchema(t.name, (t.description or "").strip(),
                           getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {})
                for t in res.tools
            ]
        return self._tools

    def allowed_tools(self) -> list[ToolSchema]:
        """Инструменты, разрешённые MVP (allowlist из spec 4.1)."""
        return [t for t in (self._tools or []) if t.name in MCP_ALLOWLIST]

    async def call(self, name: str, arguments: dict) -> dict:
        """Вызвать инструмент: allowlist, таймаут, один ретрай транспорта,
        разбор isError, запись в аудит. Возвращает dict."""
        if name not in MCP_ALLOWLIST:
            raise MCPError(f"Инструмент '{name}' вне allowlist MVP")
        started = time.monotonic()
        try:
            try:
                data = await asyncio.wait_for(
                    self._do_call(name, arguments), timeout=self.timeout)
            except (httpx.HTTPError, asyncio.TimeoutError, ConnectionError) as first:
                # один ретрай на транспортную ошибку
                try:
                    data = await asyncio.wait_for(
                        self._do_call(name, arguments), timeout=self.timeout)
                except Exception:
                    raise first
        except MCPError as e:
            self._finish(name, arguments, False, time.monotonic() - started,
                         None, str(e))
            raise
        except Exception as e:
            self._finish(name, arguments, False, time.monotonic() - started,
                         None, str(e))
            raise MCPError(f"Неожиданная ошибка MCP {name}: {e}")
        self._finish(name, arguments, True, time.monotonic() - started,
                     _object_id(data), None)
        return data

    async def _do_call(self, name: str, arguments: dict) -> dict:
        """Один сырой вызов инструмента."""
        result = await self._session.call_tool(name, arguments)
        if getattr(result, "isError", False):
            raise MCPError(f"Инструмент {name} вернул ошибку: "
                           f"{_result_text(result)[:500]}")
        return _parse_result(result)

    def _finish(self, name: str, args: dict, ok: bool, latency: float,
                object_id: str | None, error: str | None) -> None:
        """Аудит + метрики (колбэк получает redacted-аргументы внутри)."""
        if self.audit is not None:
            self.audit(self.tenant_id, name, args, ok, latency, object_id, error)
