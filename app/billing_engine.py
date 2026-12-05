"""Individual billing-cycle charging (Phase 2 logic shared by the web API and the worker).
The caller owns the transaction; this function never commits."""
import calendar
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import text

from app.models import Service, Tariff, LedgerEntry


def money(value):
    return str(Decimal(value or 0).quantize(Decimal("0.01")))


def cycle_amount(monthly_price, cycle_days):
    amount = Decimal(str(monthly_price))
    if cycle_days < 1 or cycle_days > 366:
        raise ValueError("Период должен быть от 1 до 366 дней")
    return (amount * Decimal(cycle_days) / Decimal(30)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


MODES = ("cycle", "month", "daily", "prepaid")
MODE_TITLES = {"cycle": "Индивидуальные периоды (N дней от даты подключения)",
               "month": "Календарный месяц (списание 1-го числа)",
               "daily": "Посуточно (каждый день 1/30 абонплаты)",
               "prepaid": "Предоплата (период стартует с момента оплаты)"}


def days_in_month(d):
    return calendar.monthrange(d.year, d.month)[1]


def first_of_next_month(d):
    return date(d.year + (1 if d.month == 12 else 0), d.month % 12 + 1, 1)


def _q(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def balances_for(db, subscriber_ids):
    """subscriber_id -> баланс (Decimal)."""
    ids = list({int(i) for i in subscriber_ids})
    if not ids:
        return {}
    rows = db.execute(text("SELECT subscriber_id, COALESCE(SUM(CASE WHEN direction='credit' THEN amount ELSE -amount END),0) "
                           "FROM ledger_entries WHERE subscriber_id = ANY(:ids) GROUP BY subscriber_id"), {"ids": ids}).all()
    out = {i: Decimal("0") for i in ids}
    out.update({r[0]: Decimal(str(r[1])) for r in rows})
    return out


def can_start_prepaid(balance, amount):
    """Предоплата: период стартует, только если на счёте хватает на весь период."""
    return Decimal(amount) <= 0 or Decimal(balance) >= Decimal(amount)


def period_end(mode, start, cycle_days=30):
    if mode == "month":
        return first_of_next_month(start)
    if mode == "daily":
        return start + timedelta(days=1)
    return start + timedelta(days=int(cycle_days or 30))


def period_amount(mode, price, start, end, cycle_days=30, prorate_first=True):
    """Сумма списания за период [start, end) до скидки."""
    price = Decimal(str(price))
    if mode == "daily":
        return _q(price / days_in_month(start))
    if mode == "month":
        if start.day == 1 or not prorate_first:
            return _q(price)
        return _q(price * Decimal((end - start).days) / Decimal(days_in_month(start)))
    return cycle_amount(price, int(cycle_days or 30))


def first_charge_date(mode, today, cycle_days=30):
    """Дата первого списания для нового абонента: сегодня; для месяца — тоже сегодня (частичный период)."""
    return today


def tariff_change_amounts(charged_amount, new_full_amount, total_days, remaining_days):
    """Пересчёт при смене тарифа внутри оплаченного периода.
    Возвращает (возврат за неиспользованную часть по старому тарифу, списание за ту же часть по новому)."""
    if total_days <= 0 or remaining_days <= 0:
        return Decimal("0.00"), Decimal("0.00")
    remaining_days = min(remaining_days, total_days)
    k = Decimal(remaining_days) / Decimal(total_days)
    return _q(Decimal(str(charged_amount)) * k), _q(Decimal(str(new_full_amount)) * k)


def load_mode(db):
    """(charge_mode, prorate_first); 'cycle' если миграция 007 ещё не применена."""
    try:
        with db.begin_nested():
            row = db.execute(text("SELECT charge_mode, prorate_first FROM billing_settings WHERE id=1")).first()
    except Exception:
        return "cycle", True
    if not row or row[0] not in MODES:
        return "cycle", True
    return row[0], bool(row[1])


def plan_periods(mode, prorate_first, price, start, today, cycle_days=30, discount=None, cap=None):
    """Периоды, которые нужно начислить на дату today: [(start, end, amount)]."""
    cap = cap or (31 if mode == "daily" else 2)
    if mode == "prepaid":
        if start > today:
            return []
        end = period_end(mode, today, cycle_days)
        return [(today, end, apply_discount(period_amount(mode, price, today, end, cycle_days, prorate_first), discount))]
    out, cur = [], start
    while cur <= today and len(out) < cap:
        end = period_end(mode, cur, cycle_days)
        out.append((cur, end, apply_discount(period_amount(mode, price, cur, end, cycle_days, prorate_first), discount)))
        cur = end
    return out


def load_discounts(db):
    """subscriber_id -> discount percent (empty if migration 004 is not applied)."""
    try:
        with db.begin_nested():
            rows = db.execute(text("SELECT subscriber_id, discount_percent FROM subscriber_settings WHERE discount_percent > 0")).all()
    except Exception:
        return {}
    return {r[0]: Decimal(str(r[1])) for r in rows}


def apply_discount(amount, percent):
    if not percent:
        return amount
    return (Decimal(amount) * (Decimal(100) - Decimal(percent)) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def run_cycle_charges(db, today=None, actor_id=None, only_service_id=None, only_subscriber_id=None):
    today = today or date.today()
    mode, prorate_first = load_mode(db)
    charged, reconciled, total, processed = 0, 0, Decimal("0.00"), []
    discounts = load_discounts(db)
    q = db.query(Service).filter(
        Service.status == "active", Service.next_charge_on.isnot(None), Service.next_charge_on <= today)
    if only_service_id is not None:
        q = q.filter(Service.id == only_service_id)
    if only_subscriber_id is not None:
        q = q.filter(Service.subscriber_id == only_subscriber_id)
    services = q.order_by(Service.next_charge_on, Service.id).with_for_update().all()
    closed = {r[0] for r in db.execute(text("SELECT id FROM subscribers WHERE status='closed'")).all()}
    bal = balances_for(db, [x.subscriber_id for x in services]) if mode == "prepaid" else {}
    awaiting = 0
    for svc in services:
        if svc.subscriber_id in closed:
            continue
        tariff = db.query(Tariff).filter(Tariff.id == svc.tariff_id, Tariff.is_active.is_(True)).first() if svc.tariff_id else None
        if not tariff:
            continue
        days = int(svc.billing_cycle_days or 30)
        disc = discounts.get(svc.subscriber_id)
        for start, end, amount in plan_periods(mode, prorate_first, tariff.monthly_price, svc.next_charge_on, today, days, disc):
            if mode == "prepaid" and not can_start_prepaid(bal.get(svc.subscriber_id, Decimal("0")), amount):
                awaiting += 1
                break
            key = "cycle:{}:{}:{}".format(svc.id, start.isoformat(), end.isoformat())
            inserted = db.execute(text(
                "INSERT INTO billing_cycles (service_id,period_start,period_end,amount,status,idempotency_key) "
                "VALUES (:sid,:ps,:pe,:amount,'open',:key) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id"
            ), {"sid": svc.id, "ps": start, "pe": end, "amount": amount, "key": key}).first()
            if not inserted:
                existing = db.execute(text("SELECT status FROM billing_cycles WHERE idempotency_key=:key"), {"key": key}).first()
                if existing and existing[0] == "charged":
                    svc.next_charge_on = end
                    svc.last_billed_through = end
                    svc.billing_anchor_date = svc.billing_anchor_date or start
                    continue
                break
            cycle_id, ledger_id = inserted[0], None
            legacy = db.query(LedgerEntry).filter(
                LedgerEntry.source_type == "monthly_charge",
                LedgerEntry.source_id == "service:{}:{}".format(svc.id, start.strftime("%Y-%m"))).first()
            if legacy:
                ledger_id = legacy.id
                reconciled += 1
            elif amount > 0:
                entry = LedgerEntry(subscriber_id=svc.subscriber_id, direction="debit", amount=amount,
                                    description="Абонентская плата {} за {} — {}".format(tariff.name, start.isoformat(), end.isoformat()) + (" (скидка {}%)".format(disc.normalize()) if disc else ""),
                                    source_type="billing_cycle", source_id=key, created_by=actor_id)
                db.add(entry)
                db.flush()
                ledger_id = entry.id
                total += amount
                if mode == "prepaid":
                    bal[svc.subscriber_id] = bal.get(svc.subscriber_id, Decimal("0")) - amount
            db.execute(text("UPDATE billing_cycles SET status='charged',charged_at=now(),ledger_entry_id=:lid WHERE id=:cid"),
                       {"lid": ledger_id, "cid": cycle_id})
            svc.billing_anchor_date = svc.billing_anchor_date or start
            svc.billing_cycle_days = days
            svc.last_billed_through = end
            svc.next_charge_on = end
            charged += 1
            processed.append({"service_id": svc.id, "period_start": str(start), "period_end": str(end),
                              "amount": money(amount), "reconciled_existing_charge": bool(legacy)})
    return {"ok": True, "charged_services": charged, "total": money(total), "next_run_date": str(today),
            "items": processed, "reconciled_existing": reconciled, "billing_mode": mode, "awaiting_payment": awaiting}


def preview_charges(db, today=None):
    """Без записи: что будет начислено на today."""
    today = today or date.today()
    mode, prorate_first = load_mode(db)
    discounts = load_discounts(db)
    due, total = [], Decimal("0.00")
    services = db.query(Service).filter(Service.status == "active", Service.next_charge_on.isnot(None),
                                        Service.next_charge_on <= today).order_by(Service.next_charge_on, Service.id).all()
    closed = {r[0] for r in db.execute(text("SELECT id FROM subscribers WHERE status='closed'")).all()}
    bal = balances_for(db, [x.subscriber_id for x in services]) if mode == "prepaid" else {}
    waiting = []
    for svc in services:
        if svc.subscriber_id in closed:
            continue
        tariff = db.query(Tariff).filter(Tariff.id == svc.tariff_id, Tariff.is_active.is_(True)).first() if svc.tariff_id else None
        if not tariff:
            continue
        days = int(svc.billing_cycle_days or 30)
        for start, end, amount in plan_periods(mode, prorate_first, tariff.monthly_price, svc.next_charge_on, today, days, discounts.get(svc.subscriber_id)):
            if mode == "prepaid" and not can_start_prepaid(bal.get(svc.subscriber_id, Decimal("0")), amount):
                waiting.append({"service_id": svc.id, "subscriber_id": svc.subscriber_id, "username": svc.pppoe_username or "",
                                "need": money(amount), "balance": money(bal.get(svc.subscriber_id, 0)), "tariff": tariff.name})
                break
            key = "cycle:{}:{}:{}".format(svc.id, start.isoformat(), end.isoformat())
            if db.execute(text("SELECT 1 FROM billing_cycles WHERE idempotency_key=:k AND status='charged'"), {"k": key}).first():
                continue
            legacy = db.query(LedgerEntry).filter(LedgerEntry.source_type == "monthly_charge",
                LedgerEntry.source_id == "service:{}:{}".format(svc.id, start.strftime("%Y-%m"))).first()
            due_amount = Decimal("0.00") if legacy else amount
            due.append({"service_id": svc.id, "subscriber_id": svc.subscriber_id, "username": svc.pppoe_username or "",
                        "amount": money(due_amount), "tariff_amount": money(amount), "already_paid_legacy": bool(legacy),
                        "next_charge_on": str(start), "period_start": str(start), "period_end": str(end),
                        "cycle_days": (end - start).days, "tariff": tariff.name})
            total += due_amount
    return {"due_count": len(due), "total": money(total), "items": due[:500], "billing_mode": mode,
            "billing_mode_title": MODE_TITLES.get(mode, mode), "awaiting": waiting[:300], "awaiting_count": len(waiting)}


def unfreeze_due(db, today=None):
    """Размораживает услуги, у которых frozen_until наступил. Для режима 'cycle' сдвигает next_charge_on
    на длительность заморозки (оплаченные дни не пропадают). Возвращает список service_id."""
    today = today or date.today()
    mode, _ = load_mode(db)
    try:
        with db.begin_nested():
            rows = db.execute(text("SELECT id, frozen_from, next_charge_on FROM services WHERE status='frozen' "
                                   "AND frozen_until IS NOT NULL AND frozen_until <= :t FOR UPDATE"), {"t": today}).all()
            for sid, ffrom, nxt in rows:
                shift = (today - ffrom).days if (ffrom and mode == "cycle" and nxt) else 0
                db.execute(text("UPDATE services SET status='active', frozen_from=NULL, frozen_until=NULL, "
                                "next_charge_on = CASE WHEN :sh > 0 AND next_charge_on IS NOT NULL THEN next_charge_on + :sh ELSE next_charge_on END "
                                "WHERE id=:i"), {"sh": shift, "i": sid})
            return [r[0] for r in rows]
    except Exception:
        return []
