"""Disposable state, synthetic authorization, mocked transport; no real data."""
import base64
from datetime import datetime, timedelta, timezone, date
import json
from unittest import TestCase
from unittest.mock import patch

from modelfc import pl_operator_once as operator, guarded_acquisition as acquisition
from modelfc.acquisition_storage import private_store, AcquisitionRejected
from tests import test_guarded_acquisition as coordinator_fixtures
from tests import test_pl_acquisition_dispatch as dispatch_fixtures


class PreparationTests(TestCase):
    def setUp(self):
        self.f=coordinator_fixtures.CoordinatorTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        f=self.f
        self.enterContext(patch.object(operator,'_now',side_effect=lambda:f.instant))
        self.enterContext(patch('socket.socket',side_effect=AssertionError('network forbidden')))
        f.auth=dict(version=1,state_dir=str(f.state),private_dir=str(f.private),
            selected_day=(f.instant.date()+timedelta(days=1)).isoformat(),
            issued_at=f.instant.isoformat(),expires_at=(f.instant+timedelta(hours=1)).isoformat(),
            quota_observed_at=f.instant.isoformat(),quota_remaining=100,quota_floor=20,max_requests=2)
        f.write_auth();self.calls=[];self.fail=None
        outer=self
        class Client:
            def retrieve(self,kind,day,guard):
                guard.before_request(kind);outer.calls.append(kind)
                if outer.fail==kind:raise OSError('private transport error')
                raw=b'[]';started=f.instant;f.instant+=timedelta(seconds=4)
                guard.after_request()
                return raw,started,f.instant
        self.client=self.enterContext(patch.object(operator,'_PreparationClient',Client))

    def run_prepare(self):
        return operator.prepare(enabled=True,authorization_path=self.f.auth_path)

    def test_same_day_discovery_only_is_bounded(self):
        f = self.f
        f.auth.update(version=2, max_requests=1)
        f.write_auth()
        self.assertEqual(self.run_prepare()['status'], 'HOLD')
        f.auth.update(selected_day=f.instant.date().isoformat(), quota_remaining=20)
        f.write_auth()
        self.assertEqual(self.run_prepare()['status'], 'HOLD')
        f.auth.update(quota_remaining=21)
        f.write_auth()
        self.assertEqual(self.run_prepare()['status'], 'RETAINED_UNREVIEWED')
        self.assertEqual(self.run_prepare()['status'], 'HOLD')
        self.assertEqual(self.calls, ['FIXTURE_DISCOVERY'])
        self.assertEqual(f.reserved(), 1)

    def test_disabled_has_no_reads_or_client(self):
        with patch.object(operator,'_authorization',side_effect=AssertionError):
            self.assertEqual(operator.prepare()['status'],'DISABLED')
            self.assertEqual(operator.capture()['status'],'DISABLED')

    def test_two_calls_receipts_and_day_claim_blocks_repeat_changed_authorization(self):
        result=self.run_prepare();self.assertEqual(result['status'],'RETAINED_UNREVIEWED',result)
        self.assertEqual(result['provider_requests'],2);self.assertEqual(self.f.reserved(),2)
        with private_store(self.f.private) as store:
            for row in result['receipts']:
                receipt=store.get(row['name'])
                self.assertEqual(base64.b64decode(receipt['payload_base64']),b'[]')
                self.assertLessEqual(receipt['started_at'],receipt['retrieved_at'])
        self.f.auth['quota_remaining']=99;self.f.write_auth()
        self.assertEqual(self.run_prepare()['status'],'HOLD')
        self.assertEqual(len(self.calls),2);self.assertEqual(self.f.reserved(),2)

    def test_failure_keeps_full_reservation_and_never_retries(self):
        self.fail='FIXTURE_DISCOVERY'
        result=self.run_prepare();self.assertEqual(result['status'],'HOLD')
        self.assertNotIn('private transport error',str(result))
        self.assertEqual((len(self.calls),self.f.reserved()),(1,2))
        self.fail=None;self.assertEqual(self.run_prepare()['status'],'HOLD')
        self.assertEqual(len(self.calls),1)

    def test_shared_floor_prevents_consuming_e1_capacity(self):
        c=json.loads(self.f.control_path.read_text());c['period']['reserved']=159
        self.f.control_path.write_text(json.dumps(c))
        self.assertEqual(self.run_prepare()['status'],'HOLD')
        self.assertEqual(self.calls,[]);self.assertEqual(self.f.reserved(),159)

    def test_expiry_between_requests_holds_without_second_call(self):
        self.f.auth['expires_at']=(self.f.instant+timedelta(seconds=2)).isoformat();self.f.write_auth()
        self.assertEqual(self.run_prepare()['status'],'HOLD')
        self.assertEqual(len(self.calls),1);self.assertEqual(self.f.reserved(),2)

    def test_uncertain_claim_or_reservation_blocks_reentry(self):
        # Simulate a crash after durable reservation, before any request.
        from modelfc.corner_prospective import _RequestBudgetGuard
        reserve=_RequestBudgetGuard.reserve
        def crash(guard,count):
            reserve(guard,count);raise OSError('uncertain')
        with patch.object(_RequestBudgetGuard,'reserve',crash):
            self.assertEqual(self.run_prepare()['status'],'HOLD')
        self.assertEqual(self.run_prepare()['status'],'HOLD')
        self.assertEqual((self.calls,self.f.reserved()),([],2))

    def test_no_clock_or_endpoint_parameter(self):
        for kwargs in ({'clock':lambda:None},{'endpoint':'odds'}):
            with self.assertRaises(TypeError):operator.prepare(enabled=True,**kwargs)

    def test_london_tomorrow_at_late_summer_utc_and_dst_bounds(self):
        self.f.instant=datetime(2026,7,10,23,30,tzinfo=timezone.utc)
        self.f.auth.update(selected_day='2026-07-12',issued_at=self.f.instant.isoformat(),
            expires_at=(self.f.instant+timedelta(hours=1)).isoformat(),
            quota_observed_at=self.f.instant.isoformat())
        self.f.write_auth()
        self.assertEqual(operator._authorization(self.f.auth_path)[0]['selected_day'],'2026-07-12')
        self.f.auth['selected_day']='2026-07-11';self.f.write_auth()
        with self.assertRaises(ValueError):operator._authorization(self.f.auth_path)
        self.assertEqual(operator._midnight(date(2026,3,29)),'2026-03-29T00:00:00Z')
        self.assertEqual(operator._midnight(date(2026,3,30)),'2026-03-29T23:00:00Z')
        self.assertEqual(operator._midnight(date(2026,10,25)),'2026-10-24T23:00:00Z')
        self.assertEqual(operator._midnight(date(2026,10,26)),'2026-10-26T00:00:00Z')

    def test_utc_period_end_between_requests_preserves_charge_and_holds(self):
        self.f.instant=datetime(2026,7,31,23,59,58,tzinfo=timezone.utc)
        self.f.auth.update(selected_day='2026-08-02',issued_at=self.f.instant.isoformat(),
            expires_at=(self.f.instant+timedelta(minutes=30)).isoformat(),
            quota_observed_at=self.f.instant.isoformat())
        self.f.write_auth()
        c=json.loads(self.f.control_path.read_text())
        c['period'].update(start='2026-07-01',end='2026-08-01')
        self.f.control_path.write_text(json.dumps(c))
        with patch('modelfc.corner_prospective._now',side_effect=lambda:self.f.instant):
            self.assertEqual(self.run_prepare()['status'],'HOLD')
        # London day and authorization still valid: period alone blocked call two.
        operator._authorization(self.f.auth_path)
        self.assertEqual((len(self.calls),self.f.reserved()),(1,2))


class CaptureTests(TestCase):
    def setUp(self):
        self.f=dispatch_fixtures.DispatchTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.a=self.f.a
        self.a.auth['enabled_competitions']=['E0'];self.a.write_auth()

    def test_actual_wrapper_to_coordinator_freeze_handoff_no_repeat(self):
        # Substitute only the internal clock and transport in the synthetic test;
        # operator API exposes neither. Existing dispatch tests check ordering.
        real=acquisition.run_once
        def invoke(**kwargs):
            return real(**kwargs,clock=lambda:self.a.instant,client_type=self.a.client_type)
        with patch.object(acquisition,'run_once',side_effect=invoke),patch('socket.socket',side_effect=AssertionError):
            kwargs=dict(enabled=True,state_dir=self.a.state,private_dir=self.a.private,
                calendar_path=self.a.calendar_path,metadata_path=self.a.metadata_path,
                data_config_path=self.a.root/'unused',authorization_path=self.a.auth_path,epl_freeze=self.f.config)
            result=operator.capture(**kwargs)
            self.assertEqual(result['status'],'RECORDED',result)
            self.assertEqual(self.f.handoff()['state'],'PREPARED')
            self.assertEqual(operator.capture(**kwargs)['status'],'NO_ELIGIBLE_FIXTURES')
        self.assertEqual((self.a.reserved(),len(self.a.calls)),(1,1))

    def test_scope_and_qualification_fail_before_quotes(self):
        for failure in ('scope','qualification'):
            with self.subTest(failure=failure):
                if failure=='scope':self.a.auth['enabled_competitions']=['E1'];self.a.write_auth()
                if failure=='qualification':
                    self.a.auth['enabled_competitions']=['E0'];self.a.write_auth()
                    self.f.config['approved_contracts']=()
                result=self.a.run_acquisition(epl_one_shot=True,epl_freeze=self.f.config)
                self.assertEqual(result['status'],'REJECTED')
                self.assertEqual(self.a.calls,[])

    def test_capture_floor_rejects_before_claim(self):
        c=json.loads(self.a.control_path.read_text());c['period']['reserved']=160
        self.a.control_path.write_text(json.dumps(c))
        result=self.a.run_acquisition(epl_one_shot=True,epl_freeze=self.f.config)
        self.assertEqual(result['reason'],'EPL_SHARED_RESERVE_FLOOR')
        self.assertEqual(self.a.calls,[])
        self.assertEqual(list(self.a.private.glob('session-*')),[])


class TransportTests(TestCase):
    def test_fixed_endpoints_bound_and_secret_safe_error(self):
        from io import BytesIO
        from unittest.mock import Mock
        from urllib.error import URLError
        from urllib.parse import urlparse,parse_qs
        from datetime import date
        class Response(BytesIO):status=200
        opener=Mock();opener.open.side_effect=lambda *a,**k:Response(b'[]')
        guard=Mock()
        with patch.dict('os.environ',{'ODDSPAPI_API_KEY':'synthetic-key'}),patch.object(operator,'build_opener',return_value=opener):
            client=operator._PreparationClient()
            for kind in ('FIXTURE_DISCOVERY','MARKET_METADATA'):client.retrieve(kind,date(2026,11,6),guard)
            urls=[c.args[0].full_url for c in opener.open.call_args_list]
            self.assertEqual([urlparse(u).path for u in urls],['/v4/fixtures','/v4/markets'])
            self.assertEqual(parse_qs(urlparse(urls[0]).query)['tournamentId'],['17'])
            self.assertNotIn('hasOdds',parse_qs(urlparse(urls[0]).query))
            opener.open.side_effect=URLError('synthetic-key')
            with self.assertRaisesRegex(AcquisitionRejected,'^EPL_PREPARATION_TRANSPORT_REJECTED$'):
                client.retrieve('FIXTURE_DISCOVERY',date(2026,11,6),guard)

    def test_endpoint_specific_size_bounds_and_http_status_classes(self):
        from io import BytesIO
        from unittest.mock import Mock
        from urllib.error import HTTPError
        from datetime import date
        class Response(BytesIO):
            def __init__(self,data,status=200):super().__init__(data);self.status=status
        opener=Mock();guard=Mock()
        with patch.dict('os.environ',{'ODDSPAPI_API_KEY':'synthetic-secret-key'}),patch.object(operator,'build_opener',return_value=opener):
            client=operator._PreparationClient()
            # Historical ~10 MiB MARKET_METADATA list passes; >16 MiB rejects.
            ten_mib=b'['+b' '*9_962_677+b']'
            self.assertEqual(len(ten_mib),9_962_679)
            opener.open.side_effect=lambda *a,**k:Response(ten_mib)
            raw,_,_=client.retrieve('MARKET_METADATA',date(2026,11,6),guard)
            self.assertEqual(len(raw),9_962_679)
            opener.open.side_effect=lambda *a,**k:Response(b'['+b' '*operator.MARKET_METADATA_MAX_BYTES+b']')
            with self.assertRaisesRegex(AcquisitionRejected,'^EPL_PREPARATION_RESPONSE_OVERSIZE$'):
                client.retrieve('MARKET_METADATA',date(2026,11,6),guard)
            # FIXTURE_DISCOVERY retains 8 MiB limit.
            opener.open.side_effect=lambda *a,**k:Response(b'['+b' '*operator.MAX_BYTES+b']')
            with self.assertRaisesRegex(AcquisitionRejected,'^EPL_PREPARATION_RESPONSE_OVERSIZE$'):
                client.retrieve('FIXTURE_DISCOVERY',date(2026,11,6),guard)
            # Empty response rejects distinctly.
            opener.open.side_effect=lambda *a,**k:Response(b'')
            with self.assertRaisesRegex(AcquisitionRejected,'^EPL_PREPARATION_RESPONSE_EMPTY$'):
                client.retrieve('MARKET_METADATA',date(2026,11,6),guard)
            # HTTP 4xx and 5xx classify without leaking URL or key.
            for code,expected in ((403,'EPL_PREPARATION_HTTP_4XX'),(502,'EPL_PREPARATION_HTTP_5XX'),(302,'EPL_PREPARATION_HTTP_3XX')):
                opener.open.side_effect=HTTPError('https://api.oddspapi.io/v4/markets?apiKey=synthetic-secret-key',code,'secret-msg',{},None)
                with self.assertRaisesRegex(AcquisitionRejected,f'^{expected}$'):
                    client.retrieve('MARKET_METADATA',date(2026,11,6),guard)

    def test_http_exception_and_incomplete_read_sanitized_and_finalized(self):
        from http.client import BadStatusLine, IncompleteRead
        from unittest.mock import Mock
        from urllib.error import HTTPError
        from datetime import date
        class FailingResponse:
            status=200
            def __init__(self,exc):self.exc=exc
            def __enter__(self):return self
            def __exit__(self,*a):return False
            def read(self,size=-1):raise self.exc
        opener=Mock()
        with patch.dict('os.environ',{'ODDSPAPI_API_KEY':'synthetic-secret-key'}),patch.object(operator,'build_opener',return_value=opener):
            client=operator._PreparationClient()
            for kind in ('FIXTURE_DISCOVERY','MARKET_METADATA'):
                for label,exc in (
                    ('incomplete_read',IncompleteRead(b'partial-secret-bytes',128)),
                    ('bad_status_line',BadStatusLine('secret-status-line')),
                ):
                    with self.subTest(kind=kind,exc=label):
                        guard=Mock()
                        opener.open.side_effect=lambda *a,**k:FailingResponse(exc)
                        with self.assertRaises(AcquisitionRejected) as ctx:
                            client.retrieve(kind,date(2026,11,6),guard)
                        self.assertEqual(str(ctx.exception),'EPL_PREPARATION_TRANSPORT_REJECTED')
                        self.assertIsNone(ctx.exception.__cause__)
                        self.assertTrue(ctx.exception.__suppress_context__)
                        self.assertEqual(guard.before_request.call_count,1)
                        self.assertEqual(guard.after_request.call_count,1)
            # HTTPError classification remains distinct from HTTPException.
            guard=Mock()
            opener.open.side_effect=HTTPError('https://api.oddspapi.io/v4/fixtures?apiKey=synthetic-secret-key',429,'rate-secret',{},None)
            with self.assertRaisesRegex(AcquisitionRejected,'^EPL_PREPARATION_HTTP_4XX$'):
                client.retrieve('FIXTURE_DISCOVERY',date(2026,11,6),guard)
            self.assertEqual(guard.after_request.call_count,1)


class MetadataLimitAndSanitizedFailureTests(TestCase):
    def setUp(self):
        self.f=coordinator_fixtures.CoordinatorTests();self.f.setUp();self.addCleanup(self.f.doCleanups)
        f=self.f
        self.enterContext(patch.object(operator,'_now',side_effect=lambda:f.instant))
        self.enterContext(patch('socket.socket',side_effect=AssertionError('network forbidden')))
        f.auth=dict(version=1,state_dir=str(f.state),private_dir=str(f.private),
            selected_day=(f.instant.date()+timedelta(days=1)).isoformat(),
            issued_at=f.instant.isoformat(),expires_at=(f.instant+timedelta(hours=1)).isoformat(),
            quota_observed_at=f.instant.isoformat(),quota_remaining=100,quota_floor=20,max_requests=2)
        f.write_auth()

    def test_historical_ten_mib_market_metadata_round_trip_in_unchanged_private_store(self):
        from io import BytesIO
        from unittest.mock import Mock
        class Response(BytesIO):status=200
        # Reproduce documented 9,962,679-byte all-sports /v4/markets list payload.
        ten_mib=b'['+b' '*9_962_677+b']'
        responses=[Response(b'[]'),Response(ten_mib)]
        opener=Mock(open=Mock(side_effect=responses))
        with patch.dict('os.environ',{'ODDSPAPI_API_KEY':'synthetic-secret'}),patch.object(operator,'build_opener',return_value=opener):
            result=operator.prepare(enabled=True,authorization_path=self.f.auth_path)
        self.assertEqual(result['status'],'RETAINED_UNREVIEWED',result)
        self.assertEqual((result['provider_requests'],result['reservations_consumed'],self.f.reserved()),(2,2,2))
        with private_store(self.f.private) as store:
            receipts=[store.get(row['name']) for row in result['receipts']]
            self.assertEqual([r['kind'] for r in receipts],['FIXTURE_DISCOVERY','MARKET_METADATA'])
            self.assertEqual(len(base64.b64decode(receipts[1]['payload_base64'])),9_962_679)

    def test_sanitized_stage_and_failure_codes_preserve_conservative_accounting(self):
        from io import BytesIO
        from unittest.mock import Mock
        from urllib.error import HTTPError
        class Response(BytesIO):status=200
        cases=(
            ('fixture_oversize',[Response(b'['+b' '*operator.MAX_BYTES+b']')],
             'FIXTURE_DISCOVERY','EPL_PREPARATION_RESPONSE_OVERSIZE',1),
            ('metadata_oversize',[Response(b'[]'),Response(b'['+b' '*operator.MARKET_METADATA_MAX_BYTES+b']')],
             'MARKET_METADATA','EPL_PREPARATION_RESPONSE_OVERSIZE',2),
            ('metadata_http_5xx',[Response(b'[]'),HTTPError('https://api.oddspapi.io/v4/markets?apiKey=secret-token',503,'secret-body',{},None)],
             'MARKET_METADATA','EPL_PREPARATION_HTTP_5XX',2),
            ('metadata_non_list',[Response(b'[]'),Response(b'{"error":"secret-detail"}')],
             'MARKET_METADATA','EPL_PREPARATION_INVALID_JSON_OR_LIST',2),
            ('metadata_bad_json',[Response(b'[]'),Response(b'not-json-secret')],
             'MARKET_METADATA','EPL_PREPARATION_INVALID_JSON_OR_LIST',2),
        )
        for idx,(label,side_effects,expected_stage,expected_code,expected_requests) in enumerate(cases):
            with self.subTest(case=label):
                fx=coordinator_fixtures.CoordinatorTests();fx.setUp();self.addCleanup(fx.doCleanups)
                fx.auth=dict(version=1,state_dir=str(fx.state),private_dir=str(fx.private),
                    selected_day=(fx.instant.date()+timedelta(days=1)).isoformat(),
                    issued_at=fx.instant.isoformat(),expires_at=(fx.instant+timedelta(hours=1)).isoformat(),
                    quota_observed_at=fx.instant.isoformat(),quota_remaining=100,quota_floor=20,max_requests=2)
                fx.write_auth()
                opener=Mock(open=Mock(side_effect=side_effects))
                with patch.object(operator,'_now',side_effect=lambda:fx.instant), \
                     patch.dict('os.environ',{'ODDSPAPI_API_KEY':'secret-token'}), \
                     patch.object(operator,'build_opener',return_value=opener):
                    res=operator.prepare(enabled=True,authorization_path=fx.auth_path)
                    self.assertEqual(res['status'],'HOLD')
                    self.assertEqual(res['reason'],'PREPARATION_INCOMPLETE_OR_REJECTED')
                    self.assertEqual(res['failure_stage'],expected_stage)
                    self.assertEqual(res['failure_code'],expected_code)
                    self.assertEqual((res['provider_requests'],res['reservations_consumed'],fx.reserved()),(expected_requests,2,2))
                    self.assertNotIn('secret',str(res))
                    # Same-day claim blocks any retry.
                    retry=operator.prepare(enabled=True,authorization_path=fx.auth_path)
                    self.assertEqual((retry['status'],retry['failure_stage'],retry['failure_code']),
                                     ('HOLD','CLAIM','EPL_PREPARATION_ALREADY_CLAIMED'))
                    self.assertEqual((retry['provider_requests'],retry['reservations_consumed'],fx.reserved()),(0,0,2))

    def test_retention_readback_and_budget_floor_sanitized_codes(self):
        from io import BytesIO
        from unittest.mock import Mock
        class Response(BytesIO):status=200
        opener=Mock(open=Mock(side_effect=[Response(b'[]'),Response(b'[]')]))
        with patch.dict('os.environ',{'ODDSPAPI_API_KEY':'secret-key'}), \
             patch.object(operator,'build_opener',return_value=opener), \
             patch('modelfc.acquisition_storage.Store.get',side_effect=[None,None,None,{'tampered':True}]):
            res=operator.prepare(enabled=True,authorization_path=self.f.auth_path)
        self.assertEqual((res['status'],res['failure_stage'],res['failure_code']),
                         ('HOLD','FIXTURE_DISCOVERY','EPL_PREPARATION_RETENTION_REJECTED'))
        self.assertEqual((res['provider_requests'],res['reservations_consumed'],self.f.reserved()),(1,2,2))

        fx=coordinator_fixtures.CoordinatorTests();fx.setUp();self.addCleanup(fx.doCleanups)
        fx.auth=dict(version=1,state_dir=str(fx.state),private_dir=str(fx.private),
            selected_day=(fx.instant.date()+timedelta(days=1)).isoformat(),
            issued_at=fx.instant.isoformat(),expires_at=(fx.instant+timedelta(hours=1)).isoformat(),
            quota_observed_at=fx.instant.isoformat(),quota_remaining=100,quota_floor=20,max_requests=2)
        fx.write_auth()
        c=json.loads(fx.control_path.read_text());c['period']['reserved']=159
        fx.control_path.write_text(json.dumps(c))
        with patch.object(operator,'_now',side_effect=lambda:fx.instant):
            floor_res=operator.prepare(enabled=True,authorization_path=fx.auth_path)
        self.assertEqual((floor_res['status'],floor_res['failure_stage'],floor_res['failure_code']),
                         ('HOLD','SHARED_BUDGET','EPL_SHARED_RESERVE_FLOOR'))
        self.assertEqual((floor_res['provider_requests'],floor_res['reservations_consumed'],fx.reserved()),(0,0,159))

    def test_http_exception_during_read_holds_without_leak_or_retry(self):
        from http.client import BadStatusLine, IncompleteRead
        from io import BytesIO
        from unittest.mock import Mock
        from modelfc.corner_prospective import _RequestBudgetGuard
        class OkResponse(BytesIO):status=200
        class FailingResponse:
            status=200
            def __init__(self,exc):self.exc=exc
            def __enter__(self):return self
            def __exit__(self,*a):return False
            def read(self,size=-1):raise self.exc
        cases=(
            ('fixture_incomplete_read',[FailingResponse(IncompleteRead(b'partial-fixture-secret',64))],
             'FIXTURE_DISCOVERY',1,0),
            ('fixture_bad_status_line',[FailingResponse(BadStatusLine('secret-fixture-status'))],
             'FIXTURE_DISCOVERY',1,0),
            ('market_incomplete_read',[OkResponse(b'[{"id":"kept-fixture"}]'),FailingResponse(IncompleteRead(b'partial-market-secret',128))],
             'MARKET_METADATA',2,1),
            ('market_bad_status_line',[OkResponse(b'[{"id":"kept-fixture"}]'),FailingResponse(BadStatusLine('secret-market-status'))],
             'MARKET_METADATA',2,1),
        )
        for label,side_effects,expected_stage,expected_requests,expected_receipts in cases:
            with self.subTest(case=label):
                fx=coordinator_fixtures.CoordinatorTests();fx.setUp();self.addCleanup(fx.doCleanups)
                fx.auth=dict(version=1,state_dir=str(fx.state),private_dir=str(fx.private),
                    selected_day=(fx.instant.date()+timedelta(days=1)).isoformat(),
                    issued_at=fx.instant.isoformat(),expires_at=(fx.instant+timedelta(hours=1)).isoformat(),
                    quota_observed_at=fx.instant.isoformat(),quota_remaining=100,quota_floor=20,max_requests=2)
                fx.write_auth()
                opener=Mock(open=Mock(side_effect=side_effects))
                after_calls=[]
                orig_after=_RequestBudgetGuard.after_request
                def track_after(guard):
                    after_calls.append(True)
                    return orig_after(guard)
                with patch.object(operator,'_now',side_effect=lambda:fx.instant), \
                     patch.dict('os.environ',{'ODDSPAPI_API_KEY':'secret-api-key'}), \
                     patch.object(operator,'build_opener',return_value=opener), \
                     patch.object(_RequestBudgetGuard,'after_request',track_after):
                    res=operator.prepare(enabled=True,authorization_path=fx.auth_path)
                    self.assertEqual(res['status'],'HOLD')
                    self.assertEqual(res['reason'],'PREPARATION_INCOMPLETE_OR_REJECTED')
                    self.assertEqual(res['failure_stage'],expected_stage)
                    self.assertEqual(res['failure_code'],'EPL_PREPARATION_TRANSPORT_REJECTED')
                    self.assertEqual((res['provider_requests'],res['reservations_consumed'],fx.reserved()),(expected_requests,2,2))
                    self.assertEqual(len(after_calls),expected_requests)
                    rendered=str(res)
                    for forbidden in ('secret','partial','kept-fixture','oddspapi','https://','apiKey','BadStatusLine','IncompleteRead'):
                        self.assertNotIn(forbidden,rendered)
                    with private_store(fx.private) as store:
                        names=[p.name for p in fx.private.iterdir() if p.name.startswith('eplprepresponse-')]
                        self.assertEqual(len(names),expected_receipts)
                        if expected_receipts:
                            saved=store.get(names[0])
                            self.assertEqual(saved['kind'],'FIXTURE_DISCOVERY')
                            self.assertEqual(base64.b64decode(saved['payload_base64']),b'[{"id":"kept-fixture"}]')
                    retry=operator.prepare(enabled=True,authorization_path=fx.auth_path)
                    self.assertEqual((retry['status'],retry['failure_stage'],retry['failure_code']),
                                     ('HOLD','CLAIM','EPL_PREPARATION_ALREADY_CLAIMED'))
                    self.assertEqual((retry['provider_requests'],retry['reservations_consumed'],fx.reserved()),(0,0,2))
                    self.assertEqual(len(after_calls),expected_requests)
