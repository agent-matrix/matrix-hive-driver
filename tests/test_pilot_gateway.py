"""The opt-in loopback gateway: the worker trusts only what the authorities confirm."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from matrix_hive_driver.api.pilot_gateway import Unavailable, install, settings
from matrix_hive_driver.driver.bound import READ, REVISION, digest

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-Matrix-Profile": "hello-v1"}
TEXT = "Hello, stdio World!"
RESERVATION = {"logical_run": "logical-1", "key": "key-1"}


def env(tmp_path):
    return {
        "MATRIX_PILOT_TOKEN": TOKEN,
        "MATRIX_PILOT_DB": str(tmp_path / "driver.db"),
        "MATRIX_PILOT_TENANT": "t",
        "MATRIX_PILOT_WORKSPACE": "w",
        "MATRIX_PILOT_WORKER_ID": "worker",
        "MATRIX_PILOT_STOP_FILE": str(tmp_path / "STOP"),
        "MATRIX_PILOT_GUARDIAN_URL": "http://guardian",
        "MATRIX_PILOT_TREASURY_URL": "http://treasury",
        "MATRIX_PILOT_ARCHITECT_URL": "http://architect",
        "MATRIX_PILOT_LAB_URL": "http://lab",
    }


def world():
    now = datetime.now(timezone.utc)
    node = {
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
        "nodes": [node],
        "execution_policy": {
            "authority": "matrix-os",
            "requires_policy_grant": True,
            "requires_budget_grant": True,
            "verification_required": True,
        },
    }
    policy = {
        "grant_id": "pg",
        "plan_id": "p",
        "decision": "require_sandbox",
        "allowed_capabilities": [READ],
        "expires_at": (now + timedelta(seconds=50)).isoformat(),
    }
    budget = {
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
        "plan_digest": "sha256:plan",
        "grants_digest": digest([policy, budget]),
        "issued_at": now.isoformat(),
        "deadline": (now + timedelta(seconds=25)).isoformat(),
    }
    return graph, policy, budget, task


class Services:
    """Stand-ins for Guardian, Treasury, Architect and the MatrixLab observer."""

    def __init__(self, graph, policy, budget, task):
        self.graph, self.policy, self.budget, self.task = graph, policy, budget, task
        self.calls, self.revoked, self.claimed, self.observed = [], False, [], []
        self.binding = {"graph_digest": digest(graph), "plan_digest": task["plan_digest"]}
        self.lab_fails = False

    def __call__(self, url, token, *, body=None, headers=None, timeout=10):
        assert token == TOKEN
        self.calls.append(url)
        headers = headers or {}
        if url == "http://guardian/v1/pilot/grants/pg":
            return {"grant": self.policy, "revoked": self.revoked}
        if url == "http://treasury/v1/pilot/reservation":
            assert headers["X-Matrix-Logical-Run"] == "logical-1"
            assert headers["Idempotency-Key"] == "key-1"
            return {"grant": self.budget}
        if url == "http://guardian/v1/pilot/authorize":
            assert body["budget"] == self.budget
            return {"binding_digest": digest(body["task"])}
        if url == "http://architect/v2/pilot/binding":
            assert headers["X-Matrix-Policy-Grant"] == "pg"
            return self.binding
        if url == "http://treasury/v1/pilot/reservation/claim":
            first = not self.claimed
            self.claimed.append(body["task"]["effect_key"])
            return {"claimed": first}
        if url == "http://lab/hello/observe":
            if self.lab_fails:
                raise Unavailable("observer down")
            self.observed.append(body["job"])
            return {
                "run_id": body["job"],
                "binding_digest": digest(body["task"]),
                "status": "completed",
                "tool_calls": 1,
                "tokens": 0,
                "artifacts": [
                    {"ref": "fixture://hello/response", "digest": digest(TEXT), "text": TEXT}
                ],
            }
        raise AssertionError(url)


def client_for(values, services=None, host="127.0.0.1"):
    app = FastAPI()
    active = install(app, values, send=services) if services else install(app, values)
    from matrix_hive_driver.api.app import app as driver_app

    app.mount("/", driver_app)
    return TestClient(app, client=(host, 50000)), active


def test_off_by_default():
    client, active = client_for({})
    assert active is False
    assert (
        client.post("/v1/pilot/lookup", json={"effect_key": "x"}, headers=AUTH).status_code == 404
    )
    assert client.get("/runs/bnd_x", headers=AUTH).status_code == 403


def test_settings_fail_loudly(tmp_path):
    with pytest.raises(RuntimeError):
        settings({"MATRIX_PILOT_TOKEN": "short"})
    values = env(tmp_path)
    del values["MATRIX_PILOT_LAB_URL"]
    with pytest.raises(RuntimeError):
        settings(values)


def test_requires_token_and_loopback(tmp_path):
    services = Services(*world())
    client, active = client_for(env(tmp_path), services)
    assert active is True
    body = {"effect_key": "x"}
    assert client.post("/v1/pilot/lookup", json=body).status_code == 401
    wrong = dict(AUTH, Authorization="Bearer " + "x" * 40)
    assert client.post("/v1/pilot/lookup", json=body, headers=wrong).status_code == 401
    bare = {"Authorization": AUTH["Authorization"]}
    assert client.post("/v1/pilot/lookup", json=body, headers=bare).status_code == 406
    assert client.post("/v1/pilot/lookup", json=body, headers=AUTH).json() == {"receipt": None}
    remote, _ = client_for(env(tmp_path), services, host="10.0.0.9")
    assert remote.post("/v1/pilot/lookup", json=body, headers=AUTH).status_code == 401
    assert services.calls == []


def test_one_call_with_confirmed_authority(tmp_path):
    graph, policy, budget, task = world()
    services = Services(graph, policy, budget, task)
    client, _ = client_for(env(tmp_path), services)
    body = {"binding": task, "graph": graph, "reservation": RESERVATION}
    receipt = client.post("/v1/pilot/runs", json=body, headers=AUTH).json()
    assert receipt["binding_digest"] == digest(task)
    job = receipt["run_id"]
    assert services.observed == [job] and len(services.claimed) == 1
    status = client.get(f"/runs/{job}", headers=AUTH).json()
    assert (status["status"], status["tool_calls"], status["tokens"]) == ("completed", 1, 0)
    artifacts = client.get(f"/runs/{job}/artifacts", headers=AUTH).json()
    assert artifacts == [{"ref": "fixture://hello/response", "digest": digest(TEXT), "text": TEXT}]
    found = client.post("/v1/pilot/lookup", json={"effect_key": task["effect_key"]}, headers=AUTH)
    assert found.json() == {"receipt": receipt}
    # A replay returns the same receipt and never calls the observer again.
    assert client.post("/v1/pilot/runs", json=body, headers=AUTH).json() == receipt
    assert services.observed == [job]


@pytest.mark.parametrize("fault", ["revoked", "graph", "plan", "claim", "worker", "reservation"])
def test_refuses_without_calling_the_observer(tmp_path, fault):
    graph, policy, budget, task = world()
    services = Services(graph, policy, budget, task)
    reservation = dict(RESERVATION)
    if fault == "revoked":
        services.revoked = True
    elif fault == "graph":
        services.binding["graph_digest"] = "sha256:other"
    elif fault == "plan":
        services.binding["plan_digest"] = "sha256:other"
    elif fault == "claim":
        services.claimed.append("someone-else")
    elif fault == "worker":
        task = dict(task, worker="another-worker")
    elif fault == "reservation":
        reservation = {"logical_run": "logical-1"}
    client, _ = client_for(env(tmp_path), services)
    body = {"binding": task, "graph": graph, "reservation": reservation}
    assert client.post("/v1/pilot/runs", json=body, headers=AUTH).status_code == 403
    assert services.observed == []


def test_observer_failure_stays_unsettled(tmp_path):
    graph, policy, budget, task = world()
    services = Services(graph, policy, budget, task)
    services.lab_fails = True
    client, _ = client_for(env(tmp_path), services)
    body = {"binding": task, "graph": graph, "reservation": RESERVATION}
    assert client.post("/v1/pilot/runs", json=body, headers=AUTH).status_code == 403
    found = client.post("/v1/pilot/lookup", json={"effect_key": task["effect_key"]}, headers=AUTH)
    job = found.json()["receipt"]["run_id"]
    status = client.get(f"/runs/{job}", headers=AUTH).json()
    # The unit was claimed and the outcome is unknown: never reported as zero usage.
    assert status["status"] == "pending" and status["tool_calls"] is None


def test_stop_file_fences_new_work(tmp_path):
    graph, policy, budget, task = world()
    services = Services(graph, policy, budget, task)
    (tmp_path / "STOP").write_text("stop")
    client, _ = client_for(env(tmp_path), services)
    body = {"binding": task, "graph": graph, "reservation": RESERVATION}
    assert client.post("/v1/pilot/runs", json=body, headers=AUTH).status_code == 403
    assert services.observed == [] and services.claimed == []
