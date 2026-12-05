"""Guardrails: детерминированные проверки и нормализация аргументов операций.

Здесь нет вызовов MCP — только проверки; деньги считает ядро (Decimal).
Коды ошибок возвращаются LLM как tool-result (см. spec, раздел 4.4).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation

from app.core.catalog import TenantProfile, find_tariff
from app.core.receipts import CURRENCY, amount_str, build_receipt, validate_receipt


@dataclass
class CheckResult:
    """Результат проверки: ok + нормализованные args либо код ошибки."""

    ok: bool
    args: dict = field(default_factory=dict)
    error_code: str | None = None
    human_text: str = ""
    suggested_max: str | None = None


def _fail(code: str, text: str, suggested_max: str | None = None) -> CheckResult:
    return CheckResult(ok=False, error_code=code, human_text=text,
                       suggested_max=suggested_max)


def _parse_amount(raw: object) -> Decimal | None:
    """amount {value: str} -> Decimal; None, если не распознано."""
    if isinstance(raw, dict):
        raw = raw.get("value")
    if raw is None:
        return None
    try:
        return Decimal(str(raw).replace(",", "."))
    except (InvalidOperation, ValueError, TypeError):
        return None


def compute_remaining(payment_amount: Decimal, refunds: list[dict]) -> Decimal:
    """Остаток = сумма платежа − Σ возвратов (succeeded + pending).

    Pending учитывается консервативно, чтобы не превысить лимит.
    refunds: [{"amount": "199.00", "status": "succeeded"}, ...].
    """
    spent = Decimal("0")
    for r in refunds:
        if r.get("status") in ("succeeded", "pending"):
            value = _parse_amount(r.get("amount"))
            if value is not None:
                spent += value
    return payment_amount - spent


def check_consent(subscriber) -> bool:
    """Зафиксировано ли согласие покупателя на сохранение способа оплаты."""
    return bool(subscriber is not None and subscriber.consent_at is not None)


def check_double_charge(sub, now: datetime, kind: str,
                        allow_early: bool = False) -> str | None:
    """Антидубль: списание раньше next_charge_at или уже in-flight."""
    if sub is None:
        return None
    if kind == "renewal":
        if sub.renewal_in_flight:
            return "E_DOUBLE_CHARGE"
        if sub.next_charge_at is not None and now < sub.next_charge_at and not allow_early:
            return "E_DOUBLE_CHARGE"
        if sub.state not in ("ACTIVE", "RENEWAL_PENDING", "PAST_DUE"):
            return "E_DOUBLE_CHARGE"
    else:
        if sub.state in ("AWAITING_FIRST_PAYMENT", "ACTIVE", "RENEWAL_PENDING"):
            return "E_DOUBLE_CHARGE"
    return None


def normalize_payment_args(*, profile: TenantProfile, raw_args: dict, subscriber,
                           sub, now: datetime,
                           allow_early: bool = False) -> CheckResult:
    """Проверить и нормализовать аргументы create_payment.

    Сумма берётся ТОЛЬКО из каталога: аргументы LLM — подсказка (amount/
    description), финальные args собираются детерминированно.
    """
    value = _parse_amount(raw_args.get("amount"))
    tariff = None
    if value is not None:
        tariff = find_tariff(profile, amount_str(value))
    if tariff is None:
        tariff = find_tariff(profile, str(raw_args.get("description") or ""))
    if tariff is None:
        catalog = ", ".join(f"{t.id} ({t.amount:.2f} ₽)" for t in profile.tariffs)
        return _fail("E_AMOUNT_NOT_IN_CATALOG",
                     f"Сумма не совпадает ни с одним тарифом. Доступные: {catalog}. "
                     "Уточните у покупателя тариф из списка.")

    kind = "renewal" if raw_args.get("payment_method_id") else "first"
    code = check_double_charge(sub, now, kind, allow_early=allow_early)
    if code:
        if sub is not None and sub.next_charge_at is not None and not allow_early:
            return _fail(code, f"Списание раньше срока: следующее — "
                               f"{sub.next_charge_at.isoformat()}. До этого дата "
                               f"повторное списание блокировано (антидубль).")
        return _fail(code, "Повторное списание заблокировано (антидубль).")

    if kind == "renewal":
        if not (sub and sub.payment_method_id):
            return _fail("E_NO_PAYMENT_METHOD",
                         "Нет сохранённого способа оплаты: автоплатёж невозможен. "
                         "Предложите обычную ссылку на оплату.")
        pmid = sub.payment_method_id  # нормализуем: не доверяем LLM
    else:
        pmid = None

    if not check_consent(subscriber):
        return _fail("E_CONSENT_MISSING",
                     "Нет зафиксированного согласия на сохранение способа оплаты. "
                     "Спросите у покупателя e-mail и согласие, затем вызовите "
                     "set_customer_contact.")
    if not (subscriber and subscriber.email):
        return _fail("E_RECEIPT_CONTACT",
                     "Нет контакта покупателя (e-mail) для чека. "
                     "Уточните e-mail и вызовите set_customer_contact.")

    receipt = build_receipt(tariff=tariff, email=subscriber.email,
                            amount=tariff.amount, kind=kind,
                            tax_system_code=profile.tax_system_code,
                            refund_payment_mode=profile.refund_payment_mode)
    errors = validate_receipt(receipt, tariff.amount)
    if errors:
        code = "E_RECEIPT_SUM_MISMATCH" if any("сумма" in e for e in errors) \
            else "E_RECEIPT_FIELDS"
        return _fail(code, "; ".join(errors))

    description = (f"Первый период: {tariff.name}" if kind == "first"
                   else f"Продление: {tariff.name}")[:250]
    args = {
        "amount": {"value": amount_str(tariff.amount), "currency": CURRENCY},
        "description": description,
        "save_payment_method": "required",
        "receipt": receipt,
    }
    if kind == "renewal":
        args["payment_method_id"] = pmid
    return CheckResult(ok=True, args=args)


def validate_refund_args(*, profile: TenantProfile, raw_args: dict,
                         payment: dict, refunds: list[dict], now: datetime) -> CheckResult:
    """Проверить и нормализовать аргументы create_refund.

    payment: {"id", "amount": str, "status", "tariff_id"} — успешный платёж
    покупателя; refunds: прошлые возвраты по нему.
    Одобрение человеком НЕ проверяется здесь — его создаёт агентский цикл
    (E_APPROVAL_REQUIRED), исполнение — /api/approve.
    """
    if not payment or payment.get("status") != "succeeded":
        return _fail("E_PAYMENT_NOT_SUCCEEDED",
                     "Платёж не найден или не успешен — возврат невозможен. "
                     "Проверьте платежи через get_payments.")
    if raw_args.get("payment_id") and raw_args["payment_id"] != payment.get("id"):
        return _fail("E_PAYMENT_NOT_SUCCEEDED",
                     f"Платёж {raw_args.get('payment_id')} не принадлежит покупателю "
                     "или не найден. Не выдумывайте идентификаторы.")
    value = _parse_amount(raw_args.get("amount"))
    if value is None or value <= 0:
        return _fail("E_INVALID_AMOUNT",
                     "Сумма возврата не распознана или не положительна.")
    remaining = compute_remaining(Decimal(payment["amount"]), refunds)
    if value > remaining:
        return _fail("E_REFUND_EXCEEDS_REMAINING",
                     f"Запрошенная сумма больше доступного остатка. "
                     f"Доступно: {amount_str(remaining)} ₽.",
                     suggested_max=amount_str(remaining))
    tariff = profile.tariff(payment["tariff_id"])
    receipt = build_receipt(tariff=tariff,
                            email=payment.get("email") or "",
                            amount=value, kind="refund",
                            tax_system_code=profile.tax_system_code,
                            refund_payment_mode=profile.refund_payment_mode)
    errors = validate_receipt(receipt, value)
    if errors:
        return _fail("E_RECEIPT_FIELDS", "; ".join(errors))
    args = {
        "payment_id": payment["id"],
        "amount": {"value": amount_str(value), "currency": CURRENCY},
        "description": "Возврат за текущий период",
        "receipt": receipt,
    }
    return CheckResult(ok=True, args=args)
