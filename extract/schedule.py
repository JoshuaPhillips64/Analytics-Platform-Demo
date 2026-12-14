"""The daily call plan: 20 stocks + SPY inside Alpha Vantage's free 25 calls a day.

Every run spends its budget in this order:

1. **Prices** for every active symbol (one call each), on runs that follow a
   trading session: Tuesday to Saturday at 06:00 UTC. Monday's run follows the
   weekend, so it has no new prices to fetch and its whole budget goes to step 2.
2. **The rotation**: the slower-moving data, stalest first, until the budget is
   spent (one call is always held back for a retry):

   ============  ============  ================================================
   Endpoint      Refresh every Why
   ============  ============  ================================================
   earnings      14 days       reports are quarterly; 2 weeks catches each one
   overview      21 days       fundamentals and sector change slowly
   news          7 days        a week of articles fits in one call per stock
   economic      30 days       GDP, inflation, unemployment are monthly or slower
   ============  ============  ================================================

   That's about 35 calls a week against about 40 spare (25 on Monday plus 3 on
   each other run), so nothing falls behind for long. Items never fetched come
   first; ties go to the order in the table.

Every call is written to ``raw.extract_log`` (endpoint, symbol, outcome), so the
plan is based on what actually happened, not on what was intended. A call that
came back "premium only" is not retried for 30 days.

The plan itself (:func:`plan`) is a pure function, unit-tested without a network
or a database.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import Engine

DAILY_BUDGET = 25
RESERVE = 1  # held back so one failed call can be retried within the cap
WATCHLIST = Path(__file__).resolve().parents[1] / "transform" / "seeds" / "security_watchlist.csv"

# Refresh interval per rotating endpoint, in the tie-break order.
REFRESH_DAYS: dict[str, int] = {"earnings": 14, "overview": 21, "news": 7, "economic": 30}
ECONOMIC_INDICATORS = ("real_gdp", "inflation", "unemployment")
PREMIUM_BACKOFF_DAYS = 30
# Mon=0 ... Sun=6. Runs on these days follow a US trading session.
PRICE_DAYS = {1, 2, 3, 4, 5}

LOG_TABLE = "raw.extract_log"


@dataclass(frozen=True)
class Universe:
    companies: tuple[str, ...]
    benchmarks: tuple[str, ...]

    @property
    def price_symbols(self) -> tuple[str, ...]:
        return (*self.benchmarks, *self.companies)


@dataclass(frozen=True)
class Task:
    endpoint: str  # prices | earnings | overview | news | economic
    target: str  # a ticker, or the indicator name for economic

    def __str__(self) -> str:
        return f"{self.endpoint}[{self.target}]"


@dataclass(frozen=True)
class LastCall:
    at: datetime
    outcome: str  # ok | soft | premium | error


def load_universe(path: Path = WATCHLIST) -> Universe:
    """Active symbols from the dbt seed, so one file defines the universe."""
    companies, benchmarks = [], []
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row["is_active"].strip().lower() != "true":
                continue
            if row.get("is_benchmark", "").strip().lower() == "true":
                benchmarks.append(row["symbol"].strip())
            else:
                companies.append(row["symbol"].strip())
    return Universe(tuple(companies), tuple(benchmarks))


def _rotation_targets(universe: Universe) -> list[Task]:
    tasks: list[Task] = []
    for endpoint in REFRESH_DAYS:
        if endpoint == "economic":
            tasks.extend(Task("economic", name) for name in ECONOMIC_INDICATORS)
        else:
            tasks.extend(Task(endpoint, symbol) for symbol in universe.companies)
    return tasks


def _overdue(task: Task, last: LastCall | None, now: datetime) -> float | None:
    """How overdue a rotating task is, as a multiple of its interval. None = not due.
    Never fetched is infinitely overdue."""
    if last is None:
        return float("inf")
    interval = REFRESH_DAYS[task.endpoint]
    if last.outcome == "premium":
        interval = max(interval, PREMIUM_BACKOFF_DAYS)
    age_days = (now - last.at).total_seconds() / 86400
    if age_days < interval:
        return None
    return age_days / interval


def plan(
    now: datetime,
    universe: Universe,
    last_calls: Mapping[tuple[str, str], LastCall],
    *,
    budget: int = DAILY_BUDGET,
    reserve: int = RESERVE,
) -> list[Task]:
    """The ordered list of calls for this run, never more than ``budget - reserve``."""
    limit = max(budget - reserve, 0)
    tasks: list[Task] = []
    if now.weekday() in PRICE_DAYS:
        tasks.extend(Task("prices", s) for s in universe.price_symbols)
    tasks = tasks[:limit]

    order = {endpoint: i for i, endpoint in enumerate(REFRESH_DAYS)}
    due: list[tuple[float, int, int, Task]] = []
    for n, task in enumerate(_rotation_targets(universe)):
        score = _overdue(task, last_calls.get((task.endpoint, task.target)), now)
        if score is not None:
            # Most overdue first; then the table order; then the watchlist order.
            due.append((-score, order[task.endpoint], n, task))
    due.sort(key=lambda d: d[:3])
    tasks.extend(t for *_, t in due[: limit - len(tasks)])
    return tasks


# --- extract_log ------------------------------------------------------------

CREATE_LOG_SQL = f"""
CREATE TABLE IF NOT EXISTS {LOG_TABLE} (
    id bigserial PRIMARY KEY,
    called_at timestamptz NOT NULL DEFAULT now(),
    endpoint text NOT NULL,
    target text NOT NULL,
    outcome text NOT NULL,
    rows_loaded integer,
    detail text
)
"""

LAST_CALLS_SQL = f"""
SELECT DISTINCT ON (endpoint, target) endpoint, target, called_at, outcome
FROM {LOG_TABLE}
ORDER BY endpoint, target, called_at DESC
"""

LAST_OK_SQL = f"""
SELECT max(called_at) FROM {LOG_TABLE}
WHERE endpoint = :endpoint AND target = :target AND outcome = 'ok'
"""


def ensure_log(engine: Engine) -> None:
    # The raw schema comes from infra/sql/bootstrap.sql. The pipeline role may create
    # tables in it but not schemas, and Postgres checks that privilege even for
    # CREATE SCHEMA IF NOT EXISTS.
    with engine.begin() as conn:
        conn.execute(text(CREATE_LOG_SQL))


def read_last_calls(engine: Engine) -> dict[tuple[str, str], LastCall]:
    with engine.connect() as conn:
        rows: Iterable = conn.execute(text(LAST_CALLS_SQL))
        return {(e, t): LastCall(at, outcome) for e, t, at, outcome in rows}


def last_ok(engine: Engine, task: Task) -> datetime | None:
    with engine.connect() as conn:
        return conn.execute(
            text(LAST_OK_SQL), {"endpoint": task.endpoint, "target": task.target}
        ).scalar()


def record(
    engine: Engine, task: Task, outcome: str, rows: int | None = None, detail: str = ""
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                f"INSERT INTO {LOG_TABLE} (endpoint, target, outcome, rows_loaded, detail) "
                "VALUES (:e, :t, :o, :r, :d)"
            ),
            {"e": task.endpoint, "t": task.target, "o": outcome, "r": rows, "d": detail[:500]},
        )


def news_since(previous_ok: datetime | None, now: datetime) -> str:
    """News window start (YYYYMMDDTHHMM): the last good fetch, at most 30 days back."""
    floor = now - timedelta(days=30)
    start = previous_ok if previous_ok and previous_ok > floor else floor
    return start.strftime("%Y%m%dT%H%M")


def summarize(tasks: list[Task]) -> str:
    counts: dict[str, int] = {}
    for t in tasks:
        counts[t.endpoint] = counts.get(t.endpoint, 0) + 1
    return ", ".join(f"{k} {v}" for k, v in counts.items()) or "nothing due"
