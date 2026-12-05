"""«Продли» — FastAPI: веб-виджет, API, фоновые задачи (scheduler/poller).

Без бизнес-логики: инициализация, маршруты, статика. См. docs/architecture.md.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.agent.loop import AgentLoop
from app.api import admin, approvals, chat
from app.config import AppDeps, Settings, get_token, load_profiles
from app.core import poller, scheduler
from app.integrations.llm_client import LLMClient, LLMError
from app.integrations.mcp_client import MCPError, YooKassaMCP
from app.metrics import Metrics
from app.storage import audit, db

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("prodli")
BASE_DIR = Path(__file__).resolve().parent.parent


def _mcp_audit_cb(deps: AppDeps):
    """Колбэк аудита для YooKassaMCP (аргументы — уже redacted внутри)."""
    def callback(tenant_id: str, tool: str, args: dict, ok: bool,
                 latency: float, object_id: str | None,
                 error: str | None = None) -> None:
        audit.log_call(deps.engine, tenant_id, tool, args, ok, latency,
                       object_id, error)
        if deps.metrics is not None:
            deps.metrics.record_mcp(ok)
    return callback


async def _connect_mcp(deps: AppDeps) -> None:
    """Подключить MCP для всех профилей; ошибка не роняет старт."""
    for tenant_id, profile in deps.profiles.items():
        token = get_token(profile)
        if not token:
            log.warning("Тенант %s: env %s не задан — MCP недоступен",
                        tenant_id, profile.mcp_token_env)
            continue
        client = YooKassaMCP(tenant_id, deps.settings.mcp_url, token,
                             audit=_mcp_audit_cb(deps),
                             timeout=deps.settings.mcp_timeout,
                             transport=deps.settings.mcp_transport)
        deps.mcp[tenant_id] = client
        try:
            await client.connect()
            tools = await client.list_tools()
            log.info("MCP подключён: %s (%d инструментов)", tenant_id, len(tools))
        except BaseException as e:
            # Нормальный случай при заглушках/обрыве сети/сбое MCP-SDK
            # (anyio CancelledError не является Exception): старт не роняем,
            # вызовы операций будут делать авто-reconnect (см. ensure()).
            log.warning("MCP %s недоступен: %s", tenant_id, e)
            with suppress(BaseException):
                await client.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Старт: БД, профили, LLM, MCP, фоновые задачи; выход: закрытие."""
    settings = Settings()
    if settings.admin_token == "dev-admin-token":
        log.warning("ADMIN_TOKEN имеет значение по умолчанию — замените "
                    "его в .env перед публикацией на сеть")
    deps = AppDeps(settings=settings)
    deps.profiles = load_profiles(settings)
    if settings.active_tenant not in deps.profiles:
        raise SystemExit(f"ACTIVE_TENANT '{settings.active_tenant}' не найден "
                         f"в {settings.tenants_dir} (есть: "
                         f"{', '.join(deps.profiles)})")
    deps.active_id = settings.active_tenant
    deps.metrics = Metrics()
    deps.engine = db.init_db(settings.db_path)
    db.sync_tenants(deps.engine, deps.profiles)
    if settings.llm_model:
        try:
            deps.llm = LLMClient(settings.llm_base_url, settings.llm_api_key,
                                  settings.llm_model,
                                  settings.llm_model_fallback)
        except LLMError as e:
            log.warning("LLM не инициализирована: %s", e)
    else:
        log.warning("LLM_MODEL не задан — /api/chat будет отвечать 503")
    await _connect_mcp(deps)
    deps.loop = AgentLoop(deps)
    app.state.deps = deps
    stop = asyncio.Event()
    deps.stop_event = stop
    tasks = [asyncio.create_task(scheduler.run_loop(deps, stop)),
             asyncio.create_task(poller.run_loop(deps, stop))]
    log.info("Старт завершён: tenant=%s, demo_mode=%s",
             deps.active_id, settings.demo_mode)
    try:
        yield
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for client in deps.mcp.values():
            await client.close()
        if deps.llm is not None:
            await deps.llm.close()


def create_app() -> FastAPI:
    """Собрать приложение: API-роутеры + статика web/."""
    app = FastAPI(title="Продли", version="0.1.0", lifespan=lifespan)
    app.include_router(chat.router)
    app.include_router(approvals.router)
    app.include_router(admin.router)

    @app.get("/api/health")
    async def health() -> JSONResponse:
        """Здоровье (также /healthz — алиас по spec)."""
        return JSONResponse({"status": "ok", "service": "prodli"})

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        """Алиас /healthz из spec.md."""
        return JSONResponse({"status": "ok"})

    app.mount("/", StaticFiles(directory=str(BASE_DIR / "web"), html=True),
              name="web")
    return app


app = create_app()
