"""Наблюдаемость: тайминги операций и агрегаты (MVP — в памяти)."""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field


@dataclass
class Metrics:
    """Счётчики для целей Ц1/Ц3/Ц6 (перезагрузка процесса обнуляет)."""

    link_seconds: list[float] = field(default_factory=list)
    receipt_first_try: list[bool] = field(default_factory=list)
    refund_seconds: list[float] = field(default_factory=list)
    mcp_calls: int = 0
    mcp_errors: int = 0
    guardrail_errors: int = 0
    guardrail_by_code: dict[str, int] = field(default_factory=dict)

    def record_link_seconds(self, seconds: float) -> None:
        """Ц1: время от сообщения до ссылки на оплату."""
        self.link_seconds.append(seconds)

    def record_receipt(self, first_try_success: bool) -> None:
        """Ц3: чек succeeded с первой попытки опроса."""
        self.receipt_first_try.append(first_try_success)

    def record_refund_seconds(self, seconds: float) -> None:
        """Время от create_refund до succeeded."""
        self.refund_seconds.append(seconds)

    def record_mcp(self, ok: bool) -> None:
        """Ц6: счётчики вызовов MCP и ошибок."""
        self.mcp_calls += 1
        if not ok:
            self.mcp_errors += 1

    def record_guardrail(self, code: str) -> None:
        """Ц7: счётчики срабатываний guardrails по кодам."""
        self.guardrail_errors += 1
        self.guardrail_by_code[code] = self.guardrail_by_code.get(code, 0) + 1

    def summary(self) -> dict:
        """Агрегаты для /api/admin/metrics."""
        def median(values: list[float]) -> float | None:
            return round(statistics.median(values), 2) if values else None
        receipts = self.receipt_first_try
        return {
            "link_seconds_median": median(self.link_seconds),
            "link_samples": len(self.link_seconds),
            "receipts_total": len(receipts),
            "receipts_first_try_share":
                (round(sum(receipts) / len(receipts), 3) if receipts else None),
            "refund_seconds_median": median(self.refund_seconds),
            "mcp_calls": self.mcp_calls,
            "mcp_errors": self.mcp_errors,
            "guardrail_errors": self.guardrail_errors,
            "guardrail_by_code": dict(self.guardrail_by_code),
        }
