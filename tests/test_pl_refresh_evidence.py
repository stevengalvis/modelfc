"""Synthetic E0 refresh responses; no provider calls or live evidence."""
from datetime import date, datetime, timedelta, timezone
from email.message import Message
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.response import addinfourl

from modelfc import corner_refresh as refresh, pl_refresh_evidence as evidence
from modelfc.corner_data import CornerDataConfig

URL = 'https://football-data.co.uk/mmz4281/2627/E0.csv'
RAW = b'Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR,HC,AC\nE0,13/10/2026,A,B,1,0,H,4,3\n'
TODAY = date(2026, 10, 19)


def response(raw=RAW, url=URL, status=200):
    headers = Message()
    for key, value in (('Date', 'Mon, 19 Oct 2026 06:00:00 GMT'),
                       ('Last-Modified', 'Mon, 19 Oct 2026 05:00:00 GMT'),
                       ('ETag', '"synthetic"'), ('Content-Type', 'text/csv'),
                       ('X-Private', 'excluded')):
        headers[key] = value
    return addinfourl(BytesIO(raw), headers, url, status)


class PLRefreshEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / 'state'
        self.state.mkdir()
        self.config = CornerDataConfig(self.root, ('E0',), 14)

    def fetch(self, **options):
        with patch.object(refresh, 'urlopen', return_value=response()) as request:
            row = refresh.refresh_league(self.config, 'E0', TODAY, self.state, **options)
        request.assert_called_once_with(URL, timeout=45)
        return row

    def test_enabled_retains_original_response_for_updated_and_unchanged(self):
        first = self.fetch(retain_pl_result_evidence=True)
        second = self.fetch(retain_pl_result_evidence=True)
        self.assertEqual((first['status'], second['status']), ('updated', 'unchanged'))
        for row in (first, second):
            self.assertEqual(row['result_evidence']['status'], 'RETAINED')
            metadata, raw = evidence.load(self.state, row['result_evidence']['sha256'],
                                          as_of=datetime.now(timezone.utc))
            self.assertEqual(raw, RAW)
            self.assertEqual(metadata['file_sha256'], hashlib.sha256(RAW).hexdigest())
            self.assertEqual((metadata['url'], metadata['response_url']), (URL, URL))
            self.assertEqual(metadata['http_status'], 200)
            self.assertEqual(metadata['filename'], 'E0_2627.csv')
            self.assertEqual(metadata['headers'], {key: response().headers[key] for key in evidence.HEADERS})
            self.assertLessEqual(metadata['requested_at_utc'], metadata['retrieved_at_utc'])
            self.assertEqual(row['file_sha256'], metadata['file_sha256'])
        self.assertFalse((self.state / 'result-evidence').exists())

    def test_disabled_and_e1_option_do_not_enable_e0(self):
        for options in ({}, {'retain_result_evidence': True}):
            with self.subTest(options=options):
                row = self.fetch(**options)
                self.assertNotIn('result_evidence', row)
                self.assertFalse((self.state / 'pl-result-evidence').exists())

    def test_e0_option_does_not_enable_e1_and_both_can_coexist(self):
        config = CornerDataConfig(self.root, ('E1', 'E0'), 14)
        e1_url = URL.replace('E0.csv', 'E1.csv')
        e1_raw = RAW.replace(b'E0,', b'E1,')
        for e1_enabled in (False, True):
            with self.subTest(e1_enabled=e1_enabled), patch.object(
                    refresh, 'urlopen', side_effect=[response(e1_raw, e1_url), response()]) as request:
                report = refresh.refresh_data(config, TODAY, retain_result_evidence=e1_enabled,
                                              retain_pl_result_evidence=True)
            self.assertEqual([call.args[0] for call in request.call_args_list], [e1_url, URL])
            e1, e0 = report['results']
            self.assertEqual('result_evidence' in e1, e1_enabled)
            self.assertEqual(e0['result_evidence']['status'], 'RETAINED')
            self.assertEqual((self.root / 'data/corner-refresh/result-evidence').exists(), e1_enabled)

    def test_store_rejects_unsafe_directory_and_symlinked_record(self):
        root = self.state / 'pl-result-evidence'
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        row = self.fetch(retain_pl_result_evidence=True)
        self.assertEqual(row['result_evidence']['status'], 'REJECTED')
        root.chmod(0o700)
        row = self.fetch(retain_pl_result_evidence=True)
        pin = row['result_evidence']['sha256']
        path = root / (pin + '.json')
        target = self.state / 'saved.json'
        path.rename(target)
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            evidence.load(self.state, pin, as_of=datetime.now(timezone.utc))

    def test_refresh_report_and_cli_forward_separate_option(self):
        with patch.object(refresh, 'urlopen', return_value=response()) as request:
            report = refresh.refresh_data(self.config, TODAY, retain_pl_result_evidence=True)
        request.assert_called_once_with(URL, timeout=45)
        row = report['results'][0]
        state = self.root / 'data/corner-refresh'
        self.assertEqual(json.loads((state / 'status.json').read_text())['results'][0], row)
        self.assertEqual(evidence.load(state, row['result_evidence']['sha256'],
                                       as_of=datetime.now(timezone.utc))[1], RAW)
        with patch('sys.argv', ['refresh', '--retain-pl-result-evidence']), \
             patch.object(refresh, 'load_data_config', return_value=self.config), \
             patch.object(refresh, 'refresh_data', return_value=report) as run, \
             patch.object(refresh, 'format_report', return_value=('', False)), \
             patch('sys.stdout', new_callable=StringIO):
            refresh.main()
        run.assert_called_once_with(self.config, validator_read_user=None,
                                    public_history_read_user=None, retain_pl_result_evidence=True)

    def test_rejected_retention_does_not_rollback_publication(self):
        with patch.object(evidence, 'retain', side_effect=OSError('disk full')):
            row = self.fetch(retain_pl_result_evidence=True)
        self.assertEqual(row['status'], 'updated')
        self.assertEqual(row['result_evidence'], {'status': 'REJECTED',
                         'reason': 'RESULT_EVIDENCE_RETENTION_FAILED'})
        self.assertEqual((self.root / 'E0_2627.csv').read_bytes(), RAW)

    def test_low_capacity_rejects_retention_and_loss_guard_still_applies(self):
        space = SimpleNamespace(f_bavail=0, f_frsize=4096, f_favail=0)
        with patch.object(evidence.os, 'statvfs', return_value=space):
            row = self.fetch(retain_pl_result_evidence=True)
        self.assertEqual(row['result_evidence']['status'], 'REJECTED')
        target = self.root / 'E0_2627.csv'
        self.assertEqual(target.read_bytes(), RAW)
        replacement = RAW.replace(b'13/10/2026', b'14/10/2026')
        with patch.object(refresh, 'urlopen', return_value=response(replacement)) as request:
            with self.assertRaisesRegex(ValueError, 'would remove'):
                refresh.refresh_league(self.config, 'E0', TODAY, self.state, retain_pl_result_evidence=True)
        request.assert_called_once()
        self.assertEqual(target.read_bytes(), RAW)
        self.assertEqual(list((self.state / 'pl-result-evidence').iterdir()), [])

    def test_invalid_acquisition_and_source_never_retain(self):
        for result in (response(url=URL + '?redirect'), response(status=304)):
            with self.subTest(status=result.status, url=result.geturl()):
                with patch.object(refresh, 'urlopen', return_value=result) as request:
                    if result.status == 304:
                        with self.assertRaises(ValueError):
                            refresh.refresh_league(self.config, 'E0', TODAY, self.state,
                                                   retain_pl_result_evidence=True)
                    else:
                        row = refresh.refresh_league(self.config, 'E0', TODAY, self.state,
                                                     retain_pl_result_evidence=True)
                        self.assertEqual(row['result_evidence']['status'], 'REJECTED')
                request.assert_called_once()
                self.assertFalse((self.state / 'pl-result-evidence').exists())
        with patch.object(refresh, 'urlopen', side_effect=HTTPError(URL, 302, 'redirect', {}, None)) as request:
            with self.assertRaises(HTTPError):
                refresh.refresh_league(self.config, 'E0', TODAY, self.state, retain_pl_result_evidence=True)
            request.assert_called_once()
        bad = RAW.replace(b'E0,', b'E1,')
        with patch.object(refresh, 'urlopen', return_value=response(bad)):
            with self.assertRaises(ValueError):
                refresh.refresh_league(self.config, 'E0', TODAY, self.state, retain_pl_result_evidence=True)
        self.assertFalse((self.state / 'pl-result-evidence').exists())

    def test_validation_and_pinned_load_fail_closed(self):
        row = self.fetch(retain_pl_result_evidence=True)
        pin = row['result_evidence']['sha256']
        now = datetime.now(timezone.utc)
        metadata, raw = evidence.load(self.state, pin, as_of=now)
        invalid = [
            {'url': URL.replace('E0.csv', 'E1.csv')}, {'response_url': URL + '?redirect'},
            {'url': URL.replace('https:', 'http:')}, {'filename': 'E0_2526.csv'},
            {'filename': 'E1_2627.csv'}, {'http_status': 304}, {'http_status': True},
            {'file_sha256': '0' * 64}, {'headers': {'Set-Cookie': 'x'}},
            {'headers': {'Date': 'bad\nvalue'}},
            {'requested_at_utc': (now + timedelta(days=1)).isoformat()},
            {'retrieved_at_utc': (now + timedelta(days=1)).isoformat()},
        ]
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(ValueError):
                evidence.validate({**metadata, **change}, raw, as_of=now)
        for payload in (b'', raw + b'X', b'x' * (evidence.LIMIT + 1)):
            with self.subTest(size=len(payload)), self.assertRaises(ValueError):
                evidence.validate(metadata, payload, as_of=now)
        with self.assertRaises(ValueError):
            evidence.load(self.state, pin, as_of=now - timedelta(days=1))
        for invalid_pin in ('../bad', 'a' * 63, 'A' * 64):
            with self.subTest(pin=invalid_pin), self.assertRaises(ValueError):
                evidence.load(self.state, invalid_pin, as_of=now)
        path = self.state / 'pl-result-evidence' / (pin + '.json')
        path.write_bytes(path.read_bytes() + b' ')
        with self.assertRaises(ValueError):
            evidence.load(self.state, pin, as_of=now)


if __name__ == '__main__':
    unittest.main()
