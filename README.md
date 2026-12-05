# «Продли» — AI-агент подписок на MCP ЮKassa

**Суть (5 строк).** Покупатель пишет в чат-виджете «хочу подписку» — агент
(LM) через MCP ЮKassa создаёт платёж с чеком по 54-ФЗ и ссылкой на оплату.
Платёж оплачен — способ оплаты сохранён, подписка активна. Период
истёк — ядро само списывает продление по сохранённой карте (новый чек).
Возврат — только после проверки остатка и подтверждения человека. Новый
клиент подключается YAML-профилем, без разработки.

## Стек

Python 3.12/3.13 · FastAPI + Uvicorn · `mcp==2.3.0` (Streamable HTTP,
fallback SSE) · `openai` SDK (OpenAI-совместимый провайдер, `base_url` из
env, fallback-модель) · SQLite + SQLModel · asyncio-планировщик/поллер ·
vanilla HTML/CSS/JS (без сборки) · Docker.

## Быстрый старт

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # в 12:00 вставить: MCP-токен, LLM_API_KEY, ADMIN_TOKEN
.venv/bin/python -m uvicorn app.main:app --port 8321
# → http://localhost:8321/        (виджет)
# → http://localhost:8321/admin   (админка, нужен X-Admin-Token из .env)
# → http://localhost:8321/api/health
```

Без `.env` приложение тоже стартует (MCP/LLM будут помечены
недоступными, guardrails ответят структурированными ошибками) — удобно
для локальной разработки и офлайн-демо.

## Демо-сценарий (5 минут)

399 ₽ → оплата тестовой картой → `succeeded` + `payment_method_id` →
автопродление по тику (период 120 с, `DEMO_MODE=true`) или кнопка
«Продлить сейчас» → новый чек `succeeded` → «верни 500 ₽» → остаток 399 ₽
→ подтверждение → возврат + чек. Полный тайминг и реплики —
[docs/demo-script.md](docs/demo-script.md). Страховка (план Б):
`scripts/seed_demo.py --payment-method-id <из смоука>`.

До запуска стенда проверить транспорт и автоплатёж:
`scripts/smoke_mcp.py run --email you@example.com`
(с заглушкой токена — чистый 401 и `smoke_report.json` с `result: FAIL`).

## Структура

```
app/
  main.py            FastAPI, статика, lifespan (БД, MCP, LLM, тики)
  config.py          Settings (env), YAML-профили, AppDeps
  schemas.py         контракт API и карточек (pydantic)
  metrics.py         тайминги/агрегаты (Ц1/Ц3/Ц6)
  agent/             loop (≤6 шагов), ops (платёж/возврат), tools, prompts
  core/              catalog, receipts, guardrails, subscriptions,
                     scheduler (5 с), poller (3 с, backoff)
  integrations/      mcp_client (mcp SDK v2), llm_client (openai SDK)
  api/               chat, approvals, admin
  storage/           models (SQLModel), db (SQLite), audit (redaction)
web/                 index/widget/admin (vanilla JS)
tenants/             studio.yaml, school.yaml (два клиента)
scripts/             smoke_mcp.py, seed_demo.py
tests/               pytest: guardrails, receipts, автомат, цикл, поллер, API
docs/                architecture, onboarding-client, demo-script,
                     limitations, reference-yookassa
```

## Тесты

```bash
.venv/bin/python -m pytest -q     # без сети: фейки LLM/MCP, < 3 с
```

## Деплой

`Dockerfile` (python:3.12-slim, non-root, healthcheck) + `docker-compose.yml`.
**Caddy в compose намеренно отсутствует**: на целевом VPS заняты 80/443,
поэтому наружу контейнер отдаёт только хост-порт **8321**, а сабдомен
на 8321 маршрутизирует host-proxy (nginx/traefik на хосте):

```
# пример правила host-proxy (на хосте, вне compose)
server {
    listen 80;
    server_name prodli.example.com;
    location / { proxy_pass http://127.0.0.1:8321; }
}
```

```bash
cp .env.example .env   # заполнить токены
docker compose up -d --build
```

Fallback, если порт недоступен: quick-туннель (cloudflared/ngrok) на 8321.

## Безопасность

- Секреты только в env; токен MCP не попадает в промпт LLM, чат, логи,
  БД и репозиторий (в журнале — только после redaction).
- Деньги считает детерминированное ядро (`Decimal`): суммы — из каталога,
  возврат ≤ остатка (pending считается консервативно), чек = сумма
  операции, антидубль списания, `payment_mode`/`vat_code`/
  `tax_system_code` из профиля.
- Критичные операции — одноразовое подтверждение человека (хеш
  аргументов, TTL 10 мин).
- Админка — за `X-Admin-Token`; карточки не собирают данные карты
  (оплата — на странице ЮKassa).

## Границы MVP

**Входит:** чат-виджет + лендинг, агентский цикл LLM↔MCP (≤6 шагов),
первый платёж с чеком/сохранением, автопродление (тик + кнопка), возврат
с подтверждением, 2 YAML-профиля, админка (журнал MCP, метрики,
профили), смоук-скрипт, Docker-деплой.
**Не входит:** Telegram, B2B-счета (`create_invoice`), маркировка,
вебхуки/очерели, React, мультиарендность, боевой адаптер API.
Подробности: [docs/limitations.md](docs/limitations.md).

## Ссылки

- [docs/architecture.md](docs/architecture.md) — слои, автоматы, контракты
- [docs/onboarding-client.md](docs/onboarding-client.md) — 3 шага подключения
- [docs/demo-script.md](docs/demo-script.md) — сценарий 5 минут
- [docs/limitations.md](docs/limitations.md) — честные ограничения
- [docs/reference-yookassa.md](docs/reference-yookassa.md) — справочник MCP

## Лицензия

© 2026 Хальзев Игорь Константинович, Игнаткин Никита Александрович

Код распространяется под [GNU Affero General Public License v3.0](LICENSE).
Любой, кто модифицирует код и предоставляет его как сетевой сервис
(включая SaaS), обязан открыть исходный код своей модифицированной версии
для пользователей такого сервиса (AGPLv3, раздел 13).
Полный текст: [LICENSE](LICENSE).
