import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import ippool as P


class T(unittest.TestCase):
    def test_range(self):
        self.assertEqual(P.free_ips("172.31.10.0/24", None, None, "172.31.10.1", ["172.31.10.2"], 2), ["172.31.10.3", "172.31.10.4"])
        self.assertEqual(P.usage("172.31.10.0/24", None, None, "172.31.10.1", ["172.31.10.2", "10.0.0.1"]), {"total": 253, "used": 1, "free": 252})

    def test_custom_range_and_full(self):
        self.assertEqual(P.free_ips("10.0.0.0/24", "10.0.0.10", "10.0.0.11", None, ["10.0.0.10", "10.0.0.11"], 1), [])
        self.assertEqual(P.usage("10.0.0.0/24", "10.0.0.10", "10.0.0.11", None, [])["total"], 2)

    def test_validate(self):
        self.assertIsNone(P.validate_pool("10.0.0.0/24", "10.0.0.5", "10.0.0.9", "10.0.0.1", "8.8.8.8", ""))
        self.assertIn("пуст", P.validate_pool("10.0.0.0/24", "10.0.0.9", "10.0.0.5", None, None, None))
        self.assertIn("Неверный", P.validate_pool("bad", None, None, None, None, None))


if __name__ == "__main__":
    unittest.main()
