from pathlib import Path
import tempfile
import unittest

from ops.ci.check_date_isinstance import check
from ops.ci.run_static_checks import tracked_paths


class DateIsinstanceTests(unittest.TestCase):
    def test_guarded_and_unguarded_expressions(self):
        guarded = [
            "isinstance(value, date) and not isinstance(value, datetime)",
            "not isinstance(value, datetime) and isinstance(value, date)",
            "not isinstance(self.value, date) or isinstance(self.value, datetime)",
            "present and (isinstance(value, datetime.datetime) or not isinstance(value, datetime.date))",
            "not (isinstance(value, datetime.date) and not isinstance(value, datetime.datetime))",
            "isinstance(value, date) and (other := date(2026, 9, 17)) and not isinstance(value, datetime)",
        ]
        unguarded = [
            "isinstance(value, date)",
            "not isinstance(value, datetime.date)",
            "isinstance(value, date) and not isinstance(other, datetime)",
            "isinstance(value, date) or not isinstance(value, datetime)",
            "isinstance(value, date) and isinstance(value, datetime)",
            "not isinstance(value, date) or (enabled and isinstance(value, datetime))",
            "not isinstance(value, date) | isinstance(value, datetime)",
            "isinstance(value, date) and (value := date(2026, 9, 17)) and not isinstance(value, datetime)",
            "not isinstance(value, datetime) and (value := datetime(2026, 9, 17)) and isinstance(value, date)",
            "(isinstance(value, date) and (value := date(2026, 9, 17))) and not isinstance(value, datetime)",
            "isinstance(value, date) and ((value := date(2026, 9, 17)) and not isinstance(value, datetime))",
        ]
        for expressions, should_flag in ((guarded, False), (unguarded, True)):
            for expression in expressions:
                with self.subTest(expression=expression), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    path = Path("src/example.py")
                    (root / path.parent).mkdir()
                    (root / path).write_text(expression + "\n", encoding="utf-8")
                    findings = list(check(root, {path}))
                    if should_flag:
                        self.assertEqual(len(findings), 1)
                        self.assertTrue(findings[0].startswith(f"{path}:1:"))
                    else:
                        self.assertEqual(findings, [])

    def test_scan_includes_ops_and_excludes_other_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = {Path("ops/example.py"), Path("tests/example.py")}
            for path in paths:
                (root / path.parent).mkdir()
                (root / path).write_text("isinstance(value, date)\n", encoding="utf-8")
            findings = list(check(root, paths))
        self.assertEqual(len(findings), 1)
        self.assertTrue(findings[0].startswith("ops/example.py:1:"))

    def test_datetime_guard_requires_a_single_bound_value(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = Path("src/example.py")
            (root / path.parent).mkdir()
            (root / path).write_text(
                "isinstance(next(values), date) and not isinstance(next(values), datetime)\n"
                "value = next(values)\n"
                "isinstance(value, date) and not isinstance(value, datetime)\n",
                encoding="utf-8",
            )
            findings = list(check(root, {path}))
        self.assertEqual(len(findings), 1)
        self.assertTrue(findings[0].startswith(f"{path}:1:"))

    def test_current_checkout(self):
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(list(check(root, tracked_paths(root))), [])
