"""Фикстуры: профиль, фейки LLM/MCP, зависимости, фабрики БД."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app.config import AppDeps, Settings
from app.core.catalog import Tariff, TenantProfile
from app.metrics import Metrics
from app.storage import db
from app.storage.models import Operation, Subscription


class FakeLLM:
    """Скриптуемый LLM: выдаёт ответы из очереди, записывает вызовы."""

    def __init__(self, script: list[dict]) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        self.calls.append({"messages": list(messages), "tools": tools})
        if not self.script:
            return {"role": "assistant", "content": "(скрипт закончился)",
                    "tool_calls": []}
        return self.script.pop(0)

    async def close(self) -> None:
        """Совместимость с LLMClient (lifespan закрывает клиент)."""


class FakeMCP:
    """Мок ЮKassa MCP: детерминированные ответы без сети."""

    def __init__(self, receipt_status: str = "succeeded") -> None:
        self.connected = True
        self.calls: list[tuple[str, dict]] = []
        self.receipt_status = receipt_status
        self._n = 0

    async def call(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, arguments))
        if name == "create_payment":
            self._n += 1
            return {"id": f"pay_{self._n}", "status": "succeeded",
                    "amount": arguments.get("amount"),
                    "confirmation_uri": f"https://pay.example/{self._n}",
                    "payment_method_id": "pm_test_1"}
        if name == "create_refund":
            self._n += 1
            return {"id": f"ref_{self._n}", "status": "succeeded"}
        if name == "get_payment":
            return {"id": (arguments.get("id") or arguments.get("payment_id")), "status": "succeeded",
                    "amount": {"value": "399.00", "currency": "RUB"},
                    "payment_method_id": "pm_test_1"}
        if name == "get_refund":
            return {"id": (arguments.get("id") or arguments.get("refund_id")), "status": "succeeded"}
        if name == "get_receipts":
            return {"items": [{"id": "rec_1", "type": "payment",
                               "status": self.receipt_status,
                               "fiscal_document_number": "FDN-1",
                               "fiscal_attribute": "FP-1",
                               "registered_at": "2026-12-05T12:00:00Z"}]}
        if name in ("get_payments", "get_refunds"):
            return {"items": []}
        raise AssertionError(f"неожиданный инструмент: {name}")

    def allowed_tools(self) -> list:
        return []

    async def ensure(self) -> bool:
        """Совместимость с YooKassaMCP.ensure."""
        return self.connected


@pytest.fixture
def profile() -> TenantProfile:
    """Демо-профиль: один тариф 399.00, предоплата, без НДС, УСН-3."""
    return TenantProfile(
        id="studio", name="Студия «Ритм»", shop_id="shop-1",
        mcp_token_env="MCP_TOKEN_STUDIO", tax_system_code=3,
        tariffs=(Tariff(id="month", name="Подписка на занятия",
                        amount=Decimal("399.00"), period_seconds=120,
                        receipt_description="Подписка на месяц занятий"),),
        auto_approve_renewals=True, refund_payment_mode="full_payment")


@pytest.fixture
def deps(tmp_path, profile) -> AppDeps:
    """AppDeps с реальной sqlite в tmp и фейками LLM/MCP."""
    settings = Settings(db_path=str(tmp_path / "test.db"))
    engine = db.init_db(settings.db_path)
    d = AppDeps(settings=settings, profiles={"studio": profile},
                active_id="studio", engine=engine, metrics=Metrics())
    d.llm = FakeLLM([])
    d.mcp["studio"] = FakeMCP()
    return d


def make_subscriber(deps, session_id: str = "test-session-0001",
                    email: str | None = None, consent: bool = False):
    """Покупатель с контакт/согласием."""
    subscriber = db.get_or_create_subscriber(deps.engine, session_id, "studio")
    subscriber.email = email
    if consent:
        subscriber.consent_at = db.utcnow()
    db.save(deps.engine, subscriber)
    return subscriber


def make_subscription(deps, subscriber, state: str = "ACTIVE",
                      next_charge_at=None, pmid: str = "pm_test_1"):
    """Подписка (один тариф из профиля)."""
    sub = Subscription(subscriber_id=subscriber.id, tariff_id="month",
                       state=state, payment_method_id=pmid,
                       next_charge_at=next_charge_at,
                       created_at=db.utcnow(), updated_at=db.utcnow())
    db.save(deps.engine, sub)
    return sub


def make_payment_op(deps, subscriber, sub, amount: str = "399.00",
                    status: str = "succeeded", mcp_id: str = "pay_1"):
    """Операция-платёж."""
    op = Operation(subscriber_id=subscriber.id, subscription_id=sub.id,
                   kind="payment", tariff_id="month", mcp_id=mcp_id,
                   amount=amount, status=status, source="chat",
                   created_at=db.utcnow(), updated_at=db.utcnow())
    db.save(deps.engine, op)
    return op


def make_refund_op(deps, subscriber, sub, amount: str, payment_mcp_id: str,
                   status: str = "succeeded"):
    """Операция-возврат по платёжу."""
    op = Operation(subscriber_id=subscriber.id, subscription_id=sub.id,
                   kind="refund", tariff_id="month",
                   mcp_id=f"ref_{amount}", refund_of_payment=payment_mcp_id,
                   amount=amount, status=status, source="approval",
                   created_at=db.utcnow(), updated_at=db.utcnow())
    db.save(deps.engine, op)
    return op
