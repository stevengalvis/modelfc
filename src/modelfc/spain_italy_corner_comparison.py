"""Opt-in private comparison of frozen SP1/I1 corners with saved FanDuel prices."""
import argparse
import math
from pathlib import Path
import sys

from modelfc import quote_freshness, spain_italy_odds_binding
from modelfc.acquisition_planner import BOOKMAKER, utc
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.btts_market_data import DECIMAL_AMERICAN_ODDS_TOLERANCE
from modelfc.corner_markets import american_odds_terms
from modelfc.history_coverage import timestamp
from modelfc.oddspapi_market_inventory import MAX_METADATA_BYTES, _metadata_parts
from modelfc.pinned_evidence import read_pinned
from modelfc.providers.oddspapi_saved_response import MAX_RESPONSE_BYTES, _json, process_saved_response
from modelfc.spain_italy_corner_capture import SEMANTICS
from modelfc.spain_italy_corner_forecast import VERSION as FORECAST_VERSION
from modelfc.spain_italy_corner_settlement import SIDES, _prediction

VERSION = 'sp1-i1-private-corner-comparison-v1'
LIMITS = dict(capture=2_000_000, discovery=2_000_000, review=2_000_000,
              response=MAX_RESPONSE_BYTES, metadata=MAX_METADATA_BYTES)
ERRORS = (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, OSError,
          RecursionError, StopIteration)
MARKET_TYPES = dict(home='teamtotals-corners-team1', away='teamtotals-corners-team2')


class ComparisonRejected(ValueError):
    """Fixed diagnostic for rejected comparison evidence."""


def _require(condition, reason):
    if not condition:
        raise ComparisonRejected(reason)


def _report(state, **fields):
    return dict(version=VERSION, state=state, research_only=True, live=False,
                publication_allowed=False, provider_requests=0, **fields)


def _forecast(saved, retrieved):
    record = saved['forecast']
    evidence = dict(record)
    evidence_pin = evidence.pop('evidence_sha256')
    receipt, completion = saved['receipt'], saved['completion']
    _require(saved['research_only'] is True and saved['publication_allowed'] is False
             and type(saved['provider_requests']) is int and saved['provider_requests'] == 0
             and record['version'] == FORECAST_VERSION and record['live'] is False
             and record['validated'] is False and record['skip_reasons'] == []
             and type(record['provider_requests']) is int and record['provider_requests'] == 0
             and record['market_qualification'] == 'UNQUALIFIED'
             and evidence_pin == fingerprint(encoded(evidence))
             and completion['semantics'] == SEMANTICS
             and completion['receipt_sha256'] == fingerprint(encoded(receipt)),
             'CAPTURE_REJECTED')
    _require(timestamp(completion['receipt_durable_at']) < retrieved, 'CAPTURE_AFTER_PRICES')
    _prediction(record)
    return record


def _price(quote, retrieved):
    _require(quote['bookmaker'] == BOOKMAKER and quote['player_id'] == '0'
             and quote['status'] == 'AVAILABLE' and quote['active'] is True
             and (quote['stale_odds'] is None or quote['stale_odds'] is False), 'QUOTE_UNAVAILABLE')
    _require(quote['changed_at'] is not None, 'QUOTE_UNDATED')
    for key in ('changed_at', 'bookmaker_changed_at'):
        if quote[key] is not None:
            _require(quote_freshness.valid_change(timestamp(quote[key]), retrieved), 'QUOTE_FUTURE')
    decimal = quote['decimal_odds']
    _require(type(decimal) in (float, int) and math.isfinite(decimal) and decimal > 1,
             'INVALID_PRICE')
    if quote['american_odds'] is not None:
        profit, _ = american_odds_terms(int(quote['american_odds']))
        _require(math.isclose(decimal, 1 + profit, rel_tol=0,
                              abs_tol=DECIMAL_AMERICAN_ODDS_TOLERANCE), 'PRICE_CONTRADICTION')
    return 1 / decimal


def _check_stale_flag(source):
    _require(source.get('staleOdds', False) is False, 'STALE_OR_INVALID_FLAG')


def _rows(record, fixture, raw_fixture, metadata, retrieved):
    markets, _ = _metadata_parts(metadata)
    book = raw_fixture['bookmakerOdds'][BOOKMAKER]
    _check_stale_flag(raw_fixture)
    _check_stale_flag(book)
    present = {market['market_id'] for market in fixture['present_markets']}
    diagnostics = fixture['metadata_diagnostics']
    _require(not any(d['status'] == 'MISSING_METADATA' for d in diagnostics),
             'UNMAPPED_MARKET')
    rows = []
    for side in SIDES:
        team = record['prediction'][side]
        for frozen in team['lines']:
            line = frozen['line']
            ids = [str(m['marketId']) for m in markets if str(m['marketId']) in present
                   and m['marketType'] == MARKET_TYPES[side] and m['period'] == 'fulltime'
                   and m['handicap'] == line]
            _require(len(ids) == 1, 'MARKET_MISSING_OR_AMBIGUOUS')
            market_id = ids[0]
            _check_stale_flag(book['markets'][market_id])
            _require(not any(d['market_id'] == market_id for d in diagnostics),
                     'UNMAPPED_OUTCOME')
            quotes = [q for q in fixture['prices'] if q['market_id'] == market_id]
            _require(len(quotes) == 2 and {q['outcome'] for q in quotes} == {'Over', 'Under'}
                     and len({q['outcome_id'] for q in quotes}) == 2, 'PAIR_MISSING_OR_AMBIGUOUS')
            _require(all(q['main_line'] is None or type(q['main_line']) is bool for q in quotes)
                     and quotes[0]['main_line'] is quotes[1]['main_line'], 'MAIN_LINE_CONFLICT')
            _require(all(type(frozen[k]) in (float, int) and 0 <= frozen[k] <= 1
                         for k in ('under', 'equal'))
                     and frozen['equal'] == 0
                     and math.isclose(frozen['over'] + frozen['under'], 1, rel_tol=0, abs_tol=1e-12),
                     'INVALID_FROZEN_PROBABILITIES')
            implied = {q['outcome']: _price(q, retrieved) for q in quotes}
            total = sum(implied.values())
            for q in sorted(quotes, key=lambda quote: quote['outcome']):
                direction = q['outcome'].lower()
                model = frozen[direction]
                market = implied[q['outcome']] / total
                rows.append(dict(team_side=side, team=team['team'], line=line, direction=direction,
                                 model_probability=model, no_vig_market_probability=market,
                                 no_vig_probability_difference=model - market, quote=q))
    return rows


def compare(capture, discovery, review, response, metadata, *, pins, retrieved_at, as_of,
            enabled=False):
    """Compare exact pinned bytes using the supplied historical evaluation clock."""
    if enabled is not True:
        return _report('DISABLED')
    try:
        inputs = (capture, discovery, review, response, metadata)
        _require(all(type(raw) is bytes and 0 < len(raw) <= limit
                     for raw, limit in zip(inputs, LIMITS.values()))
                 and pins == {name: fingerprint(raw) for name, raw in zip(LIMITS, inputs)},
                 'SOURCE_PIN_REJECTED')
        evaluated, retrieved = utc(as_of), utc(retrieved_at)
        _require(quote_freshness.fresh(retrieved, evaluated), 'RETRIEVAL_STALE_OR_FUTURE')
        bound = spain_italy_odds_binding.bind(
            capture, discovery, review, pins=[pins[name] for name in ('capture', 'discovery', 'review')],
            as_of=evaluated, enabled=True)
        saved = _json(capture)
        record = _forecast(saved, retrieved)
        payload, definitions = _json(response), _json(metadata)
        observation = process_saved_response(payload, definitions, retrieved_at=retrieved)
        fixtures = [f for f in observation['fixtures'] if f['fixture_id'] == bound['quote_fixture_id']]
        _require(len(fixtures) == 1, 'PRICE_FIXTURE_MISSING')
        fixture = fixtures[0]
        discovered = next(f for f in _json(discovery) if f['fixtureId'] == bound['quote_fixture_id'])
        _require(fixture['competition'] == bound['competition']
                 and fixture['tournament_id'] == discovered['tournamentId']
                 and timestamp(fixture['kickoff_utc']) == timestamp(discovered['startTime'])
                 and fixture['fixture_status_id'] == 0 and fixture['has_odds'] is True
                 and (fixture['home_provider_team_id'], fixture['away_provider_team_id'],
                      fixture['home_team'], fixture['away_team']) ==
                 tuple(discovered[key] for key in ('participant1Id', 'participant2Id',
                                                   'participant1Name', 'participant2Name')),
                 'PRICE_FIXTURE_REJECTED')
        raw_fixtures = payload if isinstance(payload, list) else [payload]
        raw_fixture = next(f for f in raw_fixtures if f['fixtureId'] == bound['quote_fixture_id'])
        rows = _rows(record, fixture, raw_fixture, definitions, retrieved)
        return _report('RESEARCH_ONLY', competition=bound['competition'], fixture=record['fixture'],
                       quote_fixture_id=bound['quote_fixture_id'], bookmaker=BOOKMAKER,
                       forecast_sha256=saved['forecast_sha256'], source_pins=dict(pins),
                       retrieved_at=retrieved.isoformat(), as_of=evaluated.isoformat(),
                       rows=rows)
    except ComparisonRejected as exc:
        return _report('HOLD', reason=str(exc))
    except ERRORS:
        return _report('HOLD', reason='EVIDENCE_REJECTED')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enabled', action='store_true')
    parser.add_argument('--as-of')
    parser.add_argument('--retrieved-at')
    for name in LIMITS:
        parser.add_argument('--' + name, type=Path)
        parser.add_argument('--' + name + '-sha256')
    args = vars(parser.parse_args(argv))
    output = _report('DISABLED')
    if args['enabled']:
        try:
            pins = {name: args[name + '_sha256'] for name in LIMITS}
            inputs = [read_pinned(args[name], pins[name], limit) for name, limit in LIMITS.items()]
            output = compare(*inputs, pins=pins, retrieved_at=timestamp(args['retrieved_at']),
                             as_of=timestamp(args['as_of']), enabled=True)
        except ERRORS:
            output = _report('HOLD', reason='EVIDENCE_REJECTED')
    sys.stdout.buffer.write(encoded(output) + b'\n')
    return int(output['state'] == 'HOLD')


if __name__ == '__main__':
    raise SystemExit(main())
