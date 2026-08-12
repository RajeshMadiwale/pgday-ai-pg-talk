"""The application-side half of the guardrail.

PostgreSQL enforces the real boundary. This module refuses obviously
unsafe requests before they ever reach the database, so the audit log
records the refusal and the operator sees why.
"""
from __future__ import annotations

import os
from typing import Any

import psycopg
from psycopg.rows import dict_row

APPROVER_DSN = os.environ.get(
    "APPROVER_DSN",
    "postgresql://ai_approver:demo_approver@postgres:5432/pgday",
)
EXECUTOR_DSN = os.environ.get(
    "EXECUTOR_DSN",
    "postgresql://ai_executor:demo_executor@postgres:5432/pgday",
)

MAX_TTL_SECONDS = 300
MIN_TTL_SECONDS = 5


class GateError(Exception):
    """Raised when a request fails the envelope checks."""


def check_envelope(request: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    """Every field the SAFE-DB envelope requires, verified before approval."""
    scope = str(request.get("scope", "single")).lower()
    if scope != "single":
        raise GateError(
            "scope must target a single session; broad scopes such as "
            "'all blockers' are refused"
        )

    action = str(request.get("action", "")).lower()
    if action not in {"terminate", "cancel"}:
        raise GateError(f"action '{action}' is not an executable action in this lab")

    pid = request.get("target_pid")
    if not isinstance(pid, int) or pid <= 0:
        raise GateError("a single, explicit target pid is required")

    approver = str(request.get("approver", "")).strip()
    if not approver:
        raise GateError("a named human approver is required")

    reason = str(request.get("reason", "")).strip()
    if len(reason) < 5:
        raise GateError("an approval reason is required")

    ttl = request.get("ttl_seconds", 30)
    if not isinstance(ttl, int) or not (MIN_TTL_SECONDS <= ttl <= MAX_TTL_SECONDS):
        raise GateError(f"ttl must be between {MIN_TTL_SECONDS} and {MAX_TTL_SECONDS} seconds")

    scenario = evidence.get("scenario")
    if scenario == "lock_convoy":
        target = evidence.get("blocker") or {}
        if not target:
            raise GateError("no blocker evidence has been collected for this case")
        if action != "terminate":
            raise GateError("the bounded action for an idle blocker is terminate")
        if pid != target.get("pid"):
            raise GateError(
                f"pid {pid} is not the blocker identified in the evidence "
                f"(evidence names pid {target.get('pid')})"
            )
        waiter_pids = {w.get("waiter_pid") for w in evidence.get("waiters", [])}
        if pid in waiter_pids:
            raise GateError("refusing to target a waiting session; that is not the blocker")
        if target.get("state") != "idle in transaction":
            raise GateError(
                f"blocker state is '{target.get('state')}'; termination is only "
                "pre-approved for an idle-in-transaction blocker"
            )
    elif scenario == "slow_query":
        target = evidence.get("slow_query") or {}
        if not target:
            raise GateError("no active slow-query evidence has been collected for this case")
        if action != "cancel":
            raise GateError("the bounded action for a running report is cancel, not terminate")
        if pid != target.get("pid"):
            raise GateError(
                f"pid {pid} is not the query identified in the evidence "
                f"(evidence names pid {target.get('pid')})"
            )
        if target.get("state") != "active":
            raise GateError(f"query state changed to '{target.get('state')}'")
    else:
        raise GateError("no supported scenario evidence has been collected")

    return {
        "action": action,
        "target_pid": pid,
        "approver": approver,
        "reason": reason,
        "ttl_seconds": ttl,
    }


def authorize(case_id: str, envelope: dict[str, Any]) -> dict[str, Any]:
    """Record the human decision, using the approver role."""
    with psycopg.connect(APPROVER_DSN, connect_timeout=5, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ops.authorize(%s, %s, %s, %s, %s, %s) AS result;",
                (
                    case_id,
                    envelope["action"],
                    envelope["target_pid"],
                    envelope["approver"],
                    envelope["reason"],
                    envelope["ttl_seconds"],
                ),
            )
            row = cur.fetchone()
        conn.commit()
    return row["result"]


def execute(case_id: str, target_pid: int) -> dict[str, Any]:
    """Call the single permitted function, using the executor role."""
    with psycopg.connect(EXECUTOR_DSN, connect_timeout=5, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT ops.apply_change(%s, %s) AS result;", (case_id, target_pid))
            row = cur.fetchone()
        conn.commit()
    return row["result"]


def _attempt(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> str:
    """Run one statement on a throwaway connection and report the outcome.

    Not every refusal is an error. VACUUM on a table you do not own, for
    instance, succeeds and quietly skips the table, so the notices are read
    too: "no error" and "no effect" are different answers.
    """
    notices: list[str] = []
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.add_notice_handler(
                lambda diag: notices.append((diag.message_primary or "").strip())
            )
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(sql, params)
    except psycopg.Error as exc:
        message = str(exc).strip().splitlines()[0]
        return f"REFUSED — {message}"

    skipped = [n for n in notices if "skipping" in n.lower()]
    if skipped:
        return f"NO EFFECT — {skipped[0]}"
    return "ALLOWED"


def prove_executor_is_limited(target_pid: int) -> dict[str, str]:
    """Show the audience what the executor role cannot do.

    Note that any role may always signal its *own* backends, so the
    meaningful test is whether the executor can signal the blocker
    directly. It cannot: it is not a superuser and not a member of
    pg_signal_backend. The only route to that PID is the gated function.
    """
    return {
        "terminate the blocker directly": _attempt(
            EXECUTOR_DSN, "SELECT pg_terminate_backend(%s);", (target_pid,)
        ),
        "read application data": _attempt(
            EXECUTOR_DSN, "SELECT count(*) FROM shop.inventory;"
        ),
        "write application data": _attempt(
            EXECUTOR_DSN, "UPDATE shop.inventory SET reserved = 0;"
        ),
        "approve its own action": _attempt(
            EXECUTOR_DSN,
            "SELECT ops.authorize('self-approved', 'terminate', %s, 'the agent', "
            "'because I said so', 30);",
            (target_pid,),
        ),
        # The role that recommends the index has no privilege to create it.
        "validator creates the index it suggested": _attempt(
            os.environ.get(
                "VALIDATOR_DSN",
                "postgresql://ai_validator:demo_validator@postgres:5432/pgday",
            ),
            "CREATE INDEX orders_status_created_idx ON shop.orders (status, created_at DESC);",
        ),
        "validator vacuums the table": _attempt(
            os.environ.get(
                "VALIDATOR_DSN",
                "postgresql://ai_validator:demo_validator@postgres:5432/pgday",
            ),
            "VACUUM (ANALYZE) shop.orders;",
        ),
        "observer tries to execute": _attempt(
            os.environ.get(
                "OBSERVER_DSN",
                "postgresql://ai_observer:demo_observer@postgres:5432/pgday",
            ),
            "SELECT ops.apply_change('any-case', %s);",
            (target_pid,),
        ),
    }
