"""REST API: RADIUS settings, sync, sessions, MikroTik setup wizard, import/migration of PPP secrets."""
import logging
import os
import secrets as pysecrets
import shutil
import subprocess
import uuid
from datetime import datetime, date, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import radius_sync, mikrotik_setup
from app import radius_logic as L
from app.database import get_db
from app.main import current_user, require_admin, check_csrf, audit
from app.secrets_util import encrypt_secret

log = logging.getLogger("ispbilling.radius")
router = APIRouter(prefix="/api/radius", tags=["radius"])
RELOAD_FLAG = os.getenv("RADIUS_RELOAD_FLAG", "/var/lib/ispbilling/reload-radius")

BOOL_FIELDS = ("radius_enabled", "disconnect_enabled", "auto_charge_enabled")
ENUM_FIELDS = {"rate_change_mode": ("disconnect", "coa", "next_login"), "block_mode": ("address_list", "reject")}
INT_FIELDS = {"auto_charge_hour": (0, 23), "max_disconnects_per_run": (0, 10000), "max_new_blocks_per_run": (0, 10000)}


def _settings(db):
    try:
        return radius_sync.load_settings(db)
    except radius_sync.RadiusNotReady as exc:
        raise HTTPException(503, str(exc))


def _jsonable(s):
    out = dict(s)
    for k in ("last_charge_date", "worker_heartbeat"):
        if out.get(k) is not None:
            out[k] = out[k].isoformat()
    out["debt_block_threshold"] = str(out["debt_block_threshold"])
    return out


def _freeradius_state():
    try:
        p = subprocess.run(["systemctl", "is-active", "freeradius"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=3)
        return (p.stdout or "").strip() or "unknown"
    except Exception:
        return "unknown"


def request_freeradius_reload():
    """Web app cannot restart services; it touches a flag file watched by a root systemd path unit."""
    try:
        with open(RELOAD_FLAG, "w") as fh:
            fh.write(datetime.utcnow().isoformat())
        return True
    except OSError:
        return False


@router.get("/status")
def status(db: Session = Depends(get_db), user=Depends(current_user)):
    s = _settings(db)
    q = lambda sql: db.execute(text(sql)).scalar() or 0
    hb = s["worker_heartbeat"]
    recent = db.execute(text("SELECT created_at, kind, level, message FROM automation_log ORDER BY id DESC LIMIT 15")).mappings().all()
    return {
        "settings": _jsonable(s),
        "services_with_login": q("SELECT count(*) FROM services WHERE pppoe_username IS NOT NULL AND pppoe_username <> ''"),
        "synced": q("SELECT count(*) FROM radius_service_state"),
        "synced_by_state": {r[0]: r[1] for r in db.execute(text("SELECT last_state, count(*) FROM radius_service_state GROUP BY last_state")).all()},
        "pending_actions": q("SELECT count(*) FROM radius_service_state WHERE pending_action IS NOT NULL"),
        "online_sessions": q("SELECT count(DISTINCT username) FROM radacct WHERE acctstoptime IS NULL"),
        "nas_clients": q("SELECT count(*) FROM nas"),
        "radclient_available": shutil.which("radclient") is not None,
        "freeradius_service": _freeradius_state(),
        "worker_alive": bool(hb and (datetime.now(timezone.utc) - hb).total_seconds() < 180),
        "log": [{"created_at": r["created_at"].isoformat(), "kind": r["kind"], "level": r["level"], "message": r["message"]} for r in recent],
    }


@router.put("/settings")
def put_settings(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    _settings(db)
    sets, params, changes = [], {}, []

    def add(key, value):
        sets.append("{0} = :{0}".format(key))
        params[key] = value
        changes.append("{}={}".format(key, value if key not in ("notice_text",) else "…"))
    for k in BOOL_FIELDS:
        if k in payload:
            if not isinstance(payload[k], bool):
                raise HTTPException(400, "{}: ожидается true/false".format(k))
            add(k, payload[k])
    for k, allowed in ENUM_FIELDS.items():
        if k in payload:
            if payload[k] not in allowed:
                raise HTTPException(400, "{}: допустимо {}".format(k, ", ".join(allowed)))
            add(k, payload[k])
    for k, (lo, hi) in INT_FIELDS.items():
        if k in payload:
            try:
                v = int(payload[k])
            except (TypeError, ValueError):
                raise HTTPException(400, "{}: ожидается число".format(k))
            if not lo <= v <= hi:
                raise HTTPException(400, "{}: от {} до {}".format(k, lo, hi))
            add(k, v)
    if "block_address_list" in payload:
        v = str(payload["block_address_list"]).strip()
        if not L.LIST_NAME_RE.match(v):
            raise HTTPException(400, "Имя address-list: латиница, цифры, . _ - (до 40 символов)")
        add("block_address_list", v)
    if "allow_address_list" in payload:
        v = str(payload["allow_address_list"]).strip()
        if v and not L.LIST_NAME_RE.match(v):
            raise HTTPException(400, "Имя address-list: латиница, цифры, . _ - (до 40 символов)")
        add("allow_address_list", v)
    if "radius_server_ip" in payload:
        v = str(payload["radius_server_ip"]).strip()
        if not L.valid_ipv4(v):
            raise HTTPException(400, "Адрес сервера RADIUS должен быть IPv4")
        add("radius_server_ip", v)
    if "notice_title" in payload:
        v = str(payload["notice_title"]).strip()
        if not 1 <= len(v) <= 120:
            raise HTTPException(400, "Заголовок заглушки: 1–120 символов")
        add("notice_title", v)
    if "notice_text" in payload:
        v = str(payload["notice_text"]).strip()
        if not 1 <= len(v) <= 1000:
            raise HTTPException(400, "Текст заглушки: 1–1000 символов")
        add("notice_text", v)
    if sets:
        db.execute(text("UPDATE radius_settings SET {}, updated_at = now() WHERE id = 1".format(", ".join(sets))), params)
    bsets, bparams = [], {}
    if "debt_block_enabled" in payload:
        if not isinstance(payload["debt_block_enabled"], bool):
            raise HTTPException(400, "debt_block_enabled: ожидается true/false")
        bsets.append("debt_block_enabled = :a")
        bparams["a"] = payload["debt_block_enabled"]
        changes.append("debt_block_enabled={}".format(payload["debt_block_enabled"]))
    if "debt_block_threshold" in payload:
        try:
            th = float(payload["debt_block_threshold"])
        except (TypeError, ValueError):
            raise HTTPException(400, "debt_block_threshold: ожидается число")
        if not 0 <= th <= 1e9:
            raise HTTPException(400, "Порог долга: от 0")
        bsets.append("debt_block_threshold = :b")
        bparams["b"] = th
        changes.append("debt_block_threshold={}".format(th))
    if bsets:
        db.execute(text("UPDATE billing_settings SET {}, updated_at = now() WHERE id = 1".format(", ".join(bsets))), bparams)
    if changes:
        audit(db, request, user, "radius_settings_update", "radius_settings", 1, "; ".join(changes))
        radius_sync.log_event(db, "settings", "{}: {}".format(user.username, "; ".join(changes)))
    db.commit()
    return _jsonable(radius_sync.load_settings(db))


@router.post("/sync")
def sync(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    _settings(db)
    dry = bool(payload.get("dry_run", True))
    result = radius_sync.enforce_all(db, dry_run=dry, source="manual:{}".format(user.username))
    if dry:
        result["items"] = [i for i in result["items"] if i["status"] != "ok" or i["changed"] or i["warnings"]][:300]
    else:
        audit(db, request, user, "radius_sync", "radius", None, str(result.get("applied") or result.get("skipped")))
        db.commit()
    return result


@router.post("/services/{service_id}/resync")
def resync_service(service_id: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request)
    if user.role not in ("admin", "operator"):
        raise HTTPException(403, "Недостаточно прав")
    _settings(db)
    result = radius_sync.enforce_service(db, service_id)
    if result.get("error"):
        raise HTTPException(404, result["error"])
    audit(db, request, user, "radius_resync", "service", service_id, None)
    db.commit()
    return result


@router.post("/services/{service_id}/disconnect")
def disconnect_service(service_id: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request)
    if user.role not in ("admin", "operator"):
        raise HTTPException(403, "Недостаточно прав")
    row = db.execute(text("SELECT pppoe_username FROM services WHERE id = :i"), {"i": service_id}).first()
    if not row or not row[0]:
        raise HTTPException(404, "Услуга не найдена или без PPPoE-логина")
    result = radius_sync.disconnect_now(db, row[0])
    audit(db, request, user, "radius_disconnect", "service", service_id, "{} сессий, отправлено {}".format(result["sessions"], result["sent"]))
    db.commit()
    return result


@router.get("/sessions")
def sessions(db: Session = Depends(get_db), user=Depends(current_user)):
    rows = db.execute(text(
        "SELECT r.username, host(r.nasipaddress) AS nas, host(r.framedipaddress) AS ip, r.acctstarttime, "
        "COALESCE(r.acctinputoctets,0) AS up_bytes, COALESCE(r.acctoutputoctets,0) AS down_bytes, v.id AS service_id "
        "FROM radacct r LEFT JOIN services v ON v.pppoe_username = r.username WHERE r.acctstoptime IS NULL "
        "ORDER BY r.acctstarttime DESC LIMIT 1000")).mappings().all()
    return {"count": len(rows), "items": [
        {"username": r["username"], "service_id": r["service_id"], "nas": r["nas"], "ip": r["ip"],
         "started_at": r["acctstarttime"].isoformat() if r["acctstarttime"] else None,
         "upload_bytes": int(r["up_bytes"]), "download_bytes": int(r["down_bytes"])} for r in rows]}


@router.get("/usage")
def usage(username: str, days: int = 30, db: Session = Depends(get_db), user=Depends(current_user)):
    if not L.valid_username(username):
        raise HTTPException(400, "Недопустимый логин")
    rows = db.execute(text(
        "SELECT acctstarttime::date AS day, COALESCE(SUM(acctinputoctets),0) AS u, COALESCE(SUM(acctoutputoctets),0) AS d, count(*) AS n "
        "FROM radacct WHERE username=:u AND acctstarttime >= now() - (:d || ' days')::interval GROUP BY 1 ORDER BY 1 DESC"),
        {"u": username, "d": str(max(1, min(days, 366)))}).mappings().all()
    return {"username": username, "items": [{"day": str(r["day"]), "upload_bytes": int(r["u"]), "download_bytes": int(r["d"]), "sessions": r["n"]} for r in rows]}


@router.get("/log")
def automation_log(limit: int = 100, db: Session = Depends(get_db), user=Depends(require_admin)):
    rows = db.execute(text("SELECT created_at, kind, level, message FROM automation_log ORDER BY id DESC LIMIT :n"), {"n": max(1, min(limit, 500))}).mappings().all()
    return [{"created_at": r["created_at"].isoformat(), "kind": r["kind"], "level": r["level"], "message": r["message"]} for r in rows]


# ----------------------------------------------------------------------------- MikroTik wizard

def _router_row(db, router_id):
    from app import advanced
    return advanced._router(db, router_id)


@router.get("/routers/{router_id}/setup-plan")
def setup_plan(router_id: int, db: Session = Depends(get_db), user=Depends(require_admin)):
    from app import advanced
    r = _router_row(db, router_id)
    s = _settings(db)
    secret = radius_sync.nas_secret(db, r.nas_ip)
    pool, api = advanced._router_api(r)
    try:
        state = mikrotik_setup.read_state(api)
    finally:
        pool.disconnect()
    plan = mikrotik_setup.build_plan(state, s["radius_server_ip"], secret or "")
    plan.update({"nas_ip": r.nas_ip, "nas_registered": bool(secret), "radius_server_ip": s["radius_server_ip"],
                 "freeradius_service": _freeradius_state(), "address_list": s["block_address_list"]})
    return plan


@router.post("/routers/{router_id}/nas")
def register_nas(router_id: int, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    """Create the RADIUS client row (random secret) for this router and ask the root path-unit to reload FreeRADIUS."""
    check_csrf(request)
    r = _router_row(db, router_id)
    if not L.valid_ipv4(r.nas_ip):
        raise HTTPException(400, "NAS IP маршрутизатора не является IPv4")
    created = False
    if not radius_sync.nas_secret(db, r.nas_ip):
        db.execute(text("INSERT INTO nas (nasname, shortname, type, secret, description) VALUES (:n, :s, 'other', :k, :d)"),
                   {"n": r.nas_ip, "s": r.name[:32], "k": pysecrets.token_hex(16), "d": "ISP Billing: {}".format(r.name)})
        created = True
    audit(db, request, user, "nas_register", "router", r.id, "создан" if created else "уже есть")
    radius_sync.log_event(db, "setup", "NAS {} ({}): {}".format(r.nas_ip, r.name, "добавлен" if created else "уже был"))
    db.commit()
    return {"ok": True, "created": created, "reload_requested": request_freeradius_reload()}


@router.post("/freeradius/reload")
def freeradius_reload(request: Request, user=Depends(require_admin)):
    check_csrf(request)
    return {"reload_requested": request_freeradius_reload()}


@router.post("/routers/{router_id}/setup")
def setup_apply(router_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    from app import advanced
    check_csrf(request)
    step = str(payload.get("step", ""))
    if step not in mikrotik_setup.STEPS:
        raise HTTPException(400, "Неизвестный шаг")
    r = _router_row(db, router_id)
    s = _settings(db)
    secret = radius_sync.nas_secret(db, r.nas_ip)
    if step in ("radius_client",) and not secret:
        raise HTTPException(409, "Сначала зарегистрируйте NAS (создаётся секрет RADIUS)")
    pool, api = advanced._router_api(r)
    try:
        message = mikrotik_setup.apply_step(api, step, s["radius_server_ip"], secret or "", s["block_address_list"], s["radius_server_ip"])
    except Exception as exc:
        audit(db, request, user, "router_setup_failed", "router", r.id, "{}: {}".format(step, str(exc)[:200]))
        db.commit()
        raise HTTPException(502, "Ошибка RouterOS API на шаге {}: {}".format(step, str(exc)[:200]))
    finally:
        pool.disconnect()
    audit(db, request, user, "router_setup", "router", r.id, "{}: {}".format(step, message))
    radius_sync.log_event(db, "setup", "{} на {}: {}".format(step, r.name, message))
    db.commit()
    return {"ok": True, "message": message}


# ----------------------------------------------------------------------------- import / migration

@router.get("/routers/{router_id}/ppp-secrets")
def list_ppp_secrets(router_id: int, db: Session = Depends(get_db), user=Depends(require_admin)):
    from app import advanced
    r = _router_row(db, router_id)
    pool, api = advanced._router_api(r)
    try:
        rows = api.get_resource("/ppp/secret").get()
    finally:
        pool.disconnect()
    known = {x[0]: x[1] for x in db.execute(text("SELECT pppoe_username, id FROM services WHERE pppoe_username IS NOT NULL")).all()}
    migrated = {x[0] for x in db.execute(text("SELECT username FROM radius_service_state")).all()}
    items = []
    for x in rows:
        name = x.get("name")
        items.append({"name": name, "service": x.get("service"), "profile": x.get("profile"),
                      "remote_address": x.get("remote-address", ""), "disabled": str(x.get("disabled")) == "true",
                      "has_password": bool(x.get("password")), "in_billing": name in known, "service_id": known.get(name),
                      "on_radius": name in migrated})
    return {"count": len(items), "items": items}


@router.post("/routers/{router_id}/import-secrets")
def import_secrets(router_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    """Create subscribers+services from selected local PPP secrets. Read-only towards the router."""
    from app import advanced
    from app.models import Subscriber, Service
    check_csrf(request)
    names = payload.get("names")
    if not isinstance(names, list) or not names or len(names) > 500:
        raise HTTPException(400, "Выберите от 1 до 500 логинов")
    r = _router_row(db, router_id)
    pool, api = advanced._router_api(r)
    try:
        rows = {x.get("name"): x for x in api.get_resource("/ppp/secret").get()}
    finally:
        pool.disconnect()
    created, skipped = 0, []
    for name in names:
        x = rows.get(name)
        if not x:
            skipped.append("{}: нет на роутере".format(name))
            continue
        if not L.valid_username(name):
            skipped.append("{}: недопустимый логин".format(name))
            continue
        if db.execute(text("SELECT 1 FROM services WHERE pppoe_username = :n"), {"n": name}).first():
            skipped.append("{}: уже в биллинге".format(name))
            continue
        ip = x.get("remote-address") if L.valid_ipv4(x.get("remote-address", "")) else None
        sub = Subscriber(account_no="ISP{}".format(uuid.uuid4().hex[:10].upper()), full_name=name,
                         status="active", subscriber_type="individual", comment="Импорт из MikroTik {}".format(r.name))
        db.add(sub)
        db.flush()
        sub.contract_no = "ISP-{}-{:06d}".format(date.today().year, sub.id)
        db.add(Service(subscriber_id=sub.id, pppoe_username=name, ipv4_address=ip, router_id=r.id, status="active",
                       pppoe_password_enc=encrypt_secret(x["password"]) if x.get("password") else None,
                       started_on=date.today(), next_charge_on=None))
        created += 1
    audit(db, request, user, "ppp_import", "router", r.id, "создано {}, пропущено {}".format(created, len(skipped)))
    db.commit()
    return {"created": created, "skipped": skipped}


@router.post("/services/{service_id}/migrate")
def migrate_service(service_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    """Move ONE subscriber from the router's local PPP secret to RADIUS. Never touches Simple Queues."""
    from app import advanced
    check_csrf(request)
    s = _settings(db)
    if not s["radius_enabled"]:
        raise HTTPException(409, "Сначала включите синхронизацию RADIUS в настройках")
    row = db.execute(text("SELECT pppoe_username, ipv4_address, router_id FROM services WHERE id = :i"), {"i": service_id}).first()
    if not row or not row[0] or not row[2]:
        raise HTTPException(404, "Услуга не найдена, без логина или без привязки к роутеру")
    username, ip, router_id = row
    result = radius_sync.enforce_service(db, service_id)
    item = (result.get("items") or [{}])[0]
    if item.get("status") != "ok":
        raise HTTPException(409, "Запись в RADIUS невозможна: {}".format(item.get("message") or item.get("status")))
    if not db.execute(text("SELECT 1 FROM radcheck WHERE username = :u"), {"u": username}).first():
        raise HTTPException(409, "Пользователя нет в radcheck — локальный secret НЕ удалён")
    r = _router_row(db, router_id)
    pool, api = advanced._router_api(r)
    try:
        secrets_res = api.get_resource("/ppp/secret")
        local = [x for x in secrets_res.get() if x.get("name") == username]
        queues = [x.get("name") for x in api.get_resource("/queue/simple").get()
                  if ip and ip in str(x.get("target", "")) and not str(x.get("comment", "")).startswith("ISPBILLING")]
        removed = 0
        for x in local:
            secrets_res.remove(id=x.get("id") or x.get(".id"))
            removed += 1
        active = api.get_resource("/ppp/active")
        for x in [a for a in active.get() if a.get("name") == username]:
            active.remove(id=x.get("id") or x.get(".id"))
    finally:
        pool.disconnect()
    audit(db, request, user, "ppp_migrate", "service", service_id, "{}: локальных secret удалено {}".format(username, removed))
    radius_sync.log_event(db, "migrate", "{} переведён на RADIUS (secret удалён: {})".format(username, removed))
    db.commit()
    return {"ok": True, "local_secrets_removed": removed, "old_queues_to_remove_manually": queues}
