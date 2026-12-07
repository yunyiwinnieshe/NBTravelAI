#!/bin/zsh

unsetopt XTRACE VERBOSE
cd "$(dirname "$0")" || exit 1

DEMO_PORT=""
for port in {8000..8009}; do
  if ! lsof -nP -iTCP:"$port" -sTCP:LISTEN -t > /dev/null 2>&1; then
    DEMO_PORT="$port"
    break
  fi
done
if [[ -z "$DEMO_PORT" ]]; then
  echo "No free demo port was found between 8000 and 8009."
  exit 1
fi
DEMO_URL="http://127.0.0.1:$DEMO_PORT/demo/"

account=$(/usr/bin/id -un) || exit 1

read_demo_key() {
  /usr/bin/security find-generic-password -a "$account" -s "$1" -w 2>/dev/null
}

if [[ -z "${DUFFEL_ACCESS_TOKEN:-}" ]]; then
  DUFFEL_ACCESS_TOKEN=$(read_demo_key dev.travelai.waypoint.duffel-test)
fi
if [[ -z "${DUFFEL_ACCESS_TOKEN:-}" ]]; then
  read -rs "DUFFEL_ACCESS_TOKEN?Duffel test token (hidden): "
  echo
fi
DUFFEL_ACCESS_TOKEN=${DUFFEL_ACCESS_TOKEN#"Bearer "}
if [[ "$DUFFEL_ACCESS_TOKEN" != duffel_test_* ]]; then
  echo "A Duffel test token is required. Update the saved token with ./save-demo-keys.command."
  exit 1
fi
if [[ -z "${DEEPSEEK_API_KEY:-}" ]]; then
  DEEPSEEK_API_KEY=$(read_demo_key dev.travelai.waypoint.deepseek)
fi
if [[ -z "${DEEPSEEK_API_KEY:-}" ]]; then
  read -rs "DEEPSEEK_API_KEY?DeepSeek API key (hidden): "
  echo
fi
if [[ -z "$DEEPSEEK_API_KEY" ]]; then
  echo "A DeepSeek API key is required for planning chat."
  exit 1
fi
if ! DEEPSEEK_API_KEY="$DEEPSEEK_API_KEY" .venv/bin/python -c 'import os, sys; key = os.environ["DEEPSEEK_API_KEY"]; sys.exit(not key.isascii() or any(c.isspace() for c in key))'; then
  echo "The DeepSeek API key contains an invalid character or space."
  echo "If the key is saved in Keychain, update it with ./save-demo-keys.command."
  exit 1
fi

mkdir -p instance
export DUFFEL_ACCESS_TOKEN DEEPSEEK_API_KEY
export FLIGHT_PROVIDER=duffel ORIGIN_RESOLUTION_PROVIDER=duffel
export ORIGIN_LOCATION_DB_PATH="$PWD/instance/locations.sqlite3"
export EXTRACTION_PROVIDER=deepseek

echo "Starting Waypoint at $DEMO_URL"
.venv/bin/python -m uvicorn travel_ai.main:app --app-dir src --host 127.0.0.1 --port "$DEMO_PORT" &
server_pid=$!

for attempt in {1..300}; do
  if curl --silent --fail --max-time 1 "$DEMO_URL" > /dev/null; then
    open "$DEMO_URL"
    echo "Keep this Terminal window open while using the demo."
    wait "$server_pid"
    exit $?
  fi
  if ! kill -0 "$server_pid" 2>/dev/null; then
    echo "The demo server stopped before it was ready."
    wait "$server_pid"
    exit $?
  fi
  sleep 0.2
done

echo "The demo server did not become ready. Check the messages above."
kill "$server_pid" 2>/dev/null
wait "$server_pid" 2>/dev/null
exit 1
