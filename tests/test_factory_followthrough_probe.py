import unittest

from tests.factory_followthrough_probe import remaining_attempts


class RemainingAttemptsTest(unittest.TestCase):
    def test_no_attempts_used(self):
        self.assertEqual(remaining_attempts(3, 0), 3)

    def test_one_attempt_used(self):
        self.assertEqual(remaining_attempts(3, 1), 2)

    def test_all_attempts_used(self):
        self.assertEqual(remaining_attempts(3, 3), 0)

    def test_over_limit(self):
        self.assertEqual(remaining_attempts(3, 5), 0)
