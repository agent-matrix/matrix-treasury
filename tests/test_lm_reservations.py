"""Offline one-unit calibration. No ledger, model or worker network."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.resource_budget_routes import router

from src.core.reservations import Reservation, Conflict, _digest
from src.core.resource_budget import ResourcePolicy

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
PATH = "/v1/budget/grant"
HEADERS = {"X-Matrix-Profile": "hello-v1"}
PLAN = {
    "plan_id": "p1",
    "schema_version": "2.0",
    "goal": "Check hello offline",
    "strategy": "one isolated tool call",
    "uncertainty": 0,
    "steps": [
        {
            "step_id": "s1",
            "objective": "Invoke hello with {}",
            "depends_on": [],
            "capability": "mcp.hello.read",
            "risk": "low",
            "success_criteria": ["Exact text Hello, stdio World!"],
            "verifiers": ["isolated-stdio-oracle"],
        }
    ],
}


def test_legacy_and_missing_context():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    assert client.post(PATH, json={"plan": PLAN}).json()["max_tokens"] == 2000
    assert client.post(PATH, headers=HEADERS, json={"plan": PLAN}).status_code == 403


@pytest.fixture
def budget(tmp_path):
    return Reservation(
        tmp_path / "synthetic.db",
        "tenant",
        "work",
        "logical",
        "rk",
        clock=Mock(return_value=NOW),
    )


def task_for(budget):
    grant = budget.grant(PLAN)
    budget.attach("run1")
    return {
        "type": "matrix.task.v1",
        "tenant_id": "tenant",
        "workspace_id": "work",
        "run_id": "run1",
        "step_id": "s1",
        "plan_id": "p1",
        "plan_digest": _digest(PLAN),
        "budget_ref": grant["grant_id"],
        "effect_key": _digest(["tenant", "work", "run1", "s1"]),
        "max_tokens": 0,
        "max_tool_calls": 1,
        "capability": "mcp.hello.read",
        "max_mxu": 1,
        "issued_at": NOW.isoformat(),
        "deadline": (NOW + timedelta(seconds=30)).isoformat(),
    }


def race(budget, operation):
    ready = Barrier(2, timeout=10)

    def contender(_):
        other = replace(budget)
        ready.wait()
        return operation(other)

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(contender, range(2)))


def test_one_receipt_one_attempt_one_charge(budget):
    a, b = race(budget, lambda r: r.grant(PLAN))
    assert a == b
    assert a["max_tokens"] == 0 and a["hard_stop"] is True
    assert a["limits"]["max_tool_calls"] == a["max_mxu"] == 1
    assert a["max_runtime_seconds"] == 30
    a["max_mxu"] = 20
    assert budget.grant(PLAN) == b
    task = task_for(budget)
    assert sorted(race(budget, lambda r: r.claim(task))) == [False, True]
    with pytest.raises(Conflict):
        budget.claim(dict(task, attempt_id="next"))
    first, second = race(budget, lambda r: r.settle(task, tool_calls=1, tokens=0))
    assert first == second == budget.inspect()["settlement"]
    assert first["used_mxu"] == 1 and first["released_mxu"] == 0
    assert not budget.claim(task)
    assert budget.cancel() == first
    with pytest.raises(Conflict):
        budget.settle(task, tool_calls=0, tokens=0)


def test_conflicting_keys_and_tenant_isolation(budget):
    grant = budget.grant(PLAN)
    with pytest.raises(Conflict):
        budget.grant(dict(PLAN, strategy="different"))
    for change in (
        {"logical_run": "other"},
        {"key": "different"},
        {"workspace": "other"},
    ):
        with pytest.raises(Conflict):
            replace(budget, **change).grant(PLAN)
    assert replace(budget, tenant="different").grant(PLAN) != grant
    budget.attach("run1")
    other = replace(budget, logical_run="other", key="different")
    other.grant(PLAN)
    with pytest.raises(Conflict):
        other.attach("run1")
    with pytest.raises(Conflict):
        budget.attach("run2")


@pytest.mark.parametrize(
    "change",
    [
        {"max_mxu": 0},
        {"max_tool_calls": 0},
        {"max_runtime_seconds": 0},
        {"max_mxu": float("inf")},
        {"max_mxu": float("nan")},
    ],
)
def test_operator_edges(budget, change):
    with pytest.raises(PermissionError):
        replace(budget, policy=ResourcePolicy(**change)).grant(PLAN)


@pytest.mark.parametrize(
    "change",
    [
        {"tool_calls": 0},
        {"mxu": 0},
        {"tokens": True},
        {"tokens": 1},
        {"tokens": -1},
        {"runtime_seconds": 0},
        {"mxu": 0.2},
    ],
)
def test_incompatible_request(budget, change):
    plan = deepcopy(PLAN)
    plan["steps"][0]["estimated_cost"] = change
    with pytest.raises(ValueError):
        budget.grant(plan)


@pytest.mark.parametrize(
    "change",
    [
        {"max_tokens": True},
        {"max_tokens": 1},
        {"max_mxu": 2},
        {"max_tool_calls": 2},
        {"plan_digest": "wrong"},
        {"budget_ref": "wrong"},
        {"tenant_id": "other"},
        {"run_id": "other"},
        {"deadline": "2030-01-01T00:00:31Z"},
    ],
)
def test_claim_requires_same_binding(budget, change):
    task = task_for(budget)
    with pytest.raises(PermissionError):
        budget.claim(dict(task, **change))
    assert not budget.inspect()["attempt"]


def test_expiry_and_cancel_before_admission(budget):
    task = task_for(budget)
    budget.clock.return_value += timedelta(seconds=30)
    with pytest.raises(PermissionError):
        budget.claim(task)
    assert budget.cancel()["released_mxu"] == 1
    assert budget.cancel()["used_mxu"] == 0
    with pytest.raises(Conflict):
        budget.claim(task)


def test_uncertain_never_becomes_free_on_restart_or_pause(budget):
    task = task_for(budget)
    assert budget.claim(task)
    assert budget.cancel() is None
    budget = replace(budget)
    assert budget.cancel() is None
    budget.pause()
    assert budget.inspect()["status"] == "uncertain"
    assert not budget.claim(task)
    with pytest.raises(PermissionError):
        replace(budget, logical_run="other", key="other").grant(PLAN)
    with pytest.raises(Conflict):
        budget.settle(dict(task, run_id="wrong"), tool_calls=0, tokens=0)
    for calls, tokens in ((None, 0), (True, 0), (2, 0), (1, True), (1, 1)):
        with pytest.raises(ValueError):
            budget.settle(task, tool_calls=calls, tokens=tokens)
    assert budget.inspect()["settlement"] is None
    assert budget.settle(task, tool_calls=0, tokens=0)["released_mxu"] == 1


def test_negotiation_and_idempotency(budget):
    app = FastAPI()

    @app.middleware("http")
    async def trusted(request, call_next):
        request.state.reservation = budget
        return await call_next(request)

    app.include_router(router)
    client = TestClient(app, headers=HEADERS)
    body = {"plan": PLAN}
    assert (
        client.post(PATH, json=body).json()
        == client.post(PATH, json=body).json()
        == budget.inspect()["grant"]
    )
    assert client.post(PATH, json={"plan": dict(PLAN, goal="other")}).status_code == 409
    assert (
        client.post(PATH, json=body, headers={"X-Matrix-Profile": "other"}).status_code
        == 406
    )


def test_os_guardian_lost_ack_and_duplicate_cancel(budget, tmp_path):
    """Real OS/Guardian/Treasury and a deliberately interrupted driver double."""
    pytest.importorskip("matrix_os")
    pytest.importorskip("guardian")
    from guardian.app.routes.evaluate import router as policy_router
    from guardian.grant_binding import GrantAuthority
    from matrix_os.adapters import HttpGuardian, HttpTreasury
    from matrix_os.cognitive_kernel_v2 import CognitiveKernelV2
    from matrix_os.config import Config
    from matrix_os.maintenance_v2 import MaintenanceCoordinator
    from matrix_os.util import digest

    auth = GrantAuthority(
        tmp_path / "guardian.db",
        "tenant",
        "work",
        "v1",
        Mock(return_value=False),
        Mock(return_value=True),
        budget.clock,
        require_review=False,
    )
    app = FastAPI()

    @app.middleware("http")
    async def trusted(request, call_next):
        request.state.reservation = budget
        request.state.grant_authority = auth
        return await call_next(request)

    app.include_router(router)
    app.include_router(policy_router)
    client = TestClient(app, headers=HEADERS)

    def send(url, payload, **_kwargs):
        response = client.post(url, json=payload)
        response.raise_for_status()
        return response.json()

    step = PLAN["steps"][0]
    graph = {
        "schema_version": "1.0",
        "graph_id": "g1",
        "plan_id": "p1",
        "goal": PLAN["goal"],
        "nodes": [
            {
                "node_id": "s1",
                "kind": "capability",
                "capability": step["capability"],
                "objective": step["objective"],
                "risk": "low",
                "depends_on": [],
                "proof": {k: step[k] for k in ("success_criteria", "verifiers")},
            }
        ],
        "execution_policy": {
            "authority": "matrix-os",
            "requires_policy_grant": True,
            "requires_budget_grant": True,
            "verification_required": True,
        },
    }
    driver = Mock(identity="worker")
    runtime = Mock()
    runtime.create_workflow.return_value = {"run_id": "workflow"}
    kernel = CognitiveKernelV2(
        Config(),
        ai=Mock(plan=Mock(return_value=PLAN)),
        context=Mock(),
        guardian=HttpGuardian("guardian", "http://testserver"),
        treasury=HttpTreasury("treasury", "http://testserver"),
        architect=Mock(compile=Mock(return_value=graph)),
        runtime=runtime,
        executor=driver,
    )
    with patch("matrix_os.adapters.http.post_json", side_effect=send):
        run = kernel.prepare(PLAN["goal"])
    budget.attach(run.run_id)
    effects = []

    def authorize(task):
        assert auth.authorize(task, budget=run.budget_grant) == budget.check(task)
        return digest(task)

    def submit(task, _graph):
        authorize(task)
        assert budget.claim(task)
        effects.append(task)
        raise TimeoutError("lost driver acknowledgement")

    driver.submit_bound.side_effect = submit

    def coordinator():
        return MaintenanceCoordinator(
            kernel,
            tmp_path / "os.db",
            tenant_id="tenant",
            workspace_id="work",
            verifier=Mock(identity="isolated-stdio-oracle"),
            authorize=authorize,
            clock=budget.clock,
        )

    with pytest.raises(TimeoutError):
        coordinator().submit(run)
    assert len(effects) == 1
    task = effects[0]
    budget = replace(budget)
    assert budget.cancel() is None and budget.cancel() is None
    receipt = {"run_id": "driver1", "binding_digest": digest(task)}
    driver.lookup.return_value = receipt
    driver.status.return_value = dict(receipt, status="cancelled", tool_calls=1)
    for _ in range(2):
        result = coordinator().cancel(run.run_id)["result"]
        settlement = budget.settle(task, tool_calls=1, tokens=0)
        assert result["settlement"] == settlement
        assert settlement["used_mxu"] + settlement["released_mxu"] == 1
    assert not budget.claim(task)
    driver.submit_bound.assert_called_once()
    driver.cancel.assert_called_once()
