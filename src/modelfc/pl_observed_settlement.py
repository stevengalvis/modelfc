"""Private E0 settlement from pinned refresh observations."""
import csv
from datetime import date, datetime
import io
import re
from zoneinfo import ZoneInfo

from modelfc.acquisition_storage import encoded, fingerprint
from modelfc.history_coverage import timestamp
from modelfc.providers.oddspapi_saved_response import _json

PURPOSE = 'PRIVATE_E0_OBSERVED_SETTLEMENT_V1'
KIND = 'observed_result'
FINAL = 'OBSERVED_FINAL'
LONDON = ZoneInfo('Europe/London')
COUNTS = dict(FTHG='home_goals', FTAG='away_goals', HC='home_corners', AC='away_corners')
FIELDS = {'Div', 'Date', 'Time', 'HomeTeam', 'AwayTeam', 'FTR', *COUNTS}


def require(ok, reason='INVALID_OBSERVED_RESULT'):
    if not ok:
        raise ValueError(reason)


def _season(options):
    year = options['season_year']
    day = date.fromisoformat(options['selected_day'])
    require(options['competition'] == 'E0' and type(year) is int
            and date(year, 7, 1) <= day < date(year + 1, 7, 1))
    return f'E0_{year % 100:02d}{(year + 1) % 100:02d}.csv'


def load(state, pin, options, now):
    # The paired acquisition module owns envelope verification and local reads.
    try:
        from modelfc import pl_refresh_evidence
    except ImportError as error:
        raise ValueError('E0_REFRESH_EVIDENCE_LOADER_UNAVAILABLE') from error

    filename = _season(options)
    metadata, raw = pl_refresh_evidence.load(state, pin, as_of=now)
    require(metadata['filename'] == filename and type(raw) is bytes
            and 0 < len(raw) <= 2_000_000 and fingerprint(raw) == metadata['file_sha256']
            and timestamp(metadata['retrieved_at_utc']) <= now)

    reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
    index = {}
    try:
        fields = reader.fieldnames or []
        require(FIELDS <= set(fields) and len(set(fields)) == len(fields))
        for row in reader:
            require(row['Div'] == 'E0')
            day = datetime.strptime(row['Date'], '%d/%m/%Y').date().isoformat()
            if day == options['selected_day']:
                pair = row['HomeTeam'], row['AwayTeam']
                index.setdefault(pair, []).append(row)
    except csv.Error as error:
        raise ValueError('INVALID_OBSERVED_CSV') from error
    return metadata, index


def _counts(row):
    require(all(re.fullmatch('[0-9]{1,4}', row[field] or '') for field in COUNTS))
    counts = {name: int(row[field]) for field, name in COUNTS.items()}
    require(all(0 <= n <= 1000 for n in counts.values()))
    home, away = counts['home_goals'], counts['away_goals']
    require(row['FTR'] == ('H' if home > away else 'A' if away > home else 'D'))
    return counts


def validate(raw, pin, identity, options, receipt, observed):
    """Validate the normalized observation bound to the immutable event."""
    require(fingerprint(raw) == pin)
    value = _json(raw)
    require(encoded(value) == raw and set(value) == {
        'fixture', 'filename', 'retrieved_at', 'source_sha256', 'refresh_sha256',
        'durability_sha256', 'row', *COUNTS.values()})
    require(value['fixture'] == identity and identity['competition'] == 'E0'
            and identity['provider'] == 'football-data.org'
            and options['selected_day'] != '2026-12-30'
            and value['filename'] == _season(options)
            and value['durability_sha256'] == fingerprint(encoded(receipt)))
    for field in ('source_sha256', 'refresh_sha256'):
        require(re.fullmatch('[0-9a-f]{64}', value[field]))
    row = value['row']
    kickoff = timestamp(identity['kickoff_utc']).astimezone(LONDON)
    require(set(row) == FIELDS and row['Div'] == 'E0'
            and row['HomeTeam'] == identity['home_team'] and row['AwayTeam'] == identity['away_team']
            and datetime.strptime(row['Date'], '%d/%m/%Y').date() == kickoff.date()
            and kickoff.date().isoformat() == options['selected_day']
            and re.fullmatch('[0-9]{2}:[0-9]{2}', row['Time'] or '')
            and kickoff.utcoffset() == kickoff.replace(fold=1 - kickoff.fold).utcoffset()
            and datetime.strptime(row['Time'], '%H:%M').time() == kickoff.time()
            and kickoff < timestamp(value['retrieved_at']) <= observed)
    require(all(type(value[name]) is int and value[name] == count
                for name, count in _counts(row).items()))
    return value


def prepare_fixture(evidence, plan, records, result, intent, done, identity, now):
    from modelfc import pl_corner_research_runner as runner

    metadata, index = evidence
    fid = identity['provider_fixture_id']
    chain = runner._chain(records, plan['operation_id'], fid)
    if any(event['state'] in ('RESCHEDULED', 'POSTPONED', 'CANCELED', 'HELD_STATUS_CONFLICT')
           for event in chain):
        return 'HELD_STATUS_CONFLICT', None
    home, away = identity['home_team'], identity['away_team']
    candidates = index.get((home, away), [])
    if index.get((away, home)):
        return 'HELD_RESULT_CONFLICT', None
    if not candidates:
        return 'HELD_MISSING_RESULT', None
    if len(candidates) != 1:
        return 'HELD_AMBIGUOUS_RESULT', None

    row = {field: candidates[0][field] for field in FIELDS}
    options = intent['request']['options']
    try:
        value = dict(fixture=identity, filename=metadata['filename'], retrieved_at=metadata['retrieved_at_utc'],
                     source_sha256=metadata['file_sha256'], refresh_sha256=plan['refresh_sha256'],
                     durability_sha256=plan['durability_sha256'], row=row, **_counts(row))
        raw = encoded(value)
        pin = fingerprint(raw)
        validate(raw, pin, identity, options, result['receipt'], now)
    except (ValueError, TypeError):
        return 'HELD_INVALID_RESULT', None

    tip = chain[-1] if chain else None
    if tip and tip['state'] == FINAL and tip['transition']['source_sha256'] == pin:
        return 'EXISTING', None
    if any(event['state'] != 'PENDING' for event in chain):
        return 'HELD_RESULT_CONFLICT', None
    previous = tip['event_sha256'] if tip else None
    if previous != plan['previous'].get(fid):
        return 'HELD_CHAIN_TIP_CONFLICT', None
    for event in chain:
        prior = event['evidence']
        if timestamp(value['retrieved_at']) < timestamp(prior['retrieved_at']):
            return 'HELD_STALE_RESULT', None
        if any(prior.get(field) is not None and prior[field] != value[field]
               for field in ('home_goals', 'away_goals')):
            return 'HELD_RESULT_CONFLICT', None
    reason = 'Pinned regulation-final CSV observation' if tip else None
    transition = dict(operation_id=plan['operation_id'], fixture=identity,
                      candidate_sha256=done['candidate_sha256'], kind=KIND,
                      source_sha256=pin, previous=previous, reason=reason)
    event = runner._prepare_evidence(
        records, result, intent, done, identity, raw=raw, source_sha256=pin, kind=KIND,
        reviewed_transition_sha256=fingerprint(encoded(transition)), previous=previous,
        reason=reason, calendar_options=None, observed=now)
    require(event['state'] == FINAL)
    return 'RECORDED', event
