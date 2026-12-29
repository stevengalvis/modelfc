from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch, MagicMock
import os

from modelfc.acquisition_storage import encoded
from modelfc.pl_private_review import account_remaining, shortlist
from tests.test_pl_calendar import NOW


class ReviewTests(TestCase):
    def test_account_contract(self):
        sub = dict(subscription_id='one', is_active=True, sport_ids=[10], bookmakers={'fanduel':{}},
                   request_limit=250, request_count=170)
        with patch.dict(os.environ, ODDSPAPI_API_KEY='test'), patch('urllib.request.build_opener') as build:
            for change in ({}, {'request_count':True}, {'is_active':False}, {'sport_ids':[11]},
                           {'bookmakers':{}}, {'request_limit':10}):
                data = BytesIO(encoded(dict(current_subscription_id='one',subscriptions=[dict(sub, **change)])))
                data.status = 200
                opener = MagicMock()
                opener.open.return_value.__enter__.return_value = data
                build.return_value = opener
                if change:
                    with self.assertRaisesRegex(ValueError, 'ACCOUNT_UNVERIFIED'):
                        account_remaining()
                else:
                    self.assertEqual(account_remaining(),80)
                opener.open.assert_called_once()
                self.assertIn('/v4/account?', opener.open.call_args.args[0].full_url)

    def test_private_screen(self):
        kickoff = NOW+timedelta(hours=1)
        targets = {'f':(None,None,None,kickoff,('A','B'),None)}
        def pair(line, p, price=1.8, us='-125', opposite=2.0):
            sides = {}
            for k, prob, odds in [('over',p,price),('under',1-p,opposite)]:
                sides[k] = dict(changed_at=NOW.isoformat(), bookmaker_changed_at=None, decimal_odds=odds,
                                implied_probability=1/odds,model_probability=prob,
                                hypothetical_unit_expected_profit=prob*odds-1)
            record = dict(fixture={'quote_fixture_id':'f'}, team_side='HOME', team='A', line=line,
                          sides=sides, market_id=str(line),overround=1/price+1/opposite,
                          as_of=NOW.isoformat(),comparison_sha256='x')
            quotes = [SimpleNamespace(outcome=k,player_id='0',market_id=str(line),line=line,
                                      decimal_odds=sides[k]['decimal_odds'],
                                      american_odds=us if k=='over' else '+100') for k in sides]
            return record, quotes

        def review(entries, at=NOW):
            fixture = SimpleNamespace(identity=SimpleNamespace(fixture_id='f'),
                                      quotes=[q for _,rows in entries for q in rows])
            report = dict(comparisons=[r for r,_ in entries], missing=[])
            return shortlist(targets,report,SimpleNamespace(fixtures=[fixture], retrieved_at=NOW),at)['fixtures'][0]
        entries = [pair(3.5,.65),pair(4.5,.68)]
        self.assertEqual([p['line'] for p in review(entries)['candidates']], [4.5])
        self.assertEqual(review(entries[:1])['state'], 'PRIVATE_CANDIDATE')
        self.assertEqual(review([pair(3.5,.649)])['state'], 'NO_QUALIFIER')
        self.assertEqual(review([pair(3.5,.80,1.4,'-250')])['state'], 'NO_QUALIFIER')
        self.assertEqual(review([pair(3.5,.65,1.5,'-200')])['state'], 'NO_QUALIFIER')
        self.assertEqual(review([pair(3.5,.66,1.6,'-167',3.0)])['state'], 'NO_QUALIFIER')
        self.assertEqual(review(entries,NOW+timedelta(minutes=5))["state"], "NO_FRESH_PAIRS")
        self.assertEqual(review(entries,NOW+timedelta(minutes=15))['state'], 'NO_FRESH_PAIRS')
        with self.assertRaises(ValueError):
            review(entries,kickoff)
