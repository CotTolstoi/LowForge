import unittest
from names import join_names

class NameTests(unittest.TestCase):
    def test_default(self):
        self.assertEqual(join_names(["A", "B"]), "A, B")
