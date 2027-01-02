# Receipt-first hello dispatch

This profile executes one previously approved stdio read. The driver has no general command runner in this path. A deployment needs a trusted resolver, worker, isolation verifier and stop port. None are configured by default.

## Operator wiring

- Bind `request.state.bound_driver` to a `BoundDriver` for the authenticated tenant, workspace and worker. Use a private SQLite path. Require `X-Matrix-Profile: hello-v1` on the governed service. Keep legacy execution on a separate trust boundary. Never route a failed admission to legacy submission.
- The OS coordinator may use `submit_bound` directly. For HTTP, use the OS `POST /v2/runs` projection with `trace.matrix_run_id`, `trace.trace_id`, `workspace.workspace_id` and `tenant.tenant_id`. Resolve the full lease from authenticated storage. Only an exact match to the trusted projection is eligible. The projection alone cannot authorize an effect.
- `Lease.verify(task, graph)` must recheck the complete graph with Architect and obtain Guardian's task digest after checking current isolation, stop and revocation. `Lease.claim` must perform the atomic Treasury admission. Verification runs again after the claim. Any missing or ambiguous receipt requires reconciliation.
- The trusted worker receives the driver job ID, immutable task deadline and mapped nodes. It must enforce the same fixed deadline, cancellation, target, tool, empty arguments, one call and zero model tokens. It must deduplicate by effect key. Return a bound terminal report with usage even on a partial failure. A timeout alone cannot release funds.
- The journal persists intent before admission. Replaying a known effect returns its first receipt. If a process stops after intent, inspect the worker and Treasury before calling the private `finish` port with an authenticated outcome. Read `/runs/{id}` and `/runs/{id}/artifacts` separately. The coordinator reconciles settlement. A successful worker report alone cannot certify evidence.
- To withdraw the profile, `fence()` the scope, request cancellation of in-flight jobs, stop the worker and retain the journal for reconciliation. The original unprofiled reader stays available.

## Reproduce the integration

Use isolated checkouts at these review revisions.

| Component | Commit |
|---|---|
| Matrix OS | `02880eb2e4d20caffa37be8c1275608104854a6e` |
| Guardian | `7345e317f0fe24b870d1835492fd34cfef824eb5` |
| Treasury | `d01e54453076052d29fd9416231919da4f777714` |
| Architect | `f2af1a52f6fe87e6a9c455f6cf09a9e5f151b4d2` |
| Runtime | `e649ed4645247ca2d96be21a0bd1640583626a16` |
| hello-mcp | `28c4056f5d7e9f6f38e5289cdd933419ce76cd00` |

On Linux, use Python 3.12 with driver test dependencies, jsonschema and PyYAML. Use the hello checkout's `.venv` with MCP 1.12.4 and unprivileged user and network namespaces. Build the fixture server in the Runtime module with Go 1.24. It serves only loopback and uses a temporary SQLite file. The overlay supplies one test program without modifying Runtime.

```sh
export MATRIX_RUNTIME_BRIDGE="$PWD/runtime-bridge"
export MATRIX_HELLO_ROOT="$PWD/../hello-mcp"
export PYTHONPATH="$PWD/../matrix-os:$PWD/../matrix-guardian/src:$PWD/../matrix-treasury:$PWD/../matrix-architect"
export NO_PROXY=127.0.0.1,localhost
overlay=$(mktemp)
python - <<'PY' > "$overlay"
import json
from pathlib import Path
print(json.dumps({"Replace": {
    str(Path("../matrix-runtime/cmd/lm9-bridge/main.go").resolve()):
    str(Path("tests/fixtures/runtime_bridge.go").resolve())
}}))
PY
go -C ../matrix-runtime build -overlay "$overlay" -o "$MATRIX_RUNTIME_BRIDGE" ./cmd/lm9-bridge
rm "$overlay"
python -m pytest -q tests/test_lm_driver_receipts.py tests/integration/test_living_matrix.py
```

The joint case interrupts the reply after a real pinned hello call and the Runtime receipt. It reopens the databases, repeats submission and settlement, and asserts one invocation. Operator authentication and sandbox attestation are fixtures. The subprocess itself runs in an isolated network namespace. An absent independent proof deliberately leaves the OS verdict uncertain.

## Opt-in loopback gateway

`matrix_hive_driver.api.pilot_gateway` supplies the resolver, worker and isolation ports. The gateway is off unless `MATRIX_PILOT_TOKEN` (32 characters or more) is set. Setting it without the other variables stops the service at startup. Requests must come from loopback, carry the token as a bearer and send `X-Matrix-Profile: hello-v1`. Other requests keep their existing behavior.

For each task the gateway reads the policy record from Guardian and the reservation from Treasury, asks Guardian to authorize the exact task, compares the graph with Architect's recorded binding and claims the unit. Grants sent by a caller are never used. MatrixLab makes the one isolated call. If its reply is lost after the claim, the job stays pending for reconciliation and is never repeated.

Set `MATRIX_PILOT_DB`, `MATRIX_PILOT_TENANT`, `MATRIX_PILOT_WORKSPACE`, `MATRIX_PILOT_WORKER_ID`, `MATRIX_PILOT_STOP_FILE` and the URLs `MATRIX_PILOT_GUARDIAN_URL`, `MATRIX_PILOT_TREASURY_URL`, `MATRIX_PILOT_ARCHITECT_URL` and `MATRIX_PILOT_LAB_URL`. Each service can have its own `MATRIX_PILOT_<SERVICE>_TOKEN`. Seeing the stop file fences the scope permanently. Native Hive dispatch stays disabled.
