"""Offline SP1/I1 shot coverage of pinned, saved Football-Data history."""

import argparse
from collections import defaultdict
from datetime import date
import json
from pathlib import Path

from modelfc.acquisition_planner import utc
from modelfc.history_coverage import (
    CoverageRejected, MAX_SOURCE_BYTES, MAX_SOURCES, timestamp, validated_sources,
)
from modelfc.matches import Venue
from modelfc.oddspapi_market_inventory import _read_regular

COMPETITIONS = ('SP1', 'I1')
SHOT_FIELDS = {
    'HS': 'shots_for', 'AS': 'shots_against',
    'HST': 'shots_on_target_for', 'AST': 'shots_on_target_against',
}


def audit_sources(competition, sources, *, before, observed_at):
    """Count eligible fixtures once; reject invalid evidence without partial output."""
    if competition not in COMPETITIONS:
        raise CoverageRejected('COVERAGE_SCOPE_REJECTED')
    observed = utc(observed_at)
    records, provenance = validated_sources(
        competition, sources, before=before, observed_at=observed,
        allow_unknown=False, validation_scope='FULL',
    )
    fixtures = [record for record in records if record.venue is Venue.HOME]
    seasons = defaultdict(list)
    for fixture in fixtures:
        if fixture.match_date < before:
            seasons[fixture.season].append(fixture)

    coverage = []
    for season, rows in sorted(seasons.items()):
        fields = {}
        for field, attribute in SHOT_FIELDS.items():
            values = [getattr(row, attribute) for row in rows]
            fields[field] = {
                'known': sum(value is not None for value in values),
                'missing': sum(value is None for value in values),
                'zero': sum(value == 0 for value in values if value is not None),
            }
        complete = sum(all(getattr(row, attribute) is not None
                           for attribute in SHOT_FIELDS.values()) for row in rows)
        coverage.append({
            'season': season, 'fixtures': len(rows),
            'complete_shot_fixtures': complete,
            'incomplete_shot_fixtures': len(rows) - complete,
            'fields': fields,
        })
    return {
        'version': 1, 'competition': competition,
        'observed_at_utc': observed.isoformat(),
        'before_date_exclusive': before.isoformat(),
        'scope': 'OBSERVED_ROWS_ONLY', 'calendar_completeness': 'NOT_ASSESSED',
        'validation_scope': 'FULL', 'provider_requests': 0,
        'eligible_fixtures': sum(len(rows) for rows in seasons.values()),
        'excluded_at_or_after_cutoff': sum(row.match_date >= before for row in fixtures),
        'sources': sorted(provenance, key=lambda source: source['filename']),
        'seasons': coverage,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--competition', required=True, choices=COMPETITIONS)
    parser.add_argument('--before', required=True, type=date.fromisoformat)
    parser.add_argument('--as-of', required=True, help='observation timestamp with timezone')
    parser.add_argument('--source', action='append', nargs=3, required=True,
                        metavar=('CSV', 'SHA256', 'RETRIEVED_AT'))
    args = parser.parse_args(argv)
    try:
        if len(args.source) > MAX_SOURCES:
            raise CoverageRejected('COVERAGE_SOURCE_LIMIT')
        sources = [(Path(path).name, _read_regular(Path(path), MAX_SOURCE_BYTES, 'SOURCE_UNAVAILABLE'),
                    pin, timestamp(retrieved)) for path, pin, retrieved in args.source]
        report = audit_sources(args.competition, sources, before=args.before,
                               observed_at=timestamp(args.as_of))
    except (OSError, ValueError, TypeError, OverflowError):
        parser.exit(1, 'SHOT_COVERAGE_REJECTED\n')
    print(json.dumps(report, sort_keys=True, allow_nan=False))


if __name__ == '__main__':
    main()
