#!/usr/bin/env python3
"""
«Продли» — демо-наполнение БД.

1. Upsert всех YAML-профилей в таблицу Tenant.
2. Опционально создаёт «живую» подписку для демо (страховка, план Б):
   если первая оплата на сцене задержится, у нас уже есть ACTIVE-подписка
   с payment_method_id, полученным из smoke_mcp.py.

Пример:
    python scripts/seed_demo.py
    python scripts/seed_demo.py --payment-method-id pm_xxx --email demo@example.com
"""
from __future__ import annotations

import argparse
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings, load_profiles
from app.storage import db
from app.storage.models import Subscription


def main() -> None:
    parser = argparse.ArgumentParser(description="Демо-наполнение БД «Продли»")
    parser.add_argument("--payment-method-id",
                        help="payment_method_id из smoke-теста; создаст ACTIVE-"
                             "подписку с ним")
    parser.add_argument("--email", default="demo@example.com")
    parser.add_argument("--session-id", default="seed-demo-session")
    parser.add_argument("--tenant", default=None,
                        help="профиль (по умолчанию — активный)")
    parser.add_argument("--next-charge-seconds", type=int, default=30,
                        help="через сколько секунд подписка придёт срок (демо)")
    args = parser.parse_args()

    settings = Settings()
    profiles = load_profiles(settings)
    engine = db.init_db(settings.db_path)
    db.sync_tenants(engine, profiles)
    print(f"Профили в БД: {', '.join(profiles)}")

    if not args.payment_method_id:
        return

    tenant_id = args.tenant or settings.active_tenant
    profile = profiles[tenant_id]
    subscriber = db.get_or_create_subscriber(engine, args.session_id, tenant_id)
    subscriber.email = args.email
    subscriber.consent_at = db.utcnow()
    db.save(engine, subscriber)

    existing = db.get_subscription(engine, subscriber.id)
    now = db.utcnow()
    tariff = profile.tariffs[0]
    if existing is None:
        sub = Subscription(
            subscriber_id=subscriber.id, tariff_id=tariff.id, state="ACTIVE",
            payment_method_id=args.payment_method_id,
            next_charge_at=now + timedelta(seconds=args.next_charge_seconds),
            created_at=now, updated_at=now)
        db.save(engine, sub)
        print(f"Создана ACTIVE-подписка id={sub.id}: тариф {tariff.id} "
              f"({tariff.amount} ₽), списание через {args.next_charge_seconds} с")
    else:
        existing.payment_method_id = args.payment_method_id
        existing.next_charge_at = now + timedelta(seconds=args.next_charge_seconds)
        existing.updated_at = now
        db.save(engine, existing)
        print(f"Обновлена подписка id={existing.id}")


if __name__ == "__main__":
    main()
