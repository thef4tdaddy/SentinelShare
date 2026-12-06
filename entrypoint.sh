#!/bin/bash
set -e

echo "Starting SentinelShare..."

# Run database migrations
echo "Running database migrations..."
alembic upgrade head
export SENTINEL_MIGRATED=1

# Start the application
echo "Starting Uvicorn server..."
exec uvicorn backend.main:app --host 0.0.0.0 --port "${PORT:-8000}"
