#!/bin/sh
# Applies pending database migrations before the process starts (#122), so a
# container (the API, or the Celery worker, which overrides the command below)
# never runs against a schema the code doesn't expect. Exits non-zero (and the
# container never starts) if migrations fail, rather than running against a
# stale/partial schema.
set -e

alembic upgrade head

if [ "$#" -eq 0 ]; then
    exec uvicorn app.main:app --host 0.0.0.0 --port 8000
else
    exec "$@"
fi
