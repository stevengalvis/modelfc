"""Offline SP1/I1 discovery rehearsal. A match never authorizes a provider call."""
from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json


def require(ok):
    if not ok:
        raise ValueError('INVALID_DISCOVERY_BINDING')


def _teams(rows):
    require(type(rows) is list and len(rows) == 20)
    for field in ('source_id', 'history_name', 'participant_id', 'participant_name'):
        values = [row[field] for row in rows]
        require(len(set(values)) == len(rows))
        if field == 'participant_id':
            require(all(type(v) is int and v > 0 for v in values))
        else:
            require(all(type(v) is str and v.strip() == v and v for v in values))
    return {row['source_id']: row for row in rows}


def bind(capture, discovery, review, *, pins, as_of, enabled=False):
    """Match pinned capture output, discovery list and independent league review."""
    if enabled is not True:
        return {'state': 'DISABLED', 'provider_requests': 0}
    try:
        inputs = (capture, discovery, review)
        require(all(type(x) is bytes and 0 < len(x) <= 2_000_000 for x in inputs))
        require(pins == [fingerprint(x) for x in inputs])
        saved, fixtures, config = map(_json, inputs)
        require(saved['state'] == 'PAYLOAD_DURABLE_PRE_KICKOFF')
        forecast = saved['forecast']
        require(saved['forecast_sha256'] == fingerprint(encoded(forecast)))
        f = forecast['fixture']
        league = f['competition']
        require(league in ('SP1', 'I1') and config['competition'] == league
                and f['provider'] == 'football-data.org'
                and forecast['season_year'] == config['season_year']
                and forecast['mapping_sha256'] == config['mapping_sha256']
                and forecast['state'] == 'RESEARCH_ONLY')
        require(timestamp(forecast['frozen_at']) <= timestamp(saved['receipt']['payload_durable_at'])
                <= timestamp(saved['completion']['receipt_durable_at']) <= as_of < timestamp(f['kickoff']))
        teams = _teams(config['teams'])
        home, away = [teams[str(f[side + '_id'])] for side in ('home', 'away')]
        require(home != away and (home['history_name'], away['history_name']) == (f['home'], f['away']))
        require(type(fixtures) is list and 0 < len(fixtures) <= 380)
        ids = set()
        matches = []
        for item in fixtures:
            key = item['fixtureId']
            require(type(key) is str and key.strip() and key not in ids)
            ids.add(key)
            require(type(item['tournamentId']) is int and item['tournamentId'] > 0
                    and item['tournamentId'] == config['tournament_id']
                    and item['sportId'] == 10
                    and item['categorySlug'] == {'SP1': 'spain', 'I1': 'italy'}[league]
                    and item['tournamentSlug'] == config['slug'])
            if timestamp(item['startTime']) != timestamp(f['kickoff']):
                continue
            participants = (item['participant1Id'], item['participant2Id'])
            require(all(type(x) is int and x > 0 for x in participants))
            target = (home['participant_id'], away['participant_id'])
            if not set(target).intersection(participants):
                continue
            require(participants == target and type(item['statusId']) is int and item['statusId'] == 0
                    and item['participant1Name'] == home['participant_name']
                    and item['participant2Name'] == away['participant_name'])
            matches.append(key)
        require(len(matches) == 1)
        return dict(state='MATCHED_OFFLINE', competition=league, fixture_id=f['fixture_id'],
                    quote_fixture_id=matches[0], pins=list(pins), provider_requests=0,
                    live=False, publication_allowed=False)
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError):
        raise ValueError('INVALID_DISCOVERY_BINDING') from None


def main(argv=None):
    import argparse
    import json
    from pathlib import Path
    from modelfc.pinned_evidence import read_pinned

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enabled', action='store_true')
    parser.add_argument('--as-of')
    fields = ('capture', 'discovery', 'review')
    for name in fields:
        parser.add_argument('--' + name)
        parser.add_argument('--' + name + '-sha256')
    args = vars(parser.parse_args(argv))
    if not args['enabled']:
        print(json.dumps(dict(state='DISABLED', provider_requests=0)))
        return 0
    try:
        pins = [args[name+'_sha256'] for name in fields]
        inputs = [read_pinned(Path(args[name]), pin, 2_000_000) for name, pin in zip(fields, pins)]
        print(json.dumps(bind(*inputs, pins=pins, as_of=timestamp(args['as_of']), enabled=True)))
    except (ValueError, TypeError, OSError):
        print(json.dumps(dict(state='HOLD', provider_requests=0)))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
