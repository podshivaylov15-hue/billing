import base64, hashlib, json, ipaddress
from datetime import datetime, time
from typing import Optional
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import text
from app.config import APP_SECRET
from app.database import get_db
from app.main import current_user, require_admin, check_csrf, audit
from app.models import Router, Subscriber, Service, Tariff

router = APIRouter(prefix="/api/advanced", tags=["advanced"])

def _fernet():
    key = base64.urlsafe_b64encode(hashlib.sha256(APP_SECRET.encode("utf-8")).digest())
    return Fernet(key)

def _router_api(r):
    try:
        import routeros_api
    except ImportError:
        raise HTTPException(503, "Не установлен routeros-api: установите зависимость из requirements.txt")
    if not r.api_username or not r.api_password_enc:
        raise HTTPException(409, "Для MikroTik ещё не сохранены API-учётные данные")
    try:
        password = _fernet().decrypt(r.api_password_enc.encode()).decode()
    except (InvalidToken, ValueError):
        raise HTTPException(500, "Не удалось расшифровать API-пароль. Проверьте неизменность APP_SECRET")
    try:
        pool = routeros_api.RouterOsApiPool(r.host, username=r.api_username, password=password,
            port=r.api_port, plaintext_login=not bool(r.api_use_ssl), use_ssl=bool(r.api_use_ssl),
            ssl_verify=bool(r.api_use_ssl), ssl_verify_hostname=bool(r.api_use_ssl))
        return pool, pool.get_api()
    except Exception as e:
        raise HTTPException(502, "Ошибка подключения к MikroTik API: {}".format(str(e)[:220]))

def _router(db, router_id):
    r = db.query(Router).filter(Router.id == router_id, Router.enabled.is_(True)).first()
    if not r: raise HTTPException(404, "Маршрутизатор не найден или отключён")
    return r

@router.put("/routers/{router_id}/credentials")
def save_router_credentials(router_id: int, payload: dict, request: Request,
        db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    r = _router(db, router_id)
    username, password = str(payload.get("username", "")).strip(), str(payload.get("password", ""))
    if not username or len(username) > 96 or len(password) < 16:
        raise HTTPException(400, "Укажите API-логин и пароль длиной не менее 16 символов")
    r.api_username = username
    r.api_password_enc = _fernet().encrypt(password.encode()).decode()
    r.api_use_ssl = bool(payload.get("use_ssl", False))
    if payload.get("port"):
        r.api_port = int(payload["port"])
    audit(db, request, user, "router_credentials_update", "router", r.id, "Обновлены зашифрованные API-учётные данные")
    db.commit()
    return {"ok": True, "router_id": r.id, "port": r.api_port, "ssl": r.api_use_ssl}

@router.post("/routers/{router_id}/test")
def test_router(router_id: int, db: Session = Depends(get_db), user=Depends(require_admin)):
    r = _router(db, router_id); pool, api = _router_api(r)
    try:
        identity = api.get_resource("/system/identity").get()
        resources = api.get_resource("/system/resource").get()
        queues = api.get_resource("/queue/simple").get()
        active = api.get_resource("/ppp/active").get()
        return {"ok": True, "identity": identity[0].get("name") if identity else r.name,
            "version": resources[0].get("version") if resources else "",
            "cpu": resources[0].get("cpu-load") if resources else None,
            "queue_count": len(queues), "active_ppp_count": len(active)}
    finally: pool.disconnect()

@router.get("/routers/{router_id}/queues")
def read_queues(router_id: int, db: Session = Depends(get_db), user=Depends(require_admin)):
    r = _router(db, router_id); pool, api = _router_api(r)
    try:
        rows = api.get_resource("/queue/simple").get()
        return {"count": len(rows), "managed_count": sum(1 for x in rows if str(x.get("comment", "")).startswith("ISPBILLING:")),
            "queues": [{"id": x.get(".id"), "name": x.get("name"), "target": x.get("target"),
              "max_limit": x.get("max-limit"), "comment": x.get("comment", "")} for x in rows]}
    finally: pool.disconnect()

@router.get("/routers/{router_id}/sessions")
def read_sessions(router_id: int, db: Session = Depends(get_db), user=Depends(current_user)):
    r = _router(db, router_id); pool, api = _router_api(r)
    try:
        rows = api.get_resource("/ppp/active").get()
        return {"count": len(rows), "sessions": [{"name": x.get("name"), "address": x.get("address"),
            "service": x.get("service"), "uptime": x.get("uptime"), "caller_id": x.get("caller-id")} for x in rows]}
    finally: pool.disconnect()

@router.get("/online")
def online_status(router_id: int, db: Session = Depends(get_db), user=Depends(current_user)):
    r = _router(db, router_id); pool, api = _router_api(r)
    try:
        sessions = api.get_resource("/ppp/active").get()
        online = {str(x.get("name")): x for x in sessions}
        services = db.query(Service).filter(Service.router_id == router_id,
            Service.pppoe_username.isnot(None)).all()
        return {"online": len(online), "items": [{"service_id": s.id, "subscriber_id": s.subscriber_id,
            "pppoe_username": s.pppoe_username, "status": "ONLINE" if s.pppoe_username in online else "OFFLINE",
            "ip": online.get(s.pppoe_username, {}).get("address")} for s in services]}
    finally: pool.disconnect()

@router.get("/tariffs/{tariff_id}/schedule")
def get_schedule(tariff_id: int, db: Session = Depends(get_db), user=Depends(current_user)):
    if not db.query(Tariff).filter(Tariff.id == tariff_id).first(): raise HTTPException(404, "Тариф не найден")
    periods = db.execute(text("SELECT id,to_char(start_time,'HH24:MI') start_time,to_char(end_time,'HH24:MI') end_time,download_mbps,upload_mbps FROM tariff_speed_periods WHERE tariff_id=:id ORDER BY sort_order,id"), {"id": tariff_id}).mappings().all()
    burst = db.execute(text("SELECT * FROM tariff_burst_profiles WHERE tariff_id=:id"), {"id": tariff_id}).mappings().first()
    return {"periods": [dict(x) for x in periods], "burst": dict(burst) if burst else None}

@router.put("/tariffs/{tariff_id}/schedule")
def save_schedule(tariff_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    if not db.query(Tariff).filter(Tariff.id == tariff_id).first(): raise HTTPException(404, "Тариф не найден")
    periods = payload.get("periods") or []
    if not periods: raise HTTPException(400, "Добавьте интервалы расписания")
    parsed=[]
    for p in periods:
        try:
            st_text=str(p["start"]); en_text=str(p["end"])
            st=time.fromisoformat(st_text)
            en=time(23,59,59) if en_text == "24:00" else time.fromisoformat(en_text)
            down=int(p["download_mbps"]); up=int(p["upload_mbps"])
        except Exception: raise HTTPException(400, "Проверьте время и скорости в интервалах")
        if st_text == en_text or down < 1 or up < 1: raise HTTPException(400, "Интервал не может быть нулевым, скорости должны быть положительными")
        parsed.append((st,en,down,up,st_text,en_text))
    # Daily schedule must cover 24h exactly, without gaps or overlaps.
    minutes=[]
    for st,en,_,_,st_text,en_text in parsed:
        a=st.hour*60+st.minute; b=1440 if en_text == "24:00" else en.hour*60+en.minute
        if b<=a: raise HTTPException(400, "Интервалы через полночь задайте двумя строками")
        minutes.append((a,b))
    minutes.sort()
    if minutes[0][0] != 0 or minutes[-1][1] != 1440 or any(minutes[i][1] != minutes[i+1][0] for i in range(len(minutes)-1)):
        raise HTTPException(400, "Расписание должно покрывать сутки 00:00–24:00 без пропусков и пересечений")
    db.execute(text("DELETE FROM tariff_speed_periods WHERE tariff_id=:id"), {"id":tariff_id})
    for i,(st,en,d,u,st_text,en_text) in enumerate(parsed):
        db.execute(text("INSERT INTO tariff_speed_periods(tariff_id,start_time,end_time,download_mbps,upload_mbps,sort_order) VALUES (:id,CAST(:st AS time),CAST(:en AS time),:d,:u,:o)"), {"id":tariff_id,"st":st_text,"en":en_text,"d":d,"u":u,"o":i})
    b=payload.get("burst") or {}
    vals={k:int(b.get(k,0) or 0) for k in ("download_burst_limit_mbps","download_burst_threshold_mbps","download_burst_time_seconds","upload_burst_limit_mbps","upload_burst_threshold_mbps","upload_burst_time_seconds")}
    if any(v<0 for v in vals.values()): raise HTTPException(400,"Burst значения не могут быть отрицательными")
    if b.get("enabled"):
        if not (vals["download_burst_limit_mbps"] >= vals["download_burst_threshold_mbps"] >= 0 and vals["upload_burst_limit_mbps"] >= vals["upload_burst_threshold_mbps"] >= 0 and vals["download_burst_time_seconds"]>0 and vals["upload_burst_time_seconds"]>0):
            raise HTTPException(400,"Burst Limit должен быть не меньше Threshold, Burst Time — больше нуля")
    db.execute(text("""INSERT INTO tariff_burst_profiles(tariff_id,enabled,download_burst_limit_mbps,download_burst_threshold_mbps,download_burst_time_seconds,upload_burst_limit_mbps,upload_burst_threshold_mbps,upload_burst_time_seconds)
      VALUES (:id,:enabled,:download_burst_limit_mbps,:download_burst_threshold_mbps,:download_burst_time_seconds,:upload_burst_limit_mbps,:upload_burst_threshold_mbps,:upload_burst_time_seconds)
      ON CONFLICT(tariff_id) DO UPDATE SET enabled=EXCLUDED.enabled,download_burst_limit_mbps=EXCLUDED.download_burst_limit_mbps,download_burst_threshold_mbps=EXCLUDED.download_burst_threshold_mbps,download_burst_time_seconds=EXCLUDED.download_burst_time_seconds,upload_burst_limit_mbps=EXCLUDED.upload_burst_limit_mbps,upload_burst_threshold_mbps=EXCLUDED.upload_burst_threshold_mbps,upload_burst_time_seconds=EXCLUDED.upload_burst_time_seconds"""), {"id":tariff_id,"enabled":bool(b.get("enabled")),**vals})
    audit(db,request,user,"tariff_schedule_update","tariff",tariff_id,"Обновлено суточное расписание и Burst")
    db.commit(); return {"ok":True,"periods":len(parsed)}

@router.get("/subscriber-search")
def subscriber_search(q: str, db: Session=Depends(get_db), user=Depends(current_user)):
    term="%{}%".format(q.strip())
    if len(q.strip())<2: return {"items":[]}
    rows=db.execute(text("""SELECT s.id,s.account_no,s.contract_no,s.full_name,s.phone,v.pppoe_username
      FROM subscribers s LEFT JOIN services v ON v.subscriber_id=s.id
      WHERE s.full_name ILIKE :q OR s.account_no ILIKE :q OR COALESCE(s.contract_no,'') ILIKE :q OR COALESCE(s.phone,'') ILIKE :q OR COALESCE(v.pppoe_username,'') ILIKE :q
      ORDER BY s.full_name LIMIT 30"""),{"q":term}).mappings().all()
    return {"items":[dict(x) for x in rows]}

@router.patch("/subscribers/{subscriber_id}")
def edit_subscriber(subscriber_id:int,payload:dict,request:Request,db:Session=Depends(get_db),user=Depends(require_admin)):
    check_csrf(request)
    s=db.query(Subscriber).filter(Subscriber.id==subscriber_id).first()
    if not s: raise HTTPException(404,"Абонент не найден")
    allowed={"full_name","phone","email","address","contract_no","subscriber_type","comment"}
    for k,v in payload.items():
        if k in allowed: setattr(s,k,v)
    svc=db.query(Service).filter(Service.subscriber_id==s.id).order_by(Service.id.desc()).first()
    if svc:
        old_username=svc.pppoe_username
        if "pppoe_username" in payload:
            new_login=payload["pppoe_username"] or None
            if new_login and len(new_login)>64: raise HTTPException(400,"PPPoE логин не должен превышать 64 символа для RADIUS")
            svc.pppoe_username=new_login
            # RADIUS rows (incl. rename) are written by app/radius_sync.py after commit.
        if "ipv4_address" in payload: svc.ipv4_address=payload["ipv4_address"] or None
        if payload.get("tariff_id") is not None: svc.tariff_id=int(payload["tariff_id"])
        if payload.get("pppoe_password"):
            new_password=str(payload["pppoe_password"])
            if len(new_password)<8 or len(new_password)>253: raise HTTPException(400,"PPPoE пароль должен содержать от 8 до 253 символов")
            svc.pppoe_password_enc=_fernet().encrypt(new_password.encode()).decode()
            # radcheck is written by app/radius_sync.py after commit (respects suspended/debtor state).
    elif payload.get("pppoe_username") or payload.get("pppoe_password"):
        raise HTTPException(400,"У абонента ещё нет услуги PPPoE. Сначала создайте услугу")
    audit(db,request,user,"subscriber_edit","subscriber",s.id,"Изменены данные абонента/услуги")
    try: db.commit()
    except Exception: db.rollback(); raise HTTPException(409,"Конфликт данных: проверьте договор и PPPoE-логин")
    from app.main import radius_after_change
    radius_after_change(db, s.id)
    return {"ok":True}

@router.get("/routers/{router_id}/queue-preview")
def queue_preview(router_id:int,db:Session=Depends(get_db),user=Depends(require_admin)):
    """Read-only mapping preview. Never creates, updates or removes RouterOS queues."""
    r=_router(db,router_id); pool,api=_router_api(r)
    try:
        queues=api.get_resource("/queue/simple").get()
        by_target={}
        for q in queues:
            for raw in str(q.get("target","")).split(","):
                candidate=raw.strip().split("/")[0]
                if candidate: by_target.setdefault(candidate,[]).append(q)
        services=db.query(Service).filter(Service.pppoe_username.isnot(None)).all()
        items=[]
        for svc in services:
            sub=db.query(Subscriber).filter(Subscriber.id==svc.subscriber_id).first()
            ip=svc.ipv4_address
            matches=by_target.get(ip,[]) if ip else []
            items.append({"service_id":svc.id,"subscriber":sub.full_name if sub else "",
                "pppoe_username":svc.pppoe_username,"ip":ip,
                "queue_matches":[{"name":q.get("name"),"target":q.get("target"),"max_limit":q.get("max-limit"),
                    "managed":str(q.get("comment","")).startswith("ISPBILLING:")} for q in matches],
                "result":"NO_STATIC_IP" if not ip else ("QUEUE_MATCH" if matches else "NO_QUEUE_MATCH")})
        return {"read_only":True,"services":len(items),"queue_count":len(queues),"items":items}
    finally: pool.disconnect()
