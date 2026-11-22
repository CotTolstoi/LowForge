import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from cart import total_cents


class CartTests(unittest.TestCase):
    def test_decimal_half_cent_rounds_up_once_after_summing(self):
        self.assertEqual(total_cents([{'price':'0.005','quantity':1}]),1)

    def test_string_and_integer_prices_are_supported(self):
        self.assertEqual(total_cents([{'price':'1.20','quantity':2},{'price':3,'quantity':1}]),540)

    def test_quantity_must_be_positive_integer(self):
        for quantity in (0,-1,1.5,'2'):
            with self.subTest(quantity=quantity),self.assertRaises(ValueError):
                total_cents([{'price':'1.00','quantity':quantity}])

    def test_invalid_price_is_rejected(self):
        for price in (None,'NaN','Infinity','-0.01'):
            with self.subTest(price=price),self.assertRaises(ValueError):
                total_cents([{'price':price,'quantity':1}])


if __name__=='__main__':
    unittest.main()
