#!/usr/bin/env python3
"""
«Продли» — смоук-тест MCP ЮKassa (версия хакатона).

Критический путь: проверить стабильность автоплатежа. Если автоплатёж
нестабильнен — включаем план Б (ручной триггер + пометка «симуляция
расписания» в презентации).

Переменные окружения:
    MCP_TOKEN        токен MCP из @yookassa_hack_dev_bot (обязательно)
    MCP_URL          адрес сервера (по умолчанию https://mcp.yookassa.ru/hackathon)
    TAX_SYSTEM_CODE  код системы налогообложения магазина, 1-6
                     (по умолчанию 3 = УСН «доходы минус расходы»;
                      сверить с настройками тестового магазина в ЛК)

Установка:  pip install "mcp==2.3.0" httpx
            (скрипт написан под mcp SDK v2: mcp.client.streamable_http)

Команды:
    python smoke_mcp.py list-tools
    python smoke_mcp.py first-payment --email you@example.com [--amount 399.00]
    python smoke_mcp.py wait-payment <payment_id> [--wait-seconds 600]
    python smoke_mcp.py autopay <payment_method_id> --email you@example.com [--amount 399.00]
    python smoke_mcp.py refund <payment_id> --amount 199.00 --email you@example.com
    python smoke_mcp.py receipts <payment_id>            # или: receipts --refund-id <id>
    python smoke_mcp.py run --email you@example.com      # весь путь подряд

Токен НЕ печатается и НЕ попадает в логи.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

DEFAULT_MCP_URL = "https://mcp.yookassa.ru/hackathon"
CURRENCY = "RUB"


# ---------------------------------------------------------------------------
# Подключение
# ---------------------------------------------------------------------------

def mcp_headers() -> dict:
    token = os.environ.get("MCP_TOKEN", "")
    if not token:
        sys.exit("MCP_TOKEN не задан (токен из @yookassa_hack_dev_bot)")
    return {"Authorization": f"Bearer {token}"}


def _open_transport(name: str, url: str, headers: dict):
    """Возвращает (транспорт-контекст, дополнительный httpx-клиент для закрытия)."""
    if name == "sse":
        from mcp.client.sse import sse_client
        return sse_client(url, headers=headers), None
    import httpx
    from mcp.client.streamable_http import streamable_http_client
    client = httpx.AsyncClient(headers=headers, timeout=60.0)
    return streamable_http_client(url, http_client=client), client


async def _probe_transport() -> str:
    """Определяет рабочий транспорт (connect + initialize), без вызовов инструментов."""
    from mcp import ClientSession
    url = os.environ.get("MCP_URL", DEFAULT_MCP_URL)
    headers = mcp_headers()
    last_err = None
    for name in ("streamable-http", "sse"):
        try:
            transport, extra_client = _open_transport(name, url, headers)
            try:
                async with transport as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
            finally:
                if extra_client is not None:
                    await extra_client.aclose()
            return name
        except Exception as e:
            last_err = e
            print(f"[!] {name}: {e}")
    raise RuntimeError(f"Не удалось подключиться к MCP-серверу: {last_err}")


async def with_session(fn):
    """Подключает сессию на рабочем транспорте и выполняет fn(session)."""
    from mcp import ClientSession
    transport_name = await _probe_transport()
    url = os.environ.get("MCP_URL", DEFAULT_MCP_URL)
    headers = mcp_headers()
    transport, extra_client = _open_transport(transport_name, url, headers)
    try:
        async with transport as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await fn(session)
    finally:
        if extra_client is not None:
            await extra_client.aclose()


# ---------------------------------------------------------------------------
# Вспомогательные
# ---------------------------------------------------------------------------

def parse_tool_result(result) -> dict:
    if getattr(result, "isError", False):
        raise RuntimeError(f"Инструмент вернул ошибку: {result.content}")
    for block in result.content:
        text = getattr(block, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text}
    return {"raw": str(result.content)}


async def call(session, name: str, arguments: dict) -> dict:
    t0 = time.monotonic()
    result = await session.call_tool(name, arguments)
    data = parse_tool_result(result)
    print(f"← {name} ({time.monotonic() - t0:.1f} c): "
          f"{json.dumps(data, ensure_ascii=False)[:2000]}")
    return data


def build_receipt(email: str, description: str, amount: str,
                  vat_code: int = 1,
                  tax_system_code: int | None = None,
                  payment_mode: str = "full_prepayment",
                  payment_subject: str = "service") -> dict:
    """Данные чека. vat_code=1 — «Без НДС» (код ЮKassa). payment_mode:
    full_prepayment — предоплата за период услуги (подписка);
    full_payment — полный расчёт (разовая услуга/возврат)."""
    tsc = (tax_system_code if tax_system_code is not None
           else int(os.environ.get("TAX_SYSTEM_CODE", "3")))
    return {
        "customer": {"email": email},
        "items": [{
            "description": description[:128],
            "amount": {"value": amount, "currency": CURRENCY},
            "vat_code": vat_code,
            "quantity": 1,
            "measure": "piece",
            "payment_subject": payment_subject,
            "payment_mode": payment_mode,
        }],
        "internet": True,
        "tax_system_code": tsc,
    }


async def wait_status(session, tool: str, target: str, obj_id: str,
                      wait_seconds: int = 600) -> dict:
    """Опрашивает get_payment / get_refund до нужного статуса."""
    deadline = time.time() + wait_seconds
    final = None
    while True:
        data = await call(session, tool, {"id": obj_id})
        status = data.get("status")
        final = data
        if status == target:
            return final
        if status in ("canceled", "expired"):
            raise RuntimeError(f"Операция не завершена успешно: статус {status}")
        if time.time() > deadline:
            raise TimeoutError(f"Таймаут ожидания: последний статус {status}")
        print(f"... статус {status}, повторяю через 5 c")
        await asyncio.sleep(5)


# ---------------------------------------------------------------------------
# Команды
# ---------------------------------------------------------------------------

async def cmd_list_tools(_: argparse.Namespace) -> None:
    async def _run(session):
        res = await session.list_tools()
        print("Доступные инструменты:")
        for t in res.tools:
            schema = (getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {})
            props = schema.get("properties", {})
            print(f"- {t.name}: {', '.join(props.keys()) if props else '(без параметров)'}")
            if t.description:
                print(f"    {t.description.strip()[:200]}")
    await with_session(_run)


async def cmd_first_payment(args: argparse.Namespace) -> None:
    async def _run(session):
        data = await call(session, "create_payment", {
            "amount": {"value": args.amount, "currency": CURRENCY},
            "description": "Первый месяц подписки",
            "save_payment_method": "required",
            "receipt": build_receipt(args.email, "Первый месяц подписки", args.amount),
        })
        link = data.get("confirmation_uri") or data.get("confirmation_url")
        print(f"\nСсылка на оплату: {link}")
        print("Откройте ссылку в браузере и оплатите тестовой картой/кошельком.")
        return data
    await with_session(_run)


async def cmd_wait_payment(args: argparse.Namespace) -> None:
    async def _run(session):
        data = await wait_status(session, "get_payment", "succeeded",
                                 args.payment_id, wait_seconds=args.wait_seconds)
        pmid = (data.get("payment_method_id")
                or (data.get("payment_method") or {}).get("id"))
        print(f"\nПлатёж succeeded. payment_method_id: {pmid}")
        if not pmid:
            print("[!] В ответе нет payment_method_id — проверьте save_payment_method")
        return data
    await with_session(_run)


async def cmd_autopay(args: argparse.Namespace) -> None:
    async def _run(session):
        data = await call(session, "create_payment", {
            "amount": {"value": args.amount, "currency": CURRENCY},
            "description": "Продление подписки (автоплатёж)",
            "payment_method_id": args.payment_method_id,
            "receipt": build_receipt(args.email, "Продление подписки", args.amount),
        })
        print(f"\nАвтоплатёж создан: {data.get('id')} (status: {data.get('status')})")
        await wait_status(session, "get_payment", "succeeded",
                          data.get("id"), wait_seconds=120)
        return data
    await with_session(_run)


async def cmd_refund(args: argparse.Namespace) -> None:
    async def _run(session):
        data = await call(session, "create_refund", {
            "payment_id": args.payment_id,
            "amount": {"value": args.amount, "currency": CURRENCY},
            "description": "Частичный возврат (смоук-тест)",
            "receipt": build_receipt(args.email, "Частичный возврат", args.amount,
                                     payment_mode="full_payment"),
        })
        await wait_status(session, "get_refund", "succeeded",
                          data.get("id"), wait_seconds=120)
        return data
    await with_session(_run)


async def cmd_receipts(args: argparse.Namespace) -> None:
    async def _run(session):
        query = ({"refund_id": args.refund_id} if args.refund_id
                 else {"payment_id": args.payment_id})
        data = await call(session, "get_receipts", query)
        for r in data.get("items", []):
            print(f"- чек {r.get('id')}: type={r.get('type')} status={r.get('status')} "
                  f"фиск. номер={r.get('fiscal_document_number')} "
                  f"FP={r.get('fiscal_attribute', '')}")
        return data
    await with_session(_run)


async def cmd_run(args: argparse.Namespace) -> None:
    """Весь критический путь подряд: платёж → оплата → автоплатёж → возврат → чеки.
    Результат сохраняется в smoke_report.json (без секретов)."""
    import datetime

    report: dict = {
        "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "steps": {},
    }

    status = await _preflight()

    async def _run(session):
        # 1. Первый платёж с сохранением способа оплаты
        first = await call(session, "create_payment", {
            "amount": {"value": args.amount, "currency": CURRENCY},
            "description": "Первый месяц подписки",
            "save_payment_method": "required",
            "receipt": build_receipt(args.email, "Первый месяц подписки", args.amount),
        })
        payment_id = first.get("id")
        report["steps"]["first_payment"] = {"payment_id": payment_id}
        link = first.get("confirmation_uri") or first.get("confirmation_url")
        print(f"\nСсылка на оплату: {link}")
        print("Оплатите в браузере тестовой картой; ждём статус succeeded...")

        # 2. Ждём оплату и получаем payment_method_id
        paid = await wait_status(session, "get_payment", "succeeded",
                                 payment_id, wait_seconds=args.pay_wait_seconds)
        pmid = (paid.get("payment_method_id")
                or (paid.get("payment_method") or {}).get("id"))
        report["steps"]["first_payment"]["status"] = "succeeded"
        report["steps"]["payment_method_saved"] = bool(pmid)
        print(f"payment_method_id: {pmid}")
        if not pmid:
            raise RuntimeError("payment_method_id отсутствует — автоплатёж невозможен")

        # 3. Автоплатёж по сохранённому способу оплаты
        auto = await call(session, "create_payment", {
            "amount": {"value": args.amount, "currency": CURRENCY},
            "description": "Продление подписки (автоплатёж)",
            "payment_method_id": pmid,
            "receipt": build_receipt(args.email, "Продление подписки", args.amount),
        })
        await wait_status(session, "get_payment", "succeeded",
                          auto.get("id"), wait_seconds=120)
        report["steps"]["autopay"] = {"payment_id": auto.get("id"), "status": "succeeded"}

        # 4. Частичный возврат с чеком
        refund = await call(session, "create_refund", {
            "payment_id": payment_id,
            "amount": {"value": args.refund_amount, "currency": CURRENCY},
            "description": "Частичный возврат (смоук-тест)",
            "receipt": build_receipt(args.email, "Частичный возврат", args.refund_amount,
                                     payment_mode="full_payment"),
        })
        await wait_status(session, "get_refund", "succeeded",
                          refund.get("id"), wait_seconds=120)
        report["steps"]["refund"] = {"refund_id": refund.get("id"), "status": "succeeded"}

        # 5. Чеки: по первому платежу и по возврату
        rec1 = await call(session, "get_receipts", {"payment_id": payment_id})
        rec2 = await call(session, "get_receipts", {"refund_id": refund.get("id")})
        report["steps"]["receipts"] = [
            {"id": r.get("id"), "type": r.get("type"), "status": r.get("status")}
            for r in (rec1.get("items", []) + rec2.get("items", []))
        ]

        print("\n=== СМОУК ПРОЙДЕН: платёж → payment_method_id → автоплатёж → "
              "возврат → чеки ===")
        return {"first": payment_id, "auto": auto.get("id"), "refund": refund.get("id")}

    try:
        if status == 401:
            raise RuntimeError("401 invalid_credentials: токен MCP неверный "
                               "(заглушка?). Замените MCP_TOKEN реальным "
                               "токеном из @yookassa_hack_dev_bot.")
        if status != 200:
            raise RuntimeError(f"Сервер MCP ответил HTTP {status}, не 200")
        await with_session(_run)
        report["result"] = "PASS"
    except Exception as e:
        report["result"] = "FAIL"
        report["error"] = str(e)
    report["finished_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    with open(args.report_file, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"Отчёт: {args.report_file} (результат: {report['result']})")
    if report["result"] != "PASS":
        sys.exit(1)


# ---------------------------------------------------------------------------

async def _preflight() -> int:
    """Быстрый HTTP-зонд до MCP-подключения; возвращает HTTP-статус."""
    import httpx
    url = os.environ.get("MCP_URL", DEFAULT_MCP_URL)
    headers = mcp_headers()
    payload = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
               "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "prodli-smoke", "version": "0"}}}
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(url, headers={**headers,
                                            "Content-Type": "application/json",
                                            "Accept": "application/json, text/event-stream"},
                              json=payload)
    if r.status_code == 401:
        print("[!] 401 invalid_credentials: токен неверный. Проверьте MCP_TOKEN "
              "(токен выдаёт @yookassa_hack_dev_bot, доступен после 12:00 5 дек)")
    elif r.status_code != 200:
        print(f"[!] Сервер ответил {r.status_code}: {r.text[:300]}")
    return r.status_code


def main() -> None:
    p = argparse.ArgumentParser(description="Смоук-тест MCP ЮKassa (хакатон)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-tools", help="tools/list: проверить сервер и схемы инструментов")

    pp = sub.add_parser("first-payment", help="Платёж с сохранением способа оплаты + чек")
    pp.add_argument("--email", required=True)
    pp.add_argument("--amount", default="399.00")

    pp = sub.add_parser("wait-payment", help="Ждать succeeded у платежа")
    pp.add_argument("payment_id")
    pp.add_argument("--wait-seconds", type=int, default=600)

    pp = sub.add_parser("autopay", help="Автоплатёж по сохранённому способу оплаты")
    pp.add_argument("payment_method_id")
    pp.add_argument("--email", required=True)
    pp.add_argument("--amount", default="399.00")

    pp = sub.add_parser("refund", help="Частичный/полный возврат с чеком")
    pp.add_argument("payment_id")
    pp.add_argument("--amount", required=True)
    pp.add_argument("--email", required=True)

    pp = sub.add_parser("receipts", help="Список чеков")
    pp.add_argument("payment_id", nargs="?")
    pp.add_argument("--refund-id")

    pp = sub.add_parser("run", help="Весь критический путь подряд")
    pp.add_argument("--email", required=True)
    pp.add_argument("--amount", default="399.00")
    pp.add_argument("--refund-amount", default="199.00")
    pp.add_argument("--pay-wait-seconds", type=int, default=600)
    pp.add_argument("--report-file", default="smoke_report.json")

    args = p.parse_args()
    handlers = {
        "list-tools": cmd_list_tools,
        "first-payment": cmd_first_payment,
        "wait-payment": cmd_wait_payment,
        "autopay": cmd_autopay,
        "refund": cmd_refund,
        "receipts": cmd_receipts,
        "run": cmd_run,
    }
    try:
        if args.cmd != "run":
            asyncio.run(_preflight())
        asyncio.run(handlers[args.cmd](args))
    except KeyboardInterrupt:
        sys.exit("Прервано")


if __name__ == "__main__":
    main()
