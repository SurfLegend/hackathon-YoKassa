"""Тесты guardrails: суммы из каталога, остатки, антидубль, согласия (spec 4.4)."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from app.core import guardrails
from app.storage import db
from tests.conftest import make_payment_op, make_refund_op, make_subscriber, make_subscription

NOW = db.utcnow()


def _ctx(deps):
    """Покупатель с согласием и ACTIVE-подпиской (срок продления — прошёл)."""
    subscriber = make_subscriber(deps, email="buyer@example.com", consent=True)
    sub = make_subscription(deps, subscriber, state="ACTIVE",
                            next_charge_at=NOW - timedelta(seconds=1))
    make_payment_op(deps, subscriber, sub, mcp_id="pay_1")
    return subscriber, sub


def test_amount_not_in_catalog(deps):
    subscriber, sub = _ctx(deps)
    chk = guardrails.normalize_payment_args(
        profile=deps.active_profile,
        raw_args={"amount": {"value": "500.00", "currency": "RUB"},
                  "description": "какая-то услуга"},
        subscriber=subscriber, sub=None, now=NOW)
    assert not chk.ok
    assert chk.error_code == "E_AMOUNT_NOT_IN_CATALOG"
    assert "399.00" in chk.human_text


def test_first_payment_ok_args(deps):
    """Валидные args: сумма из каталога, чек full_prepayment, required."""
    subscriber, _ = _ctx(deps)
    chk = guardrails.normalize_payment_args(
        profile=deps.active_profile,
        raw_args={"amount": {"value": "399.00", "currency": "RUB"},
                  "description": "Первый месяц"},
        subscriber=subscriber, sub=None, now=NOW)
    assert chk.ok
    assert chk.args["amount"] == {"value": "399.00", "currency": "RUB"}
    assert chk.args["save_payment_method"] == "required"
    assert chk.args["receipt"]["items"][0]["payment_mode"] == "full_prepayment"
    assert chk.args["receipt"]["customer"] == {"email": "buyer@example.com"}
    assert "payment_method_id" not in chk.args


def test_consent_missing(deps):
    subscriber = make_subscriber(deps, email="buyer@example.com", consent=False)
    chk = guardrails.normalize_payment_args(
        profile=deps.active_profile,
        raw_args={"amount": {"value": "399.00", "currency": "RUB"}},
        subscriber=subscriber, sub=None, now=NOW)
    assert not chk.ok and chk.error_code == "E_CONSENT_MISSING"


def test_receipt_contact_missing(deps):
    subscriber = make_subscriber(deps, email=None, consent=True)
    chk = guardrails.normalize_payment_args(
        profile=deps.active_profile,
        raw_args={"amount": {"value": "399.00", "currency": "RUB"}},
        subscriber=subscriber, sub=None, now=NOW)
    assert not chk.ok and chk.error_code == "E_RECEIPT_CONTACT"


def test_renewal_without_payment_method(deps):
    subscriber = make_subscriber(deps, email="b@example.com", consent=True)
    sub = make_subscription(deps, subscriber, state="ACTIVE", pmid=None)
    chk = guardrails.normalize_payment_args(
        profile=deps.active_profile,
        raw_args={"amount": {"value": "399.00", "currency": "RUB"},
                  "payment_method_id": "pm_fake"},
        subscriber=subscriber, sub=sub, now=NOW)
    assert not chk.ok and chk.error_code == "E_NO_PAYMENT_METHOD"


def test_double_charge_before_due(deps):
    subscriber, sub = _ctx(deps)
    sub.next_charge_at = NOW + timedelta(hours=1)
    chk = guardrails.normalize_payment_args(
        profile=deps.active_profile,
        raw_args={"amount": {"value": "399.00", "currency": "RUB"},
                  "payment_method_id": "pm_test_1"},
        subscriber=subscriber, sub=sub, now=NOW)
    assert not chk.ok and chk.error_code == "E_DOUBLE_CHARGE"


def test_double_charge_in_flight(deps):
    subscriber, sub = _ctx(deps)
    sub.renewal_in_flight = True
    chk = guardrails.normalize_payment_args(
        profile=deps.active_profile,
        raw_args={"amount": {"value": "399.00", "currency": "RUB"},
                  "payment_method_id": "pm_test_1"},
        subscriber=subscriber, sub=sub, now=NOW)
    assert not chk.ok and chk.error_code == "E_DOUBLE_CHARGE"


def test_renewal_ok_args(deps):
    """Продление: payment_method_id нормализуется из БД, чек новый."""
    subscriber, sub = _ctx(deps)
    chk = guardrails.normalize_payment_args(
        profile=deps.active_profile,
        raw_args={"amount": {"value": "399.00", "currency": "RUB"},
                  "payment_method_id": "pm_из_бд"},
        subscriber=subscriber, sub=sub, now=NOW)
    assert chk.ok
    assert chk.args["payment_method_id"] == "pm_test_1"
    assert chk.args["receipt"]["customer"] == {"email": "buyer@example.com"}


def test_refund_payment_not_succeeded(deps):
    subscriber, sub = _ctx(deps)
    payment = {"id": "pay_1", "amount": "399.00", "status": "canceled",
               "tariff_id": "month", "email": "buyer@example.com"}
    chk = guardrails.validate_refund_args(
        profile=deps.active_profile,
        raw_args={"payment_id": "pay_1",
                  "amount": {"value": "100.00", "currency": "RUB"}},
        payment=payment, refunds=[], now=NOW)
    assert not chk.ok and chk.error_code == "E_PAYMENT_NOT_SUCCEEDED"


def test_refund_exceeds_remaining(deps):
    """Возврат > остатка → E_REFUND_EXCEEDS_REMAINING + suggested_max."""
    subscriber, sub = _ctx(deps)
    make_payment_op(deps, subscriber, sub, amount="399.00", mcp_id="pay_1")
    make_refund_op(deps, subscriber, sub, "200.00", "pay_1", "pending")
    payment = {"id": "pay_1", "amount": "399.00", "status": "succeeded",
               "tariff_id": "month", "email": "buyer@example.com"}
    refunds = db.refunds_for_payment(deps.engine, "pay_1")
    chk = guardrails.validate_refund_args(
        profile=deps.active_profile,
        raw_args={"payment_id": "pay_1",
                  "amount": {"value": "300.00", "currency": "RUB"}},
        payment=payment, refunds=refunds, now=NOW)
    assert not chk.ok
    assert chk.error_code == "E_REFUND_EXCEEDS_REMAINING"
    assert chk.suggested_max == "199.00"


def test_refund_ok_args(deps):
    subscriber, sub = _ctx(deps)
    make_payment_op(deps, subscriber, sub, amount="399.00", mcp_id="pay_1")
    payment = {"id": "pay_1", "amount": "399.00", "status": "succeeded",
               "tariff_id": "month", "email": "buyer@example.com"}
    chk = guardrails.validate_refund_args(
        profile=deps.active_profile,
        raw_args={"payment_id": "pay_1",
                  "amount": {"value": "399.00", "currency": "RUB"}},
        payment=payment, refunds=[], now=NOW)
    assert chk.ok
    assert chk.args["payment_id"] == "pay_1"
    assert chk.args["amount"]["value"] == "399.00"
    assert chk.args["receipt"]["items"][0]["payment_mode"] == "full_payment"


def test_compute_remaining_counts_pending():
    """Остаток учитывает и succeeded, и pending возвраты."""
    remaining = guardrails.compute_remaining(
        Decimal("399.00"),
        [{"amount": "100.00", "status": "succeeded"},
         {"amount": "50.00", "status": "pending"},
         {"amount": "999.00", "status": "canceled"}])
    assert remaining == Decimal("249.00")
