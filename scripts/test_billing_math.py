import unittest
from datetime import date
from decimal import Decimal
from scripts.billing_math import cycle_amount, prorate_cycle

class BillingMathTests(unittest.TestCase):
    def test_30_day_cycle(self):
        self.assertEqual(cycle_amount("90000", 30), Decimal("90000.00"))

    def test_15_day_cycle(self):
        self.assertEqual(cycle_amount("90000", 15), Decimal("45000.00"))

    def test_cycle_shift_credit_and_charge(self):
        r = prorate_cycle("90000", date(2026, 12, 1), date(2026, 12, 31),
                          date(2026, 12, 6), 30)
        self.assertEqual(r.credit_unused_days, Decimal("75000.00"))
        self.assertEqual(r.charge_new_period, Decimal("90000.00"))
        self.assertEqual(r.net_adjustment, Decimal("15000.00"))
        self.assertEqual(r.new_period_end, date(2027, 1, 5))

    def test_change_outside_cycle_rejected(self):
        with self.assertRaises(ValueError):
            prorate_cycle("90000", date(2026, 12, 1), date(2026, 12, 31),
                          date(2027, 1, 1), 30)

if __name__ == "__main__":
    unittest.main()
