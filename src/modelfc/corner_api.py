"""FastAPI boundary for the Model FC V1 corner-analysis API."""

from datetime import date, datetime, timezone
import os
import re
from pathlib import Path
from typing import Any, Literal

from modelfc.research_performance_schema import ResearchPerformanceResponse

from fastapi import FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import hashlib
import json
from modelfc.team_intelligence import (
    TeamList, TeamProfile, InsightList, TeamIntelligenceError, load_population, BY_ID,
)
from pydantic import BaseModel, Field

from modelfc.corner_analysis import MAX_MARKETS_PER_ANALYSIS, CornerMarketRequest
from modelfc.corner_analysis_store import analyze_and_store, load_analysis
from modelfc.corner_capabilities import public_api_capabilities
from modelfc.corner_prospective_read import (
    read_opportunities, read_opportunity, read_performance, read_predictions,
    read_recommendations, read_recorded_offers, read_shortlist, read_alternatives,
)
from modelfc.ledger_storage import LedgerError, LedgerStorageUnavailable
from modelfc.btts_research import BttsResearchResponse, read_btts_research
from modelfc.btts_performance_schema import BttsPerformanceResponse
from modelfc.btts_market_data import ENABLED_COMPETITIONS


class StrictModel(BaseModel):
    class Config:
        extra = "forbid"


class RecommendationResponse(StrictModel):
    prediction_id: str
    target_id: str
    competition: str
    provider: str
    provider_fixture_id: str
    kickoff_utc: str
    home_team: str
    away_team: str
    market_type: Literal["TEAM_TOTAL"]
    team_side: Literal["HOME", "AWAY"]
    team: str
    direction: Literal["OVER", "UNDER"]
    line: float = Field(ge=0, allow_inf_nan=False)
    bookmaker: str
    american_odds: int
    decimal_odds: float = Field(gt=1, allow_inf_nan=False)
    retrieved_at_utc: str
    observation_age_seconds: float = Field(ge=0, allow_inf_nan=False)
    availability_checked_at_utc: str
    model_probability: float = Field(ge=0, le=1, allow_inf_nan=False)
    push_probability: float = Field(ge=0, le=1, allow_inf_nan=False)
    decisive_model_probability: float = Field(ge=0, le=1, allow_inf_nan=False)
    sportsbook_implied_probability: float = Field(ge=0, le=1, allow_inf_nan=False)
    no_vig_market_probability: float = Field(ge=0, le=1, allow_inf_nan=False)
    no_vig_probability_edge: float = Field(ge=-1, le=1, allow_inf_nan=False)
    expected_profit: float = Field(gt=0, allow_inf_nan=False)
    qualified: Literal[True]
    policy_version: str


class RecordedOfferResponse(RecommendationResponse):
    availability_checked_at_utc: str | None
    model_probability: float | None = Field(ge=0, le=1, allow_inf_nan=False)
    push_probability: float | None = Field(ge=0, le=1, allow_inf_nan=False)
    decisive_model_probability: float | None = Field(ge=0, le=1, allow_inf_nan=False)
    sportsbook_implied_probability: float | None = Field(ge=0, le=1, allow_inf_nan=False)
    no_vig_market_probability: float | None = Field(ge=0, le=1, allow_inf_nan=False)
    no_vig_probability_edge: float | None = Field(ge=-1, le=1, allow_inf_nan=False)
    expected_profit: float | None = Field(allow_inf_nan=False)
    qualified: bool
    current_recommendation: bool
    status: Literal["RECENT_QUALIFYING", "PRICE_NEEDS_RECHECKING", "QUOTE_UNAVAILABLE",
                    "NO_QUALIFYING_EDGE", "VALUE_UNVERIFIED", "REVIEW_REQUIRED", "HISTORICAL"]
    opportunity_id: str | None


class ShortlistOfferResponse(RecommendationResponse):
    fixture_id: str
    status: Literal["RECENT_QUALIFYING", "PRICE_NEEDS_RECHECKING"]
    current_recommendation: bool
    opportunity_id: str | None


class ShortlistResponse(StrictModel):
    as_of_utc: str
    offers: list[ShortlistOfferResponse]
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)


class RecordedForecastResponse(StrictModel):
    prediction_id: str
    created_at_utc: str
    model_name: str
    model_version: str
    prediction_type: Literal["CORNER", "BTTS"]
    research_only: bool
    expected_home_corners: float | None = Field(ge=0, allow_inf_nan=False)
    expected_away_corners: float | None = Field(ge=0, allow_inf_nan=False)
    btts_yes_probability: float | None = Field(ge=0, le=1, allow_inf_nan=False)


class RecordedFixtureResponse(StrictModel):
    fixture_id: str
    competition: str
    home_team: str
    away_team: str
    kickoff_utc: str
    status: Literal["UPCOMING", "HISTORICAL"]
    selected_prediction_id: str | None
    forecasts: list[RecordedForecastResponse]
    offers: list[RecordedOfferResponse]


class RecordedOffersResponse(StrictModel):
    as_of_utc: str
    fixtures: list[RecordedFixtureResponse]


class FixtureRequest(StrictModel):
    competition: str
    date: date
    home_team: str
    away_team: str


class MarketRequest(StrictModel):
    client_market_id: str
    market_type: str
    team_side: str | None = None
    side: str
    line: float
    american_odds: int


class AnalysisRequest(StrictModel):
    idempotency_key: str
    fixture: FixtureRequest
    model: str = "venue-opponent-negative-binomial"
    markets: list[MarketRequest] = Field(
        min_length=1, max_length=MAX_MARKETS_PER_ANALYSIS,
    )


class WarningResponse(StrictModel):
    code: str
    message: str


class PickLoggingResponse(StrictModel):
    status: str
    reason: str | None


class FixtureResponse(StrictModel):
    competition: str
    date: date
    kickoff_at: str | None
    home_team: str
    away_team: str


class SourceHashResponse(StrictModel):
    filename: str
    sha256: str


class ForecastConfigurationResponse(StrictModel):
    min_history: int
    min_venue_history: int
    smoothing_matches: float
    dispersion_size: float | None
    match_total_method: str


class ForecastResponse(StrictModel):
    model: str
    model_version: str
    configuration: ForecastConfigurationResponse
    home_expected_corners: float
    away_expected_corners: float
    match_expected_corners: float
    latest_history_date: date
    source_data_hashes: list[SourceHashResponse]
    # Frozen in captures for prospective use; preserve the existing analysis API.
    historical_context: "HistoricalContextResponse | None" = Field(default=None, exclude=True)


class MarketResponse(StrictModel):
    client_market_id: str
    market_type: str
    team_side: str | None
    team: str | None
    side: str
    line: float
    american_odds: int
    status: str
    unsupported_reason: str | None
    model_probability: float | None
    push_probability: float | None
    decisive_model_probability: float | None
    implied_probability: float | None
    probability_edge: float | None
    expected_profit: float | None
    expected_corners: float | None
    warnings: list[WarningResponse]


class AnalysisResponse(StrictModel):
    analysis_id: str
    forecast_id: str
    created_at: str
    pick_logging: PickLoggingResponse
    fixture: FixtureResponse
    forecast: ForecastResponse
    markets: list[MarketResponse]
    warnings: list[WarningResponse]


class MarketCapabilityResponse(StrictModel):
    market_type: str
    status: str
    reason: str | None


class TeamsBySideResponse(StrictModel):
    HOME: list[str]
    AWAY: list[str]


class CompetitionCapabilityResponse(StrictModel):
    code: str
    name: str
    provider: str
    analysis: bool
    markets: list[str]
    teams: list[str]
    teams_by_side: TeamsBySideResponse
    automatic_refresh: bool
    refresh_job_status: str
    last_refresh_status: str | None
    automatic_settlement: str
    trusted_kickoff_source: str | None
    latest_result_date: date | None
    last_refresh_at: str | None
    stale: bool
    warnings: list[WarningResponse]


class CapabilitiesResponse(StrictModel):
    api_version: str
    stake: float
    models: list[str]
    markets: list[str]
    market_capabilities: list[MarketCapabilityResponse]
    competitions: list[CompetitionCapabilityResponse]


class OpportunityResponse(StrictModel):
    opportunity_id: str
    prediction_id: str
    target_id: str
    observation_id: str
    provider: str
    provider_fixture_id: str
    competition: str
    kickoff_utc: str
    home_team: str
    away_team: str
    bookmaker: str
    market_type: str
    team_side: str
    team: str
    direction: str
    line: float
    american_odds: int
    decimal_odds: float
    qualified_at_utc: str
    model_decisive_probability: float
    no_vig_market_probability: float
    no_vig_probability_edge: float
    policy_version: str
    settlement_status: str
    result: str | None
    actual_team_corners: int | None
    realized_profit_units: float | None


class HistoricalContextResponse(StrictModel):
    earlier_team_observations: int
    home_team_observations: int
    home_venue_observations: int
    away_team_observations: int
    away_venue_observations: int
    min_history: int
    min_venue_history: int


class OpportunityForecastResponse(StrictModel):
    expected_team_corners: float
    expected_home_corners: float
    expected_away_corners: float
    expected_match_corners: float
    model_probability: float
    push_probability: float
    decisive_model_probability: float
    model_name: str
    model_version: str
    created_at_utc: str
    materialized_at_utc: str
    latest_history_date: date
    historical_context: HistoricalContextResponse | None


class OpportunityQualificationResponse(StrictModel):
    minimum_no_vig_edge: float
    minimum_american_odds: int
    edge_pass: bool
    price_pass: bool
    policy_version: str
    market_type: str
    bookmaker: str


class PairedPriceResponse(StrictModel):
    direction: str
    american_odds: int
    decimal_odds: float
    implied_probability: float
    no_vig_probability: float
    qualified: bool


class RecordedPriceResponse(StrictModel):
    observation_id: str
    retrieved_at_utc: str
    bookmaker: str
    direction: str
    line: float
    american_odds: int
    decimal_odds: float
    no_vig_market_probability: float | None
    price_consistent: bool
    qualifying_observation: bool


class MarketMovementResponse(StrictModel):
    status: Literal["TOWARD_ZENO", "AWAY_FROM_ZENO", "UNCHANGED", "NO_LATER_OBSERVATION", "UNAVAILABLE"]
    market_change_percentage_points: float | None
    latest_comparable_observation_id: str | None


class OpportunityDetailResponse(OpportunityResponse):
    forecast: OpportunityForecastResponse
    qualification: OpportunityQualificationResponse
    market_at_qualification: list[PairedPriceResponse]
    recorded_market: list[RecordedPriceResponse]
    recorded_market_count: int
    market_movement: MarketMovementResponse
    source_observation_id: str
    actual_home_corners: int | None
    actual_away_corners: int | None
    outcome_recorded_at_utc: str | None


class PredictionResponse(StrictModel):
    prediction_id: str
    source_observation_id: str
    created_at_utc: str
    competition: str
    provider: str
    provider_fixture_id: str
    kickoff_utc: str
    home_team: str
    away_team: str
    model_name: str
    model_version: str
    expected_home_corners: float
    expected_away_corners: float
    expected_match_corners: float
    dispersion_size: float | None
    latest_history_date: date
    source_data_hashes: list[SourceHashResponse]
    target_count: int
    opportunity_count: int
    settlement_status: str
    actual_home_corners: int | None
    actual_away_corners: int | None


class ResearchPredictionResponse(StrictModel):
    prediction_id: str
    source_observation_id: None
    created_at_utc: str
    competition: Literal["E1"]
    provider: Literal["football-data.org"]
    provider_fixture_id: str
    kickoff_utc: str
    home_team: str
    away_team: str
    prediction_type: Literal["CORNER", "BTTS"]
    research_status: Literal["RESEARCH_ONLY"]
    qualified_recommendation: Literal[False]
    cutoff_date: date
    calendar_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    calendar_source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    calendar_retrieved_at_utc: str
    supplemental_result_count: int = Field(ge=0, le=552)
    model_name: str
    model_version: str
    expected_home_corners: float | None
    expected_away_corners: float | None
    expected_match_corners: float | None
    dispersion_size: float | None
    home_expected_goals: float | None
    away_expected_goals: float | None
    btts_yes_probability: float | None = Field(default=None, ge=0, le=1)
    btts_no_probability: float | None = Field(default=None, ge=0, le=1)
    latest_history_date: date
    source_data_hashes: list[SourceHashResponse]
    expected_value: None
    target_count: Literal[0]
    opportunity_count: Literal[0]
    settlement_status: Literal["UPCOMING", "SETTLED", "EXPIRED_UNSETTLED"]
    actual_home_corners: int | None = Field(default=None, ge=0)
    actual_away_corners: int | None = Field(default=None, ge=0)
    actual_home_goals: int | None = Field(default=None, ge=0)
    actual_away_goals: int | None = Field(default=None, ge=0)
    actual_btts: Literal["YES", "NO"] | None = None
    outcome_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    outcome_recorded_at_utc: str | None = None
    result_provider: Literal["football-data.co.uk", "sportmonks"] | None = None
    result_source_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class ModelVersionPerformanceResponse(StrictModel):
    model_name: str
    model_version: str
    total_prediction_runs: int
    settled_prediction_runs: int


class CalibrationBucketResponse(StrictModel):
    lower_bound: float
    upper_bound: float
    sample_count: int
    mean_predicted_probability: float | None
    observed_win_rate: float | None


class ModelPerformanceResponse(StrictModel):
    total_prediction_runs: int
    settled_prediction_runs: int
    settled_team_forecasts: int
    team_corner_mae: float | None
    team_corner_rmse: float | None
    team_corner_mean_error: float | None
    match_total_mae: float | None
    match_total_rmse: float | None
    match_total_mean_error: float | None
    model_versions: list[ModelVersionPerformanceResponse]
    total_unique_prediction_targets: int
    supported_prediction_targets: int
    settled_prediction_targets: int
    unsettled_supported_prediction_targets: int
    probability_targets_scored: int
    decisive_probability_targets_scored: int
    pushes_excluded_from_decisive_scoring: int
    brier_score: float | None
    log_loss: float | None
    calibration: list[CalibrationBucketResponse]


class OpportunityPerformanceResponse(StrictModel):
    total_opportunity_events: int
    settled_opportunities: int
    wins: int
    losses: int
    pushes: int
    win_rate_excluding_pushes: float | None
    realized_profit_units: float
    roi_on_settled_opportunities: float | None
    unresolved_open_opportunities: int


class ProspectivePerformanceResponse(StrictModel):
    model_performance: ModelPerformanceResponse
    opportunity_performance: OpportunityPerformanceResponse


class PublishedOfferResponse(RecommendationResponse):
    opportunity_id: str


class PublishedBttsOfferResponse(StrictModel):
    competition: Literal["E1", "E0"]
    provider: str
    provider_fixture_id: str
    home_team: str
    away_team: str
    kickoff_utc: str
    market_type: Literal["BTTS"]
    side: Literal["YES", "NO"]
    forecast_id: str
    comparison_id: str
    observation_id: str
    bookmaker: Literal["draftkings", "fanduel"]
    american_odds: int
    decimal_odds: float
    model_probability: float
    sportsbook_implied_probability: float
    no_vig_market_probability: float
    no_vig_probability_edge: float
    expected_profit: float
    retrieved_at_utc: str
    availability_checked_at_utc: str
    observation_age_seconds: float
    policy_version: Literal["btts-paired-value-v1"]


class PublishedPickResponse(StrictModel):
    epl_evidence: dict[str, str] | None = None
    schema_version: Literal[1]
    policy_version: Literal["first-team-total-value-v1", "first-btts-value-v1"]
    publication_id: str
    published_at_utc: str
    forecast_created_at_utc: str
    offer: PublishedOfferResponse | PublishedBttsOfferResponse
    ranking_views: list[Literal["best_value", "higher_probability"]]
    qualification_policy: dict[str, Any]
    record_hash: str
    result: Literal["WIN", "LOSS", "PUSH", "PENDING", "SIMULATION_VOID"]
    simulation_void: dict[str, Any] | None = None
    profit_units: float | None


class PublishedSummaryResponse(StrictModel):
    picks: int
    unique_fixtures: int
    settled: int
    wins: int
    losses: int
    pushes: int
    voids: int
    pending: int
    profit_units: float
    win_rate: float | None
    roi: float | None


class PublishedGroupResponse(StrictModel):
    competition: str
    market_type: Literal["TEAM_TOTAL", "BTTS"]
    summary: PublishedSummaryResponse


class PublicationSelection(StrictModel):
    as_of_utc: str | None
    competition: str | None
    market: Literal["TEAM_TOTAL", "BTTS"] | None
    membership_basis: Literal["recorded-publication-time"]
    historical_store_membership: Literal["UNVERIFIED"]


class ModelPicksResponse(StrictModel):
    selection: PublicationSelection | None = None
    policy_version: Literal["first-published-value-v2"]
    void_settlement_supported: Literal[False]
    simulation_void_supported: bool = False
    summary: PublishedSummaryResponse
    by_view: dict[Literal["best_value", "higher_probability"], PublishedSummaryResponse]
    by_league_market: list[PublishedGroupResponse]
    publications: list[PublishedPickResponse]


class StrategyPickResponse(PublishedPickResponse):
    schema_version: Literal[2]
    strategy: Literal["best_value", "higher_probability"]
    strategy_policy: Literal["independent-value-strategies-v1"]
    policy_effective_at_utc: str
    selection_id: str
    simulated_stake_dollars: Literal[2]
    profit_dollars: float | None


class StrategyPageResponse(StrictModel):
    selection: PublicationSelection | None = None
    policy_version: Literal["independent-value-strategies-v1"]
    strategy: Literal["best_value", "higher_probability"]
    scope: Literal["current", "history"]
    stake_dollars: Literal[2]
    simulated: Literal[True]
    void_settlement_supported: Literal[False]
    simulation_void_supported: bool = False
    summary_scope: Literal["page"]
    totals: PublishedSummaryResponse
    market_totals: list[PublishedGroupResponse]
    total_profit_dollars: float
    summary: PublishedSummaryResponse
    profit_dollars: float
    by_league_market: list[PublishedGroupResponse]
    publications: list[StrategyPickResponse]
    total: int
    offset: int
    limit: int
    next_offset: int | None


def _error(code: str, message: str, status: int, *, retryable: bool = False) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {
        "code": code, "message": message, "details": {},
        "retryable": retryable,
    }})


def _domain_error(error: Exception) -> JSONResponse:
    message = str(error)
    if message == "IDEMPOTENCY_CONFLICT":
        return _error("IDEMPOTENCY_CONFLICT", "Idempotency key was reused with a different request.", 409)
    if message.startswith("unknown analysis ID"):
        return _error("ANALYSIS_NOT_FOUND", message, 404)
    if message == "UNKNOWN_OPPORTUNITY":
        return _error("OPPORTUNITY_NOT_FOUND", "Opportunity was not found.", 404)
    if isinstance(error, LedgerStorageUnavailable):
        return _error("STATE_STORAGE_UNAVAILABLE", message, 503, retryable=True)
    if message.startswith("invalid corner analysis record"):
        return _error("LEDGER_INTEGRITY_FAILURE", message, 409)
    if message.startswith(("invalid prospective record ",
                           "invalid analysis outcome record ")):
        return _error(
            "LEDGER_INTEGRITY_FAILURE",
            "Prospective evidence failed validation.", 409,
        )
    if message in ("INVALID_PROSPECTIVE_RECORD", "INVALID_SOURCE_OBSERVATION",
                   "INVALID_OUTCOME", "INVALID_REVISION_CHAIN"):
        return _error("LEDGER_INTEGRITY_FAILURE", "Prospective evidence failed validation.", 409)
    if ("could not read corner data config" in message
            or "config requires" in message
            or "data_directory must" in message
            or "leagues must" in message
            or "max_age_days must" in message
            or "history files" in message
            or "Football-Data CSV" in message
            or "configured corner history" in message
            or "overlapping" in message and "history" in message
            or "could not hash source CSV" in message):
        return _error("DATA_SOURCE_UNAVAILABLE", message, 503, retryable=True)
    if "not enabled in the data config" in message:
        return _error("UNSUPPORTED_COMPETITION", message, 422)
    if ("unsupported market type" in message
            or "requires team_side" in message
            or "requires a null team_side" in message
            or message == "side must be OVER or UNDER"):
        return _error("UNSUPPORTED_MARKET", message, 422)
    if "no history for team" in message:
        return _error("UNKNOWN_TEAM", message, 422)
    if "insufficient" in message and "history" in message:
        return _error("INSUFFICIENT_HISTORY", message, 422)
    if "American odds" in message:
        return _error("INVALID_ODDS", message, 422)
    if "line must" in message:
        return _error("INVALID_LINE", message, 422)
    if isinstance(error, LedgerError):
        return _error("LEDGER_INTEGRITY_FAILURE", message, 500)
    return _error("INVALID_REQUEST", message, 422)


def _public_read_error(error: LedgerError) -> JSONResponse:
    """Public prospective views must not return storage paths or ledger internals."""
    if isinstance(error, LedgerStorageUnavailable):
        return _error("STATE_STORAGE_UNAVAILABLE", "Prospective evidence is temporarily unavailable.",
                      503, retryable=True)
    return _error("LEDGER_INTEGRITY_FAILURE", "Prospective evidence failed validation.", 409)


def create_app(
    *, data_config_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    cors_origins: list[str] | None = None,
    min_history: int = 100,
    min_venue_history: int = 5,
    smoothing_matches: float = 5.0,
) -> FastAPI:
    """Create an injectable app; environment variables configure deployment."""
    config = Path(data_config_path or os.environ.get("MODELFC_DATA_CONFIG", "corner_data.json"))
    state = Path(state_dir or os.environ.get("MODELFC_STATE_DIR", "data/model-fc-state"))
    if cors_origins is None:
        cors_origins = [
            item.strip() for item in os.environ.get("MODELFC_CORS_ORIGINS", "").split(",")
            if item.strip()
        ]
    fixture_projection = os.environ.get("MODELFC_FIXTURE_PROJECTION")
    app = FastAPI(title="Model FC API", version="1.0.0")
    if cors_origins:
        app.add_middleware(
            CORSMiddleware, allow_origins=cors_origins,
            allow_credentials=False, allow_methods=["GET", "POST"],
            allow_headers=["Content-Type"],
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"error": {
            "code": "INVALID_REQUEST", "message": "Request validation failed.",
            "details": {"errors": error.errors()}, "retryable": False,
        }})

    @app.post("/api/v1/analyses", response_model=AnalysisResponse, status_code=201)
    def create_analysis(request: AnalysisRequest) -> dict[str, Any]:
        try:
            response, _ = analyze_and_store(
                data_config_path=config, state_dir=state,
                idempotency_key=request.idempotency_key,
                competition=request.fixture.competition,
                fixture_date=request.fixture.date,
                home_team=request.fixture.home_team,
                away_team=request.fixture.away_team,
                markets=[CornerMarketRequest(
                    item.client_market_id, item.market_type, item.team_side,
                    item.side, item.line, item.american_odds,
                ) for item in request.markets],
                model=request.model,
                min_history=min_history,
                min_venue_history=min_venue_history,
                smoothing_matches=smoothing_matches,
            )
            return response
        except (ValueError, LedgerError) as error:
            return _domain_error(error)

    @app.get("/api/v1/fixture-readiness")
    def get_fixture_readiness(request: Request) -> JSONResponse:
        from modelfc.fixture_readiness import public_status

        headers = {"Cache-Control": "no-store"}
        if request.scope["query_string"]:
            error = _error("INVALID_REQUEST", "Fixture readiness does not accept query parameters.", 422)
            error.headers.update(headers)
            return error
        return JSONResponse(public_status(fixture_projection), headers=headers)

    @app.get("/api/v1/capabilities", response_model=CapabilitiesResponse)
    def get_capabilities() -> dict[str, Any]:
        try:
            return public_api_capabilities(
                config, min_history=min_history,
                min_venue_history=min_venue_history,
            )
        except ValueError as error:
            return _domain_error(error)

    @app.get("/api/v1/analyses/{analysis_id}", response_model=AnalysisResponse)
    def get_analysis(analysis_id: str) -> dict[str, Any]:
        try:
            return load_analysis(state, analysis_id)
        except LedgerError as error:
            return _domain_error(error)

    @app.get("/api/v1/opportunities", response_model=list[OpportunityResponse])
    def get_opportunities() -> list[dict[str, Any]]:
        try:
            return read_opportunities(state)
        except LedgerError as error:
            return _public_read_error(error)

    @app.get("/api/v1/research/btts", response_model=list[BttsResearchResponse])
    def get_btts_research(response: Response, competition: str = "E1"):
        response.headers["Cache-Control"] = "no-store"
        if competition not in ENABLED_COMPETITIONS:
            error = _error("UNSUPPORTED_COMPETITION", "BTTS research competition is not enabled.", 422)
        else:
            try:
                return read_btts_research(state, competition)
            except LedgerError as cause:
                error = _public_read_error(cause)
        error.headers["Cache-Control"] = "no-store"
        return error

    @app.get("/api/v1/research/btts/performance", response_model=BttsPerformanceResponse)
    def get_btts_performance(response: Response, competition: str = "E1", as_of: str | None = None):
        from modelfc.btts_outcomes import performance
        response.headers["Cache-Control"] = "no-store"
        if competition not in {"ALL", "E1", "E0"}:
            error = _error("UNSUPPORTED_COMPETITION", "Unknown BTTS reporting scope.", 422)
        else:
            try:
                from modelfc.btts_market_data import timestamp
                try:
                    read_time = timestamp(as_of) if as_of is not None else datetime.now(timezone.utc)
                    if read_time > datetime.now(timezone.utc):
                        raise ValueError
                except (ValueError, TypeError, OverflowError):
                    return JSONResponse(status_code=422, content={"error": {
                        "code": "INVALID_AS_OF", "message": "as_of must be a timezone-aware timestamp no later than now."}},
                        headers={"Cache-Control": "no-store"})
                return performance(state, competition=competition, as_of=read_time)
            except (LedgerError, ValueError, OSError, KeyError, TypeError):
                error = _public_read_error(LedgerError("INVALID_BTTS_OUTCOME"))
        error.headers["Cache-Control"] = "no-store"
        return error

    @app.get("/api/v1/publications/{publication_id}/evidence")
    def get_publication_evidence(publication_id: str, request: Request):
        from modelfc.public_match_evidence import read
        headers = {"Cache-Control": "no-store"}
        if request.query_params or re.fullmatch(r"[0-9a-f]{64}", publication_id) is None:
            return JSONResponse({"state": "INVALID_REQUEST"}, status_code=422, headers=headers)
        try:
            result = read(state, publication_id, config)
            if result is None:
                response = _error("PUBLICATION_EVIDENCE_NOT_FOUND", "No saved publication evidence was found.", 404)
                response.headers.update(headers)
                return response
            return JSONResponse(result, headers=headers)
        except (ValueError, LedgerError, OSError):
            # No raw storage exceptions, paths, or private evidence in public errors.
            return JSONResponse({"state": "ERROR"}, status_code=503, headers=headers)

    @app.get("/api/v1/recommendations", response_model=list[RecommendationResponse] | RecordedOffersResponse | ShortlistResponse)
    def get_recommendations(response: Response,
                            view: Literal["current", "recorded", "shortlist", "alternatives"] = "current",
                            limit: int = Query(5, ge=1, le=100),
                            ranking: Literal["best_value", "higher_probability"] = "best_value",
                            fixture_id: str | None = Query(None, pattern=r"^[0-9a-f]{64}$")):
        response.headers["Cache-Control"] = "no-store"
        try:
            if view == "shortlist":
                return read_shortlist(state, limit=limit, ranking=ranking)
            if view == "alternatives":
                if fixture_id is None:
                    return JSONResponse(status_code=422, content={"error": {"code": "FIXTURE_REQUIRED"}},
                                        headers={"Cache-Control": "no-store"})
                return read_alternatives(state, fixture_id)
            return read_recorded_offers(state) if view == "recorded" else read_recommendations(state)
        except LedgerError as error:
            result = _public_read_error(error)
            result.headers["Cache-Control"] = "no-store"
            return result

    @app.get(
        "/api/v1/opportunities/{opportunity_id}",
        response_model=OpportunityDetailResponse,
    )
    def get_opportunity(opportunity_id: str) -> dict[str, Any]:
        try:
            return read_opportunity(state, opportunity_id)
        except LedgerError as error:
            if str(error) == "UNKNOWN_OPPORTUNITY":
                return _error("OPPORTUNITY_NOT_FOUND", "Opportunity was not found.", 404)
            return _public_read_error(error)

    @app.get("/api/v1/predictions",
             response_model=list[PredictionResponse | ResearchPredictionResponse])
    def get_predictions() -> list[dict[str, Any]]:
        try:
            return read_predictions(state)
        except LedgerError as error:
            return _public_read_error(error)

    @app.get(
        "/api/v1/prospective/performance",
        response_model=ProspectivePerformanceResponse | ModelPicksResponse | StrategyPageResponse | ResearchPerformanceResponse,
        response_model_exclude_unset=True,
    )
    def get_prospective_performance(response: Response, request: Request,
                                   as_of: str | None = None,
                                   view: Literal["legacy", "model_picks", "strategies", "research"] = "legacy",
                                   strategy: Literal["best_value", "higher_probability"] = "best_value",
                                   scope: Literal["current", "history"] = "current",
                                   market: Literal["TEAM_TOTAL", "BTTS", "CORNER", "ALL"] | None = None,
                                   competition: Literal["E1", "E0", "SP1", "ALL"] | None = None,
                                   cohort: Literal["ALL", "ODDS_FREE", "BOOKMAKER_RESEARCH"] = "ALL",
                                   offset: int = Query(0, ge=0, le=2000),
                                   limit: int = Query(5, ge=1, le=20)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        read_time = None
        if as_of is not None:
            try:
                from modelfc.btts_market_data import timestamp
                read_time = timestamp(as_of)
                if view == "legacy" or read_time > datetime.now(timezone.utc):
                    raise ValueError
            except (ValueError, TypeError, OverflowError):
                error = _error("INVALID_AS_OF",
                    "History requires a timezone-aware cutoff no later than now.", 422)
                error.headers["Cache-Control"] = "no-store"
                return error
        keys = list(request.query_params.keys())
        allowed = ({"view", "market", "competition", "cohort", "as_of"}
                   if view == "research" else {"view", "strategy", "scope", "market", "competition", "offset", "limit", "as_of"}
                   if view == "strategies" else {"view", "market", "competition", "as_of"}
                   if view == "model_picks" else {"view"})
        if (any(len(request.query_params.getlist(k)) != 1 for k in keys) or set(keys) - allowed
                or (view == "research" and (market == "TEAM_TOTAL" or competition == "SP1"))
                or (view != "research" and (market in {"ALL", "CORNER"} or competition == "ALL"))):
            error = _error("INVALID_PUBLICATION_QUERY",
                           "Unknown, duplicate or unsupported parameter for this reporting view.", 422)
            error.headers["Cache-Control"] = "no-store"
            return error
        try:
            if view == "research":
                from modelfc.research_performance import read
                return read(state, competition=competition or "ALL", market=market or "ALL",
                            cohort=cohort, as_of=read_time)
            if view == "strategies":
                from modelfc.pick_strategies import read
                result = read(state, strategy=strategy, scope=scope, market=market,
                              competition=competition, offset=offset, limit=limit, as_of=read_time)
            elif view == "model_picks":
                from modelfc.published_recommendations import read
                result = read(state, as_of=read_time, record_filter=lambda records: [r for r in records
                    if (market is None or r["offer"]["market_type"] == market)
                    and (competition is None or r["offer"]["competition"] == competition)])
            else:
                return read_performance(state)
            if as_of is not None or market is not None or competition is not None:
                result["selection"] = dict(as_of_utc=read_time.isoformat() if read_time else None,
                    competition=competition, market=market, membership_basis="recorded-publication-time",
                    historical_store_membership="UNVERIFIED")
            return result
        except LedgerError as error:
            result = _public_read_error(error)
            result.headers["Cache-Control"] = "no-store"
            return result

    @app.middleware("http")
    async def team_error_cache(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/api/v1/fixture-readiness":
            response.headers["Cache-Control"] = "no-store"
        if response.status_code >= 400 and (path in ("/api/v1/teams", "/api/v1/team-insights", "/api/v1/prospective/performance")
                                           or path.startswith("/api/v1/teams/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    def team_read(request: Request, kind: str, team_id: str | None = None):
        try:
            if kind == "profile" and team_id not in BY_ID:
                raise TeamIntelligenceError("TEAM_NOT_FOUND")
            population = load_population(config)
            value = (population.get_team_profile(team_id) if kind == "profile" else
                     population.find_team_insights() if kind == "insights" else
                     population.list_team_intelligence())
            body = value.model_dump(mode="json")
            # Includes route-specific projection and all contract/rule versions.
            etag = '"' + hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                                  allow_nan=False).encode()).hexdigest() + '"'
            headers = {"Cache-Control": "public, max-age=60", "ETag": etag}
            if any(tag.strip().removeprefix("W/") in (etag, "*")
                   for tag in request.headers.get("if-none-match", "").split(",")):
                from fastapi import Response
                return Response(status_code=304, headers=headers)
            return JSONResponse(body, headers=headers)
        except TeamIntelligenceError as error:
            unknown = str(error) == "TEAM_NOT_FOUND"
            response = _error("TEAM_NOT_FOUND" if unknown else "TEAM_HISTORY_UNAVAILABLE",
                              "Team was not found." if unknown else "Team history is temporarily unavailable.",
                              404 if unknown else 503, retryable=not unknown)
            response.headers["Cache-Control"] = "no-store"
            return response

    @app.get("/api/v1/teams", response_model=TeamList)
    def get_teams(request: Request):
        return team_read(request, "list")

    @app.get("/api/v1/teams/{team_id}", response_model=TeamProfile)
    def get_team(team_id: str, request: Request):
        return team_read(request, "profile", team_id)

    @app.get("/api/v1/team-insights", response_model=InsightList)
    def get_team_insights(request: Request):
        return team_read(request, "insights")

    return app


app = create_app()
