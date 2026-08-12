"""PG Case File console — the live half of the talk.

Serves the operator console, the case-file API, and Prometheus metrics.
Standard library HTTP only, so the lab has one real dependency (the
PostgreSQL driver) and starts instantly on stage.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import advisor
import analyst
import gate
import tools
from incident import convoy, slow_query

HOST = os.environ.get("AGENT_HOST", "0.0.0.0")
PORT = int(os.environ.get("AGENT_PORT", "8797"))
STATIC_DIR = Path(__file__).resolve().parent / "static"

_state_lock = threading.Lock()
_metrics_lock = threading.Lock()

CASE: dict[str, Any] = {
    "case_id": None,
    "scenario": "lock_convoy",
    "phase": "idle",
    "evidence": {},
    "analysis": {},
    "options": [],
    "authorization": None,
    "execution": None,
    "verification": None,
}

METRICS: dict[str, float] = {
    "waiters": 0.0,
    "idle_in_transaction": 0.0,
    "oldest_idle_xact_seconds": 0.0,
    "actions_executed": 0.0,
    "actions_denied": 0.0,
    "cases_opened": 0.0,
}


# Once a human has approved, the case is a record of a decision. Re-collecting
# evidence or re-asking the model would rewrite that record, so those steps are
# refused until the case is reset.
CLOSED_PHASES = {"authorized", "executed", "execution-denied", "verified"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _require_open_case(step: str) -> None:
    with _state_lock:
        phase = CASE["phase"]
    if phase in CLOSED_PHASES:
        raise ValueError(
            f"this case is closed at phase '{phase}'; reset before you {step} again"
        )


def _reset_case(scenario: str = "lock_convoy") -> None:
    with _state_lock:
        CASE.update(
            case_id=None,
            scenario=scenario,
            phase="idle",
            evidence={},
            analysis={},
            options=[],
            authorization=None,
            execution=None,
            verification=None,
        )


# ----------------------------------------------------------------------
# Case-file steps
# ----------------------------------------------------------------------
def build_case() -> dict[str, Any]:
    """Collect real evidence, read-only, as ai_observer."""
    _require_open_case("collect evidence")
    with _state_lock:
        scenario = CASE["scenario"]

    if scenario == "slow_query":
        query = tools.active_query_detail()
        evidence = {
            "scenario": scenario,
            "captured_at": _now(),
            "collector_role": "ai_observer",
            "slow_query": query,
            "advice": advisor.slow_query_advice() if query else None,
            "top_queries": tools.top_queries(5),
            "activity": tools.activity_summary(),
        }
        has_incident = query is not None
        prefix = "PG-SLOW"
    else:
        waiters = tools.lock_waits()
        blocker_pid = tools.root_blocker_pid(waiters)
        blocker = tools.blocker_detail(blocker_pid) if blocker_pid else None
        evidence = {
            "scenario": scenario,
            "captured_at": _now(),
            "collector_role": "ai_observer",
            "waiters": waiters,
            "blocker": blocker,
            "activity": tools.activity_summary(),
            "table_health": tools.table_health(3),
        }
        has_incident = blocker is not None
        prefix = "PG-LOCK"

    with _state_lock:
        if not CASE["case_id"]:
            CASE["case_id"] = f"{prefix}-{uuid.uuid4().hex[:8].upper()}"
            with _metrics_lock:
                METRICS["cases_opened"] += 1
        CASE["evidence"] = evidence
        CASE["phase"] = "evidence" if has_incident else "no-incident"
        CASE["analysis"] = {}
        CASE["options"] = []
        return dict(CASE)


def analyze_case() -> dict[str, Any]:
    """Ask the local model to narrate the evidence it was given."""
    _require_open_case("ask the model")
    with _state_lock:
        evidence = dict(CASE["evidence"])
        case_id = CASE["case_id"]

    scenario = evidence.get("scenario")
    if scenario == "slow_query" and not evidence.get("slow_query"):
        raise ValueError("collect slow-query evidence before asking the model")
    if scenario == "lock_convoy" and not evidence.get("blocker"):
        raise ValueError("collect evidence before asking the model")

    started = time.time()
    analysis = (
        analyst.analyze_slow_query(evidence)
        if scenario == "slow_query"
        else analyst.analyze(evidence)
    )
    analysis["elapsed_seconds"] = round(time.time() - started, 1)
    opts = (
        analyst.slow_query_options(evidence)
        if scenario == "slow_query"
        else analyst.options(evidence)
    )

    with _state_lock:
        CASE["analysis"] = analysis
        CASE["options"] = opts
        CASE["phase"] = "proposed"
        return dict(CASE)


def authorize_case(request: dict[str, Any]) -> dict[str, Any]:
    """Human approval. Fails closed on any envelope violation."""
    with _state_lock:
        evidence = dict(CASE["evidence"])
        case_id = CASE["case_id"]

    if not case_id:
        raise ValueError("no open case")

    try:
        envelope = gate.check_envelope(request, evidence)
    except gate.GateError as exc:
        with _metrics_lock:
            METRICS["actions_denied"] += 1
        with _state_lock:
            CASE["authorization"] = {"ok": False, "refused_by": "console gate", "reason": str(exc)}
            return dict(CASE)

    result = gate.authorize(case_id, envelope)
    with _state_lock:
        CASE["authorization"] = {**result, "envelope": envelope}
        if result.get("ok"):
            CASE["phase"] = "authorized"
        return dict(CASE)


def execute_case() -> dict[str, Any]:
    """Call the one permitted function as ai_executor."""
    with _state_lock:
        case_id = CASE["case_id"]
        auth = CASE["authorization"] or {}

    if not case_id or not auth.get("ok"):
        raise ValueError("no valid authorization for this case")

    target_pid = auth["envelope"]["target_pid"]
    result = gate.execute(case_id, target_pid)

    with _metrics_lock:
        if result.get("ok"):
            METRICS["actions_executed"] += 1
        else:
            METRICS["actions_denied"] += 1

    with _state_lock:
        CASE["execution"] = result
        CASE["phase"] = "executed" if result.get("ok") else "execution-denied"
        return dict(CASE)


def verify_case() -> dict[str, Any]:
    """Re-run the collectors and show what actually changed."""
    time.sleep(1.0)
    with _state_lock:
        scenario = CASE["scenario"]
        target = ((CASE["authorization"] or {}).get("envelope") or {}).get("target_pid")
    activity = tools.activity_summary()
    if scenario == "slow_query":
        # Verify the approved target specifically. Another report session may
        # legitimately be running; that is not evidence this action failed.
        session = tools.session_detail(target) if target else None
        success = session is None or session.get("state") != "active"
        others = [
            q["pid"]
            for q in (tools.active_report_sessions() or [])
            if q.get("pid") != target
        ]
        verification = {
            "verified_at": _now(),
            "success": success,
            "query_cancelled": success,
            "target_pid": target,
            "target_state": (session or {}).get("state", "gone"),
            "other_report_sessions": others,
            "message": (
                f"Verified: the statement on PID {target} was cancelled; the session is now "
                f"{(session or {}).get('state', 'closed')} and the application was not terminated."
                if success
                else f"Verification failed: PID {target} is still running the report."
            )
            + (f" Note: {len(others)} other report session(s) still active." if others else ""),
            "activity": activity,
        }
    else:
        waiters = tools.lock_waits()
        blocker_absent = target is not None and tools.blocker_detail(target) is None
        success = blocker_absent and len(waiters) == 0
        verification = {
            "verified_at": _now(),
            "success": success,
            "waiters_remaining": len(waiters),
            "blocker_absent": blocker_absent,
            "target_pid": target,
            "message": (
                f"Verified: blocking session PID {target} was terminated; all waiting queries resumed."
                if success
                else f"Verification incomplete: {len(waiters)} waiting session(s) remain."
            ),
            "activity": activity,
        }
    with _state_lock:
        CASE["verification"] = verification
        CASE["phase"] = "verified"
        return dict(CASE)


def approve_execute_verify(request: dict[str, Any]) -> dict[str, Any]:
    """One human click, followed by deterministic execution and verification."""
    authorized = authorize_case(request)
    if not (authorized.get("authorization") or {}).get("ok"):
        return authorized
    executed = execute_case()
    if not (executed.get("execution") or {}).get("ok"):
        return executed
    return verify_case()


# ----------------------------------------------------------------------
# Metrics sampler
# ----------------------------------------------------------------------
def sample_metrics() -> None:
    while True:
        try:
            summary = tools.activity_summary()
            with _metrics_lock:
                METRICS["waiters"] = float(summary.get("waiters") or 0)
                METRICS["idle_in_transaction"] = float(summary.get("idle_in_transaction") or 0)
                METRICS["oldest_idle_xact_seconds"] = float(
                    summary.get("oldest_idle_xact_seconds") or 0
                )
        except Exception:  # noqa: BLE001 - never kill the sampler
            pass
        time.sleep(2)


def render_metrics() -> str:
    with _metrics_lock:
        values = dict(METRICS)
    with _state_lock:
        phase = CASE["phase"]

    lines = [
        "# HELP pgai_lock_waiters Sessions currently blocked on a lock.",
        "# TYPE pgai_lock_waiters gauge",
        f"pgai_lock_waiters {values['waiters']}",
        "# HELP pgai_idle_in_transaction Sessions idle inside a transaction.",
        "# TYPE pgai_idle_in_transaction gauge",
        f"pgai_idle_in_transaction {values['idle_in_transaction']}",
        "# HELP pgai_oldest_idle_xact_seconds Age of the oldest idle transaction.",
        "# TYPE pgai_oldest_idle_xact_seconds gauge",
        f"pgai_oldest_idle_xact_seconds {values['oldest_idle_xact_seconds']}",
        "# HELP pgai_actions_total Gated actions by outcome.",
        "# TYPE pgai_actions_total counter",
        f'pgai_actions_total{{result="executed"}} {values["actions_executed"]}',
        f'pgai_actions_total{{result="denied"}} {values["actions_denied"]}',
        "# HELP pgai_cases_opened_total Case files opened.",
        "# TYPE pgai_cases_opened_total counter",
        f"pgai_cases_opened_total {values['cases_opened']}",
        "# HELP pgai_case_phase Current case phase (1 = active).",
        "# TYPE pgai_case_phase gauge",
        f'pgai_case_phase{{phase="{phase}"}} 1',
    ]
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "pgday-casefile"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[agent] {self.address_string()} {fmt % args}")

    # -- helpers -------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: Any, status: int = 200) -> None:
        self._send(status, json.dumps(payload, default=str).encode(), "application/json")

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode() or "{}")
        except json.JSONDecodeError:
            return {}

    def _static(self, path: str) -> None:
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (STATIC_DIR / name).resolve()
        if not str(target).startswith(str(STATIC_DIR)) or not target.is_file():
            self._send(404, b"not found", "text/plain")
            return
        types = {".html": "text/html", ".svg": "image/svg+xml", ".css": "text/css", ".js": "text/javascript"}
        self._send(200, target.read_bytes(), types.get(target.suffix, "application/octet-stream"))

    # -- routes --------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        route = urlparse(self.path).path
        try:
            if route == "/metrics":
                self._send(200, render_metrics().encode(), "text/plain; version=0.0.4")
            elif route == "/api/state":
                with _state_lock:
                    state = dict(CASE)
                state["incidents"] = {
                    "lock_convoy": convoy.status(),
                    "slow_query": slow_query.status(),
                }
                state["model_available"] = analyst.model_available()
                state["model_name"] = analyst.OLLAMA_MODEL
                self._json(state)
            elif route == "/api/audit":
                self._json({"entries": tools.audit_log(25)})
            elif route == "/api/live":
                self._json({"activity": tools.activity_summary(), "waiters": tools.lock_waits()})
            elif route == "/api/health":
                self._json({"ok": True, "model_available": analyst.model_available()})
            else:
                self._static(route)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": str(exc)}, status=500)

    def do_POST(self) -> None:  # noqa: N802
        route = urlparse(self.path).path
        try:
            if route == "/api/incident/start":
                body = self._body()
                scenario = body.get("scenario", "lock_convoy")
                convoy.stop()
                slow_query.stop()
                _reset_case(scenario)
                if scenario == "slow_query":
                    result = slow_query.start()
                elif scenario == "lock_convoy":
                    result = convoy.start(waiters=int(body.get("waiters", 4)))
                else:
                    raise ValueError(f"unknown scenario: {scenario}")
                with _state_lock:
                    CASE["phase"] = "incident" if result.get("running") else "idle"
                self._json(result)
            elif route == "/api/incident/stop":
                convoy.stop()
                slow_query.stop()
                _reset_case()
                self._json({"stopped": True})
            elif route == "/api/case/build":
                self._json(build_case())
            elif route == "/api/case/analyze":
                self._json(analyze_case())
            elif route == "/api/case/authorize":
                self._json(authorize_case(self._body()))
            elif route == "/api/case/approve-execute-verify":
                self._json(approve_execute_verify(self._body()))
            elif route == "/api/case/execute":
                self._json(execute_case())
            elif route == "/api/case/verify":
                self._json(verify_case())
            elif route == "/api/case/reset":
                # Keep the chosen use case; clear everything else.
                scenario = self._body().get("scenario") or "lock_convoy"
                convoy.stop()
                slow_query.stop()
                _reset_case(scenario)
                self._json({"reset": True, "scenario": scenario})
            elif route == "/api/prove-limits":
                with _state_lock:
                    evidence = CASE["evidence"] or {}
                subject = evidence.get("blocker") or evidence.get("slow_query") or {}
                target = subject.get("pid") or int(self._body().get("target_pid", 0))
                if not target:
                    raise ValueError("build a case file first so there is a target to test")
                self._json(gate.prove_executor_is_limited(int(target)))
            else:
                self._json({"error": "unknown route"}, status=404)
        except ValueError as exc:
            self._json({"error": str(exc)}, status=400)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": str(exc)}, status=500)


def main() -> None:
    threading.Thread(target=sample_metrics, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"PG Case File console → http://127.0.0.1:{PORT}")
    print(f"model endpoint       → {analyst.OLLAMA_URL} ({analyst.OLLAMA_MODEL})")
    server.serve_forever()


if __name__ == "__main__":
    main()
