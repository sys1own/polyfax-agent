"""The local web server: a thin HTTP, SSE and WebSocket skin over the headless services.

It listens on localhost, sends a strict Content-Security-Policy, refuses foreign Host and Origin headers, and
asks for the per-launch access token on every API call, because one of those calls opens a shell.

A hosted port preview (`cloud_preview`) or a named reverse proxy (`allow_origins`) widens the Host and Origin
checks, only when the operator asks. The token stays required, and because the wider set includes addresses that
other people can hold, such a server also refuses requests the browser marks as coming from another site and asks
the terminal socket for a ticket that only this server's own page can read.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from polyfax_agent.schemas.errors import (
    BudgetExhausted,
    CardError,
    IntegrityError,
    LanguageUnavailable,
    PolyfaxError,
    PreflightError,
    ProviderError,
    SecurityError,
    ToolchainFault,
    VaultError,
)
from polyfax_agent.service import sse_v2
from polyfax_agent.service.errors import ServiceError
from polyfax_agent.service.studio import Studio

STATIC = Path(__file__).resolve().parents[1] / "static"
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
       "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; object-src 'none'; base-uri 'none'; "
       "frame-ancestors 'none'; form-action 'self'")
# Hosted port previews that `--allow-cloud-preview` trusts: subdomains of these, never a look-alike suffix.
PREVIEW_DOMAINS = ("cloudshell.dev", "colab.googleusercontent.com", "colab.dev")
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer", "Cross-Origin-Resource-Policy": "same-origin",
}
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_UPLOAD = 2 * 1024 * 1024
_KEY_PATH = "/api/v1/session/api-key"
JOB_WAIT_SECONDS = 2.0  # how long one poll of a planner job waits before answering "still running"


def _is_preview(hostname: str | None) -> bool:
    return bool(hostname) and hostname.endswith(tuple(f".{domain}" for domain in PREVIEW_DOMAINS))


def parse_origin(url: str) -> tuple[str, str]:
    """(origin, hostname) of an `--allow-origin` value such as https://polyfax.example.com:8443."""
    try:
        parsed = urlsplit(url.strip())
        _ = parsed.port  # raises on a port that is not a number
    except ValueError as exc:
        raise ValueError(f"not an origin: {url}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname or "*" in parsed.netloc or "@" in parsed.netloc \
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(f"an allowed origin is http(s)://host[:port] with nothing after it, not {url}")
    return f"{parsed.scheme}://{parsed.netloc.lower()}", parsed.hostname


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectBody(_Body):
    name: str = ""
    parent_id: str | None = None
    provisional_name: bool | None = None


class RepoBody(_Body):
    path: str = ""


class TurnBody(_Body):
    project_id: str
    message: str
    session_id: str | None = None
    extend_run_id: str | None = None


class ImportBody(_Body):
    project_id: str
    design: dict[str, Any]
    request: str = ""
    direct: bool = False


class PatchBody(_Body):
    project_id: str
    assumptions: list[dict[str, Any]] = Field(default_factory=list)
    units: list[dict[str, Any]] = Field(default_factory=list)
    mode: str | None = None
    title: str | None = None
    summary: str | None = None


class SessionBody(_Body):
    project_id: str


class CaseBody(_Body):
    project_id: str
    case_id: str
    expect: dict[str, Any] | None = None
    kind: str | None = None
    drop: bool = False
    replace_if_needed: bool = False


class ConstantBody(_Body):
    project_id: str
    unit: str
    field: str
    value: str


class EscalationBody(_Body):
    project_id: str
    run_id: str
    answer: str


class EnrichBody(_Body):
    run_id: str | None = None


class RunBody(_Body):
    project_id: str
    session_id: str | None = None
    blueprint_digest: str | None = None
    assumptions_digest: str | None = None
    approved_assumption_ids: list[str] = Field(default_factory=list)
    accepted_flag_ids: list[str] = Field(default_factory=list)
    budget_cap_usd: float | None = None
    resume_run_id: str | None = None


class VaultBundleBody(_Body):
    repo_url: str
    branch: str | None = None
    preset: str = "auto"
    project_id: str | None = None
    session_id: str | None = None


class VaultToggleBody(_Body):
    project_id: str
    active_in_planner: bool


class ProjectRepoBundleBody(_Body):
    repo_url: str
    branch: str | None = None
    preset: str = "auto"
    session_id: str | None = None


class ProjectVaultToggleBody(_Body):
    active: bool


class AttachProjectBody(_Body):
    source_project_id: str
    run_id: str | None = None


class HaltBody(_Body):
    action: str


class ExportBody(_Body):
    mode: str


class ApiKeyBody(_Body):
    provider: Literal["deepseek"]
    api_key: SecretStr


def _status(exc: PolyfaxError) -> int:
    if isinstance(exc, (CardError, ServiceError, VaultError, LanguageUnavailable)):
        return exc.http_status
    if isinstance(exc, (IntegrityError, SecurityError)):
        return 422
    if isinstance(exc, ProviderError):
        return 502
    if isinstance(exc, (BudgetExhausted, ToolchainFault)):
        return 409
    if isinstance(exc, PreflightError):
        return 400
    return 409


def _problem(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status,
                        headers=SECURITY_HEADERS)


def create_app(studio: Studio, *, token: str | None = None, hosts: frozenset[str] = LOCAL_HOSTS,
               cloud_preview: bool = False, allow_origins: tuple[str, ...] = ()) -> FastAPI:
    named = [parse_origin(url) for url in allow_origins]
    widened = cloud_preview or bool(named)
    if widened and token is None:
        raise ValueError("a preview or proxy address needs an access token")
    origins = {origin for origin, _ in named}
    trusted_hosts = hosts | {hostname for _, hostname in named}
    socket_ticket = secrets.token_urlsafe(24) if widened else ""
    wss = [f"wss://*.{domain}" for domain in PREVIEW_DOMAINS] if cloud_preview else []
    wss += [f"wss://{origin.partition('://')[2]}" for origin in sorted(origins) if origin.startswith("https://")]
    security_headers = dict(SECURITY_HEADERS)
    if wss:
        local = "ws://localhost:*"
        security_headers["Content-Security-Policy"] = CSP.replace(local, " ".join([local, *wss]))

    app = FastAPI(title="Polyfax workspace", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.studio = studio

    def cookie_name(port: int | None) -> str:
        return f"polyfax_token_{port or 80}"

    def host_ok(header: str) -> bool:
        try:
            name = urlsplit("//" + header).hostname
        except ValueError:
            return False
        return name in trusted_hosts or (cloud_preview and _is_preview(name))

    def origin_ok(origin: str | None, host: str) -> bool:
        if origin is None:
            return True
        try:
            parsed = urlsplit(origin)
            if parsed.netloc == host or f"{parsed.scheme}://{parsed.netloc.lower()}" in origins:
                return True
            # A preview proxy may pass the request on under a local Host while Origin is the preview address.
            return cloud_preview and parsed.scheme == "https" and _is_preview(parsed.hostname) \
                and urlsplit("//" + host).hostname in LOCAL_HOSTS
        except ValueError:
            return False

    def same_site_ok(headers) -> bool:
        """Another preview subdomain can be same-site, so cookies alone do not show which page is asking."""
        return not widened or headers.get("sec-fetch-site", "same-origin") in ("same-origin", "none")

    def token_ok(cookies: dict[str, str], headers, port: int | None) -> bool:
        if token is None:
            return True
        offered = headers.get("x-polyfax-token") or cookies.get(cookie_name(port)) or ""
        return secrets.compare_digest(offered.encode(), token.encode())

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = request.headers.get("host", "")
        if not host_ok(host):
            return _problem(403, "FOREIGN_HOST", "this server answers only to localhost"
                            if not widened else "this server does not answer to that address")
        api = request.url.path.startswith("/api/")
        if not origin_ok(request.headers.get("origin"), host) or (api and not same_site_ok(request.headers)):
            return _problem(403, "FOREIGN_ORIGIN", "cross-origin requests are refused")
        if api and \
                not token_ok(request.cookies, request.headers, request.url.port):
            return _problem(401, "TOKEN_REQUIRED", "open the link that `polyfax serve` printed")
        try:
            response = await call_next(request)
        except Exception as exc:  # never a bare traceback to the browser
            return _problem(500, "INTERNAL_ERROR", f"{type(exc).__name__}: {exc}"[:400])
        for name, value in security_headers.items():
            response.headers[name] = value
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(PolyfaxError)
    async def refused(_: Request, exc: PolyfaxError):
        return _problem(_status(exc), getattr(exc, "code", type(exc).__name__), str(exc)[:1200])

    @app.exception_handler(RequestValidationError)
    async def malformed(request: Request, exc: RequestValidationError):
        if request.url.path == _KEY_PATH:  # a validation message could repeat what was sent
            return _problem(400, "MALFORMED_REQUEST", 'send {"provider": "deepseek", "api_key": "..."}')
        first = exc.errors()[0]
        return _problem(400, "MALFORMED_REQUEST", f"{'.'.join(str(p) for p in first['loc'])}: {first['msg']}")

    # ---- page and assets --------------------------------------------------------------------------------

    @app.get("/")
    def index(request: Request):
        offered = request.query_params.get("token")
        if token is not None and offered is not None:
            if not secrets.compare_digest(offered.encode(), token.encode()):
                return _problem(401, "TOKEN_REQUIRED", "that link is from an earlier launch")
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(cookie_name(request.url.port), token, httponly=True, samesite="strict", path="/")
            return response
        return FileResponse(STATIC / "index.html", media_type="text/html")

    @app.get("/favicon.ico")
    def favicon():
        return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # ---- capabilities and projects ----------------------------------------------------------------------

    @app.get("/api/v1/capabilities")
    def capabilities():
        found = studio.capabilities()
        return {**found, "socket_ticket": socket_ticket} if widened else found

    @app.post(_KEY_PATH)
    def set_api_key(body: ApiKeyBody):
        return studio.set_api_key(body.api_key.get_secret_value())

    @app.delete(_KEY_PATH)
    def clear_api_key():
        return studio.clear_api_key()

    @app.get("/api/v1/projects")
    def projects():
        return {"projects": studio.projects()}

    @app.post("/api/v1/projects")
    def create_project(body: ProjectBody):
        return studio.create_project(body.name, body.parent_id, provisional_name=body.provisional_name)

    @app.get("/api/v1/projects/{project_id}")
    def project(project_id: str):
        return studio.project(project_id)

    @app.patch("/api/v1/projects/{project_id}")
    def rename(project_id: str, body: ProjectBody):
        return studio.store.update(project_id, name=body.name.strip()[:120] or "Untitled project",
                                   provisional_name=False)

    @app.delete("/api/v1/projects/{project_id}")
    def trash(project_id: str):
        studio.trash(project_id)
        return {"trashed": project_id}

    @app.post("/api/v1/projects/{project_id}/restore")
    def restore(project_id: str):
        return studio.store.restore(project_id)

    @app.post("/api/v1/projects/{project_id}/uploads")
    async def upload(project_id: str, file: Annotated[UploadFile, File()]):
        data = await file.read(_MAX_UPLOAD + 1)
        await asyncio.to_thread(studio.plans.upload, project_id, file.filename or "", data)
        return studio.context_view(project_id)

    @app.delete("/api/v1/projects/{project_id}/uploads/{name}")
    def remove_upload(project_id: str, name: str):
        studio.plans.remove_upload(project_id, name)
        return studio.context_view(project_id)

    @app.post("/api/v1/projects/{project_id}/repo")
    def attach_repo(project_id: str, body: RepoBody):
        studio.plans.attach_repo(project_id, body.path.strip())
        return studio.context_view(project_id)

    # ---- project-scoped context vault -------------------------------------------------------------------

    @app.get("/api/v1/projects/{project_id}/vault")
    def project_vault_list(project_id: str):
        return studio.vault.project_vault(project_id)

    @app.post("/api/v1/projects/{project_id}/vault/repos")
    def project_vault_bundle_repo(project_id: str, body: ProjectRepoBundleBody):
        return studio.vault.bundle(body.repo_url, branch=body.branch, preset=body.preset,
                                   project_id=project_id, session_id=body.session_id)

    @app.get("/api/v1/projects/{project_id}/vault/repos/{vault_id}/preview")
    def project_vault_preview_repo(project_id: str, vault_id: str):
        return studio.vault.read(project_id, vault_id)

    @app.patch("/api/v1/projects/{project_id}/vault/repos/{vault_id}")
    def project_vault_toggle_repo(project_id: str, vault_id: str, body: ProjectVaultToggleBody):
        return studio.vault.set_active(project_id, vault_id, body.active)

    @app.delete("/api/v1/projects/{project_id}/vault/repos/{vault_id}")
    def project_vault_remove_repo(project_id: str, vault_id: str):
        return studio.vault.remove(project_id, vault_id)

    @app.post("/api/v1/projects/{project_id}/vault/projects")
    def project_vault_attach_project(project_id: str, body: AttachProjectBody):
        return studio.vault.attach_project(project_id, body.source_project_id, run_id=body.run_id)

    @app.patch("/api/v1/projects/{project_id}/vault/projects/{source_project_id}")
    def project_vault_toggle_project(project_id: str, source_project_id: str, body: ProjectVaultToggleBody):
        return studio.vault.toggle_attached_project(project_id, source_project_id, body.active)

    @app.get("/api/v1/projects/{project_id}/vault/projects/{source_project_id}/preview")
    def project_vault_preview_project(project_id: str, source_project_id: str):
        return studio.vault.preview_attached_project(project_id, source_project_id)

    @app.delete("/api/v1/projects/{project_id}/vault/projects/{source_project_id}")
    def project_vault_detach_project(project_id: str, source_project_id: str):
        return studio.vault.detach_project(project_id, source_project_id)

    # ---- context vault (legacy-compatible paths, declared before plan-session routes) -------------------

    @app.get("/api/v1/plan/vault")
    def vault_list(project_id: str):
        return studio.vault.listing(project_id)

    @app.post("/api/v1/plan/vault/bundle-github")
    def vault_bundle(body: VaultBundleBody):
        return studio.vault.bundle(body.repo_url, branch=body.branch, preset=body.preset,
                                   project_id=body.project_id, session_id=body.session_id)

    @app.get("/api/v1/plan/vault/{vault_id}")
    def vault_read(vault_id: str, project_id: str):
        return studio.vault.read(project_id, vault_id)

    @app.patch("/api/v1/plan/vault/{vault_id}")
    def vault_toggle(vault_id: str, body: VaultToggleBody):
        return studio.vault.set_active(body.project_id, vault_id, body.active_in_planner)

    @app.delete("/api/v1/plan/vault/{vault_id}")
    def vault_remove(vault_id: str, project_id: str):
        return studio.vault.remove(project_id, vault_id)

    # ---- planning (never builds) ------------------------------------------------------------------------

    def running(job_id: str, project_id: str | None = None) -> JSONResponse:
        body: dict[str, Any] = {"job_id": job_id, "job_state": "running"}
        if project_id:
            body["last_event_id"] = studio.broker.latest(project_id)
            try:
                body["planner_budget"] = studio.plans.planner_budget_snapshot(project_id)
            except PolyfaxError:
                pass
        return JSONResponse(body, status_code=202)

    def planned(request: Request, work: Callable[[], Any], *, project_id: str | None = None):
        """Answer in this request, or, when the caller asks with `Prefer: respond-async`, hand back a job."""
        if "respond-async" not in request.headers.get("prefer", ""):
            return work()
        return running(studio.jobs.start(work, project_id=project_id), project_id)

    @app.get("/api/v1/plan/jobs/{job_id}")
    def plan_job(job_id: str):
        job = studio.jobs.get(job_id)
        if job is None:
            return _problem(404, "UNKNOWN_JOB", "that planner request is not known to this server")
        if not job.finished.wait(JOB_WAIT_SECONDS):
            return running(job_id, job.project_id)
        if job.error is not None:
            raise job.error  # the same answer the request itself would have given
        return job.result

    @app.post("/api/v1/plan/chat")
    def chat(body: TurnBody, request: Request):
        return planned(request, lambda: studio.plans.turn(body.project_id, body.message, session_id=body.session_id,
                                                          extend_run_id=body.extend_run_id),
                       project_id=body.project_id)

    @app.post("/api/v1/plan/direct")
    def direct(body: TurnBody, request: Request):
        return planned(request, lambda: studio.plans.turn(body.project_id, body.message, session_id=body.session_id,
                                                          direct=True, extend_run_id=body.extend_run_id),
                       project_id=body.project_id)

    @app.post("/api/v1/plan/import")
    def import_design(body: ImportBody):
        return studio.plans.import_design(body.project_id, body.design, body.request, body.direct)

    @app.get("/api/v1/plan/{session_id}")
    def card(session_id: str, project_id: str):
        return studio.plans.card(project_id, session_id)

    @app.patch("/api/v1/plan/{session_id}/card")
    def patch_card(session_id: str, body: PatchBody):
        changes = body.model_dump(exclude={"project_id"}, exclude_none=True)
        return studio.plans.patch(body.project_id, session_id, changes)

    @app.post("/api/v1/plan/{session_id}/case")
    def correct_case(session_id: str, body: CaseBody, request: Request):
        return planned(request, lambda: studio.plans.correct_case(
            body.project_id, session_id, body.case_id, expect=body.expect, kind=body.kind, drop=body.drop,
            replace_if_needed=body.replace_if_needed), project_id=body.project_id)

    @app.post("/api/v1/plan/{session_id}/replace")
    def replace_cases(session_id: str, body: SessionBody, request: Request):
        return planned(request, lambda: studio.plans.replace_cases(body.project_id, session_id),
                       project_id=body.project_id)

    @app.post("/api/v1/plan/{session_id}/confirm-constant")
    def confirm_constant(session_id: str, body: ConstantBody, request: Request):
        return planned(request, lambda: studio.plans.confirm_constant(
            body.project_id, session_id, body.unit, body.field, body.value), project_id=body.project_id)

    @app.post("/api/v1/plan/{session_id}/reaudit")
    def reaudit(session_id: str, body: SessionBody):
        return studio.plans.reaudit(body.project_id, session_id)

    @app.post("/api/v1/plan/{session_id}/escalation")
    def escalation(session_id: str, body: EscalationBody, request: Request):
        return planned(request, lambda: studio.plans.escalation(body.project_id, session_id, body.run_id,
                                                                body.answer),
                       project_id=body.project_id)

    @app.post("/api/v1/projects/{project_id}/enrich-oracles")
    def enrich_oracles(project_id: str, body: EnrichBody, request: Request):
        return planned(request, lambda: studio.enrich_oracles(project_id, body.run_id), project_id=project_id)

    # ---- runs -------------------------------------------------------------------------------------------

    @app.post("/api/v1/runs")
    def launch(body: RunBody):
        return studio.runs.launch(
            body.project_id, session_id=body.session_id, blueprint_digest=body.blueprint_digest,
            assumptions_digest=body.assumptions_digest, approved_assumption_ids=body.approved_assumption_ids,
            budget_cap_usd=body.budget_cap_usd, resume_run_id=body.resume_run_id,
            accepted_flag_ids=body.accepted_flag_ids)

    @app.post("/api/v1/runs/{run_id}/stop")
    def stop_run(run_id: str):
        return studio.runs.stop_run(run_id)

    @app.post("/api/v1/runs/{run_id}/pause")
    def pause_run(run_id: str):
        return studio.runs.pause_run(run_id)

    base = "/api/v1/projects/{project_id}/runs/{run_id}"

    @app.get(base)
    def run_view(project_id: str, run_id: str):
        return studio.run(project_id, run_id)

    @app.post(base + "/halt")
    def halt(project_id: str, run_id: str, body: HaltBody):
        return studio.runs.halt(project_id, run_id, body.action)

    @app.get(base + "/audit")
    def audit(project_id: str, run_id: str):
        return studio.store.audit(project_id, run_id)

    @app.post(base + "/verify")
    def verify(project_id: str, run_id: str):
        return studio.store.verify(project_id, run_id)

    @app.get(base + "/files")
    def files(project_id: str, run_id: str):
        return studio.store.files(project_id, run_id)

    @app.get(base + "/file")
    def read_file(project_id: str, run_id: str, path: str):
        return studio.store.read_file(project_id, run_id, path)

    @app.get(base + "/diff")
    def diff(project_id: str, run_id: str):
        return studio.store.diff(project_id, run_id)

    @app.get(base + "/documents/{kind}")
    def document(project_id: str, run_id: str, kind: str):
        return studio.store.document(project_id, run_id, kind)

    @app.get(base + "/evidence")
    def evidence(project_id: str, run_id: str):
        return studio.store.evidence(project_id, run_id)

    @app.post(base + "/spec")
    def refresh_spec(project_id: str, run_id: str):
        return studio.plans.refresh_spec(project_id, run_id)

    @app.post(base + "/export")
    def export(project_id: str, run_id: str, body: ExportBody):
        return studio.store.export(project_id, run_id, body.mode)

    @app.get(base + "/export/{name}")
    def download(project_id: str, run_id: str, name: str):
        return FileResponse(studio.store.export_path(project_id, run_id, name), filename=name,
                            media_type="application/octet-stream")

    # ---- live events ------------------------------------------------------------------------------------

    @app.get("/api/v1/projects/{project_id}/events")
    def events(project_id: str, request: Request, after: int = 0, follow: bool = True) -> Response:
        studio.store.path(project_id)
        last = request.headers.get("last-event-id", "")
        start = max(after, int(last)) if last.isdigit() else after
        return StreamingResponse(studio.broker.stream(project_id, start, follow=follow),
                                 media_type="text/event-stream", headers=dict(sse_v2.HEADERS))

    # ---- terminal ---------------------------------------------------------------------------------------

    @app.websocket("/api/v1/terminal/ws")
    async def terminal(socket: WebSocket, project_id: str = "", cols: int = 100, rows: int = 12,
                       ticket: str = "") -> None:
        host = socket.headers.get("host", "")
        # Browsers send no Sec-Fetch-Site on a socket. Only this page holds the ticket, and no page can set a
        # header on a socket, so a client that sends the token header already knows the token.
        ticket_ok = not widened or "x-polyfax-token" in socket.headers \
            or secrets.compare_digest(ticket.encode(), socket_ticket.encode())
        if not (host_ok(host) and origin_ok(socket.headers.get("origin"), host) and same_site_ok(socket.headers)
                and ticket_ok and token_ok(socket.cookies, socket.headers, socket.url.port)):
            await socket.close(code=4403)
            return
        try:
            where = studio.store.path(project_id) if project_id else None
        except PolyfaxError:
            where = None
        await socket.accept()
        session = studio.terminals.open(where, cols, rows)
        if session is None:
            await socket.send_text("\r\nToo many terminals are open. Close one and try again.\r\n")
            await socket.close(code=4429)
            return

        async def pump() -> None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while True:
                chunk = await asyncio.to_thread(session.read, 0.25)
                if chunk is None:
                    await socket.close()
                    return
                if chunk:
                    await socket.send_text(decoder.decode(chunk))

        reader = asyncio.create_task(pump())
        try:
            while True:
                message = json.loads(await socket.receive_text())
                if message.get("type") == "input":
                    await asyncio.to_thread(session.write, str(message.get("data", "")))
                elif message.get("type") == "resize":
                    session.resize(int(message.get("cols", 100)), int(message.get("rows", 12)))
        except (WebSocketDisconnect, RuntimeError, ValueError, TypeError, AttributeError):
            pass
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            await asyncio.to_thread(studio.terminals.release, session)

    return app
