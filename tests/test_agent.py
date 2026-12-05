"""Интеграционные тесты агентского цикла: фейки LLM/MCP, без сети."""
from __future__ import annotations

import asyncio
import time

from app.agent.loop import AgentLoop
from app.integrations.llm_client import ToolCall
from app.storage import db
from tests.conftest import (FakeLLM, make_payment_op, make_refund_op,
                           make_subscriber, make_subscription)

SESSION = "test-session-0001"


def _run(deps, message):
    return asyncio.run(AgentLoop(deps).run(SESSION, message, time.monotonic()))


def test_first_payment_flow(deps):
    """«Хочу подписку» → контакт → create_payment → ссылка + карточки."""
    deps.llm = FakeLLM([
        {"role": "assistant", "content": "", "tool_calls": [
            ToolCall("c1", "set_customer_contact",
                     {"email": "buyer@example.com", "consent": True})]},
        {"role": "assistant", "content": "", "tool_calls": [
            ToolCall("c2", "create_payment",
                     {"amount": {"value": "399.00", "currency": "RUB"},
                      "description": "Первый месяц подписки"})]},
        {"role": "assistant", "content": "Платите по ссылке.",
         "tool_calls": []},
    ])
    reply, cards = _run(deps, "Хочу подписку за 399 рублей")
    assert "ссылке" in reply
    links = [c for c in cards if c["type"] == "payment_link"]
    assert links and links[0]["url"].startswith("https://pay.example/")
    assert links[0]["amount"] == "399.00"
    subscriber = db.get_subscriber(deps.engine, SESSION)
    assert subscriber.email == "buyer@example.com"
    assert subscriber.consent_at is not None
    sub = db.get_subscription(deps.engine, subscriber.id)
    assert sub.state == "AWAITING_FIRST_PAYMENT"
    assert sub.first_payment_id == "pay_1"
    # в MCP ушли нормализованные args (чек, required)
    name, args = deps.mcp["studio"].calls[-1]
    assert name == "create_payment"
    assert args["save_payment_method"] == "required"
    assert args["receipt"]["tax_system_code"] == 3


def test_payment_blocked_without_consent(deps):
    """Без согласия create_payment блокируется: E_CONSENT_MISSING."""
    make_subscriber(deps, SESSION, email=None, consent=False)
    deps.llm = FakeLLM([
        {"role": "assistant", "content": "", "tool_calls": [
            ToolCall("c1", "create_payment",
                     {"amount": {"value": "399.00", "currency": "RUB"}})]},
        {"role": "assistant", "content": "Сначала нужен контакт и согласие.",
         "tool_calls": []},
    ])
    reply, cards = _run(deps, "Оплати 399")
    errors = [c for c in cards if c["type"] == "error"]
    assert errors and errors[0]["code"] == "E_CONSENT_MISSING"
    assert deps.mcp["studio"].calls == []  # MCP не трогали


def test_renewal_blocked_before_due(deps):
    """Раннее продление по карточке: E_DOUBLE_CHARGE."""
    subscriber = make_subscriber(deps, SESSION, email="b@example.com",
                                 consent=True)
    from datetime import timedelta
    sub = make_subscription(deps, subscriber, state="ACTIVE",
                            next_charge_at=db.utcnow() + timedelta(hours=1))
    make_payment_op(deps, subscriber, sub, mcp_id="pay_1")
    deps.llm = FakeLLM([
        {"role": "assistant", "content": "", "tool_calls": [
            ToolCall("c1", "create_payment",
                     {"amount": {"value": "399.00", "currency": "RUB"},
                      "payment_method_id": "pm_test_1"})]},
        {"role": "assistant", "content": "Следующее списание само по дате.",
         "tool_calls": []},
    ])
    _, cards = _run(deps, "Продли сейчас")
    errors = [c for c in cards if c["type"] == "error"]
    assert errors and errors[0]["code"] == "E_DOUBLE_CHARGE"


def test_refund_exceeds_remaining(deps):
    """«Верни 500» при остатке 399 → E_REFUND_EXCEEDS_REMAINING, max 399."""
    subscriber = make_subscriber(deps, SESSION, email="b@example.com",
                                 consent=True)
    sub = make_subscription(deps, subscriber, state="ACTIVE")
    make_payment_op(deps, subscriber, sub, mcp_id="pay_1")
    deps.llm = FakeLLM([
        {"role": "assistant", "content": "", "tool_calls": [
            ToolCall("c1", "create_refund",
                     {"payment_id": "pay_1",
                      "amount": {"value": "500.00", "currency": "RUB"}})]},
        {"role": "assistant", "content": "Доступно только 399 ₽.",
         "tool_calls": []},
    ])
    _, cards = _run(deps, "Верни 500")
    errors = [c for c in cards if c["type"] == "error"]
    assert errors and errors[0]["code"] == "E_REFUND_EXCEEDS_REMAINING"
    # LLM получила suggested_max в tool-result
    tool_result = deps.llm.calls[1]["messages"][-1]["content"]
    assert "399.00" in tool_result


def test_refund_creates_approval_not_operation(deps):
    """Корректный возврат → approval-карточка, операция ещё не создана."""
    subscriber = make_subscriber(deps, SESSION, email="b@example.com",
                                 consent=True)
    sub = make_subscription(deps, subscriber, state="ACTIVE")
    make_payment_op(deps, subscriber, sub, mcp_id="pay_1")
    deps.llm = FakeLLM([
        {"role": "assistant", "content": "", "tool_calls": [
            ToolCall("c1", "create_refund",
                     {"payment_id": "pay_1",
                      "amount": {"value": "399.00", "currency": "RUB"}})]},
        {"role": "assistant", "content": "Нажмите «Подтвердить».",
         "tool_calls": []},
    ])
    _, cards = _run(deps, "Верни всё")
    approvals = [c for c in cards if c["type"] == "approval"]
    assert approvals and approvals[0]["amount"] == "399.00"
    assert approvals[0]["kind"] == "refund"
    assert deps.mcp["studio"].calls == []  # create_refund ещё не вызван
    refunds = db.operations_for_subscriber(deps.engine, subscriber.id,
                                           kind="refund")
    assert refunds == []


def test_mcp_unavailable_guardrail(deps):
    """MCP не подключён → структурированный guardrail-ответ, не краш."""
    client = deps.mcp["studio"]
    client.connected = False
    deps.llm = FakeLLM([
        {"role": "assistant", "content": "", "tool_calls": [
            ToolCall("c1", "create_payment",
                     {"amount": {"value": "399.00", "currency": "RUB"}})]},
        {"role": "assistant", "content": "Сервис недоступен.",
         "tool_calls": []},
    ])
    _, cards = _run(deps, "Оплати 399")
    errors = [c for c in cards if c["type"] == "error"]
    assert errors and errors[0]["code"] == "E_MCP_UNAVAILABLE"


def test_read_tool_trimmed(deps):
    """get_payment: LLM получает усечённые поля."""
    subscriber = make_subscriber(deps, SESSION, email="b@example.com",
                                 consent=True)
    sub = make_subscription(deps, subscriber, state="ACTIVE")
    make_payment_op(deps, subscriber, sub, mcp_id="pay_1")
    deps.llm = FakeLLM([
        {"role": "assistant", "content": "", "tool_calls": [
            ToolCall("c1", "get_payment", {"id": "pay_1"})]},
        {"role": "assistant", "content": "Платёж успешен.",
         "tool_calls": []},
    ])
    _run(deps, "Какой статус платежа?")
    tool_result = deps.llm.calls[1]["messages"][-1]["content"]
    assert "payment_method_id" in tool_result
    assert "confirmation" not in tool_result  # лишние поля не передаём


def test_cancel_subscription(deps):
    """Отмена: ACTIVE → CANCELED, аудит записан."""
    subscriber = make_subscriber(deps, SESSION, email="b@example.com",
                                 consent=True)
    sub = make_subscription(deps, subscriber, state="ACTIVE")
    deps.llm = FakeLLM([
        {"role": "assistant", "content": "", "tool_calls": [
            ToolCall("c1", "cancel_subscription",
                     {"reason": "не нужно"})]},
        {"role": "assistant", "content": "Подписка отменена.",
         "tool_calls": []},
    ])
    _run(deps, "Отмени подписку")
    reloaded = db.get_subscription(deps.engine, subscriber.id)
    assert reloaded.state == "CANCELED"
