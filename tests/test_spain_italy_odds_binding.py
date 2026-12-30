"""Synthetic provider discovery only. No genuine mappings."""
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modelfc.acquisition_storage import encoded, fingerprint
from modelfc import spain_italy_corner_capture as capture
from modelfc import spain_italy_corner_forecast as forecast
from modelfc.spain_italy_odds_binding import bind
from tests.test_spain_italy_corner_forecast import NOW, setup


def sample(code):
    e, raw, at, fid = setup(code)
    with TemporaryDirectory() as path, patch.object(capture, '_now', return_value=NOW), \
            patch.object(forecast, '_now', return_value=NOW):
        record = capture.capture(path, e, fid, native=raw, native_sha256=fingerprint(raw),
                                 native_retrieved_at=at, enabled=True)
    f = record['forecast']['fixture']
    teams = [dict(source_id=str(i+1000), history_name=f'Synthetic History {i}',
                  participant_id=i+500, participant_name=f'Club {i}') for i in range(20)]
    home, away = [next(t for t in teams if t['source_id'] == f[s+'_id']) for s in ('home', 'away')]
    config = dict(competition=code, mapping_sha256=e.mapping_sha256, season_year=e.season_year,
                  slug='synthetic', tournament_id=99991, teams=teams)
    item = dict(fixtureId='id123', statusId=0, startTime=f['kickoff'], sportId=10,
                tournamentId=99991, tournamentSlug='synthetic',
                categorySlug='spain' if code == 'SP1' else 'italy',
                participant1Id=home['participant_id'], participant2Id=away['participant_id'],
                participant1Name=home['participant_name'], participant2Name=away['participant_name'])
    return record, item, config


def run(record, items, config, at=NOW):
    inputs = list(map(encoded, (record, items, config)))
    return bind(*inputs, pins=list(map(fingerprint, inputs)), as_of=at, enabled=True)


class BindingTests(unittest.TestCase):
    def test_disabled(self):
        self.assertEqual(bind(None, None, None, pins=None, as_of=None)['state'], 'DISABLED')

    def test_both_leagues(self):
        with patch('socket.socket', side_effect=AssertionError):
            for code in ('SP1', 'I1'):
                record, item, config = sample(code)
                result = run(record, [item], config)
                self.assertEqual(result['quote_fixture_id'], 'id123')
                self.assertEqual(result['provider_requests'], 0)
                self.assertFalse(result['live'])

    def test_conflicts(self):
        record, item, config = sample('I1')
        for bad in (dict(statusId=1), dict(categorySlug='spain'), dict(tournamentId=8),
                    dict(participant1Name='Other'), dict(startTime=NOW.isoformat()),
                    dict(participant1Id=item['participant2Id'], participant2Id=item['participant1Id'])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                run(record, [dict(item, **bad)], config)
        for rows in ([], [item, item], [item, dict(item, fixtureId='id2')]):
            with self.assertRaises(ValueError):
                run(record, rows, config)

    def test_mapping_and_capture(self):
        record, item, config = sample('SP1')
        with self.assertRaises(ValueError):
            run(dict(record, state='LATE_EXCLUDED'), [item], config)
        with self.assertRaises(ValueError):
            run(record, [item], dict(config, teams=config['teams'][:-1]))
        with self.assertRaises(ValueError):
            run(record, [item], dict(config, teams=[config['teams'][0]]*20))
        with self.assertRaises(ValueError):
            bind(encoded(record), encoded([item]), encoded(config), pins=[], as_of=NOW, enabled=True)
