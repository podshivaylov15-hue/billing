"""Pure tests for 0.10.0: даты оплаты/отключения, корректировка баланса, история сессий, автоподстановка IP. Run: python3 -I tests/test_dates.py"""
import os, sys, types, unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def stub(name, **a):
    m = types.ModuleType(name); m.__dict__.update(a); sys.modules[name] = m


class _R:
    def __init__(self, *a, **k): pass
    def __getattr__(self, n): return lambda *a, **k: (lambda f: f)


stub("fastapi", APIRouter=_R, Depends=lambda x=None: x, HTTPException=Exception, Request=object)
stub("sqlalchemy", text=lambda s: s)
stub("sqlalchemy.orm", Session=object)
stub("app.database", get_db=None)
stub("app.main", current_user=None, check_csrf=None, audit=None, money=lambda v: str(v), subscriber_balance=None)
stub("app.models", LedgerEntry=object, Service=object)
stub("app.secrets_util", decrypt_secret=lambda t: t, encrypt_secret=lambda t: t)
import app.radius_logic as L
import app.router_push as P
import app.ops2_api as O

D = Decimal
T = date(2026, 12, 10)


def st(bal, **kw):
    return L.decide_state("active", "active", D(bal), True, D(0), today=T, **kw)


class States(unittest.TestCase):
    def test_debt_blocks(self):
        self.assertEqual(st("-1"), L.BLOCKED)

    def test_pay_due_grace_inclusive(self):
        self.assertEqual(st("-5000", pay_due_on=T), L.ACTIVE)
        self.assertEqual(st("-5000", pay_due_on=T + timedelta(days=3)), L.ACTIVE)
        self.assertEqual(st("-5000", pay_due_on=T - timedelta(days=1)), L.BLOCKED)

    def test_disconnect_date_overrides(self):
        self.assertEqual(st("999999", disconnect_on=T), L.BLOCKED)
        self.assertEqual(st("999999", disconnect_on=T + timedelta(days=1)), L.ACTIVE)
        self.assertEqual(st("999999", disconnect_on=T, never_disconnect=True), L.BLOCKED)

    def test_disconnect_beats_grace(self):
        self.assertEqual(st("-1", pay_due_on=T + timedelta(days=5), disconnect_on=T), L.BLOCKED)

    def test_rejected_first(self):
        self.assertEqual(L.decide_state("suspended", "active", D(5), True, D(0), today=T, disconnect_on=T), L.REJECTED)


class Adjust(unittest.TestCase):
    def test_modes(self):
        self.assertEqual(O.adjust_delta("add", 100, 50), ("credit", D(50)))
        self.assertEqual(O.adjust_delta("sub", 100, 50), ("debit", D(50)))
        self.assertEqual(O.adjust_delta("set", -300, 0), ("credit", D(300)))
        self.assertEqual(O.adjust_delta("set", 500, 120), ("debit", D(380)))
        self.assertIsNone(O.adjust_delta("set", 5, 5))
        self.assertIsNone(O.adjust_delta("add", 5, 0))


class Tracker(unittest.TestCase):
    now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

    def test_new_session_opens_with_uptime(self):
        c, t, o = P.plan_session_track({}, {"a": {"address": "1.1.1.1", "uptime": 600}}, self.now)
        self.assertEqual((c, t, o), ([], [], [("a", self.now - timedelta(seconds=600))]))

    def test_ended_session_closes(self):
        c, t, o = P.plan_session_track({"a": {"id": 1, "started_at": self.now - timedelta(hours=1)}}, {}, self.now)
        self.assertEqual(c, [(1, self.now)]); self.assertEqual(o, [])

    def test_same_session_touches(self):
        started = self.now - timedelta(seconds=3600)
        c, t, o = P.plan_session_track({"a": {"id": 1, "started_at": started}}, {"a": {"address": "2.2.2.2", "uptime": 3610}}, self.now)
        self.assertEqual((c, t, o), ([], [(1, "2.2.2.2")], []))

    def test_reconnect_between_ticks(self):
        started = self.now - timedelta(hours=5)
        c, t, o = P.plan_session_track({"a": {"id": 1, "started_at": started}}, {"a": {"address": "x", "uptime": 30}}, self.now)
        self.assertEqual(len(c), 1); self.assertEqual(len(o), 1); self.assertEqual(t, [])


class AutoIp(unittest.TestCase):
    pools = [{"id": 1, "network_cidr": "172.31.10.0/24", "start_ip": "172.31.10.10", "end_ip": "172.31.10.12", "gateway": "172.31.10.1"},
             {"id": 2, "network_cidr": "172.31.20.0/24", "start_ip": "172.31.20.10", "end_ip": "172.31.20.11", "gateway": "172.31.20.1"}]

    def test_first_free(self):
        self.assertEqual(O.pick_free_ip(self.pools, ["172.31.10.10"]), "172.31.10.11")

    def test_next_pool_when_full(self):
        self.assertEqual(O.pick_free_ip(self.pools, ["172.31.10.10", "172.31.10.11", "172.31.10.12"]), "172.31.20.10")

    def test_chosen_pool_and_none(self):
        self.assertEqual(O.pick_free_ip(self.pools, [], pool_id=2), "172.31.20.10")
        self.assertIsNone(O.pick_free_ip(self.pools, ["172.31.20.10", "172.31.20.11"], pool_id=2))


if __name__ == "__main__":
    unittest.main()
