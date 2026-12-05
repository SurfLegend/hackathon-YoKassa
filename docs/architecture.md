# Архитектура «Продли»

## Слои

```
web/ (vanilla JS)                    — виджет-чат + админка
app/api/ (FastAPI)                   — /api/chat, /api/state, /api/approve, /api/admin/*
app/agent/                           — LLM-слой: промпт, схемы, цикл ≤6 шагов, исполнение
app/core/                            — детерминированное ядро: каталог, чеки, guardrails,
                                       автомат подписки, планировщик, поллер
app/integrations/                    — MCP ЮKassa (mcp SDK v2), LLM (OpenAI-совместимый)
app/storage/                         — SQLite/SQLModel, аудит + redaction
tenants/*.yaml                       — профили клиентов (настройка, не код)
```

Граница «LLM ↔ детерминизм»: LLM выбирает инструмент и ведёт диалог;
все аргументы денег-операций **пересобираются** guardrails из каталога,
подписки и согласия покупателя. LLM не получает полные ответы MCP —
только усечённые поля (`trim_tool_result`).

## Ключевые потоки

**1. Первый платёж.** `set_customer_contact` (e-mail + согласие) →
`create_payment`: guardrails нормализуют сумму/чек (`save_payment_method=required`,
`payment_mode=full_prepayment` из тарифа) → MCP → ссылка в чате (карточка
`payment_link`) → подписка `NEW → AWAITING_FIRST_PAYMENT`. Поллер:
`get_payment` → `succeeded` → сохранить `payment_method_id` →
`ACTIVE`, `next_charge_at = now + период` → `get_receipts` до `succeeded`.

**2. Автопродление.** Планировщик (тик 5 с): `ACTIVE` с
`next_charge_at ≤ now` → `RENEWAL_PENDING`, `renewal_in_flight=True` →
(профиль `auto_approve_renewals=true`) `run_renewal_now` или approval.
`run_renewal_now` — **один код-путь** для планировщика, кнопки admin
«Продлить сейчас» и approval. `create_payment` с `payment_method_id`
и **новым** чеком → поллер: `succeeded` → `ACTIVE`, период сдвигается,
чек по `payment_id`.

**3. Возврат.** LLM вызывает `create_refund` → guardrails:
платёж `succeeded`, остаток = `payment.amount − Σ возвратов (succeeded+pending)`,
`E_REFUND_EXCEEDS_REMAINING` + `suggested_max` при превышении → создаётся
`Approval` (хеш аргументов, TTL 10 мин) → карточка `approval` →
`POST /api/approve` (approve/reject, одноразово, сверка хеша) →
детерминированный `create_refund` с чеком (`full_payment`) → поллер
`get_refund` + `get_receipts` по `refund_id`. Полный возврат периода →
`CANCELED`.

## Состояния подписки

`NEW → AWAITING_FIRST_PAYMENT → ACTIVE → RENEWAL_PENDING → ACTIVE`;
ветка `PAST_DUE` (неуспех списания → напоминание/обычная ссылка);
`CANCELED` (отмена или полный возврат периода). Переходы — только по
подтверждённым статусам MCP (поллер) и записываются в аудит.

## Guardrails (коды → LLM как tool-result)

`E_AMOUNT_NOT_IN_CATALOG`, `E_RECEIPT_REQUIRED/FIELDS/SUM_MISMATCH/CONTACT`,
`E_CONSENT_MISSING`, `E_NO_PAYMENT_METHOD`, `E_DOUBLE_CHARGE`,
`E_PAYMENT_NOT_SUCCEEDED`, `E_REFUND_EXCEEDS_REMAINING` (+`suggested_max`),
`E_APPROVAL_REQUIRED`, `E_MCP_UNAVAILABLE` (401/транспорт),
`E_INVALID_AMOUNT`, `E_INVALID_STATE`. Плюс redaction в журнале:
Authorization/токены вычищены, e-mail усечён.

## API и карточки

| Эндпоинт | Назначение |
|---|---|
| `POST /api/chat` | ход диалога (rate limit 20/мин, история ≤20) |
| `GET /api/state?session_id=` | подписка, операции, approval-и (поллинг 2 с) |
| `POST /api/approve` | approve/reject approval-а (X-Session-Id) |
| `GET /api/health`, `/healthz` | здоровье |
| `GET /api/admin/overview|tenants|metrics|audit|mcp/tools`, `POST /api/admin/tenants/{id}/activate`, `POST /api/admin/renew/{sub_id}` | за `X-Admin-Token` |

Карточки виджета: `text`, `payment_link`, `status`, `receipt`, `approval`,
`subscription`, `error` (см. `app/schemas.py`).

## Схема БД (SQLite, суммы — строки Decimal)

`Subscriber` (session_id, email, consent_at) · `Subscription` (state,
payment_method_id, next_charge_at, renewal_in_flight) · `Operation`
(kind payment/refund, mcp_id, status, receipt_status, фискальные поля,
source, тайминги) · `Approval` (args_hash, args, TTL, status) ·
`Tenant` · `AuditLog` (mcp_call/state/guardrail/system, detail — JSON).

## Фоновые задачи

`scheduler.run_loop` — тик 5 с (продления); `poller.run_loop` — тик 3 с,
backoff 10 с (статусы платежей/возвратов/чеков, таймаут оплаты 10 мин).
Запускаются в lifespan, корректно закрываются; ошибки тиков не роняют
процесс.
