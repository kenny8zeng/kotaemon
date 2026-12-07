#!/bin/bash

if [ -z "$GRADIO_SERVER_NAME" ]; then
    export GRADIO_SERVER_NAME="0.0.0.0"
fi
if [ -z "$GRADIO_SERVER_PORT" ]; then
    export GRADIO_SERVER_PORT="7860"
fi

# KH_DEMO_MODE is set to true
if [ "$KH_DEMO_MODE" = "true" ]; then
    echo "KH_DEMO_MODE is true. Launching in demo mode..."
    # Command to launch in demo mode
    GR_FILE_ROOT_PATH="/app" KH_FEATURE_USER_MANAGEMENT=false USE_LIGHTRAG=false .venv/bin/uvicorn sso_app_demo:app --host "$GRADIO_SERVER_NAME" --port "$GRADIO_SERVER_PORT"
else
    if [ "$KH_SSO_ENABLED" = "true" ]; then
        echo "KH_SSO_ENABLED is true. Launching in SSO mode..."
        GR_FILE_ROOT_PATH="/app" KH_SSO_ENABLED=true .venv/bin/uvicorn sso_app:app --host "$GRADIO_SERVER_NAME" --port "$GRADIO_SERVER_PORT"
    else
        # GROVE_SERVE selects what this container runs (see README.grove.md):
        #   "all"  (default) both surfaces: the Gradio app for people and the
        #                    knowledge-base API for applications
        #   "ui"             the Gradio app only
        #   "api"            the knowledge-base API only (`python -m ktem.api`),
        #                    for a deployment that serves applications and not
        #                    people. GROVE_API_PORT/GROVE_API_HOST apply.
        #
        # "all" used to launch only the Gradio app, so the name promised more
        # than it did: an operator who set it expecting both got no API and no
        # error. It now really runs both, with the API in the background and the
        # UI in the foreground so the container's lifecycle follows the UI.
        case "${GROVE_SERVE:-all}" in
            api)
                echo "GROVE_SERVE=api. Launching the knowledge-base API only..."
                exec .venv/bin/python -m ktem.api
                ;;
            all)
                echo "GROVE_SERVE=all. Launching the API in the background and the UI in the foreground..."
                # Only start the API when a token is configured. Without one the
                # API refuses to start (by design), and a deployment that does
                # not want the API should not get a startup error in its logs
                # for a surface it never asked for.
                if [ -n "${GROVE_API_KEY:-}" ]; then
                    .venv/bin/python -m ktem.api &
                    API_PID=$!
                    # Kill the background API when this shell goes away, or it
                    # outlives the container as an orphan.
                    trap 'kill "$API_PID" 2>/dev/null' EXIT INT TERM
                else
                    echo "GROVE_API_KEY is empty: starting the UI only (set it to also serve the API)."
                fi
                ollama serve &
                .venv/bin/python app.py
                ;;
            ui)
                ollama serve &
                .venv/bin/python app.py
                ;;
            *)
                echo "GROVE_SERVE=${GROVE_SERVE}: expected 'all', 'ui' or 'api'" >&2
                exit 2
                ;;
        esac
    fi
fi
