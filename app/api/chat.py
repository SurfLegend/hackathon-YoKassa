"""POST /api/chat (агентский цикл) и GET /api/state (состояние виджета)."""
from __future__ import annotations

import time
from collections import deque

from fastapi import APIRouter, HTTPException, Request

from app.agent.loop import AgentLoop
from app.integrations.llm_client import LLMError
from app.schemas import ChatRequest, ChatResponse, StateResponse
from app.storage import db

router = APIRouter()
_RATE_LIMIT = 20  # сообщений в минуту на сессию
_rate: dict[str, deque] = {}


def _rate_ok(session_id: str) -> bool:
    """Простой скользящий rate-limit на сессию."""
    now = time.monotonic()
    window = _rate.setdefault(session_id, deque())
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= _RATE_LIMIT:
        return False
    window.append(now)
    return True


@router.post("/api/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, request: Request) -> ChatResponse:
    """Один ход диалога: LLM + MCP-инструменты (≤ 6 шагов)."""
    deps = request.app.state.deps
    if deps.llm is None:
        raise HTTPException(503, "LLM не настроена: задайте LLM_MODEL в .env")
    if not _rate_ok(req.session_id):
        raise HTTPException(429, "Слишком много сообщений (лимит 20/мин)")
    loop = deps.loop or AgentLoop(deps)
    try:
        reply, cards = await loop.run(req.session_id, req.message,
                                      time.monotonic())
    except LLMError as e:
        raise HTTPException(502, f"LLM недоступна: {e}")
    return ChatResponse(reply=reply, cards=cards)


@router.get("/api/state", response_model=StateResponse)
async def state(request: Request) -> StateResponse:
    """Состояние сессии для поллинга виджета: подписка, операции, approval-и."""
    deps = request.app.state.deps
    session_id = request.query_params.get("session_id", "")
    profile = deps.active_profile
    subscriber = (db.get_subscriber(deps.engine, session_id)
                  if session_id else None)
    result = StateResponse(tenant=profile.id, tenant_name=profile.name,
                           subscriber=None, subscription=None,
                           operations=[], approvals=[])
    if subscriber is None:
        return result
    sub = db.get_subscription(deps.engine, subscriber.id)
    result.subscriber = {"email": subscriber.email,
                         "consent": bool(subscriber.consent_at)}
    if sub is not None:
        result.subscription = {
            "id": sub.id, "state": sub.state, "tariff_id": sub.tariff_id,
            "next_charge_at": sub.next_charge_at,
            "payment_method_saved": bool(sub.payment_method_id),
            "last_payment_id": sub.last_payment_id}
    ops = db.operations_for_subscriber(deps.engine, subscriber.id)[:10]
    result.operations = [{"id": o.id, "kind": o.kind, "amount": o.amount,
                          "status": o.status, "receipt_status": o.receipt_status,
                          "mcp_id": o.mcp_id, "created_at": o.created_at,
                          "fiscal_document_number": o.fiscal_document_number,
                          "fiscal_storage_number": o.fiscal_storage_number,
                          "fiscal_attribute": o.fiscal_attribute,
                          "registered_at": o.registered_at}
                         for o in ops]
    if sub is not None:
        approvals = db.pending_approvals_for_sub(deps.engine, sub.id)
        result.approvals = [{"id": a.id, "kind": a.kind, "amount": a.amount,
                             "args_hash": a.args_hash,
                             "expires_at": a.expires_at}
                            for a in approvals]
    return result
