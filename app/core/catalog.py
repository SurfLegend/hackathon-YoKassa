"""Каталог тарифов и профили клиентов — единственный источник истины по суммам."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


@dataclass(frozen=True)
class Tariff:
    """Один тариф подписки из каталога клиента."""

    id: str
    name: str
    amount: Decimal
    period_seconds: int  # демо-период (ускоренный)
    receipt_description: str
    payment_subject: str = "service"
    payment_mode: str = "full_prepayment"  # предоплата за период — по умолчанию
    vat_code: int = 1
    period_seconds_prod: int | None = None  # боевой период; None = как демо

    def period(self, demo_mode: bool) -> int:
        """Действующий период: в демо — ускоренный, в бою — боевой."""
        if not demo_mode and self.period_seconds_prod:
            return self.period_seconds_prod
        return self.period_seconds

    @staticmethod
    def normalize_amount(raw: str) -> Decimal:
        """Строка «399»/«399.00»/«399,00» -> Decimal с 2 знаками."""
        value = Decimal(raw.replace(",", ".").strip())
        if value < 0:
            raise ValueError(f"Сумма тарифа не может быть отрицательной: {raw}")
        return value.quantize(Decimal("0.01"))


@dataclass(frozen=True)
class TenantProfile:
    """Профиль клиента (магазина): каталог + реквизиты чека + настройки."""

    id: str
    name: str
    shop_id: str
    mcp_token_env: str  # имя env-переменной с токеном MCP
    tax_system_code: int
    tariffs: tuple[Tariff, ...]
    auto_approve_renewals: bool = True
    refund_payment_mode: str = "full_payment"  # чеки возврата → full_payment
    description: str = ""

    def tariff(self, tariff_id: str) -> Tariff:
        """Тариф по id; KeyError, если нет."""
        for t in self.tariffs:
            if t.id == tariff_id:
                return t
        raise KeyError(f"Тариф {tariff_id} не найден в профиле {self.id}")

    def catalog_text(self) -> str:
        """Каталог текстом для системного промпта LLM."""
        lines = []
        for t in self.tariffs:
            lines.append(f"- {t.name} ({t.id}): {t.amount:.2f} ₽ за период "
                         f"{t.period_seconds} с")
        return "\n".join(lines)


def find_tariff(profile: TenantProfile, query: str) -> Tariff | None:
    """Найти тариф по id, имени (подстрока) или сумме — в этом порядке."""
    q = (query or "").strip().lower()
    if not q:
        return None
    for t in profile.tariffs:
        if t.id.lower() == q:
            return t
    for t in profile.tariffs:
        if q in t.name.lower() or t.name.lower() in q:
            return t
    for t in profile.tariffs:
        try:
            if Tariff.normalize_amount(q.replace(" ", "")) == t.amount:
                return t
        except (InvalidOperation, ValueError):
            pass
    return None
