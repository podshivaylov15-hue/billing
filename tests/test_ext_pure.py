"""Pure-logic tests for 0.5.0 (per-subscriber exceptions, card numbers, template rendering).
Run: python3 -I tests/test_ext_pure.py"""
import os, sys, types, unittest
from datetime import date
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def stub(name, **a):
    m = types.ModuleType(name); m.__dict__.update(a); sys.modules[name] = m


class _R:
    def __init__(self, *a, **k): pass
    def _d(self, *a, **k): return lambda f: f
    get = post = put = delete = _d


stub("fastapi", APIRouter=_R, Depends=lambda x=None: None, HTTPException=Exception, Request=object)
stub("fastapi.responses", HTMLResponse=object, FileResponse=object)
stub("sqlalchemy", text=lambda s: s)
stub("sqlalchemy.orm", Session=object)
stub("app.database", get_db=None)
stub("app.main", current_user=None, require_admin=None, check_csrf=None, audit=None, subscriber_balance=None, money=str)
stub("app.models", Service=object, Tariff=object, LedgerEntry=object)
import app.radius_logic as L
import app.ext_api as X

T = date(2026, 12, 2)


class T1(unittest.TestCase):
    def test_never_disconnect(self):
        self.assertEqual(L.decide_state("active", "active", Decimal(-5000), True, Decimal(1000)), L.BLOCKED)
        self.assertEqual(L.decide_state("active", "active", Decimal(-5000), True, Decimal(1000), never_disconnect=True), L.ACTIVE)

    def test_unlimited_until(self):
        f = lambda until: L.decide_state("active", "active", Decimal(-5000), True, Decimal(1000), unlimited_until=until, today=T)
        self.assertEqual(f(date(2026, 12, 2)), L.ACTIVE)
        self.assertEqual(f(date(2026, 12, 1)), L.BLOCKED)

    def test_own_threshold(self):
        f = lambda thr: L.decide_state("active", "active", Decimal(-5000), True, Decimal(1000), threshold_override=thr)
        self.assertEqual(f(Decimal(10000)), L.ACTIVE)
        self.assertEqual(f(Decimal(0)), L.BLOCKED)

    def test_suspended_wins(self):
        self.assertEqual(L.decide_state("suspended", "active", Decimal(0), True, Decimal(0), never_disconnect=True), L.REJECTED)

    def test_card_numbers(self):
        n = X.card_numbers(Decimal(15000), Decimal(90000), 30, Decimal(0), today=T)
        self.assertEqual(n["cycle_amount"], Decimal("90000.00"))
        self.assertEqual(n["enough_until"], date(2026, 12, 7))
        self.assertEqual(n["recommended"], Decimal(75000))
        n = X.card_numbers(Decimal(-1000), Decimal(90000), 30, Decimal(10), today=T)
        self.assertEqual(n["cycle_amount"], Decimal("81000.00"))
        self.assertEqual(n["enough_until"], T)
        self.assertEqual(n["recommended"], Decimal(82000))
        self.assertEqual(X.card_numbers(Decimal(200000), Decimal(90000), 30, Decimal(0), today=T)["recommended"], Decimal(0))

    def test_nas_validators(self):
        self.assertTrue(X._valid_ip("146.158.15.1"))
        self.assertFalse(X._valid_ip("146.158.15.256"))
        self.assertFalse(X._valid_ip("a.b.c.d"))
        for ok in ("abcdefgh", "5e5eecb6a7a44f8228370e505030a2a7", "Ab1.:/-_~!@%^*+="):
            self.assertTrue(X.SECRET_RE.match(ok), ok)
        for bad in ("short", "has space1", 'quo"te1234', "dol$lar123", "back\\slash1", "x" * 129):
            self.assertFalse(X.SECRET_RE.match(bad), bad)

    def test_template_escapes(self):
        out = X.render_template("Привет {full_name}\n{x}", {"full_name": "<b>A</b>", "x": "1"})
        self.assertIn("&lt;b&gt;A&lt;/b&gt;", out)
        self.assertIn("<br>", out)
        self.assertNotIn("<b>", out)


if __name__ == "__main__":
    unittest.main()
