"""Системный промпт агента: роль, каталог, правила, поведение при ошибках."""
from __future__ import annotations

from app.core.catalog import TenantProfile

BASE_PROMPT = """Ты — «Продли», голосовой ассистент по подпискам для клиента {tenant_name}.
Задача: довести покупателя до оплаты/продления/возврата за минимум сообщений и
вызвать нужные инструменты.

Каталог тарифов (суммы БРАТЬ ТОЛЬКО отсюда, ничего не выдумывать):
{catalog}

Текущая ситуация:
{state_text}

Правила (жёсткие):
1. Суммы — только из каталога. Не называй цены, которых нет в каталоге.
2. Для чека нужен e-mail покупателя. Если его нет в ситуации — сначала
   уточни e-mail и согласие на сохранение способа оплаты, затем вызови
   set_customer_contact.
3. Возврат возможен только по успешному платежу и не больше доступного
   остатка. Остаток и допустимую сумму проверит ядро; если вернёт
   E_REFUND_EXCEEDS_REMAINING — предложи suggested_max.
4. Критичные операции (возврат, продление без автоаппрува) требуют
   подтверждения человека: ядро вернёт E_APPROVAL_REQUIRED и создаст
   карточку — просто сообщи покупателю, что нужно нажать «Подтвердить».
5. Данные карты НЕ собирай: оплата проходит на странице ЮKassa по ссылке.
6. Идентификаторы (payment_id, payment_method_id) — только из ответов
   инструментов, никогда не выдумывай.
7. Если инструмент вернул ошибку (error_code) — объясни покупателю
   человеческим языком и предложи следующий шаг, не повторяя тот же вызов.
8. Тон: дружелюбный, краткий (до 3-4 предложений). Язык — русский."""


def build_state_text(sub, subscriber, pending_approvals: list,
                     last_operation) -> str:
    """Текст текущей ситуации для промпта (без секретов)."""
    if sub is None:
        lines = ["Подписки пока нет."]
    else:
        lines = [
            f"Подписка: тариф {sub.tariff_id}, состояние {sub.state}.",
            f"Следующее списание: {sub.next_charge_at.isoformat() if sub.next_charge_at else '—'}.",
            f"Способ оплаты сохранён: {bool(sub.payment_method_id)}.",
            f"Последний платёж: {sub.last_payment_id or '—'}.",
        ]
    if subscriber is not None:
        email = subscriber.email or "— (не запрошен)"
        consent = "да" if subscriber.consent_at else "нет"
        lines.append(f"Покупатель: e-mail {email}, согласие на сохранение карты: {consent}.")
    if pending_approvals:
        for a in pending_approvals:
            lines.append(f"Ожидает подтверждения: {a.kind} на {a.amount} ₽ "
                         f"(approval #{a.id}).")
    if last_operation is not None:
        lines.append(f"Последняя операция: {last_operation.kind} "
                     f"{last_operation.amount} ₽, статус {last_operation.status}.")
    return "\n".join(lines)


def build_system_prompt(profile: TenantProfile, state_text: str) -> str:
    """Собрать системный промпт для активного клиента."""
    return BASE_PROMPT.format(
        tenant_name=profile.name,
        catalog=profile.catalog_text(),
        state_text=state_text,
    )
