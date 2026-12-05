"""Pure tests for 0.11.0 DNS-подмена. Run: python3 -I tests/test_dnsstub.py"""
import os, socket, struct, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app import dnsstub as D

NETS = []
WH = ["payme.uz", "paynet.uz"]


def ans(name, qtype=1, ip="172.31.10.251", fwd=lambda d: None):
    return D.answer(D.build_query(name, qtype), ip, NETS, WH, "146.158.15.254", fwd)


class T(unittest.TestCase):
    def test_parse(self):
        q = D.parse_question(D.build_query("Captive.Apple.com"))
        self.assertEqual((q["name"], q["qtype"]), ("captive.apple.com", 1))
        self.assertIsNone(D.parse_question(b"\x00" * 5))

    def test_a_points_to_stub(self):
        r = ans("connectivitycheck.gstatic.com")
        self.assertEqual(struct.unpack("!H", r[6:8])[0], 1)                       # ancount
        self.assertEqual(socket.inet_ntoa(r[-4:]), "146.158.15.254")
        self.assertEqual(r[:2], b"\x12\x34")                                      # id preserved
        self.assertTrue(r[2] & 0x80)                                              # QR

    def test_aaaa_nodata(self):
        r = ans("google.com", 28)
        self.assertEqual(struct.unpack("!H", r[6:8])[0], 0); self.assertEqual(r[3] & 0xF, 0)

    def test_whitelist_forward_and_subdomain(self):
        sent = []
        fw = lambda d: sent.append(d) or b"UPSTREAM"
        self.assertEqual(ans("checkout.payme.uz", fwd=fw), b"UPSTREAM")
        self.assertEqual(ans("payme.uz", fwd=fw), b"UPSTREAM")
        self.assertEqual(len(sent), 2)
        self.assertNotEqual(ans("notpayme.uz", fwd=fw), b"UPSTREAM")

    def test_upstream_down_gives_nodata(self):
        r = ans("payme.uz")
        self.assertEqual(struct.unpack("!H", r[6:8])[0], 0)

    def test_outsiders_refused(self):
        r = ans("google.com", ip="8.8.4.4")
        self.assertEqual(r[3] & 0xF, 5)

    def test_whitelist_parse(self):
        good, bad = D.parse_whitelist("payme.uz\n*.Paynet.uz, bad_name\nPAYME.uz")
        self.assertEqual(good, ["payme.uz", "paynet.uz"]); self.assertEqual(bad, ["bad_name"])


if __name__ == "__main__":
    unittest.main()
