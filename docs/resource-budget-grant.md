# Resource budget grant

Matrix Treasury's role in the Agent-Matrix cognition loop is **resource
authorization**, not mandatory blockchain finance.

`POST /v1/budget/grant` receives an already-proposed plan and returns a bounded
BudgetGrant with:

- maximum MXU,
- maximum tokens,
- maximum runtime seconds,
- maximum tool calls (extension field),
- hard-stop semantics.

Every dimension is capped by operator configuration. A plan that requests more
than the ceiling is constrained, never allowed to silently exceed it.

Blockchain settlement, multi-currency vaults, credit, and cross-chain features
remain optional Treasury modules and are not prerequisites for Matrix OS.

## One-unit hello profile

The offline calibration reserves one synthetic unit, zero tokens, one tool call and up to 30 seconds. A smaller runtime limit wins. An unsupported request or exhausted operator limit fails before reservation. These records have no cash value.

- An authenticated gateway constructs `src.core.reservations.Reservation` with a private SQLite file, tenant, workspace, logical run and idempotency key. Set `request.state.reservation` on the server. Select `X-Matrix-Profile: hello-v1` on the existing grant route. Do not take identity from the submitted plan. Without the header the legacy response remains available and cannot be claimed here.
- Preserve the original receipt on retry. A changed plan under the same key or a second key for the same run conflicts. Call `attach(prepared.run_id)` once the OS returns its separately generated ID. A retry must recover the same OS run.
- Check Guardian and `reservation.check(task)` before submission. The worker must enforce the deadline and use `claim(task)` immediately before its sole invocation. Only a true return admits a call. A false return requires receipt lookup. An ambiguous crash after admission holds the unit for reconciliation.
- `cancel()` releases an unclaimed unit. After a claim it leaves usage uncertain until a trusted terminal receipt is authenticated and matched to the task. Call `settle(task, tool_calls=confirmed_count, tokens=0)` through that private port. Duplicate settlements return the first result and conflicting usage stops. Never treat a timeout as zero.
- For rollback, call `pause()` for each affected tenant before removing profile routing. Retain the database. Read each known reservation with `inspect()` and reconcile pending attempts. Pausing blocks new admissions while preserving receipt lookup and settlement.

Run `python -m pytest -q tests/test_lm_reservations.py`. The optional joint check uses [Matrix OS #15](https://github.com/agent-matrix/matrix-os/pull/15) and [Guardian #7](https://github.com/agent-matrix/matrix-guardian/pull/7) on the Python path. It simulates a lost driver acknowledgement. A real driver replay remains an integration gate.

## Opt-in loopback gateway

`src.api.pilot_gateway` builds one `Reservation` per authenticated request. The gateway is off unless `MATRIX_PILOT_TOKEN` (32 characters or more) is set. Setting it without the other variables stops the service at startup. Requests must come from loopback, carry the token as a bearer and send `X-Matrix-Profile: hello-v1`. Other requests keep their existing behavior. Callers also send `X-Matrix-Logical-Run` and `Idempotency-Key`. Tenant, workspace and the private database come from `MATRIX_PILOT_TENANT`, `MATRIX_PILOT_WORKSPACE` and `MATRIX_PILOT_DB`.

Routes under `/v1/pilot/reservation`: read, `attach`, `check`, `claim`, `settle` and `cancel`. Run only the budget service with `uvicorn src.pilot_app:app --host 127.0.0.1`. It opens no treasury database.
