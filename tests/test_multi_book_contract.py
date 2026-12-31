import inspect
import unittest

from modelfc.multi_book_batches import batch_parameters
from modelfc.providers.oddspapi_tournaments import request_parameters


class MultiBookContractTests(unittest.TestCase):
    def test_keyword_only(self):
        parameter = inspect.signature(batch_parameters).parameters["bookmaker"]
        self.assertEqual(parameter.kind, inspect.Parameter.KEYWORD_ONLY)

    def test_books_permutations_and_subsets(self):
        for book in ("fanduel", "draftkings"):
            for ids, expected in [
                ((18, 17, 8, 23, 242), "18,17,8,23,242"),
                ((242, 23, 8, 17, 18), "18,17,8,23,242"),
                ([8, 242, 18, 23, 17], "18,17,8,23,242"),
                ((17,), "17"), ((242, 18), "18,242"),
                ((23, 8, 17), "17,8,23"), ((242, 23, 8, 17), "17,8,23,242"),
            ]:
                with self.subTest(book=book, ids=ids):
                    self.assertEqual(batch_parameters(ids, bookmaker=book),
                                     dict(tournamentIds=expected, bookmaker=book,
                                          language="en", verbosity=3))

    def test_invalid_ids(self):
        for book in ("fanduel", "draftkings"):
            for ids in ((), [], (18, 18), (17, 8, 17), (True,), (False,), (18, True),
                        ("18",), (18.0,), (None,), (18, "17"), (999,), (18, 999),
                        (0,), (-17,), (18, 17, 8, 23, 242, 999)):
                with self.subTest(book=book, ids=ids), self.assertRaises(ValueError):
                    batch_parameters(ids, bookmaker=book)

    def test_invalid_books(self):
        for book in ("", None, "unknown", "fanduel,draftkings", ["fanduel", "draftkings"]):
            with self.subTest(book=book), self.assertRaises(ValueError):
                batch_parameters((18, 17), bookmaker=book)

    def test_existing_live_path_stays_restricted(self):
        with self.assertRaises(ValueError):
            request_parameters((18, 17), bookmaker="draftkings")
