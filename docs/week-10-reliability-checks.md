# Week 10 reliability checks

With the project installed in a Python 3.11 environment, run offline from the
repository root:

```sh
python -m pytest -q \
  tests/test_deepseek_sessions.py tests/test_request_tracing.py \
  tests/test_duffel_provider.py tests/test_recommendation_service.py \
  tests/test_planning_session_behavior.py
```

The tests replace DeepSeek and Duffel HTTP calls with `httpx.MockTransport` or
in-process providers. No live credentials or network access are needed.

**Run on 2026-11-29:** The full suite passed (425 tests) on Python 3.11.2.
Ruff lint and formatting checks passed. The repository's existing `.venv`
stalled during imports on this machine, so the tests ran in a clean temporary
Python 3.11 environment using the same source.

| Injected condition | Expected behavior and check |
| --- | --- |
| Model timeout or temporary HTTP failure | At most one retry by default (two attempts total), then a 503. The saved draft stays unchanged; the response offers structured entry. `test_provider_failures_preserve_entire_session` and `test_late_success_after_deadline_never_changes_saved_draft`. |
| Malformed model output | A 502 without retry; no draft mutation. `test_provider_failures_preserve_entire_session`. |
| Flight provider error | A 503 with no prices or example-flight substitution. One search attempt in the failed request. `test_provider_error_retains_trace_id_without_error_details` and `test_duffel_test_flights_reach_recommendation_and_session_results`. |
| Slow recommendation search | A 120-second total deadline by default; a timed-out request returns 503 and cannot cache a late result. At most four searches can remain in flight. `test_slow_provider_hits_request_deadline_without_late_fallback`, `test_late_recommendation_cannot_be_saved_after_timeout`, and `test_timed_out_searches_cannot_queue_unbounded_workers`. |
| Explanation error | Ranked scores remain in a 200 response, with explanations omitted and only one explanation attempt. `test_explanation_failure_keeps_scores_and_records_error`. |
| No flight offers | A `no_match` response with guidance, no fabricated offers, and a trace showing zero ranked results. `test_missing_flight_data_returns_guidance_and_trace`. |
| Sensitive request or provider text | Request traces and the local AI-call view retain stage outcomes, attempt numbers, timings, and safe error types, without the synthetic name, email, API key, or provider error body. `test_provider_failures_preserve_entire_session`. |

To inspect one request locally, enable the password-protected dashboard as
described in [request tracing](../README.md#inspect-a-request-trace-locally).
Copy the `X-Trace-ID` response header and open `/observability/traces/<id>`.
Check the final `response` stage and the earlier `extraction_attempt`,
`extraction_provider`, `provider`, `explanation`, and `response_validation`
stages as applicable.

## Remaining limits

- These checks do not measure actual DeepSeek or Duffel availability, latency,
  data coverage, or price accuracy. Live smoke checks remain separate from CI.
- The extraction caller has a 30-second total deadline by default, but an
  already-running synchronous HTTP call cannot be forcibly cancelled. Its
  result is discarded and at most four extraction workers can remain in flight.
- Recommendation searches have a 120-second caller deadline and at most four
  concurrent workers. A synchronous provider call already in progress cannot
  be forcibly cancelled, but its result is discarded. The service checks the
  deadline before each provider call. Duffel's per-call I/O timeout eventually
  releases its worker; a custom provider that ignores timeouts could occupy a
  worker indefinitely.
- Traces and AI-call records are bounded, process-local memory. They disappear
  on restart and cannot connect requests handled by different processes.
- The explanation generator is currently local and deterministic. Its injected
  exception verifies score-only degradation, but does not predict failure modes
  of a future model-backed explanation generator.
