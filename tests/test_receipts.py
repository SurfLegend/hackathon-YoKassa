"""Тесты сборки и валидации чеков (spec 4.3, справочник 54-ФЗ)."""
from __future__ import annotations

from decimal import Decimal

from app.core import receipts
from app.core.catalog import Tariff


def _tariff():
    return Tariff(id="month", name="Подписка", amount=Decimal("399.00"),
                  period_seconds=120, receipt_description="Подписка на месяц",
                  payment_mode="full_prepayment", vat_code=1)


def test_build_receipt_first_payment_fields():
    """Все обязательные поля, measure=piece, строка суммы, tax_system_code."""
    r = receipts.build_receipt(tariff=_tariff(), email="a@b.c",
                               amount=Decimal("399.00"), kind="first_payment",
                               tax_system_code=3)
    assert r["customer"] == {"email": "a@b.c"}
    item = r["items"][0]
    assert item["amount"] == {"value": "399.00", "currency": "RUB"}
    assert item["measure"] == "piece"
    assert item["vat_code"] == 1
    assert item["quantity"] == 1
    assert item["payment_subject"] == "service"
    assert item["payment_mode"] == "full_prepayment"  # предоплата за период
    assert 1 <= len(item["description"]) <= 128
    assert r["internet"] is True
    assert r["tax_system_code"] == 3
    assert receipts.validate_receipt(r, Decimal("399.00")) == []


def test_build_receipt_refund_uses_full_payment():
    """Чек возврата: payment_mode=full_payment, сумма = сумме возврата."""
    r = receipts.build_receipt(tariff=_tariff(), email="a@b.c",
                               amount=Decimal("199.00"), kind="refund",
                               tax_system_code=3,
                               refund_payment_mode="full_payment")
    assert r["items"][0]["payment_mode"] == "full_payment"
    assert r["items"][0]["amount"]["value"] == "199.00"
    assert receipts.validate_receipt(r, Decimal("199.00")) == []


def test_validate_receipt_sum_mismatch():
    """Σ позиций != сумме операции → E_RECEIPT_SUM_MISMATCH в списке."""
    r = receipts.build_receipt(tariff=_tariff(), email="a@b.c",
                               amount=Decimal("399.00"), kind="first_payment",
                               tax_system_code=3)
    r["items"][0]["amount"]["value"] = "100.00"
    errors = receipts.validate_receipt(r, Decimal("399.00"))
    assert any("сумма" in e for e in errors)


def test_validate_receipt_missing_contact():
    r = receipts.build_receipt(tariff=_tariff(), email="a@b.c",
                               amount=Decimal("399.00"), kind="first_payment",
                               tax_system_code=3)
    del r["customer"]["email"]
    assert any("customer" in e for e in
               receipts.validate_receipt(r, Decimal("399.00")))


def test_validate_receipt_bad_measure_and_vat():
    r = receipts.build_receipt(tariff=_tariff(), email="a@b.c",
                               amount=Decimal("399.00"), kind="first_payment",
                               tax_system_code=3)
    r["items"][0]["measure"] = "hour"
    r["items"][0]["vat_code"] = 13
    errors = receipts.validate_receipt(r, Decimal("399.00"))
    assert any("measure" in e for e in errors)
    assert any("vat_code" in e for e in errors)


def test_validate_receipt_long_description_and_bad_tsc():
    r = receipts.build_receipt(tariff=_tariff(), email="a@b.c",
                               amount=Decimal("399.00"), kind="first_payment",
                               tax_system_code=3)
    r["items"][0]["description"] = "x" * 129
    r["tax_system_code"] = 9
    r["internet"] = False
    errors = receipts.validate_receipt(r, Decimal("399.00"))
    assert any("description" in e for e in errors)
    assert any("tax_system_code" in e for e in errors)
    assert any("internet" in e for e in errors)


def test_amount_str_format():
    assert receipts.amount_str(Decimal("399")) == "399.00"
    assert receipts.amount_str(Decimal("399.5")) == "399.50"
