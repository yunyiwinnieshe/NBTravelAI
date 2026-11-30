#!/bin/zsh

cd "$(dirname "$0")" || exit 1

DEMO_URL="http://127.0.0.1:8000/demo/"

if curl --silent --fail --max-time 2 "$DEMO_URL" > /dev/null; then
  if curl --silent --fail --max-time 2 "http://127.0.0.1:8000/demo-config" | grep -q '"ready":true'; then
    open "$DEMO_URL"
    echo "The Duffel demo is already running at $DEMO_URL"
    exit 0
  fi
  echo "Port 8000 is running a server without Duffel demo mode. Stop it and try again."
  exit 1
fi

if [[ -z "${DUFFEL_ACCESS_TOKEN:-}" ]]; then
  read -rs "DUFFEL_ACCESS_TOKEN?Duffel test token (hidden): "
  echo
fi
if [[ "$DUFFEL_ACCESS_TOKEN" != duffel_test_* ]]; then
  echo "A Duffel test token is required."
  exit 1
fi
if [[ -z "${DEEPSEEK_API_KEY:-}" ]]; then
  read -rs "DEEPSEEK_API_KEY?DeepSeek API key (hidden): "
  echo
fi
if [[ -z "$DEEPSEEK_API_KEY" ]]; then
  echo "A DeepSeek API key is required for planning chat."
  exit 1
fi

mkdir -p instance
export DUFFEL_ACCESS_TOKEN DEEPSEEK_API_KEY
export FLIGHT_PROVIDER=duffel ORIGIN_RESOLUTION_PROVIDER=duffel
export ORIGIN_LOCATION_DB_PATH="$PWD/instance/locations.sqlite3"
export EXTRACTION_PROVIDER=deepseek

echo "Starting Waypoint at $DEMO_URL"
.venv/bin/python -m uvicorn travel_ai.main:app --host 127.0.0.1 --port 8000 &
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
