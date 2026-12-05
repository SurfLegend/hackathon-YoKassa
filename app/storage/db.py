"""SQLite: движок, инициализация, простые CRUD-хелперы. Время — наивный UTC."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine, select

from app.storage.models import Approval, Operation, Subscription, Subscriber, Tenant


def utcnow() -> datetime:
    """Текущее время в UTC с таймзоной (единая конвенция всей БД)."""
    return datetime.now(timezone.utc)


def init_db(path: str) -> Engine:
    """Создать SQLite-движок и таблицы. expire_on_commit=False: объекты
    можно менять и сохранять после сессии."""
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    engine = create_engine(f"sqlite:///{path}",
                           connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    return engine


def _session(engine: Engine) -> "Session":
    """Сессия с expire_on_commit=False: оторванные объекты остаются живыми."""
    return Session(engine, expire_on_commit=False)


def save(engine: Engine, obj) -> None:
    """Записать/обновить объект."""
    with _session(engine) as session:
        session.add(obj)
        session.commit()


def get_subscriber(engine: Engine, session_id: str) -> Subscriber | None:
    """Покупатель по id чат-сессии."""
    with _session(engine) as session:
        return session.exec(
            select(Subscriber).where(Subscriber.session_id == session_id)).first()


def get_subscriber_by_id(engine: Engine, subscriber_id: int) -> Subscriber | None:
    with _session(engine) as session:
        return session.get(Subscriber, subscriber_id)


def get_or_create_subscriber(engine: Engine, session_id: str,
                             tenant_id: str) -> Subscriber:
    """Покупатель для сессии (MVP: один клиент — один активный профиль)."""
    existing = get_subscriber(engine, session_id)
    if existing is not None:
        return existing
    subscriber = Subscriber(session_id=session_id, tenant_id=tenant_id)
    save(engine, subscriber)
    return subscriber


def get_subscription(engine: Engine, subscriber_id: int) -> Subscription | None:
    """Подписка покупателя (MVP: одна на покупателя)."""
    with _session(engine) as session:
        return session.exec(
            select(Subscription).where(
                Subscription.subscriber_id == subscriber_id)).first()


def get_subscription_by_id(engine: Engine, sub_id: int) -> Subscription | None:
    with _session(engine) as session:
        return session.get(Subscription, sub_id)


def get_approval(engine: Engine, approval_id: int) -> Approval | None:
    with _session(engine) as session:
        return session.get(Approval, approval_id)


def pending_operations(engine: Engine,
                       horizon: timedelta | None = None) -> list[Operation]:
    """Операции для поллера: все неоконченные (старые — для пометки
    expired) + succeeded в окне ожидания (поллинг чека)."""
    cutoff = utcnow() - (horizon or timedelta(seconds=600))
    from sqlalchemy import and_, or_
    stmt = select(Operation).where(
        or_(Operation.status.in_(["created", "waiting", "pending"]),
            and_(Operation.status == "succeeded",
                 Operation.created_at >= cutoff)))
    with _session(engine) as session:
        return list(session.exec(stmt).all())


def due_subscriptions(engine: Engine, now: datetime) -> list[tuple[Subscription, Subscriber]]:
    """Подписки, пришедшие срок продления, с их покупателями."""
    stmt = (select(Subscription, Subscriber)
            .where(Subscription.state == "ACTIVE",
                   Subscription.next_charge_at <= now,
                   Subscription.subscriber_id == Subscriber.id))
    with _session(engine) as session:
        return list(session.exec(stmt).all())


def refunds_for_payment(engine: Engine, mcp_payment_id: str) -> list[dict]:
    """Прошлые возвраты по платежу (amount + status) для расчёта остатка."""
    stmt = select(Operation).where(
        Operation.kind == "refund",
        Operation.refund_of_payment == mcp_payment_id,
        Operation.status.in_(["succeeded", "pending"]))
    with _session(engine) as session:
        ops = list(session.exec(stmt).all())
    return [{"id": o.mcp_id, "amount": o.amount, "status": o.status} for o in ops]


def operations_for_subscriber(engine: Engine, subscriber_id: int,
                              kind: str | None = None) -> list[Operation]:
    """Операции покупателя по убыванию времени."""
    stmt = select(Operation).where(Operation.subscriber_id == subscriber_id)
    if kind is not None:
        stmt = stmt.where(Operation.kind == kind)
    stmt = stmt.order_by(Operation.created_at.desc())
    with _session(engine) as session:
        return list(session.exec(stmt).all())


def pending_approvals_for_sub(engine: Engine, subscription_id: int) -> list[Approval]:
    """Ожидающие подтверждения по подписке."""
    stmt = select(Approval).where(
        Approval.subscription_id == subscription_id,
        Approval.status == "pending")
    with _session(engine) as session:
        return list(session.exec(stmt).all())


def sync_tenants(engine: Engine, profiles: dict) -> None:
    """Upsert строк Tenant из загруженных YAML-профилей."""
    with _session(engine) as session:
        for profile in profiles.values():
            tenant = session.get(Tenant, profile.id)
            if tenant is None:
                tenant = Tenant(id=profile.id)
                session.add(tenant)
            tenant.name = profile.name
            tenant.shop_id = profile.shop_id
            tenant.auto_approve_renewals = profile.auto_approve_renewals
            session.commit()
