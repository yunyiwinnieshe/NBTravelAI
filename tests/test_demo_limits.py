"""The demo rejects over-budget traffic before contacting providers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from travel_ai.clients.duffel import DuffelClient, DuffelSettings
from travel_ai.main import create_app
from travel_ai.providers.duffel import DuffelFlightOfferProvider
from travel_ai.routers import trip_sessions
from travel_ai.routers.recommendations import get_recommendation_service
from travel_ai.schemas.flights import CabinClass
from travel_ai.services import provider_limits
from travel_ai.services.deepseek_preference_extraction import (
    DeepSeekPreferenceExtractor,
)
from travel_ai.services.provider_limits import (
    ProviderCallBudget,
    RequestRateLimit,
    UsageLimitExceeded,
)
from travel_ai.services.recommendation_service import RecommendationService


def test_demo_limits_matched_writes_per_client_and_keeps_health_available(monkeypatch):
    monkeypatch.setenv("DEMO_REQUESTS_PER_MINUTE", "1")
    app = create_app()
    with TestClient(app, client=("192.0.2.10", 50000)) as client:
        assert client.post("/trip-sessions/not-a-route", json={}).status_code == 404
        assert client.put("/trip-sessions", json={}).status_code == 405
        assert client.post("/trip-sessions", json={}).status_code == 200
        denied = client.post(
            "/recommendations",
            json={},
            headers={"X-Real-IP": "192.0.2.20", "X-Forwarded-For": "192.0.2.20"},
        )
        assert denied.status_code == 429
        assert denied.json()["detail"]["code"] == "request_rate_limit"
        assert int(denied.headers["Retry-After"]) > 0
        assert client.get("/health").status_code == 200
        assert client.get("/observability/traces").status_code == 404
        assert denied.headers["X-Trace-ID"]
        assert client.post("/trip-sessions/not-a-route", json={}).status_code == 404
        assert (
            client.put("/trip-sessions/test-session/draft", json={}).status_code == 429
        )
        with TestClient(app, client=("192.0.2.20", 50001)) as visitor_b:
            assert visitor_b.post("/trip-sessions", json={}).status_code == 200


def test_demo_railway_edge_limiting_uses_validated_real_ip(monkeypatch):
    monkeypatch.setenv("DEMO_REQUESTS_PER_MINUTE", "1")
    monkeypatch.setenv("DEMO_TRUST_RAILWAY_EDGE", "1")
    with TestClient(create_app(), client=("192.0.2.100", 50000)) as client:
        route = "/trip-sessions"
        assert client.post(route, json={}).status_code == 400
        assert (
            client.post(
                route,
                json={},
                headers=[("X-Real-IP", "192.0.2.10"), ("X-Real-IP", "192.0.2.20")],
            ).status_code
            == 400
        )
        assert (
            client.post(
                route, json={}, headers={"X-Real-IP": "192.0.2.10, 192.0.2.20"}
            ).status_code
            == 400
        )
        assert (
            client.post(route, json={}, headers={"X-Real-IP": "192.0.2.10"}).status_code
            == 200
        )
        assert (
            client.post(
                route,
                json={},
                headers={
                    "X-Real-IP": "::ffff:192.0.2.10",
                    "X-Forwarded-For": "192.0.2.20",
                },
            ).status_code
            == 429
        )
        assert (
            client.post(route, json={}, headers={"X-Real-IP": "192.0.2.20"}).status_code
            == 200
        )
        assert client.get("/health").status_code == 200


def test_client_buckets_expire_and_capacity_does_not_reset_active_limits(monkeypatch):
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(provider_limits, "monotonic", clock)
    monkeypatch.setattr(RequestRateLimit, "_MAX_CLIENTS", 2)
    limiter = RequestRateLimit(1)

    limiter.reserve("first")
    clock.return_value = 101.0
    limiter.reserve("second")
    with pytest.raises(UsageLimitExceeded):
        limiter.reserve("third")
    with pytest.raises(UsageLimitExceeded):
        limiter.reserve("first")

    clock.return_value = 160.0
    limiter.reserve("third")
    with pytest.raises(UsageLimitExceeded) as error:
        limiter.reserve("second")
    assert error.value.retry_after == 1
    clock.return_value = 161.0
    limiter.reserve("second")


def test_duffel_budget_survives_client_restart(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DUFFEL_DAILY_CALL_LIMIT", "1")
    monkeypatch.setenv("PROVIDER_BUDGET_DB_PATH", str(tmp_path / "usage.sqlite"))
    settings = DuffelSettings(access_token="duffel_test_fake")
    recorded = Mock()

    def handle(request: httpx.Request):
        recorded(request.url.path)
        return httpx.Response(200, json={"data": {"offers": []}})

    query = {
        "origin_airport_code": "BOS",
        "destination_airport_code": "ORD",
        "departure_date": date(2099, 6, 10),
        "return_date": date(2099, 6, 14),
        "cabin_class": CabinClass.ECONOMY,
    }
    with httpx.Client(
        base_url="https://api.duffel.com", transport=httpx.MockTransport(handle)
    ) as http:
        DuffelClient(settings, http).create_offer_request(**query)
        with pytest.raises(UsageLimitExceeded):
            DuffelClient(settings, http).get_place_suggestions(query="Boston")
        service = RecommendationService(
            flight_provider=DuffelFlightOfferProvider(DuffelClient(settings, http))
        )
        app = create_app()
        app.dependency_overrides[get_recommendation_service] = lambda: service
        with TestClient(app) as client:
            response = client.post(
                "/recommendations",
                json={
                    "start_date": "2099-06-10",
                    "end_date": "2099-06-14",
                    "travelers": [
                        {
                            "traveler_id": traveler,
                            "origin_id": origin,
                            "budget_usd": 500,
                            "max_one_way_travel_minutes": 600,
                        }
                        for traveler, origin in (
                            ("alice", "boston_ma"),
                            ("bob", "new_york_ny"),
                        )
                    ],
                },
            )
        assert response.status_code == 429
        assert response.json()["detail"]["code"] == "provider_usage_limit"
    recorded.assert_called_once_with("/air/offer_requests")


def test_deepseek_budget_counts_retry_attempts_and_preserves_draft(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("EXTRACTION_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-key")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("DEEPSEEK_DAILY_BUDGET_USD", "0.31")
    monkeypatch.setenv("PROVIDER_BUDGET_DB_PATH", str(tmp_path / "usage.sqlite"))
    upstream = Mock(return_value=httpx.Response(503))
    with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
        monkeypatch.setattr(
            trip_sessions,
            "DeepSeekPreferenceExtractor",
            lambda: DeepSeekPreferenceExtractor(http_client=http),
        )
        with TestClient(create_app()) as client:
            session = client.post("/trip-sessions", json={}).json()
            repository = trip_sessions.get_trip_session_service().repository
            before = repository.get(session["session_id"])
            response = client.post(
                f"/trip-sessions/{session['session_id']}/messages",
                json={"message": "Leaving from Boston"},
            )
            assert response.status_code == 429
            assert response.json()["detail"]["code"] == "provider_usage_limit"
            assert repository.get(session["session_id"]) == before
    upstream.assert_called_once()


def test_parallel_calls_share_the_same_budget(tmp_path):
    path = tmp_path / "usage.sqlite"
    first = ProviderCallBudget(path, "DEEPSEEK", 1)
    second = ProviderCallBudget(path, "DEEPSEEK", 1)

    def try_reserve(budget):
        try:
            budget.reserve()
        except UsageLimitExceeded:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(try_reserve, [first, second])) == [False, True]
