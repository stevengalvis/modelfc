"""Build an offline SP1/I1 shooting projection from pinned saved evidence."""

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import sys

from modelfc import recent_shooting, shooting_quality
from modelfc.acquisition_storage import directory, encoded, fingerprint, read_file
from modelfc.btts_market_data import timestamp
from modelfc.goal_totals import digest, require
from modelfc.providers.oddspapi_saved_response import _json
from modelfc.si_shooting_capture import PROVIDER
from modelfc.spain_italy_goal_settlement import _result

COMPETITIONS = ('SP1', 'I1')


def _rows(store, parent, entries, competition, cutoff):
    require(type(entries) is list and entries, 'SETTLEMENT_ENTRIES_REQUIRED')
    rows = {}
    for entry in entries:
        require(type(entry) is dict and set(entry) == {
            'fixture_id', 'season_year', 'receipt', 'receipt_sha256', 'result_file', 'result_sha256',
        }, 'SETTLEMENT_ENTRY_REJECTED')
        receipt = entry['receipt']
        require(type(receipt) is dict and set(receipt) == {'key', 'sha256', 'observed_at'},
                'SETTLEMENT_RECEIPT_REJECTED')
        result_pin = entry['result_sha256']
        raw = read_file(parent, entry['result_file'], 8192)
        result = _result(raw, result_pin)
        fixture = result.fixture
        require(fixture.competition == competition and fixture.provider == PROVIDER
                and fixture.fixture_id == entry['fixture_id']
                and result.retrieved_at <= cutoff, 'SETTLEMENT_EVIDENCE_REJECTED')
        row = recent_shooting.settle(
            store, receipt, entry['receipt_sha256'], raw, result_sha256=result_pin,
            season=entry['season_year'], enabled=True,
        )
        require(row['fixture_id'] not in rows or rows[row['fixture_id']] == row,
                'SETTLEMENT_FIXTURE_CONFLICT')
        rows[row['fixture_id']] = row
    return [rows[fixture_id] for fixture_id in sorted(rows)]


def run(store=None, manifest=None, *, manifest_sha256=None, enabled=False):
    """Return canonical projection bytes or raise when an enabled batch is held."""
    if enabled is not True:
        return encoded(dict(state='DISABLED', provider_requests=0))
    require(store is not None and manifest is not None, 'SETTLEMENT_INPUTS_REQUIRED')
    digest(manifest_sha256)
    manifest = Path(manifest)
    parent = directory(manifest.parent)
    try:
        raw = read_file(parent, manifest.name, 1024 * 1024)
        require(fingerprint(raw) == manifest_sha256, 'SETTLEMENT_MANIFEST_PIN_REJECTED')
        request = _json(raw)
        require(type(request) is dict and set(request) == {'competition', 'as_of', 'entries'},
                'SETTLEMENT_MANIFEST_REJECTED')
        competition = request['competition']
        require(competition in COMPETITIONS, 'SETTLEMENT_COMPETITION_REJECTED')
        cutoff = timestamp(request['as_of'])
        now = datetime.now(timezone.utc)
        require(cutoff <= now, 'SETTLEMENT_CUTOFF_IN_FUTURE')
        rows = _rows(store, parent, request['entries'], competition, cutoff)
    finally:
        os.close(parent)
    raw = encoded(dict(version=recent_shooting.VERSION, competition=competition,
                       as_of=cutoff.isoformat(), rows=rows))
    shooting_quality._prospective(raw, competition, now)
    return raw


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enabled', action='store_true')
    parser.add_argument('--store', type=Path)
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--manifest-sha256')
    args = parser.parse_args(argv)
    try:
        projection = run(**vars(args))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
        print(encoded(dict(state='HELD', provider_requests=0)).decode(), file=sys.stderr)
        return 1
    sys.stdout.buffer.write(projection)
    return 0


if __name__ == '__main__':
    sys.exit(main())
