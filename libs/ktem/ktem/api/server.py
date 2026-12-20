"""The endpoints of the Grove contract, as a standalone ASGI app.

Why a separate app instead of routes on the Gradio app (``sso_app.py``): the API
is a machine-to-machine surface with its own authentication, its own error shape
and its own versioning. Mounting it next to the chat UI would tie its auth and
its failure modes to the UI's session handling, and the contract is explicit that
a bearer token is not a user session. ``launch.sh`` therefore runs this app as a
second process when ``GROVE_SERVE=api``.

Request bodies are validated against :mod:`ktem.api.schema` and not by FastAPI
models, so a malformed request answers the contract's ``400 invalid_request``
with the offending field in ``details`` rather than FastAPI's ``422`` -- the
contract has one error shape and this app produces only that one.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from .config import GroveApiSettings, GroveConfigError
from .errors import GroveError, error_response, new_request_id
from .schema import FieldProblem, validate_payload
from .service import (
    ASYNC_RETRY_AFTER,
    Identity,
    KnowledgeBaseService,
    authorize,
    require_role,
    require_unscoped_admin,
    validate_response,
)

__all__ = ["create_app"]

logger = logging.getLogger(__name__)

#: Endpoints that do not require the bearer token.
#: Paths served without a token. `/health` is a liveness probe that a
#: supervisor or load balancer has to reach unauthenticated; the spec and its
#: UIs are public because they describe the contract and carry no data -- they
#: are already published in the repository, so gating them only stops a client
#: developer from exploring the API. Data endpoints stay behind the token.
PUBLIC_PATHS = frozenset(
    {
        "/health",
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    }
)

#: Request bodies are capped before parsing: the largest legal body is a search
#: request with a 2000-char query, so 64 KiB is generous and still bounded.
MAX_REQUEST_BYTES = 64 * 1024

DESCRIPTOR_CACHE_CONTROL = "private, must-revalidate"


def contract_path() -> Path:
    """Location of the authored contract file.

    In the image it sits at ``/app/grove-openapi.yaml`` (the repository root is
    copied to ``/app``). ``GROVE_CONTRACT_PATH`` overrides it for a deployment
    that ships the file somewhere else or does not ship it at all -- in which
    case ``GET /openapi.json`` answers 404 and points at the repository.
    """
    override = os.environ.get("GROVE_CONTRACT_PATH", "").strip()
    if override:
        return Path(override)
    return Path("/app/grove-openapi.yaml")


def _error_from(exc: GroveError, request_id: str) -> JSONResponse:
    return error_response(exc, request_id)


def _invalid_request(problems: list, label: str) -> GroveError:
    """The contract's 400, with the first problem and the full list in details."""
    first = problems[0]
    return GroveError(
        "invalid_request",
        f"{label}: {first}",
        details={
            "problems": [str(problem) for problem in problems],
            "field": first.path,
        },
    )


def create_app(
    settings: GroveApiSettings | None = None,
    service: KnowledgeBaseService | None = None,
    validate_responses: bool | None = None,
) -> FastAPI:
    """Build the API app for one deployment.

    ``service`` is injectable so tests can drive every endpoint without a real
    Qdrant, FalkorDB or model: the HTTP layer is what these routes own, and the
    store reads are the service's.
    """
    settings = settings or GroveApiSettings.from_env()
    service = service or KnowledgeBaseService(settings)
    check_responses = (
        settings.validate_responses
        if validate_responses is None
        else validate_responses
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """Run the in-process KB lifecycle worker while the app is serving.

        Only a real server run (uvicorn, ``python -m ktem.api``) enters the
        lifespan; a bare ``TestClient(app)`` never starts the thread. Tests that
        drive the queue synchronously call ``service.worker.run_once()`` with an
        injected runner instead.
        """
        worker = getattr(service, "worker", None)
        if settings.kb_worker_enabled and worker is not None:
            worker.start()
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()

    app = FastAPI(
        title="Grove Knowledge Base Service API",
        version=settings.service_version,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.service = service

    def respond(schema_name: str, payload: dict[str, Any], label: str) -> JSONResponse:
        """Serialise one response body, validated against the contract."""
        if check_responses:
            validate_response(schema_name, payload, label)
        return JSONResponse(content=payload)

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Callable) -> Response:
        """Bearer authentication, plus the contract's single error shape.

        Every error leaving this app -- including an unhandled one -- is an
        ``ErrorEnvelope``, so a caller never has to parse two shapes. The
        presented token is resolved to an :class:`Identity` once per request
        and stored on ``request.state``; route handlers check scope and role
        against it in the contract's order.
        """
        request_id = new_request_id()
        request.state.request_id = request_id
        try:
            if request.url.path not in PUBLIC_PATHS:
                request.state.identity = service.authenticate(
                    _bearer_token(request.headers.get("authorization"))
                )
            response = await call_next(request)
        except GroveError as exc:
            return _error_from(exc, request_id)
        except Exception as exc:  # noqa: BLE001 - the contract has no other shape
            logger.exception(
                "unhandled error on %s %s", request.method, request.url.path
            )
            return _error_from(
                GroveError("internal", f"{type(exc).__name__}: {exc}"), request_id
            )
        response.headers["X-Request-Id"] = request_id
        return response

    @app.get("/health")
    def get_health() -> JSONResponse:
        try:
            body, status = service.health()
        except GroveError as exc:
            body = {
                "status": "error",
                "version": settings.service_version,
                "checks": {"service": "error"},
            }
            logger.error("health check failed: %s", exc.message)
            return JSONResponse(status_code=503, content=body)
        if check_responses:
            validate_response("HealthStatus", body, "GET /health")
        return JSONResponse(status_code=status, content=body)

    @app.get("/kbs")
    def list_knowledge_bases(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = Query(default=None),
        state: str | None = Query(default=None),
    ) -> JSONResponse:
        identity = _identity(request)
        require_role(identity, "reader")
        body = service.list_kbs(
            limit=limit, cursor=cursor, state=state, identity=identity
        )
        return respond("KbList", body, "GET /kbs")

    @app.get("/kbs/{kb_id}")
    def get_knowledge_base(
        kb_id: str,
        request: Request,
        if_none_match: str | None = Header(default=None),
    ) -> Response:
        identity = _identity(request)
        authorize(identity, kb_id=kb_id, minimum_role="reader")
        descriptor = service.descriptor(kb_id, identity=identity)
        headers = {
            "ETag": descriptor.etag,
            "Cache-Control": DESCRIPTOR_CACHE_CONTROL,
        }
        if if_none_match and _etag_matches(if_none_match, descriptor.etag):
            # 304 carries no body: the whole point of the validator.
            return Response(status_code=304, headers=headers)
        if check_responses:
            validate_response("KbDescriptor", descriptor.body, f"GET /kbs/{kb_id}")
        return JSONResponse(content=descriptor.body, headers=headers)

    @app.post("/kbs")
    async def create_knowledge_base(request: Request) -> JSONResponse:
        identity = _identity(request)
        require_unscoped_admin(identity)
        body = await _json_body(request)
        _require_schema("CreateKbRequest", body, "create kb request")
        descriptor = service.create_kb(body, identity=identity)
        response = respond("KbDescriptor", descriptor.body, "POST /kbs")
        response.status_code = 201
        response.headers["Location"] = f"/kbs/{descriptor.kb_id}"
        response.headers["Retry-After"] = str(ASYNC_RETRY_AFTER)
        return response

    @app.patch("/kbs/{kb_id}")
    async def update_knowledge_base(kb_id: str, request: Request) -> JSONResponse:
        identity = _identity(request)
        authorize(identity, kb_id=kb_id, minimum_role="admin")
        body = await _json_body(request)
        _require_schema("UpdateKbRequest", body, "update kb request")
        descriptor = service.update_kb(kb_id, body, identity=identity)
        response = respond("KbDescriptor", descriptor.body, f"PATCH /kbs/{kb_id}")
        response.headers["ETag"] = descriptor.etag
        return response

    @app.delete("/kbs/{kb_id}")
    def delete_knowledge_base(kb_id: str, request: Request) -> JSONResponse:
        identity = _identity(request)
        authorize(identity, kb_id=kb_id, minimum_role="admin")
        payload = service.delete_kb(kb_id, identity=identity)
        response = respond("KbDeletion", payload, f"DELETE /kbs/{kb_id}")
        response.status_code = 202
        response.headers["Location"] = f"/kbs/{kb_id}"
        response.headers["Retry-After"] = str(ASYNC_RETRY_AFTER)
        return response

    @app.post("/kbs/{kb_id}/search")
    async def search_knowledge_base(kb_id: str, request: Request) -> JSONResponse:
        identity = _identity(request)
        authorize(identity, kb_id=kb_id, minimum_role="reader")
        body = await _json_body(request)
        _require_schema("SearchRequest", body, "search request")
        payload = service.search(kb_id, body, identity=identity)
        return respond("SearchResponse", payload, f"POST /kbs/{kb_id}/search")

    @app.post("/kbs/{kb_id}/chat")
    async def chat_with_knowledge_base(kb_id: str, request: Request) -> JSONResponse:
        identity = _identity(request)
        authorize(identity, kb_id=kb_id, minimum_role="reader")
        body = await _json_body(request)
        _require_schema("ChatRequest", body, "chat request")
        payload = service.chat(kb_id, body, identity=identity)
        return respond("ChatResponse", payload, f"POST /kbs/{kb_id}/chat")

    @app.get("/kbs/{kb_id}/ontology/versions")
    def list_ontology_versions(
        kb_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = Query(default=None),
    ) -> JSONResponse:
        identity = _identity(request)
        authorize(identity, kb_id=kb_id, minimum_role="reader")
        body = service.ontology_versions(
            kb_id, limit=limit, cursor=cursor, identity=identity
        )
        return respond(
            "OntologyVersionList", body, f"GET /kbs/{kb_id}/ontology/versions"
        )

    @app.get("/kbs/{kb_id}/ontology/versions/{version_id}")
    def get_ontology_version(
        kb_id: str,
        version_id: str,
        request: Request,
        format: str = "turtle",
    ) -> Response:
        identity = _identity(request)
        authorize(identity, kb_id=kb_id, minimum_role="reader")
        media_type, body = service.ontology_version(
            kb_id, version_id, format, identity=identity
        )
        return Response(
            content=body,
            media_type=media_type,
            headers={
                "ETag": service.ontology_etag(kb_id, identity=identity),
                "Cache-Control": DESCRIPTOR_CACHE_CONTROL,
            },
        )

    # --- auth -----------------------------------------------------------

    @app.get("/auth/whoami")
    def get_whoami(request: Request) -> JSONResponse:
        identity = _identity(request)
        require_role(identity, "reader")
        return respond("WhoAmI", service.whoami(identity), "GET /auth/whoami")

    @app.post("/auth/tokens")
    async def create_token(request: Request) -> JSONResponse:
        identity = _identity(request)
        require_unscoped_admin(identity)
        body = await _json_body(request)
        _require_schema("CreateTokenRequest", body, "create token request")
        payload = service.create_token(identity, body)
        response = respond("TokenIssued", payload, "POST /auth/tokens")
        response.status_code = 201
        return response

    @app.get("/auth/tokens")
    def list_tokens(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = Query(default=None),
    ) -> JSONResponse:
        identity = _identity(request)
        require_unscoped_admin(identity)
        body = service.list_tokens(identity, limit=limit, cursor=cursor)
        return respond("TokenList", body, "GET /auth/tokens")

    @app.delete("/auth/tokens/{token_id}")
    def revoke_token(token_id: str, request: Request) -> Response:
        identity = _identity(request)
        require_unscoped_admin(identity)
        service.revoke_token(identity, token_id)
        return Response(status_code=204)

    @app.get("/openapi.json", include_in_schema=False)
    def get_contract() -> Response:
        """Serve the authored contract verbatim.

        FastAPI's generated spec is disabled on purpose: ``grove-openapi.yaml`` in
        the repository is the source of truth, and ``scripts/check_grove_api_schema.py``
        compares the implementation against it. Generating a second document from
        the route signatures would give two specs that can disagree, and a client
        author would have no way to tell which one the service actually honours.

        So this returns the authored file itself. What a caller downloads is
        exactly what was reviewed and what the comparison gate checks.
        """
        import yaml

        path = contract_path()
        if not path.is_file():
            raise GroveError(
                "not_found",
                "the contract file is not present in this deployment "
                f"({path}); take grove-openapi.yaml from the repository instead",
            )
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:  # noqa: BLE001 - reported, not raised
            raise GroveError(
                "internal", f"the contract file could not be read: {exc}"
            ) from exc
        return JSONResponse(content=document)

    @app.get("/docs", include_in_schema=False)
    def get_docs() -> HTMLResponse:
        """Swagger UI over the authored contract.

        The UI assets come from a CDN, so this page needs a browser with internet
        access. Importing ``/openapi.json`` into Postman or Insomnia works without
        it.
        """
        css = "https://unpkg.com/swagger-ui-dist@5/swagger-ui.css"
        bundle = "https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"
        return HTMLResponse(
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>Grove API</title>"
            f"<link rel='stylesheet' href='{css}'>"
            "</head><body><div id='ui'></div>"
            f"<script src='{bundle}'></script>"
            "<script>SwaggerUIBundle({url:'/openapi.json',dom_id:'#ui'});</script>"
            "</body></html>"
        )

    return app


def _bearer_token(authorization: str | None) -> str:
    """The presented token from ``Authorization: Bearer ...``, or 401."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise GroveError(
            "unauthorized",
            "missing or invalid bearer token; send " "Authorization: Bearer <token>",
        )
    return authorization.split(" ", 1)[1].strip()


def _identity(request: Request) -> Identity:
    """The authenticated identity stored by the middleware."""
    identity = getattr(request.state, "identity", None)
    if not isinstance(identity, Identity):
        raise GroveError(
            "unauthorized",
            "missing or invalid bearer token; send " "Authorization: Bearer <token>",
        )
    return identity


async def _json_body(request: Request) -> dict[str, Any]:
    """The request body as a JSON object, with the contract's 400 on failure."""
    raw = await request.body()
    if len(raw) > MAX_REQUEST_BYTES:
        raise GroveError(
            "invalid_request",
            f"request body is {len(raw)} bytes, the limit is {MAX_REQUEST_BYTES}",
        )
    if not raw:
        raise GroveError("invalid_request", "request body is required")
    import json

    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise GroveError(
            "invalid_request", f"request body is not valid JSON: {exc}"
        ) from exc
    if not isinstance(body, dict):
        raise GroveError("invalid_request", "request body must be a JSON object")
    return body


def _require_schema(schema_name: str, body: dict[str, Any], label: str) -> None:
    problems = validate_payload(schema_name, body)
    if problems:
        # ``validate_payload`` prefixes every path with the schema name; the
        # contract's ``details.field`` names the request field itself.
        prefix = f"{schema_name}."
        relative = [
            FieldProblem(
                problem.path[len(prefix) :]
                if problem.path.startswith(prefix)
                else problem.path,
                problem.message,
            )
            for problem in problems
        ]
        raise _invalid_request(relative, label)


def _etag_matches(if_none_match: str, etag: str) -> bool:
    """``If-None-Match`` comparison, including ``*`` and a list of validators."""
    candidates = [item.strip() for item in if_none_match.split(",")]
    for candidate in candidates:
        if candidate == "*":
            return True
        # A validator may be sent weak-prefixed or not; the value after W/ is
        # what identifies the representation.
        if candidate == etag or _unweak(candidate) == _unweak(etag):
            return True
    return False


def _unweak(validator: str) -> str:
    return validator[2:] if validator.startswith("W/") else validator


def run(settings: GroveApiSettings | None = None) -> int:
    """Validate the deployment and serve until interrupted (``python -m``)."""
    import uvicorn

    settings = settings or GroveApiSettings.from_env()
    try:
        settings.validate_for_serve()
    except GroveConfigError as exc:
        print(f"grove api: {exc}", flush=True)
        return 2
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logger.info(
        "Grove API on http://%s:%s  scope=%s  qdrant=%s  falkordb=%s:%s  "
        "embedding=%s/%s  chat=%s",
        settings.api_host,
        settings.api_port,
        list(settings.kb_scope) or "all",
        settings.qdrant_url or "<unset>",
        settings.graph_host or "<unset>",
        settings.graph_port,
        settings.embedding_provider,
        settings.embedding_model or "<unset>",
        "configured" if settings.chat_configured else "disabled",
    )
    uvicorn.run(
        create_app(settings),
        host=settings.api_host,
        port=settings.api_port,
        log_level="warning",
    )
    return 0
