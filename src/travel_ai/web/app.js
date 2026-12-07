if (window.location.protocol !== 'file:') {
const ui = {
  content: document.querySelector('#app-content'),
  progress: document.querySelector('#progress-list'),
  error: document.querySelector('#error-banner'),
  status: document.querySelector('#loading-status'),
};

const app = {
  stage: 'chat',
  entryMode: 'chat',
  chat: [],
  turn: null,
  busy: false,
  selected: null,
  ready: false,
  chatEnabled: false,
};

const escapeHTML = (value) => String(value ?? '').replace(/[&<>"']/g, character => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[character]));
const money = (value) => new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(Number(value));
const flightMoney = (value) => new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(Number(value));
const dateLabel = (value) => value ? new Date(`${value}T12:00:00Z`).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' }) : 'Not set';
const current = () => {
  const draft = app.turn?.trip_request_draft;
  return {
    traveler_a: draft?.travelers?.find(t => t.traveler_id === 'traveler_a') || {},
    traveler_b: draft?.travelers?.find(t => t.traveler_id === 'traveler_b') || {},
    start_date: draft?.start_date || '',
    end_date: draft?.end_date || '',
  };
};
const draftPayload = () => structuredClone(app.turn.trip_request_draft);

function showError(message, title = 'Something went wrong', traceId = null) {
  const reference = traceId ? `<div class="fine-print">Reference ${escapeHTML(traceId)}</div>` : '';
  ui.error.innerHTML = `<strong>${escapeHTML(title)}</strong>${escapeHTML(message)}${reference}`;
  ui.error.hidden = false;
  ui.error.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}
function clearError() { ui.error.hidden = true; ui.error.textContent = ''; }
function setBusy(value, message = '') {
  app.busy = value;
  ui.status.textContent = message;
  ui.status.hidden = !value;
  document.querySelectorAll('button').forEach(button => button.disabled = value || button.dataset.confirm === 'true' && !document.querySelector('#confirm-check')?.checked);
}
async function api(path, method, body) {
  const response = await fetch(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = payload.detail;
    const message = typeof detail === 'string' ? detail : detail?.message || (Array.isArray(detail) ? detail.map(item => item.msg).join(' · ') : `Request failed (${response.status}).`);
    const error = new Error(message);
    error.code = detail?.code || (response.status === 422 ? 'validation' : 'request');
    error.traceId = response.status >= 500 ? response.headers.get('X-Trace-ID') : null;
    throw error;
  }
  return payload;
}
async function run(task, message) {
  clearError(); setBusy(true, message);
  try { await task(); render(); }
  catch (error) {
    const title = error.code?.startsWith('extraction_') ? 'Could not extract your update' : error.code?.includes('flights') || error.code?.startsWith('recommendation_') ? 'Flight search unavailable' : error.code?.startsWith('origin_') ? 'Could not verify the departure city' : error.code === 'validation' ? 'Please check the trip details' : 'Could not save this step';
    showError(error.message, title, error.traceId);
  }
  finally { setBusy(false, ''); }
}
function renderProgress() {
  const chatIndex = ({ review: 2, results: 3, no_match: 3 })[app.turn?.state] ?? (app.turn ? 1 : 0);
  const index = app.stage === 'chat' ? chatIndex : ({ start: 0, clarify: 1, review: 2, results: 3, no_match: 3 })[app.stage];
  ui.progress.innerHTML = ['Plan together', 'Clarify details', 'Review & confirm', 'Recommendations'].map((name, i) => `<li class="${i === index ? 'active' : i < index ? 'done' : ''}" ${i === index ? 'aria-current="step"' : ''}><span class="step-number">${i < index ? '✓' : i + 1}</span>${name}</li>`).join('');
}
function panel(kicker, title, intro, body) {
  return `<section class="panel"><div class="section-kicker">${kicker}</div><h2 id="page-title" tabindex="-1">${title}</h2><p class="panel-intro">${intro}</p>${body}</section>`;
}
function continueSearch() {
  return app.turn?.unsupported_requests?.length ? '<button class="button-secondary" type="button" data-action="defer">Skip extra requests</button>' : '';
}
function renderChat() {
  const greeting = 'Hi! What kind of trip are you and your travel companion thinking about?';
  const transcript = [{ role: 'assistant', text: greeting }, ...app.chat];
  if (app.turn && (!app.chat.length || (app.turn.state === 'review' && transcript.at(-1).text !== app.turn.assistant_message))) {
    transcript.push({ role: 'assistant', text: app.turn.assistant_message });
  }
  const messages = transcript.map(item => `<div class="chat-row ${item.role}"><span class="chat-avatar" aria-hidden="true">${item.role === 'assistant' ? '✳' : 'Y'}</span><div class="chat-bubble"><span class="chat-speaker">${item.role === 'assistant' ? 'Waypoint planner' : 'You'}</span><p>${escapeHTML(item.text)}</p></div></div>`).join('');
  const controls = `<form id="chat-form" class="chat-composer"><label for="chat-message">Your message</label><textarea id="chat-message" name="message" maxlength="10000" rows="3" placeholder="Tell us where you’re each leaving from or when you’d like to go." required></textarea><div class="chat-compose-bottom">${continueSearch()}<button class="button-primary" type="submit">Send message <span aria-hidden="true">↗</span></button></div></form>`;
  const ready = app.turn?.state === 'review' ? `<p>If these details look right, reply “yes” to search for test flights. You can also review or edit the trip first.</p><button class="button-secondary" type="button" data-action="go-review">Review trip →</button>` : app.turn?.state === 'results' ? `<button class="button-secondary" type="button" data-action="go-results">View destinations and flight options →</button>` : '';
  return panel('Trip planner', 'Let’s plan it together.', 'Tell us what you have in mind. You’ll review your trip before we search.', `<div class="chat-transcript" role="log" aria-label="Planning conversation" aria-live="polite">${messages}</div>${ready}${controls}`);
}
function nameOriginFields(id, label, data) {
  return `<div class="traveler-card"><div class="traveler-heading"><span class="avatar ${id === 'traveler_b' ? 'alt' : ''}">${id === 'traveler_a' ? '01' : '02'}</span><span><h3>${label}</h3><small>Departure details</small></span></div><label class="form-field"><span>Name</span><input name="${id}_name" maxlength="50" required value="${escapeHTML(data.display_name || '')}" autocomplete="off"></label><label class="form-field"><span>Leaving from</span><input name="${id}_origin" minlength="2" maxlength="120" required value="${escapeHTML(data.origin || '')}" placeholder="City, state or country" autocomplete="off"><small>Duffel Places verifies this location when you continue.</small></label></div>`;
}
function renderStart() {
  const d = current();
  return panel('Step 01 · The travelers', 'Where are you both starting?', 'Enter two different departure cities. Duffel Places will resolve each city before the flight search.', `<form id="start-form"><div class="field-grid">${nameOriginFields('traveler_a', 'Traveler one', d.traveler_a)}${nameOriginFields('traveler_b', 'Traveler two', d.traveler_b)}</div><div class="form-actions"><p class="form-hint">Try a city and state or country to make the location clear.</p><button class="button-primary" type="submit">Continue to trip details <span aria-hidden="true">→</span></button></div></form>`);
}
function budgetFields(id, data, label) {
  return `<div class="traveler-card compact"><div class="traveler-heading"><span class="avatar ${id === 'traveler_b' ? 'alt' : ''}">${id === 'traveler_a' ? '01' : '02'}</span><span><h3>${escapeHTML(label)}</h3><small>Flight limits</small></span></div><label class="form-field"><span>Maximum round-trip airfare · USD</span><input name="${id}_budget" type="number" min="1" max="100000" step="1" required value="${escapeHTML(data.budget_usd ?? '')}"></label><label class="form-field"><span>Maximum one-way travel time · hours</span><input name="${id}_hours" type="number" min="0.5" max="48" step="0.5" required value="${escapeHTML(data.max_travel_time_hours ?? '')}"></label></div>`;
}
function renderDetails() {
  const d = current();
  const textAnswer = app.chatEnabled ? `<form id="text-form" class="text-correction"><label class="form-field"><span>Or answer a question in your own words</span><input name="message" maxlength="10000" placeholder="For example, we each have a $500 flight budget" required></label><button class="button-secondary" type="submit">Apply text answer</button></form>` : '';
  return panel('Step 02 · Clarifications', 'A few details, then we’re ready.', 'Set the dates and flight limits for both travelers.', `<form id="details-form"><div class="trip-dates"><h3 class="subheading">When are you going?</h3><p class="subtext">Choose future dates for the Duffel test-mode search.</p><div class="field-grid"><label class="form-field"><span>Departure date</span><input name="start_date" type="date" required value="${escapeHTML(d.start_date)}"></label><label class="form-field"><span>Return date</span><input name="end_date" type="date" required value="${escapeHTML(d.end_date)}"></label></div></div><div class="field-grid">${budgetFields('traveler_a', d.traveler_a, d.traveler_a.display_name || 'Traveler one')}${budgetFields('traveler_b', d.traveler_b, d.traveler_b.display_name || 'Traveler two')}</div><div class="form-actions"><button class="button-text" type="button" data-action="back">← Edit travelers</button><button class="button-primary" type="submit">Review trip <span aria-hidden="true">→</span></button></div></form>${textAnswer}${continueSearch()}`);
}
function reviewTraveler(t) {
  const name = t.display_name || (t.traveler_id === 'traveler_a' ? 'You' : 'Your companion');
  const interests = t.preferences?.interest_tags || [];
  const temperature = t.preferences?.temperature_range;
  const preferences = [
    interests.length ? `<dt>Interests</dt><dd>${escapeHTML(interests.join(', ').replaceAll('_', ' '))}</dd>` : '',
    temperature ? `<dt>Preferred temperature</dt><dd>${escapeHTML(temperature.minimum_celsius)}–${escapeHTML(temperature.maximum_celsius)}°C</dd>` : '',
  ].join('');
  return `<div class="review-card"><h3>${escapeHTML(name)}</h3><dl><dt>From</dt><dd>${escapeHTML(t.origin || 'Not set')}</dd><dt>Flight budget</dt><dd>${money(t.budget_usd)}</dd><dt>One-way limit</dt><dd>${escapeHTML(t.max_travel_time_hours)} hours</dd>${preferences}</dl></div>`;
}
function renderReview() {
  const draft = app.turn.trip_request_draft;
  const region = draft.destination_city ? `<p class="selected-note">Destination: ${escapeHTML(draft.destination_city)}</p>` : draft.destination_region ? `<p class="selected-note">Looking at ${draft.destination_region === 'east_coast' ? 'East Coast' : 'West Coast'} destinations in the demo city list.</p>` : '';
  const messageEditor = app.chatEnabled ? `<form id="text-form" class="text-correction"><label class="form-field"><span>Or describe a change in your own words</span><input name="message" maxlength="10000" placeholder="For example, raise my flight budget to $600" required></label><button class="button-secondary" type="submit">Apply text change</button></form>` : '';
  return panel('Step 03 · Your trip', 'Everything look right?', app.entryMode === 'chat' ? 'Review the fields extracted from your conversation. Recommendations run only after you confirm.' : 'Check the details you entered. Recommendations run only after you confirm.', `${region}<div class="review-grid"><div class="review-card wide"><h3>Travel dates</h3><dl><dt>Departure</dt><dd>${dateLabel(draft.start_date)}</dd><dt>Return</dt><dd>${dateLabel(draft.end_date)}</dd></dl></div>${draft.travelers.map(reviewTraveler).join('')}</div><div class="confirm-box"><input id="confirm-check" type="checkbox"><label for="confirm-check"><strong>I confirm these trip details</strong>Duffel test-mode flights and prices are for demonstration, not current bookable quotes.</label></div><div class="review-actions"><button class="button-secondary" type="button" data-action="edit">Edit details</button><button class="button-secondary" type="button" data-action="origins">Edit cities</button><button class="button-primary" type="button" data-action="confirm" data-confirm="true" disabled>Confirm & find destinations <span aria-hidden="true">→</span></button></div>${messageEditor}<p class="fine-print">Changing any detail after confirmation returns this trip to review and requires another confirmation.</p>`);
}
function scorePart(label, component) {
  const percent = Math.round(component.value * 100);
  return `<div class="score-line"><label>${label}</label><span class="bar"><i style="width:${percent}%"></i></span><strong>${percent}%</strong></div>`;
}
const flightDay = value => new Date(`${value.slice(0, 10)}T12:00:00Z`).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' });
const flightClock = value => {
  const hour = Number(value.slice(11, 13));
  return `${hour % 12 || 12}:${value.slice(14, 16)} ${hour < 12 ? 'AM' : 'PM'}`;
};
function renderFlightLeg(label, leg) {
  const stops = leg.connection_count === 0 ? 'Nonstop' : `${leg.connection_count} stop${leg.connection_count === 1 ? '' : 's'}`;
  const arrivalDay = leg.arrival_at.slice(0, 10) === leg.departure_at.slice(0, 10) ? '' : `${flightDay(leg.arrival_at)} · `;
  const numbers = leg.flight_numbers?.length ? leg.flight_numbers.join(' + ') : 'Flight number unavailable';
  return `<div class="flight-leg"><span class="flight-leg-kind">${label}</span><div class="flight-leg-route"><strong>${escapeHTML(leg.origin_airport_code)} → ${escapeHTML(leg.destination_airport_code)}</strong><span>${flightDay(leg.departure_at)} · ${flightClock(leg.departure_at)} → ${arrivalDay}${flightClock(leg.arrival_at)}</span></div><div class="flight-leg-id"><strong>${escapeHTML(numbers)}</strong><span>${stops}</span></div></div>`;
}
function renderFlightOption(option) {
  const recommended = option.labels.includes('recommended_pair');
  const label = recommended ? 'Recommended together' : option.labels.includes('lowest_price') ? 'Lowest fare' : option.labels.includes('shortest_travel') ? 'Shortest travel' : 'Fewest stops';
  return `<div class="flight-option ${recommended ? 'recommended' : ''}"><div class="flight-option-top"><span>${label}</span><strong>${flightMoney(option.round_trip_price_usd)} <small>round trip</small></strong></div>${renderFlightLeg('Out', option.outbound)}${renderFlightLeg('Back', option.return_flight)}</div>`;
}
function renderTravelerFlights(group, rec) {
  const name = app.turn.trip_request_draft.travelers.find(t => t.traveler_id === group.traveler_id)?.display_name || (group.traveler_id === 'traveler_a' ? 'You' : 'Your companion');
  const recommendedId = rec.recommended_pair.offers.find(offer => offer.traveler_id === group.traveler_id)?.offer_id;
  const options = [...group.options.filter(option => option.offer_id === recommendedId), ...group.options.filter(option => option.offer_id !== recommendedId)];
  const others = options.slice(1);
  return `<section class="flight-traveler"><h5>${escapeHTML(name)}</h5>${renderFlightOption(options[0])}${others.length ? `<details class="other-flights"><summary>See ${others.length} other ${others.length === 1 ? 'flight' : 'flights'} for ${escapeHTML(name)}</summary>${others.map(renderFlightOption).join('')}</details>` : ''}</section>`;
}
function renderRecommendation(rec) {
  const selected = app.selected === rec.destination.destination_id;
  const score = Math.round(rec.score * 100);
  const parts = rec.score_breakdown;
  const missesPreferences = parts.preference_match.value === 0;
  const rankLabel = missesPreferences ? 'Meets flight limits' : rec.rank === 1 ? '✦ Best overall fit' : `Option ${rec.rank} of ${app.turn.recommendations.length}`;
  const travelHours = Math.round(rec.recommended_pair.combined_travel_minutes / 60 * 10) / 10;
  const explanation = app.turn.explanations?.destinations?.find(item => item.destination_id === rec.destination.destination_id);
  return `<article class="result-card ${selected ? 'selected' : ''}"><div class="result-top"><div><div class="rank-pill">${rankLabel}</div><h3>${escapeHTML(rec.destination.name)} <small>${escapeHTML(rec.destination.state_code)}</small></h3></div><div class="score-badge"><strong>${score}</strong><small>FIT SCORE</small></div></div><div class="result-metrics"><div class="metric"><strong>${money(rec.recommended_pair.combined_price_usd)}</strong><span>test-mode airfare · both</span></div><div class="metric"><strong>${travelHours}h</strong><span>combined travel time</span></div><div class="metric"><strong>${rec.recommended_pair.arrival_gap_minutes} min</strong><span>arrival gap</span></div></div><div class="score-details">${scorePart('Affordability', parts.affordability)}${scorePart('Fairness', parts.travel_fairness)}${scorePart('Preference fit', parts.preference_match)}${scorePart('Travel time', parts.travel_time)}</div>${missesPreferences ? '<p class="result-explanation">Both travelers have eligible test flights here. The city did not match the saved destination preferences.</p>' : explanation ? `<p class="result-explanation">${escapeHTML(explanation.summary)}</p>` : '<p class="fine-print">Explanation unavailable; the scores and flight comparisons are still available.</p>'}<section class="flight-comparison" aria-label="Flight options for ${escapeHTML(rec.destination.name)}"><h4>Flight options</h4><p>Recommended flights are scored together. Times are local to each airport.</p><div class="flight-columns">${rec.flight_options_by_traveler.map(group => renderTravelerFlights(group, rec)).join('')}</div></section><div class="result-footer"><p>Duffel test-mode flights · not current bookable quotes</p><button type="button" class="${selected ? 'button-secondary' : 'button-primary'}" data-action="select" data-city="${escapeHTML(rec.destination.destination_id)}">${selected ? 'Selected ✓' : 'Choose this city →'}</button></div>${selected ? `<div class="selected-note" role="status">${escapeHTML(rec.destination.name)} is your favorite for this demo. No reservation has been made.</div>` : ''}</article>`;
}
function renderResults() {
  const { destination_city: city, destination_region: region } = app.turn.trip_request_draft;
  const count = app.turn.recommendations.length;
  const focus = region ? `${region === 'east_coast' ? 'East Coast' : 'West Coast'} destinations` : 'destinations';
  return panel('Step 04 · Destinations', 'The best places to meet.', city ? `Here are the flights to ${escapeHTML(city)} that meet both travelers’ limits.` : `Here are the top ${focus} that meet both travelers’ limits.`, `<div class="results-lede"><span class="results-tag">${count} ${count === 1 ? 'CITY' : 'CITIES'} WITH ELIGIBLE FLIGHTS</span><button class="button-text" type="button" data-action="edit">← Adjust trip details</button></div><div class="result-list">${app.turn.recommendations.map(renderRecommendation).join('')}</div><p class="fine-print">Flight searches use Duffel test mode; its schedules and prices cannot be booked. Candidate cities and preference profiles are curated local data.</p>`);
}
function renderNoMatch() {
  const explanation = app.turn.explanations?.no_match;
  const guidance = explanation?.guidance?.length ? `<ul>${explanation.guidance.map(item => `<li>${escapeHTML(item)}</li>`).join('')}</ul>` : '<p>Try different dates, departure cities, budgets, or travel-time limits.</p>';
  const { destination_city: city, destination_region: region } = app.turn.trip_request_draft;
  const regionTip = city && app.chatEnabled ? `<p>To check other cities, switch to Chat with planner and say “I’m open to other cities.”</p>` : region && app.chatEnabled ? `<p>Search was limited to ${region === 'east_coast' ? 'East Coast' : 'West Coast'} cities. To broaden it, switch to Chat with planner and say “any region is fine.”</p>` : '';
  return panel('Step 04 · No match', 'No destinations match yet.', escapeHTML(explanation?.summary || app.turn.assistant_message || 'No eligible destination was found for this trip.'), `<div class="no-match-icon" aria-hidden="true">⌁</div>${guidance}${regionTip}<div class="review-actions"><button class="button-secondary" type="button" data-action="origins">Change departure cities</button><button class="button-primary" type="button" data-action="edit">Adjust trip details →</button></div><p class="fine-print">No eligible result was found among the curated cities using Duffel test-mode flights. This does not describe current flight availability.</p>`);
}
function render() {
  document.body.classList.toggle('chat-active', app.ready && app.stage === 'chat');
  ui.progress.closest('nav').hidden = !app.ready;
  if (!app.ready) {
    ui.content.innerHTML = panel('Demo setup', 'Connect the recommendation services.', 'The demo needs Duffel test-mode flights and Duffel Places. Start it with the setup instructions in the README.', '<p>No saved example flights are shown in this demo.</p>');
    return;
  }
  renderProgress();
  const modeBar = `<div class="mode-bar" role="group" aria-label="Planning method">${app.chatEnabled ? `<button type="button" data-action="mode-chat" aria-pressed="${app.entryMode === 'chat'}" class="${app.entryMode === 'chat' ? 'selected' : ''}">✳ Chat with planner</button>` : ''}<button type="button" data-action="mode-form" aria-pressed="${app.entryMode === 'form'}" class="${app.entryMode === 'form' ? 'selected' : ''}">▤ Guided form</button></div>`;
  ui.content.innerHTML = modeBar + ({ chat: renderChat, start: renderStart, clarify: renderDetails, review: renderReview, results: renderResults, no_match: renderNoMatch })[app.stage]();
  const transcript = ui.content.querySelector('.chat-transcript');
  if (transcript) transcript.scrollTop = transcript.scrollHeight;
  document.querySelector('#page-title')?.focus({ preventScroll: true });
}
function travelerPatch(id, form) {
  return { traveler_id: id, display_name: form.get(`${id}_name`).trim(), origin: form.get(`${id}_origin`).trim() };
}
function validateOrigins(data) {
  if (data.some(traveler => traveler.origin.length < 2)) throw Object.assign(new Error('Enter a departure city for each traveler.'), { code: 'validation' });
  if (data[0].origin.toLocaleLowerCase() === data[1].origin.toLocaleLowerCase()) throw Object.assign(new Error('Choose a different departure city for each traveler.'), { code: 'validation' });
  if (!data[0].display_name || !data[1].display_name) throw Object.assign(new Error('Enter both traveler names.'), { code: 'validation' });
}
async function start(form) {
  const values = new FormData(form);
  const travelers = [travelerPatch('traveler_a', values), travelerPatch('traveler_b', values)];
  validateOrigins(travelers);
  await run(async () => {
    if (!app.turn) app.turn = await api('/trip-sessions', 'POST', {});
    const draft = draftPayload();
    for (const traveler of travelers) Object.assign(draft.travelers.find(item => item.traveler_id === traveler.traveler_id), traveler);
    app.turn = await api(`/trip-sessions/${app.turn.session_id}/draft`, 'PUT', draft);
    app.entryMode = 'form';
    app.stage = 'clarify';
  }, 'Saving departure cities…');
}
async function sendChat(message) {
  message = message.trim();
  if (!message) return;
  const confirmsSearch = app.stage === 'chat' && app.turn?.state === 'review' && /^(?:yes(?:,? please)?|confirm)[.!]?$/i.test(message);
  await run(async () => {
    const response = app.turn
      ? await api(`/trip-sessions/${app.turn.session_id}/messages`, 'POST', confirmsSearch ? { action: 'confirm' } : { message })
      : await api('/trip-sessions', 'POST', { initial_message: message });
    app.chat.push({ role: 'user', text: message }, { role: 'assistant', text: response.assistant_message });
    app.turn = response;
    app.entryMode = 'chat';
    app.selected = null;
    app.stage = ({ results: 'results', no_match: 'no_match' })[response.state] || 'chat';
  }, confirmsSearch ? 'Comparing destinations…' : 'Waypoint is thinking…');
}
async function saveDetails(form) {
  const v = new FormData(form);
  const startDate = v.get('start_date');
  const endDate = v.get('end_date');
  const days = Math.round((new Date(`${endDate}T12:00:00Z`) - new Date(`${startDate}T12:00:00Z`)) / 86400000) + 1;
  if (!Number.isFinite(days) || days < 3 || days > 7) return showError('Choose a trip lasting 3 to 7 days, including departure and return days.', 'Please check the trip dates');
  const travelers = ['traveler_a', 'traveler_b'].map(id => ({
    traveler_id: id,
    budget_usd: Number(v.get(`${id}_budget`)),
    max_travel_time_hours: Number(v.get(`${id}_hours`)),
  }));
  await run(async () => {
    const draft = draftPayload();
    draft.start_date = startDate;
    draft.end_date = endDate;
    for (const traveler of travelers) Object.assign(draft.travelers.find(item => item.traveler_id === traveler.traveler_id), traveler);
    app.turn = await api(`/trip-sessions/${app.turn.session_id}/draft`, 'PUT', draft);
    app.entryMode = 'form';
    app.selected = null;
    app.stage = app.turn.state === 'review' ? 'review' : 'clarify';
  }, 'Checking trip details…');
}
async function confirmTrip() {
  if (!document.querySelector('#confirm-check')?.checked) return;
  await run(async () => {
    app.turn = await api(`/trip-sessions/${app.turn.session_id}/messages`, 'POST', { action: 'confirm' });
    if (app.entryMode === 'chat') app.chat.push({ role: 'assistant', text: app.turn.assistant_message });
    app.selected = null;
    app.stage = app.turn.state === 'no_match' ? 'no_match' : 'results';
  }, 'Comparing destinations…');
}
async function deferUnsupported() {
  await run(async () => {
    app.turn = await api(`/trip-sessions/${app.turn.session_id}/messages`, 'POST', { action: 'continue_without_unsupported' });
    if (app.entryMode === 'chat') app.chat.push({ role: 'assistant', text: app.turn.assistant_message });
    app.stage = app.turn.state === 'review' ? 'review' : app.entryMode === 'chat' ? 'chat' : 'clarify';
  }, 'Updating your trip…');
}
document.addEventListener('submit', event => {
  event.preventDefault();
  if (app.busy) return;
  if (event.target.id === 'start-form') start(event.target).catch(error => showError(error.message, 'Please check the travelers'));
  if (event.target.id === 'details-form') saveDetails(event.target);
  if (event.target.id === 'text-form' || event.target.id === 'chat-form') sendChat(new FormData(event.target).get('message'));
});
document.addEventListener('click', event => {
  const button = event.target.closest('button[data-action]');
  if (!button || app.busy) return;
  if (button.dataset.action === 'mode-chat' && app.chatEnabled) { clearError(); app.entryMode = 'chat'; app.stage = 'chat'; render(); }
  if (button.dataset.action === 'mode-form') { clearError(); app.entryMode = 'form'; app.stage = app.turn?.trip_request_draft?.travelers?.every(t => t.origin) ? 'clarify' : 'start'; render(); }
  if (button.dataset.action === 'go-review') { clearError(); app.stage = 'review'; render(); }
  if (button.dataset.action === 'go-results') { clearError(); app.stage = 'results'; render(); }
  if (button.dataset.action === 'back') { clearError(); app.stage = 'start'; render(); }
  if (button.dataset.action === 'edit') { clearError(); app.stage = app.entryMode === 'chat' && app.chatEnabled ? 'chat' : 'clarify'; render(); }
  if (button.dataset.action === 'origins') { clearError(); app.entryMode = 'form'; app.stage = 'start'; render(); }
  if (button.dataset.action === 'confirm') confirmTrip();
  if (button.dataset.action === 'defer') deferUnsupported();
  if (button.dataset.action === 'select') { app.selected = button.dataset.city; render(); }
});
document.addEventListener('change', event => {
  if (event.target.id === 'confirm-check') document.querySelector('[data-confirm]')?.toggleAttribute('disabled', !event.target.checked);
});

fetch('/demo-config').then(r => r.ok ? r.json() : null).then(config => {
  app.ready = config?.ready === true;
  app.chatEnabled = config?.chat_enabled === true;
  if (!app.chatEnabled) { app.entryMode = 'form'; app.stage = 'start'; }
  render();
}).catch(() => showError('Could not reach the local API. Start the demo server and refresh this page.', 'Demo unavailable'));
render();
}
