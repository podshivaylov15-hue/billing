"""Payments (0.4.0): Payme Merchant API, Paynet UWS (JSON-RPC), manual payment methods, reversal, receipts.
Money always goes through credit_payment(): one Payment + one ledger credit, idempotent by external_id."""
import base64
import html
import ipaddress
import logging
import secrets
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db
from app.main import current_user, require_admin, check_csrf, audit, subscriber_balance, money
from app.models import Subscriber, Service, Payment, LedgerEntry
from app.secrets_util import encrypt_secret, decrypt_secret

log = logging.getLogger("ispbilling.payments")
router = APIRouter(tags=["payments"])
FOR_UPDATE = " FOR UPDATE"  # tests on SQLite set this to ""
PAYME_TIMEOUT_MS = 43200000  # 12 hours, per Payme protocol


# ---------------------------------------------------------------- core money functions
def _after_change(db, subscriber_id):
    try:
        from app.main import radius_after_change
        radius_after_change(db, subscriber_id)
    except Exception:
        log.exception("radius sync after payment failed (non-fatal)")


def credit_payment(db, subscriber_id, amount, method, external_id=None, description=None,
                   cashier_id=None, reference=None):
    """Create Payment + ledger credit. Caller commits. Returns (payment, created)."""
    amount = Decimal(str(amount)).quantize(Decimal("0.01"))
    if amount <= 0:
        raise ValueError("amount must be positive")
    sub = db.query(Subscriber).filter(Subscriber.id == subscriber_id).with_for_update().first()
    if not sub:
        raise LookupError("subscriber not found")
    if external_id:
        old = db.query(Payment).filter(Payment.external_id == external_id).first()
        if old:
            return old, False
    p = Payment(receipt_no="RC{}".format(uuid.uuid4().hex[:12].upper()), subscriber_id=sub.id, amount=amount,
                method=method, status="confirmed", external_id=external_id, description=description,
                cashier_id=cashier_id)
    db.add(p)
    db.flush()
    if reference:
        db.execute(text("UPDATE payments SET reference=:r WHERE id=:i"), {"r": reference[:120], "i": p.id})
    db.add(LedgerEntry(subscriber_id=sub.id, direction="credit", amount=amount,
                       description=description or "Оплата: {}".format(method),
                       source_type="payment", source_id=str(p.id), created_by=cashier_id))
    db.flush()
    return p, True


def reverse_payment(db, payment_id, reason, actor_id=None):
    """Cancel a confirmed payment with a compensating ledger debit. Caller commits. Returns payment or None."""
    p = db.query(Payment).filter(Payment.id == payment_id).with_for_update().first()
    if not p:
        return None
    if p.status == "cancelled":
        return p
    sub = db.query(Subscriber).filter(Subscriber.id == p.subscriber_id).with_for_update().first()
    p.status = "cancelled"
    db.execute(text("UPDATE payments SET cancelled_at=now(), cancel_reason=:r WHERE id=:i"),
               {"r": (reason or "")[:255], "i": p.id})
    db.add(LedgerEntry(subscriber_id=sub.id, direction="debit", amount=p.amount,
                       description="Отмена платежа {}: {}".format(p.receipt_no, reason or ""),
                       source_type="payment_reversal", source_id=str(p.id), created_by=actor_id))
    db.flush()
    return p


def _gateway(db, provider):
    row = db.execute(text("SELECT * FROM payment_gateways WHERE provider=:p"), {"p": provider}).mappings().first()
    return dict(row) if row else None


def _client_ip(request):
    ip = request.client.host if request.client else ""
    if ip in ("127.0.0.1", "::1"):  # local reverse proxy
        ip = (request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[0]).strip() or ip
    return ip


def ip_allowed(allowed, ip):
    allowed = [x.strip() for x in (allowed or "").replace("\n", ",").split(",") if x.strip()]
    if not allowed:
        return True
    try:
        addr = ipaddress.ip_address(ip)
        return any(addr in ipaddress.ip_network(n, strict=False) for n in allowed)
    except ValueError:
        return False


def basic_credentials(header):
    if not header or not header.lower().startswith("basic "):
        return None, None
    try:
        raw = base64.b64decode(header.split(None, 1)[1].strip(), validate=True).decode("utf-8")
    except Exception:
        return None, None
    user, _, pwd = raw.partition(":")
    return user, pwd


def tiyin_to_uzs(t):
    return (Decimal(int(t)) / Decimal(100)).quantize(Decimal("0.01"))


LOOKUPS = ("account_no", "pppoe_username", "contract_no", "phone")


def find_subscriber(db, value, lookup="account_no"):
    """Identify the subscriber by the configured field. Ambiguous (several matches) -> None."""
    value = str(value or "").strip()
    if not value or len(value) > 64:
        return None
    if lookup == "pppoe_username":
        q = db.query(Subscriber).join(Service, Service.subscriber_id == Subscriber.id).filter(Service.pppoe_username == value)
    elif lookup in ("account_no", "contract_no", "phone"):
        q = db.query(Subscriber).filter(getattr(Subscriber, lookup) == value)
    else:
        return None
    rows = q.filter(Subscriber.status != "closed").limit(2).all()
    return rows[0] if len(rows) == 1 else None


def account_value(db, sub_id, lookup):
    if lookup == "pppoe_username":
        r = db.execute(text("SELECT pppoe_username FROM services WHERE subscriber_id=:s ORDER BY id DESC LIMIT 1"), {"s": sub_id}).first()
    elif lookup in ("account_no", "contract_no", "phone"):
        r = db.execute(text("SELECT {} FROM subscribers WHERE id=:s".format(lookup)), {"s": sub_id}).first()
    else:
        r = None
    return (r[0] if r and r[0] else "")


def now_ms():
    return int(time.time() * 1000)


# ---------------------------------------------------------------- Payme Merchant API
class PaymeError(Exception):
    def __init__(self, code, ru, uz=None, en=None, data=None):
        self.code, self.data = code, data
        self.msg = {"ru": ru, "uz": uz or ru, "en": en or ru}


E_AUTH = (-32504, "Недостаточно привилегий для выполнения метода")
E_ACCOUNT = (-31050, "Лицевой счёт не найден")
E_AMOUNT = (-31001, "Неверная сумма")
E_NO_TX = (-31003, "Транзакция не найдена")
E_STATE = (-31008, "Невозможно выполнить операцию")


def _err(e, data=None):
    return PaymeError(e[0], e[1], data=data)


def _payme_check(db, gw, params):
    amount = params.get("amount")
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        raise _err(E_AMOUNT)
    uzs = tiyin_to_uzs(amount)
    if uzs < gw["min_amount"] or uzs > gw["max_amount"]:
        raise _err(E_AMOUNT)
    acc = params.get("account") or {}
    val = acc.get(gw["account_field"]) if isinstance(acc, dict) else None
    sub = find_subscriber(db, val, gw.get("account_lookup") or "account_no")
    if not sub:
        raise _err(E_ACCOUNT, data=gw["account_field"])
    return sub, amount


def _tx_view(tx):
    return {"create_time": tx["create_time"], "perform_time": tx["perform_time"], "cancel_time": tx["cancel_time"],
            "transaction": str(tx["id"]), "state": tx["state"], "reason": tx["reason"]}


def _load_tx(db, provider, ext_id, lock=True):
    row = db.execute(text("SELECT * FROM gateway_transactions WHERE provider=:p AND external_id=:e" + (FOR_UPDATE if lock else "")),
                     {"p": provider, "e": str(ext_id)}).mappings().first()
    return dict(row) if row else None


def _expire_if_needed(db, tx):
    if tx["state"] == 1 and now_ms() - tx["create_time"] > PAYME_TIMEOUT_MS:
        db.execute(text("UPDATE gateway_transactions SET state=-1, reason=4, cancel_time=:t WHERE id=:i"),
                   {"t": now_ms(), "i": tx["id"]})
        return True
    return False


def payme_dispatch(db, gw, method, params):
    if method == "CheckPerformTransaction":
        _payme_check(db, gw, params)
        return {"allow": True}
    if method == "CreateTransaction":
        ext = str(params.get("id") or "")
        if not ext or len(ext) > 128:
            raise _err(E_STATE)
        tx = _load_tx(db, "payme", ext)
        if tx:
            if tx["state"] != 1:
                raise _err(E_STATE)
            if _expire_if_needed(db, tx):
                db.commit()
                raise _err(E_STATE)
            return {"create_time": tx["create_time"], "transaction": str(tx["id"]), "state": tx["state"]}
        sub, amount = _payme_check(db, gw, params)
        t = params.get("time")
        t = t if isinstance(t, int) and t > 0 else now_ms()
        row = db.execute(text(
            "INSERT INTO gateway_transactions (provider,external_id,subscriber_id,amount_tiyin,state,create_time) "
            "VALUES ('payme',:e,:s,:a,1,:t) ON CONFLICT (provider,external_id) DO NOTHING RETURNING id"),
            {"e": ext, "s": sub.id, "a": amount, "t": t}).first()
        if not row:
            tx = _load_tx(db, "payme", ext)
            return {"create_time": tx["create_time"], "transaction": str(tx["id"]), "state": tx["state"]}
        return {"create_time": t, "transaction": str(row[0]), "state": 1}
    if method == "PerformTransaction":
        tx = _load_tx(db, "payme", params.get("id"))
        if not tx:
            raise _err(E_NO_TX)
        if tx["state"] == 2:
            return {"transaction": str(tx["id"]), "perform_time": tx["perform_time"], "state": 2}
        if tx["state"] != 1:
            raise _err(E_STATE)
        if _expire_if_needed(db, tx):
            db.commit()
            raise _err(E_STATE)
        p, _ = credit_payment(db, tx["subscriber_id"], tiyin_to_uzs(tx["amount_tiyin"]), "payme",
                              external_id="payme:" + str(params.get("id")), description="Оплата Payme")
        pt = now_ms()
        db.execute(text("UPDATE gateway_transactions SET state=2, perform_time=:t, payment_id=:p WHERE id=:i"),
                   {"t": pt, "p": p.id, "i": tx["id"]})
        return {"transaction": str(tx["id"]), "perform_time": pt, "state": 2, "_sub": tx["subscriber_id"]}
    if method == "CancelTransaction":
        tx = _load_tx(db, "payme", params.get("id"))
        if not tx:
            raise _err(E_NO_TX)
        if tx["state"] in (-1, -2):
            return {"transaction": str(tx["id"]), "cancel_time": tx["cancel_time"], "state": tx["state"]}
        reason = params.get("reason")
        ct = now_ms()
        if tx["state"] == 1:
            new = -1
        else:
            if tx["payment_id"]:
                reverse_payment(db, tx["payment_id"], "Отмена Payme, причина {}".format(reason))
            new = -2
        db.execute(text("UPDATE gateway_transactions SET state=:s, reason=:r, cancel_time=:t WHERE id=:i"),
                   {"s": new, "r": reason if isinstance(reason, int) else None, "t": ct, "i": tx["id"]})
        return {"transaction": str(tx["id"]), "cancel_time": ct, "state": new, "_sub": tx["subscriber_id"]}
    if method == "CheckTransaction":
        tx = _load_tx(db, "payme", params.get("id"), lock=False)
        if not tx:
            raise _err(E_NO_TX)
        return _tx_view(tx)
    if method == "GetStatement":
        f, t = params.get("from"), params.get("to")
        if not isinstance(f, int) or not isinstance(t, int):
            raise _err(E_STATE)
        rows = db.execute(text(
            "SELECT g.*, s.account_no FROM gateway_transactions g JOIN subscribers s ON s.id=g.subscriber_id "
            "WHERE g.provider='payme' AND g.create_time BETWEEN :f AND :t ORDER BY g.create_time"), {"f": f, "t": t}).mappings().all()
        out = []
        for r in rows:
            out.append({"id": r["external_id"], "time": r["create_time"], "amount": r["amount_tiyin"],
                        "account": {gw["account_field"]: account_value(db, r["subscriber_id"], gw.get("account_lookup") or "account_no")}, "create_time": r["create_time"],
                        "perform_time": r["perform_time"], "cancel_time": r["cancel_time"],
                        "transaction": str(r["id"]), "state": r["state"], "reason": r["reason"]})
        return {"transactions": out}
    raise PaymeError(-32601, "Метод не найден")


@router.post("/api/payme")
async def payme_endpoint(request: Request, db: Session = Depends(get_db)):
    def reply(rid, result=None, error=None):
        body = {"jsonrpc": "2.0", "id": rid}
        if error:
            body["error"] = error
        else:
            body["result"] = result
        return JSONResponse(body)

    try:
        req = await request.json()
    except Exception:
        return reply(None, error={"code": -32700, "message": "Parse error"})
    if not isinstance(req, dict):
        return reply(None, error={"code": -32600, "message": "Invalid request"})
    rid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
    gw = _gateway(db, "payme")
    user, pwd = basic_credentials(request.headers.get("authorization"))
    key = decrypt_secret(gw["secret_enc"]) if gw and gw.get("secret_enc") else ""
    ok = bool(gw and gw["enabled"] and key and user == (gw["login"] or "Paycom") and pwd is not None
              and secrets.compare_digest(pwd, key) and ip_allowed(gw["allowed_ips"], _client_ip(request)))
    if not ok:
        return reply(rid, error={"code": E_AUTH[0], "message": {"ru": E_AUTH[1], "uz": E_AUTH[1], "en": E_AUTH[1]}})
    if not isinstance(params, dict):
        return reply(rid, error={"code": -32600, "message": "Invalid params"})
    try:
        result = payme_dispatch(db, gw, method, params)
        sub = result.pop("_sub", None) if isinstance(result, dict) else None
        db.commit()
        if sub:
            _after_change(db, sub)
        return reply(rid, result=result)
    except PaymeError as e:
        db.rollback()
        err = {"code": e.code, "message": e.msg}
        if e.data is not None:
            err["data"] = e.data
        return reply(rid, error=err)
    except Exception:
        db.rollback()
        log.exception("payme %s failed", method)
        return reply(rid, error={"code": -32400, "message": {"ru": "Системная ошибка", "uz": "Tizim xatosi", "en": "System error"}})


# ---------------------------------------------------------------- Paynet UWS (JSON-RPC 2.0, Basic auth, amounts in tiyin)
# Codes follow the public UWS description as far as it is known to us; verify against the Paynet test protocol.
PN_OK, PN_CLIENT_NOT_FOUND, PN_BAD_AMOUNT, PN_EXISTS, PN_NOT_FOUND, PN_ALREADY_CANCELLED, PN_SYSTEM, PN_FORBIDDEN, PN_UNKNOWN = \
    0, 302, 413, 201, 203, 202, 102, 101, 103


def _pn_account(params, gw):
    fields = params.get("fields") or params.get("parameters") or {}
    if isinstance(fields, list):
        fields = {str(x.get("name") or x.get("paramName")): x.get("value", x.get("paramValue")) for x in fields if isinstance(x, dict)}
    if isinstance(fields, dict):
        return fields.get(gw["account_field"]) or fields.get("account") or fields.get("account_no")
    return None


def paynet_dispatch(db, gw, method, params):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if method == "GetInformation":
        sub = find_subscriber(db, _pn_account(params, gw), gw.get("account_lookup") or "account_no")
        if not sub:
            return {"status": PN_CLIENT_NOT_FOUND, "message": "Client not found", "timestamp": ts}
        return {"status": PN_OK, "message": "OK", "timestamp": ts,
                "fields": {"fio": sub.full_name, "account": sub.account_no, "balance": str(subscriber_balance(db, sub.id))}}
    if method == "PerformTransaction":
        tid = str(params.get("transactionId") or "")
        amount = params.get("amount")
        if not tid or len(tid) > 128:
            return {"status": PN_SYSTEM, "message": "transactionId required", "timestamp": ts}
        old = _load_tx(db, "paynet", tid)
        if old:
            return {"status": PN_EXISTS, "message": "Transaction already exists", "providerTrnId": old["id"], "timestamp": ts}
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            return {"status": PN_BAD_AMOUNT, "message": "Invalid amount", "timestamp": ts}
        uzs = tiyin_to_uzs(amount)
        if uzs < gw["min_amount"] or uzs > gw["max_amount"]:
            return {"status": PN_BAD_AMOUNT, "message": "Amount out of range", "timestamp": ts}
        sub = find_subscriber(db, _pn_account(params, gw), gw.get("account_lookup") or "account_no")
        if not sub:
            return {"status": PN_CLIENT_NOT_FOUND, "message": "Client not found", "timestamp": ts}
        t = now_ms()
        row = db.execute(text(
            "INSERT INTO gateway_transactions (provider,external_id,subscriber_id,amount_tiyin,state,create_time,perform_time) "
            "VALUES ('paynet',:e,:s,:a,2,:t,:t) ON CONFLICT (provider,external_id) DO NOTHING RETURNING id"),
            {"e": tid, "s": sub.id, "a": amount, "t": t}).first()
        if not row:
            return {"status": PN_EXISTS, "message": "Transaction already exists", "timestamp": ts}
        p, _ = credit_payment(db, sub.id, uzs, "paynet", external_id="paynet:" + tid, description="Оплата Paynet")
        db.execute(text("UPDATE gateway_transactions SET payment_id=:p WHERE id=:i"), {"p": p.id, "i": row[0]})
        return {"status": PN_OK, "message": "OK", "providerTrnId": row[0], "timestamp": ts, "_sub": sub.id}
    if method == "CheckTransaction":
        tx = _load_tx(db, "paynet", params.get("transactionId"), lock=False)
        if not tx:
            return {"status": PN_NOT_FOUND, "message": "Transaction not found", "timestamp": ts}
        return {"status": PN_OK, "message": "OK", "transactionState": 1 if tx["state"] == 2 else 2,
                "providerTrnId": tx["id"], "timestamp": ts}
    if method == "CancelTransaction":
        tx = _load_tx(db, "paynet", params.get("transactionId"))
        if not tx:
            return {"status": PN_NOT_FOUND, "message": "Transaction not found", "timestamp": ts}
        if tx["state"] == -2:
            return {"status": PN_ALREADY_CANCELLED, "message": "Already cancelled", "timestamp": ts}
        if tx["payment_id"]:
            reverse_payment(db, tx["payment_id"], "Отмена Paynet")
        db.execute(text("UPDATE gateway_transactions SET state=-2, cancel_time=:t WHERE id=:i"), {"t": now_ms(), "i": tx["id"]})
        return {"status": PN_OK, "message": "OK", "transactionState": 2, "timestamp": ts, "_sub": tx["subscriber_id"]}
    if method == "GetStatement":
        rows = db.execute(text(
            "SELECT g.*, s.account_no FROM gateway_transactions g JOIN subscribers s ON s.id=g.subscriber_id "
            "WHERE g.provider='paynet' AND g.create_time >= :f AND g.create_time <= :t ORDER BY g.create_time"),
            {"f": int(params.get("dateFromMs") or 0), "t": int(params.get("dateToMs") or now_ms())}).mappings().all()
        return {"status": PN_OK, "message": "OK", "timestamp": ts,
                "statements": [{"transactionId": r["external_id"], "amount": r["amount_tiyin"], "providerTrnId": r["id"],
                                "account": account_value(db, r["subscriber_id"], gw.get("account_lookup") or "account_no"), "state": r["state"], "time": r["create_time"]} for r in rows]}
    return {"status": PN_UNKNOWN, "message": "Unknown method", "timestamp": ts}


@router.post("/api/paynet")
async def paynet_endpoint(request: Request, db: Session = Depends(get_db)):
    def reply(rid, result):
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result})

    gw = _gateway(db, "paynet")
    user, pwd = basic_credentials(request.headers.get("authorization"))
    key = decrypt_secret(gw["secret_enc"]) if gw and gw.get("secret_enc") else ""
    try:
        req = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
    rid = req.get("id") if isinstance(req, dict) else None
    ok = bool(gw and gw["enabled"] and key and user and user == gw["login"] and pwd is not None
              and secrets.compare_digest(pwd, key) and ip_allowed(gw["allowed_ips"], _client_ip(request)))
    if not ok:
        return reply(rid, {"status": PN_FORBIDDEN, "message": "Insufficient privileges"})
    params = req.get("params") if isinstance(req.get("params"), dict) else {}
    try:
        result = paynet_dispatch(db, gw, req.get("method"), params)
        sub = result.pop("_sub", None)
        db.commit()
        if sub:
            _after_change(db, sub)
        return reply(rid, result)
    except Exception:
        db.rollback()
        log.exception("paynet %s failed", req.get("method"))
        return reply(rid, {"status": PN_SYSTEM, "message": "System error"})


# ---------------------------------------------------------------- web UI API
def _gw_public(g, request):
    base = "{}://{}".format(request.url.scheme, request.headers.get("host", ""))
    return {"provider": g["provider"], "enabled": g["enabled"], "merchant_id": g["merchant_id"], "login": g["login"],
            "has_secret": bool(g["secret_enc"]), "account_lookup": g.get("account_lookup", "account_no"), "sandbox": bool(g.get("sandbox", True)), "service_id": g["service_id"], "account_field": g["account_field"],
            "min_amount": str(g["min_amount"]), "max_amount": str(g["max_amount"]), "allowed_ips": g["allowed_ips"],
            "endpoint_path": "/api/" + g["provider"], "endpoint_hint": base + "/api/" + g["provider"]}


@router.get("/api/payment-settings")
def payment_settings(request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    gws = db.execute(text("SELECT * FROM payment_gateways ORDER BY provider")).mappings().all()
    methods = db.execute(text("SELECT code,title,enabled,sort_order FROM payment_methods ORDER BY sort_order,code")).mappings().all()
    return {"gateways": [_gw_public(dict(g), request) for g in gws], "methods": [dict(m) for m in methods]}


@router.put("/api/payment-settings/gateway/{provider}")
def save_gateway(provider: str, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    if provider not in ("payme", "paynet"):
        raise HTTPException(404, "Неизвестная платёжная система")
    sets, params = [], {"p": provider}
    for k, maxlen in (("merchant_id", 128), ("login", 96), ("service_id", 64), ("account_field", 40), ("allowed_ips", 2000)):
        if k in payload:
            v = str(payload[k] or "").strip()
            if len(v) > maxlen:
                raise HTTPException(400, "Слишком длинное значение: " + k)
            if k == "account_field" and (not v or not v.replace("_", "").isalnum()):
                raise HTTPException(400, "Имя поля счёта: латиница, цифры, _")
            if k == "allowed_ips":
                for part in v.replace("\n", ",").split(","):
                    if part.strip():
                        try:
                            ipaddress.ip_network(part.strip(), strict=False)
                        except ValueError:
                            raise HTTPException(400, "Неверный IP/подсеть: " + part.strip())
            sets.append("{}=:{}".format(k, k))
            params[k] = v
    for k in ("min_amount", "max_amount"):
        if k in payload:
            try:
                v = Decimal(str(payload[k]))
            except InvalidOperation:
                raise HTTPException(400, "Неверная сумма")
            if v < 0 or v > Decimal("1000000000"):
                raise HTTPException(400, "Сумма вне диапазона")
            sets.append("{}=:{}".format(k, k))
            params[k] = v
    if "account_lookup" in payload:
        if payload["account_lookup"] not in LOOKUPS:
            raise HTTPException(400, "Недопустимый способ идентификации абонента")
        sets.append("account_lookup=:account_lookup")
        params["account_lookup"] = payload["account_lookup"]
    if "sandbox" in payload:
        sets.append("sandbox=:sandbox")
        params["sandbox"] = bool(payload["sandbox"])
    secret = payload.get("secret")
    if secret:
        if len(str(secret)) < 8 or len(str(secret)) > 200:
            raise HTTPException(400, "Ключ/пароль: от 8 до 200 символов")
        sets.append("secret_enc=:sec")
        params["sec"] = encrypt_secret(str(secret))
    if "enabled" in payload:
        want = bool(payload["enabled"])
        g = _gateway(db, provider)
        if want and not (g["secret_enc"] or secret):
            raise HTTPException(400, "Сначала задайте ключ/пароль")
        sets.append("enabled=:enabled")
        params["enabled"] = want
    if sets:
        db.execute(text("UPDATE payment_gateways SET {}, updated_at=now() WHERE provider=:p".format(",".join(sets))), params)
        audit(db, request, user, "gateway_settings", "payment_gateway", provider, ",".join(k for k in payload if k != "secret") + (",secret" if secret else ""))
        db.commit()
    return {"ok": True}


@router.put("/api/payment-settings/methods/{code}")
def save_method(code: str, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    row = db.execute(text("SELECT 1 FROM payment_methods WHERE code=:c"), {"c": code}).first()
    if not row:
        raise HTTPException(404, "Способ не найден")
    db.execute(text("UPDATE payment_methods SET enabled=:e, title=COALESCE(:t,title) WHERE code=:c"),
               {"e": bool(payload.get("enabled", True)), "t": (str(payload["title"]).strip()[:80] or None) if payload.get("title") else None, "c": code})
    audit(db, request, user, "payment_method", "payment_method", code, str(payload.get("enabled")))
    db.commit()
    return {"ok": True}


@router.get("/api/payments/methods")
def list_methods(db: Session = Depends(get_db), user=Depends(current_user)):
    return [dict(r) for r in db.execute(text("SELECT code,title FROM payment_methods WHERE enabled ORDER BY sort_order,code")).mappings().all()]


@router.post("/api/payments/manual")
def manual_payment(payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    check_csrf(request)
    try:
        sid = int(payload.get("subscriber_id"))
        amount = Decimal(str(payload.get("amount")))
    except (TypeError, ValueError, InvalidOperation):
        raise HTTPException(400, "Неверные данные")
    if amount <= 0 or amount > Decimal("1000000000"):
        raise HTTPException(400, "Сумма вне диапазона")
    m = db.execute(text("SELECT 1 FROM payment_methods WHERE code=:c AND enabled"), {"c": payload.get("method")}).first()
    if not m:
        raise HTTPException(400, "Способ оплаты не включён")
    ref = str(payload.get("reference") or "").strip()[:120] or None
    try:
        p, _ = credit_payment(db, sid, amount, payload["method"], description=(payload.get("description") or None),
                              cashier_id=user.id, reference=ref)
    except LookupError:
        raise HTTPException(404, "Абонент не найден")
    paid_on = str(payload.get("paid_on") or "").strip()[:10]
    if paid_on:
        try:
            d = date.fromisoformat(paid_on)
        except ValueError:
            raise HTTPException(400, "Неверная дата оплаты")
        if d > date.today():
            raise HTTPException(400, "Дата оплаты не может быть в будущем")
        if d < date.today():
            stamp = datetime(d.year, d.month, d.day, 12, 0, tzinfo=timezone.utc)
            db.execute(text("UPDATE payments SET created_at=:t WHERE id=:i"), {"t": stamp, "i": p.id})
            db.execute(text("UPDATE ledger_entries SET created_at=:t WHERE source_type='payment' AND source_id=:i"), {"t": stamp, "i": str(p.id)})
    audit(db, request, user, "payment_received", "payment", p.id, "{} UZS, {}{}".format(money(amount), payload["method"], ", дата " + paid_on if paid_on else ""))
    db.commit()
    _after_change(db, sid)
    return {"ok": True, "payment_id": p.id, "receipt_no": p.receipt_no, "balance": money(subscriber_balance(db, sid))}


@router.post("/api/payments/{payment_id}/cancel")
def cancel_payment(payment_id: int, payload: dict, request: Request, db: Session = Depends(get_db), user=Depends(require_admin)):
    check_csrf(request)
    reason = str(payload.get("reason") or "").strip()
    if len(reason) < 3:
        raise HTTPException(400, "Укажите причину отмены")
    p = db.query(Payment).filter(Payment.id == payment_id).first()
    if not p:
        raise HTTPException(404, "Платёж не найден")
    if p.status == "cancelled":
        raise HTTPException(409, "Платёж уже отменён")
    if p.method in ("payme", "paynet"):
        raise HTTPException(409, "Онлайн-платежи отменяются только через платёжную систему")
    sid = p.subscriber_id
    reverse_payment(db, payment_id, reason, user.id)
    audit(db, request, user, "payment_cancelled", "payment", payment_id, reason)
    db.commit()
    _after_change(db, sid)
    return {"ok": True, "balance": money(subscriber_balance(db, sid))}


@router.get("/api/payments/{payment_id}/receipt", response_class=HTMLResponse)
def receipt(payment_id: int, db: Session = Depends(get_db), user=Depends(current_user)):
    r = db.execute(text(
        "SELECT p.*, s.full_name, s.account_no, m.title AS method_title FROM payments p JOIN subscribers s ON s.id=p.subscriber_id "
        "LEFT JOIN payment_methods m ON m.code=p.method WHERE p.id=:i"), {"i": payment_id}).mappings().first()
    if not r:
        raise HTTPException(404, "Платёж не найден")
    e = lambda v: html.escape(str(v if v is not None else ""))
    dt = r["created_at"].strftime("%d.%m.%Y %H:%M") if r["created_at"] else ""
    st = "ОТМЕНЁН" if r["status"] == "cancelled" else ""
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Квитанция {no}</title><style>body{{font:14px sans-serif;max-width:340px;margin:20px auto}}"
        "td{{padding:3px 0}}h3{{text-align:center}}.c{{color:#b00;text-align:center;font-weight:700}}</style>"
        "<h3>Квитанция {no}</h3><div class=c>{st}</div><table width=100%>"
        "<tr><td>Дата</td><td align=right>{dt}</td></tr><tr><td>Абонент</td><td align=right>{fn}</td></tr>"
        "<tr><td>Лицевой счёт</td><td align=right>{acc}</td></tr><tr><td>Способ</td><td align=right>{me}</td></tr>"
        "<tr><td><b>Сумма</b></td><td align=right><b>{am} UZS</b></td></tr></table>"
        "<p><button onclick=window.print()>Печать</button></p>".format(
            no=e(r["receipt_no"]), st=st, dt=e(dt), fn=e(r["full_name"]), acc=e(r["account_no"]),
            me=e(r["method_title"] or r["method"]), am=e(money(r["amount"]))))


@router.get("/api/payment-settings/transactions")
def gateway_transactions(limit: int = 100, db: Session = Depends(get_db), user=Depends(require_admin)):
    rows = db.execute(text(
        "SELECT g.provider,g.external_id,g.state,g.amount_tiyin,g.create_time,s.account_no,s.full_name,g.payment_id "
        "FROM gateway_transactions g JOIN subscribers s ON s.id=g.subscriber_id ORDER BY g.id DESC LIMIT :l"),
        {"l": max(1, min(limit, 300))}).mappings().all()
    return [{**dict(r), "amount": str(tiyin_to_uzs(r["amount_tiyin"]))} for r in rows]
