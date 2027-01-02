"""Opt-in loopback integration across the pinned offline calibration drafts."""

from __future__ import annotations

import json
import os
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from matrix_hive_driver.driver.bound import BoundDriver, Lease, digest


@contextmanager
def runtime_server(tmp_path):
    with subprocess.Popen(
        [os.environ["MATRIX_RUNTIME_BRIDGE"], str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={"HOME": str(tmp_path), "TMPDIR": str(tmp_path)},
    ) as server:
        try:
            url, token = server.stdout.readline().strip().split()
            assert url.startswith("http://127.0.0.1:")
            yield url, token
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()


def test_runtime_restart_after_driver_receipt(tmp_path):
    if not os.getenv("MATRIX_RUNTIME_BRIDGE") or not os.getenv("MATRIX_HELLO_ROOT"):
        pytest.skip("see docs/hello-dispatch.md for the pinned local dependencies")
    import matrix_os
    from guardian.grant_binding import GrantAuthority
    from matrix_architect.authorized import CompileScope
    from matrix_os.adapters import HttpRuntime
    from matrix_os.cognitive_kernel_v2 import CognitiveKernelV2
    from matrix_os.config import Config
    from matrix_os.maintenance_v2 import MaintenanceCoordinator
    from src.core.reservations import Reservation

    class SequencedRuntime(HttpRuntime):
        def _headers(self):
            return {
                **super()._headers(),
                "X-Matrix-Event-ID": "receipt1",
                "X-Matrix-Expected-Seq": "1",
            }

    fixture = Path(matrix_os.__file__).resolve().parents[1] / "tests/fixtures/hello.json"
    plan = json.loads(fixture.read_text())["plan-ir-v2"]
    hello = Path(os.environ["MATRIX_HELLO_ROOT"]).absolute()
    calls = []
    records = []
    leases = {}
    guard = GrantAuthority(
        tmp_path / "guardian.db",
        "tenant",
        "work",
        "test",
        Mock(return_value=False),
        Mock(return_value=True),
        require_review=False,
    )
    budget = Reservation(tmp_path / "budget.db", "tenant", "work", "logical1", "key1")
    grant = guard.evaluate(plan)
    architect = CompileScope(
        "tenant", "work", "test", grant["grant_id"], guard.inspect, records.append
    )

    def verify(task, graph):
        assert architect.verify(plan, graph, records[0]) == task["graph_digest"]
        return guard.authorize(task, budget=budget.inspect()["grant"])

    def authorize(task):
        assert budget.check(task) == verify(task, run.work_graph)
        leases[task["run_id"]] = Lease(task, grant, run.budget_grant, verify, budget.claim)
        return digest(task)

    def worker(job, task, mapped):
        assert mapped["nodes"][0]["tool"] == "mcp.hello.read"
        assert mapped["nodes"][0]["args"]["proof"]["verifiers"] == ["isolated-stdio-oracle"]
        seconds = (
            datetime.fromisoformat(task["deadline"]) - datetime.now(timezone.utc)
        ).total_seconds()
        assert 1 < seconds <= 30
        result = subprocess.run(
            [
                str(hello / ".venv/bin/python"),
                "-I",
                str(hello / "scripts/hello_calibration.py"),
                "--timeout",
                str(min(10, seconds - 1)),
            ],
            check=True,
            capture_output=True,
            text=True,
            env={"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": os.defpath},
            timeout=seconds,
        )
        report = json.loads(result.stdout)
        assert report["verdict"] == "pass" and report["revision"] == task["revision"]
        calls.append(report["calls_sent"])
        return {
            "run_id": job,
            "binding_digest": digest(task),
            "status": "completed",
            "tokens": 0,
            "tool_calls": report["calls_sent"],
            "artifacts": [report["artifact"]],
        }

    def driver():
        return BoundDriver(
            tmp_path / "driver.db",
            tenant="tenant",
            workspace="work",
            identity="isolated",
            resolve=leases.__getitem__,
            execute=worker,
            stop=Mock(),
        )

    def coordinator():
        # No independent verifier in this test. Never promote a worker report.
        return MaintenanceCoordinator(
            kernel,
            tmp_path / "os.db",
            tenant_id="tenant",
            workspace_id="work",
            verifier=Mock(identity="isolated-stdio-oracle", verify=Mock(return_value={})),
            authorize=authorize,
        )

    def record(runtime, workflow_id, job):
        return runtime.transition(
            workflow_id,
            "running",
            event_type="hive_submitted",
            payload={"hive_run_id": job},
            checkpoint=job,
        )

    with runtime_server(tmp_path) as (url, token):
        runtime = SequencedRuntime("runtime", url, token)
        first = driver()
        kernel = CognitiveKernelV2(
            Config(),
            context=Mock(),
            ai=Mock(plan=Mock(return_value=plan)),
            guardian=Mock(evaluate=Mock(return_value=grant), reasons=Mock(return_value=[])),
            treasury=budget,
            architect=architect,
            runtime=runtime,
            executor=first,
        )
        run = kernel.prepare(plan["goal"])
        budget.attach(run.run_id)
        submit = first.submit_bound

        def interrupt(task, graph):
            receipt = submit(task, graph)
            workflow_id = coordinator().read(run.run_id)["workflow_id"]
            record(runtime, workflow_id, receipt["run_id"])
            raise TimeoutError("lost reply after worker receipt")

        first.submit_bound = interrupt
        with pytest.raises(TimeoutError):
            coordinator().submit(run)
        state = coordinator().read(run.run_id)
        assert "receipt" not in state

    with runtime_server(tmp_path) as (url, token):
        kernel.runtime = SequencedRuntime("runtime", url, token)
        kernel.executor = driver()
        workflow_id = state["workflow_id"]
        task = state["binding"]
        receipt = kernel.executor.lookup(task["effect_key"])
        job = receipt["run_id"]
        assert len({job, workflow_id, run.run_id}) == 3
        assert kernel.executor.submit_bound(task, run.work_graph) == receipt
        assert record(kernel.runtime, workflow_id, job)["run"]["seq"] == 2
        events = kernel.runtime.get("/v1/workflows/" + workflow_id + "/events")["events"]
        assert [e["event_type"] for e in events] == ["created", "hive_submitted"]
        assert events[1]["payload"]["hive_run_id"] == job
        status = kernel.executor.status(job)
        assert status["status"] == "completed" and status["tool_calls"] == 1
        assert kernel.executor.artifacts(job)[0]["digest"] == digest("Hello, stdio World!")
        for _ in range(2):
            final = coordinator().resume(run.run_id)["result"]
            assert final["verdict"] == "uncertain"
            assert final["settlement"] == budget.settle(
                task, tool_calls=status["tool_calls"], tokens=0
            )
        assert budget.inspect()["settlement"]["used_mxu"] == 1
        assert calls == [1]
