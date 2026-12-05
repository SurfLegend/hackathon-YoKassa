"""Аудит вызовов/событий и redaction чувствительных данных."""
from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import select

from app.storage import db
from app.storage.models import AuditLog

SECRET_KEYS = {"authorization", "token", "mcp_token", "api_key",
               "mcp_token_studio", "mcp_token_school"}
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-])@(\S+)")


def redact(value: Any) -> Any:
    """Рекурсивно скрыть секреты и усечь e-mail (первая буква + ***)."""
    if isinstance(value, dict):
        return {k: ("<redacted>" if str(k).lower() in SECRET_KEYS else redact(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        m = _EMAIL_RE.search(value)
        if m:
            return (value[:m.start()] + m.group(1)[0] + "***@" + m.group(2)
                    + value[m.end():])
    return value


def _event(kind: str, engine: Engine, detail: dict,
           tenant_id: str | None = None) -> None:
    row = AuditLog(ts=db.utcnow(), tenant_id=tenant_id, kind=kind,
                   detail=json.dumps(redact(detail), ensure_ascii=False,
                                     default=str))
    db.save(engine, row)


def log_call(engine: Engine, tenant_id: str, tool: str, args: dict,
             ok: bool, latency: float, object_id: str | None,
             error: str | None = None) -> None:
    """Записать вызов MCP в аудит (аргументы — только после redaction)."""
    _event("mcp_call", engine, {
        "tool": tool, "ok": ok, "latency": round(latency, 2),
        "object_id": object_id, "error": error,
        "args": redact(args),
    }, tenant_id=tenant_id)


def log_event(engine: Engine, tenant_id: str | None, kind: str,
              detail: dict) -> None:
    """Записать событие (переход состояния, guardrail-ошибка и т.п.)."""
    _event(kind, engine, detail, tenant_id=tenant_id)


def recent(engine: Engine, limit: int = 100) -> list[dict]:
    """Последние записи журнала для админки."""
    stmt = select(AuditLog).order_by(AuditLog.ts.desc()).limit(limit)
    with db._session(engine) as session:
        rows = list(session.exec(stmt).all())
    return [{"ts": r.ts.isoformat(), "tenant_id": r.tenant_id,
             "kind": r.kind, "detail": r.detail} for r in rows]
