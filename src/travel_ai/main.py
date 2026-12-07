"""FastAPI application entry point."""

import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from travel_ai.clients.duffel import DuffelConfigurationError, DuffelError
from travel_ai.routers import (
    activities,
    health,
    observability,
    recommendations,
    trip_sessions,
)
from travel_ai.services.ai_tracing import (
    begin_trace,
    current_trace_id,
    end_trace,
    record_stage,
)
from travel_ai.services.deepseek_preference_extraction import (
    DeepSeekConfigurationError,
    DeepSeekExtractionError,
    DeepSeekResponseError,
)
from travel_ai.services.planning_session_repository import PlanningSessionDataError
from travel_ai.services.recommendation_service import RecommendationProviderError

logger = logging.getLogger(__name__)
_FLIGHT_ERROR_MESSAGES = {
    "duffel_rejected": "Duffel rejected the flight search.",
    "duffel_unavailable": "Duffel returned a service error.",
    "duffel_request_timeout": "Duffel took too long to respond.",
    "duffel_unreachable": "Waypoint couldn’t reach Duffel.",
    "waypoint_unusable_duffel_response": "Waypoint couldn’t use Duffel’s flight data.",
    "waypoint_deadline": "Waypoint ran out of time while searching for flights.",
    "waypoint_busy": "Waypoint is busy with other flight searches.",
    "waypoint_origin_lookup_failed": "Waypoint couldn’t load the departure airports.",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Validate explicit configuration at startup; never silently fall back.
    trip_sessions.get_trip_session_service()
    try:
        yield
    finally:
        if trip_sessions.get_trip_session_service.cache_info().currsize:
            trip_sessions.get_trip_session_service().close()
            trip_sessions.get_trip_session_service.cache_clear()
        if recommendations.get_recommendation_service.cache_info().currsize:
            recommendations.get_recommendation_service().close()
            recommendations.get_recommendation_service.cache_clear()


def create_app() -> FastAPI:
    """Create the Travel AI HTTP application."""
    app = FastAPI(
        lifespan=lifespan,
        title="Travel AI API",
        version="0.1.0",
        description="An explainable service for fair two-traveler destination choices.",
    )

    @app.middleware("http")
    async def trace_request(request: Request, call_next):
        if request.url.path != "/recommendations" and not request.url.path.startswith(
            "/trip-sessions"
        ):
            return await call_next(request)
        # Always generate the ID; an inbound header must not join another trace.
        trace_id = str(uuid4())
        token = begin_trace(trace_id)
        started = perf_counter()
        try:
            response = await call_next(request)
            record_stage(
                "response",
                started,
                "error" if response.status_code >= 400 else "ok",
                http_status=response.status_code,
            )
            response.headers["X-Trace-ID"] = trace_id
            return response
        except Exception as error:
            record_stage(
                "response",
                started,
                "error",
                error_type=type(error).__name__,
                http_status=500,
            )
            return PlainTextResponse(
                "Internal Server Error",
                status_code=500,
                headers={"X-Trace-ID": trace_id},
            )
        finally:
            end_trace(token)

    @app.exception_handler(DeepSeekExtractionError)
    async def extraction_error(request: Request, error: DeepSeekExtractionError):
        configuration = isinstance(error, DeepSeekConfigurationError)
        invalid_output = isinstance(error, DeepSeekResponseError)
        reason = error.reason or type(error).__name__
        logger.warning(
            "trip_extraction_failed trace_id=%s reason=%s deepseek_http_status=%s",
            current_trace_id(),
            reason,
            error.upstream_status if error.upstream_status is not None else "-",
        )
        record_stage(
            "extraction_failure",
            perf_counter(),
            "error",
            reason=reason,
            upstream_status=error.upstream_status,
        )
        if configuration:
            message = (
                "Trip processing is not configured correctly. "
                "Restart the demo and check the DeepSeek API key."
            )
        else:
            problem = (
                "Waypoint couldn’t verify DeepSeek’s reply. "
                if invalid_output
                else "DeepSeek is temporarily unavailable. "
            )
            message = problem + (
                "Your trip details are unchanged. Try again or switch to Guided form."
            )
        return JSONResponse(
            status_code=503 if configuration or not invalid_output else 502,
            content={
                "detail": {
                    "code": "extraction_configuration"
                    if configuration
                    else (
                        "extraction_invalid_response"
                        if invalid_output
                        else "extraction_unavailable"
                    ),
                    "message": message,
                    "retryable": not configuration,
                }
            },
        )

    @app.exception_handler(DuffelError)
    async def duffel_error(request: Request, error: DuffelError):
        return JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "code": "origin_resolution_unavailable",
                    "message": (
                        "Duffel Places couldn't verify the departure location. "
                        "No trip details were changed by this message. "
                        "Please try again. "
                        "No example location was substituted."
                    ),
                    "retryable": not isinstance(error, DuffelConfigurationError),
                }
            },
        )

    @app.exception_handler(PlanningSessionDataError)
    async def planning_session_data_error(
        request: Request, error: PlanningSessionDataError
    ):
        return JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "code": "planning_session_data_invalid",
                    "message": (
                        "We couldn't load this saved trip safely. "
                        "Please contact support."
                    ),
                    "retryable": False,
                }
            },
        )

    @app.exception_handler(RecommendationProviderError)
    async def recommendation_provider_error(
        request: Request, error: RecommendationProviderError
    ):
        unavailable = not error.retryable
        if not unavailable:
            logger.warning(
                "flight_search_failed trace_id=%s reason=%s destination=%s "
                "duffel_http_status=%s",
                current_trace_id(),
                error.reason,
                error.destination_id or "-",
                error.upstream_status if error.upstream_status is not None else "-",
            )
            record_stage(
                "recommendation_failure",
                perf_counter(),
                "error",
                reason=error.reason,
                destination_id=error.destination_id,
                upstream_status=error.upstream_status,
            )
        message = _FLIGHT_ERROR_MESSAGES.get(
            error.reason, "Waypoint couldn’t complete the flight search."
        )
        return JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "code": "live_flights_unavailable"
                    if unavailable
                    else "recommendation_provider_unavailable",
                    "message": (
                        "Live flight results are not available yet."
                        if unavailable
                        else f"{message} Please try again."
                    ),
                    "retryable": error.retryable,
                }
            },
        )

    @app.exception_handler(sqlite3.Error)
    async def origin_storage_error(request: Request, error: sqlite3.Error):
        return JSONResponse(
            status_code=503,
            content={
                "detail": {
                    "code": "origin_storage_unavailable",
                    "message": (
                        "We couldn't save the departure location. "
                        "Your saved trip is unchanged. Please try again."
                    ),
                    "retryable": True,
                }
            },
        )

    app.include_router(health.router)
    app.include_router(recommendations.router)
    app.include_router(trip_sessions.router)
    app.include_router(activities.router)
    app.include_router(observability.router)

    @app.get("/demo-config", tags=["demo"])
    def demo_config() -> dict[str, bool]:
        """Expose only whether the real demo services are configured."""
        return {
            "ready": (
                os.getenv("FLIGHT_PROVIDER", "fixture").strip().lower() == "duffel"
                and os.getenv("ORIGIN_RESOLUTION_PROVIDER", "fixture").strip().lower()
                == "duffel"
            ),
            "chat_enabled": os.getenv("EXTRACTION_PROVIDER", "fixture").strip().lower()
            == "deepseek",
        }

    app.mount(
        "/demo",
        StaticFiles(directory=Path(__file__).parent / "web", html=True),
        name="demo",
    )

    return app


app = create_app()
