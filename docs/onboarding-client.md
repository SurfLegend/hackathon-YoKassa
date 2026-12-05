# Подключение нового клиента (3 шага, без кода)

## Шаг 1. Доступы
1. Токен MCP — у `@yookassa_hack_dev_bot` (или из ЛК ЮKassa).
2. `shopId` магазина.
3. Код системы налогообложения магазина: ЛК → Настройки → Онлайн-касса
   (1 ОСН, 2 УСН-доходы, 3 УСН-ДР, 4 ЕНВД, 5 ЕСХН, 6 патент).

## Шаг 2. Профиль (YAML)

Создайте `tenants/<id>.yaml`:

```yaml
id: myclub
name: "Клуб «Пример»"
shop_id: "shop-12345"
mcp_token_env: MCP_TOKEN_MYCLUB   # имя env-переменной с токеном
tax_system_code: 3
auto_approve_renewals: true       # false — продление с подтверждением
refund_payment_mode: full_payment
tariffs:
  - id: month
    name: "Подписка на клуб"
    amount: "990.00"
    period_seconds: 120           # демо-период
    period_seconds_prod: 2592000  # боевой: 30 дней
    receipt_description: "Подписка на месяц клуба"
    payment_subject: service
    payment_mode: full_prepayment # подписка = предоплата за период
    vat_code: 1                   # без НДС
```

Добавьте в `.env`: `MCP_TOKEN_MYCLUB=*** и (опц.)
`ACTIVE_TENANT=myclub`. Перезапустите контейнер — профиль подхватится,
в админке его можно активировать кнопкой без перезапуска.

## Шаг 3. Виджет на сайте клиента

Вставьте в HTML страницы:

```html
<script src="https://<ваш-хост>/widget.js"></script>
<link rel="stylesheet" href="https://<ваш-хост>/widget.css">
<!-- контейнер чата (или встраивание ифреймом) -->
```

Сниппет-ивент: виджет сам берёт `session_id` (localStorage) и поллит
`/api/state`.

## Смена периода / боевой режим

- Демо: `DEMO_MODE=true` — периоды из `period_seconds` (120 с).
- Бой: `DEMO_MODE=false` — берутся `period_seconds_prod`.
- Быстрая настройка периода для демо — правка YAML (каталог — данные,
  код не меняется).

**Важно (боевой режим):** боевой MCP-сервер пока не поддерживает
автоплатежи, возвраты и чеки. Ядро и агент при этом не меняются —
операции идут через тот же интерфейс `YooKassaMCP`, но за ним
подключается адаптер API ЮKassa с отдельной аутентификацией
(токен MCP для API не подходит). Это следующий этап после хакатона.
