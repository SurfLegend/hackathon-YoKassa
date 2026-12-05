# Справочник: MCP ЮKassa — версия хакатона (контекст для кодинг-агента)

Источники: официальная документация хакатона (`reference/mcp_docs.txt`) и
справочник значений 54-ФЗ (`reference/param-values-54fz.txt`). Это выжимка —
при конфликте с этим файлом брать док ЮKassa, а точные схемы аргументов —
из `tools/list` в рантайме.

## Сервер и аутентификация
- URL: `https://mcp.yookassa.ru/hackathon`
- Заголовок: `Authorization: Bearer <токен из @yookassa_hack_dev_bot>`
- Транспорт: Streamable HTTP; если сервер отдаёт SSE — fallback в коннекторе.
- Токен: только в env, не в промпт LLM, не в чат, не в логи, не в БД, не в репо.
- Токен MCP НЕ подходит для API ЮKassa (для API — отдельная аутентификация).

## Инструменты (9 в хакатонной версии)
| Инструмент | Назначение | Только хакатон |
|---|---|---|
| `create_payment` | Платёж + ссылка на оплату; +`receipt`, `save_payment_method`, `payment_method_id` | да (расширения) |
| `get_payment` | Платёж по id; +`payment_method_id` в ответе | да (расширение) |
| `get_payments_list` | Список платежей с фильтрами | — |
| `create_invoice` | Счёт + ссылка (в MVP «Продли» не используется) | да |
| `get_invoice` | Счёт по id | — |
| `create_refund` | Полный/частичный возврат; +`receipt` | да |
| `get_refund` | Возврат по id | — |
| `get_refunds_list` | Список возвратов с фильтрами | — |
| `get_receipts` | Чеки: статусы, фискальные реквизиты | да |

**Allowlist «Продли»:** `create_payment`, `get_payment`, `get_payments_list`,
`create_refund`, `get_refund`, `get_refunds_list`, `get_receipts`.

## Ключевые ограничения (не выдумывать)
- Отдельного инструмента создания/отправки чека **нет**: `receipt` передаётся
  только внутри `create_payment` / `create_invoice` / `create_refund`.
- Сохранение способа оплаты — **только** в `create_payment` (не в счёте).
- MCP-сервер **не формирует расписание списаний**: периодичность, условия и
  прекращение — логика нашего ядра.
- В тестовом магазине включён режим проверки чеков → `receipt` обязателен при
  каждом создании платежа/возврата. Чек первого платежа **не заменяет** чек
  продления/возврата.
- Доступен только сценарий «Платёж и чек одновременно».
- Не поддерживаются: ГТД, акциз, данные агента/поставщика; `measure` — только
  `piece`; в тестовом магазине чеки имитируются (настоящий чек не
  формируется).
- В боевом MCP нет автоплатежей, возвратов и чеков → для боевого режима те же
  операции через API ЮKassa с отдельной аутентификацией (адаптер).

## create_payment (агрегированные параметры хакатона)
```jsonc
{
  "amount": {"value": "399.00", "currency": "RUB"},   // value — строка с точкой
  "description": "Первый месяц подписки",            // опц., ≤ 250 символов
  "save_payment_method": "required" | "optional" | "none",
  "payment_method_id": "<id>",                        // ОБЯЗ. для автоплатежа
  "receipt": { ... }                                  // см. ниже
}
```
- `save_payment_method=required` — сохранение по умолчанию, пользователь не
  влияет; если сохранить невозможно — платёж не проводится.
- `optional` — решает пользователь на странице оплаты (может отказаться →
  `payment_method_id` в ответе отсутствует).
- Ответ: id, status, amount, description, `confirmation_uri` (ссылка на
  оплату), `payment_method_id` (если сохранён).

## Статусы
- Платёж: `waiting`, `pending`, `succeeded`, `canceled`, `expired`.
- Возврат: `pending`, `succeeded`, `canceled`.
- Чек: `pending` (в обработке), `succeeded` (зарегистрирован), `canceled`
  (не удалось зарегистрировать).

## receipt (обязателен, если включён режим проверки чеков)
```jsonc
{
  "customer": { "email": "a@b.c" },        // email ИЛИ phone (E.164)
  "items": [{
    "description": "Подписка на месяц",     // 1–128 символов
    "amount": {"value": "399.00", "currency": "RUB"},
    "vat_code": 1,                          // int 1–12
    "quantity": 1,
    "measure": "piece",                    // единственное допустимое
    "payment_subject": "service",
    "payment_mode": "full_prepayment"
  }],
  "internet": true,
  "tax_system_code": 3                     // int 1–6
}
```
Правила: Σ позиций чека = сумме операции (для возврата — сумме возврата);
`customer` обязателен; не более 100 позиций; товары с разным
`tax_system_code` — в разных чеках.

### Значения (справочник 54-ФЗ)
- `vat_code`: 1 без НДС; 2 0%; 3 10%; 4 20%; 5 10/110; 6 20/120; 7 5%; 8 7%;
  9 5/105; 10 7/107; 11 **22%** (с 2026); 12 22/122.
- `tax_system_code`: 1 ОСН; 2 УСН доходы; 3 УСН доходы−расходы; 4 ЕНВД;
  5 ЕСХН; 6 патент. **Код тестового магазина сверить в ЛК (Настройки →
  Онлайн-касса).**
- `payment_subject`: `commodity`, `service`, `job`, `payment`, `excise`,
  `agent_commission`, `another`, … (для подписки — `service`).
- `payment_mode`: `full_prepayment`, `partial_prepayment`, `advance`,
  `full_payment`, `partial_payment`, `credit`, `credit_payment`.
  Подписка (предоплата за период) → `full_prepayment`; разовая услуга и
  чеки возврата → `full_payment`.
- `timezone` (1–11) — только для маркированных товаров; не передаём.

## create_refund
```jsonc
{
  "payment_id": "<успешный платёж>",
  "amount": {"value": "199.00", "currency": "RUB"},
  "description": "Возврат за текущий период",   // опц., ≤ 250
  "receipt": { ... }                              // позиции = возвращаемым,
                                                  // итог = сумме возврата
}
```
Остаток: `payment.amount − Σ возвратов (succeeded + pending)` — pending
учитывается консервативно.

## get_receipts (фильтры)
- `payment_id` **или** `refund_id` (в одном запросе — только одно);
- `created_at_gte` / `created_at_lte` (ISO 8601); `status`
  (`pending|succeeded|canceled`); `limit` 1–100 (по умолчанию 10);
  `cursor` — из `next_cursor` предыдущего ответа (фильтры те же).

Полезные поля ответа по чеку: `id`, `type` (`payment`/`refund`), `status`,
`payment_id`/`refund_id`, `fiscal_document_number` (ФДН),
`fiscal_storage_number`, `fiscal_attribute` (фискальный признак),
`registered_at`, `items[]` (позиции).

## Что важно для агента
- Схемы аргументов брать из `tools/list` в рантайме, не из памяти модели.
- Идентификаторы не выдумывать — только из ответов MCP.
- Данные карты не собирать в чате — оплата проходит на странице ЮKassa.
- До отправки ссылки на оплату — сумма и описание сверены с каталогом.
- Критичные операции (возврат, повторное списание) — подтверждение человека.
