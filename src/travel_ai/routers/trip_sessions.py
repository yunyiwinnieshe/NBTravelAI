"""Conversational trip-planning HTTP routes."""

import os
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from travel_ai.clients.duffel import (
    DuffelClient,
    DuffelConfigurationError,
    DuffelSettings,
)
from travel_ai.providers.duffel import DuffelAirportPlaceProvider
from travel_ai.routers.recommendations import get_recommendation_service
from travel_ai.schemas.preference_extraction import (
    MissingField,
    MissingFieldReason,
    PreferenceExtractionResult,
    PreferenceExtractionStatus,
)
from travel_ai.schemas.sessions import (
    ConversationTurnResponse,
    CreateTripSessionRequest,
    TravelerPreferencesDraft,
    TripRequestDraft,
    TripSessionMessageRequest,
)
from travel_ai.services.deepseek_preference_extraction import (
    DeepSeekConfigurationError,
    DeepSeekPreferenceExtractor,
)
from travel_ai.services.live_origin_resolution import (
    DuffelOriginResolver,
    SQLiteLocationStore,
)
from travel_ai.services.planning_session_repository import (
    InMemoryPlanningSessionRepository,
    PlanningSessionConflictError,
    SQLitePlanningSessionRepository,
)
from travel_ai.services.preference_extraction import FixturePreferenceExtractor
from travel_ai.services.session_extraction import (
    SessionExtractionPolicy,
    SessionPreferenceExtractor,
)
from travel_ai.services.trip_session_service import (
    TripSessionNotFoundError,
    TripSessionNotReadyError,
    TripSessionService,
)

router = APIRouter(prefix="/trip-sessions", tags=["trip sessions"])


@lru_cache
def get_trip_session_service() -> TripSessionService:
    """Choose extraction, persistence, origin, and flight sources from configuration."""
    session_database_path = os.getenv("PLANNING_SESSION_DB_PATH")
    repository = (
        SQLitePlanningSessionRepository(Path(session_database_path))
        if session_database_path
        else InMemoryPlanningSessionRepository()
    )
    origin_mode = os.getenv("ORIGIN_RESOLUTION_PROVIDER", "fixture").strip().lower()
    origin_resolver = None
    if origin_mode == "duffel":
        database_path = os.getenv("ORIGIN_LOCATION_DB_PATH")
        if not database_path or database_path == ":memory:":
            raise DuffelConfigurationError(
                "ORIGIN_LOCATION_DB_PATH must name a durable SQLite file"
            )
        origin_resolver = DuffelOriginResolver(
            DuffelAirportPlaceProvider(DuffelClient(DuffelSettings.from_environment())),
            SQLiteLocationStore(Path(database_path)),
        )
    elif origin_mode != "fixture":
        raise DuffelConfigurationError(
            "ORIGIN_RESOLUTION_PROVIDER must be fixture or duffel"
        )
    provider = os.getenv("EXTRACTION_PROVIDER", "fixture").strip().lower()
    if provider == "deepseek":
        policy = SessionExtractionPolicy.from_environment()
        return TripSessionService(
            SessionPreferenceExtractor(DeepSeekPreferenceExtractor(), policy),
            get_recommendation_service(),
            origin_resolver=origin_resolver,
            repository=repository,
            extraction_source="deepseek",
        )
    if provider != "fixture":
        raise DeepSeekConfigurationError(
            "EXTRACTION_PROVIDER must be fixture or deepseek"
        )
    initial_draft = TripRequestDraft(
        travelers=[
            TravelerPreferencesDraft(
                traveler_id="traveler_a", display_name="Alice", origin="Boston"
            ),
            TravelerPreferencesDraft(
                traveler_id="traveler_b", display_name="Bob", origin="New York"
            ),
        ]
    )
    complete_draft = TripRequestDraft(
        travelers=[
            TravelerPreferencesDraft(
                traveler_id="traveler_a",
                display_name="Alice",
                origin="Boston",
                budget_usd=500,
                max_travel_time_hours=10,
            ),
            TravelerPreferencesDraft(
                traveler_id="traveler_b",
                display_name="Bob",
                origin="New York",
                budget_usd=500,
                max_travel_time_hours=10,
            ),
        ],
        start_date=date(2099, 6, 10),
        end_date=date(2099, 6, 14),
    )
    extractor = FixturePreferenceExtractor(
        {
            "Alice is leaving from Boston and Bob is leaving from New York.": (
                PreferenceExtractionResult(
                    draft=initial_draft,
                    status=PreferenceExtractionStatus.NEEDS_CLARIFICATION,
                    missing_fields=[
                        MissingField(
                            field_path="start_date",
                            reason=MissingFieldReason.MISSING,
                            clarification_question=(
                                "What dates would you like to travel?"
                            ),
                        ),
                        MissingField(
                            field_path="travelers.budget_usd",
                            reason=MissingFieldReason.MISSING,
                            clarification_question=(
                                "What is each traveler's flight budget?"
                            ),
                        ),
                        MissingField(
                            field_path="travelers.max_travel_time_hours",
                            reason=MissingFieldReason.MISSING,
                            clarification_question=(
                                "What is each traveler's maximum one-way travel time?"
                            ),
                        ),
                    ],
                )
            ),
            (
                "We will travel June 10 to June 14, 2099. Alice and Bob each have "
                "a $500 budget and can travel up to 10 hours."
            ): PreferenceExtractionResult(
                draft=complete_draft,
                status=PreferenceExtractionStatus.READY_FOR_REVIEW,
            ),
        }
    )
    return TripSessionService(
        extractor,
        get_recommendation_service(),
        origin_resolver,
        repository=repository,
    )


@router.post(
    "",
    response_model=ConversationTurnResponse,
)
def create_trip_session(
    request: CreateTripSessionRequest,
    service: Annotated[TripSessionService, Depends(get_trip_session_service)],
) -> ConversationTurnResponse:
    """Start a planning session with the configured extractor."""
    try:
        return service.create_session(request.initial_message)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(error),
        ) from error


@router.post(
    "/{session_id}/messages",
    response_model=ConversationTurnResponse,
)
def add_trip_session_message(
    session_id: str,
    request: TripSessionMessageRequest,
    service: Annotated[TripSessionService, Depends(get_trip_session_service)],
) -> ConversationTurnResponse:
    """Apply a validated extraction result to the saved session draft."""
    try:
        if request.action == "confirm":
            return service.confirm_session(session_id)
        if request.action == "continue_without_unsupported":
            return service.defer_unsupported(session_id)
        assert request.message is not None
        return service.add_message(session_id, request.message)
    except TripSessionNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="trip session was not found",
        ) from error
    except PlanningSessionConflictError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="trip session changed; reload it and try again",
        ) from error
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(error),
        ) from error


@router.put("/{session_id}/draft", response_model=ConversationTurnResponse)
def replace_trip_session_draft(
    session_id: str,
    draft: TripRequestDraft,
    service: Annotated[TripSessionService, Depends(get_trip_session_service)],
) -> ConversationTurnResponse:
    """Replace the saved draft with validated structured form input."""
    try:
        return service.replace_draft(session_id, draft)
    except TripSessionNotFoundError as error:
        raise HTTPException(
            status_code=404, detail="trip session was not found"
        ) from error
    except PlanningSessionConflictError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="trip session changed; reload it and try again",
        ) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post(
    "/{session_id}/confirm", response_model=ConversationTurnResponse, deprecated=True
)
def confirm_trip_session(
    session_id: str,
    service: Annotated[TripSessionService, Depends(get_trip_session_service)],
) -> ConversationTurnResponse:
    """Confirm the reviewed draft and return fixture recommendations."""
    try:
        return service.confirm_session(session_id)
    except TripSessionNotFoundError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="trip session was not found",
        ) from error
    except PlanningSessionConflictError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="trip session changed; reload it and try again",
        ) from error
    except TripSessionNotReadyError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(error),
        ) from error
