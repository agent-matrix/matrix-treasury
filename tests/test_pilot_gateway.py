"""The opt-in loopback gateway for the one-unit hello reservation."""

import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.pilot_gateway import install, settings
from src.api.resource_budget_routes import router

PATH = "/v1/budget/grant"
BASE = "/v1/pilot/reservation"
TOKEN = "t" * 40
PROFILE = {"X-Matrix-Profile": "hello-v1"}
AUTH = {
    "Authorization": f"Bearer {TOKEN}",
    "X-Matrix-Logical-Run": "logical-1",
    "Idempotency-Key": "key-1",
    **PROFILE,
}
PLAN = {
    "plan_id": "p1",
    "schema_version": "2.0",
    "goal": "Check hello",
    "strategy": "one isolated tool call",
    "uncertainty": 0,
    "steps": [
        {
            "step_id": "s1",
            "objective": "Invoke hello with {}",
            "capability": "mcp.hello.read",
            "risk": "low",
            "success_criteria": ["Exact text Hello, stdio World!"],
            "verifiers": ["isolated-stdio-oracle"],
        }
    ],
}


def digest(value):
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(value, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
    )


def env(tmp_path):
    return {
        "MATRIX_PILOT_TOKEN": TOKEN,
        "MATRIX_PILOT_DB": str(tmp_path / "budget.db"),
        "MATRIX_PILOT_TENANT": "tenant",
        "MATRIX_PILOT_WORKSPACE": "work",
    }


def client_for(values, host="127.0.0.1"):
    app = FastAPI()
    app.include_router(router)
    active = install(app, values)
    return TestClient(app, client=(host, 50000)), active


def task(grant):
    now = datetime.now(timezone.utc)
    return {
        "type": "matrix.task.v1",
        "tenant_id": "tenant",
        "workspace_id": "work",
        "run_id": "run_1",
        "plan_id": "p1",
        "step_id": "s1",
        "plan_digest": digest(PLAN),
        "budget_ref": grant["grant_id"],
        "capability": "mcp.hello.read",
        "max_mxu": 1,
        "max_tokens": 0,
        "max_tool_calls": 1,
        "effect_key": digest(["tenant", "work", "run_1", "s1"]),
        "issued_at": now.isoformat(),
        "deadline": (now + timedelta(seconds=20)).isoformat(),
    }


def test_off_by_default():
    client, active = client_for({})
    assert active is False
    assert client.post(PATH, json={"plan": PLAN}).json()["max_tokens"] == 2000
    assert client.post(PATH, headers=PROFILE, json={"plan": PLAN}).status_code == 403
    assert client.get(BASE, headers=AUTH).status_code == 404


def test_settings_fail_loudly(tmp_path):
    with pytest.raises(RuntimeError):
        settings({"MATRIX_PILOT_TOKEN": "short"})
    values = env(tmp_path)
    del values["MATRIX_PILOT_DB"]
    with pytest.raises(RuntimeError):
        settings(values)


def test_requires_token_loopback_and_run_identity(tmp_path):
    client, active = client_for(env(tmp_path))
    assert active is True
    assert client.post(PATH, json={"plan": PLAN}).json()["max_tokens"] == 2000  # legacy
    assert client.post(PATH, headers=PROFILE, json={"plan": PLAN}).status_code == 401
    wrong = dict(AUTH, Authorization="Bearer " + "x" * 40)
    assert client.post(PATH, headers=wrong, json={"plan": PLAN}).status_code == 401
    missing = {k: v for k, v in AUTH.items() if k != "Idempotency-Key"}
    assert client.post(PATH, headers=missing, json={"plan": PLAN}).status_code == 400
    odd = dict(AUTH, **{"X-Matrix-Logical-Run": "a b"})
    assert client.post(PATH, headers=odd, json={"plan": PLAN}).status_code == 400
    bare = {k: v for k, v in AUTH.items() if k != "X-Matrix-Profile"}
    assert client.get(BASE, headers=bare).status_code == 406
    remote, _ = client_for(env(tmp_path), host="10.0.0.9")
    assert remote.post(PATH, headers=AUTH, json={"plan": PLAN}).status_code == 401


def test_one_unit_lifecycle_over_http(tmp_path):
    client, _ = client_for(env(tmp_path))
    grant = client.post(PATH, headers=AUTH, json={"plan": PLAN}).json()
    assert (grant["max_mxu"], grant["max_tokens"], grant["limits"]) == (
        1,
        0,
        {"max_tool_calls": 1},
    )
    assert (
        client.post(PATH, headers=AUTH, json={"plan": PLAN}).json() == grant
    )  # replay
    changed = dict(PLAN, goal="other")
    assert client.post(PATH, headers=AUTH, json={"plan": changed}).status_code == 409
    binding = task(grant)
    # Nothing can be checked or claimed before the OS run is attached.
    assert (
        client.post(f"{BASE}/check", headers=AUTH, json={"task": binding}).status_code
        == 409
    )
    assert client.post(
        f"{BASE}/attach", headers=AUTH, json={"os_run": "run_1"}
    ).json() == {"attached": True}
    assert (
        client.post(
            f"{BASE}/attach", headers=AUTH, json={"os_run": "run_2"}
        ).status_code
        == 409
    )
    checked = client.post(f"{BASE}/check", headers=AUTH, json={"task": binding}).json()
    assert checked == {"binding_digest": digest(binding)}
    outside = dict(binding, max_mxu=2)
    assert (
        client.post(f"{BASE}/check", headers=AUTH, json={"task": outside}).status_code
        == 403
    )
    assert client.post(
        f"{BASE}/claim", headers=AUTH, json={"task": binding}
    ).json() == {"claimed": True}
    assert client.post(
        f"{BASE}/claim", headers=AUTH, json={"task": binding}
    ).json() == {"claimed": False}
    bad = {"task": binding, "tool_calls": 2}
    assert client.post(f"{BASE}/settle", headers=AUTH, json=bad).status_code == 422
    receipt = client.post(
        f"{BASE}/settle", headers=AUTH, json={"task": binding, "tool_calls": 1}
    ).json()
    assert receipt == {
        "budget_ref": grant["grant_id"],
        "tool_calls": 1,
        "used_mxu": 1,
        "released_mxu": 0,
        "tokens": 0,
    }
    assert client.get(BASE, headers=AUTH).json()["status"] == "settled"
    # Another logical run has its own reservation and cannot see this one.
    other = dict(
        AUTH, **{"X-Matrix-Logical-Run": "logical-2", "Idempotency-Key": "key-2"}
    )
    assert client.get(BASE, headers=other).status_code in (403, 409, 422)


def test_cancel_releases_an_unclaimed_unit(tmp_path):
    client, _ = client_for(env(tmp_path))
    grant = client.post(PATH, headers=AUTH, json={"plan": PLAN}).json()
    receipt = client.post(f"{BASE}/cancel", headers=AUTH).json()["receipt"]
    assert receipt == {
        "budget_ref": grant["grant_id"],
        "tool_calls": 0,
        "used_mxu": 0,
        "released_mxu": 1,
        "tokens": 0,
    }
