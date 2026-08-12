"""Produces genuine PostgreSQL incidents in the demo database.

Nothing here is simulated: the lock case uses real sessions and row locks;
the slow-query case runs a real reporting statement until it is cancelled.
The collectors see both exactly as they would in production.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any

import psycopg

BLOCKER_DSN = os.environ.get(
    "BLOCKER_DSN",
    "postgresql://checkout_migrator:demo_migrator@postgres:5432/pgday",
)
WAITER_DSN = os.environ.get(
    "WAITER_DSN",
    "postgresql://checkout_app:demo_checkout@postgres:5432/pgday",
)
CONTENDED_SKU = os.environ.get("CONTENDED_SKU", "SKU-1")


class LockConvoy:
    """One idle-in-transaction blocker plus a queue of waiting sessions."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._blocker_pid: int | None = None
        self._waiter_pids: list[int] = []
        self._running = False

    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._running

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "blocker_pid": self._blocker_pid,
                "waiter_pids": list(self._waiter_pids),
                "sku": CONTENDED_SKU,
            }

    # ------------------------------------------------------------------
    def start(self, waiters: int = 4) -> dict[str, Any]:
        if self._running:
            return self.status()

        self._stop.clear()
        self._blocker_pid = None
        self._waiter_pids = []
        self._running = True

        blocker_ready = threading.Event()
        thread = threading.Thread(
            target=self._run_blocker, args=(blocker_ready,), daemon=True
        )
        thread.start()
        self._threads = [thread]

        # Only queue waiters once the blocker actually holds the row lock.
        if not blocker_ready.wait(timeout=10):
            self.stop()
            return {"running": False, "error": "blocker did not acquire the row lock"}

        for index in range(waiters):
            waiter = threading.Thread(target=self._run_waiter, args=(index,), daemon=True)
            waiter.start()
            self._threads.append(waiter)
            time.sleep(0.25)

        time.sleep(1.0)
        return self.status()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=5)
        self._threads = []
        with self._lock:
            self._running = False
            self._blocker_pid = None
            self._waiter_pids = []
        return self.status()

    # ------------------------------------------------------------------
    def _run_blocker(self, ready: threading.Event) -> None:
        """Take a row lock, then sit idle inside the transaction."""
        try:
            with psycopg.connect(
                BLOCKER_DSN,
                application_name="checkout-migrator",
                connect_timeout=5,
                autocommit=False,
            ) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid();")
                    pid = cur.fetchone()[0]
                    with self._lock:
                        self._blocker_pid = pid

                    cur.execute(
                        "UPDATE shop.inventory "
                        "SET reserved = reserved + 1, updated_at = now() "
                        "WHERE sku = %s;",
                        (CONTENDED_SKU,),
                    )

                # Transaction stays open; the session is now idle in transaction.
                ready.set()
                while not self._stop.is_set():
                    time.sleep(0.2)

                conn.rollback()
        except psycopg.OperationalError:
            # Expected when the DBA approves the termination.
            ready.set()
        except Exception:  # noqa: BLE001
            ready.set()
        finally:
            with self._lock:
                self._blocker_pid = None

    def _run_waiter(self, index: int) -> None:
        """Queue behind the blocker on the same row."""
        try:
            with psycopg.connect(
                WAITER_DSN,
                application_name=f"checkout-api-{index + 1}",
                connect_timeout=5,
                autocommit=False,
            ) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid();")
                    pid = cur.fetchone()[0]
                    with self._lock:
                        self._waiter_pids.append(pid)

                    # Blocks here until the blocker's transaction ends.
                    cur.execute(
                        "UPDATE shop.inventory "
                        "SET reserved = reserved + 1, updated_at = now() "
                        "WHERE sku = %s;",
                        (CONTENDED_SKU,),
                    )
                    cur.execute(
                        "INSERT INTO shop.orders (sku, quantity) VALUES (%s, 1);",
                        (CONTENDED_SKU,),
                    )
                conn.commit()
        except Exception:  # noqa: BLE001
            pass
        finally:
            with self._lock:
                self._waiter_pids = [p for p in self._waiter_pids if p is not None]


convoy = LockConvoy()


REPORT_APPLICATION = "daily-sales-report"


def _cancel_stale_reports() -> None:
    """Clear report sessions left behind by an earlier run.

    A backend keeps executing a long statement even if its client goes away,
    so restarting the console can leave one behind. Two identical reports
    running at once would make the demo's verification step ambiguous.
    """
    try:
        with psycopg.connect(WAITER_DSN, connect_timeout=5, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT pg_cancel_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = current_database()
                      AND application_name = %s
                      AND state = 'active'
                      AND pid <> pg_backend_pid();
                    """,
                    (REPORT_APPLICATION,),
                )
    except psycopg.Error:
        pass


class SlowQuery:
    """One deliberately slow reporting query on a real application session."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._pid: int | None = None
        self._started_at: float | None = None
        self._running = False
        self._outcome = "idle"

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "pid": self._pid,
                "started_at": self._started_at,
                "outcome": self._outcome,
                "query_name": REPORT_APPLICATION,
            }

    def start(self) -> dict[str, Any]:
        if self._running:
            return self.status()

        _cancel_stale_reports()
        self._stop.clear()
        self._pid = None
        self._started_at = time.time()
        self._running = True
        self._outcome = "running"
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,), daemon=True)
        self._thread.start()
        if not ready.wait(timeout=10):
            self.stop()
            return {"running": False, "error": "slow query did not start"}
        time.sleep(0.5)
        return self.status()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        pid = self._pid
        if pid:
            try:
                with psycopg.connect(WAITER_DSN, connect_timeout=5, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_cancel_backend(%s);", (pid,))
            except psycopg.Error:
                pass
        if self._thread:
            self._thread.join(timeout=5)
        with self._lock:
            self._running = False
            self._pid = None
            if self._outcome == "running":
                self._outcome = "stopped"
        return self.status()

    def _run(self, ready: threading.Event) -> None:
        try:
            with psycopg.connect(
                WAITER_DSN,
                application_name=REPORT_APPLICATION,
                connect_timeout=5,
                autocommit=True,
            ) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid();")
                    with self._lock:
                        self._pid = cur.fetchone()[0]
                    ready.set()
                    # A real, deliberately inefficient application report. Its server-
                    # side implementation keeps scanning and aggregating for two minutes,
                    # making the cancellation timing deterministic on stage.
                    cur.execute("SELECT * FROM shop.daily_sales_report();")
                    cur.fetchall()
                    with self._lock:
                        self._outcome = "completed"
        except psycopg.errors.QueryCanceled:
            with self._lock:
                self._outcome = "cancelled"
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._outcome = f"failed: {exc}"
            ready.set()
        finally:
            with self._lock:
                self._running = False
                self._pid = None


slow_query = SlowQuery()
