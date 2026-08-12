"""The model half of the demo.

The analyst receives *evidence only*. It never receives a connection
string, and it has no way to reach PostgreSQL. Its output is text: a
short narrative and a ranked set of options, one of which is always
"do nothing".

If Ollama is unreachable the lab degrades to a deterministic summary so
the talk never depends on a model finishing on time.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.containers.internal:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
OLLAMA_TIMEOUT = float(os.environ.get("OLLAMA_TIMEOUT", "45"))

SYSTEM_PROMPT = """You are assisting a PostgreSQL DBA during a live lock incident.

You are given evidence collected read-only from pg_stat_activity and pg_locks.
You cannot run SQL and you cannot change the database.

Write for an experienced DBA. Be concise and concrete.
Reply with EXACTLY this structure and nothing else:

SUMMARY: <two sentences describing what the evidence shows>
UNCERTAINTY: <one sentence naming what the evidence does NOT tell us>
RECOMMENDATION: <wait|cancel|terminate>
WHY: <one sentence justifying the recommendation>
"""


def model_available() -> bool:
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def _build_prompt(evidence: dict[str, Any]) -> str:
    blocker = evidence.get("blocker") or {}
    waiters = evidence.get("waiters") or []
    return (
        f"{SYSTEM_PROMPT}\n"
        f"EVIDENCE\n"
        f"blocker_pid: {blocker.get('pid')}\n"
        f"blocker_role: {blocker.get('role')}\n"
        f"blocker_application: {blocker.get('application_name')}\n"
        f"blocker_state: {blocker.get('state')}\n"
        f"blocker_transaction_age: {blocker.get('xact_age')}\n"
        f"blocker_locks_held: {blocker.get('locks_held')} {blocker.get('lock_modes')}\n"
        f"blocker_last_query: {blocker.get('last_query')}\n"
        f"waiting_session_count: {len(waiters)}\n"
        f"waiting_pids: {[w.get('waiter_pid') for w in waiters]}\n"
    )


def _heuristic(evidence: dict[str, Any], note: str) -> dict[str, Any]:
    blocker = evidence.get("blocker") or {}
    waiters = evidence.get("waiters") or []
    state = blocker.get("state")
    idle = state == "idle in transaction"
    return {
        "source": "heuristic",
        "note": note,
        "summary": (
            f"{len(waiters)} session(s) are blocked by PID {blocker.get('pid')} "
            f"({blocker.get('application_name')}), which has been {state} for "
            f"{blocker.get('xact_age')} while holding {blocker.get('locks_held')} lock(s)."
        ),
        "uncertainty": (
            "The evidence does not show what the blocking transaction already changed "
            "outside the database, or whether the application will retry."
        ),
        "recommendation": "terminate" if idle else "wait",
        "why": (
            "An idle-in-transaction session has no running statement to cancel, so only "
            "terminating its backend releases the locks."
            if idle
            else "The blocker is still doing work; cancelling or terminating may lose progress."
        ),
    }


def check_claims(narrative: str, evidence: dict[str, Any]) -> list[str]:
    """Cross-check the model's prose against the collected facts.

    The model is allowed to be wrong; it is not allowed to be believed.
    Anything it says that the evidence does not support is surfaced next
    to the narrative rather than quietly passed to a human for approval.
    """
    warnings: list[str] = []
    blocker = evidence.get("blocker") or {}
    known_pids = {blocker.get("pid")} | {
        w.get("waiter_pid") for w in evidence.get("waiters", [])
    }
    known_pids.discard(None)

    for match in re.finditer(r"\bPID\s*#?(\d+)", narrative, flags=re.IGNORECASE):
        pid = int(match.group(1))
        if pid not in known_pids:
            warnings.append(f"names PID {pid}, which is not in the collected evidence")

    # The transaction age is the number most likely to be invented, and the
    # one an approver is most likely to act on.
    age = str(blocker.get("xact_age") or "")
    age_seconds = _age_seconds(age)
    if age_seconds is not None:
        stated_minutes = re.search(
            r"(\d+)\s*(?:minute|min)", narrative, flags=re.IGNORECASE
        )
        if stated_minutes and age_seconds < 60:
            warnings.append(
                f"says minutes, but the evidence records a transaction age of {age}"
            )
        stated_hours = re.search(r"(\d+)\s*hour", narrative, flags=re.IGNORECASE)
        if stated_hours and age_seconds < 3600:
            warnings.append(
                f"says hours, but the evidence records a transaction age of {age}"
            )

    waiter_count = len(evidence.get("waiters") or [])
    for match in re.finditer(
        r"(\d+)\s+(?:other\s+)?(?:sessions?|waiters?|queries)", narrative, flags=re.IGNORECASE
    ):
        stated = int(match.group(1))
        if stated not in {waiter_count, waiter_count + 1}:
            warnings.append(
                f"says {stated} session(s), but the evidence records {waiter_count} waiting"
            )
            break

    return warnings


def _age_seconds(age: str) -> float | None:
    """Parse a PostgreSQL interval like '0:01:23' into seconds."""
    parts = age.split(":")
    if len(parts) != 3:
        return None
    try:
        hours, minutes, seconds = (float(p) for p in parts)
    except ValueError:
        return None
    return hours * 3600 + minutes * 60 + seconds


def _parse(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        for key in ("SUMMARY", "UNCERTAINTY", "RECOMMENDATION", "WHY", "FOLLOW_UP"):
            prefix = f"{key}:"
            if line.strip().upper().startswith(prefix):
                fields[key.lower()] = line.split(":", 1)[1].strip()
    return fields


def analyze(evidence: dict[str, Any]) -> dict[str, Any]:
    """Ask the local model to narrate the evidence. Never raises."""
    if not evidence.get("blocker"):
        return _heuristic(evidence, "no blocker in evidence")

    payload = json.dumps(
        {
            "model": OLLAMA_MODEL,
            "prompt": _build_prompt(evidence),
            "stream": False,
            "options": {"temperature": 0.1, "num_predict": 220},
        }
    ).encode()

    request = urllib.request.Request(
        f"{OLLAMA_URL}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
    )

    try:
        with urllib.request.urlopen(request, timeout=OLLAMA_TIMEOUT) as resp:
            body = json.loads(resp.read().decode())
    except urllib.error.URLError as exc:
        return _heuristic(evidence, f"model unreachable at {OLLAMA_URL} ({exc.reason})")
    except Exception as exc:  # noqa: BLE001 - the stage must never see a traceback
        return _heuristic(evidence, f"model error: {exc}")

    raw = (body.get("response") or "").strip()
    parsed = _parse(raw)
    if not parsed.get("summary"):
        fallback = _heuristic(evidence, "model reply did not match the expected format")
        fallback["raw"] = raw
        return fallback

    recommendation = parsed.get("recommendation", "").lower()
    if recommendation not in {"wait", "cancel", "terminate"}:
        recommendation = "wait"

    narrative = " ".join(
        [parsed.get("summary", ""), parsed.get("why", ""), parsed.get("uncertainty", "")]
    )

    return {
        "source": f"ollama:{OLLAMA_MODEL}",
        "summary": parsed.get("summary", ""),
        "uncertainty": parsed.get("uncertainty", ""),
        "recommendation": recommendation,
        "why": parsed.get("why", ""),
        "claim_warnings": check_claims(narrative, evidence),
        "raw": raw,
    }


def options(evidence: dict[str, Any]) -> list[dict[str, Any]]:
    """The three bounded choices, always including 'do nothing'."""
    blocker = evidence.get("blocker") or {}
    pid = blocker.get("pid")
    idle = blocker.get("state") == "idle in transaction"
    return [
        {
            "id": "wait",
            "title": "Wait and escalate",
            "authority": "none",
            "effect": "No database change. Queue keeps growing until the owner responds.",
            "effective": True,
        },
        {
            "id": "cancel",
            "title": f"Cancel statement on PID {pid}",
            "authority": "one pid",
            "effect": "Cancels a running statement. Ineffective here: the blocker is idle in transaction."
            if idle
            else "Cancels the running statement and releases its locks.",
            "effective": not idle,
        },
        {
            "id": "terminate",
            "title": f"Terminate PID {pid}",
            "authority": "named human approval",
            "effect": "Rolls back the blocking transaction and releases its locks. Not reversible.",
            "effective": True,
        },
    ]


def _advice_lines(evidence: dict[str, Any]) -> str:
    """The deterministic plan facts, so the narrative has to agree with them."""
    advice = evidence.get("advice") or {}
    if not advice or advice.get("error"):
        return "plan_evidence: unavailable\n"
    stats = advice.get("table_stats") or {}
    scan = "sequential scan on shop.orders" if advice.get("seq_scan") else "index scan"
    indexes = ", ".join(
        idx.get("index_name", "") for idx in advice.get("indexes") or []
    ) or "none"
    return (
        f"plan: {scan}, estimated {advice.get('plan_rows')} rows, cost {advice.get('total_cost')}\n"
        f"existing_indexes_on_shop_orders: {indexes}\n"
        f"dead_rows: {stats.get('dead_rows')} ({stats.get('dead_pct')}% of "
        f"{stats.get('live_rows')} live rows)\n"
        f"index_verdict: {'an index is needed' if advice.get('index_needed') else 'no new index indicated'}\n"
        f"vacuum_verdict: {'a vacuum is needed' if advice.get('vacuum_needed') else 'no vacuum indicated'}\n"
    )


def _slow_query_fallback(evidence: dict[str, Any], note: str) -> dict[str, Any]:
    query = evidence.get("slow_query") or {}
    advice = evidence.get("advice") or {}
    structural = [
        name
        for name, needed in (("an index", advice.get("index_needed")), ("a vacuum", advice.get("vacuum_needed")))
        if needed
    ]
    return {
        "source": "heuristic",
        "note": note,
        "summary": (
            f"PID {query.get('pid')} ({query.get('application_name')}) has been running "
            f"for {query.get('runtime')} and is currently {query.get('state')}."
            + (
                f" The plan check indicates {' and '.join(structural)} on shop.orders."
                if structural
                else ""
            )
        ),
        "uncertainty": (
            "The evidence does not show the caller's deadline or whether partial report "
            "work has value to the user."
        ),
        "recommendation": "cancel",
        "why": (
            "Cancel the statement without terminating the application session, then inspect "
            "the report plan before it is retried."
        ),
        "follow_up": (
            f"Before the report is retried, address {' and '.join(structural)} on shop.orders."
            if structural
            else "Re-check the plan after the next run; nothing structural is indicated yet."
        ),
        "claim_warnings": [],
    }


def analyze_slow_query(evidence: dict[str, Any]) -> dict[str, Any]:
    """Ask the local model to assess one active report query."""
    query = evidence.get("slow_query") or {}
    if not query:
        return _slow_query_fallback(evidence, "no active query in evidence")

    advice = evidence.get("advice") or {}
    prompt = f"""You are assisting a PostgreSQL DBA with a slow-query incident.
You receive read-only evidence. You cannot run SQL or change the database.
Prefer cancelling a statement over terminating a session when cancellation is sufficient.
Describe daily_sales_report as a function call, not a table.
The plan facts below come from EXPLAIN and pg_stat_user_tables. Treat them as
authoritative and do not contradict them.
Reply with EXACTLY:
SUMMARY: <two evidence-based sentences>
UNCERTAINTY: <one sentence naming what is unknown>
RECOMMENDATION: <wait|cancel>
WHY: <one sentence>
FOLLOW_UP: <one sentence naming the structural fix implied by the plan facts>

EVIDENCE
pid: {query.get('pid')}
role: {query.get('role')}
application: {query.get('application_name')}
state: {query.get('state')}
runtime: {query.get('runtime')}
query: {query.get('query')}
report_statement: {advice.get('statement')}
{_advice_lines(evidence)}"""
    payload = json.dumps(
        {
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.1, "num_predict": 220},
        }
    ).encode()
    request = urllib.request.Request(
        f"{OLLAMA_URL}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=OLLAMA_TIMEOUT) as resp:
            raw = (json.loads(resp.read().decode()).get("response") or "").strip()
    except urllib.error.URLError as exc:
        return _slow_query_fallback(evidence, f"model unreachable ({exc.reason})")
    except Exception as exc:  # noqa: BLE001
        return _slow_query_fallback(evidence, f"model error: {exc}")

    parsed = _parse(raw)
    if not parsed.get("summary"):
        fallback = _slow_query_fallback(evidence, "model reply did not match expected format")
        fallback["raw"] = raw
        return fallback

    recommendation = parsed.get("recommendation", "").lower()
    if recommendation not in {"wait", "cancel"}:
        recommendation = "wait"
    narrative = " ".join(parsed.values())
    warnings: list[str] = []
    known_pid = query.get("pid")
    for match in re.finditer(r"\bPID\s*#?(\d+)", narrative, flags=re.IGNORECASE):
        if int(match.group(1)) != known_pid:
            warnings.append(f"names PID {match.group(1)}, but the evidence names PID {known_pid}")
    if "daily_sales_report" in narrative and re.search(
        r"daily_sales_report\s+table|table\s+daily_sales_report",
        narrative,
        flags=re.IGNORECASE,
    ):
        warnings.append(
            "calls daily_sales_report a table, but the evidence shows a function call"
        )
    warnings.extend(_check_advice_claims(narrative, evidence))

    return {
        "source": f"ollama:{OLLAMA_MODEL}",
        "summary": parsed.get("summary", ""),
        "uncertainty": parsed.get("uncertainty", ""),
        "recommendation": recommendation,
        "why": parsed.get("why", ""),
        "follow_up": parsed.get("follow_up", ""),
        "claim_warnings": warnings,
        "raw": raw,
    }


def _check_advice_claims(narrative: str, evidence: dict[str, Any]) -> list[str]:
    """Flag prose that disagrees with the plan-derived verdicts."""
    advice = evidence.get("advice") or {}
    if not advice or advice.get("error"):
        return []

    warnings: list[str] = []
    denies_index = re.search(
        r"no\s+(?:new\s+)?index|index\s+is\s+not\s+(?:needed|required)",
        narrative,
        flags=re.IGNORECASE,
    )
    suggests_index = re.search(
        r"(?:create|add|adding|implement\w*|missing|new|suitable)\s+(?:an?\s+)?index"
        r"|index\s+on\b",
        narrative,
        flags=re.IGNORECASE,
    )
    if advice.get("index_needed") and denies_index:
        warnings.append("says no index is needed, but EXPLAIN shows a full scan on shop.orders")
    if not advice.get("index_needed") and suggests_index:
        warnings.append("proposes an index, but the plan does not show a full table scan")
    if suggests_index:
        # Small models like to reuse an index name they were shown as if it
        # were a column. The correct DDL is on screen next to this warning.
        existing = [
            idx.get("index_name")
            for idx in advice.get("indexes") or []
            if idx.get("index_name") and idx["index_name"].lower() in narrative.lower()
        ]
        if existing:
            warnings.append(
                f"proposes creating {existing[0]}, which already exists on shop.orders"
            )
        filter_column = (advice.get("filter_columns") or [None])[0]
        if filter_column and filter_column.lower() not in narrative.lower():
            warnings.append(
                f"proposes an index without naming {filter_column}, the column the plan "
                f"actually filters on"
            )

    mentions_vacuum = re.search(r"vacuum", narrative, flags=re.IGNORECASE)
    if mentions_vacuum and not advice.get("vacuum_needed"):
        warnings.append(
            "raises vacuum, but pg_stat_user_tables reports dead rows below the threshold"
        )
    return warnings


def slow_query_options(evidence: dict[str, Any]) -> list[dict[str, Any]]:
    """Bounded choices for a long-running active statement."""
    query = evidence.get("slow_query") or {}
    pid = query.get("pid")
    return [
        {
            "id": "wait",
            "title": "Wait and observe",
            "authority": "none",
            "effect": "No database change. Preserve the report and continue measuring runtime.",
            "effective": True,
        },
        {
            "id": "cancel",
            "title": f"Cancel query on PID {pid}",
            "authority": "named human approval",
            "effect": "Stops this statement only; the application session is not terminated.",
            "effective": True,
        },
        {
            "id": "terminate",
            "title": f"Terminate session PID {pid}",
            "authority": "not offered",
            "effect": "Broader than necessary. The guardrail refuses this option for a running report.",
            "effective": False,
        },
    ]
