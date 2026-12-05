"""Pure-logic tests for app/payments_gateway.py. Heavy dependencies (fastapi, sqlalchemy, app.main) are stubbed.
Run: python3 -I tests/test_payments_pure.py"""
import base64, os, sys, types, unittest
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def stub(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m


class _R:
    def __init__(self, *a, **k): pass
    def get(self, *a, **k): return lambda f: f
    post = put = get


stub("fastapi", APIRouter=_R, Depends=lambda x=None: None, HTTPException=Exception, Request=object)
stub("fastapi.responses", HTMLResponse=object, JSONResponse=object)
stub("sqlalchemy", text=lambda s: s)
stub("sqlalchemy.orm", Session=object)
stub("app.database", get_db=None)
stub("app.main", current_user=None, require_admin=None, check_csrf=None, audit=None, subscriber_balance=None, money=str)
stub("app.models", Subscriber=object, Service=object, Payment=object, LedgerEntry=object)
stub("app.secrets_util", encrypt_secret=lambda x: x, decrypt_secret=lambda x: x)
import app.payments_gateway as G


class T(unittest.TestCase):
    def test_basic(self):
        h = "Basic " + base64.b64encode(b"Paycom:s3cr:et").decode()
        self.assertEqual(G.basic_credentials(h), ("Paycom", "s3cr:et"))
        self.assertEqual(G.basic_credentials(None), (None, None))
        self.assertEqual(G.basic_credentials("Bearer x"), (None, None))
        self.assertEqual(G.basic_credentials("Basic !!!"), (None, None))

    def test_ip(self):
        self.assertTrue(G.ip_allowed("", "1.2.3.4"))
        self.assertTrue(G.ip_allowed("213.230.106.112/28, 213.230.65.80/28", "213.230.106.120"))
        self.assertFalse(G.ip_allowed("213.230.106.112/28", "213.230.106.200"))
        self.assertFalse(G.ip_allowed("10.0.0.0/8", "garbage"))

    def test_tiyin(self):
        self.assertEqual(G.tiyin_to_uzs(1050000), Decimal("10500.00"))
        self.assertEqual(G.tiyin_to_uzs(1), Decimal("0.01"))

    def test_pn_account(self):
        gw = {"account_field": "account_no"}
        self.assertEqual(G._pn_account({"fields": {"account_no": "A1"}}, gw), "A1")
        self.assertEqual(G._pn_account({"parameters": [{"name": "account_no", "value": "A2"}]}, gw), "A2")
        self.assertIsNone(G._pn_account({}, gw))


if __name__ == "__main__":
    unittest.main()
