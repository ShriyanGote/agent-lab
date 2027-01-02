"""Loopback approval service. Use Tailscale Serve for remote HTTPS."""

import hmac
import logging
import re
import secrets
import socket
import sys
import threading
import time
from contextlib import asynccontextmanager
from importlib.resources import files
from urllib.parse import urlsplit
from uuid import UUID

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .approvals import Inbox
from .evaluation import EvaluationCancelled, Evaluations
from .tasks import TaskQueue

PORT = 8787
LOCAL = f"http://127.0.0.1:{PORT}"


def valid_origin(value: str) -> str:
    if value == LOCAL:
        return value
    if not re.fullmatch(r"https://[a-z0-9.-]+\.ts\.net:[0-9]{1,5}", value):
        raise ValueError("Use https://machine.tailnet.ts.net:8443 without a path.")
    if urlsplit(value).port in (None, 0, 443):
        raise ValueError("Use a separate HTTPS port such as 8443.")
    return value


def create_app(queue: TaskQueue, token: str, origin: str = LOCAL, auto_limit: int = 0):
    if len(token) < 24 or not token.isascii() or not 0 <= auto_limit <= 20:
        raise ValueError("Invalid dashboard credentials or daily allowance.")
    inbox = Inbox(queue)
    evaluations = Evaluations(queue)
    host = urlsplit(valid_origin(origin)).netloc
    page = files("agent_lab").joinpath("dashboard.html").read_text(encoding="utf-8")

    @asynccontextmanager
    async def lifespan(app):
        stop = threading.Event()
        started = time.time()

        def work():
            while not stop.is_set():
                try:
                    if inbox.work_once(auto_limit, started):
                        continue
                except Exception as exc:
                    logging.error("Dashboard worker error: %s", type(exc).__name__)
                stop.wait(1)

        def evaluate():
            # Separate from approvals, which expire while a long check runs.
            attempted = set()
            while not stop.wait(1):
                try:
                    for rid in evaluations.waiting(started):
                        if rid not in attempted and not stop.is_set():
                            attempted.add(rid)
                            evaluations.evaluate(rid, stop.is_set)
                except EvaluationCancelled:
                    return
                except Exception as exc:
                    logging.error("Evaluation error: %s", type(exc).__name__)

        workers = [
            threading.Thread(target=work, name="approval-worker"),
            threading.Thread(target=evaluate, name="evaluation-worker"),
        ]
        for worker in workers:
            worker.start()
        try:
            yield
        finally:
            stop.set()
            for worker in workers:
                worker.join()

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # The origin is configured by the host owner, never inferred from a proxy.
        if request.headers.get("host") != host:
            return JSONResponse({"error": "Wrong dashboard host"}, status_code=403)
        if request.url.path != "/":
            if request.headers.get("origin", origin) != origin or (
                request.method != "GET" and request.headers.get("origin") != origin
            ):
                return JSONResponse({"error": "Wrong origin"}, status_code=403)
            if not hmac.compare_digest(
                request.headers.get("authorization", "").encode(),
                f"Bearer {token}".encode(),
            ):
                return JSONResponse({"error": "Sign in again"}, status_code=401)
        nonce = secrets.token_urlsafe(18)
        request.state.nonce = nonce
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    f"default-src 'none'; script-src 'nonce-{nonce}'; "
                    f"style-src 'nonce-{nonce}'; connect-src 'self'; "
                    "frame-ancestors 'none'; form-action 'none'; base-uri 'none'"
                ),
            }
        )
        return response

    @app.get("/")
    def home(request: Request):
        return HTMLResponse(page.replace("NONCE_VALUE", request.state.nonce))

    @app.get("/requests")
    def requests():
        data = inbox.snapshot()
        for item in data["items"]:
            if item["scope"] and item["state"] == "completed":
                if result := evaluations.brief(item["id"]):
                    item["evaluation"] = result
        return {**data, "limit": auto_limit}

    @app.get("/evaluations/{rid}")
    def evaluation(rid: UUID):
        try:
            return evaluations.result(str(rid))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    @app.get("/reviews/{rid}")
    def review(rid: UUID):
        try:
            return inbox.review(str(rid))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    @app.post("/requests/{rid}/{decision}")
    def decide(rid: UUID, decision: str):
        if decision not in ("approve", "reject"):
            return JSONResponse({"error": "Unknown decision"}, status_code=400)
        try:
            inbox.decide(str(rid), decision == "approve")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        return {"ok": True}

    return app


def serve(origin, auto_limit):
    if not sys.stdout.isatty():
        raise ValueError("Launch the dashboard in a private interactive terminal.")
    token = secrets.token_urlsafe(24)
    app = create_app(TaskQueue(), token, origin, auto_limit)
    # Reserve the port before starting any worker. A second invocation must
    # never process queued requests under a different allowance.
    try:
        listener = socket.create_server(("127.0.0.1", PORT))
    except OSError as exc:
        raise ValueError(f"Cannot listen on 127.0.0.1:{PORT}. Is it in use?") from exc
    with listener:
        print(f"Open {origin}\nPrivate dashboard key (changes on restart): {token}")
        print(f"Daily automatic text allowance: {auto_limit}. Keep this terminal open.")
        config = uvicorn.Config(app, proxy_headers=False, access_log=False)
        uvicorn.Server(config).run(sockets=[listener])
