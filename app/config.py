"""Конфигурация приложения: настройки из env и YAML-профили клиентов."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.catalog import Tariff, TenantProfile

log = logging.getLogger("prodli.config")


class Settings(BaseSettings):
    """Настройки приложения из .env / переменных окружения."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    mcp_url: str = "https://mcp.yookassa.ru/hackathon"
    mcp_transport: str = "auto"  # auto | streamable | sse
    mcp_timeout: float = 30.0
    active_tenant: str = "studio"
    tenants_dir: str = "tenants"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_model_fallback: str = ""
    admin_token: str = "dev-admin-token"
    demo_mode: bool = True
    db_path: str = "data/prodli.db"
    public_base_url: str = ""


@dataclass
class AppDeps:
    """Контейнер зависимостей: API, агент и фоновые задачи пользуются одним."""

    settings: Settings
    profiles: dict[str, TenantProfile] = field(default_factory=dict)
    active_id: str = ""
    engine: object | None = None  # sqlalchemy Engine (sqlite)
    llm: object | None = None  # LLMClient
    loop: object | None = None  # AgentLoop (общая история диалога)
    mcp: dict[str, object] = field(default_factory=dict)  # tenant_id -> YooKassaMCP
    metrics: object | None = None  # Metrics
    stop_event: object | None = None  # asyncio.Event

    @property
    def active_profile(self) -> TenantProfile:
        """Профиль активного клиента (один активный — ограничение MVP)."""
        return self.profiles[self.active_id]

    def active_mcp(self) -> object | None:
        """Клиент MCP активного клиента (None, если не подключён)."""
        return self.mcp.get(self.active_id)


def _profile_from_yaml(path: Path) -> TenantProfile:
    """Один YAML-файл -> TenantProfile с валидацией полей."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    tariffs: list[Tariff] = []
    for t in raw.get("tariffs") or []:
        tariffs.append(Tariff(
            id=str(t["id"]), name=str(t["name"]),
            amount=Tariff.normalize_amount(str(t["amount"])),
            period_seconds=int(t.get("period_seconds", 2592000)),
            receipt_description=str(t.get("receipt_description", t["name"]))[:128],
            payment_subject=str(t.get("payment_subject", "service")),
            payment_mode=str(t.get("payment_mode", "full_prepayment")),
            vat_code=int(t.get("vat_code", 1)),
            period_seconds_prod=(int(t["period_seconds_prod"])
                                 if t.get("period_seconds_prod") else None),
        ))
    profile = TenantProfile(
        id=str(raw["id"]), name=str(raw.get("name", raw["id"])),
        shop_id=str(raw.get("shop_id", "")),
        mcp_token_env=str(raw.get("mcp_token_env", "MCP_TOKEN_STUDIO")),
        tax_system_code=int(raw.get("tax_system_code", 3)),
        tariffs=tuple(tariffs),
        auto_approve_renewals=bool(raw.get("auto_approve_renewals", True)),
        refund_payment_mode=str(raw.get("refund_payment_mode", "full_payment")),
        description=str(raw.get("description", "")),
    )
    if not profile.tariffs:
        raise ValueError(f"{path.name}: пустой каталог тарифов")
    if not 1 <= profile.tax_system_code <= 6:
        raise ValueError(f"{path.name}: tax_system_code должен быть 1..6")
    return profile


def load_profiles(settings: Settings) -> dict[str, TenantProfile]:
    """Загрузить все профили из tenants_dir; ошибка — понятный текст."""
    directory = Path(settings.tenants_dir)
    if not directory.is_dir():
        raise SystemExit(f"Каталог профилей не найден: {directory} (создайте tenants/*.yaml)")
    profiles: dict[str, TenantProfile] = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            profile = _profile_from_yaml(path)
            profiles[profile.id] = profile
        except Exception as e:
            raise SystemExit(f"Ошибка загрузки профиля {path.name}: {e}")
    if not profiles:
        raise SystemExit(f"В {directory} нет ни одного YAML-профиля")
    for pid, p in profiles.items():
        if not os.getenv(p.mcp_token_env):
            log.warning("Тенант %s: env %s не задан — MCP будет недоступен",
                        pid, p.mcp_token_env)
    return profiles


def get_token(profile: TenantProfile) -> str:
    """Токен MCP по имени env-переменной из профиля (только из env)."""
    return os.getenv(profile.mcp_token_env, "")
