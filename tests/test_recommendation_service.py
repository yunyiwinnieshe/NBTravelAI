"""End-to-end offline recommendation workflow tests."""

from datetime import UTC, datetime
from decimal import Decimal
from threading import Event, Lock

import pytest

import travel_ai.services.recommendation_service as recommendation_module
from travel_ai.providers.fixtures import FixtureFlightOfferProvider
from travel_ai.schemas.generated_explanations import ExplainedRecommendationResponse
from travel_ai.schemas.trip import TripRequest
from travel_ai.services.recommendation_service import (
    RecommendationProviderError,
    RecommendationService,
)


def request() -> TripRequest:
    return TripRequest.model_validate(
        {
            "start_date": "2099-06-10",
            "end_date": "2099-06-14",
            "travelers": [
                {
                    "traveler_id": "alice",
                    "origin_id": "boston_ma",
                    "budget_usd": 500,
                    "max_one_way_travel_minutes": 600,
                    "preferences": {"interest_tags": ["food"]},
                },
                {
                    "traveler_id": "bob",
                    "origin_id": "new_york_ny",
                    "budget_usd": 500,
                    "max_one_way_travel_minutes": 600,
                    "preferences": {"interest_tags": ["beach"]},
                },
            ],
        }
    )


def test_workflow_returns_valid_deterministic_ranked_response() -> None:
    service = RecommendationService(clock=lambda: datetime(2026, 9, 19, tzinfo=UTC))
    response = service.get_recommendations(request())
    assert response == service.get_recommendations(request())
    assert (
        ExplainedRecommendationResponse.model_validate_json(response.model_dump_json())
        == response
    )
    assert response.status == "success"
    assert response.metadata.data_mode == "fixture"
    assert response.metadata.eligible_destination_count == 3
    assert {r.destination.destination_id for r in response.recommendations} == {
        "chicago_il",
        "miami_fl",
        "seattle_wa",
    }
    assert [r.rank for r in response.recommendations] == [1, 2, 3]
    assert [r.score for r in response.recommendations] == sorted(
        [r.score for r in response.recommendations],
        reverse=True,
    )
    assert {
        e.traveler_id for e in response.exclusions if e.destination_id == "denver_co"
    } == {"alice", "bob"}
    assert response.explanations is not None
    assert [item.destination_id for item in response.explanations.destinations] == [
        result.destination.destination_id for result in response.recommendations
    ]
    for result in response.recommendations:
        assert {g.traveler_id for g in result.flight_options_by_traveler} == {
            "alice",
            "bob",
        }
        for group in result.flight_options_by_traveler:
            assert 1 <= len(group.options) <= 4
            assert "recommended_pair" in group.options[0].labels
            assert sum("lowest_price" in o.labels for o in group.options) == 1
            assert sum("shortest_travel" in o.labels for o in group.options) == 1
            assert sum("fewest_connections" in o.labels for o in group.options) == 1
            assert all(o.round_trip_price_usd <= 500 for o in group.options)
    chicago = next(
        result
        for result in response.recommendations
        if result.destination.destination_id == "chicago_il"
    )
    alice_flights = next(
        group.options
        for group in chicago.flight_options_by_traveler
        if group.traveler_id == "alice"
    )
    assert ["ZZ101", "ZZ102"] in [
        option.outbound.flight_numbers for option in alice_flights
    ]


@pytest.mark.parametrize(
    ("region", "expected_city"),
    [("east_coast", "miami_fl"), ("west_coast", "seattle_wa")],
)
def test_destination_region_limits_candidate_cities(region, expected_city) -> None:
    trip = request().model_copy(update={"destination_region": region})
    response = RecommendationService().get_recommendations(trip)
    assert [item.destination.destination_id for item in response.recommendations] == [
        expected_city
    ]


def test_specific_city_search_only_returns_that_city() -> None:
    trip = request().model_copy(update={"destination_city": "Chicago"})
    response = RecommendationService().get_recommendations(trip)
    assert [item.destination.destination_id for item in response.recommendations] == [
        "chicago_il"
    ]


@pytest.mark.parametrize("change", ["budget", "dates"])
def test_workflow_returns_no_match(change: str) -> None:
    trip = request()
    if change == "budget":
        trip.travelers[0].budget_usd = Decimal("1")
    else:
        trip = TripRequest.model_validate(
            {**trip.model_dump(), "start_date": "2099-07-10", "end_date": "2099-07-14"}
        )
    response = RecommendationService().get_recommendations(trip)
    assert response.status == "no_match"
    assert response.recommendations == []
    assert response.metadata.eligible_destination_count == 0
    assert response.exclusions


def test_timed_out_searches_cannot_queue_unbounded_workers() -> None:
    release, all_started = Event(), Event()

    class BlockingProvider(FixtureFlightOfferProvider):
        def __init__(self):
            super().__init__()
            self.calls = 0
            self.lock = Lock()

        def search(self, query):
            with self.lock:
                self.calls += 1
                if self.calls == 4:
                    all_started.set()
            release.wait(2)
            return super().search(query)

    service = RecommendationService(
        flight_provider=BlockingProvider(), total_timeout_seconds=0.05
    )
    try:
        for _ in range(4):
            with pytest.raises(RecommendationProviderError, match="timed out"):
                service.get_recommendations(request())
        assert all_started.wait(1)
        with pytest.raises(RecommendationProviderError, match="busy"):
            service.get_recommendations(request())
    finally:
        release.set()
        acquired = 0
        try:
            for _ in range(4):
                assert recommendation_module._slots.acquire(timeout=1)
                acquired += 1
        finally:
            for _ in range(acquired):
                recommendation_module._slots.release()


@pytest.mark.parametrize("no_match", [False, True])
def test_explanation_failure_preserves_ranked_result(
    monkeypatch: pytest.MonkeyPatch, no_match: bool
) -> None:
    service = RecommendationService()
    trip = request()
    if no_match:
        trip.travelers[0].budget_usd = Decimal("1")

    def fail_explanation(_evidence: object) -> None:
        raise RuntimeError("explanation unavailable")

    monkeypatch.setattr(service.explainer, "explain", fail_explanation)
    response = service.get_recommendations(trip)

    assert response.status == ("no_match" if no_match else "success")
    assert bool(response.recommendations) is not no_match
    assert response.explanations is None
    assert (response.guidance is not None) is no_match
    assert (
        ExplainedRecommendationResponse.model_validate_json(response.model_dump_json())
        == response
    )


def test_fixture_results_do_not_depend_on_traveler_order_or_previous_request() -> None:
    service = RecommendationService(clock=lambda: datetime(2026, 9, 19, tzinfo=UTC))
    trip = request()
    original = service.get_recommendations(trip)
    trip.travelers.reverse()
    reversed_result = service.get_recommendations(trip)
    assert [
        (r.destination.destination_id, r.score) for r in original.recommendations
    ] == [
        (r.destination.destination_id, r.score) for r in reversed_result.recommendations
    ]
    assert service.get_recommendations(request()) == original


class DifferentAirportProvider(FixtureFlightOfferProvider):
    def search(self, query):
        offers = super().search(query)
        if query.destination_id != "chicago_il":
            return []
        if query.origin_id == "new_york_ny":
            for offer in offers:
                offer.outbound_slice.destination_airport_code = "MDW"
                offer.outbound_slice.segments[-1].destination_airport_code = "MDW"
                offer.return_slice.origin_airport_code = "MDW"
                offer.return_slice.segments[0].origin_airport_code = "MDW"
        return offers


def test_eligible_offers_without_pair_have_pair_level_exclusion() -> None:
    response = RecommendationService(
        flight_provider=DifferentAirportProvider()
    ).get_recommendations(request())
    assert response.status == "no_match"
    exclusions = [e for e in response.exclusions if e.destination_id == "chicago_il"]
    assert len(exclusions) == 1
    assert exclusions[0].reason_code == "no_compatible_flight_pair"
    assert exclusions[0].traveler_id is None


class FourthCityProvider(FixtureFlightOfferProvider):
    def search(self, query):
        if query.destination_id != "denver_co":
            return super().search(query)
        alternate = query.model_copy(
            update={
                "destination_id": "chicago_il",
                "destination_airport_codes": ["ORD"],
            }
        )
        offers = super().search(alternate)
        for offer in offers:
            offer.destination_id = "denver_co"
            offer.offer_id += "_denver"
            offer.outbound_slice.destination_airport_code = "DEN"
            offer.outbound_slice.segments[-1].destination_airport_code = "DEN"
            offer.return_slice.origin_airport_code = "DEN"
            offer.return_slice.segments[0].origin_airport_code = "DEN"
        return offers


def test_top_three_limit_preserves_total_eligible_count() -> None:
    response = RecommendationService(
        flight_provider=FourthCityProvider()
    ).get_recommendations(request())
    assert response.metadata.eligible_destination_count == 4
    assert len(response.recommendations) == 3
    assert not any(
        e.destination_id in {"chicago_il", "denver_co", "miami_fl", "seattle_wa"}
        for e in response.exclusions
    )


def test_workflow_logs_offer_rejection_reasons_without_traveler_ids(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("INFO", logger="travel_ai.services.recommendation_service"):
        response = RecommendationService().get_recommendations(request())
    records = [
        r for r in caplog.records if r.message == "recommendation_offer_rejected"
    ]
    assert [(r.destination_id, r.reason_codes) for r in records] == [
        ("denver_co", ["budget_exceeded"]),
        ("denver_co", ["max_travel_time_exceeded"]),
    ]
    assert all(
        not hasattr(r, "traveler_id")
        and not hasattr(r, "offer_id")
        and not hasattr(r, "trip_request")
        and not hasattr(r, "offers")
        for r in records
    )
    assert {e.reason_code for e in response.exclusions} == {"no_eligible_flight"}


@pytest.mark.parametrize("return_offers", [False, True])
def test_external_provider_does_not_accept_example_offers(return_offers: bool) -> None:
    class LiveProvider(FixtureFlightOfferProvider):
        calls = 0

        @property
        def data_mode(self):
            return "live"

        def search(self, query):
            self.calls += 1
            return super().search(query) if return_offers else []

    provider = LiveProvider()
    service = RecommendationService(flight_provider=provider)
    if return_offers:
        with pytest.raises(
            RecommendationProviderError, match="temporarily unavailable"
        ):
            service.get_recommendations(request())
    else:
        response = service.get_recommendations(request())
        assert response.status == "no_match"
        assert response.metadata.data_mode == "live"
    assert provider.calls > 0


def test_fixture_provider_cannot_return_live_offers() -> None:
    class MisconfiguredProvider(FixtureFlightOfferProvider):
        def search(self, query):
            return [
                offer.model_copy(update={"is_fixture": False})
                for offer in super().search(query)
            ]

    with pytest.raises(RecommendationProviderError, match="temporarily unavailable"):
        RecommendationService(
            flight_provider=MisconfiguredProvider()
        ).get_recommendations(request())
