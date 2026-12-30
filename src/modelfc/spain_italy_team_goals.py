"""Price one retained SP1/I1 team-goal selection using saved evidence."""
from datetime import datetime, timezone

from modelfc import team_goal_totals
from modelfc.acquisition_storage import encoded
from modelfc.five_league_readiness import SavedQuotes
from modelfc.goal_totals import require
from modelfc.providers.oddspapi_saved_response import _json
from modelfc.spain_italy_priced_goals import _load_frozen_report

MAX_REPORT_BYTES = 64 * 1024
MAX_BINDING_BYTES = 4096


def consume(forecast_raw: bytes, saved: SavedQuotes, *, forecast_report_sha256: str,
            team_side: str, line: float, selection: str, binding_raw: bytes,
            binding_sha256: str) -> bytes:
    """Return canonical research JSON using independent report and binding pins."""
    require(type(forecast_raw) is bytes and 0 < len(forecast_raw) <= MAX_REPORT_BYTES,
            'FORECAST_REPORT_SIZE_REJECTED')
    require(type(binding_raw) is bytes and 0 < len(binding_raw) <= MAX_BINDING_BYTES,
            'QUOTE_BINDING_SIZE_REJECTED')
    try:
        frozen = _load_frozen_report(forecast_raw, forecast_report_sha256, line)
    except (TypeError, KeyError, AttributeError, IndexError, OverflowError) as exc:
        raise ValueError('FORECAST_REPORT_REJECTED') from exc

    selected = team_goal_totals.forecast(frozen, team_side=team_side, line=line,
                                         selection=selection)
    result = _json(team_goal_totals.consume(
        frozen, selected, saved, forecast_id=frozen.record_id,
        team_forecast_id=selected.record_id, binding_raw=binding_raw,
        binding_sha256=binding_sha256, as_of=datetime.now(timezone.utc),
    ))
    result.update(forecast_report_sha256=forecast_report_sha256, validated=False,
                  provider_requests=0)
    return encoded(result)
