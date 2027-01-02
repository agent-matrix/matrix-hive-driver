"""Lost receipts, scoped retries and fail-closed admission."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from matrix_hive_driver.api.app import app
from matrix_hive_driver.driver.bound import READ, REVISION, BoundDriver, Lease, digest


def test_profile_has_no_unscoped_fallback():
    response = TestClient(app).get("/runs/bnd_test", headers={"X-Matrix-Profile": "hello-v1"})
    assert response.status_code == 403


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def fixture():
    step = {
        "node_id": "s",
        "kind": "capability",
        "capability": READ,
        "objective": "Invoke hello with {}",
        "risk": "low",
        "depends_on": [],
        "proof": {
            "success_criteria": ["Exact text Hello, stdio World!"],
            "verifiers": ["isolated-stdio-oracle"],
        },
    }
    graph = {
        "schema_version": "1.0",
        "graph_id": "g",
        "plan_id": "p",
        "goal": "check",
        "nodes": [step],
        "execution_policy": {
            "authority": "matrix-os",
            "requires_policy_grant": True,
            "requires_budget_grant": True,
            "verification_required": True,
        },
    }
    p = {
        "grant_id": "pg",
        "plan_id": "p",
        "decision": "require_sandbox",
        "allowed_capabilities": [READ],
        "expires_at": (NOW + timedelta(seconds=30)).isoformat(),
    }
    b = {
        "grant_id": "bg",
        "plan_id": "p",
        "max_mxu": 1,
        "max_tokens": 0,
        "max_runtime_seconds": 30,
        "hard_stop": True,
        "limits": {"max_tool_calls": 1},
    }
    task = {
        "type": "matrix.task.v1",
        "target_ref": "fixture://hello/stdio",
        "capability": READ,
        "revision": REVISION,
        "tool": "hello",
        "transport": "stdio",
        "arguments": {},
        "sandbox_required": True,
        "max_mxu": 1,
        "max_tokens": 0,
        "max_tool_calls": 1,
        "task_id": "s",
        "step_id": "s",
        "tenant_id": "t",
        "workspace_id": "w",
        "run_id": "r",
        "worker": "worker",
        "trace_id": "tr",
        "effect_key": digest(["t", "w", "r", "s"]),
        "policy_ref": "pg",
        "budget_ref": "bg",
        "graph_id": "g",
        "graph_digest": digest(graph),
        "plan_id": "p",
        "grants_digest": digest([p, b]),
        "issued_at": NOW.isoformat(),
        "deadline": p["expires_at"],
    }
    return graph, Lease(
        task, p, b, Mock(side_effect=lambda task, _graph: digest(task)), Mock(return_value=True)
    )


def response(job, task, _mapped):
    return {
        "run_id": job,
        "binding_digest": digest(task),
        "status": "completed",
        "tool_calls": 1,
        "tokens": 0,
        "artifacts": [{"ref": "fixture://hello/response", "text": "Hello, stdio World!"}],
    }


def setup_driver(tmp_path, lease, tenant="t"):
    return BoundDriver(
        tmp_path / "driver.db",
        tenant=tenant,
        workspace="w",
        identity="worker",
        resolve=Mock(return_value=lease),
        execute=Mock(side_effect=response),
        stop=Mock(),
        clock=Mock(return_value=NOW),
    )


@pytest.mark.parametrize(
    "change",
    [
        "node",
        "expired",
        "zero",
        "token",
        "bool",
        "target",
        "revision",
        "scope",
        "deadline",
        "decision",
        "proof",
        "fence",
        "sandbox",
        "grant",
    ],
)
def test_fail_before_any_admission(tmp_path, change):
    graph, lease = fixture()
    driver = setup_driver(tmp_path, lease)
    task = lease.task
    if change == "node":
        graph["nodes"].append(dict(graph["nodes"][0], node_id="extra", capability="repo.write"))
        task["graph_digest"] = digest(graph)
    if change == "expired":
        driver.clock.return_value += timedelta(seconds=30)
    if change == "zero":
        lease.budget["limits"]["max_tool_calls"] = 0
    if change == "token":
        task["max_tokens"] = 1
    if change == "bool":
        task["max_mxu"] = True
    if change == "target":
        task["target_ref"] = "other"
    if change == "revision":
        task["revision"] = "head"
    if change == "scope":
        task["tenant_id"] = "other"
    if change == "deadline":
        lease.budget["max_runtime_seconds"] = 1
    if change == "decision":
        lease.policy["decision"] = "deny"
    if change == "proof":
        graph["nodes"][0]["proof"]["verifiers"] = ["changed"]
    if change == "fence":
        driver.fence()
    if change == "sandbox":
        lease.verify.side_effect = PermissionError
    if change == "grant":
        lease.policy["forbidden_capabilities"] = [READ]
    task["grants_digest"] = digest([lease.policy, lease.budget])
    with pytest.raises(PermissionError):
        driver.submit_bound(task, graph)
    driver.execute.assert_not_called()
    lease.claim.assert_not_called()
    assert driver.lookup(task["effect_key"]) is None


def test_replay_and_race(tmp_path):
    graph, lease = fixture()
    driver = setup_driver(tmp_path, lease)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(lambda _: driver.submit_bound(lease.task, graph), range(2))
    assert a == b
    assert a["run_id"] != "r"
    driver.execute.assert_called_once()
    lease.claim.assert_called_once()
    task = driver.execute.call_args.args[1]
    assert task["deadline"] == lease.task["deadline"]
    assert (
        driver.execute.call_args.args[2]["nodes"][0]["args"]["proof"] == graph["nodes"][0]["proof"]
    )
    other = setup_driver(tmp_path, lease)
    assert other.submit_bound(task, graph) == a
    job = a["run_id"]
    assert "artifacts" not in other.status(job)
    assert other.artifacts(job)[0]["text"] == "Hello, stdio World!"
    with pytest.raises(KeyError):
        setup_driver(tmp_path, lease, tenant="other").status(job)
    with pytest.raises(PermissionError):
        other.submit_bound(dict(task, trace_id="new"), graph)
    other.execute.assert_not_called()


def test_interrupted_worker_requires_reconciliation(tmp_path):
    graph, lease = fixture()
    driver = setup_driver(tmp_path, lease)
    driver.execute.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        driver.submit_bound(lease.task, graph)
    restarted = setup_driver(tmp_path, lease)
    receipt = restarted.lookup(lease.task["effect_key"])
    job = receipt["run_id"]
    assert restarted.submit_bound(lease.task, graph) == receipt
    restarted.execute.assert_not_called()
    restarted.cancel(job)
    assert restarted.status(job)["tool_calls"] is None
    result = response(job, lease.task, None)
    with pytest.raises(PermissionError):
        restarted.finish(job, dict(result, binding_digest="forged"))
    restarted.finish(job, result)
    restarted.finish(job, result)
    assert restarted.status(job)["status"] == "cancelled"
    assert restarted.status(job)["used_mxu"] == 1
    with pytest.raises(PermissionError):
        restarted.finish(job, dict(result, status="failed", tool_calls=0))


def test_partial_failure_is_metered(tmp_path):
    graph, lease = fixture()
    driver = setup_driver(tmp_path, lease)
    driver.execute.side_effect = lambda *args: dict(response(*args), status="failed")
    job = driver.submit_bound(lease.task, graph)["run_id"]
    state = driver.status(job)
    assert state["status"] == "failed" and state["step_id"] == "s" and state["tool_calls"] == 1
    assert len(driver.artifacts(job)) == 1


def test_stop_after_claim(tmp_path):
    graph, lease = fixture()
    driver = setup_driver(tmp_path, lease)
    lease.verify.side_effect = [digest(lease.task), PermissionError]
    with pytest.raises(PermissionError):
        driver.submit_bound(lease.task, graph)
    driver.execute.assert_not_called()
    assert driver.status(driver.lookup(lease.task["effect_key"])["run_id"])["tool_calls"] == 0


def test_scoped_http(tmp_path):
    graph, lease = fixture()
    driver = setup_driver(tmp_path, lease)
    wrapper = FastAPI()

    @wrapper.middleware("http")
    async def scoped(request, call_next):
        request.state.bound_driver = driver
        return await call_next(request)

    wrapper.mount("/", app)
    client = TestClient(wrapper, headers={"X-Matrix-Profile": "hello-v1"})
    body = {
        "work_graph": graph,
        "tenant": {"tenant_id": "t"},
        "workspace": {"workspace_id": "w"},
        "trace": {"matrix_run_id": "r", "trace_id": "tr"},
        "policy_grant": {
            "grant_id": "pg",
            "allowed_capabilities": [READ],
            "forbidden_capabilities": [],
            "expires_at": lease.policy["expires_at"],
        },
        "budget_grant": {
            "grant_id": "bg",
            "max_mxu": 1,
            "max_tokens": 0,
            "max_tool_calls": 1,
            "hard_stop": True,
        },
    }
    altered = deepcopy(body)
    altered["budget_grant"]["max_tokens"] = 10
    assert client.post("/v2/runs", json=altered).status_code == 403
    response = client.post("/v2/runs", json=body)
    assert response.status_code == 200
    job = response.json()["run_id"]
    assert client.get("/runs/" + job).json()["status"] == "completed"
    assert isinstance(client.get("/runs/" + job + "/artifacts").json(), list)
    assert client.post("/runs/" + job + "/rollback").status_code == 405
    assert client.get("/runs/unknown").status_code == 404
    assert client.post("/v2/runs", json=body).json() == response.json()
    driver.execute.assert_called_once()


def test_unprofiled_reader_unchanged():
    with patch("matrix_hive_driver.api.app.driver.artifacts", return_value=[]) as old:
        assert TestClient(app).get("/runs/old/artifacts").json() == []
    old.assert_called_once_with("old")
