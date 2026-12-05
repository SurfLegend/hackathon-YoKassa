"""POST /api/approve: одноразовое подтверждение человека критичных операций."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request

from app.core import guardrails
from app.schemas import ApprovalRequest, ApprovalResponse
from app.storage import audit, db
from app.storage.models import Operation

router = APIRouter()


@router.post("/api/approve", response_model=ApprovalResponse)
async def approve(req: ApprovalRequest, request: Request) -> ApprovalResponse:
    """approve — детерминированное исполнение операции; reject — в диалог."""
    deps = request.app.state.deps
    engine = deps.engine
    subscriber = _current_subscriber(request, deps)
    approval = db.get_approval(engine, req.approval_id)
    if approval is None or approval.subscriber_id != subscriber.id:
        raise HTTPException(404, "Подтверждение не найдено")
    if approval.status != "pending":
        raise HTTPException(409, f"Подтверждение уже обработано: {approval.status}")
    if approval.args_hash != req.args_hash:
        raise HTTPException(400, "Хеш аргументов не совпадает с карточкой")
    if db.utcnow() > approval.expires_at:
        approval.status = "expired"
        db.save(engine, approval)
        _clear_renewal_flag(engine, approval)
        raise HTTPException(410, "Срок подтверждения истёк — запросите заново")
    if req.decision == "reject":
        approval.status = "rejected"
        db.save(engine, approval)
        _clear_renewal_flag(engine, approval)
        audit.log_event(engine, deps.active_id, "approval_rejected",
                        {"approval_id": approval.id, "kind": approval.kind})
        return ApprovalResponse(approved=False,
                                 reply="Операция отменена, ничего не списано.")
    # --- approve: исполняем ---
    profile = deps.profiles.get(subscriber.tenant_id, deps.active_profile)
    if approval.kind == "refund":
        result = await _execute_refund(deps, profile, subscriber, approval)
    elif approval.kind == "renewal":
        from app.core.scheduler import run_renewal_now
        result = await run_renewal_now(deps, approval.subscription_id,
                                       source="approval")
    else:
        raise HTTPException(400, f"Неизвестный вид: {approval.kind}")
    approval.status = "consumed"
    db.save(engine, approval)
    if result.get("ok"):
        reply = ("Возврат создан. Отслеживаем статус и чек."
                 if approval.kind == "refund"
                 else "Продление списано. Отслеживаем статус и чек.")
        cards = []
    else:
        reply = f"Не удалось выполнить операцию: {result.get('error', '')}"
        cards = [{"type": "error", "code": result.get("error_code", "E_MCP_ERROR"),
                  "text": result.get("error", "")}]
    audit.log_event(engine, deps.active_id, "approval_consumed",
                    {"approval_id": approval.id, "kind": approval.kind,
                     "ok": bool(result.get("ok"))})
    return ApprovalResponse(approved=True, reply=reply, cards=cards)


def _clear_renewal_flag(engine, approval) -> None:
    """Отказ/истечение: снять блокировку продления (renewal_in_flight)."""
    if approval.kind != "renewal" or not approval.subscription_id:
        return
    sub = db.get_subscription_by_id(engine, approval.subscription_id)
    if sub is None or not sub.renewal_in_flight:
        return
    sub.renewal_in_flight = False
    db.save(engine, sub)


def _current_subscriber(request: Request, deps):
    """Покупатель по X-Session-Id (виджет передаёт session_id)."""
    session_id = request.headers.get("X-Session-Id", "")
    subscriber = db.get_subscriber(deps.engine, session_id) if session_id else None
    if subscriber is None:
        raise HTTPException(400, "Заголовок X-Session-Id обязателен и должен "
                                 "существовать (создаётся в /api/chat)")
    return subscriber


async def _execute_refund(deps, profile, subscriber, approval) -> dict:
    """create_refund: повторная проверка остатка и успешности платежа."""
    engine = deps.engine
    args = json.loads(approval.args)
    payment = None
    for op in db.operations_for_subscriber(engine, subscriber.id,
                                            kind="payment"):
        if op.mcp_id == args.get("payment_id") and op.status == "succeeded":
            payment = {"id": op.mcp_id, "amount": op.amount,
                       "status": op.status, "tariff_id": op.tariff_id,
                       "email": subscriber.email}
            break
    if payment is None:
        return {"ok": False, "error_code": "E_PAYMENT_NOT_SUCCEEDED",
                "error": "Платёж не найден или не успешен"}
    refunds = db.refunds_for_payment(engine, payment["id"])
    chk = guardrails.validate_refund_args(
        profile=profile, raw_args=args, payment=payment, refunds=refunds,
        now=db.utcnow())
    if not chk.ok:
        return {"ok": False, "error_code": chk.error_code,
                "error": chk.human_text}
    client = deps.mcp.get(subscriber.tenant_id) or deps.active_mcp()
    if client is None or not await client.ensure():
        return {"ok": False, "error_code": "E_MCP_UNAVAILABLE",
                "error": "MCP недоступен"}
    try:
        data = await client.call("create_refund", chk.args)
    except Exception as e:
        return {"ok": False, "error_code": "E_MCP_ERROR",
                "error": str(e)[:200]}
    sub = db.get_subscription(engine, subscriber.id)
    now = db.utcnow()
    op = Operation(subscriber_id=subscriber.id,
                   subscription_id=sub.id if sub else None,
                   kind="refund", tariff_id=payment["tariff_id"],
                   mcp_id=str(data.get("id")), refund_of_payment=payment["id"],
                   amount=chk.args["amount"]["value"],
                   status=str(data.get("status") or "pending"),
                   source="approval", created_at=now, updated_at=now)
    db.save(engine, op)
    if deps.metrics is not None:
        deps.metrics.record_mcp(ok=True)
    return {"ok": True, "refund_id": data.get("id"),
            "status": data.get("status")}
