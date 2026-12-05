"""Тесты поллера: статусы платежей/возвратов, чеки, таймауты."""
from __future__ import annotations

import asyncio
from datetime import timedelta

from app.core import poller
from app.storage import db
from tests.conftest import (FakeMCP, make_payment_op, make_refund_op,
                           make_subscriber, make_subscription)


def _tick(deps):
    asyncio.run(poller.tick(deps, 3.0))


def test_payment_succeeded_activates_subscription(deps):
    """waiting → succeeded: подписка ACTIVE, pmid сохранён, чек succeeded."""
    subscriber = make_subscriber(deps, email="b@example.com", consent=True)
    sub = make_subscription(deps, subscriber, state="AWAITING_FIRST_PAYMENT")
    op = make_payment_op(deps, subscriber, sub, mcp_id="pay_1",
                         status="waiting")
    _tick(deps)
    op2 = db.operations_for_subscriber(deps.engine, subscriber.id)[0]
    assert op2.status == "succeeded"
    sub2 = db.get_subscription(deps.engine, subscriber.id)
    assert sub2.state == "ACTIVE"
    assert sub2.payment_method_id == "pm_test_1"
    assert sub2.next_charge_at is not None
    assert op2.receipt_status == "succeeded"
    assert op2.fiscal_document_number == "FDN-1"
    # метрика: чек с первой попытки
    assert deps.metrics.receipt_first_try == [True]


def test_full_refund_cancels_subscription(deps):
    """Полный возврат успешного платежа → CANCELED + чек возврата."""
    subscriber = make_subscriber(deps, email="b@example.com", consent=True)
    sub = make_subscription(deps, subscriber, state="ACTIVE")
    make_payment_op(deps, subscriber, sub, mcp_id="pay_1", status="succeeded")
    refund = make_refund_op(deps, subscriber, sub, "399.00", "pay_1",
                            status="succeeded")
    _tick(deps)
    sub2 = db.get_subscription(deps.engine, subscriber.id)
    assert sub2.state == "CANCELED"
    refund2 = [o for o in db.operations_for_subscriber(
        deps.engine, subscriber.id, kind="refund")][0]
    assert refund2.receipt_status == "succeeded"


def test_receipt_canceled_flagged(deps):
    """Чек canceled → статус в операции (флаг продавцу через аудит)."""
    deps.mcp["studio"] = FakeMCP(receipt_status="canceled")
    subscriber = make_subscriber(deps, email="b@example.com", consent=True)
    sub = make_subscription(deps, subscriber, state="ACTIVE")
    make_payment_op(deps, subscriber, sub, mcp_id="pay_1", status="succeeded")
    _tick(deps)
    op = db.operations_for_subscriber(deps.engine, subscriber.id)[0]
    assert op.receipt_status == "canceled"


def test_expired_payment_resets_to_new(deps):
    """Таймаут 10 мин: waiting → expired, подписка возвращается в NEW."""
    subscriber = make_subscriber(deps, email="b@example.com", consent=True)
    sub = make_subscription(deps, subscriber, state="AWAITING_FIRST_PAYMENT")
    op = make_payment_op(deps, subscriber, sub, mcp_id="pay_1",
                         status="waiting")
    op.created_at = db.utcnow() - timedelta(seconds=660)
    db.save(deps.engine, op)
    deps.mcp["studio"].connected = False  # без MCP таймаут помечает expired
    _tick(deps)
    op2 = db.operations_for_subscriber(deps.engine, subscriber.id)[0]
    assert op2.status == "expired"
    sub2 = db.get_subscription(deps.engine, subscriber.id)
    assert sub2.state == "NEW"


def test_nested_payment_method_saved(deps):
    """pmid из вложенного payment_method.id (форма ЮKassa) тоже сохраняется."""
    class NestedMCP(FakeMCP):
        async def call(self, name, arguments):
            data = await super().call(name, arguments)
            if name == "get_payment" and data.get("payment_method_id"):
                data = dict(data)
                data.pop("payment_method_id")
                data["payment_method"] = {"id": "pm_nested_1",
                                          "type": "bank_card"}
            return data

    deps.mcp["studio"] = NestedMCP()
    subscriber = make_subscriber(deps, email="b@example.com", consent=True)
    sub = make_subscription(deps, subscriber, state="AWAITING_FIRST_PAYMENT",
                            pmid=None)
    make_payment_op(deps, subscriber, sub, mcp_id="pay_1", status="waiting")
    _tick(deps)
    sub2 = db.get_subscription(deps.engine, subscriber.id)
    assert sub2.state == "ACTIVE"
    assert sub2.payment_method_id == "pm_nested_1"


def test_pending_operations_window(deps):
    """Состав пула поллера: неоконченные — всегда, succeeded — в окне."""
    subscriber = make_subscriber(deps, email="b@example.com", consent=True)
    sub = make_subscription(deps, subscriber, state="AWAITING_FIRST_PAYMENT")
    fresh = make_payment_op(deps, subscriber, sub, mcp_id="pay_1",
                            status="waiting")
    old = make_payment_op(deps, subscriber, sub, mcp_id="pay_2",
                          status="waiting")
    old.created_at = db.utcnow() - timedelta(seconds=660)
    db.save(deps.engine, old)
    done = make_payment_op(deps, subscriber, sub, mcp_id="pay_3",
                           status="succeeded")
    done.created_at = db.utcnow() - timedelta(seconds=660)
    db.save(deps.engine, done)
    ops = db.pending_operations(deps.engine, poller.PAYMENT_TIMEOUT)
    ids = {o.mcp_id for o in ops}
    assert ids == {"pay_1", "pay_2"}  # pay_3 — старый succeeded, чек закрыт
