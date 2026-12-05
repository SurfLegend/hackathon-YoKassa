"""SQLModel-таблицы (SQLite). Суммы — строки (Decimal → TEXT), не float."""
from __future__ import annotations

from datetime import datetime

from sqlmodel import Field, SQLModel


class Tenant(SQLModel, table=True):
    """Клиент (магазин): дублирует YAML-профиль для БД/админки."""

    id: str | None = Field(default=None, primary_key=True)
    name: str = ""
    shop_id: str = ""
    active: bool = False
    auto_approve_renewals: bool = True


class Subscriber(SQLModel, table=True):
    """Покупатель: контакт для чека и согласие на сохранение карты."""

    id: int | None = Field(default=None, primary_key=True)
    session_id: str = Field(index=True, unique=True)
    tenant_id: str
    email: str | None = None
    consent_at: datetime | None = None
    consent_text_version: str = "v1"


class Subscription(SQLModel, table=True):
    """Подписка: состояние, сохранённый способ оплаты, расписание (наше)."""

    id: int | None = Field(default=None, primary_key=True)
    subscriber_id: int = Field(foreign_key="subscriber.id", index=True)
    tariff_id: str
    state: str = "NEW"
    payment_method_id: str | None = None
    first_payment_id: str | None = None
    last_payment_id: str | None = None
    next_charge_at: datetime | None = None
    renewal_in_flight: bool = False
    created_at: datetime
    updated_at: datetime


class Operation(SQLModel, table=True):
    """Платёж или возврат: mcp-id, статусы, фискальные реквизиты, тайминги."""

    id: int | None = Field(default=None, primary_key=True)
    subscriber_id: int = Field(foreign_key="subscriber.id", index=True)
    subscription_id: int | None = Field(foreign_key="subscription.id", default=None)
    kind: str  # payment | refund
    tariff_id: str
    mcp_id: str | None = None
    refund_of_payment: str | None = None  # mcp-id оригинального платежа (для refund)
    amount: str = "0.00"
    status: str = "created"  # created|waiting|succeeded|canceled|expired|failed
    receipt_status: str | None = None
    receipt_checks: int = 0
    fiscal_document_number: str | None = None
    fiscal_storage_number: str | None = None
    fiscal_attribute: str | None = None
    registered_at: datetime | None = None
    source: str = "chat"  # chat|scheduler|admin|approval
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime


class Approval(SQLModel, table=True):
    """Одноразовое подтверждение человеком критичной операции."""

    id: int | None = Field(default=None, primary_key=True)
    subscriber_id: int = Field(foreign_key="subscriber.id", index=True)
    subscription_id: int | None = None
    kind: str  # refund | renewal
    args_hash: str
    args: str  # нормализованные JSON-аргументы операции
    amount: str
    status: str = "pending"  # pending|approved|rejected|expired|consumed
    expires_at: datetime
    created_at: datetime


class AuditLog(SQLModel, table=True):
    """Журнал: вызовы MCP (после redaction), переходы состояний, guardrails."""

    id: int | None = Field(default=None, primary_key=True)
    ts: datetime
    tenant_id: str | None = None
    kind: str  # mcp_call | state | guardrail | system
    detail: str = ""  # JSON
