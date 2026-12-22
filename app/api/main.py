
import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Gauge, generate_latest
from qstash import Receiver
from qstash.errors import SignatureError
from redis import Redis
from rq import Queue
from rq.command import send_stop_job_command
from rq.job import JobStatus
from starlette.responses import Response

import app.core.auth as auth_module
from app.core.auth import ROLE_PERMISSIONS, Principal, authenticate_api_key
from app.core.config import get_settings
from app.core.gateway_credentials import GatewayCredentialError, GatewayCredentialVault
from app.core.llm_gateway_context import (
    reset_llm_gateway_token,
    set_llm_gateway_token,
)
from app.core.logging import configure_logging
from app.core.rate_limit import RateLimitBackendUnavailable, check_request_limits
from app.core.telemetry import configure_telemetry
from app.integrations.llm import LLMProvider
from app.models.schemas import (
    ApprovalRequest,
    ApprovalResponse,
    HealthResponse,
    MetricResponse,
    RunEventListResponse,
    RunListResponse,
    RunRequest,
    WorkflowResult,
)
from app.storage.repository import Repository
from app.workers.embedded import EmbeddedRQWorker
from app.workers.jobs import execute_run, record_rq_job_failure, record_rq_job_stopped

settings = get_settings()
configure_logging(settings.log_level)

logger = logging.getLogger(__name__)
repo = Repository(settings)
embedded_rq_worker: EmbeddedRQWorker | None = None

PROM_METRICS = {
    name: Gauge(name, f"{name.replace('_', ' ')}")
    for name in (
        "workflow_runs_total",
        "workflow_runs_completed",
        "workflow_runs_failed",
        "workflow_runs_queued",
        "workflow_runs_running",
        "workflow_approvals_total",
        "workflow_approvals_approved",
        "workflow_approvals_pending",
    )
}

app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "AI automation control plane with asynchronous execution, "
        "role-based authorization, human approval and observability."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in settings.cors_origins.split(",")
        if origin.strip()
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=[
        "Content-Type",
        "X-API-Key",
        "X-Request-ID",
        "Idempotency-Key",
        "X-LLM-Gateway-Token",
    ],
)


def queue() -> Queue:
    connection = Redis.from_url(
        settings.redis_url,
        decode_responses=False,
        socket_connect_timeout=5,
        socket_timeout=15,
        health_check_interval=30,
    )
    return Queue(settings.queue_name, connection=connection)


class GatewaySessionLifetime(int):
    """Integer-compatible Gateway TTL carrying its verified opaque owner scope."""

    def __new__(cls, remaining_seconds: int, owner_scope: str):
        instance = int.__new__(cls, remaining_seconds)
        instance.owner_scope = owner_scope
        return instance


def verify_flowpilot_gateway_session(gateway_token: str) -> GatewaySessionLifetime:
    """Validate a Gateway bearer and require the FlowPilot project audience.

    Returns remaining Gateway-session lifetime in seconds. The token is sent
    only to the Gateway status endpoint and is never logged or persisted here.
    """
    gateway_base = (settings.llm_gateway_url or settings.llm_base_url).strip()
    if not gateway_base or any(char.isspace() for char in gateway_base):
        raise HTTPException(
            status_code=503,
            detail="Gateway BYOK is not configured on the workflow service.",
        )

    try:
        parsed_gateway = urlsplit(gateway_base)
        gateway_host = (parsed_gateway.hostname or "").rstrip(".").lower()
        gateway_port = parsed_gateway.port
    except ValueError:
        raise HTTPException(
            status_code=503,
            detail="The configured Gateway URL is invalid.",
        ) from None

    approved_hosts = {
        item.strip().rstrip(".").lower()
        for item in str(settings.llm_gateway_allowed_hosts or "").split(",")
        if item.strip()
    }
    try:
        gateway_ip = ipaddress.ip_address(gateway_host)
    except ValueError:
        gateway_ip = None
    if gateway_ip is not None and not gateway_ip.is_global:
        raise HTTPException(
            status_code=503,
            detail="The configured Gateway destination is not public.",
        )
    is_production = str(settings.app_env).strip().lower() in {"prod", "production"}
    local_development_host = gateway_host in {"localhost", "127.0.0.1", "::1"}
    valid_scheme = parsed_gateway.scheme == "https" or (
        not is_production
        and local_development_host
        and parsed_gateway.scheme == "http"
    )
    if (
        not valid_scheme
        or not gateway_host
        or (
            gateway_host not in approved_hosts
            and not (not is_production and local_development_host)
        )
        or (gateway_port not in (None, 443) and parsed_gateway.scheme == "https")
        or parsed_gateway.username is not None
        or parsed_gateway.password is not None
        or parsed_gateway.query
        or parsed_gateway.fragment
    ):
        raise HTTPException(
            status_code=503,
            detail="The configured Gateway host is not approved.",
        )

    endpoint = gateway_base.rstrip("/") + "/demo/session/status"
    try:
        with httpx.Client(
            timeout=8.0,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = client.get(
                endpoint,
                headers={"Authorization": f"Bearer {gateway_token}"},
            )
    except httpx.HTTPError:
        raise HTTPException(
            status_code=503,
            detail="Gateway session verification is temporarily unavailable.",
        ) from None

    if 300 <= response.status_code < 400:
        raise HTTPException(
            status_code=503,
            detail="Gateway session verification redirects are not allowed.",
        )
    if response.status_code in {401, 403}:
        raise HTTPException(
            status_code=401,
            detail="The Gateway session is invalid, expired, or revoked.",
        )
    if response.status_code != 200 or len(response.content) > 16 * 1024:
        raise HTTPException(
            status_code=503,
            detail="Gateway session verification returned an invalid response.",
        )

    try:
        session = response.json()
        active = session.get("active") is True
        correct_project = (
            session.get("project") == "flowpilot"
            and session.get("session_project") == "portfolio"
        )
        expires_at = int(session.get("expires_at"))
    except (AttributeError, TypeError, ValueError):
        raise HTTPException(
            status_code=502,
            detail="Gateway session verification returned an invalid session.",
        ) from None

    remaining_seconds = expires_at - int(time.time()) - 2
    if not active or not correct_project:
        raise HTTPException(
            status_code=403,
            detail="The Gateway session is not authorized for FlowPilot.",
        )
    if remaining_seconds < 60:
        raise HTTPException(
            status_code=401,
            detail="The Gateway session is expiring. Reopen the portfolio demo and retry.",
        )
    owner_scope = session.get("owner_scope")
    if (
        not isinstance(owner_scope, str)
        or len(owner_scope) != 64
        or any(char not in "0123456789abcdef" for char in owner_scope)
    ):
        # The Gateway is authoritative for identity. Do not silently derive a
        # substitute tenant from a bearer when its status contract is invalid:
        # that would split one workspace into a different owner and conceal a
        # cross-service contract regression.
        raise HTTPException(
            status_code=502,
            detail="Gateway session verification returned an invalid owner scope.",
        )
    return GatewaySessionLifetime(remaining_seconds, owner_scope)



def resolve_api_principal(
    permission: str,
    *,
    api_key: str | None,
    gateway_token: str | None,
) -> Principal:
    """Resolve a role-scoped API principal or a project-owned BYOK session."""
    token = (gateway_token or "").strip()
    if token:
        lifetime = verify_flowpilot_gateway_session(token)
        owner_scope = lifetime.owner_scope
        principal = Principal(
            subject="Verified FlowPilot workspace session",
            role="workspace_owner",
            permissions=ROLE_PERMISSIONS["workspace_owner"],
            owner_id=owner_scope,
        )
    else:
        principal = authenticate_api_key(api_key, auth_module.get_settings())

    if not principal.can(permission):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    return principal


def require_workspace_permission(permission: str):
    """Support both existing role keys and scoped Gateway sessions."""
    def dependency(
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
        gateway_token: str | None = Header(default=None, alias="X-LLM-Gateway-Token"),
    ) -> Principal:
        return resolve_api_principal(
            permission, api_key=x_api_key, gateway_token=gateway_token
        )
    return dependency


async def recover_pending_dispatches(limit: int = 10000) -> dict[str, int]:
    """Reconcile durable queued runs before workers start, without replaying terminal work."""
    if settings.inline_execution:
        return {"recovered": 0, "failed": 0, "skipped": 0}
    if not settings.qstash_workflow_enabled and not (
        settings.database_url.strip() or settings.redis_state_enabled
    ):
        return {"recovered": 0, "failed": 0, "skipped": 0}

    runs = await asyncio.to_thread(repo.list_dispatch_recovery_runs, limit)
    recovered = failed = skipped = 0
    for run in runs:
        run_status = run.get("status")
        if run_status not in {"queued", "running"}:
            continue
        run_id = str(run.get("run_id") or "")
        dispatch = await asyncio.to_thread(
            repo.get_qstash_dispatch if settings.qstash_workflow_enabled else repo.get_rq_dispatch,
            run_id,
        )

        # QStash owns delivery/visibility for its remote queue. Without a
        # verified remote delivery status, do not guess that a claimed run is
        # stale or replay it during API startup.
        if run_status == "running" and settings.qstash_workflow_enabled:
            skipped += 1
            continue

        if run_status == "running":
            job_id = dispatch.get("job_id") if isinstance(dispatch, dict) else None
            existing_job = queue().fetch_job(job_id) if isinstance(job_id, str) and job_id else None
            status_value = None
            if existing_job is not None:
                job_status = existing_job.get_status(refresh=True)
                status_value = str(getattr(job_status, "value", job_status)).lower()
            if status_value in {"queued", "started", "deferred", "scheduled"}:
                # The job may still start or be executing. Leave it alone.
                skipped += 1
                continue

            failure = {
                "run_id": run_id,
                "workflow": run.get("workflow", "unknown"),
                "status": "failed",
                "output": {
                    "error": "The worker's claimed execution outcome could not be confirmed after restart.",
                    "failure_code": (
                        "worker_job_missing_after_claim"
                        if existing_job is None
                        else "worker_result_unconfirmed"
                    ),
                    "recovery": (
                        "Review worker logs and audit events for possible side effects before creating a new run."
                    ),
                },
                "evidence": [],
                "duration_ms": 0,
                "created_at": datetime.now(UTC),
                "usage": None,
                "warnings": [
                    "A claimed RQ execution was not replayed because it may already have performed side effects."
                ],
            }
            if await asyncio.to_thread(repo.fail_run_if_active, failure):
                failed += 1
            else:
                skipped += 1
            continue

        envelope = dispatch.get("payload") if isinstance(dispatch, dict) else None
        generation = dispatch.get("generation") if isinstance(dispatch, dict) else None
        if not isinstance(envelope, dict) or not isinstance(generation, int) or generation < 1:
            failure = {
                "run_id": run_id,
                "workflow": run.get("workflow", "unknown"),
                "status": "failed",
                "output": {
                    "error": "Workflow dispatch metadata is missing after service restart.",
                    "failure_code": "dispatch_envelope_missing",
                    "recovery": "Submit the workflow again; no execution payload was durably recorded.",
                },
                "evidence": [],
                "duration_ms": 0,
                "created_at": datetime.now(UTC),
                "usage": None,
                "warnings": ["Queued run could not be recovered because its dispatch envelope was absent."],
            }
            if await asyncio.to_thread(repo.fail_run_if_active, failure):
                failed += 1
            else:
                skipped += 1
            continue

        if settings.qstash_workflow_enabled:
            if dispatch.get("message_id"):
                skipped += 1
                continue
            try:
                message_id = await _publish_qstash_message(envelope, run_id, generation)
                await asyncio.to_thread(repo.set_qstash_message_id, run_id, generation, message_id)
                recovered += 1
            except Exception:
                logger.exception("qstash_dispatch_recovery_failed run_id=%s generation=%s", run_id, generation)
                failure = {
                    "run_id": run_id,
                    "workflow": run.get("workflow", "unknown"),
                    "status": "failed",
                    "output": {
                        "error": "Workflow dispatch could not be recovered after service restart.",
                        "failure_code": "qstash_dispatch_recovery_failed",
                        "recovery": "Check QStash connectivity and submit the workflow again.",
                    },
                    "evidence": [],
                    "duration_ms": 0,
                    "created_at": datetime.now(UTC),
                    "usage": None,
                    "warnings": ["QStash recovery did not accept the persisted dispatch envelope."],
                }
                if await asyncio.to_thread(repo.fail_run_if_active, failure):
                    failed += 1
                else:
                    skipped += 1
            continue

        job_id = dispatch.get("job_id")
        existing_job = queue().fetch_job(job_id) if isinstance(job_id, str) and job_id else None
        if existing_job is not None:
            job_status = existing_job.get_status(refresh=True)
            status_value = str(getattr(job_status, "value", job_status)).lower()
            if status_value in {"queued", "started", "deferred", "scheduled"}:
                skipped += 1
                continue
            failure = {
                "run_id": run_id,
                "workflow": run.get("workflow", "unknown"),
                "status": "failed",
                "output": {
                    "error": "The queued worker job reached a terminal state before the run was recorded.",
                    "failure_code": "worker_job_terminal_before_run_update",
                    "recovery": "Review the worker failure and submit a new workflow.",
                },
                "evidence": [],
                "duration_ms": 0,
                "created_at": datetime.now(UTC),
                "usage": None,
                "warnings": ["Recovery did not replay a terminal RQ job because it may have produced side effects."],
            }
            if await asyncio.to_thread(repo.fail_run_if_active, failure):
                failed += 1
            else:
                skipped += 1
            continue

        try:
            _enqueue_rq_dispatch(envelope, generation)
            recovered += 1
        except Exception:
            logger.exception("rq_dispatch_recovery_failed run_id=%s generation=%s", run_id, generation)
            failure = {
                "run_id": run_id,
                "workflow": run.get("workflow", "unknown"),
                "status": "failed",
                "output": {
                    "error": "Workflow dispatch could not be recovered after service restart.",
                    "failure_code": "rq_dispatch_recovery_failed",
                    "recovery": "Check Redis and worker availability, then submit the workflow again.",
                },
                "evidence": [],
                "duration_ms": 0,
                "created_at": datetime.now(UTC),
                "usage": None,
                "warnings": ["RQ recovery could not enqueue the persisted dispatch envelope."],
            }
            if await asyncio.to_thread(repo.fail_run_if_active, failure):
                failed += 1
            else:
                skipped += 1

    if recovered or failed:
        logger.warning(
            "queued_dispatch_recovery_complete recovered=%s failed=%s skipped=%s",
            recovered,
            failed,
            skipped,
        )
    return {"recovered": recovered, "failed": failed, "skipped": skipped}


@app.on_event("startup")
async def startup() -> None:
    global embedded_rq_worker

    if settings.database_url.strip() or settings.redis_state_enabled:
        repo.init_db()
    else:
        logger.warning("database persistence disabled; using ephemeral in-memory state")

    LLMProvider(settings)
    await recover_pending_dispatches()

    # Fork the isolated worker before configuring the API process' telemetry
    # exporter threads. The child configures its own exporter after the fork.
    if settings.embedded_rq_worker_enabled:
        embedded_rq_worker = EmbeddedRQWorker(settings)
        embedded_rq_worker.start()

    configure_telemetry(settings)

    logger.info(
        "api_started version=%s state_store=%s embedded_rq_worker=%s",
        settings.app_version,
        "postgresql" if settings.database_url.strip() else (
            "redis" if settings.redis_state_enabled else "ephemeral-memory"
        ),
        bool(embedded_rq_worker),
    )


@app.on_event("shutdown")
def shutdown() -> None:
    global embedded_rq_worker
    if embedded_rq_worker is not None:
        embedded_rq_worker.stop()
        embedded_rq_worker = None


@app.middleware("http")
async def request_context(request: Request, call_next):
    candidate_request_id = request.headers.get("X-Request-ID", "").strip()
    request_id = (
        candidate_request_id
        if 8 <= len(candidate_request_id) <= 100
        and re.fullmatch(r"[A-Za-z0-9._-]+", candidate_request_id)
        else str(uuid.uuid4())
    )
    request.state.request_id = request_id

    is_write_api = (
        request.method in {"POST", "PUT", "PATCH", "DELETE"}
        and request.url.path.startswith("/api/v1/")
    )
    if is_write_api:
        client_ip = (
            request.client.host
            if request.client is not None
            else "unknown"
        )
        try:
            allowed, retry_after = await asyncio.to_thread(
                check_request_limits,
                client_ip=client_ip,
                api_key=request.headers.get("X-API-Key", ""),
                settings=settings,
            )
        except RateLimitBackendUnavailable:
            logger.error("write_rate_limit_backend_unavailable request_id=%s", request_id)
            return JSONResponse(
                status_code=503,
                content={"detail": "Write service is temporarily unavailable."},
                headers={"Retry-After": "5"},
            )
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "Write request limit reached. Retry later."},
                headers={"Retry-After": str(retry_after)},
            )

    content_length = request.headers.get("content-length")

    if content_length:
        try:
            if int(content_length) > settings.max_payload_bytes:
                return JSONResponse(
                    status_code=413,
                    content={"detail": "Request payload too large"},
                )
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"detail": "Invalid Content-Length header"},
            )

    context_token = set_llm_gateway_token(
        request.headers.get("X-LLM-Gateway-Token", "")
    )

    started = time.perf_counter()

    try:
        response = await call_next(request)
    finally:
        reset_llm_gateway_token(context_token)

    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"

    logger.info(
        "request method=%s path=%s status=%s latency_ms=%s request_id=%s",
        request.method,
        request.url.path,
        response.status_code,
        int((time.perf_counter() - started) * 1000),
        request_id,
    )

    return response


@app.get("/", tags=["system"])
def root():
    state_store = (
        "postgresql"
        if settings.database_url.strip()
        else "redis" if settings.redis_state_enabled
        else "ephemeral-memory"
    )

    if settings.qstash_workflow_enabled:
        architecture = (
            "api -> QStash HTTP message -> signed execution endpoint + native failure callback -> "
            + (
                "PostgreSQL-backed run state" if settings.database_url.strip()
                else "Redis-backed run state" if settings.redis_state_enabled
                else "ephemeral in-memory run state"
            )
        )
    elif settings.inline_execution:
        architecture = "api -> in-process background execution -> " + state_store
    elif settings.embedded_rq_worker_enabled:
        architecture = "free API service -> RQ/Upstash Redis queue -> supervised embedded worker process -> Redis run state"
    else:
        architecture = "api -> Redis Queue -> dedicated RQ worker -> durable state store"

    return {
        "service": settings.app_name,
        "version": settings.app_version,
        "docs": "/docs",
        "architecture": architecture,
        "state_store": state_store,
    }


@app.get(
    "/health",
    response_model=HealthResponse,
    tags=["system"],
)
def health():
    return HealthResponse(
        status="ok",
        service=settings.app_name,
        version=settings.app_version,
        demo_mode=settings.demo_mode,
        execution_mode=(
            "qstash_http_queue"
            if settings.qstash_workflow_enabled
            else "inline_background" if settings.inline_execution
            else "embedded_rq_worker" if settings.embedded_rq_worker_enabled
            else "redis_worker"
        ),
    )


@app.get("/ready", tags=["system"])
def ready():
    # Kept public for Docker and deployment health probes.
    try:
        repo.ping()

        redis_status = (
            "qstash_http_queue"
            if settings.qstash_workflow_enabled
            else "inline" if settings.inline_execution
            else "embedded_rq_worker" if settings.embedded_rq_worker_enabled
            else "rq_worker"
        )

        # Redis-backed state and RQ share REDIS_URL, so the repository ping
        # above already checks both. With PostgreSQL run state, separately
        # verify Redis because it still carries the RQ queue.
        if (
            not settings.qstash_workflow_enabled
            and not settings.inline_execution
            and not settings.redis_state_enabled
        ) or (
            settings.database_url.strip()
            and not settings.qstash_workflow_enabled
            and not settings.inline_execution
        ):
            Redis.from_url(
                settings.redis_url,
                socket_connect_timeout=5,
                socket_timeout=5,
                health_check_interval=30,
            ).ping()

        return {
            "status": "ready",
            "state_store": (
                "postgresql"
                if settings.database_url.strip()
                else "redis" if settings.redis_state_enabled
                else "ephemeral-memory"
            ),
            "redis": redis_status,
            "llm": "demo" if settings.demo_mode else "configured",
        }

    except Exception:
        logger.exception("readiness_check_failed")

        raise HTTPException(
            status_code=503,
            detail="Readiness check failed",
        ) from None


@app.get(
    "/metrics",
    response_model=MetricResponse,
    tags=["observability"],
)
def metrics(
    _: Principal = Depends(
        require_workspace_permission("metrics:read")
    ),
):
    return repo.metrics()


@app.get(
    "/prometheus",
    include_in_schema=False,
)
def prometheus_metrics(authorization: str | None = Header(default=None, alias="Authorization")):
    settings = get_settings()
    if settings.api_auth_enabled:
        scheme, separator, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not separator or not token:
            raise HTTPException(status_code=401, detail="Missing or invalid bearer token")
        principal = authenticate_api_key(token, settings)
        if not principal.can("metrics:read"):
            raise HTTPException(status_code=403, detail="Insufficient permissions")
    values = repo.metrics()
    for name, gauge in PROM_METRICS.items():
        gauge.set(values.get(name, 0))
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

@app.get(
    "/api/v1/workflows",
    tags=["workflows"],
)
def workflows(
    _: Principal = Depends(
        require_workspace_permission("workflows:read")
    ),
):
    return {
        "workflows": [
            {
                "name": "content",
                "purpose": "Platform-ready content drafts with review gates",
            },
            {
                "name": "competitor",
                "purpose": "Evidence-oriented competitor intelligence",
            },
            {
                "name": "outreach",
                "purpose": "Partner qualification and approval-gated drafts",
            },
            {
                "name": "kpi",
                "purpose": "Normalized KPI and leadership briefing",
            },
        ]
    }


def _execute_inline_background(
    run_id: str,
    workflow: str,
    payload: dict,
    gateway_token: str = "",
    request_id: str | None = None,
) -> None:
    """Run a demo workflow after returning its run reference to the UI.

    BYOK bearer tokens are captured only in process memory for this one task,
    installed into the request context for execution, and always cleared.
    They are never written to the run record or logs.
    """
    context_token = set_llm_gateway_token(gateway_token)
    try:
        execute_run(
            run_id,
            workflow,
            payload,
            use_request_context=True,
            request_id=request_id,
        )
    except Exception:  # noqa: BLE001 - deliberate isolation boundary for an in-process background task
        # execute_run normally stores a failed result before re-raising. Do not
        # let a post-response task exception surface as a failed HTTP request.
        logger.error("inline_background_task_failed run_id=%s", run_id)
    finally:
        reset_llm_gateway_token(context_token)



def _validate_qstash_payload(raw_payload: object) -> dict:
    """Validate a signed QStash message envelope before executing a run."""
    if not isinstance(raw_payload, dict):
        raise TypeError("QStash message body must be a JSON object.")
    run_id = raw_payload.get("run_id")
    try:
        normalized_run_id = str(uuid.UUID(str(run_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Workflow run identifier is invalid.") from exc
    if normalized_run_id != run_id:
        raise ValueError("Workflow run identifier must be a canonical UUID.")
    workflow = raw_payload.get("workflow")
    if workflow not in {"content", "competitor", "outreach", "kpi"}:
        raise ValueError("Workflow name is invalid.")
    payload = raw_payload.get("payload")
    if not isinstance(payload, dict):
        raise TypeError("Workflow input must be an object.")
    owner_id = raw_payload.get("owner_id")
    if not isinstance(owner_id, str) or not owner_id.strip() or len(owner_id) > 256:
        raise ValueError("Workflow owner scope is invalid.")
    generation = raw_payload.get("dispatch_generation")
    if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
        raise ValueError("QStash dispatch generation is invalid.")

    request_id = raw_payload.get("request_id")
    if request_id is not None and (
        not isinstance(request_id, str)
        or not 8 <= len(request_id) <= 100
        or re.fullmatch(r"[A-Za-z0-9._-]+", request_id) is None
    ):
        raise ValueError("Workflow request correlation ID is invalid.")

    encrypted_value = raw_payload.get("gateway_token_ciphertext")
    encrypted_token = None
    ttl_seconds = None
    if encrypted_value is not None:
        if not isinstance(encrypted_value, str) or len(encrypted_value) > 16_384:
            raise ValueError("Encrypted Gateway credential is invalid.")
        try:
            encrypted_token = base64.b64decode(
                encrypted_value.encode("ascii"), altchars=b"-_", validate=True
            )
        except (UnicodeEncodeError, ValueError) as exc:
            raise ValueError("Encrypted Gateway credential is invalid.") from exc
        ttl_seconds = raw_payload.get("gateway_token_ttl_seconds")
        if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or not 60 <= ttl_seconds <= 1800:
            raise ValueError("Gateway credential lifetime is invalid.")

    return {
        "run_id": normalized_run_id,
        "workflow": workflow,
        "payload": payload,
        "owner_id": owner_id,
        "dispatch_generation": generation,
        "request_id": request_id,
        "encrypted_gateway_token": encrypted_token,
        "gateway_token_ttl_seconds": ttl_seconds,
    }


def _verify_qstash_signature(
    body: bytes,
    signature: str | None,
    expected_url: str,
) -> None:
    """Verify body and exact destination URL against either active QStash key."""
    if not signature:
        raise HTTPException(status_code=401, detail="Missing QStash signature.")
    try:
        raw_text = body.decode("utf-8")
        Receiver(
            current_signing_key=settings.qstash_current_signing_key,
            next_signing_key=settings.qstash_next_signing_key,
        ).verify(
            signature=signature,
            body=raw_text,
            url=expected_url,
            clock_tolerance=5,
        )
    except (SignatureError, UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid QStash signature.") from None


async def _publish_qstash_message(
    envelope: dict,
    run_id: str,
    generation: int,
) -> str:
    """Publish one signed HTTP job; no Workflow SDK trigger or replay callback is involved."""
    destination_url = (
        settings.upstash_workflow_url.rstrip("/") + "/internal/qstash/execute"
    )
    failure_url = (
        settings.upstash_workflow_url.rstrip("/") + "/internal/qstash/failure"
    )
    publish_url = settings.qstash_url.rstrip("/") + "/v2/publish/" + destination_url
    headers = {
        "Authorization": f"Bearer {settings.qstash_token}",
        "Content-Type": "application/json",
        "Upstash-Retries": "0",
        # The free QStash plan permits up to 15 minutes per HTTP response.
        # Leave a margin so QStash can invoke the failure callback on timeout.
        "Upstash-Timeout": "14m",
        "Upstash-Failure-Callback": failure_url,
        "Upstash-Failure-Callback-Retries": "2",
        "Upstash-Failure-Callback-Timeout": "10s",
        "Upstash-Flow-Control-Key": "flowpilot-global",
        "Upstash-Flow-Control-Value": (
            f"parallelism={settings.qstash_workflow_parallelism}, rate=2, period=1s"
        ),
        "Upstash-Deduplication-Id": f"flowpilot-{run_id}-{generation}",
        "Upstash-Label": "flowpilot",
    }
    try:
        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = await client.post(publish_url, headers=headers, json=envelope)
    except httpx.HTTPError as exc:
        raise RuntimeError("QStash could not accept the workflow message.") from exc

    if not 200 <= response.status_code < 300:
        try:
            error_payload = response.json()
        except ValueError:
            error_payload = {}
        error_detail = (
            error_payload.get("error")
            if isinstance(error_payload, dict)
            else None
        )
        if isinstance(error_detail, str) and error_detail.strip():
            error_detail = " ".join(error_detail.split())
            error_detail = re.sub(
                r"(?i)(authorization\s*[:=]\s*)bearer\s+[^\s,;]+",
                r"\1Bearer [REDACTED]",
                error_detail,
            )
            error_detail = re.sub(
                r"(?i)\bbearer\s+[^\s,;]+",
                "Bearer [REDACTED]",
                error_detail,
            )
            error_detail = re.sub(
                r"(?i)\b((?:api[_-]?key|token|secret)\s*[:=]\s*)[^\s,;]+",
                r"\1[REDACTED]",
                error_detail,
            )
            raise RuntimeError(
                f"QStash rejected the workflow message (HTTP {response.status_code}): {error_detail[:240]}"
            )
        raise RuntimeError(
            f"QStash rejected the workflow message (HTTP {response.status_code}; no error detail)."
        )

    try:
        message_id = response.json().get("messageId")
    except (ValueError, AttributeError):
        message_id = None
    if not isinstance(message_id, str) or not message_id:
        raise RuntimeError("QStash returned an invalid message acknowledgement.")
    return message_id


async def _cancel_qstash_message(message_id: str) -> bool:
    """Cancel a pending QStash message. False means it was already delivered or gone."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", message_id or ""):
        raise RuntimeError("QStash message identifier is invalid.")
    cancel_url = settings.qstash_url.rstrip("/") + "/v2/messages/" + message_id
    try:
        async with httpx.AsyncClient(
            timeout=8.0,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = await client.delete(
                cancel_url,
                headers={"Authorization": f"Bearer {settings.qstash_token}"},
            )
    except httpx.HTTPError as exc:
        raise RuntimeError("QStash could not confirm message cancellation.") from exc
    if response.status_code == 404:
        return False
    if response.status_code not in {200, 202}:
        raise RuntimeError(
            f"QStash rejected message cancellation (HTTP {response.status_code})."
        )
    try:
        return int(response.json().get("cancelled", 0)) > 0
    except (ValueError, TypeError, AttributeError):
        return True


def _enqueue_rq_dispatch(envelope: dict, generation: int) -> str:
    """Persist a generation-specific RQ job reference, then enqueue its payload."""
    run_id = envelope.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("RQ workflow run identifier is invalid.")
    job_id = f"{run_id}-{generation}"
    if not repo.set_rq_job_id(run_id, generation, job_id):
        raise RuntimeError("RQ dispatch generation changed before enqueue.")

    enqueue_kwargs = {
        "job_id": job_id,
        "job_timeout": settings.workflow_job_timeout_seconds,
        "on_failure": record_rq_job_failure,
        "on_stopped": record_rq_job_stopped,
        "rq_generation": generation,
        "rq_job_id": job_id,
    }
    credential_id = envelope.get("gateway_credential_id")
    if credential_id:
        enqueue_kwargs["gateway_credential_id"] = credential_id
    request_id = envelope.get("request_id")
    if isinstance(request_id, str):
        enqueue_kwargs["request_id"] = request_id

    queue().enqueue(
        execute_run,
        run_id,
        envelope["workflow"],
        envelope["payload"],
        **enqueue_kwargs,
    )
    return job_id


def _cancel_rq_job(job_id: str) -> bool:
    """Cancel a queued RQ job. Running jobs are left to their safe completion point."""
    if not isinstance(job_id, str) or not job_id.strip() or len(job_id) > 256:
        return False
    job = queue().fetch_job(job_id)
    if job is None or job.get_status(refresh=True) != JobStatus.QUEUED:
        return False
    job.cancel()
    return True


def _stop_rq_job(job_id: str) -> bool:
    """Cancel queued work or send RQ's stop command to an active worker process."""
    if not isinstance(job_id, str) or not job_id.strip() or len(job_id) > 256:
        return False
    job = queue().fetch_job(job_id)
    if job is None:
        return False
    status = job.get_status(refresh=True)
    if status == JobStatus.QUEUED:
        job.cancel()
        return True
    if status == JobStatus.STARTED:
        if settings.embedded_rq_worker_enabled:
            if embedded_rq_worker is None:
                logger.error("embedded_worker_missing_for_stop job_id=%s", job_id)
                return False
            return embedded_rq_worker.stop_current_job(job)
        send_stop_job_command(job.connection, job.id)
        return True
    return False


@app.post("/internal/qstash/execute", include_in_schema=False)
async def execute_qstash_message(request: Request):
    """Execute one QStash message and acknowledge its delivery exactly once."""
    body = await request.body()
    _verify_qstash_signature(
        body,
        request.headers.get("Upstash-Signature"),
        settings.upstash_workflow_url.rstrip("/") + request.url.path,
    )
    try:
        envelope = json.loads(body.decode("utf-8"))
        data = _validate_qstash_payload(envelope)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid QStash workflow message.") from None

    await asyncio.to_thread(
        repo.ensure_pending_run,
        data["run_id"],
        data["workflow"],
        data["owner_id"],
    )
    await asyncio.to_thread(repo.restore_qstash_dispatch, data["run_id"], envelope)
    claim = await asyncio.to_thread(
        repo.claim_qstash_run,
        data["run_id"],
        data["dispatch_generation"],
    )
    if claim != "claimed":
        # Duplicate, superseded, paused, and canceled deliveries are acknowledged
        # without executing the model a second time.
        return {"run_id": data["run_id"], "status": claim}

    # Close the claim-to-execution race: Pause or Stop may win immediately
    # after the atomic claim and before the model call is started.
    current = await asyncio.to_thread(
        repo.get_run,
        data["run_id"],
        owner_id=data["owner_id"],
        include_all=True,
    )
    current_status = (current or {}).get("status")
    if current_status != "running":
        return {"run_id": data["run_id"], "status": current_status or "missing"}

    try:
        result = await asyncio.to_thread(
            execute_run,
            data["run_id"],
            data["workflow"],
            data["payload"],
            encrypted_gateway_token=data["encrypted_gateway_token"],
            gateway_token_ttl_seconds=data["gateway_token_ttl_seconds"],
            request_id=data["request_id"],
            persist_success=False,
            persist_failure=False,
        )
    except Exception:
        # QStash's native failure callback records a terminal state after this
        # delivery fails. Never log the incoming payload or encrypted credential.
        logger.exception("qstash_message_execution_failed run_id=%s", data["run_id"])
        raise HTTPException(
            status_code=500,
            detail="Workflow execution failed before a result could be persisted.",
        ) from None

    latest = await asyncio.to_thread(
        repo.get_run,
        data["run_id"],
        owner_id=data["owner_id"],
        include_all=True,
    )
    latest_status = (latest or {}).get("status")
    if latest_status == "paused":
        await asyncio.to_thread(repo.save_paused_result, data["run_id"], result)
        return {"run_id": data["run_id"], "status": "paused"}
    if latest_status == "cancelled":
        return {"run_id": data["run_id"], "status": "cancelled"}

    await asyncio.to_thread(repo.save_result, result)
    return {"run_id": data["run_id"], "status": result["status"]}


@app.post("/internal/qstash/failure", include_in_schema=False)
async def record_qstash_failure(request: Request):
    """Record QStash delivery timeout/failure without the Workflow SDK callback contract."""
    body = await request.body()
    _verify_qstash_signature(
        body,
        request.headers.get("Upstash-Signature"),
        settings.upstash_workflow_url.rstrip("/") + request.url.path,
    )
    try:
        callback = json.loads(body.decode("utf-8"))
        source_body = callback.get("sourceBody") if isinstance(callback, dict) else None
        if not isinstance(source_body, str) or len(source_body) > 1_400_000:
            raise ValueError("QStash failure callback has no valid source body.")
        decoded = base64.b64decode(source_body, validate=True)
        envelope = json.loads(decoded.decode("utf-8"))
        data = _validate_qstash_payload(envelope)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid QStash failure callback.") from None

    await asyncio.to_thread(
        repo.ensure_pending_run,
        data["run_id"],
        data["workflow"],
        data["owner_id"],
    )
    await asyncio.to_thread(repo.restore_qstash_dispatch, data["run_id"], envelope)
    failure = {
        "run_id": data["run_id"],
        "workflow": data["workflow"],
        "status": "failed",
        "output": {
            "error": "QStash could not complete delivery to the FlowPilot API.",
            "failure_code": "qstash_delivery_failed",
            "recovery": "Check the API service and model provider, then submit a new run.",
        },
        "evidence": [],
        "duration_ms": 0,
        "created_at": datetime.now(UTC),
        "usage": None,
        "warnings": ["QStash exhausted the configured HTTP delivery attempt."],
    }
    recorded = await asyncio.to_thread(repo.fail_run_if_active, failure)
    raw_status = callback.get("status")
    callback_status = (
        raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool)
        else int(raw_status) if isinstance(raw_status, str) and raw_status.isdigit()
        else 0
    )
    logger.warning(
        "qstash_delivery_failure_recorded run_id=%s status=%s recorded=%s",
        data["run_id"],
        callback_status,
        recorded,
    )
    return {"run_id": data["run_id"], "status": "failure_recorded" if recorded else "unchanged"}


@app.post(
    "/api/v1/runs",
    response_model=WorkflowResult,
    status_code=202,
    tags=["workflows"],
)
async def run_workflow(
    request: RunRequest,
    background_tasks: BackgroundTasks,
    http_request: Request,
    llm_gateway_token: str = Header(
        default="",
        alias="X-LLM-Gateway-Token",
    ),
    principal: Principal = Depends(
        require_workspace_permission("runs:execute")
    ),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    request_id = getattr(http_request.state, "request_id", None)
    if (
        not isinstance(request_id, str)
        or not 8 <= len(request_id) <= 100
        or re.fullmatch(r"[A-Za-z0-9._-]+", request_id) is None
    ):
        request_id = str(uuid.uuid4())

    gateway_token = (llm_gateway_token or "").strip()
    encrypted_gateway_token: bytes | None = None
    gateway_session_remaining: int | None = None

    if gateway_token:
        if len(gateway_token) > 8192 or any(char.isspace() for char in gateway_token):
            raise HTTPException(
                status_code=400,
                detail="The Gateway session token is invalid.",
            )
        gateway_session_remaining = verify_flowpilot_gateway_session(gateway_token)
        if settings.qstash_workflow_enabled:
            credential_ttl = min(settings.gateway_job_credential_ttl_seconds, int(gateway_session_remaining))
            try:
                encrypted_gateway_token = GatewayCredentialVault(
                    settings.gateway_job_credential_encryption_key, credential_ttl
                ).encrypt(gateway_token)
            except GatewayCredentialError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from None
        elif not settings.inline_execution:
            if not settings.database_url.strip() and not settings.redis_state_enabled:
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "Queued Gateway sessions require persistent state storage. "
                        "Configure PostgreSQL or enable the Redis-backed repository."
                    ),
                )
            try:
                vault = GatewayCredentialVault(
                    settings.gateway_job_credential_encryption_key,
                    settings.gateway_job_credential_ttl_seconds,
                )
                encrypted_gateway_token = vault.encrypt(gateway_token)
            except GatewayCredentialError as exc:
                raise HTTPException(
                    status_code=503,
                    detail=str(exc),
                ) from None

    gateway_owner_scope = (
        getattr(gateway_session_remaining, "owner_scope", None)
        if gateway_token and gateway_session_remaining is not None
        else None
    )
    owner_id = gateway_owner_scope or principal.owner_id or hashlib.sha256(
        principal.subject.encode("utf-8")
    ).hexdigest()
    if settings.qstash_workflow_enabled:
        submitted_payload_size = len(
            json.dumps(request.payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        )
        if submitted_payload_size > settings.qstash_workflow_max_payload_bytes - 20_000:
            raise HTTPException(status_code=413, detail="Workflow payload is too large for background delivery.")

    payload = dict(request.payload)
    if idempotency_key is not None:
        if not re.fullmatch(r"[A-Za-z0-9._~-]{8,128}", idempotency_key):
            raise HTTPException(status_code=400, detail="Idempotency-Key must be 8-128 safe characters.")
        fingerprint_source = json.dumps(
            {"workflow": request.workflow.value, "payload": payload},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        request_fingerprint = hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()
        owner_key = hashlib.sha256(
            f"{owner_id}\\0{idempotency_key}".encode()
        ).hexdigest()
        run_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"flowpilot:{owner_key}"))
        try:
            created = await asyncio.to_thread(
                repo.ensure_pending_run,
                run_id,
                request.workflow.value,
                owner_id,
                request_fingerprint,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        if not created:
            existing = await asyncio.to_thread(repo.get_run, run_id, owner_id=owner_id)
            if existing is None:
                raise HTTPException(status_code=503, detail="The idempotent workflow record could not be loaded.")
            if existing.get("status") != "queued" or settings.inline_execution:
                return existing
            if settings.qstash_workflow_enabled:
                dispatch = await asyncio.to_thread(repo.get_qstash_dispatch, run_id)
                if dispatch and isinstance(dispatch.get("payload"), dict):
                    if dispatch.get("message_id"):
                        return existing
                    message_id = await _publish_qstash_message(
                        dispatch["payload"], run_id, int(dispatch["generation"])
                    )
                    await asyncio.to_thread(
                        repo.set_qstash_message_id, run_id, int(dispatch["generation"]), message_id
                    )
                    return await asyncio.to_thread(repo.get_run, run_id, owner_id=owner_id)
            else:
                dispatch = await asyncio.to_thread(repo.get_rq_dispatch, run_id)
                if dispatch and isinstance(dispatch.get("payload"), dict):
                    job_id = dispatch.get("job_id")
                    existing_job = queue().fetch_job(job_id) if isinstance(job_id, str) and job_id else None
                    if existing_job is not None:
                        job_status = existing_job.get_status(refresh=True)
                        status_value = str(getattr(job_status, "value", job_status)).lower()
                        if status_value in {"queued", "started", "deferred", "scheduled"}:
                            return existing
                        failure = {
                            "run_id": run_id,
                            "workflow": request.workflow.value,
                            "status": "failed",
                            "output": {
                                "error": "The original queue job reached a terminal state.",
                                "failure_code": "idempotent_job_terminal",
                                "recovery": "Review the existing run before submitting a new idempotency key.",
                            },
                            "evidence": [],
                            "duration_ms": 0,
                            "created_at": datetime.now(UTC),
                            "usage": None,
                            "warnings": ["A terminal job was not replayed for an idempotent request."],
                        }
                        await asyncio.to_thread(repo.fail_run_if_active, failure)
                        return await asyncio.to_thread(repo.get_run, run_id, owner_id=owner_id)
                    _enqueue_rq_dispatch(dispatch["payload"], int(dispatch["generation"]))
                    return await asyncio.to_thread(repo.get_run, run_id, owner_id=owner_id)
    else:
        run_id = await asyncio.to_thread(
            repo.create_pending_run, request.workflow.value, owner_id=owner_id
        )
    credential_id: str | None = None

    if settings.qstash_workflow_enabled:
        credential_ttl = (
            min(settings.gateway_job_credential_ttl_seconds, int(gateway_session_remaining))
            if gateway_session_remaining is not None else None
        )
        envelope = {
            "run_id": run_id,
            "workflow": request.workflow.value,
            "payload": payload,
            "owner_id": owner_id,
            "request_id": request_id,
            "gateway_token_ciphertext": (
                base64.urlsafe_b64encode(encrypted_gateway_token).decode("ascii")
                if encrypted_gateway_token is not None else None
            ),
            "gateway_token_ttl_seconds": credential_ttl,
        }
        try:
            generation = await asyncio.to_thread(
                repo.prepare_qstash_dispatch, run_id, envelope
            )
            message_id = await _publish_qstash_message(envelope, run_id, generation)
            await asyncio.to_thread(
                repo.set_qstash_message_id, run_id, generation, message_id
            )
        except Exception:
            logger.exception("qstash_message_dispatch_failed run_id=%s", run_id)
            await asyncio.to_thread(repo.save_result, {
                "run_id": run_id,
                "workflow": request.workflow.value,
                "status": "failed",
                "output": {
                    "error": "Workflow could not be queued.",
                    "recovery": "QStash did not accept the message. Retry after checking the queue connection.",
                },
                "evidence": [],
                "duration_ms": 0,
                "created_at": datetime.now(UTC),
                "usage": None,
                "warnings": ["Message dispatch failed before execution."],
            })
            raise HTTPException(
                status_code=503,
                detail="Workflow could not be queued. Check the QStash connection and retry.",
            ) from None
    elif settings.inline_execution:
        # Do not hold the HTTP request open for a potentially slow model call.
        # This in-process task is appropriate for the Free demo topology, which
        # already uses ephemeral in-memory run storage and does not provision RQ.
        background_tasks.add_task(
            _execute_inline_background,
            run_id,
            request.workflow.value,
            payload,
            gateway_token,
            request_id,
        )
    elif not settings.qstash_workflow_enabled:
        try:
            if encrypted_gateway_token is not None:
                credential_ttl = min(
                    settings.gateway_job_credential_ttl_seconds,
                    gateway_session_remaining or settings.gateway_job_credential_ttl_seconds,
                )
                credential_id = await asyncio.to_thread(
                    repo.store_gateway_job_credential,
                    run_id,
                    encrypted_gateway_token,
                    credential_ttl,
                )

            rq_envelope = {
                "run_id": run_id,
                "workflow": request.workflow.value,
                "payload": payload,
                "owner_id": owner_id,
                "request_id": request_id,
                # Redis receives only this opaque reference, never the bearer.
                "gateway_credential_id": credential_id,
            }
            generation = await asyncio.to_thread(
                repo.prepare_rq_dispatch, run_id, rq_envelope
            )
            await asyncio.to_thread(_enqueue_rq_dispatch, rq_envelope, generation)
        except Exception:
            if credential_id is not None:
                try:
                    await asyncio.to_thread(
                        repo.delete_gateway_job_credential, run_id, credential_id
                    )
                except Exception:
                    logger.exception(
                        "gateway_credential_cleanup_failed run_id=%s",
                        run_id,
                    )
            logger.exception("workflow_enqueue_failed run_id=%s", run_id)
            try:
                await asyncio.to_thread(repo.save_result, {
                    "run_id": run_id,
                    "workflow": request.workflow.value,
                    "status": "failed",
                    "output": {
                        "error": "Workflow could not be queued.",
                        "recovery": "Check Redis and worker availability, then retry.",
                    },
                    "evidence": [],
                    "duration_ms": 0,
                    "created_at": datetime.now(UTC),
                    "usage": None,
                    "warnings": ["Queue dispatch failed before worker execution."],
                })
            except Exception:
                logger.exception("workflow_dispatch_failure_persist_failed run_id=%s", run_id)
            raise HTTPException(
                status_code=503,
                detail="Workflow could not be queued. Check queue availability and retry.",
            ) from None

    result = await asyncio.to_thread(repo.get_run, run_id)
    if not result:
        raise HTTPException(
            status_code=500,
            detail="Failed to create workflow run",
        )
    return result


@app.get(
    "/api/v1/approvals",
    tags=["approvals"],
)
def list_pending_approvals(
    limit: int = 50,
    llm_gateway_token: str = Header(default="", alias="X-LLM-Gateway-Token"),
    principal: Principal = Depends(require_workspace_permission("approvals:decide")),
):
    """List pending review requests inside the verified owner's scope."""
    gateway_token = (llm_gateway_token or "").strip()
    gateway_scope = (
        verify_flowpilot_gateway_session(gateway_token).owner_scope
        if gateway_token
        else None
    )
    owner_id = gateway_scope or principal.owner_id or hashlib.sha256(
        principal.subject.encode("utf-8")
    ).hexdigest()
    try:
        safe_limit = min(max(limit, 1), 100)
        approvals = repo.list_pending_approvals(
            safe_limit,
            owner_id=owner_id,
            include_all=principal.role == "admin",
        )
        return {"approvals": approvals, "total": len(approvals)}
    except Exception:
        logger.exception("pending_approvals_lookup_failed")
        raise HTTPException(
            status_code=503,
            detail="Pending approvals are temporarily unavailable",
        ) from None


@app.get(
    "/api/v1/runs",
    response_model=RunListResponse,
    tags=["workflows"],
)
def list_runs(
    limit: int = 20,
    llm_gateway_token: str = Header(default="", alias="X-LLM-Gateway-Token"),
    principal: Principal = Depends(require_workspace_permission("runs:read")),
):
    safe_limit = min(max(limit, 1), 100)
    gateway_token = (llm_gateway_token or "").strip()
    gateway_scope = (
        verify_flowpilot_gateway_session(gateway_token).owner_scope
        if gateway_token
        else None
    )
    owner_id = gateway_scope or principal.owner_id or hashlib.sha256(
        principal.subject.encode("utf-8")
    ).hexdigest()

    try:
        runs = repo.list_runs(
            safe_limit,
            owner_id=owner_id,
            include_all=principal.role == "admin",
        )

        return {
            "runs": runs,
            "total": len(runs),
        }

    except Exception:
        logger.exception("run_history_failed")

        raise HTTPException(
            status_code=503,
            detail="Run history unavailable",
        ) from None


@app.delete(
    "/api/v1/runs/history",
    tags=["workflows"],
)
def clear_run_history(
    _: Principal = Depends(
        require_workspace_permission("runs:delete")
    ),
):
    try:
        deleted = repo.clear_history()

        return {
            "deleted_runs": deleted,
        }

    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc

    except Exception:
        logger.exception("run_history_clear_failed")

        raise HTTPException(
            status_code=503,
            detail="Unable to clear run history",
        ) from None


def _owned_run_for_control(
    run_id: str,
    llm_gateway_token: str,
    principal: Principal,
) -> dict:
    gateway_token = (llm_gateway_token or "").strip()
    gateway_scope = (
        verify_flowpilot_gateway_session(gateway_token).owner_scope
        if gateway_token
        else None
    )
    owner_id = gateway_scope or principal.owner_id or hashlib.sha256(
        principal.subject.encode("utf-8")
    ).hexdigest()
    result = repo.get_run(
        run_id,
        owner_id=owner_id,
        include_all=principal.role == "admin",
    )
    if not result:
        raise HTTPException(status_code=404, detail="Run not found")
    return result


@app.post("/api/v1/runs/{run_id}/pause", tags=["workflows"])
async def pause_run(
    run_id: str,
    llm_gateway_token: str = Header(default="", alias="X-LLM-Gateway-Token"),
    principal: Principal = Depends(require_workspace_permission("runs:execute")),
):
    if not settings.qstash_workflow_enabled and settings.inline_execution:
        raise HTTPException(status_code=409, detail="Run controls require a queue-backed execution mode.")
    current = await asyncio.to_thread(_owned_run_for_control, run_id, llm_gateway_token, principal)
    dispatch_getter = (
        repo.get_qstash_dispatch
        if settings.qstash_workflow_enabled
        else repo.get_rq_dispatch
    )
    dispatch = (await asyncio.to_thread(dispatch_getter, run_id)) or {}
    if not await asyncio.to_thread(repo.pause_run, run_id):
        raise HTTPException(status_code=409, detail=f"Run cannot be paused from status '{current['status']}'.")
    cancelled = False
    if current["status"] == "queued":
        try:
            if settings.qstash_workflow_enabled and dispatch.get("message_id"):
                cancelled = await _cancel_qstash_message(dispatch["message_id"])
            elif not settings.qstash_workflow_enabled and dispatch.get("job_id"):
                cancelled = await asyncio.to_thread(_cancel_rq_job, dispatch["job_id"])
        except Exception:
            logger.warning("workflow_pause_queue_cancel_unconfirmed run_id=%s", run_id, exc_info=True)
    logger.info("workflow_paused run_id=%s queued_delivery_cancelled=%s", run_id, cancelled)
    return {
        "run_id": run_id,
        "status": "paused",
        "queued_message_cancelled": cancelled if settings.qstash_workflow_enabled else False,
        "queued_job_cancelled": cancelled if not settings.qstash_workflow_enabled else False,
        "note": "Queued work will not start while paused. An in-flight workflow may finish; its result is held until Resume.",
    }


@app.post("/api/v1/runs/{run_id}/resume", tags=["workflows"])
async def resume_run(
    run_id: str,
    llm_gateway_token: str = Header(default="", alias="X-LLM-Gateway-Token"),
    principal: Principal = Depends(require_workspace_permission("runs:execute")),
):
    if not settings.qstash_workflow_enabled and settings.inline_execution:
        raise HTTPException(status_code=409, detail="Run controls require a queue-backed execution mode.")
    current = await asyncio.to_thread(_owned_run_for_control, run_id, llm_gateway_token, principal)
    dispatch_getter = (
        repo.get_qstash_dispatch
        if settings.qstash_workflow_enabled
        else repo.get_rq_dispatch
    )
    dispatch = (await asyncio.to_thread(dispatch_getter, run_id)) or {}
    resume_status = current.get("resume_status") or "queued"
    pending_checkpoint = dispatch.get("pending_result")
    dispatch_payload = dispatch.get("payload")
    if resume_status == "queued" and pending_checkpoint is None and not isinstance(dispatch_payload, dict):
        raise HTTPException(
            status_code=409,
            detail="The queued task payload is unavailable; submit a new workflow run.",
        )
    if not await asyncio.to_thread(repo.resume_run, run_id):
        raise HTTPException(status_code=409, detail=f"Run cannot be resumed from status '{current['status']}'.")

    pending_result = await asyncio.to_thread(repo.take_pending_result, run_id)
    if pending_result is not None:
        await asyncio.to_thread(repo.save_result, pending_result)
        resumed = await asyncio.to_thread(
            repo.get_run,
            run_id,
            owner_id=current.get("owner_id") or principal.owner_id,
            include_all=principal.role == "admin",
        )
        logger.info("workflow_resumed_from_checkpoint run_id=%s", run_id)
        return {"run_id": run_id, "status": (resumed or {}).get("status", "completed"), "requeued": False}

    if resume_status == "queued":
        envelope = dispatch_payload
        if pending_checkpoint is None:
            try:
                if settings.qstash_workflow_enabled:
                    generation = await asyncio.to_thread(
                        repo.prepare_qstash_dispatch, run_id, envelope
                    )
                    message_id = await _publish_qstash_message(envelope, run_id, generation)
                    await asyncio.to_thread(
                        repo.set_qstash_message_id, run_id, generation, message_id
                    )
                else:
                    generation = await asyncio.to_thread(
                        repo.prepare_rq_dispatch, run_id, envelope
                    )
                    await asyncio.to_thread(_enqueue_rq_dispatch, envelope, generation)
            except Exception:
                logger.exception("workflow_resume_dispatch_failed run_id=%s", run_id)
                failure = {
                    "run_id": run_id,
                    "workflow": current["workflow"],
                    "status": "failed",
                    "output": {"error": "Workflow could not be resumed.", "failure_code": "resume_dispatch_failed"},
                    "evidence": [],
                    "duration_ms": 0,
                    "created_at": datetime.now(UTC),
                    "usage": None,
                    "warnings": ["Resume could not enqueue a new background job."],
                }
                await asyncio.to_thread(repo.fail_run_if_active, failure)
                raise HTTPException(status_code=503, detail="Workflow could not be resumed through the configured queue.") from None

    resumed = await asyncio.to_thread(
        repo.get_run,
        run_id,
        owner_id=current.get("owner_id") or principal.owner_id,
        include_all=principal.role == "admin",
    )
    logger.info("workflow_resumed run_id=%s resume_status=%s", run_id, resume_status)
    return {"run_id": run_id, "status": (resumed or {}).get("status", "queued"), "requeued": resume_status == "queued"}


@app.post("/api/v1/runs/{run_id}/stop", tags=["workflows"])
async def stop_run(
    run_id: str,
    llm_gateway_token: str = Header(default="", alias="X-LLM-Gateway-Token"),
    principal: Principal = Depends(require_workspace_permission("runs:execute")),
):
    if not settings.qstash_workflow_enabled and settings.inline_execution:
        raise HTTPException(status_code=409, detail="Run controls require a queue-backed execution mode.")
    current = await asyncio.to_thread(_owned_run_for_control, run_id, llm_gateway_token, principal)
    dispatch_getter = (
        repo.get_qstash_dispatch
        if settings.qstash_workflow_enabled
        else repo.get_rq_dispatch
    )
    dispatch = (await asyncio.to_thread(dispatch_getter, run_id)) or {}
    if not await asyncio.to_thread(repo.stop_run, run_id):
        raise HTTPException(status_code=409, detail=f"Run cannot be stopped from status '{current['status']}'.")
    cancellation_confirmed = False
    try:
        if settings.qstash_workflow_enabled and dispatch.get("message_id"):
            cancellation_confirmed = await _cancel_qstash_message(dispatch["message_id"])
        elif not settings.qstash_workflow_enabled and dispatch.get("job_id"):
            cancellation_confirmed = await asyncio.to_thread(_stop_rq_job, dispatch["job_id"])
    except Exception:
        logger.warning("workflow_stop_queue_cancel_unconfirmed run_id=%s", run_id, exc_info=True)
    logger.info("workflow_stopped run_id=%s cancellation_confirmed=%s", run_id, cancellation_confirmed)
    return {
        "run_id": run_id,
        "status": "cancelled",
        "remote_cancellation_confirmed": cancellation_confirmed,
        "note": (
            "The queued job was canceled, or its isolated worker process was stopped. "
            "The run is already marked canceled, so any late result cannot be committed."
            if cancellation_confirmed
            else "The run is marked canceled. An in-flight provider request may finish before the worker reaches its next boundary; its result will be discarded."
        ),
    }


@app.get(
    "/api/v1/runs/{run_id}/events",
    response_model=RunEventListResponse,
    tags=["workflows"],
)
def list_run_events(
    run_id: str,
    limit: int = 100,
    llm_gateway_token: str = Header(default="", alias="X-LLM-Gateway-Token"),
    principal: Principal = Depends(require_workspace_permission("runs:read")),
):
    gateway_token = (llm_gateway_token or "").strip()
    gateway_scope = (
        verify_flowpilot_gateway_session(gateway_token).owner_scope
        if gateway_token else None
    )
    owner_id = gateway_scope or principal.owner_id or hashlib.sha256(
        principal.subject.encode("utf-8")
    ).hexdigest()
    include_all = principal.role == "admin"
    safe_limit = min(max(limit, 1), 100)
    try:
        run = repo.get_run(run_id, owner_id=owner_id, include_all=include_all)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        events = repo.list_run_events(
            run_id, limit=safe_limit, owner_id=owner_id, include_all=include_all
        )
        return {"run_id": run_id, "events": events, "total": len(events)}
    except HTTPException:
        raise
    except Exception:
        logger.exception("run_events_lookup_failed run_id=%s", run_id)
        raise HTTPException(status_code=503, detail="Run execution trace unavailable") from None


@app.get(
    "/api/v1/runs/{run_id}",
    response_model=WorkflowResult,
    tags=["workflows"],
)
def get_run(
    run_id: str,
    llm_gateway_token: str = Header(default="", alias="X-LLM-Gateway-Token"),
    principal: Principal = Depends(require_workspace_permission("runs:read")),
):
    gateway_token = (llm_gateway_token or "").strip()
    gateway_scope = (
        verify_flowpilot_gateway_session(gateway_token).owner_scope
        if gateway_token
        else None
    )
    owner_id = gateway_scope or principal.owner_id or hashlib.sha256(
        principal.subject.encode("utf-8")
    ).hexdigest()
    try:
        result = repo.get_run(
            run_id,
            owner_id=owner_id,
            include_all=principal.role == "admin",
        )

    except Exception:
        logger.exception(
            "run_lookup_failed run_id=%s",
            run_id,
        )

        raise HTTPException(
            status_code=503,
            detail="Run lookup unavailable",
        ) from None

    if not result:
        raise HTTPException(
            status_code=404,
            detail="Run not found",
        )

    return result


@app.post(
    "/api/v1/runs/{run_id}/approval",
    response_model=ApprovalResponse,
    tags=["approvals"],
)
def decide_approval(
    run_id: str,
    request: ApprovalRequest,
    llm_gateway_token: str = Header(default="", alias="X-LLM-Gateway-Token"),
    principal: Principal = Depends(require_workspace_permission("approvals:decide")),
):
    gateway_token = (llm_gateway_token or "").strip()
    gateway_scope = (
        verify_flowpilot_gateway_session(gateway_token).owner_scope
        if gateway_token
        else None
    )
    owner_id = gateway_scope or principal.owner_id or hashlib.sha256(
        principal.subject.encode("utf-8")
    ).hexdigest()
    result = repo.get_run(
        run_id,
        owner_id=owner_id,
        include_all=principal.role == "admin",
    )

    if not result:
        raise HTTPException(
            status_code=404,
            detail="Run not found",
        )

    if result["workflow"] not in {"content", "outreach"}:
        raise HTTPException(
            status_code=400,
            detail="This workflow has no external-impact action requiring approval",
        )

    if result["workflow"] == "content" and request.item_index is None:
        raise HTTPException(
            status_code=422,
            detail="Content drafts must be approved individually. Provide item_index for the draft being reviewed.",
        )
    if result["workflow"] != "content" and request.item_index is not None:
        raise HTTPException(status_code=400, detail="item_index is only supported for content drafts")

    # The authenticated principal determines reviewer identity.
    # The legacy request.reviewer field is deliberately ignored.
    try:
        return repo.create_approval(
            run_id,
            request.decision,
            principal.subject,
            request.note,
            item_index=request.item_index,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Run not found") from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
