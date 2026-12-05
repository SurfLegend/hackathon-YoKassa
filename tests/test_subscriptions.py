"""Тесты конечного автомата подписки (spec 4.5)."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from app.core import guardrails, subscriptions
from app.storage import db

NOW = db.utcnow()


def _mk_sub(state: str):
    """Подписка без БД: простой объект с полями автомата."""
    return SimpleNamespace(state=state, payment_method_id=None,
                           first_payment_id=None, last_payment_id=None,
                           next_charge_at=None, renewal_in_flight=False)


def test_full_happy_path():
    """NEW → AWAITING → ACTIVE → RENEWAL_PENDING → ACTIVE."""
    sub = _mk_sub("NEW")
    assert subscriptions.transition(sub, "first_payment_created", {}) is None
    assert sub.state == "AWAITING_FIRST_PAYMENT"
    assert subscriptions.transition(sub, "first_payment_succeeded",
                                    {"payment_id": "p1",
                                     "payment_method_id": "pm1",
                                     "period_seconds": 120, "now": NOW}) is None
    assert sub.state == "ACTIVE"
    assert sub.payment_method_id == "pm1"
    assert sub.next_charge_at == NOW + timedelta(seconds=120)

    assert subscriptions.transition(sub, "renewal_due", {}) is None
    assert sub.state == "RENEWAL_PENDING"
    assert subscriptions.transition(sub, "renewal_succeeded",
                                    {"payment_id": "p2",
                                     "payment_method_id": "pm1",
                                     "period_seconds": 120, "now": NOW}) is None
    assert sub.state == "ACTIVE"
    assert sub.next_charge_at == NOW + timedelta(seconds=240)


def test_renewal_failure_goes_past_due():
    sub = _mk_sub("RENEWAL_PENDING")
    sub.renewal_in_flight = True
    assert subscriptions.transition(sub, "renewal_failed",
                                    {"now": NOW}) is None
    assert sub.state == "PAST_DUE"
    assert sub.renewal_in_flight is False


def test_full_refund_cancels():
    sub = _mk_sub("ACTIVE")
    assert subscriptions.transition(sub, "period_fully_refunded",
                                    {"now": NOW}) is None
    assert sub.state == "CANCELED"


def test_renewal_canceled_returns_active():
    """Срыв продления (MCP недоступен) — подписка возвращается в ACTIVE."""
    sub = _mk_sub("RENEWAL_PENDING")
    assert subscriptions.transition(sub, "renewal_canceled", {"now": NOW}) is None
    assert sub.state == "ACTIVE"


def test_invalid_transition_returns_code():
    sub = _mk_sub("CANCELED")
    code = subscriptions.transition(sub, "renewal_due", {})
    assert code is not None and code.startswith("E_INVALID_TRANSITION_")
    assert sub.state == "CANCELED"


def test_is_due():
    due = _mk_sub("ACTIVE")
    due.next_charge_at = NOW - timedelta(seconds=1)
    not_due = _mk_sub("ACTIVE")
    not_due.next_charge_at = NOW + timedelta(seconds=1)
    other = _mk_sub("RENEWAL_PENDING")
    other.next_charge_at = NOW - timedelta(seconds=1)
    assert subscriptions.is_due(due, NOW)
    assert not subscriptions.is_due(not_due, NOW)
    assert not subscriptions.is_due(other, NOW)


def test_double_charge_helper():
    sub = _mk_sub("ACTIVE")
    sub.next_charge_at = NOW + timedelta(hours=1)
    sub.payment_method_id = "pm1"
    assert guardrails.check_double_charge(
        sub, NOW, "renewal") == "E_DOUBLE_CHARGE"
    assert guardrails.check_double_charge(
        sub, NOW, "renewal", allow_early=True) is None
    sub2 = _mk_sub("AWAITING_FIRST_PAYMENT")
    assert guardrails.check_double_charge(sub2, NOW, "first") \
        == "E_DOUBLE_CHARGE"
