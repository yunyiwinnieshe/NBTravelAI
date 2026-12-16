"""Coordinate fixture-backed, deterministic recommendations for two travelers."""

import logging
import math
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextvars import copy_context
from datetime import UTC, datetime
from threading import BoundedSemaphore
from time import perf_counter

from travel_ai.clients.duffel import (
    DuffelApiError,
    DuffelError,
    DuffelResponseError,
    DuffelTimeoutError,
)
from travel_ai.providers.base import FlightOfferProvider, OriginAirportProvider
from travel_ai.providers.duffel import DuffelFlightOfferProvider
from travel_ai.providers.fixtures import (
    FixtureDataError,
    FixtureFlightOfferProvider,
    FixtureOriginAirportProvider,
)
from travel_ai.schemas.destinations import City
from travel_ai.schemas.flights import FlightOffer, FlightSearchQuery, FlightSlice
from travel_ai.schemas.generated_explanations import ExplainedRecommendationResponse
from travel_ai.schemas.ranking import DestinationRankingInput
from travel_ai.schemas.recommendations import (
    DestinationExclusion,
    DestinationRecommendation,
    DestinationSummary,
    FlightJourneySummary,
    FlightOption,
    PairPriceComparison,
    RecommendationMetadata,
    RecommendationResponse,
    RecommendedFlightPair,
    TravelerFlightOptions,
    TravelerOfferReference,
)
from travel_ai.schemas.trip import TravelerRequest, TripRequest
from travel_ai.services.ai_tracing import record_stage, stage
from travel_ai.services.constraint_engine import evaluate_traveler_city_offers
from travel_ai.services.destination_ranking import rank_destinations
from travel_ai.services.explanation_evidence import build_explanation_evidence
from travel_ai.services.explanation_generation import GroundedRecommendationExplainer
from travel_ai.services.fixture_loader import (
    DestinationFixtures,
    load_destination_fixtures,
)
from travel_ai.services.flight_offer_selection import (
    build_flight_offer_pairs,
    flight_option_category_ids,
    select_display_flight_offers,
    select_recommended_flight_pair,
)
from travel_ai.services.live_origin_resolution import OriginResolutionError
from travel_ai.services.preference_features import calculate_city_preference_features
from travel_ai.services.provider_limits import UsageLimitExceeded

logger = logging.getLogger(__name__)
_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="recommendation")
_slots = BoundedSemaphore(4)


class UnsupportedOriginError(ValueError):
    """A request origin is not present in the configured airport mapping."""


class RecommendationProviderError(RuntimeError):
    """A configured recommendation data source failed during a request."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        reason: str = "waypoint_search_failed",
        destination_id: str | None = None,
        upstream_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.reason = reason
        self.destination_id = destination_id
        self.upstream_status = upstream_status


def _flight_search_error(
    error: Exception, destination_id: str
) -> RecommendationProviderError:
    status = error.http_status if isinstance(error, DuffelError) else None
    if isinstance(error, DuffelResponseError):
        reason = "waypoint_unusable_duffel_response"
    elif isinstance(error, DuffelTimeoutError):
        reason = "duffel_request_timeout"
    elif status is not None:
        reason = "duffel_unavailable" if status >= 500 else "duffel_rejected"
    elif isinstance(error, DuffelApiError):
        reason = "duffel_unreachable"
    else:
        reason = "waypoint_search_failed"
    return RecommendationProviderError(
        "Flight offer data is temporarily unavailable",
        reason=reason,
        destination_id=destination_id,
        upstream_status=status,
    )


NO_MATCH_GUIDANCE = (
    "No destination meets both travelers' current constraints in this search. "
    "Adjust a budget, travel-time limit, date, or origin and try again."
)
_REGION_STATES = {
    "east_coast": frozenset(
        {
            "ME",
            "NH",
            "MA",
            "RI",
            "CT",
            "NY",
            "NJ",
            "DE",
            "MD",
            "DC",
            "VA",
            "NC",
            "SC",
            "GA",
            "FL",
        }
    ),
    "west_coast": frozenset({"CA", "OR", "WA"}),
}


def _journey(flight_slice: FlightSlice) -> FlightJourneySummary:
    return FlightJourneySummary(
        origin_airport_code=flight_slice.origin_airport_code,
        destination_airport_code=flight_slice.destination_airport_code,
        departure_at=flight_slice.segments[0].departure_at,
        arrival_at=flight_slice.segments[-1].arrival_at,
        duration_minutes=flight_slice.duration_minutes,
        connection_count=flight_slice.connection_count,
        carrier_codes=list(
            dict.fromkeys(
                segment.marketing_carrier_code for segment in flight_slice.segments
            )
        ),
        flight_numbers=[
            f"{segment.marketing_carrier_code}{segment.flight_number}"
            for segment in flight_slice.segments
        ],
    )


def _flight_options(
    traveler_id: str,
    offers: list[FlightOffer],
    recommended_id: str,
) -> TravelerFlightOptions:
    categories = flight_option_category_ids(offers, recommended_id)
    return TravelerFlightOptions(
        traveler_id=traveler_id,
        options=[
            FlightOption(
                offer_id=offer.offer_id,
                traveler_id=traveler_id,
                labels=[
                    label
                    for label, offer_id in categories.items()
                    if offer_id == offer.offer_id
                ],
                round_trip_price_usd=offer.total_amount,
                outbound=_journey(offer.outbound_slice),
                return_flight=_journey(offer.return_slice),
                total_travel_minutes=offer.total_travel_minutes,
                total_connections=offer.total_connections,
                is_round_trip_nonstop=offer.is_round_trip_nonstop,
                expires_at=offer.expires_at,
            )
            for offer in select_display_flight_offers(offers, recommended_id)
        ],
    )


class RecommendationService:
    """Search, filter, pair, rank, and serialize the candidate pool."""

    def __init__(
        self,
        flight_provider: FlightOfferProvider | None = None,
        origin_provider: OriginAirportProvider | None = None,
        destinations: DestinationFixtures | None = None,
        clock: Callable[[], datetime] | None = None,
        *,
        allow_example_flights: bool | None = None,
        explainer: GroundedRecommendationExplainer | None = None,
        total_timeout_seconds: float = 120.0,
    ) -> None:
        if not math.isfinite(total_timeout_seconds) or total_timeout_seconds <= 0:
            raise ValueError("recommendation timeout must be positive and finite")
        self.total_timeout_seconds = total_timeout_seconds
        self.flight_provider = flight_provider or FixtureFlightOfferProvider()
        self.allow_example_flights = (
            os.getenv("ALLOW_EXAMPLE_FLIGHT_RESULTS") == "1"
            if allow_example_flights is None
            else allow_example_flights
        )
        self.origin_provider = origin_provider or FixtureOriginAirportProvider()
        self.destinations = destinations or load_destination_fixtures()
        self.clock = clock or (lambda: datetime.now(UTC))
        self.explainer = explainer or GroundedRecommendationExplainer()
        versions = {city.data_version for city in self.destinations.cities}
        if len(versions) != 1:
            raise ValueError("candidate pool must contain exactly one data version")
        self.candidate_pool_version = versions.pop()

    def ensure_available(self) -> None:
        """Keep example flight results out of the public flow by default."""
        if (
            self.flight_provider.data_mode == "fixture"
            and not self.allow_example_flights
        ):
            raise RecommendationProviderError(
                "example flight results are disabled", retryable=False
            )

    def close(self) -> None:
        close_provider = getattr(self.flight_provider, "close", None)
        if close_provider is not None:
            close_provider()

    def get_recommendations(
        self, trip_request: TripRequest
    ) -> ExplainedRecommendationResponse:
        """Return up to three eligible cities or an explained no-match result."""
        self.ensure_available()
        if not _slots.acquire(blocking=False):
            raise RecommendationProviderError(
                "Recommendation search is busy", reason="waypoint_busy"
            )
        started = perf_counter()
        deadline = started + self.total_timeout_seconds
        try:
            future = _workers.submit(
                copy_context().run,
                self._run_recommendations,
                trip_request.model_copy(deep=True),
                deadline,
            )
        except Exception:
            _slots.release()
            raise
        try:
            return future.result(timeout=max(0, deadline - perf_counter()))
        except TimeoutError:
            record_stage(
                "recommendation_deadline", started, "error", error_type="TimeoutError"
            )
            raise RecommendationProviderError(
                "Recommendation search timed out", reason="waypoint_deadline"
            ) from None

    def _run_recommendations(
        self, trip_request: TripRequest, deadline: float
    ) -> ExplainedRecommendationResponse:
        try:
            return self._build_recommendations(trip_request, deadline)
        finally:
            _slots.release()

    @staticmethod
    def _check_deadline(deadline: float) -> None:
        if perf_counter() >= deadline:
            raise RecommendationProviderError(
                "Recommendation search timed out", reason="waypoint_deadline"
            )

    def _search_eligible_offers(
        self,
        query: FlightSearchQuery,
        traveler: TravelerRequest,
        city: City,
        deadline: float,
    ) -> list[FlightOffer]:
        self._check_deadline(deadline)
        try:
            with stage(
                "provider",
                provider=type(self.flight_provider).__name__,
                version=getattr(self.flight_provider, "source_version", None),
            ):
                offers = self.flight_provider.search(query)
                if not isinstance(offers, list) or any(
                    not isinstance(offer, FlightOffer)
                    or offer.is_fixture != (self.flight_provider.data_mode == "fixture")
                    for offer in offers
                ):
                    raise ValueError("flight provider returned invalid offers")
        except UsageLimitExceeded:
            raise
        except Exception as error:
            raise _flight_search_error(error, city.city_id) from error
        self._check_deadline(deadline)
        with stage("constraints", candidate_count=len(offers)) as details:
            result = evaluate_traveler_city_offers(
                traveler,
                city,
                query.origin_airport_codes,
                query.departure_date,
                query.return_date,
                offers,
            )
            details["eligible_count"] = len(result.eligible_offers)
            details["rejected_count"] = len(result.rejected_offers)
        for rejection in result.rejected_offers:
            logger.info(
                "recommendation_offer_rejected",
                extra={
                    "destination_id": rejection.city_id,
                    "reason_codes": [reason.value for reason in rejection.reason_codes],
                },
            )
        return result.eligible_offers

    def _build_recommendations(
        self, trip_request: TripRequest, deadline: float
    ) -> ExplainedRecommendationResponse:
        data_mode = (
            "duffel_test"
            if isinstance(self.flight_provider, DuffelFlightOfferProvider)
            else self.flight_provider.data_mode
        )
        evaluated_at = self.clock()
        if evaluated_at.utcoffset() is None:
            raise ValueError("recommendation clock must include a timezone")
        travelers = tuple(trip_request.travelers)
        origins = {}
        origin_city_codes = {}
        for traveler in travelers:
            self._check_deadline(deadline)
            try:
                with stage(
                    "provider",
                    provider=type(self.origin_provider).__name__,
                    version=getattr(self.origin_provider, "source_version", None),
                ):
                    origin = self.origin_provider.resolve(traveler.origin_id)
                    origins[traveler.traveler_id] = origin.airport_codes
                    origin_city_codes[traveler.traveler_id] = origin.city_code
            except FixtureDataError as error:
                raise UnsupportedOriginError(
                    "This demo supports Boston or New York departure locations."
                ) from error
            except OriginResolutionError as error:
                raise UnsupportedOriginError(
                    "Departure location was not found. Please choose it again."
                ) from error
            except Exception as error:
                raise RecommendationProviderError(
                    "Origin airport data is temporarily unavailable",
                    reason="waypoint_origin_lookup_failed",
                ) from error

        candidates = []
        exclusions = []
        response_details_by_destination = {}
        for city in self.destinations.cities:
            if trip_request.destination_city:
                if city.name.casefold() != trip_request.destination_city.casefold():
                    continue
            elif (
                trip_request.destination_region
                and city.state_code
                not in _REGION_STATES[trip_request.destination_region]
            ):
                continue
            eligible = []
            for traveler in travelers:
                if self.flight_provider.data_mode == "live" and set(
                    origins[traveler.traveler_id]
                ).intersection(city.metro_airport_codes):
                    eligible.append([])
                    exclusions.append(
                        DestinationExclusion(
                            destination_id=city.city_id,
                            traveler_id=traveler.traveler_id,
                            reason_code="no_eligible_flight",
                        )
                    )
                    continue
                query = FlightSearchQuery(
                    traveler_id=traveler.traveler_id,
                    origin_id=traveler.origin_id,
                    destination_id=city.city_id,
                    origin_airport_codes=origins[traveler.traveler_id],
                    destination_airport_codes=city.metro_airport_codes,
                    origin_city_code=origin_city_codes[traveler.traveler_id],
                    destination_city_code=city.iata_city_code,
                    departure_date=trip_request.start_date,
                    return_date=trip_request.end_date,
                )
                offers = self._search_eligible_offers(query, traveler, city, deadline)
                if (
                    not offers
                    and isinstance(self.flight_provider, DuffelFlightOfferProvider)
                    and query.origin_city_code
                    and query.destination_city_code
                ):
                    airport_offers: dict[str, FlightOffer] = {}
                    for origin_code, destination_code in query.airport_pairs:
                        if (origin_code, destination_code) == (
                            query.origin_city_code,
                            query.destination_city_code,
                        ):
                            continue
                        airport_query = query.model_copy(
                            update={
                                "origin_airport_codes": [origin_code],
                                "destination_airport_codes": [destination_code],
                                "origin_city_code": None,
                                "destination_city_code": None,
                            }
                        )
                        for offer in self._search_eligible_offers(
                            airport_query, traveler, city, deadline
                        ):
                            airport_offers.setdefault(offer.offer_id, offer)
                    offers = list(airport_offers.values())
                eligible.append(offers)
                if not offers:
                    exclusions.append(
                        DestinationExclusion(
                            destination_id=city.city_id,
                            traveler_id=traveler.traveler_id,
                            reason_code="no_eligible_flight",
                        )
                    )
            if not all(eligible):
                continue
            pairs = build_flight_offer_pairs(eligible[0], eligible[1])
            if not pairs:
                exclusions.append(
                    DestinationExclusion(
                        destination_id=city.city_id,
                        reason_code="no_compatible_flight_pair",
                    )
                )
                continue
            selected = select_recommended_flight_pair(pairs)
            pair = selected.pair
            selected_ids = {pair.traveler_a_offer_id, pair.traveler_b_offer_id}
            features = calculate_city_preference_features(
                city,
                [
                    record
                    for record in self.destinations.monthly_climate
                    if record.city_id == city.city_id
                ],
                trip_request.start_date,
                trip_request.end_date,
                tuple(traveler.preferences for traveler in travelers),
                traveler_ids=tuple(traveler.traveler_id for traveler in travelers),
            )
            candidates.append(
                DestinationRankingInput(
                    destination_id=city.city_id,
                    travelers=travelers,
                    recommended_pair=selected,
                    recommended_offers=tuple(
                        offer
                        for offers in eligible
                        for offer in offers
                        if offer.offer_id in selected_ids
                    ),
                    preference_features=features,
                )
            )
            baseline = min(item.combined_price_usd for item in pairs)
            premium = pair.combined_price_usd - baseline
            public_pair = RecommendedFlightPair(
                offers=[
                    TravelerOfferReference(traveler_id=traveler_id, offer_id=offer_id)
                    for traveler_id, offer_id in (
                        (pair.traveler_a_id, pair.traveler_a_offer_id),
                        (pair.traveler_b_id, pair.traveler_b_offer_id),
                    )
                ],
                **pair.model_dump(
                    include={
                        "combined_price_usd",
                        "arrival_gap_minutes",
                        "return_departure_gap_minutes",
                        "time_together_minutes",
                        "total_connections",
                        "combined_travel_minutes",
                    }
                ),
                selection_score=selected.selection_score,
                selection_score_breakdown=selected.score_breakdown,
                price_comparison=PairPriceComparison(
                    lowest_valid_combined_price_usd=baseline,
                    premium_usd=premium,
                    premium_percentage=float(premium / baseline * 100),
                ),
            )
            response_details_by_destination[city.city_id] = (
                city,
                public_pair,
                [
                    _flight_options(
                        travelers[0].traveler_id, eligible[0], pair.traveler_a_offer_id
                    ),
                    _flight_options(
                        travelers[1].traveler_id, eligible[1], pair.traveler_b_offer_id
                    ),
                ],
            )

        with stage("ranking", candidate_count=len(candidates)) as details:
            ranked = rank_destinations(candidates)
            details["result_count"] = len(ranked)
        recommendations = []
        for rank, result in enumerate(ranked[:3], start=1):
            city, pair, options = response_details_by_destination[result.destination_id]
            recommendations.append(
                DestinationRecommendation(
                    rank=rank,
                    destination=DestinationSummary(
                        destination_id=city.city_id,
                        name=city.name,
                        state_code=city.state_code,
                        metro_airport_codes=city.metro_airport_codes,
                    ),
                    score=result.score,
                    score_breakdown=result.score_breakdown,
                    recommended_pair=pair,
                    flight_options_by_traveler=options,
                )
            )
        response_status = "success" if recommendations else "no_match"
        with stage(
            "response_validation",
            validation="passed",
            response_status=response_status,
            result_count=len(recommendations),
        ):
            response = RecommendationResponse(
                status=response_status,
                recommendations=recommendations,
                exclusions=exclusions,
                guidance=None,
                metadata=RecommendationMetadata(
                    evaluated_at=evaluated_at,
                    candidate_pool_version=self.candidate_pool_version,
                    data_mode=data_mode,
                    eligible_destination_count=len(ranked),
                ),
            )
        try:
            with stage("explanation", validation="passed"):
                evidence = build_explanation_evidence(trip_request, response)
                explanations = self.explainer.explain(evidence)
        except Exception as error:
            # The validated ranking remains useful if explanation generation fails.
            logger.warning(
                "recommendation_explanation_failed",
                extra={"error_type": type(error).__name__},
            )
            explanations = None
        if response_status == "no_match" and explanations is None:
            response.guidance = NO_MATCH_GUIDANCE
        self._check_deadline(deadline)
        return ExplainedRecommendationResponse(
            **response.model_dump(),
            explanations=explanations,
        )
