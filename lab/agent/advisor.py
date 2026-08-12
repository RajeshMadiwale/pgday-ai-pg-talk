"""Turns a plan and live statistics into suggestions a DBA can judge.

This is the deterministic half of the slow-query case. It does not ask the
model anything: it plans the statement with EXPLAIN as ai_validator, reads
vacuum and index statistics, and states whether an index or a vacuum is
indicated. Every verdict points at the number it came from.

Nothing here can change the database. The two suggestions it produces are
DDL and maintenance, which the executor role has no privilege to run at all —
they leave the console as proposals, not actions.
"""
from __future__ import annotations

from typing import Any

import tools

TABLE_SCHEMA = "shop"
TABLE_NAME = "orders"
QUALIFIED = f"{TABLE_SCHEMA}.{TABLE_NAME}"

# Columns the report filters on, in the order an index should cover them.
FILTER_COLUMNS = ("status", "created_at")

# A tenth of the table dead is where a report scan starts paying for bloat.
DEAD_PCT_THRESHOLD = 10.0
DEAD_ROWS_THRESHOLD = 1000


def _leads_with(definition: str, column: str) -> bool:
    """True when the index's first key column is `column`."""
    if "(" not in definition:
        return False
    keys = definition.split("(", 1)[1].rsplit(")", 1)[0]
    first = keys.split(",")[0].strip().strip('"').lower()
    return first == column.lower()


def _plan_finding(explain: dict[str, Any]) -> dict[str, Any]:
    scans = [s for s in explain.get("seq_scans", []) if s.get("relation") == TABLE_NAME]
    scan = scans[0] if scans else None
    return {
        "id": "plan",
        "title": "Check the plan first",
        "verdict": "sequential scan" if scan else "index scan",
        "because": (
            f"EXPLAIN shows a Seq Scan on {QUALIFIED} filtering on "
            f"{scan.get('filter')}, estimated {scan.get('plan_rows')} rows, "
            f"total cost {explain.get('total_cost')}."
            if scan
            else f"EXPLAIN shows no sequential scan on {QUALIFIED}; "
            f"total cost {explain.get('total_cost')}."
        ),
        "sql": f"EXPLAIN (ANALYZE, BUFFERS) {explain.get('statement', '')};",
        "authority": "ai_validator · EXPLAIN only, never ANALYZE on a live incident",
    }


def _index_finding(explain: dict[str, Any], indexes: list[dict[str, Any]]) -> dict[str, Any]:
    scanning = any(s.get("relation") == TABLE_NAME for s in explain.get("seq_scans", []))
    covering = [
        idx for idx in indexes if _leads_with(idx.get("definition", ""), FILTER_COLUMNS[0])
    ]
    needed = scanning and not covering
    existing = ", ".join(idx["index_name"] for idx in indexes) or "none"
    return {
        "id": "index",
        "title": f"Index on {QUALIFIED} ({', '.join(FILTER_COLUMNS)})",
        "verdict": "needed" if needed else "not indicated",
        "because": (
            f"The report filters on {FILTER_COLUMNS[0]}, no existing index leads with it "
            f"(present: {existing}), and the plan falls back to a full scan."
            if needed
            else f"An index already leads with {FILTER_COLUMNS[0]}: "
            f"{', '.join(i['index_name'] for i in covering)}."
            if covering
            else "The plan does not scan the whole table, so an extra index is not justified yet."
        ),
        "sql": (
            f"CREATE INDEX CONCURRENTLY {TABLE_NAME}_status_created_idx\n"
            f"    ON {QUALIFIED} ({FILTER_COLUMNS[0]}, {FILTER_COLUMNS[1]} DESC);"
        ),
        "authority": "DDL · separate change approval. ai_executor cannot create indexes.",
    }


def _vacuum_finding(stats: dict[str, Any] | None, stats_error: str | None) -> dict[str, Any]:
    if stats is None:
        return {
            "id": "vacuum",
            "title": f"Vacuum {QUALIFIED}",
            "verdict": "unknown",
            "because": f"Table statistics could not be read: {stats_error or 'no rows returned'}.",
            "sql": f"VACUUM (ANALYZE) {QUALIFIED};",
            "authority": "maintenance · scheduled window, not an incident action.",
        }
    dead = int(stats.get("dead_rows") or 0)
    dead_pct = float(stats.get("dead_pct") or 0)
    last = stats.get("last_autovacuum") or stats.get("last_vacuum")
    needed = dead_pct >= DEAD_PCT_THRESHOLD and dead >= DEAD_ROWS_THRESHOLD
    return {
        "id": "vacuum",
        "title": f"Vacuum {QUALIFIED}",
        "verdict": "needed" if needed else "not indicated",
        "because": (
            f"{dead} dead rows ({dead_pct}% of {stats.get('live_rows')} live) are still in the "
            f"heap and every report scan reads past them. Last vacuum: {last or 'never'}."
            if needed
            else f"{dead} dead rows ({dead_pct}%) is below the {DEAD_PCT_THRESHOLD}% threshold; "
            f"last vacuum {last or 'never'}."
        ),
        "sql": f"VACUUM (ANALYZE) {QUALIFIED};",
        "authority": "maintenance · scheduled window, not an incident action.",
    }


def slow_query_advice() -> dict[str, Any]:
    """Plan-based advice for the running report. Never raises."""
    try:
        explain = tools.explain_report_query()
    except Exception as exc:  # noqa: BLE001 - the stage must never see a traceback
        return {"error": f"could not plan the report statement: {exc}"}

    stats = None
    indexes: list[dict[str, Any]] = []
    statement_stats = None
    # Partial advice is better than none, but a collector that failed must say
    # so rather than quietly turning into a "nothing to do here" verdict.
    stats_error: str | None = None
    try:
        stats = tools.table_stats(TABLE_SCHEMA, TABLE_NAME)
        indexes = tools.index_inventory(TABLE_SCHEMA, TABLE_NAME)
        statement_stats = tools.report_statement_stats()
    except Exception as exc:  # noqa: BLE001
        stats_error = str(exc).strip().splitlines()[0]

    plan = _plan_finding(explain)
    index = _index_finding(explain, indexes)
    vacuum = _vacuum_finding(stats, stats_error)
    findings = [plan, index, vacuum]
    return {
        "advised_by": "ai_validator",
        "statement": explain.get("statement"),
        "statement_stats": statement_stats,
        "plan_text": explain.get("plan_text"),
        "plan_rows": explain.get("plan_rows"),
        "total_cost": explain.get("total_cost"),
        "table_stats": stats,
        "stats_error": stats_error,
        "indexes": indexes,
        "findings": findings,
        "filter_columns": list(FILTER_COLUMNS),
        "seq_scan": plan["verdict"] == "sequential scan",
        "index_needed": index["verdict"] == "needed",
        "vacuum_needed": vacuum["verdict"] == "needed",
    }
