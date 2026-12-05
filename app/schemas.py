"""Pydantic-модели: единый контракт API (фронт ↔ бэк)."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    """Сообщение покупателя в чате."""

    session_id: str = Field(min_length=8, max_length=64)
    message: str = Field(min_length=1, max_length=2000)


class CardText(BaseModel):
    type: Literal["text"]
    text: str


class CardPaymentLink(BaseModel):
    type: Literal["payment_link"]
    url: str
    amount: str
    description: str


class CardStatus(BaseModel):
    type: Literal["status"]
    subscription_id: int | None
    state: str
    next_charge_at: datetime | None
    payment_method_saved: bool


class CardReceipt(BaseModel):
    type: Literal["receipt"]
    status: str
    amount: str
    kind: str  # payment | refund
    fiscal_document_number: str | None = None
    fiscal_storage_number: str | None = None
    fiscal_attribute: str | None = None
    registered_at: datetime | None = None


class CardApproval(BaseModel):
    type: Literal["approval"]
    approval_id: int
    kind: str  # refund | renewal
    amount: str
    args_hash: str
    expires_at: datetime


class CardSubscription(BaseModel):
    type: Literal["subscription"]
    state: str
    tariff_name: str
    next_charge_at: datetime | None
    payment_method_saved: bool


class CardError(BaseModel):
    type: Literal["error"]
    code: str
    text: str


Card = Annotated[Union[CardText, CardPaymentLink, CardStatus, CardReceipt,
                       CardApproval, CardSubscription, CardError],
                 Field(discriminator="type")]


class ChatResponse(BaseModel):
    """Ответ агента: текст + карточки виджета."""

    reply: str
    cards: list[Card] = []


class StateResponse(BaseModel):
    """Состояние для виджета (поллинг): подписка, операции, approval-и."""

    tenant: str
    tenant_name: str
    subscriber: dict | None = None
    subscription: dict | None = None
    operations: list[dict] = []
    approvals: list[dict] = []


class ApprovalRequest(BaseModel):
    """Решение человека по подтверждению (карточка возвращает args_hash)."""

    approval_id: int
    decision: Literal["approve", "reject"]
    args_hash: str


class ApprovalResponse(BaseModel):
    approved: bool
    reply: str
    cards: list[Card] = []
