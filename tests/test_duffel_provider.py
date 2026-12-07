"""Tests for Duffel request mapping, errors, and offer normalization."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from travel_ai.clients.duffel import (
    DuffelApiError,
    DuffelAuthenticationError,
    DuffelClient,
    DuffelConfigurationError,
    DuffelRateLimitError,
    DuffelResponseError,
    DuffelSettings,
)
from travel_ai.main import create_app
from travel_ai.providers.duffel import (
    DuffelAirportPlaceProvider,
    DuffelFlightOfferProvider,
)
from travel_ai.routers import recommendations as recommendation_routes
from travel_ai.routers import trip_sessions as session_routes
from travel_ai.routers.trip_sessions import get_trip_session_service
from travel_ai.schemas.flights import FlightSearchQuery
from travel_ai.schemas.locations import LocationSearchQuery
from travel_ai.schemas.trip import TripRequest
from travel_ai.services.ai_tracing import get_trace
from travel_ai.services.live_origin_resolution import (
    SQLiteLocationStore,
    StoredOriginAirportProvider,
)
from travel_ai.services.recommendation_service import RecommendationService

EVALUATED_AT = datetime(2099, 6, 1, 12, tzinfo=UTC)


def search_query(
    origin_airport_codes: list[str] | None = None,
    destination_airport_codes: list[str] | None = None,
) -> FlightSearchQuery:
    """Return a query suitable for the representative Duffel response."""
    return FlightSearchQuery(
        traveler_id="traveler_a",
        origin_id="boston_ma",
        destination_id="chicago_il",
        origin_airport_codes=origin_airport_codes or ["BOS"],
        destination_airport_codes=destination_airport_codes or ["ORD"],
        departure_date=date(2099, 6, 10),
        return_date=date(2099, 6, 14),
    )


def raw_offer(
    *,
    offer_id: str = "off_test_123",
    amount: str = "324.00",
    currency: str = "USD",
) -> dict[str, object]:
    """Return the provider fields Travel AI consumes from one Duffel offer."""
    return {
        "id": offer_id,
        "total_amount": amount,
        "total_currency": currency,
        "expires_at": "2099-06-01T13:00:00Z",
        "slices": [
            {
                "duration": "PT2H30M",
                "segments": [
                    {
                        "origin": {
                            "iata_code": "BOS",
                            "time_zone": "America/New_York",
                        },
                        "destination": {
                            "iata_code": "ORD",
                            "time_zone": "America/Chicago",
                        },
                        "departing_at": "2099-06-10T08:00:00",
                        "arriving_at": "2099-06-10T09:30:00",
                        "marketing_carrier": {"iata_code": "ZZ"},
                        "operating_carrier": {"iata_code": "ZZ"},
                        "marketing_carrier_flight_number": "201",
                    }
                ],
            },
            {
                "duration": "PT2H20M",
                "segments": [
                    {
                        "origin": {
                            "iata_code": "ORD",
                            "time_zone": "America/Chicago",
                        },
                        "destination": {
                            "iata_code": "BOS",
                            "time_zone": "America/New_York",
                        },
                        "departing_at": "2099-06-14T15:00:00",
                        "arriving_at": "2099-06-14T18:20:00",
                        "marketing_carrier": {"iata_code": "ZZ"},
                        "operating_carrier": {"iata_code": "ZZ"},
                        "marketing_carrier_flight_number": "202",
                    }
                ],
            },
        ],
    }


def provider_with_handler(
    handler: httpx.MockTransport,
    *,
    maximum_offers: int = 20,
) -> DuffelFlightOfferProvider:
    """Build a Duffel provider around a network-free HTTP transport."""
    http_client = httpx.Client(
        base_url="https://api.duffel.com",
        transport=handler,
    )
    client = DuffelClient(
        DuffelSettings(access_token="duffel_test_not_a_real_token"),
        http_client=http_client,
    )
    return DuffelFlightOfferProvider(
        client,
        clock=lambda: EVALUATED_AT,
        maximum_offers=maximum_offers,
    )


def place_provider_with_handler(
    handler: httpx.MockTransport,
) -> DuffelAirportPlaceProvider:
    """Build a Duffel Places provider around a network-free HTTP transport."""
    http_client = httpx.Client(
        base_url="https://api.duffel.com",
        transport=handler,
    )
    client = DuffelClient(
        DuffelSettings(access_token="duffel_test_not_a_real_token"),
        http_client=http_client,
    )
    return DuffelAirportPlaceProvider(client)


def test_duffel_test_flights_reach_recommendation_and_session_results(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    searches = []
    fail_search = {"enabled": False}
    no_offers = {"enabled": False}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/places/suggestions":
            name = request.url.params["query"]
            code = {"Boston": "BOS", "New York": "JFK"}[name]
            city_code = {"Boston": "BOS", "New York": "NYC"}[name]
            airport = {
                "id": f"arp_{code.lower()}_us",
                "type": "airport",
                "iata_code": code,
                "name": f"{name} Airport",
                "city_name": name,
                "iata_country_code": "US",
                "latitude": 42.0,
                "longitude": -71.0,
                "time_zone": "America/New_York",
            }
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            **airport,
                            "id": f"cit_{code.lower()}_us",
                            "type": "city",
                            "name": name,
                            "iata_code": city_code,
                            "airports": [airport],
                        }
                    ]
                },
            )
        assert request.url.path == "/air/offer_requests"
        if fail_search["enabled"]:
            return httpx.Response(503, json={"errors": []})
        if no_offers["enabled"]:
            return httpx.Response(200, json={"data": {"offers": []}})
        outbound = json.loads(request.content)["data"]["slices"][0]
        origin, destination = outbound["origin"], outbound["destination"]
        assert origin != destination
        searches.append((origin, destination))
        if destination != "CHI" or origin not in {"BOS", "NYC"}:
            return httpx.Response(200, json={"data": {"offers": []}})
        actual_origin = "JFK" if origin == "NYC" else origin
        offer = raw_offer(offer_id=f"off_test_{actual_origin}")
        offer["slices"][0]["segments"][0]["origin"]["iata_code"] = actual_origin
        offer["slices"][1]["segments"][0]["destination"]["iata_code"] = actual_origin
        return httpx.Response(200, json={"data": {"offers": [offer]}})

    monkeypatch.setenv("FLIGHT_PROVIDER", "duffel")
    monkeypatch.setenv("ORIGIN_RESOLUTION_PROVIDER", "duffel")
    monkeypatch.setenv("ORIGIN_LOCATION_DB_PATH", str(tmp_path / "locations.sqlite3"))
    monkeypatch.setenv("DUFFEL_ACCESS_TOKEN", "duffel_test_not_a_real_token")
    monkeypatch.delenv("ALLOW_EXAMPLE_FLIGHT_RESULTS", raising=False)
    http_client = httpx.Client(
        base_url="https://api.duffel.com", transport=httpx.MockTransport(handle)
    )
    monkeypatch.setattr(
        recommendation_routes,
        "DuffelClient",
        lambda settings: DuffelClient(settings, http_client=http_client),
    )
    monkeypatch.setattr(
        session_routes,
        "DuffelClient",
        lambda settings: DuffelClient(settings, http_client=http_client),
    )
    recommendation_routes.get_recommendation_service.cache_clear()
    get_trip_session_service.cache_clear()
    with TestClient(create_app()) as client:
        created = client.post("/trip-sessions", json={})
        assert created.status_code == 200
        assert "Duffel test-mode" in created.json()["source_notice"]
        assert "Locations: Duffel Places" in created.json()["source_notice"]
        session_id = created.json()["session_id"]
        drafted = client.put(
            f"/trip-sessions/{session_id}/draft",
            json={
                "start_date": "2099-06-10",
                "end_date": "2099-06-14",
                "travelers": [
                    {
                        "traveler_id": traveler_id,
                        "origin": origin,
                        "budget_usd": 500,
                        "max_travel_time_hours": 10,
                    }
                    for traveler_id, origin in (
                        ("traveler_a", "Boston, MA"),
                        ("traveler_b", "New York, NY"),
                    )
                ],
            },
        )
        assert drafted.status_code == 200
        assert all(
            traveler["origin_id"].startswith("loc_")
            for traveler in drafted.json()["trip_request_draft"]["travelers"]
        )
        confirmed = client.post(
            f"/trip-sessions/{session_id}/messages", json={"action": "confirm"}
        )
        assert confirmed.status_code == 200
        assert confirmed.json()["state"] == "results"
        assert (
            confirmed.json()["recommendations"][0]["destination"]["name"] == "Chicago"
        )
        confirmed_explanation = confirmed.json()["explanations"]["destinations"][0]
        assert "Duffel test data" in confirmed_explanation["freshness_note"]
        direct_payload = {
            "start_date": "2099-06-10",
            "end_date": "2099-06-14",
            "travelers": [
                {
                    "traveler_id": traveler["traveler_id"],
                    "origin_id": traveler["origin_id"],
                    "budget_usd": 500,
                    "max_one_way_travel_minutes": 600,
                }
                for traveler in drafted.json()["trip_request_draft"]["travelers"]
            ],
        }
        direct = client.post("/recommendations", json=direct_payload)
        assert direct.status_code == 200
        assert direct.json()["metadata"]["data_mode"] == "duffel_test"
        direct_explanation = direct.json()["explanations"]["destinations"][0]
        assert "Duffel test data" in direct_explanation["freshness_note"]
        unknown_origin = {
            **direct_payload,
            "travelers": [
                {**direct_payload["travelers"][0], "origin_id": "unknown_origin"},
                direct_payload["travelers"][1],
            ],
        }
        rejected = client.post("/recommendations", json=unknown_origin)
        assert rejected.status_code == 422
        assert "choose it again" in rejected.json()["detail"]
        no_offers["enabled"] = True
        no_match = client.post("/recommendations", json=direct_payload)
        assert no_match.status_code == 200
        assert no_match.json()["status"] == "no_match"
        assert no_match.json()["metadata"]["data_mode"] == "duffel_test"
        assert no_match.json()["guidance"] is None
        no_match_explanation = no_match.json()["explanations"]["no_match"]
        assert "Duffel test data" in no_match_explanation["freshness_note"]
        assert no_match_explanation["guidance"]
        no_offers["enabled"] = False
        fail_search["enabled"] = True
        failed = client.post("/recommendations", json=direct_payload)
        assert failed.status_code == 503
        assert failed.json()["detail"]["code"] == "recommendation_provider_unavailable"
        assert "recommendations" not in failed.json()
    assert ("BOS", "CHI") in searches
    assert ("NYC", "CHI") in searches


def test_place_search_expands_city_airports_and_deduplicates_results() -> None:
    """The Boston response becomes unique provider-independent candidates."""

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/places/suggestions"
        assert request.url.params["query"] == "Boston"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "cit_bos_us",
                        "type": "city",
                        "iata_code": "BOS",
                        "name": "Boston",
                        "iata_country_code": "US",
                        "airports": [
                            {
                                "id": "arp_bnh_us",
                                "iata_code": "BNH",
                                "name": "Boston Harbor Seaplane Base",
                                "city_name": "Boston",
                                "iata_country_code": "US",
                                "latitude": 42.352509,
                                "longitude": -71.025732,
                                "time_zone": "America/New_York",
                            },
                            {
                                "id": "arp_bos_us",
                                "iata_code": "BOS",
                                "name": "Logan International Airport",
                                "city_name": "Boston",
                                "iata_country_code": "US",
                                "latitude": 42.364956,
                                "longitude": -71.007381,
                                "time_zone": "America/New_York",
                            },
                        ],
                    },
                    {
                        "id": "arp_bos_us",
                        "type": "airport",
                        "iata_code": "BOS",
                        "name": "Logan International Airport",
                        "city_name": "Boston",
                        "iata_country_code": "US",
                        "latitude": 42.364956,
                        "longitude": -71.007381,
                        "time_zone": "America/New_York",
                    },
                ]
            },
        )

    provider = place_provider_with_handler(httpx.MockTransport(handle))

    candidates = provider.search_airports(LocationSearchQuery(query="Boston"))

    assert [candidate.iata_code for candidate in candidates] == ["BNH", "BOS"]
    assert (
        next(
            candidate for candidate in candidates if candidate.iata_code == "BOS"
        ).associated_with_selected_city
        is True
    )


def test_place_search_supports_coordinate_radius_parameters() -> None:
    """A previously geocoded city can request nearby Duffel airports."""

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.params["lat"] == "42.3601"
        assert request.url.params["lng"] == "-71.0589"
        assert request.url.params["rad"] == "100000"
        return httpx.Response(200, json={"data": []})

    provider = place_provider_with_handler(httpx.MockTransport(handle))

    candidates = provider.search_airports(
        LocationSearchQuery(
            latitude=42.3601,
            longitude=-71.0589,
            radius_metres=100_000,
        )
    )

    assert candidates == []


def test_search_builds_round_trip_request_and_normalizes_offer() -> None:
    """The adapter sends two slices and returns a provider-independent offer."""

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/air/offer_requests"
        assert request.url.params["return_offers"] == "true"
        assert request.url.params["supplier_timeout"] == "10000"
        assert request.headers["Duffel-Version"] == "v2"
        assert request.headers["Authorization"] == (
            "Bearer duffel_test_not_a_real_token"
        )
        assert json.loads(request.content) == {
            "data": {
                "cabin_class": "economy",
                "slices": [
                    {
                        "origin": "BOS",
                        "destination": "ORD",
                        "departure_date": "2099-06-10",
                    },
                    {
                        "origin": "ORD",
                        "destination": "BOS",
                        "departure_date": "2099-06-14",
                    },
                ],
                "passengers": [{"type": "adult"}],
            }
        }
        return httpx.Response(201, json={"data": {"offers": [raw_offer()]}})

    provider = provider_with_handler(httpx.MockTransport(handle))

    offers = provider.search(search_query())

    assert len(offers) == 1
    offer = offers[0]
    assert offer.provider == "duffel"
    assert offer.provider_offer_id == "off_test_123"
    assert offer.offer_id.startswith("duffel_")
    assert offer.total_amount == 324
    assert offer.outbound_slice.duration_minutes == 150
    assert offer.return_slice.duration_minutes == 140
    assert offer.outbound_slice.segments[0].departure_at.tzinfo is not None
    assert offer.outbound_slice.segments[0].arrival_at.tzinfo is not None
    assert offer.outbound_slice.segments[0].departure_at.utcoffset() != (
        offer.outbound_slice.segments[0].arrival_at.utcoffset()
    )
    assert offer.is_round_trip_nonstop is True
    assert offer.is_fixture is False


def test_search_expands_airport_pairs_and_deduplicates_provider_ids() -> None:
    """Repeated provider offers appear once after all approved pairs are searched."""
    request_count = 0

    def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(201, json={"data": {"offers": [raw_offer()]}})

    provider = provider_with_handler(httpx.MockTransport(handle))

    offers = provider.search(
        search_query(
            origin_airport_codes=["BOS", "PVD"],
            destination_airport_codes=["ORD", "MDW"],
        )
    )

    assert request_count == 4
    assert len(offers) == 1


def test_city_search_uses_one_request_and_keeps_approved_airports() -> None:
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["data"]["slices"][0])
        outside = raw_offer(offer_id="off_outside")
        outside["slices"][0]["segments"][0]["destination"]["iata_code"] = "DAL"
        outside["slices"][1]["segments"][0]["origin"]["iata_code"] = "DAL"
        open_jaw = raw_offer(offer_id="off_open_jaw")
        open_jaw["slices"][1]["segments"][0]["destination"]["iata_code"] = "PSM"
        return httpx.Response(
            201, json={"data": {"offers": [raw_offer(), outside, open_jaw]}}
        )

    query = FlightSearchQuery.model_validate(
        {
            **search_query(
                origin_airport_codes=["BOS", "PSM"],
                destination_airport_codes=["ORD", "MDW"],
            ).model_dump(),
            "origin_city_code": "BOS",
            "destination_city_code": "CHI",
        }
    )
    offers = provider_with_handler(httpx.MockTransport(handle)).search(query)

    assert len(requests) == 1
    assert (requests[0]["origin"], requests[0]["destination"]) == ("BOS", "CHI")
    assert [offer.provider_offer_id for offer in offers] == ["off_test_123"]


def test_airport_search_keeps_valid_offers_when_return_airport_differs() -> None:
    mismatched = raw_offer(offer_id="off_mismatched")
    mismatched["slices"][1]["segments"][0]["origin"]["iata_code"] = "MDW"
    provider = provider_with_handler(
        httpx.MockTransport(
            lambda _: httpx.Response(
                201, json={"data": {"offers": [mismatched, raw_offer()]}}
            )
        )
    )

    assert [offer.provider_offer_id for offer in provider.search(search_query())] == [
        "off_test_123"
    ]


def test_recommendation_retries_resolved_airports_after_city_offers_fail_limits(
    tmp_path: Path,
) -> None:
    routes = []

    def handle(request: httpx.Request) -> httpx.Response:
        outbound = json.loads(request.content)["data"]["slices"][0]
        route = (outbound["origin"], outbound["destination"])
        routes.append(route)
        offers = []
        if route in {("DFW", "MIA"), ("CHI", "MIA"), ("ORD", "MIA")}:
            origin = "ORD" if route[0] == "CHI" else route[0]
            offer = raw_offer(
                offer_id=f"off_{route[0].lower()}",
                amount="2100.00" if route[0] == "CHI" else "324.00",
            )
            outbound, inbound = (item["segments"][0] for item in offer["slices"])
            outbound["origin"] = inbound["destination"] = {
                "iata_code": origin,
                "time_zone": "America/Chicago",
            }
            outbound["destination"] = inbound["origin"] = {
                "iata_code": "MIA",
                "time_zone": "America/New_York",
            }
            outbound["arriving_at"] = "2099-06-10T11:30:00"
            offers.append(offer)
        return httpx.Response(201, json={"data": {"offers": offers}})

    store = SQLiteLocationStore(tmp_path / "locations.sqlite3")
    travelers = []
    for traveler_id, name, city_code, airport_codes, budget in (
        ("a", "Dallas", "DFW", ["DAL", "DFW"], 800),
        ("b", "Chicago", "CHI", ["MDW", "ORD"], 2000),
    ):
        origin_id = store.save(
            provider_place_id=f"cit_{city_code.lower()}",
            display_name=name,
            iata_city_code=city_code,
            airport_choice="",
            airport_codes=airport_codes,
        )
        travelers.append(
            {
                "traveler_id": traveler_id,
                "origin_id": origin_id,
                "budget_usd": budget,
                "max_one_way_travel_minutes": 600,
            }
        )
    service = RecommendationService(
        flight_provider=provider_with_handler(httpx.MockTransport(handle)),
        origin_provider=StoredOriginAirportProvider(store),
        clock=lambda: EVALUATED_AT,
    )
    result = service.get_recommendations(
        TripRequest.model_validate(
            {
                "start_date": "2099-06-10",
                "end_date": "2099-06-14",
                "destination_city": "Miami",
                "travelers": travelers,
            }
        )
    )

    assert routes == [
        ("DFW", "MIA"),
        ("CHI", "MIA"),
        ("MDW", "MIA"),
        ("MDW", "FLL"),
        ("ORD", "MIA"),
        ("ORD", "FLL"),
    ]
    assert [item.destination.name for item in result.recommendations] == ["Miami"]
    chicago_options = result.recommendations[0].flight_options_by_traveler[1].options
    assert [option.outbound.origin_airport_code for option in chicago_options] == [
        "ORD"
    ]


def test_search_applies_offer_limit_with_lowest_price_first() -> None:
    """A one-offer bound retains the deterministic lowest-price winner."""

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={
                "data": {
                    "offers": [
                        raw_offer(offer_id="off_expensive", amount="500.00"),
                        raw_offer(offer_id="off_cheapest", amount="250.00"),
                    ]
                }
            },
        )

    provider = provider_with_handler(httpx.MockTransport(handle), maximum_offers=1)

    offers = provider.search(search_query())

    assert [offer.provider_offer_id for offer in offers] == ["off_cheapest"]


def test_search_bound_retains_price_and_travel_time_winners() -> None:
    """The bounded set is diversified instead of containing only cheap offers."""
    cheapest = raw_offer(offer_id="off_cheapest", amount="250.00")
    fastest = raw_offer(offer_id="off_fastest", amount="400.00")
    fastest["slices"][0]["duration"] = "PT1H"  # type: ignore[index]
    fastest["slices"][1]["duration"] = "PT1H"  # type: ignore[index]

    provider = provider_with_handler(
        httpx.MockTransport(
            lambda _request: httpx.Response(
                201,
                json={"data": {"offers": [cheapest, fastest]}},
            )
        ),
        maximum_offers=2,
    )

    offers = provider.search(search_query())

    assert [offer.provider_offer_id for offer in offers] == [
        "off_cheapest",
        "off_fastest",
    ]


def test_search_returns_empty_list_when_duffel_has_no_offers() -> None:
    """A successful search with no availability is not a provider failure."""
    provider = provider_with_handler(
        httpx.MockTransport(
            lambda _request: httpx.Response(201, json={"data": {"offers": []}})
        )
    )

    assert provider.search(search_query()) == []


@pytest.mark.parametrize(
    ("status_code", "expected_error"),
    [
        (401, DuffelAuthenticationError),
        (403, DuffelAuthenticationError),
        (429, DuffelRateLimitError),
        (500, DuffelApiError),
    ],
)
def test_client_translates_http_errors(
    status_code: int,
    expected_error: type[Exception],
) -> None:
    """Provider-specific HTTP failures become stable application errors."""
    provider = provider_with_handler(
        httpx.MockTransport(
            lambda _request: httpx.Response(
                status_code,
                headers={"x-request-id": "request_123"},
                json={"errors": []},
            )
        )
    )

    with pytest.raises(expected_error, match="request_123"):
        provider.search(search_query())


def test_client_translates_timeout_without_exposing_token() -> None:
    """Transport messages remain controlled and do not include credentials."""

    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("provider timeout", request=request)

    provider = provider_with_handler(httpx.MockTransport(handle))

    with pytest.raises(DuffelApiError, match="timed out") as captured:
        provider.search(search_query())

    assert "duffel_test" not in str(captured.value)


@pytest.mark.parametrize(
    ("upstream_status", "reason", "message"),
    [
        (422, "duffel_rejected", "Duffel rejected the flight search."),
        (503, "duffel_unavailable", "Duffel returned a service error."),
        (201, "waypoint_unusable_duffel_response", "Waypoint couldn’t use"),
        (None, "duffel_request_timeout", "Duffel took too long"),
    ],
)
def test_flight_failure_exposes_safe_correlated_diagnostics(
    upstream_status, reason, message, caplog
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if upstream_status is None:
            raise httpx.ReadTimeout("private provider detail", request=request)
        return httpx.Response(
            upstream_status, json={"private_details": "private provider detail"}
        )

    app = create_app()
    service = RecommendationService(
        flight_provider=provider_with_handler(httpx.MockTransport(handle)),
    )
    app.dependency_overrides[recommendation_routes.get_recommendation_service] = (
        lambda: service
    )
    trip = {
        "start_date": "2099-06-10",
        "end_date": "2099-06-14",
        "destination_city": "Seattle",
        "travelers": [
            {
                "traveler_id": traveler,
                "origin_id": origin,
                "budget_usd": 500,
                "max_one_way_travel_minutes": 600,
            }
            for traveler, origin in (("a", "boston_ma"), ("b", "new_york_ny"))
        ],
    }
    with TestClient(app) as client:
        failed = client.post("/recommendations", json=trip)

    assert failed.status_code == 503
    assert message in failed.json()["detail"]["message"]
    trace_id = failed.headers["X-Trace-ID"]
    event = next(
        stage
        for stage in get_trace(trace_id)["stages"]
        if stage["stage"] == "recommendation_failure"
    )
    expected_status = upstream_status if upstream_status in (422, 503) else None
    assert (event["reason"], event["destination_id"], event["upstream_status"]) == (
        reason,
        "seattle_wa",
        expected_status,
    )
    assert f"trace_id={trace_id} reason={reason} destination=seattle_wa" in caplog.text
    assert f"duffel_http_status={expected_status or '-'}" in caplog.text
    assert "private provider detail" not in caplog.text + failed.text


@pytest.mark.parametrize(
    "response",
    [
        {"unexpected": "shape"},
        {"data": {"offers": [raw_offer(currency="GBP")]}},
        {
            "data": {
                "offers": [
                    {
                        **raw_offer(),
                        "slices": [
                            {
                                **raw_offer()["slices"][0],  # type: ignore[index]
                                "duration": "not-a-duration",
                            },
                            raw_offer()["slices"][1],  # type: ignore[index]
                        ],
                    }
                ]
            }
        },
    ],
)
def test_search_rejects_unusable_provider_data(response: dict[str, object]) -> None:
    """Malformed or unsupported provider data cannot enter deterministic ranking."""
    provider = provider_with_handler(
        httpx.MockTransport(lambda _request: httpx.Response(201, json=response))
    )

    with pytest.raises(DuffelResponseError):
        provider.search(search_query())


def test_settings_require_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing secrets fail at configuration rather than at the network boundary."""
    monkeypatch.delenv("DUFFEL_ACCESS_TOKEN", raising=False)

    with pytest.raises(DuffelConfigurationError, match="required"):
        DuffelSettings.from_environment()


def test_settings_reject_live_tokens() -> None:
    """The portfolio integration cannot accidentally access Duffel live mode."""
    with pytest.raises(DuffelConfigurationError, match="test-mode"):
        DuffelSettings(access_token="duffel_live_not_a_real_token")
