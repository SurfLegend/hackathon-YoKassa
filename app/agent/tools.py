"""Инструменты агента: MCP-схемы (allowlist) → function-схемы LLM + локальные.

Кнопка «Продлить сейчас» в LLM-инструменты НЕ выносится — только admin API.
"""
from __future__ import annotations

from app.integrations.mcp_client import MCP_ALLOWLIST, ToolSchema

LOCAL_TOOL_NAMES = ("get_subscription_state", "set_customer_contact",
                    "cancel_subscription")

LOCAL_TOOL_SCHEMAS: list[dict] = [
    {"type": "function", "function": {
        "name": "get_subscription_state",
        "description": "Состояние подписки, каталог, контакт и согласие "
                       "покупателя. Вызывать, чтобы уточнить ситуацию.",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "set_customer_contact",
        "description": "Сохранить e-mail покупателя (для чека) и согласие "
                       "на сохранение способа оплаты. Вызывать, когда "
                       "покупатель назвал e-mail / дал согласие.",
        "parameters": {"type": "object",
                       "properties": {
                           "email": {"type": "string",
                                     "description": "e-mail покупателя"},
                           "consent": {"type": "boolean",
                                       "description": "согласие на "
                                                       "сохранение способа оплаты"}},
                       "required": ["email"]}}},
    {"type": "function", "function": {
        "name": "cancel_subscription",
        "description": "Отменить подписку (будущие списания прекратятся). "
                       "Вызывать только по явной просьбе покупателя.",
        "parameters": {"type": "object",
                       "properties": {
                           "reason": {"type": "string",
                                      "description": "причина (опц.)"}},
                       "required": []}}},
]

# Минимальные схемы на случай, если MCP не подключён (заглушка-токен):
# диалог остаётся возможным, реальные вызовы заблокируются guardrails.
FALLBACK_MCP_TOOLS: list[ToolSchema] = [
    ToolSchema("create_payment",
               "Создать платёж (первый платёж или продление по сохранённому "
               "способу оплаты) со ссылкой на оплату.",
               {"type": "object",
                "properties": {
                    "amount": {"type": "object",
                               "properties": {"value": {"type": "string"},
                                               "currency": {"type": "string"}},
                               "required": ["value", "currency"]},
                    "description": {"type": "string"},
                    "save_payment_method": {"type": "string",
                                            "enum": ["required", "optional", "none"]},
                    "payment_method_id": {"type": "string"}},
                "required": ["amount"]}),
    ToolSchema("get_payment", "Информация о платеже по id (статус, "
                              "payment_method_id).",
               {"type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"]}),
    ToolSchema("get_payments", "Список платежей с фильтрами.",
               {"type": "object", "properties": {
                   "status": {"type": "string"},
                   "limit": {"type": "integer"}}, "required": []}),
    ToolSchema("create_refund", "Полный или частичный возврат по успешному "
                                "платежу (требует подтверждения человека).",
               {"type": "object",
                "properties": {
                    "payment_id": {"type": "string"},
                    "amount": {"type": "object",
                              "properties": {"value": {"type": "string"},
                                             "currency": {"type": "string"}},
                              "required": ["value", "currency"]},
                    "description": {"type": "string"}},
                "required": ["payment_id", "amount"]}),
    ToolSchema("get_refund", "Информация о возврате по id.",
               {"type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"]}),
    ToolSchema("get_refunds", "Список возвратов с фильтрами.",
               {"type": "object", "properties": {
                   "payment_id": {"type": "string"},
                   "status": {"type": "string"},
                   "limit": {"type": "integer"}}, "required": []}),
    ToolSchema("get_receipts", "Чеки по payment_id ИЛИ refund_id "
                               "(в одном запросе — только одно).",
               {"type": "object",
                "properties": {
                    "payment_id": {"type": "string"},
                    "refund_id": {"type": "string"},
                    "status": {"type": "string"},
                    "limit": {"type": "integer"}}, "required": []}),
]


def build_tools(mcp_schemas: list[ToolSchema] | None) -> list[dict]:
    """Схемы инструментов для LLM: MCP (allowlist) + локальные.

    Если MCP-схемы не подключены — используем FALLBACK_MCP_TOOLS.
    """
    tools: list[dict] = []
    source = mcp_schemas if mcp_schemas else FALLBACK_MCP_TOOLS
    for schema in source:
        if schema.name not in MCP_ALLOWLIST:
            continue
        tools.append({"type": "function",
                      "function": {
                          "name": schema.name,
                          "description": schema.description,
                          "parameters": schema.input_schema or
                                        {"type": "object", "properties": {}}}})
    tools.extend(LOCAL_TOOL_SCHEMAS)
    return tools


_TRIM_KEYS = {"get_payment": ("id", "status", "amount", "description",
                              "payment_method_id", "payment_method"),
              "get_refund": ("id", "status", "amount", "payment_id")}


def trim_tool_result(data: dict, name: str) -> dict:
    """Усечь ответ MCP: LLM не получает полные дамп-ы (только нужные поля)."""
    import json
    if name in _TRIM_KEYS:
        keys = _TRIM_KEYS[name]
        return {k: data.get(k) for k in keys if data.get(k) is not None}
    if name in ("get_payments", "get_refunds", "get_receipts"):
        items = data.get("items") or []
        keys = ("id", "status", "amount", "created_at", "type",
                "fiscal_document_number", "fiscal_attribute")
        return {"items": [{k: r.get(k) for k in keys
                           if r.get(k) is not None} for r in items[:5]],
                "count": len(items)}
    try:
        return json.loads(json.dumps(data, ensure_ascii=False)[:800])
    except (json.JSONDecodeError, TypeError, ValueError):
        return {"raw": json.dumps(data, ensure_ascii=False)[:800]}
