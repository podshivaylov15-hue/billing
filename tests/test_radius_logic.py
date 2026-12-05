import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import radius_logic as L

BURST = dict(enabled=True, download_burst_limit_mbps=40, download_burst_threshold_mbps=15,
             download_burst_time_seconds=10, upload_burst_limit_mbps=20,
             upload_burst_threshold_mbps=8, upload_burst_time_seconds=10)


class T(unittest.TestCase):
    def test_rate(self):
        self.assertEqual(L.rate_limit(20, 10), "10M/20M")
        self.assertEqual(L.rate_limit(20, 10, BURST), "10M/20M 20M/40M 8M/15M 10/10")
        self.assertEqual(L.rate_limit(20, 10, dict(enabled=False)), "10M/20M")
        with self.assertRaises(ValueError):
            L.rate_limit(0, 10)
        with self.assertRaises(ValueError):
            L.rate_limit(20, 10, dict(BURST, download_burst_time_seconds=0))

    def test_schedule(self):
        P = [dict(start_time="00:00", end_time="08:00", download_mbps=40, upload_mbps=40),
             dict(start_time="08:00", end_time="24:00", download_mbps=20, upload_mbps=20)]
        self.assertEqual(L.pick_period(P, 0)["download_mbps"], 40)
        self.assertEqual(L.pick_period(P, 479)["download_mbps"], 40)
        self.assertEqual(L.pick_period(P, 480)["download_mbps"], 20)
        self.assertEqual(L.pick_period(P, 1439)["download_mbps"], 20)
        P[1]["end_time"] = "00:00"
        self.assertEqual(L.pick_period(P, 1300)["download_mbps"], 20)
        self.assertIsNone(L.pick_period([], 5))

    def test_state(self):
        d = L.decide_state
        self.assertEqual(d("active", "active", 100, True, 0), L.ACTIVE)
        self.assertEqual(d("active", "active", -1, True, 0), L.BLOCKED)
        self.assertEqual(d("active", "active", -1, False, 0), L.ACTIVE)
        self.assertEqual(d("active", "active", -10000, True, 10000), L.ACTIVE)
        self.assertEqual(d("active", "active", -10001, True, 10000), L.BLOCKED)
        for s in ("suspended", "closed"):
            self.assertEqual(d(s, "active", 999, False, 0), L.REJECTED)
        self.assertEqual(d("active", "suspended", 999, False, 0), L.REJECTED)

    def test_desired(self):
        a = L.build_desired("pw", "10.0.0.5", "5M/10M", L.ACTIVE, "address_list", "debtors")
        self.assertEqual(a["check"], {("Cleartext-Password", ":=", "pw")})
        self.assertEqual(a["reply"], {("Framed-IP-Address", "=", "10.0.0.5"), ("Mikrotik-Rate-Limit", "=", "5M/10M")})
        b = L.build_desired("pw", "10.0.0.5", "5M/10M", L.BLOCKED, "address_list", "debtors")
        self.assertIn(("Mikrotik-Address-List", "=", "debtors"), b["reply"])
        for st, mode in ((L.BLOCKED, "reject"), (L.REJECTED, "address_list")):
            r = L.build_desired("pw", "10.0.0.5", "5M/10M", st, mode, "debtors")
            self.assertEqual((r["check"], r["reply"]), ({("Auth-Type", ":=", "Reject")}, set()))
        n = L.build_desired("pw", None, "5M/10M", L.ACTIVE, "address_list", "debtors")
        self.assertFalse([x for x in n["reply"] if x[0] == "Framed-IP-Address"])

    def test_classify(self):
        pw = lambda p: {("Cleartext-Password", ":=", p)}
        base = {("Framed-IP-Address", "=", "1.1.1.1"), ("Mikrotik-Rate-Limit", "=", "5M/5M")}
        c = L.classify_change
        self.assertEqual(c(pw("a"), base, pw("b"), base), "none")
        self.assertEqual(c(pw("a"), base, pw("a"), {("Framed-IP-Address", "=", "1.1.1.1"), ("Mikrotik-Rate-Limit", "=", "9M/9M")}), "rate")
        self.assertEqual(c(pw("a"), base, pw("a"), {("Framed-IP-Address", "=", "2.2.2.2"), ("Mikrotik-Rate-Limit", "=", "5M/5M")}), "full")
        self.assertEqual(c(pw("a"), base, pw("a"), base | {("Mikrotik-Address-List", "=", "debtors")}), "full")
        rej = {("Auth-Type", ":=", "Reject")}
        self.assertEqual(c(pw("a"), base, rej, set()), "full")
        self.assertEqual(c(rej, set(), pw("a"), base), "full")

    def test_validation(self):
        self.assertTrue(L.valid_username("user_01.a-b@x"))
        for bad in ("", 'a"b', "a b", "a\nb", "x" * 65, None):
            self.assertFalse(L.valid_username(bad))
        self.assertTrue(L.valid_ipv4("10.1.2.3"))
        for bad in ("", "10.1.2", "::1", "abc"):
            self.assertFalse(L.valid_ipv4(bad))
        self.assertTrue(L.valid_session_id("81a00012"))
        self.assertFalse(L.valid_session_id('x"; rm'))


class TestAllowList(unittest.TestCase):
    def test_allow_list_only_for_active(self):
        a = L.build_desired("pw", "10.0.0.5", "5M/10M", L.ACTIVE, "address_list", "debtors", "crb_auth_list")
        self.assertIn(("Mikrotik-Address-List", "=", "crb_auth_list"), a["reply"])
        b = L.build_desired("pw", "10.0.0.5", "5M/10M", L.BLOCKED, "address_list", "debtors", "crb_auth_list")
        self.assertIn(("Mikrotik-Address-List", "=", "debtors"), b["reply"])
        self.assertNotIn(("Mikrotik-Address-List", "=", "crb_auth_list"), b["reply"])
        c = L.build_desired("pw", "10.0.0.5", "5M/10M", L.REJECTED, "address_list", "debtors", "crb_auth_list")
        self.assertEqual(c["reply"], set())
        d = L.build_desired("pw", "10.0.0.5", "5M/10M", L.ACTIVE, "address_list", "debtors")
        self.assertFalse([r for r in d["reply"] if r[0] == "Mikrotik-Address-List"])


if __name__ == "__main__":
    unittest.main()
