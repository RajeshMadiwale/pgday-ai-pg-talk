# AI for PostgreSQL: Amplify, Then Guardrail

**Speaker:** Rajesh Madiwale · Sr Solution Architect, Yugabyte
**Event:** PGDay 2026 · 30 minutes

A merged, PostgreSQL-native talk in two halves: **where and how AI amplifies your DBAs**, and **the guardrails that decide what AI may execute**.

> Amplify the DBA. Guardrail the execute. AI assembles the case; PostgreSQL enforces the boundary; a human authorizes the change.

## Start

```bash
cd pgday-ai-pg-evidence/lab
./scripts/up.sh
```

| Item | Location |
|---|---|
| **Live console — real PostgreSQL** | http://127.0.0.1:8797 |
| Grafana dashboard | http://127.0.0.1:3001/d/pgai |
| Slides | http://127.0.0.1:8795 |
| Offline backup simulator | http://127.0.0.1:8796 |
| PDF | `slides/PGDay-2026-Amplify-Then-Guardrail.pdf` |

See `LIVE-DEMO.md` for the full lab: PostgreSQL 17, a local model via Ollama,
MCP tools, Prometheus, and Grafana. If Podman/Docker is unavailable, the slides
and the offline simulator still run on their own:

```bash
cd slides && python3 -m http.server 8795 --bind 127.0.0.1
cd lab/simulator && SIM_PORT=8796 python3 server.py
```

## The two halves

**Part 1 — Amplify (where + how):**

1. Where AI helps — a day-2 use-case catalog (slow query, vacuum/bloat, locks, indexes, logs, migrations).
2. How to implement — an open-source architecture you can run anywhere.
3. Agent roles + PostgreSQL MCP tools, with a read/write split.
4. Worked use cases and the real benefits.

**Part 2 — Guardrail (why help is not enough):**

1. Real production incidents from ungated AI.
2. The failure path — confident SQL without context.
3. SAFE-DB, the pre-execution checklist.
4. PostgreSQL-enforced authority tiers (`ai_observer` → `ai_executor`).
5. The PG Case File and two live, gated demos: a lock convoy and a slow report query.

## Package

- `ABSTRACT.md` — conference submission copy
- `OUTLINE.md` — slide order and timing
- `SPEAKER.md` — concise speaker notes
- `TALK-PREP.md` — rehearsal, demo, and Q&A guide
- `LIVE-DEMO.md` — the live lab, what it proves, and stage fallback
- `slides/` — browser deck and PDF
- `lab/sql/init/` — schema, the four AI roles, and the gated function
- `lab/agent/` — collectors, case file, approval gate, MCP server, console
- `lab/grafana/`, `lab/prometheus/` — the dashboard behind the demo
- `lab/simulator/` — offline backup demo, no database required

## Live use cases

- **Lock convoy:** identify the root blocker, refuse broad termination, approve
  one PID, terminate it, and automatically verify that every waiter resumed.
- **Slow query:** show the running statement, `EXPLAIN` it as `ai_validator`,
  and read the verdicts off live statistics — sequential scan on `shop.orders`,
  an index that is genuinely missing, and 20% dead rows that genuinely need a
  vacuum. Then approve statement cancellation (not session termination) and
  verify that PID specifically.

In both cases the human approval is the final click. Once approved, the bounded
database action and its verification run as one workflow, and the console shows
an explicit success or failure message — then returns itself to the starting
state so the next demo begins clean. Buttons are enabled one step at a time, and
a case that has been approved cannot be re-driven without a reset.

The structural fixes stay proposals. The role that recommends the index cannot
create it, and the role that can cancel a statement has no DDL privilege — which
is the whole point of the second half of the talk.

## Why this design

AI is genuinely useful for PostgreSQL diagnosis, so the talk implements that first. But implementing help is not the same as granting execution. The examples use `pg_stat_activity`, `pg_locks`, PostgreSQL roles, timeouts, and an audit trail, and the demo is a lock convoy — resolved only through a bounded, human-authorized action.
