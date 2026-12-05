"""Pure tests for 0.8.0: режимы начисления, пересчёт тарифа, импорт CSV. Run: python3 -I tests/test_billing_modes.py"""
import os, sys, types, unittest
from datetime import date
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def stub(name, **a):
    m = types.ModuleType(name); m.__dict__.update(a); sys.modules[name] = m


stub("sqlalchemy", text=lambda s: s)
stub("app.models", Service=object, Tariff=object, LedgerEntry=object)
import app.billing_engine as B
import app.importer as IM

D = Decimal


class Modes(unittest.TestCase):
    def test_month_first_partial(self):
        # подключение 16 декабря: 16 дней из 31 от 100 000
        start = date(2026, 12, 16); end = B.period_end("month", start)
        self.assertEqual(end, date(2027, 1, 1))
        self.assertEqual(B.period_amount("month", 100000, start, end), D("51612.90"))
        self.assertEqual(B.period_amount("month", 100000, start, end, prorate_first=False), D("100000.00"))

    def test_month_full(self):
        self.assertEqual(B.period_amount("month", 100000, date(2027, 2, 1), date(2027, 3, 1)), D("100000.00"))

    def test_december_rollover(self):
        self.assertEqual(B.first_of_next_month(date(2026, 12, 31)), date(2027, 1, 1))

    def test_daily(self):
        self.assertEqual(B.period_amount("daily", 93000, date(2026, 12, 2), date(2026, 12, 3)), D("3000.00"))
        self.assertEqual(B.period_amount("daily", 84000, date(2027, 2, 2), date(2027, 2, 3)), D("3000.00"))

    def test_cycle_unchanged(self):
        self.assertEqual(B.period_amount("cycle", 90000, date(2026, 12, 2), date(2027, 1, 1), 30), D("90000.00"))

    def test_plan_periods_catchup_and_cap(self):
        p = B.plan_periods("daily", True, 31000, date(2026, 12, 1), date(2026, 12, 5))
        self.assertEqual(len(p), 5)
        self.assertEqual(p[0], (date(2026, 12, 1), date(2026, 12, 2), D("1000.00")))
        self.assertEqual(len(B.plan_periods("month", True, 1000, date(2026, 1, 1), date(2026, 12, 1))), 2)  # cap
        self.assertEqual(B.plan_periods("month", True, 1000, date(2026, 12, 20), date(2026, 12, 2)), [])

    def test_plan_discount(self):
        p = B.plan_periods("month", True, 100000, date(2026, 12, 1), date(2026, 12, 1), discount=D(10))
        self.assertEqual(p[0][2], D("90000.00"))

    def test_tariff_change(self):
        # оплачено 100 000, осталось 10 из 30 дней, новый тариф 150 000 за период
        self.assertEqual(B.tariff_change_amounts(D(100000), D(150000), 30, 10), (D("33333.33"), D("50000.00")))
        self.assertEqual(B.tariff_change_amounts(D(100000), D(150000), 30, 0), (D("0.00"), D("0.00")))
        self.assertEqual(B.tariff_change_amounts(D(100000), D(150000), 30, 99), (D("100000.00"), D("150000.00")))


class Imp(unittest.TestCase):
    def test_parse_and_map(self):
        csv_text = "﻿Логин;Пароль;ФИО;Тариф;Баланс;IP\nu1;p1;Иванов И.;Старт;-1 500,5;10.0.0.5\n\nu2;;Петров;Старт;0;\n"
        h, rows = IM.parse_csv(csv_text)
        self.assertEqual(len(rows), 2)
        m = IM.auto_mapping(h)
        self.assertEqual(m["login"], 0); self.assertEqual(m["ip"], 5); self.assertIsNone(m["phone"])
        c, e = IM.validate_row(IM.extract_row(rows[0], m), {})
        self.assertIsNone(e); self.assertEqual(c["balance"], D("-1500.50")); self.assertEqual(c["ip"], "10.0.0.5")
        c, e = IM.validate_row(IM.extract_row(rows[1], m), {})
        self.assertIn("пароля", e)
        c, e = IM.validate_row(IM.extract_row(rows[1], m), {"default_password": "123456"})
        self.assertIsNone(e); self.assertEqual(c["password"], "123456")

    def test_bad_values(self):
        base = {"login": "ok", "full_name": "X", "password": "p"}
        self.assertIn("логин", IM.validate_row(dict(base, login="bad login"), {})[1])
        self.assertIn("IP", IM.validate_row(dict(base, ip="999.1.1.1"), {})[1])
        self.assertIn("баланс", IM.validate_row(dict(base, balance="abc"), {})[1])
        self.assertIn("дата", IM.validate_row(dict(base, next_charge="32.13.2026"), {})[1])
        self.assertEqual(IM.parse_date("05.01.2027"), date(2027, 1, 5))

    def test_csv_errors(self):
        with self.assertRaises(ValueError): IM.parse_csv("")
        with self.assertRaises(ValueError): IM.parse_csv("a;b\n")
        self.assertEqual(IM.detect_delimiter("a,b,c\n1,2,3"), ",")
        self.assertEqual(IM.decode_bytes("Логин".encode("cp1251")), "Логин")


if __name__ == "__main__":
    unittest.main()
