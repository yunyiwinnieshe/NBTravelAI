"""Acceptance cases for the agreed planning-session behavior (no network)."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from travel_ai.main import create_app
from travel_ai.providers.fixtures import FixtureFlightOfferProvider
from travel_ai.routers.trip_sessions import get_trip_session_service
from travel_ai.schemas.preference_extraction import PreferenceExtractionResult
from travel_ai.schemas.sessions import TripRequestDraft
from travel_ai.services.planning_session_repository import (
    PlanningSessionConflictError,
    SQLitePlanningSessionRepository,
)
from travel_ai.services.preference_extraction import FixturePreferenceExtractor
from travel_ai.services.recommendation_service import (
    RecommendationProviderError,
    RecommendationService,
)
from travel_ai.services.trip_session_service import (
    TripSessionNotReadyError,
    TripSessionService,
)


def extraction(a=None, b=None, issues=None, **dates):
    """Script only mentioned values, keeping both stable IDs in every turn."""
    return PreferenceExtractionResult(
        draft=TripRequestDraft.model_validate(
            {
                "travelers": [
                    {"traveler_id": "traveler_a", **(a or {})},
                    {"traveler_id": "traveler_b", **(b or {})},
                ],
                **dates,
            }
        ),
        status="needs_clarification" if issues else "ready_for_review",
        missing_fields=issues or [],
    )


def issue(path, reason="ambiguous", question="What exact budget does Bob mean?"):
    return {"field_path": path, "reason": reason, "clarification_question": question}


@pytest.fixture
def workflow():
    results = {
        "partial": extraction(
            {"display_name": "Alice", "origin": "Boston"},
            {"display_name": "Bob", "origin": "New York"},
            start_date="2099-06-10",
            end_date="2099-06-14",
        ),
        "complete": extraction(
            {
                "origin": "Boston",
                "display_name": "Alice",
                "budget_usd": 500,
                "max_travel_time_hours": 6,
            },
            {
                "origin": "New York",
                "display_name": "Bob",
                "budget_usd": 450,
                "max_travel_time_hours": 5,
            },
            start_date="2099-06-10",
            end_date="2099-06-14",
        ),
    }
    recommendations = Mock(wraps=RecommendationService())
    service = TripSessionService(FixturePreferenceExtractor(results), recommendations)
    session_id = service.create_session(None).session_id
    return service, session_id, results, recommendations


def test_partial_details_and_two_focused_questions(workflow):
    service, sid, _, recommendations = workflow
    turn = service.add_message(sid, "partial")
    assert turn.state == "collecting"  # Despite extractor claiming readiness.
    assert turn.pending_questions[0].question == (
        "What is Alice's maximum round-trip airfare budget in USD?"
    )
    assert len(turn.pending_questions) == 2
    assert "I have you leaving from Boston and Bob from New York." in (
        turn.assistant_message
    )
    assert all(q.question in turn.assistant_message for q in turn.pending_questions)
    assert len(turn.missing_fields) == 4
    assert [t.origin_id for t in turn.trip_request_draft.travelers] == [
        "boston_ma",
        "new_york_ny",
    ]
    recommendations.get_recommendations.assert_not_called()


def test_named_companion_and_conflicting_dates_are_explained(workflow):
    service, sid, scripts, _ = workflow
    scripts["friend"] = extraction(b={"display_name": "Ivy"})
    first = service.add_message(sid, "friend")
    assert first.trip_request_draft.travelers[0].display_name is None
    assert first.trip_request_draft.travelers[1].display_name == "Ivy"
    assert [q.question for q in first.pending_questions] == [
        "Where are you leaving from?",
        "Where is Ivy leaving from?",
    ]
    assert first.assistant_message.startswith("Got it — you're planning with Ivy.")

    scripts["dates"] = extraction(
        a={"origin": "Boston"},
        b={"origin": "New York"},
        start_date="2099-12-25",
        end_date="2100-01-01",
    )
    conflict = service.add_message(sid, "dates")
    assert str(conflict.trip_request_draft.start_date) == "2099-12-25"
    assert str(conflict.trip_request_draft.end_date) == "2100-01-01"
    assert "8 calendar days" in conflict.assistant_message
    assert conflict.assistant_message.count("Which date would you like to change?") == 1
    assert "When would you like to leave?" not in conflict.assistant_message
    assert len(conflict.pending_questions) == 1
    assert "I have you leaving from Boston and Ivy from New York." in (
        conflict.assistant_message
    )

    scripts["budgets"] = extraction(a={"budget_usd": 2000}, b={"budget_usd": 500})
    after_budgets = service.add_message(sid, "budgets")
    assert "airfare budget" not in after_budgets.assistant_message
    assert "Ivy" in after_budgets.trip_request_draft.travelers[1].display_label
    assert "I've saved your $2,000 flight budget and Ivy's $500 budget." in (
        after_budgets.assistant_message
    )
    scripts["repeat"] = extraction()
    repeated = service.add_message(sid, "repeat")
    assert repeated.assistant_message.startswith("I have the dates you gave me.")
    assert len(repeated.pending_questions) == 1

    scripts["fix"] = extraction(end_date="2099-12-28")
    fixed = service.add_message(sid, "fix")
    assert "Which date would you like to change?" not in fixed.assistant_message
    assert "What is your maximum one-way travel time" in fixed.assistant_message


def test_region_preference_is_confirmed_and_used_for_search(workflow):
    service, sid, scripts, _ = workflow
    scripts["region"] = extraction(destination_region="east_coast")
    turn = service.add_message(sid, "region")
    assert turn.trip_request_draft.destination_region == "east_coast"
    assert "East Coast destinations" in turn.assistant_message
    scripts["complete"] = extraction(
        a={"origin": "Boston", "budget_usd": 500, "max_travel_time_hours": 10},
        b={"origin": "New York", "budget_usd": 500, "max_travel_time_hours": 10},
        start_date="2099-06-10",
        end_date="2099-06-14",
    )
    review = service.add_message(sid, "complete")
    assert "East Coast destinations" in review.assistant_message
    trip = service._build_trip_request(review.trip_request_draft)
    assert trip.destination_region == "east_coast"


def test_unclear_value_preserves_old_value_and_saves_other_preferences(workflow):
    service, sid, scripts, _ = workflow
    service.add_message(sid, "complete")
    scripts["unclear"] = extraction(
        {"preferences": {"interest_tags": ["food"]}},
        {"preferences": {"interest_tags": ["food"]}},
        issues=[issue("travelers.traveler_b.budget_usd")],
    )
    turn = service.add_message(sid, "unclear")
    assert turn.state == "collecting"
    assert turn.trip_request_draft.travelers[1].budget_usd == 450
    assert all(
        t.preferences.interest_tags == ["food"]
        for t in turn.trip_request_draft.travelers
    )
    scripts["name"] = extraction({"display_name": "Winnie"})
    assert service.add_message(sid, "name").state == "collecting"
    scripts["clarify"] = extraction(b={"budget_usd": 450})
    assert service.add_message(sid, "clarify").state == "review"


def test_complete_review_and_single_traveler_correction(workflow):
    service, sid, scripts, recommendations = workflow
    turn = service.add_message(sid, "complete")
    assert turn.state == "review"
    assert "Alice would leave from Boston" in turn.assistant_message
    assert "Bob would leave from New York" in turn.assistant_message
    assert "boston_ma" not in turn.assistant_message
    assert turn.assistant_message.startswith("Here's the trip I have:")
    scripts["correction"] = extraction({"budget_usd": 600})
    updated = service.add_message(sid, "correction")
    assert updated.trip_request_draft.travelers[0].budget_usd == 600
    assert (
        updated.trip_request_draft.travelers[1] == turn.trip_request_draft.travelers[1]
    )
    assert updated.trip_request_draft.start_date == turn.trip_request_draft.start_date
    recommendations.get_recommendations.assert_not_called()


@pytest.mark.parametrize("empty", [False, True])
def test_confirmation_cached_until_change_including_no_match(workflow, empty):
    service, sid, scripts, recommendations = workflow
    service.add_message(sid, "complete")
    if empty:
        scripts["cheap"] = extraction({"budget_usd": 1}, {"budget_usd": 1})
        service.add_message(sid, "cheap")
    first = service.confirm_session(sid)
    assert first.state == ("no_match" if empty else "results")
    assert service.confirm_session(sid) == first
    assert recommendations.get_recommendations.call_count == 1
    scripts["unchanged"] = extraction()
    assert service.add_message(sid, "unchanged") == first
    scripts["change"] = extraction({"budget_usd": 600})
    assert service.add_message(sid, "change").state == "review"
    assert recommendations.get_recommendations.call_count == 1
    service.confirm_session(sid)
    assert recommendations.get_recommendations.call_count == 2


@pytest.mark.parametrize("origin", ["Vancouver", "Tokyo", "New York"])
def test_invalid_or_same_origin_stays_collecting_preserving_valid_values(
    workflow, origin
):
    service, sid, scripts, recommendations = workflow
    service.add_message(sid, "complete")
    scripts["origin"] = extraction({"origin": origin, "budget_usd": 650})
    turn = service.add_message(sid, "origin")
    assert turn.state == "collecting"
    assert turn.trip_request_draft.travelers[0].origin_id == "boston_ma"
    assert turn.trip_request_draft.travelers[0].budget_usd == 650
    with pytest.raises(TripSessionNotReadyError):
        service.confirm_session(sid)
    recommendations.get_recommendations.assert_not_called()


@pytest.mark.parametrize(
    "dates",
    [
        {"start_date": date.today() - timedelta(days=1)},
        {"end_date": "2099-06-20"},
        {"end_date": "2099-06-09"},
    ],
)
def test_bad_dates_do_not_replace_valid_dates(workflow, dates):
    service, sid, scripts, _ = workflow
    previous = service.add_message(sid, "complete")
    scripts["bad dates"] = extraction({"budget_usd": 650}, **dates)
    turn = service.add_message(sid, "bad dates")
    assert turn.state == "collecting"
    assert turn.trip_request_draft.start_date == previous.trip_request_draft.start_date
    assert turn.trip_request_draft.end_date == previous.trip_request_draft.end_date
    assert turn.trip_request_draft.travelers[0].budget_usd == 650


def test_hard_constraints_before_unsupported_preference(workflow):
    service, sid, scripts, _ = workflow
    scripts["unsupported"] = extraction(
        issues=[
            issue(
                "travelers.traveler_a.preferences.interest_tags",
                "unsupported",
                "Ski-in lodging is outside V1. "
                "Would you like to remove that preference?",
            )
        ]
    )
    turn = service.add_message(sid, "unsupported")
    assert "outside V1" in turn.assistant_message
    assert "continue without" in turn.assistant_message
    assert len(turn.pending_questions) == 2
    turn = service.add_message(sid, "complete")
    assert "outside V1" not in turn.assistant_message
    assert len(turn.unsupported_requests) == 1
    scripts["remove"] = extraction({"preferences": {"interest_tags": []}})
    assert service.add_message(sid, "remove").state == "review"


@pytest.mark.parametrize(
    "payload", [{}, {"message": "hi", "action": "confirm"}, {"action": "book"}]
)
def test_message_contract_rejects_invalid_actions(workflow, payload):
    service, sid, _, _ = workflow
    app = create_app()
    app.dependency_overrides[get_trip_session_service] = lambda: service
    with TestClient(app) as client:
        assert (
            client.post(f"/trip-sessions/{sid}/messages", json=payload).status_code
            == 422
        )


def test_confirmation_action_is_idempotent_over_http(workflow):
    service, sid, _, recommendations = workflow
    service.add_message(sid, "complete")
    app = create_app()
    app.dependency_overrides[get_trip_session_service] = lambda: service
    with TestClient(app) as client:
        url = f"/trip-sessions/{sid}/messages"
        assert client.post(url, json={"message": "confirm"}).status_code == 422
        recommendations.get_recommendations.assert_not_called()
        first = client.post(url, json={"action": "confirm"})
        assert first.status_code == 200
        assert client.post(url, json={"action": "confirm"}).json() == first.json()
    assert recommendations.get_recommendations.call_count == 1


def test_concurrent_confirmation_runs_only_once(workflow):
    service, sid, _, recommendations = workflow
    service.add_message(sid, "complete")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(service.confirm_session, [sid, sid]))
    assert results[0] == results[1]
    assert recommendations.get_recommendations.call_count == 1


def test_invalid_correction_after_results_requires_clarification(workflow):
    service, sid, scripts, recommendations = workflow
    service.add_message(sid, "complete")
    service.confirm_session(sid)
    scripts["invalid budget"] = extraction(
        b={"preferences": {"interest_tags": ["food"]}},
        issues=[
            issue(
                "travelers.traveler_a.budget_usd",
                "invalid",
                "Please provide a positive budget in USD.",
            )
        ],
    )
    turn = service.add_message(sid, "invalid budget")
    assert turn.state == "collecting"
    assert not turn.recommendations
    assert turn.trip_request_draft.travelers[0].budget_usd == 500
    assert turn.trip_request_draft.travelers[1].preferences.interest_tags == ["food"]
    with pytest.raises(TripSessionNotReadyError):
        service.confirm_session(sid)
    assert recommendations.get_recommendations.call_count == 1


def test_same_origins_on_first_turn_keeps_one_valid_origin(workflow):
    service, sid, scripts, _ = workflow
    scripts["same"] = extraction({"origin": "Boston"}, {"origin": "Boston"})
    turn = service.add_message(sid, "same")
    assert turn.state == "collecting"
    assert turn.trip_request_draft.travelers[0].origin_id == "boston_ma"
    assert turn.trip_request_draft.travelers[1].origin_id is None


def test_recommendation_failure_does_not_become_no_match_or_cached(workflow):
    service, sid, _, recommendations = workflow
    service.add_message(sid, "complete")
    before = service._get_session(sid)
    recommendations.get_recommendations.side_effect = RuntimeError("provider failure")
    with pytest.raises(RuntimeError, match="provider failure"):
        service.confirm_session(sid)
    assert service._get_session(sid) == before


def test_extraction_failure_does_not_change_saved_session(workflow, monkeypatch):
    service, sid, _, _ = workflow
    before = service._get_session(sid)
    monkeypatch.setattr(
        service.extractor,
        "extract",
        Mock(side_effect=RuntimeError("extraction failed")),
    )

    with pytest.raises(RuntimeError, match="extraction failed"):
        service.add_message(sid, "complete")

    assert service._get_session(sid) == before


def test_repository_save_failure_does_not_change_saved_session(workflow, monkeypatch):
    service, sid, _, _ = workflow
    before = service._get_session(sid)
    monkeypatch.setattr(
        service.repository,
        "save",
        Mock(side_effect=RuntimeError("storage unavailable")),
    )

    with pytest.raises(RuntimeError, match="storage unavailable"):
        service.add_message(sid, "complete")

    assert service._get_session(sid) == before


def test_duplicate_confirmation_does_not_create_another_revision(workflow):
    service, sid, _, _ = workflow
    service.add_message(sid, "complete")
    first = service.confirm_session(sid)
    confirmed = service._get_session(sid)

    assert service.confirm_session(sid) == first
    assert service._get_session(sid).revision == confirmed.revision


def test_stale_revision_maps_to_http_conflict(workflow, monkeypatch):
    service, sid, _, _ = workflow
    before = service._get_session(sid)
    monkeypatch.setattr(
        service.repository,
        "save",
        Mock(side_effect=PlanningSessionConflictError("stale revision")),
    )
    app = create_app()
    app.dependency_overrides[get_trip_session_service] = lambda: service

    with TestClient(app) as client:
        response = client.post(
            f"/trip-sessions/{sid}/messages",
            json={"message": "complete"},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "trip session changed; reload it and try again"
    )
    assert service._get_session(sid) == before


def test_confirmed_result_restored_exactly_after_sqlite_restart(tmp_path):
    evidence_time = datetime(2026, 10, 18, 12, tzinfo=UTC)
    complete = extraction(
        {
            "origin": "Boston",
            "display_name": "Alice",
            "budget_usd": 500,
            "max_travel_time_hours": 6,
        },
        {
            "origin": "New York",
            "display_name": "Bob",
            "budget_usd": 450,
            "max_travel_time_hours": 5,
        },
        start_date="2099-06-10",
        end_date="2099-06-14",
    )
    database_path = tmp_path / "planning-sessions.sqlite"
    repository = SQLitePlanningSessionRepository(database_path)
    recommender = Mock(wraps=RecommendationService(clock=lambda: evidence_time))
    first_service = TripSessionService(
        FixturePreferenceExtractor({"complete": complete}),
        recommender,
        repository=repository,
    )
    session_id = first_service.create_session(None).session_id
    first_service.add_message(session_id, "complete")
    confirmed = first_service.confirm_session(session_id)
    saved_before_restart = repository.get(session_id)
    first_service.close()

    restarted_recommender = Mock()
    restarted_recommender.get_recommendations.side_effect = AssertionError(
        "stored confirmation must not be regenerated"
    )
    restarted_repository = SQLitePlanningSessionRepository(database_path)
    restarted_service = TripSessionService(
        FixturePreferenceExtractor({}),
        restarted_recommender,
        repository=restarted_repository,
    )

    restored = restarted_service.confirm_session(session_id)
    saved_after_restore = restarted_repository.get(session_id)

    assert restored.model_dump_json() == confirmed.model_dump_json()
    assert restored.recommendation_metadata is not None
    assert restored.recommendation_metadata.data_mode == "fixture"
    assert restored.recommendation_metadata.evaluated_at == evidence_time
    assert saved_after_restore == saved_before_restart
    recommender.get_recommendations.assert_called_once()
    restarted_recommender.get_recommendations.assert_not_called()


def test_late_recommendation_cannot_be_saved_after_timeout(workflow):
    service, sid, _, _ = workflow
    service.add_message(sid, "complete")
    started, release = Event(), Event()

    class SlowProvider(FixtureFlightOfferProvider):
        calls = 0

        def search(self, query):
            self.calls += 1
            if self.calls == 1:
                started.set()
                release.wait(2)
            return super().search(query)

    recommendation = RecommendationService(
        flight_provider=SlowProvider(), total_timeout_seconds=0.05
    )
    service.recommendation_service = recommendation
    try:
        with pytest.raises(RecommendationProviderError, match="timed out"):
            service.confirm_session(sid)
        assert started.is_set()
        assert service._get_session(sid).state == "review"
        assert service._get_session(sid).confirmed_result is None
        release.set()
        recommendation.total_timeout_seconds = 1
        assert service.confirm_session(sid).state == "results"
    finally:
        release.set()
