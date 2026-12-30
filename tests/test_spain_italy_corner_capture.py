"""Offline durable SP1/I1 capture, using synthetic evidence and private stores."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from modelfc import spain_italy_corner_capture as capture
from modelfc import spain_italy_corner_forecast as forecast
from modelfc.acquisition_storage import Store, encoded, fingerprint
from tests.test_spain_italy_corner_forecast import NOW, setup


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Path(self.temp.name)
        self.e, self.raw, self.at, self.fixture = setup()
        clock = patch.object(forecast, '_now', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def run_capture(self, **changes):
        args = dict(store_dir=self.store, evidence=self.e, fixture_id=self.fixture,
                    native=self.raw, native_sha256=fingerprint(self.raw),
                    native_retrieved_at=self.at, enabled=True)
        args.update(changes)
        return capture.capture(**args)

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.store.iterdir()}

    def test_disabled_does_not_touch_store_or_compute(self):
        with patch.object(capture, 'private_store', side_effect=AssertionError), \
                patch.object(forecast, 'consume', side_effect=AssertionError):
            self.assertEqual(capture.capture('/missing')['state'], 'DISABLED')

    def test_both_leagues_durable_replay_without_recomputation(self):
        for code in ('SP1', 'I1'):
            with self.subTest(code=code), TemporaryDirectory() as path:
                e, raw, at, fixture = setup(code)
                with patch.object(capture, '_now', return_value=NOW), \
                        patch('socket.socket', side_effect=AssertionError('network')):
                    first = self.run_capture(store_dir=path, evidence=e, native=raw,
                        native_sha256=fingerprint(raw), native_retrieved_at=at, fixture_id=fixture)
                self.assertEqual(first['state'], 'PAYLOAD_DURABLE_PRE_KICKOFF')
                result = first['forecast']
                self.assertEqual(result['model_observation_count'], 2000)
                self.assertEqual(result['fixture']['competition'], code)
                self.assertEqual(first['forecast_sha256'], fingerprint(encoded(result)))
                self.assertGreater(result['venue_observation_counts']['home'], 0)
                self.assertGreater(result['venue_observation_counts']['away'], 0)
                before = {p.name: p.read_bytes() for p in Path(path).iterdir()}
                with patch.object(capture, '_now', side_effect=AssertionError('clock')), \
                        patch.object(forecast, 'consume', side_effect=AssertionError('recompute')):
                    again = self.run_capture(store_dir=path, evidence=replace(e, sources=e.sources[::-1]),
                        native=raw, native_sha256=fingerprint(raw), native_retrieved_at=at, fixture_id=fixture)
                self.assertEqual(again['forecast'], result)
                self.assertEqual(again['write_state'], 'EXISTING')
                self.assertEqual(before, {p.name: p.read_bytes() for p in Path(path).iterdir()})

    def test_skip_is_durable_and_preserves_reasons(self):
        e, raw, at, fixture = setup(count=10, older_rows=False)
        with patch.object(capture, '_now', return_value=NOW), \
                patch.object(forecast, 'predict_corner_fixture', side_effect=AssertionError('model')):
            r = self.run_capture(evidence=e, native=raw, native_sha256=fingerprint(raw),
                                 native_retrieved_at=at, fixture_id=fixture)
        self.assertEqual(r['state'], 'SKIPPED')
        self.assertTrue(r['forecast']['skip_reasons'])
        self.assertNotIn('prediction', r['forecast'])
        self.assertEqual(r['forecast']['model_observation_count'], 20)
        self.assertEqual(self.run_capture(evidence=e, native=raw, native_sha256=fingerprint(raw),
                                         native_retrieved_at=at, fixture_id=fixture)['state'], 'SKIPPED')

    def test_changed_request_conflicts_and_preserves_bytes(self):
        with patch.object(capture, '_now', return_value=NOW):
            self.run_capture()
        before = self.snapshot()
        changes = (dict(fixture_id='different'), dict(native=self.raw + b' '),
                   dict(native_sha256='0'*64), dict(native_retrieved_at=self.at-timedelta(seconds=1)),
                   dict(evidence=replace(self.e, competition='I1')),
                   dict(evidence=replace(self.e, mapping_sha256='0'*64)),
                   dict(evidence=replace(self.e, sources=self.e.sources[:-1])),
                   dict(quarantine_rayo_athletic=True))
        for change in changes:
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'CAPTURE_STORE_CONFLICT'):
                self.run_capture(**change)
        with patch.dict(forecast.MODEL, {'min_history': 101}):
            with self.assertRaisesRegex(ValueError, 'CAPTURE_STORE_CONFLICT'):
                self.run_capture()
        self.assertEqual(before, self.snapshot())

    def test_invalid_inputs_do_not_claim(self):
        with self.assertRaises(ValueError):
            self.run_capture(native_sha256='0'*64)
        self.assertEqual(self.snapshot(), {})
        with self.assertRaises(ValueError):
            self.run_capture(evidence=replace(self.e, competition='E0'))
        self.assertEqual(self.snapshot(), {})

    def test_kickoff_and_clock_during_writes(self):
        kickoff = NOW + timedelta(minutes=30)
        for times, state in (([NOW, kickoff, kickoff], 'LATE_EXCLUDED'),
                             ([NOW, NOW, kickoff], 'LATE_EXCLUDED'),
                             ([NOW, NOW, kickoff-timedelta(microseconds=1)], 'PAYLOAD_DURABLE_PRE_KICKOFF')):
            with self.subTest(times=times), TemporaryDirectory() as path, \
                    patch.object(capture, '_now', side_effect=times):
                self.assertEqual(self.run_capture(store_dir=path)['state'], state)
        with patch.object(capture, '_now', return_value=kickoff), self.assertRaisesRegex(ValueError, 'FIXTURE_NOT_PREMATCH'):
            self.run_capture()
        self.assertEqual(self.snapshot(), {})
        with patch.object(capture, '_now', side_effect=[NOW, NOW-timedelta(seconds=1)]), \
                self.assertRaises(capture.CaptureWriteUncertain):
            self.run_capture()
        self.assertEqual(self.run_capture()['state'], 'INCOMPLETE')

    def test_interruption_at_each_write_holds_and_never_recomputes(self):
        original = Store.put
        for failed in (capture.CLAIM, capture.PAYLOAD, capture.RECEIPT, capture.COMPLETION):
            for visible in (False, True):
                with self.subTest(failed=failed, visible=visible), TemporaryDirectory() as path:
                    def put(store, name, record):
                        if name == failed:
                            if visible:
                                original(store, name, record)
                            raise OSError('uncertain')
                        return original(store, name, record)
                    with patch.object(capture, '_now', return_value=NOW), patch.object(Store, 'put', put):
                        with self.assertRaises(capture.CaptureWriteUncertain):
                            self.run_capture(store_dir=path)
                    # If no claim was ever visible there is no persistent indication of the
                    # failed attempt; the caller must retain the exception and not retry.
                    if failed == capture.CLAIM and not visible:
                        self.assertEqual(list(Path(path).iterdir()), [])
                        continue
                    before = {p.name: p.read_bytes() for p in Path(path).iterdir()}
                    with patch.object(forecast, 'consume', side_effect=AssertionError('recompute')):
                        r = self.run_capture(store_dir=path)
                    self.assertEqual(r['state'], 'PAYLOAD_DURABLE_PRE_KICKOFF'
                                     if failed == capture.COMPLETION and visible else 'INCOMPLETE')
                    self.assertEqual(before, {p.name: p.read_bytes() for p in Path(path).iterdir()})

    def test_receipt_binding_and_private_store(self):
        with patch.object(capture, '_now', return_value=NOW):
            self.run_capture()
        from modelfc.acquisition_storage import private_store
        with private_store(self.store) as store:
            claim, payload, receipt, completion = [store.get(name) for name in
                (capture.CLAIM, capture.PAYLOAD, capture.RECEIPT, capture.COMPLETION)]
        with self.assertRaises(ValueError):
            capture._result(claim, payload, {**receipt, 'payload_sha256': '0'*64}, completion, 'EXISTING')
        with self.assertRaises(ValueError):
            capture._result(claim, {**payload, 'forecast_json': payload['forecast_json']+' '},
                            receipt, completion, 'EXISTING')
        self.store.chmod(0o755)
        try:
            with self.assertRaises(ValueError):
                self.run_capture()
        finally:
            self.store.chmod(0o700)

    def test_concurrent_attempt_cannot_duplicate(self):
        entered, release = threading.Event(), threading.Event()
        original = Store.put
        def put(store, name, record):
            if name == capture.CLAIM:
                entered.set()
                self.assertTrue(release.wait(10))
            return original(store, name, record)
        with patch.object(capture, '_now', return_value=NOW), patch.object(Store, 'put', put), \
                ThreadPoolExecutor() as pool:
            future = pool.submit(self.run_capture)
            try:
                self.assertTrue(entered.wait(10))
                with self.assertRaises(BlockingIOError):
                    self.run_capture()
            finally:
                release.set()
            self.assertEqual(future.result()['state'], 'PAYLOAD_DURABLE_PRE_KICKOFF')
        self.assertEqual(len(self.snapshot()), 4)
