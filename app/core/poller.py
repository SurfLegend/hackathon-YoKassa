"""Поллер статусов: платежи, возвраты, чеки. Тик 3 с, backoff 10 с."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from decimal import Decimal

from app.core.subscriptions import STATE_AWAITING, STATE_CANCELED, transition
from app.integrations.mcp_client import MCPError
from app.storage import audit, db
from app.storage.models import Operation

log = logging.getLogger("prodli.poller")
PAYMENT_TIMEOUT = timedelta(seconds=600)  # таймаут ожидания оплаты — 10 мин


async def run_loop(deps, stop_event: asyncio.Event) -> None:
    """Цикл тиков до stop_event (запускается в lifespan)."""
    delay = 3.0
    while not stop_event.is_set():
        try:
            delay = await tick(deps, delay)
        except Exception:
            log.exception("Ошибка тика поллера")
        await asyncio.sleep(delay)


async def tick(deps, delay: float) -> float:
    """Проверить ожидающие операции; без работы — backoff до 10 с."""
    engine = deps.engine
    ops = db.pending_operations(engine, PAYMENT_TIMEOUT)
    if not ops:
        return 10.0
    for op in ops:
        try:
            await _process_op(deps, op)
        except Exception:
            log.exception("Ошибка обработки операции %s", op.id)
    return 3.0


def _client_for(deps, op: Operation):
    """Клиент MCP того клиента, чья это операция (или активного)."""
    subscriber = db.get_subscriber_by_id(deps.engine, op.subscriber_id)
    tenant_id = subscriber.tenant_id if subscriber else deps.active_id
    return deps.mcp.get(tenant_id) or deps.mcp.get(deps.active_id)


async def _call(deps, op: Operation, tool: str, args: dict) -> dict | None:
    """Вызов MCP без бросания исключений (None = недоступно/ошибка)."""
    client = _client_for(deps, op)
    if client is None or not await client.ensure():
        return None
    try:
        return await client.call(tool, args)
    except MCPError as e:
        audit.log_event(deps.engine, None, "mcp_error",
                        {"tool": tool, "op_id": op.id, "error": str(e)[:200]})
        return None


async def _process_op(deps, op: Operation) -> None:
    """Одна операция: статус платежа/возврата + чек после succeeded."""
    engine = deps.engine
    now = db.utcnow()
    if op.status in ("created", "waiting", "pending"):
        if op.kind == "payment":
            data = await _call(deps, op, "get_payment",
                                {"id": op.mcp_id})
        else:
            data = await _call(deps, op, "get_refund",
                                {"id": op.mcp_id})
        if data is not None:
            status = str(data.get("status"))
            if status == "succeeded":
                op.status = "succeeded"
                if op.kind == "payment":
                    _payment_succeeded(deps, op, data)
            elif status in ("canceled", "expired"):
                op.status = status
                _payment_failed(deps, op, status)
        elif now - op.created_at > PAYMENT_TIMEOUT:
            op.status = "expired"
            _payment_failed(deps, op, "expired")
        op.updated_at = now
        db.save(engine, op)
    if op.status == "succeeded" and \
            op.receipt_status not in ("succeeded", "canceled"):
        if op.receipt_status is None and op.kind == "refund":
            # первое наблюдение успеха: побочные эффекты один раз
            if deps.metrics is not None:
                deps.metrics.record_refund_seconds(
                    (now - op.created_at).total_seconds())
            _refund_state(deps, op)
        await _check_receipt(deps, op)


def _payment_succeeded(deps, op: Operation, data: dict) -> None:
    """Платёж succeeded: подписка ACTIVE, pmid, сдвиг периода."""
    sub = db.get_subscription_by_id(deps.engine, op.subscription_id) \
        if op.subscription_id else None
    if sub is None:
        return
    subscriber = db.get_subscriber_by_id(deps.engine, op.subscriber_id)
    profile = deps.profiles.get(subscriber.tenant_id, deps.active_profile) \
        if subscriber else deps.active_profile
    try:
        period = profile.tariff(op.tariff_id).period(deps.settings.demo_mode)
    except (KeyError, AttributeError):
        period = 0
    pmid = _extract_pmid(data)
    payload = {"payment_id": op.mcp_id, "payment_method_id": pmid,
               "period_seconds": period, "now": db.utcnow()}
    event = "first_payment_succeeded" if sub.state == STATE_AWAITING \
        else "renewal_succeeded"
    transition(sub, event, payload)
    db.save(deps.engine, sub)
    audit.log_event(deps.engine, None, "state",
                    {"subscription_id": sub.id, "event": event,
                     "mcp_id": op.mcp_id})


def _extract_pmid(data: dict) -> str | None:
    """payment_method_id: верхний уровень либо payment_method.id (ЮKassa)."""
    pmid = data.get("payment_method_id")
    if not pmid:
        pm = data.get("payment_method")
        if isinstance(pm, dict):
            pmid = pm.get("id")
    return str(pmid) if pmid else None


def _payment_failed(deps, op: Operation, status: str) -> None:
    """Неуспешный платёж: состояние подписки + флаг продавцу."""
    sub = db.get_subscription_by_id(deps.engine, op.subscription_id) if \
        op.subscription_id else None
    if sub is None:
        return
    event = "payment_failed" if sub.state == STATE_AWAITING else "renewal_failed"
    transition(sub, event, {"now": db.utcnow()})
    sub.renewal_in_flight = False
    db.save(deps.engine, sub)
    op.error_code = f"E_PAYMENT_NOT_SUCCEEDED"
    db.save(deps.engine, op)
    audit.log_event(deps.engine, None, "state",
                    {"subscription_id": sub.id, "event": event,
                     "mcp_id": op.mcp_id, "status": status})


def _refund_state(deps, op: Operation) -> None:
    """Полный возврат периода → CANCELED (по автомаху подписки)."""
    sub = db.get_subscription_by_id(deps.engine, op.subscription_id) if \
        op.subscription_id else None
    if sub is None or sub.state == STATE_CANCELED:
        return
    payments = [o for o in db.operations_for_subscriber(
        deps.engine, op.subscriber_id, kind="payment")
        if o.mcp_id == op.refund_of_payment and o.status == "succeeded"]
    if payments and Decimal(op.amount) >= Decimal(payments[0].amount):
        transition(sub, "period_fully_refunded", {"now": db.utcnow()})
        db.save(deps.engine, sub)
        audit.log_event(deps.engine, None, "state",
                        {"subscription_id": sub.id,
                         "event": "period_fully_refunded"})


async def _check_receipt(deps, op: Operation) -> None:
    """Чек по payment_id/refund_id; pending — повторим на следующем тике."""
    engine = deps.engine
    if op.receipt_status in ("succeeded", "canceled"):
        return
    query = ({"payment_id": op.mcp_id} if op.kind == "payment"
             else {"refund_id": op.mcp_id})
    data = await _call(deps, op, "get_receipts", query)
    if data is None:
        return
    op.receipt_checks += 1
    items = data.get("items") or []
    receipt = items[0] if items else None
    if receipt:
        op.receipt_status = str(receipt.get("status") or "pending")
        op.fiscal_document_number = receipt.get("fiscal_document_number")
        op.fiscal_storage_number = receipt.get("fiscal_storage_number")
        op.fiscal_attribute = receipt.get("fiscal_attribute")
        op.registered_at = _parse_dt(receipt.get("registered_at"))
        if op.receipt_status == "succeeded" and deps.metrics is not None:
            deps.metrics.record_receipt(op.receipt_checks == 1)
        if op.receipt_status == "canceled":
            audit.log_event(engine, None, "receipt_canceled",
                            {"op_id": op.id, "mcp_id": op.mcp_id,
                             "hint": "чек не зарегистрирован — показать "
                                     "продавцу, повтор через кассу"})
    op.updated_at = db.utcnow()
    db.save(engine, op)


def _parse_dt(value):
    """ISO-строка -> datetime с таймзоной UTC либо None."""
    if not value:
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
