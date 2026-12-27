"""Read-only fixture readiness against synthetic sanitized projections."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from modelfc.fixture_readiness import LIMIT, _read_bounded, public_status

NOW = datetime(2026, 10, 8, 12, tzinfo=timezone.utc)
ROUTE = "/api/v1/fixture-readiness"
ENV = "MODELFC_FIXTURE_PROJECTION"


def projection(now=NOW):
    teams = [f"Test {letter}" for letter in "ABCDEFGHIJKLMNOPQRSTUVWX"]
    fixtures = []
    for home in teams:
        for away in teams:
            if home == away:
                continue
            fixture_id = len(fixtures) + 1
            fixtures.append({
                "fixture_id": fixture_id, "home_team": home, "away_team": away,
                "kickoff_utc": (now + timedelta(days=1, minutes=fixture_id)).isoformat(),
                "status": "TIMED",
                "markets": [
                    {"market": "CORNER", "state": "NOT_RECORDED", "frozen_at_utc": None},
                    {"market": "BTTS", "state": "NOT_RECORDED", "frozen_at_utc": None},
                ],
            })
    return {
        "version": 1, "generated_at_utc": now.isoformat(),
        "calendar_retrieved_at_utc": now.isoformat(), "fixtures": fixtures,
    }


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "public.json"

    def save(self, value):
        self.path.write_text(json.dumps(value), encoding="utf-8")

    def read(self, *, observed=NOW):
        return public_status(self.path, observed=observed)

    def test_complete_projection_preserves_original_market_evidence_and_order(self):
        value = projection()
        first, second = value["fixtures"][:2]
        first["kickoff_utc"], second["kickoff_utc"] = second["kickoff_utc"], first["kickoff_utc"]
        first["markets"][0].update(state="RECORDED", frozen_at_utc="2026-10-08T11:00:00Z")
        second["markets"][1].update(state="RECORDED", frozen_at_utc="2026-10-08T10:00:00+00:00")
        self.save(value)
        result = self.read()
        self.assertEqual(result["calendar_state"], "FRESH")
        self.assertEqual(result["fixtures"], [second, first, *value["fixtures"][2:]])
        self.assertEqual(result["generated_at_utc"], value["generated_at_utc"])
        self.assertEqual(result["calendar_retrieved_at_utc"], value["calendar_retrieved_at_utc"])
        self.assertEqual(result["e0_state"], "CALENDAR_ADAPTER_REQUIRED")
        self.assertEqual(result["history_coverage"], "NOT_ASSESSED")

    def test_freshness_uses_retrieval_and_keeps_stale_fixtures(self):
        value = projection()
        value["calendar_retrieved_at_utc"] = (NOW - timedelta(hours=6)).isoformat()
        self.save(value)
        self.assertEqual(self.read()["calendar_state"], "FRESH")
        result = self.read(observed=NOW + timedelta(microseconds=1))
        self.assertEqual(result["calendar_state"], "STALE")
        self.assertEqual(result["fixtures"], value["fixtures"])

    def test_missing_empty_and_unsafe_files(self):
        self.assertEqual(public_status(observed=NOW)["calendar_state"], "MISSING")
        self.assertEqual(public_status("", observed=NOW)["calendar_state"], "MISSING")
        self.assertEqual(self.read()["calendar_state"], "UNAVAILABLE")
        for raw in (b"", b"{}", b"\xff", b" " * (LIMIT + 1), b"[" * 1500):
            with self.subTest(length=len(raw)):
                self.path.write_bytes(raw)
                self.assertEqual(self.read()["calendar_state"], "UNAVAILABLE")
        self.save(projection())
        link = self.root / "link"
        link.symlink_to(self.path)
        ancestor = self.root / "directory-link"
        ancestor.symlink_to(self.root, target_is_directory=True)
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        for path in (link, ancestor / self.path.name, self.root, fifo):
            with self.subTest(path=path.name):
                self.assertEqual(public_status(path, observed=NOW)["calendar_state"], "UNAVAILABLE")

    def test_invalid_fields_chronology_and_incomplete_calendar(self):
        def changed_row(value, **fields):
            value["fixtures"][0].update(fields)

        def changed_market(value, **fields):
            value["fixtures"][0]["markets"][0].update(fields)

        cases = {
            "future export": lambda v: v.update(generated_at_utc=(NOW + timedelta(seconds=1)).isoformat()),
            "retrieval after export": lambda v: v.update(calendar_retrieved_at_utc="2026-10-08T12:01:00Z"),
            "non-UTC": lambda v: v.update(generated_at_utc="2026-10-08T10:00:00-02:00"),
            "overflow": lambda v: v.update(generated_at_utc="0001-01-01T00:00:00+14:00"),
            "wrong version type": lambda v: v.update(version=True),
            "private field": lambda v: v.update(private_receipt="secret"),
            "empty calendar": lambda v: v.update(fixtures=[]),
            "short calendar": lambda v: v["fixtures"].pop(),
            "unordered calendar": lambda v: v["fixtures"].reverse(),
            "duplicate ID": lambda v: changed_row(v, fixture_id=2),
            "duplicate pair": lambda v: changed_row(v, away_team="Test C"),
            "wrong roster size": lambda v: changed_row(v, away_team="Extra Team"),
            "live status without saved kickoff": lambda v: changed_row(v, status="IN_PLAY"),
            "private fixture field": lambda v: changed_row(v, prices="secret"),
            "swapped markets": lambda v: v["fixtures"][0]["markets"].reverse(),
            "missing freeze": lambda v: changed_market(v, state="RECORDED"),
            "unexpected freeze": lambda v: changed_market(v, frozen_at_utc=NOW.isoformat()),
            "post-export freeze": lambda v: changed_market(
                v, state="RECORDED", frozen_at_utc=(NOW + timedelta(seconds=1)).isoformat()),
            "at-kickoff freeze": lambda v: self.set_freeze_at_kickoff(v),
            "market fields": lambda v: changed_market(v, raw_provider="secret"),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                value = projection()
                mutate(value)
                self.save(value)
                result = self.read()
                self.assertEqual(result["calendar_state"], "UNAVAILABLE")
                self.assertEqual(result["fixtures"], [])
                self.assertNotIn("secret", json.dumps(result))
        self.path.write_text(json.dumps(projection()).replace('"version": 1', '"version": 2, "version": 1'))
        self.assertEqual(self.read()["calendar_state"], "UNAVAILABLE")

    @staticmethod
    def set_freeze_at_kickoff(value):
        row = value["fixtures"][0]
        row["kickoff_utc"] = NOW.isoformat()
        row["markets"][0].update(state="RECORDED", frozen_at_utc=NOW.isoformat())

    def test_api_uses_configured_projection_and_does_not_touch_other_sources(self):
        from fastapi.testclient import TestClient
        from modelfc.corner_api import create_app

        current = datetime.now(timezone.utc)
        self.save(projection(current))
        private = self.root / "private.json"
        private.write_text("private evidence", encoding="utf-8")
        state = self.root / "never-created"
        with patch.dict(os.environ, {ENV: str(self.path)}):
            client = TestClient(create_app(state_dir=state, data_config_path=private))
        before = {entry.name: entry.read_bytes() for entry in self.root.iterdir()}

        with patch("modelfc.fixture_readiness._read_bounded", wraps=_read_bounded) as opened:
            response = client.get(ROUTE)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.json()["calendar_state"], "FRESH")
            self.assertEqual(len(response.json()["fixtures"]), 552)
            opened.assert_called_once_with(str(self.path))
            opened.reset_mock()
            response = client.get(ROUTE, params={"path": str(private)})
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertNotIn(str(private), response.text)
            for method in ("POST", "HEAD"):
                response = client.request(method, ROUTE)
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
            opened.assert_not_called()
        self.assertFalse(state.exists())
        self.assertEqual(before, {entry.name: entry.read_bytes() for entry in self.root.iterdir()})

    def test_api_fails_closed_for_missing_future_empty_and_stale(self):
        from fastapi.testclient import TestClient
        from modelfc.corner_api import create_app

        with patch.dict(os.environ, {ENV: ""}):
            missing = TestClient(create_app()).get(ROUTE)
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.headers["Cache-Control"], "no-store")
        self.assertEqual(missing.json()["calendar_state"], "MISSING")

        with patch.dict(os.environ, {ENV: str(self.path)}):
            client = TestClient(create_app())
        current = datetime.now(timezone.utc)
        for value in (None, {}, projection(current + timedelta(days=1))):
            if value is not None:
                self.save(value)
            response = client.get(ROUTE)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.json()["reason"], "PROJECTION_UNAVAILABLE")
            self.assertEqual(response.json()["fixtures"], [])
            self.assertNotIn(str(self.path), response.text)
        stale = projection(current - timedelta(days=2))
        stale["generated_at_utc"] = current.isoformat()
        self.save(stale)
        response = client.get(ROUTE)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json()["calendar_state"], "STALE")
        self.assertEqual(response.json()["fixtures"], stale["fixtures"])
