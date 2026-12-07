# Postman conversation walkthrough

Use the saved collection to explore session creation, messages, review,
confirmation, recommendations, and no_match. There are 12 independent scenario
folders. Run the requests within a folder in order; its first request creates a
fresh session and later requests automatically reuse the returned session ID.

## Start the backend

Configure the backend process with your own environment variables:

```sh
export EXTRACTION_PROVIDER=deepseek
export DEEPSEEK_API_KEY='<your current key>'
export DEEPSEEK_MODEL=deepseek-flash
export DEEPSEEK_TIMEOUT_SECONDS=20
export DEEPSEEK_MAX_RETRIES=1
export DEEPSEEK_TOTAL_TIMEOUT_SECONDS=30
.venv/bin/python -m uvicorn travel_ai.main:app --host 127.0.0.1 --port 8012
```

Do not put the real key into this document, the collection, or its environment.
The application does not automatically load `.env`. If using one locally, load
it explicitly through your chosen environment tooling. Requests from Postman
need no DeepSeek credential: the backend makes those provider calls.

These conversational messages require DeepSeek mode. The application's default
fixture extractor recognizes only its predefined fixture messages, so it cannot
interpret this live collection. The collection itself does not switch providers.

The examples deliberately use June 10–14, 2099 to match fixture flights. Boston
and New York are the supported departure cities. Recommendation results are
fixture-based even though language interpretation uses real DeepSeek.

## Open in Postman desktop

1. Import `postman/planning-conversations.postman_collection.json`.
2. Import `postman/travel-ai-local.postman_environment.json`.
3. Select **Travel AI local**. Its `base_url` is `http://127.0.0.1:8012`; change
   that value if the backend uses another port.
4. Open **Planning conversations**. Start with folder **01_complete**.
5. Send **Create session**. Expect HTTP 200 and `state: review`. Inspect
   `trip_request_draft` and the readable `assistant_message`.
6. Send **Text is not confirmation**. It must remain `review`, with an empty
   `recommendations` list. Ordinary text is not the structured confirmation action.
7. Send **Confirm reviewed trip**, whose body is `{"action":"confirm"}`.
   Expect `state: results` and a nonempty `recommendations` list.

The post-response scripts capture `session_id`; you do not have to copy it.
Review is a response state, not a separate endpoint in the current API.

Next try these folders:

- **04_short_answer**: the app asks for Alex's budget; sending `800` completes it.
- **05_correction**: Alex's budget changes to $600; Jamie's details stay intact.
- **10_unsupported**: the hotel limitation persists after another message and
  blocks confirmation with HTTP 422.
- **11_acknowledge**: explicitly continuing without the hotel request returns
  to review; a separate confirmation produces recommendations.
- **12_no_match**: start with a complete request, lower both budgets to $1, then
  confirm. Expect `state: no_match` and an empty recommendations list. This is a
  successful evaluation with no eligible fixture destination, not an API error.
- **09_missing_year**: checks the year-only correction regression. After the
  prompt fix it passed three targeted repetitions and the full collection. The
  earlier failure and verification remain in the evaluation history.

Use the collection runner to execute all folders. Inspect **Test Results** for
field/state assertions and read a few assistant replies for clarity. A passing
status code alone does not mean the model interpreted the message correctly.

## Repeat locally from the command line

Install the Postman CLI if needed (`npm install -g postman-cli`). Then run:

```sh
mkdir -p evals/conversations/runs/my-next-run
postman collection run 'postman/collections/Planning conversations' \
  -e 'postman/environments/Travel AI local.environment.yaml' \
  --no-report-events --timeout-request 130000 \
  > evals/conversations/runs/my-next-run/postman-console.txt 2>&1
```

Check the exit status and summary: exit code 1 indicates a failure; do not hide
it. The first experiment found a failing case; the post-fix run passed. Use a fresh directory
for each run so earlier results are retained. Recommendation requests have up
to 120 seconds. Postman's 130-second request timeout gives the API time to respond.

For a targeted diagnostic that includes synthetic API response bodies:

```sh
postman collection run 'postman/collections/Planning conversations' \
  -i '09_missing_year' \
  -e 'postman/environments/Travel AI local.environment.yaml' \
  --env-var record_responses=true --no-report-events --timeout-request 130000
```

Full response recording is opt-in. Do not use real traveler messages in reports
that will be committed. `--output` in CLI 1.69.0 requires CLI login even for local
reports; the console transcript works without that login. The plugin's connected
account and CLI login are separate. These commands disable cloud run uploads and
do not publish or alter the existing Postman cloud workspace.

## Results and follow-up

See [evaluation results](../evals/conversations/README.md) and
[known failures](../evals/conversations/known-failures.json). Re-run the same cases
after a fix, save a new report, and compare case outcomes. The first run covers
this small development dataset, not all possible user messages. Offline failure
and timeout regression tests remain in the normal pytest suite.

## Manual conversation checks, December 6, 2026

Replayed five synthetic conversations through the local FastAPI trip-session
endpoints with `deepseek-flash`, Duffel Places, and Duffel test-mode offers.
Each conversation started with a fresh session. The reference date was December
6, 2026 in Pacific time. The final run returned HTTP 200 on all 17 requests. For
each turn, we checked the visible reply, the field it asked about, the saved
draft, and the session state.

### Shorthand and a misspelled destination

1. `hey! i'm flying from SF, my freind Ivy is coming from san diego, and we'd love to go to settle`
2. `yep that's right`
3. `dec 26–29 works for both of us`
4. `yep those dates are right`
5. `i can do $700 round trip, ivy can do $500. 6 hours max each way for both of us`

The planner resolved SF to San Francisco and asked whether the destination was
Seattle. Seattle was saved after the first confirmation. The planner proposed
December 26–29, 2026, and saved both dates after the second confirmation. It then
asked for the next missing detail and reached review with budgets of $700 and
$500. Before the changes, the replay asked for a city and state for SF, saved the
December dates early, asked for the same budget twice, and left the destination
unresolved.

### Past month and day, with separate budgets

1. `me and ivy are flying from san franscisco and she is out of chicago. nov 12 to nov 15 would be great`
2. `yes those dates work`
3. `i can spend 800 round trip`
4. `500 for ivy, and we can each do 8 hours max`

The first turn kept the companion's name and Chicago origin and proposed
November 12–15, 2027. After confirmation, the planner accepted the speaker's $800
budget and asked for Ivy's. The final draft held separate budgets and shared
eight-hour limits. The first turn previously returned HTTP 502 when validation
rejected the extraction's companion assignment.

### Explicit year, a correction, and a flight search

1. `i'm flying from SF and ivy from san diego. dec 24-26 2026. $700 each for flights and max 6hrs each way. thinking las vegas`
2. `actually mine is 800, ivy's is still 700`
3. Send `{"action":"confirm"}`.

The first turn reached review with the stated year. The edit changed only the
speaker's budget. Confirmation returned Las Vegas with `data_mode: duffel_test`.

### Cross-year range and a rejected proposal

1. `can we do dec 30 to jan 2? i'm flying from dallas and my friend from chicago. 800 bucks each round trip, 8h max each way`
2. `no, dec 27 to dec 30 instead`
3. `yep`

The planner proposed December 30, 2026 to January 2, 2027. The replacement range
also waited for approval. The final draft used December 27–30, 2026. The original
code saved both proposed ranges immediately.

### No match after confirmation

1. `i'm flying out of ORD and my friend out of DFW, jan 24 to jan 27 2027, $1 round-trip each and 10 hours one way each. miami please.`
2. Send `{"action":"confirm"}`.

The API returned `no_match`, an empty recommendations list, and guidance to
adjust the trip.

### Repeat the manual checks

Start the browser demo with `./start-demo.command` and use the URL it prints as
the Postman base URL, omitting `/demo/`. Start each case with `POST /trip-sessions`
and `{"initial_message":"…"}`. Use the returned `session_id` for later
`POST /trip-sessions/{session_id}/messages` calls with `{"message":"…"}` or the
structured confirmation action. Compare `assistant_message` and
`pending_questions` with `trip_request_draft` after each turn. When running on a
later date, choose month/day examples that are upcoming or past relative to that
day and update the expected years. Duffel test availability can vary between
runs, and DeepSeek can vary its wording.
