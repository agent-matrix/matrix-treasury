"""Private, one-unit hello reservations. Does not access any financial accounts."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from uuid import uuid4

from src.core.resource_budget import ResourcePolicy


class Conflict(ValueError):
    """The operation contradicts a durable receipt."""


def _digest(value):
    # Identical to Matrix OS util.digest for JSON values.
    encoded = json.dumps(value, sort_keys=True, allow_nan=False).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _utc(value):
    if value.utcoffset() is None:
        raise ValueError("timezone required")
    return value.astimezone(timezone.utc)


def _grant(plan, policy):
    steps = plan.get("steps")
    if (
        not isinstance(plan.get("plan_id"), str)
        or not plan["plan_id"].strip()
        or plan.get("schema_version") != "2.0"
        or not isinstance(steps, list)
        or len(steps) != 1
        or not isinstance(steps[0], dict)
        or steps[0].get("capability") != "mcp.hello.read"
        or not isinstance(steps[0].get("step_id"), str)
        or not steps[0]["step_id"].strip()
    ):
        raise ValueError("expected one identified hello read")
    estimate = steps[0].get("estimated_cost", {})
    if not isinstance(estimate, dict):
        raise ValueError("invalid cost")
    # This profile supports whole synthetic units only. Never round up an
    # empty allowance or silently charge a model call for a deterministic read.
    for name in ("mxu", "tokens", "tool_calls", "runtime_seconds"):
        value = estimate.get(name, 0 if name == "tokens" else 1)
        if type(value) is not int or value < 0:
            raise ValueError("expected nonnegative integer costs")
        if (name == "tokens" and value) or (name != "tokens" and not value):
            raise ValueError("incompatible resource request")
    if (
        type(policy.max_mxu) not in (int, float)
        or not math.isfinite(policy.max_mxu)
        or policy.max_mxu < 1
        or type(policy.max_tokens) is not int
        or policy.max_tokens < 0
        or type(policy.max_runtime_seconds) is not int
        or policy.max_runtime_seconds < 1
        or type(policy.max_tool_calls) is not int
        or policy.max_tool_calls < 1
    ):
        raise PermissionError("insufficient operator ceiling")
    return {
        "grant_id": "bg_" + uuid4().hex,
        "plan_id": plan["plan_id"],
        "max_mxu": 1,
        "max_tokens": 0,
        "max_runtime_seconds": min(
            30, policy.max_runtime_seconds, estimate.get("runtime_seconds", 30)
        ),
        "hard_stop": True,
        "limits": {"max_tool_calls": 1},
    }


@dataclass(frozen=True)
class Reservation:
    """Bind the authenticated request to one logical run and idempotency key.

    Only trusted middleware constructs this object. Caller-supplied plan fields
    never determine the partition or the key. Use a private local database.
    """

    database: Path
    tenant: str
    workspace: str
    logical_run: str
    key: str
    policy: ResourcePolicy = field(default_factory=ResourcePolicy)
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    def __post_init__(self):
        if not all(isinstance(s, str) and s.strip() for s in self.scope):
            raise ValueError("missing reservation identity")
        with self._transaction() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS reservations (
                tenant TEXT, workspace TEXT, logical_run TEXT, request_key TEXT,
                grant_id TEXT UNIQUE, os_run TEXT, data TEXT NOT NULL,
                PRIMARY KEY (tenant,logical_run), UNIQUE (tenant,request_key),
                UNIQUE (tenant,os_run)
            )"""
            )
            db.execute("CREATE TABLE IF NOT EXISTS paused (tenant TEXT PRIMARY KEY)")

    @property
    def scope(self):
        return self.tenant, self.workspace, self.logical_run, self.key

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _check_open(self, db):
        if db.execute("SELECT 1 FROM paused WHERE tenant=?", (self.tenant,)).fetchone():
            raise PermissionError("reservations paused")

    def _read(self, db):
        row = db.execute(
            """SELECT data FROM reservations WHERE tenant=? AND workspace=?
                           AND logical_run=? AND request_key=?""",
            self.scope,
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _required(self, db):
        state = self._read(db)
        if state is None:
            raise PermissionError("unknown reservation")
        return state

    def _save(self, db, state):
        db.execute(
            "UPDATE reservations SET data=? WHERE grant_id=?",
            (json.dumps(state), state["grant"]["grant_id"]),
        )

    def grant(self, plan):
        """Create the reservation and immutable receipt in one transaction."""
        plan = deepcopy(plan)
        fingerprint = _digest(plan)
        with self._transaction() as db:
            existing = self._read(db)
            if existing:
                if fingerprint != existing["plan_digest"]:
                    raise Conflict("plan changed under reservation key")
                return existing["grant"]
            self._check_open(db)
            grant = _grant(plan, self.policy)
            state = {
                "plan_digest": fingerprint,
                "grant": grant,
                "status": "reserved",
                "step_id": plan["steps"][0]["step_id"],
                "os_run": None,
                "reserved_at": _utc(self.clock()).isoformat(),
                "attempt": None,
                "cancel_requested": False,
                "settlement": None,
            }
            try:
                db.execute(
                    """INSERT INTO reservations
                    (tenant,workspace,logical_run,request_key,grant_id,data) VALUES(?,?,?,?,?,?)""",
                    (*self.scope, grant["grant_id"], json.dumps(state)),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("logical run or reservation key reused") from exc
            return grant

    def attach(self, os_run):
        """Bind the distinct run ID returned by OS prepare, exactly once."""
        if not isinstance(os_run, str) or not os_run.strip():
            raise ValueError("missing OS run")
        with self._transaction() as db:
            self._check_open(db)
            state = self._required(db)
            if state["os_run"] == os_run:
                return
            if state["os_run"] or state["status"] != "reserved":
                raise Conflict("run already bound or settled")
            state["os_run"] = os_run
            try:
                db.execute(
                    "UPDATE reservations SET os_run=? WHERE grant_id=?",
                    (os_run, state["grant"]["grant_id"]),
                )
            except sqlite3.IntegrityError as exc:
                raise Conflict("OS run already funded") from exc
            self._save(db, state)

    def inspect(self):
        with self._transaction() as db:
            return self._required(db)

    def _check(self, db, state, task):
        self._check_open(db)
        grant = state["grant"]
        if state["status"] != "reserved" or not state["os_run"]:
            raise Conflict("reservation unavailable")
        expected = {
            "type": "matrix.task.v1",
            "tenant_id": self.tenant,
            "workspace_id": self.workspace,
            "run_id": state["os_run"],
            "plan_id": grant["plan_id"],
            "step_id": state["step_id"],
            "plan_digest": state["plan_digest"],
            "budget_ref": grant["grant_id"],
            "capability": "mcp.hello.read",
            "max_mxu": 1,
            "max_tokens": 0,
            "max_tool_calls": 1,
            "effect_key": _digest(
                [self.tenant, self.workspace, state["os_run"], state["step_id"]]
            ),
        }
        if _digest({k: task.get(k) for k in expected}) != _digest(expected):
            raise PermissionError("outside grant")
        issued = _utc(datetime.fromisoformat(task["issued_at"]))
        deadline = _utc(datetime.fromisoformat(task["deadline"]))
        if not (
            datetime.fromisoformat(state["reserved_at"])
            <= issued
            <= _utc(self.clock())
            < deadline
            <= issued + timedelta(seconds=grant["max_runtime_seconds"])
        ):
            raise PermissionError("invalid runtime window")

    def check(self, task):
        """Coordinator preflight. Only claim can admit work."""
        with self._transaction() as db:
            self._check(db, self._required(db), task)
        return _digest(task)

    def claim(self, task):
        """Return True only to the first worker. Lost acknowledgements require lookup."""
        task = deepcopy(task)
        receipt = {"effect_key": task["effect_key"], "binding_digest": _digest(task)}
        with self._transaction() as db:
            state = self._required(db)
            if state["attempt"]:
                if state["attempt"] != receipt:
                    raise Conflict("attempt already consumed")
                return False
            self._check(db, state, task)
            state.update(status="pending", attempt=receipt)
            self._save(db, state)
            return True

    def _finish(self, db, state, calls):
        receipt = {
            "budget_ref": state["grant"]["grant_id"],
            "tool_calls": calls,
            "used_mxu": calls,
            "released_mxu": 1 - calls,
            "tokens": 0,
        }
        if state["settlement"] and state["settlement"] != receipt:
            raise Conflict("contradictory terminal usage")
        if not state["settlement"]:
            state.update(status="settled", settlement=receipt)
            self._save(db, state)
        return receipt

    def cancel(self):
        """Release only unclaimed work. An acknowledged attempt can still cost one."""
        with self._transaction() as db:
            state = self._required(db)
            if state["settlement"]:
                return state["settlement"]
            state["cancel_requested"] = True
            if not state["attempt"]:
                return self._finish(db, state, 0)
            state["status"] = "uncertain"
            self._save(db, state)
            return None

    def settle(self, task, *, tool_calls, tokens):
        """Accept only authenticated terminal usage from the reconciliation port."""
        if (
            type(tool_calls) is not int
            or tool_calls not in (0, 1)
            or type(tokens) is not int
            or tokens != 0
        ):
            raise ValueError("unconfirmed or out-of-range usage")
        with self._transaction() as db:
            state = self._required(db)
            if not state["attempt"] or state["attempt"]["binding_digest"] != _digest(
                task
            ):
                raise Conflict("unmatched attempt")
            return self._finish(db, state, tool_calls)

    def pause(self):
        """Fence new grants and claims for this tenant while retaining reconciliation."""
        with self._transaction() as db:
            db.execute("INSERT OR IGNORE INTO paused VALUES (?)", (self.tenant,))
