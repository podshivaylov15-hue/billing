"""Передача состояния абонентов на MikroTik через RouterOS API и чтение живых PPPoE-сессий.

Биллинг сам ведёт IP абонента в firewall address-list:
  * оплачен/активен  -> адрес в рабочем списке (allow_address_list, например crb_auth_list), убирается из списка должников;
  * заблокирован     -> адрес убирается из рабочего списка и попадает в список должников (block_address_list);
  * закрыт/заморожен -> адрес убирается из обоих списков.
При смене состояния текущая PPPoE-сессия сбрасывается, чтобы роутер выдал новые атрибуты RADIUS.
Создаваемые записи имеют комментарий «ISPB:<логин>». Чужие динамические записи не трогаются."""
import logging
import re
import time

from sqlalchemy import text

from app import radius_logic as L
from app.secrets_util import decrypt_secret

log = logging.getLogger("ispbilling.push")
COMMENT = "ISPB:"
LIVE_TTL = 10
_live = {"at": 0.0, "data": {}, "errors": {}}
_fail_until = {}   # router_id -> время, до которого не повторяем подключение


# ---------------------------------------------------------------- чистая логика
def plan_ops(state, ip, login, allow_list, block_list, entries):
    """entries — записи address-list для ЭТОГО адреса: [{id, list, address, comment, dynamic}].
    Возвращает список операций: ("add", list, address, comment) | ("remove", id)."""
    ops = []

    def found(lst):
        return [e for e in entries if e.get("list") == lst]

    def removable(lst):
        return [e for e in found(lst) if not e.get("dynamic")]

    if state == L.ACTIVE:
        if allow_list and not found(allow_list):
            ops.append(("add", allow_list, ip, COMMENT + login))
        if block_list:
            ops += [("remove", e["id"]) for e in removable(block_list)]
    elif state == L.BLOCKED:
        if allow_list:
            ops += [("remove", e["id"]) for e in removable(allow_list)]
        if block_list and not found(block_list):
            ops.append(("add", block_list, ip, COMMENT + login))
    else:
        if allow_list:
            ops += [("remove", e["id"]) for e in removable(allow_list)]
        if block_list:
            ops += [("remove", e["id"]) for e in removable(block_list)]
    return ops


def needs_kick(state, entries, allow_list, block_list):
    """Динамическая запись от RADIUS в «неправильном» списке остаётся до конца сессии — нужен сброс."""
    dyn = lambda lst: any(e.get("list") == lst and e.get("dynamic") for e in entries)
    if state == L.ACTIVE:
        return bool(block_list) and dyn(block_list)
    return bool(allow_list) and dyn(allow_list)


def parse_uptime(value):
    """'1d2h3m4s' / '2w1d' -> секунды."""
    mult = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * mult[u] for n, u in re.findall(r"(\d+)([wdhms])", str(value or "")))


def _truthy(v):
    return str(v).lower() in ("true", "yes", "1")


def _norm(e):
    return {"id": e.get("id") or e.get(".id"), "list": e.get("list"), "address": e.get("address"),
            "comment": e.get("comment", ""), "dynamic": _truthy(e.get("dynamic", "false"))}


# ---------------------------------------------------------------- подключение
def routers_with_api(db):
    rows = db.execute(text("SELECT id, name, host, api_port, api_use_ssl, api_username, api_password_enc FROM routers "
                           "WHERE enabled AND api_username IS NOT NULL AND api_password_enc IS NOT NULL ORDER BY id")).mappings().all()
    return [dict(r) for r in rows]


def connect(r):
    import routeros_api
    password = decrypt_secret(r["api_password_enc"])
    if not password:
        raise RuntimeError("API-пароль не расшифровывается (изменился APP_SECRET?)")
    ssl = bool(r["api_use_ssl"])
    pool = routeros_api.RouterOsApiPool(r["host"], username=r["api_username"], password=password, port=r["api_port"],
                                        plaintext_login=not ssl, use_ssl=ssl, ssl_verify=ssl, ssl_verify_hostname=ssl)
    try:
        pool.socket_timeout = 5.0
    except Exception:
        pass
    return pool, pool.get_api()


def _kick(api, login):
    res = api.get_resource("/ppp/active")
    n = 0
    for row in res.get(name=login):
        res.remove(id=row.get("id") or row.get(".id"))
        n += 1
    return n


def kick_login(db, login):
    """Сбросить PPPoE-сессию через API роутера. Возвращает (kicked, errors, routers_tried)."""
    routers = routers_with_api(db)
    kicked, errors = 0, []
    for r in routers:
        pool = None
        try:
            pool, api = connect(r)
            kicked += _kick(api, login)
        except Exception as exc:
            errors.append("{}: {}".format(r.get("name") or r.get("host"), str(exc)[:120]))
        finally:
            try:
                if pool:
                    pool.disconnect()
            except Exception:
                pass
    return kicked, errors, len(routers)


# ---------------------------------------------------------------- push
def push_items(db, settings, items, verify=True):
    if not settings.get("push_enabled"):
        return {"skipped": "передача на MikroTik выключена"}
    work = [it for it in items if it.get("status") == "ok" and it.get("state") and it.get("username")]
    if not work:
        return {"routers": 0, "changed": 0, "kicked": 0, "errors": []}
    routers = routers_with_api(db)
    if not routers:
        return {"skipped": "ни у одного MikroTik не сохранён API-доступ (Оборудование / NAS → API доступ)"}
    by_id = {r["id"]: r for r in routers}
    groups = {}
    for it in work:
        r = by_id.get(it.get("router_id")) or routers[0]
        groups.setdefault(r["id"], []).append(it)
    ids = [it["service_id"] for it in work]
    prev = {r[0]: (r[1], r[2]) for r in db.execute(text("SELECT service_id, last_state, last_ip FROM router_push_state WHERE service_id = ANY(:i)"), {"i": ids}).all()}
    allow, block = settings.get("allow_address_list") or "", settings.get("block_address_list") or ""
    summary = {"routers": 0, "changed": 0, "kicked": 0, "errors": []}
    for rid, group in groups.items():
        r = by_id[rid]
        if _fail_until.get(rid, 0) > time.time():
            summary["errors"].append("{}: роутер недоступен, повтор позже".format(r["name"]))
            continue
        try:
            pool, api = connect(r)
        except Exception as exc:
            _fail_until[rid] = time.time() + 30
            summary["errors"].append("{}: нет связи с API ({})".format(r["name"], str(exc)[:120]))
            continue
        summary["routers"] += 1
        try:
            al = api.get_resource("/ip/firewall/address-list")
            for it in group:
                sid, login, state = it["service_id"], it["username"], it["state"]
                try:
                    ip = it.get("ip")
                    if not ip:
                        act = api.get_resource("/ppp/active").get(name=login)
                        ip = act[0].get("address") if act else None
                    if not ip:
                        continue
                    pstate = prev.get(sid)
                    same = pstate is not None and pstate[0] == state and pstate[1] == ip
                    if same and not verify:
                        continue
                    entries = [_norm(e) for e in al.get(address=ip)]
                    ops = plan_ops(state, ip, login, allow, block, entries)
                    for op in ops:
                        if op[0] == "add":
                            al.add(list=op[1], address=op[2], comment=op[3])
                        else:
                            al.remove(id=op[1])
                    changed_state = (pstate is None and state != L.ACTIVE) or (pstate is not None and not same)
                    kick = settings.get("push_kick", True) and (changed_state or needs_kick(state, entries, allow, block))
                    if kick:
                        summary["kicked"] += _kick(api, login)
                    if ops:
                        summary["changed"] += 1
                    db.execute(text("INSERT INTO router_push_state(service_id, last_state, last_ip, router_id, pushed_at, last_error) "
                                    "VALUES (:s,:st,:ip,:r,now(),NULL) ON CONFLICT (service_id) DO UPDATE SET last_state=:st, last_ip=:ip, "
                                    "router_id=:r, pushed_at=now(), last_error=NULL"), {"s": sid, "st": state, "ip": ip, "r": rid})
                except Exception as exc:
                    summary["errors"].append("{}: {}".format(login, str(exc)[:120]))
                    db.execute(text("INSERT INTO router_push_state(service_id, last_error, router_id) VALUES (:s,:e,:r) "
                                    "ON CONFLICT (service_id) DO UPDATE SET last_error=:e, pushed_at=now()"), {"s": sid, "e": str(exc)[:300], "r": rid})
        finally:
            try:
                pool.disconnect()
            except Exception:
                pass
    if summary["changed"] or summary["errors"]:
        try:
            from app.radius_sync import log_event
            log_event(db, "push", "MikroTik: изменено {} абонентов, сброшено сессий {}{}".format(
                summary["changed"], summary["kicked"], ("; ошибок: " + str(len(summary["errors"]))) if summary["errors"] else ""),
                "warning" if summary["errors"] else "info", "; ".join(summary["errors"])[:1500] or None)
        except Exception:
            pass
    db.commit()
    return summary


# ---------------------------------------------------------------- живые сессии (запасной источник, если нет accounting)
def live_sessions(db, force=False):
    """{login: {address, uptime, caller_id, router}} со всех роутеров с API. Кэш 10 с."""
    if not force and time.time() - _live["at"] < LIVE_TTL:
        return _live["data"]
    data, errors = {}, {}
    try:
        routers = routers_with_api(db)
    except Exception:
        db.rollback()
        routers = []
    for r in routers:
        if _fail_until.get(r["id"], 0) > time.time():
            errors[r["name"]] = "недоступен"
            continue
        try:
            pool, api = connect(r)
        except Exception as exc:
            _fail_until[r["id"]] = time.time() + 30
            errors[r["name"]] = str(exc)[:120]
            continue
        try:
            for row in api.get_resource("/ppp/active").get():
                if row.get("name"):
                    data[row["name"]] = {"address": row.get("address", ""), "uptime": parse_uptime(row.get("uptime")),
                                         "caller_id": row.get("caller-id", ""), "router": r["name"]}
        except Exception as exc:
            errors[r["name"]] = str(exc)[:120]
        finally:
            try:
                pool.disconnect()
            except Exception:
                pass
    _live.update(at=time.time(), data=data, errors=errors)
    return data


def plan_session_track(open_rows, live, now, skew=120):
    """Чистая логика истории сессий. open_rows: {login: {"id", "started_at"}}; live: {login: {"address","uptime","caller_id","router"}}.
    Возвращает (close, touch, open): close=[(id, ended_at)], touch=[(id, ip)], open=[(login, started_at)]."""
    from datetime import timedelta
    close, touch, opens = [], [], []
    for login, row in open_rows.items():
        cur = live.get(login)
        if cur is None:
            close.append((row["id"], now))
            continue
        up = cur.get("uptime")
        if up:
            expected = now - timedelta(seconds=int(up))
            if (expected - row["started_at"]).total_seconds() > skew:   # аптайм меньше ожидаемого: было переподключение
                close.append((row["id"], expected))
                opens.append((login, expected))
                continue
        touch.append((row["id"], cur.get("address", "")))
    for login, cur in live.items():
        if login not in open_rows:
            opens.append((login, now - timedelta(seconds=int(cur.get("uptime") or 0))))
    return close, touch, opens


def track_sessions(db):
    """Вызывается воркером раз в тик: сверяет /ppp/active с таблицей session_history (только наши логины)."""
    from datetime import datetime, timezone
    if not routers_with_api(db):
        return {"skipped": "нет API"}
    live_all = live_sessions(db, force=True)
    if live_errors():
        return {"skipped": "роутер недоступен: " + "; ".join(live_errors().values())[:150]}
    ours = {r[0] for r in db.execute(text("SELECT pppoe_username FROM services WHERE pppoe_username IS NOT NULL AND pppoe_username<>''")).all()}
    live = {k: v for k, v in live_all.items() if k in ours}
    now = datetime.now(timezone.utc)
    open_rows = {r["login"]: {"id": r["id"], "started_at": r["started_at"]} for r in
                 db.execute(text("SELECT id, login, started_at FROM session_history WHERE ended_at IS NULL")).mappings().all()}
    close, touch, opens = plan_session_track(open_rows, live, now)
    for sid, ended in close:
        db.execute(text("UPDATE session_history SET ended_at=:e, end_reason=COALESCE(end_reason,'отключился') WHERE id=:i"), {"e": ended, "i": sid})
    for sid, ip in touch:
        db.execute(text("UPDATE session_history SET last_seen=:n, ip=COALESCE(NULLIF(:ip,''), ip) WHERE id=:i"), {"n": now, "ip": ip, "i": sid})
    for login, started in opens:
        cur = live.get(login, {})
        db.execute(text("INSERT INTO session_history(login, service_id, ip, caller_id, router, started_at, last_seen) "
                        "SELECT :l, (SELECT id FROM services WHERE pppoe_username=:l LIMIT 1), :ip, :c, :r, :s, :n "
                        "WHERE NOT EXISTS (SELECT 1 FROM session_history WHERE login=:l AND ended_at IS NULL)"),
                   {"l": login, "ip": cur.get("address", ""), "c": cur.get("caller_id", ""), "r": cur.get("router", ""), "s": started, "n": now})
    db.commit()
    return {"closed": len(close), "opened": len(opens), "online": len(live)}


def live_errors():
    return _live.get("errors", {})
