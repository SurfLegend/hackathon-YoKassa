"""Админ-API (заголовком X-Admin-Token): метрики, профили, журнал, триггеры."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from app.core.scheduler import run_renewal_now
from app.storage import audit, db

router = APIRouter(prefix="/api/admin")


def _auth(request: Request, deps) -> None:
    """Проверка админ-токена из заголовка X-Admin-Token."""
    token = request.headers.get("X-Admin-Token", "")
    if not token or token != deps.settings.admin_token:
        raise HTTPException(403, "Неверный админ-токен")


@router.get("/overview")
async def overview(request: Request) -> dict:
    """Сводка: активный клиент, подписки, ожидающие операции/approval-и."""
    deps = request.app.state.deps
    _auth(request, deps)
    engine = deps.engine
    profile = deps.active_profile
    with db._session(engine) as session:
        subs = list(session.exec(db.select(
            db.Subscription)).all())
        subs_data = [{"id": s.id, "state": s.state, "tariff_id": s.tariff_id,
                      "next_charge_at": s.next_charge_at,
                      "payment_method_saved": bool(s.payment_method_id),
                      "updated_at": s.updated_at} for s in subs]
        ops_pending = list(session.exec(db.select(db.Operation).where(
            db.Operation.status.in_(["created", "waiting", "pending",
                                     "succeeded"]))).all())
        approvals_pending = list(session.exec(db.select(db.Approval).where(
            db.Approval.status == "pending")).all())
    return {"tenant": profile.id, "tenant_name": profile.name,
            "demo_mode": deps.settings.demo_mode,
            "mcp_connected": bool(deps.active_mcp()
                                  and deps.active_mcp().connected),
            "subscriptions": subs_data,
            "operations_pending": len(ops_pending),
            "approvals_pending": len(approvals_pending)}


@router.get("/tenants")
async def tenants(request: Request) -> list[dict]:
    """Список профилей и активный."""
    deps = request.app.state.deps
    _auth(request, deps)
    return [{"id": p.id, "name": p.name, "shop_id": p.shop_id,
             "active": p.id == deps.active_id,
             "auto_approve_renewals": p.auto_approve_renewals,
             "tariffs": [{"id": t.id, "name": t.name,
                          "amount": f"{t.amount:.2f}",
                          "period_seconds": t.period(deps.settings.demo_mode)}
                         for t in p.tariffs]}
            for p in deps.profiles.values()]


@router.post("/tenants/{tenant_id}/activate")
async def activate(tenant_id: str, request: Request) -> dict:
    """Переключить активный профиль (тиражируемость без кода)."""
    deps = request.app.state.deps
    _auth(request, deps)
    if tenant_id not in deps.profiles:
        raise HTTPException(404, f"Профиль {tenant_id} не найден")
    old = deps.active_mcp()
    if old is not None:
        await old.close()
    client = deps.mcp.get(tenant_id)
    if client is not None and not client.connected:
        from app.integrations.mcp_client import MCPError
        try:
            await client.connect()
            await client.list_tools()
        except MCPError:
            pass
    deps.active_id = tenant_id
    audit.log_event(deps.engine, tenant_id, "system",
                    {"event": "tenant_activated"})
    return {"active": tenant_id,
            "mcp_connected": bool(client and client.connected)}


@router.post("/renew/{subscription_id}")
async def renew(subscription_id: int, request: Request) -> dict:
    """Кнопка «Продлить сейчас»: тот же код-путь, что у планировщика."""
    deps = request.app.state.deps
    _auth(request, deps)
    return await run_renewal_now(deps, subscription_id, source="admin")


@router.get("/audit")
async def audit_log(request: Request, limit: int = 100) -> list[dict]:
    """Журнал вызовов MCP и событий (аргументы после redaction)."""
    deps = request.app.state.deps
    _auth(request, deps)
    return audit.recent(deps.engine, limit=min(limit, 500))


@router.get("/metrics")
async def metrics(request: Request) -> dict:
    """Агрегаты метрик (Ц1/Ц3/Ц6/Ц7)."""
    deps = request.app.state.deps
    _auth(request, deps)
    return deps.metrics.summary() if deps.metrics else {}


@router.get("/mcp/tools")
async def mcp_tools(request: Request) -> list[dict]:
    """Инструменты MCP (allowlist) для проверки подключения."""
    deps = request.app.state.deps
    _auth(request, deps)
    client = deps.active_mcp()
    if client is None or not client.connected:
        return []
    return [{"name": t.name, "description": t.description,
             "input_schema": t.input_schema}
            for t in client.allowed_tools()]
