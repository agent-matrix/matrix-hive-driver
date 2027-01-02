from __future__ import annotations

import uuid
from dataclasses import asdict

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from matrix_hive_driver.api.schemas import (
    ArtifactModel,
    DriverEventModel,
    RunRequestModel,
    RunStatusModel,
    WorkGraphRunRequestModel,
)
from matrix_hive_driver.driver.bound import BoundDriver
from matrix_hive_driver.driver.config import settings
from matrix_hive_driver.driver.errors import (
    BudgetExceeded,
    DriverError,
    DriverRuntimeError,
    PolicyViolation,
)
from matrix_hive_driver.driver.hive_driver import HiveDriver
from matrix_hive_driver.driver.interfaces import BudgetGrant, PolicyGrant, RunRequest
from matrix_hive_driver.observability.logging import configure_logging
from matrix_hive_driver.observability.metrics import configure_metrics
from matrix_hive_driver.observability.tracing import configure_tracing

app = FastAPI(title="matrix-hive-driver", version="0.1.0")
driver = HiveDriver()


@app.on_event("startup")
def _startup() -> None:
    configure_logging(settings.log_level)
    configure_tracing()
    configure_metrics()


@app.get("/health")
def health() -> dict:
    return {"ok": True, "service": "matrix-hive-driver"}


@app.post("/runs", response_model=dict)
def create_run(req: RunRequestModel, request: Request) -> dict:
    if _profile(request) is not None:
        raise HTTPException(status_code=405, detail="unsupported profile operation")
    try:
        pg = PolicyGrant(**req.policy_grant.model_dump())
        bg = BudgetGrant(**req.budget_grant.model_dump())
        trace = dict(req.trace or {})
        trace.setdefault("matrix_run_id", str(uuid.uuid4()))

        rr = RunRequest(
            plan_ir=req.plan_ir,
            policy_grant=pg,
            budget_grant=bg,
            workspace=req.workspace,
            trace=trace,
            tenant=req.tenant,
        )
        hive_run_id = driver.submit(rr)
        return {"run_id": hive_run_id, "trace": trace}
    except (PolicyViolation, BudgetExceeded) as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except (DriverRuntimeError, DriverError) as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


def _profile(request: Request, job: str = "") -> BoundDriver | None:
    profiles = request.headers.getlist("X-Matrix-Profile")
    bound = getattr(request.state, "bound_driver", None)
    if not profiles and not job.startswith("bnd_") and bound is None:
        return None
    if profiles and profiles != ["hello-v1"]:
        raise HTTPException(status_code=406, detail="unsupported driver profile")
    if not profiles or not isinstance(bound, BoundDriver):
        raise HTTPException(status_code=403, detail="authenticated driver scope required")
    return bound


@app.post("/v2/runs", response_model=dict)
async def create_workgraph_run(req: WorkGraphRunRequestModel, request: Request) -> dict:
    bound = _profile(request)
    if bound is not None:
        try:
            return await run_in_threadpool(bound.submit_projection, await request.json())
        except (KeyError, PermissionError, ValueError, TypeError, DriverError) as exc:
            raise HTTPException(status_code=403, detail="dispatch rejected") from exc
    return await run_in_threadpool(_legacy_workgraph, req)


def _legacy_workgraph(req: WorkGraphRunRequestModel) -> dict:
    try:
        pg = PolicyGrant(**req.policy_grant.model_dump())
        bg = BudgetGrant(**req.budget_grant.model_dump())
        trace = dict(req.trace or {})
        trace.setdefault("matrix_run_id", str(uuid.uuid4()))
        hive_run_id = driver.submit_work_graph(
            work_graph=req.work_graph,
            policy_grant=pg,
            budget_grant=bg,
            workspace=req.workspace,
            trace=trace,
            tenant=req.tenant,
        )
        return {"run_id": hive_run_id, "trace": trace, "input_contract": "work-graph-v1"}
    except (PolicyViolation, BudgetExceeded) as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except (DriverRuntimeError, DriverError) as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/runs/{run_id}", response_model=RunStatusModel)
def get_status(run_id: str, request: Request) -> RunStatusModel | JSONResponse:
    bound = _profile(request, run_id)
    if bound is not None:
        try:
            return JSONResponse(bound.status(run_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="unknown job") from exc
    try:
        s = driver.status(run_id)
        return RunStatusModel(**asdict(s))
    except DriverError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/runs/{run_id}/events", response_model=list[DriverEventModel])
def get_events(run_id: str, request: Request) -> list[DriverEventModel]:
    if _profile(request, run_id) is not None:
        raise HTTPException(status_code=405, detail="unsupported profile operation")
    try:
        return [DriverEventModel(**asdict(ev)) for ev in driver.stream_events(run_id)]
    except DriverError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/runs/{run_id}/artifacts", response_model=list[ArtifactModel])
def get_artifacts(run_id: str, request: Request) -> list[ArtifactModel] | JSONResponse:
    bound = _profile(request, run_id)
    if bound is not None:
        try:
            return JSONResponse(bound.artifacts(run_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="unknown job") from exc
    try:
        arts = driver.artifacts(run_id)
        return [ArtifactModel(**asdict(a)) for a in arts]
    except DriverError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/runs/{run_id}/cancel", response_model=dict)
def cancel(run_id: str, request: Request) -> dict | JSONResponse:
    bound = _profile(request, run_id)
    if bound is not None:
        try:
            bound.cancel(run_id)
            return {"ok": True}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="unknown job") from exc
    try:
        driver.cancel(run_id)
        return {"ok": True}
    except DriverError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/runs/{run_id}/rollback", response_model=dict)
def rollback(run_id: str, request: Request) -> dict:
    if _profile(request, run_id) is not None:
        raise HTTPException(status_code=405, detail="unsupported profile operation")
    try:
        driver.rollback(run_id)
        return {"ok": True}
    except DriverError as e:
        raise HTTPException(status_code=501, detail=str(e)) from e


def main() -> None:
    import uvicorn

    uvicorn.run(
        "matrix_hive_driver.api.app:app",
        host=settings.driver_host,
        port=settings.driver_port,
        reload=False,
    )


from matrix_hive_driver.api.pilot_gateway import install as _install_pilot_gateway  # noqa: E402

PILOT_ENABLED = _install_pilot_gateway(app)  # Off unless MATRIX_PILOT_TOKEN is set
