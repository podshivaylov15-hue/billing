"""0.5.0: subscriber card (thresholds, exceptions, discount, group, equipment), documents, company settings,
web backups and the readiness checklist."""
import html
import logging
import os
import re
import subprocess
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.billing_engine import apply_discount, cycle_amount, days_in_month, load_mode
from app.database import get_db
from app.main import current_user, require_admin, check_csrf, audit, subscriber_balance, money

log = logging.getLogger("ispbilling.ext")
router = APIRouter(prefix="/api/ext", tags=["ext"])
BACKUP_DIR = os.getenv("BILLING_BACKUP_DIR", "/var/lib/ispbilling/backups")
BACKUP_RE = re.compile(r"^ispbilling-\d{8}-\d{6}\.dump$")
COMPANY_KEYS = ("company_name", "legal_name", "tax_id", "address", "phone", "bank_details", "director",
                "receipt_footer", "contract_template")

DEFAULT_CONTRACT = """ДОГОВОР № {contract_no}
на оказание услуг доступа к сети Интернет

г. ______________                                                       {date}

{legal_name}, именуемое в дальнейшем «Оператор», в лице {director}, с одной стороны, и {full_name}, адрес: {address}, телефон: {phone}, именуемый(ая) в дальнейшем «Абонент», с другой стороны, заключили настоящий договор о нижеследующем.

1. Оператор предоставляет Абоненту доступ к сети Интернет по тарифу «{tariff}» (скорость {download} / {upload} Мбит/с), стоимость {price} UZS за 30 дней.
2. Оплата вносится авансом на лицевой счёт № {account_no}. При недостатке средств доступ может быть ограничен до пополнения счёта.
3. Абонент обязуется использовать услуги в соответствии с законодательством и не передавать учётные данные третьим лицам.
4. Договор действует с даты подписания бессрочно и может быть расторгнут любой из сторон с уведомлением за 10 дней.

Реквизиты Оператора: {company_name}, ИНН {tax_id}, адрес: {company_address}, тел.: {company_phone}.
{bank_details}

Оператор: ____________________                    Абонент: ____________________"""


def _today():
    return date.today()


def _dec(v, lo=None, hi=None, field="значение"):
    if v in (None, ""):
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        raise HTTPException(400, "Неверное число: " + field)
    if (lo is not None and d < lo) or (hi is not None and d > hi):
        raise HTTPException(400, "Вне допустимого диапазона: " + field)
    return d


def _company(db):
    return {r[0]: r[1] for r in db.execute(text("SELECT key, value FROM company_settings")).all()}


def card_numbers(balance, price, days, discount, today=None, mode="cycle"):
    """Pure helper: price after discount, enough-until date, recommended payment (rounded up to 1000).
    mode: cycle | month | daily (см. billing_engine)."""
    today = today or _today()
    if mode == "month":
        amount = apply_discount(Decimal(str(price)), discount)
        days = days_in_month(today)
    elif mode == "daily":
        days = days_in_month(today)
        amount = apply_discount(Decimal(str(price)), discount)
    else:
        amount = apply_discount(cycle_amount(price, days), discount)
    daily = amount / Decimal(days) if days else Decimal(0)
    if amount <= 0:
        return {"cycle_amount": amount, "enough_until": None, "recommended": Decimal(0)}
    if balance <= 0:
        until = today
    else:
        until = today + timedelta(days=int(balance / daily)) if daily > 0 else None
    need = amount - balance if balance < amount else Decimal(0)
    rec = (need / Decimal(1000)).to_integral_value(rounding=ROUND_CEILING) * 1000 if need > 0 else Decimal(0)
    return {"cycle_amount": amount, "enough_until": until, "recommended": rec}


# ---------------------------------------------------------------- subscriber card
@router.get("/subscribers/{sid}/card")
def card(sid: int, db: Session = Depends(get_db), user=Depends(current_user)):
    s = db.execute(text("SELECT id, account_no, contract_no, full_name, phone, email, address, status, comment, created_at "
                        "FROM subscribers WHERE id=:i"), {"i": sid}).mappings().first()
    if not s:
        raise HTTPException(404, "Абонент не найден")
    st = db.execute(text("SELECT * FROM subscriber_settings WHERE subscriber_id=:i"), {"i": sid}).mappings().first()
    st = dict(st) if st else {}
    svc = db.execute(text(
        "SELECT sv.id, sv.pppoe_username, sv.ipv4_address, sv.status, sv.next_charge_on, sv.billing_cycle_days, t.name AS tariff, t.monthly_price "
        "FROM services sv LEFT JOIN tariffs t ON t.id=sv.tariff_id WHERE sv.subscriber_id=:i ORDER BY sv.id DESC LIMIT 1"), {"i": sid}).mappings().first()
    balance = subscriber_balance(db, sid)
    disc = Decimal(str(st.get("discount_percent") or 0))
    mode = load_mode(db)[0]
    nums = card_numbers(balance, svc["monthly_price"], int(svc["billing_cycle_days"] or 30), disc, mode=mode) if svc and svc["monthly_price"] is not None else None
    eq = db.execute(text("SELECT id,kind,model,serial,mac,status,comment FROM subscriber_equipment WHERE subscriber_id=:i ORDER BY id"), {"i": sid}).mappings().all()
    groups = db.execute(text("SELECT id,name FROM subscriber_groups ORDER BY name")).mappings().all()
    sess = None
    if svc and svc["pppoe_username"]:
        try:
            r = db.execute(text("SELECT host(framedipaddress) AS ip, acctstarttime FROM radacct WHERE username=:u AND acctstoptime IS NULL ORDER BY acctstarttime DESC LIMIT 1"),
                           {"u": svc["pppoe_username"]}).mappings().first()
            if r:
                sess = {"ip": r["ip"] or "", "started_at": r["acctstarttime"].isoformat() if r["acctstarttime"] else ""}
        except Exception:
            db.rollback()
        if not sess:
            try:  # запасной источник: список PPPoE-сессий прямо с MikroTik
                from app import router_push
                live = router_push.live_sessions(db).get(svc["pppoe_username"])
                if live:
                    sess = {"ip": live["address"], "started_at": (datetime.now() - timedelta(seconds=live["uptime"])).isoformat(), "source": "router"}
            except Exception:
                db.rollback()
    return {
        "session": sess,
        "subscriber": {k: (str(v) if v is not None else "") for k, v in dict(s).items()},
        "balance": money(balance),
        "service": ({"id": svc["id"], "pppoe_username": svc["pppoe_username"] or "", "ip": svc["ipv4_address"] or "", "status": svc["status"],
                     "tariff": svc["tariff"] or "", "price": money(svc["monthly_price"] or 0), "next_charge_on": str(svc["next_charge_on"] or ""),
                     "cycle_days": svc["billing_cycle_days"]} if svc else None),
        "settings": {"warn_threshold": str(st["warn_threshold"]) if st.get("warn_threshold") is not None else "",
                     "disconnect_threshold": str(st["disconnect_threshold"]) if st.get("disconnect_threshold") is not None else "",
                     "never_disconnect": bool(st.get("never_disconnect")), "unlimited_until": str(st["unlimited_until"]) if st.get("unlimited_until") else "",
                     "discount_percent": str(st.get("discount_percent") or 0), "group_id": st.get("group_id"), "note": st.get("note") or ""},
        "numbers": ({"cycle_amount": money(nums["cycle_amount"]), "enough_until": str(nums["enough_until"] or ""), "recommended": money(nums["recommended"])} if nums else None),
        "equipment": [dict(e) for e in eq],
        "groups": [dict(g) for g in groups],
    }


@router.put("/subscribers/{sid}/settings")
def save_settings(sid: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request)
    if user.role not in ("admin", "operator"):
        raise HTTPException(403, "Недостаточно прав")
    if not db.execute(text("SELECT 1 FROM subscribers WHERE id=:i"), {"i": sid}).first():
        raise HTTPException(404, "Абонент не найден")
    warn = _dec(payload.get("warn_threshold"), Decimal(0), Decimal("1000000000"), "порог предупреждения")
    disc_thr = _dec(payload.get("disconnect_threshold"), Decimal(0), Decimal("1000000000"), "порог отключения")
    discount = _dec(payload.get("discount_percent") or 0, Decimal(0), Decimal(100), "скидка")
    until = None
    if payload.get("unlimited_until"):
        try:
            until = date.fromisoformat(str(payload["unlimited_until"]))
        except ValueError:
            raise HTTPException(400, "Неверная дата «безлимит до»")
    gid = payload.get("group_id") or None
    if gid is not None:
        if not db.execute(text("SELECT 1 FROM subscriber_groups WHERE id=:g"), {"g": int(gid)}).first():
            raise HTTPException(400, "Группа не найдена")
    note = str(payload.get("note") or "")[:2000]
    db.execute(text(
        "INSERT INTO subscriber_settings (subscriber_id,warn_threshold,disconnect_threshold,never_disconnect,unlimited_until,discount_percent,group_id,note,updated_at) "
        "VALUES (:i,:w,:d,:n,:u,:p,:g,:note,now()) ON CONFLICT (subscriber_id) DO UPDATE SET warn_threshold=:w,disconnect_threshold=:d,"
        "never_disconnect=:n,unlimited_until=:u,discount_percent=:p,group_id=:g,note=:note,updated_at=now()"),
        {"i": sid, "w": warn, "d": disc_thr, "n": bool(payload.get("never_disconnect")), "u": until, "p": discount or Decimal(0),
         "g": int(gid) if gid else None, "note": note})
    audit(db, request, user, "subscriber_settings", "subscriber", sid, str({k: payload.get(k) for k in ("never_disconnect", "unlimited_until", "discount_percent", "disconnect_threshold")}))
    db.commit()
    try:
        from app.main import radius_after_change
        radius_after_change(db, sid)
    except Exception:
        log.exception("radius sync after settings failed (non-fatal)")
    return {"ok": True}


@router.post("/subscribers/{sid}/equipment")
def add_equipment(sid: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request)
    if user.role not in ("admin", "operator"):
        raise HTTPException(403, "Недостаточно прав")
    if not db.execute(text("SELECT 1 FROM subscribers WHERE id=:i"), {"i": sid}).first():
        raise HTTPException(404, "Абонент не найден")
    vals = {k: str(payload.get(k) or "").strip()[:n] for k, n in (("kind", 40), ("model", 120), ("serial", 80), ("mac", 40), ("status", 30), ("comment", 255))}
    if not vals["kind"]:
        raise HTTPException(400, "Укажите тип оборудования")
    vals["status"] = vals["status"] or "выдано"
    db.execute(text("INSERT INTO subscriber_equipment (subscriber_id,kind,model,serial,mac,status,comment) VALUES (:s,:kind,:model,:serial,:mac,:status,:comment)"), dict(vals, s=sid))
    audit(db, request, user, "equipment_add", "subscriber", sid, vals["kind"] + " " + vals["serial"])
    db.commit()
    return {"ok": True}


@router.delete("/equipment/{eid}")
def delete_equipment(eid: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request)
    if user.role not in ("admin", "operator"):
        raise HTTPException(403, "Недостаточно прав")
    db.execute(text("DELETE FROM subscriber_equipment WHERE id=:i"), {"i": eid})
    audit(db, request, user, "equipment_delete", "equipment", eid)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- groups
@router.get("/groups")
def groups(db: Session = Depends(get_db), user=Depends(current_user)):
    rows = db.execute(text("SELECT g.id,g.name,g.comment,(SELECT count(*) FROM subscriber_settings s WHERE s.group_id=g.id) AS members FROM subscriber_groups g ORDER BY g.name")).mappings().all()
    return [dict(r) for r in rows]


@router.post("/groups")
def add_group(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    name = str(payload.get("name") or "").strip()[:100]
    if len(name) < 2:
        raise HTTPException(400, "Название группы: минимум 2 символа")
    try:
        db.execute(text("INSERT INTO subscriber_groups (name, comment) VALUES (:n,:c)"), {"n": name, "c": str(payload.get("comment") or "")[:255]})
        audit(db, request, user, "group_add", "group", name)
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(409, "Такая группа уже есть")
    return {"ok": True}


@router.delete("/groups/{gid}")
def delete_group(gid: int, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    db.execute(text("DELETE FROM subscriber_groups WHERE id=:g"), {"g": gid})
    audit(db, request, user, "group_delete", "group", gid)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- company settings
@router.get("/company")
def get_company(db: Session = Depends(get_db), user=Depends(current_user)):
    c = _company(db)
    c["contract_template_default"] = DEFAULT_CONTRACT
    return c


@router.put("/company")
def save_company(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    for k in COMPANY_KEYS:
        if k in payload:
            v = str(payload[k] or "")[:20000 if k == "contract_template" else 2000]
            db.execute(text("INSERT INTO company_settings (key,value) VALUES (:k,:v) ON CONFLICT (key) DO UPDATE SET value=:v"), {"k": k, "v": v})
    audit(db, request, user, "company_settings", "company", "-", ",".join(k for k in payload if k in COMPANY_KEYS))
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- documents (HTML for printing)
_PAGE = ("<!doctype html><meta charset=utf-8><title>{title}</title><style>body{{font:14px/1.5 'Segoe UI',Arial,sans-serif;max-width:780px;margin:24px auto;padding:0 18px;color:#111}}"
         "h2{{text-align:center}}table{{width:100%;border-collapse:collapse;margin:14px 0}}td,th{{border:1px solid #999;padding:6px 8px;text-align:left}}.r{{text-align:right}}"
         ".sign{{margin-top:40px;display:flex;justify-content:space-between}}@media print{{.np{{display:none}}}}</style>"
         "<p class=np><button onclick=window.print()>Печать</button></p>{body}")


def _dec_secret(token):
    try:
        from app.secrets_util import decrypt_secret
        return decrypt_secret(token) or ""
    except Exception:
        return ""


def render_template(tpl, values):
    out = html.escape(tpl)
    for k, v in values.items():
        out = out.replace("{" + k + "}", html.escape(str(v if v is not None else "")))
    return out.replace("\n", "<br>")


def _subscriber_ctx(db, sid):
    r = db.execute(text(
        "SELECT s.*, sv.pppoe_username, t.name AS tariff, t.monthly_price, t.download_mbps, t.upload_mbps "
        "FROM subscribers s LEFT JOIN services sv ON sv.id=(SELECT max(id) FROM services WHERE subscriber_id=s.id) "
        "LEFT JOIN tariffs t ON t.id=sv.tariff_id WHERE s.id=:i"), {"i": sid}).mappings().first()
    if not r:
        raise HTTPException(404, "Абонент не найден")
    return dict(r)


@router.get("/documents/{kind}/{sid}", response_class=HTMLResponse)
def document(kind: str, sid: int, month: str = "", db: Session = Depends(get_db), user=Depends(current_user)):
    if kind not in ("contract", "act", "invoice"):
        raise HTTPException(404, "Неизвестный документ")
    s, c = _subscriber_ctx(db, sid), _company(db)
    e = html.escape
    company = c.get("legal_name") or c.get("company_name") or "—"
    today = _today()
    if kind == "contract":
        tpl = c.get("contract_template") or DEFAULT_CONTRACT
        vals = {"contract_no": s["contract_no"] or s["account_no"], "date": today.strftime("%d.%m.%Y"), "legal_name": company,
                "company_name": c.get("company_name", ""), "director": c.get("director") or "директора", "tax_id": c.get("tax_id", ""),
                "company_address": c.get("address", ""), "company_phone": c.get("phone", ""), "bank_details": c.get("bank_details", ""),
                "full_name": s["full_name"], "address": s["address"] or "", "phone": s["phone"] or "", "account_no": s["account_no"],
                "tariff": s["tariff"] or "", "price": money(s["monthly_price"] or 0), "download": s["download_mbps"] or "", "upload": s["upload_mbps"] or "",
                "passport": _dec_secret(s.get("passport_enc")), "passport_issued_by": s.get("passport_issued_by") or "",
                "passport_issued_on": s["passport_issued_on"].strftime("%d.%m.%Y") if s.get("passport_issued_on") else "",
                "pinfl": _dec_secret(s.get("pinfl_enc")), "birth_date": s["birth_date"].strftime("%d.%m.%Y") if s.get("birth_date") else "",
                "registration_address": s.get("registration_address") or ""}
        return HTMLResponse(_PAGE.format(title="Договор", body="<div>" + render_template(tpl, vals) + "</div>"))
    if kind == "act":
        try:
            y, m = (int(x) for x in (month or today.strftime("%Y-%m")).split("-"))
            start = date(y, m, 1)
        except ValueError:
            raise HTTPException(400, "Месяц в формате ГГГГ-ММ")
        end = date(y + (m == 12), (m % 12) + 1, 1)
        rows = db.execute(text(
            "SELECT created_at, description, amount FROM ledger_entries WHERE subscriber_id=:s AND direction='debit' "
            "AND source_type IN ('billing_cycle','monthly_charge') AND created_at >= :a AND created_at < :b ORDER BY created_at"),
            {"s": sid, "a": start, "b": end}).all()
        total = sum((Decimal(str(r[2])) for r in rows), Decimal(0))
        tr = "".join("<tr><td>{}</td><td>{}</td><td class=r>{}</td></tr>".format(e(r[0].strftime("%d.%m.%Y")), e(r[1]), e(money(r[2]))) for r in rows) or "<tr><td colspan=3>Начислений за период нет</td></tr>"
        body = ("<h2>АКТ оказанных услуг за {}</h2><p>Исполнитель: {}<br>Заказчик: {} (л/с {})</p><table><tr><th>Дата</th><th>Услуга</th><th class=r>Сумма, UZS</th></tr>{}"
                "<tr><td colspan=2><b>Итого</b></td><td class=r><b>{}</b></td></tr></table><p>Услуги оказаны в полном объёме, претензий нет.</p>"
                "<div class=sign><span>Исполнитель: __________</span><span>Заказчик: __________</span></div>").format(
            e(start.strftime("%m.%Y")), e(company), e(s["full_name"]), e(s["account_no"]), tr, e(money(total)))
        return HTMLResponse(_PAGE.format(title="Акт", body=body))
    bal = subscriber_balance(db, sid)
    disc = Decimal(str((db.execute(text("SELECT discount_percent FROM subscriber_settings WHERE subscriber_id=:i"), {"i": sid}).scalar()) or 0))
    nums = card_numbers(bal, s["monthly_price"] or 0, 30, disc)
    due = nums["recommended"] if nums["recommended"] > 0 else nums["cycle_amount"]
    body = ("<h2>СЧЁТ на оплату № {}-{}</h2><p>Поставщик: {} (ИНН {})<br>Плательщик: {} (л/с {})</p><table><tr><th>Наименование</th><th class=r>Сумма, UZS</th></tr>"
            "<tr><td>Абонентская плата, тариф «{}», 30 дней</td><td class=r>{}</td></tr><tr><td>Текущий баланс</td><td class=r>{}</td></tr>"
            "<tr><td><b>К оплате</b></td><td class=r><b>{}</b></td></tr></table><p>{}</p>").format(
        e(s["account_no"]), e(today.strftime("%Y%m%d")), e(company), e(c.get("tax_id", "")), e(s["full_name"]), e(s["account_no"]),
        e(s["tariff"] or "—"), e(money(nums["cycle_amount"])), e(money(bal)), e(money(due)), e(c.get("bank_details", "")).replace("\n", "<br>"))
    return HTMLResponse(_PAGE.format(title="Счёт", body=body))


# ---------------------------------------------------------------- backups (web)
def _backup_files():
    try:
        names = sorted((f for f in os.listdir(BACKUP_DIR) if BACKUP_RE.match(f)), reverse=True)
    except OSError:
        return []
    out = []
    for n in names:
        st = os.stat(os.path.join(BACKUP_DIR, n))
        out.append({"name": n, "size": st.st_size, "created_at": datetime.fromtimestamp(st.st_mtime).isoformat()})
    return out


@router.get("/backups")
def backups(user=Depends(require_admin)):
    return {"dir": BACKUP_DIR, "items": _backup_files()}


@router.post("/backups")
def make_backup(request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    pw = os.getenv("DB_PASSWORD", "")
    if not pw:
        raise HTTPException(500, "DB_PASSWORD не передан службе: проверьте EnvironmentFile в ispbilling.service")
    try:
        os.makedirs(BACKUP_DIR, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise HTTPException(500, "Нет доступа к каталогу копий {}: {}".format(BACKUP_DIR, exc))
    name = "ispbilling-{}.dump".format(datetime.now().strftime("%Y%m%d-%H%M%S"))
    path = os.path.join(BACKUP_DIR, name)
    env = dict(os.environ, PGPASSWORD=pw)
    try:
        p = subprocess.run(["pg_dump", "-h", "127.0.0.1", "-U", "ispbilling", "-d", "ispbilling", "-Fc", "-f", path],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(500, "pg_dump не выполнен: {}".format(exc))
    if p.returncode != 0 or not os.path.exists(path) or os.path.getsize(path) == 0:
        try:
            os.remove(path)
        except OSError:
            pass
        raise HTTPException(500, "Ошибка pg_dump: " + (p.stderr or "")[:300])
    os.chmod(path, 0o600)
    for old in _backup_files()[30:]:
        try:
            os.remove(os.path.join(BACKUP_DIR, old["name"]))
        except OSError:
            pass
    audit(db, request, user, "backup_created", "backup", name)
    db.commit()
    return {"ok": True, "name": name}


@router.get("/backups/{name}")
def download_backup(name: str, user=Depends(require_admin)):
    if not BACKUP_RE.match(name):
        raise HTTPException(404, "Файл не найден")
    path = os.path.join(BACKUP_DIR, name)
    if not os.path.isfile(path):
        raise HTTPException(404, "Файл не найден")
    return FileResponse(path, filename=name, media_type="application/octet-stream")


# ---------------------------------------------------------------- readiness checklist
@router.get("/readiness")
def readiness(request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    def n(sql):
        try:
            return int(db.execute(text(sql)).scalar() or 0)
        except Exception:
            db.rollback()
            return -1
    items = []

    def add(key, title, ok, hint, where):
        items.append({"key": key, "title": title, "ok": bool(ok), "hint": hint, "where": where})

    add("tariffs", "Есть хотя бы один активный тариф", n("SELECT count(*) FROM tariffs WHERE is_active") > 0, "Создайте тарифы с ценой и скоростью.", "tariffs")
    add("pools", "Заведён пул IP-адресов", n("SELECT count(*) FROM ip_pools WHERE enabled") > 0, "Нужен для выдачи статических адресов.", "pools")
    routers = n("SELECT count(*) FROM routers WHERE enabled")
    add("router", "Добавлен маршрутизатор", routers > 0, "Раздел «Оборудование / NAS».", "routers")
    add("router_api", "Для маршрутизатора сохранён API-доступ", n("SELECT count(*) FROM routers WHERE enabled AND api_username IS NOT NULL AND api_password_enc IS NOT NULL") > 0, "Нужен для мастера настройки и статуса онлайн.", "routers")
    add("nas", "FreeRADIUS знает NAS-клиента", n("SELECT count(*) FROM nas") > 0, "Создаётся при добавлении роутера и в мастере.", "radius")
    try:
        from app.radius_api import _freeradius_state
        fr = _freeradius_state()
    except Exception:
        fr = "unknown"
    add("freeradius", "Служба FreeRADIUS работает", fr == "active", "Состояние: " + fr, "radius")
    hb = db.execute(text("SELECT worker_heartbeat FROM radius_settings WHERE id=1")).scalar()
    alive = bool(hb and (datetime.now(hb.tzinfo) - hb).total_seconds() < 180)
    add("worker", "Фоновый воркер отвечает", alive, "Служба ispbilling-worker.", "radius")
    rs = db.execute(text("SELECT radius_enabled, auto_charge_enabled FROM radius_settings WHERE id=1")).first()
    add("radius_on", "Синхронизация RADIUS включена", bool(rs and rs[0]), "Включайте после теста на одном абоненте.", "radius")
    add("autocharge", "Автоначисление включено", bool(rs and rs[1]), "Или запускайте начисление вручную.", "billing")
    cc = _company(db)
    add("company", "Заполнены реквизиты компании", bool(cc.get("company_name") or cc.get("legal_name")), "Нужны для договоров, актов и квитанций.", "settings")
    gw_on = n("SELECT count(*) FROM payment_gateways WHERE enabled")
    add("gateways", "Включена хотя бы одна онлайн-оплата (Payme/Paynet)", gw_on > 0, "Раздел «Платёжные системы».", "paygw")
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    add("https", "Панель открыта по HTTPS", https, "Нужно для Payme и Paynet.", "settings")
    add("backup", "Есть резервная копия базы", len(_backup_files()) > 0, "Раздел «Настройки» → «Создать копию».", "settings")
    add("subs", "Есть абоненты", n("SELECT count(*) FROM subscribers") > 0, "Добавьте тестового абонента.", "subscribers")
    done = sum(1 for i in items if i["ok"])
    return {"items": items, "done": done, "total": len(items)}


# ---------------------------------------------------------------- NAS settings (0.6.0)
SECRET_RE = re.compile(r"^[A-Za-z0-9._~!@%^*+=:/-]{8,128}$")
IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")


def _valid_ip(v):
    m = IPV4_RE.match(v or "")
    return bool(m) and all(0 <= int(x) <= 255 for x in m.groups())


def _nas_row(db, rid):
    r = db.execute(text("SELECT id,name,host,api_port,nas_ip,enabled,coa_port,ppp_interfaces,radius_sync,note,platform FROM routers WHERE id=:i"), {"i": rid}).mappings().first()
    if not r:
        raise HTTPException(404, "NAS не найден")
    return dict(r)


@router.get("/nas")
def nas_list(db: Session = Depends(get_db), user=Depends(require_admin)):
    rows = db.execute(text(
        "SELECT r.id,r.name,r.host,r.api_port,r.nas_ip,r.enabled,r.coa_port,r.ppp_interfaces,r.radius_sync,r.note,"
        "(SELECT length(n.secret) FROM nas n WHERE n.nasname=r.nas_ip ORDER BY n.id LIMIT 1) AS secret_len,"
        "(SELECT count(*) FROM services s WHERE s.router_id=r.id) AS services FROM routers r ORDER BY r.id")).mappings().all()
    srv = db.execute(text("SELECT radius_server_ip FROM radius_settings WHERE id=1")).scalar() or ""
    return {"radius_server_ip": srv, "items": [dict(x) for x in rows]}


@router.get("/nas/{rid}/secret")
def nas_secret_view(rid: int, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    r = _nas_row(db, rid)
    sec = db.execute(text("SELECT secret FROM nas WHERE nasname=:n ORDER BY id LIMIT 1"), {"n": r["nas_ip"]}).scalar()
    audit(db, request, user, "nas_secret_view", "router", rid)
    db.commit()
    srv = db.execute(text("SELECT radius_server_ip FROM radius_settings WHERE id=1")).scalar() or "RADIUS_IP"
    cmd = None
    if sec:
        cmd = ('/radius add service=ppp address={srv} secret="{sec}" src-address={nas} authentication-port=1812 accounting-port=1813 timeout=1s comment=ISPBILLING\n'
               '# если запись уже есть: /radius set numbers=<N> address={srv} secret="{sec}" src-address={nas}').format(srv=srv, sec=sec, nas=r["nas_ip"])
    return {"secret": sec or "", "mikrotik_command": cmd}


@router.put("/nas/{rid}")
def nas_save(rid: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    old = _nas_row(db, rid)
    name = str(payload.get("name", old["name"]) or "").strip()[:100]
    host = str(payload.get("host", old["host"]) or "").strip()[:255]
    nas_ip = str(payload.get("nas_ip", old["nas_ip"]) or "").strip()
    if len(name) < 2 or not host:
        raise HTTPException(400, "Название и адрес управления обязательны")
    if not _valid_ip(nas_ip):
        raise HTTPException(400, "NAS IP должен быть IPv4-адресом")
    try:
        coa = int(payload.get("coa_port", old["coa_port"]))
        api_port = int(payload.get("api_port", old["api_port"]))
    except (TypeError, ValueError):
        raise HTTPException(400, "Порт должен быть числом")
    if not (1 <= coa <= 65535 and 1 <= api_port <= 65535):
        raise HTTPException(400, "Порт вне диапазона 1–65535")
    ifaces = str(payload.get("ppp_interfaces", old["ppp_interfaces"]) or "").strip()[:200]
    note = str(payload.get("note", old["note"]) or "").strip()[:255]
    secret = None
    if payload.get("generate_secret"):
        import secrets as _s
        secret = _s.token_hex(16)
    elif payload.get("radius_secret"):
        secret = str(payload["radius_secret"])
        if not SECRET_RE.match(secret):
            raise HTTPException(400, "Секрет: 8–128 символов, латиница, цифры и . _ ~ ! @ % ^ * + = : / - (без пробелов, кавычек, $ и \\)")
    try:
        db.execute(text("UPDATE routers SET name=:n,host=:h,api_port=:ap,nas_ip=:ip,enabled=:en,coa_port=:coa,ppp_interfaces=:pi,radius_sync=:rs,note=:note WHERE id=:i"),
                   {"n": name, "h": host, "ap": api_port, "ip": nas_ip, "en": bool(payload.get("enabled", old["enabled"])), "coa": coa, "pi": ifaces,
                    "rs": bool(payload.get("radius_sync", old["radius_sync"])), "note": note, "i": rid})
    except Exception:
        db.rollback()
        raise HTTPException(409, "Не удалось сохранить: возможно, имя уже занято")
    reload_needed = False
    row = db.execute(text("SELECT id, secret FROM nas WHERE nasname=:n ORDER BY id LIMIT 1"), {"n": old["nas_ip"]}).first()
    if row:
        if nas_ip != old["nas_ip"] or secret is not None or name != old["name"]:
            db.execute(text("UPDATE nas SET nasname=:ip, shortname=:sn, secret=COALESCE(:sec, secret) WHERE id=:i"),
                       {"ip": nas_ip, "sn": name[:32], "sec": secret, "i": row[0]})
            reload_needed = nas_ip != old["nas_ip"] or secret is not None
    elif secret is not None or payload.get("create_nas"):
        import secrets as _s
        db.execute(text("INSERT INTO nas (nasname, shortname, type, secret, description) VALUES (:ip,:sn,'other',:sec,:d)"),
                   {"ip": nas_ip, "sn": name[:32], "sec": secret or _s.token_hex(16), "d": "ISP Billing: " + name})
        reload_needed = True
    audit(db, request, user, "nas_settings", "router", rid, "секрет изменён" if secret else "настройки")
    db.commit()
    reloaded = False
    if reload_needed:
        try:
            from app.radius_api import request_freeradius_reload
            reloaded = bool(request_freeradius_reload())
        except Exception:
            log.exception("freeradius reload request failed")
    return {"ok": True, "secret_changed": secret is not None, "reload_requested": reloaded, "generated": secret if payload.get("generate_secret") else None}


# ---------------------------------------------------------------- online status from RADIUS accounting (0.7.0)
@router.get("/online")
def online(db: Session = Depends(get_db), user=Depends(current_user)):
    """Open accounting sessions (acctstoptime IS NULL). Does not need MikroTik API access."""
    try:
        rows = db.execute(text(
            "SELECT DISTINCT ON (a.username) a.username, host(a.framedipaddress) AS ip, host(a.nasipaddress) AS nas, a.acctstarttime "
            "FROM radacct a WHERE a.acctstoptime IS NULL AND EXISTS (SELECT 1 FROM services v WHERE v.pppoe_username = a.username) "
            "ORDER BY a.username, a.acctstarttime DESC")).mappings().all()
        total = db.execute(text("SELECT count(*) FROM radacct")).scalar() or 0
    except Exception:
        db.rollback()
        return {"count": 0, "records": 0, "items": {}}
    items = {r["username"]: {"ip": r["ip"], "nas": r["nas"], "started_at": r["acctstarttime"].isoformat() if r["acctstarttime"] else None} for r in rows}
    source = "accounting"
    try:
        from app import router_push
        live = router_push.live_sessions(db)
        own = {r[0] for r in db.execute(text("SELECT pppoe_username FROM services WHERE pppoe_username IS NOT NULL")).all()}
        added = 0
        for login, v in live.items():
            if login in own and login not in items:
                items[login] = {"ip": v["address"], "nas": v["router"], "started_at": (datetime.now() - timedelta(seconds=v["uptime"])).isoformat()}
                added += 1
        if added or (live and not rows):
            source = "router"
            total = max(int(total), len(items))
    except Exception:
        db.rollback()
    return {"count": len(items), "records": int(total), "source": source, "items": items}
