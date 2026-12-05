"""Агентский цикл: LLM → tool_calls → guardrails → MCP, ≤ 6 шагов.

Деньги считает ядро (guardrails/ops), LLM — только диалог и выбор
инструмента. История сессии — в памяти (≤ 20 сообщений).
"""
from __future__ import annotations

import json
import re

from app.agent import prompts
from app.agent.ops import do_payment, do_refund, sub_card, unavailable
from app.agent.tools import LOCAL_TOOL_NAMES, build_tools, trim_tool_result
from app.core.subscriptions import transition
from app.integrations.mcp_client import MCPError
from app.storage import audit, db

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class AgentLoop:
    """Один экземпляр на процесс; сессии покупателей — в памяти."""

    MAX_STEPS = 6
    HISTORY_LIMIT = 20

    def __init__(self, deps) -> None:
        self.deps = deps
        self._histories: dict[str, list[dict]] = {}

    def _mcp_tools(self):
        """Схемы инструментов: из MCP (кэш), иначе fallback."""
        client = self.deps.active_mcp()
        if client is not None and client.connected:
            return client.allowed_tools()
        return None

    async def run(self, session_id: str, message: str,
                  t0: float) -> tuple[str, list[dict]]:
        """Обработать сообщение: вернуть (текст, карточки)."""
        deps = self.deps
        profile = deps.active_profile
        subscriber = db.get_or_create_subscriber(deps.engine, session_id,
                                                  deps.active_id)
        sub = db.get_subscription(deps.engine, subscriber.id)
        tools = build_tools(self._mcp_tools())
        history = self._histories.setdefault(session_id, [])
        history.append({"role": "user", "content": message})
        cards: list[dict] = []
        reply = ""
        for _ in range(self.MAX_STEPS):
            state_text = prompts.build_state_text(
                sub, subscriber,
                db.pending_approvals_for_sub(deps.engine, sub.id) if sub else [],
                self._last_operation(subscriber.id))
            messages = [{"role": "system",
                         "content": prompts.build_system_prompt(
                             profile, state_text)}]
            messages.extend(history)
            result = await deps.llm.chat(messages, tools)
            calls = result.get("tool_calls") or []
            if not calls:
                reply = result.get("content") or ""
                break
            history.append({
                "role": "assistant", "content": result.get("content") or "",
                "tool_calls": [{"id": c.id, "type": "function",
                                "function": {"name": c.name,
                                             "arguments": json.dumps(
                                                 c.arguments,
                                                 ensure_ascii=False)}}
                               for c in calls]})
            for call in calls:
                payload, extra = await self._dispatch(
                    call.name, call.arguments, profile, subscriber, sub, t0)
                history.append({"role": "tool", "tool_call_id": call.id,
                                "content": json.dumps(payload,
                                                      ensure_ascii=False)[:1500]})
                cards.extend(extra)
        else:
            reply = ("Не удалось завершить операцию в лимит шагов. "
                     "Сформулируйте, пожалуйста, просьбу проще.")
        history.append({"role": "assistant", "content": reply})
        del history[:-self.HISTORY_LIMIT]
        return reply, cards

    async def _dispatch(self, name: str, args: dict, profile, subscriber,
                        sub, t0: float) -> tuple[dict, list[dict]]:
        """Один tool_call: локальные и MCP-инструменты."""
        if name in LOCAL_TOOL_NAMES:
            return self._local(name, args, profile, subscriber, sub)
        client = self.deps.active_mcp()
        if client is None or not await client.ensure():
            return unavailable()
        if name == "create_payment":
            return await do_payment(self.deps, profile, subscriber, sub,
                                     args, t0)
        if name == "create_refund":
            return await do_refund(self.deps, profile, subscriber, sub, args)
        try:
            data = await client.call(name, args)
        except MCPError as e:
            text = f"Ошибка платёжного сервиса при {name}: {str(e)[:200]}"
            return self._err("E_MCP_ERROR", text)
        return {"ok": True, "data": trim_tool_result(data, name)}, []

    def _local(self, name: str, args: dict, profile, subscriber,
               sub) -> tuple[dict, list[dict]]:
        """Локальные инструменты: состояние, контакт, отмена."""
        if name == "get_subscription_state":
            state = {"tenant": profile.id, "catalog": profile.catalog_text(),
                     "state": sub.state if sub else "NEW",
                     "email": subscriber.email,
                     "consent": bool(subscriber.consent_at),
                     "payment_method_saved": bool(sub and sub.payment_method_id),
                     "next_charge_at": (sub.next_charge_at.isoformat()
                                        if sub and sub.next_charge_at else None)}
            return state, [sub_card(sub, profile)]
        if name == "set_customer_contact":
            email = str(args.get("email") or "").strip().lower()
            if not EMAIL_RE.match(email):
                return self._err("E_RECEIPT_CONTACT",
                                  f"«{email}» не похож на e-mail. Уточните адрес.")
            subscriber.email = email
            if args.get("consent") and subscriber.consent_at is None:
                subscriber.consent_at = db.utcnow()
            db.save(self.deps.engine, subscriber)
            return {"ok": True, "email": email,
                    "consent": bool(subscriber.consent_at)}, \
                [sub_card(sub, profile)]
        if name == "cancel_subscription":
            if sub is None:
                return self._err("E_NO_SUBSCRIPTION", "Подписки пока нет.")
            if sub.state not in ("ACTIVE", "RENEWAL_PENDING", "PAST_DUE",
                                 "AWAITING_FIRST_PAYMENT"):
                return self._err("E_INVALID_STATE",
                                 f"Отмена из состояния {sub.state} невозможна.")
            transition(sub, "cancel", {})
            db.save(self.deps.engine, sub)
            audit.log_event(self.deps.engine, profile.id, "state",
                            {"subscription_id": sub.id,
                             "state": sub.state, "event": "cancel",
                             "reason": args.get("reason")})
            return {"ok": True, "state": sub.state}, \
                [{"type": "status", "subscription_id": sub.id,
                  "state": sub.state, "next_charge_at": None,
                  "payment_method_saved": bool(sub.payment_method_id)}]
        return self._err("E_UNKNOWN_TOOL", f"Неизвестный инструмент: {name}")

    @staticmethod
    def _err(code: str, text: str) -> tuple[dict, list[dict]]:
        """Короткий guardrail-ответ."""
        return {"ok": False, "error_code": code, "human_text": text}, \
            [{"type": "error", "code": code, "text": text}]

    def _last_operation(self, subscriber_id: int):
        """Последняя операция (для state-текста промпта)."""
        ops = db.operations_for_subscriber(self.deps.engine, subscriber_id)
        return ops[0] if ops else None
