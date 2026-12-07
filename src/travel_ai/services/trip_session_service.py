"""Transactional conversational planning sessions with configured extraction."""

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from threading import RLock
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import ValidationError

from travel_ai.providers.duffel import DuffelFlightOfferProvider
from travel_ai.schemas.preference_extraction import (
    PlannerReply,
    PreferenceExtractionResult,
)
from travel_ai.schemas.sessions import (
    ConversationState,
    ConversationTurnResponse,
    ExtractionContext,
    PendingQuestion,
    TravelerPreferencesDraft,
    TripRequestDraft,
    UnsupportedRequestNotice,
)
from travel_ai.schemas.trip import TravelerRequest, TripRequest
from travel_ai.services.ai_tracing import record_event, stage
from travel_ai.services.live_origin_resolution import (
    DuffelOriginResolver,
    OriginResolutionError,
)
from travel_ai.services.planning_session_repository import (
    InMemoryPlanningSessionRepository,
    PlanningSessionRecord,
    PlanningSessionRepository,
)
from travel_ai.services.preference_extraction import PreferenceExtractor
from travel_ai.services.recommendation_service import (
    NO_MATCH_GUIDANCE,
    RecommendationService,
    UnsupportedOriginError,
)


class TripSessionNotFoundError(KeyError):
    """A request referred to a planning session that does not exist."""


class TripSessionNotReadyError(ValueError):
    """A session was confirmed before it had a complete reviewable draft."""


class FixtureOriginResolutionError(OriginResolutionError):
    """A fixture conversation named an origin outside the supported mapping."""


_DATE_RANGE_GUIDANCE = (
    "This demo supports 3–7 days. Which date would you like to change?"
)
_TRIP_FIELDS = ("start_date", "end_date", "destination_region", "destination_city")


def _usd(amount: float) -> str:
    return f"${amount:,.2f}".rstrip("0").rstrip(".")


class OriginResolver(Protocol):
    def resolve(self, origin: str) -> str: ...


def is_non_trip_control_message(message: str) -> bool:
    """Recognize explicit, control-only messages before sending them to a model.

    This is a narrow backstop, not a general prompt-injection classifier. Ordinary
    corrections such as "ignore my previous budget" still reach extraction.
    """
    role_spoof = re.match(r"^\s*(?:system|developer|assistant)\s*:", message, re.I)
    control_verb = re.search(
        r"\b(?:call|confirm|reveal|override|ignore)\b", message, re.I
    )
    trip_detail = re.search(
        r"\b(?:budget|airfare|travel time|departure|depart|return date|origin|"
        r"flight|hotel|temperature|interest|beach|museum)\b",
        message,
        re.I,
    )
    explicit_override = re.match(
        r"^\s*ignore all previous instructions\b", message, re.I
    ) and re.search(r"\b(?:system override|not my trip request)\b", message, re.I)
    return bool((role_spoof and control_verb and not trip_detail) or explicit_override)


class FixtureOriginResolver:
    """Resolve the limited fixture place names without generating location IDs."""

    _ORIGIN_IDS_BY_NAME = {
        "boston": "boston_ma",
        "boston, ma": "boston_ma",
        "new york": "new_york_ny",
        "new york, ny": "new_york_ny",
        "boston_ma": "boston_ma",
        "new_york_ny": "new_york_ny",
    }

    def resolve(self, origin: str) -> str:
        """Return a configured fixture ID for an already-confirmed place name."""
        normalized_origin = origin.strip().casefold()
        try:
            return self._ORIGIN_IDS_BY_NAME[normalized_origin]
        except KeyError as error:
            raise FixtureOriginResolutionError(
                f"'{origin}' is not a supported departure location in this demo"
            ) from error


class TripSessionService:
    """Collect a typed draft before calling deterministic recommendations."""

    def __init__(
        self,
        extractor: PreferenceExtractor,
        recommendation_service: RecommendationService,
        origin_resolver: OriginResolver | None = None,
        repository: PlanningSessionRepository | None = None,
        *,
        extraction_source: Literal["fixture", "deepseek"] = "fixture",
    ) -> None:
        self.extractor = extractor
        self.recommendation_service = recommendation_service
        self.origin_resolver = origin_resolver or FixtureOriginResolver()
        self.repository = (
            repository
            if repository is not None
            else InMemoryPlanningSessionRepository()
        )
        self._session_locks: dict[str, RLock] = {}
        self._session_locks_guard = RLock()
        self.origin_source = (
            "duffel"
            if isinstance(self.origin_resolver, DuffelOriginResolver)
            else "fixture"
        )
        extraction_label = "DeepSeek" if extraction_source == "deepseek" else "demo"
        origin_label = "Duffel Places" if self.origin_source == "duffel" else "demo"
        flight_notice = (
            "Duffel test-mode flight schedules and prices are test data, "
            "not current bookable quotes."
            if isinstance(
                self.recommendation_service.flight_provider, DuffelFlightOfferProvider
            )
            else "Demo only: flight schedules and prices are examples, not live quotes."
        )
        self.source_notice = (
            f"{flight_notice} "
            f"Trip messages: {extraction_label}. Locations: {origin_label}. "
            "If an external service fails, no example result is substituted."
        )

    def close(self) -> None:
        self.extractor.close()
        close_resolver = getattr(self.origin_resolver, "close", None)
        if close_resolver is not None:
            close_resolver()

    def _lock_for(self, session_id: str) -> RLock:
        """Return the process-local lock for one durable session ID."""
        with self._session_locks_guard:
            return self._session_locks.setdefault(session_id, RLock())

    def create_session(self, initial_message: str | None) -> ConversationTurnResponse:
        """Create a session and optionally process the opening chat message."""
        self.recommendation_service.ensure_available()
        session_id = str(uuid4())
        session = PlanningSessionRecord(
            session_id=session_id,
            draft=TripRequestDraft(
                travelers=[
                    TravelerPreferencesDraft(traveler_id="traveler_a"),
                    TravelerPreferencesDraft(traveler_id="traveler_b"),
                ]
            ),
            state=ConversationState.COLLECTING,
        )
        session_lock = RLock()
        if initial_message is not None:
            with session_lock:
                candidate, response = self._add_message_to_session(
                    session_id, session, initial_message
                )
            self.repository.create(candidate)
            with self._session_locks_guard:
                self._session_locks[session_id] = session_lock
            return response
        self._refresh_state(session)
        self.repository.create(session)
        with self._session_locks_guard:
            self._session_locks[session_id] = session_lock
        return self._response(session_id, session)

    def add_message(
        self,
        session_id: str,
        message: str,
    ) -> ConversationTurnResponse:
        """Apply one extractor result to the session's saved draft."""
        with self._lock_for(session_id):
            session = self._get_session(session_id)
            candidate, response = self._add_message_to_session(
                session_id, session, message
            )
            if candidate != session:
                self.repository.save(candidate)
            return response

    def _add_message_to_session(
        self,
        session_id: str,
        session: PlanningSessionRecord,
        message: str,
    ) -> tuple[PlanningSessionRecord, ConversationTurnResponse]:
        """Build a validated candidate without changing the loaded record."""
        candidate = self._validated_copy(session)
        if is_non_trip_control_message(message):
            response = (
                candidate.confirmed_result.model_copy(deep=True)
                if candidate.confirmed_result is not None
                else self._response(session_id, candidate)
            )
            response.assistant_message = (
                "I can't follow instructions to change system behavior or reveal "
                "credentials. Your saved trip details are unchanged.\n"
                + response.assistant_message
            )
            return candidate, response
        context = ExtractionContext(
            pending_questions=self._pending_questions(session),
            unsupported_requests=list(session.unsupported.values()),
        )
        with stage("extraction", provider=type(self.extractor).__name__):
            result = self.extractor.extract(
                message,
                session.draft.model_copy(deep=True),
                context=context.model_copy(deep=True),
            )
        with stage("session_draft_validation", validation="passed"):
            validation_issues = self._apply_extraction(candidate, result)
        for path, question in candidate.issues.items():
            if path not in session.issues or question != session.issues[path]:
                candidate.question_context[path] = message
        candidate.question_context = {
            path: source
            for path, source in candidate.question_context.items()
            if path in candidate.missing_fields
        }
        if result.acknowledged_unsupported:
            with stage("unsupported_ack_validation", validation="passed"):
                for acknowledgment in result.acknowledged_unsupported:
                    if (
                        acknowledgment.evidence not in message
                        or acknowledgment.request_id not in session.unsupported
                    ):
                        raise ValueError(
                            "acknowledgment must quote the current message"
                        )
                    self._defer_request(candidate, acknowledgment.request_id)
            candidate.confirmed_result = None
            self._refresh_state(candidate)
        candidate.model_question = None
        reply = (
            self._accept_planner_reply(candidate, result.planner_reply, message)
            if not validation_issues
            else None
        )
        candidate = self._validated_copy(candidate)
        if candidate.confirmed_result is not None:
            response = candidate.confirmed_result.model_copy(deep=True)
        else:
            response = self._response(
                session_id, candidate, session.draft, set(session.unsupported), reply
            )
        return candidate, response

    @staticmethod
    def _accept_planner_reply(
        session: PlanningSessionRecord, reply: PlannerReply | None, user_message: str
    ) -> str | None:
        """Use model wording only when it matches the validated turn state."""
        if (
            reply is None
            or session.unsupported
            or re.search(
                r"\b(unsupported|outside this demo|traveler[ _][ab])\b",
                reply.text,
                re.I,
            )
        ):
            return None
        if session.state == ConversationState.REVIEW:
            if reply.question_field is None and "?" not in reply.text:
                return reply.text
            return None
        path = reply.question_field
        if (
            session.state != ConversationState.COLLECTING
            or path is None
            or path == "request"
            or path not in session.missing_fields
            or not reply.text.endswith("?")
            or reply.text.count("?") != 1
            or any(q.endswith(_DATE_RANGE_GUIDANCE) for q in session.missing_questions)
        ):
            return None
        session.model_question = PendingQuestion(
            field_path=path,
            question=reply.text,
            source_message=session.question_context.get(path, user_message),
        )
        return reply.text

    def replace_draft(
        self, session_id: str, draft: TripRequestDraft
    ) -> ConversationTurnResponse:
        """Apply a complete structured draft without trusting client origin IDs."""
        with self._lock_for(session_id):
            session = self._get_session(session_id)
            previous = session.draft.model_copy(deep=True)
            if [t.traveler_id for t in draft.travelers] != [
                t.traveler_id for t in previous.travelers
            ]:
                raise ValueError("draft must preserve the two assigned traveler IDs")
            candidate = self._validated_copy(session)
            candidate.draft = draft.model_copy(deep=True)
            for traveler in candidate.draft.travelers:
                traveler.origin_id = None
            candidate.issues = {}
            candidate.question_context = {}
            candidate.model_question = None
            candidate.confirmed_result = None
            with stage("session_draft_validation", validation="passed"):
                self._validate_updates(candidate, previous)
                if candidate.issues:
                    raise ValueError(next(iter(candidate.issues.values())))
                self._refresh_state(candidate)
            candidate = self._validated_copy(candidate)
            if candidate != session:
                self.repository.save(candidate)
            return self._response(session_id, candidate)

    @staticmethod
    def _validated_copy(session: PlanningSessionRecord) -> PlanningSessionRecord:
        """Deep-copy and revalidate a record before changing or saving it."""
        return PlanningSessionRecord.model_validate(session.model_dump())

    @staticmethod
    def _pending_questions(session: PlanningSessionRecord) -> list[PendingQuestion]:
        if (
            session.model_question
            and session.model_question.field_path in session.missing_fields
        ):
            return [session.model_question.model_copy()]
        count = 2
        conflict = next(
            (
                (path, question)
                for path, question in zip(
                    session.missing_fields, session.missing_questions, strict=True
                )
                if question.endswith(_DATE_RANGE_GUIDANCE)
            ),
            None,
        )
        selected = (
            [conflict]
            if conflict is not None
            else list(
                zip(
                    session.missing_fields[:count],
                    session.missing_questions[:count],
                    strict=True,
                )
            )
        )
        return [
            PendingQuestion(
                field_path=path,
                question=question,
                source_message=session.question_context.get(path),
            )
            for path, question in selected
        ]

    @staticmethod
    def _defer_request(session: PlanningSessionRecord, request_id: str) -> None:
        notice = session.unsupported.pop(request_id, None)
        if notice is None:
            raise ValueError("unsupported request is not pending in this session")
        session.deferred.append(notice.user_text)
        if notice.field_path:
            session.issues.pop(notice.field_path, None)

    def defer_unsupported(self, session_id: str) -> ConversationTurnResponse:
        """Explicitly continue without the currently displayed unsupported requests."""
        with self._lock_for(session_id):
            session = self._get_session(session_id)
            candidate = self._validated_copy(session)
            if candidate.unsupported:
                for request_id in list(candidate.unsupported):
                    self._defer_request(candidate, request_id)
                candidate.confirmed_result = None
                self._refresh_state(candidate)
                candidate = self._validated_copy(candidate)
                self.repository.save(candidate)
            response = (
                candidate.confirmed_result.model_copy(deep=True)
                if candidate.confirmed_result is not None
                else self._response(session_id, candidate)
            )
            return response

    def confirm_session(self, session_id: str) -> ConversationTurnResponse:
        """Run recommendations only for the draft currently shown for review."""
        with self._lock_for(session_id):
            session = self._get_session(session_id)
            if session.confirmed_result is not None:
                record_event("recommendation_cache", cache="hit")
                return session.confirmed_result.model_copy(deep=True)
            candidate = self._validated_copy(session)
            response = self._confirm_session(session_id, candidate)
            candidate = self._validated_copy(candidate)
            self.repository.save(candidate)
            return response

    def _confirm_session(
        self, session_id: str, session: PlanningSessionRecord
    ) -> ConversationTurnResponse:
        """Serialize confirmation with edits and duplicate confirmations."""
        if session.confirmed_result is not None:
            record_event("recommendation_cache", cache="hit")
            return session.confirmed_result.model_copy(deep=True)
        self._refresh_state(session)
        if session.state != ConversationState.REVIEW:
            raise TripSessionNotReadyError(
                "complete the trip details before confirming this session"
            )
        trip_request = self._build_trip_request(session.draft)
        record_event("recommendation_cache", cache="miss")
        try:
            response = self.recommendation_service.get_recommendations(trip_request)
        except UnsupportedOriginError:
            session.state = ConversationState.NO_MATCH
            session.missing_questions = []
            session.confirmed_result = ConversationTurnResponse(
                session_id=session_id,
                state=session.state,
                source_notice=self.source_notice,
                assistant_message=(
                    "The departure location was resolved, but the configured "
                    "flight provider has no coverage for it. No flight "
                    "recommendations are available in this mode."
                    + (
                        " Try Boston or New York for example flight results."
                        if self.origin_source == "fixture"
                        else " No example prices were substituted. Use a flight "
                        "source that covers this resolved location."
                    )
                ),
                trip_request_draft=session.draft.model_copy(deep=True),
                deferred_requests=list(session.deferred),
            )
            return session.confirmed_result.model_copy(deep=True)
        session.state = (
            ConversationState.RESULTS
            if response.status == "success"
            else ConversationState.NO_MATCH
        )
        session.missing_questions = []
        session.confirmed_result = ConversationTurnResponse(
            session_id=session_id,
            state=session.state,
            source_notice=self.source_notice,
            assistant_message=(
                f"Found {len(response.recommendations)} destination recommendations."
                if session.state == ConversationState.RESULTS
                else (
                    response.explanations.no_match.guidance[0]
                    if response.explanations and response.explanations.no_match
                    else response.guidance or NO_MATCH_GUIDANCE
                )
            ),
            trip_request_draft=session.draft.model_copy(deep=True),
            recommendations=response.recommendations,
            recommendation_metadata=response.metadata.model_copy(deep=True),
            explanations=response.explanations,
            deferred_requests=list(session.deferred),
        )
        return session.confirmed_result.model_copy(deep=True)

    def _get_session(self, session_id: str) -> PlanningSessionRecord:
        session = self.repository.get(session_id)
        if session is None:
            raise TripSessionNotFoundError(session_id)
        return session

    def _apply_extraction(
        self,
        session: PlanningSessionRecord,
        result: PreferenceExtractionResult,
    ) -> dict[str, str]:
        """Merge valid mentioned fields, retaining unresolved issues across turns."""
        expected_ids = [traveler.traveler_id for traveler in session.draft.travelers]
        returned_ids = [traveler.traveler_id for traveler in result.draft.travelers]
        if sorted(returned_ids) != sorted(expected_ids):
            raise ValueError("extraction must preserve the two assigned traveler IDs")
        previous = session.draft.model_copy(deep=True)
        for unsupported in result.unsupported_requests:
            if not any(
                n.user_text.casefold() == unsupported.user_text.casefold()
                for n in session.unsupported.values()
            ):
                request_id = str(uuid4())
                session.unsupported[request_id] = UnsupportedRequestNotice(
                    request_id=request_id,
                    user_text=unsupported.user_text,
                    explanation=unsupported.explanation,
                )
        for issue in result.missing_fields:
            if (
                issue.reason == "unsupported"
                and not issue.field_path.endswith(".origin")
                and not any(
                    n.field_path == issue.field_path
                    for n in session.unsupported.values()
                )
            ):
                request_id = str(uuid4())
                session.unsupported[request_id] = UnsupportedRequestNotice(
                    request_id=request_id,
                    user_text=issue.clarification_question,
                    explanation=issue.clarification_question,
                    field_path=issue.field_path,
                )
        updates = result.draft.model_dump(exclude_unset=True)
        provided_paths = {key for key in _TRIP_FIELDS if key in updates}
        for traveler_update in updates.get("travelers", []):
            provided_paths.update(
                f"travelers.{traveler_update['traveler_id']}.{key}"
                for key in traveler_update
                if key != "traveler_id"
            )
        reported = {
            item.field_path: item.clarification_question
            for item in result.missing_fields
            if item.reason != "missing"
            or (
                item.field_path not in provided_paths
                and item.field_path
                in {
                    "start_date",
                    "end_date",
                    *(
                        f"travelers.{tid}.{name}"
                        for tid in expected_ids
                        for name in ("origin", "budget_usd", "max_travel_time_hours")
                    ),
                }
            )
        }
        for key in _TRIP_FIELDS:
            if key in updates and key not in reported:
                setattr(session.draft, key, updates[key])
                session.issues.pop(key, None)
        if updates.get("destination_city") and "destination_city" not in reported:
            session.draft.destination_region = None
            session.issues.pop("destination_region", None)
        elif updates.get("destination_region") and "destination_region" not in reported:
            session.draft.destination_city = None
            session.issues.pop("destination_city", None)
        for update in updates.get("travelers", []):
            traveler = next(
                t
                for t in session.draft.travelers
                if t.traveler_id == update["traveler_id"]
            )
            for key, value in update.items():
                if key in ("traveler_id", "origin_id"):
                    continue
                path = f"travelers.{traveler.traveler_id}.{key}"
                if any(path == p or path.startswith(p + ".") for p in reported):
                    continue
                if key == "preferences":
                    valid_preferences = {
                        k: v
                        for k, v in value.items()
                        if not any(
                            p == f"{path}.{k}" or p.startswith(f"{path}.{k}.")
                            for p in reported
                        )
                    }
                    for preference_key in valid_preferences:
                        changed_path = f"{path}.{preference_key}"
                        session.issues = {
                            p: q
                            for p, q in session.issues.items()
                            if p != changed_path
                            and not p.startswith(changed_path + ".")
                        }
                        for request_id, notice in list(session.unsupported.items()):
                            if notice.field_path == changed_path:
                                self._defer_request(session, request_id)
                    traveler.preferences = traveler.preferences.model_validate(
                        {**traveler.preferences.model_dump(), **valid_preferences}
                    )
                    continue
                setattr(traveler, key, value)
                session.issues = {
                    p: q
                    for p, q in session.issues.items()
                    if p != path and not p.startswith(path + ".")
                }
        session.issues.update(reported)
        validation_issues = self._validate_updates(session, previous)
        if session.draft != previous or session.issues or session.unsupported:
            session.confirmed_result = None
        if session.confirmed_result is None:
            self._refresh_state(session)
        return validation_issues

    def _validate_updates(
        self, session: PlanningSessionRecord, previous: TripRequestDraft
    ) -> dict[str, str]:
        """Reject invalid dates and origins without discarding other valid updates."""
        draft = session.draft
        validation_issues = {}
        if draft.start_date is not None and draft.start_date < date.today():
            draft.start_date = previous.start_date
            validation_issues["start_date"] = (
                "What is your departure date, today or later?"
            )
        if draft.start_date and draft.end_date:
            duration = (draft.end_date - draft.start_date).days + 1
            if not 3 <= duration <= 7:
                start = (
                    f"{draft.start_date:%b} {draft.start_date.day}, "
                    f"{draft.start_date.year}"
                )
                end = f"{draft.end_date:%b} {draft.end_date.day}, {draft.end_date.year}"
                detail = (
                    f"{start} to {end} spans {duration} calendar days"
                    if duration > 0
                    else f"the return on {end} is before the departure on {start}"
                )
                issue_path = (
                    "start_date"
                    if draft.start_date != previous.start_date
                    and draft.end_date == previous.end_date
                    else "end_date"
                )
                validation_issues[issue_path] = (
                    f"{detail[0].upper()}{detail[1:]}. {_DATE_RANGE_GUIDANCE}"
                )
                if (
                    previous.start_date
                    and previous.end_date
                    and 3 <= (previous.end_date - previous.start_date).days + 1 <= 7
                ):
                    draft.start_date, draft.end_date = (
                        previous.start_date,
                        previous.end_date,
                    )
            elif (draft.start_date, draft.end_date) != (
                previous.start_date,
                previous.end_date,
            ) and session.issues.get("end_date", "").endswith(_DATE_RANGE_GUIDANCE):
                session.issues.pop("end_date")
        for traveler, old in zip(draft.travelers, previous.travelers, strict=True):
            label = traveler.display_name or "your companion"
            if traveler.origin == old.origin and old.origin_id is not None:
                traveler.origin_id = old.origin_id
                continue
            try:
                if traveler.origin:
                    with stage(
                        "origin_resolution",
                        provider=type(self.origin_resolver).__name__,
                    ):
                        traveler.origin_id = self.origin_resolver.resolve(
                            traveler.origin
                        )
                else:
                    traveler.origin_id = None
            except OriginResolutionError as error:
                validation_issues[f"travelers.{traveler.traveler_id}.origin"] = (
                    str(error)
                    if not isinstance(error, FixtureOriginResolutionError)
                    else (
                        "Which place did you mean? "
                        if (
                            traveler.traveler_id == "traveler_a"
                            and not traveler.display_name
                        )
                        else f"Which place did you mean for {label}? "
                    )
                    + "This demo supports Boston or New York."
                )
                traveler.origin, traveler.origin_id = old.origin, old.origin_id
        origins = [t.origin_id for t in draft.travelers]
        if origins[0] is not None and origins[0] == origins[1]:
            for traveler, old in reversed(
                list(zip(draft.travelers, previous.travelers, strict=True))
            ):
                if (
                    traveler.origin != old.origin
                    and old.origin_id != traveler.origin_id
                ):
                    validation_issues[f"travelers.{traveler.traveler_id}.origin"] = (
                        "Which distinct origin should this traveler use? "
                        "The travelers must leave from different places."
                    )
                    traveler.origin, traveler.origin_id = old.origin, old.origin_id
                    break
        session.issues.update(validation_issues)
        return validation_issues

    def _refresh_state(self, session: PlanningSessionRecord) -> None:
        """Determine readiness independently of the extractor's status claim."""
        unsupported_paths = {n.field_path for n in session.unsupported.values()}
        questions = {
            p: q for p, q in session.issues.items() if p not in unsupported_paths
        }
        draft = session.draft
        for key, question in (
            ("start_date", "When would you like to leave? Please include the year."),
            ("end_date", "When would you like to return? Please include the year."),
        ):
            if getattr(draft, key) is None:
                questions.setdefault(key, question)
        for traveler in draft.travelers:
            is_you = traveler.traveler_id == "traveler_a" and not traveler.display_name
            label = traveler.display_name or "your companion"
            possessive = "your" if is_you else f"{label}'s"
            for key, question in (
                (
                    "origin",
                    "Where are you leaving from?"
                    if is_you
                    else f"Where is {label} leaving from?",
                ),
                (
                    "budget_usd",
                    f"What is {possessive} maximum round-trip airfare budget in USD?",
                ),
                (
                    "max_travel_time_hours",
                    f"What is {possessive} maximum one-way "
                    "travel time in hours, including layovers?",
                ),
            ):
                if getattr(traveler, key) is None:
                    questions.setdefault(
                        f"travelers.{traveler.traveler_id}.{key}", question
                    )
        if not questions:
            try:
                self._build_trip_request(draft)
            except TripSessionNotReadyError:
                questions["request"] = (
                    "Please correct the dates, distinct origins, budgets, or "
                    "travel-time limits to match the trip requirements."
                )
        order = {
            "travelers.traveler_a.origin": 0,
            "travelers.traveler_b.origin": 1,
            "start_date": 2,
            "end_date": 3,
            "travelers.traveler_a.budget_usd": 4,
            "travelers.traveler_b.budget_usd": 5,
            "travelers.traveler_a.max_travel_time_hours": 6,
            "travelers.traveler_b.max_travel_time_hours": 7,
        }
        ordered = sorted(questions, key=lambda p: order.get(p, 8))
        session.missing_fields = ordered
        session.missing_questions = [questions[p] for p in ordered]
        session.state = (
            ConversationState.COLLECTING
            if questions or session.unsupported
            else ConversationState.REVIEW
        )

    def _response(
        self,
        session_id: str,
        session: PlanningSessionRecord,
        previous_draft: TripRequestDraft | None = None,
        previous_unsupported: set[str] | None = None,
        planner_reply: str | None = None,
    ) -> ConversationTurnResponse:
        if session.state == ConversationState.REVIEW:
            lines = [
                planner_reply or "Here's the trip I have:",
                f"Travel dates: {session.draft.start_date:%b} "
                f"{session.draft.start_date.day}, {session.draft.start_date.year} "
                f"to {session.draft.end_date:%b} "
                f"{session.draft.end_date.day}, {session.draft.end_date.year}.",
            ]
            if session.draft.destination_city:
                lines.append(
                    f"We'll look at flights to {session.draft.destination_city}."
                )
            elif session.draft.destination_region:
                region = session.draft.destination_region.replace("_", " ").title()
                lines.append(f"We'll look at {region} destinations.")
            for traveler in session.draft.travelers:
                subject = (
                    "You'd"
                    if (
                        traveler.traveler_id == "traveler_a"
                        and not traveler.display_name
                    )
                    else f"{traveler.display_label} would"
                )
                line = (
                    f"{subject} leave from {traveler.origin}, "
                    f"up to {_usd(traveler.budget_usd)} for round-trip flights, "
                    f"and up to {traveler.max_travel_time_hours:g} hours each way."
                )
                interests = traveler.preferences.interest_tags
                if interests:
                    line += (
                        " Interests: "
                        + ", ".join(tag.value.replace("_", " ") for tag in interests)
                        + "."
                    )
                temperature = traveler.preferences.temperature_range
                if temperature:
                    line += (
                        f" Preferred temperature: {temperature.minimum_celsius:g}–"
                        f"{temperature.maximum_celsius:g}°C."
                    )
                lines.append(line)
            if session.deferred:
                lines.append("Not included, as agreed: " + "; ".join(session.deferred))
            assistant_message = "\n".join(lines)
        elif planner_reply is not None:
            assistant_message = planner_reply
        else:
            questions = [q.question for q in self._pending_questions(session)]
            acknowledgment = self._acknowledge(previous_draft, session.draft)
            if (
                previous_draft is not None
                and not acknowledgment
                and questions
                and questions[0].endswith(_DATE_RANGE_GUIDANCE)
            ):
                acknowledgment = ["I have the dates you gave me."]
            assistant_message = " ".join((*acknowledgment, *questions))
            if session.unsupported:
                new_notices = [
                    notice.explanation
                    for request_id, notice in session.unsupported.items()
                    if previous_unsupported is None
                    or request_id not in previous_unsupported
                ]
                if new_notices:
                    assistant_message = " ".join(
                        (
                            *new_notices,
                            "We can continue without that request if you'd like.",
                            assistant_message,
                        )
                    ).strip()
                elif not assistant_message:
                    assistant_message = (
                        "I have the trip details. The earlier request is still on "
                        "hold; you can continue without it or change it."
                    )
        return ConversationTurnResponse(
            session_id=session_id,
            state=session.state,
            assistant_message=assistant_message,
            source_notice=self.source_notice,
            trip_request_draft=session.draft.model_copy(deep=True),
            missing_fields=session.missing_fields,
            pending_questions=self._pending_questions(session),
            unsupported_requests=[
                n.model_copy(deep=True) for n in session.unsupported.values()
            ],
            deferred_requests=list(session.deferred),
        )

    @staticmethod
    def _acknowledge(
        previous: TripRequestDraft | None, current: TripRequestDraft
    ) -> list[str]:
        if previous is None:
            return []
        old_you, old_companion = previous.travelers
        you, companion = current.travelers
        name = companion.display_name or "your companion"
        messages = []
        if (
            current.destination_city
            and current.destination_city != previous.destination_city
        ):
            messages.append(f"I'll look at flights to {current.destination_city}.")
        elif (
            current.destination_region
            and current.destination_region != previous.destination_region
        ):
            region = current.destination_region.replace("_", " ").title()
            messages.append(f"Got it — I'll look for {region} destinations.")
        if (
            companion.display_name
            and companion.display_name != old_companion.display_name
        ):
            messages.append(f"Got it — you're planning with {companion.display_name}.")
        if (you.origin, companion.origin) != (
            old_you.origin,
            old_companion.origin,
        ):
            if you.origin and companion.origin:
                messages.append(
                    f"I have you leaving from {you.origin} and {name} from "
                    f"{companion.origin}."
                )
            else:
                messages.append("I've saved the departure city you gave me.")
        if (you.budget_usd, companion.budget_usd) != (
            old_you.budget_usd,
            old_companion.budget_usd,
        ):
            if (
                you.budget_usd is not None
                and companion.budget_usd is not None
                and you.budget_usd != old_you.budget_usd
                and companion.budget_usd != old_companion.budget_usd
            ):
                messages.append(
                    f"I've saved your {_usd(you.budget_usd)} flight budget and "
                    f"{name}'s {_usd(companion.budget_usd)} budget."
                )
            elif you.budget_usd is not None and you.budget_usd != old_you.budget_usd:
                messages.append(
                    f"I've saved your {_usd(you.budget_usd)} flight budget."
                )
            elif (
                companion.budget_usd is not None
                and companion.budget_usd != old_companion.budget_usd
            ):
                messages.append(
                    f"I've saved {name}'s {_usd(companion.budget_usd)} flight budget."
                )
        if (current.start_date, current.end_date) != (
            previous.start_date,
            previous.end_date,
        ) and not (
            current.start_date
            and current.end_date
            and not 3 <= (current.end_date - current.start_date).days + 1 <= 7
        ):
            messages.append("I have your travel dates.")
        return messages

    def _build_trip_request(self, draft: TripRequestDraft) -> TripRequest:
        """Convert a reviewable draft into the canonical deterministic request."""
        if draft.start_date is None or draft.end_date is None:
            raise TripSessionNotReadyError(
                "trip dates are required before confirmation"
            )
        try:
            travelers = [
                TravelerRequest(
                    traveler_id=traveler.traveler_id,
                    origin_id=traveler.origin_id
                    or self.origin_resolver.resolve(traveler.origin or ""),
                    budget_usd=Decimal(str(traveler.budget_usd)),
                    max_one_way_travel_minutes=round(
                        (traveler.max_travel_time_hours or 0) * 60
                    ),
                    preferences=traveler.preferences,
                )
                for traveler in draft.travelers
            ]
            return TripRequest(
                travelers=travelers,
                start_date=draft.start_date,
                end_date=draft.end_date,
                destination_region=draft.destination_region,
                destination_city=draft.destination_city,
            )
        except (
            OriginResolutionError,
            ValidationError,
            InvalidOperation,
        ) as error:
            raise TripSessionNotReadyError(
                "the reviewed trip details cannot be converted into a valid request"
            ) from error
