"""Конечный автомат подписки. Переходы — только по подтверждённым статусам MCP."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

STATE_NEW = "NEW"
STATE_AWAITING = "AWAITING_FIRST_PAYMENT"
STATE_ACTIVE = "ACTIVE"
STATE_RENEWAL_PENDING = "RENEWAL_PENDING"
STATE_PAST_DUE = "PAST_DUE"
STATE_CANCELED = "CANCELED"

STATES = {STATE_NEW, STATE_AWAITING, STATE_ACTIVE,
          STATE_RENEWAL_PENDING, STATE_PAST_DUE, STATE_CANCELED}

TRANSITIONS: dict[tuple[str, str], str] = {
    (STATE_NEW, "first_payment_created"): STATE_AWAITING,
    (STATE_AWAITING, "first_payment_succeeded"): STATE_ACTIVE,
    (STATE_AWAITING, "payment_failed"): STATE_NEW,
    (STATE_ACTIVE, "renewal_due"): STATE_RENEWAL_PENDING,
    (STATE_RENEWAL_PENDING, "renewal_succeeded"): STATE_ACTIVE,
    (STATE_ACTIVE, "renewal_succeeded"): STATE_ACTIVE,  # ранний продлённый (кнопка/аппрувал)
    (STATE_RENEWAL_PENDING, "renewal_failed"): STATE_PAST_DUE,
    (STATE_RENEWAL_PENDING, "renewal_canceled"): STATE_ACTIVE,
    (STATE_PAST_DUE, "renewal_due"): STATE_RENEWAL_PENDING,
    (STATE_ACTIVE, "period_fully_refunded"): STATE_CANCELED,
    (STATE_RENEWAL_PENDING, "period_fully_refunded"): STATE_CANCELED,
    (STATE_NEW, "cancel"): STATE_CANCELED,
    (STATE_AWAITING, "cancel"): STATE_CANCELED,
    (STATE_ACTIVE, "cancel"): STATE_CANCELED,
    (STATE_RENEWAL_PENDING, "cancel"): STATE_CANCELED,
    (STATE_PAST_DUE, "cancel"): STATE_CANCELED,
}


def transition(sub, event: str, payload: dict | None = None) -> str | None:
    """Выполнить переход sub.state по событию.

    Возвращает None при успехе или код E_INVALID_TRANSITION_<состояние>_<событие>.
    Побочные эффекты: установка payment_method_id, next_charge_at, in_flight.
    """
    payload = payload or {}
    key = (sub.state, event)
    if key not in TRANSITIONS:
        return f"E_INVALID_TRANSITION_{sub.state}_{event}"
    now = payload.get("now") or datetime.now(timezone.utc)
    sub.state = TRANSITIONS[key]
    period = int(payload.get("period_seconds", 0))
    if event == "first_payment_succeeded":
        sub.last_payment_id = payload.get("payment_id") or sub.last_payment_id
        if payload.get("payment_id"):
            sub.first_payment_id = payload["payment_id"]
        if payload.get("payment_method_id"):
            sub.payment_method_id = payload["payment_method_id"]
        sub.next_charge_at = now + timedelta(seconds=period)
    elif event == "renewal_succeeded":
        sub.last_payment_id = payload.get("payment_id") or sub.last_payment_id
        if payload.get("payment_method_id"):
            sub.payment_method_id = payload["payment_method_id"]
        base = sub.next_charge_at or now
        sub.next_charge_at = base + timedelta(seconds=period)
        sub.renewal_in_flight = False
    elif event == "renewal_failed":
        sub.renewal_in_flight = False
    return None


def is_due(sub, now: datetime) -> bool:
    """Подписка должна продлиться (ACTIVE и срок прошёл)."""
    return (sub.state == STATE_ACTIVE
            and sub.next_charge_at is not None
            and sub.next_charge_at <= now)


def advance_period(sub, period_seconds: int) -> None:
    """Сдвинуть next_charge_at на период (после успешного продления)."""
    if sub.next_charge_at is not None:
        sub.next_charge_at += timedelta(seconds=period_seconds)


def mark_in_flight(sub) -> None:
    """Пометить продление как in-flight (антидубль)."""
    sub.renewal_in_flight = True
