"""Pure tests for 0.9.0: передача на MikroTik, предоплата. Run: python3 -I tests/test_push.py"""
import os, sys, types, unittest
from datetime import date
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def stub(name, **a):
    m = types.ModuleType(name); m.__dict__.update(a); sys.modules[name] = m


stub("sqlalchemy", text=lambda s: s)
stub("app.models", Service=object, Tariff=object, LedgerEntry=object)
stub("app.secrets_util", decrypt_secret=lambda t: t, encrypt_secret=lambda t: t)
import app.router_push as P
import app.billing_engine as B
import app.radius_logic as L

D = Decimal
E = lambda i, lst, dyn=False, c="": {"id": i, "list": lst, "address": "172.31.10.251", "comment": c, "dynamic": dyn}


class Plan(unittest.TestCase):
    def test_active_adds_to_allow(self):
        self.assertEqual(P.plan_ops(L.ACTIVE, "1.1.1.1", "u", "crb_auth_list", "debtors", []), [("add", "crb_auth_list", "1.1.1.1", "ISPB:u")])

    def test_active_removes_static_debtor_keeps_allow(self):
        ops = P.plan_ops(L.ACTIVE, "1.1.1.1", "u", "crb_auth_list", "debtors", [E("*1", "crb_auth_list"), E("*2", "debtors"), E("*3", "debtors", dyn=True)])
        self.assertEqual(ops, [("remove", "*2")])

    def test_blocked(self):
        ops = P.plan_ops(L.BLOCKED, "1.1.1.1", "u", "crb_auth_list", "debtors", [E("*1", "crb_auth_list"), E("*9", "crb_auth_list", dyn=True)])
        self.assertEqual(ops, [("remove", "*1"), ("add", "debtors", "1.1.1.1", "ISPB:u")])
        self.assertEqual(P.plan_ops(L.BLOCKED, "1.1.1.1", "u", "crb_auth_list", "debtors", [E("*2", "debtors")]), [])

    def test_rejected_cleans_both(self):
        ops = P.plan_ops(L.REJECTED, "1.1.1.1", "u", "crb_auth_list", "debtors", [E("*1", "crb_auth_list"), E("*2", "debtors")])
        self.assertEqual(ops, [("remove", "*1"), ("remove", "*2")])

    def test_empty_allow_list_does_nothing(self):
        self.assertEqual(P.plan_ops(L.ACTIVE, "1.1.1.1", "u", "", "debtors", []), [])

    def test_needs_kick(self):
        self.assertTrue(P.needs_kick(L.ACTIVE, [E("*1", "debtors", dyn=True)], "crb_auth_list", "debtors"))
        self.assertTrue(P.needs_kick(L.BLOCKED, [E("*1", "crb_auth_list", dyn=True)], "crb_auth_list", "debtors"))
        self.assertFalse(P.needs_kick(L.ACTIVE, [E("*1", "crb_auth_list", dyn=True)], "crb_auth_list", "debtors"))

    def test_uptime_and_norm(self):
        self.assertEqual(P.parse_uptime("1d2h3m4s"), 93784)
        self.assertEqual(P.parse_uptime("2w"), 1209600)
        self.assertEqual(P.parse_uptime(None), 0)
        self.assertTrue(P._norm({".id": "*5", "list": "x", "dynamic": "true"})["dynamic"])


class Prepaid(unittest.TestCase):
    def test_can_start(self):
        self.assertTrue(B.can_start_prepaid(D(115000), D(115000)))
        self.assertFalse(B.can_start_prepaid(D(0), D(115000)))
        self.assertFalse(B.can_start_prepaid(D(-5), D(100)))
        self.assertTrue(B.can_start_prepaid(D(0), D(0)))

    def test_period_starts_today(self):
        p = B.plan_periods("prepaid", True, 115000, date(2026, 12, 1), date(2026, 12, 20), 30)
        self.assertEqual(p, [(date(2026, 12, 20), date(2027, 1, 19), D("115000.00"))])
        self.assertEqual(B.plan_periods("prepaid", True, 115000, date(2027, 1, 5), date(2026, 12, 20), 30), [])

    def test_prepaid_discount(self):
        p = B.plan_periods("prepaid", True, 100000, date(2026, 12, 2), date(2026, 12, 2), 30, discount=D(10))
        self.assertEqual(p[0][2], D("90000.00"))

    def test_awaiting_blocks(self):
        args = ("active", "active", D(0), True, D(0))
        self.assertEqual(L.decide_state(*args, awaiting_payment=True), L.BLOCKED)
        self.assertEqual(L.decide_state(*args, awaiting_payment=False), L.ACTIVE)
        self.assertEqual(L.decide_state(*args, awaiting_payment=True, never_disconnect=True), L.ACTIVE)
        self.assertEqual(L.decide_state("active", "active", D(0), False, D(0), awaiting_payment=True), L.ACTIVE)
        self.assertEqual(L.decide_state("active", "frozen", D(0), True, D(0), awaiting_payment=True), L.REJECTED)

    def test_negative_balance_blocks(self):
        self.assertEqual(L.decide_state("active", "active", D(-115000), True, D(0)), L.BLOCKED)
        self.assertEqual(L.decide_state("active", "active", D(-1), True, D(1000)), L.ACTIVE)


if __name__ == "__main__":
    unittest.main()
