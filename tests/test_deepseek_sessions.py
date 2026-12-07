"""Session API integration with real extraction code and mocked DeepSeek HTTP."""

import json
from threading import Event
from time import monotonic
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from travel_ai.main import create_app
from travel_ai.routers import trip_sessions as routes
from travel_ai.services.deepseek_preference_extraction import (
    DeepSeekConfigurationError,
    DeepSeekPreferenceExtractor,
    DeepSeekSettings,
)
from travel_ai.services.planning_session_repository import (
    InMemoryPlanningSessionRepository,
    SQLitePlanningSessionRepository,
)
from travel_ai.services.session_extraction import (
    SessionExtractionPolicy,
)


def reply(
    operations=None,
    issues=None,
    unsupported=None,
    acknowledgments=None,
    planner_reply=None,
):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "operations": operations or [],
                                "missing_fields": issues or [],
                                "unsupported_requests": unsupported or [],
                                "acknowledged_unsupported": acknowledgments or [],
                                "planner_reply": planner_reply,
                            }
                        )
                    },
                }
            ]
        },
    )


def op(path, value, evidence, action="set"):
    return dict(op=action, field_path=path, value=value, evidence=evidence)


COMPLETE = (
    "I'm Alice from Boston; Bob is from New York. "
    "June 10–14, 2099; $500 USD airfare each, 10 hours each."
)


def complete_reply(message=COMPLETE, planner_reply=None):
    return reply(
        [
            op("start_date", "2099-06-10", message),
            op("end_date", "2099-06-14", message),
            *[
                op(f"travelers.{tid}.{field}", value, message)
                for tid, name, origin in [
                    ("traveler_a", "Alice", "Boston"),
                    ("traveler_b", "Bob", "New York"),
                ]
                for field, value in [
                    ("display_name", name),
                    ("origin", origin),
                    ("budget_usd", 500),
                    ("max_travel_time_hours", 10),
                ]
            ],
        ],
        planner_reply=planner_reply,
    )


@pytest.fixture
def live_api(monkeypatch):
    """Select the live factory but replace only its network transport."""
    routes.get_trip_session_service.cache_clear()
    monkeypatch.setenv("EXTRACTION_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_MAX_RETRIES", "1")
    script = {"handler": lambda request, context: reply()}
    calls = []

    def handler(request):
        context = json.loads(json.loads(request.content)["messages"][1]["content"])
        calls.append(context)
        return script["handler"](request, context)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        monkeypatch.setattr(
            routes,
            "DeepSeekPreferenceExtractor",
            lambda: DeepSeekPreferenceExtractor(
                DeepSeekSettings.from_environment(),
                http_client=http,
            ),
        )
        with TestClient(create_app()) as client:
            service = routes.get_trip_session_service()
            service.recommendation_service = Mock(wraps=service.recommendation_service)
            yield client, service, script, calls
    routes.get_trip_session_service.cache_clear()


def start_complete(live_api):
    client, service, script, calls = live_api
    script["handler"] = lambda request, context: complete_reply()
    result = client.post("/trip-sessions", json={"initial_message": COMPLETE})
    assert result.status_code == 200, result.text
    assert result.json()["state"] == "review"
    service.recommendation_service.get_recommendations.assert_not_called()
    return result.json()


def snapshot(service, sid):
    session = service._get_session(sid)
    return (
        session.draft.model_dump(),
        dict(session.issues),
        session.state,
        list(session.missing_questions),
        dict(session.unsupported),
        session.confirmed_result.model_dump() if session.confirmed_result else None,
    )


def test_live_factory_complete_correct_confirm_and_no_match(live_api):
    client, service, script, calls = live_api
    first = start_complete(live_api)
    sid = first["session_id"]
    url = f"/trip-sessions/{sid}/messages"
    message = "My airfare budget is $600 USD."
    script["handler"] = lambda request, context: reply(
        [
            op("travelers.traveler_a.budget_usd", 600, message),
        ]
    )
    updated = client.post(url, json={"message": message}).json()
    assert (
        updated["trip_request_draft"]["travelers"][1]
        == first["trip_request_draft"]["travelers"][1]
    )
    assert (
        updated["trip_request_draft"]["start_date"]
        == first["trip_request_draft"]["start_date"]
    )
    assert updated["trip_request_draft"]["travelers"][0]["budget_usd"] == 600
    service.recommendation_service.get_recommendations.assert_not_called()
    # Merely typing confirm does not bypass the structured confirmation gate.
    script["handler"] = lambda request, context: reply()
    assert client.post(url, json={"message": "confirm"}).json()["state"] == "review"
    before = len(calls)
    confirmed = client.post(url, json={"action": "confirm"})
    assert confirmed.json()["state"] == "results"
    assert client.post(url, json={"action": "confirm"}).json() == confirmed.json()
    assert len(calls) == before
    assert service.recommendation_service.get_recommendations.call_count == 1
    message = "We each have a $1 USD airfare budget now."
    script["handler"] = lambda request, context: reply(
        [
            op(f"travelers.{tid}.budget_usd", 1, message)
            for tid in ("traveler_a", "traveler_b")
        ]
    )
    assert client.post(url, json={"message": message}).json()["state"] == "review"
    assert client.post(url, json={"action": "confirm"}).json()["state"] == "no_match"


@pytest.mark.parametrize(
    ("failure", "status", "attempts"),
    [
        ("timeout", 503, 2),
        ("connection", 503, 2),
        ("server", 503, 2),
        ("rate", 503, 2),
        ("json", 502, 1),
        ("auth", 503, 1),
        ("path", 502, 1),
    ],
)
def test_provider_failures_preserve_entire_session(
    live_api, monkeypatch, caplog, failure, status, attempts
):
    client, service, script, calls = live_api
    monkeypatch.setenv("ENABLE_LOCAL_AI_DASHBOARD", "1")
    monkeypatch.setenv("LOCAL_AI_DASHBOARD_PASSWORD", "test-password")
    sid = start_complete(live_api)["session_id"]
    client.post(f"/trip-sessions/{sid}/messages", json={"action": "confirm"})
    before = snapshot(service, sid)
    count = len(calls)

    def fail(request, context):
        if failure == "timeout":
            raise httpx.ReadTimeout("secret details", request=request)
        if failure == "connection":
            raise httpx.ConnectError("secret details", request=request)
        if failure in ("server", "rate", "auth"):
            return httpx.Response(
                {"server": 503, "rate": 429, "auth": 401}[failure],
                text="secret details",
            )
        if failure == "path":
            return reply([op("travelers.evil.budget_usd", 800, "800")])
        return httpx.Response(200, json={"choices": []})

    script["handler"] = fail
    private_message = "Budget 800 for Private Person private@example.invalid"
    response = client.post(
        f"/trip-sessions/{sid}/messages", json={"message": private_message}
    )
    assert response.status_code == status
    assert "secret" not in response.text
    assert snapshot(service, sid) == before
    assert len(calls) - count == attempts
    trace = client.get(
        f"/observability/traces/{response.headers['X-Trace-ID']}",
        auth=("local", "test-password"),
    ).json()
    assert [
        event["retry_attempt"]
        for event in trace["stages"]
        if event["stage"] == "extraction_attempt"
    ] == list(range(1, attempts + 1))
    assert (
        len(
            [
                event
                for event in trace["stages"]
                if event["stage"] == "extraction_provider"
            ]
        )
        == attempts
    )
    assert trace["stages"][-1]["http_status"] == status
    reason = {
        "timeout": "deepseek_timeout",
        "connection": "deepseek_connection_error",
        "server": "deepseek_unavailable",
        "rate": "deepseek_unavailable",
        "auth": "deepseek_authentication",
        "json": "invalid_response_format",
        "path": "unverified_edit",
    }[failure]
    event = next(s for s in trace["stages"] if s["stage"] == "extraction_failure")
    assert event["reason"] == reason
    assert event["upstream_status"] == {"server": 503, "rate": 429, "auth": 401}.get(
        failure
    )
    trace_id = response.headers["X-Trace-ID"]
    assert f"trip_extraction_failed trace_id={trace_id} reason={reason}" in caplog.text
    if status == 502:
        assert (
            "Waypoint couldn’t verify DeepSeek’s reply"
            in response.json()["detail"]["message"]
        )
    calls_view = client.get(
        "/observability/ai-calls", auth=("local", "test-password")
    ).json()
    observed = json.dumps(
        {
            "trace": trace,
            "calls": calls_view,
            "logs": [record.__dict__ for record in caplog.records],
        },
        default=str,
    )
    for private_value in (
        "Private Person",
        "private@example.invalid",
        "secret details",
        "test-key",
    ):
        assert private_value not in observed


def test_failed_extraction_can_continue_with_structured_draft(live_api):
    client, service, script, _ = live_api
    first = start_complete(live_api)
    sid = first["session_id"]
    before = snapshot(service, sid)
    script["handler"] = lambda request, context: httpx.Response(503)
    failed = client.post(
        f"/trip-sessions/{sid}/messages", json={"message": "Change my budget"}
    )
    assert failed.status_code == 503
    assert "switch to Guided form" in failed.json()["detail"]["message"]
    assert snapshot(service, sid) == before

    draft = first["trip_request_draft"]
    draft["travelers"][0]["traveler_id"] = "other"
    rejected = client.put(f"/trip-sessions/{sid}/draft", json=draft)
    assert rejected.status_code == 422
    assert snapshot(service, sid) == before

    draft["travelers"][0]["traveler_id"] = "traveler_a"
    draft["travelers"][0]["origin"] = "Atlantis"
    rejected_origin = client.put(f"/trip-sessions/{sid}/draft", json=draft)
    assert rejected_origin.status_code == 422
    assert snapshot(service, sid) == before

    draft["travelers"][0]["origin"] = "Boston"
    draft["travelers"][0]["budget_usd"] = 700
    draft["travelers"][0]["origin_id"] = "new_york_ny"
    updated = client.put(f"/trip-sessions/{sid}/draft", json=draft)
    assert updated.status_code == 200
    body = updated.json()
    assert body["state"] == "review"
    assert body["trip_request_draft"]["travelers"][0]["budget_usd"] == 700
    assert body["trip_request_draft"]["travelers"][0]["origin_id"] == "boston_ma"
    assert "Trip messages: DeepSeek" in body["source_notice"]
    assert "examples, not live quotes" in body["source_notice"]
    assert (
        client.post(
            f"/trip-sessions/{sid}/messages", json={"action": "confirm"}
        ).json()["state"]
        == "results"
    )


def test_failed_initial_message_leaves_no_orphan_session(live_api):
    client, service, script, _ = live_api
    script["handler"] = lambda request, context: httpx.Response(401)
    repository = service.repository
    assert isinstance(repository, InMemoryPlanningSessionRepository)
    before = len(repository)
    assert (
        client.post("/trip-sessions", json={"initial_message": "Hello"}).status_code
        == 503
    )
    assert len(repository) == before
    empty = client.post("/trip-sessions", json={}).json()
    structured = client.put(
        f"/trip-sessions/{empty['session_id']}/draft",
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
                    ("traveler_a", "Boston"),
                    ("traveler_b", "New York"),
                )
            ],
        },
    )
    assert structured.status_code == 200
    assert structured.json()["state"] == "review"


def test_retry_once_then_success(live_api, monkeypatch):
    client, service, script, calls = live_api
    monkeypatch.setenv("ENABLE_LOCAL_AI_DASHBOARD", "1")
    monkeypatch.setenv("LOCAL_AI_DASHBOARD_PASSWORD", "test-password")

    def handler(request, context):
        if len(calls) == 1:
            return httpx.Response(503)
        response = complete_reply().json()
        response["usage"] = {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "prompt_cache_hit_tokens": 40,
        }
        response["system_fingerprint"] = "fp-mock-version"
        return httpx.Response(200, json=response)

    script["handler"] = handler
    response = client.post("/trip-sessions", json={"initial_message": COMPLETE})
    assert response.json()["state"] == "review"
    assert len(calls) == 2
    trace_id = response.headers["X-Trace-ID"]
    trace = client.get(
        f"/observability/traces/{trace_id}", auth=("local", "test-password")
    ).json()
    assert [
        event["retry_attempt"]
        for event in trace["stages"]
        if event["stage"] == "extraction_attempt"
    ] == [1, 2]
    provider_calls = [
        event for event in trace["stages"] if event["stage"] == "extraction_provider"
    ]
    assert len(provider_calls) == 2
    assert "cache" not in provider_calls[0]
    assert provider_calls[1]["cache"] == "hit"
    assert provider_calls[1]["prompt_tokens"] == 100
    assert provider_calls[1]["version"] == "fp-mock-version"
    assert provider_calls[1]["estimated_cost_usd"] == 0.00004224
    assert trace["estimated_known_cost_usd"] == 0.00004224
    assert trace["unpriced_attempts"] == 1


def test_short_answer_uses_only_displayed_questions(live_api):
    client, service, script, calls = live_api
    initial = client.post("/trip-sessions", json={}).json()
    sid = initial["session_id"]
    assert len(initial["pending_questions"]) == 2
    script["handler"] = lambda request, context: complete_reply()
    client.post(f"/trip-sessions/{sid}/messages", json={"message": COMPLETE})
    message = "Remove my airfare budget."
    script["handler"] = lambda request, context: reply(
        [op("travelers.traveler_a.budget_usd", None, message, "remove")]
    )
    result = client.post(
        f"/trip-sessions/{sid}/messages", json={"message": message}
    ).json()
    assert result["trip_request_draft"]["travelers"][0]["budget_usd"] is None
    assert len(result["pending_questions"]) == 1
    script["handler"] = lambda request, context: reply(
        [op("travelers.traveler_a.budget_usd", 800, "800")]
    )
    result = client.post(
        f"/trip-sessions/{sid}/messages", json={"message": "800"}
    ).json()
    assert (
        calls[-1]["conversation_context"]["pending_questions"][0]["field_path"]
        == "travelers.traveler_a.budget_usd"
    )
    assert result["state"] == "review"
    assert result["trip_request_draft"]["travelers"][0]["budget_usd"] == 800


@pytest.mark.parametrize("natural", [False, True])
def test_unsupported_notice_persists_until_explicit_acknowledgment(live_api, natural):
    client, service, script, calls = live_api
    sid = start_complete(live_api)["session_id"]
    url = f"/trip-sessions/{sid}/messages"
    message = "I want a hotel with a pool."
    script["handler"] = lambda request, context: reply(
        unsupported=[
            {
                "user_text": message,
                "explanation": "Hotel preferences aren't supported yet.",
            }
        ]
    )
    result = client.post(url, json={"message": message}).json()
    assert result["state"] == "collecting"
    assert "continue without" in result["assistant_message"]
    request_id = result["unsupported_requests"][0]["request_id"]
    assert client.post(url, json={"action": "confirm"}).status_code == 422
    script["handler"] = lambda request, context: reply()
    result = client.post(url, json={"message": "Hello"}).json()
    assert result["unsupported_requests"][0]["request_id"] == request_id
    assert "Hotel preferences" not in result["assistant_message"]
    assert "earlier request" in result["assistant_message"]
    if natural:
        script["handler"] = lambda request, context: reply(
            acknowledgments=[
                {
                    "request_id": request_id,
                    "evidence": "Yes, continue without the hotel request.",
                }
            ]
        )
        result = client.post(
            url, json={"message": "Yes, continue without the hotel request."}
        ).json()
        assert (
            calls[-1]["conversation_context"]["unsupported_requests"][0]["request_id"]
            == request_id
        )
    else:
        result = client.post(
            url, json={"action": "continue_without_unsupported"}
        ).json()
    assert result["state"] == "review"
    assert result["unsupported_requests"] == []
    assert result["deferred_requests"] == [message]
    service.recommendation_service.get_recommendations.assert_not_called()
    assert client.post(url, json={"action": "confirm"}).json()["state"] == "results"


def test_invalid_acknowledgment_cannot_erase_pending_notice(live_api, monkeypatch):
    client, service, script, _ = live_api
    monkeypatch.setenv("ENABLE_LOCAL_AI_DASHBOARD", "1")
    monkeypatch.setenv("LOCAL_AI_DASHBOARD_PASSWORD", "test-password")
    sid = start_complete(live_api)["session_id"]
    script["handler"] = lambda request, context: reply(
        acknowledgments=[
            {
                "request_id": "invented",
                "evidence": "yes",
            }
        ]
    )
    before = snapshot(service, sid)
    response = client.post(f"/trip-sessions/{sid}/messages", json={"message": "yes"})
    assert response.status_code == 502
    assert snapshot(service, sid) == before
    trace = client.get(
        f"/observability/traces/{response.headers['X-Trace-ID']}",
        auth=("local", "test-password"),
    ).json()
    assert any(
        event["stage"] == "provider_output_validation"
        and event["validation"] == "failed"
        for event in trace["stages"]
    )


def test_late_success_after_deadline_never_changes_saved_draft(live_api):
    client, service, script, _ = live_api
    sid = start_complete(live_api)["session_id"]
    service.extractor._policy = SessionExtractionPolicy(total_timeout_seconds=0.05)
    started, release = Event(), Event()
    message = "My airfare budget is $900 USD."

    def delayed(request, context):
        started.set()
        release.wait(2)
        return reply([op("travelers.traveler_a.budget_usd", 900, message)])

    script["handler"] = delayed
    before = snapshot(service, sid)
    start = monotonic()
    response = client.post(f"/trip-sessions/{sid}/messages", json={"message": message})
    assert response.status_code == 503
    assert monotonic() - start < 1
    assert started.is_set()
    release.set()
    service.extractor.close()
    assert snapshot(service, sid) == before


def test_factory_rejects_unknown_mode_and_missing_credentials(monkeypatch):
    for provider in ("unknown", "deepseek"):
        routes.get_trip_session_service.cache_clear()
        monkeypatch.setenv("EXTRACTION_PROVIDER", provider)
        with pytest.raises(DeepSeekConfigurationError):
            routes.get_trip_session_service()


@pytest.mark.parametrize(
    "variable,value",
    [
        ("DEEPSEEK_MAX_RETRIES", "3"),
        ("DEEPSEEK_MAX_RETRIES", "-1"),
        ("DEEPSEEK_TOTAL_TIMEOUT_SECONDS", "nan"),
        ("DEEPSEEK_TOTAL_TIMEOUT_SECONDS", "0"),
    ],
)
def test_invalid_retry_policy(monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    with pytest.raises(DeepSeekConfigurationError):
        SessionExtractionPolicy.from_environment()


def test_ambiguous_short_reply_keeps_both_budgets_unchanged(live_api):
    client, service, script, calls = live_api
    sid = start_complete(live_api)["session_id"]
    url = f"/trip-sessions/{sid}/messages"
    message = "Remove both our airfare budgets."
    script["handler"] = lambda request, context: reply(
        [
            op(f"travelers.{tid}.budget_usd", None, message, "remove")
            for tid in ("traveler_a", "traveler_b")
        ]
    )
    result = client.post(url, json={"message": message}).json()
    assert len(result["pending_questions"]) == 2
    script["handler"] = lambda request, context: reply(
        issues=[
            {
                "field_path": "travelers.traveler_a.budget_usd",
                "reason": "ambiguous",
                "clarification_question": "Is $800 for you, Jamie, or each of you?",
            }
        ]
    )
    result = client.post(url, json={"message": "800"}).json()
    assert len(calls[-1]["conversation_context"]["pending_questions"]) == 2
    assert result["state"] == "collecting"
    assert all(
        t["budget_usd"] is None for t in result["trip_request_draft"]["travelers"]
    )


def test_unsupported_origin_does_not_replace_saved_origin(live_api):
    client, service, script, _ = live_api
    first = start_complete(live_api)
    sid = first["session_id"]
    message = "I am leaving from Chicago and my airfare budget is $700 USD."
    script["handler"] = lambda request, context: reply(
        [
            op("travelers.traveler_a.origin", "Chicago", message),
            op("travelers.traveler_a.budget_usd", 700, message),
        ]
    )
    result = client.post(
        f"/trip-sessions/{sid}/messages", json={"message": message}
    ).json()
    assert result["state"] == "collecting"
    assert result["trip_request_draft"]["travelers"][0]["origin"] == "Boston"
    assert result["trip_request_draft"]["travelers"][0]["budget_usd"] == 700
    assert "Boston or New York" in result["assistant_message"]


def test_proposed_date_change_waits_for_confirmation(live_api):
    client, _, script, _ = live_api
    first = start_complete(live_api)
    proposed = "Did you mean leaving on October 10, 2099?"
    script["handler"] = lambda request, context: reply(
        issues=[
            {
                "field_path": "start_date",
                "reason": "ambiguous",
                "clarification_question": proposed,
            }
        ],
        planner_reply={"question_field": "start_date", "text": proposed},
    )
    result = client.post(
        f"/trip-sessions/{first['session_id']}/messages", json={"message": "October 10"}
    ).json()
    assert result["state"] == "collecting"
    assert result["assistant_message"] == proposed
    assert result["trip_request_draft"] == first["trip_request_draft"]


def test_short_year_reply_retains_original_date_question_context(live_api):
    client, service, script, calls = live_api
    sid = start_complete(live_api)["session_id"]
    url = f"/trip-sessions/{sid}/messages"
    script["handler"] = lambda request, context: reply(
        issues=[
            {
                "field_path": "start_date",
                "reason": "ambiguous",
                "clarification_question": "What year do you mean?",
            }
        ]
    )
    question = client.post(url, json={"message": "Change departure to June 11."}).json()
    assert (
        question["pending_questions"][0]["source_message"]
        == "Change departure to June 11."
    )
    script["handler"] = lambda request, context: reply(
        [
            op("start_date", "2099-06-11", "2099"),
        ]
    )
    result = client.post(url, json={"message": "2099"}).json()
    assert result["state"] == "review"
    assert result["trip_request_draft"] == {
        **question["trip_request_draft"],
        "start_date": "2099-06-11",
    }
    assert result["missing_fields"] == []
    assert result["pending_questions"] == []
    assert result["recommendations"] == []
    assert (
        calls[-1]["conversation_context"]["pending_questions"][0]["source_message"]
        == "Change departure to June 11."
    )


def test_exception_during_merge_does_not_partially_commit(live_api):
    from travel_ai.schemas.preference_extraction import PreferenceExtractionResult
    from travel_ai.schemas.sessions import TravelerPreferencesDraft, TripRequestDraft

    client, service, script, _ = live_api
    sid = start_complete(live_api)["session_id"]
    before = snapshot(service, sid)
    # Bypass Pydantic to emulate a faulty custom extractor implementation.
    invalid = TravelerPreferencesDraft.model_construct(
        traveler_id="traveler_a",
        budget_usd=800,
        preferences={"interest_tags": ["invented"]},
    )
    result = PreferenceExtractionResult.model_construct(
        draft=TripRequestDraft.model_construct(
            travelers=[
                invalid,
                TravelerPreferencesDraft(traveler_id="traveler_b"),
            ]
        ),
        status="ready_for_review",
        missing_fields=[],
        unsupported_requests=[],
        acknowledged_unsupported=[],
    )
    service.extractor.close()
    service.extractor = Mock()
    service.extractor.extract.return_value = result
    with pytest.warns(UserWarning):
        response = client.post(
            f"/trip-sessions/{sid}/messages", json={"message": "change"}
        )
    assert response.status_code == 422
    assert snapshot(service, sid) == before


@pytest.mark.parametrize("proposed_date", [None, "2020-06-11", "2099-06-15"])
def test_year_reply_does_not_clear_issue_without_valid_update(live_api, proposed_date):
    client, service, script, _ = live_api
    sid = start_complete(live_api)["session_id"]
    url = f"/trip-sessions/{sid}/messages"
    script["handler"] = lambda request, context: reply(
        issues=[
            {
                "field_path": "start_date",
                "reason": "ambiguous",
                "clarification_question": "What year is your June 11 departure?",
            }
        ]
    )
    question = client.post(url, json={"message": "Change departure to June 11."}).json()
    answer = "2020" if proposed_date == "2020-06-11" else "2099"
    script["handler"] = lambda request, context: reply(
        [] if proposed_date is None else [op("start_date", proposed_date, answer)]
    )
    result = client.post(url, json={"message": answer}).json()
    assert result["state"] == "collecting"
    assert result["trip_request_draft"] == question["trip_request_draft"]
    assert "start_date" in result["missing_fields"]
    assert result["recommendations"] == []


def test_year_reply_with_two_pending_dates_requires_clarification(live_api):
    client, service, script, calls = live_api
    sid = start_complete(live_api)["session_id"]
    url = f"/trip-sessions/{sid}/messages"
    issues = [
        {
            "field_path": field,
            "reason": "ambiguous",
            "clarification_question": f"What year is the {field}?",
        }
        for field in ("start_date", "end_date")
    ]
    script["handler"] = lambda request, context: reply(issues=issues)
    question = client.post(
        url,
        json={
            "message": (
                "Departure June 11 and return June 14; the years are unspecified."
            )
        },
    ).json()
    result = client.post(url, json={"message": "2099 for one of those dates."}).json()
    assert result["state"] == "collecting"
    assert result["trip_request_draft"] == question["trip_request_draft"]
    assert set(result["missing_fields"]) == {"start_date", "end_date"}
    assert len(calls[-1]["conversation_context"]["pending_questions"]) == 2


def test_bare_year_without_pending_question_preserves_reviewed_dates(live_api):
    client, service, script, calls = live_api
    before = start_complete(live_api)
    script["handler"] = lambda request, context: reply()
    result = client.post(
        f"/trip-sessions/{before['session_id']}/messages",
        json={"message": "2099"},
    ).json()
    assert "conversation_context" not in calls[-1]
    assert result["trip_request_draft"] == before["trip_request_draft"]
    assert result["state"] == "review"
    assert result["missing_fields"] == []
    assert result["recommendations"] == []


def test_full_model_reply_is_shown_and_question_is_used_on_the_next_turn(
    live_api, tmp_path
):
    client, service, script, calls = live_api
    database_path = tmp_path / "planning-sessions.sqlite"
    service.repository = SQLitePlanningSessionRepository(database_path)
    message = "We want to go to the East Coast for four days starting Dec 26."
    question = "A four-day East Coast getaway sounds fun. Did you mean Dec 26, 2099?"
    script["handler"] = lambda request, context: reply(
        issues=[
            {
                "field_path": "start_date",
                "reason": "ambiguous",
                "clarification_question": "What year is your departure?",
            }
        ],
        planner_reply={"question_field": "start_date", "text": question},
    )
    turn = client.post("/trip-sessions", json={"initial_message": message}).json()
    assert len(calls) == 1
    assert "conversation_context" not in calls[-1]
    assert turn["trip_request_draft"]["destination_region"] == "east_coast"
    assert turn["trip_request_draft"]["start_date"] is None
    assert turn["unsupported_requests"] == []
    assert turn["assistant_message"] == question
    assert [item["question"] for item in turn["pending_questions"]] == [question]
    service.repository = SQLitePlanningSessionRepository(database_path)
    script["handler"] = lambda request, context: reply(
        [op("start_date", "2099-12-26", "Yes")],
        planner_reply={
            "question_field": "end_date",
            "text": "Dec 26 it is. When would you like to return?",
        },
    )
    follow_up = client.post(
        f"/trip-sessions/{turn['session_id']}/messages", json={"message": "Yes"}
    ).json()
    assert len(calls) == 2
    assert follow_up["trip_request_draft"]["start_date"] == "2099-12-26"
    assert follow_up["pending_questions"][0]["field_path"] == "end_date"
    assert calls[-1]["conversation_context"]["pending_questions"] == [
        {
            "field_path": "start_date",
            "question": question,
            "source_message": message,
        }
    ]


def test_first_message_can_name_a_companion_and_origins_with_a_typo(live_api):
    client, service, script, _ = live_api
    service.origin_resolver = Mock()
    service.origin_resolver.resolve.side_effect = {
        "San Francisco": "san_francisco_ca",
        "San Diego": "san_diego_ca",
    }.__getitem__
    departure = "i am flying from san francisco"
    companion = "my freind ivy is flying from san diego"
    question = (
        "You’re flying from San Francisco and Ivy from San Diego. When is the trip?"
    )
    script["handler"] = lambda request, context: reply(
        [
            op("travelers.traveler_a.origin", "San Francisco", departure),
            op("travelers.traveler_b.origin", "San Diego", companion),
            op("travelers.traveler_b.display_name", "Ivy", "my freind ivy"),
        ],
        planner_reply={"text": question, "question_field": "start_date"},
    )
    response = client.post(
        "/trip-sessions", json={"initial_message": f"{departure} and {companion}"}
    )
    assert response.status_code == 200, response.text
    turn = response.json()
    you, ivy = turn["trip_request_draft"]["travelers"]
    assert (you["origin"], ivy["origin"], ivy["display_name"]) == (
        "San Francisco",
        "San Diego",
        "Ivy",
    )
    assert turn["assistant_message"] == question


def test_shared_warm_destination_resolves_both_temperature_questions(live_api):
    client, _, script, _ = live_api
    message = (
        "my friend and I are travling, we wanted to go to "
        "somewhere warm in the east of US"
    )
    temperature_fields = [
        f"travelers.{traveler}.preferences.temperature_range"
        for traveler in ("traveler_a", "traveler_b")
    ]
    script["handler"] = lambda request, context: reply(
        [op("destination_region", "east_coast", "east of US")],
        issues=[
            {
                "field_path": path,
                "reason": "ambiguous",
                "clarification_question": "What temperature range do you prefer?",
            }
            for path in temperature_fields
        ],
        planner_reply={
            "text": "What temperature range do you prefer?",
            "question_field": temperature_fields[0],
        },
    )
    response = client.post("/trip-sessions", json={"initial_message": message})
    assert response.status_code == 200, response.text
    turn = response.json()
    for traveler in turn["trip_request_draft"]["travelers"]:
        assert traveler["preferences"]["temperature_range"] == {
            "minimum_celsius": 20,
            "maximum_celsius": 30,
        }
    assert not set(temperature_fields).intersection(turn["missing_fields"])
    assert "temperature range do you prefer" not in turn["assistant_message"]


@pytest.mark.parametrize(
    "planner_reply",
    [
        {"question_field": "travelers.traveler_a.budget_usd", "text": "Where next?"},
        {"question_field": 12, "text": "Where next?"},
        {"text": "Where next?"},
    ],
)
def test_unusable_reply_falls_back_without_losing_valid_edits(live_api, planner_reply):
    client, _, script, _ = live_api
    sid = client.post("/trip-sessions", json={}).json()["session_id"]
    script["handler"] = lambda request, context: reply(
        [op("travelers.traveler_a.budget_usd", 800, "$800")],
        planner_reply=planner_reply,
    )
    turn = client.post(
        f"/trip-sessions/{sid}/messages",
        json={"message": "I can spend $800 on flights"},
    ).json()
    assert "Where next?" not in turn["assistant_message"]
    assert turn["trip_request_draft"]["travelers"][0]["budget_usd"] == 800


def test_model_can_invite_review_but_backend_controls_search(live_api):
    client, service, script, calls = live_api
    text = "I have enough to put your trip together. Take a look at the details."
    script["handler"] = lambda request, context: complete_reply(
        planner_reply={"text": text}
    )
    turn = client.post("/trip-sessions", json={"initial_message": COMPLETE}).json()
    assert turn["state"] == "review"
    assert turn["assistant_message"].startswith(text + "\n")
    assert "Alice would leave from Boston, up to $500" in turn["assistant_message"]
    assert "Bob would leave from New York, up to $500" in turn["assistant_message"]
    assert turn["pending_questions"] == []
    assert len(calls) == 1
    service.recommendation_service.get_recommendations.assert_not_called()


def test_location_validation_overrides_model_wording(live_api):
    client, _, script, _ = live_api
    first = start_complete(live_api)
    message = "Change my departure city to Chicago."
    script["handler"] = lambda request, context: reply(
        [op("travelers.traveler_a.origin", "Chicago", message)],
        planner_reply={
            "question_field": "travelers.traveler_a.origin",
            "text": "I saved Chicago. Is that the airport you wanted?",
        },
    )
    turn = client.post(
        f"/trip-sessions/{first['session_id']}/messages", json={"message": message}
    ).json()
    assert turn["trip_request_draft"]["travelers"][0]["origin"] == "Boston"
    assert "I saved Chicago" not in turn["assistant_message"]
    assert "Which place did you mean" in turn["assistant_message"]


def test_specific_destination_replaces_region_without_rejecting_origins(live_api):
    client, service, script, _ = live_api
    service.origin_resolver = Mock()
    service.origin_resolver.resolve.side_effect = {
        "San Francisco": "san_francisco_ca",
        "San Diego": "san_diego_ca",
    }.__getitem__
    script["handler"] = lambda request, context: reply(
        planner_reply={
            "question_field": "start_date",
            "text": "Do you mean December 26 this year?",
        },
    )
    first = client.post(
        "/trip-sessions",
        json={
            "initial_message": "We want to go to the East Coast for about four days "
            "starting Dec 26.",
        },
    ).json()
    assert first["trip_request_draft"]["destination_region"] == "east_coast"
    question = "Is December 26 this year the day you’d like to leave?"
    script["handler"] = lambda request, context: reply(
        [
            op(
                "travelers.traveler_a.origin",
                "San Francisco",
                "i am from san francisco",
            ),
            op(
                "travelers.traveler_b.origin",
                "San Diego",
                "my friend is from san diego",
            ),
            op("destination_city", "New York City", "we wanted to go to new york"),
        ],
        issues=[
            {
                "field_path": f"travelers.{tid}.origin",
                "reason": "unsupported",
                "clarification_question": "Only Boston and New York are supported.",
            }
            for tid in ("traveler_a", "traveler_b")
        ],
        planner_reply={"question_field": "start_date", "text": question},
    )
    turn = client.post(
        f"/trip-sessions/{first['session_id']}/messages",
        json={
            "message": "i am from san francisco and my friend is from san diego, "
            "we wanted to go to new york",
        },
    ).json()
    draft = turn["trip_request_draft"]
    assert draft["destination_city"] == "New York City"
    assert draft["destination_region"] is None
    assert [traveler["origin_id"] for traveler in draft["travelers"]] == [
        "san_francisco_ca",
        "san_diego_ca",
    ]
    assert turn["unsupported_requests"] == []
    assert len(turn["pending_questions"]) == 1
    assert question in turn["assistant_message"]
    assert "Boston" not in turn["assistant_message"]
