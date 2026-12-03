#!/bin/bash
set -e

# ---------------------------------------------------------------------------
# Activate the Oryx-created virtual environment if the current Python doesn't
# already have the application dependencies (e.g. Docker /opt/venv or Azure
# App Service's pre-activated /tmp/*/antenv is kept as-is).
# ---------------------------------------------------------------------------
_has_app_deps() {
    command -v python3 &>/dev/null && python3 -c "import fastapi, uvicorn" &>/dev/null
}

if _has_app_deps; then
    echo "Using pre-activated Python environment: $(command -v python3)"
else
    for _VENV_DIR in \
        "${VIRTUAL_ENV:-}" \
        "${ORYX_VENV_PATH:-}" \
        "/home/site/wwwroot/antenv" \
        "$(pwd)/antenv" \
        "/antenv" \
        "/opt/venv" \
        /tmp/*/antenv \
        "/home/site/wwwroot/.venv" \
        "$(pwd)/.venv"; do
        if [ -n "$_VENV_DIR" ] && [ -f "$_VENV_DIR/bin/activate" ]; then
            echo "Activating virtual environment: $_VENV_DIR"
            # shellcheck source=/dev/null
            source "$_VENV_DIR/bin/activate"
            if _has_app_deps; then
                break
            fi
        fi
    done
fi

if [ -n "${PYTHONPATH:-}" ]; then
    export PYTHONPATH="${PYTHONPATH}:$(pwd)/backend:$(pwd)"
else
    export PYTHONPATH="$(pwd)/backend:$(pwd)"
fi

if command -v python3 &>/dev/null; then
    PY_BIN=python3
elif command -v python &>/dev/null; then
    PY_BIN=python
else
    echo "Python binary not found!"
    exit 1
fi

if [ -z "${APP_COMMIT_SHA:-}" ] && [ -f "$(pwd)/.commit_sha" ]; then
    _COMMIT_SHA_FROM_FILE=$(tr -d '[:space:]' < "$(pwd)/.commit_sha" 2>/dev/null || true)
    if [ -n "$_COMMIT_SHA_FROM_FILE" ]; then
        export APP_COMMIT_SHA="$_COMMIT_SHA_FROM_FILE"
    fi
fi

echo "Runtime Python: $(command -v "$PY_BIN") ($($PY_BIN --version 2>&1 || true)) | venv=${VIRTUAL_ENV:-none} | commit=${APP_COMMIT_SHA:-unknown} | cwd=$(pwd)"

if [ -z "${RERANKER_MODEL_PATH:-}" ] && [ -f "$(pwd)/model_cache/reranker/config.json" ]; then
    export RERANKER_MODEL_PATH="$(pwd)/model_cache/reranker"
fi
if [ -n "${RERANKER_MODEL_PATH:-}" ] && [ -f "${RERANKER_MODEL_PATH}/config.json" ]; then
    export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"
    export TRANSFORMERS_OFFLINE="${TRANSFORMERS_OFFLINE:-1}"
fi
export HF_HUB_DISABLE_TELEMETRY="${HF_HUB_DISABLE_TELEMETRY:-1}"

echo "Starting AI-Powered Software Development Platform..."

# Locate alembic.ini (check backend/alembic.ini first, then ./alembic.ini)
ALEMBIC_CONFIG="backend/alembic.ini"
if [ ! -f "$ALEMBIC_CONFIG" ] && [ -f "alembic.ini" ]; then
    ALEMBIC_CONFIG="alembic.ini"
fi

ROLE="${SERVICE_ROLE:-${1:-api}}"

if [ "$ROLE" = "migrate" ]; then
    echo "Running release database migrations once per release using $ALEMBIC_CONFIG (T9.2)..."
    exec $PY_BIN -m app.core.migration_lock "$ALEMBIC_CONFIG"
fi

if [ "$ROLE" = "worker" ] || [ "$ROLE" = "sync_worker" ]; then
    echo "Starting standalone background sync worker process..."
    exec $PY_BIN -m app.workers.sync_worker
fi

if [ "$ROLE" = "sync_worker_web" ]; then
    exec $PY_BIN -m uvicorn app.workers.sync_worker:worker_app \
        --host 0.0.0.0 --port "${WEBSITES_PORT:-${PORT:-8000}}"
fi

if [ "$ROLE" = "investigation_worker" ]; then
    echo "Starting standalone background investigation worker process..."
    exec $PY_BIN -m uvicorn app.workers.investigation_worker:worker_app \
        --host 0.0.0.0 --port "${WEBSITES_PORT:-${PORT:-8000}}"
fi

if [ "$ROLE" = "background_web" ]; then
    echo "Starting combined sync and investigation background worker process..."
    exec $PY_BIN -m uvicorn app.workers.background_app:worker_app \
        --host 0.0.0.0 --port "${WEBSITES_PORT:-${PORT:-8000}}"
fi

if [ "$ROLE" = "workflow_worker" ]; then
    echo "Starting standalone background workflow worker process..."
    exec $PY_BIN -m app.workers.workflow_worker
fi

if [ "$ROLE" = "webhook_worker" ]; then
    echo "Starting standalone background webhook worker process..."
    exec $PY_BIN -m app.workers.webhook_worker
fi

if [ "$ROLE" = "runner" ]; then
    echo "Starting isolated sandbox runner daemon..."
    exec $PY_BIN -m runner.main
fi

# Run alembic migrations if database is configured (Supabase / Azure Postgres / local Postgres)
if [ -n "$DATABASE_URL" ] && [[ "$DATABASE_URL" == *"postgres"* ]] && [ "${RUN_MIGRATIONS_ON_STARTUP:-true}" != "false" ]; then
    echo "Applying database migrations using $ALEMBIC_CONFIG with advisory lock..."
    ENV_LOWER=$(echo "${APP_ENV:-development}" | tr '[:upper:]' '[:lower:]')
    if [ "$ENV_LOWER" = "production" ] || [ "$ENV_LOWER" = "prod" ]; then
        $PY_BIN -m app.core.migration_lock "$ALEMBIC_CONFIG"
    else
        $PY_BIN -m app.core.migration_lock "$ALEMBIC_CONFIG" || echo "Database migration notice: Continuing local startup."
    fi
fi

# Prefer Azure's explicit WEBSITES_PORT when provided, then PORT (Dockerfile default 8000)
PORT_TO_USE="${WEBSITES_PORT:-${PORT:-8000}}"
GRACEFUL_TIMEOUT="${UVICORN_GRACEFUL_TIMEOUT:-15}"
# Must exceed the Azure front-end / Vercel proxy idle reuse window to avoid reconnects and 502s.
KEEP_ALIVE="${UVICORN_KEEP_ALIVE:-75}"

ENV_LOWER=$(echo "${APP_ENV:-development}" | tr '[:upper:]' '[:lower:]')
# Default to 1 Uvicorn worker to stay within Azure App Service B1/B2 memory and DB pool limits.
# Opt into multi-worker mode explicitly by setting UVICORN_WORKERS=2+ on larger SKUs.
WORKERS="${UVICORN_WORKERS:-1}"
WORKER_ARGS=()
if [ "$WORKERS" -gt 1 ] 2>/dev/null; then
    WORKER_ARGS=(--workers "$WORKERS")
fi

PROXY_ARGS=()
TRUST_PROXY_LOWER=$(echo "${TRUST_PROXY_HEADERS:-false}" | tr '[:upper:]' '[:lower:]')
if [ "$TRUST_PROXY_LOWER" = "true" ] || [ "$TRUST_PROXY_LOWER" = "1" ] || [ "$TRUST_PROXY_LOWER" = "yes" ]; then
    DEFAULT_IPS="*"
    if [ "$ENV_LOWER" = "production" ] || [ "$ENV_LOWER" = "prod" ]; then
        DEFAULT_IPS="127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
    fi
    FORWARDED_IPS="${FORWARDED_ALLOW_IPS:-$DEFAULT_IPS}"
    PROXY_ARGS=(--proxy-headers --forwarded-allow-ips="$FORWARDED_IPS")
    echo "Starting Uvicorn server on port $PORT_TO_USE (workers=$WORKERS, trusted proxy headers enabled: $FORWARDED_IPS)..."
else
    echo "Starting Uvicorn server on port $PORT_TO_USE (workers=$WORKERS)..."
fi

exec $PY_BIN -m uvicorn main:app \
    --host 0.0.0.0 \
    --port "$PORT_TO_USE" \
    --timeout-graceful-shutdown "$GRACEFUL_TIMEOUT" \
    --timeout-keep-alive "$KEEP_ALIVE" \
    "${WORKER_ARGS[@]}" \
    "${PROXY_ARGS[@]}"
