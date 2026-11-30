"""Browser demo routes and the form's session request sequence."""

from fastapi.testclient import TestClient

from travel_ai.main import create_app
from travel_ai.routers.trip_sessions import get_trip_session_service


def test_demo_assets_and_provider_gate(monkeypatch) -> None:
    client = TestClient(create_app())
    assert client.get("/demo/").status_code == 200
    assert client.get("/demo/app.js").status_code == 200
    assert client.get("/demo-config").json() == {
        "ready": False,
        "chat_enabled": False,
    }

    monkeypatch.setenv("FLIGHT_PROVIDER", "duffel")
    monkeypatch.setenv("ORIGIN_RESOLUTION_PROVIDER", "duffel")
    monkeypatch.setenv("EXTRACTION_PROVIDER", "deepseek")
    assert client.get("/demo-config").json() == {
        "ready": True,
        "chat_enabled": True,
    }


def test_form_saves_complete_draft_then_confirms() -> None:
    """Exercise the current PUT contract used by the demo without live calls."""
    get_trip_session_service.cache_clear()
    client = TestClient(create_app())
    initial = client.post("/trip-sessions", json={}).json()
    session_id = initial["session_id"]
    draft = initial["trip_request_draft"]
    draft["travelers"][0].update(display_name="Alice", origin="Boston")
    draft["travelers"][1].update(display_name="Bob", origin="New York")

    partial = client.put(f"/trip-sessions/{session_id}/draft", json=draft)
    assert partial.status_code == 200
    assert partial.json()["state"] == "collecting"

    draft = partial.json()["trip_request_draft"]
    draft.update(start_date="2099-06-10", end_date="2099-06-14")
    for traveler in draft["travelers"]:
        traveler.update(budget_usd=500, max_travel_time_hours=10)
    review = client.put(f"/trip-sessions/{session_id}/draft", json=draft)
    assert review.status_code == 200
    assert review.json()["state"] == "review"

    confirmed = client.post(
        f"/trip-sessions/{session_id}/messages", json={"action": "confirm"}
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["state"] == "results"
    assert confirmed.json()["recommendations"]
    get_trip_session_service.cache_clear()
