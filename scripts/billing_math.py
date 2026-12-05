"""
Pure billing arithmetic for ISP Billing Phase 1.
All monetary values use Decimal; intervals are half-open [start, end).
The caller must persist a unique idempotency key in PostgreSQL before posting ledger entries.
"""
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")

def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)

@dataclass(frozen=True)
class Proration:
    old_period_start: date
    old_period_end: date
    new_period_start: date
    new_period_end: date
    daily_rate: Decimal
    credit_unused_days: Decimal
    charge_new_period: Decimal
    net_adjustment: Decimal

def prorate_cycle(monthly_price, old_start: date, old_end: date,
                  change_date: date, new_cycle_days: int = 30) -> Proration:
    """
    Change cycle on change_date. Credit unused part of the old cycle and
    charge a new cycle from change_date. Old/new intervals are half-open.
    Price is normalized to a 30-day reference tariff.
    """
    price = money(monthly_price)
    if price < 0:
        raise ValueError("monthly_price must be non-negative")
    if old_end <= old_start:
        raise ValueError("old cycle end must be after start")
    if not (old_start <= change_date < old_end):
        raise ValueError("change_date must fall inside the current cycle")
    if new_cycle_days < 1 or new_cycle_days > 366:
        raise ValueError("new_cycle_days must be 1..366")

    elapsed = (old_end - old_start).days
    remaining = (old_end - change_date).days
    daily = price / Decimal(30)
    credit = money(daily * remaining)
    charge = money(price * Decimal(new_cycle_days) / Decimal(30))
    return Proration(
        old_period_start=old_start,
        old_period_end=old_end,
        new_period_start=change_date,
        new_period_end=change_date + timedelta(days=new_cycle_days),
        daily_rate=daily.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
        credit_unused_days=credit,
        charge_new_period=charge,
        net_adjustment=money(charge - credit),
    )

def cycle_amount(monthly_price, cycle_days: int = 30) -> Decimal:
    price = money(monthly_price)
    if price < 0 or cycle_days < 1 or cycle_days > 366:
        raise ValueError("invalid price or cycle length")
    return money(price * Decimal(cycle_days) / Decimal(30))
