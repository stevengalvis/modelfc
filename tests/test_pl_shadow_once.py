"""Isolated private storage, synthetic forecasts, no provider traffic."""
import base64
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch

from modelfc import pl_shadow_once as shadow
from modelfc.acquisition_storage import private_store, fingerprint, encoded
from tests import test_guarded_acquisition as harness
from tests import test_pl_corner_research_capture as research
from tests.test_epl_offline_integration import metadata, saved_fixture
from tests.test_pl_calendar import NOW


class ShadowTests(TestCase):
    def setUp(self):
        self.f = f = harness.CoordinatorTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        r = research.ResearchCaptureTests()
        r.setUp()
        self.addCleanup(r.doCleanups)
        with patch.object(shadow.capture, 'now', return_value=NOW):
            self.freeze = r.run_capture()
        self.assertEqual(self.freeze['state'], 'PAYLOAD_DURABLE_PRE_KICKOFF')
        f.instant = NOW + timedelta(minutes=2)
        self.enterContext(patch.object(shadow.guard, 'now', side_effect=lambda: f.instant))
        self.enterContext(patch.object(shadow, 'OddsPapiTournamentClient', f.client_type))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('network')))
        self.day = NOW.date().isoformat()
        bindings = {}
        f.rows = []
        for n, forecast in enumerate(self.freeze['candidate']['computation']['forecasts']):
            i = forecast['identity']
            key = str(i['fixture_id'])
            fid = 'odds-' + key
            bindings[key] = fid
            row = saved_fixture(17, fid)
            row.update(startTime=i['kickoff'], participant1Name=i['home']['history_name'],
                       participant2Name=i['away']['history_name'], participant1Id=100+n, participant2Id=200+n)
            for market in row['bookmakerOdds']['fanduel']['markets'].values():
                for outcome in market['outcomes'].values():
                    player = outcome['players']['0']
                    player.update(changedAt=f.instant.isoformat(),
                                  priceAmerican='-111' if player['price'] < 2 else '+100')
            f.rows.append(row)
        if self._testMethodName == 'test_reviewed_alias_is_bound_to_both_participant_ids':
            f.rows[0]['participant1Name'] = 'Synthetic provider alias'
        claim = shadow.guard._name('eplprepclaim', {'competition':'E0','day':self.day})
        pins = {}
        with private_store(f.private) as store:
            prep = dict(authorization_sha256='a'*64, claimed_at=NOW.isoformat())
            store.put(claim, prep)
            for kind, obj in [('FIXTURE_DISCOVERY', f.rows), ('MARKET_METADATA', metadata())]:
                raw = encoded(obj)
                record = dict(authorization_sha256=prep['authorization_sha256'], kind=kind,
                              started_at=NOW.isoformat(), retrieved_at=NOW.isoformat(),
                              payload_sha256=fingerprint(raw), payload_base64=base64.b64encode(raw).decode())
                store.put(shadow.guard._name('eplprepresponse', {'claim':claim, 'kind':kind}), record)
                pins[kind] = fingerprint(encoded(record))
        f.auth = dict(version=1, purpose='PRIVATE_E0_FANDUEL_CORNERS', selected_day=self.day,
                      metadata_day=self.day, reviewed_aliases={}, state_dir=str(f.state), private_dir=str(f.private),
                      capture_dir=str(r.store), issued_at=f.instant.isoformat(),
                      expires_at=(f.instant+timedelta(minutes=30)).isoformat(),
                      quota_observed_at=f.instant.isoformat(), quota_remaining=14, quota_floor=13,
                      max_requests=1, bindings=bindings, candidate_sha256=fingerprint(encoded(self.freeze['candidate'])),
                      receipt_sha256=fingerprint(encoded(self.freeze['receipt'])),
                      discovery_sha256=pins['FIXTURE_DISCOVERY'], metadata_sha256=pins['MARKET_METADATA'])
        f.write_auth()
        self.key = dict(day=self.day, competition='E0', bookmaker='fanduel')

    def invoke(self, **kw):
        return shadow.run_once(enabled=True, authorization_path=self.f.auth_path,
                               authorization_sha256=fingerprint(self.f.auth_path.read_bytes()), **kw)

    def test_dry_run_then_single_capture(self):
        self.assertEqual(shadow.run_once(authorization_path=None, authorization_sha256=None)['status'], 'DISABLED')
        self.assertEqual(self.invoke(check_only=True)['status'], 'PREFLIGHT_ONLY')
        self.assertEqual(self.f.reserved(), 0)
        result = self.invoke()
        self.assertEqual(result['status'], 'RECORDED', result)
        self.assertEqual(result['pairs'], 16)
        self.assertIsNone(result['recommendation'])
        self.assertEqual(result['provider_requests'], 1)
        with private_store(self.f.private) as store:
            report = store.get(result['report'])
            self.assertEqual(len(report['comparisons']), 16)
            self.assertEqual(len(report['unavailable']), 48)
            self.assertTrue(all(r['research_only'] and not r['publication'] for r in report['comparisons']))
            self.assertEqual(store.get(shadow.guard._name('shadowpayload', self.key))['sha256'],
                             report['payload_sha256'])
        self.f.auth['quota_remaining'] += 1
        self.f.write_auth()
        self.assertEqual(self.invoke()['stage'], 'CLAIM_CHECK')
        self.assertEqual(self.f.calls, [(17,)])
        self.assertEqual(self.f.reserved(), 1)

    def test_pins_bindings_and_quotas_before_claim(self):
        for key, wrong in [('metadata_sha256','0'*64), ('discovery_sha256','0'*64),
                           ('candidate_sha256','0'*64), ('receipt_sha256','0'*64),
                           ('bindings',{}), ('max_requests',2), ('quota_floor',14),
                           ('purpose','production'), ('expires_at',NOW.isoformat())]:
            with self.subTest(key=key), patch.dict(self.f.auth, {key:wrong}):
                self.f.write_auth()
                self.assertEqual(self.invoke()['status'], 'HOLD')
        self.f.write_auth()
        self.f.control['period']['reserved'] = 167
        self.f.control_path.write_bytes(encoded(self.f.control))
        self.assertEqual(self.invoke()['stage'], 'BUDGET')
        self.assertEqual(self.f.calls, [])
        self.assertEqual(self.f.reserved(), 167)

    def test_mismatched_participant_does_not_publish_or_retry(self):
        self.f.rows[0]['participant1Id'] += 500
        self.assertEqual(self.invoke()['stage'], 'VALIDATION')
        with private_store(self.f.private) as store:
            self.assertIsNotNone(store.get(shadow.guard._name('shadowpayload', self.key)))
            self.assertIsNone(store.get(shadow.guard._name('shadowreport', self.key)))
        self.assertEqual(self.invoke()['stage'], 'CLAIM_CHECK')
        self.assertEqual(self.f.calls, [(17,)])

    def test_unchanged_prices_in_fresh_active_snapshot(self):
        self.f.instant += timedelta(minutes=17)
        result = self.invoke()
        self.assertEqual(result['status'], 'RECORDED', result)
        self.assertEqual(result['pairs'], 16)

    def test_failure_keeps_reservation_no_secret_no_retry(self):
        with patch.object(self.f.client_type, 'retrieve', side_effect=OSError('private-key')):
            result = self.invoke()
        self.assertEqual(result['stage'], 'TRANSPORT')
        self.assertNotIn('private-key', str(result))
        self.assertEqual(self.invoke()['stage'], 'CLAIM_CHECK')
        self.assertEqual(self.f.reserved(), 1)

    def test_rollback_before_request_preserves_charge_and_never_retries(self):
        original = shadow._RequestBudgetGuard.before_request
        def rollback(budget, kind):
            self.f.instant = NOW - timedelta(minutes=5)
            return original(budget, kind)
        with patch.object(shadow._RequestBudgetGuard, 'before_request', rollback):
            result = self.invoke()
        self.assertEqual(result['reason'], 'CLOCK_REVERSED')
        self.assertEqual(self.f.calls, [])
        self.assertEqual(self.f.reserved(), 1)
        self.assertEqual(self.invoke()['stage'], 'CLAIM_CHECK')

    def test_swapped_fixture_ids_block_before_credential_access(self):
        mappings = self.f.auth['bindings']
        a, b = list(mappings)[:2]
        mappings[a], mappings[b] = mappings[b], mappings[a]
        self.f.write_auth()
        with patch.object(shadow, 'OddsPapiTournamentClient', side_effect=AssertionError):
            self.assertEqual(self.invoke()['reason'], 'FIXTURE_IDENTITY')
        self.assertEqual(self.f.reserved(), 0)

    def test_after_kickoff_with_fresh_permission_is_blocked(self):
        self.f.instant = shadow.guard._timestamp(self.freeze['receipt']['earliest_kickoff'])
        self.f.auth.update(issued_at=self.f.instant.isoformat(), quota_observed_at=self.f.instant.isoformat(),
                           expires_at=(self.f.instant+timedelta(minutes=10)).isoformat())
        self.f.write_auth()
        self.assertEqual(self.invoke()['reason'], 'WINDOW_CLOSED')
        self.assertEqual(self.f.reserved(), 0)

    def test_real_transport_single_request_with_mocked_http(self):
        from io import BytesIO
        from unittest.mock import MagicMock
        import os
        from modelfc.providers import oddspapi_tournaments as transport
        data = BytesIO(encoded(self.f.rows))
        data.status = 200
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = data
        with patch.object(shadow, 'OddsPapiTournamentClient', transport.OddsPapiTournamentClient), \
             patch.object(transport, 'build_opener', return_value=opener), \
             patch.dict(os.environ, {'ODDSPAPI_API_KEY':'test-only'}), \
             patch.object(transport, 'datetime') as dt:
            dt.now.return_value = self.f.instant
            result = self.invoke()
        self.assertEqual(result['status'], 'RECORDED', result)
        opener.open.assert_called_once()
        url = opener.open.call_args.args[0].full_url
        self.assertIn('/odds-by-tournaments?', url)
        self.assertIn('tournamentIds=17&bookmaker=fanduel', url)
        self.assertNotIn('test-only', str(result))

    def test_reviewed_alias_is_bound_to_both_participant_ids(self):
        self.assertEqual(self.invoke()['reason'], 'REVIEWED_ALIAS_REQUIRED')
        f = self.f
        i = self.freeze['candidate']['computation']['forecasts'][0]['identity']
        crosswalk = [dict(source_id=i[side]['source_team_id'], history_name=i[side]['history_name'],
                          provider_id=f.rows[0][f'participant{j}Id'],
                          provider_name=f.rows[0][f'participant{j}Name'])
                     for j, side in enumerate(('home', 'away'), 1)]
        f.auth['reviewed_aliases'][str(i['fixture_id'])] = crosswalk
        crosswalk[0]['provider_id'] += 1
        f.write_auth()
        self.assertEqual(self.invoke()['reason'], 'REVIEWED_ALIAS_REQUIRED')
        self.assertEqual(f.reserved(), 0)
        crosswalk[0]['provider_id'] -= 1
        f.write_auth()
        result = self.invoke()
        self.assertEqual(result['pairs'], 16, result)
        self.assertEqual(f.reserved(), 1)

    def dictionary(self, raw):
        from io import BytesIO
        from unittest.mock import MagicMock
        import os
        from modelfc import pl_operator_once as transport
        f = self.f
        f.auth.update(purpose=shadow.DICTIONARY, metadata_sha256=None)
        f.write_auth()
        data = BytesIO(raw)
        data.status = 200
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = data
        with patch.object(transport, 'build_opener', return_value=opener), \
             patch.object(transport, '_now', return_value=f.instant), \
             patch.dict(os.environ, {'ODDSPAPI_API_KEY':'test-only'}):
            self.assertEqual(self.invoke(check_only=True)['status'], 'PREFLIGHT_ONLY')
            opener.open.assert_not_called()
            result = self.invoke()
            self.assertEqual(self.invoke()['reason'], 'DICTIONARY_ALREADY_CLAIMED')
        opener.open.assert_called_once()
        self.assertIn('/markets?language=en&', opener.open.call_args.args[0].full_url)
        self.assertEqual(f.calls, [])
        self.assertEqual(f.reserved(), 1)
        self.assertNotIn('test-only', str(result))
        return result

    def quote_plan(self, digest):
        self.f.auth.update(purpose=shadow.WITH_DICTIONARY, metadata_sha256=digest,
                           quota_remaining=13, quota_floor=12)
        self.f.write_auth()

    def test_large_dictionary_then_independently_pinned_quote(self):
        raw = encoded(metadata()) + b' ' * (16 * 1024 * 1024)
        result = self.dictionary(raw)
        self.assertEqual(result['status'], 'DICTIONARY_RETAINED', result)
        self.assertEqual(result['source_bytes'], len(raw))
        self.quote_plan('0'*64)
        self.assertEqual(self.invoke()['status'], 'HOLD')
        self.assertEqual(self.f.reserved(), 1)
        self.quote_plan(result['metadata_sha256'])
        self.assertEqual(self.invoke(check_only=True)['status'], 'PREFLIGHT_ONLY')
        self.assertEqual(self.invoke()['status'], 'RECORDED')
        self.assertEqual(self.f.calls, [(17,)])
        self.assertEqual(self.f.reserved(), 2)

    def test_malformed_dictionary_never_admitted(self):
        result = self.dictionary(b'[{}]')
        self.assertEqual(result['stage'], 'DICTIONARY_VALIDATION')
        with private_store(self.f.private) as store:
            record = store.get(shadow._dictionary_name('manifest', self.day))
        self.quote_plan(fingerprint(encoded(record)))
        self.assertEqual(self.invoke()['reason'], 'DICTIONARY_NOT_READY')
        self.assertEqual(self.f.calls, [])

    def test_dictionary_transport_limit(self):
        with patch.dict(shadow._DictionaryClient._limits, MARKET_METADATA=100):
            result = self.dictionary(b' ' * 101)
        self.assertEqual(result['status'], 'HOLD')
        self.assertEqual(result['stage'], 'TRANSPORT')

    def test_missing_dictionary_part_blocks_quote(self):
        result = self.dictionary(encoded(metadata()))
        self.quote_plan(result['metadata_sha256'])
        (self.f.private / shadow._dictionary_name('part', self.day, 0)).unlink()
        self.assertEqual(self.invoke()['status'], 'HOLD')
        self.assertEqual(self.f.reserved(), 1)

    def test_no_implicit_fallback_to_network(self):
        self.f.auth.update(metadata_sha256=None)
        self.f.write_auth()
        self.assertEqual(self.invoke()['status'], 'HOLD')
        self.f.auth.update(purpose=shadow.DICTIONARY, metadata_day='2020-01-01')
        self.f.write_auth()
        self.assertEqual(self.invoke()['reason'], 'DICTIONARY_SCOPE')
        self.assertEqual(self.f.reserved(), 0)

    def test_backdated_dictionary_verification_blocks_quote(self):
        from modelfc.acquisition_storage import Store
        result = self.dictionary(encoded(metadata()))
        self.quote_plan(result['metadata_sha256'])
        get = Store.get

        def altered(store, name):
            record = get(store, name)
            if name == shadow._dictionary_name('ready', self.day):
                record['verified_at'] = NOW.isoformat()
            return record
        with patch.object(Store, 'get', altered):
            self.assertEqual(self.invoke()['reason'], 'DICTIONARY_TIME')
        self.assertEqual(self.f.reserved(), 1)

    def _seven_fixture_plan(self):
        from modelfc import pl_corner_research_runner as runner
        from pathlib import Path
        import tempfile
        f = self.f
        digest = self.dictionary(encoded(metadata()))['metadata_sha256']
        r = research.ResearchCaptureTests()
        r.setUp()
        self.addCleanup(r.doCleanups)
        for i, match in enumerate(r.data.payload['matches'][:8]):
            match['utcDate'] = '2026-10-18T12:00:00Z' if i < 7 else '2026-10-17T19:30:00Z'
        bundle, options = r.data.options()
        options.pop('as_of')
        day = NOW.date()+timedelta(days=1)
        options.update(next_day=True, selected_day=day)
        registry = Path(self.enterContext(tempfile.TemporaryDirectory()))
        info = registry.stat()
        auth = runner.RegistryAuthority(str(registry), info.st_dev, info.st_ino, info.st_uid)
        with patch.object(runner, 'now', return_value=NOW), patch.object(shadow.capture, 'now', return_value=NOW):
            result = runner.run_once(registry, r.store, bundle, operation_id='seven', authority=auth,
                                     sources=r.data.sources, enabled=True, **options)
        self.assertEqual(result['capture_state'], 'PAYLOAD_DURABLE_PRE_KICKOFF')
        with private_store(r.store) as store:
            candidate = store.get(shadow.capture.CANDIDATE)
            receipt = store.get(shadow.capture.RECEIPT)
        self.assertEqual(len(candidate['computation']['forecasts']), 7)
        f.instant = NOW + timedelta(hours=25,minutes=20)
        f.rows = f.rows[:7]
        mappings = {}
        for row, forecast in zip(f.rows, candidate['computation']['forecasts']):
            identity = forecast['identity']
            row.update(startTime=identity['kickoff'],participant1Name=identity['home']['history_name'],
                       participant2Name=identity['away']['history_name'])
            mappings[str(identity['fixture_id'])] = row['fixtureId']
            for m in row['bookmakerOdds']['fanduel']['markets'].values():
                for outcome in m['outcomes'].values():
                    outcome['players']['0']['changedAt'] = f.instant.isoformat()
        claim = shadow.guard._name('eplprepclaim', {'competition':'E0','day':day.isoformat()})
        with private_store(f.private) as store:
            store.put(claim, dict(authorization_sha256='b'*64,claimed_at=NOW.isoformat()))
            record = dict(authorization_sha256='b'*64, kind='FIXTURE_DISCOVERY', started_at=NOW.isoformat(),
                          retrieved_at=NOW.isoformat(), payload_sha256=fingerprint(encoded(f.rows)),
                          payload_base64=base64.b64encode(encoded(f.rows)).decode())
            store.put(shadow.guard._name('eplprepresponse', {'claim':claim, 'kind':'FIXTURE_DISCOVERY'}),record)
        f.auth.update(purpose=shadow.PREMATCH, selected_day=day.isoformat(), capture_dir=str(r.store),
                      metadata_sha256=digest, discovery_sha256=fingerprint(encoded(record)),
                      candidate_sha256=result['candidate_sha256'], receipt_sha256=fingerprint(encoded(receipt)),
                      bindings=mappings, issued_at=f.instant.isoformat(), quota_observed_at=f.instant.isoformat(),
                      expires_at=(f.instant+timedelta(minutes=20)).isoformat(), quota_floor=1, quota_remaining=2)
        for key, bad in [('metadata_day',day.isoformat()), ('bindings',{}), ('metadata_sha256','a'*64),
                         ('quota_remaining',1), ('candidate_sha256','a'*64)]:
            with self.subTest(key=key), patch.dict(f.auth,{key:bad}):
                f.write_auth()
                self.assertEqual(self.invoke()['status'], 'HOLD')
        self.assertEqual(f.calls, [])
        f.write_auth()
        pre = self.invoke(check_only=True)
        self.assertEqual(pre.get('fixtures'), 7, pre)
        f.auth.update(issued_at=(NOW+timedelta(minutes=5)).isoformat(),
                      expires_at=(f.instant+timedelta(minutes=5)).isoformat(),
                      quota_observed_at=None, quota_remaining=None)
        f.write_auth()
        f.instant -= timedelta(hours=24)
        self.assertEqual(self.invoke(check_only=True)['fixtures'], 7)
        self.assertEqual(self.invoke()['reason'], 'NOT_DUE')
        self.assertEqual(f.calls, [])
        f.instant += timedelta(hours=24)
        return candidate, day

    def test_wrong_book_and_mixed_response_rejected(self):
        from modelfc.providers.oddspapi_saved_response import process_saved_response, ReplayError
        row = self.f.rows[0]
        books = row['bookmakerOdds']
        with self.assertRaises(ReplayError):
            process_saved_response([row], metadata(), retrieved_at=self.f.instant, bookmaker='draftkings')
        books['draftkings'] = books['fanduel']
        for book in ('draftkings', 'fanduel'):
            with self.assertRaises(ReplayError):
                process_saved_response([row], metadata(), retrieved_at=self.f.instant, bookmaker=book)

    def test_pinned_slate_bounds(self):
        for size in (0, 1, 6, 7, 10, 11):
            plan = dict(version=1, bindings=dict.fromkeys(range(size)), purpose=shadow.PREMATCH,
                        quota_remaining=None, quota_observed_at=None)
            self.assertEqual(shadow.valid_slate(plan), size == 7)
            plan.update(version=2, bookmaker='draftkings')
            self.assertEqual(shadow.valid_slate(plan), 1 <= size <= 10)
            self.assertFalse(shadow.valid_slate(dict(plan, bookmaker='invalid')))

    def test_same_day_windows_share_pins_but_never_claims(self):
        from modelfc import epl_corner_value as value
        f = self.f
        digest = self.dictionary(encoded(metadata()))['metadata_sha256']
        kickoff = min(shadow.guard._timestamp(row['startTime']) for row in f.rows)
        f.auth.update(version=2, purpose=shadow.PREMATCH, bookmaker='fanduel',
                      quota_remaining=None, quota_observed_at=None, metadata_sha256=digest)
        def select(window, minutes):
            f.auth.update(window=window, expires_at=(kickoff-timedelta(minutes=minutes-5)).isoformat())
            f.write_auth()
        select('late', 30)
        self.assertEqual(self.invoke()['reason'], 'EARLY_PIN')
        select('early', 30)
        self.assertEqual(self.invoke()['reason'], 'WINDOW_SCOPE')
        select('early', 90)
        self.assertEqual(self.invoke(check_only=True)['status'], 'PREFLIGHT_ONLY')
        self.assertEqual(self.invoke()['reason'], 'NOT_DUE')
        reports = []
        with patch('modelfc.pl_private_review.account_remaining', return_value=50):
            for window, minutes in [('early', 90), ('late', 30)]:
                select(window, minutes)
                f.instant = kickoff - timedelta(minutes=minutes)
                result = self.invoke()
                self.assertEqual(result['status'], 'RECORDED', result)
                reports.append(result['report'])
                self.assertEqual(self.invoke()['reason'], 'ALREADY_CLAIMED')
                with private_store(f.private) as store:
                    view = value._read(store, f.auth_path.read_bytes(), lambda: f.instant)
                    self.assertTrue(view['captured_pairs'])
                    self.assertIsNotNone(store.get(reports[0]))
        self.assertNotEqual(*reports)
        self.assertEqual(f.reserved(), 3)

    def test_trial_reader_switches_both_books_together(self):
        from modelfc import epl_corner_value as value
        self._seven_fixture_plan()
        plan = dict(self.f.auth, version=2, window='early', bookmaker='fanduel')
        switch = shadow.guard._timestamp(plan['expires_at']) + timedelta(minutes=55)
        late = dict(plan, window='late', expires_at=(switch+timedelta(minutes=5)).isoformat())
        files = {value._DK_PLAN: encoded(dict(plan, bookmaker='draftkings')),
                 value._PLAN.with_suffix('.late.json'): encoded(late),
                 value._DK_PLAN.with_suffix('.late.json'): encoded(dict(late, bookmaker='draftkings'))}
        with private_store(self.f.private) as store, patch.object(
                value.guard, '_local_bytes', side_effect=lambda p, *a, **kw: files[p]):
            for delta, window in [(-1, 'early'), (0, 'late')]:
                view = value._trial(store, encoded(plan), switch + timedelta(seconds=delta))
                self.assertEqual(view['window'], window)
                self.assertEqual(view['status'], 'NOT_CAPTURED')
            files[value._DK_PLAN] = encoded(dict(plan, bookmaker='draftkings', metadata_sha256='0'*64))
            with self.assertRaises(ValueError):
                value._trial(store, encoded(plan), switch)

    def test_dual_book_private_review(self):
        from modelfc import epl_corner_value as value
        from modelfc.providers.oddspapi_tournaments import request_parameters, TournamentRejected
        self._seven_fixture_plan()
        f = self.f
        f.auth.update(version=2, bookmaker='fanduel')
        f.write_auth()
        primary = f.auth_path.read_bytes()
        self.assertEqual(request_parameters((17,), bookmaker='draftkings')['bookmaker'], 'draftkings')
        with self.assertRaises(TournamentRejected):
            request_parameters((17, 18), bookmaker='draftkings')
        with patch('modelfc.pl_private_review.account_remaining', return_value=3):
            self.assertEqual(self.invoke()['status'], 'RECORDED')
        f.auth.update(bookmaker='draftkings')
        f.write_auth()
        second = f.auth_path.read_bytes()
        with private_store(f.private) as store:
            partial = value._combined(store, primary, second, lambda: f.instant)
            self.assertEqual(partial['books']['draftkings']['status'], 'NOT_CAPTURED')
            self.assertEqual(partial['status'], 'OK')
        for row in f.rows:
            books = row['bookmakerOdds']
            books['draftkings'] = books.pop('fanduel')
            for market in books['draftkings']['markets'].values():
                for outcome in market['outcomes'].values():
                    outcome['players']['0']['changedAt'] = (f.instant - timedelta(hours=4)).isoformat()

        class DK(f.client_type):
            def retrieve(self, ids, *, bookmaker):
                if bookmaker != 'draftkings':
                    raise AssertionError('wrong book')
                return super().retrieve(ids)

        with patch.object(shadow, 'OddsPapiTournamentClient', DK), patch(
                'modelfc.pl_private_review.account_remaining', return_value=2) as quota:
            result = self.invoke()
            quota.assert_called_once_with('draftkings')
        self.assertEqual(result['status'], 'RECORDED', result)
        self.assertEqual(self.invoke()['reason'], 'ALREADY_CLAIMED')
        self.assertEqual(f.calls, [(17,), (17,)])
        with private_store(f.private) as store:
            both = value._combined(store, primary, second, lambda: f.instant)
            self.assertEqual(both['books']['draftkings']['status'], 'OK')
            self.assertEqual(both['captured_pairs'], 2 * partial['captured_pairs'])
            self.assertEqual(len(both['offers']), 3)
            self.assertLess(len(encoded(both)), 16000)
            self.assertTrue(all('snapshot_prices' not in row for row in both['fixtures']))
            self.assertEqual(len({(r['home'], r['side']) for r in both['offers']}), 3)
            cutoff = value.timestamp(partial['offers'][0]['expires_at'])
            later = value._combined(store, primary, second, lambda: cutoff)
            self.assertTrue(later['offers'])
            self.assertEqual({o['bookmaker'] for o in later['offers']}, {'draftkings'})
            self.assertFalse(value._combined(store, primary, second,
                             lambda: f.instant + timedelta(minutes=5))['offers'])
            with self.assertRaises(ValueError):
                value._combined(store, primary, encoded(dict(f.auth, candidate_sha256='a'*64)), lambda: f.instant)

    def test_choose_highest_qualified_price_without_combining_books(self):
        from modelfc import epl_corner_value as value
        row = dict(home='A', away='B', side='HOME', team='A', kickoff='same', line=4.5,
                   direction='over', model_probability=.7, decimal_odds=1.8, edge=.12,
                   expected_profit=.26, bookmaker='fanduel')
        better = dict(row, bookmaker='draftkings', decimal_odds=1.9, edge=.1, expected_profit=.33)
        for rows in ([row, better], [better, row]):
            self.assertEqual(value._best(rows), [dict(better, rank=1)])

    def test_saved_offer_boundaries(self):
        from modelfc import epl_corner_value as value
        candidate, _ = self._seven_fixture_plan()
        f = self.f
        with patch('modelfc.pl_private_review.account_remaining', return_value=2):
            result = self.invoke()
        with private_store(f.private) as store:
            report = store.get(result['report'])
            key = dict(day=f.auth['selected_day'], competition='E0', bookmaker='fanduel')
            payload = store.get(shadow.guard._name('shadowpayload', key))
        forecasts = candidate['computation']['forecasts']
        review = report['private_review']
        fixture = next(row for row in review['fixtures'] if row['candidates'])
        picks = fixture['candidates']
        pair = next(c for c in report['comparisons']
                    if c['comparison_sha256'] == picks[0]['comparison_sha256'])
        rows = value._json(base64.b64decode(payload['payload_base64']))
        raw = next(row for row in rows if row['fixtureId'] == fixture['fixture'])
        book = raw['bookmakerOdds']['fanduel']
        market = book['markets'][pair['market_id']]
        players = [o['players']['0'] for o in market['outcomes'].values()]

        def project():
            self.assertEqual(rows, value._json(base64.b64decode(payload['payload_base64'])))
            return value._project(f.auth, report, payload, forecasts, lambda: f.instant)

        def reject():
            # Exercise the inner projection guard after the outer payload pin check.
            altered = dict(payload, payload_base64=base64.b64encode(encoded(rows)).decode())
            with self.assertRaises(ValueError):
                value._project(f.auth, report, altered, forecasts, lambda: f.instant)

        self.assertTrue(project()['offers'])
        for layer in (raw, book, market, *players):
            with patch.dict(layer, staleOdds=True):
                reject()
        for outcome in market['outcomes'].values():
            with patch.dict(outcome, players={}):
                reject()
        for field in ('changedAt', 'bookmakerChangedAt'):
            future = (f.instant + timedelta(seconds=1)).isoformat()
            with patch.dict(players[0], {field: future}):
                reject()
        for price in (0, -1, 1, None):
            with patch.dict(players[0], price=price):
                reject()
        with patch.dict(fixture, candidates=picks + [picks[0]]):
            reject()
        rows.append(raw)
        reject()
        rows.pop()
        self.assertTrue(project()['offers'])

    def test_partial_change_expiry_preserves_live_offers(self):
        from modelfc import epl_corner_value as value
        candidate, _ = self._seven_fixture_plan()
        f = self.f
        old = f.instant - timedelta(minutes=12)
        for market in f.rows[0]['bookmakerOdds']['fanduel']['markets'].values():
            for outcome in market['outcomes'].values():
                outcome['players']['0']['changedAt'] = old.isoformat()
        with patch('modelfc.pl_private_review.account_remaining', return_value=2):
            result = self.invoke()
        with private_store(f.private) as store:
            report = store.get(result['report'])
            key = dict(day=f.auth['selected_day'], competition='E0', bookmaker='fanduel')
            payload = store.get(shadow.guard._name('shadowpayload', key))
        forecasts = candidate['computation']['forecasts']
        review = report['private_review']
        cutoff = old + timedelta(minutes=15)
        current = value._project(f.auth, report, payload, forecasts, lambda: cutoff)
        self.assertEqual(current['current_pairs'], current['captured_pairs'])
        review['policy'] = value._V1
        pairs = {c['comparison_sha256']: c for c in report['comparisons']}
        for row in review['fixtures']:
            for pick in row['candidates']:
                sides = pairs[pick['comparison_sha256']]['sides']
                changed = min(value.timestamp(q[k]) for q in sides.values()
                              for k in ('changed_at', 'bookmaker_changed_at') if q[k])
                pick['expires_at'] = (changed + timedelta(minutes=15)).isoformat()
        before = value._project(f.auth, report, payload, forecasts, lambda: f.instant)
        partial = value._project(f.auth, report, payload, forecasts, lambda: cutoff)
        self.assertLess(partial['current_pairs'], before['current_pairs'])
        self.assertTrue(partial['offers'])
        self.assertEqual(before['snapshot_offers'], partial['snapshot_offers'])
        self.assertTrue(all(value.timestamp(o['expires_at']) > cutoff for o in partial['offers']))

    def test_seven_next_day_fixtures_one_request_and_prior_dictionary(self):
        candidate, day = self._seven_fixture_plan()
        f = self.f
        with patch('modelfc.pl_private_review.account_remaining', return_value=2) as quota:
            result = self.invoke()
            quota.assert_called_once()
        self.assertEqual(result['status'], 'RECORDED', result)
        with private_store(f.private) as store:
            report = store.get(result['report'])
            from modelfc import epl_corner_value as value
            with patch.object(store, "get", return_value=None):
                pending = value._read(store, f.auth_path.read_bytes(), lambda: f.instant)
                self.assertEqual(pending["status"], "NOT_CAPTURED")
                self.assertEqual(pending["offers"], [])
            view = value._read(store, f.auth_path.read_bytes(), lambda: f.instant)
            self.assertEqual(sum(len(row["unavailable"]) + len(row["snapshot_prices"])
                                 for row in view["fixtures"]), 56)
            self.assertEqual(len(view["fixtures"]), 7)
            self.assertEqual(view["current_pairs"], result["pairs"])
            self.assertEqual(view["status"], "OK")
            self.assertEqual([r["rank"] for r in view["offers"]], [1, 2, 3])
            profits = [r["expected_profit"] for r in view["offers"]]
            self.assertEqual(profits, sorted(profits, reverse=True))
            self.assertNotIn(b"sha256", encoded(view))
            self.assertNotIn(b"payload", encoded(view))
            self.assertLess(len(encoded(view)), 50000)
            cutoff = value.timestamp(view["offers"][0]["expires_at"])
            expired = value._read(store, f.auth_path.read_bytes(), lambda: cutoff)
            self.assertEqual(expired["offers"], [])
            self.assertEqual(expired["status"], "EXPIRED")
            self.assertEqual(expired["snapshot_offers"], view["offers"])
            with self.assertRaises(ValueError):
                value._read(store, f.auth_path.read_bytes() + b" ", lambda: f.instant)
            with self.assertRaises(ValueError):
                value._read(store, f.auth_path.read_bytes(), lambda: f.instant - timedelta(seconds=1))
            key = dict(day=day.isoformat(), competition="E0", bookmaker="fanduel")
            payload = store.get(shadow.guard._name("shadowpayload", key))
            forecasts = candidate["computation"]["forecasts"]

            def project():
                return value._project(f.auth, report, payload, forecasts, lambda: f.instant)

            with patch.dict(report["comparisons"][0], {"line": 99}):
                with self.assertRaises((ValueError, KeyError)):
                    project()
            review = report["private_review"]
            picks = [p for row in review["fixtures"] for p in row["candidates"]]
            with patch.dict(picks[0], {"expected_profit": 42}):
                with self.assertRaises(ValueError):
                    project()
            with patch.dict(review["fixtures"][0], {"state": "MISSING_FIXTURE"}):
                with self.assertRaises(ValueError):
                    project()
            with patch.dict(review, {"policy": "unknown"}):
                with self.assertRaises(ValueError):
                    project()
            # The isolated collector expires from the oldest change on either side.
            review["policy"] = value._V1
            for pick in picks:
                pair = next(c for c in report["comparisons"]
                            if c["comparison_sha256"] == pick["comparison_sha256"])
                oldest = min(value.timestamp(side[k]) for side in pair["sides"].values()
                             for k in ("changed_at", "bookmaker_changed_at") if side[k])
                pick["expires_at"] = (oldest + timedelta(minutes=15)).isoformat()
            self.assertEqual(project()["status"], "OK")
            late = value._project(f.auth, report, payload, forecasts,
                                  lambda: f.instant + timedelta(minutes=15))
            self.assertEqual(late["offers"], [])
            self.assertEqual(late["status"], "EXPIRED")
        self.assertEqual(len(report['private_review']['fixtures']), 7)
        self.assertFalse(report['publication_allowed'])
        self.assertEqual(self.invoke()['stage'], 'CLAIM_CHECK')
        self.assertEqual(f.calls, [(17,)])
