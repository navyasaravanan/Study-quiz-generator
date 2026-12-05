#!/usr/bin/env bash
# Starts the A2A specialist (own process), the API and the Streamlit UI. Ctrl+C stops all.
set -e
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "Create .env from .env.example first"; exit 1; }
set -a; . ./.env; set +a
python -m app.a2a_server &            A2A=$!
uvicorn app.api:app --host "${API_HOST:-127.0.0.1}" --port "${API_PORT:-8000}" &  API=$!
trap 'kill $A2A $API 2>/dev/null' EXIT
sleep 2
streamlit run ui/streamlit_app.py
