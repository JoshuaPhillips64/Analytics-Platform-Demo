"""The public status feed must report failures honestly and leak nothing."""

import json
from datetime import UTC, datetime, timedelta

from ops.status_feed import (
    TaskInfo,
    build_catalog,
    build_feed,
    latest_rows,
    run_state,
    summarize_run_results,
)

START = datetime(2026, 12, 5, 6, 0, tzinfo=UTC)
NOW = START + timedelta(minutes=14)


def tasks(*states):
    names = ["extract_and_load", "dbt_source_freshness", "dbt_snapshot", "dbt_build", "notify"]
    return [TaskInfo(n, s, START, 10.0) for n, s in zip(names, states, strict=False)]


RUN_RESULTS = {
    "metadata": {"generated_at": (START + timedelta(minutes=13)).isoformat()},
    "elapsed_time": 355.2,
    "results": [
        {"unique_id": "model.eq.fct_daily_equity_metrics", "status": "success",
         "execution_time": 12.4, "message": "SELECT 1520"},
        {"unique_id": "test.eq.assert_no_future_dates", "status": "fail",
         "execution_time": 0.3, "message": "Got 2 results; select * from secret_table"},
        {"unique_id": "test.eq.not_null_x", "status": "pass", "execution_time": 0.1},
    ],
}  # fmt: skip


def feed(states, **kw):
    args = dict(
        dag_id="equities_daily",
        run_id="r1",
        run_started_at=START,
        tasks=tasks(*states),
        run_results=RUN_RESULTS,
        sources=None,
        marts=[{"name": "fct_daily_equity_metrics", "rows": 1520, "latest_date": "2026-12-04"}],
        previous=None,
        now=NOW,
        next_run_at=None,
    )
    args.update(kw)
    return build_feed(**args)


def test_any_failed_task_fails_the_run():
    failed = tasks("success", "success", "success", "failed", "upstream_failed")
    assert run_state(failed) == "failed"
    assert run_state(tasks("failed", "upstream_failed")) == "failed"
    assert run_state(tasks("success", "success", "success", "success", "success")) == "success"


def test_failed_run_keeps_the_previous_last_success():
    previous = {"last_success": {"run_id": "r0", "ended_at": "2026-12-04T06:14:00Z"}}
    out = feed(("success", "success", "success", "failed", "upstream_failed"), previous=previous)
    assert out["run"]["state"] == "failed"
    assert out["last_success"]["run_id"] == "r0"


def test_successful_run_becomes_last_success_and_extends_history():
    previous = {"history": [{"run_id": "r0", "state": "failed", "started_at": None}]}
    out = feed(("success",) * 5, previous=previous)
    assert out["last_success"]["run_id"] == "r1"
    assert [h["state"] for h in out["history"]] == ["failed", "success"]


def test_counts_tests_and_never_copies_messages():
    summary = summarize_run_results(RUN_RESULTS, START)
    assert summary["models"]["pass"] == 1
    assert summary["tests"] == {"pass": 1, "fail": 1, "warn": 0, "error": 0, "skipped": 0}
    blob = json.dumps(feed(("success",) * 5))
    assert "secret_table" not in blob
    assert "SELECT" not in blob


def test_artifacts_from_an_earlier_run_are_ignored():
    stale = dict(RUN_RESULTS, metadata={"generated_at": (START - timedelta(days=1)).isoformat()})
    assert summarize_run_results(stale, START) == {}


def test_catalog_lists_marts_models_with_columns_and_tests():
    manifest = {
        "nodes": {
            "model.eq.fct": {
                "resource_type": "model", "name": "fct", "schema": "marts",
                "description": "One row per security per day.", "config": {"materialized": "table"},
                "columns": {"symbol": {"name": "symbol", "description": "Ticker."}},
                "depends_on": {"nodes": ["model.eq.int_prices"]},
            },
            "model.eq.int_prices": {"resource_type": "model", "name": "int_prices",
                                    "schema": "intermediate", "columns": {}},
            "test.eq.not_null_fct_symbol": {"resource_type": "test", "name": "not_null_fct_symbol",
                                            "depends_on": {"nodes": ["model.eq.fct"]}},
        }
    }  # fmt: skip
    catalog = {"nodes": {"model.eq.fct": {"columns": {"SYMBOL": {"type": "text"}}}}}
    out = build_catalog(manifest, catalog, NOW)
    assert [m["name"] for m in out["models"]] == ["fct"]
    model = out["models"][0]
    assert model["columns"] == [{"name": "symbol", "description": "Ticker.", "data_type": "text"}]
    assert model["depends_on"] == ["int_prices"]
    assert model["tests"] == ["not_null_fct_symbol"]


def test_catalog_lists_every_warehouse_column_not_just_documented_ones():
    manifest = {
        "nodes": {
            "model.eq.risk": {
                "resource_type": "model", "name": "risk", "schema": "marts",
                "columns": {"symbol": {"name": "symbol", "description": "Ticker."}},
                "depends_on": {"nodes": []},
            }
        }
    }  # fmt: skip
    catalog = {
        "nodes": {
            "model.eq.risk": {
                "columns": {
                    "DRAWDOWN": {"name": "DRAWDOWN", "type": "numeric", "index": 2},
                    "SYMBOL": {"name": "SYMBOL", "type": "text", "index": 1},
                }
            }
        }
    }
    cols = build_catalog(manifest, catalog, NOW)["models"][0]["columns"]
    assert [c["name"] for c in cols] == ["symbol", "drawdown"]
    assert cols[0]["description"] == "Ticker."
    assert cols[1]["data_type"] == "numeric"


def test_latest_closes_are_published_as_read():
    rows = [("JNJ", "Johnson & Johnson", "2026-12-04", 285.75, -0.004)]
    out = feed(["success"] * 5, latest=latest_rows(rows))
    assert out["latest"] == [
        {"symbol": "JNJ", "company_name": "Johnson & Johnson", "date": "2026-12-04",
         "close": 285.75, "daily_return": -0.004}
    ]  # fmt: skip
    assert feed(["success"] * 5)["latest"] == []
