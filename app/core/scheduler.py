"""Планировщик продлений: тик 5 с + ручной триггер (один код-путь)."""
from __future__ import annotations

import asyncio
import json
import logging

from app.agent.ops import APPROVAL_TTL, hash_args
from app.core import guardrails
from app.core.receipts import amount_str
from app.core.subscriptions import transition
from app.storage import audit, db
from app.storage.models import Approval, Operation

log = logging.getLogger("prodli.scheduler")
TICK_SECONDS = 5


async def run_loop(deps, stop_event: asyncio.Event) -> None:
    """Цикл тиков до stop_event (запускается в lifespan)."""
    while not stop_event.is_set():
        try:
            await tick(deps)
        except Exception:
            log.exception("Ошибка тика планировщика")
        await asyncio.sleep(TICK_SECONDS)


def _sweep_stale_flags(engine, now) -> None:
    """Снять renewal_in_flight, если approval нет/истёк (самовосстановление)."""
    with db._session(engine) as session:
        subs = list(session.exec(db.select(
            db.Subscription).where(
            db.Subscription.renewal_in_flight == True)).all())  # noqa: E712
    for sub in subs:
        pending = [a for a in db.pending_approvals_for_sub(engine, sub.id)
                   if a.expires_at > now]
        if not pending:
            sub.renewal_in_flight = False
            db.save(engine, sub)


async def tick(deps) -> None:
    """ACTIVE-подписки, пришедшие срок: автопродление или approval."""
    engine = deps.engine
    now = db.utcnow()
    _sweep_stale_flags(engine, now)
    for sub, subscriber in db.due_subscriptions(engine, now):
        if sub.renewal_in_flight:
            continue
        profile = deps.profiles.get(subscriber.tenant_id, deps.active_profile)
        if not profile.auto_approve_renewals:
            if db.pending_approvals_for_sub(engine, sub.id):
                continue  # уже ждёт человека — не спамим
            _create_renewal_approval(deps, profile, sub, subscriber)
            continue
        log.info("Автопродление: sub=%s", sub.id)
        await run_renewal_now(deps, sub.id, source="scheduler")


def _create_renewal_approval(deps, profile, sub, subscriber) -> None:
    """Approval на продление, если профиль без автоаппрува (school)."""
    tariff = profile.tariff(sub.tariff_id)
    now = db.utcnow()
    # Канонические args: финальные args MCP собираются в run_renewal_now.
    canonical = {"kind": "renewal", "tariff_id": tariff.id,
                 "amount": amount_str(tariff.amount),
                 "payment_method_id": sub.payment_method_id}
    approval = Approval(subscriber_id=subscriber.id, subscription_id=sub.id,
                        kind="renewal", args_hash=hash_args(canonical),
                        args=json.dumps(canonical, sort_keys=True),
                        amount=amount_str(tariff.amount),
                        expires_at=now + APPROVAL_TTL, created_at=now)
    db.save(deps.engine, approval)
    sub.renewal_in_flight = True
    db.save(deps.engine, sub)
    audit.log_event(deps.engine, profile.id, "approval_created",
                    {"kind": "renewal", "approval_id": approval.id})


async def run_renewal_now(deps, sub_id: int, source: str) -> dict:
    """Продление: общий код-путь для планировщика, кнопки admin и approval.

    Возвращает {"ok": bool, "payment_id"?, "status"?, "error_code"?, "error"?}.
    """
    engine = deps.engine
    sub = db.get_subscription_by_id(engine, sub_id)
    if sub is None:
        return {"ok": False, "error": "Подписка не найдена"}
    subscriber = db.get_subscriber_by_id(engine, sub.subscriber_id)
    profile = deps.profiles.get(subscriber.tenant_id, deps.active_profile)
    now = db.utcnow()
    tariff = profile.tariff(sub.tariff_id)
    chk = guardrails.normalize_payment_args(
        profile=profile,
        raw_args={"amount": {"value": amount_str(tariff.amount),
                             "currency": "RUB"},
                  "payment_method_id": sub.payment_method_id},
        subscriber=subscriber, sub=sub, now=now, allow_early=True)
    if not chk.ok:
        sub.renewal_in_flight = False
        db.save(engine, sub)
        audit.log_event(engine, profile.id, "guardrail",
                        {"code": chk.error_code, "event": "renewal_blocked",
                         "source": source})
        return {"ok": False, "error_code": chk.error_code,
                "error": chk.human_text}
    if sub.state in ("ACTIVE", "PAST_DUE"):
        transition(sub, "renewal_due", {"now": now})
        db.save(engine, sub)
    client = deps.mcp.get(subscriber.tenant_id) or deps.active_mcp()
    if client is None or not await client.ensure():
        if sub.state == "RENEWAL_PENDING":
            transition(sub, "renewal_canceled", {"now": db.utcnow()})
        sub.renewal_in_flight = False
        db.save(engine, sub)
        return {"ok": False, "error_code": "E_MCP_UNAVAILABLE",
                "error": "MCP недоступен"}
    try:
        data = await client.call("create_payment", chk.args)
    except Exception as e:
        transition(sub, "renewal_failed", {"now": now})
        db.save(engine, sub)
        audit.log_event(engine, profile.id, "state",
                        {"subscription_id": sub.id, "event": "renewal_failed",
                         "error": str(e)[:200], "source": source})
        return {"ok": False, "error_code": "E_MCP_ERROR",
                "error": str(e)[:200]}
    op = Operation(subscriber_id=subscriber.id, subscription_id=sub.id,
                   kind="payment", tariff_id=tariff.id,
                   mcp_id=str(data.get("id")),
                   amount=chk.args["amount"]["value"],
                   status=str(data.get("status") or "waiting"),
                   source=source, created_at=now, updated_at=now)
    db.save(engine, op)
    sub.last_payment_id = str(data.get("id"))
    sub.renewal_in_flight = True
    db.save(engine, sub)
    audit.log_event(engine, profile.id, "state",
                    {"subscription_id": sub.id, "event": "renewal_started",
                     "mcp_id": op.mcp_id, "source": source})
    if deps.metrics is not None:
        deps.metrics.record_mcp(ok=True)
    return {"ok": True, "payment_id": data.get("id"),
            "status": data.get("status")}
