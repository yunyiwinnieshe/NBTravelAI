# NbTravelAI

**NbTravelAI** means **No Boundaries, No Bias Travel AI**. It is a
portfolio-focused Applied AI project by Winnie and Ivy that helps two people
who live in different places choose a fair destination for a trip together,
balancing cost, travel time, and preferences.

The first version returns three eligible destinations with transparent score
breakdowns and tradeoffs. A later version will generate and verify a detailed
itinerary for a destination the travelers select.

## At a glance

- **Live model evaluation:** [30/30 cases and 78/78 steps passed](evals/session_runs/live/live-control-guard-v3/summary.md) in a saved DeepSeek run. The [offline suite](evals/session_runs/offline/runner-offline-v4/summary.md) also passed 78/78 steps with mocked responses.
- **Try it:** Run the [local browser demo](#run-the-browser-demo) or open the API's interactive `/docs` page. A public demo URL is not currently configured.
- **Architecture:** Natural language → validated preferences → fixture or provider flight data → deterministic constraints and ranking → explainable recommendations. The v2 prototype adds activity retrieval → itinerary draft → deterministic verifier → bounded revision loop.

The v2 **agent loop** is implemented as a provider-neutral draft/revise callback in `run_itinerary_agent_loop`; a live itinerary model and current activity provider are not yet connected. The current catalog is illustrative fixture data, including opening-day assumptions.

## Project documents

- [Design decisions](docs/design-decisions.md) - accepted architecture decisions,
  rationale, implementation status, and follow-up work.

- [Project proposal](docs/project-proposal.md) - product scope, architecture,
  ranking approach, ownership, and evaluation strategy.
- [Project timeline](docs/project-timeline.md) - completed kickoff work,
  week-by-week deliverables, and acceptance criteria.
- [LLM selection](docs/llm-selection.md) - structured-preference-extraction
  options, selection, benchmark gate, and logging requirements.
- [API outline](docs/api-outline.md) - implemented endpoints, planned
  conversation flow, and internal service boundaries.
- [Flight-offer selection and provider research](docs/flight-offer-selection-and-provider-research.md)
  - Duffel response mapping, flight fixture guidance, and deterministic rules
  for scoring and returning flight choices. Lodging is deferred beyond V1.
- [Preference and request contract](docs/preference-and-request-contract.md)
  - hard constraints, per-traveler preferences, normalization, clarification,
  and preference-scoring rules.
- [Flight search and pairing](docs/flight-search-and-pairing.md) - origin and
  airport resolution, provider-search boundaries, synchronized-arrival pairing,
  and four-category flight selection.
- [Duffel test-mode provider](docs/duffel-flight-provider.md) - sandbox
  configuration, normalization boundary, manual smoke test, and failure policy.
- [Planning origin resolution](docs/planning-origin-resolution.md) - opt-in
  Duffel Places setup, stable location IDs, and OurAirports snapshot refresh.
- [Recommendation response contract](docs/recommendation-response-contract.md)
  - public destination, score, recommended-pair, flight-option, exclusion, and
  metadata fields.

## Current direction

- Exactly two travelers; 3-7 day leisure trips; an initial U.S. city pool.
- Python, FastAPI, Pydantic, pytest, Ruff, Docker, and GitHub Actions.
- Versioned JSON examples for offline tests, plus opt-in Duffel test-mode
  flight searches with no automatic example fallback.
- LLMs handle language understanding and grounded explanations only;
  deterministic code handles facts, constraints, calculations, and ranking.

## Run the API locally

Use Python 3.11 or later:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Run with Duffel test-mode flight searches and verified departure locations:

```bash
mkdir -p instance
export DUFFEL_ACCESS_TOKEN="your duffel_test_ token"
export FLIGHT_PROVIDER=duffel
export ORIGIN_RESOLUTION_PROVIDER=duffel
export ORIGIN_LOCATION_DB_PATH=instance/locations.sqlite3
uvicorn travel_ai.main:app --reload
```

Open `http://127.0.0.1:8000/docs` to try the generated API documentation.
For an offline demo without Duffel, run
`ALLOW_EXAMPLE_FLIGHT_RESULTS=1 uvicorn travel_ai.main:app --reload` instead.
Without either mode, recommendation and session creation requests return 503.

Start with `POST /trip-sessions`, then submit city/state origins such as
`Boston, MA` and `New York, NY`. The resulting location IDs can also be used
with `POST /recommendations`. Responses identify `data_mode: "duffel_test"`;
test-mode schedules and prices are for demonstration, not current bookable
quotes. Duffel errors return 503 without switching to saved example flights.

Run quality checks with:

```bash
python -m ruff format --check .
python -m ruff check .
python -m pytest
```

## Run the browser demo

For the public portfolio demo, see the
[Railway Free deployment and rollback guide](docs/railway-deployment.md).

Install the dependencies above, then run `./start-demo.command` in a terminal.
On macOS, run `./save-demo-keys.command` once to save a Duffel **test** token and
a DeepSeek API key in Keychain. Run it again to replace the saved keys. The
launcher uses exported `DUFFEL_ACCESS_TOKEN` and `DEEPSEEK_API_KEY`
first, then Keychain, and prompts privately for any key still missing. It starts
the local server on the first free port from 8000 through 8009 and opens the URL.
Keep the terminal open while using the demo.

The browser uses `POST /trip-sessions` for chat or a new form session, `PUT
/trip-sessions/{session_id}/draft` for form edits, and a separate `confirm`
action for the recommendation search. It displays the resulting ranked cities,
scores, and grounded explanations. If extraction fails, switch to the form;
the failed message does not change the saved draft. If the explanation fails,
the score and flight comparisons remain visible. A provider failure shows an
error without substituting saved example flights. Duffel test-mode schedules
and prices are demonstration data, not current bookable quotes.
The candidate city list and preference profiles still come from versioned local
data; replacing those would require a separate data source integration.

## DeepSeek extraction and planning sessions

DeepSeek proposes trip edits and writes a short chat reply in the same call.
The backend applies validated edits and uses a built-in reply for validation
problems or when the model's wording does not match the validated state. The
traveler can open the review screen from chat and confirm before any search. Set
`EXTRACTION_PROVIDER=deepseek` and supply `DEEPSEEK_API_KEY` in the environment
to enable natural-language planning sessions. The default is `fixture`. See
[session configuration and testing](docs/deepseek-planning-sessions.md) and
[adapter behavior](docs/deepseek-preference-extractor.md).

To preserve planning sessions across restarts, set
`PLANNING_SESSION_DB_PATH` to a writable SQLite file before starting the server;
its parent directory must already exist. If the setting is omitted, sessions
remain process-local and disappear on restart. The
[session storage operational limits](docs/deepseek-planning-sessions.md#operational-limits)
cover schema initialization, migrations, retention, personal data, backups,
concurrency, and unavailable-storage behavior.

After exporting `DEEPSEEK_API_KEY`, explicitly opt in to the synthetic live cases:

```bash
python -m travel_ai.scripts.deepseek_extract --live
```

Automated extraction tests use mocked HTTP responses and make no network calls.
For repeatable live evaluations, saved results, and comparisons after prompt or
model changes, see the [evaluation guide](evals/preference_extraction/README.md).

If message extraction fails, the saved session draft stays unchanged. Start a
session with `POST /trip-sessions` and `{}` if the first message failed, or reuse
the existing session ID. Send a complete form draft to
`PUT /trip-sessions/{session_id}/draft` with the assigned `traveler_a` and
`traveler_b` IDs, dates, origins, budgets, and travel-time limits. The server
resolves origin IDs itself. Session responses identify the extraction and origin
sources, and label flight schedules and prices as demo examples or Duffel test
data. Provider errors never silently substitute example data.
The dates below match the saved examples; use future dates supported by Duffel
when running test-mode flight searches.

```json
{
  "start_date": "2099-06-10",
  "end_date": "2099-06-14",
  "travelers": [
    {"traveler_id": "traveler_a", "origin": "Boston, MA", "budget_usd": 500, "max_travel_time_hours": 10},
    {"traveler_id": "traveler_b", "origin": "New York, NY", "budget_usd": 500, "max_travel_time_hours": 10}
  ]
}
```

## Try the example recommendation workflow

With the API running, send this request. It uses the versioned test flights for
June 10–14, 2099; these are mock prices and schedules, not live availability.

```bash
curl -X POST http://127.0.0.1:8000/recommendations \
  -H 'Content-Type: application/json' \
  -d '{"start_date":"2099-06-10","end_date":"2099-06-14","travelers":[{"traveler_id":"alice","origin_id":"boston_ma","budget_usd":500,"max_one_way_travel_minutes":600},{"traveler_id":"bob","origin_id":"new_york_ny","budget_usd":500,"max_one_way_travel_minutes":600}]}'
```

The response contains up to three ranked cities, flight options and category
labels for both travelers, pair-price comparisons, and exclusion reasons.
Dates without fixture flights return `no_match`; unsupported origins return 422.
`no_match` includes guidance in `explanations.no_match`; if explanation
generation fails, the response uses the simpler `guidance` field. A temporary
flight data failure returns 503 with a retryable error instead of a false
`no_match` result. With `ALLOW_EXAMPLE_FLIGHT_RESULTS=1`, the endpoint uses
saved example flights and makes no external flight-search calls. Conversational trip sessions can use
scripted demo extraction or the configured DeepSeek adapter.

## Activity lookup and itinerary prototype

`POST /activities/search` filters illustrative activity fixtures by city, weekday,
tag, neighborhood, and maximum price. Each response carries `fixture_only: true`
and a venue source URL. Fixture hours and prices are **not live availability**;
check them before using the activity in a real trip. Retrieval cases and the
bounded draft → verify → revise agent loop are covered in
`tests/test_activity_itinerary.py`. The verifier rejects unknown activities,
duplicates, and activity-budget overruns, and stops after at most three attempts.
`POST /itineraries/preview` exposes a fixture-only planner using that loop; it
returns activity IDs and verification status, not a timed daily schedule.

## Inspect a request trace locally

When a demo flight search fails, copy the **Reference** from the error banner
and find the matching `flight_search_failed` line in the Terminal running the
demo. The line shows the cause, the destination when known, and Duffel's HTTP
status when it returned an error. `duffel_rejected` means Duffel returned a
client error. `waypoint_unusable_duffel_response` means Waypoint received a reply
but could not use the flight data. `waypoint_deadline` means the overall search
ran out of time.

For a chat failure, look for `trip_extraction_failed` with the same reference.
It identifies whether DeepSeek was unavailable or Waypoint could not validate
the reply. It includes DeepSeek's HTTP status for an upstream HTTP error.

Set `LOCAL_AI_DASHBOARD_PASSWORD` to a private password, then start the API with
`ENABLE_LOCAL_AI_DASHBOARD=1 uvicorn travel_ai.main:app --reload` on your local
machine. Make a recommendation or trip-session request and copy its `X-Trace-ID`
response header. Open `http://127.0.0.1:8000/observability/dashboard` and sign
in as `local` with that password, or inspect one trace directly with:

```sh
curl -u local http://127.0.0.1:8000/observability/traces/YOUR_TRACE_ID
```

`GET /observability/traces` lists recent request traces. One ID follows provider
calls, constraint checks, ranking, explanation generation, response validation,
and HTTP response for a recommendation request. A trip-session confirmation also
records whether it reused a cached result. Extraction requests include provider
calls, validation, and numbered retry attempts when applicable. Each stage has a
latency and status; errors contain only an exception type. DeepSeek calls include
model ID, token counts, and reported prompt-cache behavior when available.
For `deepseek-flash`, `estimated_cost_usd` uses the published peak input/output
rates checked on 2026-11-15, so it is a conservative estimate rather than a bill.
Each trace sums attempts with known usage as `estimated_known_cost_usd` and counts
attempts without usage in `unpriced_attempts`. Unknown models or missing usage
leave the call estimate `null`. Fixture calls do not report cache status; the
session recommendation cache reports hit or miss.

Each destination also has a plain-language `explanation` built from validated
score and flight fields. If that step fails, the scores and flight options are
still returned with `explanation: null`, and the trace records the failure.

The view is disabled by default and requires both the enable flag and password.
Keep it local, or use HTTPS if accessed through a shared network. It keeps the
last 2,000 stage events and 500 AI calls in process memory;
restart clears them. It does not retain message text, trip details, credentials,
or provider error bodies. The separate `GET /observability/ai-calls` view retains
the existing input/output fingerprints rather than raw traveler text.

## Conversation evaluation and Postman

See the [Postman walkthrough](docs/postman-conversation-walkthrough.md) for the
12-case collection, local execution, and desktop import. The
[evaluation results](evals/conversations/README.md) record the live baseline
and the date-clarification failure with its post-fix verification.

Run the session evaluations offline with one command:

```sh
.venv/bin/python -m travel_ai.scripts.evaluate_sessions
```

See [evaluation runner configuration and report formats](evals/evaluation-runner.md)
for explicit live mode, call limits, and version metadata. Offline passes measure
mocked adapter/session behavior, not model accuracy.
