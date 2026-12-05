"""0.10.0: ручная корректировка баланса, даты оплаты/отключения, статистика оплат по способам, автоподстановка IP."""
import logging
import uuid
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db
from app.main import current_user, check_csrf, audit, money, subscriber_balance
from app.models import LedgerEntry, Service

log = logging.getLogger("ispbilling.ops2")
router = APIRouter(prefix="/api/ops", tags=["ops2"])


def _can_edit(user):
    if user.role not in ("admin", "operator"):
        raise HTTPException(403, "Недостаточно прав")


def _sync(db, sid):
    try:
        from app.main import radius_after_change
        radius_after_change(db, sid)
    except Exception:
        db.rollback()
        log.exception("sync failed (non-fatal)")


# ------------------------------------------------------------------ автоподстановка IP
def pick_free_ip(pools, used, pool_id=None):
    """pools: [{id, network_cidr, start_ip, end_ip, gateway}], used: [ip]. Первый свободный адрес (чистая функция)."""
    from app import ippool
    for p in pools:
        if pool_id and int(p["id"]) != int(pool_id):
            continue
        try:
            ips = ippool.free_ips(p["network_cidr"], p["start_ip"], p["end_ip"], p["gateway"], used, 1)
        except ValueError:
            continue
        if ips:
            return ips[0]
    return None


def auto_assign_ip(db, pool_id=None):
    """Свободный IP из включённых пулов, либо None (автоподстановка выключена / нет пулов / нет адресов)."""
    try:
        if not db.execute(text("SELECT auto_ip FROM radius_settings WHERE id=1")).scalar():
            return None
        pools = [dict(r) for r in db.execute(text(
            "SELECT id, network_cidr, start_ip, end_ip, gateway FROM ip_pools WHERE enabled ORDER BY name, id")).mappings().all()]
        used = [r[0] for r in db.execute(text("SELECT ipv4_address FROM services WHERE ipv4_address IS NOT NULL AND status<>'closed'")).all()]
        return pick_free_ip(pools, used, pool_id)
    except Exception:
        db.rollback()
        log.exception("auto ip failed (non-fatal)")
        return None


# ------------------------------------------------------------------ корректировка баланса
def adjust_delta(mode, current, value):
    """mode: add | sub | set -> (direction, amount) или None, если менять нечего."""
    value = Decimal(str(value))
    if mode == "add":
        return ("credit", value) if value > 0 else None
    if mode == "sub":
        return ("debit", value) if value > 0 else None
    if mode == "set":
        delta = value - Decimal(str(current))
        if delta > 0:
            return ("credit", delta)
        if delta < 0:
            return ("debit", -delta)
        return None
    raise ValueError("mode")


@router.post("/subscribers/{sid}/balance")
def balance_adjust(sid: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    """Ручная корректировка баланса: mode=add (пополнить), sub (списать), set (установить значение). Основание обязательно."""
    check_csrf(request); _can_edit(user)
    mode = payload.get("mode")
    if mode not in ("add", "sub", "set"):
        raise HTTPException(400, "Неверный тип корректировки")
    reason = str(payload.get("reason") or "").strip()
    if len(reason) < 3:
        raise HTTPException(400, "Укажите основание (не короче 3 символов)")
    try:
        value = Decimal(str(payload.get("amount")))
    except Exception:
        raise HTTPException(400, "Неверная сумма")
    if abs(value) > Decimal("1000000000") or (mode != "set" and value <= 0):
        raise HTTPException(400, "Сумма вне диапазона")
    from app.models import Subscriber
    if not db.query(Subscriber).filter(Subscriber.id == sid).with_for_update().first():
        raise HTTPException(404, "Абонент не найден")
    before = subscriber_balance(db, sid)
    op = adjust_delta(mode, before, value)
    if op is None:
        raise HTTPException(400, "Баланс уже равен этому значению" if mode == "set" else "Нулевая сумма")
    direction, amount = op
    db.add(LedgerEntry(subscriber_id=sid, direction=direction, amount=amount.quantize(Decimal("0.01")),
                       description="Корректировка: " + reason[:230], source_type="adjustment", source_id=uuid.uuid4().hex, created_by=user.id))
    db.flush()
    after = subscriber_balance(db, sid)
    audit(db, request, user, "balance_adjustment", "subscriber", sid, "{} → {} ({}): {}".format(money(before), money(after), mode, reason[:150]))
    db.commit()
    _sync(db, sid)
    return {"ok": True, "before": money(before), "balance": money(subscriber_balance(db, sid))}


# ------------------------------------------------------------------ даты оплаты и отключения
@router.put("/services/{service_id}/dates")
def service_dates(service_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    """pay_due_on — «оплатить до»: до этой даты (включительно) долг не блокирует доступ.
    disconnect_on — «отключить с даты»: с этого дня доступ закрыт независимо от баланса. Пустое значение снимает дату."""
    check_csrf(request); _can_edit(user)
    svc = db.query(Service).filter(Service.id == service_id).with_for_update().first()
    if not svc:
        raise HTTPException(404, "Услуга не найдена")

    def one(key):
        v = payload.get(key)
        if v in (None, ""):
            return None
        try:
            return date.fromisoformat(str(v)[:10])
        except ValueError:
            raise HTTPException(400, "Неверная дата")
    due, off = one("pay_due_on"), one("disconnect_on")
    if due and off and off < due:
        raise HTTPException(400, "Дата отключения раньше даты оплаты")
    db.execute(text("UPDATE services SET pay_due_on=:a, disconnect_on=:b WHERE id=:i"), {"a": due, "b": off, "i": svc.id})
    audit(db, request, user, "service_dates", "service", svc.id, "оплатить до {}, отключить с {}".format(due or "—", off or "—"))
    sub = svc.subscriber_id
    db.commit()
    _sync(db, sub)
    return {"ok": True}


# ------------------------------------------------------------------ статистика оплат
CHANNELS = [("cash", "Наличные"), ("bank", "Банк"), ("terminal", "Терминал / карта"), ("payme", "Payme (онлайн)"),
            ("payme_manual", "Payme (вручную)"), ("paynet", "Paynet (онлайн)"), ("paynet_manual", "Paynet (вручную)"), ("other", "Другое")]


def _range(frm, to):
    try:
        d1 = date.fromisoformat(frm) if frm else date.today().replace(day=1)
        d2 = date.fromisoformat(to) if to else date.today()
    except ValueError:
        raise HTTPException(400, "Неверная дата")
    if d2 < d1 or (d2 - d1).days > 800:
        raise HTTPException(400, "Период: от 1 до 800 дней")
    return d1, d2


@router.get("/payments/stats")
def payment_stats(frm: str = "", to: str = "", db: Session = Depends(get_db), user=Depends(current_user)):
    d1, d2 = _range(frm, to)
    p = {"a": d1, "b": d2 + timedelta(days=1)}
    base = ("FROM payments WHERE status='confirmed' AND created_at >= (CAST(:a AS timestamp) AT TIME ZONE 'Asia/Tashkent') "
            "AND created_at < (CAST(:b AS timestamp) AT TIME ZONE 'Asia/Tashkent')")
    by = db.execute(text("SELECT method, count(*) AS n, COALESCE(sum(amount),0) AS total " + base + " GROUP BY method"), p).mappings().all()
    known = dict(CHANNELS)
    items = {k: {"code": k, "title": t, "count": 0, "total": Decimal("0")} for k, t in CHANNELS}
    titles = {r[0]: r[1] for r in db.execute(text("SELECT code, title FROM payment_methods")).all()}
    for r in by:
        k = r["method"] if r["method"] in known else "other"
        items[k]["count"] += int(r["n"]); items[k]["total"] += Decimal(str(r["total"]))
        if r["method"] not in known:
            items[k]["title"] = "Другое" + ("" if r["method"] == "other" else " ({})".format(titles.get(r["method"], r["method"])))
    days = db.execute(text("SELECT (created_at AT TIME ZONE 'Asia/Tashkent')::date AS d, method, count(*) AS n, sum(amount) AS total " + base + " GROUP BY 1, 2 ORDER BY 1 DESC"), p).mappings().all()
    perday = {}
    for r in days:
        k = r["method"] if r["method"] in known else "other"
        row = perday.setdefault(str(r["d"]), {"date": str(r["d"]), "count": 0, "total": Decimal("0"), "by": {}})
        row["count"] += int(r["n"]); row["total"] += Decimal(str(r["total"]))
        row["by"][k] = money(Decimal(str(row["by"].get(k, "0"))) + Decimal(str(r["total"])))
    total = sum((v["total"] for v in items.values()), Decimal("0"))
    cnt = sum(v["count"] for v in items.values())
    online = items["payme"]["total"] + items["paynet"]["total"]
    manual = total - online
    return {"from": str(d1), "to": str(d2), "total": money(total), "count": cnt, "online": money(online), "manual": money(manual),
            "channels": [{"code": v["code"], "title": v["title"], "count": v["count"], "total": money(v["total"])} for v in items.values() if v["count"] or v["code"] in ("cash", "payme", "paynet", "payme_manual", "paynet_manual")],
            "days": [{"date": d["date"], "count": d["count"], "total": money(d["total"]), "by": d["by"]} for d in perday.values()]}
