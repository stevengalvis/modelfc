"""Synthetic provider discovery only. No genuine mappings."""
from datetime import timedelta, timezone
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.history_coverage import timestamp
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


def resign_forecast(record, **fixture_updates):
    updated_fixture = dict(record['forecast']['fixture'], **fixture_updates)
    updated_forecast = dict(record['forecast'], fixture=updated_fixture)
    return dict(record, forecast=updated_forecast,
                forecast_sha256=fingerprint(encoded(updated_forecast)))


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

    def test_swapped_participants_regression(self):
        for code in ('SP1', 'I1'):
            record, item, config = sample(code)
            f = record['forecast']['fixture']
            cases = {
                'swapped_ids': dict(
                    participant1Id=item['participant2Id'],
                    participant2Id=item['participant1Id'],
                ),
                'swapped_ids_and_names': dict(
                    participant1Id=item['participant2Id'],
                    participant2Id=item['participant1Id'],
                    participant1Name=item['participant2Name'],
                    participant2Name=item['participant1Name'],
                ),
                'swapped_names_only': dict(
                    participant1Name=item['participant2Name'],
                    participant2Name=item['participant1Name'],
                ),
                'duplicate_home_id': dict(
                    participant2Id=item['participant1Id'],
                    participant2Name=item['participant1Name'],
                ),
                'duplicate_away_id': dict(
                    participant1Id=item['participant2Id'],
                    participant1Name=item['participant2Name'],
                ),
            }
            for label, bad in cases.items():
                with self.subTest(code=code, case=label), \
                        self.assertRaisesRegex(ValueError, '^INVALID_DISCOVERY_BINDING$'):
                    run(record, [dict(item, **bad)], config)
            swapped_record = resign_forecast(
                record,
                home_id=f['away_id'],
                away_id=f['home_id'],
            )
            with self.subTest(code=code, case='swapped_fixture_ids_in_capture'), \
                    self.assertRaisesRegex(ValueError, '^INVALID_DISCOVERY_BINDING$'):
                run(swapped_record, [item], config)

    def test_cross_league_substitutions_regression(self):
        samples = {code: sample(code) for code in ('SP1', 'I1')}
        for code, other in (('SP1', 'I1'), ('I1', 'SP1')):
            record, item, config = samples[code]
            other_record, other_item, other_config = samples[other]
            other_slug = 'italy' if code == 'SP1' else 'spain'
            cases = {
                'other_config': (record, [item], other_config),
                'other_item': (record, [other_item], config),
                'other_record': (other_record, [item], config),
                'other_config_and_item_against_capture': (
                    record,
                    [dict(item, categorySlug=other_slug, tournamentId=99992, tournamentSlug='other')],
                    dict(config, competition=other, tournament_id=99992, slug='other'),
                ),
                'mixed_cross_league_item_in_list': (record, [item, dict(other_item, fixtureId='id_other')], config),
                'wrong_category_slug': (record, [dict(item, categorySlug=other_slug)], config),
                'wrong_tournament_id': (record, [dict(item, tournamentId=99992)], config),
                'wrong_tournament_slug': (record, [dict(item, tournamentSlug='other-league')], config),
                'wrong_sport_id': (record, [dict(item, sportId=11)], config),
                'wrong_mapping_sha256': (record, [item], dict(config, mapping_sha256=other_config['mapping_sha256'])),
                'wrong_season_year': (record, [item], dict(config, season_year=config['season_year'] + 1)),
            }
            for label, args in cases.items():
                with self.subTest(code=code, other=other, case=label), \
                        self.assertRaisesRegex(ValueError, '^INVALID_DISCOVERY_BINDING$'):
                    run(*args)

    def test_ambiguous_matches_regression(self):
        for code in ('SP1', 'I1'):
            record, item, config = sample(code)
            kickoff = timestamp(record['forecast']['fixture']['kickoff'])
            used = {item['participant1Id'], item['participant2Id']}
            others = [t for t in config['teams'] if t['participant_id'] not in used]
            other_a, other_b = others[0], others[1]
            same_instant_offset = kickoff.astimezone(timezone(timedelta(hours=2))).isoformat()

            unrelated_same_kickoff = dict(
                item,
                fixtureId='id_unrelated',
                participant1Id=other_a['participant_id'],
                participant2Id=other_b['participant_id'],
                participant1Name=other_a['participant_name'],
                participant2Name=other_b['participant_name'],
            )
            result = run(record, [unrelated_same_kickoff, item], config)
            self.assertEqual(result['quote_fixture_id'], 'id123')
            self.assertEqual(result['competition'], code)

            ambiguous_cases = {
                'two_distinct_exact_matches': [item, dict(item, fixtureId='id456')],
                'duplicate_fixture_id_different_kickoff': [
                    item,
                    dict(unrelated_same_kickoff, fixtureId='id123',
                         startTime=(kickoff + timedelta(hours=1)).isoformat()),
                ],
                'overlapping_home_participant_same_kickoff': [
                    item,
                    dict(item, fixtureId='id_home_overlap',
                         participant2Id=other_a['participant_id'],
                         participant2Name=other_a['participant_name']),
                ],
                'overlapping_away_participant_same_kickoff': [
                    item,
                    dict(item, fixtureId='id_away_overlap',
                         participant1Id=other_a['participant_id'],
                         participant1Name=other_a['participant_name']),
                ],
                'duplicate_match_equivalent_tz_offset': [
                    item,
                    dict(item, fixtureId='id_offset_dup', startTime=same_instant_offset),
                ],
            }
            for label, rows in ambiguous_cases.items():
                with self.subTest(code=code, case=label), \
                        self.assertRaisesRegex(ValueError, '^INVALID_DISCOVERY_BINDING$'):
                    run(record, rows, config)

    def test_kickoff_boundary_leakage_regression(self):
        for code in ('SP1', 'I1'):
            record, item, config = sample(code)
            kickoff = timestamp(record['forecast']['fixture']['kickoff'])
            just_before = kickoff - timedelta(microseconds=1)
            just_after = kickoff + timedelta(microseconds=1)
            equivalent_offset = kickoff.astimezone(timezone(timedelta(hours=2))).isoformat()

            # Last valid instant before kickoff and equivalent offset instant succeed.
            ok_before = run(record, [item], config, at=just_before)
            self.assertEqual(ok_before['quote_fixture_id'], 'id123')
            ok_offset = run(record, [dict(item, startTime=equivalent_offset)], config, at=NOW)
            self.assertEqual(ok_offset['quote_fixture_id'], 'id123')

            # Reject at or after kickoff for as_of.
            for label, bad_at in (
                ('as_of_eq_kickoff', kickoff),
                ('as_of_after_kickoff', just_after),
                ('as_of_before_receipt_durable', timestamp(record['completion']['receipt_durable_at']) - timedelta(microseconds=1)),
            ):
                with self.subTest(code=code, case=label), \
                        self.assertRaisesRegex(ValueError, '^INVALID_DISCOVERY_BINDING$'):
                    run(record, [item], config, at=bad_at)

            # Reject discovery startTime shifted across the kickoff boundary.
            for label, delta in (
                ('start_minus_1us', timedelta(microseconds=-1)),
                ('start_plus_1us', timedelta(microseconds=1)),
                ('start_minus_1s', timedelta(seconds=-1)),
                ('start_plus_1s', timedelta(seconds=1)),
            ):
                with self.subTest(code=code, case=label), \
                        self.assertRaisesRegex(ValueError, '^INVALID_DISCOVERY_BINDING$'):
                    run(record, [dict(item, startTime=(kickoff + delta).isoformat())], config, at=NOW)

            # Reject receipts durable at kickoff even when repinned.
            late_payload = dict(record, receipt=dict(record['receipt'], payload_durable_at=kickoff.isoformat()))
            late_completion = dict(record, completion=dict(record['completion'], receipt_durable_at=kickoff.isoformat()))
            for label, bad_record in (
                ('payload_durable_at_kickoff', late_payload),
                ('receipt_durable_at_kickoff', late_completion),
            ):
                with self.subTest(code=code, case=label), \
                        self.assertRaisesRegex(ValueError, '^INVALID_DISCOVERY_BINDING$'):
                    run(bad_record, [item], config, at=just_before)
