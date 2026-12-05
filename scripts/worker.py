#!/usr/bin/env python3
"""Background worker: daily billing cycle + RADIUS synchronisation. Single instance (advisory lock).
All automation is OFF until switched on in the web UI (RADIUS / Автоматика)."""
import logging
import os
import signal
import sys
import time
from datetime import date, datetime

from sqlalchemy import text

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app.database import engine, SessionLocal  # noqa: E402
from app import radius_sync  # noqa: E402
from app.billing_engine import run_cycle_charges, unfreeze_due  # noqa: E402

INTERVAL = max(15, int(os.getenv("WORKER_INTERVAL", "60")))
LOCK_KEY = 727301
CHARGE_RETRY_SECONDS = 900
log = logging.getLogger("ispbilling.worker")
_stop = False
_last_charge_attempt = 0.0
_last_housekeeping = None


def _handle_signal(signum, frame):
    global _stop
    _stop = True


def auto_charge(db, settings):
    global _last_charge_attempt
    today = date.today()
    if not settings["auto_charge_enabled"] or settings["last_charge_date"] == today:
        return
    if datetime.now().hour < settings["auto_charge_hour"] or time.time() - _last_charge_attempt < CHARGE_RETRY_SECONDS:
        return
    _last_charge_attempt = time.time()
    try:
        result = run_cycle_charges(db, today=today, actor_id=None)
        db.execute(text("INSERT INTO audit_log(actor, action, object_type, object_id, details) VALUES ('worker','billing_cycle_run','billing',:d,:t)"),
                   {"d": today.isoformat(), "t": "Авто: начислено {} периодов на {} UZS".format(result["charged_services"], result["total"])})
        db.execute(text("UPDATE radius_settings SET last_charge_date = :d WHERE id = 1"), {"d": today})
        radius_sync.log_event(db, "charge", "Автоначисление: {} периодов, {} UZS".format(result["charged_services"], result["total"]))
        db.commit()
    except Exception as exc:
        db.rollback()
        log.exception("auto charge failed")
        radius_sync.log_event(db, "charge", "Автоначисление не выполнено: {}".format(str(exc)[:300]), "error")
        db.commit()


def housekeeping(db):
    global _last_housekeeping
    if _last_housekeeping != date.today():
        db.execute(text("DELETE FROM automation_log WHERE created_at < now() - interval '90 days'"))
        db.execute(text("DELETE FROM session_history WHERE started_at < now() - interval '400 days'"))
        db.commit()
        _last_housekeeping = date.today()


def tick():
    db = SessionLocal()
    try:
        settings = radius_sync.load_settings(db)
        db.execute(text("UPDATE radius_settings SET worker_heartbeat = now() WHERE id = 1"))
        db.commit()
        auto_charge(db, settings)
        woken = unfreeze_due(db)
        if woken:
            radius_sync.log_event(db, "freeze", "Автоматически разморожено услуг: {}".format(len(woken)))
        db.commit()
        if settings["radius_enabled"] or settings.get("push_enabled"):
            radius_sync.enforce_all(db, source="worker")
        try:
            from app import router_push
            router_push.track_sessions(db)
        except Exception:
            db.rollback()
            log.exception("session tracking failed (non-fatal)")
        housekeeping(db)
    except radius_sync.RadiusNotReady as exc:
        db.rollback()
        log.warning("not ready: %s", exc)
    except Exception:
        db.rollback()
        log.exception("worker tick failed")
    finally:
        db.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    lock_conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    if not lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}).scalar():
        log.error("Another worker instance holds the lock; exiting")
        return 0
    log.info("worker started, interval %ss", INTERVAL)
    while not _stop:
        try:
            lock_conn.execute(text("SELECT 1"))
        except Exception:
            log.error("lock connection lost; exiting for restart")
            return 1
        tick()
        for _ in range(INTERVAL):
            if _stop:
                break
            time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
