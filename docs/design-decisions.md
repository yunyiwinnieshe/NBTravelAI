# Design decisions

## 2026-12-06 — Week 11 recommendation comparison

The Waypoint demo shows up to three ranked destinations with fit scores,
combined airfare and travel time, arrival gaps, and flight options for both
travelers. The recommended pair appears first, with alternatives available to
expand. Choosing a destination marks it as a favorite in the current demo.
Individual flight options are for comparison only.

The results identify fares and schedules as Duffel test data. Search failures
show a message, and the empty state offers ways to adjust the trip. The API
retains the evaluation timestamp. Displaying a freshness timestamp and running
a dedicated accessibility verification pass are outside the Week 11 scope.

See the [Week 11 timeline](project-timeline.md#week-11---demo-ui).

## 2026-09-16 — Internal IDs for confirmed origin locations

**Status:** Implemented for opt-in planning-session origin resolution. Planning
session persistence remains V2.

### Decision

In live mode, the application assigns an opaque internal location ID after a
traveler's origin has been resolved and confirmed. `TripRequest.origin_id`
references that saved location; it is not generated from the user's place-name
text, an IATA code, or a Duffel place ID.

The saved record must retain the internal ID, display name, country, provider
name and provider place ID, approved departure airports, and an IATA city code
when available. A later request for the same confirmed place should reuse the
stored location ID rather than generate a new ID for every search. City-level
origins and explicit airport selections must remain distinguishable.

The resolver must disambiguate places before assigning or reusing an ID. Flight
search retrieves the saved location to obtain its airport or city codes. An
LLM may extract text and present verified choices, but must not invent IDs or
airport mappings. OurAirports provides airport-reference facts, not these IDs.

### Rationale

Readable names such as `new_york_ny` are convenient test keys, but names can be
ambiguous or change. Separating internal identity from display names and
provider identifiers keeps requests stable and provider-independent. Reusing
location records also prevents different IDs from making one origin appear to
be two distinct origins.

### Scope and follow-up

- Keep deterministic fixture IDs such as `boston_ma` and `new_york_ny` and the
  existing fixture airport mappings for offline tests.
- The opt-in resolver generates and persists location IDs in SQLite with a
  unique Duffel-place/airport-choice key. Fixture IDs remain unchanged.
- Keep the existing `origin_id` request field for now. `origin_location_id` is a
  possible future contract rename, not part of this documentation change.
- Use `OriginAirportMapping` to describe the mapping from one origin to its
  search airports. The model, `load_origin_airport_mappings()` loader, and
  related provider variables now use mapping terminology.
- Generated IDs use `loc_` plus an opaque UUID hex string and satisfy the
  existing schema. The location registry does not persist planning sessions.

See [Flight search and pairing](flight-search-and-pairing.md),
[Preference and request contract](preference-and-request-contract.md), and
[Ranking input contract](ranking-input-contract.md).
