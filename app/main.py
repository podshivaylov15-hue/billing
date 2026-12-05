import os
import json
import logging
import secrets
import uuid
import calendar
from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps

from fastapi import FastAPI, Depends, Request, HTTPException, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, desc, text
from sqlalchemy.exc import IntegrityError

from app.config import APP_NAME, APP_SECRET, COOKIE_SECURE
from app.database import Base, engine, get_db, SessionLocal
from app import models
from app.models import (
    AdminUser, Subscriber, Tariff, Service, LedgerEntry, Payment,
    Router, IpPool, AuditLog
)
from app.schemas import (
    LoginIn, SubscriberIn, TariffIn, PaymentIn, LedgerAdjustIn, RouterIn, IpPoolIn
)
from app.security import hash_password, verify_password
from app.secrets_util import encrypt_secret
from app.billing_engine import run_cycle_charges

logger = logging.getLogger("ispbilling")

if not APP_SECRET or len(APP_SECRET) < 32:
    raise RuntimeError("APP_SECRET must be a random secret of at least 32 characters")

app = FastAPI(title=APP_NAME, version="0.11.2", docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=APP_SECRET,
    session_cookie="ispbilling_session",
    max_age=8 * 60 * 60,
    same_site="strict",
    https_only=COOKIE_SECURE,
)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

# Simple in-process login throttle; use a reverse proxy/WAF for distributed deployments.
_LOGIN_ATTEMPTS = {}

@app.on_event("startup")
def startup():
    Base.metadata.create_all(bind=engine)
    username = os.getenv("BOOTSTRAP_ADMIN", "").strip()
    password = os.getenv("BOOTSTRAP_PASSWORD", "")
    if username and password:
        db = SessionLocal()
        try:
            existing = db.query(AdminUser).filter(AdminUser.username == username).first()
            if not existing:
                db.add(AdminUser(
                    username=username,
                    password_hash=hash_password(password),
                    full_name="Главный администратор",
                    role="admin",
                    is_active=True,
                ))
                db.commit()
        finally:
            db.close()

@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Cache-Control"] = "no-store"
    return response

def current_user(request: Request, db: Session = Depends(get_db)):
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Требуется вход в систему")
    user = db.query(AdminUser).filter(AdminUser.id == int(user_id), AdminUser.is_active.is_(True)).first()
    if not user:
        request.session.clear()
        raise HTTPException(status_code=401, detail="Сессия завершена")
    return user

def require_admin(user: AdminUser = Depends(current_user)):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Недостаточно прав")
    return user

def check_csrf(request: Request):
    expected = request.session.get("csrf")
    supplied = request.headers.get("x-csrf-token")
    if not expected or not supplied or not secrets.compare_digest(str(expected), str(supplied)):
        raise HTTPException(status_code=403, detail="CSRF token не прошёл проверку")

def audit(db, request, actor, action, object_type, object_id=None, details=None):
    db.add(AuditLog(
        actor=actor.username,
        action=action,
        object_type=object_type,
        object_id=str(object_id) if object_id is not None else None,
        details=details,
        remote_ip=(request.client.host if request.client else None),
    ))

def radius_after_change(db, subscriber_id):
    """Re-sync RADIUS for one subscriber after a committed change. Never breaks the request."""
    try:
        from app.billing_engine import load_mode, run_cycle_charges
        if load_mode(db)[0] == "prepaid":
            # предоплата: если после оплаты хватает на период — период стартует с этого момента
            run_cycle_charges(db, only_subscriber_id=subscriber_id)
            db.commit()
        from app.radius_sync import enforce_subscriber
        enforce_subscriber(db, subscriber_id)
    except Exception:
        db.rollback()
        logger.exception("RADIUS sync after change failed (non-fatal)")

def money(value):
    return str(Decimal(value or 0).quantize(Decimal("0.01")))

def subscriber_balance(db, subscriber_id):
    credits = db.query(func.coalesce(func.sum(LedgerEntry.amount), 0)).filter(
        LedgerEntry.subscriber_id == subscriber_id, LedgerEntry.direction == "credit"
    ).scalar()
    debits = db.query(func.coalesce(func.sum(LedgerEntry.amount), 0)).filter(
        LedgerEntry.subscriber_id == subscriber_id, LedgerEntry.direction == "debit"
    ).scalar()
    return Decimal(str(credits or 0)) - Decimal(str(debits or 0))

def _subscriber_dict(db, s):
    service = db.query(Service).filter(Service.subscriber_id == s.id).order_by(Service.id.desc()).first()
    tariff = db.query(Tariff).filter(Tariff.id == service.tariff_id).first() if service and service.tariff_id else None
    return {
        "id": s.id, "account_no": s.account_no, "contract_no": s.contract_no,
        "full_name": s.full_name, "phone": s.phone or "", "email": s.email or "",
        "address": s.address or "", "status": s.status, "subscriber_type": s.subscriber_type,
        "comment": s.comment or "", "balance": money(subscriber_balance(db, s.id)),
        "pppoe_username": service.pppoe_username if service else "",
        "service_status": service.status if service else "нет услуги",
        "tariff_id": tariff.id if tariff else None,
        "tariff_name": tariff.name if tariff else "не назначен",
        "tariff_price": money(tariff.monthly_price) if tariff else "0.00",
        "download_mbps": tariff.download_mbps if tariff else None,
        "upload_mbps": tariff.upload_mbps if tariff else None,
    }

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request, "app_name": APP_NAME})

@app.get("/health")
def health(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ok", "app": APP_NAME, "version": "0.11.2", "database": "connected"}

@app.post("/api/login")
def login(payload: LoginIn, request: Request, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "unknown"
    now = datetime.utcnow()
    attempts = _LOGIN_ATTEMPTS.get(ip, [])
    attempts = [x for x in attempts if (now - x).total_seconds() < 900]
    if len(attempts) >= 10:
        raise HTTPException(status_code=429, detail="Слишком много попыток. Повторите через 15 минут")
    user = db.query(AdminUser).filter(AdminUser.username == payload.username).first()
    if not user or not user.is_active or not verify_password(payload.password, user.password_hash):
        attempts.append(now)
        _LOGIN_ATTEMPTS[ip] = attempts
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
    _LOGIN_ATTEMPTS.pop(ip, None)
    request.session.clear()
    request.session["user_id"] = user.id
    request.session["csrf"] = secrets.token_urlsafe(32)
    user.last_login_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "user": {"username": user.username, "full_name": user.full_name, "role": user.role}, "csrf": request.session["csrf"]}

@app.post("/api/logout")
def logout(request: Request, user: AdminUser = Depends(current_user)):
    check_csrf(request)
    request.session.clear()
    return {"ok": True}

@app.get("/api/me")
def me(request: Request, user: AdminUser = Depends(current_user)):
    return {"username": user.username, "full_name": user.full_name, "role": user.role, "csrf": request.session.get("csrf")}

@app.get("/api/dashboard")
def dashboard(db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    today = date.today()
    month_start = today.replace(day=1)
    subscribers = db.query(func.count(Subscriber.id)).scalar() or 0
    active = db.query(func.count(Subscriber.id)).filter(Subscriber.status == "active").scalar() or 0
    debtors = 0
    rows = db.query(Subscriber.id).all()
    for row in rows:
        if subscriber_balance(db, row[0]) < 0:
            debtors += 1
    month_income = db.query(func.coalesce(func.sum(Payment.amount), 0)).filter(
        Payment.status == "confirmed", func.date(Payment.created_at) >= month_start
    ).scalar()
    tariff_count = db.query(func.count(Tariff.id)).filter(Tariff.is_active.is_(True)).scalar() or 0
    return {
        "subscribers_total": subscribers,
        "subscribers_active": active,
        "debtors": debtors,
        "income_month": money(month_income),
        "tariffs_active": tariff_count,
        "online_sessions": 0,
        "radius_status": "не подключён к маршрутизатору",
    }

@app.get("/api/subscribers")
def list_subscribers(search: str = "", limit: int = 100, offset: int = 0,
                     db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    limit = max(1, min(limit, 250))
    q = db.query(Subscriber)
    if search.strip():
        term = "%{}%".format(search.strip())
        q = q.filter(or_(Subscriber.full_name.ilike(term), Subscriber.account_no.ilike(term),
                         Subscriber.contract_no.ilike(term), Subscriber.phone.ilike(term),
                         Subscriber.id.in_(db.query(Service.subscriber_id).filter(or_(Service.pppoe_username.ilike(term), Service.ipv4_address.ilike(term))))))
    total = q.count()
    items = q.order_by(Subscriber.id.desc()).offset(offset).limit(limit).all()
    return {"total": total, "items": [_subscriber_dict(db, s) for s in items]}

@app.post("/api/subscribers")
def create_subscriber(payload: SubscriberIn, request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    check_csrf(request)
    if user.role not in ("admin", "operator"):
        raise HTTPException(status_code=403, detail="Недостаточно прав для создания абонента")
    account_no = "ISP{}".format(uuid.uuid4().hex[:10].upper())
    s = Subscriber(
        account_no=account_no,
        full_name=payload.full_name,
        phone=payload.phone,
        email=payload.email,
        address=payload.address,
        subscriber_type=payload.subscriber_type,
        comment=payload.comment,
        status="active",
    )
    db.add(s)
    db.flush()
    s.contract_no = "ISP-{}-{:06d}".format(date.today().year, s.id)
    if (payload.tariff_id or payload.pppoe_username) and not payload.ipv4_address:
        try:
            from app.ops2_api import auto_assign_ip
            payload.ipv4_address = auto_assign_ip(db) or payload.ipv4_address
        except Exception:
            logger.exception("auto ip failed (non-fatal)")
    if payload.tariff_id or payload.pppoe_username:
        svc = Service(
            subscriber_id=s.id, tariff_id=payload.tariff_id,
            pppoe_username=payload.pppoe_username,
            pppoe_password_enc=encrypt_secret(payload.pppoe_password) if payload.pppoe_password else None,
            ipv4_address=payload.ipv4_address,
            status="active", started_on=date.today(), next_charge_on=date.today(),
        )
        db.add(svc)
    audit(db, request, user, "create", "subscriber", s.id, "Создан абонент {}".format(account_no))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="PPPoE логин уже используется или неверный тариф")
    db.refresh(s)
    if payload.tariff_id or payload.pppoe_username:
        try:  # первое начисление сразу при создании (в режиме «предоплата» ждёт оплаты)
            run_cycle_charges(db, only_subscriber_id=s.id, actor_id=user.id)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("initial charge failed (non-fatal)")
    radius_after_change(db, s.id)
    return _subscriber_dict(db, s)

@app.get("/api/subscribers/{subscriber_id}")
def get_subscriber(subscriber_id: int, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    s = db.query(Subscriber).filter(Subscriber.id == subscriber_id).first()
    if not s:
        raise HTTPException(status_code=404, detail="Абонент не найден")
    result = _subscriber_dict(db, s)
    result["ledger"] = [{
        "id": x.id, "direction": x.direction, "amount": money(x.amount),
        "description": x.description, "created_at": x.created_at.isoformat() if x.created_at else ""
    } for x in db.query(LedgerEntry).filter(LedgerEntry.subscriber_id == s.id).order_by(desc(LedgerEntry.id)).limit(50).all()]
    return result

@app.patch("/api/subscribers/{subscriber_id}/status")
def set_subscriber_status(subscriber_id: int, payload: dict, request: Request,
                          db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    check_csrf(request)
    if user.role not in ("admin", "operator"):
        raise HTTPException(status_code=403, detail="Недостаточно прав для изменения статуса")
    new_status = payload.get("status")
    if new_status not in ("active", "suspended", "closed"):
        raise HTTPException(status_code=400, detail="Недопустимый статус")
    s = db.query(Subscriber).filter(Subscriber.id == subscriber_id).first()
    if not s:
        raise HTTPException(status_code=404, detail="Абонент не найден")
    old = s.status
    s.status = new_status
    audit(db, request, user, "status_change", "subscriber", s.id, "{} -> {}".format(old, new_status))
    db.commit()
    radius_after_change(db, s.id)
    return {"ok": True, "status": s.status}

@app.get("/api/tariffs")
def list_tariffs(db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    items = db.query(Tariff).order_by(Tariff.monthly_price, Tariff.name).all()
    return [{"id": x.id, "name": x.name, "monthly_price": money(x.monthly_price),
             "download_mbps": x.download_mbps, "upload_mbps": x.upload_mbps,
             "description": x.description or "", "is_active": x.is_active} for x in items]

@app.post("/api/tariffs")
def create_tariff(payload: TariffIn, request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(require_admin)):
    check_csrf(request)
    t = Tariff(name=payload.name, monthly_price=payload.monthly_price,
               download_mbps=payload.download_mbps, upload_mbps=payload.upload_mbps,
               description=payload.description, is_active=True)
    db.add(t)
    audit(db, request, user, "create", "tariff", payload.name, "Создан тариф")
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Тариф с таким названием уже существует")
    return {"id": t.id, "name": t.name, "monthly_price": money(t.monthly_price)}

@app.get("/api/payments")
def list_payments(limit: int = 100, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    items = db.query(Payment).order_by(Payment.id.desc()).limit(max(1, min(limit, 250))).all()
    result = []
    for p in items:
        sub = db.query(Subscriber).filter(Subscriber.id == p.subscriber_id).first()
        result.append({"id": p.id, "receipt_no": p.receipt_no, "subscriber_id": p.subscriber_id,
                       "account_no": sub.account_no if sub else "", "full_name": sub.full_name if sub else "",
                       "amount": money(p.amount), "method": p.method, "status": p.status,
                       "created_at": p.created_at.isoformat() if p.created_at else ""})
    return result

@app.post("/api/payments")
def create_payment(payload: PaymentIn, request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    check_csrf(request)
    if payload.method not in ("cash", "bank"):
        raise HTTPException(status_code=400, detail="Онлайн-оплата зачисляется только после проверки подписи шлюза. Пока доступна ручная оплата наличными/переводом.")
    s = db.query(Subscriber).filter(Subscriber.id == payload.subscriber_id).with_for_update().first()
    if not s:
        raise HTTPException(status_code=404, detail="Абонент не найден")
    p = Payment(
        receipt_no="RC{}".format(uuid.uuid4().hex[:12].upper()),
        subscriber_id=s.id, amount=payload.amount, method=payload.method,
        status="confirmed", description=payload.description,
        cashier_id=user.id,
    )
    db.add(p)
    db.flush()
    db.add(LedgerEntry(
        subscriber_id=s.id, direction="credit", amount=payload.amount,
        description=payload.description or "Оплата: {}".format(payload.method),
        source_type="payment", source_id=str(p.id), created_by=user.id,
    ))
    audit(db, request, user, "payment_received", "payment", p.id,
          "{} UZS, {}".format(money(payload.amount), payload.method))
    db.commit()
    radius_after_change(db, s.id)
    return {"ok": True, "receipt_no": p.receipt_no, "payment_id": p.id,
            "balance": money(subscriber_balance(db, s.id))}

@app.post("/api/ledger/adjust")
def adjust_balance(payload: LedgerAdjustIn, request: Request,
                   db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    check_csrf(request)
    if user.role not in ("admin", "operator"):
        raise HTTPException(status_code=403, detail="Кассир не может корректировать баланс")
    s = db.query(Subscriber).filter(Subscriber.id == payload.subscriber_id).with_for_update().first()
    if not s:
        raise HTTPException(status_code=404, detail="Абонент не найден")
    entry = LedgerEntry(subscriber_id=s.id, direction=payload.direction, amount=payload.amount,
                        description=payload.description, source_type="adjustment", source_id=uuid.uuid4().hex,
                        created_by=user.id)
    db.add(entry)
    audit(db, request, user, "balance_adjustment", "subscriber", s.id,
          "{} {} UZS: {}".format(payload.direction, money(payload.amount), payload.description))
    db.commit()
    radius_after_change(db, s.id)
    return {"ok": True, "balance": money(subscriber_balance(db, s.id))}

@app.get("/api/routers")
def list_routers(db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    return [{"id": x.id, "name": x.name, "host": x.host, "api_port": x.api_port,
             "nas_ip": x.nas_ip, "platform": x.platform, "enabled": x.enabled}
            for x in db.query(Router).order_by(Router.id).all()]

@app.post("/api/routers")
def create_router(payload: RouterIn, request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(require_admin)):
    check_csrf(request)
    r = Router(name=payload.name, host=payload.host, api_port=payload.api_port, nas_ip=payload.nas_ip)
    db.add(r)
    audit(db, request, user, "create", "router", payload.name, "Добавлен NAS; API credentials not stored yet")
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Устройство с таким именем уже есть")
    return {"id": r.id, "name": r.name}

@app.get("/api/ip-pools")
def list_ip_pools(db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    return [{"id": x.id, "name": x.name, "network_cidr": x.network_cidr, "start_ip": x.start_ip,
             "end_ip": x.end_ip, "gateway": x.gateway, "dns1": x.dns1, "dns2": x.dns2,
             "enabled": x.enabled} for x in db.query(IpPool).order_by(IpPool.name).all()]

@app.post("/api/ip-pools")
def create_ip_pool(payload: IpPoolIn, request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(require_admin)):
    check_csrf(request)
    import ipaddress
    try:
        ipaddress.ip_network(payload.network_cidr, strict=False)
        for value in (payload.start_ip, payload.end_ip, payload.gateway, payload.dns1, payload.dns2):
            if value:
                ipaddress.ip_address(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="Неверный формат IP или CIDR")
    pool = IpPool(**payload.dict())
    db.add(pool)
    audit(db, request, user, "create", "ip_pool", payload.name, payload.network_cidr)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Пул с таким именем уже существует")
    return {"id": pool.id, "name": pool.name}

@app.get("/api/reports/debtors")
def debtors(db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    result = []
    for s in db.query(Subscriber).order_by(Subscriber.full_name).all():
        bal = subscriber_balance(db, s.id)
        if bal < 0:
            result.append({"id": s.id, "account_no": s.account_no, "full_name": s.full_name,
                           "phone": s.phone or "", "balance": money(bal)})
    return result

@app.get("/api/audit")
def audit_list(limit: int = 100, db: Session = Depends(get_db), user: AdminUser = Depends(require_admin)):
    items = db.query(AuditLog).order_by(AuditLog.id.desc()).limit(max(1, min(limit, 300))).all()
    return [{"actor": x.actor, "action": x.action, "object_type": x.object_type,
             "object_id": x.object_id or "", "details": x.details or "",
             "remote_ip": x.remote_ip or "", "created_at": x.created_at.isoformat() if x.created_at else ""}
            for x in items]

@app.get("/api/integrations/status")
def integrations_status(user: AdminUser = Depends(current_user)):
    return {
        "payme": {"status": "not_configured", "note": "Merchant API must be configured and tested over HTTPS"},
        "paynet": {"status": "not_configured", "note": "UWS JSON-RPC, TLS 1.3, Basic Auth and IP allowlist required"},
        "radius": {"status": "installed_pending_router", "note": "Router/NAS configuration will be done separately"},
        "mikrotik": {"status": "not_connected", "note": "No router API actions are executed in this release"},
    }


@app.post("/api/users")
def create_user(payload: dict, request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(require_admin)):
    check_csrf(request)
    username = str(payload.get("username", "")).strip()
    password = str(payload.get("password", ""))
    role = str(payload.get("role", "cashier"))
    full_name = str(payload.get("full_name", username)).strip()
    if len(username) < 3 or len(username) > 64:
        raise HTTPException(status_code=400, detail="Логин должен содержать 3–64 символа")
    if role not in ("admin", "operator", "cashier"):
        raise HTTPException(status_code=400, detail="Недопустимая роль")
    try:
        pwd_hash = hash_password(password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    item = AdminUser(username=username, password_hash=pwd_hash, full_name=full_name, role=role, is_active=True)
    db.add(item)
    audit(db, request, user, "create", "admin_user", username, "Создан сотрудник с ролью {}".format(role))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Такой логин уже существует")
    return {"id": item.id, "username": item.username, "role": item.role}

@app.get("/api/users")
def list_users(db: Session = Depends(get_db), user: AdminUser = Depends(require_admin)):
    return [{"id": x.id, "username": x.username, "full_name": x.full_name, "role": x.role, "is_active": x.is_active}
            for x in db.query(AdminUser).order_by(AdminUser.id).all()]

from app.billing_engine import cycle_amount as _cycle_amount


@app.post("/api/billing/preview")
def billing_preview(db: Session = Depends(get_db), user: AdminUser = Depends(current_user)):
    from app.billing_engine import preview_charges
    return preview_charges(db)


@app.post("/api/billing/run")
def billing_run(request: Request, db: Session = Depends(get_db), user: AdminUser = Depends(require_admin)):
    check_csrf(request)
    try:
        result = run_cycle_charges(db, actor_id=user.id)
        audit(db, request, user, "billing_cycle_run", "billing", date.today().isoformat(),
              "Начислено {} периодов ({}) на {} UZS".format(result["charged_services"], result["billing_mode"], result["total"]))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return result


@app.get("/api/services/{service_id}/billing-cycles")
def service_billing_cycles(service_id:int,db:Session=Depends(get_db),
                           user:AdminUser=Depends(current_user)):
    svc=db.query(Service).filter(Service.id==service_id).first()
    if not svc: raise HTTPException(status_code=404,detail="Услуга не найдена")
    rows=db.execute(text("SELECT id,period_start,period_end,amount,status,charged_at,ledger_entry_id "
        "FROM billing_cycles WHERE service_id=:sid ORDER BY period_start DESC,id DESC LIMIT 100"),
        {"sid":service_id}).mappings().all()
    return {"service_id":service_id,"next_charge_on":str(svc.next_charge_on) if svc.next_charge_on else None,
        "cycle_days":svc.billing_cycle_days or 30,
        "last_billed_through":str(svc.last_billed_through) if svc.last_billed_through else None,
        "items":[dict(x) for x in rows]}

@app.get("/api/system")
def system_info(user: AdminUser = Depends(require_admin)):
    return {"app": APP_NAME, "version": "0.11.2", "environment": os.getenv("APP_ENV", "production"),
            "public_url": os.getenv("PUBLIC_URL") or "http://{}:{}".format(os.getenv("PUBLIC_IP", "127.0.0.1"), os.getenv("APP_PORT", "8080")), "database": "PostgreSQL (separate ispbilling database)"}

@app.get("/api/docs-note")
def docs_note(user: AdminUser = Depends(current_user)):
    return {"message": "Interactive API documentation is at /api/docs. Keep it behind administrator access in production."}

# Advanced MikroTik / schedule / subscriber management routes
from app.advanced import router as advanced_router
app.include_router(advanced_router)

# RADIUS / automation (0.3.0)
from app.radius_api import router as radius_router
app.include_router(radius_router)

# Payments: Payme, Paynet, manual methods (0.4.0)
from app.payments_gateway import router as payments_router
app.include_router(payments_router)

# Subscriber card, documents, company settings, backups, readiness (0.5.0)
from app.ext_api import router as ext_router
app.include_router(ext_router)

# Services, tariff change, freeze, import, parallel mode (0.8.0)
from app.ops_api import router as ops_router
app.include_router(ops_router)
from app.ops2_api import router as ops2_router
app.include_router(ops2_router)
