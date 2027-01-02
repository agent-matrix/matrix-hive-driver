"""Receipt-first, single-step driver for the negotiated hello-v1 profile."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from matrix_hive_driver.mapping.work_graph_to_hive import (
    compile_work_graph_to_hive_graph,
    validate_work_graph,
)

READ = "mcp.hello.read"
REVISION = "c80b16a581ae8f4114bbc55850c64e7faef2600f"


def digest(data):
    return (
        "sha256:"
        + hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()
    )


def instant(value):
    dt = datetime.fromisoformat(
        value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value
    )
    if dt.utcoffset() is None:
        raise ValueError("timezone required")
    return dt


def require(ok):
    if not ok:
        raise PermissionError("missing or incompatible dispatch authority")


@dataclass(frozen=True)
class Lease:
    """Trusted resolver output. Never construct from the wire grant projection."""

    task: dict
    policy: dict
    budget: dict
    verify: Callable[[dict, dict], str]  # fresh Guardian and Architect verification
    claim: Callable[[dict], bool]  # atomic Treasury admission


def _check(task, graph, lease, now):
    validate_work_graph(graph)
    policy, budget = lease.policy, lease.budget
    require(digest(lease.task) == digest(task))
    require(
        len(graph["nodes"]) == 1
        and graph["execution_policy"]
        == {
            "authority": "matrix-os",
            "requires_budget_grant": True,
            "requires_policy_grant": True,
            "verification_required": True,
        }
    )
    node = graph["nodes"][0]
    require(node["kind"] == "capability" and node["capability"] == READ and not node["depends_on"])
    require(graph["plan_id"] == task["plan_id"] == policy["plan_id"] == budget["plan_id"])
    require(task["graph_id"] == graph["graph_id"] and task["graph_digest"] == digest(graph))
    require(task["policy_ref"] == policy["grant_id"] and task["budget_ref"] == budget["grant_id"])
    require(task["grants_digest"] == digest([policy, budget]))
    require(
        policy["decision"] == "require_sandbox"
        and policy["allowed_capabilities"] == [READ]
        and not policy.get("forbidden_capabilities")
    )
    require(
        budget["hard_stop"] is True and type(budget["max_mxu"]) is int and budget["max_mxu"] == 1
    )
    require(type(budget["max_tokens"]) is int and budget["max_tokens"] == 0)
    calls = budget["limits"]["max_tool_calls"]
    require(type(calls) is int and calls == 1)
    seconds = budget["max_runtime_seconds"]
    require(type(seconds) is int and seconds > 0)
    issued, deadline = instant(task["issued_at"]), instant(task["deadline"])
    require(
        issued
        <= now
        < deadline
        <= min(instant(policy["expires_at"]), issued + timedelta(seconds=min(seconds, 30)))
    )
    expected = {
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
        "task_id": node["node_id"],
        "step_id": node["node_id"],
        "effect_key": digest(
            [task["tenant_id"], task["workspace_id"], task["run_id"], node["node_id"]]
        ),
    }
    require(digest({k: task.get(k) for k in expected}) == digest(expected))
    require(lease.verify(deepcopy(task), deepcopy(graph)) == digest(task))


class BoundDriver:
    """All reads and writes are scoped by an authenticated server-side instance."""

    def __init__(
        self,
        path: Path,
        *,
        tenant: str,
        workspace: str,
        identity: str,
        resolve: Callable[[str], Lease],
        execute: Callable,
        stop: Callable,
        clock=lambda: datetime.now(timezone.utc),
    ):
        require(all(v.strip() for v in (tenant, workspace, identity)))
        self.scope = (tenant, workspace)
        self.identity = identity
        self.path = path
        self.resolve = resolve
        self.execute = execute
        self.stop = stop
        self.clock = clock
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS bound_jobs(
                tenant TEXT, workspace TEXT, effect TEXT, matrix_run TEXT, budget TEXT,
                job TEXT UNIQUE, state TEXT NOT NULL, PRIMARY KEY (tenant,workspace,effect),
                UNIQUE(tenant,workspace,matrix_run), UNIQUE(tenant,workspace,budget))""")
            db.execute(
                "CREATE TABLE IF NOT EXISTS fences (tenant TEXT, workspace TEXT, PRIMARY KEY(tenant,workspace))"
            )

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _get(self, db, job):
        row = db.execute(
            "SELECT state FROM bound_jobs WHERE tenant=? AND workspace=? AND job=?",
            (*self.scope, job),
        ).fetchone()
        if not row:
            raise KeyError("unknown job")
        return json.loads(row[0])

    def _save(self, db, state):
        db.execute(
            "UPDATE bound_jobs SET state=? WHERE job=?", (json.dumps(state), state["run_id"])
        )

    def _receipt(self, db, effect):
        row = db.execute(
            "SELECT state FROM bound_jobs WHERE tenant=? AND workspace=? AND effect=?",
            (*self.scope, effect),
        ).fetchone()
        if not row:
            return None
        state = json.loads(row[0])
        return {k: state[k] for k in ("run_id", "binding_digest")}

    def lookup(self, effect_key):
        with self._transaction() as db:
            return self._receipt(db, effect_key)

    def status(self, job):
        with self._transaction() as db:
            state = self._get(db, job)
            state.pop("artifacts")
            return state

    def artifacts(self, job):
        with self._transaction() as db:
            return self._get(db, job)["artifacts"]

    def cancel(self, job):
        # A cancellation request is never evidence of zero usage.
        with self._transaction() as db:
            state = self._get(db, job)
            if state["status"] != "pending":
                return
            state["cancel_requested"] = True
            self._save(db, state)
        self.stop(job)

    def fence(self):
        with self._transaction() as db:
            db.execute("INSERT OR IGNORE INTO fences VALUES(?,?)", self.scope)

    def _fenced(self, db):
        return (
            db.execute("SELECT 1 FROM fences WHERE tenant=? AND workspace=?", self.scope).fetchone()
            is not None
        )

    def submit_projection(self, body):
        """Compare every field of the OS adapter projection with a trusted lease."""
        lease = self.resolve(body["trace"]["matrix_run_id"])
        task, p, b = lease.task, lease.policy, lease.budget
        expected = {
            "work_graph": body["work_graph"],
            "trace": {"matrix_run_id": task["run_id"], "trace_id": task["trace_id"]},
            "workspace": {"workspace_id": self.scope[1]},
            "tenant": {"tenant_id": self.scope[0]},
            "policy_grant": {
                "grant_id": p["grant_id"],
                "allowed_capabilities": p["allowed_capabilities"],
                "forbidden_capabilities": [],
                "expires_at": p["expires_at"],
            },
            "budget_grant": {
                "grant_id": b["grant_id"],
                "max_mxu": b["max_mxu"],
                "max_tokens": b["max_tokens"],
                "max_tool_calls": b["limits"]["max_tool_calls"],
                "hard_stop": b["hard_stop"],
            },
        }
        require(digest(body) == digest(expected))
        return self._submit(deepcopy(task), deepcopy(body["work_graph"]), lease)

    def submit_bound(self, binding, graph):
        return self._submit(deepcopy(binding), deepcopy(graph), self.resolve(binding["run_id"]))

    def _submit(self, task, graph, lease):
        require(
            (task["tenant_id"], task["workspace_id"]) == self.scope
            and task["worker"] == self.identity
        )
        require(digest(task) == digest(lease.task) and digest(graph) == task["graph_digest"])
        effect = task["effect_key"]
        fingerprint = digest(task)
        prior = self.lookup(effect)
        if prior:
            require(prior["binding_digest"] == fingerprint)
            return prior
        _check(task, graph, lease, self.clock())
        mapped = compile_work_graph_to_hive_graph(graph)
        receipt = {"run_id": "bnd_" + uuid4().hex, "binding_digest": fingerprint}
        job = receipt["run_id"]
        with self._transaction() as db:
            prior = self._receipt(db, effect)
            if prior:
                require(prior["binding_digest"] == fingerprint)
                return prior
            require(not self._fenced(db))
            state = dict(
                receipt,
                status="pending",
                step_id=task["step_id"],
                matrix_run_id=task["run_id"],
                deadline=task["deadline"],
                cancel_requested=False,
                artifacts=[],
                tool_calls=None,
            )
            try:
                db.execute(
                    "INSERT INTO bound_jobs VALUES(?,?,?,?,?,?,?)",
                    (
                        *self.scope,
                        effect,
                        task["run_id"],
                        task["budget_ref"],
                        job,
                        json.dumps(state),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise PermissionError("run or budget already assigned") from exc

        # No worker or quota I/O inside a transaction. If a call is interrupted,
        # lookup is safe. Ambiguous admissions must never trigger resubmission.
        if lease.claim(deepcopy(task)) is not True:
            raise PermissionError("admission needs reconciliation")
        try:
            _check(task, graph, lease, self.clock())
        except PermissionError:
            self.finish(job, dict(receipt, status="failed", tool_calls=0, tokens=0, artifacts=[]))
            raise
        with self._transaction() as db:
            stopped = self._fenced(db) or self._get(db, job)["cancel_requested"]
        if stopped or self.clock() >= instant(task["deadline"]):
            self.finish(
                job, dict(receipt, status="cancelled", tool_calls=0, tokens=0, artifacts=[])
            )
        else:
            report = self.execute(job, task, mapped)
            self.finish(job, report)
        return receipt

    def finish(self, job, report):
        """Record trusted terminal usage. An unknown outcome remains pending."""
        report = deepcopy(report)
        calls = report["tool_calls"]
        require(type(calls) is int and calls in (0, 1))
        require(type(report["tokens"]) is int and report["tokens"] == 0)
        require(report["status"] in {"completed", "failed", "cancelled"})
        require(report["status"] != "completed" or calls == 1)
        artifacts = report["artifacts"]
        require(isinstance(artifacts, list) and len(artifacts) <= 1)
        for artifact in artifacts:
            require(
                artifact.get("ref") == "fixture://hello/response"
                and set(artifact) <= {"ref", "text", "digest"}
            )
            require(
                isinstance(artifact.get("text", ""), str) and len(artifact.get("text", "")) <= 256
            )
            require(
                isinstance(artifact.get("digest", ""), str)
                and len(artifact.get("digest", "")) <= 80
            )
        with self._transaction() as db:
            state = self._get(db, job)
            require(report["run_id"] == job and report["binding_digest"] == state["binding_digest"])
            fingerprint = digest(report)
            if state["status"] != "pending":
                require(state["report_digest"] == fingerprint)
                return
            status = report["status"]
            if state["cancel_requested"] or self._fenced(db):
                status = "cancelled"
            elif status == "completed" and self.clock() >= instant(state["deadline"]):
                status = "failed"
            state.update(
                status=status,
                tool_calls=calls,
                tokens=0,
                used_mxu=calls,
                artifacts=artifacts,
                report_digest=fingerprint,
            )
            self._save(db, state)
