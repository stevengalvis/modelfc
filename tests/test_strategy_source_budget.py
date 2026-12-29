"""Offline traversal guards and real publication readers at production-scale entry counts."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modelfc import bookmaker_performance as benchmark, pick_strategies as picks
from modelfc.ledger_storage import LedgerError
from tests import test_pick_strategies as fixtures


class EvidenceBudgetTests(unittest.TestCase):
    def test_large_tree_preserves_both_readers(self):
        f = fixtures.StrategyTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.publish()
        f.independent()
        expected = benchmark.read(f.state)
        self.assertFalse(expected["unavailable"])
        history = picks.read(f.state, scope="history")
        # Add filesystem load only. Keep every original immutable JSON record.
        directory = next((f.state / "prediction-targets").iterdir())
        for i in range(15_000):
            (directory / f"{i}.padding").touch()
        self.assertEqual(benchmark.read(f.state), expected)
        self.assertEqual(picks.read(f.state, scope="history"), history)
        with patch.object(picks, "MAX_TARGET_ENTRIES", 100):
            failed = benchmark.read(f.state)
        self.assertEqual(failed["groups"], [])
        self.assertEqual(failed["unavailable"], [
            ["published", "STRATEGY_EVIDENCE_CAPACITY_EXCEEDED"],
            ["strategy", "STRATEGY_EVIDENCE_CAPACITY_EXCEEDED"]])

    def test_independent_caps_include_nested_directories(self):
        with TemporaryDirectory() as tmp, patch.object(picks, "MAX_TARGET_ENTRIES", 3), \
                patch.object(picks, "MAX_OTHER_ENTRIES", 2):
            state = Path(tmp)
            targets = state / "prediction-targets" / "nested"
            targets.mkdir(parents=True)
            (targets / "a").touch()
            (targets / "b").touch()
            for name in ("predictions", "opportunities"):
                (state / name).mkdir()
                (state / name / "file").touch()
            picks._source_budget(state)
            for parent in (targets, state / "opportunities"):
                extra = parent / "extra"
                extra.touch()
                with self.assertRaisesRegex(LedgerError, "STRATEGY_EVIDENCE_CAPACITY_EXCEEDED"):
                    picks._source_budget(state)
                extra.unlink()

    def test_size_and_symlink_guards(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "prediction-targets"
            root.mkdir()
            item = root / "record.json"
            item.write_bytes(b"x" * 1_000_000)
            picks._source_budget(tmp)
            with item.open("ab") as handle:
                handle.write(b"x")
            with self.assertRaisesRegex(LedgerError, "STRATEGY_EVIDENCE_CAPACITY_EXCEEDED"):
                picks._source_budget(tmp)
            item.unlink()
            item.symlink_to(root)
            with self.assertRaisesRegex(LedgerError, "INVALID_STRATEGY_EVIDENCE"):
                picks._source_budget(tmp)
