"""Исполнение критичных операций: create_payment / create_refund.

Вынесено из loop.py (лимит 200 строк на модуль): детерминированная
постобработка, approval для возврата, карточки.
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import timedelta

from app.core import guardrails
from app.core.catalog import find_tariff
from app.core.subscriptions import transition
from app.integrations.mcp_client import MCPError
from app.storage import audit, db
from app.storage.models import Approval, Operation, Subscription

APPROVAL_TTL = timedelta(minutes=10)


def hash_args(args: dict) -> str:
    """Хеш нормализованных аргументов (одноразовость approval)."""
    return hashlib.sha256(
        json.dumps(args, sort_keys=True, ensure_ascii=False)
        .encode("utf-8")).hexdigest()


def sub_card(sub, profile) -> dict:
    """Карточка-подписка для виджета."""
    tariff_name = ""
    if sub is not None:
        tariff_name = next((t.name for t in profile.tariffs
                            if t.id == sub.tariff_id), sub.tariff_id)
    return {"type": "subscription",
            "state": sub.state if sub else "NEW",
            "tariff_name": tariff_name,
            "next_charge_at": (sub.next_charge_at if sub else None),
            "payment_method_saved": bool(sub and sub.payment_method_id)}


def resolve_payment(deps, subscriber, payment_id: str | None) -> dict | None:
    """Успешный платёж покупателя: по id (верифицированный) или последний."""
    ops = db.operations_for_subscriber(deps.engine, subscriber.id,
                                        kind="payment")
    succeeded = [o for o in ops if o.status == "succeeded"]
    if payment_id:
        for op in succeeded:
            if op.mcp_id == payment_id:
                return payment_dict(op, subscriber)
        return None
    return payment_dict(succeeded[0], subscriber) if succeeded else None


def payment_dict(op: Operation, subscriber) -> dict:
    """Платёж в форме, нужной guardrails (без секретов)."""
    return {"id": op.mcp_id, "amount": op.amount, "status": op.status,
            "tariff_id": op.tariff_id, "email": subscriber.email}


async def do_payment(deps, profile, subscriber, sub, args: dict,
                     t0: float) -> tuple[dict, list[dict]]:
    """create_payment: guardrails → MCP → постобработка + карточки."""
    chk = guardrails.normalize_payment_args(
        profile=profile, raw_args=args, subscriber=subscriber, sub=sub,
        now=db.utcnow())
    if not chk.ok:
        return guardrail_fail(deps, chk)
    client = deps.active_mcp()
    if client is None or not await client.ensure():
        return unavailable()
    try:
        data = await client.call("create_payment", chk.args)
    except MCPError as e:
        code = "E_MCP_UNAVAILABLE" if e.status == 401 else "E_MCP_ERROR"
        return guardrail_fail(deps, guardrails.CheckResult(
            ok=False, error_code=code,
            human_text=f"Платёжный сервис временно недоступен ({code}). "
                       "Попробуйте позже."))
    kind = "renewal" if "payment_method_id" in chk.args else "first"
    tariff = find_tariff(profile, chk.args["amount"]["value"])
    if sub is None:
        sub = Subscription(subscriber_id=subscriber.id,
                           tariff_id=tariff.id, state="NEW",
                           created_at=db.utcnow(), updated_at=db.utcnow())
        db.save(deps.engine, sub)
    op = Operation(
        subscriber_id=subscriber.id,
        subscription_id=sub.id if sub else None,
        kind="payment", tariff_id=tariff.id, mcp_id=str(data.get("id")),
        amount=chk.args["amount"]["value"],
        status=str(data.get("status") or "waiting"), source="chat",
        created_at=db.utcnow(), updated_at=db.utcnow())
    db.save(deps.engine, op)
    if sub is not None:
        if kind == "first":
            transition(sub, "first_payment_created", {})
            sub.first_payment_id = str(data.get("id"))
        sub.last_payment_id = str(data.get("id"))
        db.save(deps.engine, sub)
        log_event(deps, "state", {"subscription_id": sub.id,
                                   "event": "payment_created",
                                   "mcp_id": op.mcp_id, "kind": kind})
    if deps.metrics is not None:
        deps.metrics.record_link_seconds(time.monotonic() - t0)
    link = data.get("confirmation_uri") or data.get("confirmation_url")
    cards: list[dict] = []
    if link:
        cards.append({"type": "payment_link", "url": link,
                      "amount": chk.args["amount"]["value"],
                      "description": chk.args["description"]})
    cards.append(sub_card(sub, profile))
    return {"ok": True, "payment_id": data.get("id"),
            "status": data.get("status"), "confirmation_uri": link}, cards


async def do_refund(deps, profile, subscriber, sub,
                    args: dict) -> tuple[dict, list[dict]]:
    """create_refund: guardrails → approval (подтвердит человек)."""
    payment = resolve_payment(deps, subscriber, args.get("payment_id"))
    refunds = (db.refunds_for_payment(deps.engine, payment["id"])
               if payment else [])
    chk = guardrails.validate_refund_args(
        profile=profile, raw_args=args, payment=payment or {},
        refunds=refunds, now=db.utcnow())
    if not chk.ok:
        return guardrail_fail(deps, chk)
    now = db.utcnow()
    approval = Approval(
        subscriber_id=subscriber.id,
        subscription_id=sub.id if sub else None,
        kind="refund", args_hash=hash_args(chk.args),
        args=json.dumps(chk.args, sort_keys=True),
        amount=chk.args["amount"]["value"],
        expires_at=now + APPROVAL_TTL, created_at=now)
    db.save(deps.engine, approval)
    log_event(deps, "approval_created",
              {"kind": "refund", "approval_id": approval.id})
    return {"ok": False, "error_code": "E_APPROVAL_REQUIRED",
            "approval_id": approval.id, "args_hash": approval.args_hash,
            "human_text": "Возврат создан, ждёт подтверждения человека. "
                          "Скажите покупателю нажать «Подтвердить»."}, \
        [{"type": "approval", "approval_id": approval.id, "kind": "refund",
          "amount": approval.amount, "args_hash": approval.args_hash,
          "expires_at": approval.expires_at}]


def guardrail_fail(deps, chk: guardrails.CheckResult) -> tuple[dict, list[dict]]:
    """Структурированный guardrail-ответ LLM + метрики/аудит."""
    if deps.metrics is not None and chk.error_code:
        deps.metrics.record_guardrail(chk.error_code)
    log_event(deps, "guardrail", {"code": chk.error_code,
                                   "text": chk.human_text})
    return {"ok": False, "error_code": chk.error_code,
            "human_text": chk.human_text,
            "suggested_max": chk.suggested_max}, \
        [{"type": "error", "code": chk.error_code, "text": chk.human_text}]


def unavailable() -> tuple[dict, list[dict]]:
    """MCP недоступен: структурированный guardrail-ответ."""
    text = ("Платёжный сервис (MCP) сейчас недоступен — проверьте токен "
            "MCP. Повторите запрос позже.")
    return {"ok": False, "error_code": "E_MCP_UNAVAILABLE",
            "human_text": text}, \
        [{"type": "error", "code": "E_MCP_UNAVAILABLE", "text": text}]


def log_event(deps, kind: str, detail: dict) -> None:
    """Запись события в журнал (аргументы без секретов)."""
    audit.log_event(deps.engine, deps.active_profile.id, kind, detail)
