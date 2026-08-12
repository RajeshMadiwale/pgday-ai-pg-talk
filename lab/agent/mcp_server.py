"""A real MCP server exposing the PostgreSQL collectors.

Any MCP client can attach to this over stdio and get exactly the same
read-only view the console uses. Deliberately, there is no tool here
that writes: execution stays behind ops.apply_change, which requires a
human authorization row that no MCP client can create.

Run it from the agent container:

    podman exec -i pgday-evidence-agent python mcp_server.py

Or point an MCP client at that command.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import advisor
import tools

try:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "The 'mcp' package is required. It is installed in the agent image; "
        "run this inside the container."
    ) from exc

server = Server("pgday-postgres-evidence")

TOOL_DEFINITIONS = [
    Tool(
        name="lock_waits",
        description=(
            "List sessions currently blocked on a lock, together with the session "
            "blocking each of them. Read-only."
        ),
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    Tool(
        name="blocker_detail",
        description=(
            "Full detail for one backend: role, application, state, transaction age, "
            "locks held, and last query. Read-only."
        ),
        inputSchema={
            "type": "object",
            "properties": {"pid": {"type": "integer", "description": "Backend PID"}},
            "required": ["pid"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="top_queries",
        description="Slowest statements by mean execution time from pg_stat_statements. Read-only.",
        inputSchema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 5}},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="table_health",
        description="Dead-tuple and vacuum signals per table from pg_stat_user_tables. Read-only.",
        inputSchema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 5}},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="activity_summary",
        description="Counts of waiting, active, and idle-in-transaction sessions. Read-only.",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    Tool(
        name="active_query_detail",
        description="Evidence for the active daily sales report: PID, runtime, state, wait event, and SQL. Read-only.",
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    Tool(
        name="explain_report_query",
        description=(
            "Plan the daily report's statement with EXPLAIN as ai_validator and return the "
            "plan text plus the node list. Plans only; never executes and never ANALYZEs."
        ),
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    Tool(
        name="table_stats",
        description=(
            "Live and dead row counts, scan counts, sizes and vacuum timestamps for one "
            "table. Read-only."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "schema": {"type": "string", "default": "shop"},
                "table": {"type": "string", "default": "orders"},
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="index_inventory",
        description="Indexes on one table with their definitions and usage counts. Read-only.",
        inputSchema={
            "type": "object",
            "properties": {
                "schema": {"type": "string", "default": "shop"},
                "table": {"type": "string", "default": "orders"},
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="slow_query_advice",
        description=(
            "Plan-derived advice for the running report: whether the plan falls back to a "
            "sequential scan, whether an index is indicated, and whether a vacuum is "
            "indicated, each with the statistic it came from. Suggests SQL; runs none of it."
        ),
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    Tool(
        name="audit_log",
        description="Recent gated actions and refusals from ops.audit_log. Read-only.",
        inputSchema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 20}},
            "additionalProperties": False,
        },
    ),
]


@server.list_tools()
async def list_tools() -> list[Tool]:
    return TOOL_DEFINITIONS


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[TextContent]:
    args = arguments or {}

    if name == "lock_waits":
        result: Any = tools.lock_waits()
    elif name == "blocker_detail":
        result = tools.blocker_detail(int(args["pid"]))
    elif name == "top_queries":
        result = tools.top_queries(int(args.get("limit", 5)))
    elif name == "table_health":
        result = tools.table_health(int(args.get("limit", 5)))
    elif name == "activity_summary":
        result = tools.activity_summary()
    elif name == "active_query_detail":
        result = tools.active_query_detail()
    elif name == "explain_report_query":
        result = tools.explain_report_query()
    elif name == "table_stats":
        result = tools.table_stats(args.get("schema", "shop"), args.get("table", "orders"))
    elif name == "index_inventory":
        result = tools.index_inventory(args.get("schema", "shop"), args.get("table", "orders"))
    elif name == "slow_query_advice":
        result = advisor.slow_query_advice()
    elif name == "audit_log":
        result = tools.audit_log(int(args.get("limit", 20)))
    else:
        raise ValueError(f"unknown tool: {name}")

    return [TextContent(type="text", text=json.dumps(result, indent=2, default=str))]


async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
