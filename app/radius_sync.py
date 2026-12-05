"""FreeRADIUS SQL synchronisation, CoA/Disconnect and debtor enforcement.

plan (read-only) -> apply (radcheck/radreply in one transaction, commit) -> pending Disconnect/CoA
(only after commit). Nothing is written unless radius_settings.radius_enabled; nothing is sent to a
router unless disconnect_enabled; disconnects and new blocks per run are capped."""
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from decimal import Decimal

from sqlalchemy import text

from app import radius_logic as L
from app.billing_engine import load_discounts, apply_discount, cycle_amount
from app.secrets_util import decrypt_secret

log = logging.getLogger("ispbilling.radius")
MAX_KICK_ATTEMPTS = 5
SESSION_FRESH_MINUTES = 20
COA_PORT = 3799


class RadiusNotReady(RuntimeError):
    pass


def load_settings(db):
    try:
        row = db.execute(text(
            "SELECT r.radius_enabled, r.disconnect_enabled, r.rate_change_mode, r.block_mode, r.block_address_list, "
            "r.auto_charge_enabled, r.auto_charge_hour, r.last_charge_date, r.max_disconnects_per_run, "
            "r.max_new_blocks_per_run, r.worker_heartbeat, r.radius_server_ip, r.notice_title, r.notice_text, r.allow_address_list, "
            "r.push_enabled, r.push_kick, b.charge_mode, b.debt_block_enabled, b.debt_block_threshold "
            "FROM radius_settings r CROSS JOIN billing_settings b WHERE r.id = 1 AND b.id = 1")).mappings().first()
    except Exception as exc:
        db.rollback()
        raise RadiusNotReady("Миграции 001/002 не применены: {}".format(str(exc)[:160]))
    if not row:
        raise RadiusNotReady("Не найдены строки настроек radius_settings/billing_settings")
    data = dict(row)
    data["debt_block_threshold"] = Decimal(str(data["debt_block_threshold"] or 0))
    if not L.LIST_NAME_RE.match(data["block_address_list"] or ""):
        data["block_address_list"] = "debtors"
    if data.get("allow_address_list") and not L.LIST_NAME_RE.match(data["allow_address_list"]):
        data["allow_address_list"] = ""
    return data


def log_event(db, kind, message, level="info", details=None):
    db.execute(text("INSERT INTO automation_log(kind, level, message, details) VALUES (:k, :l, :m, :d)"),
               {"k": kind, "l": level, "m": message[:2000], "d": details})


_SERVICE_SQL = (
    "SELECT v.id AS service_id, v.subscriber_id, v.pppoe_username, v.pppoe_password_enc, v.ipv4_address, "
    "v.status AS service_status, s.status AS subscriber_status, t.id AS tariff_id, t.download_mbps, t.upload_mbps, "
    "v.router_id, v.next_charge_on, v.billing_cycle_days, t.monthly_price, v.pay_due_on, v.disconnect_on "
    "FROM services v JOIN subscribers s ON s.id = v.subscriber_id LEFT JOIN tariffs t ON t.id = v.tariff_id "
    "WHERE v.pppoe_username IS NOT NULL AND v.pppoe_username <> '' "
    "AND NOT EXISTS (SELECT 1 FROM routers rr WHERE rr.id = v.router_id AND rr.radius_sync = false)")


def _load_services(db, service_id=None, subscriber_id=None):
    sql, params = _SERVICE_SQL, {}
    if service_id is not None:
        sql += " AND v.id = :sid"
        params["sid"] = service_id
    if subscriber_id is not None:
        sql += " AND v.subscriber_id = :sub"
        params["sub"] = subscriber_id
    return [dict(r) for r in db.execute(text(sql + " ORDER BY v.id"), params).mappings().all()]


def _load_balances(db, subscriber_id=None):
    sql = "SELECT subscriber_id, COALESCE(SUM(CASE WHEN direction='credit' THEN amount ELSE -amount END),0) FROM ledger_entries"
    params = {}
    if subscriber_id is not None:
        sql += " WHERE subscriber_id = :sub"
        params["sub"] = subscriber_id
    return {r[0]: Decimal(str(r[1])) for r in db.execute(text(sql + " GROUP BY subscriber_id"), params).all()}


def _load_overrides(db):
    """Per-subscriber exceptions from subscriber_settings (empty if migration 004 is not applied)."""
    try:
        with db.begin_nested():
            rows = db.execute(text("SELECT subscriber_id, never_disconnect, unlimited_until, disconnect_threshold "
                                   "FROM subscriber_settings")).all()
    except Exception:
        return {}
    return {r[0]: {"never": bool(r[1]), "until": r[2], "thr": (Decimal(str(r[3])) if r[3] is not None else None)} for r in rows}


def _load_schedules(db):
    periods, bursts = {}, {}
    for r in db.execute(text(
            "SELECT tariff_id, to_char(start_time,'HH24:MI') AS start_time, to_char(end_time,'HH24:MI') AS end_time, "
            "download_mbps, upload_mbps FROM tariff_speed_periods ORDER BY tariff_id, sort_order, id")).mappings().all():
        periods.setdefault(r["tariff_id"], []).append(dict(r))
    for r in db.execute(text("SELECT * FROM tariff_burst_profiles")).mappings().all():
        bursts[r["tariff_id"]] = dict(r)
    return periods, bursts


def _current_rows(db, usernames):
    check, reply = {}, {}
    if not usernames:
        return check, reply
    for table, target in (("radcheck", check), ("radreply", reply)):
        for u, a, o, v in db.execute(text("SELECT username, attribute, op, value FROM {} WHERE username = ANY(:n)".format(table)),
                                     {"n": list(usernames)}).all():
            target.setdefault(u, set()).add((a, (o or "").strip(), v))
    return check, reply


def compute_plan(db, settings, service_id=None, subscriber_id=None, now=None):
    now = now or datetime.now()
    now_minutes = now.hour * 60 + now.minute
    services = _load_services(db, service_id, subscriber_id)
    balances = _load_balances(db, subscriber_id)
    overrides = _load_overrides(db)
    periods, bursts = _load_schedules(db)
    prepaid = settings.get("charge_mode") == "prepaid"
    discounts = load_discounts(db) if prepaid else {}
    cur_check, cur_reply = _current_rows(db, [s["pppoe_username"] for s in services if L.valid_username(s["pppoe_username"])])
    state_rows = {r["service_id"]: dict(r) for r in db.execute(text(
        "SELECT service_id, username, last_state, pending_action FROM radius_service_state")).mappings().all()}
    items = []
    for svc in services:
        username = svc["pppoe_username"]
        item = {"service_id": svc["service_id"], "subscriber_id": svc["subscriber_id"], "username": username, "state": None,
                "status": "ok", "message": "", "changed": False, "action": None, "new_block": False, "deferred": False,
                "rate": None, "ip": None, "warnings": [], "router_id": svc.get("router_id")}
        items.append(item)
        if not L.valid_username(username):
            item["status"], item["message"] = "invalid_username", "Недопустимый PPPoE-логин (A-Z a-z 0-9 . _ - @ :, до 64 символов)"
            continue
        balance = balances.get(svc["subscriber_id"], Decimal("0"))
        ov = overrides.get(svc["subscriber_id"], {})
        awaiting = False
        if prepaid and svc["service_status"] == "active" and svc["next_charge_on"] and svc["next_charge_on"] <= now.date() \
                and svc["monthly_price"] is not None:
            need = apply_discount(cycle_amount(svc["monthly_price"], int(svc["billing_cycle_days"] or 30)), discounts.get(svc["subscriber_id"]))
            awaiting = need > 0 and balance < need
        state = L.decide_state(svc["subscriber_status"], svc["service_status"], balance,
                               bool(settings["debt_block_enabled"]), settings["debt_block_threshold"],
                               never_disconnect=ov.get("never", False), unlimited_until=ov.get("until"),
                               today=now.date(), threshold_override=ov.get("thr"), awaiting_payment=awaiting,
                               pay_due_on=svc.get("pay_due_on"), disconnect_on=svc.get("disconnect_on"))
        item["state"] = state
        password = ""
        if state != L.REJECTED:
            password = decrypt_secret(svc["pppoe_password_enc"])
            if not password:
                item["status"], item["message"] = "no_password", "Не задан (или не расшифровывается) PPPoE-пароль"
                continue
            if len(password) > 253:
                item["status"], item["message"] = "bad_password", "Пароль длиннее 253 символов"
                continue
        ip = None
        if svc["ipv4_address"]:
            if L.valid_ipv4(svc["ipv4_address"]):
                ip = svc["ipv4_address"].strip()
            else:
                item["warnings"].append("bad_ip")
        elif state != L.REJECTED:
            item["warnings"].append("no_ip")
        item["ip"] = ip
        rate = None
        if state != L.REJECTED:
            if svc["tariff_id"] is None:
                item["status"], item["message"] = "no_tariff", "Не назначен тариф"
                continue
            period = L.pick_period(periods.get(svc["tariff_id"], []), now_minutes)
            down = period["download_mbps"] if period else svc["download_mbps"]
            up = period["upload_mbps"] if period else svc["upload_mbps"]
            try:
                rate = L.rate_limit(down, up, bursts.get(svc["tariff_id"]))
            except (ValueError, KeyError, TypeError) as exc:
                item["status"], item["message"] = "bad_tariff", "Ошибка в скорости/Burst тарифа: {}".format(exc)
                continue
        item["rate"] = rate
        desired = L.build_desired(password, ip, rate, state, settings["block_mode"], settings["block_address_list"],
                                  settings.get("allow_address_list") or "")
        old_check, old_reply = cur_check.get(username, set()), cur_reply.get(username, set())
        had_rows = username in cur_check or username in cur_reply
        item["changed"] = desired["check"] != old_check or desired["reply"] != old_reply
        prev = state_rows.get(svc["service_id"])
        item["_prev_username"] = prev["username"] if prev else None
        item["_prev_state"] = prev["last_state"] if prev else None
        item["_prev_pending"] = prev["pending_action"] if prev else None
        item["_state_row_stale"] = prev is None or prev["last_state"] != state or prev["username"] != username
        if item["changed"] and had_rows:
            kind = L.classify_change(old_check, old_reply, desired["check"], desired["reply"])
            if kind == "full":
                item["action"] = "disconnect"
            elif kind == "rate":
                item["action"] = {"disconnect": "disconnect", "coa": "coa"}.get(settings["rate_change_mode"])
        item["new_block"] = item["changed"] and state in (L.BLOCKED, L.REJECTED) and item["_prev_state"] == L.ACTIVE
        item["_desired"] = desired
    return items


def summarize(items, db=None):
    out = {"services": len(items), "to_change": 0, "by_state": {}, "problems": {}, "new_blocks": 0,
           "deferred": 0, "no_ip": 0, "disconnects_needed": 0}
    for it in items:
        if it["status"] != "ok":
            out["problems"][it["status"]] = out["problems"].get(it["status"], 0) + 1
            continue
        out["by_state"][it["state"]] = out["by_state"].get(it["state"], 0) + 1
        out["to_change"] += 1 if it["changed"] else 0
        out["new_blocks"] += 1 if it["new_block"] else 0
        out["deferred"] += 1 if it["deferred"] else 0
        out["no_ip"] += 1 if "no_ip" in it["warnings"] else 0
        out["disconnects_needed"] += 1 if it["action"] else 0
    if db is not None:
        out["unmanaged_radius_usernames"] = db.execute(text(
            "SELECT count(DISTINCT c.username) FROM radcheck c WHERE NOT EXISTS "
            "(SELECT 1 FROM services v WHERE v.pppoe_username = c.username)")).scalar() or 0
    return out


def public_item(it):
    return {k: v for k, v in it.items() if not k.startswith("_")}


def _write_rows(db, username, desired):
    db.execute(text("DELETE FROM radcheck WHERE username = :u"), {"u": username})
    db.execute(text("DELETE FROM radreply WHERE username = :u"), {"u": username})
    for table, rows in (("radcheck", desired["check"]), ("radreply", desired["reply"])):
        for attribute, op, value in sorted(rows):
            db.execute(text("INSERT INTO {}(username, attribute, op, value) VALUES (:u,:a,:o,:v)".format(table)),
                       {"u": username, "a": attribute, "o": op, "v": value})


def _merge_pending(old, new):
    if "disconnect" in (old, new):
        return "disconnect"
    return "coa" if "coa" in (old, new) else None


def apply_plan(db, settings, items, full_run=False):
    stats = {"applied": 0, "deferred": 0, "state_only": 0, "orphans_removed": 0}
    block_budget = int(settings["max_new_blocks_per_run"])
    for it in items:
        if it["status"] != "ok":
            continue
        username, sid = it["username"], it["service_id"]
        if it["changed"]:
            if it["new_block"]:
                if block_budget <= 0:
                    it["deferred"] = True
                    stats["deferred"] += 1
                    continue
                block_budget -= 1
            prev_username = it["_prev_username"]
            if prev_username and prev_username != username and not db.execute(
                    text("SELECT 1 FROM services WHERE pppoe_username = :u AND id <> :sid"), {"u": prev_username, "sid": sid}).first():
                db.execute(text("DELETE FROM radcheck WHERE username = :u"), {"u": prev_username})
                db.execute(text("DELETE FROM radreply WHERE username = :u"), {"u": prev_username})
            _write_rows(db, username, it["_desired"])
            stats["applied"] += 1
            pending = _merge_pending(it["_prev_pending"], it["action"] if settings["disconnect_enabled"] else None)
        elif it["_state_row_stale"]:
            stats["state_only"] += 1
            pending = it["_prev_pending"]
        else:
            continue
        db.execute(text(
            "INSERT INTO radius_service_state(service_id, username, last_state, pending_action, last_applied_at, last_error) "
            "VALUES (:sid,:u,:st,:pa,now(),NULL) ON CONFLICT (service_id) DO UPDATE SET username=EXCLUDED.username, "
            "last_state=EXCLUDED.last_state, pending_action=EXCLUDED.pending_action, last_applied_at=now(), last_error=NULL"),
            {"sid": sid, "u": username, "st": it["state"], "pa": pending})
    if full_run:
        for sid, username in db.execute(text(
                "SELECT st.service_id, st.username FROM radius_service_state st LEFT JOIN services v ON v.id = st.service_id "
                "WHERE v.id IS NULL OR v.pppoe_username IS NULL OR v.pppoe_username = ''")).all():
            if not db.execute(text("SELECT 1 FROM services WHERE pppoe_username = :u"), {"u": username}).first():
                db.execute(text("DELETE FROM radcheck WHERE username = :u"), {"u": username})
                db.execute(text("DELETE FROM radreply WHERE username = :u"), {"u": username})
            db.execute(text("DELETE FROM radius_service_state WHERE service_id = :sid"), {"sid": sid})
            stats["orphans_removed"] += 1
    db.commit()
    return stats


def _radclient(nas_ip, secret, command, attrs, timeout=3, port=None):
    """Shared secret goes through a 0600 temp file, never argv."""
    exe = shutil.which("radclient")
    if not exe:
        return False, "radclient не найден (пакет freeradius-utils)"
    fd, path = tempfile.mkstemp(prefix="rc-")
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secret)
        proc = subprocess.run([exe, "-x", "-t", str(timeout), "-r", "1", "-S", path, "{}:{}".format(nas_ip, int(port or COA_PORT)), command],
                              input="\n".join(attrs) + "\n", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=timeout * 2 + 5)
        return proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or "")).strip().replace("\n", " | ")[-300:]
    except subprocess.TimeoutExpired:
        return False, "таймаут radclient"
    except OSError as exc:
        return False, "ошибка запуска radclient: {}".format(exc)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def open_sessions(db, username):
    rows = db.execute(text(
        "SELECT acctsessionid, host(nasipaddress) AS nas, host(framedipaddress) AS ip FROM radacct "
        "WHERE username = :u AND acctstoptime IS NULL AND COALESCE(acctupdatetime, acctstarttime) > now() - (:m || ' minutes')::interval"),
        {"u": username, "m": str(SESSION_FRESH_MINUTES)}).mappings().all()
    return [dict(r) for r in rows if L.valid_session_id(r["acctsessionid"])]


def nas_secret(db, nas_ip):
    row = db.execute(text("SELECT secret FROM nas WHERE nasname = :n ORDER BY id LIMIT 1"), {"n": nas_ip}).first()
    return row[0] if row else None


def coa_port(db, nas_ip):
    try:
        with db.begin_nested():
            v = db.execute(text("SELECT coa_port FROM routers WHERE nas_ip = :n ORDER BY id LIMIT 1"), {"n": nas_ip}).scalar()
        return int(v) if v else COA_PORT
    except Exception:
        return COA_PORT


def _ids(username, session):
    return ['User-Name = "{}"'.format(username), 'Acct-Session-Id = "{}"'.format(session["acctsessionid"])]


def send_disconnect(db, username, session):
    secret = nas_secret(db, session["nas"])
    if not secret:
        return False, "нет записи NAS {} в таблице nas".format(session["nas"])
    return _radclient(session["nas"], secret, "disconnect", _ids(username, session), port=coa_port(db, session["nas"]))


def send_coa_rate(db, username, session):
    secret = nas_secret(db, session["nas"])
    rate = db.execute(text("SELECT value FROM radreply WHERE username=:u AND attribute='Mikrotik-Rate-Limit'"), {"u": username}).scalar()
    if not secret or not rate:
        return False, "нет секрета NAS или Mikrotik-Rate-Limit"
    return _radclient(session["nas"], secret, "coa", _ids(username, session) + ['Mikrotik-Rate-Limit = "{}"'.format(rate)],
                      port=coa_port(db, session["nas"]))


def run_pending_actions(db, settings, service_ids=None):
    stats = {"processed": 0, "sent": 0, "no_session": 0, "failed": 0}
    limit = int(settings["max_disconnects_per_run"])
    if not settings["disconnect_enabled"] or limit <= 0:
        return stats
    sql = "SELECT service_id, username, pending_action, kick_attempts FROM radius_service_state WHERE pending_action IS NOT NULL"
    params = {"n": limit}
    if service_ids:
        sql += " AND service_id = ANY(:ids)"
        params["ids"] = list(service_ids)
    for row in db.execute(text(sql + " ORDER BY last_applied_at NULLS FIRST LIMIT :n"), params).mappings().all():
        stats["processed"] += 1
        sessions = open_sessions(db, row["username"])
        if not sessions:
            stats["no_session"] += 1
            db.execute(text("UPDATE radius_service_state SET pending_action=NULL, kick_attempts=0 WHERE service_id=:s"), {"s": row["service_id"]})
            continue
        fn = send_disconnect if row["pending_action"] == "disconnect" else send_coa_rate
        ok_all, message = True, ""
        for sess in sessions:
            ok, message = fn(db, row["username"], sess)
            ok_all = ok_all and ok
        if ok_all:
            stats["sent"] += 1
            db.execute(text("UPDATE radius_service_state SET pending_action=NULL, kick_attempts=0, last_kick_at=now(), last_error=NULL WHERE service_id=:s"),
                       {"s": row["service_id"]})
        else:
            stats["failed"] += 1
            attempts = int(row["kick_attempts"] or 0) + 1
            give_up = attempts >= MAX_KICK_ATTEMPTS
            db.execute(text("UPDATE radius_service_state SET kick_attempts=:a, last_error=:e, "
                            "pending_action = CASE WHEN :g THEN NULL ELSE pending_action END WHERE service_id=:s"),
                       {"a": attempts, "e": message[:300], "g": give_up, "s": row["service_id"]})
            if give_up:
                log_event(db, "disconnect", "Отключение {} не удалось {} раз, отмена: {}".format(row["username"], attempts, message[:200]), "error")
    db.commit()
    return stats


def disconnect_now(db, username):
    sessions = open_sessions(db, username)
    if not sessions:
        return {"sessions": 0, "sent": 0, "message": "Нет активных RADIUS-сессий (accounting не видит пользователя онлайн)"}
    sent, last = 0, ""
    for sess in sessions:
        ok, last = send_disconnect(db, username, sess)
        sent += 1 if ok else 0
    return {"sessions": len(sessions), "sent": sent, "message": last}


def _push(db, settings, items, verify=True):
    try:
        from app import router_push
        return router_push.push_items(db, settings, items, verify=verify)
    except Exception as exc:
        db.rollback()
        log.exception("router push failed (non-fatal)")
        return {"error": str(exc)[:200]}


_last_full_verify = [0.0]


def enforce_all(db, dry_run=False, source="worker"):
    import time as _t
    settings = load_settings(db)
    items = compute_plan(db, settings)
    summary = summarize(items, db)
    if dry_run:
        return {"dry_run": True, "radius_enabled": bool(settings["radius_enabled"]), "summary": summary,
                "items": [public_item(i) for i in items]}
    verify = source != "worker" or _t.time() - _last_full_verify[0] > 600
    if verify:
        _last_full_verify[0] = _t.time()
    if not settings["radius_enabled"]:
        return {"skipped": "radius_enabled=false", "summary": summary, "push": _push(db, settings, items, verify)}
    stats = apply_plan(db, settings, items, full_run=True)
    kicks = run_pending_actions(db, settings)
    push = _push(db, settings, items, verify)
    summary = summarize(items, db)
    if stats["applied"] or stats["deferred"] or stats["orphans_removed"] or kicks["failed"]:
        log_event(db, "enforce", "{}: записано {}, отложено блокировок {}, удалено устаревших {}, отключений {} (ошибок {})".format(
            source, stats["applied"], stats["deferred"], stats["orphans_removed"], kicks["sent"], kicks["failed"]),
            "warning" if (stats["deferred"] or kicks["failed"]) else "info")
        db.commit()
    return {"applied": stats, "actions": kicks, "push": push, "summary": summary,
            "items": [public_item(i) for i in items if i["status"] != "ok" or i["changed"]][:300]}


def enforce_subscriber(db, subscriber_id):
    settings = load_settings(db)
    items = compute_plan(db, settings, subscriber_id=subscriber_id)
    if not settings["radius_enabled"]:
        return {"skipped": "radius_enabled=false", "push": _push(db, settings, items)}
    stats = apply_plan(db, settings, items, full_run=False)
    actions = run_pending_actions(db, settings, [i["service_id"] for i in items])
    return {"applied": stats, "actions": actions, "push": _push(db, settings, items)}


def enforce_service(db, service_id):
    settings = load_settings(db)
    items = compute_plan(db, settings, service_id=service_id)
    if not items:
        return {"error": "Услуга не найдена или без PPPoE-логина", "items": []}
    if not settings["radius_enabled"]:
        return {"skipped": "radius_enabled=false", "items": [public_item(i) for i in items], "push": _push(db, settings, items)}
    stats = apply_plan(db, settings, items, full_run=False)
    return {"applied": stats, "actions": run_pending_actions(db, settings, [service_id]), "push": _push(db, settings, items),
            "items": [public_item(i) for i in items]}
