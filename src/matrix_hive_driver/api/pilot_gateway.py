"""Opt-in loopback gateway for the bound hello-v1 worker.

Nothing here is active unless ``MATRIX_PILOT_TOKEN`` is set. The worker never
trusts grants sent by a caller. For each submission it reads the policy record
from Guardian and the reservation from Treasury, asks Guardian to authorize the
exact task, compares the graph with Architect's recorded binding and claims the
unit from Treasury. The single tool call is delegated to the isolated MatrixLab
observer. Native Hive dispatch stays disabled.
"""

from __future__ import annotations

import hmac
import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from matrix_hive_driver.driver.bound import BoundDriver, Lease, digest
from matrix_hive_driver.driver.errors import DriverError

PROFILE = "hello-v1"
LOOPBACK = frozenset({"127.0.0.1", "::1"})
PREFIX = "/v1/pilot/"
NAMES = (
    "MATRIX_PILOT_DB",
    "MATRIX_PILOT_TENANT",
    "MATRIX_PILOT_WORKSPACE",
    "MATRIX_PILOT_WORKER_ID",
    "MATRIX_PILOT_STOP_FILE",
    "MATRIX_PILOT_GUARDIAN_URL",
    "MATRIX_PILOT_TREASURY_URL",
    "MATRIX_PILOT_ARCHITECT_URL",
    "MATRIX_PILOT_LAB_URL",
)


class Unavailable(PermissionError):
    """A trusted service did not confirm. The worker must not proceed."""


def call(url: str, token: str, *, body=None, headers=None, timeout: float = 10) -> dict | list:
    """One JSON request to a loopback service. Every failure is a refusal."""
    data = None if body is None else json.dumps(body, allow_nan=False).encode()
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "X-Matrix-Profile": PROFILE,
            "Content-Type": "application/json",
            **(headers or {}),
        },
        method="GET" if data is None else "POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read(1 << 20))
    except (OSError, ValueError) as exc:
        raise Unavailable("service did not confirm") from exc


class Ports:
    """Authenticated clients for the services that hold authority."""

    def __init__(self, values: dict, send=call):
        self.values, self.send = values, send
        self.pending: dict[str, dict] = {}
        self.lock = threading.Lock()

    def _url(self, service: str, path: str) -> tuple[str, str]:
        base = self.values[f"MATRIX_PILOT_{service}_URL"].rstrip("/")
        return base + path, self.values[f"{service.lower()}_token"]

    def _budget_headers(self, run_id: str) -> dict:
        reservation = self.pending[run_id]["reservation"]
        return {
            "X-Matrix-Logical-Run": reservation["logical_run"],
            "Idempotency-Key": reservation["key"],
        }

    def resolve(self, run_id: str) -> Lease:
        """Build the lease from the authorities' own records, never from the caller's grants."""
        with self.lock:
            entry = self.pending[run_id]
        task = entry["task"]
        url, token = self._url("GUARDIAN", f"/v1/pilot/grants/{task['policy_ref']}")
        record = self.send(url, token)
        if record.get("revoked") is not False:
            raise Unavailable("policy revoked")
        url, token = self._url("TREASURY", "/v1/pilot/reservation")
        budget = self.send(url, token, headers=self._budget_headers(run_id))["grant"]
        return Lease(task, record["grant"], budget, self.verify, self.claim)

    def verify(self, task: dict, graph: dict) -> str:
        with self.lock:
            entry = self.pending[task["run_id"]]
        url, token = self._url("TREASURY", "/v1/pilot/reservation")
        budget = self.send(url, token, headers=self._budget_headers(task["run_id"]))["grant"]
        url, token = self._url("GUARDIAN", "/v1/pilot/authorize")
        authorized = self.send(url, token, body={"task": task, "budget": budget})
        url, token = self._url("ARCHITECT", "/v2/pilot/binding")
        binding = self.send(url, token, headers={"X-Matrix-Policy-Grant": task["policy_ref"]})
        if (
            binding.get("graph_digest") != digest(graph)
            or binding.get("plan_digest") != task["plan_digest"]
            or digest(entry["task"]) != digest(task)
        ):
            raise Unavailable("graph differs from the recorded binding")
        return authorized["binding_digest"]

    def claim(self, task: dict) -> bool:
        url, token = self._url("TREASURY", "/v1/pilot/reservation/claim")
        reply = self.send(
            url, token, body={"task": task}, headers=self._budget_headers(task["run_id"])
        )
        return reply.get("claimed") is True

    def execute(self, job: str, task: dict, mapped: dict) -> dict:
        """Delegate the one call to the isolated observer and relay its receipt unchanged."""
        remaining = (
            datetime.fromisoformat(task["deadline"]) - datetime.now(timezone.utc)
        ).total_seconds()
        if remaining <= 1:
            raise TimeoutError("no time left for the isolated call")
        url, token = self._url("LAB", "/hello/observe")
        report = self.send(url, token, body={"job": job, "task": task}, timeout=remaining)
        if (
            not isinstance(report, dict)
            or report.get("run_id") != job
            or report.get("binding_digest") != digest(task)
        ):
            raise Unavailable("observer receipt does not match this job")
        return report


class Submission(BaseModel):
    binding: dict
    graph: dict
    reservation: dict


class Lookup(BaseModel):
    effect_key: str


def settings(env=None):
    """Return the gateway settings, or None when the pilot is off."""
    env = dict(os.environ if env is None else env)
    token = env.get("MATRIX_PILOT_TOKEN", "")
    if not token:
        return None
    if len(token) < 32:
        raise RuntimeError("MATRIX_PILOT_TOKEN must have at least 32 characters")
    values = {"token": token}
    for name in NAMES:
        values[name] = env.get(name, "").strip()
        if not values[name]:
            raise RuntimeError(f"{name} is required when MATRIX_PILOT_TOKEN is set")
    for service in ("guardian", "treasury", "architect", "lab"):
        values[f"{service}_token"] = env.get(f"MATRIX_PILOT_{service.upper()}_TOKEN", token)
    return values


def _bound(request: Request) -> BoundDriver:
    bound = getattr(request.state, "bound_driver", None)
    if not isinstance(bound, BoundDriver):
        raise HTTPException(status_code=403, detail="authenticated driver scope required")
    return bound


router = APIRouter(prefix=PREFIX.rstrip("/"), tags=["pilot"])


@router.post("/runs")
async def submit(body: Submission, request: Request) -> dict:
    """Admit one bound task. The reply returns only after the single call ends."""
    bound, ports = _bound(request), request.state.pilot_ports
    reservation = body.reservation
    run_id = body.binding.get("run_id")
    if (
        not isinstance(run_id, str)
        or set(reservation) != {"logical_run", "key"}
        or not all(isinstance(v, str) and v.strip() for v in reservation.values())
    ):
        raise HTTPException(status_code=403, detail="dispatch rejected")
    with ports.lock:
        ports.pending[run_id] = {"task": body.binding, "reservation": reservation}
    try:
        return await run_in_threadpool(bound.submit_bound, body.binding, body.graph)
    except (KeyError, PermissionError, ValueError, TypeError, DriverError) as exc:
        raise HTTPException(status_code=403, detail="dispatch rejected") from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail="outcome needs reconciliation") from exc


@router.post("/lookup")
def lookup(body: Lookup, request: Request) -> dict:
    """Return the durable receipt for an effect key, or null if it was never accepted."""
    return {"receipt": _bound(request).lookup(body.effect_key)}


def install(app: FastAPI, env=None, send=call) -> bool:
    """Attach the gateway when configured. Return whether it is active."""
    values = settings(env)
    if values is None:
        return False
    ports = Ports(values, send)
    stop_file = Path(values["MATRIX_PILOT_STOP_FILE"])
    bound = BoundDriver(
        Path(values["MATRIX_PILOT_DB"]),
        tenant=values["MATRIX_PILOT_TENANT"],
        workspace=values["MATRIX_PILOT_WORKSPACE"],
        identity=values["MATRIX_PILOT_WORKER_ID"],
        resolve=ports.resolve,
        execute=ports.execute,
        stop=lambda job: None,
    )
    token = values["token"]

    @app.middleware("http")
    async def trusted(request: Request, call_next):
        path = request.url.path
        profiles = request.headers.getlist("X-Matrix-Profile")
        if path.startswith(PREFIX) or (path.startswith("/runs/") and profiles):
            supplied = request.headers.get("Authorization", "")
            client = request.client.host if request.client else ""
            if client not in LOOPBACK or not hmac.compare_digest(
                supplied.encode(), f"Bearer {token}".encode()
            ):
                return JSONResponse({"detail": "pilot authentication required"}, status_code=401)
            if profiles != [PROFILE]:
                return JSONResponse({"detail": "unsupported driver profile"}, status_code=406)
            if stop_file.exists():
                bound.fence()
            request.state.bound_driver = bound
            request.state.pilot_ports = ports
        return await call_next(request)

    app.include_router(router)
    return True
