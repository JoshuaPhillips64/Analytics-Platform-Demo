"""Publish a sanitized status feed after every pipeline run.

The final Airflow task (``publish_status`` in ``equities_daily``) calls
:func:`publish` however the earlier tasks ended. It writes two small JSON files to
``s3://$S3_BUCKET/_status/``:

* ``pipeline.json``: run and task states, dbt model/test counts, source
  freshness, mart row counts and latest dates, the latest close per active
  company, and recent run history. The portfolio site's Pipeline Live page
  reads this.
* ``catalog.json``: names, descriptions, columns, and tests of the marts models,
  taken from dbt's manifest and catalog. The site's Data Finder reads this.

Nothing secret goes in: no hostnames, credentials, SQL, or error messages (which
can contain SQL). This is ops metadata, not transformation (golden rule #1).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
HISTORY_LIMIT = 30
FAILED_STATES = {"failed", "upstream_failed"}
DBT_TARGET = Path(os.environ.get("DBT_TARGET_PATH", "/tmp/dbt/target"))
# `dbt docs generate` writes to its own target path so it can't overwrite the
# build's run_results.json.
DBT_DOCS = Path(os.environ.get("DBT_DOCS_PATH", "/tmp/dbt/docs"))
STATUS_PREFIX = "_status"


@dataclass(frozen=True)
class TaskInfo:
    task_id: str
    state: str | None
    started_at: datetime | None
    duration_s: float | None


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def run_state(tasks: Iterable[TaskInfo]) -> str:
    """failed if any task failed; running if any task hasn't finished; else success."""
    states = [t.state for t in tasks]
    if any(s in FAILED_STATES for s in states):
        return "failed"
    if any(s in (None, "running", "queued", "scheduled", "up_for_retry") for s in states):
        return "running"
    return "success"


def summarize_run_results(run_results: dict[str, Any] | None, since: datetime | None) -> dict:
    """Counts per resource type from dbt's run_results.json. Ignores artifacts older
    than this run, so a skipped dbt_build never reports the previous build."""
    if not run_results:
        return {}
    generated = run_results.get("metadata", {}).get("generated_at")
    if since and generated:
        gen = datetime.fromisoformat(generated.replace("Z", "+00:00"))
        if gen < since:
            return {}
    models = {"pass": 0, "error": 0, "skipped": 0}
    tests = {"pass": 0, "fail": 0, "warn": 0, "error": 0, "skipped": 0}
    nodes = []
    for result in run_results.get("results", []):
        unique_id = result.get("unique_id", "")
        kind = unique_id.split(".", 1)[0]
        status = result.get("status", "")
        name = unique_id.rsplit(".", 1)[-1]
        if kind in ("model", "snapshot", "seed"):
            key = "pass" if status == "success" else status if status in models else "error"
            models[key] += 1
        elif kind == "test":
            key = status if status in tests else "error"
            tests[key] += 1
        else:
            continue
        nodes.append(
            {
                "name": name,
                "resource_type": kind,
                "status": status,
                "execution_time": round(float(result.get("execution_time") or 0), 2),
            }
        )
    return {
        "generated_at": generated,
        "elapsed_s": round(float(run_results.get("elapsed_time") or 0), 1),
        "models": models,
        "tests": tests,
        "nodes": nodes,
    }


def summarize_freshness(sources: dict[str, Any] | None, since: datetime | None) -> list[dict]:
    if not sources:
        return []
    generated = sources.get("metadata", {}).get("generated_at")
    if since and generated and datetime.fromisoformat(generated.replace("Z", "+00:00")) < since:
        return []
    out = []
    for result in sources.get("results", []):
        parts = result.get("unique_id", "").split(".")
        out.append(
            {
                "source": ".".join(parts[-2:]) if len(parts) >= 2 else result.get("unique_id"),
                "status": result.get("status"),
                "max_loaded_at": result.get("max_loaded_at"),
            }
        )
    return out


def build_feed(
    *,
    dag_id: str,
    run_id: str,
    run_started_at: datetime | None,
    tasks: list[TaskInfo],
    run_results: dict | None,
    sources: dict | None,
    marts: list[dict],
    previous: dict | None,
    now: datetime,
    next_run_at: datetime | None,
    latest: list[dict] | None = None,
) -> dict[str, Any]:
    state = run_state(tasks)
    previous = previous or {}
    history = [h for h in previous.get("history", []) if h.get("run_id") != run_id]
    history.append({"run_id": run_id, "state": state, "started_at": _iso(run_started_at)})
    last_success = previous.get("last_success")
    if state == "success":
        last_success = {"run_id": run_id, "ended_at": _iso(now)}
    return {
        "schema": SCHEMA_VERSION,
        "generated_at": _iso(now),
        "dag_id": dag_id,
        "next_run_at": _iso(next_run_at),
        "run": {
            "run_id": run_id,
            "state": state,
            "started_at": _iso(run_started_at),
            "ended_at": _iso(now),
            "tasks": [
                {
                    "task_id": t.task_id,
                    "state": t.state,
                    "started_at": _iso(t.started_at),
                    "duration_s": round(t.duration_s, 1) if t.duration_s is not None else None,
                }
                for t in tasks
            ],
        },
        "last_success": last_success,
        "dbt": summarize_run_results(run_results, run_started_at),
        "freshness": summarize_freshness(sources, run_started_at),
        "marts": marts,
        "latest": latest or [],
        "history": history[-HISTORY_LIMIT:],
    }


def build_catalog(manifest: dict | None, catalog: dict | None, now: datetime) -> dict | None:
    """Marts models with descriptions, columns, upstream models, and tests."""
    if not manifest:
        return None
    nodes = manifest.get("nodes", {})
    # catalog.json lists every column actually in the warehouse table, in order;
    # the manifest only has the columns documented in YAML.
    warehouse_cols: dict[str, list[tuple[str, str]]] = {}
    for uid, node in (catalog or {}).get("nodes", {}).items():
        cols = sorted(node.get("columns", {}).items(), key=lambda kv: kv[1].get("index", 0))
        warehouse_cols[uid] = [
            ((col.get("name") or key).lower(), col.get("type", "")) for key, col in cols
        ]
    tests_by_model: dict[str, list[str]] = {}
    for uid, node in nodes.items():
        if node.get("resource_type") != "test":
            continue
        for dep in node.get("depends_on", {}).get("nodes", []):
            tests_by_model.setdefault(dep, []).append(node.get("name", uid.rsplit(".", 1)[-1]))
    models = []
    for uid, node in sorted(nodes.items()):
        if node.get("resource_type") != "model" or node.get("schema") != "marts":
            continue
        documented = {name.lower(): col for name, col in node.get("columns", {}).items()}
        actual = warehouse_cols.get(uid) or [
            (name.lower(), col.get("data_type") or "") for name, col in documented.items()
        ]
        columns = [
            {
                "name": name,
                "description": documented.get(name, {}).get("description", ""),
                "data_type": documented.get(name, {}).get("data_type") or dtype,
            }
            for name, dtype in actual
        ]
        models.append(
            {
                "name": node["name"],
                "schema": node["schema"],
                "description": node.get("description", ""),
                "materialized": node.get("config", {}).get("materialized", ""),
                "grain": node.get("meta", {}).get("grain", ""),
                "columns": columns,
                "depends_on": [
                    d.rsplit(".", 1)[-1] for d in node.get("depends_on", {}).get("nodes", [])
                ],
                "tests": sorted(tests_by_model.get(uid, [])),
            }
        )
    return {"schema": SCHEMA_VERSION, "generated_at": _iso(now), "models": models}


# --- I/O: Airflow, the warehouse, S3 --------------------------------------------------


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


LATEST_SQL = """
SELECT f.symbol, s.company_name, f.date::text, f.close::float8, f.daily_return::float8
FROM marts.fct_daily_equity_metrics f
LEFT JOIN marts.dim_security s USING (symbol)
WHERE f.date = (SELECT max(date) FROM marts.fct_daily_equity_metrics)
ORDER BY f.symbol
LIMIT 20
"""


def _connect():
    import psycopg2

    return psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=os.environ.get("DB_PORT", "5432"),
        dbname=os.environ.get("DB_NAME", "equities"),
        user=os.environ.get("DB_USER", "dbt"),
        password=os.environ["DB_PASSWORD"],
        sslmode=os.environ.get("DB_SSLMODE", "require"),
        connect_timeout=10,
    )


def mart_stats() -> list[dict]:
    """Row count and latest date per marts table, as the dbt role."""
    conn = _connect()
    stats = []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'marts' AND table_type = 'BASE TABLE' ORDER BY 1"
            )
            for (table,) in cur.fetchall():
                cur.execute(
                    "SELECT column_name FROM information_schema.columns WHERE table_schema = "
                    "'marts' AND table_name = %s AND data_type = 'date' ORDER BY ordinal_position "
                    "LIMIT 1",
                    (table,),
                )
                date_col = cur.fetchone()
                select = "count(*)"
                if date_col:
                    select += f', max("{date_col[0]}")::text'
                cur.execute(f'SELECT {select} FROM marts."{table}"')  # names from catalog
                row = cur.fetchone()
                stats.append(
                    {"name": table, "rows": row[0], "latest_date": row[1] if date_col else None}
                )
    finally:
        conn.close()
    return stats


def latest_rows(rows: Iterable[tuple]) -> list[dict]:
    """Shape (symbol, company_name, date, close, daily_return) rows for the feed.
    Values are read from the mart as they are; nothing is computed here."""
    return [
        {
            "symbol": symbol,
            "company_name": name,
            "date": day,
            "close": close,
            "daily_return": ret,
        }
        for symbol, name, day, close, ret in rows
    ]


def latest_closes() -> list[dict]:
    """Latest close and daily return per active company, read from the marts."""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(LATEST_SQL)
            return latest_rows(cur.fetchall())
    finally:
        conn.close()


def _next_run(schedule: str, now: datetime) -> datetime | None:
    try:
        from croniter import croniter
    except ImportError:
        return None
    return croniter(schedule, now).get_next(datetime)


def publish(**context: Any) -> None:
    """Airflow entry point. Publishes, then fails the task if the run failed, so the
    DAG run's own state stays honest even though this is the last task."""
    import boto3
    from airflow.exceptions import AirflowFailException

    dag_run = context["dag_run"]
    me = context["task_instance"].task_id
    now = datetime.now(UTC)
    tasks = [
        TaskInfo(ti.task_id, ti.state, ti.start_date, ti.duration)
        for ti in sorted(dag_run.get_task_instances(), key=lambda t: t.start_date or now)
        if ti.task_id != me
    ]
    bucket = os.environ["S3_BUCKET"]
    s3 = boto3.client("s3")
    try:
        previous = json.loads(
            s3.get_object(Bucket=bucket, Key=f"{STATUS_PREFIX}/pipeline.json")["Body"].read()
        )
    except Exception:  # first run, or unreadable: start a fresh history
        previous = None
    try:
        marts = mart_stats()
    except Exception as exc:
        logger.warning("Could not read mart stats: %s", type(exc).__name__)
        marts = []
    try:
        latest = latest_closes()
    except Exception as exc:
        logger.warning("Could not read latest closes: %s", type(exc).__name__)
        latest = []

    schedule = context["dag"].schedule_interval
    feed = build_feed(
        dag_id=dag_run.dag_id,
        run_id=dag_run.run_id,
        run_started_at=dag_run.start_date,
        tasks=tasks,
        run_results=_read_json(DBT_TARGET / "run_results.json"),
        sources=_read_json(DBT_TARGET / "sources.json"),
        marts=marts,
        previous=previous,
        now=now,
        next_run_at=_next_run(schedule, now) if isinstance(schedule, str) else None,
        latest=latest,
    )
    put = {"ContentType": "application/json", "CacheControl": "no-cache"}
    s3.put_object(Bucket=bucket, Key=f"{STATUS_PREFIX}/pipeline.json", Body=json.dumps(feed), **put)
    catalog = build_catalog(
        _read_json(DBT_DOCS / "manifest.json"), _read_json(DBT_DOCS / "catalog.json"), now
    )
    if catalog:
        s3.put_object(
            Bucket=bucket, Key=f"{STATUS_PREFIX}/catalog.json", Body=json.dumps(catalog), **put
        )
    logger.info("Published status feed: %s", feed["run"]["state"])
    if feed["run"]["state"] == "failed":
        raise AirflowFailException("Upstream tasks failed; status feed published.")
