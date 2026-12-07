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
        #   "all"  (default) the Gradio app, as before
        #   "ui"             the Gradio app only
        #   "api"            the knowledge-base API only (`python -m ktem.api`),
        #                    for a deployment that serves applications and not
        #                    people. GROVE_API_PORT/GROVE_API_HOST apply.
        # Anything other than "api" keeps the historical behaviour, so an
        # existing deployment is unaffected by this setting's absence.
        case "${GROVE_SERVE:-all}" in
            api)
                echo "GROVE_SERVE=api. Launching the knowledge-base API only..."
                exec .venv/bin/python -m ktem.api
                ;;
            all | ui)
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
