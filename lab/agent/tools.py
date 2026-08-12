"""Read-only PostgreSQL collectors.

These are the only ways the AI path is allowed to look at the database.
Every function here runs as ai_observer: read-only, short statement
timeout, no ability to write or to signal a backend.

The same functions back both the HTTP console and the MCP server, so the
model sees exactly what the operator sees.
"""
from __future__ import annotations

import os
from typing import Any

import psycopg
from psycopg.rows import dict_row

OBSERVER_DSN = os.environ.get(
    "OBSERVER_DSN",
    "postgresql://ai_observer:demo_observer@postgres:5432/pgday",
)

# Tier 3. Reads application tables and may plan a statement with EXPLAIN,
# which the observer deliberately cannot do.
VALIDATOR_DSN = os.environ.get(
    "VALIDATOR_DSN",
    "postgresql://ai_validator:demo_validator@postgres:5432/pgday",
)

DEMO_DATABASE = os.environ.get("DEMO_DATABASE", "pgday")


def _query(sql: str, params: tuple[Any, ...] = (), dsn: str | None = None) -> list[dict[str, Any]]:
    with psycopg.connect(dsn or OBSERVER_DSN, connect_timeout=5, row_factory=dict_row) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    return [{k: _plain(v) for k, v in row.items()} for row in rows]


def _plain(value: Any) -> Any:
    """Make values JSON-serialisable without losing readability."""
    if value is None or isinstance(value, (str, int, float, bool, dict, list)):
        return value
    return str(value)


# One row per waiting session. pg_blocking_pids() returns every session in the
# wait chain, so the root blocker is the one that is not itself waiting;
# counting the raw edges would over-report the size of the convoy.
LOCK_WAITS_SQL = """
SELECT blocked.pid                                       AS waiter_pid,
       blocked.usename                                   AS waiter_role,
       blocked.application_name                          AS waiter_application,
       blocked.wait_event_type                           AS wait_event_type,
       date_trunc('second', now() - blocked.query_start) AS waiting_for,
       pg_blocking_pids(blocked.pid)                     AS blocked_by,
       (SELECT chain.pid
          FROM unnest(pg_blocking_pids(blocked.pid)) AS chain(pid)
         WHERE cardinality(pg_blocking_pids(chain.pid)) = 0
         LIMIT 1)                                        AS root_blocker_pid
FROM pg_stat_activity AS blocked
WHERE blocked.datname = %s
  AND cardinality(pg_blocking_pids(blocked.pid)) > 0
ORDER BY blocked.query_start;
"""


def lock_waits() -> list[dict[str, Any]]:
    """One row per waiting session, with the root blocker identified."""
    return _query(LOCK_WAITS_SQL, (DEMO_DATABASE,))


def root_blocker_pid(waiters: list[dict[str, Any]]) -> int | None:
    """The session at the head of the convoy — the only sensible target."""
    for waiter in waiters:
        pid = waiter.get("root_blocker_pid")
        if pid:
            return int(pid)
    for waiter in waiters:  # degenerate chains: fall back to a direct blocker
        blocked_by = waiter.get("blocked_by") or []
        if blocked_by:
            return int(blocked_by[0])
    return None


BLOCKER_DETAIL_SQL = """
SELECT a.pid,
       a.usename            AS role,
       a.application_name,
       a.state,
       a.backend_type,
       date_trunc('second', now() - a.xact_start)  AS xact_age,
       date_trunc('second', now() - a.state_change) AS state_age,
       a.client_addr::text,
       a.query              AS last_query,
       count(l.*) FILTER (WHERE l.granted)     AS locks_held,
       array_agg(DISTINCT l.mode) FILTER (WHERE l.granted) AS lock_modes
FROM pg_stat_activity a
LEFT JOIN pg_locks l ON l.pid = a.pid
WHERE a.pid = %s
GROUP BY a.pid, a.usename, a.application_name, a.state, a.backend_type,
         a.xact_start, a.state_change, a.client_addr, a.query;
"""


def session_detail(pid: int) -> dict[str, Any] | None:
    """Full picture of one session before anyone proposes touching it."""
    rows = _query(BLOCKER_DETAIL_SQL, (pid,))
    return rows[0] if rows else None


def blocker_detail(pid: int) -> dict[str, Any] | None:
    """The blocking session, by PID."""
    return session_detail(pid)


ACTIVE_REPORT_SQL = """
SELECT pid,
       date_trunc('second', now() - query_start) AS runtime
FROM pg_stat_activity
WHERE datname = %s
  AND application_name = %s
  AND state = 'active'
ORDER BY query_start;
"""


def active_report_sessions(
    application_name: str = "daily-sales-report",
) -> list[dict[str, Any]]:
    """Every active session running the report, oldest first."""
    return _query(ACTIVE_REPORT_SQL, (DEMO_DATABASE, application_name))


def active_query_detail(application_name: str = "daily-sales-report") -> dict[str, Any] | None:
    """Evidence for the currently running report query."""
    rows = _query(
        """
        SELECT pid,
               usename AS role,
               application_name,
               state,
               wait_event_type,
               wait_event,
               date_trunc('second', now() - query_start) AS runtime,
               query_start,
               left(regexp_replace(query, '\\s+', ' ', 'g'), 500) AS query
        FROM pg_stat_activity
        WHERE datname = %s
          AND application_name = %s
          AND state = 'active'
        ORDER BY query_start
        LIMIT 1;
        """,
        (DEMO_DATABASE, application_name),
    )
    return rows[0] if rows else None


# Fallback only. The authoritative text lives in the database as
# shop.report_statement(), so the statement that is planned here is the same
# one the report runs.
REPORT_QUERY_FALLBACK = """SELECT o.sku, count(*) AS orders, coalesce(sum(o.quantity), 0) AS units
FROM shop.orders o
WHERE o.status = 'pending'
  AND o.created_at >= now() - interval '30 days'
GROUP BY o.sku
ORDER BY units DESC"""


def report_statement() -> str:
    """The statement the daily report executes, read from the database."""
    try:
        rows = _query("SELECT shop.report_statement() AS sql;", dsn=VALIDATOR_DSN)
    except psycopg.Error:
        return REPORT_QUERY_FALLBACK
    return (rows[0].get("sql") if rows else None) or REPORT_QUERY_FALLBACK


def _walk_plan(node: dict[str, Any], out: list[dict[str, Any]]) -> None:
    out.append(
        {
            "node": node.get("Node Type"),
            "relation": node.get("Relation Name"),
            "index": node.get("Index Name"),
            "filter": node.get("Filter"),
            "plan_rows": node.get("Plan Rows"),
            "total_cost": node.get("Total Cost"),
        }
    )
    for child in node.get("Plans") or []:
        _walk_plan(child, out)


def explain_report_query() -> dict[str, Any]:
    """Plan the report statement as ai_validator. EXPLAIN only, never ANALYZE.

    The validator may ask PostgreSQL how it would run the statement. It may
    not run it, write anything, or create the index this ends up suggesting.
    """
    statement = report_statement()
    with psycopg.connect(VALIDATOR_DSN, connect_timeout=5) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute(f"EXPLAIN {statement}")
            plan_text = "\n".join(str(row[0]) for row in cur.fetchall())
            cur.execute(f"EXPLAIN (FORMAT JSON) {statement}")
            plan_json = cur.fetchone()[0]

    root = (plan_json[0] if isinstance(plan_json, list) else plan_json).get("Plan", {})
    nodes: list[dict[str, Any]] = []
    _walk_plan(root, nodes)
    return {
        "statement": statement,
        "explained_by": "ai_validator",
        "plan_text": plan_text,
        "total_cost": root.get("Total Cost"),
        "plan_rows": root.get("Plan Rows"),
        "nodes": nodes,
        "seq_scans": [n for n in nodes if n["node"] == "Seq Scan"],
        "index_scans": [n for n in nodes if n["node"] and "Index" in n["node"]],
    }


# reltuples is the estimate the planner itself uses, and ANALYZE keeps it
# honest. n_live_tup is a running counter that drifts after bulk changes, so
# the dead-row percentage is measured against reltuples instead.
TABLE_STATS_SQL = """
SELECT s.relname                 AS table_name,
       c.reltuples::bigint       AS live_rows,
       s.n_dead_tup              AS dead_rows,
       CASE WHEN c.reltuples > 0
            THEN round((100.0 * s.n_dead_tup / c.reltuples)::numeric, 1)
            ELSE 0 END           AS dead_pct,
       s.seq_scan,
       coalesce(s.idx_scan, 0)   AS idx_scan,
       s.last_vacuum,
       s.last_autovacuum,
       s.last_analyze,
       s.last_autoanalyze,
       pg_size_pretty(pg_total_relation_size(s.relid)) AS total_size
FROM pg_stat_user_tables s
JOIN pg_class c ON c.oid = s.relid
WHERE s.schemaname = %s AND s.relname = %s;
"""


def table_stats(schema: str = "shop", table: str = "orders") -> dict[str, Any] | None:
    """Live vacuum and scan statistics for one table."""
    rows = _query(TABLE_STATS_SQL, (schema, table))
    return rows[0] if rows else None


INDEX_INVENTORY_SQL = """
SELECT s.indexrelname                            AS index_name,
       coalesce(s.idx_scan, 0)                   AS idx_scan,
       pg_get_indexdef(s.indexrelid)             AS definition,
       pg_size_pretty(pg_relation_size(s.indexrelid)) AS size
FROM pg_stat_user_indexes s
WHERE s.schemaname = %s AND s.relname = %s
ORDER BY s.indexrelname;
"""


def index_inventory(schema: str = "shop", table: str = "orders") -> list[dict[str, Any]]:
    """Every index on the table, with how often it has actually been used."""
    return _query(INDEX_INVENTORY_SQL, (schema, table))


REPORT_STATEMENT_STATS_SQL = """
SELECT queryid::text,
       calls,
       round(mean_exec_time::numeric, 1)  AS mean_ms,
       round(total_exec_time::numeric, 1) AS total_ms,
       rows,
       regexp_replace(query, '\\s+', ' ', 'g') AS query
FROM pg_stat_statements
WHERE query ILIKE '%%shop.orders%%'
  AND query ILIKE '%%group by%%'
ORDER BY total_exec_time DESC
LIMIT 1;
"""


def report_statement_stats() -> dict[str, Any] | None:
    """The report's inner statement as pg_stat_statements recorded it.

    pg_stat_statements.track=all records statements executed inside PL/pgSQL,
    which is how the aggregate hidden behind the function call becomes visible.
    """
    try:
        rows = _query(REPORT_STATEMENT_STATS_SQL)
    except psycopg.Error:
        return None
    return rows[0] if rows else None


TOP_QUERIES_SQL = """
SELECT queryid::text,
       calls,
       round(mean_exec_time::numeric, 2) AS mean_ms,
       round(total_exec_time::numeric, 2) AS total_ms,
       rows,
       left(regexp_replace(query, '\\s+', ' ', 'g'), 120) AS query
FROM pg_stat_statements
WHERE calls > 1
ORDER BY mean_exec_time DESC
LIMIT %s;
"""


def top_queries(limit: int = 5) -> list[dict[str, Any]]:
    """Slowest statements by mean execution time."""
    try:
        return _query(TOP_QUERIES_SQL, (limit,))
    except psycopg.Error as exc:  # pg_stat_statements not loaded
        return [{"note": f"pg_stat_statements unavailable: {exc}"}]


TABLE_HEALTH_SQL = """
SELECT s.relname           AS table_name,
       c.reltuples::bigint AS live_rows,
       s.n_dead_tup        AS dead_rows,
       CASE WHEN c.reltuples > 0
            THEN round((100.0 * s.n_dead_tup / c.reltuples)::numeric, 1)
            ELSE 0 END     AS dead_pct,
       s.last_autovacuum,
       s.last_autoanalyze
FROM pg_stat_user_tables s
JOIN pg_class c ON c.oid = s.relid
ORDER BY s.n_dead_tup DESC
LIMIT %s;
"""


def table_health(limit: int = 5) -> list[dict[str, Any]]:
    """Bloat and vacuum signals per table."""
    return _query(TABLE_HEALTH_SQL, (limit,))


def activity_summary() -> dict[str, Any]:
    """Small snapshot used for metrics and the live counter."""
    rows = _query(
        """
        SELECT count(*) FILTER (WHERE cardinality(pg_blocking_pids(pid)) > 0) AS waiters,
               count(*) FILTER (WHERE state = 'idle in transaction')          AS idle_in_transaction,
               count(*) FILTER (WHERE state = 'active')                       AS active,
               coalesce(max(EXTRACT(epoch FROM now() - xact_start))
                        FILTER (WHERE state = 'idle in transaction'), 0)      AS oldest_idle_xact_seconds
        FROM pg_stat_activity
        WHERE datname = %s AND backend_type = 'client backend';
        """,
        (DEMO_DATABASE,),
    )
    return rows[0] if rows else {}


def audit_log(limit: int = 20) -> list[dict[str, Any]]:
    """Every allowed and denied attempt, newest first."""
    return _query(
        """
        SELECT at, case_id, action, target_pid, approver, executed_by, result, detail
        FROM ops.audit_log
        ORDER BY id DESC
        LIMIT %s;
        """,
        (limit,),
    )


READ_ONLY_TOOLS = {
    "lock_waits": lock_waits,
    "blocker_detail": blocker_detail,
    "top_queries": top_queries,
    "table_health": table_health,
    "activity_summary": activity_summary,
    "audit_log": audit_log,
    "active_query_detail": active_query_detail,
    "explain_report_query": explain_report_query,
    "table_stats": table_stats,
    "index_inventory": index_inventory,
    "report_statement_stats": report_statement_stats,
}
