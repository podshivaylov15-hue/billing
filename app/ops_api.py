"""0.8.0: услуги абонента, смена тарифа, заморозка, пароли, отключение сессии, режимы начисления,
импорт абонентов пачками и параллельная работа с Carbon."""
import logging
import os
import secrets
import string
import uuid
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import billing_engine as B
from app import importer as IM
from app import radius_logic as L
from app.database import get_db
from app.main import current_user, require_admin, check_csrf, audit, money
from app.models import Service, Tariff, Subscriber, LedgerEntry
from app.secrets_util import encrypt_secret, decrypt_secret

log = logging.getLogger("ispbilling.ops")
router = APIRouter(prefix="/api/ops", tags=["ops"])

SITE_FILE = "/etc/freeradius/3.0/sites-available/ispbilling"


def _can_edit(user):
    if user.role not in ("admin", "operator"):
        raise HTTPException(403, "Недостаточно прав")


def _sync(db, subscriber_id):
    try:
        from app.main import radius_after_change
        radius_after_change(db, subscriber_id)
    except Exception:
        db.rollback()
        log.exception("radius sync failed (non-fatal)")


def gen_password(n=10):
    alphabet = string.ascii_letters.replace("l", "").replace("I", "").replace("O", "") + string.digits.replace("0", "").replace("1", "")
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _service_or_404(db, service_id):
    svc = db.query(Service).filter(Service.id == service_id).with_for_update().first()
    if not svc:
        raise HTTPException(404, "Услуга не найдена")
    return svc


def _date(v, field):
    if v in (None, ""):
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise HTTPException(400, "Неверная дата: " + field)


# ------------------------------------------------------------------ настройки начислений и параллельного режима
@router.get("/billing/settings")
def billing_settings(db: Session = Depends(get_db), user=Depends(current_user)):
    mode, prorate = B.load_mode(db)
    r = db.execute(text("SELECT auto_charge_enabled, auto_charge_hour, silent_unknown, auto_ip FROM radius_settings WHERE id=1")).first()
    b = db.execute(text("SELECT debt_block_enabled, debt_block_threshold FROM billing_settings WHERE id=1")).first()
    return {"charge_mode": mode, "prorate_first": prorate,
            "modes": [{"id": m, "title": B.MODE_TITLES[m]} for m in B.MODES],
            "auto_charge_enabled": bool(r[0]) if r else False, "auto_charge_hour": r[1] if r else 3,
            "silent_unknown": bool(r[2]) if r else True, "auto_ip": bool(r[3]) if r else True,
            "debt_block_enabled": bool(b[0]) if b else False, "debt_block_threshold": money(b[1]) if b else "0.00"}


@router.put("/billing/settings")
def save_billing_settings(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    """Частичное обновление: меняются только переданные поля."""
    check_csrf(request)
    cur = billing_settings(db, user)
    mode = payload.get("charge_mode", cur["charge_mode"])
    if mode not in B.MODES:
        raise HTTPException(400, "Неизвестный режим начисления")
    hour = int(payload.get("auto_charge_hour", cur["auto_charge_hour"]))
    if hour < 0 or hour > 23:
        raise HTTPException(400, "Час автоначисления: 0–23")
    try:
        thr = Decimal(str(payload.get("debt_block_threshold", cur["debt_block_threshold"])))
    except Exception:
        raise HTTPException(400, "Неверный порог блокировки")
    if thr < 0 or thr > Decimal("1000000000"):
        raise HTTPException(400, "Порог блокировки вне диапазона")
    g = lambda k: payload.get(k, cur[k])
    db.execute(text("UPDATE billing_settings SET charge_mode=:m, prorate_first=:p, debt_block_enabled=:d, debt_block_threshold=:t, updated_at=now() WHERE id=1"),
               {"m": mode, "p": bool(g("prorate_first")), "d": bool(g("debt_block_enabled")), "t": thr})
    db.execute(text("UPDATE radius_settings SET auto_charge_enabled=:a, auto_charge_hour=:h, silent_unknown=:s, auto_ip=:ip WHERE id=1"),
               {"a": bool(g("auto_charge_enabled")), "h": hour, "s": bool(g("silent_unknown")), "ip": bool(g("auto_ip"))})
    audit(db, request, user, "billing_settings", "billing", 1, "режим {} -> {}, автоначисление {} в {}:00, блокировка при долге: {} (порог {}), молчать: {}".format(
        cur["charge_mode"], mode, bool(g("auto_charge_enabled")), hour, bool(g("debt_block_enabled")), thr, bool(g("silent_unknown"))))
    db.commit()
    try:
        from app import radius_sync
        radius_sync.enforce_all(db, source="settings")
    except Exception:
        db.rollback()
        log.exception("radius sync after settings failed (non-fatal)")
    return {"ok": True}


@router.get("/parallel/status")
def parallel_status(db: Session = Depends(get_db), user=Depends(current_user)):
    one = lambda q: (db.execute(text(q)).scalar() or 0)
    out = {"subscribers": one("SELECT count(*) FROM subscribers"),
           "services": one("SELECT count(*) FROM services WHERE pppoe_username IS NOT NULL"),
           "imported": one("SELECT count(*) FROM subscribers WHERE import_batch_id IS NOT NULL"),
           "silent_unknown": bool(db.execute(text("SELECT silent_unknown FROM radius_settings WHERE id=1")).scalar())}
    try:
        out["foreign_sessions"] = one("SELECT count(DISTINCT a.username) FROM radacct a WHERE a.acctstoptime IS NULL "
                                      "AND NOT EXISTS (SELECT 1 FROM services v WHERE v.pppoe_username = a.username)")
        out["own_sessions"] = one("SELECT count(DISTINCT a.username) FROM radacct a WHERE a.acctstoptime IS NULL "
                                  "AND EXISTS (SELECT 1 FROM services v WHERE v.pppoe_username = a.username)")
    except Exception:
        db.rollback()
        out["foreign_sessions"] = out["own_sessions"] = None
    try:
        with open(SITE_FILE, "r", encoding="utf-8") as fh:
            out["site_has_silent_mode"] = "Do-Not-Respond" in fh.read()
    except OSError:
        out["site_has_silent_mode"] = None
    return out


# ------------------------------------------------------------------ услуги абонента
def _svc_row(r):
    return {"id": r["id"], "tariff_id": r["tariff_id"], "tariff": r["tariff"] or "", "price": money(r["price"] or 0),
            "pppoe_username": r["pppoe_username"] or "", "ip": r["ipv4_address"] or "", "mac": r["mac_address"] or "",
            "router_id": r["router_id"], "router": r["router"] or "", "status": r["status"],
            "started_on": str(r["started_on"] or ""), "next_charge_on": str(r["next_charge_on"] or ""),
            "cycle_days": r["billing_cycle_days"], "frozen_from": str(r["frozen_from"] or ""),
            "frozen_until": str(r["frozen_until"] or ""), "pay_due_on": str(r["pay_due_on"] or ""), "disconnect_on": str(r["disconnect_on"] or ""), "has_password": bool(r["pppoe_password_enc"])}


_SVC_SQL = ("SELECT v.id, v.tariff_id, t.name AS tariff, t.monthly_price AS price, v.pppoe_username, v.ipv4_address, v.mac_address, "
            "v.router_id, rt.name AS router, v.status, v.started_on, v.next_charge_on, v.billing_cycle_days, v.frozen_from, "
            "v.frozen_until, v.pay_due_on, v.disconnect_on, v.pppoe_password_enc FROM services v LEFT JOIN tariffs t ON t.id=v.tariff_id "
            "LEFT JOIN routers rt ON rt.id=v.router_id ")


@router.get("/subscribers/{sid}/services")
def list_services(sid: int, db: Session = Depends(get_db), user=Depends(current_user)):
    rows = db.execute(text(_SVC_SQL + "WHERE v.subscriber_id=:s ORDER BY v.id"), {"s": sid}).mappings().all()
    tariffs = db.execute(text("SELECT id, name, monthly_price, download_mbps, upload_mbps FROM tariffs WHERE is_active ORDER BY monthly_price, name")).mappings().all()
    routers = db.execute(text("SELECT id, name FROM routers WHERE enabled ORDER BY name")).mappings().all()
    mode = B.load_mode(db)[0]
    pools = db.execute(text("SELECT id, name FROM ip_pools WHERE enabled ORDER BY name")).mappings().all()
    return {"items": [_svc_row(r) for r in rows], "mode": mode, "pools": [dict(x) for x in pools],
            "tariffs": [{"id": t["id"], "name": t["name"], "price": money(t["monthly_price"]), "down": t["download_mbps"], "up": t["upload_mbps"]} for t in tariffs],
            "routers": [dict(r) for r in routers]}


def _check_login_ip(db, login, ip, exclude_id=None):
    if not L.valid_username(login):
        raise HTTPException(400, "Логин: латиница, цифры и _ . @ : - (до 64 символов)")
    q = "SELECT id FROM services WHERE pppoe_username=:u" + (" AND id<>:i" if exclude_id else "")
    if db.execute(text(q), {"u": login, "i": exclude_id}).first():
        raise HTTPException(409, "Такой PPPoE логин уже используется")
    if ip:
        if not L.valid_ipv4(ip):
            raise HTTPException(400, "Неверный IPv4 адрес")
        q = "SELECT id FROM services WHERE ipv4_address=:a AND status<>'closed'" + (" AND id<>:i" if exclude_id else "")
        if db.execute(text(q), {"a": ip, "i": exclude_id}).first():
            raise HTTPException(409, "Этот IP уже выдан другой услуге")


@router.post("/subscribers/{sid}/services")
def add_service(sid: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request); _can_edit(user)
    if not db.query(Subscriber).filter(Subscriber.id == sid).first():
        raise HTTPException(404, "Абонент не найден")
    login = str(payload.get("pppoe_username") or "").strip()
    ip = str(payload.get("ipv4_address") or "").strip()
    auto_ip = False
    if not ip and not payload.get("dynamic_ip"):
        from app.ops2_api import auto_assign_ip
        ip = auto_assign_ip(db, payload.get("pool_id")) or ""
        auto_ip = bool(ip)
    _check_login_ip(db, login, ip)
    tid = payload.get("tariff_id")
    if not tid or not db.query(Tariff).filter(Tariff.id == int(tid)).first():
        raise HTTPException(400, "Выберите тариф")
    password = str(payload.get("password") or "") or gen_password()
    if len(password) > 120:
        raise HTTPException(400, "Пароль слишком длинный")
    started = _date(payload.get("started_on"), "дата подключения") or date.today()
    svc = Service(subscriber_id=sid, tariff_id=int(tid), pppoe_username=login, pppoe_password_enc=encrypt_secret(password),
                  ipv4_address=ip or None, mac_address=str(payload.get("mac_address") or "").strip()[:32] or None,
                  router_id=int(payload["router_id"]) if payload.get("router_id") else None, status="active",
                  started_on=started, next_charge_on=_date(payload.get("next_charge_on"), "следующее списание") or started)
    db.add(svc)
    db.flush()
    charged = B.run_cycle_charges(db, actor_id=user.id, only_service_id=svc.id)
    audit(db, request, user, "service_add", "subscriber", sid, "Добавлена услуга, логин {}; списано сразу {}".format(login, charged["total"]))
    db.commit()
    _sync(db, sid)
    return {"ok": True, "id": svc.id, "password": password, "charged": charged["total"], "ip": ip, "ip_auto": auto_ip}


@router.put("/services/{service_id}")
def edit_service(service_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request); _can_edit(user)
    svc = _service_or_404(db, service_id)
    old_login = svc.pppoe_username
    login = str(payload.get("pppoe_username", svc.pppoe_username) or "").strip()
    ip = str(payload.get("ipv4_address", svc.ipv4_address) or "").strip()
    _check_login_ip(db, login, ip, exclude_id=svc.id)
    svc.pppoe_username, svc.ipv4_address = login, ip or None
    svc.mac_address = str(payload.get("mac_address", svc.mac_address) or "").strip()[:32] or None
    if "router_id" in payload:
        svc.router_id = int(payload["router_id"]) if payload["router_id"] else None
    if "next_charge_on" in payload:
        svc.next_charge_on = _date(payload["next_charge_on"], "следующее списание")
    for key, label in (("pay_due_on", "дата оплаты"), ("disconnect_on", "дата отключения")):
        if key in payload:
            setattr(svc, key, _date(payload[key], label))
    if "cycle_days" in payload and payload["cycle_days"]:
        days = int(payload["cycle_days"])
        if days < 1 or days > 366:
            raise HTTPException(400, "Период 1–366 дней")
        svc.billing_cycle_days = days
    if old_login and old_login != login:
        db.execute(text("DELETE FROM radcheck WHERE username=:u"), {"u": old_login})
        db.execute(text("DELETE FROM radreply WHERE username=:u"), {"u": old_login})
    audit(db, request, user, "service_edit", "service", svc.id, "логин {} -> {}, ip {}".format(old_login, login, ip or "—"))
    sub = svc.subscriber_id
    db.commit()
    _sync(db, sub)
    return {"ok": True}


@router.get("/services/{service_id}/password")
def show_password(service_id: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    _can_edit(user)
    svc = db.query(Service).filter(Service.id == service_id).first()
    if not svc:
        raise HTTPException(404, "Услуга не найдена")
    pw = decrypt_secret(svc.pppoe_password_enc)
    audit(db, request, user, "service_password_view", "service", svc.id, "Просмотр пароля PPPoE")
    db.commit()
    if pw is None:
        raise HTTPException(409, "Пароль не задан или не расшифровывается (изменился APP_SECRET?)")
    return {"password": pw}


@router.post("/services/{service_id}/password")
def set_password(service_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request); _can_edit(user)
    svc = _service_or_404(db, service_id)
    pw = str(payload.get("password") or "") or gen_password()
    if len(pw) > 120:
        raise HTTPException(400, "Пароль слишком длинный")
    svc.pppoe_password_enc = encrypt_secret(pw)
    audit(db, request, user, "service_password_set", "service", svc.id, "Пароль PPPoE изменён")
    sub = svc.subscriber_id
    db.commit()
    _sync(db, sub)
    return {"ok": True, "password": pw}


@router.post("/services/{service_id}/tariff")
def change_tariff(service_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    """mode=next: новый тариф с следующего периода; mode=now: с сегодняшнего дня с пересчётом оплаченного периода."""
    check_csrf(request); _can_edit(user)
    svc = _service_or_404(db, service_id)
    new = db.query(Tariff).filter(Tariff.id == int(payload.get("tariff_id") or 0)).first()
    if not new:
        raise HTTPException(400, "Выберите тариф")
    if svc.tariff_id == new.id:
        raise HTTPException(400, "Этот тариф уже назначен")
    old = db.query(Tariff).filter(Tariff.id == svc.tariff_id).first() if svc.tariff_id else None
    when = payload.get("mode", "next")
    if when not in ("next", "now"):
        raise HTTPException(400, "Неверный режим смены тарифа")
    note, today = "со следующего периода", date.today()
    mode, prorate = B.load_mode(db)
    if when == "now" and old and mode != "daily":
        cyc = db.execute(text("SELECT period_start, period_end, amount FROM billing_cycles WHERE service_id=:s AND status='charged' "
                              "AND period_start<=:t AND period_end>:t ORDER BY period_start DESC LIMIT 1"), {"s": svc.id, "t": today}).first()
        if cyc:
            start, end, charged = cyc
            disc = B.load_discounts(db).get(svc.subscriber_id)
            new_full = B.apply_discount(B.period_amount(mode, new.monthly_price, start, end, (end - start).days, prorate), disc)
            refund, charge = B.tariff_change_amounts(charged, new_full, (end - start).days, (end - today).days)
            tag = uuid.uuid4().hex[:10]
            if refund > 0:
                db.add(LedgerEntry(subscriber_id=svc.subscriber_id, direction="credit", amount=refund, source_type="tariff_change",
                                   source_id="tc:{}:{}:r".format(svc.id, tag), created_by=user.id,
                                   description="Возврат за неиспользованную часть периода (тариф {}), до {}".format(old.name, end)))
            if charge > 0:
                db.add(LedgerEntry(subscriber_id=svc.subscriber_id, direction="debit", amount=charge, source_type="tariff_change",
                                   source_id="tc:{}:{}:c".format(svc.id, tag), created_by=user.id,
                                   description="Списание за оставшуюся часть периода по тарифу {}, до {}".format(new.name, end)))
            note = "с сегодняшнего дня, возврат {} / списание {}".format(money(refund), money(charge))
        else:
            note = "с сегодняшнего дня (оплаченного периода нет, пересчёта нет)"
    svc.tariff_id = new.id
    if not svc.ipv4_address:
        from app.ops2_api import auto_assign_ip
        new_ip = auto_assign_ip(db)
        if new_ip:
            svc.ipv4_address = new_ip
            note += "; выдан IP {}".format(new_ip)
    db.flush()
    charged = B.run_cycle_charges(db, actor_id=user.id, only_service_id=svc.id)
    if charged["charged_services"]:
        note += "; сразу списано {} UZS за период по новому тарифу".format(charged["total"])
    audit(db, request, user, "tariff_change", "service", svc.id, "{} -> {}, {}".format(old.name if old else "—", new.name, note))
    sub = svc.subscriber_id
    db.commit()
    _sync(db, sub)
    return {"ok": True, "message": "Тариф изменён: " + note}


@router.post("/services/{service_id}/freeze")
def freeze(service_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request); _can_edit(user)
    svc = _service_or_404(db, service_id)
    if svc.status != "active":
        raise HTTPException(409, "Заморозить можно только активную услугу")
    until = _date(payload.get("until"), "дата окончания")
    if until and until <= date.today():
        raise HTTPException(400, "Дата окончания заморозки должна быть в будущем")
    svc.status = "frozen"
    db.execute(text("UPDATE services SET frozen_from=:f, frozen_until=:u WHERE id=:i"), {"f": date.today(), "u": until, "i": svc.id})
    audit(db, request, user, "service_freeze", "service", svc.id, "до {}".format(until or "ручной разморозки"))
    sub = svc.subscriber_id
    db.commit()
    _sync(db, sub)
    return {"ok": True}


@router.post("/services/{service_id}/unfreeze")
def unfreeze(service_id: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request); _can_edit(user)
    svc = _service_or_404(db, service_id)
    if svc.status != "frozen":
        raise HTTPException(409, "Услуга не заморожена")
    db.execute(text("UPDATE services SET frozen_until=:t WHERE id=:i"), {"t": date.today(), "i": svc.id})
    B.unfreeze_due(db)
    audit(db, request, user, "service_unfreeze", "service", svc.id, "Разморожена вручную")
    sub = svc.subscriber_id
    db.commit()
    _sync(db, sub)
    return {"ok": True}


@router.post("/services/{service_id}/disconnect")
def disconnect(service_id: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request); _can_edit(user)
    svc = db.query(Service).filter(Service.id == service_id).first()
    if not svc or not svc.pppoe_username:
        raise HTTPException(404, "Услуга не найдена")
    from app import radius_sync, router_push
    login = svc.pppoe_username
    kicked, errors, tried = 0, [], 0
    try:
        kicked, errors, tried = router_push.kick_login(db, login)
    except Exception as exc:
        errors = [str(exc)[:150]]
    if kicked:
        res = {"sessions": kicked, "sent": kicked, "via": "api",
               "message": "Сессия сброшена через API роутера ({}). Абонент переподключится.".format(login)}
    else:
        coa = radius_sync.disconnect_now(db, login)
        if coa.get("sent"):
            res = dict(coa, via="coa", message="Команда Disconnect отправлена (CoA).")
        else:
            why = []
            if not tried:
                why.append("API-доступ к роутеру не сохранён («Оборудование / NAS → API доступ»)")
            elif errors:
                why.append("API: " + "; ".join(errors))
            else:
                why.append("по API сессия {} на роутере не найдена (абонент не в сети?)".format(login))
            why.append("CoA: " + str(coa.get("message", "")))
            res = {"sessions": coa.get("sessions", 0), "sent": 0, "via": "none", "message": " | ".join(why)}
    if res.get("sent"):
        try:
            db.execute(text("UPDATE session_history SET ended_at=now(), end_reason='сброс из панели' WHERE login=:l AND ended_at IS NULL"), {"l": login})
        except Exception:
            db.rollback()
    audit(db, request, user, "session_disconnect", "service", svc.id, str(res.get("message", ""))[:200])
    db.commit()
    return res


@router.get("/subscribers/{sid}/sessions")
def sessions(sid: int, db: Session = Depends(get_db), user=Depends(current_user)):
    out = []
    try:
        rows = db.execute(text(
            "SELECT a.username, host(a.framedipaddress) AS ip, a.acctstarttime, a.acctstoptime, a.acctsessiontime, "
            "a.acctinputoctets, a.acctoutputoctets, a.acctterminatecause, a.callingstationid "
            "FROM radacct a WHERE a.username IN (SELECT pppoe_username FROM services WHERE subscriber_id=:s AND pppoe_username IS NOT NULL) "
            "ORDER BY a.acctstarttime DESC NULLS LAST LIMIT 60"), {"s": sid}).mappings().all()
        out += [{"username": r["username"], "ip": r["ip"] or "", "start": r["acctstarttime"].isoformat() if r["acctstarttime"] else "",
                 "stop": r["acctstoptime"].isoformat() if r["acctstoptime"] else "", "seconds": r["acctsessiontime"] or 0,
                 "in_bytes": int(r["acctinputoctets"] or 0), "out_bytes": int(r["acctoutputoctets"] or 0),
                 "cause": r["acctterminatecause"] or "", "mac": r["callingstationid"] or "", "source": "radius"} for r in rows]
    except Exception:
        db.rollback()
    try:
        rows = db.execute(text(
            "SELECT login, ip, caller_id, started_at, ended_at, last_seen, end_reason FROM session_history "
            "WHERE login IN (SELECT pppoe_username FROM services WHERE subscriber_id=:s AND pppoe_username IS NOT NULL) "
            "ORDER BY started_at DESC LIMIT 100"), {"s": sid}).mappings().all()
        for r in rows:
            end = r["ended_at"] or r["last_seen"]
            out.append({"username": r["login"], "ip": r["ip"] or "", "start": r["started_at"].isoformat(),
                        "stop": r["ended_at"].isoformat() if r["ended_at"] else "", "seconds": int((end - r["started_at"]).total_seconds()),
                        "in_bytes": 0, "out_bytes": 0, "cause": r["end_reason"] or "", "mac": r["caller_id"] or "", "source": "router"})
    except Exception:
        db.rollback()
    out.sort(key=lambda x: x["start"], reverse=True)
    return {"items": out[:150]}


@router.get("/subscribers/{sid}/cycles")
def cycles(sid: int, db: Session = Depends(get_db), user=Depends(current_user)):
    rows = db.execute(text("SELECT c.period_start, c.period_end, c.amount, c.status, c.charged_at, v.pppoe_username FROM billing_cycles c "
                           "JOIN services v ON v.id=c.service_id WHERE v.subscriber_id=:s ORDER BY c.period_start DESC, c.id DESC LIMIT 60"),
                      {"s": sid}).mappings().all()
    return {"items": [{"start": str(r["period_start"]), "end": str(r["period_end"]), "amount": money(r["amount"]), "status": r["status"],
                       "charged_at": r["charged_at"].isoformat() if r["charged_at"] else "", "login": r["pppoe_username"] or ""} for r in rows]}


# ------------------------------------------------------------------ импорт абонентов пачками
def _first_charge_default(mode, today):
    if mode == "month":
        return B.first_of_next_month(today)
    if mode == "daily":
        return today + timedelta(days=1)
    return today + timedelta(days=30)


def _analyze(db, payload):
    try:
        headers, rows = IM.parse_csv(payload.get("csv_text"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    mapping = payload.get("mapping") or IM.auto_mapping(headers)
    mapping = {k: (None if mapping.get(k) in (None, "") else int(mapping[k])) for k, _l, _r in IM.FIELDS}
    opts = {"default_password": str(payload.get("default_password") or "")}
    tariffs = {r[1].strip().lower(): r[0] for r in db.execute(text("SELECT id, name FROM tariffs")).all()}
    default_tariff = int(payload["default_tariff_id"]) if payload.get("default_tariff_id") else None
    existing_logins = {r[0] for r in db.execute(text("SELECT pppoe_username FROM services WHERE pppoe_username IS NOT NULL")).all()}
    seen, items = set(), []
    for n, raw in enumerate(rows, start=2):
        data = IM.extract_row(raw, mapping)
        clean, err = IM.validate_row(data, opts)
        status = "new"
        if not err:
            if clean["login"] in existing_logins:
                status, err = "exists", "логин уже есть в биллинге"
            elif clean["login"] in seen:
                status, err = "error", "повтор логина в файле"
            else:
                tid = tariffs.get(clean["tariff"].strip().lower()) or default_tariff
                if not tid:
                    status, err = "error", "тариф «{}» не найден".format(clean["tariff"])
                else:
                    clean["tariff_id"] = tid
            seen.add(data.get("login", ""))
        else:
            status = "error"
        items.append({"row": n, "status": status, "error": err or "", "data": clean, "raw": data})
    return headers, mapping, items


@router.get("/import/fields")
def import_fields(user=Depends(current_user)):
    return {"fields": [{"id": f, "label": l, "required": r} for f, l, r in IM.FIELDS], "max_rows": IM.MAX_ROWS}


@router.post("/import/preview")
def import_preview(payload: dict, db: Session = Depends(get_db), user=Depends(require_admin)):
    headers, mapping, items = _analyze(db, payload)
    mode = B.load_mode(db)[0]
    cnt = {"new": 0, "exists": 0, "error": 0}
    for i in items:
        cnt[i["status"]] += 1
    return {"headers": headers, "mapping": mapping, "counts": cnt, "total": len(items), "mode": mode,
            "first_charge_default": str(_first_charge_default(mode, date.today())),
            "sample": [{"row": i["row"], "status": i["status"], "error": i["error"], "login": i["raw"].get("login", ""),
                        "full_name": i["raw"].get("full_name", ""), "tariff": i["raw"].get("tariff", ""),
                        "balance": i["raw"].get("balance", "")} for i in items[:200]]}


@router.post("/import/run")
def import_run(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    headers, mapping, items = _analyze(db, payload)
    todo = [i for i in items if i["status"] == "new"]
    if not todo:
        raise HTTPException(400, "Нет строк для импорта: все строки с ошибками или уже есть в биллинге")
    mode = B.load_mode(db)[0]
    first = _date(payload.get("first_charge_on"), "дата первого списания") or _first_charge_default(mode, date.today())
    router_id = int(payload["router_id"]) if payload.get("router_id") else None
    batch_id = db.execute(text("INSERT INTO import_batches(source, filename, created_by, total_rows, note) VALUES ('csv', :f, :u, :t, :n) RETURNING id"),
                          {"f": str(payload.get("filename") or "")[:200], "u": user.id, "t": len(items), "n": str(payload.get("note") or "")[:500]}).scalar()
    created, today = 0, date.today()
    try:
        for it in todo:
            d = it["data"]
            account = d["account"]
            if not account or db.execute(text("SELECT 1 FROM subscribers WHERE account_no=:a"), {"a": account}).first():
                account = "ISP" + uuid.uuid4().hex[:10].upper()
            s = Subscriber(account_no=account, full_name=d["full_name"], phone=d["phone"] or None, email=d["email"] or None,
                           address=d["address"] or None, status="active", subscriber_type="individual",
                           comment="Импорт, пакет №{}".format(batch_id))
            db.add(s)
            db.flush()
            contract = d["contract"]
            if not contract or db.execute(text("SELECT 1 FROM subscribers WHERE contract_no=:c"), {"c": contract}).first():
                contract = "ISP-{}-{:06d}".format(today.year, s.id)
            s.contract_no = contract
            db.execute(text("UPDATE subscribers SET import_batch_id=:b, external_ref=:e WHERE id=:i"),
                       {"b": batch_id, "e": d["external_ref"] or None, "i": s.id})
            db.add(Service(subscriber_id=s.id, tariff_id=d["tariff_id"], pppoe_username=d["login"],
                           pppoe_password_enc=encrypt_secret(d["password"]), ipv4_address=d["ip"] or None, mac_address=d["mac"] or None,
                           router_id=router_id, status="active", started_on=today, next_charge_on=d["next_charge"] or first))
            if d["balance"] != 0:
                db.add(LedgerEntry(subscriber_id=s.id, direction="credit" if d["balance"] > 0 else "debit", amount=abs(d["balance"]),
                                   description="Перенос остатка (пакет №{})".format(batch_id), source_type="import_balance",
                                   source_id="imp:{}:{}".format(batch_id, d["login"]), created_by=user.id))
            created += 1
        db.execute(text("UPDATE import_batches SET created_count=:c, skipped_count=:s WHERE id=:b"),
                   {"c": created, "s": len(items) - created, "b": batch_id})
        audit(db, request, user, "import_run", "import_batch", batch_id, "Создано {} абонентов из {} строк".format(created, len(items)))
        db.commit()
    except Exception as exc:
        db.rollback()
        log.exception("import failed")
        raise HTTPException(500, "Импорт отменён целиком, изменений нет: {}".format(str(exc)[:200]))
    try:
        from app import radius_sync
        radius_sync.enforce_all(db, source="import")
    except Exception:
        db.rollback()
        log.exception("radius sync after import failed (non-fatal)")
    return {"ok": True, "batch_id": batch_id, "created": created, "skipped": len(items) - created, "first_charge_on": str(first)}


@router.get("/import/batches")
def import_batches(db: Session = Depends(get_db), user=Depends(require_admin)):
    rows = db.execute(text("SELECT id, filename, created_at, total_rows, created_count, skipped_count, rolled_back_at, note "
                           "FROM import_batches ORDER BY id DESC LIMIT 50")).mappings().all()
    return {"items": [{"id": r["id"], "filename": r["filename"] or "", "created_at": r["created_at"].isoformat(), "total": r["total_rows"],
                       "created": r["created_count"], "skipped": r["skipped_count"],
                       "rolled_back": bool(r["rolled_back_at"]), "note": r["note"] or ""} for r in rows]}


@router.post("/import/{batch_id}/rollback")
def import_rollback(batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    """Откат пакета: только если по абонентам не было ни платежей, ни начислений, ни ручных операций."""
    check_csrf(request)
    b = db.execute(text("SELECT rolled_back_at FROM import_batches WHERE id=:b FOR UPDATE"), {"b": batch_id}).first()
    if not b:
        raise HTTPException(404, "Пакет не найден")
    if b[0]:
        raise HTTPException(409, "Пакет уже откатан")
    ids = [r[0] for r in db.execute(text("SELECT id FROM subscribers WHERE import_batch_id=:b"), {"b": batch_id}).all()]
    if not ids:
        raise HTTPException(409, "В пакете нет абонентов")
    busy = db.execute(text(
        "SELECT count(DISTINCT s) FROM ("
        " SELECT subscriber_id AS s FROM ledger_entries WHERE subscriber_id = ANY(:ids) AND source_type <> 'import_balance'"
        " UNION SELECT subscriber_id FROM payments WHERE subscriber_id = ANY(:ids)"
        " UNION SELECT v.subscriber_id FROM billing_cycles c JOIN services v ON v.id=c.service_id WHERE v.subscriber_id = ANY(:ids)) x"),
        {"ids": ids}).scalar() or 0
    if busy:
        raise HTTPException(409, "У {} абонентов уже есть платежи или начисления, откат невозможен. Закройте их вручную.".format(busy))
    logins = [r[0] for r in db.execute(text("SELECT pppoe_username FROM services WHERE subscriber_id = ANY(:ids) AND pppoe_username IS NOT NULL"), {"ids": ids}).all()]
    for tbl in ("radcheck", "radreply"):
        db.execute(text("DELETE FROM {} WHERE username = ANY(:l)".format(tbl)), {"l": logins})
    for q in ("DELETE FROM subscriber_settings WHERE subscriber_id = ANY(:ids)", "DELETE FROM subscriber_equipment WHERE subscriber_id = ANY(:ids)",
              "DELETE FROM ledger_entries WHERE subscriber_id = ANY(:ids)", "DELETE FROM services WHERE subscriber_id = ANY(:ids)",
              "DELETE FROM subscribers WHERE id = ANY(:ids)"):
        db.execute(text(q), {"ids": ids})
    db.execute(text("UPDATE import_batches SET rolled_back_at=now() WHERE id=:b"), {"b": batch_id})
    audit(db, request, user, "import_rollback", "import_batch", batch_id, "Удалено абонентов: {}".format(len(ids)))
    db.commit()
    return {"ok": True, "deleted": len(ids)}


# ------------------------------------------------------------------ профиль абонента, паспорт
PROFILE_TEXT = ("full_name", "phone", "phone2", "email", "address", "registration_address", "contract_no", "subscriber_type",
                "comment", "passport_issued_by", "passport_dept_code")


def _dec_or_empty(token):
    return decrypt_secret(token) or "" if token else ""


@router.get("/subscribers/{sid}/profile")
def get_profile(sid: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    _can_edit(user)
    r = db.execute(text("SELECT id, account_no, contract_no, full_name, subscriber_type, phone, phone2, email, address, registration_address, "
                        "comment, birth_date, passport_enc, passport_issued_by, passport_issued_on, passport_dept_code, pinfl_enc, status "
                        "FROM subscribers WHERE id=:i"), {"i": sid}).mappings().first()
    if not r:
        raise HTTPException(404, "Абонент не найден")
    if r["passport_enc"] or r["pinfl_enc"]:
        audit(db, request, user, "profile_view", "subscriber", sid, "Просмотр паспортных данных")
        db.commit()
    out = {k: ("" if r[k] is None else str(r[k])) for k in ("account_no", "contract_no", "full_name", "subscriber_type", "phone", "phone2", "email",
                                                               "address", "registration_address", "comment", "passport_issued_by", "passport_dept_code", "status")}
    out.update({"birth_date": str(r["birth_date"] or ""), "passport_issued_on": str(r["passport_issued_on"] or ""),
                "passport": _dec_or_empty(r["passport_enc"]), "pinfl": _dec_or_empty(r["pinfl_enc"])})
    return out


@router.put("/subscribers/{sid}/profile")
def save_profile(sid: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request); _can_edit(user)
    s = db.query(Subscriber).filter(Subscriber.id == sid).first()
    if not s:
        raise HTTPException(404, "Абонент не найден")
    name = str(payload.get("full_name") or "").strip()
    if len(name) < 2:
        raise HTTPException(400, "Укажите ФИО (не короче 2 символов)")
    if payload.get("subscriber_type", "individual") not in ("individual", "business"):
        raise HTTPException(400, "Тип абонента: individual или business")
    pinfl = str(payload.get("pinfl") or "").strip()
    if pinfl and not (pinfl.isdigit() and len(pinfl) == 14):
        raise HTTPException(400, "ПИНФЛ должен состоять из 14 цифр")
    passport = str(payload.get("passport") or "").strip().upper()
    if len(passport) > 30:
        raise HTTPException(400, "Серия и номер паспорта слишком длинные")
    contract = str(payload.get("contract_no") or "").strip() or None
    if contract and db.execute(text("SELECT 1 FROM subscribers WHERE contract_no=:c AND id<>:i"), {"c": contract, "i": sid}).first():
        raise HTTPException(409, "Такой номер договора уже есть")
    s.full_name = name[:180]
    for k in PROFILE_TEXT:
        if k in ("full_name", "contract_no"):
            continue
        if k in payload:
            v = payload[k]
            setattr(s, k, (str(v).strip() or None) if v is not None else None) if hasattr(s, k) else None
    s.contract_no = contract
    db.execute(text("UPDATE subscribers SET phone2=:p2, registration_address=:ra, passport_issued_by=:pb, passport_dept_code=:pd, "
                    "birth_date=:bd, passport_issued_on=:pi, passport_enc=:pe, pinfl_enc=:fe WHERE id=:i"),
               {"p2": (str(payload.get("phone2") or "").strip()[:40] or None), "ra": (str(payload.get("registration_address") or "").strip() or None),
                "pb": (str(payload.get("passport_issued_by") or "").strip() or None), "pd": (str(payload.get("passport_dept_code") or "").strip()[:20] or None),
                "bd": _date(payload.get("birth_date"), "дата рождения"), "pi": _date(payload.get("passport_issued_on"), "дата выдачи паспорта"),
                "pe": encrypt_secret(passport) if passport else None, "fe": encrypt_secret(pinfl) if pinfl else None, "i": sid})
    audit(db, request, user, "profile_edit", "subscriber", sid, "Изменён профиль абонента (паспорт: {})".format("указан" if passport else "нет"))
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(409, "Конфликт данных: проверьте номер договора")
    return {"ok": True}


# ------------------------------------------------------------------ пулы IP: редактирование, свободные адреса
def _pool_used(db, exclude_service=None):
    return [r[0] for r in db.execute(text("SELECT ipv4_address FROM services WHERE ipv4_address IS NOT NULL AND status<>'closed'")).all()]


@router.get("/pools")
def pools_overview(db: Session = Depends(get_db), user=Depends(current_user)):
    from app import ippool
    used = _pool_used(db)
    rows = db.execute(text("SELECT id, name, network_cidr, start_ip, end_ip, gateway, dns1, dns2, enabled FROM ip_pools ORDER BY name")).mappings().all()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d.update(ippool.usage(r["network_cidr"], r["start_ip"], r["end_ip"], r["gateway"], used))
        except ValueError:
            d.update({"total": 0, "used": 0, "free": 0})
        out.append(d)
    return {"items": out}


@router.put("/pools/{pool_id}")
def edit_pool(pool_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    from app import ippool
    check_csrf(request)
    if not db.execute(text("SELECT 1 FROM ip_pools WHERE id=:i"), {"i": pool_id}).first():
        raise HTTPException(404, "Пул не найден")
    g = lambda k: (str(payload.get(k) or "").strip() or None)
    name, cidr = g("name"), g("network_cidr")
    if not name or not cidr:
        raise HTTPException(400, "Укажите название и сеть CIDR")
    err = ippool.validate_pool(cidr, g("start_ip"), g("end_ip"), g("gateway"), g("dns1"), g("dns2"))
    if err:
        raise HTTPException(400, err)
    if db.execute(text("SELECT 1 FROM ip_pools WHERE name=:n AND id<>:i"), {"n": name, "i": pool_id}).first():
        raise HTTPException(409, "Пул с таким названием уже есть")
    db.execute(text("UPDATE ip_pools SET name=:n, network_cidr=:c, start_ip=:s, end_ip=:e, gateway=:g, dns1=:d1, dns2=:d2, enabled=:en WHERE id=:i"),
               {"n": name, "c": cidr, "s": g("start_ip"), "e": g("end_ip"), "g": g("gateway"), "d1": g("dns1"), "d2": g("dns2"),
                "en": bool(payload.get("enabled", True)), "i": pool_id})
    audit(db, request, user, "pool_edit", "ip_pool", pool_id, "{} {}".format(name, cidr))
    db.commit()
    return {"ok": True}


@router.delete("/pools/{pool_id}")
def delete_pool(pool_id: int, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    from app import ippool
    check_csrf(request)
    r = db.execute(text("SELECT name, network_cidr, start_ip, end_ip, gateway FROM ip_pools WHERE id=:i"), {"i": pool_id}).first()
    if not r:
        raise HTTPException(404, "Пул не найден")
    try:
        used = ippool.usage(r[1], r[2], r[3], r[4], _pool_used(db))["used"]
    except ValueError:
        used = 0
    if used:
        raise HTTPException(409, "В пуле выдано адресов: {}. Сначала смените IP этим услугам или просто отключите пул.".format(used))
    db.execute(text("DELETE FROM ip_pools WHERE id=:i"), {"i": pool_id})
    audit(db, request, user, "pool_delete", "ip_pool", pool_id, r[0])
    db.commit()
    return {"ok": True}


@router.get("/pools/{pool_id}/next-free")
def pool_next_free(pool_id: int, db: Session = Depends(get_db), user=Depends(current_user)):
    from app import ippool
    r = db.execute(text("SELECT network_cidr, start_ip, end_ip, gateway FROM ip_pools WHERE id=:i"), {"i": pool_id}).first()
    if not r:
        raise HTTPException(404, "Пул не найден")
    ips = ippool.free_ips(r[0], r[1], r[2], r[3], _pool_used(db), 1)
    if not ips:
        raise HTTPException(409, "В пуле нет свободных адресов")
    return {"ip": ips[0]}


# ------------------------------------------------------------------ диагностика подключения
@router.post("/diag/allow-list")
def diag_set_allow_list(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    name = str(payload.get("name") or "").strip()
    if not L.LIST_NAME_RE.match(name):
        raise HTTPException(400, "Недопустимое имя списка")
    db.execute(text("UPDATE radius_settings SET allow_address_list=:n WHERE id=1"), {"n": name})
    audit(db, request, user, "allow_list_set", "radius", 1, name)
    db.commit()
    res = {}
    try:
        from app import radius_sync
        res = radius_sync.enforce_all(db, source="diag")
    except Exception as exc:
        db.rollback()
        res = {"error": str(exc)[:200]}
    return {"ok": True, "result": {k: v for k, v in res.items() if k in ("skipped", "error", "applied")}}


@router.get("/subscribers/{sid}/diag")
def diag(sid: int, db: Session = Depends(get_db), user=Depends(current_user)):
    from app import radius_sync
    from app.main import subscriber_balance
    sub = db.execute(text("SELECT id, status FROM subscribers WHERE id=:i"), {"i": sid}).first()
    if not sub:
        raise HTTPException(404, "Абонент не найден")
    try:
        cfg = radius_sync.load_settings(db)
    except Exception as exc:
        raise HTTPException(409, "RADIUS не готов: {}".format(exc))
    st = db.execute(text("SELECT * FROM subscriber_settings WHERE subscriber_id=:i"), {"i": sid}).mappings().first() or {}
    balance = subscriber_balance(db, sid)
    svcs = db.execute(text("SELECT v.id, v.pppoe_username, v.ipv4_address, v.status, t.name AS tariff, t.monthly_price, v.pay_due_on, v.disconnect_on "
                           "FROM services v LEFT JOIN tariffs t ON t.id=v.tariff_id WHERE v.subscriber_id=:i ORDER BY v.id"), {"i": sid}).mappings().all()
    from datetime import date as _d
    from app import router_push
    try:
        routers_api = router_push.routers_with_api(db)
    except Exception:
        db.rollback()
        routers_api = []
    result = []
    for v in svcs:
        login = v["pppoe_username"]
        item = {"service_id": v["id"], "login": login or "", "service_status": v["status"], "tariff": v["tariff"] or "", "checks": [], "commands": []}
        state = L.decide_state(sub[1], v["status"], balance, bool(cfg["debt_block_enabled"]), cfg["debt_block_threshold"],
                               never_disconnect=bool(st.get("never_disconnect")), unlimited_until=st.get("unlimited_until"), today=_d.today(),
                               threshold_override=st.get("disconnect_threshold"),
                               pay_due_on=v["pay_due_on"], disconnect_on=v["disconnect_on"])
        item["state"] = state
        add = lambda level, title, hint="": item["checks"].append({"level": level, "title": title, "hint": hint})
        if not login:
            add("bad", "У услуги нет PPPoE логина", "Откройте «Услуги и тариф» → Изменить.")
            result.append(item); continue
        try:
            chk = db.execute(text("SELECT attribute, op, value FROM radcheck WHERE username=:u ORDER BY id"), {"u": login}).all()
            rep = db.execute(text("SELECT attribute, op, value FROM radreply WHERE username=:u ORDER BY id"), {"u": login}).all()
            post = db.execute(text("SELECT reply, authdate, callingstationid FROM radpostauth WHERE username=:u ORDER BY id DESC LIMIT 8"), {"u": login}).all()
            acct = db.execute(text("SELECT acctstarttime, acctstoptime, host(framedipaddress), host(nasipaddress), acctinputoctets, acctoutputoctets, acctterminatecause "
                                   "FROM radacct WHERE username=:u ORDER BY acctstarttime DESC NULLS LAST LIMIT 5"), {"u": login}).all()
            acct_total = db.execute(text("SELECT count(*), max(acctstarttime) FROM radacct")).first()
        except Exception as exc:
            db.rollback()
            add("bad", "Не удалось прочитать таблицы RADIUS", str(exc)[:160])
            result.append(item); continue
        item["radcheck"] = [{"attribute": a, "op": o, "value": "••••••" if "password" in a.lower() else v2} for a, o, v2 in chk]
        item["radreply"] = [{"attribute": a, "op": o, "value": v2} for a, o, v2 in rep]
        item["postauth"] = [{"reply": r, "at": t.isoformat() if t else "", "mac": m or ""} for r, t, m in post]
        item["accounting"] = [{"start": a[0].isoformat() if a[0] else "", "stop": a[1].isoformat() if a[1] else "", "ip": a[2] or "", "nas": a[3] or "",
                               "in": int(a[4] or 0), "out": int(a[5] or 0), "cause": a[6] or ""} for a in acct]
        item["accounting_total"] = int(acct_total[0] or 0)
        item["accounting_last"] = acct_total[1].isoformat() if acct_total[1] else ""
        attrs = {a: val for a, _o, val in rep}
        if not cfg["radius_enabled"]:
            add("bad", "Синхронизация RADIUS выключена", "«RADIUS / Автоматика» → Настройки → включить, затем «Применить синхронизацию». Пока она выключена, логин в RADIUS не записывается.")
        if not chk:
            add("bad", "Логина нет в таблицах RADIUS", "Нажмите «Применить синхронизацию» в «RADIUS / Автоматика».")
        elif any(a == "Auth-Type" and val == "Reject" for a, _o, val in chk):
            add("bad", "Логин в RADIUS помечен как Reject (отказ)", "Причина: " + {"rejected": "услуга/абонент приостановлены, заморожены или закрыты", "blocked": "блокировка за долг (режим «reject»)"}.get(state, state))
        if state == "blocked":
            add("bad", "Абонент заблокирован за долг: баланс {} UZS".format(money(balance)), "Порог: {} UZS. Пополните баланс или измените порог в «Начисления».".format(money(cfg["debt_block_threshold"])))
        elif state == "rejected":
            add("bad", "Услуга не активна (статус абонента «{}», услуги «{}»)".format(sub[1], v["status"]), "Активируйте или разморозьте услугу.")
        price = Decimal(str(v["monthly_price"] or 0))
        if state == "active" and price > 0 and balance < price:
            add("warn", "Баланса {} UZS не хватает на абонплату {} UZS".format(money(balance), money(price)),
                "Блокировка за долг {}. Чтобы абоненты с долгом отключались, включите её в «Начисления».".format("включена" if cfg["debt_block_enabled"] else "сейчас ВЫКЛЮЧЕНА"))
        covering = db.execute(text("SELECT 1 FROM billing_cycles WHERE service_id=:s AND status='charged' AND period_start<=:t AND period_end>:t"),
                              {"s": v["id"], "t": _d.today()}).first()
        if v["status"] == "active" and price > 0 and not covering:
            add("warn", "Текущий период не начислен: абонплата за него не списывалась",
                "Нажмите «Начать период сегодня»: спишется абонплата (при режиме «предоплата» — если хватает денег), абонент получит корректный статус.")
            item["can_start_period"] = True
        if cfg.get("charge_mode") == "prepaid" and state == "blocked":
            add("bad", "Режим «предоплата»: период не оплачен — доступ закрыт до оплаты", "После пополнения на сумму не меньше абонплаты период стартует автоматически.")
        if not cfg.get("push_enabled"):
            add("info", "Передача на MikroTik по API выключена", "Включается в «Миграция / Carbon» → «Передача на MikroTik».")
        elif not routers_api:
            add("warn", "API-доступ к MikroTik не сохранён — адреса не попадают в address-list автоматически",
                "Оборудование / NAS → «API доступ»: создайте пользователя на роутере (команда на странице «Миграция / Carbon») и сохраните логин и пароль.")
        else:
            add("ok", "Передача на MikroTik по API включена")
        if state == "active":
            if "Mikrotik-Address-List" not in attrs:
                add("bad", "Нет Mikrotik-Address-List в ответе RADIUS", "При схеме Carbon (firewall по списку crb_auth_list) интернета не будет. Нажмите кнопку ниже, чтобы задать crb_auth_list.")
                item["suggest_allow_list"] = "crb_auth_list"
            else:
                add("ok", "Адрес-лист для выхода в интернет: " + attrs["Mikrotik-Address-List"])
            if "Framed-IP-Address" not in attrs:
                add("warn", "Статический IP не задан", "Адрес выдаст PPP-профиль/пул роутера. Для схемы Carbon задайте IP абоненту.")
            if "Mikrotik-Rate-Limit" not in attrs:
                add("warn", "Нет ограничения скорости (Mikrotik-Rate-Limit)", "Проверьте скорость тарифа.")
        if not post:
            add("warn", "За этим логином не было запросов авторизации", "Роутер не обращался к нашему серверу. Проверьте /radius print (адрес, secret, service=ppp) и порядок серверов.")
        elif post[0][0] and "reject" in post[0][0].lower():
            add("bad", "Последний ответ RADIUS — отказ (Reject)", "Неверный пароль на оборудовании абонента, либо логин заблокирован/не активен.")
        else:
            add("ok", "Авторизация проходит: последний ответ «{}»".format(post[0][0]))
        if not acct:
            add("bad", "Accounting по логину не приходит — поэтому нет сессии в карточке",
                "На роутере: /ppp aaa set use-radius=yes accounting=yes; /radius print detail — у нашего сервера service должен включать ppp, accounting-port=1813.")
        else:
            add("ok", "Accounting доходит: последняя сессия с {}".format(acct[0][0].strftime("%d.%m %H:%M") if acct[0][0] else "?"))
        if cfg["radius_enabled"] and not cfg["disconnect_enabled"]:
            add("info", "Отключение сессий (CoA) выключено", "При блокировке за долг текущая сессия не будет сброшена, пока абонент сам не переподключится. Включается в настройках RADIUS.")
        ip = v["ipv4_address"] or "<IP абонента>"
        item["commands"] = ["/ppp active print where name={}".format(login), "/ip firewall address-list print where address={}".format(ip),
                            "/queue simple print where target~\"{}\"".format(ip), "/radius print detail", "/ppp aaa print"]
        result.append(item)
    return {"balance": money(balance), "debt_block_enabled": bool(cfg["debt_block_enabled"]), "allow_address_list": cfg.get("allow_address_list") or "",
            "radius_enabled": bool(cfg["radius_enabled"]), "charge_mode": cfg.get("charge_mode"), "items": result}


# ------------------------------------------------------------------ начать период, калькулятор оплаты
@router.post("/services/{service_id}/start-period")
def start_period(service_id: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    """Начать оплачиваемый период с сегодняшнего дня: next_charge_on = сегодня и немедленное списание
    (в режиме «предоплата» — только если хватает денег)."""
    check_csrf(request); _can_edit(user)
    svc = _service_or_404(db, service_id)
    if svc.status != "active":
        raise HTTPException(409, "Услуга не активна")
    cov = db.execute(text("SELECT period_end FROM billing_cycles WHERE service_id=:s AND status='charged' AND period_start<=:t AND period_end>:t "
                          "ORDER BY period_end DESC LIMIT 1"), {"s": svc.id, "t": date.today()}).first()
    if cov:
        raise HTTPException(409, "Текущий период уже оплачен до {}. Повторное списание не требуется.".format(cov[0]))
    svc.next_charge_on = date.today()
    db.flush()
    res = B.run_cycle_charges(db, actor_id=user.id, only_service_id=svc.id)
    audit(db, request, user, "start_period", "service", svc.id, "списано {} UZS, режим {}".format(res["total"], res["billing_mode"]))
    sub = svc.subscriber_id
    db.commit()
    _sync(db, sub)
    msg = "Период начат, списано {} UZS".format(res["total"]) if res["charged_services"] else (
        "Периода не начато: на счёте не хватает денег (режим «предоплата»)" if res.get("awaiting_payment") else "Нечего начислять (нет тарифа или нулевая цена)")
    return {"ok": True, "message": msg, "charged": res["total"], "awaiting": res.get("awaiting_payment", 0)}


@router.get("/subscribers/{sid}/calc")
def calc_payment(sid: int, days: int = 0, amount: str = "", db: Session = Depends(get_db), user=Depends(current_user)):
    """Калькулятор: сколько заплатить на N дней с момента оплаты (с учётом баланса) либо на сколько дней хватит суммы."""
    from app.main import subscriber_balance
    row = db.execute(text("SELECT t.monthly_price, v.billing_cycle_days, v.next_charge_on FROM services v JOIN tariffs t ON t.id=v.tariff_id "
                          "WHERE v.subscriber_id=:s AND v.status IN ('active','frozen') ORDER BY v.id DESC LIMIT 1"), {"s": sid}).first()
    if not row:
        raise HTTPException(404, "У абонента нет услуги с тарифом")
    price = Decimal(str(row[0]))
    cycle = int(row[1] or 30)
    disc = B.load_discounts(db).get(sid)
    month_price = B.apply_discount(price, disc)
    per_day = (month_price / Decimal(30)).quantize(Decimal("0.01"))
    balance = subscriber_balance(db, sid)
    out = {"price": money(month_price), "per_day": money(per_day), "balance": money(balance), "cycle_days": cycle}
    if days:
        if days < 1 or days > 366:
            raise HTTPException(400, "Дней: от 1 до 366")
        need = (month_price * Decimal(days) / Decimal(30)).quantize(Decimal("0.01"))
        pay = max(Decimal("0"), need - balance)
        rounded = ((pay / Decimal(1000)).to_integral_value(rounding="ROUND_CEILING") * 1000) if pay > 0 else Decimal("0")
        out.update({"days": days, "cost": money(need), "to_pay": money(pay), "to_pay_rounded": money(rounded),
                    "until": str(date.today() + timedelta(days=days))})
    if amount:
        try:
            a = Decimal(str(amount))
        except Exception:
            raise HTTPException(400, "Неверная сумма")
        total = balance + a
        d = int((total / per_day).to_integral_value(rounding="ROUND_FLOOR")) if per_day > 0 and total > 0 else 0
        out.update({"amount": money(a), "covers_days": d, "covers_until": str(date.today() + timedelta(days=d))})
    return out


# ------------------------------------------------------------------ должники
@router.get("/debtors")
def debtors(only_negative: bool = False, db: Session = Depends(get_db), user=Depends(current_user)):
    from app import radius_sync
    cfg = radius_sync.load_settings(db)
    items = radius_sync.compute_plan(db, cfg)
    bal = radius_sync._load_balances(db)
    ids = list({i["subscriber_id"] for i in items})
    info = {r["id"]: r for r in db.execute(text("SELECT s.id, s.account_no, s.full_name, s.phone FROM subscribers s WHERE s.id = ANY(:i)"), {"i": ids}).mappings().all()} if ids else {}
    price = {r[0]: (r[1], r[2]) for r in db.execute(text("SELECT v.id, t.name, t.monthly_price FROM services v LEFT JOIN tariffs t ON t.id=v.tariff_id")).all()}
    out = []
    for it in items:
        b = bal.get(it["subscriber_id"], Decimal("0"))
        blocked = it.get("state") in (L.BLOCKED,)
        if (b < 0) or (blocked and not only_negative):
            i = info.get(it["subscriber_id"])
            if not i:
                continue
            t = price.get(it["service_id"], ("", 0))
            out.append({"subscriber_id": i["id"], "account_no": i["account_no"], "full_name": i["full_name"], "phone": i["phone"] or "",
                        "login": it["username"], "tariff": t[0] or "", "price": money(t[1] or 0), "balance": money(b),
                        "state": it.get("state") or "", "blocked": blocked})
    out.sort(key=lambda x: Decimal(x["balance"]))
    return {"items": out, "total_debt": money(sum((Decimal(x["balance"]) for x in out if Decimal(x["balance"]) < 0), Decimal("0"))),
            "debt_block_enabled": bool(cfg["debt_block_enabled"]), "block_mode": cfg["block_mode"]}


# ------------------------------------------------------------------ передача на MikroTik и страница-заглушка
USER_CMD = ('/user group add name=billing policy=api,read,write,policy,test,sensitive,!local,!telnet,!ssh,!ftp,!reboot,!winbox,!password,!web,!sniff,!romon,!rest-api\n'
            '/user add name=billing group=billing password=ПРИДУМАЙТЕ_ПАРОЛЬ_16+_СИМВОЛОВ address={ip}')


@router.get("/push/status")
def push_status(db: Session = Depends(get_db), user=Depends(current_user)):
    from app import router_push
    cfg = db.execute(text("SELECT push_enabled, push_kick, block_address_list, allow_address_list, block_mode, radius_enabled, disconnect_enabled FROM radius_settings WHERE id=1")).mappings().first()
    routers = router_push.routers_with_api(db)
    allr = db.execute(text("SELECT id, name, host FROM routers WHERE enabled ORDER BY id")).mappings().all()
    errs = db.execute(text("SELECT count(*) FROM router_push_state WHERE last_error IS NOT NULL")).scalar() or 0
    last = db.execute(text("SELECT max(pushed_at) FROM router_push_state")).scalar()
    srv = os.getenv("BILLING_HOST") or os.getenv("PUBLIC_IP", "127.0.0.1")
    return {"push_enabled": bool(cfg["push_enabled"]), "push_kick": bool(cfg["push_kick"]), "allow_list": cfg["allow_address_list"] or "",
            "block_list": cfg["block_address_list"] or "", "block_mode": cfg["block_mode"], "radius_enabled": bool(cfg["radius_enabled"]),
            "disconnect_enabled": bool(cfg["disconnect_enabled"]),
            "routers": [{"id": r["id"], "name": r["name"], "host": r["host"], "api": any(x["id"] == r["id"] for x in routers)} for r in allr],
            "errors": int(errs), "last_push": last.isoformat() if last else "", "user_cmd": USER_CMD.format(ip=srv)}


@router.put("/push/settings")
def push_settings(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    db.execute(text("UPDATE radius_settings SET push_enabled=:e, push_kick=:k WHERE id=1"),
               {"e": bool(payload.get("push_enabled")), "k": bool(payload.get("push_kick", True))})
    audit(db, request, user, "push_settings", "radius", 1, "push={}, kick={}".format(bool(payload.get("push_enabled")), bool(payload.get("push_kick", True))))
    db.commit()
    return {"ok": True}


@router.post("/push/run")
def push_run(request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    from app import radius_sync
    res = radius_sync.enforce_all(db, source="manual")
    audit(db, request, user, "push_run", "radius", 1, str(res.get("push", ""))[:300])
    db.commit()
    return {"ok": True, "push": res.get("push"), "applied": res.get("applied"), "skipped": res.get("skipped")}


def _notice_target():
    # адрес, который видят абоненты и MikroTik (dst-nat); 0.0.0.0 — только адрес прослушивания
    listen = os.getenv("NOTICE_LISTEN", "")
    host = os.getenv("NOTICE_HOST") or os.getenv("PUBLIC_IP") or (listen if listen not in ("", "0.0.0.0") else "127.0.0.1")
    return host, int(os.getenv("NOTICE_PORT", "8081"))


@router.get("/stub/status")
def stub_status(db: Session = Depends(get_db), user=Depends(current_user)):
    import socket
    from app import router_push
    host, port = _notice_target()
    reachable = False
    try:
        with socket.create_connection((host, port), timeout=2):
            reachable = True
    except OSError:
        pass
    cfg = db.execute(text("SELECT block_mode, block_address_list, notice_title, notice_text, dns_hijack, whitelist_domains FROM radius_settings WHERE id=1")).mappings().first()
    from app import dnsstub, mikrotik_setup as M0
    dns_ok = False
    try:
        import socket as _s
        sk = _s.socket(_s.AF_INET, _s.SOCK_DGRAM); sk.settimeout(1.5)
        sk.sendto(dnsstub.build_query("probe.example.test"), (host, M0.DNS_PORT))
        dns_ok = len(sk.recvfrom(512)[0]) > 12
        sk.close()
    except OSError:
        pass
    rules = {"filter": None, "nat": None, "error": ""}
    rs = router_push.routers_with_api(db)
    if rs:
        try:
            from app import mikrotik_setup as M
            pool, api = router_push.connect(rs[0])
            try:
                st = M.read_state(api)
                rules["filter"], rules["nat"] = len(M._mine(st["filter"])), len(M._mine(st["nat"]))
            finally:
                pool.disconnect()
        except Exception as exc:
            rules["error"] = str(exc)[:160]
    lst = cfg["block_address_list"] or "debtors"
    # каждая команда ставится «перед первым правилом», поэтому порядок добавления обратный итоговому
    cmds = ('# фильтры (итоговый порядок: DNS udp, DNS tcp, к биллингу, белый список, reject tcp, reject прочее)\n'
            '/ip firewall filter add chain=forward src-address-list={l} action=reject reject-with=icmp-admin-prohibited place-before=0 comment="ISPBILLING: debtors reject other"\n'
            '/ip firewall filter add chain=forward src-address-list={l} protocol=tcp action=reject reject-with=tcp-reset place-before=0 comment="ISPBILLING: debtors reject tcp"\n'
            '/ip firewall filter add chain=forward src-address-list={l} dst-address-list=ISPBILLING-allow action=accept place-before=0 comment="ISPBILLING: debtors whitelist"\n'
            '/ip firewall filter add chain=forward src-address-list={l} dst-address={h} action=accept place-before=0 comment="ISPBILLING: debtors to billing"\n'
            '/ip firewall filter add chain=forward src-address-list={l} protocol=tcp dst-port=53 action=accept place-before=0 comment="ISPBILLING: debtors DNS tcp"\n'
            '/ip firewall filter add chain=forward src-address-list={l} protocol=udp dst-port=53 action=accept place-before=0 comment="ISPBILLING: debtors DNS udp"\n'
            '# перенаправление (http на страницу, DNS на наш DNS)\n'
            '/ip firewall nat add chain=dstnat src-address-list={l} protocol=tcp dst-port=80 action=dst-nat to-addresses={h} to-ports={p} place-before=0 comment="ISPBILLING: debtors http to notice"\n'
            '/ip firewall nat add chain=dstnat src-address-list={l} protocol=udp dst-port=53 action=dst-nat to-addresses={h} to-ports=5353 place-before=0 comment="ISPBILLING: debtors dns udp"\n'
            '/ip firewall nat add chain=dstnat src-address-list={l} protocol=tcp dst-port=53 action=dst-nat to-addresses={h} to-ports=5353 place-before=0 comment="ISPBILLING: debtors dns tcp"\n'
            '# домены белого списка добавьте так: /ip firewall address-list add list=ISPBILLING-allow address=payme.uz comment=ISPBILLING').format(l=lst, h=host, p=port)
    return {"reachable": reachable, "url": "http://{}:{}/".format(host, port), "block_mode": cfg["block_mode"], "block_list": lst,
            "title": cfg["notice_title"] or "", "text": cfg["notice_text"] or "", "rules": rules, "commands": cmds, "api": bool(rs),
            "dns_hijack": bool(cfg["dns_hijack"]), "dns_reachable": dns_ok, "whitelist": cfg["whitelist_domains"] or "",
            "expected": list(M0.expected_rules(bool(cfg["dns_hijack"])))}


@router.put("/stub/settings")
def stub_settings(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    from app import dnsstub
    good, bad = dnsstub.parse_whitelist(payload.get("whitelist", ""))
    if bad:
        raise HTTPException(400, "Недопустимые имена доменов: " + ", ".join(bad[:5]))
    if len(good) > 60:
        raise HTTPException(400, "Не больше 60 доменов")
    db.execute(text("UPDATE radius_settings SET whitelist_domains=:w, dns_hijack=:h WHERE id=1"),
               {"w": "\n".join(good), "h": bool(payload.get("dns_hijack", True))})
    audit(db, request, user, "stub_settings", "radius", 1, "DNS-подмена {}, доменов {}".format(bool(payload.get("dns_hijack", True)), len(good)))
    db.commit()
    return {"ok": True, "count": len(good), "note": "Чтобы изменения попали на роутер, нажмите «Создать правила для должников»."}


@router.post("/stub/apply-rules")
def stub_apply(request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    """Создаёт на MikroTik ТОЛЬКО правила для списка должников (4 filter + 1 dst-nat с комментарием ISPBILLING). Чужие правила не меняются."""
    check_csrf(request)
    from app import router_push, mikrotik_setup as M
    rs = router_push.routers_with_api(db)
    if not rs:
        raise HTTPException(409, "Сначала сохраните API-доступ к MikroTik (Оборудование / NAS → API доступ)")
    host, _ = _notice_target()
    from app import dnsstub
    row = db.execute(text("SELECT block_address_list, dns_hijack, whitelist_domains FROM radius_settings WHERE id=1")).first()
    lst = row[0] or "debtors"
    white = dnsstub.parse_whitelist(row[2])[0]
    try:
        pool, api = router_push.connect(rs[0])
    except Exception as exc:
        raise HTTPException(502, "Нет связи с MikroTik API: {}".format(str(exc)[:160]))
    try:
        msg = M.apply_step(api, "debtor_rules", "", "", lst, host, whitelist=white, dns_hijack=bool(row[1]))
    except Exception as exc:
        raise HTTPException(502, "Не удалось создать правила: {}".format(str(exc)[:200]))
    finally:
        pool.disconnect()
    audit(db, request, user, "stub_rules", "router", rs[0]["id"], msg)
    db.commit()
    return {"ok": True, "message": msg}
