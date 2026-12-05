"""Сборка и валидация чеков (54-ФЗ) из тарифа. Чистые функции."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from app.core.catalog import Tariff

CURRENCY = "RUB"
MEASURE = "piece"  # единственная допустимая мера в хакатонной версии MCP
VALID_SUBJECTS = {"commodity", "service", "job", "payment",
                  "excise", "agent_commission", "another"}
VALID_MODES = {"full_prepayment", "partial_prepayment", "advance",
               "full_payment", "partial_payment", "credit", "credit_payment"}


def amount_str(value: Decimal) -> str:
    """Сумма строкой с точкой и ровно 2 знаками (требование ЮKassa)."""
    return f"{value:.2f}"


def build_receipt(*, tariff: Tariff, email: str, amount: Decimal, kind: str,
                  tax_system_code: int,
                  refund_payment_mode: str = "full_payment") -> dict:
    """Собрать чек для платежа/продления/возврата.

    kind: "first_payment" | "renewal" | "refund".
    Сумма позиции = сумме операции; для возврата — сумма возврата,
    payment_mode позиции — из refund_payment_mode (full_payment).
    """
    if kind == "refund":
        description = f"Возврат: {tariff.receipt_description}"[:128]
        mode = refund_payment_mode
    else:
        description = tariff.receipt_description[:128]
        mode = tariff.payment_mode
    return {
        "customer": {"email": email},
        "items": [{
            "description": description,
            "amount": {"value": amount_str(amount), "currency": CURRENCY},
            "vat_code": tariff.vat_code,
            "quantity": 1,
            "measure": MEASURE,
            "payment_subject": tariff.payment_subject,
            "payment_mode": mode,
        }],
        "internet": True,
        "tax_system_code": tax_system_code,
    }


def receipt_sum(receipt: dict) -> Decimal | None:
    """Сумма позиций чека; None, если позиции некорректны."""
    total = Decimal("0")
    for item in receipt.get("items") or []:
        try:
            total += Decimal(str((item.get("amount") or {}).get("value", "0")))
        except (InvalidOperation, ValueError, TypeError):
            return None
    return total


def validate_receipt(receipt: dict, operation_amount: Decimal) -> list[str]:
    """Проверить обязательные поля и Σ позиций = сумме операции.

    Возвращает список нарушений (пустой список = чек валиден).
    """
    errors: list[str] = []
    if not isinstance(receipt, dict):
        return ["receipt: должен быть объектом"]
    customer = receipt.get("customer") or {}
    if not (customer.get("email") or customer.get("phone")):
        errors.append("customer: требуется email или phone")
    items = receipt.get("items")
    if not isinstance(items, list) or not items:
        errors.append("items: нужен список из минимум 1 позиции")
        return errors
    if len(items) > 100:
        errors.append("items: не более 100 позиций")
    total = Decimal("0")
    for i, item in enumerate(items):
        desc = item.get("description") or ""
        if not 1 <= len(desc) <= 128:
            errors.append(f"items[{i}].description: 1..128 символов")
        value = Decimal("0")
        try:
            value = Decimal(str((item.get("amount") or {}).get("value", "0")))
        except (InvalidOperation, ValueError, TypeError):
            errors.append(f"items[{i}].amount.value: должна быть числом")
            continue
        if value < 0:
            errors.append(f"items[{i}].amount.value: не может быть отрицательной")
        total += value
        if item.get("measure") != MEASURE:
            errors.append(f"items[{i}].measure: допустимо только '{MEASURE}'")
        vat = item.get("vat_code")
        if not (isinstance(vat, int) and 1 <= vat <= 12):
            errors.append(f"items[{i}].vat_code: должен быть int 1..12")
        if item.get("payment_subject") not in VALID_SUBJECTS:
            errors.append(f"items[{i}].payment_subject: значение вне справочника")
        if item.get("payment_mode") not in VALID_MODES:
            errors.append(f"items[{i}].payment_mode: значение вне справочника")
        qty = item.get("quantity", 1)
        if not (isinstance(qty, int) and qty >= 1):
            errors.append(f"items[{i}].quantity: целое >= 1")
    if total != operation_amount:
        errors.append(f"items: сумма позиций {total} != сумме операции "
                      f"{amount_str(operation_amount)}")
    tsc = receipt.get("tax_system_code")
    if not (isinstance(tsc, int) and 1 <= tsc <= 6):
        errors.append("tax_system_code: должен быть int 1..6")
    if receipt.get("internet") is not True:
        errors.append("internet: должен быть true")
    return errors
